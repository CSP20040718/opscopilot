"""文本分块器（V2 升级版）：上下文增强子块 + 父子索引映射（Parent-Child Index）."""

import uuid
from langchain_text_splitters import (
    MarkdownHeaderTextSplitter,
    RecursiveCharacterTextSplitter,
)
from src.ingestion.loader import RawDocument
from src.schemas import DocumentChunk, ParentDocument


# 父块按一级/二级标题切分：每个 ## 主题（含现象+排查+修复+高危警告）作为一个完整父章节
PARENT_HEADERS = [
    ("#", "h1"),
    ("##", "h2"),
]

# 子块在父章节内部继续按三级标题细切，用于高精度检索
CHILD_HEADERS = [
    ("###", "h3"),
]


def build_section_path(header_meta: dict[str, str]) -> str:
    parts = [header_meta[k] for k in ("h1", "h2", "h3") if k in header_meta]
    return " > ".join(parts) if parts else "正文"


def chunk_document_with_parents(
    doc: RawDocument,
    chunk_size: int = 500,
    chunk_overlap: int = 80,
) -> tuple[list[DocumentChunk], list[ParentDocument]]:
    """将单份文档切分为 (上下文增强子块列表, 完整父章节列表)."""
    parent_splitter = MarkdownHeaderTextSplitter(
        headers_to_split_on=PARENT_HEADERS,
        strip_headers=False,
    )
    child_splitter = MarkdownHeaderTextSplitter(
        headers_to_split_on=CHILD_HEADERS,
        strip_headers=False,
    )
    char_splitter = RecursiveCharacterTextSplitter(
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        separators=["\n\n", "\n", "。", "！", "？", "；", " ", ""],
    )

    parent_docs = parent_splitter.split_text(doc.content)
    chunks: list[DocumentChunk] = []
    parents: list[ParentDocument] = []
    chunk_idx = 0

    for p_idx, p_doc in enumerate(parent_docs):
        parent_text = p_doc.page_content.strip()
        if not parent_text:
            continue

        parent_section = build_section_path(p_doc.metadata)
        parent_id = str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"parent::{doc.source}::{p_idx}::{parent_section}",
            )
        )
        parents.append(
            ParentDocument(
                parent_id=parent_id,
                content=parent_text,
                source=doc.source,
                service=doc.service,
                category=doc.category,
                severity=doc.severity,
                section=parent_section,
            )
        )

        # 在当前父章节内部，继续按 ### 和 500 字上限切出精细子块
        h3_docs = child_splitter.split_text(parent_text)
        for h3_doc in h3_docs:
            merged_meta = {**p_doc.metadata, **h3_doc.metadata}
            child_section = build_section_path(merged_meta)
            sub_texts = char_splitter.split_text(h3_doc.page_content)

            for sub in sub_texts:
                body = sub.strip()
                if not body:
                    continue

                # V2 上下文增强：在子块正文顶部拼入 [组件 | 章节路径]，防止脱离父标题后向量语义漂移
                contextual_text = f"[组件: {doc.service} | 章节: {child_section}]\n{body}"

                chunk_id = str(
                    uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        f"{doc.source}::{chunk_idx}::{body[:80]}",
                    )
                )
                chunks.append(
                    DocumentChunk(
                        chunk_id=chunk_id,
                        content=contextual_text,
                        source=doc.source,
                        service=doc.service,
                        category=doc.category,
                        severity=doc.severity,
                        section=child_section,
                        chunk_index=chunk_idx,
                        parent_id=parent_id,
                    )
                )
                chunk_idx += 1

    return chunks, parents


def chunk_documents_with_parents(
    docs: list[RawDocument],
    chunk_size: int = 500,
    chunk_overlap: int = 80,
) -> tuple[list[DocumentChunk], list[ParentDocument]]:
    all_chunks: list[DocumentChunk] = []
    all_parents: list[ParentDocument] = []
    for doc in docs:
        c, p = chunk_document_with_parents(doc, chunk_size=chunk_size, chunk_overlap=chunk_overlap)
        all_chunks.extend(c)
        all_parents.extend(p)
    return all_chunks, all_parents


def chunk_document(
    doc: RawDocument,
    chunk_size: int = 500,
    chunk_overlap: int = 80,
) -> list[DocumentChunk]:
    """兼容旧调用：仅返回子块列表."""
    chunks, _ = chunk_document_with_parents(doc, chunk_size=chunk_size, chunk_overlap=chunk_overlap)
    return chunks


def chunk_documents(
    docs: list[RawDocument],
    chunk_size: int = 500,
    chunk_overlap: int = 80,
) -> list[DocumentChunk]:
    """兼容旧调用：仅返回全部子块列表."""
    chunks, _ = chunk_documents_with_parents(docs, chunk_size=chunk_size, chunk_overlap=chunk_overlap)
    return chunks
