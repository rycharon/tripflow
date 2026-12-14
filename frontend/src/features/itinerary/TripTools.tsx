/** 快捷调整面板：提供按天跨日移动景点和出发延误分钟数表单，直接转化为自然语言发给主助手。 */
import { useState, type FormEvent } from "react";
import type { DayPlan } from "../../types";

export function TripTools({ day, days, blocked, send }: { day: DayPlan; days: DayPlan[]; blocked: boolean; send: (text: string) => void }) {
  const alternatives = days.filter((item) => item.day_index !== day.day_index);
  const [stop, setStop] = useState(day.stops[0]?.name ?? "");
  const [destination, setDestination] = useState(String(alternatives[0]?.day_index ?? ""));
  const [delay, setDelay] = useState("90");
  const prevent = (event: FormEvent, text: string) => { event.preventDefault(); if (!blocked) send(text); };
  return <section className="panel product-tools" id="trip-tools" aria-labelledby="trip-tools-title">
    <div className="section-head"><div><h2 id="trip-tools-title">调整工具</h2><p id="trip-tools-day">第 {day.day_index} 天</p></div></div>
    <div className="product-body"><form id="move-form" className="tool-form" onSubmit={(event) => prevent(event, `把第${day.day_index}天的${stop}移到第${destination}天`)}>
      <label>移动景点<select id="move-stop" required value={stop} onChange={(event) => setStop(event.target.value)}>{day.stops.map((item) => <option key={item.poi_id}>{item.name}</option>)}</select></label>
      <label>移至<select id="move-day" required value={destination} onChange={(event) => setDestination(event.target.value)}>{alternatives.map((item) => <option key={item.day_index} value={item.day_index}>第 {item.day_index} 天</option>)}</select></label>
      <button type="submit" className="button outline" disabled={blocked || !stop || !destination}>跨日调整</button>
    </form><form id="delay-form" className="tool-form" onSubmit={(event) => prevent(event, `第${day.day_index}天出发延误${delay}分钟`)}>
      <label>出发延误（分钟）<input id="delay-minutes" type="number" min="1" max="720" value={delay} onChange={(event) => setDelay(event.target.value)} required /></label>
      <button type="submit" className="button outline" disabled={blocked}>报告延误</button>
    </form></div>
  </section>;
}
