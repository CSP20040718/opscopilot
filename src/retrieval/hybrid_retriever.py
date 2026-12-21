"""混合检索模块（V2）：中文+代码混合分词 BM25 + Qdrant 向量双路召回 + RRF 倒数排名融合."""

from functools import lru_cache
import json
from pathlib import Path
import re
from typing import Optional

import jieba
from rank_bm25 import BM25Okapi

from src.config import PROJECT_ROOT
from src.retrieval.embeddings import get_embedding_service
from src.retrieval.vector_store import get_vector_store
from src.schemas import DocumentChunk, RetrievedChunk

# 过滤纯标点/空白符（保留中文词、英文异常类名、数字报错码如 42s02）
PUNCT_ONLY_PATTERN = re.compile(r"^[\W_]+$", re.UNICODE)


def tokenize_for_bm25(text: str) -> list[str]:
    """针对运维排障场景的中英文混合分词器：同时保留中文语义词与精确报错码/异常类名."""
    raw_tokens = jieba.lcut_for_search(text.lower())
    tokens: list[str] = []
    for tok in raw_tokens:
        tok = tok.strip()
        if not tok or PUNCT_ONLY_PATTERN.match(tok):
            continue
        tokens.append(tok)
    return tokens


class BM25IndexStore:
    """轻量级 BM25 倒排关键词索引（持久化分块原文到 storage/bm25_chunks.json，启动秒级重建）."""

    def __init__(self, store_path: Path) -> None:
        self.store_path = store_path
        self._chunks: list[DocumentChunk] = []
        self._bm25: Optional[BM25Okapi] = None
        self._load_and_build()

    def _load_and_build(self) -> None:
        if not self.store_path.exists():
            return
        try:
            raw_list = json.loads(self.store_path.read_text(encoding="utf-8"))
            self._chunks = [DocumentChunk(**item) for item in raw_list]
            self._rebuild_bm25()
        except Exception:
            self._chunks = []
            self._bm25 = None

    def _save(self) -> None:
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        self.store_path.write_text(
            json.dumps([c.model_dump() for c in self._chunks], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _rebuild_bm25(self) -> None:
        if not self._chunks:
            self._bm25 = None
            return
        corpus = [tokenize_for_bm25(c.content) for c in self._chunks]
        self._bm25 = BM25Okapi(corpus)

    def upsert_chunks(self, chunks: list[DocumentChunk], recreate: bool = False) -> int:
        """全量重建或增量更新 BM25 索引."""
        if recreate:
            self._chunks = list(chunks)
        else:
            existing_map = {c.chunk_id: c for c in self._chunks}
            for c in chunks:
                existing_map[c.chunk_id] = c
            self._chunks = list(existing_map.values())
        self._save()
        self._rebuild_bm25()
        return len(self._chunks)

    def delete_by_source(self, source_filename: str) -> None:
        """上传同名新版 SOP 前先删除旧分块."""
        self._chunks = [c for c in self._chunks if c.source != source_filename]
        self._save()
        self._rebuild_bm25()

    def search(
        self,
        query: str,
        top_k: int = 12,
        service_filter: Optional[str] = None,
    ) -> list[RetrievedChunk]:
        """执行 BM25 关键词检索，支持按微服务组件过滤."""
        if not self._bm25 or not self._chunks:
            return []

        query_tokens = tokenize_for_bm25(query)
        if not query_tokens:
            return []

        scores = self._bm25.get_scores(query_tokens)
        scored_items: list[tuple[float, DocumentChunk]] = []

        for score, chunk in zip(scores, self._chunks):
            if score <= 0:
                continue
            if service_filter and service_filter != "all" and chunk.service != service_filter:
                continue
            scored_items.append((float(score), chunk))

        scored_items.sort(key=lambda x: x[0], reverse=True)

        results: list[RetrievedChunk] = []
        for score, chunk in scored_items[:top_k]:
            results.append(
                RetrievedChunk(
                    chunk_id=chunk.chunk_id,
                    content=chunk.content,
                    score=round(score, 4),
                    source=chunk.source,
                    service=chunk.service,
                    category=chunk.category,
                    severity=chunk.severity,
                    section=chunk.section,
                    parent_id=chunk.parent_id,
                )
            )
        return results

    def count(self) -> int:
        return len(self._chunks)


def reciprocal_rank_fusion(
    dense_results: list[RetrievedChunk],
    bm25_results: list[RetrievedChunk],
    k: int = 60,
    top_n: int = 12,
) -> list[RetrievedChunk]:
    """RRF 倒数排名融合：忽略两路原始分数量纲差异，只按名次累加 1 / (k + rank)."""
    rrf_scores: dict[str, float] = {}
    chunk_map: dict[str, RetrievedChunk] = {}

    for rank, item in enumerate(dense_results, start=1):
        rrf_scores[item.chunk_id] = rrf_scores.get(item.chunk_id, 0.0) + 1.0 / (k + rank)
        chunk_map[item.chunk_id] = item

    for rank, item in enumerate(bm25_results, start=1):
        rrf_scores[item.chunk_id] = rrf_scores.get(item.chunk_id, 0.0) + 1.0 / (k + rank)
        if item.chunk_id not in chunk_map:
            chunk_map[item.chunk_id] = item

    sorted_ids = sorted(rrf_scores.keys(), key=lambda cid: rrf_scores[cid], reverse=True)

    fused: list[RetrievedChunk] = []
    for cid in sorted_ids[:top_n]:
        base = chunk_map[cid]
        fused.append(
            base.model_copy(update={"score": round(rrf_scores[cid], 4)})
        )
    return fused


def hybrid_search(
    query: str,
    top_n: int = 12,
    candidate_k: int = 12,
    service_filter: Optional[str] = None,
) -> list[RetrievedChunk]:
    """执行 V2 双路混合检索：Qdrant 密集向量 + BM25 稀疏关键词 -> RRF 融合."""
    embedder = get_embedding_service()
    query_vec = embedder.embed_query(query)

    dense_results = get_vector_store().search(
        query_vector=query_vec,
        top_k=candidate_k,
        service_filter=service_filter,
    )
    bm25_results = get_bm25_store().search(
        query=query,
        top_k=candidate_k,
        service_filter=service_filter,
    )
    return reciprocal_rank_fusion(
        dense_results=dense_results,
        bm25_results=bm25_results,
        k=60,
        top_n=top_n,
    )


@lru_cache(maxsize=1)
def get_bm25_store() -> BM25IndexStore:
    return BM25IndexStore(PROJECT_ROOT / "storage" / "bm25_chunks.json")
