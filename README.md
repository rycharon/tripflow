# TripFlow

TripFlow 是面向南京、苏州两到三日游的多 Agent 旅行规划与动态重排工作台，正式运行全程使用真实大模型、高德服务与 PostgreSQL 16。

主规划 Agent 决定调查顺序，并提出每天的选点与访问顺序；景点与住宿专家通过本地工具与高德外部 MCP 核实证据；Python 确定性校验器按 Agent 给出的顺序和核实通勤耗时推演精确时刻表，并校验闭馆日、开放时间窗、最晚入场、每日活动上限与允许修改范围，绝不替 Agent 选点或重排顺序。LangGraph + PostgreSQL 检查点持久化执行状态，支持追问澄清、住宿选店、人工审批确认与重启恢复。

## 工作流架构

```mermaid
flowchart LR
    Start(["用户输入 / 恢复"]) --> Collect["collect<br/>意图提取 · 长期偏好合并"]
    Collect -->|"缺必填项"| Wait["wait<br/>HITL interrupt()"]
    Collect --> Planner["planner<br/>主 Agent 决策 / 提交顺序草案"]
    Planner -->|"research / weather / travel_times"| Execute["execute<br/>专家 Agent · 本地 @tool · 高德 MCP"]
    Execute -->|"住宿待选"| Wait
    Execute --> Planner
    Planner -->|"ask"| Wait
    Planner -->|"submit (stops: poi_id[])"| Validate["validate<br/>时刻推演 · 约束核验 (最多 2 轮自修)"]
    Validate -->|"冲突反馈"| Planner
    Validate -->|"替换必去点 / 跨日移动"| Wait
    Validate -->|"首版通过 / 免审重排"| Commit["commit<br/>二次复核 · 版本递增落库"]
    Wait -->|"answer / select / approve"| Collect
    Wait -->|"select"| Planner
    Wait -->|"approve"| Commit
```

## 配置与启动

先将 [.env.example](.env.example) 复制为 `.env` 并填写配置（`LLM_*` 与 `AMAP_API_KEY`），然后启动 PostgreSQL 16 + `pgvector`：

```powershell
Copy-Item .env.example .env
docker compose up -d
```

| 配置 | 要求 |
| --- | --- |
| `LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL_ID` | 必填，OpenAI 兼容模型；`LLM_BASE_URL` 为 HTTPS API 根地址 |
| `LLM_ENABLE_THINKING` | 默认为 `0`（关闭思考模式，降低推理延迟与输出截断风险）；`1` 为开启 |
| `AMAP_API_KEY` | 必填，高德 Web/MCP 服务，用于地点、交通和天气 |
| `TRIPFLOW_PG_*` | PostgreSQL 连接信息（默认 `127.0.0.1:5432` / `tripflow`） |
| `TRIPFLOW_CONTEXT_BUDGET` | 每次模型请求的估算总预算，默认 `20000` tokens |
| `TRIPFLOW_CONTEXT_OUTPUT_RESERVE` | 输出预留及模型单次输出上限，默认 `4096` tokens |
| `TRIPFLOW_CONTEXT_RECENT_MESSAGES` | 超预算摘要时保留的近期完整消息数，默认 `6` |
| `TRIPFLOW_DIRECT` | 默认为 `0`，使用进程代理；`1` 为直连上游 |

