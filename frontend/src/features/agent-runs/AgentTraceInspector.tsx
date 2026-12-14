/**
 * AI-Native Trace Inspector：合并实时运行流进展、终态决策轨迹、上下文压缩与长期记忆观测面板。
 */
import type { LiveTraceItem, Snapshot } from "../../types";

const labels: Record<string, string> = {
  plan: "初次规划", parse: "需求解析", decision: "策略选择", recovery: "继续调查", tool: "工具调用",
  validate: "规则校验", clarification: "补充信息", confirmation: "请求确认", resume: "恢复执行", commit: "提交行程",
  search_nearby: "周边搜索", get_poi_details: "地点详情", get_travel_times: "通勤耗时",
  search_local_pois: "本地景点检索", get_lodging_catalog: "住宿目录", get_weather_forecast: "天气查询",
  delegate: "委派调查", specialist_result: "调查结果", specialist_decision: "专家决策",
  selection: "住宿选择", preference_changes: "偏好修改",
  parallel_dispatch: "并行派发", parallel_merged: "并行扇入", context_built: "上下文构建",
};

const results: Record<string, string> = { ok: "完成", reused: "复用", rejected: "调整中", error: "失败", running: "执行中" };
const roles: Record<string, string> = {
  planner: "主规划 Agent", attractions: "景点专家", lodging: "住宿专家", memory: "记忆引擎",
};
const taskStatuses: Record<string, string> = {
  completed: "已完成", needs_clarification: "待补资料", no_results: "未找到候选", upstream_unavailable: "暂不可用",
};
const missingFields: Record<string, string> = {
  price: "价格", availability: "房态", opening: "开放时间", exposure: "室内外属性",
};

interface Props {
  snapshot: Snapshot | null;
  busy: boolean;
  liveTraces: LiveTraceItem[];
  activeNode: string | null;
}

