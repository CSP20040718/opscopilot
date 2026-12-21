"""RAG 核心编排服务：串联入库、向量检索、防幻觉 Prompt 拼装与 DeepSeek 流式生成."""

import json
from pathlib import Path
import time
from typing import AsyncGenerator, Optional

from openai import AsyncOpenAI

from src.config import get_settings
from src.ingestion.chunker import (
    chunk_document_with_parents,
    chunk_documents_with_parents,
)
from src.ingestion.loader import load_knowledge_base, load_single_file
from src.retrieval.cache import get_retrieval_cache
from src.retrieval.embeddings import get_embedding_service
from src.retrieval.hybrid_retriever import get_bm25_store, hybrid_search
from src.retrieval.parent_store import get_parent_store
from src.retrieval.query_rewriter import rewrite_query_for_ops
from src.retrieval.reranker import get_reranker_service
from src.retrieval.router import route_query
from src.retrieval.vector_store import get_vector_store
from src.schemas import (
    ChatRequest,
    ChatResponse,
    IngestResponse,
    RetrievedChunk,
)

SYSTEM_PROMPT = """你是 OpsCopilot，一名资深 Java 微服务与 SRE 线上故障排查助手。
请严格遵循以下规则作答：
1. 只能依据下方【参考知识库片段】中的事实回答问题，严禁编造片段中未提及的命令、参数或结论。
2. 每条关键排查步骤、原因或高危警告末尾，请用 [1]、[2] 这样的编号标明对应的参考片段来源。
3. 若片段中包含“高危操作警告”或回滚注意事项，必须在回答末尾醒目列出，提醒工程师避坑。
4. 如果参考片段与用户问题无关或不足以回答，请直接回复：“当前运维知识库中未检索到与该问题相关的确切依据，为避免误导，暂无法回答，请补充相关 SOP 文档或联系值班 SRE。”
5. 回答结构清晰，尽量分条列出【故障根因 / 排查步骤 / 修复建议 / 高危警告】。"""


def format_context_blocks(citations: list[RetrievedChunk]) -> str:
    blocks: list[str] = []
    for idx, item in enumerate(citations, start=1):
        blocks.append(
            f"[{idx}] 来源文件: {item.source} | 组件: {item.service} | 章节: {item.section}\n"
            f"内容:\n{item.content}"
        )
    return "\n\n---\n\n".join(blocks)


def ingest_all_documents() -> IngestResponse:
    """全量扫描知识库目录、切分父子块、向量化并重建 Qdrant + 父文档库."""
    t0 = time.perf_counter()
    settings = get_settings()
    raw_docs = load_knowledge_base(settings.kb_abs_path)
    chunks, parents = chunk_documents_with_parents(
        raw_docs,
        chunk_size=settings.chunk_size,
        chunk_overlap=settings.chunk_overlap,
    )

    embedder = get_embedding_service()
    vectors = embedder.embed_documents([c.content for c in chunks])

    store = get_vector_store()
    store.upsert_chunks(chunks, vectors, recreate=True)

    parent_store = get_parent_store()
    parent_store.upsert_parents(parents, recreate=True)

    bm25_store = get_bm25_store()
    bm25_store.upsert_chunks(chunks, recreate=True)

    # 知识库全量重建后清空检索缓存，避免命中旧版 SOP
    get_retrieval_cache().clear()

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    return IngestResponse(
        files_processed=len(raw_docs),
        total_chunks=len(chunks),
        collection_name=settings.collection_name,
        elapsed_ms=elapsed_ms,
    )


def ingest_single_file(file_path: Path) -> int:
    """单文件增量入库（先按文件名清理旧子块与旧父章节，再写入新版）."""
    settings = get_settings()
    raw_doc = load_single_file(file_path)
    chunks, parents = chunk_document_with_parents(
        raw_doc,
        chunk_size=settings.chunk_size,
        chunk_overlap=settings.chunk_overlap,
    )
    embedder = get_embedding_service()
    vectors = embedder.embed_documents([c.content for c in chunks])

    store = get_vector_store()
    store.delete_by_source(raw_doc.source)
    written = store.upsert_chunks(chunks, vectors, recreate=False)

    parent_store = get_parent_store()
    parent_store.delete_by_source(raw_doc.source)
    parent_store.upsert_parents(parents, recreate=False)

    bm25_store = get_bm25_store()
    bm25_store.delete_by_source(raw_doc.source)
    bm25_store.upsert_chunks(chunks, recreate=False)

    # 单文件更新后同样清空检索缓存，防止脏读
    get_retrieval_cache().clear()
    return written


