"""数据模型定义（类比 Java 中的 DTO / VO 实体类）."""

from typing import Optional
from pydantic import BaseModel, Field


class DocumentChunk(BaseModel):
    chunk_id: str
    content: str
    source: str
    service: str = "general"
    category: str = "sop"
    severity: str = "P1"
    section: str = ""
    chunk_index: int = 0
    parent_id: str = ""


class ParentDocument(BaseModel):
    """完整父章节对象（对应 Markdown 的 ## 二级主题，包含现象+排查+修复+高危警告）."""

    parent_id: str
    content: str
    source: str
    service: str = "general"
    category: str = "sop"
    severity: str = "P1"
    section: str = ""


class RetrievedChunk(BaseModel):
    chunk_id: str
    content: str
    score: float = Field(..., description="余弦相似度得分 (0 到 1)")
    source: str
    service: str
    category: str
    severity: str
    section: str
    parent_id: str = ""


class ChatRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=2000, description="用户提问")
    service_filter: Optional[str] = Field(
        default=None,
        description="按微服务组件过滤（mysql / redis / rocketmq / jvm-spring / postmortem）",
    )
    top_k: Optional[int] = Field(default=None, ge=1, le=10, description="召回片段数量")
    pipeline: str = Field(
        default="v3",
        description="检索管线版本：v1（纯向量）、v2（混合重排+父子回表）或 v3（意图路由+CRAG自纠错闭环）",
    )


class ChatResponse(BaseModel):
    answer: str
    citations: list[RetrievedChunk]
    retrieval_ms: float
    generation_ms: float
    total_ms: float
    model: str
    pipeline: str = "V3-Agentic-CRAG"
    cache_hit: bool = False
    trace: list[str] = Field(default_factory=list, description="V3 路由与自纠错执行轨迹")
    warning: Optional[str] = None


class DocumentInfo(BaseModel):
    filename: str
    service: str
    category: str
    severity: str
    size_kb: float
    chunk_count: int


class IngestResponse(BaseModel):
    files_processed: int
    total_chunks: int
    collection_name: str
    elapsed_ms: float
