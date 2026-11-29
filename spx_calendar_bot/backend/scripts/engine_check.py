"""End-to-end check: the real engine (trading on, default quant decision engine) over N simulated days.
    python scripts/engine_check.py --seed 42 --days 10        (prints trades and totals as JSON)"""
import argparse
import json
import logging
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from spx_bot.app import build_engine, run_built_engine      # noqa: E402
from spx_bot.core.config import load_config                 # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--seed", type=int, required=True)
ap.add_argument("--days", type=int, default=10)
ap.add_argument("--start", default="2026-11-16")
ap.add_argument("--scenario", default="mixed")
a = ap.parse_args()
logging.getLogger("spx_bot").setLevel(logging.ERROR)
logging.getLogger("spx_bot").propagate = False
cfg = load_config(overrides={"run": {"scenario": a.scenario, "seed": a.seed, "start_date": a.start,
                                     "num_days": a.days, "output_dir": tempfile.mkdtemp(), "ai_engine": "none",
                                     "loop_interval_s": 10, "account_capital": 25000}})
eng = build_engine(cfg, f"check-{a.seed}")
s = run_built_engine(eng, cfg)
tr = s["trades"]
out = {"seed": a.seed, "days": a.days, "trades": len(tr), "pnl": round(sum(float(t["pnl_usd"]) for t in tr), 2),
       "wins": sum(1 for t in tr if float(t["pnl_usd"]) > 0), "max_qty": max([int(t["quantity"]) for t in tr] or [0]),
       "list": [[str(t["entry_time"])[:16], t.get("side") or t.get("right"), t.get("strike"), int(t["quantity"]),
                 float(t["pnl_usd"]), t["exit_reason"]] for t in tr]}
print(json.dumps(out))