def expand_to_parents(child_chunks: list[RetrievedChunk]) -> list[RetrievedChunk]:
    """父子索引回表：按 parent_id 去重并替换为完整父章节正文（保留最高子块得分）."""
    parent_store = get_parent_store()
    seen_parents: set[str] = set()
    expanded: list[RetrievedChunk] = []

    for child in child_chunks:
        pid = child.parent_id
        if not pid:
            expanded.append(child)
            continue
        if pid in seen_parents:
            continue
        seen_parents.add(pid)

        parent = parent_store.get_parent(pid)
        if parent:
            expanded.append(
                RetrievedChunk(
                    chunk_id=child.chunk_id,
                    content=parent.content,
                    score=child.score,
                    source=parent.source,
                    service=parent.service,
                    category=parent.category,
                    severity=parent.severity,
                    section=parent.section,
                    parent_id=parent.parent_id,
                )
            )
        else:
            expanded.append(child)
    return expanded


def retrieve_chunks(
    question: str,
    service_filter: Optional[str] = None,
    top_k: Optional[int] = None,
) -> tuple[list[RetrievedChunk], float]:
    """执行 V1 纯向量检索，返回 (命中片段列表, 检索耗时 ms)."""
    settings = get_settings()
    k = top_k or settings.top_k

    t0 = time.perf_counter()
    embedder = get_embedding_service()
    query_vec = embedder.embed_query(question)

    store = get_vector_store()
    citations = store.search(
        query_vector=query_vec,
        top_k=k,
        service_filter=service_filter,
    )
    retrieval_ms = round((time.perf_counter() - t0) * 1000, 1)
    return citations, retrieval_ms


def _run_hybrid_rerank_parent(
    query: str,
    service_filter: Optional[str],
    top_k: int,
) -> list[RetrievedChunk]:
    """执行一次完整的 V2 混合检索 + Cross-Encoder 精排 + 父子回表."""
    candidates = hybrid_search(
        query=query,
        top_n=8,
        candidate_k=12,
        service_filter=service_filter,
    )
    if not candidates:
        return []
    rerank_keep = min(len(candidates), max(top_k * 2, 6))
    reranked = get_reranker_service().rerank(
        query=query,
        candidates=candidates,
        top_k=rerank_keep,
    )
    return expand_to_parents(reranked)[:top_k]


def retrieve_chunks_v2(
    question: str,
    service_filter: Optional[str] = None,
    top_k: Optional[int] = None,
) -> tuple[list[RetrievedChunk], float, bool]:
    """执行 V2 检索管线：TTL 缓存 -> 混合检索(BM25+Dense+RRF) -> BGE Rerank -> 父子回表."""
    settings = get_settings()
    k = top_k or settings.top_k
    svc = None if (not service_filter or service_filter == "all") else service_filter

    t0 = time.perf_counter()
    cache = get_retrieval_cache()
    cached = cache.get("v2", svc, k, question)
    if cached is not None:
        retrieval_ms = round((time.perf_counter() - t0) * 1000, 1)
        return cached, retrieval_ms, True

    citations = _run_hybrid_rerank_parent(question, svc, k)
    cache.set("v2", svc, k, question, citations)
    retrieval_ms = round((time.perf_counter() - t0) * 1000, 1)
    return citations, retrieval_ms, False


