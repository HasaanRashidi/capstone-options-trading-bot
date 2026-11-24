// Trading: the option chain the bot trades from, the calendars it is looking at, and its positions.
// Prices come from the session's data source (simulated or delayed) and are labelled as such.
import { useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api/client";
import usePoll from "../hooks/usePoll";
import { useBot } from "../context/BotContext";
import { Badge, Card, Empty, Segmented, Stat } from "../components/ui";
import { SourceTag, StartForm } from "../components/controls";
import { isNum, money, num, signedMoney, tone } from "../utils/format";

const ivPct = (v) => (isNum(v) ? `${(v * 100).toFixed(1)}%` : "–");
const px = (v) => (isNum(v) ? v.toFixed(2) : "–");
const clock = (ts) => (ts ? String(ts).slice(11, 19) : "–");

export default function Trading() {
  const { showTrade } = useBot();
  const { data, error } = usePoll(() => api.chain(), 2000);
  if (error && !data) return <Card><Empty>Can't load the option chain: {error}</Empty></Card>;
  if (!data) return <Card><Empty>Loading…</Empty></Card>;
  if (!data.available)
    return (
      <div className="stack">
        <Card title="Trading">
          <Empty>No session is running, so there are no option prices to show. Start one here or on Live Trading.</Empty>
        </Card>
        <Card title="Start a session"><StartForm compact /></Card>
      </div>
    );
  return (
    <div className="stack">
      <Header d={data} />
      <div className="grid-2">
        {data.calendars.length ? data.calendars.map((c) => <CalendarCard key={c.side} c={c} />)
          : <Card title="Bot's calendars"><Empty>The bot hasn't evaluated an entry yet.</Empty></Card>}
      </div>
      <Positions rows={data.positions} onOpen={showTrade} />
      <Chain d={data} />
    </div>
  );
}

function Header({ d }) {
  const kind = d.source_info?.kind;
  return (
    <section className="strip trade-head">
      <Stat label="SPX" value={num(d.underlying, 2)} big />
      <Stat label="Quotes as of" value={clock(d.snapshot_time)} sub={String(d.snapshot_time).slice(0, 10)} />
      <Stat label="Data age" value={`${d.age_seconds ?? 0}s`} sub="vs the bot's clock" />
      <div className="trade-src">
        <SourceTag source={d.source} />
        <div className="muted small">
          {kind === "simulated" ? "Simulated prices from the project's market simulator. These are not real quotes."
            : kind === "delayed" ? "Real quotes, about 15 minutes delayed. These are not live quotes."
            : d.source_info?.note}
          {" "}Orders are paper only.
        </div>
      </div>
    </section>
  );
}

function CalendarCard({ c }) {
  return (
    <Card title={<span><Badge kind={c.side}>{c.side.toUpperCase()}</Badge> Bot's {c.side} calendar · {c.strike}</span>}
      action={c.tradable ? <Badge kind="ok">Tradable</Badge> : <Badge kind="warn">Not tradable</Badge>}>
      <div className="table-wrap">
        <table className="table">
          <thead><tr><th>Leg</th><th>Contract</th><th className="r">Bid</th><th className="r">Ask</th><th className="r">IV</th></tr></thead>
          <tbody>
            <tr><td>Sell (front)</td><td>{c.sell.contract}</td><td className="r">{px(c.sell.bid)}</td>
              <td className="r">{px(c.sell.ask)}</td><td className="r">{ivPct(c.sell.iv)}</td></tr>
            <tr><td>Buy (back)</td><td>{c.buy.contract}</td><td className="r">{px(c.buy.bid)}</td>
              <td className="r">{px(c.buy.ask)}</td><td className="r">{ivPct(c.buy.iv)}</td></tr>
          </tbody>
        </table>
      </div>
      <div className="kv-row">
        <Stat label="Net debit (mid)" value={px(c.debit_mid)} sub="buy back − sell front" />
        <Stat label="Net debit (natural)" value={px(c.debit_natural)} sub="back ask − front bid" />
        <Stat label="Cost of 1 calendar" value={money(c.cost_one_calendar_usd)}
          sub={`incl. ${money(c.fees_entry_per_calendar)} fees (${money(c.fees_round_trip_per_calendar)} round trip)`} />
      </div>
      {!c.tradable && c.blockers?.length > 0 && <div className="muted small">Why not: {c.blockers.join("; ")}</div>}
      <div className="muted small">Evaluated at {clock(c.evaluated_at)}</div>
    </Card>
  );
}

function Positions({ rows, onOpen }) {
  return (
    <Card title="Today's positions">
      {!rows.length ? <Empty>No positions today.</Empty> : (
        <div className="table-wrap">
          <table className="table">
            <thead><tr><th>Trade</th><th>Calendar</th><th className="r">Contracts</th><th className="r">Entry</th>
              <th className="r">Entry cost</th><th className="r">Mark</th><th className="r">Current value</th>
              <th className="r">P&amp;L</th><th>Status</th></tr></thead>
            <tbody>
              {rows.map((p) => {
                const pnl = p.status === "OPEN" ? p.unrealized_pnl : p.realized_pnl;
                return (
                  <tr key={p.id} className="click" onClick={() => onOpen(p.id)}>
                    <td>{p.id} <span className="muted">{clock(p.entry_time).slice(0, 5)}</span></td>
                    <td><Badge kind={p.side}>{p.side.toUpperCase()}</Badge> {p.strike}</td>
                    <td className="r">{p.contracts}</td>
                    <td className="r">{px(p.entry_price)}</td>
                    <td className="r">{money(p.entry_cost_usd)}</td>
                    <td className="r">{px(p.mark)}</td>
                    <td className="r">{p.current_value_usd != null ? money(p.current_value_usd) : "–"}</td>
                    <td className={`r ${tone(pnl)}`}>{signedMoney(pnl)}{p.status === "OPEN" ? " open" : ""}</td>
                    <td>{p.status === "OPEN" ? <Badge kind="ok">Open</Badge> : <span className="muted">{p.status}</span>}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}

const COLS = ["bid", "ask", "mid", "spread", "iv", "delta"];
const HEAD = { bid: "Bid", ask: "Ask", mid: "Mid", spread: "Spread", iv: "IV", delta: "Δ" };
const cell = (q, k) => (!q ? "–" : k === "iv" ? ivPct(q.iv) : k === "delta" ? num(q.delta, 2) : px(q[k]));

function Chain({ d }) {
  const [exp, setExp] = useState(null);
  const chains = d.chains || [];
  const cur = chains.find((c) => c.expiry === exp) || chains[0];
  const atmRef = useRef(null);
  const wrap = useRef(null);
  const expKey = cur?.expiry;
  useEffect(() => {          // centre the at-the-money strike when the expiry changes
    if (atmRef.current && wrap.current) wrap.current.scrollTop = atmRef.current.offsetTop - wrap.current.clientHeight / 2;
  }, [expKey]);
  const options = useMemo(() => chains.map((c) => ({ id: c.expiry, label: `${c.expiry.slice(5)} · ${c.role}` })), [chains]);
  if (!cur) return <Card title="Options chain"><Empty>No quotes in the snapshot.</Empty></Card>;
  return (
    <Card title={`Options chain · SPXW ${cur.expiry}`}
      action={<Segmented options={options} value={cur.expiry} onChange={setExp} />}>
      <div className="muted small chain-note">
        Highlighted cells are contracts the bot is trading or evaluating; hover them for details. {d.last_price_note}
      </div>
      <div className="chain-wrap" ref={wrap}>
        <table className="table chain">
          <thead>
            <tr><th colSpan={COLS.length} className="side-h call">Calls</th><th className="strike-h">Strike</th>
              <th colSpan={COLS.length} className="side-h put">Puts</th></tr>
            <tr>{COLS.map((k) => <th key={"c" + k} className="r">{HEAD[k]}</th>)}<th className="strike-h">SPX {num(d.underlying, 0)}</th>
              {COLS.map((k) => <th key={"p" + k} className="r">{HEAD[k]}</th>)}</tr>
          </thead>
          <tbody>
            {cur.rows.map((r) => {
              const atm = r.strike === d.atm_strike;
              const itmCall = r.strike < d.underlying, itmPut = r.strike > d.underlying;
              return (
                <tr key={r.strike} ref={atm ? atmRef : null} className={atm ? "atm" : ""}>
                  {COLS.map((k) => <Q key={"c" + k} q={r.call} k={k} itm={itmCall} />)}
                  <td className="strike">{r.strike}</td>
                  {COLS.map((k) => <Q key={"p" + k} q={r.put} k={k} itm={itmPut} />)}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </Card>
  );
}

function Q({ q, k, itm }) {
  const bot = q?.bot?.length ? q.bot : null;
  return (
    <td className={`r ${itm ? "itm" : ""} ${bot ? "bot" : ""}`} title={bot ? `${q.key}: ${bot.join(", ")}` : q?.key}>
      {cell(q, k)}
    </td>
  );
}
