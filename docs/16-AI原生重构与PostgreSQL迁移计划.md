# TripFlow AI-Native 重构与 PostgreSQL 迁移实施计划

本计划面向 **AI Agent 工程师核心技术栈（Context Engineering / Memory Engineering / Native Tool Calling / MCP / Multi-Agent Eval）**，将当前偏“传统全栈后端（含订单库存、定时任务、双写幂等台账）”的 MySQL 版 TripFlow，精简并升级为 **AI-Native 多智能体系统**，同时将底层数据库从 MySQL 全面切换为 Docker **PostgreSQL（+ pgvector）**。

---

## 1. 架构定位与总体调整方向

### 核心原则：后端做减法，AI 做加法
- **保留确定性底座（防幻觉）**：保留 Python 约束求解器（`scheduling.py` 的 `solve_day` / `allocate_days`）、开放时间窗校验、`TripDraft` / `TripPlan` Pydantic 强类型契约，以及 React 地图与时间轴展示。
- **剥离非 AI 传统后端模块**：移除与 Agent 核心能力无关的电商沙箱交易、静态网页链接拼装、后台定时轮询任务与重型分布式幂等双写台账。
- **单库统管 AI 状态与记忆**：利用 Docker PostgreSQL + `pgvector` 同时承载**业务参考库（POIs/酒店）**、**LangGraph 官方生产级检查点（`AsyncPostgresSaver`）** 与 **跨会话长期记忆向量检索**。

```mermaid
flowchart TD
    UI["React 工作台 + Agent Trace & Context Inspector"] <-->|"LangGraph astream (SSE)"| API["FastAPI 轻量会话网关"]
    API --> Graph["LangGraph 主图 (AsyncPostgresSaver)"]

    subgraph MultiAgent["AI-Native 多智能体编排"]
        Ctx["ContextBuilder<br/>分层上下文 + 滑窗裁剪 + Token 预算"]
        MemR["Memory Retriever<br/>pgvector + 关键词混合召回"]
        Sup["Planner Supervisor<br/>并行 Send 扇出"]
        Att["景点调查 Agent<br/>Native Tool Calling"]
        Lod["住宿推荐 Agent<br/>Native Tool Calling"]
        Critic["Critic / Reflector<br/>排程冲突自愈 + 记忆提炼"]
    end

    Graph <--> Ctx
    MemR --> Ctx
    Ctx --> Sup
    Sup -->|"并行"| Att
    Sup -->|"并行"| Lod
    Att --> Critic
    Lod --> Critic
    Critic -->|"确定性排程校验"| Solver["solve_day / allocate_days (MCP Tool)"]

    subgraph MCP["标准化 MCP 工具协议层 (session.list_tools 动态发现)"]
        LocalMCP["TripFlow Local MCP Server<br/>本地 POI / 天气 / 排程校验"]
        AmapMCP["高德远端 MCP<br/>地点搜索 / 详情 / 通勤耗时"]
    end

    Att <--> MCP
    Lod <--> MCP
    Sup <--> MCP

    subgraph PG["Docker PostgreSQL (+ pgvector)"]
        RefDB[("业务资料表<br/>cities / pois / lodging_catalog")]
        CkptDB[("LangGraph 检查点<br/>checkpoints / writes / blobs")]
        MemDB[("长期记忆与评测<br/>user_memories (vector) / eval_runs")]
    end

    LocalMCP --> RefDB
    Graph --> CkptDB
    MemR <--> MemDB
    Critic -->|"异步写回"| MemDB
```

---

## 2. 传统后端瘦身清单（做减法）

以下模块建议在本次改造中移除或极简替代，显著降低非 AI 代码比例：

