"""父文档存储模块（类比 MySQL 主键回表用的聚簇索引表，持久化到 storage/parents.json）."""

from functools import lru_cache
import json
from pathlib import Path
from typing import Optional

from src.config import PROJECT_ROOT
from src.schemas import ParentDocument


class ParentDocumentStore:
    def __init__(self, store_path: Path) -> None:
        self.store_path = store_path
        self._data: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        if self.store_path.exists():
            try:
                self._data = json.loads(self.store_path.read_text(encoding="utf-8"))
            except Exception:
                self._data = {}

    def _save(self) -> None:
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        self.store_path.write_text(
            json.dumps(self._data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def upsert_parents(self, parents: list[ParentDocument], recreate: bool = False) -> int:
        """批量写入完整父章节（recreate=True 时清空重建）."""
        if recreate:
            self._data = {}
        for p in parents:
            self._data[p.parent_id] = p.model_dump()
        self._save()
        return len(parents)

    def delete_by_source(self, source_filename: str) -> None:
        """按源文件删除旧的父章节（上传同名新版 SOP 时先清旧数据）."""
        self._data = {
            pid: item
            for pid, item in self._data.items()
            if item.get("source") != source_filename
        }
        self._save()

    def get_parent(self, parent_id: str) -> Optional[ParentDocument]:
        """按 parent_id 回表取出完整父章节."""
        raw = self._data.get(parent_id)
        return ParentDocument(**raw) if raw else None

    def count(self) -> int:
        return len(self._data)


@lru_cache(maxsize=1)
def get_parent_store() -> ParentDocumentStore:
    return ParentDocumentStore(PROJECT_ROOT / "storage" / "parents.json")
