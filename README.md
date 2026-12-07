# TripFlow

TripFlow 是本地旅游 Agent 工作台。输入旅行需求后生成可检查的行程，遇到天气、闭馆或延误时，可以查看调整草案及其工具调用记录。涉及必去景点或跨日移动的变更先提交确认。

## 打开产品

Windows 环境下，在项目目录执行：

```powershell
.\Start-TripFlow.ps1
```

打开 [行程工作台](http://127.0.0.1:8014/)。默认使用固定地图、固定模型和沙箱交易，整条演示链路无需 Key。可以点「填入南京三日示例」或「填入苏州三日示例」开始。

- 南京和苏州行程支持驾车、步行或公交地铁。选择日期后查看地图、时间轴、预算和排程校验。
- 主界面支持闭馆、跨日移动、延误和天气监控。刷新后可继续确认已保存的草案。
- 出行服务提供住宿、跨城路线、开放时段及公开票价查询，同时给出相应来源与查询入口。
- 沙箱预订支持报价、确认、模拟支付、取消和退款。实时房态、余票与实时价格由供应渠道核实。
- [CopilotKit 界面](http://127.0.0.1:8014/copilot) 通过 AG-UI 使用同一行程会话。

## 本地配置

启动脚本从项目目录读取 `.env`。首次克隆时，可以把 [环境变量模板](.env.example) 复制为 `.env`。同名进程环境变量优先于文件值。编辑后重启服务即可生效。

```powershell
if (-not (Test-Path -LiteralPath .env)) {
    Copy-Item -LiteralPath .env.example -Destination .env
}
```

| 功能 | 配置 |
| --- | --- |
| 免 Key 演示 | 使用默认的 `TRIPFLOW_DATA_MODE=fixture` 和 `TRIPFLOW_MODEL_MODE=scripted`。 |
| 真实模型 | 填 `LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL_ID`，再设 `TRIPFLOW_MODEL_MODE=live`。 |
| 高德地点、通勤和天气 | 填高德 Web 服务 `AMAP_API_KEY`，再设 `TRIPFLOW_DATA_MODE=live`。 |
| 浏览器在线底图 | 填高德 Web JS Key `TRIPFLOW_AMAP_JS_KEY`。用内置代理时填 `TRIPFLOW_AMAP_JS_SECURITY_CODE`，用已有外部代理时填 `TRIPFLOW_AMAP_JS_SERVICE_HOST`。未配置底图时使用点位图。 |

`.env`、本地数据库和依赖目录由 Git 忽略。提交配置调整时更新 `.env.example`，凭据保留在本地 `.env`。

如果重新创建 Python 环境：

```powershell
py -3.11 -m venv .venv
uv pip install --python .\.venv\Scripts\python.exe -r backend/requirements.txt
```

CopilotKit 浏览器包已构建到项目中，启动时无需 Node。需要修改 CopilotKit 源码时，可在 `frontend/copilot` 执行 `npm ci` 和 `npm run build`。

[产品验收记录](docs/10-产品验收记录.md) · [真实模型评测](backend/eval/results/paired-live-product.json)