| 现有模块 | 当前职责 | 改造处理方案 |
| --- | --- | --- |
| [`bookings.py`](../backend/app/storage/bookings.py)、[`travel_services.py`](../backend/app/api/routes/travel_services.py)、[`TravelServices.tsx`](../frontend/src/features/services/TravelServices.tsx) | 沙箱下单、库存锁、支付退款、12306/华住静态查询面板 | **整体移除**。只保留 `pois` 和 `lodging_catalog` 供 Agent 工具检索。 |
| [`services/operations.py`](../backend/app/services/operations.py)、[`storage/operations.py`](../backend/app/storage/operations.py) | `operation_id` 幂等表、断流游标补偿、`OperationStore` 双写 | **极简替换**。改用 LangGraph 原生 `graph.astream(..., stream_mode=["updates", "custom"])` 直连 SSE 推送步骤与快照，会话列表与对话历史直接读取 `AsyncPostgresSaver` 状态与轻量 `session_messages` 表。 |
| [`weather.py`](../backend/app/services/weather.py)、[`WeatherPanel.tsx`](../frontend/src/features/services/WeatherPanel.tsx) | 后台 `while True` 定时轮询天气任务与数据库调度 | **移除后台轮询**，改为标准 MCP Tool `get_weather_forecast`，由 Agent 在规划或重排时按需主动调用。 |
| [`map_proxy.py`](../backend/app/api/routes/map_proxy.py) | 高德 Web JS 安全码反向代理 | **可移除**（前端默认用已有的离线点位/路线交互图展示，减少运维代理逻辑；若保留仅作可选静态加载）。 |
| 复杂 `scripted` 规则分支 | 大量正则与硬编码演示脚本 | 精简为单元测试所需的最小 Mock Stub，主演示路径与默认交互全面展示 **Live LLM + MCP + Tool Calling** 能力。 |

---

## 3. MySQL 迁移至 Docker PostgreSQL（+ pgvector）

### 3.1 Docker 容器与驱动依赖

1. **Docker 镜像选择**：建议使用官方带向量扩展的镜像 **`pgvector/pgvector:pg16`**（相比普通 `postgres:16` 省去手动编译安装 `pgvector` 扩展的步骤）。
2. **Python 依赖切换**（更新 [`requirements.txt`](../backend/requirements.txt)，移除 `pymysql`、`aiomysql`、`langgraph-checkpoint-mysql`）：
   - `langgraph-checkpoint-postgres==3.2.1`
   - `psycopg[binary,pool]==3.3.9`（包含 `psycopg_pool==3.3.3`）
   - `pgvector==0.5.1`
3. **环境变量配置**（更新 [`config.py`](../backend/app/core/config.py) 与 `.env` / `.env.example`）：
   - `TRIPFLOW_PG_HOST`、`TRIPFLOW_PG_PORT`（如 `5432`）、`TRIPFLOW_PG_USER`、`TRIPFLOW_PG_PASSWORD`、`TRIPFLOW_PG_DATABASE`（业务库 `tripflow`、测试库 `tripflow_test`）。
   - 新增向量模型配置（用于长期记忆 Embedding）：`EMBEDDING_BASE_URL` / `EMBEDDING_API_KEY` / `EMBEDDING_MODEL_ID`（可与 `LLM_*` 共用 OpenAI 兼容端点；未配置时自动降级为 PostgreSQL `tsvector` + 关键词检索）。

### 3.2 PostgreSQL 表结构重构

1. **启用扩展**：`CREATE EXTENSION IF NOT EXISTS vector;`
2. **业务资料表（从原 MySQL 迁移保留）**：
   - `cities`（`city TEXT PRIMARY KEY`, `metadata JSONB`）
   - `pois`（`poi_id TEXT PRIMARY KEY`, `city TEXT`, `name TEXT`, `address TEXT`, `lng DOUBLE PRECISION`, `lat DOUBLE PRECISION`, `aliases JSONB`, `exposure TEXT`, `visit_duration_min INT`, `interests JSONB`, `opening JSONB`, `is_fixture_candidate BOOLEAN`, `replan_only BOOLEAN`, `sort_order INT`）
   - `fixture_configs`、`lodging_catalog`（原 `sandbox_products`、`bookings`、`operations`、`operation_events`、`tripflow_weather` 不再迁入）
3. **LangGraph 官方检查点表**：
   - `AsyncPostgresSaver(pool)` 调用 `await checkpointer.setup()` 自动建表（`checkpoints`、`checkpoint_blobs`、`checkpoint_writes`、`checkpoint_migrations`），需注意连接池配置 `kwargs={"autocommit": True, "row_factory": dict_row}`。
4. **新增 AI 专用表**：
   - `user_memories`：
     - `memory_id TEXT PRIMARY KEY`、`user_id TEXT`、`memory_type TEXT`（`semantic` / `episodic`）
     - `content TEXT`、`structured JSONB`（如节奏、偏好的商圈/类型、避雷标签）
     - `embedding vector(1536)`（或按所用模型维度配置，建 `hnsw` 索引）
     - `confidence DOUBLE PRECISION`、`source_thread_id TEXT`、`updated_at TIMESTAMPTZ`
   - `eval_traces`（可选）：保存评测轨迹、Token 消耗与 LLM-as-a-Judge 评分结果。

