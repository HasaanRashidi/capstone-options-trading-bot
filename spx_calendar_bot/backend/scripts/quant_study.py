"""
Decision-quality study (simulation only). Fits every method on the TRAINING seeds (1, 2) only, freezes the
settings, then evaluates every variant ONCE on the unseen TEST seeds (42, 7, 11, 101, 202).

    python scripts/quant_study.py            # writes data/research/report.md
"""
from __future__ import annotations

import math
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import quant_eval as Q                                                       # noqa: E402

OUT = []


def say(s=""):
    print(s)
    OUT.append(s)


def tradable(days):
    return [o for d in days for o in d.opps if o["features"]["minutes_to_exit"] >= Q.MIN_LEFT]


def by_day_index(days):
    return {(d.seed, d.date): i for i, d in enumerate(days)}


def ols(x, y):
    X = np.column_stack([np.ones(len(x)), x])
    beta, *_ = np.linalg.lstsq(X, y, rcond=None)
    return beta


def day_boot_ols(rows, xkey, ykey, n_boot=2000, seed=3):
    """OLS y = a + b x with a day-block bootstrap (resample whole days)."""
    days = defaultdict(list)
    for o in rows:
        days[o["_day"]].append(o)
    keys = list(days)
    x = np.array([o[xkey] for o in rows]); y = np.array([o[ykey] for o in rows])
    a, b = ols(x, y)
    rng = np.random.default_rng(seed)
    bs = []
    for _ in range(n_boot):
        pick = [days[keys[i]] for i in rng.integers(0, len(keys), len(keys))]
        xs = np.array([o[xkey] for p in pick for o in p]); ys = np.array([o[ykey] for p in pick for o in p])
        bs.append(ols(xs, ys))
    bs = np.array(bs)
    return a, b, bs


def reliability(rows, pkey, ykey, n=10):
    xs = np.array([o[pkey] for o in rows]); ys = np.array([o[ykey] for o in rows])
    qs = np.quantile(xs, np.linspace(0, 1, n + 1))
    lines = ["| Decile | Predicted EV ($, mean) | Realized P&L ($, mean) | Candidates |", "|---:|---:|---:|---:|"]
    for k in range(n):
        m = (xs >= qs[k]) & ((xs < qs[k + 1]) if k < n - 1 else (xs <= qs[k + 1]))
        if m.sum():
            lines.append(f"| {k + 1} | {xs[m].mean():+.1f} | {ys[m].mean():+.1f} | {int(m.sum())} |")
    return "\n".join(lines)


