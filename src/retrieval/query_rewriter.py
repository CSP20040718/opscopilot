"""V3 CRAG Query 改写器：当首次检索相关度偏低时，将口语化/模糊提问改写为标准运维检索词."""

from typing import Optional

from openai import AsyncOpenAI

from src.config import get_settings

_REWRITE_SYSTEM_PROMPT = """你是 OpsCopilot 的运维知识库检索词改写专家（CRAG Query Rewriter）。
你的任务是把工程师口语化、表述模糊或夹杂错别字的提问，改写为一条**简短、精准、包含标准技术术语和报错关键词**的运维知识库检索语句。

严格遵守以下规则：
1. 只输出改写后的一行检索语句，不要输出任何解释、前缀、引号或编号。
2. 覆盖可能对应的标准组件名与报错术语（例如：“查不到表” -> “MySQL SQLSTATE 42S02 Table doesn't exist 表不存在 发版排查”；“内存爆了能不能线上 dump” -> “JVM OOM OutOfMemoryError jmap -dump:live 高危操作 替代方案”；“大 key 卡死怎么删” -> “Redis BigKey 阻塞 禁止直接 DEL UNLINK 安全删除”）。
3. 严禁强行关联无关技术词！如果原问题明显与 IT / 运维 / 数据库 / 中间件 / Java 无关（例如问节日福利、天气、八卦、月饼等），请原封不动返回原问题。
4. 尽量不要与【已尝试过的检索词】重复，换一个更贴近 SOP 章节标题的检索角度。"""


def _fallback_expand(question: str) -> str:
    """无 API Key 或网络超时时的本地兜底改写（保证离线测试不崩溃）."""
    q = question.strip()
    q_lower = q.lower()
    hints: list[str] = []
    if any(k in q_lower for k in ["查不到表", "表没了", "找不到表"]):
        hints.append("MySQL SQLSTATE 42S02 Table doesn't exist 表不存在 排查")
    if any(k in q_lower for k in ["大key", "超大key", "大 key", "卡死", "删不掉"]):
        hints.append("Redis BigKey 阻塞 DEL UNLINK 安全治理")
    if any(k in q_lower for k in ["内存爆", "内存溢出", "dump", "卡顿"]):
        hints.append("JVM OOM OutOfMemoryError Full GC jmap 高危操作")
    if any(k in q_lower for k in ["发不出去", "路由", "积压", "消费不了"]):
        hints.append("RocketMQ MQClientException No route info 消息积压 排查")
    if any(k in q_lower for k in ["锁住", "死锁", "转圈", "卡住"]):
        hints.append("MySQL Deadlock 1213 死锁 InnoDB 锁等待 排查")

    if hints:
        return f"{q} {' '.join(hints)}"
    return q


async def rewrite_query_for_ops(
    original_query: str,
    attempt: int = 1,
    previous_queries: Optional[list[str]] = None,
) -> str:
    """调用 DeepSeek 对低分提问做 CRAG Query 改写；异常时自动降级到本地规则扩展."""
    settings = get_settings()
    prev_list = previous_queries or []

    if not settings.has_valid_api_key:
        return _fallback_expand(original_query)

    prev_text = "\n".join(f"- {q}" for q in prev_list) if prev_list else "无"
    user_prompt = (
        f"【原始提问】\n{original_query}\n\n"
        f"【已尝试过的检索词（第 {attempt} 次重试）】\n{prev_text}\n\n"
        f"请输出一条更精准的运维知识库检索词（若非 IT 运维问题请原样返回）："
    )

    try:
        client = AsyncOpenAI(
            api_key=settings.deepseek_api_key,
            base_url=settings.deepseek_base_url,
            timeout=12.0,
        )
        completion = await client.chat.completions.create(
            model=settings.deepseek_model,
            messages=[
                {"role": "system", "content": _REWRITE_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.2,
            max_tokens=120,
        )
        rewritten = (completion.choices[0].message.content or "").strip()
        # 去掉模型偶尔带上的首尾引号或换行
        rewritten = rewritten.splitlines()[0].strip().strip('"').strip("'")
        return rewritten or original_query
    except Exception:
        return _fallback_expand(original_query)