export function AgentTraceInspector({ snapshot, busy, liveTraces, activeNode }: Props) {
  const run = snapshot?.run;
  const trace = run?.trace ?? [];
  const tasks = run?.tasks ?? [];
  const preferences = Object.entries(run?.applied_preferences ?? {});
  const changes = run?.preference_changes ?? [];
  const preferenceErrors = run?.preference_errors ?? [];
  const metrics = run?.context_metrics;
  const liveCandidates = [...liveTraces].reverse().find((item) => item.candidates?.length)?.candidates ?? [];

  if (!busy && !trace.length && !tasks.length && !preferences.length && !liveTraces.length) {
    return null;
  }

  return (
    <section className="panel records" id="records" aria-labelledby="records-title">
      <div className="section-head">
        <div>
          <h2 id="records-title">{busy ? "Agent 实时轨迹" : "AI 运行观测"}</h2>
          <p id="records-caption">
            {busy
              ? activeNode ? `当前节点 · ${activeNode}` : "正在通过 LangGraph 执行规划"
              : `${run?.kind === "replan" ? "动态重排" : "初次规划"} · ${trace.length} 步`}
          </p>
        </div>
        {busy
          ? <span className="live-indicator" aria-hidden="true" />
          : <span id="record-count" className="record-count">{trace.length} 步</span>}
      </div>

      {(preferences.length > 0 || changes.length > 0 || (run?.repair_rounds ?? 0) > 0 || metrics?.final_tokens) && (
        <div className="ai-observability" style={{ display: "flex", flexWrap: "wrap", gap: "6px", marginBottom: "10px", fontSize: "12px" }}>
          {preferences.length > 0 && (
            <span className="tag" style={{ background: "#eef5ff", padding: "2px 8px", borderRadius: "999px" }}>
              应用历史偏好 {preferences.length} 项
            </span>
          )}
          {changes.length > 0 && (
            <span className="tag" style={{ background: "#ecfdf5", padding: "2px 8px", borderRadius: "999px" }}>
              明确修改偏好 {changes.length} 项
            </span>
          )}
          {(run?.repair_rounds ?? 0) > 0 && (
            <span className="tag" style={{ background: "#fef3c7", padding: "2px 8px", borderRadius: "999px" }}>
              草案修正 {run?.repair_rounds} 轮
            </span>
          )}
          {metrics?.final_tokens && (
            <span className="tag" style={{ background: "#f3f4f6", padding: "2px 8px", borderRadius: "999px" }}>
              上下文 {metrics.final_tokens}/{metrics.budget_tokens ?? 20000} tok
            </span>
          )}
        </div>
      )}

      {(preferences.length > 0 || changes.length > 0 || preferenceErrors.length > 0) && (
        <details className="memory-details">
          <summary>本轮偏好来源与修改</summary>
          {preferences.map(([field, record]) => <p key={field}>应用 {field}: {JSON.stringify(record.value)}；原话：{record.source_quote}</p>)}
          {changes.map((change, index) => <p key={index}>{change.operation === "delete" ? "删除" : "保存"} {change.field}{change.operation === "set" ? `: ${JSON.stringify(change.value)}` : ""}；原话：{change.source_quote}</p>)}
          {preferenceErrors.map((error, index) => <p role="alert" key={index}>{error}</p>)}
        </details>
      )}
      {metrics?.summary_through ? <p>早期对话已摘要至消息 {metrics.summary_through}，原始对话保留。</p> : null}
      {busy ? (
        <>
          <ol id="live-record-list" className="live-record-list">
            {liveTraces.slice(-12).map((item) => (
              <li key={item.id} data-status={item.status}>
                <span>{roles[item.agent] ?? item.agent}{item.parallel_group ? " · 并行" : ""}</span>
                <p>{item.summary}</p>
              </li>
            ))}
          </ol>
          {liveCandidates.length > 0 && (
            <details className="live-candidates" open>
              <summary>实时候选预览 ({liveCandidates.length})</summary>
              {liveCandidates.slice(0, 3).map((candidate) => (
                <article key={candidate.poi_id}>
                  <strong>{candidate.name}</strong>
                  <p>{candidate.reason}</p>
                </article>
              ))}
            </details>
          )}
        </>
      ) : (
        <ol id="record-list">
          {trace.map((step) => (
            <li key={step.step} className="record">
              <div className="record-head">
                <span className="record-index">{String(step.step).padStart(2, "0")}</span>
                {step.agent && <span className="record-agent">{roles[step.agent] ?? step.agent}</span>}
                <strong>{labels[step.tool_name ?? step.kind] ?? step.tool_name ?? step.kind}</strong>
                {step.parallel_group && <span className="record-agent">并行</span>}
                <span className="record-result" data-status={step.status}>{results[step.status] ?? step.status}</span>
                <span className="record-duration">{step.duration_ms} ms</span>
              </div>
              <p>{step.summary}</p>
            </li>
          ))}
        </ol>
      )}

      {!busy && tasks.length > 0 && (
        <div id="specialist-tasks" className="specialist-tasks">
          {tasks.map((task) => (
            <details className="specialist-task" key={task.task_id} data-task-id={task.task_id}>
              <summary>{roles[task.role] ?? "专职 Agent"} · {taskStatuses[task.status] ?? task.status}</summary>
              <p className="task-count">{task.candidates.length} 个候选 · {task.steps_used} 步调查</p>
              <ul>
                {task.candidates.map((candidate) => (
                  <li key={candidate.poi_id}>
                    <strong>{candidate.name}</strong>
                    <p>{candidate.reason}</p>
                    {candidate.missing_fields.length > 0 && (
                      <p className="candidate-missing">
                        待核实 · {candidate.missing_fields.map((field) => missingFields[field] ?? field).join("、")}
                      </p>
                    )}
                  </li>
                ))}
              </ul>
              {task.issues?.map((issue, index) => <p key={index}>{issue}</p>)}
            </details>
          ))}
        </div>
      )}
    </section>
  );
}
