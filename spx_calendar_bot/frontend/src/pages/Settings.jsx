import { useEffect, useState } from "react";
import usePoll from "../hooks/usePoll";
import { api } from "../api/client";
import { botStatus, useBot } from "../context/BotContext";
import { Card, ConfirmButton, Segmented } from "../components/ui";
import { PlaybackBar, StartForm } from "../components/controls";
import { money, time } from "../utils/format";

export default function Settings() {
  return (
    <div className="stack narrow">
      <Appearance />
      <Controls />
      <RiskSettings />
      <AccountChoice />
    </div>
  );
}

function Appearance() {
  const { theme, setTheme } = useBot();
  return (
    <Card title="Appearance">
      <div className="field" style={{ marginBottom: 0 }}>
        <label>Theme</label>
        <Segmented options={[{ id: "dark", label: "Dark" }, { id: "light", label: "Light" }]} value={theme} onChange={setTheme} />
        <span className="muted small">Saved in this browser.</span>
      </div>
    </Card>
  );
}

function Controls() {
  const { session, status, stop, pause, resume, kill } = useBot();
  const s = botStatus(session, status);
  const running = session?.running;
  const live = ["yahoo", "cboe"].includes(session?.options?.source);
  return (
    <Card title="Bot controls">
      <div className="control-status">
        <div className={`bot-status ${s.key}`}><i />{s.label}</div>
        <span className="muted">{s.note}</span>
      </div>
      {running ? (
        <>
          <dl className="kv">
            <dt>Market data</dt><dd>{live ? "Live SPX options, 15-min delayed (Yahoo Finance)" : session.label}</dd>
            {session.playback && <><dt>Simulation</dt><dd><PlaybackBar /></dd></>}
            <dt>Connection</dt><dd>{status?.spot ? <span className="pos">Connected · SPX {status.spot.toFixed(2)} at {time(status.market_time)}</span> : "Connecting…"}</dd>
            <dt>Account</dt><dd>{session.account?.name}</dd>
          </dl>
          <div className="row">
            {status?.paused
              ? <button className="btn primary" onClick={resume} disabled={status?.kill?.tripped}>Resume trading</button>
              : <button className="btn" onClick={pause} disabled={status?.kill?.tripped}>Pause trading</button>}
            <ConfirmButton className="btn" title="Stop the bot?" confirm="Stop"
              text="Open positions stay in your account and are managed again when the bot restarts."
              onConfirm={stop}>Stop bot</ConfirmButton>
            <ConfirmButton className="btn danger" disabled={status?.kill?.tripped} title="Emergency stop?" confirm="Stop everything"
              text="Blocks all new trades, cancels pending orders and closes every open position immediately."
              onConfirm={kill}>Emergency stop</ConfirmButton>
          </div>
          <p className="muted small">Pause stops new trades; open positions are still managed. Emergency stop closes everything.</p>
        </>
      ) : <StartForm />}
    </Card>
  );
}

function RiskSettings() {
  const { notify } = useBot();
  const { data, reload } = usePoll(api.settings, 30000);
  const [f, setF] = useState(null);
  useEffect(() => { if (data && !f) setF(data.values); }, [data, f]);
  if (!data || !f) return null;
  const changed = Object.keys(f).some((k) => String(f[k]) !== String(data.values[k]));
  const save = async () => {
    try {
      const r = await api.saveSettings(f);
      notify(r.settings.applied_to_running_session ? "Saved and applied to the running bot" : "Saved: used from the next start", "ok");
      reload();
    } catch (e) {
      notify(e.message, "error");
    }
  };
  const fx = data.fixed;
  const set = (k, v) => setF((o) => ({ ...o, [k]: v }));
  return (
    <Card title="Risk settings">
      <div className="field-grid">
        <Field label="Risk per trade" help="Most the bot may lose on one trade, as a share of the account">
          <select className="input" value={f.risk_per_trade_pct} onChange={(e) => set("risk_per_trade_pct", Number(e.target.value))}>
            {[0.01, 0.02, 0.03, 0.05, 0.075, 0.1].map((v) => <option key={v} value={v}>{+(v * 100).toFixed(1)}% of account</option>)}
          </select>
        </Field>
        <Field label="Trades per day" help="Maximum number of trades the bot opens per day">
          <select className="input" value={f.max_trades_per_day} onChange={(e) => set("max_trades_per_day", Number(e.target.value))}>
            {[1, 2, 3, 4, 5].map((v) => <option key={v} value={v}>{v}</option>)}
          </select>
        </Field>
        <Field label="Daily loss limit" help="No new trades once the day's loss reaches this">
          <select className="input" value={f.max_daily_loss_usd} onChange={(e) => set("max_daily_loss_usd", Number(e.target.value))}>
            {uniq([500, 1000, 2000, 3000, 5000, f.max_daily_loss_usd]).map((v) => <option key={v} value={v}>{money(v, 0)}</option>)}
          </select>
        </Field>
        <Field label="Max cost per trade" help="Largest amount one position may cost">
          <select className="input" value={f.max_risk_per_trade_usd} onChange={(e) => set("max_risk_per_trade_usd", Number(e.target.value))}>
            {uniq([1000, 2000, 3000, 4000, 5000, 7000, f.max_risk_per_trade_usd]).map((v) => <option key={v} value={v}>{money(v, 0)}</option>)}
          </select>
        </Field>
      </div>
      <div className="row" style={{ marginTop: 16 }}>
        <button className="btn primary" disabled={!changed} onClick={save}>Save</button>
        {changed && <button className="btn ghost" onClick={() => setF(data.values)}>Reset</button>}
      </div>
      <p className="muted small">
        Always on: a position closes if it loses {Math.round(fx.hard_stop_pct * 100)}% of its cost, everything closes by {fx.forced_exit} ET,
        at most {fx.max_contracts} contracts per order. The bot chooses calls or puts, timing and exits automatically.
      </p>
    </Card>
  );
}

function AccountChoice() {
  const { session, account, chooseAccount, accounts } = useBot();
  const names = accounts ? [accounts.live_account, accounts.sim_account] : ["paper-live", "paper-sim"];
  return (
    <Card title="Account">
      <div className="field">
        <label>Account shown</label>
        <Segmented options={names.map((n) => ({ id: n, label: n === names[0] ? "Live account" : "Simulation account" }))}
          value={account} onChange={chooseAccount} />
        <span className="muted small">
          {session?.running ? "While the bot runs, its account is shown. " : ""}
          All accounts use simulated (paper) money only — no real orders are ever sent.
        </span>
      </div>
    </Card>
  );
}

function Field({ label, help, children }) {
  return (
    <div className="field">
      <label>{label}</label>
      {children}
      {help && <span className="muted small">{help}</span>}
    </div>
  );
}

const uniq = (xs) => [...new Set(xs)].sort((a, b) => a - b);
