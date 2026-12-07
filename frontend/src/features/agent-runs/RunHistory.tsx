import type { Run } from "../../types";

const labels: Record<string, string> = {
  plan: "初次规划", parse: "需求解析", decision: "策略选择", recovery: "继续调查", tool: "工具调用",
  validate: "规则校验", clarification: "补充信息", confirmation: "请求确认", resume: "恢复执行", commit: "提交行程",
  search_nearby: "周边搜索", get_poi_details: "地点详情", get_travel_times: "通勤耗时",
};
const results: Record<string, string> = { ok: "完成", reused: "复用", rejected: "未通过", error: "失败" };
export function RunHistory({ run }: { run?: Run }) {
  const trace = run?.trace ?? [];
  return <section className="panel records" id="records" aria-labelledby="records-title" hidden={!trace.length}>
    <div className="section-head"><div><h2 id="records-title">执行记录</h2><p id="records-caption">{run?.kind === "replan" ? "本次重排" : "初次规划"}</p></div>
      <span id="record-count" className="record-count">{trace.length} 步</span></div>
    <ol id="record-list">{trace.map((step) => <li key={step.step} className="record">
      <div className="record-head"><span className="record-index">{String(step.step).padStart(2, "0")}</span>
        <strong>{labels[step.tool_name ?? step.kind] ?? step.tool_name ?? step.kind}</strong>
        <span className="record-result" data-status={step.status}>{results[step.status] ?? step.status}</span>
        <span className="record-duration">{step.duration_ms} ms</span></div><p>{step.summary}</p>
    </li>)}</ol>
  </section>;
}
