"""Follow-up to quant_study.py: how many minutes of realized data before the first entry?
Chosen on the TRAINING seeds only; reported on the test seeds once (they were already used once for the
main study, so the final confirmation is a live-engine run on brand-new seeds - see engine_check.py)."""
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import quant_eval as Q          # noqa: E402


def prep(days):
    for d in days:
        for o in d.opps:
            r = o["_rv2_open"] if o["_rv2_open"] is not None else o["_iv_trading2"]
            iv = o["features"]["front_iv"] or o["ctx"]["atm_iv"]
            o["_vr_f"] = min(6.0, max(0.3, Q.C_UNITS * math.sqrt(r) / iv))
            o["_ev_f"], o["_pop_f"], o["_W_f"], o["_L_f"] = Q.mc_at(o, o["_vr_f"])


def variant(n_min):
    def score(o):
        if o["features"]["minutes_to_exit"] < Q.MIN_LEFT or o["ctx"]["mso"] < n_min:
            return None
        r = o["_ev_f"] / o["_cost"]
        return r if r >= 0 else None

    def size(o, eq, st):
        return Q.baseline_size(o, eq, st, stats=[o["_ev_f"], o["_pop_f"], o["_W_f"], o["_L_f"]], exits=(0.25, 0.30, True))
    return Q.Variant(f"2a, first entry after {n_min} min", score, lambda o: (0.25, 0.30, True), size)


train, test = Q.load(Q.TRAIN_SEEDS), Q.load(Q.TEST_SEEDS)
prep(train), prep(test)
print("Training (seeds 1, 2):\n" + Q.HEADER)
res = {}
for n in (0, 15, 30, 45, 60, 90):
    m = Q.metrics(Q.run(train, variant(n)))
    res[n] = m
    print(Q.fmt_row(f"wait {n} min", m))
best = max((n for n in res if res[n]["trades"] >= 10), key=lambda n: res[n]["sharpe_daily"] or -9)
print(f"\nChosen on training (daily Sharpe-like ratio, >= 10 trades): {best} min")
print("\nTest (seeds 42, 7, 11, 101, 202):\n" + Q.HEADER)
for n in sorted({0, best}):
    print(Q.fmt_row(f"wait {n} min", Q.metrics(Q.run(test, variant(n)))))
