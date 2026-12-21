"""文档加载器：支持 Markdown / TXT / PDF，并自动提取 YAML Frontmatter 业务元数据."""

from dataclasses import dataclass
from pathlib import Path
import re
import pymupdf


@dataclass
class RawDocument:
    content: str
    source: str
    service: str
    category: str
    severity: str
    size_bytes: int


FRONTMATTER_PATTERN = re.compile(r"^---\s*\r?\n(.*?)\r?\n---\s*\r?\n?", re.DOTALL)


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """解析 Markdown 头部元数据块，返回 (元数据字典, 去除头部后的正文)."""
    match = FRONTMATTER_PATTERN.match(text)
    if not match:
        return {}, text

    meta: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip().lower()] = v.strip().strip('"').strip("'")
    body = text[match.end() :]
    return meta, body


def infer_service_from_filename(filename: str) -> str:
    lower = filename.lower()
    if "mysql" in lower:
        return "mysql"
    if "redis" in lower:
        return "redis"
    if "rocketmq" in lower or "mq" in lower:
        return "rocketmq"
    if "jvm" in lower or "spring" in lower:
        return "jvm-spring"
    if "incident" in lower or "postmortem" in lower:
        return "postmortem"
    return "general"


def load_single_file(file_path: Path) -> RawDocument:
    """加载单个 Markdown、TXT 或 PDF 文档并做基础清洗."""
    suffix = file_path.suffix.lower()
    size_bytes = file_path.stat().st_size

    if suffix in {".md", ".markdown", ".txt"}:
        raw_text = file_path.read_text(encoding="utf-8")
        meta, body = parse_frontmatter(raw_text)
    elif suffix == ".pdf":
        pages: list[str] = []
        with pymupdf.open(file_path) as doc:
            for idx, page in enumerate(doc, start=1):
                page_text = page.get_text("text").strip()
                if page_text:
                    pages.append(f"## 第 {idx} 页\n\n{page_text}")
        body = "\n\n".join(pages)
        meta = {}
    else:
        raise ValueError(f"不支持的文件格式: {suffix}（当前支持 .md / .txt / .pdf）")

    # 基础清洗：规整多余连续空行，去除首尾空白
    cleaned_body = re.sub(r"\n{3,}", "\n\n", body).strip()

    return RawDocument(
        content=cleaned_body,
        source=file_path.name,
        service=meta.get("service", infer_service_from_filename(file_path.name)),
        category=meta.get("category", "sop"),
        severity=meta.get("severity", "P1"),
        size_bytes=size_bytes,
    )


def load_knowledge_base(kb_dir: Path) -> list[RawDocument]:
    """扫描知识库目录加载全部支持格式的文档."""
    if not kb_dir.exists():
        return []

    supported = {".md", ".markdown", ".txt", ".pdf"}
    docs: list[RawDocument] = []
    for path in sorted(kb_dir.iterdir()):
        if path.is_file() and path.suffix.lower() in supported:
            docs.append(load_single_file(path))
    return docs
