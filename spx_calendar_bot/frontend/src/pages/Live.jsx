import { useEffect, useRef, useState } from "react";
import usePoll from "../hooks/usePoll";
import { api } from "../api/client";
import { botStatus, useBot } from "../context/BotContext";
import { Card, ConfirmButton, Stat } from "../components/ui";
import { LiveTradeChart } from "../components/tradeChart";
import { PositionList, TradesTable, useOpenPositions } from "../components/positions";
import { Alerts, PlaybackBar, SourceTag, StartForm, useAccountData } from "../components/controls";
import { money, shortDate, signedMoney, signedPct, tone } from "../utils/format";

/** The main page: the trading chart, with the account, bot controls and positions around it. */
export default function Live() {
  const { status } = useBot();
  const { data: a } = useAccountData();
  const positions = useOpenPositions(a);
  // Full screen: the whole live view (chart + bot, account, positions) fills the screen; Esc leaves it
  const wrap = useRef(null);
  const [full, setFull] = useState(false);
  const [winH, setWinH] = useState(window.innerHeight);
  useEffect(() => {
    const sync = () => { setFull(document.fullscreenElement === wrap.current); setWinH(window.innerHeight); };
    document.addEventListener("fullscreenchange", sync);
    window.addEventListener("resize", sync);
    return () => { document.removeEventListener("fullscreenchange", sync); window.removeEventListener("resize", sync); };
  }, []);
  const toggleFull = () => {
    if (document.fullscreenElement) document.exitFullscreen?.();
    else wrap.current?.requestFullscreen?.().catch(() => {});
  };
  const { data: tr } = usePoll(() => (a?.exists ? api.trades({ account_id: a.account_id, status: "CLOSED", limit: 8 })
    : Promise.resolve(null)), 5000, [a?.account_id, a?.exists]);
  return (
    <div className="stack">
      <Alerts />
      <div className={`live-layout ${full ? "is-full" : ""}`} ref={wrap}>
        <div className="stack">
          <Card title="SPX" action={<div className="row"><SourceTag source={status?.data_source} /><PlaybackBar />
            <button className="btn sm" onClick={toggleFull} title={full ? "Exit full screen (Esc)" : "Show the live trading view full screen"}>
              {full ? "✕ Exit full screen" : "⛶ Full screen"}</button></div>}>
            <LiveTradeChart height={full ? Math.max(420, winH - 230) : 520} />
          </Card>
          <Card title="Recent trades" action={<a className="link small" href="#history">All sessions →</a>}>
            <TradesTable trades={tr?.trades} />
          </Card>
        </div>
        <aside className="side">
          <BotPanel />
          <AccountPanel a={a} />
          <Card title={`Open positions${positions.length ? ` (${positions.length})` : ""}`}>
            <PositionList positions={positions} compact closable />
          </Card>
        </aside>
      </div>
    </div>
  );
}

function BotPanel() {
  const { session, status, pause, resume, stop, kill } = useBot();
  const s = botStatus(session, status);
  const running = session?.running;
  const killed = status?.kill?.tripped;
  return (
    <Card title="Bot">
      <div className={`bot-status ${s.key}`}><i />{s.label}</div>
      <div className="muted small" style={{ margin: "2px 0 12px" }}>{s.note}{running && session.label ? ` · ${session.label}` : ""}</div>
      {running ? (
        <div className="stack tight">
          <div className="btn-grid">
            {status?.paused
              ? <button className="btn primary" onClick={resume} disabled={killed}>Resume trading</button>
              : <button className="btn" onClick={pause} disabled={killed}>Pause trading</button>}
            <ConfirmButton className="btn" title="Stop the bot?" confirm="Stop"
              text="Open positions stay in your account and are managed again when the bot restarts."
              onConfirm={stop}>Stop</ConfirmButton>
          </div>
          <ConfirmButton className="btn danger block" disabled={killed} title="Emergency stop?" confirm="Stop everything"
            text="Blocks all new trades, cancels pending orders and closes every open position immediately."
            onConfirm={kill}>Emergency stop</ConfirmButton>
        </div>
      ) : <StartForm compact />}
    </Card>
  );
}

function AccountPanel({ a }) {
  const { session, status } = useBot();
  if (!a) return null;
  if (!a.exists) {
    return <Card title="Account"><div className="muted small">Your paper account opens with {money(a.initial_balance, 0)} when the bot first runs.</div></Card>;
  }
  const day = a.last_day;
  const marketDay = session?.running ? status?.trading_day : null;
  const isToday = day && (!marketDay || String(day.trading_date) === String(marketDay));
  return (
    <Card title="Account" action={<a className="link small" href="#account">Manage →</a>}>
      <div className="stat-label">Equity</div>
      <div className="equity-big">{money(a.equity)}</div>
      <div className={`small strong ${tone(a.total_pnl)}`}>{signedMoney(a.total_pnl)} ({signedPct(a.total_return, 2)}) all time</div>
      <div className="mini-grid">
        <Stat label="Available" value={money(a.buying_power)} />
        <Stat label={isToday ? "Today" : `Last day (${shortDate(day?.trading_date)})`} value={signedMoney(day?.daily_pnl ?? 0)} tone={tone(day?.daily_pnl)} />
        <Stat label="Unrealized" value={signedMoney(a.unrealized_pnl)} tone={tone(a.unrealized_pnl)} />
        <Stat label="Realized" value={signedMoney(a.realized_pnl)} tone={tone(a.realized_pnl)} />
      </div>
    </Card>
  );
}
