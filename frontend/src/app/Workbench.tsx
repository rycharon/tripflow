/**
 * TripFlow 主工作台页面布局：
 * 左侧（Journey）展示地图、按日时间轴、重排差异对比和预算；
 * 右侧（aside）组合对话助手、快捷调整工具与 AI-Native 运行观测面板（Trace / Memory / Critic）。
 */
import { useEffect, useState } from "react";
import { useTripSession } from "../features/conversation/useTripSession";
import { Conversation } from "../features/conversation/Conversation";
import { Journey } from "../features/itinerary/Journey";
import { TripTools } from "../features/itinerary/TripTools";
import { AgentTraceInspector } from "../features/agent-runs/AgentTraceInspector";

const modes: Record<string, string> = { driving: "自驾", walking: "步行", transit: "公交地铁" };
export function Workbench() {
  const session = useTripSession();
  const { snapshot, userId, health, busy, error } = session;
  const [userDraft, setUserDraft] = useState(userId);
  const [sampleCity, setSampleCity] = useState("南京");
  const [dayIndex, setDay] = useState(1);
  const [selected, setSelected] = useState("");
  const [draft, setDraft] = useState(false);
  const trip = snapshot?.trip;
  const city = trip?.intent.destination ?? sampleCity;
  const day = trip?.days.find((item) => item.day_index === dayIndex);
  useEffect(() => { setUserDraft(userId); }, [userId]);
  // 会话、版本或运行状态变化时自动切到受影响日，并重置草案对比与选中点位状态。
  useEffect(() => {
    setDay(snapshot?.run.disruption?.affected_day ?? snapshot?.trip?.days[0]?.day_index ?? 1);
    setDraft(false);
    setSelected("");
  }, [snapshot?.thread_id, snapshot?.version, snapshot?.run.run_id, snapshot?.run.status]);

  return <>
    <header className="header"><div className="header-inner"><div className="brand"><span className="brand-mark" aria-hidden="true"><i /><i /><i /></span><span>TripFlow</span></div>
      <div className="header-actions">
        <label className="user-switch" htmlFor="user-id" title="切换 user_id 以隔离长期用户偏好">
          <span>用户</span>
          <input
            id="user-id"
            list="preset-users"
            value={userDraft}
            maxLength={64}
            disabled={busy}
            aria-label="当前用户标识"
            onChange={(e) => setUserDraft(e.target.value)}
            onBlur={() => session.switchUser(userDraft)}
            onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); session.switchUser(userDraft); (e.target as HTMLInputElement).blur(); } }}
          />
          <datalist id="preset-users">
            <option value="default" />
            <option value="alice" />
            <option value="bob" />
          </datalist>
        </label>
        <span id="connection" className="mode" data-connected={health ? "yes" : error ? "no" : ""}><span className="signal" /><span id="mode-text">{health ? "实时模型 · 高德服务" : "连接服务中"}</span></span>
        {(snapshot || error) && <button id="new-trip" type="button" className="button header-button" disabled={busy} onClick={() => session.newTrip()}>新建行程</button>}
      </div>
    </div></header>
    <main className="workspace"><section className="page-top" data-city={city} aria-labelledby="trip-title"><div>
      <h1 id="trip-title">{trip ? `${city} ${trip.intent.days} 日行程` : `${city}行程工作台`}</h1>
      <p id="trip-period">{trip ? `${trip.days[0].date} – ${trip.days.at(-1)?.date} · ${modes[trip.intent.transport_mode]} · ${trip.intent.lodging.name}` : `${city}市内 2～3 日 · 自驾、步行或公交地铁`}</p>
    </div><div id="version-block" className="version-block" hidden={!trip}><span>已提交版本</span><strong id="version">{trip ? `v${snapshot?.version}` : ""}</strong></div></section>
      <div className="layout"><Journey snapshot={snapshot} demo={session.demo} city={city} dayIndex={dayIndex} setDay={setDay} selected={selected} setSelected={setSelected} draft={draft} setDraft={setDraft} />
        <aside className="assistant">
          <Conversation key={snapshot?.thread_id ?? "new"} session={session} sampleCity={sampleCity} setSampleCity={setSampleCity} />
          {trip && day && snapshot?.run.pending?.type !== "selection" && <TripTools key={`${snapshot?.thread_id}:${snapshot?.version}:${dayIndex}`} day={day} days={trip.days} blocked={busy || Boolean(snapshot?.run.pending)} send={session.send} />}
          <AgentTraceInspector snapshot={snapshot} busy={busy} liveTraces={session.liveTraces} activeNode={session.activeNode} />
        </aside>
      </div>
    </main>
  </>;
}
