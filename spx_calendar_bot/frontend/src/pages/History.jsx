import { useEffect, useMemo, useRef, useState } from "react";
import usePoll from "../hooks/usePoll";
import { api } from "../api/client";
import { useBot } from "../context/BotContext";
import { Card, Empty, Segmented, Stat } from "../components/ui";
import { PriceChart, toMs } from "../components/tradeChart";
import { ValueChart } from "../components/charts";
import { TradesTable } from "../components/positions";
import { SourceTag } from "../components/controls";
import { money, num, pct, shortDate, signedMoney, tone } from "../utils/format";

const SPEEDS = [1, 5, 10, 30, 60, 300].map((s) => ({ id: String(s), label: `${s}×` }));
const WINDOWS = [{ id: "all", label: "Whole session" }, { id: "60", label: "Last hour" }, { id: "15", label: "Last 15 min" }];

function thinIdx(n, max = 1500) {
  const step = Math.max(1, Math.ceil(n / max));
  const out = [];
  for (let i = 0; i < n; i += step) out.push(i);
  if (n && out[out.length - 1] !== n - 1) out.push(n - 1);
  return out;
}

const hms = (ms) => {
  const d = new Date(ms);
  const p = (x) => String(x).padStart(2, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
};
/** epoch ms (market wall-clock fields) -> "YYYY-MM-DD HH:MM:SS" without any time-zone shift */
const localTs = (ms) => {
  const d = new Date(ms);
  const p = (x) => String(x).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
};
const dur = (a, b) => {
  if (!a || !b) return "–";
  const m = Math.round((toMs(b) - toMs(a)) / 60000);
  return m >= 60 ? `${Math.floor(m / 60)} h ${m % 60} min` : `${m} min`;
};

/** Previous sessions, replayed from the recorded data (read-only: nothing here can trade or change the account). */
export default function History() {
  const { accounts } = useBot();
  const [filter, setFilter] = useState("all");
  const { data: list } = usePoll(() => api.sessions({ account: filter }), 15000, [filter]);
  // a link like #history?session=12 opens that session directly
  const [id, setId] = useState(() => Number(new URLSearchParams(window.location.hash.split("?")[1] || "").get("session")) || null);
  const filters = [{ id: "all", label: "All" }, { id: accounts?.sim_account || "paper-sim", label: "Simulation" },
    { id: accounts?.live_account || "paper-live", label: "Live" }];
  const sessions = (list?.sessions || []).filter((s) => s.ticks > 0 || s.trades > 0);
  const chosen = id ?? sessions.find((s) => !s.running)?.id ?? sessions[0]?.id;

  return (
    <div className="stack">
      <Card title="Recorded sessions" action={<Segmented options={filters} value={filter} onChange={(v) => { setFilter(v); setId(null); }} />}>
        {sessions.length ? (
          <div className="table-wrap" style={{ maxHeight: 260, overflowY: "auto" }}>
            <table className="table">
              <thead><tr><th>Date</th><th>Session</th><th className="r">Updates</th><th className="r">Trades</th><th className="r">Win rate</th><th className="r">P&L</th><th>Status</th></tr></thead>
              <tbody>
                {sessions.map((s) => (
                  <tr key={s.id} className={`click ${s.id === chosen ? "selected" : ""}`} onClick={() => setId(s.id)}>
                    <td>{shortDate(s.market_start || s.trading_date)}</td>
                    <td className="ellipsis" title={`${s.account} · ${s.label}`}>#{s.id} · {s.label || s.data_source}</td>
                    <td className="r">{s.ticks.toLocaleString()}</td>
                    <td className="r">{s.trades}</td>
                    <td className="r">{pct(s.win_rate, 0)}</td>
                    <td className={`r strong ${tone(s.realized_pnl)}`}>{signedMoney(s.realized_pnl)}</td>
                    <td className="small">{s.running ? <span className="badge ok">recording now</span> : (s.end_state || "").replaceAll("_", " ").toLowerCase()}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : <Empty>No recorded sessions yet. Every session you run is saved here.</Empty>}
      </Card>
      {chosen && <Replay key={chosen} id={chosen} />}
    </div>
  );
}

function Replay({ id }) {
  const [d, setD] = useState(null);
  const [err, setErr] = useState(null);
  useEffect(() => {
    api.sessionDetail(id).then(setD).catch((e) => setErr(e.message));
  }, [id]);
  if (err) return <div className="banner bad">{err}</div>;
  if (!d) return <Card><Empty>Loading the recorded session…</Empty></Card>;
  return <ReplayView d={d} />;
}

function ReplayView({ d }) {
  const { showTrade } = useBot();
  const aid = d.session.account_id;
  const openTrade = (pid) => pid && showTrade({ id: pid, account_id: aid });
  const S = d.series;
  const n = S.n;
  const t0 = S.t0 ? toMs(S.t0) : 0;
  const times = useMemo(() => S.t.map((x) => t0 + x * 1000), [S, t0]);
  const [idx, setIdx] = useState(Math.max(0, n - 1));
  const [playing, setPlaying] = useState(false);
  const [speed, setSpeed] = useState("30");
  const [view, setView] = useState("spx");
  const [win, setWin] = useState("all");
  const clock = useRef(null);

  // playback: advance recorded market time by speed x real time, 10 frames a second
  useEffect(() => {
    if (!playing) return undefined;
    const iv = setInterval(() => {
      setIdx((i) => {
        if (i >= n - 1) { setPlaying(false); return i; }
        const target = (clock.current ?? times[i]) + Number(speed) * 100;
        clock.current = target;
        let j = i;
        while (j < n - 1 && times[j + 1] <= target) j += 1;
        return j;
      });
    }, 100);
    return () => clearInterval(iv);
  }, [playing, speed, n, times]);

  const seek = (j) => { clock.current = null; setIdx(Math.min(Math.max(0, j), n - 1)); };
  const seekTime = (deltaMs) => {
    const target = times[idx] + deltaMs;
    let j = idx;
    if (deltaMs > 0) { while (j < n - 1 && times[j + 1] <= target) j += 1; } else { while (j > 0 && times[j - 1] >= target) j -= 1; }
    seek(j);
  };
  const play = () => { if (idx >= n - 1) seek(0); clock.current = null; setPlaying(true); };

  if (!n) return <Card><Empty>This session has no recorded price history.</Empty></Card>;
  const now = times[idx];
  const startI = win === "all" ? 0 : Math.max(0, times.findIndex((t) => t >= now - Number(win) * 60000));
  const pids = Object.keys(S.m);
  const vals = view === "spx" ? S.s : S.m[view] || [];
  const series = [];                 // full resolution (the chart thins it for drawing; hover stays exact)
  for (let i = startI; i <= idx; i += 1) if (vals[i] != null) series.push({ x: times[i], y: vals[i] });
  const markers = d.markers
    .filter((m) => toMs(m.ts) <= now && toMs(m.ts) >= times[startI] && (view === "spx" || m.position_id === view))
    .map((m) => ({ x: toMs(m.ts), y: view === "spx" ? m.spot : m.price, type: m.type, m }))
    .filter((m) => m.y != null);
  const eqIdx = thinIdx(idx + 1, 400).filter((i) => S.e[i] != null);
  const eqPoints = eqIdx.map((i) => ({ t: localTs(times[i]), v: S.e[i] }));
  const info = d.session;
  const pnlNow = S.e[idx] != null && info.start_equity != null ? S.e[idx] - info.start_equity : null;
  const decisions = d.decisions.filter((x) => toMs(x.ts) <= now).slice(-5).reverse();
  const done = d.trades.filter((t) => t.status === "CLOSED");

  return (
    <div className="live-layout">
      <div className="stack">
        <Card title={`Session #${info.id} · ${shortDate(info.market_start)}`}
          action={<div className="row"><SourceTag source={info.data_source} recorded /><span className="badge">read-only replay</span></div>}>
          <div className="chart-bar" style={{ marginBottom: 8 }}>
            <div className="chart-price">
              <span className="muted small">{view === "spx" ? "SPX" : `Calendar ${view}`}</span>
              <b>{num(vals[idx])}</b>
              <span className="muted small">{hms(now)}</span>
            </div>
            <div className="row">
              <select className="input sm" value={view} onChange={(e) => setView(e.target.value)} aria-label="Chart">
                <option value="spx">SPX price</option>
                {pids.map((p) => {
                  const t = d.trades.find((x) => x.position_id === p);
                  return <option key={p} value={p}>{t ? `${t.side === "call" ? "Call" : "Put"} ${num(t.strike, 0)} spread value` : p}</option>;
                })}
              </select>
              <Segmented options={WINDOWS} value={win} onChange={setWin} />
            </div>
          </div>
          <PriceChart series={series} markers={markers} height={460} label={view === "spx" ? "SPX" : "value"} onMarker={openTrade}
            base={view === "spx" ? S.s.find((v) => v != null) : d.markers.find((m) => m.position_id === view && m.type === "entry")?.price} />
          <div className="replay-bar" style={{ marginTop: 10 }}>
            <button className="btn sm" onClick={() => seek(0)} aria-label="Back to start">⏮</button>
            <button className="btn sm" onClick={() => seekTime(-60000)} aria-label="Back one minute">−1m</button>
            {playing
              ? <button className="btn primary sm" onClick={() => setPlaying(false)}>❚❚ Pause</button>
              : <button className="btn primary sm" onClick={play}>▶ {idx >= n - 1 ? "Replay" : "Play"}</button>}
            <button className="btn sm" onClick={() => seekTime(60000)} aria-label="Forward one minute">+1m</button>
            <button className="btn sm" onClick={() => seek(n - 1)} aria-label="Jump to end">⏭</button>
            <div className="scrub">
              <input type="range" min={0} max={n - 1} value={idx} onChange={(e) => seek(Number(e.target.value))} aria-label="Timeline" />
              <span className="muted small">update {(idx + 1).toLocaleString()} of {n.toLocaleString()} · {d.resolution}</span>
            </div>
            <Segmented options={SPEEDS} value={speed} onChange={(v) => { clock.current = null; setSpeed(v); }} />
          </div>
        </Card>
        <Card title="Account equity during the session">
          <ValueChart points={eqPoints} height={200} empty="No equity history recorded for this session." />
        </Card>
        <Card title={`Trades (${done.length})`}>
          <TradesTable trades={done} accountId={aid} />
        </Card>
      </div>
      <aside className="side">
        <Card title="Session summary">
          <dl className="kv">
            <dt>Session</dt><dd>{info.label || `#${info.id}`}</dd>
            <dt>Market time</dt><dd>{hms(toMs(info.market_start))} – {hms(toMs(info.market_end || info.market_start))}{shortDate(info.market_end) !== shortDate(info.market_start) ? ` (${shortDate(info.market_end)})` : ""}</dd>
            <dt>Duration</dt><dd>{dur(info.market_start, info.market_end)}</dd>
            <dt>Recorded</dt><dd>{n.toLocaleString()} price updates</dd>
            <dt>Ended</dt><dd>{(info.end_state || "").replaceAll("_", " ").toLowerCase()}</dd>
          </dl>
          <div className="mini-grid">
            <Stat label="Start equity" value={money(info.start_equity)} />
            <Stat label="End equity" value={money(info.end_equity)} />
            <Stat label="Realized P&L" value={signedMoney(info.realized_pnl)} tone={tone(info.realized_pnl)} />
            <Stat label="Trades" value={info.trades} sub={`${info.wins} won · ${info.losses} lost`} />
          </div>
        </Card>
        <Card title="At this moment">
          <div className="mini-grid" style={{ marginTop: 0 }}>
            <Stat label="Time" value={hms(now)} />
            <Stat label="SPX" value={num(S.s[idx])} />
            <Stat label="Equity" value={money(S.e[idx])} />
            <Stat label="P&L so far" value={signedMoney(pnlNow)} tone={tone(pnlNow)} sub={S.u[idx] ? `unrealized ${signedMoney(S.u[idx])}` : ""} />
          </div>
        </Card>
        <Card title="Bot decisions">
          {decisions.length ? (
            <div className="stack tight">
              {decisions.map((x, i) => (
                <div key={i} className="small">
                  <span className="muted">{hms(toMs(x.ts))}</span>{" "}
                  <span className={`badge ${x.action === "CALL" || x.action === "PUT" ? "ok" : x.action === "CLOSE" ? "warn" : ""}`}>{x.action.replace("_", " ").toLowerCase()}</span>{" "}
                  {x.summary.replace(/^(NO TRADE: |CLOSE: |HOLD: )/, "").slice(0, 140)}
                </div>
              ))}
            </div>
          ) : <div className="muted small">No decisions up to this point.</div>}
        </Card>
      </aside>
    </div>
  );
}
