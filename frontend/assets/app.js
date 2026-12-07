import { RouteMap } from "./route-map.js";
import { initProduct } from "./product.js";

const $ = (id) => document.getElementById(id);
const text = (id, value) => { $(id).textContent = value; };
const storageKey = "tripflow.active-trip";
const currency = new Intl.NumberFormat("zh-CN", { style: "currency", currency: "CNY" });
const state = { health: null, demo: null, snapshot: null, day: 1, stop: "", draftVisible: false,
  busy: false, error: "", timer: null, refreshes: 0, sampleCity: "南京" };
const expenseNames = { tickets: "门票", local_transport: "市内交通", meals: "餐饮", lodging: "住宿", intercity: "跨城交通" };
const toolNames = { search_nearby: "周边搜索", get_poi_details: "地点详情", get_travel_times: "通勤耗时" };
const stepNames = { plan: "初次规划", parse: "需求解析", decision: "策略选择", tool: "工具调用",
  validate: "规则校验", clarification: "补充信息", confirmation: "请求确认", resume: "恢复执行", commit: "提交行程" };
const stepResults = { ok: "完成", reused: "复用", rejected: "未通过", error: "失败" };

function make(tag, value, className) {
  const element = document.createElement(tag);
  if (value !== undefined) element.textContent = value;
  if (className) element.className = className;
  return element;
}

const map = new RouteMap({
  stage: $("map-stage"), canvas: $("route-canvas"), pins: $("map-pins"), legend: $("map-legend"),
  layer: $("map-layer"), map: $("amap-view"), schematic: $("schematic"), north: $("map-north"),
}, (marker) => selectStop(marker.key));

function selectStop(key) {
  state.stop = key;
  map.select(key);
  for (const button of $("timeline-list").querySelectorAll("[data-stop-key]")) {
    button.setAttribute("aria-pressed", String(button.dataset.stopKey === key));
  }
}

const trip = () => state.snapshot?.trip;
const city = () => trip()?.intent.destination ?? state.sampleCity;
const modeLabels = { driving: "自驾", walking: "步行", transit: "公交地铁" };
const run = () => state.snapshot?.run;
const days = () => trip()?.days ?? [];
const currentDay = () => days().find((day) => day.day_index === state.day);
const product = initProduct({ $, api, send, currentDay,
  snapshot: () => state.snapshot, busy: () => state.busy });
const shortDate = (date) => date.slice(5).replace("-", "/");
function dateLabel(date, showYear = true) {
  const [year, month, day] = date.split("-").map(Number);
  return (showYear ? year + "年" : "") + month + "月" + day + "日";
}
const pathFor = (id) => "/api/trips/" + encodeURIComponent(id);
const money = (amount) => amount == null ? "—" : currency.format(Number(amount));

function renderHeader() {
  const mode = state.snapshot ?? state.health;
  text("mode-text", mode ? (mode.data_mode === "fixture" ? "固定地图" : "高德数据") + " · " +
    (mode.model_mode === "scripted" ? "固定模型" : "真实模型") : (state.error ? "服务连接异常" : "连接服务中"));
  $("connection").dataset.connected = state.health ? "yes" : state.error ? "no" : "";
  $("new-trip").hidden = !state.snapshot;
  $("new-trip").disabled = state.busy;
  $("version-block").hidden = !trip();
  text("version", trip() ? "v" + state.snapshot.version : "");
  document.querySelector(".page-top").dataset.city = city();
  text("trip-title", trip() ? city() + " " + trip().intent.days + " 日行程" : city() + "行程工作台");
  text("trip-period", days().length ? dateLabel(days()[0].date) + " – " + dateLabel(days().at(-1).date, days()[0].date.slice(0, 4) !== days().at(-1).date.slice(0, 4)) +
    "  ·  " + (modeLabels[trip().intent.transport_mode] ?? "自驾") + "  ·  " + trip().intent.lodging.name
    : city() + "市内 2～3 日 · 自驾、步行或公交地铁");
}

