const serviceRoot = "/api/travel-services";
const bookingRoot = serviceRoot + "/sandbox/bookings";
const currencies = new Intl.NumberFormat("zh-CN", { style: "currency", currency: "CNY" });
const weatherPath = (thread) => "/api/trips/" + encodeURIComponent(thread) + "/weather";
const labelFor = { awaiting_confirmation: "待确认", reserved: "已预订", paid: "已模拟支付",
  cancelled: "已取消", refunded: "已模拟退款" };

function el(tag, text, className) {
  const item = document.createElement(tag);
  if (text != null) item.textContent = text;
  if (className) item.className = className;
  return item;
}

function button(text, handler, primary = false) {
  const item = el("button", text, "button " + (primary ? "primary" : "outline"));
  item.type = "button";
  item.addEventListener("click", handler);
  return item;
}

function selector(name, choices, selected) {
  const control = el("select");
  control.name = name;
  for (const [value, label] of choices) control.add(new Option(label, value));
  if (choices.some(([value]) => value === selected)) control.value = selected;
  return control;
}

function input(name, type, value) {
  const control = el("input");
  control.name = name;
  control.type = type;
  control.value = value;
  return control;
}

function field(label, control) {
  const group = el("label", label);
  group.append(control);
  return group;
}

function links(items) {
  const result = el("div", null, "service-links");
  for (const item of items ?? []) {
    try {
      const url = new URL(item.url);
      if (!["https:", "http:"].includes(url.protocol)) continue;
      const link = el("a", item.label);
      link.href = url.href;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      result.append(link);
    } catch { /* Invalid source URLs cannot be opened. */ }
  }
  return result;
}

function price(value) {
  const format = (amount) => currencies.format(amount / 100);
  if (value.amount_fen != null) return format(value.amount_fen);
  if (value.range_fen) return value.range_fen.map(format).join("–");
  return "价格待核实";
}

