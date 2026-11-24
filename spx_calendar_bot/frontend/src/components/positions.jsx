import { useBot } from "../context/BotContext";
import { Badge, ConfirmButton, Empty } from "./ui";
import { exitReason, money, num, shortDate, signedMoney, signedPct, time, tone } from "../utils/format";

/** Open positions: from the running bot if there is one, else from the account (database). */
export function useOpenPositions(accountData) {
  const { session, status } = useBot();
  if (session?.running && status?.positions) {
    return status.positions.map((p) => ({
      id: p.id, side: p.side, strike: p.strike, front: p.front_expiry, back: p.back_expiry, qty: p.qty,
      entry: p.entry, mark: p.mark, pnl: p.unrealized, pnlPct: p.pnl_pct, opened: p.entry_time,
      target: p.ai_exit?.targets?.take_profit ?? p.tp_level, stop: p.ai_exit?.targets?.stop ?? p.sl_level,
      pending: p.pending_exit, live: true,
    }));
  }
  return (accountData?.open_positions || []).map((p) => ({
    id: p.position_id, side: p.side, strike: p.strike, front: p.front_expiry, back: p.back_expiry, qty: p.quantity,
    entry: p.entry_price, mark: p.last_mark, pnl: p.unrealized_pnl,
    pnlPct: p.last_mark && p.entry_price ? p.last_mark / p.entry_price - 1 : null, opened: p.entry_time, live: false,
  }));
}

export function SideBadge({ side }) {
  return <Badge kind={side === "call" ? "call" : "put"}>{side === "call" ? "Call" : "Put"} calendar</Badge>;
}

export function PositionList({ positions, compact = false, closable = !compact }) {
  const { closePosition, session, showTrade } = useBot();
  if (!positions.length) return <Empty>No open positions.</Empty>;
  return (
    <div className={`positions ${compact ? "compact" : ""}`}>
      {positions.map((p) => (
        <div key={p.id} className="position">
          <div className="position-main">
            <div className="position-title clickable" onClick={() => showTrade(p.id)} title="Trade details">
              <SideBadge side={p.side} />
              <b>SPX {num(p.strike, 0)}</b>
              <span className="muted">· {p.qty} contract{p.qty > 1 ? "s" : ""}</span>
            </div>
            <div className="muted small">
              Sell {shortDate(p.front)} / buy {shortDate(p.back)} · opened {time(p.opened)}
            </div>
          </div>
          <div className="position-nums">
            <div><span>Entry</span><b>{num(p.entry)}</b></div>
            <div><span>Now</span><b>{num(p.mark)}</b></div>
            <div><span>P&L</span><b className={tone(p.pnl)}>{signedMoney(p.pnl)}</b><em className={tone(p.pnlPct)}>{signedPct(p.pnlPct)}</em></div>
          </div>
          {closable && (
            <div className="position-side">
              {p.target != null && <div className="muted small">Target {num(p.target)} · stop {num(p.stop)}</div>}
              {p.pending ? <Badge kind="warn">Closing…</Badge> : (
                <ConfirmButton className="btn sm" disabled={!p.live || !session?.running}
                  title="Close this position?" confirm="Close position"
                  text={`The bot will sell the ${p.side} calendar at the current market price.`}
                  onConfirm={() => closePosition(p.side)}>Close</ConfirmButton>
              )}
            </div>
          )}
        </div>
      ))}
    </div>
  );
}

export function TradesTable({ trades, showDate = true, accountId = null }) {
  const { showTrade } = useBot();
  if (!trades?.length) return <Empty>No completed trades yet.</Empty>;
  return (
    <div className="table-wrap">
      <table className="table">
        <thead>
          <tr>
            {showDate && <th>Date</th>}<th>Position</th><th className="r">Contracts</th><th className="r">Entry</th>
            <th className="r">Exit</th><th>Result</th><th className="r">P&L</th>
          </tr>
        </thead>
        <tbody>
          {trades.map((t) => (
            <tr key={t.position_id} className="click" title="Trade details"
              onClick={() => showTrade(accountId ? { id: t.position_id, account_id: accountId } : t.position_id)}>
              {showDate && <td>{shortDate(t.exit_date || t.trade_date)}</td>}
              <td><SideBadge side={t.side} /> <span className="muted">{num(t.strike, 0)}</span></td>
              <td className="r">{t.quantity}</td>
              <td className="r">{num(t.entry_price)} <span className="muted small">{time(t.entry_time)}</span></td>
              <td className="r">{num(t.exit_price)} <span className="muted small">{time(t.exit_time)}</span></td>
              <td title={t.exit_detail || ""}>{exitReason(t.exit_reason)}</td>
              <td className={`r strong ${tone(t.realized_pnl)}`}>{signedMoney(t.realized_pnl)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export const sumMoney = (xs) => xs.reduce((a, b) => a + (b || 0), 0);
export { money };
