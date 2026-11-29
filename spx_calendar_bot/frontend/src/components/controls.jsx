// Shared controls: account data hook, simulation playback, start form, important alerts.
import { useState } from "react";
import usePoll from "../hooks/usePoll";
import { api } from "../api/client";
import { useBot } from "../context/BotContext";
import { Segmented } from "./ui";
import { time } from "../utils/format";

/** The paper account currently shown (database), refreshed every 3 s. */
export function useAccountData() {
  const { account } = useBot();
  return usePoll(() => api.account({ account }), 3000, [account]);
}

/** Simulation playback: pause / resume the simulated clock and change its speed. */
export function PlaybackBar() {
  const { session, playback } = useBot();
  const pb = session?.playback;
  if (!session?.running || !pb) return null;
  return (
    <div className="row">
      {pb.paused
        ? <button className="btn primary sm" onClick={() => playback("resume")}>▶ Resume</button>
        : <button className="btn sm" onClick={() => playback("pause")}>❚❚ Pause</button>}
      <Segmented options={pb.speeds.filter((s) => s <= 120 || s === pb.speed).map((s) => ({ id: String(s), label: `${s}×` }))}
        value={String(pb.speed)} onChange={(v) => playback("speed", Number(v))} />
    </div>
  );
}

const SPEEDS = ["1", "5", "10", "30", "60"].map((s) => ({ id: s, label: `${s}×` }));
const DAYS = [1, 3, 5, 10, 20];

/** Start the bot: live delayed data or a simulation (scenario, days, speed). */
export function StartForm({ compact = false }) {
  const { start } = useBot();
  const [mode, setMode] = useState("sim");
  const [speed, setSpeed] = useState("10");
  const [market, setMarket] = useState("normal");
  const [days, setDays] = useState(1);
  const [busy, setBusy] = useState(false);
  const { data: sc } = usePoll(api.scenarios, 600000);
  const scenarios = (sc?.scenarios || []).filter((x) => x.id !== "faults");
  const about = scenarios.find((x) => x.id === market)?.about;
  const go = async () => {
    setBusy(true);
    // decisions come from the validated learning engine; the unvalidated placeholder tuner stays off
    await start(mode === "live" ? { source: "yahoo", mode: "both", ai: "none" }
      : { source: "sim", scenario: market, speed: Number(speed), days: Number(days), mode: "both", ai: "none" });
    setBusy(false);
  };
  const demo = async () => {
    setBusy(true);
    await start({ source: "sim", demo: true, ai: "none" });
    setBusy(false);
  };
  return (
    <div>
      <div className="field">
        <label>Market data</label>
        <Segmented options={[{ id: "sim", label: "Simulation" }, { id: "live", label: "Live (delayed)" }]} value={mode} onChange={setMode} />
        {!compact && (
          <span className="muted small">
            {mode === "live" ? "Real SPX option prices, about 15 minutes delayed, during market hours (9:30–4:00 ET)."
              : "Simulated SPX options (always marked as simulated), updated every second. Each run continues with the next market day."}
          </span>
        )}
      </div>
      {mode === "sim" && (
        <div className={compact ? "" : "field-row"}>
          <div className="field grow">
            <label htmlFor="mkt">Market scenario</label>
            <select id="mkt" className="input" value={market} onChange={(e) => setMarket(e.target.value)}>
              {scenarios.map((x) => <option key={x.id} value={x.id}>{x.label}</option>)}
            </select>
            {about && <span className="muted small">{about}</span>}
          </div>
          <div className={compact ? "field-row" : "field-row"} style={{ gap: 12 }}>
            <div className="field">
              <label htmlFor="days">Days</label>
              <select id="days" className="input" value={days} onChange={(e) => setDays(e.target.value)}>
                {DAYS.map((d) => <option key={d} value={d}>{d}</option>)}
              </select>
            </div>
            <div className="field">
              <label>Speed</label>
              <Segmented options={SPEEDS} value={speed} onChange={setSpeed} />
            </div>
          </div>
        </div>
      )}
      <button className={`btn primary ${compact ? "block" : ""}`} disabled={busy} onClick={go}>{busy ? "Starting…" : "Start bot"}</button>
      <div className="demo-start">
        <button className={`btn ${compact ? "block" : ""}`} disabled={busy} onClick={demo}>▶ Demo day (full day in ~1 min)</button>
        <span className="muted small">
          For short presentations: a fixed simulated day on a separate demo account (reset to $10,000 each time),
          played at 450× so the whole trading day finishes in about a minute with three trades. Same result every run.
        </span>
      </div>
    </div>
  );
}

const KINDS = {
  KILL_SWITCH: "Emergency stop", HALTED: "Trading halted", RISK_REJECTED: "Trade blocked by safety check",
  DATA_REJECTED: "Market data problem", DISCONNECTED: "Market data disconnected", EXIT_BLOCKED: "Could not close yet",
  AI_ERROR: "Bot error", ORDER_STATE_UNKNOWN: "Order problem", SETTLEMENT: "Position settled",
  POSITION_LEFT_OPEN: "Position left open", RECONCILE_FAILED: "Account check failed",
};
const plainKind = (k) => KINDS[k] || k.replaceAll("_", " ").toLowerCase();
const short = (m) => (m.length > 160 ? m.slice(0, 157) + "…" : m);

/** Only what affects the user: safety stops, blocked trades, data problems, errors. */
export function Alerts() {
  const { alerts, session } = useBot();
  const [hidden, setHidden] = useState(0);
  const shown = alerts.slice(hidden).slice(-3);
  if (session?.error && !session?.running) {
    return <div className="banner bad">The last session stopped with an error: {session.error}</div>;
  }
  if (!shown.length) return null;
  return (
    <div className="alerts">
      {shown.map((e) => (
        <div key={e.seq} className={`banner ${e.level === "CRITICAL" ? "bad" : "warn"}`}>
          <b>{plainKind(e.kind)}</b> <span className="muted small">{time(e.sim_time)}</span> — {short(e.message)}
        </div>
      ))}
      <button className="link small" onClick={() => setHidden(alerts.length)}>Dismiss</button>
    </div>
  );
}

/** Data-source tag: never present simulated or delayed data as live. */
export function SourceTag({ source, recorded = false }) {
  if (!source) return null;
  const txt = { SIMULATED: "Simulated data", DELAYED_REAL: "Delayed real data (~15 min)", HISTORICAL: "Recorded data",
    LIVE_IBKR: "Live data" }[source] || source;
  return <span className={`source-tag ${recorded ? "record" : source === "DELAYED_REAL" || source === "LIVE_IBKR" ? "real" : ""}`}>
    {recorded ? `Recorded · ${txt.toLowerCase()}` : txt}</span>;
}
