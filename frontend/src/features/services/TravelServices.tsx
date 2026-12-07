import { useEffect, useRef, useState, type FormEvent } from "react";
import { api, money, readStored, writeStored } from "../../lib/api";

interface Link { label: string; url: string }
interface ServiceResult {
  options: { id: string; name: string; description: string; address?: string; opening_hours?: string;
    duration_min?: number; regular_open_on_date?: boolean; links?: Link[]; sources?: { name: string; url: string }[];
    price: { status: string; amount_fen?: number; range_fen?: number[]; scope?: string };
  }[];
  notes: string[]; links: Link[];
}
interface Booking {
  id: string; product_name: string; date: string; quantity: number; total_fen: number; status: string;
}
interface Product { id: string; name: string; unit_price_fen: number }
type Category = "lodging" | "transport" | "attractions" | "booking";
const root = "/api/travel-services";
const bookings = root + "/sandbox/bookings";
const statuses: Record<string, string> = { awaiting_confirmation: "待确认", reserved: "已预订", paid: "已模拟支付", cancelled: "已取消", refunded: "已模拟退款" };
const categories: [Category, string][] = [["lodging", "住宿"], ["transport", "跨城交通"], ["attractions", "开放与票价"], ["booking", "预订沙箱"]];

export function TravelServices({ city, date }: { city: string; date: string }) {
  const [category, setCategory] = useState<Category>("lodging");
  const [result, setResult] = useState<ServiceResult | null>(null);
  const [order, setOrder] = useState<Booking | null>(null);
  const [products, setProducts] = useState<Product[]>([]);
  const [working, setWorking] = useState(false);
  const [error, setError] = useState("");
  const revision = useRef(0);
  const quote = useRef<{ fields: string; id: string } | null>(null);

  useEffect(() => {
    const current = ++revision.current;
    setResult(null);
    setError("");
    setWorking(false);
    if (category !== "booking") return;
    setWorking(true);
    async function load() {
      try {
        const catalog = await api<{ products: Product[] }>(root + "/sandbox/catalog");
        if (current !== revision.current) return;
        setProducts(catalog.products);
        const id = readStored("tripflow.sandbox-booking");
        if (id) {
          try {
            const saved = await api<Booking>(bookings + "/" + encodeURIComponent(id));
            if (current === revision.current) setOrder(saved);
          } catch { if (current === revision.current) setOrder(null); }
        }
      } catch (failure) { if (current === revision.current) setError((failure as Error).message); }
      finally { if (current === revision.current) setWorking(false); }
    }
    void load();
  }, [category, city]);

  function storeOrder(next: Booking) {
    setOrder(next);
    writeStored("tripflow.sandbox-booking", next.id);
  }
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (working) return;
    const current = revision.current;
    const values = Object.fromEntries(new FormData(event.currentTarget)) as Record<string, string>;
    setWorking(true);
    setError("");
    setResult(null);
    try {
      if (category === "booking") {
        const fields = { ...values, quantity: Number(values.quantity) };
        const serialized = JSON.stringify(fields);
        if (quote.current?.fields !== serialized) quote.current = { fields: serialized, id: crypto.randomUUID() };
        const quoteId = quote.current.id;
        const next = await api<Booking>(bookings, { ...fields, idempotency_key: quoteId });
        writeStored("tripflow.sandbox-booking", next.id);
        if (current === revision.current) setOrder(next);
        if (quote.current?.id === quoteId) quote.current = null;
      } else {
        const next = await api<ServiceResult>(root + "/" + category + "?" + new URLSearchParams(values));
        if (current === revision.current) setResult(next);
      }
    } catch (failure) { if (current === revision.current) setError((failure as Error).message); }
    finally { if (current === revision.current) setWorking(false); }
  }
  async function changeOrder(action: string) {
    if (!order || working) return;
    const current = revision.current;
    setWorking(true);
    setError("");
    try {
      const next = await api<Booking>(bookings + "/" + encodeURIComponent(order.id) + "/" + action,
        action === "cancel" ? {} : { confirmed_total_fen: order.total_fen });
      if (current === revision.current) storeOrder(next);
      else writeStored("tripflow.sandbox-booking", next.id);
    } catch (failure) { if (current === revision.current) setError((failure as Error).message); }
    finally { if (current === revision.current) setWorking(false); }
  }

  return <section className="panel product-tools" id="travel-services" aria-labelledby="services-title">
    <div className="section-head"><div><h2 id="services-title">出行服务</h2><p>住宿、跨城交通和景点资料</p></div></div>
    <div className="product-body">
      <nav id="service-tabs" className="service-tabs" aria-label="出行服务分类">{categories.map(([value, label]) =>
        <button key={value} type="button" className="button outline" data-service={value} aria-pressed={category === value} onClick={() => setCategory(value)}>{label}</button>)}</nav>
      <form id="service-form" className="tool-form" onSubmit={(event) => void submit(event)} key={category + city + date}>
        {category === "booking" ? <>
          <label>沙箱商品<select name="product_id" required disabled={working || !products.length}>{products.map((product) =>
            <option key={product.id} value={product.id}>{product.name} · {money(product.unit_price_fen / 100)}</option>)}</select></label>
          <label>日期<input type="date" name="date" defaultValue={date} required /></label>
          <label>数量<input name="quantity" type="number" min="1" max="10" defaultValue="1" required /></label>
        </> : category === "transport" ? <>
          <CitySelect name="origin" label="出发城市" value={city === "南京" ? "苏州" : "南京"} />
          <CitySelect name="destination" label="目的城市" value={city} />
          <label>日期<input type="date" name="date" defaultValue={date} required /></label>
        </> : <>
          <CitySelect name="city" label="城市" value={city} />
          <label>日期<input type="date" name="date" defaultValue={date} required /></label>
          <label>{category === "lodging" ? "住宿区域" : "景点名称"}<input type="text" name={category === "lodging" ? "area" : "query"} maxLength={50} /></label>
        </>}
        <button type="submit" className="button primary" disabled={working || (category === "booking" && !products.length)}>{category === "booking" ? "创建沙箱订单" : "查询"}</button>
      </form>
      <div id="service-results" className="service-results" aria-live="polite">
        {error && <p role="alert">{error}</p>}
        {working && <p>正在处理…</p>}
        {category === "booking" && order && <article><strong>{order.product_name}</strong>
          <p>{order.date} · {order.quantity} 份 · {money(order.total_fen / 100)} · {statuses[order.status] ?? order.status}</p>
          <p>沙箱订单 · 模拟库存与交易</p><div className="form-actions">
            {order.status === "awaiting_confirmation" && <button className="button primary" type="button" disabled={working} onClick={() => void changeOrder("confirm")}>确认预订 {money(order.total_fen / 100)}</button>}
            {order.status === "reserved" && <button className="button primary" type="button" disabled={working} onClick={() => void changeOrder("pay")}>模拟支付 {money(order.total_fen / 100)}</button>}
            {["awaiting_confirmation", "reserved", "paid"].includes(order.status) && <button className="button outline" type="button" disabled={working} onClick={() => void changeOrder("cancel")}>{order.status === "paid" ? "模拟退款" : "取消订单"}</button>}
          </div></article>}
        {category !== "booking" && result && <>
          {result.options.map((item) => <article key={item.id}><strong>{item.name}</strong><p>{item.description}</p>
            <p>{[item.address, item.regular_open_on_date === false ? "所选日期按常规时段休馆" : item.opening_hours,
              item.duration_min != null ? `约 ${item.duration_min} 分钟` : "", listedPrice(item.price), "余量待核实"].filter(Boolean).join(" · ")}</p>
            <Links items={[...(item.links ?? []), ...(item.sources ?? []).map((source) => ({ label: source.name, url: source.url }))]} />
          </article>)}
          {result.notes.map((note, index) => <p key={index}>{note}</p>)}<Links items={result.links} />
        </>}
      </div>
    </div>
  </section>;
}
function CitySelect({ name, label, value }: { name: string; label: string; value: string }) {
  return <label>{label}<select name={name} defaultValue={value}><option>南京</option><option>苏州</option></select></label>;
}
function Links({ items }: { items: Link[] }) {
  return <div className="service-links">{items.filter((item) => /^https?:\/\//i.test(item.url)).map((item, index) =>
    <a key={index} href={item.url} target="_blank" rel="noopener noreferrer">{item.label}</a>)}</div>;
}
function listedPrice(price: ServiceResult["options"][number]["price"]) {
  const value = price.amount_fen != null ? money(price.amount_fen / 100) : price.range_fen ? price.range_fen.map((amount) => money(amount / 100)).join("–") : "价格待核实";
  return price.status === "published" ? ["公开价 " + value, price.scope].filter(Boolean).join(" · ") : value;
}
