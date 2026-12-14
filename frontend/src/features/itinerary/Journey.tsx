/**
 * 行程主视图组件：展示日程切换页签、路线地图（MapView）、重排前后对比（Comparison）、
 * 按日时间轴以及已知/估算/超限预算摘要。
 */
import { useEffect, useRef } from "react";
import { RouteMap } from "../../lib/route-map.js";
import { money } from "../../lib/api";
import type { DayChange, DayPlan, Demo, Place, Snapshot } from "../../types";

const expenseNames: Record<string, string> = { tickets: "门票", local_transport: "市内交通", meals: "餐饮", lodging: "住宿", intercity: "跨城交通" };

interface JourneyProps {
  snapshot: Snapshot | null; demo: Demo | null; city: string; dayIndex: number;
  setDay: (day: number) => void; selected: string; setSelected: (key: string) => void;
  draft: boolean; setDraft: (draft: boolean) => void;
}

export function Journey(props: JourneyProps) {
  const { snapshot, demo, city, dayIndex, selected, setSelected, draft, setDraft, setDay } = props;
  const trip = snapshot?.trip;
  const day = trip?.days.find((item) => item.day_index === dayIndex);
  const proposal = snapshot?.run.proposal;
  const change = proposal && [proposal, ...(proposal.additional_days ?? [])].find((item) => item.after_day.day_index === dayIndex);
  const preview = Boolean(change && snapshot?.run.status === "awaiting_confirmation");
  const shown = draft && preview ? change!.after_day : day;
  const budget = trip?.budget;
  const reference = demo?.city_places?.[city] ?? demo?.places ?? [];

  return <div className="journey">
    <section className="panel atlas" aria-labelledby="map-title">
      <div className="section-head"><div className="section-identity"><span className="section-icon map-icon" aria-hidden="true" />
        <div><h2 id="map-title">行程地图</h2><p id="map-caption">{day ? `第 ${dayIndex} 天 · 按访问顺序连线` : `${reference.length} 个${city}景点`}</p></div>
      </div><span id="map-layer" className="map-layer">点位示意</span></div>
      <nav aria-label="按天查看行程" id="day-tabs" className="day-tabs" hidden={!trip}>
        {trip?.days.map((item) => <button key={item.day_index} type="button" className="day-tab" data-day={item.day_index}
          data-affected={[snapshot?.run.disruption?.affected_day, snapshot?.run.disruption?.destination_day].includes(item.day_index)}
          aria-pressed={item.day_index === dayIndex} onClick={() => { setDay(item.day_index); setDraft(false); setSelected(""); }}>
          <strong>第 {item.day_index} 天</strong><span>{item.date.slice(5).replace("-", "/")}</span>
        </button>)}
      </nav>
      <MapView reference={reference} lodging={trip?.intent.lodging} day={day} change={change} shown={shown}
        status={snapshot?.run.status} selected={selected} onSelect={setSelected} draft={draft && preview} settings={demo?.map} />
    </section>

    <section className="panel changes" id="changes" hidden={!change} aria-labelledby="changes-title">
      <div className="section-head"><div><h2 id="changes-title">重排前后</h2><p id="changes-caption">第 {dayIndex} 天 · {snapshot?.run.status === "completed" ? `已提交到 v${snapshot.version}` : "草案与已提交行程"}</p></div></div>
      <div id="change-details">{change && <Comparison change={change} completed={snapshot?.run.status === "completed"} />}</div>
    </section>

    <section className="panel timeline" aria-labelledby="timeline-title">
      <div className="section-head"><div><h2 id="timeline-title">每日时间轴</h2><p id="timeline-caption">
        {shown ? `${draft && preview ? "替代草案" : `第 ${dayIndex} 天`} · 通勤 ${shown.total_commute_min} 分钟 · ${shown.return_time} 返回住宿` : "生成行程后查看当天安排"}
      </p></div><button id="draft-toggle" type="button" className="button text-button" hidden={!preview} aria-pressed={draft}
        onClick={() => { setDraft(!draft); setSelected(""); }}>{draft ? "查看已提交行程" : "查看替代草案"}</button></div>
      <ol id="timeline-list" aria-label="访问顺序" hidden={!shown?.stops.length}>
        {shown?.stops.map((stop, index) => <li className="stop" key={stop.poi_id}>
          <button type="button" className="stop-button" data-stop-key={stop.poi_id} aria-pressed={selected === stop.poi_id} onClick={() => setSelected(stop.poi_id)}>
            <span className={"visit-number" + (draft && preview ? " draft" : "")}>{index + 1}</span>
            <span className="stop-identity"><span className="stop-name"><strong>{stop.name}</strong>
              {trip?.intent.must_visit_poi_ids.includes(stop.poi_id) && <span className="stop-required">必去</span>}
              {snapshot?.run.disruption?.type === "closure" && snapshot.run.disruption.target_poi_id === stop.poi_id && snapshot.run.disruption.affected_day === dayIndex && <span className="stop-required">报告闭馆</span>}
            </span><span className="stop-time">{stop.visit_start_time}–{stop.departure_time}</span>
              <span className="stop-note">上段通勤 {stop.commute_from_prev_min} 分钟{stop.arrival_time !== stop.visit_start_time && ` · ${stop.arrival_time} 到达后等候`}</span>
            </span>
          </button>
        </li>)}
      </ol>
    </section>

    <section className="panel budget" id="budget" hidden={!budget} aria-labelledby="budget-title">
      <div className="section-head"><div><h2 id="budget-title">行程预算</h2><p id="budget-caption">已知、估算与待补费用</p></div>
        <span id="budget-status" className="tag">{budget?.known_over_limit ? "已知费用超限" : budget?.needs_confirmation ? "待确认" : "已核算"}</span></div>
      <div className="budget-figures">{[["已知费用", budget?.known_total], ["估算费用", budget?.estimated_total], ["预算上限", budget?.limit]].map(([label, value]) =>
        <div key={label}><span>{label}</span><strong>{money(value)}</strong></div>)}
      </div>
      <p id="budget-missing" className="budget-missing">{budget?.missing_items.length ? `待核实费用 · ${budget.missing_items.map((name) => expenseNames[name] ?? name).join("、")}` : budget?.needs_confirmation ? "请确认预算范围或估算费用。" : "费用已汇总"}</p>
    </section>
  </div>;
}