function renderTabs() {
  const tabs = $("day-tabs");
  tabs.hidden = !days().length;
  tabs.replaceChildren(...days().map((day) => {
    const button = make("button", undefined, "day-tab");
    button.type = "button";
    button.setAttribute("aria-pressed", String(day.day_index === state.day));
    button.dataset.day = String(day.day_index);
    button.dataset.affected = String([run()?.disruption?.affected_day, run()?.disruption?.destination_day].includes(day.day_index));
    button.append(make("strong", "第 " + day.day_index + " 天"), make("span", shortDate(day.date)));
    button.addEventListener("click", () => {
      state.day = day.day_index;
      state.draftVisible = false;
      state.stop = "";
      renderJourney();
      product.render();
      tabs.querySelector('[data-day="' + day.day_index + '"]')?.focus();
    });
    return button;
  }));
}

const atlasLabels = new Map([
  ["B001907TGR", ["南京博物院", [10, 17]]], ["B0019051A6", ["玄武湖", [12, -9]]],
  ["B0FFHVEECG", ["中山陵", [-18, -13]]], ["B0019135C5", ["长江路", [-36, -14]]],
  ["B00190B8ZD", ["朝天宫", [-45, -12]]], ["B00190536A", ["瞻园", [11, 16]]],
]);

function renderMap(day, proposal, shown) {
  const reference = state.demo?.city_places?.[city()] ?? state.demo?.places ?? [];
  if (!day) {
    const markers = reference.map((point) => {
      const label = atlasLabels.get(point.poi_id);
      return { ...point, key: point.poi_id, kind: "point", label: point.name,
        atlasLabel: label?.[0], labelOffset: label?.[1] };
    });
    text("map-caption", reference.length ? reference.length + " 个" + city() + "景点" : city() + "景点");
    map.setData({ reference, markers, lines: [], legend: [["point", "景点位置"]], selected: state.stop });
    return;
  }

  const lodging = trip().intent.lodging;
  const base = { ...lodging, key: lodging.poi_id, kind: "home", number: "住", label: "住宿 " + lodging.name };
  const route = (plan, kind) => ({ kind, points: plan.stops.length ? [lodging, ...plan.stops, lodging] : [] });
  const pending = proposal && run().status === "awaiting_confirmation";
  const committed = proposal && run().status === "completed";
  let lines = [route(day, "current")];
  let legend = [["current", "已提交路线"]];
  if (pending) {
    lines = [route(proposal.before_day, "prior"), route(proposal.after_day, "draft")];
    legend = [["prior", "已提交路线"], ["draft", "替代草案"]];
  } else if (committed) {
    lines = [route(proposal.before_day, "prior"), route(day, "current")];
    legend = [["prior", "变更前"], ["current", "已提交路线"]];
  }
  const markers = [base, ...shown.stops.map((stop, index) => ({
    ...stop, key: stop.poi_id, kind: state.draftVisible ? "draft" : "current", number: String(index + 1),
    label: "第 " + (index + 1) + " 站 " + stop.name,
  }))];
  text("map-caption", "第 " + day.day_index + " 天 · 按访问顺序连线");
  map.setData({ reference, markers, lines, legend, selected: state.stop });
}