async def retrieve_chunks_v3(
    question: str,
    service_filter: Optional[str] = None,
    top_k: Optional[int] = None,
) -> tuple[list[RetrievedChunk], float, bool, list[str], Optional[str]]:
    """执行 V3 Agentic RAG 闭环：意图路由 -> 缓存 -> V2 检索 -> CRAG 得分裁判 -> Query 改写重试(最多2次)."""
    settings = get_settings()
    k = top_k or settings.top_k
    explicit_svc = None if (not service_filter or service_filter == "all") else service_filter
    trace: list[str] = []

    t0 = time.perf_counter()

    # 1. 前置意图路由（闲聊秒回 / 单组件自动识别 / 跨组件全库放开）
    decision = route_query(question, explicit_service_filter=explicit_svc)
    trace.append(f"① 路由：{decision.reason}")
    if decision.intent == "chitchat":
        retrieval_ms = round((time.perf_counter() - t0) * 1000, 1)
        return [], retrieval_ms, False, trace, decision.direct_reply

    # 2. 查 V3 检索缓存（按用户显式过滤条件作为缓存键）
    cache = get_retrieval_cache()
    cached = cache.get("v3", explicit_svc, k, question)
    if cached is not None:
        trace.append("② 命中 V3 热点缓存（0 ms 直出）")
        retrieval_ms = round((time.perf_counter() - t0) * 1000, 1)
        return cached, retrieval_ms, True, trace, None

    # 3. 首轮 V2 混合检索 + 精排 + 父子回表
    initial_svc = decision.inferred_service
    best_citations = _run_hybrid_rerank_parent(question, initial_svc, k)
    best_score = best_citations[0].score if best_citations else 0.0
    trace.append(f"② 首轮检索（组件={initial_svc or '全部'}）最高分={best_score:.4f}")

    # 4. CRAG 相关性裁判：高置信直通；低置信触发 Query 改写 + 放宽自动过滤重试
    high_th = settings.v3_high_confidence_score
    if best_score >= high_th:
        trace.append(f"③ CRAG 评估通过（{best_score:.4f} >= {high_th:.2f}），无需改写")
    else:
        tried_queries: list[str] = [question.strip()]
        for attempt in range(1, settings.v3_max_retries + 1):
            rewritten = await rewrite_query_for_ops(
                original_query=question,
                attempt=attempt,
                previous_queries=tried_queries,
            )
            # 若自动过滤曾生效，重试时退回用户显式过滤（通常为全库），避免自动路由漏召回
            retry_svc = explicit_svc
            is_duplicate_query = rewritten.strip().lower() in {q.lower() for q in tried_queries}
            if is_duplicate_query and retry_svc == initial_svc:
                trace.append(
                    f"③ 第 {attempt} 次 CRAG 改写未产生新检索词（判定可能为域外提问），提前结束重试"
                )
                break

            tried_queries.append(rewritten.strip())
            retry_citations = _run_hybrid_rerank_parent(rewritten, retry_svc, k)
            retry_score = retry_citations[0].score if retry_citations else 0.0
            trace.append(
                f"③ 第 {attempt} 次 CRAG 改写：「{rewritten}」（组件={retry_svc or '全部'}）-> 最高分={retry_score:.4f}"
            )
            if retry_score > best_score:
                best_citations = retry_citations
                best_score = retry_score
            if best_score >= high_th:
                trace.append(f"④ 重试命中高置信结果（{best_score:.4f} >= {high_th:.2f}），停止重试")
                break

    cache.set("v3", explicit_svc, k, question, best_citations)
    retrieval_ms = round((time.perf_counter() - t0) * 1000, 1)
    return best_citations, retrieval_ms, False, trace, None


