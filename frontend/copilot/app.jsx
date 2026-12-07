import React, { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { HttpAgent } from "@ag-ui/client";
import { CopilotKitContext, CopilotKitCoreReact, EMPTY_SET } from "@copilotkit/react-core/v2/context";
import { useAgent } from "@copilotkit/react-core/v2/headless";

const existingThread = new URLSearchParams(location.search).get("trip");
const remote = new HttpAgent({
  agentId: "tripflow",
  url: new URL("/api/agui", location.origin).href,
  threadId: existingThread || crypto.randomUUID(),
});
const copilotkit = new CopilotKitCoreReact({ agents__unsafe_dev_only: { tripflow: remote } });
const context = { copilotkit, executingToolCallIds: EMPTY_SET, showIntelligenceIndicator: false };

function Main() {
  const { agent, isReady } = useAgent({ agentId: "tripflow" });
  const [snapshot, setSnapshot] = useState(null);
  const [message, setMessage] = useState("");
  const [waiting, setWaiting] = useState(false);
  const [error, setError] = useState("");
  const [demo, setDemo] = useState(null);
  const pending = snapshot?.run.pending;

  useEffect(() => {
    fetch("/api/demo").then((response) => response.json()).then(setDemo).catch(() => {});
  }, []);

  async function execute(action, text, reply) {
    setWaiting(true);
    setError("");
    const props = { action };
    if (action === "replan" || action === "resume") props.expected_version = snapshot.version;
    if (action === "resume") {
      props.run_id = snapshot.run.run_id;
      props.request_id = pending.request_id;
      props.response = reply;
    }
    if (action === "create") agent.threadId = crypto.randomUUID();
    agent.setMessages(text ? [{ id: crypto.randomUUID(), role: "user", content: text }] : []);
    let failure = "";
    try {
      await agent.runAgent({ forwardedProps: props }, {
        onRunErrorEvent: ({ event }) => { failure = event.message; },
      });
      if (failure || !agent.state?.thread_id) throw new Error(failure || "会话状态暂不可用。");
      const next = agent.state;
      agent.threadId = next.thread_id;
      setSnapshot(next);
      const url = new URL(location.href);
      url.searchParams.set("trip", next.thread_id);
      history.replaceState(null, "", url);
      setMessage("");
    } catch (err) {
      setError(failure || err.message || "会话暂不可用。");
    } finally {
      setWaiting(false);
    }
  }

  useEffect(() => {
    if (isReady && existingThread) execute("get");
  }, [isReady]);

  function submit(event) {
    event.preventDefault();
    const text = message.trim();
    if (!text) return;
    if (pending?.type === "clarification") execute("resume", "", { action: "answer", text });
    else if (snapshot?.trip) execute("replan", text);
    else execute("create", text);
  }

  const trip = snapshot?.trip;
  const home = snapshot ? "/?trip=" + encodeURIComponent(snapshot.thread_id) : "/";
  return <>
    <header className="header"><div className="header-inner">
      <div className="brand">TripFlow · CopilotKit</div>
      <a className="copilot-link" href={home}>返回行程工作台</a>
    </div></header>
    <main className="workspace">
      <section className="page-top"><div><h1>CopilotKit 行程助手</h1><p>经 AG-UI 连接 TripFlow 会话</p></div></section>
      <div className="layout">
        <section className="panel" aria-labelledby="copilot-itinerary">
          <div className="section-head"><div><h2 id="copilot-itinerary">已提交行程</h2>
            <p>{trip ? trip.intent.destination + " · v" + snapshot.version : "生成行程后在此查看"}</p></div></div>
          <div className="product-body">
            {trip?.days.map((day) => <article key={day.day_index}>
              <strong>第 {day.day_index} 天 · {day.date}</strong>
              <p>{day.stops.map((stop) => stop.name).join("、") || "暂无停靠点"}</p>
            </article>)}
            {snapshot?.run.proposal && <article>
              <strong>本次草案</strong>
              {[snapshot.run.proposal, ...(snapshot.run.proposal.additional_days ?? [])].map((change) => (
                <p key={change.after_day.day_index}>第 {change.after_day.day_index} 天 · {change.after_day.stops.map((stop) => stop.name).join("、")}</p>
              ))}
            </article>}
          </div>
        </section>
        <div className="assistant">
          <section className="panel composer" aria-labelledby="copilot-title">
            <div className="section-head"><div><h2 id="copilot-title">行程助手</h2>
              <p>{isReady ? "已连接" : "正在连接…"}</p></div></div>
            {error && <p className="error-box" role="alert">{error}</p>}
            {snapshot && !pending && snapshot.run.issues.length > 0 &&
              <p className="session-status" role="status">{snapshot.run.issues.map((issue) => issue.message).join(" ")}</p>}
            {pending && <div className="pending-card"><strong>{pending.type === "confirmation" ? "草案待确认" : "需要补充信息"}</strong>
              <p>{pending.message}</p>
              {pending.type === "confirmation" && <div className="form-actions">
                <button type="button" className="button primary" disabled={waiting} onClick={() => execute("resume", "", { action: "approve" })}>接受调整</button>
                <button type="button" className="button outline" disabled={waiting} onClick={() => execute("resume", "", { action: "reject" })}>保留原行程</button>
              </div>}
            </div>}
            {pending?.type !== "confirmation" && <form onSubmit={submit}>
              <label htmlFor="copilot-message">{pending ? "补充信息" : trip ? "调整需求" : "旅行需求"}</label>
              <textarea id="copilot-message" value={message} onChange={(event) => setMessage(event.target.value)} required maxLength={4000} disabled={waiting} />
              <div className="form-actions">
                <button className="button primary" type="submit" disabled={!isReady || waiting}>{waiting ? "处理中…" : pending ? "提交补充信息" : trip ? "生成调整方案" : "生成行程"}</button>
                {!snapshot && demo && <button className="button text-button" type="button" onClick={() => setMessage(demo.example_message)}>填入南京三日示例</button>}
                {pending && <button className="button text-button" type="button" disabled={waiting} onClick={() => execute("resume", "", { action: "cancel" })}>取消本次请求</button>}
              </div>
            </form>}
          </section>
          {snapshot?.run.trace.length > 0 && <section className="panel records">
            <div className="section-head"><h2>执行记录</h2></div>
            <ol>{snapshot.run.trace.map((step) => <li key={step.step} className="record">
              <div className="record-head"><strong>{step.tool_name ?? step.kind}</strong>
                <span className="record-duration">{step.duration_ms} ms</span></div>
              <p>{step.summary}</p>
            </li>)}</ol>
          </section>}
        </div>
      </div>
    </main>
  </>;
}

createRoot(document.getElementById("copilot-root")).render(
  <CopilotKitContext.Provider value={context}><Main /></CopilotKitContext.Provider>
);
