import usePoll from "../hooks/usePoll";
import { api } from "../api/client";
import { useBot } from "../context/BotContext";
import { PriceChart, toMs } from "./tradeChart";
import { SideBadge } from "./positions";
import { Badge, Empty } from "./ui";
import { exitReason, longDate, money, num, shortDate, signedMoney, signedPct, time, tone } from "../utils/format";

/** Dialog with everything about one trade, opened from any trade row or chart marker. */
export default function TradeDetails() {
  const { openTradeId, showTrade, account } = useBot();
  const ref = openTradeId && typeof openTradeId === "object" ? openTradeId : { id: openTradeId };
  const { data: t, error } = usePoll(() => (ref.id
    ? api.trade(ref.account_id ? { account_id: ref.account_id, id: ref.id } : { account, id: ref.id })
    : Promise.resolve(null)), 4000, [ref.id, ref.account_id, account]);
  if (!ref.id) return null;
  const close = () => showTrade(null);
  const open = t?.status === "OPEN";
  const pnl = open ? t?.unrealized_pnl : t?.realized_pnl;
  const series = (t?.chart || []).filter((p) => p.value != null).map((p) => ({ x: toMs(p.ts), y: p.value }));
  const markers = (t?.markers || []).map((m) => ({ x: toMs(m.ts), y: m.price, type: m.type, m }));
  return (
    <div className="modal-back" onClick={close}>
      <div className="modal wide" role="dialog" aria-modal="true" aria-label="Trade details" onClick={(e) => e.stopPropagation()}>
        <div className="row between">
          <h3>Trade {ref.id}</h3>
          <button className="btn ghost sm" onClick={close} aria-label="Close">✕</button>
        </div>
        {error && <div className="banner bad">{error}</div>}
        {!t ? <Empty>Loading…</Empty> : (
          <>
            <div className="row" style={{ marginBottom: 12 }}>
              <SideBadge side={t.side} /> <b>SPX {num(t.strike, 0)}</b>
              <Badge kind={open ? "warn" : ""}>{open ? "Open" : exitReason(t.exit_reason)}</Badge>
              <span className={`strong ${tone(pnl)}`} style={{ marginLeft: "auto", fontSize: 18 }}>
                {signedMoney(pnl)}{open && <span className="muted small"> unrealized</span>}
              </span>
            </div>
            <dl className="kv two">
              <dt>Sold (near-term)</dt><dd>{longDate(t.front_expiry)}</dd>
              <dt>Bought (longer-term)</dt><dd>{longDate(t.back_expiry)}</dd>
              <dt>Entered</dt><dd>{shortDate(t.entry_time)} {String(t.entry_time).slice(11, 19)} at {num(t.entry_price)} per spread</dd>
              <dt>Exited</dt><dd>{t.exit_time ? `${shortDate(t.exit_time)} ${String(t.exit_time).slice(11, 19)} at ${num(t.exit_price)}` : "still open"}</dd>
              <dt>Leg premiums at entry</dt><dd>sold {num(t.entry_short_leg_price)} · bought {num(t.entry_long_leg_price)}</dd>
              <dt>Contracts</dt><dd>{t.quantity} · cost {money(t.cost_basis)} · fees {money((t.entry_fees || 0) + (t.exit_fees || 0))}</dd>
              <dt>Duration</dt><dd>{t.duration_minutes != null ? fmtDur(t.duration_minutes) : "–"}</dd>
              <dt>Return</dt><dd className={tone(t.return_on_risk)}>{signedPct(t.return_on_risk)}</dd>
            </dl>
            {t.entry_reason && <p className="reason"><b>Why it entered:</b> {t.entry_reason}</p>}
            {t.exit_detail && <p className="reason"><b>Why it closed:</b> {t.exit_detail}</p>}
            {series.length > 1 ? (
              <>
                <div className="muted small" style={{ margin: "10px 0 4px" }}>Spread value during the trade (IN = entry, OUT = exit)</div>
                <PriceChart series={series} markers={markers} height={220} label="value" onMarker={() => {}} />
              </>
            ) : <p className="muted small">The chart appears once price history has been saved (every few seconds).</p>}
            <div className="muted small">Times are market time (US/Eastern){t.data_source === "SIMULATED" ? " · simulated data" : ""}. Opened at {time(t.entry_time)}.</div>
          </>
        )}
      </div>
    </div>
  );
}

function fmtDur(m) {
  if (m < 1) return `${Math.round(m * 60)} s`;
  if (m < 60) return `${Math.floor(m)} min ${Math.round((m % 1) * 60)} s`;
  return `${Math.floor(m / 60)} h ${Math.round(m % 60)} min`;
}
