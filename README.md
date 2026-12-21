# OpsCopilot — 微服务线上故障排查与运维知识助手

> 面向 **MySQL / Redis / RocketMQ / JVM / Spring Cloud** 线上故障排查与 P0 事故复盘的企业级 RAG 知识助手，完整实现从 **V1 纯向量基线 → V2 混合重排与父子回表 → V3 意图路由与 CRAG 自纠错闭环** 的三代架构演进，并配套 **30 题自动化离线评测体系** 与 **iOS 26 液态玻璃交互工作台**。

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-SSE%20Streaming-009688?logo=fastapi&logoColor=white)
![Qdrant](https://img.shields.io/badge/VectorDB-Qdrant-DC244C)
![BGE](https://img.shields.io/badge/Embedding%20%26%20Rerank-BGE-blueviolet)
![DeepSeek](https://img.shields.io/badge/LLM-DeepSeek-007AFF)

---

## 一、为什么做这个项目？（真实排障痛点）

传统纯向量 RAG（V1）直接用于微服务线上故障排查时，存在三个致命短板：
1. **不认精确错误码**：对 `MQClientException: No route info`、`SQLSTATE 42S02`、`Error 1213` 等精确报错字符串语义模糊，容易混入无关组件噪音。
2. **固定切片割裂高危红线**：按固定字数硬切会把“故障现象”和后文的“修复步骤 / 高危操作警告（如禁止直接 `DEL` BigKey、禁止线上 `jmap -dump:live`）”切散，导致喂给大模型的上下文缺失关键安全提示（实测 V1 高危红线召回率仅 **8.3%**）。
3. **口语化模糊提问错配组件**：一线研发口语提问（如“导内存文件导致线上机器停顿好几秒”）缺乏专业缩写，单轮检索容易误命中错误组件；而普通问候（如“你好”）也会白跑一轮检索与重排。

---

## 二、V1 → V2 → V3 架构演进

```mermaid
flowchart LR
    U["工程师提问 / 报错日志"] --> R["① 意图路由网关 (router.py)"]
    R -->|纯闲聊/问候| C["0 检索毫秒级引导回复"]
    R -->|运维排障问题| CA{"② LRU + TTL 检索缓存"}
    CA -->|命中| OUT["0 ms 直出 SOP 片段"]
    CA -->|未命中| H["③ 双路混合检索 (BM25 + Qdrant Dense + RRF)"]
    H --> RR["④ Cross-Encoder 精排 (bge-reranker-base)"]
    RR --> PE["⑤ 父子索引回表去重 (parents.json)"]
    PE --> G{"⑥ CRAG 相关性裁判 (score >= 0.80?)"}
    G -->|高置信直通| LLM["DeepSeek SSE 流式生成 + 引用溯源"]
    G -->|低置信且重试 <= 2| RW["DeepSeek Query 改写 + 放宽过滤重试"]
    RW --> H
    G -->|重试后仍 < 0.25| REF["防幻觉安全拒答 (0 LLM Token)"]
```

### 核心工程模块
- **上下文增强切片 + 父子索引回表**（`src/ingestion/chunker.py` / `src/retrieval/parent_store.py`）：按 `# / ##` 构建完整父章节，按 `###` 切分子块并注入 `[组件 | 章节]` 上下文前缀；召回与精排用小块保精度，送入大模型前按 `parent_id` 去重回表补全完整排查步骤与高危红线。
- **双路混合检索 + RRF + Cross-Encoder 精排**（`src/retrieval/hybrid_retriever.py` / `src/retrieval/reranker.py`）：`jieba` 搜索分词 + BM25 精准捕获报错码，与 Qdrant 稠密检索经 RRF（`k=60`）融合后送入本地 `BAAI/bge-reranker-base` 精排。
- **LRU + TTL 热点缓存与主动失效**（`src/retrieval/cache.py`）：线程安全内存缓存（默认 TTL 300s），扛住故障高峰期重复查询（热查 `0 ms`）；全量重建或上传新 SOP 文档时主动 `clear()` 防止脏读。
- **意图路由 + CRAG 自纠错闭环**（`src/retrieval/router.py` / `src/retrieval/query_rewriter.py`）：单组件自动收敛、跨组件联动自动保持全库检索防漏 P0 复盘；低置信提问触发 LLM Query 改写（`max_retries=2`），内置“域外问题不强行编造技术词”约束与早停剪枝。

---

## 三、30 题离线量化评测成绩单（V1 vs V2 vs V3）

内置 30 题评测集 `data/eval_dataset.json`（涵盖 14 道精确报错题 + 7 道口语化难问 + 3 道跨组件 P0 事故复盘题 + 6 道域外防幻觉拒答题），可通过 `python scripts/evaluate.py` 一键复现：

| 核心评测指标 | V1 纯向量 | V2 混合重排 + 父子回表 | V3 路由 + CRAG 自纠错 | V1 → V3 净提升 |
| :--- | :---: | :---: | :---: | :---: |
| **Top-1 准确率 (Hit@1)** | 83.3% | 87.5% | **95.8%** | **+12.5%** |
| **Top-3 召回率 (Recall@3)** | 87.5% | 91.7% | **95.8%** | **+8.3%** |
| **平均倒数排名 (MRR@3)** | 0.8542 | 0.8958 | **0.9583** | **+0.1041** |
| **口语化难问 Top-1 准确率** | 42.9% | 71.4% | **85.7%** | **+42.8%** |
| **高危操作红线召回率** | 8.3% | 83.3% | **91.7%** | **+83.4%** |
| **域外问题拒答准确率** | 100.0% | 100.0% | **100.0%** | **100% 稳守底线** |
| **平均检索耗时（冷查）** | 321.7 ms | 2182.0 ms | 2651.3 ms | 热点缓存命中 **0.0 ms** |

---

## 四、Web 工作台功能亮点

- **iOS 26 液态玻璃三栏布局**（`web/index.html`）：左侧 SOP 文档库管理与热上传、中间流式排障对话、右侧实时检索溯源面板。
- **V1 / V2 / V3 一键同台 A/B 切换**：顶部导航栏可直接切换检索管线，直观对比不同版本的召回得分、耗时与命中片段。
- **可交互引用溯源 + V3 改写轨迹**：点击回答中的 `[1]`、`[2]` 徽章自动定位高亮右侧对应 SOP 原文；V3 模式下实时展示路由决策、缓存命中与 CRAG 改写轨迹。

---

## 五、项目目录结构

```text
opscopilot/
├── data/
│   ├── knowledge_base/          # 内置 5 份 SOP 与 P0 事故复盘（MySQL/Redis/RocketMQ/JVM/Postmortem）
│   └── eval_dataset.json        # 30 题离线评测基准集
├── scripts/
│   ├── ingest.py                # 离线全量重建脚本
│   └── evaluate.py              # V1 / V2 / V3 自动化评测脚本
├── src/
│   ├── api/main.py              # FastAPI 路由入口（SSE 流式问答 / 文档上传 / 调试检索）
│   ├── config.py                # Pydantic BaseSettings 集中配置
│   ├── schemas.py               # 请求 / 响应 / 父子文档数据模型
│   ├── ingestion/
│   │   ├── loader.py            # Markdown / PDF 解析与 YAML 元数据提取
│   │   └── chunker.py           # 上下文增强切片 + 父子分块器
│   ├── retrieval/
│   │   ├── embeddings.py        # BGE-small-zh-v1.5 本地向量服务
│   │   ├── vector_store.py      # Qdrant 本地持久化封装（支持按组件过滤）
│   │   ├── parent_store.py      # 父章节存储与回表查询
│   │   ├── hybrid_retriever.py  # BM25 倒排索引 + RRF 双路融合
│   │   ├── reranker.py          # BGE-reranker-base Cross-Encoder 精排
│   │   ├── cache.py             # 线程安全 LRU + TTL 检索缓存
│   │   ├── router.py            # V3 前置意图路由与组件自动识别
│   │   └── query_rewriter.py    # V3 CRAG LLM Query 改写器
│   └── generation/
│       └── rag_service.py       # RAG 核心编排（V1 / V2 / V3 管线分发 + SSE 生成）
├── web/index.html               # iOS 26 液态玻璃单页工作台
├── .env.example                 # 环境变量配置模板
└── requirements.txt             # Python 依赖清单
```

---

## 六、3 步极速本地启动

### 1. 创建虚拟环境并安装依赖
```bash
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# Linux / macOS:
# source .venv/bin/activate

pip install -r requirements.txt
```

### 2. 配置环境变量
```bash
cp .env.example .env
# 编辑 .env，将 DEEPSEEK_API_KEY 替换为你的真实密钥
```

### 3. 启动服务与运行评测
```bash
# 启动 Web 服务（首次启动将自动完成 Qdrant / 父文档库 / BM25 三库初始化）
uvicorn src.api.main:app --reload --port 8000

# 浏览器访问工作台：http://127.0.0.1:8000
# 运行 30 题 V1 / V2 / V3 离线量化评测：
python scripts/evaluate.py
```

---

## 七、演进路线（Roadmap）

- [x] **V1 基线**：Markdown/PDF 解析 + Qdrant 向量检索 + DeepSeek SSE 流式问答 + 防幻觉拒答
- [x] **V2 检索引擎升级**：上下文增强切片 + 父子索引回表 + BM25/Dense 混合检索 + RRF + BGE Reranker + TTL 缓存
- [x] **V3 Agentic RAG 闭环**：前置意图路由 + CRAG 相关性裁判与 Query 改写重试 + 30 题离线量化评测
- [ ] **Phase 2（开发中）**：基于 **LangGraph** 进化为 Multi-Agent 排障平台，接入实时监控/日志工具、只读 SQL 诊断与高危止血动作人工审批（Human-in-the-Loop, HITL）
