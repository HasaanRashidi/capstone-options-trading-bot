export const isNum = (v) => typeof v === "number" && Number.isFinite(v);

export function money(v, digits = 2) {
  if (!isNum(v)) return "–";
  const s = Math.abs(v).toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits });
  return `${v < 0 ? "−" : ""}$${s}`;
}

export function signedMoney(v, digits = 2) {
  if (!isNum(v)) return "–";
  return `${v > 0 ? "+" : ""}${money(v, digits)}`;
}

export function pct(v, digits = 1) {
  if (!isNum(v)) return "–";
  return `${(v * 100).toFixed(digits)}%`;
}

export function signedPct(v, digits = 1) {
  if (!isNum(v)) return "–";
  return `${v > 0 ? "+" : ""}${(v * 100).toFixed(digits)}%`;
}

export function num(v, digits = 2) {
  return isNum(v) ? v.toFixed(digits) : "–";
}

export const tone = (v) => (isNum(v) ? (v > 0 ? "pos" : v < 0 ? "neg" : "") : "");

/** "2026-11-16 10:00:05" -> "10:00" */
export const time = (ts) => (ts ? String(ts).slice(11, 16) : "–");

/** "2026-11-16" -> "Nov 16" */
export function shortDate(d) {
  if (!d) return "–";
  if (!/^\d{4}-\d{2}-\d{2}/.test(String(d))) return String(d);
  const dt = new Date(`${String(d).slice(0, 10)}T12:00:00`);
  return dt.toLocaleDateString("en-US", { month: "short", day: "numeric" });
}

export function longDate(d) {
  if (!d) return "–";
  return new Date(`${String(d).slice(0, 10)}T12:00:00`).toLocaleDateString("en-US",
    { weekday: "long", month: "long", day: "numeric", year: "numeric" });
}

const REASONS = {
  AI_TAKE_PROFIT: "Took profit", TAKE_PROFIT: "Took profit", AI_TRAILING_STOP: "Locked in gains",
  AI_STOP_LOSS: "Stop loss", STOP_LOSS: "Stop loss", HARD_STOP_LOSS: "Safety stop", AI_CUT_LOSS: "Cut loss early",
  TIME_EXIT: "End of day", MANUAL_EXIT: "Closed by you", EMERGENCY_FLATTEN: "Emergency stop",
  EXPIRY_SETTLEMENT: "Expired", EXPIRED_WHILE_OFFLINE: "Expired (offline)", STRIKE_BREACH: "Stop loss",
};
export const exitReason = (r) => REASONS[r] || (r ? String(r).replaceAll("_", " ").toLowerCase() : "–");
