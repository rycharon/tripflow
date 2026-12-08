import type { Run } from "../../types";

const labels: Record<string, string> = {
  plan: "初次规划", parse: "需求解析", decision: "策略选择", recovery: "继续调查", tool: "工具调用",
  validate: "规则校验", clarification: "补充信息", confirmation: "请求确认", resume: "恢复执行", commit: "提交行程",
  search_nearby: "周边搜索", get_poi_details: "地点详情", get_travel_times: "通勤耗时",
  delegate: "委派调查", delegation: "委派调查", specialist_result: "调查结果", agent_result: "调查结果",
  specialist_decision: "专家决策", selection: "住宿选择",
};
const results: Record<string, string> = { ok: "完成", reused: "复用", rejected: "未通过", error: "失败" };
const roles: Record<string, string> = { planner: "行程规划 Agent", attractions: "景点调查 Agent", lodging: "住宿推荐 Agent" };
const taskStatuses: Record<string, string> = { completed: "已完成", needs_clarification: "待补资料", no_results: "未找到候选", upstream_unavailable: "数据暂不可用" };
const missingFields: Record<string, string> = { price: "价格", availability: "房态", opening: "开放时间", exposure: "室内外属性" };
export function RunHistory({ run }: { run?: Run }) {
  const trace = run?.trace ?? [];
  const tasks = run?.tasks ?? [];
  return <section className="panel records" id="records" aria-labelledby="records-title" hidden={!trace.length && !tasks.length}>
    <div className="section-head"><div><h2 id="records-title">执行记录</h2><p id="records-caption">{run?.kind === "replan" ? "本次重排" : "初次规划"}</p></div>
      <span id="record-count" className="record-count">{trace.length} 步</span></div>
    <ol id="record-list">{trace.map((step) => <li key={step.step} className="record">
      <div className="record-head"><span className="record-index">{String(step.step).padStart(2, "0")}</span>
        {step.agent && <span className="record-agent">{roles[step.agent] ?? step.agent}</span>}
        <strong>{labels[step.tool_name ?? step.kind] ?? step.tool_name ?? step.kind}</strong>
        <span className="record-result" data-status={step.status}>{results[step.status] ?? step.status}</span>
        <span className="record-duration">{step.duration_ms} ms</span></div><p>{step.summary}</p>
    </li>)}</ol>
    {tasks.length > 0 && <div id="specialist-tasks" className="specialist-tasks">{tasks.map((task) =>
      <details className="specialist-task" key={task.task_id} data-task-id={task.task_id}>
        <summary>{roles[task.role] ?? "专职 Agent"} · {taskStatuses[task.status] ?? task.status}</summary>
        <p className="task-count">{task.candidates.length} 个候选 · {task.steps_used} 步调查</p>
        <ul>{task.candidates.map((candidate) => <li key={candidate.poi_id}>
          <strong>{candidate.name}</strong><p>{candidate.reason}</p>
          {candidate.missing_fields.length > 0 && <p className="candidate-missing">待核实 · {candidate.missing_fields.map((field) => missingFields[field] ?? field).join("、")}</p>}
        </li>)}</ul>
        {task.issues?.map((issue, index) => <p key={index}>{issue}</p>)}
      </details>)}</div>}
  </section>;
}
