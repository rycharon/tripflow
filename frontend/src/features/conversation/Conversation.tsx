import { useState, type FormEvent } from "react";
import type { Demo, Snapshot } from "../../types";
import type { useTripSession } from "./useTripSession";
import { LodgingSelection } from "../lodging/LodgingSelection";

type Session = ReturnType<typeof useTripSession>;
export function Conversation({ session, sampleCity, setSampleCity }: { session: Session; sampleCity: string; setSampleCity: (city: string) => void }) {
  const { snapshot, demo, busy, health, error, operation } = session;
  const [message, setMessage] = useState("");
  const trip = snapshot?.trip;
  const run = snapshot?.run;
  const pending = run?.pending;
  const clarification = pending?.type === "clarification";
  const confirmation = pending?.type === "confirmation";
  const selection = pending?.type === "selection";
  const blocked = busy || !health;
  const status = sessionStatus(snapshot, busy);
  const target = simulationTarget(snapshot);
  const incomplete = operation && (operation.can_recover || ["interrupted", "recoverable"].includes(operation.status));

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!message.trim()) return;
    await session.send(message.trim());
    setMessage("");
  }
  function fillExample(city: string, examples: Demo, needsLodging = false) {
    setSampleCity(city);
    setMessage(needsLodging
      ? examples.lodging_examples?.[city] ?? `2027年1月16日到${city}玩三天，还没订酒店，请推荐住宿，喜欢历史，行程轻松。`
      : examples.examples?.[city] ?? examples.example_message);
    document.getElementById("message")?.focus();
  }

  return <section className="panel composer" aria-labelledby="assistant-title">
    <div className="section-head"><div className="section-identity"><span className="section-icon assistant-icon" aria-hidden="true" />
      <div><h2 id="assistant-title">行程助手</h2><p id="assistant-caption">{trip ? "报告下雨、闭馆或具体返程时间" : "填写目的地和日期，可提供酒店或请求推荐住宿"}</p></div></div></div>
    <div id="session-status" className="session-status" role="status" aria-live="polite" hidden={!status}>{status}</div>
    <div id="error-box" className="error-box" role="alert" hidden={!error}><span id="error-text">{error}</span>
      <button id="reload-trip" type="button" className="button text-button" disabled={busy} onClick={() => void session.refresh()}>重新连接</button>
    </div>
    {incomplete && <div className="pending-card"><strong>本次操作可以继续</strong><p>服务重启中断了处理，可从保存的进度继续。</p>
      <button type="button" className="button primary" disabled={busy} onClick={() => void session.recover()}>继续执行</button></div>}
    <div id="pending-card" className="pending-card" hidden={!pending}>
      <strong id="pending-title">{selection ? "选择住宿后继续规划" : confirmation ? run?.disruption?.type === "move" ? "跨日调整 · 待确认" : "替换必去景点 · 待确认" : "需要补充信息"}</strong>
      <p id="pending-message">{pending?.message}</p>
      {selection && <LodgingSelection candidates={pending.candidates ?? []} blocked={blocked || Boolean(incomplete)}
        select={session.selectLodging} cancel={() => session.respond("cancel")} />}
      <div id="confirmation-buttons" className="form-actions" hidden={!confirmation}>
        <button id="approve" type="button" className="button primary" disabled={blocked} onClick={() => void session.respond("approve")}>接受调整</button>
        <button id="reject" type="button" className="button outline" disabled={blocked} onClick={() => void session.respond("reject")}>保留原行程</button>
      </div>
    </div>
    {!!snapshot?.messages?.length && <details className="conversation-history"><summary>对话记录</summary>
      <ol>{snapshot.messages.map((item, index) => <li key={index} className={item.role === "user" ? "user-message" : "assistant-message"}>
        <span>{item.role === "user" ? "你" : "行程助手"}</span><p>{item.content}</p></li>)}</ol>
    </details>}
    <form id="message-form" onSubmit={(event) => void submit(event)} hidden={confirmation || selection}>
      <label id="message-label" htmlFor="message">{clarification ? "补充信息" : trip ? "调整需求" : "旅行需求"}</label>
      <textarea id="message" value={message} onChange={(event) => setMessage(event.target.value)} required maxLength={4000} rows={4} disabled={blocked || Boolean(incomplete)}
        placeholder={clarification ? "在这里补充所需信息" : trip ? "例如：第 2 天下雨，15:00 前回到住宿地点" : `例如：${sampleCity}玩三天，喜欢历史，博物馆必去`} />
      <div className="form-actions">
        <button className="button primary" id="submit" type="submit" disabled={blocked || Boolean(incomplete)}>{busy ? "处理中…" : clarification ? "提交补充信息" : trip ? "生成调整方案" : "生成行程"}</button>
        {!trip && !pending && <><button className="button text-button" id="use-example" type="button" disabled={blocked || !demo} onClick={() => demo && fillExample("南京", demo)}>填入南京三日示例</button>
          <button className="button text-button" id="use-suzhou-example" type="button" disabled={blocked || !demo} onClick={() => demo && fillExample("苏州", demo)}>填入苏州三日示例</button>
          <button className="button text-button" id="use-nanjing-lodging-example" type="button" disabled={blocked || !demo} onClick={() => demo && fillExample("南京", demo, true)}>南京未选酒店示例</button>
          <button className="button text-button" id="use-suzhou-lodging-example" type="button" disabled={blocked || !demo} onClick={() => demo && fillExample("苏州", demo, true)}>苏州未选酒店示例</button></>}
        {clarification && <button className="button text-button" id="cancel" type="button" disabled={blocked} onClick={() => void session.respond("cancel")}>取消本次请求</button>}
      </div>
    </form>
    <div id="simulation" className="simulation" hidden={Boolean(pending) || !target}>
      <button className="button outline simulate-button" id="simulate" type="button" disabled={blocked} onClick={() => target && session.send(`第${target.day.day_index}天的${target.stop.name}临时闭馆了，帮我找个顺路的室内景点`)}>
        <span className="simulate-icon" aria-hidden="true" /><span id="simulate-label">模拟第 {target?.day.day_index} 天闭馆</span>
      </button><p id="simulate-target">{target?.stop.name}</p>
    </div>
  </section>;
}

