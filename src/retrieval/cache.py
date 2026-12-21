"""检索结果 TTL 缓存（类比 Java 中的 Caffeine / LinkedHashMap + Redis SETEX 过期策略）."""

from collections import OrderedDict
import threading
import time
from typing import Optional

from src.schemas import RetrievedChunk


class RetrievalTTLCache:
    """线程安全的 LRU + TTL 内存检索缓存，文档重建/上传时自动失效."""

    def __init__(self, ttl_seconds: float = 300.0, max_size: int = 256) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_size = max_size
        self._lock = threading.Lock()
        # key -> (expire_monotonic_ts, list[RetrievedChunk])
        self._store: OrderedDict[str, tuple[float, list[RetrievedChunk]]] = OrderedDict()

    @staticmethod
    def _make_key(
        pipeline: str,
        service_filter: Optional[str],
        top_k: int,
        question: str,
    ) -> str:
        norm_q = " ".join(question.strip().lower().split())
        norm_svc = (service_filter or "all").strip().lower()
        return f"{pipeline.lower()}|{norm_svc}|{top_k}|{norm_q}"

    def get(
        self,
        pipeline: str,
        service_filter: Optional[str],
        top_k: int,
        question: str,
    ) -> Optional[list[RetrievedChunk]]:
        key = self._make_key(pipeline, service_filter, top_k, question)
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            expire_at, chunks = entry
            if now >= expire_at:
                del self._store[key]
                return None
            # 命中后移到队尾，维护 LRU 热点顺序
            self._store.move_to_end(key)
            return [c.model_copy() for c in chunks]

    def set(
        self,
        pipeline: str,
        service_filter: Optional[str],
        top_k: int,
        question: str,
        chunks: list[RetrievedChunk],
    ) -> None:
        key = self._make_key(pipeline, service_filter, top_k, question)
        expire_at = time.monotonic() + self.ttl_seconds
        snapshot = [c.model_copy() for c in chunks]
        with self._lock:
            self._store[key] = (expire_at, snapshot)
            self._store.move_to_end(key)
            while len(self._store) > self.max_size:
                self._store.popitem(last=False)

    def clear(self) -> None:
        """知识库更新（全量重建/单文件上传）后清空缓存，防止返回过期 SOP."""
        with self._lock:
            self._store.clear()

    def size(self) -> int:
        with self._lock:
            return len(self._store)


_cache_instance: Optional[RetrievalTTLCache] = None


def get_retrieval_cache() -> RetrievalTTLCache:
    """获取进程内单例检索缓存."""
    global _cache_instance
    if _cache_instance is None:
        _cache_instance = RetrievalTTLCache(ttl_seconds=300.0, max_size=256)
    return _cache_instance