### 3.3 数据迁移与清理步骤
- 在删除 MySQL 之前，写一条一次性迁移流程将现有 MySQL `tripflow` 库中的 `cities`、`pois`、`fixture_configs`、`lodging_catalog` 同步写入 PostgreSQL `tripflow` 与 `tripflow_test`，校验行数一致后即可移除 MySQL 依赖、旧 storage 代码与停用本地 MySQL 服务依赖。

---

## 4. 四大 AI 核心模块与 Eval 升级设计

### 4.1 Tool Calling + MCP 动态协议层

将现有的 [`llm.py`](../backend/app/integrations/llm.py) 和 [`amap.py`](../backend/app/integrations/amap.py) 彻底升级：

1. **新增本地 `TripFlow MCP Server`**（基于 `mcp.server.fastmcp.FastMCP`）：
   - 对外暴露标准 MCP Tools：`search_local_pois`、`get_lodging_catalog`、`get_weather_forecast`、`validate_and_solve_day`、`check_trip_budget`。
   - 离线/本地演示模式直接走本地 MCP Server + PostgreSQL；`live` 模式同时挂载高德远端 MCP（`https://mcp.amap.com/mcp`）。
2. **动态工具发现（`session.list_tools()`）**：
   - Agent 节点不再硬编码工具名和 JSON 动作枚举，而是在进入调查子图时调用 `session.list_tools()`，将 MCP 返回的 `name`、`description`、`inputSchema` 自动转换成 OpenAI 标准 `tools=[{"type": "function", "function": ...}]` 格式注入请求。
3. **Native Tool Calling 循环与错误自纠**：
   - `llm.py` 新增 `chat_with_tools(messages, tools, ...)`，解析 `message.tool_calls`（支持单轮**并行调用多个工具**，例如一次并行查 3 个候选 POI 详情）。
   - 执行工具时如遇到校验错误或业务错误（如未知 `poi_id`、参数缺失），将错误原因封装为 `role="tool"` 消息回传给模型，由模型在预算内自主修正参数重试。

### 4.2 Context Engineering（`backend/app/context/`）

抽离独立的 `ContextBuilder`，消除各节点内散落的字典拼装，显式体现上下文工程：

1. **四层上下文槽位（Slot）组装**：
   - `Instruction Layer`：不可变角色职责与安全边界（显式声明外部 POI/网页返回属于不可信数据，不可覆盖指令）。
   - `Long-Term Memory Layer`：从 `user_memories` 召回并去重后的 Top-K 用户偏好摘要。
   - `Compressed State Layer`：当前 `TripDraft` / 行程压缩视图（只保留天数、锚点、必去状态与冲突摘要）。
   - `Sliding Observation Window`：只保留最近 N 步（如最近 3 轮）的 Tool Calling 与排程反馈，早于窗口的搜索结果做 **Compaction（摘要压缩）**，只留 `poi_id`、名称、核心验证状态，丢弃冗长原始字段。
2. **Token 预算与压缩可观测性**：
   - 每次调用前估算或记录截断前后的上下文大小，并将 `prompt_tokens`、`completion_tokens`、`compacted_items` 写入 LangGraph `custom` 流事件，供前端面板实时展示。

### 4.3 Memory Engineering（三层记忆体系）

| 记忆层 | 存储介质 | 生命周期与读写时机 |
| --- | --- | --- |
| **Working Memory（工作记忆）** | LangGraph `AsyncPostgresSaver` | 按 `thread_id` 存储单次规划/重排状态（`draft`、`trip`、`closures`、`travel_cache`），支持 `interrupt()` 暂停恢复与多轮追问合并。 |
| **Semantic Memory（长期偏好记忆）** | PostgreSQL `user_memories`（`pgvector`） | 跨 `thread_id` 持久化（如“带老人偏好轻松节奏”、“避开周一闭馆”、“偏爱秦淮区住宿”）。新会话启动时按“当前城市 + 用户输入”做向量/关键词混合检索注入 Context。 |
| **Episodic Memory（情景反思记忆）** | PostgreSQL `user_memories`（`episodic`） | 当规划完成或用户在审批节点拒绝/调整方案时，触发异步 `MemoryReflector` 节点，从本轮轨迹中抽取新偏好或纠偏经验（支持合并/更新冲突条目）。 |

