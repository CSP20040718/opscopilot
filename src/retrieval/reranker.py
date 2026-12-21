"""重排精排模块（V2）：基于智源 BGE-Rerank Cross-Encoder 对粗排候选逐字精读打分."""

from functools import lru_cache

from src.config import get_settings

# 确保在导入 sentence_transformers / huggingface_hub 前生效配置
get_settings()

from sentence_transformers import CrossEncoder
from src.schemas import RetrievedChunk


class RerankerService:
    """交叉编码器精排服务（全进程单例）：把 [问题, 候选片段] 拼在一起深度交互打分."""

    def __init__(self, model_name: str, device: str = "cpu") -> None:
        self.model_name = model_name
        self.device = device
        # 优先离线加载本地已缓存权重，避免每次启动反复连外网校验超时
        try:
            self._model = CrossEncoder(model_name, device=device, local_files_only=True)
        except Exception:
            self._model = CrossEncoder(model_name, device=device)

    def rerank(
        self,
        query: str,
        candidates: list[RetrievedChunk],
        top_k: int = 3,
    ) -> list[RetrievedChunk]:
        """对 RRF 粗排候选做精排，返回按精排置信度 (0 到 1) 降序排列的 Top-K."""
        if not candidates:
            return []

        # 1. 构造 (问题, 候选原文) 配对列表，让 Cross-Encoder 逐对精读
        #    注：sentence-transformers 对单标签 CrossEncoder 默认已内置 Sigmoid，输出即为 0 到 1 概率
        pairs = [(query, c.content) for c in candidates]
        probs = self._model.predict(pairs, show_progress_bar=False)

        # 2. 用精排置信度替换原来的 RRF 小数分
        reranked: list[RetrievedChunk] = []
        for chunk, prob in zip(candidates, probs):
            score = round(max(0.0, min(1.0, float(prob))), 4)
            reranked.append(chunk.model_copy(update={"score": score}))

        # 3. 按精排分数降序排序，截取前 top_k 条
        reranked.sort(key=lambda item: item.score, reverse=True)
        return reranked[:top_k]


@lru_cache(maxsize=1)
def get_reranker_service() -> RerankerService:
    settings = get_settings()
    return RerankerService(
        model_name=settings.reranker_model,
        device=settings.embedding_device,
    )
