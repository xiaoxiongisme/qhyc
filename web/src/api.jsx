// 统一 API 客户端：同源部署（FastAPI 静态托管），相对路径即可
//
// 鉴权（CL-20261201-01 整改）：密钥不再打包进前端 bundle（历史曾把
//   INTEGRATION_API_KEY 通过 VITE_API_KEY 构建注入，泄露进浏览器可下载的 JS）。
//   现改为同源 httpOnly 会话 Cookie：前端调 /auth/login 用 API Key 换会话，
//   之后 fetch 自动携带同源 Cookie（credentials 默认 same-origin）。
//   密钥只存服务端，永不落前端构建产物。

async function request(path, options = {}) {
  const res = await fetch(path, {
    credentials: "same-origin",
    ...options,
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
  });
  if (res.status === 401 || res.status === 403) {
    // 会话失效/未登录：广播全局事件，由 App 回落登录界面
    window.dispatchEvent(new Event("qhyc:auth-required"));
    const err = new Error(`${res.status}: 未鉴权或会话过期，请重新登录`);
    err.authRequired = true;
    throw err;
  }
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const j = await res.json();
      detail = j.detail || detail;
    } catch {}
    throw new Error(`${res.status}: ${detail}`);
  }
  return res.json();
}

export async function getJSON(path) {
  return request(path);
}

export async function postJSON(path, body = {}) {
  return request(path, { method: "POST", body: JSON.stringify(body) });
}

// 登录：用 API Key 换 httpOnly 会话 Cookie（成功返回 {ok, ttl_seconds}）
export async function login(apiKey) {
  return postJSON("/auth/login", { api_key: apiKey });
}

export function fmtPct(v, digits = 2) {
  if (v === null || v === undefined || Number.isNaN(v)) return "—";
  return `${Number(v).toFixed(digits)}%`;
}

export function fmtNum(v, digits = 2) {
  if (v === null || v === undefined || Number.isNaN(v)) return "—";
  return Number(v).toFixed(digits);
}

export function dirClass(direction) {
  // A 股习惯：红涨绿跌
  return direction === "up" ? "dir-up" : "dir-down";
}

export function dirText(direction) {
  return direction === "up" ? "看涨 ▲" : "看跌 ▼";
}

export function retClass(v) {
  if (v === null || v === undefined) return "";
  return v > 0 ? "up" : v < 0 ? "down" : "";
}

export function caliberBadge(caliber) {
  // §17 工单④：所有涨跌展示标注收盘价口径
  const label = caliber === "settle" ? "结算价口径" : "收盘价口径";
  return <span className="badge caliber">{label}</span>;
}
