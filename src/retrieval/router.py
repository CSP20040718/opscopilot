"""V3 意图路由器：在检索前完成闲聊快速分流与微服务组件自动识别（类比 Spring Cloud Gateway 前置路由过滤器）."""

from dataclasses import dataclass
import re
from typing import Literal, Optional

IntentType = Literal["ops_query", "chitchat"]


@dataclass
class RouteDecision:
    """路由决策结果对象."""

    intent: IntentType
    inferred_service: Optional[str] = None
    reason: str = ""
    direct_reply: Optional[str] = None


# 1. 常见问候/自我介绍类闲聊模式（仅在整句简短且不含技术词时触发，避免误杀正常排障提问）
_CHITCHAT_PATTERNS = [
    r"^(你好|您好|hi|hello|hey|哈喽|嗨|在吗|早上好|下午好|晚上好)[!！。.~？?\s]*$",
    r"^(你是谁|你叫什么|介绍一下你自己|你能做什么|你会什么|怎么用)[？?\s]*$",
    r"^(谢谢|感谢|辛苦了|好的|收到|ok|thanks|thank you)[!！。.\s]*$",
]

# 2. 各微服务组件的高置信度特征词表（用于自动补全 service_filter）
_SERVICE_KEYWORDS: dict[str, list[str]] = {
    "mysql": [
        "mysql",
        "innodb",
        "sqlstate",
        "42s02",
        "1213",
        "deadlock",
        "死锁",
        "慢查询",
        "主从延迟",
        "binlog",
        "hikaricp",
        "连接池打满",
    ],
    "redis": [
        "redis",
        "bigkey",
        "hotkey",
        "缓存击穿",
        "缓存穿透",
        "缓存雪崩",
        "unlink",
        "aof",
        "rdb",
        "哨兵",
        "sentinel",
        "redisson",
    ],
    "rocketmq": [
        "rocketmq",
        "mqclientexception",
        "no route info",
        "namesrv",
        "broker",
        "消息积压",
        "消费积压",
        "死信队列",
        "dlq",
        "毒丸",
        "topic",
        "rebalance",
    ],
    "jvm-spring": [
        "jvm",
        "oom",
        "outofmemoryerror",
        "full gc",
        "fullgc",
        "jmap",
        "jstack",
        "arthas",
        "metaspace",
        "spring cloud",
        "502",
        "504",
        "gateway",
        "网关超时",
        "feign",
        "nacos",
    ],
    "postmortem": [
        "postmortem",
        "复盘",
        "事故案例",
        "p0事故",
        "p0 事故",
        "inc-2026",
    ],
}

_GREETING_REPLY = (
    "你好！我是 **OpsCopilot**（微服务线上故障排查与运维知识助手）。\n\n"
    "你可以直接把线上报错日志或故障现象发给我，例如：\n"
    "- `MQClientException: No route info of this topic 怎么排查？`\n"
    "- `Redis 出现 BigKey 阻塞，为什么不能直接 DEL？`\n"
    "- `发版后 MySQL 报 SQLSTATE 42S02 表不存在怎么排查？`\n"
    "- `JVM OOM 排查能不能在线上直接执行 jmap -dump:live？`\n\n"
    "我会基于内置 SOP 与 P0 事故复盘库，为你定位根因、排查步骤并标出高危操作红线。"
)


def route_query(
    question: str,
    explicit_service_filter: Optional[str] = None,
) -> RouteDecision:
    """分析用户提问的意图与目标微服务组件.

    设计原则：
    1. 若用户已在前端手动勾选了具体组件（如 mysql），严格尊重用户选择，不做覆盖；
    2. 若命中纯闲聊/问候模式，直接返回 chitchat，省去向量化与 Cross-Encoder 精排开销；
    3. 若未手动指定组件，扫描特征词：
       - 仅命中 1 个组件 -> 自动缩小检索范围（提升精度）；
       - 命中 2 个及以上组件（如“Redis 击穿导致 MySQL 雪崩”）-> 保持 None（全库检索，避免漏掉跨组件 P0 复盘！）；
       - 命中 0 个组件（口语化模糊提问或域外问题）-> 保持 None，交给后续混合检索 + CRAG 评估。
    """
    q_clean = question.strip()
    q_lower = q_clean.lower()

    # 1. 闲聊/问候快速分流（0 检索、0 Rerank）
    for pattern in _CHITCHAT_PATTERNS:
        if re.match(pattern, q_lower):
            return RouteDecision(
                intent="chitchat",
                inferred_service=None,
                reason="命中问候/闲聊模式，直出引导回复（跳过检索与精排）",
                direct_reply=_GREETING_REPLY,
            )

    # 2. 用户手动选了组件时，直接尊重
    if explicit_service_filter and explicit_service_filter != "all":
        return RouteDecision(
            intent="ops_query",
            inferred_service=explicit_service_filter,
            reason=f"沿用用户手动指定的组件过滤：{explicit_service_filter}",
        )

    # 3. 自动组件实体识别
    matched_services: list[str] = []
    for svc, keywords in _SERVICE_KEYWORDS.items():
        if any(kw in q_lower for kw in keywords):
            matched_services.append(svc)

    if len(matched_services) == 1:
        svc = matched_services[0]
        return RouteDecision(
            intent="ops_query",
            inferred_service=svc,
            reason=f"自动识别单一故障组件：{svc}",
        )

    if len(matched_services) > 1:
        return RouteDecision(
            intent="ops_query",
            inferred_service=None,
            reason=f"检测到跨组件联动问题 ({', '.join(matched_services)})，保持全库检索以防漏掉 P0 复盘",
        )

    return RouteDecision(
        intent="ops_query",
        inferred_service=None,
        reason="未匹配明确组件关键词，保持全库混合检索",
    )