function renderTimeline(day, canPreview) {
  const list = $("timeline-list");
  $("draft-toggle").hidden = !canPreview;
  text("draft-toggle", state.draftVisible ? "查看已提交行程" : "查看替代草案");
  $("draft-toggle").setAttribute("aria-pressed", String(state.draftVisible));
  list.hidden = !day?.stops.length;
  list.replaceChildren();
  if (!day) {
    text("timeline-caption", "生成行程后查看当天安排");
    return;
  }
  const prefix = state.draftVisible ? "替代草案" : "第 " + day.day_index + " 天";
  text("timeline-caption", day.stops.length ? prefix + " · 通勤 " + day.total_commute_min + " 分钟 · " +
    day.return_time + " 返回住宿" : prefix + " · 暂无景点安排");
  const required = new Set(trip().intent.must_visit_poi_ids);
  const event = run().disruption;
  for (const [i, stop] of day.stops.entries()) {
    const row = make("li", undefined, "stop");
    const button = make("button", undefined, "stop-button");
    button.type = "button";
    button.dataset.stopKey = stop.poi_id;
    button.setAttribute("aria-pressed", String(state.stop === stop.poi_id));
    const title = make("span", undefined, "stop-name");
    title.append(make("strong", stop.name));
    if (required.has(stop.poi_id)) title.append(make("span", "必去", "stop-required"));
    if (event?.type === "closure" && event.affected_day === day.day_index && event.target_poi_id === stop.poi_id) {
      title.append(make("span", "报告闭馆", "stop-required"));
    }
    const details = make("span", undefined, "stop-identity");
    const wait = stop.arrival_time === stop.visit_start_time ? "" : " · " + stop.arrival_time + " 到达后等候";
    details.append(title, make("span", stop.visit_start_time + "–" + stop.departure_time, "stop-time"),
      make("span", "上段通勤 " + stop.commute_from_prev_min + " 分钟" + wait, "stop-note"));
    button.append(make("span", String(i + 1), "visit-number" + (state.draftVisible ? " draft" : "")), details);
    button.addEventListener("click", () => selectStop(stop.poi_id));
    row.append(button);
    list.append(row);
  }
}

function renderChanges(proposal) {
  $("changes").hidden = !proposal;
  if (!proposal) return;
  const { before_day: before, after_day: after } = proposal;
  const status = run().status;
  const caption = status === "completed" ? "已提交到 v" + state.snapshot.version :
    status === "cancelled" ? "用户保留原行程" : status === "awaiting_confirmation" ? "草案待确认" : "原行程已保留";
  text("changes-caption", "第 " + after.day_index + " 天 · " + caption);
  const oldIds = new Set(before.stops.map((stop) => stop.poi_id));
  const newIds = new Set(after.stops.map((stop) => stop.poi_id));
  const grid = make("div", undefined, "comparison");
  for (const [item, label, kind] of [[before, "变更前", "before"], [after, status === "completed" ? "已提交的变更" : "替代草案", "after"]]) {
    const box = make("div", undefined, "compare-side " + kind);
    const list = make("ol");
    const otherIds = kind === "before" ? newIds : oldIds;
    for (const stop of item.stops) {
      const entry = make("li", stop.name);
      if (!otherIds.has(stop.poi_id)) {
        entry.dataset.change = kind === "before" ? "removed" : "added";
        entry.append(make("span", kind === "before" ? "移除" : "新增", "change-label"));
      }
      list.append(entry);
    }
    box.append(make("h3", label), list, make("p", "通勤 " + item.total_commute_min + " 分钟 · " + item.return_time + " 返回"));
    grid.append(box);
  }
  const diff = after.total_commute_min - before.total_commute_min;
  const commute = diff ? "通勤" + (diff > 0 ? "增加 " : "减少 ") + Math.abs(diff) + " 分钟。" : "通勤分钟数持平。";
  const fee = before.estimated_cost != null && after.estimated_cost != null
    ? "单日估算 " + money(before.estimated_cost) + " 至 " + money(after.estimated_cost) + "。"
    : proposal.budget_after.needs_confirmation ? "门票及通勤费用待核实。" : "预算已重新汇总。";
  $("change-details").replaceChildren(grid, make("p", commute + fee, "compare-foot"));
}

function renderBudget() {
  const budget = trip()?.budget;
  $("budget").hidden = !budget;
  if (!budget) return;
  text("budget-status", budget.known_over_limit ? "已知费用超限" : budget.needs_confirmation ? "待确认" : "已汇总");
  text("budget-caption", "已提交行程的费用");
  const known = budget.items.some((item) => !item.estimated) ? money(budget.known_total) : "—";
  const estimated = budget.items.some((item) => item.estimated) ? money(budget.estimated_total) : "—";
  $("budget-figures").replaceChildren(...[["预算上限", money(budget.limit)], ["已知小计", known], ["估算小计", estimated]]
    .map(([label, value]) => {
      const figure = make("div", undefined, "budget-figure");
      figure.append(make("span", label), make("strong", value));
      return figure;
    }));
  const missing = budget.missing_items.map((item) => expenseNames[item] ?? item);
  const note = missing.length ? "待核实费用 · " + missing.join("、") : budget.needs_confirmation ? "请确认预算范围或估算费用。" : "";
  $("budget-missing").hidden = !note;
  text("budget-missing", note);
}

