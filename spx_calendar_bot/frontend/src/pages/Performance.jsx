import { useState } from "react";
import usePoll from "../hooks/usePoll";
import { api } from "../api/client";
import { Card, Empty, Segmented, Stat } from "../components/ui";
import { DailyPnlChart, ValueChart } from "../components/charts";
import { DayTradeChart } from "../components/tradeChart";
import { TradesTable } from "../components/positions";
import { useAccountData } from "../components/controls";
import { longDate, money, pct, shortDate, signedMoney, signedPct, tone } from "../utils/format";

const PERIODS = [{ id: "day", label: "Daily" }, { id: "week", label: "Weekly" }, { id: "month", label: "Monthly" }, { id: "all", label: "All time" }];
const none = () => Promise.resolve(null);

export default function Performance() {
  const { data: a } = useAccountData();
  const id = a?.exists ? a.account_id : null;
  const [period, setPeriod] = useState("day");
  const [day, setDay] = useState(null);
  const { data: perf } = usePoll(() => (id ? api.performance({ account_id: id, period }) : none()), 6000, [id, period]);
  const { data: daily } = usePoll(() => (id ? api.daily({ account_id: id }) : none()), 6000, [id]);
  const days = daily?.days || [];
  const sel = day ?? (days.length ? days[days.length - 1].trading_date : null);
  const { data: detail } = usePoll(() => (id && sel ? api.day({ account_id: id, date: sel }) : none()), 6000, [id, sel]);
  const { data: dayChart } = usePoll(() => (id && sel ? api.dayChart({ account_id: id, date: sel }) : none()), 15000, [id, sel]);

  if (!a) return <Empty>Loading…</Empty>;
  if (!id) return <Card><Empty>No performance yet: start the bot to open your paper account.</Empty></Card>;
  const o = perf?.overall || {};
  const curve = (perf?.curve || []).map((c) => ({ t: String(c.trading_date), v: c.ending_equity }));
  if (curve.length && o.starting_equity != null) curve.unshift({ t: "Start", v: o.starting_equity });
  const idx = days.findIndex((d) => String(d.trading_date) === String(sel));

  return (
    <div className="stack">
      <section className="strip">
        <Stat label="Total P&L" value={signedMoney(o.pnl)} tone={tone(o.pnl)} sub={`${signedPct(o.return, 2)} since ${shortDate(days[0]?.trading_date)}`} />
        <Stat label="Win rate" value={pct(o.win_rate, 0)} sub={`${o.wins || 0} won · ${o.losses || 0} lost`} />
        <Stat label="Trades" value={o.trades || 0} sub={`${o.trading_days || 0} trading days`} />
        <Stat label="Best day" value={signedMoney(o.best_day_pnl)} tone={tone(o.best_day_pnl)} sub={shortDate(o.best_day)} />
        <Stat label="Largest drop" value={money(o.max_drawdown_usd)} tone={o.max_drawdown_usd < 0 ? "neg" : ""} sub="from a previous high" />
      </section>

      <div className="grid-2">
        <Card title="Account value"><ValueChart points={curve} empty="Shown after the first completed trading day." /></Card>
        <Card title="Profit & loss by day"><DailyPnlChart days={days} selected={sel} onSelect={setDay} /></Card>
      </div>

      <Card title="Performance" action={<Segmented options={PERIODS} value={period} onChange={setPeriod} />}>
        <PeriodTable rows={perf?.breakdown} period={period} onPick={period === "day" ? setDay : null} />
      </Card>

      <Card title="Trading day"
        action={
          <div className="row">
            <button className="btn sm" disabled={idx <= 0} onClick={() => setDay(days[idx - 1].trading_date)} aria-label="Previous day">‹</button>
            <input type="date" className="input sm" value={sel || ""} min={days[0]?.trading_date}
              max={days[days.length - 1]?.trading_date} onChange={(e) => setDay(e.target.value || null)} aria-label="Pick a day" />
            <button className="btn sm" disabled={idx < 0 || idx >= days.length - 1} onClick={() => setDay(days[idx + 1].trading_date)} aria-label="Next day">›</button>
          </div>
        }>
        <DayDetail detail={detail} accountId={id} />
        <div style={{ marginTop: 16 }}><DayTradeChart data={dayChart} /></div>
      </Card>

      <div className="row end">
        <a className="link small" href={api.exportUrl({ account_id: id, kind: "daily" })}>Download daily report (CSV)</a>
        <a className="link small" href={api.exportUrl({ account_id: id, kind: "trades" })}>Download all trades (CSV)</a>
      </div>
    </div>
  );
}

function PeriodTable({ rows, period, onPick }) {
  if (!rows?.length) return <Empty>No history yet.</Empty>;
  const label = (p) => period === "day" ? longDate(p) : period === "week" ? `Week ${p.split("-W")[1]}, ${p.slice(0, 4)}`
    : period === "month" ? new Date(`${p}-15T12:00:00`).toLocaleDateString("en-US", { month: "long", year: "numeric" }) : "All time";
  return (
    <div className="table-wrap">
      <table className="table">
        <thead><tr><th>Period</th><th className="r">P&L</th><th className="r">Return</th><th className="r">Trades</th><th className="r">Win rate</th><th className="r">Ending value</th></tr></thead>
        <tbody>
          {[...rows].reverse().map((r) => (
            <tr key={r.period} className={onPick ? "click" : ""} onClick={onPick ? () => onPick(r.period) : undefined}>
              <td>{label(r.period)}</td>
              <td className={`r strong ${tone(r.pnl)}`}>{signedMoney(r.pnl)}</td>
              <td className={`r ${tone(r.return)}`}>{signedPct(r.return, 2)}</td>
              <td className="r">{r.trades}</td>
              <td className="r">{pct(r.win_rate, 0)}</td>
              <td className="r">{money(r.ending_equity)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function DayDetail({ detail }) {
  if (!detail) return <Empty>Pick a day.</Empty>;
  const s = detail.summary;
  if (!s) return <Empty>No trading on {longDate(detail.date)}.</Empty>;
  return (
    <div className="stack">
      <div className="muted">{longDate(s.trading_date)}{s.status !== "FINAL" ? " · in progress" : ""}</div>
      <div className="strip flat">
        <Stat label="Start" value={money(s.starting_equity)} />
        <Stat label="End" value={money(s.ending_equity)} />
        <Stat label="P&L" value={signedMoney(s.daily_pnl)} tone={tone(s.daily_pnl)} sub={signedPct(s.daily_return, 2)} />
        <Stat label="Trades" value={s.trades_closed} sub={`${s.winning_trades} won · ${s.losing_trades} lost`} />
      </div>
      <TradesTable trades={detail.trades.filter((t) => t.status === "CLOSED")} showDate={false} />
    </div>
  );
}
