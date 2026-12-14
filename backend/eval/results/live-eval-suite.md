# TripFlow Live 评测报告

- **生成时间**：`2026-12-14T15:21:57+08:00`
- **协议 / 工作流**：`tripflow-live-eval-v5`（`workflow_version=5`）
- **模型配置**：`qwen3.8-flash`，`enable_thinking=False`，`max_output_tokens=4096`

## 汇总指标

| 指标 | 数值 |
| --- | --- |
| 用例通过率 | 8 / 8 (100.0%) |
| 一次校验通过率 (`repair_rounds == 0`) | 13 / 14 (92.9%) |
| 模型 JSON 格式失败次数 | 0 |
| 动作门控拦截次数 | 2 |
| 端到端耗时 (Mean / P50 / P95) | 36224 ms / 33303 ms / 81049 ms |
| 平均每用例工具调用次数 | 18.75 |
| 平均上下文输入 Tokens / 压缩比 | 4759 / 1.0 |

## 分用例明细

| Case ID | 类别 | 结果 | 耗时 (ms) | 自修轮次 | 格式失败 | 工具调用 | 终态 / 版本 | 失败原因 |
| --- | --- | --- | ---: | ---: | ---: | ---: | --- | --- |
| `nanjing_3d_monday_closure` | initial_plan | PASS | 18660 | 0 | 0 | 10 | `completed` / v1 | - |
| `suzhou_2d_transit` | initial_plan | PASS | 38188 | 0 | 0 | 6 | `completed` / v1 | - |
| `nanjing_lodging_selection` | hitl_selection | PASS | 28913 | 0 | 0 | 29 | `completed` / v1 | - |
| `nanjing_clarification_resume` | hitl_clarification | PASS | 19085 | 0 | 0 | 9 | `completed` / v1 | - |
| `nanjing_rain_replan` | dynamic_replan | PASS | 37693 | 0 | 0 | 42 | `completed` / v2 | - |
| `nanjing_closure_replan` | dynamic_replan | PASS | 37775 | 0 | 0 | 27 | `completed` / v2 | - |
| `nanjing_move_reject_rollback` | hitl_rollback | PASS | 28430 | 2 | 0 | 9 | `cancelled` / v1 | - |
| `cross_session_preference_memory` | memory | PASS | 81049 | 0 | 0 | 18 | `completed` / v1 | - |