function renderJourney() {
  const day = currentDay();
  const latest = run()?.proposal;
  const change = latest && [latest, ...(latest.additional_days ?? [])].find((item) => item.after_day.day_index === state.day);
  const proposal = change ? { ...latest, ...change } : null;
  const canPreview = Boolean(proposal && run().status === "awaiting_confirmation");
  if (!canPreview) state.draftVisible = false;
  const shown = state.draftVisible ? proposal.after_day : day;
  renderTabs();
  renderMap(day, proposal, shown);
  renderTimeline(shown, canPreview);
  renderChanges(proposal);
  renderBudget();
}

function simulationTarget() {
  if (!days().length) return null;
  const required = new Set(trip().intent.must_visit_poi_ids);
  const fixture = days().find((day) => day.day_index === 2);
  const ordered = state.snapshot.data_mode === "fixture" && fixture ? [fixture, ...days()] : days();
  for (const day of ordered) {
    const stop = day.stops.find((item) => required.has(item.poi_id));
    if (stop) return { day, stop };
  }
  const day = currentDay()?.stops.length ? currentDay() : days().find((item) => item.stops.length);
  return day ? { day, stop: day.stops[0] } : null;
}

function renderTrace() {
  const trace = run()?.trace ?? [];
  $("records").hidden = !trace.length;
  text("record-count", trace.length + " 步");
  text("records-caption", run()?.kind === "replan" ? "本次重排" : "初次规划");
  $("record-list").replaceChildren(...trace.map((step) => {
    const li = make("li", undefined, "record");
    const row = make("div", undefined, "record-head");
    const label = step.tool_name ? toolNames[step.tool_name] ?? step.tool_name : stepNames[step.kind] ?? step.kind;
    const result = make("span", stepResults[step.status] ?? step.status, "record-result");
    result.dataset.status = step.status;
    row.append(make("span", String(step.step).padStart(2, "0"), "record-index"), make("strong", label),
      result, make("span", step.duration_ms + " ms", "record-duration"));
    li.append(row, make("p", step.summary));
    return li;
  }));
}

