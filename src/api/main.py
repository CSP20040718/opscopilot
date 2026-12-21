"""FastAPI 主服务入口（类比 Spring Boot 的 @RestController 层）."""

from contextlib import asynccontextmanager
from pathlib import Path
import shutil

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse

from src.config import PROJECT_ROOT, get_settings
from src.generation.rag_service import (
    _check_refusal_or_config,
    _dispatch_retrieval,
    answer_stream,
    answer_sync,
    ingest_all_documents,
    ingest_single_file,
)
from src.ingestion.loader import load_knowledge_base
from src.retrieval.hybrid_retriever import get_bm25_store
from src.retrieval.parent_store import get_parent_store
from src.retrieval.vector_store import get_vector_store
from src.schemas import ChatRequest, ChatResponse, DocumentInfo, IngestResponse


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """应用启动生命周期：若任一索引库为空且知识库有文档，自动触发全量入库同步."""
    settings = get_settings()
    store = get_vector_store()
    parent_store = get_parent_store()
    bm25_store = get_bm25_store()
    if (
        store.count() == 0 or parent_store.count() == 0 or bm25_store.count() == 0
    ) and settings.kb_abs_path.exists():
        ingest_all_documents()
    yield


app = FastAPI(
    title="OpsCopilot — 微服务线上故障排查与运维知识助手",
    version="3.0.0",
    description="基于 FastAPI + Qdrant + BM25 + BGE Reranker + CRAG 自纠错闭环 + DeepSeek 的企业级 RAG 实战项目（V3）",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

WEB_INDEX_PATH = PROJECT_ROOT / "web" / "index.html"


@app.get("/", include_in_schema=False)
async def serve_web_ui():
    if not WEB_INDEX_PATH.exists():
        raise HTTPException(status_code=404, detail="前端页面 web/index.html 不存在")
    return FileResponse(WEB_INDEX_PATH)


@app.get("/api/health")
async def health_check():
    settings = get_settings()
    store = get_vector_store()
    parent_store = get_parent_store()
    bm25_store = get_bm25_store()
    return {
        "status": "ok",
        "version": "V2-Hybrid-Rerank-Parent",
        "collection": settings.collection_name,
        "indexed_chunks": store.count(),
        "indexed_parents": parent_store.count(),
        "indexed_bm25": bm25_store.count(),
        "embedding_model": settings.embedding_model,
        "reranker_model": settings.reranker_model,
        "llm_model": settings.deepseek_model,
        "api_key_configured": settings.has_valid_api_key,
    }


@app.get("/api/documents", response_model=list[DocumentInfo])
async def list_documents():
    settings = get_settings()
    store = get_vector_store()
    raw_docs = load_knowledge_base(settings.kb_abs_path)
    counts = store.chunk_counts_by_source()

    return [
        DocumentInfo(
            filename=d.source,
            service=d.service,
            category=d.category,
            severity=d.severity,
            size_kb=round(d.size_bytes / 1024, 1),
            chunk_count=counts.get(d.source, 0),
        )
        for d in raw_docs
    ]


@app.post("/api/ingest", response_model=IngestResponse)
async def trigger_ingest():
    return ingest_all_documents()


@app.post("/api/upload")
async def upload_document(file: UploadFile = File(...)):
    if not file.filename:
        raise HTTPException(status_code=400, detail="文件名不能为空")

    safe_name = Path(file.filename).name
    suffix = Path(safe_name).suffix.lower()
    if suffix not in {".md", ".markdown", ".txt", ".pdf"}:
        raise HTTPException(status_code=400, detail="仅支持上传 .md / .txt / .pdf 文档")

    settings = get_settings()
    settings.kb_abs_path.mkdir(parents=True, exist_ok=True)
    target_path = settings.kb_abs_path / safe_name

    with target_path.open("wb") as buffer:
        shutil.copyfileobj(file.file, buffer)

    chunk_count = ingest_single_file(target_path)
    return {
        "filename": safe_name,
        "indexed_chunks": chunk_count,
        "message": f"文档 {safe_name} 上传并入库成功（共切分 {chunk_count} 个片段）",
    }


@app.post("/api/chat", response_model=ChatResponse)
async def chat_sync(req: ChatRequest):
    return await answer_sync(req)


@app.post("/api/debug/retrieve")
async def debug_retrieve(req: ChatRequest):
    """纯检索与路由调试接口（不调用大模型生成回答，供离线评测脚本高速跑 V1/V2/V3 对比）."""
    (
        citations,
        retrieval_ms,
        pipeline_label,
        min_threshold,
        cache_hit,
        trace_steps,
        direct_reply,
    ) = await _dispatch_retrieval(req)
    guard = None if direct_reply is not None else _check_refusal_or_config(citations, min_threshold)
    return {
        "pipeline": pipeline_label,
        "retrieval_ms": retrieval_ms,
        "threshold": min_threshold,
        "cache_hit": cache_hit,
        "refused": bool(guard and guard[1] == "low_relevance_refusal"),
        "direct_reply": direct_reply,
        "trace": trace_steps,
        "citations": [c.model_dump() for c in citations],
    }


@app.post("/api/chat/stream")
async def chat_stream(req: ChatRequest):
    return StreamingResponse(
        answer_stream(req),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
