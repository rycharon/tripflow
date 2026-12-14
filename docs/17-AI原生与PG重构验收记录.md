# 17 - AI 原生架构重构与 PostgreSQL 迁移验收记录

本记录对应 [16-AI原生重构与PostgreSQL迁移计划.md](16-AI原生重构与PostgreSQL迁移计划.md) 的 5 阶段落地结果。

## 1. 阶段实施清单

- **阶段 1（PostgreSQL 16 + `pgvector` 与去传统化瘦身）**：
  - 本地 Docker 容器 `tripflow-postgres` 安装 `postgresql-16-pgvector`（`vector 0.8.7`），在 `tripflow` 与 `tripflow_test` 数据库创建扩展并完成 `cities` (2)、`pois` (20)、`fixture_configs` (2)、`lodging_catalog` (4) 从 MySQL 到 PostgreSQL 的全量迁移，随后卸载 `pymysql` / `aiomysql` / `langgraph-checkpoint-mysql` 并删除 `backend/app/storage/mysql.py`。
  - 使用 `AsyncPostgresSaver` + `psycopg_pool` 承载 LangGraph 检查点，替换原 `OperationStore`、订单沙箱、独立天气轮询与高德地图代理路由。
  - `agui.py` 与 `sessions.py` 改为直接基于 LangGraph `graph.astream(..., stream_mode=["updates", "custom"])` 与 `get_stream_writer()` 推送实时事件。
- **阶段 2（MCP + Native Tool Calling）**：
  - 新增 [local_server.py](../backend/app/mcp/local_server.py)，基于 `mcp==2.3.0` (`MCPServer`) 暴露 6 个工具：`search_local_pois`、`get_local_poi_details`、`get_lodging_catalog`、`get_weather_forecast`、`validate_and_solve_day`、`check_trip_budget`。
  - 升级 `ChatJsonClient.chat_with_tools()`，支持并行 `tool_calls` 与 `role="tool"` 错误自修正。
- **阶段 3（Context Engineering + `Send` 并行 + `Critic`）**：
  - 新增 [builder.py](../backend/app/context/builder.py)（4 层上下文 + 滑动窗口摘要压缩 + Token 统计）。
  - 在 [supervision.py](../backend/app/workflows/nodes/supervision.py) 实现 `Send("fanout_attractions")` + `Send("fanout_lodging")`（同步拉取 MCP 天气）-> `merge_research` 并行架构。
  - 新增 [critic.py](../backend/app/workflows/nodes/critic.py)，针对排程冲突执行最多 2 轮自主诊断修正，无法调和时回到人工追问。
- **阶段 4（跨会话长期记忆）**：
  - 新增 [store.py](../backend/app/memory/store.py) 与 [reflector.py](../backend/app/memory/reflector.py)，使用 PostgreSQL `user_memories`（`vector(1536)` HNSW + `tsvector` GIN + 关键词 RRF 混合检索），在会话起点召回、完成或取消时提炼写回。
- **阶段 5（评测、精简前端与文档）**：
  - 升级 `backend/eval/runner.py` 与 `judge.py`，计算 `tool_precision`、`self_correction_rate`、`avg_tokens`、`judge_scores`（1-5 分）并写入 `eval_traces` 表。
  - 删去 `TravelServices.tsx`、`WeatherPanel.tsx`、`LiveProgress.tsx`、`progress.ts`、`RunHistory.tsx` 与旧运维 UI 脚本，统一为 [AgentTraceInspector.tsx](../frontend/src/features/agent-runs/AgentTraceInspector.tsx) 与无轮询 AG-UI `useTripSession.ts`。