function renderAssistant() {
  const pending = run()?.pending;
  const clarification = pending?.type === "clarification";
  const confirmation = pending?.type === "confirmation";
  const blocked = state.busy || !state.health;
  text("assistant-caption", trip() ? "报告下雨、闭馆或具体返程时间" : "填写目的地、日期和住宿位置");
  $("message-form").hidden = confirmation;
  text("message-label", clarification ? "补充信息" : trip() ? "调整需求" : "旅行需求");
  text("submit", state.busy ? "处理中…" : clarification ? "提交补充信息" : trip() ? "生成调整方案" : "生成行程");
  $("message").placeholder = clarification ? "在这里补充所需信息" :
    trip() ? "例如：第 2 天下雨，15:00 前回到住宿地点" : "例如：南京玩三天，喜欢历史，南京博物院必去";
  $("use-example").hidden = Boolean(trip() || pending);
  $("use-example").disabled = blocked || !state.demo;
  $("use-suzhou-example").hidden = Boolean(trip() || pending);
  $("use-suzhou-example").disabled = blocked || !state.demo?.examples?.["苏州"];
  $("cancel").hidden = !clarification;
  $("pending-card").hidden = !pending;
  $("confirmation-buttons").hidden = !confirmation;
  for (const id of ["message", "submit", "cancel", "approve", "reject", "simulate", "reload-trip"]) $(id).disabled = blocked;
  if (pending) {
    text("pending-title", confirmation ?
      (run().disruption?.type === "move" ? "跨日调整 · 待确认" : "替换必去景点 · 待确认")
      : "需要补充信息");
    text("pending-message", pending.message);
  }
  const proposal = run()?.proposal?.additional_days?.[0] ?? run()?.proposal;
  const original = new Set(proposal?.before_day.stops.map((stop) => stop.poi_id) ?? []);
  const added = proposal?.after_day.stops.filter((stop) => !original.has(stop.poi_id)) ?? [];
  $("pending-difference").hidden = !confirmation || !added.length;
  text("pending-difference", confirmation && added.length ? "加入 " + added.map((stop) => stop.name).join("、") +
    " · " + proposal.after_day.return_time + " 返回住宿" : "");
  const target = simulationTarget();
  $("simulation").hidden = Boolean(pending) || !target;
  if (target) {
    text("simulate-label", "模拟第 " + target.day.day_index + " 天闭馆");
    text("simulate-target", target.stop.name);
  }
  const status = run()?.status;
  let note = "";
  let warning = false;
  if (state.busy || status === "running") note = trip() ? "Agent 正在处理，保留已提交行程。" : "正在准备行程…";
  else if (status === "cancelled") note = trip() ? "保留原行程 · v" + state.snapshot.version : "已取消本次规划。";
  else if (status === "upstream_unavailable" || status === "no_feasible_plan") {
    warning = true;
    note = (trip() ? "已保留原行程。 " : "") + (run().issues?.[0]?.message ?? "暂无可行方案，请调整要求后重试。");
  } else if (run()?.kind === "replan" && status === "completed") {
    const change = run().disruption;
    const adjusted = [change.affected_day, change.destination_day].filter(Boolean).sort((left, right) => left - right);
    note = "已更新第 " + adjusted.join("、") + " 天 · v" + state.snapshot.version;
  } else if (run()?.kind === "plan" && status === "completed") {
    note = run().issues?.find((issue) => issue.code === "check_date_exceptions")?.message ?? "";
  }
  $("session-status").hidden = !note;
  $("session-status").dataset.type = warning ? "warning" : "normal";
  text("session-status", note);
  $("error-box").hidden = !state.error;
  text("error-text", state.error);
  $("reload-trip").hidden = !state.snapshot;
  renderTrace();
  product.render();
}

function render() { renderHeader(); renderJourney(); renderAssistant(); }