async def _dispatch_retrieval(
    req: ChatRequest,
) -> tuple[list[RetrievedChunk], float, str, float, bool, list[str], Optional[str]]:
    """根据 req.pipeline 分发到 V1 / V2 / V3 检索管线."""
    settings = get_settings()
    mode = (req.pipeline or "v3").strip().lower()
    if mode == "v1":
        citations, retrieval_ms = retrieve_chunks(
            question=req.question,
            service_filter=req.service_filter,
            top_k=req.top_k,
        )
        return (
            citations,
            retrieval_ms,
            "V1-Dense-Qdrant",
            settings.min_score_threshold,
            False,
            [],
            None,
        )

    if mode == "v2":
        citations, retrieval_ms, cache_hit = retrieve_chunks_v2(
            question=req.question,
            service_filter=req.service_filter,
            top_k=req.top_k,
        )
        label = "V2-Hybrid-Rerank-Parent+Cache" if cache_hit else "V2-Hybrid-Rerank-Parent"
        return (
            citations,
            retrieval_ms,
            label,
            settings.rerank_min_score,
            cache_hit,
            [],
            None,
        )

    citations, retrieval_ms, cache_hit, trace, direct_reply = await retrieve_chunks_v3(
        question=req.question,
        service_filter=req.service_filter,
        top_k=req.top_k,
    )
    if direct_reply is not None:
        label = "V3-Router-Chitchat"
    else:
        label = "V3-Agentic-CRAG+Cache" if cache_hit else "V3-Agentic-CRAG"
    return (
        citations,
        retrieval_ms,
        label,
        settings.rerank_min_score,
        cache_hit,
        trace,
        direct_reply,
    )


def _build_messages(question: str, citations: list[RetrievedChunk]) -> list[dict[str, str]]:
    context_text = format_context_blocks(citations)
    user_prompt = (
        f"【参考知识库片段】\n{context_text}\n\n"
        f"【工程师提问】\n{question}\n\n"
        f"请严格基于上述参考片段给出专业、带 [编号] 引用的排查答复："
    )
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]


def _get_llm_client() -> AsyncOpenAI:
    settings = get_settings()
    return AsyncOpenAI(
        api_key=settings.deepseek_api_key,
        base_url=settings.deepseek_base_url,
        timeout=60.0,
    )


def _check_refusal_or_config(
    citations: list[RetrievedChunk],
    min_threshold: float,
) -> Optional[tuple[str, str]]:
    """检查是否命中拒答阈值或未配置 API Key，返回 (回答文本, warning)."""
    settings = get_settings()
    if not citations or citations[0].score < min_threshold:
        best_score = citations[0].score if citations else 0.0
        return (
            "当前运维知识库中未检索到与该问题相关的确切依据（最高相关度得分仅 "
            f"{best_score:.2f}，低于阈值 {min_threshold:.2f}）。\n\n"
            "为避免误导生产排障，我暂不作答。你可以尝试补充对应 SOP 文档或联系值班 SRE。",
            "low_relevance_refusal",
        )
    if not settings.has_valid_api_key:
        return (
            "已完成知识库检索（右侧面板已展示命中的原文 SOP 片段），但检测到项目 `.env` "
            "文件尚未填入有效的 `DEEPSEEK_API_KEY`，因此暂未调用大模型生成总结。\n\n"
            "请在项目根目录打开 `.env`，把 `DEEPSEEK_API_KEY` 替换为你的真实密钥后重启服务即可体验完整流式问答！",
            "missing_api_key",
        )
    return None


async def answer_sync(req: ChatRequest) -> ChatResponse:
    """同步问答接口（供程序调用与后续离线评测使用）."""
    t_total = time.perf_counter()
    settings = get_settings()

    (
        citations,
        retrieval_ms,
        pipeline_label,
        min_threshold,
        cache_hit,
        trace_steps,
        direct_reply,
    ) = await _dispatch_retrieval(req)

    # 闲聊路由直接返回引导回复（0 检索、0 Token 消耗）
    if direct_reply is not None:
        return ChatResponse(
            answer=direct_reply,
            citations=[],
            retrieval_ms=retrieval_ms,
            generation_ms=0.0,
            total_ms=round((time.perf_counter() - t_total) * 1000, 1),
            model="router-fast-exit",
            pipeline=pipeline_label,
            cache_hit=False,
            trace=trace_steps,
        )

    guard = _check_refusal_or_config(citations, min_threshold)
    if guard is not None:
        answer_text, warning = guard
        return ChatResponse(
            answer=answer_text,
            citations=citations,
            retrieval_ms=retrieval_ms,
            generation_ms=0.0,
            total_ms=round((time.perf_counter() - t_total) * 1000, 1),
            model=settings.deepseek_model,
            pipeline=pipeline_label,
            cache_hit=cache_hit,
            trace=trace_steps,
            warning=warning,
        )

    t_gen = time.perf_counter()
    client = _get_llm_client()
    completion = await client.chat.completions.create(
        model=settings.deepseek_model,
        messages=_build_messages(req.question, citations),
        temperature=settings.llm_temperature,
        max_tokens=settings.llm_max_tokens,
    )
    answer_text = completion.choices[0].message.content or ""
    generation_ms = round((time.perf_counter() - t_gen) * 1000, 1)

    return ChatResponse(
        answer=answer_text,
        citations=citations,
        retrieval_ms=retrieval_ms,
        generation_ms=generation_ms,
        total_ms=round((time.perf_counter() - t_total) * 1000, 1),
        model=settings.deepseek_model,
        pipeline=pipeline_label,
        cache_hit=cache_hit,
        trace=trace_steps,
    )