首次拉取仓库需先按下方「[重建环境](#重建环境)」安装后端依赖并构建前端产物（`npm ci && npm run build`），随后在项目目录启动服务：

```powershell
# Windows PowerShell
.\Start-TripFlow.ps1

# Linux / macOS
.venv/bin/python -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8014
```

打开 [行程工作台](http://127.0.0.1:8014/)。页面示例是按当前日期生成的实时需求模板；点击生成后真实调用模型和高德服务，不返回预设行程。缺少必填配置时服务启动失败；上游不可用时明确报错并保留已提交行程版本。

已核实的景点营业窗口、来源和参考停留时长保存在 PostgreSQL，供校验使用；地点检索、有向通勤矩阵和天气由高德实时查询。资料缺失时触发补查或向用户追问确认。

## 规划与修改机制

- **权责解耦（方案 1B）**：主 Agent 负责调用景点/住宿专家并提交 `{day_index, date, stops: [poi_id]}`；`validate_day` 按真实 `travel_edges` 自动推演 `arrival_time` / `visit_start_time` / `departure_time` / `return_time`，并区分“尚未查询交通（`missing_travel_time`）”与“当前出行方式确认无路线（`route_unavailable`）”。
- **状态门控与有界自修**：基于 `routes_ready` 互斥开放 `get_travel_times` 与 `submit` 并自动清理过期反馈；草案冲突最多反馈给主 Agent 自修 2 轮。
- **统一动态重排**：闭馆、下雨、出发延误和跨日移动共用同一张 6 节点状态图，未受影响日期严格锁定。
- **人工确认与乐观并发**：住宿推荐挂起选店；替换必去点或跨日移动挂起确认（拒绝则无损回滚原版本）；提交前校验 `expected_version` 并对草案做二次确定性复核。

当前工作流版本为 `5`。旧版检查点和历史数据保留，但旧版会话状态不能直接恢复到新版流程，页面遇到 `409` 会提示点击「新建行程」。

## 记忆与上下文预算

- **短期上下文**：`session_messages` 保存唯一权威完整对话记录；检查点保存任务状态与增量摘要进度。每次调用前由 `ContextBuilder` 核算总预算（含工具定义与输出预留），超预算时增量摘要早期消息、折叠历史工具观测，绝不静默丢弃核心行程约束。
- **长期偏好记忆**：仅识别用户原话中带明确长期作用域（如“平时喜欢…”“以后默认…”“忘记我的默认交通偏好”）的 `preferences`、`pace`、`transport_mode`、`lodging_preference` 四项字段，在 PostgreSQL `user_preferences` 表按字段执行 `set` / `delete` 并保存 `source_quote` 原话溯源。
- **需求优先级**：`本轮明确要求 > 当前旅行已确认要求 > 长期用户偏好 > 系统默认值`。首次提交后冻结当次旅行基准，其他会话修改长期偏好不会篡改已提交行程。
- **轻量用户切换**：工作台顶栏提供极简 `user_id` 切换输入框（默认 `default`，预设 `alice` / `bob` 或自定义标识，不含登录鉴权系统），便于直观演示跨会话、跨用户的长期偏好隔离。

## 命令行、测试与 Live 评测

```powershell
# 命令行单次真实规划
.\.venv\Scripts\python.exe -X utf8 -m backend.scripts.plan_trip --message "2026年12月22日起南京玩两天，还没订酒店，喜欢历史，行程轻松"

# 高德实时 MCP 地点与交通探测
.\.venv\Scripts\python.exe -X utf8 -m backend.scripts.probe_amap

# 运行完整 8 场景 Live 端到端评测集（输出 JSON 与 Markdown 报告）
.\.venv\Scripts\python.exe -X utf8 -m backend.eval.runner --suite

# 运行单次真实评测记录
.\.venv\Scripts\python.exe -X utf8 -m backend.eval.runner --message "2026年12月22日起苏州玩两天，住宿待推荐"

# 运行离线回归测试集（显式注入测试替身，不消耗外部计费接口）
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s backend/tests -v
```

最新 `tripflow-live-eval-v5` 实测基线（`qwen3.8-flash`，`enable_thinking=False`，详见 [live-eval-suite.md](backend/eval/results/live-eval-suite.md)）：
- **场景通过率**：`8 / 8 (100.0%)`（覆盖 3 日初版+周一闭馆避让、苏州公交、选店挂起恢复、澄清恢复、暴雨改室内、闭馆替换、跨日移动拒绝回滚、跨会话长期偏好召回）
- **一次校验通过率（`repair_rounds == 0`）**：`13 / 14 (92.9%)`
- **JSON 结构格式失败次数**：`0`（17 轮完整交互）
- **端到端耗时**：Mean `36.2s` / P50 `33.3s` / P95 `81.0s`

测试数据与假客户端仅位于 `backend/tests/` 并由测试显式注入，生产代码与 `backend/eval/` 严禁导入任何离线替身。

## 重建环境

```powershell
py -3.11 -m venv .venv
uv pip install --python .\.venv\Scripts\python.exe -r backend/requirements.txt
Set-Location frontend
npm ci
npm run build
```

[Live 评测报告](backend/eval/results/live-eval-suite.md) · [记忆改造方案](docs/20-记忆机制简化实施方案.md) · [当前技术结构](docs/11-技术栈与代码框架.md) · [全 live 收敛记录](docs/19-全Live运行收敛.md) · [主 Agent 规划重构](docs/18-主Agent规划重构.md)