async function api(path, body, method = "POST") {
  let response;
  try {
    response = await fetch(path, body === undefined ? { cache: "no-store" } : {
      method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
  } catch {
    throw new Error("暂时无法连接 TripFlow 服务，请检查服务是否运行。");
  }
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(payload.error?.message ?? "服务请求失败，请稍后重试。");
    error.status = response.status;
    throw error;
  }
  return payload;
}

function remember(id) {
  const url = new URL(location.href);
  if (id) url.searchParams.set("trip", id);
  else url.searchParams.delete("trip");
  history.replaceState(null, "", url);
  try {
    if (id) localStorage.setItem(storageKey, id);
    else localStorage.removeItem(storageKey);
  } catch {
    // The URL also retains the current session.
  }
}

function restoreId() {
  const linked = new URL(location.href).searchParams.get("trip");
  if (linked) return linked;
  try { return localStorage.getItem(storageKey); } catch { return null; }
}

function accept(next, focusAffected = false) {
  const differentRun = run()?.run_id !== next.run.run_id;
  if (differentRun || run()?.pending?.request_id !== next.run.pending?.request_id) {
    state.stop = "";
    state.draftVisible = false;
  }
  state.snapshot = next;
  if ((focusAffected || differentRun) && next.run.disruption) state.day = next.run.disruption.affected_day;
  if (!currentDay()) state.day = days()[0]?.day_index ?? 1;
  remember(next.thread_id);
  scheduleRead();
}

function scheduleRead() {
  clearTimeout(state.timer);
  if (run()?.status !== "running" || state.refreshes >= 30) return;
  const id = state.snapshot.thread_id;
  state.timer = setTimeout(async () => {
    if (state.snapshot?.thread_id !== id) return;
    if (state.busy) { scheduleRead(); return; }
    const previous = state.snapshot;
    state.refreshes += 1;
    try {
      const next = await api(pathFor(id) + "/state");
      if (state.snapshot === previous && !state.busy) {
        accept(next);
        render();
      }
    } catch (error) {
      if (state.snapshot === previous && !state.busy) {
        state.error = error.message;
        renderAssistant();
      }
    }
  }, 1800);
}

async function perform(request, { clear = false, focusAffected = true } = {}) {
  if (state.busy || !state.health) return;
  state.busy = true;
  state.error = "";
  state.refreshes = 0;
  renderHeader();
  renderAssistant();
  try {
    accept(await request(), focusAffected);
    if (clear) $("message").value = "";
  } catch (error) {
    state.error = error.message;
    if (error.status === 409 && state.snapshot) {
      try { accept(await api(pathFor(state.snapshot.thread_id) + "/state")); } catch { /* keep the last view */ }
    }
  } finally {
    state.busy = false;
    render();
  }
}

function respond(action, answer) {
  const snapshot = state.snapshot;
  const pending = snapshot?.run.pending;
  if (!pending) return;
  const response = action === "answer" ? { action, text: answer } : { action };
  return perform(() => api(pathFor(snapshot.thread_id) + "/resume", {
    run_id: snapshot.run.run_id, request_id: pending.request_id, expected_version: snapshot.version, response,
  }), { clear: action === "answer" });
}

function send(message) {
  if (run()?.pending?.type === "clarification") return respond("answer", message);
  if (run()?.pending) return;
  if (!trip()) return perform(() => api("/api/trips", { message }), { clear: true });
  const { thread_id: id, version } = state.snapshot;
  return perform(() => api(pathFor(id) + "/replan", { message, expected_version: version }), { clear: true });
}

$("message-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const message = $("message").value.trim();
  if (message) send(message);
});
function fillExample(selected) {
  state.sampleCity = selected;
  $("message").value = state.demo.examples?.[selected] ?? state.demo.example_message;
  render();
  $("message").focus();
}
$("use-example").addEventListener("click", () => fillExample("南京"));
$("use-suzhou-example").addEventListener("click", () => fillExample("苏州"));
$("simulate").addEventListener("click", () => {
  const target = simulationTarget();
  if (target) send("第" + target.day.day_index + "天的" + target.stop.name + "临时闭馆了，帮我找个顺路的室内景点");
});
$("approve").addEventListener("click", () => respond("approve"));
$("reject").addEventListener("click", () => respond("reject"));
$("cancel").addEventListener("click", () => respond("cancel"));
$("reload-trip").addEventListener("click", () => {
  if (state.snapshot) perform(() => api(pathFor(state.snapshot.thread_id) + "/state"), { focusAffected: false });
});
$("new-trip").addEventListener("click", () => {
  clearTimeout(state.timer);
  Object.assign(state, { snapshot: null, day: 1, draftVisible: false, stop: "", error: "" });
  $("message").value = "";
  remember(null);
  render();
  $("message").focus();
});
$("draft-toggle").addEventListener("click", () => {
  state.draftVisible = !state.draftVisible;
  state.stop = "";
  renderJourney();
});
$("map-zoom-in").addEventListener("click", () => map.adjust(1));
$("map-zoom-out").addEventListener("click", () => map.adjust(-1));
$("map-fit").addEventListener("click", () => map.adjust(0));

async function initialize() {
  state.busy = true;
  render();
  try {
    [state.health, state.demo] = await Promise.all([api("/api/health"), api("/api/demo")]);
    const id = restoreId();
    if (id) {
      try { accept(await api(pathFor(id) + "/state"), true); } catch (error) {
        if (error.status === 404) remember(null);
        state.error = error.message;
      }
    }
    map.enableOnline(state.demo.map);
  } catch (error) {
    state.error = error.message;
  } finally {
    state.busy = false;
    render();
  }
}

initialize();