async def answer_stream(req: ChatRequest) -> AsyncGenerator[str, None]:
    """SSE 流式问答生成器：先推送检索出处，再逐 Token 推送大模型回答."""
    t_total = time.perf_counter()
    settings = get_settings()

    (
        citations,
        retrieval_ms,
        pipeline_label,
        min_threshold,
        cache_hit,
        trace_steps,
        direct_reply,
    ) = await _dispatch_retrieval(req)

    # 1. 先推送检索追踪与引用出处事件（让前端右侧面板秒级渲染）
    retrieval_event = {
        "type": "retrieval",
        "citations": [c.model_dump() for c in citations],
        "retrieval_ms": retrieval_ms,
        "pipeline": pipeline_label,
        "cache_hit": cache_hit,
        "threshold": min_threshold,
        "trace": trace_steps,
        "model": "router-fast-exit" if direct_reply is not None else settings.deepseek_model,
    }
    yield f"data: {json.dumps(retrieval_event, ensure_ascii=False)}\n\n"

    # 1.5 闲聊路由直接流式返回引导回复，无需调用大模型
    if direct_reply is not None:
        yield f"data: {json.dumps({'type': 'token', 'content': direct_reply}, ensure_ascii=False)}\n\n"
        done_event = {
            "type": "done",
            "generation_ms": 0.0,
            "total_ms": round((time.perf_counter() - t_total) * 1000, 1),
        }
        yield f"data: {json.dumps(done_event, ensure_ascii=False)}\n\n"
        return

    # 2. 检查拒答护栏或密钥配置
    guard = _check_refusal_or_config(citations, min_threshold)
    if guard is not None:
        answer_text, warning = guard
        yield f"data: {json.dumps({'type': 'token', 'content': answer_text}, ensure_ascii=False)}\n\n"
        done_event = {
            "type": "done",
            "generation_ms": 0.0,
            "total_ms": round((time.perf_counter() - t_total) * 1000, 1),
            "warning": warning,
        }
        yield f"data: {json.dumps(done_event, ensure_ascii=False)}\n\n"
        return

    # 3. 流式调用 DeepSeek
    t_gen = time.perf_counter()
    try:
        client = _get_llm_client()
        stream = await client.chat.completions.create(
            model=settings.deepseek_model,
            messages=_build_messages(req.question, citations),
            temperature=settings.llm_temperature,
            max_tokens=settings.llm_max_tokens,
            stream=True,
        )
        async for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            if delta and delta.content:
                yield f"data: {json.dumps({'type': 'token', 'content': delta.content}, ensure_ascii=False)}\n\n"

        generation_ms = round((time.perf_counter() - t_gen) * 1000, 1)
        done_event = {
            "type": "done",
            "generation_ms": generation_ms,
            "total_ms": round((time.perf_counter() - t_total) * 1000, 1),
        }
        yield f"data: {json.dumps(done_event, ensure_ascii=False)}\n\n"
    except Exception as exc:
        err_event = {
            "type": "error",
            "message": f"调用大模型接口失败：{exc}",
        }
        yield f"data: {json.dumps(err_event, ensure_ascii=False)}\n\n"
