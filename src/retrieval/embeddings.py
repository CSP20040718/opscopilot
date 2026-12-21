"""向量嵌入模块：封装智源 BGE 中文向量模型（单例懒加载 + 归一化）."""

from functools import lru_cache
from src.config import get_settings

# 确保在导入 sentence_transformers / huggingface_hub 前生效国内镜像配置
get_settings()

from sentence_transformers import SentenceTransformer

# BGE 中文检索官方推荐查询前缀（仅用于 Query，入库文档不加）
BGE_ZH_QUERY_INSTRUCTION = "为这个句子生成表示以用于检索相关文章："


class EmbeddingService:
    def __init__(self, model_name: str, device: str = "cpu") -> None:
        self.model_name = model_name
        self.device = device
        self._model = SentenceTransformer(model_name, device=device)
        self.dimension = self._model.get_embedding_dimension()

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """批量将文档块编码为归一化向量（用于离线入库）."""
        if not texts:
            return []
        vectors = self._model.encode(
            texts,
            batch_size=32,
            normalize_embeddings=True,
            show_progress_bar=False,
        )
        return vectors.tolist()

    def embed_query(self, query: str) -> list[float]:
        """将用户提问编码为归一化向量（BGE 中文模型自动加官方检索指令前缀）."""
        text = query
        if "bge" in self.model_name.lower() and "zh" in self.model_name.lower():
            text = f"{BGE_ZH_QUERY_INSTRUCTION}{query}"
        vector = self._model.encode(
            text,
            normalize_embeddings=True,
            show_progress_bar=False,
        )
        return vector.tolist()


@lru_cache(maxsize=1)
def get_embedding_service() -> EmbeddingService:
    settings = get_settings()
    return EmbeddingService(
        model_name=settings.embedding_model,
        device=settings.embedding_device,
    )