function sessionStatus(snapshot: Snapshot | null, busy: boolean) {
  const run = snapshot?.run;
  if (busy || run?.status === "running") return snapshot?.trip ? "正在处理调整，已提交行程可继续查看。" : "正在准备行程…";
  if (run?.status === "awaiting_selection") return "已找到住宿候选，请选择后继续生成行程。";
  if (run?.status === "cancelled") return snapshot?.trip ? `保留原行程 · v${snapshot.version}` : "已取消本次规划。";
  if (["upstream_unavailable", "no_feasible_plan"].includes(run?.status ?? "")) return (snapshot?.trip ? "已保留原行程。 " : "") + (run?.issues[0]?.message ?? "请补充信息后重试。");
  if (run?.kind === "replan" && run.status === "completed") {
    const adjusted = [run.disruption?.affected_day, run.disruption?.destination_day].filter(Boolean).sort();
    return `已更新第 ${adjusted.join("、")} 天 · v${snapshot?.version}`;
  }
  return "";
}
function simulationTarget(snapshot: Snapshot | null) {
  const days = snapshot?.trip?.days ?? [];
  const required = new Set(snapshot?.trip?.intent.must_visit_poi_ids ?? []);
  const second = days.find((day) => day.day_index === 2);
  const ordered = snapshot?.data_mode === "fixture" && second ? [second, ...days] : days;
  for (const day of ordered) {
    const stop = day.stops.find((item) => required.has(item.poi_id));
    if (stop) return { day, stop };
  }
  const day = days.find((item) => item.stops.length);
  return day ? { day, stop: day.stops[0] } : null;
}