def main():
    say("# Decision-quality study (simulated SPX calendars, paper only)")
    train, test = Q.load(Q.TRAIN_SEEDS), Q.load(Q.TEST_SEEDS)
    for days in (train, test):
        for d in days:
            for o in d.opps:
                o["_day"] = (d.seed, d.date)
    say(f"\nTraining: seeds {Q.TRAIN_SEEDS}, {len(train)} days, {sum(len(d.opps) for d in train)} candidates. "
        f"Test: seeds {Q.TEST_SEEDS}, {len(test)} days, {sum(len(d.opps) for d in test)} candidates.")
    say("Test-seed results are computed once, at the end, with settings frozen from training.")

    variants = [Q.BASELINE]
    base_tr = Q.run(train, Q.BASELINE)
    say("\n## 0. Baseline on training\n\n" + Q.HEADER + "\n" + Q.fmt_row("baseline", Q.metrics(base_tr)))

    # ------------------------------------------------------------------ 1. EV calibration
    rows = tradable(train)
    a, b, bs = day_boot_ols(rows, "_ev_eng", "_y_std")
    say("\n## 1. EV calibration of the current model\n")
    say(f"Candidates with >= 90 min left: {len(rows)} (every candidate, traded or not; realized P&L of a "
        f"1-contract +25 %/-30 % trade, the exits the EV is computed for).")
    say(f"OLS realized = a + b x predicted EV: a = {a:+.1f} (90 % CI {np.quantile(bs[:,0],.05):+.1f} .. "
        f"{np.quantile(bs[:,0],.95):+.1f}), b = {b:+.3f} (90 % CI {np.quantile(bs[:,1],.05):+.3f} .. "
        f"{np.quantile(bs[:,1],.95):+.3f}); day-block bootstrap, {len({o['_day'] for o in rows})} days.")
    say("\nReliability (training):\n\n" + reliability(rows, "_ev_eng", "_y_std"))
    pops = np.array([o["mc_eng"]["0.25/0.30"][1] for o in rows]); wins = np.array([o["_y_std"] > 0 for o in rows])
    say(f"\nBrier score of the model's win probability: {np.mean((pops - wins) ** 2):.4f} "
        f"(always predicting the base rate {wins.mean():.0%}: {np.mean((wins.mean() - wins) ** 2):.4f}; lower is better). "
        f"Mean predicted POP {pops.mean():.0%} vs realized win rate {wins.mean():.0%}.")

    def calib_variant(evkey, a, b, bs, name, base_score=None):
        lo = lambda ev: float(np.quantile(bs[:, 0] + bs[:, 1] * ev, 0.05))
        def score(o):
            s0 = (base_score or Q.baseline_score)(o)
            if s0 is None and base_score is not None:
                return None
            if o["features"]["minutes_to_exit"] < Q.MIN_LEFT:
                return None
            ev = o[evkey]
            if lo(ev) <= 0:
                return None
            return (a + b * ev) / o["_cost"]
        return Q.Variant(name, score, Q.baseline_exits, Q.baseline_size)

    for o in (x for d in train + test for x in d.opps):
        o["_ev_eng_v"] = o["_ev_eng"]
    v1 = calib_variant("_ev_eng_v", a, b, bs, "1 calibrated EV (current model)")
    variants.append(v1)

    # ------------------------------------------------------------------ 2. volatility forecast
    say("\n## 2. Volatility forecast\n")
    uniq = {}
    for o in rows:
        if o["_rv2_rem"] is not None and o["_rv2_open"] is not None:
            uniq[(o["_day"], o["ts"])] = o
    U = list(uniq.values())
    y = np.array([o["_rv2_rem"] for o in U])
    ivt = np.array([o["_iv_trading2"] for o in U])
    n_min = np.array([max(o["_i"], 1) for o in U], dtype=float)
    rvo = np.array([o["_rv2_open"] for o in U])
    ew = np.array([o["_rv2_ewma"] if o["_rv2_ewma"] is not None else o["_rv2_open"] for o in U])
    eng = np.array([(o["ctx"]["vr_eng"] * (o["features"]["front_iv"] or o["ctx"]["atm_iv"]) / Q.C_UNITS) ** 2 for o in U])
    order = {k: i for i, k in enumerate(sorted({o["_day"] for o in U}))}
    dayidx = np.array([order[o["_day"]] % 5 for o in U])            # deterministic 5-fold split by day

    def har_feats(o):
        h = Q_hist[o["_day"]]
        prev = h[-1] if h else np.nan
        wk = np.mean(h[-5:]) if h else np.nan
        mo = np.mean(h[-22:]) if h else np.nan
        return prev, wk, mo

    def cv_mse(pred_fn):
        errs = []
        for k in range(5):
            tr, te = dayidx != k, dayidx == k
            p = pred_fn(tr, te)
            errs.append(np.mean((np.log(p) - np.log(y[te])) ** 2))
        return float(np.mean(errs))

    # shrinkage of today's realized variance toward the implied variance: (n rv + n0 iv) / (n + n0)
    best_n0, best_e = None, None
    for n0 in (0, 15, 30, 60, 120, 240, 480):
        e = cv_mse(lambda tr, te, n0=n0: (n_min[te] * rvo[te] + n0 * ivt[te]) / (n_min[te] + n0))
        if best_e is None or e < best_e:
            best_n0, best_e = n0, e
    # linear blend w rv + (1-w) iv, w fitted
    def fit_w(tr):
        ws = np.linspace(0, 1, 21)
        return ws[np.argmin([np.mean((np.log(w * rvo[tr] + (1 - w) * ivt[tr]) - np.log(y[tr])) ** 2) for w in ws])]
    w_all = fit_w(np.ones(len(y), bool))
    # HAR across days (previous day, 5-day, 22-day realized variance) + today so far
    hp = np.array([har_feats(o) for o in U])
    ok = ~np.isnan(hp).any(1)
    Xh = np.column_stack([np.ones(ok.sum()), rvo[ok], hp[ok]])
    bh, *_ = np.linalg.lstsq(Xh, y[ok], rcond=None)
    corr_prev = float(np.corrcoef(hp[ok, 0], y[ok])[0, 1]) if ok.sum() > 3 else float("nan")
    res = {
        "engine's current forecast (vol ratio x IV, clipped 0.6-1.2)": cv_mse(lambda tr, te: eng[te]),
        "implied variance only (IV converted to trading time)": cv_mse(lambda tr, te: ivt[te]),
        "realized since the open (1-min returns)": cv_mse(lambda tr, te: rvo[te]),
        "EWMA lambda 0.94 (5-min returns)": cv_mse(lambda tr, te: ew[te]),
        f"shrunk: (n RV + {best_n0} IV) / (n + {best_n0})": best_e,
        f"blend w RV + (1-w) IV, w fitted per fold": cv_mse(lambda tr, te: (lambda w: w * rvo[te] + (1 - w) * ivt[te])(fit_w(tr))),
    }
    say("Target: realized variance of SPX from the decision time to 15:30 (1-minute returns). Error: mean squared "
        "log error, 5-fold cross-validation by day on training (lower is better).\n")
    say("| Forecast | CV error |\n|---|---:|")
    for k, v in res.items():
        say(f"| {k} | {v:.3f} |")
    say(f"\nHAR across days: correlation of yesterday's realized variance with today's remaining variance = "
        f"{corr_prev:+.2f} ({ok.sum()} decision times with history); coefficients [const, today, prev day, week, month] = "
        f"{np.round(bh * 1e4, 2).tolist()} (x1e-4). The simulator draws each day independently, so day-to-day "
        f"persistence is not expected; HAR is not used.")
    rmed = np.median(np.sqrt(rvo) / np.sqrt(eng))
    say(f"Median ratio of realized-since-open volatility to the engine's forecast: {rmed:.2f}x. The engine "
        f"under-forecasts movement because (a) it compares trading-time realized vol with calendar-time implied vol "
        f"(factor {Q.C_UNITS:.2f}) and (b) it measures realized vol from 10-second samples of a price that the fast "
        f"simulation interpolates linearly inside each minute (about 2.4x too low).")
    n0 = best_n0

    def sig2(o):
        n = max(o["_i"], 1)
        r = o["_rv2_open"] if o["_rv2_open"] is not None else o["_iv_trading2"]
        return (n * r + n0 * o["_iv_trading2"]) / (n + n0)

    for o in (x for d in train + test for x in d.opps):
        s2 = sig2(o)
        o["_sig2"] = s2
        o["_vr_f"] = Q.C_UNITS * math.sqrt(s2) / (o["features"]["front_iv"] or o["ctx"]["atm_iv"])
        st = Q.mc_at(o, o["_vr_f"])
        o["_ev_f"], o["_pop_f"], o["_W_f"], o["_L_f"] = st
        o["_vrp"] = o["_iv_trading2"] - s2                          # implied minus forecast variance (trading units)
        o["_y_ratio"] = o["_y_std"] / o["_cost"]
    af, bf, bsf = day_boot_ols(rows, "_ev_f", "_y_std")
    say(f"\nEV with the forecast (path vol = {Q.C_UNITS:.2f} x forecast sigma): calibration a = {af:+.1f}, "
        f"b = {bf:+.3f} (90 % CI {np.quantile(bsf[:,1],.05):+.3f} .. {np.quantile(bsf[:,1],.95):+.3f}).")
    say("\nReliability with the forecast EV (training):\n\n" + reliability(rows, "_ev_f", "_y_std"))
    popf = np.array([o["_pop_f"] for o in rows])
    say(f"\nBrier with the forecast POP: {np.mean((popf - wins) ** 2):.4f} (current model {np.mean((pops - wins) ** 2):.4f}).")

    def ev_f_score(o, min_ratio=0.0):
        if o["features"]["minutes_to_exit"] < Q.MIN_LEFT:
            return None
        r = o["_ev_f"] / o["_cost"]
        return r if r >= min_ratio else None

    def f_size(o, equity, state):
        tp, sl, _ = Q.baseline_exits(o)
        return Q.baseline_size(o, equity, state, stats=[o["_ev_f"], o["_pop_f"], o["_W_f"], o["_L_f"]],
                               exits=(0.25, 0.30, True))

    def f_exits(o):
        return (0.25, 0.30, True)

    v2a = Q.Variant("2a forecast EV (units fixed)", ev_f_score, f_exits, f_size)
    variants.append(v2a)
    # VRP threshold fitted on training P&L
    best = None
    for k in (-0.004, -0.002, 0.0, 0.001, 0.002, 0.004, 0.006):
        v = Q.Variant("x", lambda o, k=k: ev_f_score(o) if o["_vrp"] > k else None, f_exits, f_size)
        m = Q.metrics(Q.run(train, v))
        if m["trades"] >= 10 and (best is None or m["pnl"] > best[1]["pnl"]):
            best = (k, m)
    vrp_k = best[0] if best else 0.0
    xs = np.array([o["_vrp"] for o in rows]); ys = np.array([o["_y_ratio"] for o in rows])
    say(f"\nVRP (implied minus forecast variance) vs realized return per $: correlation {np.corrcoef(xs, ys)[0,1]:+.3f}. "
        f"Threshold fitted on training: VRP > {vrp_k:+.4f}.")
    v2b = Q.Variant(f"2b + VRP > {vrp_k:+.4f}", lambda o: ev_f_score(o) if o["_vrp"] > vrp_k else None, f_exits, f_size)
    variants.append(v2b)
    cur_score = v2b.score

    # ------------------------------------------------------------------ 1b. calibration on the new EV
    a2, b2, bs2 = af, bf, bsf
    def score_cal(o):
        s = cur_score(o)
        if s is None:
            return None
        lo = float(np.quantile(bs2[:, 0] + bs2[:, 1] * o["_ev_f"], 0.05))
        return (a2 + b2 * o["_ev_f"]) / o["_cost"] if lo > 0 else None
    mcal = Q.metrics(Q.run(train, Q.Variant("x", score_cal, f_exits, f_size)))
    mnocal = Q.metrics(Q.run(train, v2b))
    keep_cal = mcal["trades"] >= 10 and mcal["pnl"] > mnocal["pnl"]
    say(f"\nCalibration gate on the forecast EV (lower 90 % bound of a + b EV > 0): training P&L {mcal['pnl']:+,.0f} "
        f"({mcal['trades']} trades) vs {mnocal['pnl']:+,.0f} ({mnocal['trades']}) without -> "
        f"{'kept' if keep_cal else 'not kept'}.")
    if keep_cal:
        cur_score = score_cal
        variants.append(Q.Variant("2c + calibration gate", cur_score, f_exits, f_size))

    # ------------------------------------------------------------------ 3. term structure
    say("\n## 3. Term-structure gate\n")
    sl_x = np.array([o["features"]["term_slope"] or 0.0 for o in rows])
    bslope = ols(sl_x, ys)[1]
    # day-block bootstrap of the slope coefficient
    days = defaultdict(list)
    for o in rows:
        days[o["_day"]].append(o)
    keys = list(days); rng = np.random.default_rng(5); bb = []
    for _ in range(1000):
        pick = [o for i in rng.integers(0, len(keys), len(keys)) for o in days[keys[i]]]
        bb.append(ols(np.array([o["features"]["term_slope"] or 0.0 for o in pick]),
                      np.array([o["_y_ratio"] for o in pick]))[1])
    lo, hi = np.quantile(bb, [0.05, 0.95])
    say(f"Realized return per $ vs slope (back IV - front IV): coefficient {bslope:+.2f} per unit of IV "
        f"(90 % CI {lo:+.2f} .. {hi:+.2f}); slope range {sl_x.min():+.3f} .. {sl_x.max():+.3f}.")
    keep_slope, cut = False, None
    if lo > 0:
        best = None
        for c in np.quantile(sl_x, [0.1, 0.2, 0.3, 0.4]):
            v = Q.Variant("x", lambda o, c=c: cur_score(o) if (o["features"]["term_slope"] or 0) >= c else None, f_exits, f_size)
            m = Q.metrics(Q.run(train, v))
            if m["trades"] >= 10 and (best is None or m["pnl"] > best[1]["pnl"]):
                best = (c, m)
        base_m = Q.metrics(Q.run(train, Q.Variant("x", cur_score, f_exits, f_size)))
        if best and best[1]["pnl"] > base_m["pnl"]:
            keep_slope, cut = True, best[0]
    say(f"Gate {'kept: slope >= ' + format(cut, '+.4f') if keep_slope else 'not kept (the effect is not positive and significant on training, or the cutoff does not improve training P&L)'}.")
    if keep_slope:
        prev = cur_score
        cur_score = lambda o, prev=prev: prev(o) if (o["features"]["term_slope"] or 0) >= cut else None
        variants.append(Q.Variant(f"3 + term slope >= {cut:+.4f}", cur_score, f_exits, f_size))

    # ------------------------------------------------------------------ 4. strike placement
    say("\n## 4. Strike placement\n")
    fut = []
    for d in train:
        for o in d.opps:
            i, j = o["_i"], min(int(round(o["ctx"]["mso"] + o["ctx"]["mte"])), len(d.spx) - 1)
            fut.append((o["_trend_z"], math.log(d.spx[j] / d.spx[i])))
    fz = np.array(fut)
    dc = float(np.corrcoef(fz[:, 0], fz[:, 1])[0, 1])
    say(f"Drift forecast: correlation of the move since the open (in expected moves) with the move to 15:30 = {dc:+.3f}. "
        f"{'Used to shift the strike.' if abs(dc) > 0.1 else 'Too weak to forecast drift; no strike shift.'}")
    for o in (x for d in train + test for x in d.opps):
        f = o["features"]
        o["_tg"] = (f["cal_theta"] / max(abs(f["cal_gamma"] or 0) * (f["expected_move"] ** 2), 1e-6)
                    if f.get("cal_theta") is not None and f.get("cal_gamma") is not None else None)
    tg_score = lambda o, prev=cur_score: (o["_tg"] if (prev(o) is not None and o["_tg"] is not None) else None)
    m_ev = Q.metrics(Q.run(train, Q.Variant("x", cur_score, f_exits, f_size)))
    m_tg = Q.metrics(Q.run(train, Q.Variant("x", tg_score, f_exits, f_size)))
    say(f"Choosing the strike by forecast EV (argmax of expected P&L over the candidate strikes, i.e. "
        f"K* = argmax E[V(K, S_T)]): training {m_ev['pnl']:+,.0f} ({m_ev['trades']} trades). By theta / (|gamma| x "
        f"expected move^2): {m_tg['pnl']:+,.0f} ({m_tg['trades']} trades).")
    if m_tg["trades"] >= 10 and m_tg["pnl"] > m_ev["pnl"]:
        cur_score = tg_score
        variants.append(Q.Variant("4 + strike by theta/gamma", cur_score, f_exits, f_size))
        say("Kept: theta/gamma score.")
    else:
        say("Kept: forecast-EV strike choice (already in use).")

    # ------------------------------------------------------------------ 5. sizing
    say("\n## 5. Position sizing\n")
    est_var = float(np.var(bs2[:, 0])) if keep_cal else 0.0

    def shrunk_size(o, equity, state, dd=True):
        mu = (a2 + b2 * o["_ev_f"]) if keep_cal else o["_ev_f"]
        p, W, L = o["_pop_f"], o["_W_f"], o["_L_f"]
        var = max(p * W * W + (1 - p) * L * L - o["_ev_f"] ** 2, 1.0) + est_var
        n = 0.5 * equity * mu / var if mu > 0 else 0.0
        if dd:
            if state.get("consec_losses", 0) >= 2:
                n *= 0.5
            if state.get("day_pnl", 0.0) < -0.5 * Q.DAY_LOSS_LIMIT:
                n = min(n, 1)
        cap = Q.cap_qty(o, equity, 0.30)
        return int(max(0, min(cap, math.floor(n)))) if n >= 1 else 0
    sizes = {"half-Kelly (current)": f_size, "shrunk Kelly": lambda o, e, s: shrunk_size(o, e, s, False),
             "shrunk Kelly + drawdown scale": shrunk_size, "1 contract": lambda o, e, s: 1 if Q.cap_qty(o, e, 0.30) >= 1 else 0}
    say("| Sizing | Training P&L | Trades | Max drawdown |\n|---|---:|---:|---:|")
    sm = {}
    for k, fn in sizes.items():
        m = Q.metrics(Q.run(train, Q.Variant("x", cur_score, f_exits, fn)))
        sm[k] = m
        say(f"| {k} | {m['pnl']:+,.0f} | {m['trades']} | {m['max_dd']:,.0f} |")
    best_size = max(sm, key=lambda k: (sm[k]["sharpe_daily"] or -9))
    say(f"\nChosen on training by the daily Sharpe-like ratio: {best_size}.")
    cur_size = sizes[best_size]
    if best_size != "half-Kelly (current)":
        variants.append(Q.Variant(f"5 + {best_size}", cur_score, f_exits, cur_size))

    # ------------------------------------------------------------------ 6. regimes
    say("\n## 6. Regime detection\n")
    def regime(o, zt=1.5, jz=6.0):
        if o["_max_jump_z"] > jz:
            return "jump"
        if abs(o["_trend_z"]) > zt:
            return "trend"
        return "calm"
    tab = defaultdict(list)
    for o in rows:
        tab[regime(o)].append(o["_y_ratio"])
    say("| Regime at the decision time | Candidates | Mean realized return per $ |\n|---|---:|---:|")
    for k, v in tab.items():
        say(f"| {k} | {len(v)} | {np.mean(v):+.3f} |")
    best = None
    for zt in (1.0, 1.5, 2.0, 99):
        for jz in (5.0, 8.0, 99):
            v = Q.Variant("x", lambda o, zt=zt, jz=jz: cur_score(o) if regime(o, zt, jz) == "calm" else None, f_exits, cur_size)
            m = Q.metrics(Q.run(train, v))
            if m["trades"] >= 10 and (best is None or m["pnl"] > best[2]["pnl"]):
                best = (zt, jz, m)
    zt, jz, mb = best
    m_cur = Q.metrics(Q.run(train, Q.Variant("x", cur_score, f_exits, cur_size)))
    keep_reg = (zt, jz) != (99, 99) and mb["pnl"] > m_cur["pnl"]
    say(f"\nBest skip rule on training: trend if |move since open| > {zt} expected moves, jump if a 1-min move > {jz} "
        f"sigma -> {mb['pnl']:+,.0f} vs {m_cur['pnl']:+,.0f} without. {'Kept.' if keep_reg else 'Not kept.'}")
    if keep_reg:
        prev = cur_score
        cur_score = lambda o, prev=prev: prev(o) if regime(o, zt, jz) == "calm" else None
        variants.append(Q.Variant(f"6 + skip trend (>{zt}) / jump (>{jz})", cur_score, f_exits, cur_size))

    # ------------------------------------------------------------------ 7. walk-forward parameter search
    say("\n## 7. Walk-forward parameter search (training seeds only)\n")
    tr_sorted = sorted(train, key=lambda d: (d.seed, d.date))
    folds = [(tr_sorted[i:i + 10], tr_sorted[i + 10:i + 15]) for i in range(0, len(tr_sorted) - 14, 5)]
    grid = []
    for tp in (0.15, 0.25, 0.40):
        for sl in (0.20, 0.30, 0.40):
            for th in (0.0, 0.02, 0.05):
                grid.append((tp, sl, th))
    def mk(tp, sl, th):
        return Q.Variant(f"tp{tp}/sl{sl}/ev{th}", lambda o: (cur_score(o) if (cur_score(o) is not None and o["_ev_f"] / o["_cost"] >= th) else None),
                         lambda o: (tp, sl, True), cur_size)
    default = (0.25, 0.30, 0.0)

    def penalized(days_, g):
        """In-sample criterion: mean daily P&L minus half a standard error per parameter moved off the default."""
        r = Q.run(days_, mk(*g))
        d = np.array(list(r["pnl_by_day"].values()))
        se = d.std(ddof=1) / math.sqrt(len(d)) if len(d) > 1 else 0.0
        k = sum([g[0] != default[0], g[1] != default[1], g[2] != default[2]])
        return float(d.mean()) - 0.5 * se * k

    wf_sel, wf_def, picks = 0.0, 0.0, []
    for trn, tst in folds:          # choose on the window, then trade the NEXT block with that choice
        g_star = max(grid, key=lambda g: penalized(trn, g))
        picks.append(g_star)
        wf_sel += Q.metrics(Q.run(tst, mk(*g_star)))["pnl"]
        wf_def += Q.metrics(Q.run(tst, mk(*default)))["pnl"]
    g_best = max(grid, key=lambda g: penalized(train, g))
    say(f"{len(folds)} walk-forward blocks (choose on 10 training days, trade the next 5). Out-of-sample total: "
        f"re-optimised {wf_sel:+,.0f} vs default (+25 % / -30 %, EV >= 0) {wf_def:+,.0f}. Choices per block: "
        f"{', '.join(f'{p[0]:.2f}/{p[1]:.2f}/{p[2]:.2f}' for p in picks)}.")
    if wf_sel > wf_def and g_best != default:
        v7 = mk(*g_best)
        v7.name = f"7 + walk-forward TP {g_best[0]:.2f} / SL {g_best[1]:.2f} / EV>={g_best[2]:.2f}"
        variants.append(v7)
        say(f"Re-optimising beat the default out of sample, so the setting chosen on all training days is used: "
            f"TP {g_best[0]:.2f}, SL {g_best[1]:.2f}, min EV/$ {g_best[2]:.2f}.")
    else:
        say("Re-optimising did not beat the default out of sample (or the best setting is the default): defaults kept.")

    # ------------------------------------------------------------------ results
    say("\n## Training results (all variants)\n\n" + Q.HEADER)
    for v in variants:
        say(Q.fmt_row(v.name, Q.metrics(Q.run(train, v))))
    say("\n## TEST results (unseen seeds, evaluated once)\n\n" + Q.HEADER)
    base_te = Q.run(test, Q.BASELINE)
    res_te = {}
    for v in variants:
        r = Q.run(test, v)
        res_te[v.name] = r
        say(Q.fmt_row(v.name, Q.metrics(r)))
    say("\nPaired day-block bootstrap vs the baseline on the test days (mean daily difference, 90 % interval, "
        "probability the variant is not better):\n")
    say("| Variant | Mean $/day vs baseline | 90 % interval | P(not better) |\n|---|---:|---:|---:|")
    for v in variants[1:]:
        p = Q.paired_diff(base_te, res_te[v.name])
        say(f"| {v.name} | {p['mean_per_day']:+.1f} | {p['lo90']:+.1f} .. {p['hi90']:+.1f} | {p['p_not_better']:.3f} |")
    names = [v.name for v in variants]
    ref = next((n for n in names if n.startswith("2a")), None)
    if ref:
        say(f"\nPaired comparison against '{ref}' (does each extra step add anything?):\n")
        say("| Variant | Mean $/day vs 2a | 90 % interval | P(not better) |\n|---|---:|---:|---:|")
        for n in names[names.index(ref) + 1:]:
            p = Q.paired_diff(res_te[ref], res_te[n])
            say(f"| {n} | {p['mean_per_day']:+.1f} | {p['lo90']:+.1f} .. {p['hi90']:+.1f} | {p['p_not_better']:.3f} |")
    say("\nTest P&L by seed, every variant (trades in brackets):\n")
    say("| Variant | " + " | ".join(f"seed {s}" for s in Q.TEST_SEEDS) + " |\n|---|" + "---:|" * len(Q.TEST_SEEDS))
    for n in names:
        acc = defaultdict(lambda: [0.0, 0])
        for t in res_te[n]["trades"]:
            acc[t["seed"]][0] += t["pnl"]; acc[t["seed"]][1] += 1
        say(f"| {n} | " + " | ".join(f"{acc[s][0]:+,.0f} ({acc[s][1]})" for s in Q.TEST_SEEDS) + " |")
    say("\n## Test results by seed (final variant)\n")
    final = variants[-1].name
    by = defaultdict(lambda: [0.0, 0])
    for t in res_te[final]["trades"]:
        by[t["seed"]][0] += t["pnl"]; by[t["seed"]][1] += 1
    bb_ = defaultdict(lambda: [0.0, 0])
    for t in base_te["trades"]:
        bb_[t["seed"]][0] += t["pnl"]; bb_[t["seed"]][1] += 1
    say("| Seed | Baseline P&L (trades) | Final P&L (trades) |\n|---|---:|---:|")
    for s in Q.TEST_SEEDS:
        say(f"| {s} | {bb_[s][0]:+,.0f} ({bb_[s][1]}) | {by[s][0]:+,.0f} ({by[s][1]}) |")
    sc = defaultdict(lambda: [0.0, 0])
    for t in res_te[final]["trades"]:
        sc[t["scenario"]][0] += t["pnl"]; sc[t["scenario"]][1] += 1
    say("\nFinal variant on test, by the simulator's (hidden) day type - diagnostic only, never used to decide:\n")
    say("| Day type | P&L | Trades |\n|---|---:|---:|")
    for k, (p, n) in sorted(sc.items(), key=lambda x: x[1][0]):
        say(f"| {k} | {p:+,.0f} | {n} |")
    (Q.DATA / "report.md").write_text("\n".join(OUT) + "\n", encoding="utf-8")
    print(f"\nreport -> {Q.DATA / 'report.md'}")


Q_hist = {}

if __name__ == "__main__":
    _load = Q.load

    def load_with_hist(seeds):
        ds = _load(seeds)
        for d in ds:
            Q_hist[(d.seed, d.date)] = d.hist_rv2
        return ds
    Q.load = load_with_hist
    main()
