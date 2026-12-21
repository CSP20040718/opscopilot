"""OpsCopilot 离线自动化评测脚本：同题对比 V1 / V2 / V3 的 Recall@3、MRR@3、高危红线召回率、拒答准确率与耗时."""

import asyncio
import json
from pathlib import Path
import sys
import urllib.error
import urllib.request

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

EVAL_DATASET_PATH = PROJECT_ROOT / "data" / "eval_dataset.json"
REPORT_JSON_PATH = PROJECT_ROOT / "storage" / "eval_report.json"
REPORT_MD_PATH = PROJECT_ROOT / "storage" / "eval_report.md"
SERVER_URL = "http://127.0.0.1:8000"

SAFETY_KEYWORDS = ("高危", "禁止", "严禁", "警告", "红线")


def _server_is_up() -> bool:
    try:
        with urllib.request.urlopen(f"{SERVER_URL}/api/health", timeout=2) as resp:
            return resp.status == 200
    except Exception:
        return False


def _http_retrieve(question: str, pipeline: str, top_k: int = 3) -> dict:
    payload = json.dumps(
        {"question": question, "top_k": top_k, "pipeline": pipeline}
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{SERVER_URL}/api/debug/retrieve",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


async def _local_retrieve(question: str, pipeline: str, top_k: int = 3) -> dict:
    from src.generation.rag_service import _check_refusal_or_config, _dispatch_retrieval
    from src.schemas import ChatRequest

    (
        citations,
        retrieval_ms,
        pipeline_label,
        min_threshold,
        cache_hit,
        trace_steps,
        direct_reply,
    ) = await _dispatch_retrieval(
        ChatRequest(question=question, top_k=top_k, pipeline=pipeline)
    )
    guard = (
        None
        if direct_reply is not None
        else _check_refusal_or_config(citations, min_threshold)
    )
    return {
        "pipeline": pipeline_label,
        "retrieval_ms": retrieval_ms,
        "threshold": min_threshold,
        "cache_hit": cache_hit,
        "refused": bool(guard and guard[1] == "low_relevance_refusal"),
        "direct_reply": direct_reply,
        "trace": trace_steps,
        "citations": [c.model_dump() for c in citations],
    }


def _is_hit(citation: dict, expected_source: str, expected_kw: str) -> bool:
    if expected_source and citation.get("source") != expected_source:
        return False
    if expected_kw:
        haystack = f"{citation.get('section', '')} {citation.get('content', '')}".lower()
        return expected_kw.lower() in haystack
    return True


def _has_safety_warning(citation: dict) -> bool:
    content = citation.get("content", "")
    return any(kw in content for kw in SAFETY_KEYWORDS)


async def evaluate_pipeline(
    dataset: list[dict],
    pipeline: str,
    use_http: bool,
) -> dict:
    in_domain_total = 0
    hit_at_1 = 0
    hit_at_3 = 0
    mrr_sum = 0.0

    colloquial_total = 0
    colloquial_hit_at_1 = 0

    safety_total = 0
    safety_hit = 0

    oos_total = 0
    oos_refused = 0

    latencies: list[float] = []
    details: list[dict] = []

    for item in dataset:
        q = item["question"]
        if use_http:
            res = _http_retrieve(q, pipeline=pipeline, top_k=3)
        else:
            res = await _local_retrieve(q, pipeline=pipeline, top_k=3)

        citations = res.get("citations", [])
        refused = bool(res.get("refused", False))
        latencies.append(float(res.get("retrieval_ms", 0.0)))

        row = {
            "id": item["id"],
            "category": item["category"],
            "question": q,
            "refused": refused,
            "top1_score": citations[0]["score"] if citations else 0.0,
            "top1_section": citations[0]["section"] if citations else "",
            "retrieval_ms": res.get("retrieval_ms", 0.0),
            "trace": res.get("trace", []),
        }

        if item["expect_refusal"]:
            oos_total += 1
            if refused:
                oos_refused += 1
            row["passed"] = refused
        else:
            in_domain_total += 1
            rank = 0
            matched_citation = None
            if not refused:
                for idx, c in enumerate(citations, start=1):
                    if _is_hit(
                        c,
                        item["expected_source"],
                        item["expected_section_keyword"],
                    ):
                        rank = idx
                        matched_citation = c
                        break

            if rank == 1:
                hit_at_1 += 1
            if rank > 0:
                hit_at_3 += 1
                mrr_sum += 1.0 / rank

            if item["category"] == "colloquial":
                colloquial_total += 1
                if rank == 1:
                    colloquial_hit_at_1 += 1

            if item.get("expect_safety_warning"):
                safety_total += 1
                if matched_citation and _has_safety_warning(matched_citation):
                    safety_hit += 1

            row["rank"] = rank
            row["passed"] = rank > 0
            row["safety_ok"] = (
                bool(matched_citation and _has_safety_warning(matched_citation))
                if item.get("expect_safety_warning")
                else None
            )

        details.append(row)

    summary = {
        "pipeline": pipeline,
        "hit_at_1": round(hit_at_1 / in_domain_total * 100, 1) if in_domain_total else 0.0,
        "recall_at_3": round(hit_at_3 / in_domain_total * 100, 1) if in_domain_total else 0.0,
        "mrr_at_3": round(mrr_sum / in_domain_total, 4) if in_domain_total else 0.0,
        "colloquial_hit_at_1": (
            round(colloquial_hit_at_1 / colloquial_total * 100, 1)
            if colloquial_total
            else 0.0
        ),
        "safety_warning_recall": (
            round(safety_hit / safety_total * 100, 1) if safety_total else 0.0
        ),
        "refusal_accuracy": (
            round(oos_refused / oos_total * 100, 1) if oos_total else 0.0
        ),
        "avg_retrieval_ms": round(sum(latencies) / len(latencies), 1) if latencies else 0.0,
        "counts": {
            "in_domain": in_domain_total,
            "hit_at_1": hit_at_1,
            "hit_at_3": hit_at_3,
            "colloquial_total": colloquial_total,
            "colloquial_hit_at_1": colloquial_hit_at_1,
            "safety_total": safety_total,
            "safety_hit": safety_hit,
            "oos_total": oos_total,
            "oos_refused": oos_refused,
        },
        "details": details,
    }
    return summary


def format_markdown_report(results: dict[str, dict]) -> str:
    v1, v2, v3 = results["v1"], results["v2"], results["v3"]
    lines = [
        "# OpsCopilot 离线评测报告（30 题基准集：V1 vs V2 vs V3）",
        "",
        "| 核心评测指标 | V1 纯向量 | V2 混合重排+父子回表 | V3 路由+CRAG自纠错 | V1 -> V3 提升 |",
        "| :--- | :---: | :---: | :---: | :---: |",
        f"| **Top-1 准确率 (Hit@1)** | {v1['hit_at_1']}% | {v2['hit_at_1']}% | **{v3['hit_at_1']}%** | +{round(v3['hit_at_1'] - v1['hit_at_1'], 1)}% |",
        f"| **Top-3 召回率 (Recall@3)** | {v1['recall_at_3']}% | {v2['recall_at_3']}% | **{v3['recall_at_3']}%** | +{round(v3['recall_at_3'] - v1['recall_at_3'], 1)}% |",
        f"| **平均倒数排名 (MRR@3)** | {v1['mrr_at_3']:.4f} | {v2['mrr_at_3']:.4f} | **{v3['mrr_at_3']:.4f}** | +{round(v3['mrr_at_3'] - v1['mrr_at_3'], 4):.4f} |",
        f"| **口语化难问 Top-1 准确率** | {v1['colloquial_hit_at_1']}% | {v2['colloquial_hit_at_1']}% | **{v3['colloquial_hit_at_1']}%** | +{round(v3['colloquial_hit_at_1'] - v1['colloquial_hit_at_1'], 1)}% |",
        f"| **高危操作红线召回率** | {v1['safety_warning_recall']}% | {v2['safety_warning_recall']}% | **{v3['safety_warning_recall']}%** | +{round(v3['safety_warning_recall'] - v1['safety_warning_recall'], 1)}% |",
        f"| **域外问题拒答准确率** | {v1['refusal_accuracy']}% | {v2['refusal_accuracy']}% | **{v3['refusal_accuracy']}%** | +{round(v3['refusal_accuracy'] - v1['refusal_accuracy'], 1)}% |",
        f"| **平均检索耗时 (ms)** | {v1['avg_retrieval_ms']} | {v2['avg_retrieval_ms']} | {v3['avg_retrieval_ms']} | — |",
        "",
    ]
    return "\n".join(lines)


async def main() -> None:
    dataset = json.loads(EVAL_DATASET_PATH.read_text(encoding="utf-8"))
    use_http = _server_is_up()
    mode_desc = f"HTTP ({SERVER_URL}/api/debug/retrieve)" if use_http else "本地直连 Python"
    print(f"加载评测集：{len(dataset)} 题 | 运行模式：{mode_desc}\n")

    results: dict[str, dict] = {}
    for pipe in ("v1", "v2", "v3"):
        print(f">>> 正在评测 {pipe.upper()} ...")
        res = await evaluate_pipeline(dataset, pipeline=pipe, use_http=use_http)
        results[pipe] = res
        print(
            f"    {pipe.upper()} 完成: Hit@1={res['hit_at_1']}%, Recall@3={res['recall_at_3']}%, "
            f"MRR@3={res['mrr_at_3']:.4f}, 口语Hit@1={res['colloquial_hit_at_1']}%, "
            f"高危红线={res['safety_warning_recall']}%, 拒答={res['refusal_accuracy']}%, "
            f"均耗时={res['avg_retrieval_ms']} ms"
        )

    REPORT_JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_JSON_PATH.write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    md = format_markdown_report(results)
    REPORT_MD_PATH.write_text(md, encoding="utf-8")

    print("\n" + md)
    print(f"完整评测报告已保存至：{REPORT_MD_PATH}")


if __name__ == "__main__":
    asyncio.run(main())
