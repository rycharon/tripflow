import { useEffect, useState } from "react";
import { useTripSession } from "../features/conversation/useTripSession";
import { Conversation } from "../features/conversation/Conversation";
import { Journey } from "../features/itinerary/Journey";
import { TripTools } from "../features/itinerary/TripTools";
import { WeatherPanel } from "../features/services/WeatherPanel";
import { TravelServices } from "../features/services/TravelServices";
import { RunHistory } from "../features/agent-runs/RunHistory";

const modes: Record<string, string> = { driving: "自驾", walking: "步行", transit: "公交地铁" };
export function Workbench() {
  const session = useTripSession();
  const { snapshot, health, busy, error } = session;
  const [sampleCity, setSampleCity] = useState("南京");
  const [dayIndex, setDay] = useState(1);
  const [selected, setSelected] = useState("");
  const [draft, setDraft] = useState(false);
  const trip = snapshot?.trip;
  const city = trip?.intent.destination ?? sampleCity;
  const day = trip?.days.find((item) => item.day_index === dayIndex);
  const mode = snapshot ?? health;
  useEffect(() => {
    setDay(snapshot?.run.disruption?.affected_day ?? snapshot?.trip?.days[0]?.day_index ?? 1);
    setDraft(false);
    setSelected("");
  }, [snapshot?.thread_id, snapshot?.version, snapshot?.run.run_id, snapshot?.run.status]);

  return <>
    <header className="header"><div className="header-inner"><div className="brand"><span className="brand-mark" aria-hidden="true"><i /><i /><i /></span><span>TripFlow</span></div>
      <div className="header-actions"><span id="connection" className="mode" data-connected={health ? "yes" : error ? "no" : ""}><span className="signal" /><span id="mode-text">{mode ? `${mode.data_mode === "fixture" ? "固定地图" : "高德数据"} · ${mode.model_mode === "scripted" ? "固定模型" : "真实模型"}` : "连接服务中"}</span></span>
        {snapshot && <button id="new-trip" type="button" className="button header-button" disabled={busy} onClick={() => session.newTrip()}>新建行程</button>}</div>
    </div></header>
    <main className="workspace"><section className="page-top" data-city={city} aria-labelledby="trip-title"><div>
      <h1 id="trip-title">{trip ? `${city} ${trip.intent.days} 日行程` : `${city}行程工作台`}</h1>
      <p id="trip-period">{trip ? `${trip.days[0].date} – ${trip.days.at(-1)?.date} · ${modes[trip.intent.transport_mode]} · ${trip.intent.lodging.name}` : `${city}市内 2～3 日 · 自驾、步行或公交地铁`}</p>
    </div><div id="version-block" className="version-block" hidden={!trip}><span>已提交版本</span><strong id="version">{trip ? `v${snapshot?.version}` : ""}</strong></div></section>
      <div className="layout"><Journey snapshot={snapshot} demo={session.demo} city={city} dayIndex={dayIndex} setDay={setDay} selected={selected} setSelected={setSelected} draft={draft} setDraft={setDraft} />
        <aside className="assistant">
          <Conversation key={snapshot?.thread_id ?? "new"} session={session} sampleCity={sampleCity} setSampleCity={setSampleCity} />
          {trip && day && snapshot?.run.pending?.type !== "selection" && <TripTools key={`${snapshot?.thread_id}:${snapshot?.version}:${dayIndex}`} day={day} days={trip.days} blocked={busy || Boolean(snapshot?.run.pending)} send={session.send} />}
          {trip && snapshot && <WeatherPanel snapshot={snapshot} blocked={busy || Boolean(snapshot.run.pending)} send={session.send} />}
          <TravelServices city={city} date={trip?.intent.start_date ?? "2027-01-16"} />
          <RunHistory run={snapshot?.run} />
        </aside>
      </div>
    </main>
  </>;
}