function Comparison({ change, completed }: { change: DayChange; completed: boolean }) {
  const before = new Set(change.before_day.stops.map((stop) => stop.poi_id));
  const after = new Set(change.after_day.stops.map((stop) => stop.poi_id));
  return <div className="comparison">{([
    [change.before_day, "变更前", "before", after], [change.after_day, completed ? "已提交的变更" : "替代草案", "after", before],
  ] as const).map(([item, label, kind, other]) => <div key={kind} className={"compare-side " + kind}>
    <h3>{label}</h3><ol>{item.stops.map((stop) => <li key={stop.poi_id} data-change={!other.has(stop.poi_id) ? (kind === "before" ? "removed" : "added") : undefined}>
      {stop.name}{!other.has(stop.poi_id) && <span className="change-label">{kind === "before" ? "移除" : "新增"}</span>}
    </li>)}</ol><p>通勤 {item.total_commute_min} 分钟 · {item.return_time} 返回</p>
  </div>)}</div>;
}

interface MapProps {
  reference: Place[]; lodging?: Place; day?: DayPlan; change?: DayChange | null; shown?: DayPlan;
  status?: string; selected: string; onSelect: (key: string) => void; draft: boolean; settings?: Demo["map"];
}
/** 封装 RouteMap 地图适配器生命周期：负责创建、更新路线/点位高亮及卸载销毁。 */
function MapView(props: MapProps) {
  const root = useRef<HTMLDivElement>(null);
  const adapter = useRef<RouteMap | null>(null);
  const select = useRef(props.onSelect);
  select.current = props.onSelect;
  useEffect(() => {
    const find = (id: string) => root.current!.querySelector<HTMLElement>("#" + id)!;
    adapter.current = new RouteMap({
      stage: root.current, canvas: find("route-canvas"), pins: find("map-pins"), legend: find("map-legend"),
      layer: document.getElementById("map-layer"), map: find("amap-view"), schematic: find("schematic"), north: find("map-north"),
    }, (marker: { key: string }) => select.current(marker.key));
    return () => adapter.current?.destroy();
  }, []);
  useEffect(() => { if (props.settings) adapter.current?.enableOnline(props.settings); }, [props.settings]);
  useEffect(() => {
    const { reference, lodging, day, change, shown, status, draft, selected } = props;
    const route = (plan: DayPlan, kind: string) => ({ kind, points: plan.stops.length ? [lodging!, ...plan.stops, lodging!] : [] });
    let lines = day ? [route(day, "current")] : [];
    let legend = day ? [["current", "已提交路线"]] : [["point", "景点位置"]];
    if (change && status === "awaiting_confirmation") {
      lines = [route(change.before_day, "prior"), route(change.after_day, "draft")];
      legend = [["prior", "已提交路线"], ["draft", "替代草案"]];
    } else if (change && status === "completed" && day) {
      lines = [route(change.before_day, "prior"), route(day, "current")];
      legend = [["prior", "变更前"], ["current", "已提交路线"]];
    }
    const markers = shown && lodging ? [
      { ...lodging, key: lodging.poi_id, kind: "home", number: "住", label: "住宿 " + lodging.name },
      ...shown.stops.map((stop, index) => ({ ...stop, key: stop.poi_id, kind: draft ? "draft" : "current", number: String(index + 1), label: `第 ${index + 1} 站 ${stop.name}` })),
    ] : reference.map((point) => ({ ...point, key: point.poi_id, kind: "point", label: point.name }));
    adapter.current?.setData({ reference, markers, lines, legend, selected });
  }, [props.reference, props.lodging, props.day, props.change, props.shown, props.status, props.draft]);
  useEffect(() => { adapter.current?.select(props.selected); }, [props.selected]);
  return <div className="map-stage" id="map-stage" ref={root}>
    <div className="amap-view" id="amap-view" hidden />
    <div className="schematic" id="schematic"><canvas id="route-canvas" aria-hidden="true" /><div className="map-pins" id="map-pins" aria-label="地图景点" /></div>
    <div className="map-north" id="map-north" aria-hidden="true"><span>N</span><i /></div>
    <div className="map-controls"><button type="button" aria-label="放大地图" onClick={() => adapter.current?.adjust(1)}>+</button>
      <button type="button" aria-label="缩小地图" onClick={() => adapter.current?.adjust(-1)}>−</button>
      <button type="button" aria-label="恢复地图全览" onClick={() => adapter.current?.adjust(0)}>⊙</button></div>
    <div className="map-legend" id="map-legend" />
  </div>;
}
