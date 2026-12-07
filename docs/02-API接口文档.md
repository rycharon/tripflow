# TripFlow API 接口文档

> v2.0 · FastAPI REST/JSON · 本地服务 `http://127.0.0.1:8000`

浏览器提交用户消息与确认决定。后端保存已提交行程、待处理请求和工具调用记录，并向前端返回当前快照。

## 1. 端点

在服务根路径打开演示页。页面与 API 同源。

| 方法与路径 | 请求 | 成功响应 |
| --- | --- | --- |
| `GET /api/health` | 无 | `200`，包含 `status`、`data_mode`（`live` 或 `fixture`）和 `model_mode`（`live` 或 `scripted`） |
| `GET /api/demo` | 无 | `200`，返回示例文案、公开景点位置及可选的浏览器底图配置。 |
| `POST /api/trips` | `message` | `201`，创建会话并执行初次规划。返回会话快照。 |
| `GET /api/trips/{thread_id}/state` | 无 | `200`，读取最新会话快照，可用于刷新及确认前回看。 |
| `POST /api/trips/{thread_id}/replan` | `message`、`expected_version` | `200`，执行用户触发的单日重排。返回会话快照。 |
| `POST /api/trips/{thread_id}/resume` | `run_id`、`request_id`、`expected_version`、`response` | `200`，响应本次运行的追问或确认。返回会话快照。 |

首版请求执行至提交、暂停或结束，再返回 JSON。页面上的模拟按钮和聊天入口调用同一个重排端点。

## 2. 会话快照

| 字段 | 说明 |
| --- | --- |
| `thread_id` | 后端生成的会话 ID，浏览器刷新后用其取回快照。 |
| `version` | 已提交行程版本，首次提交前为 `0`。首次规划和每次重排提交成功时加一。 |
| `data_mode`、`model_mode` | 当前会话的数据模式与模型执行模式。 |
| `trip` | 已提交行程。首次提交前为 `null`。 |
| `run` | 最近一次规划或重排的运行结果，包括草案、待处理请求和执行记录。 |

### 已提交行程 `trip`

- `intent` 包含 `destination`、`start_date`、`days`、`lodging`、`transport_mode`、`must_visit_poi_ids`、`preferences`、`pace` 和可选的 `budget_limit`。`lodging` 包含 `name`、`lng` 和 `lat`。`transport_mode` 首版为 `driving`。日期用 `YYYY-MM-DD`，以目的地当地日期解释。
- `days` 按日期排列。每天包含 `day_index`（从 1 开始）、`date`、`constraints`、`stops`、`total_commute_min` 和 `estimated_cost`。`constraints` 记录当天生效的规则，如 `return_by` 和 `indoor_only`。停靠点包含 `poi_id`、`name`、`lng`、`lat`、`arrival_time`、`visit_start_time`、`departure_time`、`commute_from_prev_min` 和 `sources`。当日时间用当地 `HH:mm`。通勤总计包括返程。
- `budget` 包含 `limit`、`items`、`known_total`、`estimated_total`、`missing_items`、`known_over_limit` 和 `needs_confirmation`。金额单位为人民币元，JSON 用十进制字符串表示金额。`items` 列出当前预算范围内用户提供的费用。`estimated_total` 表示估算项小计，与已知金额分别展示。有估算、待补项或费用范围不明时，`needs_confirmation` 为 `true`。仅当已知费用已超出适用的预算上限时，设 `known_over_limit` 为 `true`。

### 运行结果 `run`

| 字段 | 说明 |
| --- | --- |
| `run_id`、`kind` | 运行 ID 和类型。类型为 `plan` 或 `replan`。 |
| `status` | `running`、`completed`、`needs_clarification`、`awaiting_confirmation`、`no_feasible_plan`、`cancelled` 或 `upstream_unavailable`。 |
| `disruption` | 重排触发事件，解析后记录 `type`（`rain` 或 `closure`）、`affected_day`。闭馆事件还记录目标 `target_poi_id`。输入未解析完成时可为 `null`。 |
| `requested_constraints` | 从重排消息中提取的目标日约束，可包含 `return_by`（`HH:mm`）、`indoor_only`（全天只安排室内）及 `replacement_indoor_only`（新加入的替代点须为室内）。缺少具体时间时追问，补充后将规则连同草案保存。 |
| `proposal` | 可展示的方案差异，含 `before_day`、`after_day`、`budget_after` 和 `removed_must_visit_ids`。未生成草案时为 `null`。 |
| `pending` | 等待用户处理的请求。含 `request_id`、`type`（`clarification` 或 `confirmation`）及 `message`。其余状态为 `null`。 |
| `issues` | 问题列表，每项含 `code` 和可展示的 `message`。无解时给出具体冲突，上游不可用时指出缺少的数据。 |
| `trace` | 按顺序记录本次运行步骤。单条含 `step`、`kind`、`status`、`duration_ms` 和 `summary`。有工具调用时增加 `tool_name`。 |

