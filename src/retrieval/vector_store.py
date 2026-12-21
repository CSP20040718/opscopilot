"""向量数据库封装：基于主流企业级向量库 Qdrant（本地持久化模式，生产零改动切远程集群）."""

import atexit
from collections import Counter
from functools import lru_cache
from typing import Optional

from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    MatchValue,
    PointStruct,
    VectorParams,
)

from src.config import get_settings
from src.schemas import DocumentChunk, RetrievedChunk


class QdrantVectorStore:
    def __init__(self, storage_path: str, collection_name: str) -> None:
        self.storage_path = storage_path
        self.collection_name = collection_name
        self.client = QdrantClient(path=storage_path)

    def ensure_collection(self, vector_dim: int, recreate: bool = False) -> None:
        exists = self.client.collection_exists(self.collection_name)
        if exists and recreate:
            # Windows 本地 Qdrant SQLite 模式下，先清空表内所有点再删集合，避免旧版残留片段复生
            self.client.delete(
                collection_name=self.collection_name,
                points_selector=Filter(must=[]),
            )
            self.client.delete_collection(self.collection_name)
            exists = False
        if not exists:
            self.client.create_collection(
                collection_name=self.collection_name,
                vectors_config=VectorParams(size=vector_dim, distance=Distance.COSINE),
            )

    def upsert_chunks(
        self,
        chunks: list[DocumentChunk],
        vectors: list[list[float]],
        recreate: bool = False,
    ) -> int:
        if not chunks:
            return 0
        vector_dim = len(vectors[0])
        self.ensure_collection(vector_dim=vector_dim, recreate=recreate)

        points = [
            PointStruct(
                id=chunk.chunk_id,
                vector=vec,
                payload={
                    "content": chunk.content,
                    "source": chunk.source,
                    "service": chunk.service,
                    "category": chunk.category,
                    "severity": chunk.severity,
                    "section": chunk.section,
                    "chunk_index": chunk.chunk_index,
                    "parent_id": chunk.parent_id,
                },
            )
            for chunk, vec in zip(chunks, vectors)
        ]

        # 分批写入，避免单次批量过大
        batch_size = 64
        for start in range(0, len(points), batch_size):
            self.client.upsert(
                collection_name=self.collection_name,
                points=points[start : start + batch_size],
            )
        return len(points)

    def delete_by_source(self, source_filename: str) -> None:
        """更新同名文档前先删旧片段，防止重复索引."""
        if not self.client.collection_exists(self.collection_name):
            return
        self.client.delete(
            collection_name=self.collection_name,
            points_selector=Filter(
                must=[
                    FieldCondition(
                        key="source",
                        match=MatchValue(value=source_filename),
                    )
                ]
            ),
        )

    def search(
        self,
        query_vector: list[float],
        top_k: int = 3,
        service_filter: Optional[str] = None,
    ) -> list[RetrievedChunk]:
        """执行向量相似度检索，支持按微服务组件（metadata.service）预过滤."""
        if not self.client.collection_exists(self.collection_name):
            return []

        q_filter = None
        if service_filter and service_filter != "all":
            q_filter = Filter(
                must=[
                    FieldCondition(
                        key="service",
                        match=MatchValue(value=service_filter),
                    )
                ]
            )

        response = self.client.query_points(
            collection_name=self.collection_name,
            query=query_vector,
            query_filter=q_filter,
            limit=top_k,
            with_payload=True,
        )

        results: list[RetrievedChunk] = []
        for pt in response.points:
            payload = pt.payload or {}
            results.append(
                RetrievedChunk(
                    chunk_id=str(pt.id),
                    content=payload.get("content", ""),
                    score=round(float(pt.score), 4),
                    source=payload.get("source", "unknown"),
                    service=payload.get("service", "general"),
                    category=payload.get("category", "sop"),
                    severity=payload.get("severity", "P1"),
                    section=payload.get("section", ""),
                    parent_id=payload.get("parent_id", ""),
                )
            )
        return results

    def count(self) -> int:
        if not self.client.collection_exists(self.collection_name):
            return 0
        return int(self.client.count(self.collection_name).count)

    def chunk_counts_by_source(self) -> dict[str, int]:
        """统计每个源文件对应的分块数量（用于 Web 工作台展示）."""
        if not self.client.collection_exists(self.collection_name):
            return {}
        counts: Counter[str] = Counter()
        offset = None
        while True:
            records, offset = self.client.scroll(
                collection_name=self.collection_name,
                limit=256,
                offset=offset,
                with_payload=["source"],
                with_vectors=False,
            )
            for rec in records:
                src = (rec.payload or {}).get("source")
                if src:
                    counts[src] += 1
            if offset is None:
                break
        return dict(counts)


    def close(self) -> None:
        try:
            self.client.close()
        except Exception:
            pass


@lru_cache(maxsize=1)
def get_vector_store() -> QdrantVectorStore:
    settings = get_settings()
    settings.qdrant_abs_path.mkdir(parents=True, exist_ok=True)
    store = QdrantVectorStore(
        storage_path=str(settings.qdrant_abs_path),
        collection_name=settings.collection_name,
    )
    atexit.register(store.close)
    return store
