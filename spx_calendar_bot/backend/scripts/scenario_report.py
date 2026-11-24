"""
Reproducible scenario report: runs the autonomous (quant) bot through every simulated market type
with a fixed seed and prints what it did and why - trades, P&L, the market regime it detected,
how often it declined to trade and its most common reason - plus a safety check on every trade.

    python scripts/scenario_report.py                      # all scenarios, seed 42
    python scripts/scenario_report.py calm volatile --seed 7
    python scripts/scenario_report.py --out ../docs/scenario_report.md

Paper only. Runs on simulated data (fair-priced Black-Scholes premiums with simulated bid/ask), so
results show the bot's behaviour, not real-market profitability.
"""
from __future__ import annotations

import argparse
import logging
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from spx_bot.app import build_engine, run_built_engine          # noqa: E402
from spx_bot.core.config import load_config                     # noqa: E402

DEFAULT = ["normal", "calm", "pinned", "trend_up", "trend_down", "volatile", "flash_crash", "spike_up",
           "whipsaw", "vol_crush"]


def run_scenario(name: str, seed: int = 42, capital: float = 25_000.0) -> dict:
    cfg = load_config(overrides={"run": {"scenario": name, "seed": seed, "account_capital": capital,
                                         "output_dir": tempfile.mkdtemp(), "ai_engine": "none"}})
    eng = build_engine(cfg, f"report-{name}")
    marks = defaultdict(list)                 # every mark the bot saw for each position: (time, mark, pnl %)
    rec_mark = eng.rec.mark

    def spy(now, pid, spot, mark, pnl_pct, *a, **k):
        marks[pid].append((now, mark, pnl_pct))
        return rec_mark(now, pid, spot, mark, pnl_pct, *a, **k)
    eng.rec.mark = spy
    s = run_built_engine(eng, cfg)
    L = cfg.risk
    # the full decision file (the in-memory decision_log is a capped display buffer)
    import json
    with open(Path(s["output_dir"]) / "trade_decisions.jsonl", encoding="utf-8") as f:
        entries = [d for d in map(json.loads, f) if d["kind"] == "ENTRY"]
    no_trade = [d for d in entries if d["action"] == "NO_TRADE"]
    regimes = Counter((d.get("details") or {}).get("expected", {}).get("regime")
                      or next((r.split(" ")[0] for r in d["reasons"] if "market" in r and "settings" in r), "?")
                      for d in entries)
    problems, notes = [], []
    for t in s["trades"]:
        if float(t.get("stop_loss_pct") or 0) > L.max_loss_pct_per_trade + 1e-9:
            problems.append(f"{t['trade_id']}: stop {t['stop_loss_pct']} above the hard stop")
        if int(t["quantity"]) > L.max_contracts_per_order:
            problems.append(f"{t['trade_id']}: {t['quantity']} contracts above the limit")
        cost = float(t["entry_price"]) * 100 * int(t["quantity"])
        if cost > L.max_debit_usd_per_trade + 1e-6:
            problems.append(f"{t['trade_id']}: cost ${cost:,.0f} above the per-trade limit")
        # The stop must fire on the first mark that crosses it. A stop works on quotes, so a price that jumps
        # between two checks (a gap) can still lose more than the stop; that is reported, not hidden.
        stop = float(t.get("stop_loss_pct") or L.max_loss_pct_per_trade)
        seen = marks.get(t["trade_id"], [])
        hit = next((i for i, m in enumerate(seen) if m[2] <= -stop + 1e-9), None)
        exit_t = datetime.fromisoformat(str(t["exit_time"]))
        if hit is not None and (exit_t - seen[hit][0]).total_seconds() > 60:
            problems.append(f"{t['trade_id']}: stop crossed at {seen[hit][0]:%H:%M:%S} but closed at {exit_t:%H:%M:%S}")
        worst = -(L.max_loss_pct_per_trade * cost) - 50 * int(t["quantity"])   # hard stop + slippage/fees allowance
        if float(t["pnl_usd"]) < worst:
            if hit is None:
                problems.append(f"{t['trade_id']}: loss ${t['pnl_usd']} beyond the hard stop without a stop signal")
            else:
                before = seen[hit - 1][1] if hit else float(t["entry_price"])
                notes.append(f"{t['trade_id']}: price gap - mark jumped {before:.2f} -> {seen[hit][1]:.2f} "
                             f"({seen[hit][2]:+.0%}) between two checks at {seen[hit][0]:%H:%M:%S}; the bot exited "
                             f"on that check, filled at {float(t['exit_price']):.2f} (wide bid/ask after the jump), "
                             f"P&L ${float(t['pnl_usd']):,.2f}. Stops cannot protect against gaps.")
    return {
        "scenario": name, "trades": s["trades"], "pnl": round(sum(float(t["pnl_usd"]) for t in s["trades"]), 2),
        "decisions": len(entries), "no_trade": len(no_trade),
        "top_reason": Counter(d.get("code") for d in no_trade).most_common(1),
        "regimes": dict(regimes), "problems": problems, "notes": notes,
        "sample": next((d["summary"] for d in entries if d["action"] != "NO_TRADE"), None),
    }


def report(results) -> str:
    out = ["| Scenario | Trades | P&L | Exits | Regime seen | Declined | Most common reason | Safety |",
           "|---|---:|---:|---|---|---:|---|---|"]
    for r in results:
        exits = ", ".join(f"{k} x{v}" for k, v in Counter(t["exit_reason"] for t in r["trades"]).items()) or "-"
        reason = r["top_reason"][0][0] if r["top_reason"] else "-"
        reg = ", ".join(f"{k} {v}" for k, v in r["regimes"].items())
        out.append(f"| {r['scenario']} | {len(r['trades'])} | {r['pnl']:+,.2f} | {exits} | {reg} | "
                   f"{r['no_trade']}/{r['decisions']} | {reason} | "
                   f"{'FAIL' if r['problems'] else 'OK (gap)' if r['notes'] else 'OK'} |")
    tot = sum(r["pnl"] for r in results)
    out.append(f"\nTotal over {len(results)} scenarios: {sum(len(r['trades']) for r in results)} trades, "
               f"P&L {tot:+,.2f} (simulated, fair-priced market).")
    for r in results:
        for p in r["problems"]:
            out.append(f"- SAFETY {r['scenario']}: {p}")
        for p in r["notes"]:
            out.append(f"- GAP {r['scenario']}: {p}")
        if r["sample"]:
            out.append(f"- {r['scenario']} example entry: {r['sample'][:160]}")
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("scenarios", nargs="*", default=DEFAULT)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out", help="also write the report to this Markdown file")
    a = ap.parse_args()
    logging.getLogger("spx_bot").setLevel(logging.ERROR)
    logging.getLogger("spx_bot").propagate = False
    results = []
    for sc in a.scenarios:
        print(f"running {sc} ...", file=sys.stderr, flush=True)
        results.append(run_scenario(sc, a.seed))
    text = report(results)
    print(text)
    if a.out:
        Path(a.out).write_text(f"# Scenario report (seed {a.seed})\n\n{text}\n", encoding="utf-8")


if __name__ == "__main__":
    main()