export function initProduct({ $, api, send, snapshot, currentDay, busy }) {
  let activeThread = null;
  let weather = null;
  let weatherBusy = false;
  let toolKey = "";
  let preferredCity = "南京";
  let activeService = "lodging";
  let displayed = false;
  let serviceRevision = 0;
  let order = null;
  let bookingBusy = false;
  let quoteKey = null;
  const serviceForm = $("service-form");
  const serviceResults = $("service-results");
  const cities = [["南京", "南京"], ["苏州", "苏州"]];

  function renderWeather() {
    const available = Boolean(snapshot()?.trip);
    $("weather-panel").hidden = !available;
    $("weather-toggle").textContent = weather?.enabled ? "关闭监控" : "开启监控";
    $("weather-toggle").disabled = weatherBusy;
    $("weather-check").disabled = weatherBusy;
    $("weather-message").textContent = weather?.message || "根据行程日期查询预报";
    const rows = (weather?.days ?? []).map((item) => {
      const row = el("li", "第 " + item.day_index + " 天 · " + (item.condition ?? "预报未覆盖"));
      if (item.needs_attention) {
        const action = button("按天气调整", () => send("第" + item.day_index + "天下雨，换成室内"));
        action.disabled = busy() || Boolean(snapshot()?.run.pending);
        row.append(action);
      }
      return row;
    });
    $("weather-list").replaceChildren(...rows);
  }

  async function readWeather(thread = activeThread) {
    if (!thread || weatherBusy) return;
    try {
      const result = await api(weatherPath(thread));
      if (thread === activeThread) { weather = result; renderWeather(); }
    } catch (error) {
      if (thread === activeThread) $("weather-message").textContent = error.message;
    }
  }

  async function updateWeather(method) {
    const thread = activeThread;
    if (!thread || weatherBusy) return;
    weatherBusy = true;
    renderWeather();
    try {
      const endpoint = weatherPath(thread);
      const result = method === "PUT" ? await api(endpoint, { enabled: !weather?.enabled }, "PUT")
        : await api(endpoint + "/check", {});
      if (thread === activeThread) weather = result;
    } catch (error) {
      if (thread === activeThread) weather = { ...weather, message: error.message };
    } finally {
      weatherBusy = false;
      renderWeather();
    }
  }

  $("weather-toggle").addEventListener("click", () => updateWeather("PUT"));
  $("weather-check").addEventListener("click", () => updateWeather("POST"));
  setInterval(() => { if (weather?.enabled && !document.hidden) readWeather(); }, 15000);

  function renderTools() {
    const current = currentDay();
    const currentTrip = snapshot()?.trip;
    $("trip-tools").hidden = !current || !currentTrip;
    if (!current || !currentTrip) return;
    $("trip-tools-day").textContent = "第 " + current.day_index + " 天";
    const key = [snapshot().thread_id, snapshot().version, current.day_index].join(":");
    if (toolKey !== key) {
      toolKey = key;
      $("move-stop").replaceChildren(...current.stops.map((stop) => new Option(stop.name, stop.name)));
      $("move-day").replaceChildren(...currentTrip.days.filter((day) => day.day_index !== current.day_index)
        .map((day) => new Option("第 " + day.day_index + " 天", day.day_index)));
    }
    const blocked = busy() || Boolean(snapshot().run.pending);
    $("move-form").querySelector("button").disabled = blocked || !current.stops.length || !$("move-day").value;
    $("delay-form").querySelector("button").disabled = blocked;
  }

  $("move-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const day = currentDay();
    if (day && $("move-stop").value && $("move-day").value) {
      send("把第" + day.day_index + "天的" + $("move-stop").value + "移到第" + $("move-day").value + "天");
    }
  });
  $("delay-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const day = currentDay();
    if (day) send("第" + day.day_index + "天出发延误" + $("delay-minutes").value + "分钟");
  });

  function resultsView(result) {
    const content = (result.options ?? []).map((item) => {
      const box = el("article");
      const listedPrice = item.price.status === "published"
        ? ["公开价 " + price(item.price), item.price.scope].filter(Boolean).join(" · ") : price(item.price);
      const hours = item.regular_open_on_date === false ? "所选日期按常规时段休馆" : item.opening_hours;
      const pieces = [item.address, hours, item.duration_min != null ? "约 " + item.duration_min + " 分钟" : null,
        listedPrice, "余量待核实"];
      box.append(el("strong", item.name), el("p", item.description), el("p", pieces.filter(Boolean).join(" · ")));
      const sources = (item.sources ?? []).map(({ name, url }) => ({ label: name, url }));
      if (item.links?.length || sources.length) box.append(links([...(item.links ?? []), ...sources]));
      return box;
    });
    const notes = result.notes ?? [];
    serviceResults.replaceChildren(...content, ...notes.map((note) => el("p", note)), links(result.links));
  }

  function bookingView() {
    if (!order) { serviceResults.replaceChildren(); return; }
    const total = currencies.format(order.total_fen / 100);
    const detail = el("article");
    detail.append(el("strong", order.product_name),
      el("p", order.date + " · " + order.quantity + " 份 · " + total + " · " + labelFor[order.status]),
      el("p", "沙箱订单 · 模拟库存与交易"));
    const actions = el("div", null, "form-actions");
    if (order.status === "awaiting_confirmation") {
      actions.append(button("确认预订 " + total, () => changeBooking("confirm"), true));
    }
    if (order.status === "reserved") {
      actions.append(button("模拟支付 " + total, () => changeBooking("pay"), true));
    }
    if (["awaiting_confirmation", "reserved", "paid"].includes(order.status)) {
      actions.append(button(order.status === "paid" ? "模拟退款" : "取消订单", () => changeBooking("cancel")));
    }
    detail.append(actions);
    serviceResults.replaceChildren(detail);
  }

  function storeOrder(next) {
    order = next;
    try { localStorage.setItem("tripflow.sandbox-booking", order.id); } catch { /* Storage is optional. */ }
  }

  async function changeBooking(action) {
    if (bookingBusy) return;
    bookingBusy = true;
    for (const control of serviceResults.querySelectorAll("button")) control.disabled = true;
    try {
      const next = await api(bookingRoot + "/" + encodeURIComponent(order.id) + "/" + action,
        action === "cancel" ? {} : { confirmed_total_fen: order.total_fen });
      storeOrder(next);
      if (activeService === "booking") bookingView();
    } catch (error) {
      if (activeService === "booking") {
        bookingView();
        serviceResults.append(el("p", error.message));
      }
    } finally { bookingBusy = false; }
  }

  async function bookingControls(date, revision) {
    const catalog = await api(serviceRoot + "/sandbox/catalog");
    if (revision !== serviceRevision) return;
    const products = catalog.products.map((item) =>
      [item.id, item.name + " · " + currencies.format(item.unit_price_fen / 100)]);
    const qty = input("quantity", "number", "1");
    qty.min = "1";
    qty.max = "10";
    qty.required = true;
    serviceForm.append(field("沙箱商品", selector("product_id", products)), field("日期", date), field("数量", qty));
    if (!order) {
      let id;
      try { id = localStorage.getItem("tripflow.sandbox-booking"); } catch { /* Storage is optional. */ }
      if (id) try { order = await api(bookingRoot + "/" + encodeURIComponent(id)); } catch { /* The order may have expired. */ }
    }
    if (revision === serviceRevision) bookingView();
  }

  async function configure() {
    const revision = ++serviceRevision;
    const trip = snapshot()?.trip;
    const city = trip?.intent.destination ?? preferredCity;
    const date = input("date", "date", trip?.intent.start_date ?? "2027-01-16");
    date.required = true;
    serviceForm.replaceChildren();
    serviceResults.replaceChildren();
    for (const item of $("service-tabs").querySelectorAll("[data-service]")) {
      item.setAttribute("aria-pressed", String(item.dataset.service === activeService));
    }
    if (activeService === "booking") {
      try { await bookingControls(date, revision); }
      catch (error) { if (revision === serviceRevision) serviceResults.replaceChildren(el("p", error.message)); }
      if (revision !== serviceRevision || !serviceForm.children.length) return;
    } else if (activeService === "transport") {
      serviceForm.append(field("出发城市", selector("origin", cities, city === "南京" ? "苏州" : "南京")),
                         field("目的城市", selector("destination", cities, city)), field("日期", date));
    } else {
      const query = activeService === "lodging" ? "area" : "query";
      const description = activeService === "lodging" ? "住宿区域" : "景点名称";
      const location = input(query, "text", "");
      location.maxLength = 50;
      serviceForm.append(field("城市", selector("city", cities, city)), field("日期", date), field(description, location));
    }
    const submit = el("button", activeService === "booking" ? "创建沙箱订单" : "查询", "button primary");
    submit.type = "submit";
    serviceForm.append(submit);
  }

  $("service-tabs").addEventListener("click", (event) => {
    const selected = event.target.closest("[data-service]");
    if (selected) { activeService = selected.dataset.service; configure(); }
  });

  serviceForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const revision = serviceRevision;
    const service = activeService;
    const submit = serviceForm.querySelector('[type="submit"]');
    if (submit.disabled || bookingBusy) return;
    submit.disabled = true;
    const values = Object.fromEntries(new FormData(serviceForm));
    serviceResults.replaceChildren(el("p", "正在处理…"));
    try {
      if (service === "booking") {
        const fields = { ...values, quantity: Number(values.quantity) };
        const key = JSON.stringify(fields);
        if (quoteKey?.key !== key) quoteKey = { key, id: crypto.randomUUID() };
        const next = await api(bookingRoot, { ...fields, idempotency_key: quoteKey.id });
        storeOrder(next);
        quoteKey = null;
        if (revision === serviceRevision) bookingView();
      } else {
        const result = await api(serviceRoot + "/" + service + "?" + new URLSearchParams(values));
        if (revision === serviceRevision) resultsView(result);
      }
    } catch (error) {
      if (revision === serviceRevision) serviceResults.replaceChildren(el("p", error.message));
    } finally { submit.disabled = false; }
  });

  return {
    render() {
      const thread = snapshot()?.trip ? snapshot().thread_id : null;
      if (thread !== activeThread) {
        activeThread = thread;
        weather = null;
        if (thread) readWeather(thread);
      }
      const city = snapshot()?.trip?.intent.destination;
      if (!displayed || (city && city !== preferredCity)) {
        displayed = true;
        if (city) preferredCity = city;
        configure();
      }
      renderWeather();
      renderTools();
      $("copilot-link").href = snapshot() ? "/copilot?trip=" + encodeURIComponent(snapshot().thread_id) : "/copilot";
    },
  };
}
