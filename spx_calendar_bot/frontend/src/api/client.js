// Thin wrapper around the Python backend API (backend/spx_bot/api/server.py).
async function request(path, options = {}) {
  const res = await fetch(path, { headers: { "Content-Type": "application/json" }, cache: "no-store", ...options });
  let body = null;
  try {
    body = await res.json();
  } catch {
    body = null;
  }
  if (!res.ok) throw new Error((body && body.error) || `${res.status} ${res.statusText}`);
  return body;
}

const post = (path, data) => request(path, { method: "POST", body: JSON.stringify(data || {}) });

/** {a: 1, b: null} -> "?a=1" (empty values dropped) */
function qs(q) {
  const parts = Object.entries(q || {})
    .filter(([, v]) => v !== undefined && v !== null && v !== "")
    .map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(v)}`);
  return parts.length ? `?${parts.join("&")}` : "";
}

export const api = {
  // live bot
  state: () => request("/api/state"),
  events: (after = 0) => request(`/api/events?after=${after}`),
  startSession: (opts) => post("/api/session/start", opts),
  stopSession: () => post("/api/session/stop"),
  command: (cmd) => post("/api/commands", cmd),
  // account + history (database)
  accounts: () => request("/api/accounts"),
  account: (q) => request(`/api/account${qs(q)}`),
  trades: (q) => request(`/api/history/trades${qs(q)}`),
  daily: (q) => request(`/api/history/daily${qs(q)}`),
  day: (q) => request(`/api/history/day${qs(q)}`),
  performance: (q) => request(`/api/history/performance${qs(q)}`),
  equity: (q) => request(`/api/history/equity${qs(q)}`),
  exportUrl: (q) => `/api/history/export${qs(q)}`,
  dayChart: (q) => request(`/api/history/chart${qs(q)}`),
  trade: (q) => request(`/api/history/trade${qs(q)}`),
  transactions: (q) => request(`/api/account/transactions${qs(q)}`),
  deposit: (body) => post("/api/account/deposit", body),
  withdraw: (body) => post("/api/account/withdraw", body),
  sessions: (q) => request(`/api/sessions${qs(q)}`),
  sessionDetail: (id) => request(`/api/sessions/detail${qs({ id })}`),
  // live chart + simulation playback
  chart: (after = 0) => request(`/api/chart?after=${after}`),
  chain: () => request("/api/chain"),
  scenarios: () => request("/api/scenarios"),
  playback: (action, speed) => post("/api/commands", { type: "playback", action, speed }),
  // settings
  settings: () => request("/api/settings"),
  saveSettings: (values) => post("/api/settings", values),
};