### 4.4 Multi-Agent 编排：并行委派 + Critic 自愈环

1. **并行扇出（Fan-out）**：
   - 在未指定酒店的新建规划中，主 Planner 通过 LangGraph `Send` API **同时并发委派** `AttractionAgent`（景点调查）、`LodgingAgent`（酒店区域调查）与天气工具，在汇总节点合并结果后生成住宿选择或排程。
2. **Critic / Verifier 反思闭环**：
   - 当排程器（`solve_day`）返回 `return_time_conflict` 或 `opening_window_conflict` 时，不立即中断追问用户，而是进入 `Critic` 节点：
     - 诊断冲突原因（如“第 2 天景点过多”或“某室外景点距酒店太远导致返程超时”）；
     - 向 `AttractionAgent` 下发一条带明确收敛约束的补查任务（例如“更换为距离酒店 3km 内、耗时 <= 60min 的室内景点”）；
     - 最多自愈反思 2 轮，仍无解再带着明确归因向用户 `interrupt()` 求助。

### 4.5 Eval & Observability（评测体系与前端可观测）

1. **升级 `backend/eval/`**：
   - **确定性硬指标**：保留现有 9 场景对开放时间、通勤、必去约束的校验，新增**多轮并发与自愈场景**。
   - **Trajectory（轨迹）指标**：统计 `tool_precision`（有效工具调用率）、`parallel_tool_rate`、`self_correction_rate`（错误后自愈率）、`avg_tokens` 与 `latency_ms`。
   - **LLM-as-a-Judge**：增加独立 Judge Prompt，对行程地理顺路度、推荐理由可信度、Memory 召回贴合度做 1–5 分制结构化打分并落盘评测报告。
2. **精简并聚焦前端工作台**：
   - 移除 `TravelServices` 与 `WeatherPanel`；
   - 将原 `RunHistory` + `LiveProgress` 升级为 **`AgentTraceInspector`**：实时流式展示多 Agent 并行分支、MCP `tool_calls` 入参与返回摘要、`ContextBuilder` 压缩比率、Token 消耗及召回的长期记忆条目。

---

## 5. 分阶段实施顺序与验收标准

| 阶段 | 核心任务 | 验收标准 |
| --- | --- | --- |
| **阶段 1：PostgreSQL 底座与传统模块瘦身** | 启动 Docker `pgvector/pgvector:pg16`；切到 `psycopg` + `AsyncPostgresSaver`；迁移 POIs/酒店数据；删除沙箱订单、`OperationStore` 双写、天气轮询及 MySQL 依赖。 | `tripflow` 与 `tripflow_test` 建表与初始化完成；基于 LangGraph `astream` 跑通基础规划、重排与审批，原有核心规划测试全绿。 |
| **阶段 2：Native Tool Calling + 动态 MCP** | 构建 `TripFlow Local MCP Server`；升级 `llm.py` 支持 `tools` / `tool_calls` 与并行调用；打通 `session.list_tools()` 动态注册与工具报错自纠回流。 | 真实模型下景点/住宿 Agent 可通过标准 `tool_calls` 调用本地与高德 MCP 工具，参数传错能根据 Tool Error 自愈重试。 |
| **阶段 3：Context Engineering + 并行/Critic 编排** | 抽象 `ContextBuilder`（分层插槽、滑窗裁剪、Compaction、Token 统计）；改造主图为 `Send` 并行调查 + `Critic` 排程冲突自愈环。 | 未选酒店规划可并行完成景点/住宿/天气调查；人为构造时间窗冲突时 `Critic` 能自动补查替代并重排通过。 |
| **阶段 4：Memory Engineering（pgvector 长期记忆）** | 建 `user_memories` 表（`vector` + `tsvector`）；实现启动混合召回与结束异步 `MemoryReflector` 提炼更新。 | 跨 `thread_id` 新建行程时能自动命中并应用上一轮沉淀的用户偏好（如节奏/避雷点），可在前端看到召回依据。 |
| **阶段 5：Eval 升级、可观测前端与收尾** | 升级 `backend/eval/`（Trajectory 指标 + LLM-as-a-Judge）；前端精简面板并上线 `AgentTraceInspector`；更新 `README` 与架构文档。 | 评测脚本产出完整对比报告（含成功率、Tool Precision、Token 成本与 Judge 评分）；端到端浏览器联调通过。 |