`completed` 表示已提交。读快照时，`running` 表示工作流还在执行或等待恢复中断的执行步骤。本次尚未提交时，前端以 `trip` 展示上次提交的结果，根据 `run` 标出受影响的日期、草案与待确认原因。业务无解和上游数据不可用可通过会话快照读取。

## 3. 请求示例

以下请求和运行 ID 用于固定演示，测试数据的开放窗口使指定必去景点排在第 2 天。

### 创建行程

```json
{
  "message": "2027年1月16日到18日南京玩三天，住宿选演示数据里的新街口酒店，喜欢历史，南京博物院必去，节奏轻松，预算1200元"
}
```

消息需要能解析出具体行程日期和住宿锚点。只有月日而年份受上下文影响，或住宿只能定位到多个候选时，返回 `needs_clarification` 并给出明确追问。

### 报告闭馆

```json
{
  "message": "第2天的南京博物院临时闭馆了，帮我找个顺路的室内景点",
  "expected_version": 1
}
```

确认景点属于目标日后执行重排。如果必须替换该必去点且存在合规草案，返回 `awaiting_confirmation`，`version` 仍为 `1`。确认授权绑定到当前草案中的 `removed_must_visit_ids`。提交时将批准移除的 ID 从原必去集合中移除，替代景点作为普通停靠点加入当日日程。

暂停时的快照示例节选如下。`proposal` 保存替换前后的当日详情，`trip` 保留当前已提交的完整行程。

```json
{
  "thread_id": "trip_nanjing_01",
  "version": 1,
  "data_mode": "fixture",
  "model_mode": "scripted",
  "run": {
    "run_id": "run_replan_01",
    "kind": "replan",
    "status": "awaiting_confirmation",
    "pending": {
      "request_id": "request_confirm_01",
      "type": "confirmation",
      "message": "第2天的必去景点临时闭馆。是否接受草案中的室内替代？"
    }
  }
}
```

### 接受替换

```json
{
  "run_id": "run_replan_01",
  "request_id": "request_confirm_01",
  "expected_version": 1,
  "response": {"action": "approve"}
}
```

确认请求接受 `approve` 或 `reject`。追问请求接受 `{"action":"answer","text":"我说的是第2天上午。"}` 或 `{"action":"cancel"}`。后端在同一会话恢复本次运行并校验补充信息。如仍需追问，生成新的 `request_id`。本例成功提交后返回 `completed` 与 `version: 2`。拒绝或取消时返回 `cancelled` 并结束待处理状态。若已解析出闭馆事件，仍展示受影响的日程。过期版本和已消费的请求在恢复前返回 `409`。同意后若草案复核失败，本次确认已消费，返回 `200` 与 `no_feasible_plan` 或 `upstream_unavailable`，已提交行程版本保持不变。

## 4. 请求校验

| HTTP 状态码 | 错误码 | 场景 |
| --- | --- | --- |
| `404` | `THREAD_NOT_FOUND` | 会话不存在。 |
| `409` | `STATE_CONFLICT` | 版本过期、会话正在写入、在首次提交前发起重排、已有待处理请求时发起新重排，或尝试恢复的运行和请求 ID 不匹配。前端刷新快照后再操作。 |
| `422` | `VALIDATION_ERROR` | 请求结构无效、操作与请求类型不符，或给定日期及景点与当前行程不匹配。 |
| `500` | `INTERNAL_ERROR` | 非预期的服务执行异常。 |

已消费的请求再次提交时按状态冲突处理，避免重复应用同一草案。非预期的服务错误返回结构化 `{ "error": { "code": "...", "message": "..." } }`。

内部高德工具绑定及数据处理参见 [技术路线](03-技术路线文档.md#3-数据与工具)。
