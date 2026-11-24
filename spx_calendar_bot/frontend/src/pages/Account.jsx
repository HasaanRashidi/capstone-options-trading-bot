import { useState } from "react";
import usePoll from "../hooks/usePoll";
import { api } from "../api/client";
import { useBot } from "../context/BotContext";
import { Card, Empty, Segmented, Stat } from "../components/ui";
import { useAccountData } from "../components/controls";
import { money, shortDate, signedMoney, signedPct, tone } from "../utils/format";

const KINDS = [{ id: "all", label: "All" }, { id: "cash", label: "Deposits & withdrawals" }];

export default function Account() {
  const { account } = useBot();
  const { data: a, reload } = useAccountData();
  const [kind, setKind] = useState("cash");
  const { data: tx, reload: reloadTx } = usePoll(
    () => (a?.exists ? api.transactions({ account_id: a.account_id, kind, limit: 200 }) : Promise.resolve(null)),
    5000, [a?.account_id, a?.exists, kind]);

  if (!a) return <Empty>Loading…</Empty>;
  if (!a.exists) return <Card><Empty>Your paper account <b>{account}</b> opens with {money(a.initial_balance, 0)} the first time the bot runs.</Empty></Card>;
  const refresh = () => { reload(); reloadTx(); };

  return (
    <div className="stack">
      <section className="hero">
        <div className="hero-main">
          <div className="stat-label">Total equity · {a.name}</div>
          <div className="hero-value">{money(a.equity)}</div>
          <div className={`hero-change ${tone(a.total_pnl)}`}>
            Trading P&L {signedMoney(a.total_pnl)} ({signedPct(a.total_return, 2)})
          </div>
        </div>
        <div className="hero-stats">
          <Stat label="Cash balance" value={money(a.cash)} sub={`${money(a.open_value)} in open positions`} />
          <Stat label="Buying power" value={money(a.buying_power)} sub="available for new trades" />
          <Stat label="Money added" value={money(a.funded)} sub={`started ${money(a.initial_balance, 0)} · ${signedMoney(a.net_deposits, 0)} since`} />
        </div>
      </section>

      <section className="strip">
        <Stat label="Realized P&L" value={signedMoney(a.realized_pnl)} tone={tone(a.realized_pnl)} sub="closed trades" />
        <Stat label="Unrealized P&L" value={signedMoney(a.unrealized_pnl)} tone={tone(a.unrealized_pnl)} sub="open positions" />
        <Stat label="Total P&L" value={signedMoney(a.total_pnl)} tone={tone(a.total_pnl)} sub="excludes deposits & withdrawals" />
        <Stat label="Commissions" value={money(a.fees_total)} sub="included in P&L" />
      </section>

      <div className="grid-main">
        <Card title="Transactions" action={<Segmented options={KINDS} value={kind} onChange={setKind} />}>
          <TxTable rows={tx?.transactions} />
        </Card>
        <TransferCard account={a} onDone={refresh} />
      </div>
    </div>
  );
}

function TransferCard({ account, onDone }) {
  const { notify } = useBot();
  const [mode, setMode] = useState("deposit");
  const [amount, setAmount] = useState("");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const value = Number(amount);
  const valid = value > 0 && (mode === "deposit" || value <= account.buying_power);
  const submit = async (e) => {
    e.preventDefault();
    setBusy(true);
    try {
      const body = { account_id: account.account_id, amount: value, note: note || undefined };
      const r = mode === "deposit" ? await api.deposit(body) : await api.withdraw(body);
      notify(`${mode === "deposit" ? "Added" : "Withdrew"} ${money(value)} · cash now ${money(r.transaction.cash)}`, "ok");
      setAmount("");
      setNote("");
      onDone();
    } catch (err) {
      notify(err.message, "error");
    }
    setBusy(false);
  };
  return (
    <Card title="Add or withdraw money">
      <form onSubmit={submit} className="transfer">
        <Segmented options={[{ id: "deposit", label: "Add money" }, { id: "withdraw", label: "Withdraw" }]} value={mode} onChange={setMode} />
        <div className="field">
          <label htmlFor="amt">Amount</label>
          <div className="money-input"><span>$</span>
            <input id="amt" className="input" type="number" min="0.01" step="0.01" inputMode="decimal"
              value={amount} onChange={(e) => setAmount(e.target.value)} placeholder="0.00" />
          </div>
          <div className="row">
            {[1000, 5000, 10000].map((v) => <button type="button" key={v} className="btn sm" onClick={() => setAmount(String(v))}>{money(v, 0)}</button>)}
          </div>
          {mode === "withdraw" && <span className="muted small">Up to {money(account.buying_power)} (cash not tied up in open positions)</span>}
        </div>
        <div className="field">
          <label htmlFor="note">Note (optional)</label>
          <input id="note" className="input" maxLength={120} value={note} onChange={(e) => setNote(e.target.value)}
            placeholder={mode === "deposit" ? "e.g. Top up for testing" : "e.g. Reduce account size"} />
        </div>
        <button className="btn primary" disabled={!valid || busy}>
          {busy ? "Saving…" : mode === "deposit" ? `Add ${value > 0 ? money(value) : "money"}` : `Withdraw ${value > 0 ? money(value) : ""}`}
        </button>
        <p className="muted small">Simulated money only. Deposits and withdrawals change the balance but are not counted as profit or loss.</p>
      </form>
    </Card>
  );
}

function TxTable({ rows }) {
  if (!rows?.length) return <Empty>No transactions yet.</Empty>;
  return (
    <div className="table-wrap">
      <table className="table">
        <thead><tr><th>When</th><th>Type</th><th>Description</th><th className="r">Amount</th><th className="r">Cash after</th></tr></thead>
        <tbody>
          {rows.map((t) => (
            <tr key={t.id}>
              <td>{shortDate(t.time)} <span className="muted small">{String(t.time).slice(11, 16)}</span></td>
              <td><span className={`badge ${t.kind === "DEPOSIT" || t.kind === "INITIAL_DEPOSIT" ? "call" : t.kind === "WITHDRAWAL" ? "warn" : ""}`}>{t.label}</span></td>
              <td className="small ellipsis" title={t.description}>{t.description}</td>
              <td className={`r strong ${tone(t.amount)}`}>{signedMoney(t.amount)}</td>
              <td className="r">{money(t.balance_after)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
