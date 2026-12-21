"""一键离线入库与检索冒烟验证脚本."""

from pathlib import Path
import sys

# 确保从任意路径执行均可正确导入 src 包
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.generation.rag_service import ingest_all_documents, retrieve_chunks


def main() -> None:
    print("=== [1/2] 开始全量解析、切分并向量化入库 Qdrant ===")
    result = ingest_all_documents()
    print(
        f"入库完成！共处理 {result.files_processed} 份 SOP 文档，"
        f"生成 {result.total_chunks} 个知识分块，集合名: {result.collection_name}，"
        f"耗时: {result.elapsed_ms} ms\n"
    )

    print("=== [2/2] 执行 3 条核心场景检索冒烟验证 ===")
    test_queries = [
        ("MQClientException: No route info of this topic 怎么排查？", None),
        ("Redis BigKey 为什么不能直接 DEL？应该怎么安全删除？", "redis"),
        ("公司今年中秋节发几盒月饼？", None),
    ]
    for query, svc in test_queries:
        hits, ms = retrieve_chunks(query, service_filter=svc, top_k=3)
        print(f"\n[测试问题] {query} (filter={svc}) | 检索耗时 {ms} ms")
        for idx, hit in enumerate(hits, start=1):
            snippet = hit.content.replace("\n", " ")[:90]
            print(f"  Top-{idx} | score={hit.score:.4f} | {hit.source} | {hit.section}")
            print(f"         片段预览: {snippet}...")


if __name__ == "__main__":
    main()
