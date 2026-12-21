"""集中配置管理模块（类比 Spring Boot 的 application.yml + @ConfigurationProperties）."""

import os
from functools import lru_cache
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    # 大模型 API 配置（OpenAI 兼容规范，默认接入 DeepSeek）
    deepseek_api_key: str = "your_deepseek_api_key_here"
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-flash"
    llm_temperature: float = 0.2
    llm_max_tokens: int = 2048

    # Embedding 向量模型 & Reranker 重排模型配置
    hf_endpoint: str = ""
    embedding_model: str = "BAAI/bge-small-zh-v1.5"
    reranker_model: str = "BAAI/bge-reranker-base"
    embedding_device: str = "cpu"

    # 向量库与 RAG 超参数
    qdrant_path: str = "./storage/qdrant"
    knowledge_base_dir: str = "./data/knowledge_base"
    collection_name: str = "opscopilot_sops_v1"
    chunk_size: int = 500
    chunk_overlap: int = 80
    top_k: int = 3
    min_score_threshold: float = 0.45
    rerank_min_score: float = 0.25
    v3_high_confidence_score: float = 0.80
    v3_max_retries: int = 2

    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def qdrant_abs_path(self) -> Path:
        p = Path(self.qdrant_path)
        return p if p.is_absolute() else (PROJECT_ROOT / p).resolve()

    @property
    def kb_abs_path(self) -> Path:
        p = Path(self.knowledge_base_dir)
        return p if p.is_absolute() else (PROJECT_ROOT / p).resolve()

    @property
    def has_valid_api_key(self) -> bool:
        key = (self.deepseek_api_key or "").strip()
        return bool(key) and not key.startswith("your_")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    settings = Settings()
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
    if settings.hf_endpoint:
        os.environ.setdefault("HF_ENDPOINT", settings.hf_endpoint)
    return settings
