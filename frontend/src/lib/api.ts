/** HTTP 请求封装、localStorage 安全读写与货币格式化工具。 */
export class ApiError extends Error {
  constructor(message: string, public status: number) { super(message); }
}

/** 统一发送 JSON 请求或无缓存 GET 请求，并把后端错误载荷规范化为 ApiError。 */
export async function api<T>(path: string, body?: unknown, method = "POST"): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, body === undefined ? { cache: "no-store" } : {
      method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
  } catch {
    throw new ApiError("暂时无法连接 TripFlow 服务，请检查服务是否运行。", 0);
  }
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) throw new ApiError(payload.error?.message ?? payload.detail ?? "请求未完成，请刷新后重试。", response.status);
  return payload as T;
}

export function readStored(key: string) {
  try { return localStorage.getItem(key); } catch { return null; }
}
export function writeStored(key: string, value: string | null) {
  try { if (value) localStorage.setItem(key, value); else localStorage.removeItem(key); } catch { /* Storage may be disabled. */ }
}
export const tripPath = (thread: string) => "/api/trips/" + encodeURIComponent(thread);
export const money = (value: string | number | null | undefined) => value == null ? "—" :
  new Intl.NumberFormat("zh-CN", { style: "currency", currency: "CNY" }).format(Number(value));
