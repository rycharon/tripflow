import { useEffect, useRef, useState } from "react";
import { api, tripPath } from "../../lib/api";
import type { Snapshot } from "../../types";

interface Weather {
  enabled: boolean; message: string;
  days: { day_index: number; condition: string | null; needs_attention: boolean }[];
}
export function WeatherPanel({ snapshot, blocked, send }: { snapshot: Snapshot; blocked: boolean; send: (message: string) => void }) {
  const [weather, setWeather] = useState<Weather | null>(null);
  const [working, setWorking] = useState(false);
  const [error, setError] = useState("");
  const thread = snapshot.thread_id;
  const currentThread = useRef(thread);
  currentThread.current = thread;
  useEffect(() => {
    let active = true;
    const read = async () => {
      try {
        const result = await api<Weather>(tripPath(thread) + "/weather");
        if (active) { setWeather(result); setError(""); }
      } catch (failure) { if (active) setError((failure as Error).message); }
    };
    setWeather(null);
    void read();
    const timer = window.setInterval(() => { if (!document.hidden) void read(); }, 15000);
    return () => { active = false; clearInterval(timer); };
  }, [thread]);
  async function update(toggle: boolean) {
    setWorking(true);
    setError("");
    try {
      const result = toggle ? await api<Weather>(tripPath(thread) + "/weather", { enabled: !weather?.enabled }, "PUT") :
        await api<Weather>(tripPath(thread) + "/weather/check", {});
      if (currentThread.current === thread) setWeather(result);
    } catch (failure) { if (currentThread.current === thread) setError((failure as Error).message); }
    finally { setWorking(false); }
  }
  return <section className="panel product-tools" id="weather-panel" aria-labelledby="weather-title">
    <div className="section-head"><div><h2 id="weather-title">天气监控</h2><p id="weather-message" role="status">{error || weather?.message || "根据行程日期查询预报"}</p></div></div>
    <div className="product-body"><div className="form-actions">
      <button id="weather-toggle" className="button outline" type="button" disabled={working || !weather} onClick={() => void update(true)}>{weather?.enabled ? "关闭监控" : "开启监控"}</button>
      <button id="weather-check" className="button text-button" type="button" disabled={working} onClick={() => void update(false)}>查询天气</button>
    </div><ul id="weather-list" className="product-list">{weather?.days.map((day) => <li key={day.day_index}>
      第 {day.day_index} 天 · {day.condition ?? "预报未覆盖"}
      {day.needs_attention && <button type="button" className="button outline" disabled={blocked} onClick={() => send(`第${day.day_index}天下雨，换成室内`)}>按天气调整</button>}
    </li>)}</ul></div>
  </section>;
}
