#!/usr/bin/env python3
"""
mi6_v2.py -- MI6 Core v2: your path picks the direction, the market prices the
odds, the levels pick the strikes. Local only (reads Schwab data): never commit.

Written 2026-12-13 for Eugenio. Since 2026-12-13 this is the ONLY trading
engine: the old one (core_plan.py) was retired to Old_trading_engine/ and this
file no longer imports it. Every plan, ticket, push, email and page doc is
stamped "MI6 v2" so you always know which engine produced a trade.

    py mi6_v2.py plan                 morning plan  -> mi6_plan_today.json (+ text, PLAN_DOC for the page,
                                      mi6_feed/mi6_feed.json for the gex-trading-agent phone app)
    py mi6_v2.py monitor              intraday: triggers -> ALERTS_JSON (actionable only)
    py mi6_v2.py show                 print today's plan
    py mi6_v2.py review               score every logged alert against what price did
    options: --paths mi6_paths.json   your bias path per symbol (see the template)
             --root DIR               GEX folder with the data (default: this folder)
             --out DIR                where plan/state/ledger are written (default: --root)

WHAT CHANGED VERSUS THE OLD ENGINE, core_plan.py (the five improvements)
 1. YOUR PATH DRIVES DIRECTION, THE MARKET DRIVES THE ODDS. mi6_paths.json says,
    per symbol: up / down / range / none, a target, a date, your confidence and an
    invalidation level. Only setups in that direction are built. Every ticket is
    priced on two distributions: NEUTRAL (the symbol's own 20-year return shape,
    fat tails and skew included, scaled to today's vol, drifting only at the
    carry rate the option prices assume -- no view) and PATH (the
    same shocks plus a drift that reaches your target by your date). The ticket's
    expected value is  confidence x EV(path) + (1 - confidence) x EV(neutral).
    It must pay if you are right AND not bleed much if you are wrong. The dated
    Karsan PLAYBOOK bonuses and the flat-RV "edge" are gone.
 2. STRUCTURES COME FROM THE LEVELS AND ARE PRICED BY THEIR EXIT PLAN. For each
    setup: a debit vertical (long at the level, short at the target level), a
    butterfly (body at the target level) and a credit spread beyond the level that
    must hold. Each is simulated day by day WITH its stop and take-profit, so the
    expected value, chance of profit and average win/loss are the ones you would
    get by following the ticket, not hold-to-expiry fantasies.
    Setup types follow your own gamma framework:
      FADE   reversal at a level. Positive gamma: allowed. Negative gamma: only
             with a divergence in context (item 3) -- walls do not hold there.
      BREAK  continuation through a level in the path's direction. Negative
             gamma only (where dealer hedging accelerates the move).
      RANGE  positive gamma and a range path: iron condor beyond both walls.
 3. DIVERGENCE MEANS MOMENTUM ONLY IN CONTEXT. Bearish RSI divergence counts only
    while the security is TOPPING (20-bar high made in the last 10 bars, close
    still within 2.5 ATR of it, and on the hourly chart that high sits at the
    resistance being traded); bullish only while BOTTOMING (the mirror at the
    20-bar low and the support). Daily (weight 2) and hourly (weight 1, bars from the 15-minute
    captures). An opposing divergence in context vetoes the trade; so do RSI
    extremes against the trade (no short when oversold, no long when overbought,
    per symbol from its own RSI history).
 4. TRIGGERS AND EXITS THAT FIT THE STRUCTURE. A level must actually be tested;
    confirmation needs two captures beyond the level by a margin; an alert is
    refused if price has already run away from the level ("chased"); a debit's
    stop sits beyond the noise (level -/+ max(band, 0.5 daily sigma), on a
    close), not 0.04% from the entry; a credit's short strike sits AT that stop
    and it is managed by your credit rules (50% take-profit, 2x-credit stop). A setup that is not yet actionable is re-checked on the
    next run instead of being burned for the day.
 5. ONE ACTIONABLE GATE, SIZING, AND A LEDGER. Actionable = in the path's
    direction, not invalidated, divergence gate passed, live quotes, slippage
    <= 10% of mid, R:R >= 1.5 (debits) or credit >= 30% of width (credits), path
    EV >= +10% of risk, neutral EV >= -15% of risk, chance of profit >= 30%
    (debits) / 60% (credits), not expiring on an OPEX/event day, no credit within
    48 h of FOMC/CPI/NFP/PPI, and the contract count fits the per-trade and the
    correlated-bucket (SPX/SPY/QQQ/IWM/SMH) risk budgets. Every evaluated
    trigger -- actionable or not -- is written to mi6_ledger.csv, and `review`
    scores them, so the bar can be calibrated on outcomes instead of guessed.

HONEST LIMITS
 - The return distribution is history scaled to a vol forecast (0.5 x IV30 +
   0.5 x RV20). It knows fat tails and skew; it does not know about tomorrow's
   CPI. Event days are flagged, and credits are blocked near them.
 - Options are re-valued along each path with Black-Scholes on each leg's own IV
   held fixed (sticky strike). Real vol rises in sell-offs, which helps long puts
   and hurts short puts a little more than modelled.
 - Divergence is a filter and a ranking aid here, never a probability boost: no
   backtest has shown how much it is worth. The ledger is how you find out.
 - The thresholds are starting values. Do not trust them until `review` has 50+
   alerts behind them.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import sys
from datetime import date, datetime, timedelta, timezone

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))

# ----------------------------------------------------------------- config ----
DEFAULTS = {
    "symbols": ["SPX", "SPY", "QQQ", "IWM", "SMH", "TLT"],
    "dte_min": 7, "dte_max": 35, "max_expiries": 3,
    "band": 0.0025,               # touch band around a level
    "room_em": 0.40,              # target at least 0.4 two-week expected moves from the level
    "reach_em": 1.50,             # ... and at most 1.5 (reachable within the DTE window)
    "vol_blend_iv": 0.5,          # vol forecast = w * IV30 + (1 - w) * RV20
    "slip_frac": 0.5,             # assumed fill: mid + 50% of (natural - mid)
    "min_ev_path": 0.10,          # EV (confidence-weighted) per $ of max loss
    "min_ev_neutral": -0.15,      # EV if your path is wrong, per $ of max loss
    "min_rr_debit": 1.5,
    "min_credit_width": 0.30,
    "min_pop_debit": 0.30, "min_pop_credit": 0.60,
    "max_slip": 0.10,             # (natural - mid) / mid
    "tp_frac": 0.60,              # debits: take profit at 60% of max gain
    "credit_tp_frac": 0.50,       # credits: take profit at 50% of the credit
    "credit_stop_mult": 2.0,      # credits: stop when it costs 2x the credit to close
    "stop_sigma": 0.5,            # stop = level -/+ max(band, 0.5 x daily sigma)
    "max_chase_sigma": 0.5,       # no alert once price is 0.5 daily sigma past the level
    "confirm_frac": 0.25,         # confirmation margin = 0.25 x band beyond the level
    "default_confidence": 0.50,
    "block_credit_hours": 48,
    "credit_block_events": ["FOMC", "CPI", "NFP", "PPI"],
    "avoid_expiry_events": ["OPEX"],
    "nav": None,                  # set in mi6_paths.json to get contract counts
    "risk_per_trade_pct": 0.005,  # 0.5% of NAV at max loss per ticket
    "bucket_risk_pct": 0.02,      # 2% of NAV across SPX/SPY/QQQ/IWM/SMH tickets per day
    "divergence_required_negative_gamma_fade": True,
    "n_paths": 2000,
}
EQUITY_BUCKET = {"SPX", "SPY", "QQQ", "IWM", "SMH", "XLK", "XLF"}
SYMMETRIC_SHAPE = {"TLT", "GLD"}      # no own long history here: mirrored SPX shocks
WING = {"SPX": 25, "SPY": 5, "QQQ": 5, "IWM": 3, "SMH": 5, "TLT": 1, "GLD": 5}
RATE = 0.04
LOG_COLS = ["utc", "id", "symbol", "type", "side", "actionable", "spot", "level",
            "target", "stop", "structure", "expiry", "legs", "cost", "max_gain",
            "max_loss", "rr", "ev_path", "ev_neutral", "pop_path", "pop_neutral",
            "avg_win", "avg_loss", "confidence", "divergence", "regime", "contracts",
            "fails", "leg_iv"]

ENGINE = "MI6 v2"                     # stamped on every plan, ticket, push, email and page doc
TAG = f"[{ENGINE}]"
THEO_HALF_SPREAD = 0.03               # assumed half-spread on a leg priced off its IV (no quote)


# -------------------------------------------------------------- data layer ----
# Self-contained since 2026-12-13: the old engine (core_plan.py) now lives in
# Old_trading_engine/ and nothing here imports it.
def _cal(root=None):
    """market_calendar.py from the GEX folder (shared data module, not an engine)."""
    for d in (root, HERE):
        if d and d not in sys.path:
            sys.path.insert(0, d)
    import market_calendar
    return market_calendar


def feed_path(root):
    return os.path.join(root, "docs", "latest.json")


def pull_path(root):
    return os.path.join(root, "schwab_intraday_pull.json")


def events_path(root):
    return os.path.join(root, "mi6_events.json")


def load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def load_events(root):
    return (load_json(events_path(root), {}) or {}).get("events", [])


def et_now(now_utc):
    return _cal().et_wall_clock(now_utc)


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def expiry_close_utc(exp):
    cal = _cal()
    d = date.fromisoformat(exp)
    c = cal.session_close(d)
    return datetime(d.year, d.month, d.day, c.hour, c.minute) - cal.et_offset(d)


def events_between(events, start_utc, end_utc):
    cal = _cal()
    out = []
    for ev in events:
        d = date.fromisoformat(ev["date"])
        hh, mm = (int(x) for x in ev.get("time", "09:30").split(":"))
        t = datetime(d.year, d.month, d.day, hh, mm) - cal.et_offset(d)
        if start_utc.replace(tzinfo=None) <= t <= end_utc.replace(tzinfo=None):
            out.append(ev)
    return out


def intraday_today(symbol, day, root):
    """Today's 15-min captures for symbol, oldest first."""
    out = []
    try:
        with open(os.path.join(root, "history", "intraday_state.csv"), newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                if r.get("symbol") != symbol:
                    continue
                try:
                    ts = datetime.fromisoformat(r["capture_ts"].replace("Z", "+00:00"))
                    if et_now(ts).date() != day:
                        continue
                    out.append({"ts": ts, "spot": float(r["spot"]),
                                "flip": _f(r.get("flip")), "call_wall": _f(r.get("call_wall")),
                                "put_wall": _f(r.get("put_wall")), "regime": r.get("regime")})
                except (KeyError, ValueError):
                    continue
    except OSError:
        pass
    return sorted(out, key=lambda x: x["ts"])


def chain_for(pull, symbol, now_utc, dte_min=7, dte_max=35):
    """{expiry: {"C": {K: leg}, "P": {K: leg}, "days", "T"}} inside the DTE window.
    A leg with no live quote is priced off its own IV and flagged theoretical."""
    b = (pull or {}).get("symbols", {}).get(symbol) or {}
    today = et_now(now_utc).date()
    out = {}
    for row in b.get("contracts") or []:
        exp, K, cp_, oi, vol, ivp, dl, gm, bid, ask, mark, dte, root_ = (list(row) + [None] * 13)[:13]
        if symbol == "SPX" and root_ and root_ != "SPXW":
            continue
        try:
            K = float(K)
            days = (date.fromisoformat(exp) - today).days
        except (TypeError, ValueError):
            continue
        if not (dte_min <= days <= dte_max):
            continue
        bid, ask, mark = _f(bid) or 0.0, _f(ask) or 0.0, _f(mark)
        iv = (_f(ivp) or 0) / 100.0
        T = max((expiry_close_utc(exp) - now_utc.replace(tzinfo=None)).total_seconds()
                / (365 * 86400), 1 / (365 * 24))
        theo = False
        if ask <= 0:
            spot = _f(b.get("spot"))
            if not spot or not (0.01 < iv < 3):
                continue
            mid = float(bs_price(cp_, spot, K, T, iv))
            if mid < 0.05:
                continue
            bid, ask, theo = mid * (1 - THEO_HALF_SPREAD), mid * (1 + THEO_HALF_SPREAD), True
        else:
            mid = (bid + ask) / 2 if bid > 0 else (mark or ask / 2)
        out.setdefault(exp, {"C": {}, "P": {}, "days": days, "T": T})[cp_][K] = {
            "K": K, "cp": cp_, "bid": bid, "ask": ask, "mid": mid, "iv": iv,
            "oi": int(_f(oi) or 0), "exp": exp, "T": T, "theo": theo}
    return out


def levels_for(sym, feed_sym, live, band=0.0025):
    """(supports, resistances) as [{strike, grade, tag}]; live walls/flip added."""
    lv = feed_sym.get("levels") or {}
    sup = [{"strike": x["strike"], "grade": x["grade"], "tag": x.get("wall") or x.get("label")}
           for x in lv.get("support", []) if x.get("grade") in ("A", "B", "C")]
    res = [{"strike": x["strike"], "grade": x["grade"], "tag": x.get("wall") or x.get("label")}
           for x in lv.get("resistance", []) if x.get("grade") in ("A", "B", "C")]
    spot = live["spot"]
    for k, tag in ((live.get("put_wall"), "put_wall"), (live.get("call_wall"), "call_wall"),
                   (live.get("flip"), "flip")):
        if not k:
            continue
        tgt = sup if k < spot else res
        if all(abs(x["strike"] - k) / k > 0.002 for x in tgt):
            tgt.append({"strike": k, "grade": "B", "tag": tag})
    sup = sorted([x for x in sup if x["strike"] < spot * (1 - band / 2)], key=lambda x: -x["strike"])
    res = sorted([x for x in res if x["strike"] > spot * (1 + band / 2)], key=lambda x: x["strike"])
    return sup, res


def live_context(sym, feed, pull, now_utc, root):
    """Spot, gamma levels and vol for sym: live pull first, then today's captures, then the feed."""
    fs = feed.get(sym) or {}
    rows = intraday_today(sym, et_now(now_utc).date(), root)
    last = rows[-1] if rows else None
    pb = (pull or {}).get("symbols", {}).get(sym) or {}
    pull_spot = _f((pb.get("underlying") or {}).get("last")) or _f(pb.get("spot"))
    spot = pull_spot or (last or {}).get("spot") or fs.get("spot")
    vol = fs.get("vol") or {}
    credit = ((feed.get("market") or {}).get("credit_stress") or {})
    return {
        "symbol": sym, "spot": spot,
        "flip": (last or {}).get("flip") or fs.get("flip"),
        "call_wall": (last or {}).get("call_wall") or fs.get("call_wall"),
        "put_wall": (last or {}).get("put_wall") or fs.get("put_wall"),
        "regime": (last or {}).get("regime") or fs.get("regime"),
        "iv30": vol.get("atm_iv_30d") or 0.2, "rv": vol.get("rv_20d") or vol.get("atm_iv_30d") or 0.2,
        "credit_state": credit.get("state"),
        "flow": (fs.get("flow_intensity") or {}).get("grade"),
        "rows": rows,
    }


# ------------------------------------------------------------------- math ----
def _erf(x):
    """Vectorised erf (Abramowitz-Stegun 7.1.26, |error| < 1.5e-7)."""
    x = np.asarray(x, dtype=float)
    s = np.sign(x)
    a = np.abs(x)
    t = 1.0 / (1.0 + 0.3275911 * a)
    y = 1.0 - (((((1.061405429 * t - 1.453152027) * t) + 1.421413741) * t
                - 0.284496736) * t + 0.254829592) * t * np.exp(-a * a)
    return s * y


def ncdf(x):
    return 0.5 * (1.0 + _erf(np.asarray(x, dtype=float) / math.sqrt(2.0)))


def bs_price(cp_, S, K, T, sig, r=RATE):
    """Vectorised Black-Scholes price per share; T <= 0 gives intrinsic."""
    S = np.asarray(S, dtype=float)
    T = np.asarray(T, dtype=float)
    intr = np.maximum(S - K, 0.0) if cp_ == "C" else np.maximum(K - S, 0.0)
    live = T > 1e-9
    if not np.any(live) or sig <= 0:
        return intr
    Tl = np.where(live, T, 1.0)
    sq = np.sqrt(Tl)
    d1 = (np.log(S / K) + (r + 0.5 * sig * sig) * Tl) / (sig * sq)
    d2 = d1 - sig * sq
    disc = np.exp(-r * Tl)
    if cp_ == "C":
        p = S * ncdf(d1) - K * disc * ncdf(d2)
    else:
        p = K * disc * ncdf(-d2) - S * ncdf(-d1)
    return np.where(live, p, intr)


def implied_vol(cp_, S, K, T, price, lo=0.005, hi=4.0):
    """IV that reproduces `price` at spot S (bisection). None when the price is
    outside what any vol can produce. The broker's IV field is NOT used for
    re-pricing: on the Dec 11 pull QQQ's 645C IV (28.9%) sat above the 635C
    (27.1%) and neither reproduced its own mid, which turned a 3.17 butterfly
    into a 0.64 one when re-priced. Solving from each leg's mid keeps every
    structure consistent with its quotes."""
    if T <= 0 or price <= 0:
        return None
    f = lambda v: float(bs_price(cp_, S, K, T, v)) - price
    if f(lo) > 0 or f(hi) < 0:
        return None
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if f(mid) > 0:
            hi = mid
        else:
            lo = mid
    return 0.5 * (lo + hi)


def payoff(legs, S):
    S = np.asarray(S, dtype=float)
    v = np.zeros_like(S)
    for g in legs:
        v = v + g["qty"] * (np.maximum(S - g["K"], 0.0) if g["cp"] == "C"
                            else np.maximum(g["K"] - S, 0.0))
    return v


def rsi(c, n=14):
    c = np.asarray(c, dtype=float)
    out = np.full(len(c), np.nan)
    if len(c) <= n:
        return out
    d = np.diff(c)
    up, dn = np.maximum(d, 0), np.maximum(-d, 0)
    au, ad = up[:n].mean(), dn[:n].mean()
    out[n] = 100 - 100 / (1 + au / ad) if ad > 0 else 100.0
    for i in range(n + 1, len(c)):
        au = (au * (n - 1) + up[i - 1]) / n
        ad = (ad * (n - 1) + dn[i - 1]) / n
        out[i] = 100 - 100 / (1 + au / ad) if ad > 0 else 100.0
    return out


def atr(h, l, c, n=14):
    h, l, c = (np.asarray(x, dtype=float) for x in (h, l, c))
    if len(c) < 2:
        return float("nan")
    tr = np.maximum(h[1:] - l[1:], np.maximum(abs(h[1:] - c[:-1]), abs(l[1:] - c[:-1])))
    return float(np.mean(tr[-n:]))


# ------------------------------------------------------------------- data ----
def read_bars_csv(path):
    """date,open,high,low,close[,volume] -> dict of numpy arrays, weekdays only."""
    rows = {}
    with open(path, newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            try:
                d = date.fromisoformat(r["date"][:10])
                if d.weekday() >= 5:
                    continue
                rows[d] = (float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]))
            except (KeyError, ValueError):
                continue
    ds = sorted(rows)
    a = np.array([rows[d] for d in ds]) if ds else np.zeros((0, 4))
    return {"date": ds, "o": a[:, 0], "h": a[:, 1], "l": a[:, 2], "c": a[:, 3]}


def daily_bars(sym, root):
    """Longest daily history on the PC for sym; None when nothing usable."""
    for p in (os.path.join(root, "history", "capdata", f"{sym}.csv"),
              os.path.join(os.path.dirname(root), "NMT GEX", "data", f"{sym}.csv")):
        if os.path.exists(p):
            b = read_bars_csv(p)
            if len(b["c"]) >= 60:
                return b
    p = os.path.join(root, "history", "daily_metrics.csv")   # closes only
    rows = {}
    try:
        with open(p, newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                if r.get("symbol") == sym:
                    try:
                        rows[date.fromisoformat(r["session_date"])] = float(r["spot"])
                    except (KeyError, ValueError):
                        pass
    except OSError:
        return None
    if len(rows) < 30:
        return None
    ds = sorted(rows)
    c = np.array([rows[d] for d in ds])
    return {"date": ds, "o": c, "h": c, "l": c, "c": c}


def hourly_bars(sym, root, sessions=30):
    """Hourly OHLC built from the 15-minute captures (regular hours)."""
    p = os.path.join(root, "history", "intraday_state.csv")
    buckets = {}
    try:
        with open(p, newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                if r.get("symbol") != sym:
                    continue
                try:
                    ts = datetime.fromisoformat(r["capture_ts"].replace("Z", "+00:00"))
                    s = float(r["spot"])
                except (KeyError, ValueError):
                    continue
                et = et_now(ts)
                if not (9 * 60 + 30 <= et.hour * 60 + et.minute <= 16 * 60):
                    continue
                key = (et.date(), min(et.hour, 15))
                buckets.setdefault(key, []).append((ts, s))
    except OSError:
        return None
    keys = sorted(buckets)
    days = sorted({k[0] for k in keys})[-sessions:]
    keys = [k for k in keys if k[0] in set(days)]
    if len(keys) < 30:
        return None
    o, h, l, c = [], [], [], []
    for k in keys:
        v = [s for _, s in sorted(buckets[k])]
        o.append(v[0]); h.append(max(v)); l.append(min(v)); c.append(v[-1])
    return {"date": keys, "o": np.array(o), "h": np.array(h), "l": np.array(l), "c": np.array(c)}


# ------------------------------------------------------- return scenarios ----
_SHOCK_CACHE = {}


def standardized_shocks(closes):
    """Daily log returns divided by an EWMA vol known the day before."""
    r = np.diff(np.log(np.asarray(closes, dtype=float)))
    r = r[np.isfinite(r)]
    if len(r) < 120:
        return None
    v = np.empty(len(r))
    v[0] = np.var(r[:20]) or 1e-4
    for i in range(1, len(r)):
        v[i] = 0.94 * v[i - 1] + 0.06 * r[i - 1] ** 2
    z = r / np.sqrt(np.maximum(v, 1e-10))
    return np.clip(z[60:], -8, 8)


def scenario_paths(sym, h, sig_d, root, n_max=4000, symmetric=None):
    """(n, h) cumulative log-return paths for h trading days, zero expected
    price drift, scaled so the h-day sd equals sig_d * sqrt(h)."""
    key = (sym, h, n_max)
    if key not in _SHOCK_CACHE:
        b = daily_bars(sym, root) if sym not in SYMMETRIC_SHAPE else None
        sym_shape = symmetric if symmetric is not None else (b is None or sym in SYMMETRIC_SHAPE)
        if b is None or len(b["c"]) < 500:
            b = daily_bars("SPX", root)
        z = standardized_shocks(b["c"]) if b else None
        if z is None:                                   # last resort: Student-t(4)
            rng = np.random.default_rng(7)
            z = rng.standard_t(4, size=5000) / math.sqrt(2.0)
        z = z - z.mean()
        n = len(z) - h + 1
        idx = np.arange(n)[:, None] + np.arange(h)[None, :]
        cum = np.cumsum(z[idx], axis=1)
        if sym_shape:
            cum = np.vstack([cum, -cum])
        if len(cum) > n_max:                            # even thinning keeps the shape
            cum = cum[np.linspace(0, len(cum) - 1, n_max).astype(int)]
        cum = cum * (math.sqrt(h) / max(cum[:, -1].std(), 1e-9))
        _SHOCK_CACHE[key] = cum
    cum = _SHOCK_CACHE[key] * sig_d
    # martingale: remove the convexity so E[S_d] = S_0 on every day
    adj = np.log(np.mean(np.exp(cum), axis=0))
    return cum - adj[None, :]


def path_drift(S0, path, h, today, exp_date):
    """Per-day log drift that reaches the path target by its date, then holds."""
    if not path or path.get("bias") not in ("up", "down") or not path.get("target"):
        return np.zeros(h)
    by = date.fromisoformat(path["by"]) if path.get("by") else exp_date
    bd_by = max(1, int(np.busday_count(today, by)))
    m = math.log(float(path["target"]) / S0)
    d = np.arange(1, h + 1)
    return m * np.minimum(1.0, d / bd_by)


# ------------------------------------------------------------- simulation ----
def simulate(legs, cost, S0, T0, paths, stop, side, tp_value, exit_slip, loss_stop=None):
    """P&L per share for each path following the ticket's exit plan.
    legs: [{K, cp, qty, iv}], cost: entry net debit (+) / credit (-) per share.
    stop: price level (None = no price stop); side +1 = exit when close < stop,
    -1 = close > stop, 0 = range (stop is (lo, hi)). tp_value: P&L that
    triggers take-profit. loss_stop: exit when P&L <= -loss_stop (credits:
    the 2x-credit rule)."""
    n, h = paths.shape
    S = S0 * np.exp(paths)
    Tg = T0 * (1.0 - np.arange(1, h + 1) / h)        # years left after each day
    V = np.zeros_like(S)
    for g in legs:
        V += g["qty"] * bs_price(g["cp"], S, g["K"], Tg[None, :], g["iv"])
    pnl = V - cost
    if stop is None:
        hit_stop = np.zeros_like(S, dtype=bool)
    elif side > 0:
        hit_stop = S < stop
    elif side < 0:
        hit_stop = S > stop
    else:
        hit_stop = (S < stop[0]) | (S > stop[1])
    if loss_stop:
        hit_stop = hit_stop | (pnl <= -loss_stop)
    hit_tp = pnl >= tp_value
    ev = hit_stop | hit_tp
    ev[:, -1] = True                                   # expiry closes everything
    first = ev.argmax(axis=1)
    out = pnl[np.arange(n), first]
    early = first < h - 1
    out = out - np.where(early, exit_slip, 0.0)
    return out


def structure_metrics(legs, S_entry, mid, natural, T0, scen_neutral, drift, conf, stop,
                      side, cfg):
    """Everything the gate needs for one candidate structure."""
    slip_amt = abs(natural - mid) * cfg["slip_frac"]
    cost = mid + slip_amt          # debit: pay more; credit (mid < 0): receive less
    ks = sorted({g["K"] for g in legs})
    grid = np.concatenate([np.linspace(S_entry * 0.5, S_entry * 1.5, 801), ks])
    pays = payoff(legs, grid) - cost
    max_gain, max_loss = float(pays.max()), float(-pays.min())
    if max_gain <= 0 or max_loss <= 0:
        return None
    kind = "debit" if mid > 0 else "credit"
    width = max_loss + (-cost if kind == "credit" else 0.0)
    if kind == "debit":           # debit: thesis stop on the level, take profit at tp_frac
        tp, pstop, lstop = cfg["tp_frac"] * max_gain, stop, None
    else:                         # credit: your rules -- 50% of credit, stop at 2x credit
        tp, pstop, lstop = cfg["credit_tp_frac"] * max_gain, None, cfg["credit_stop_mult"] * (-cost) - (-cost)
    # neutral = no view: price drifts at the same carry rate the option prices use,
    # so a fairly priced structure shows ~zero neutral EV (no built-in tilt)
    h = scen_neutral.shape[1]
    scen_neutral = scen_neutral + (RATE * T0 * np.arange(1, h + 1) / h)[None, :]
    pn = simulate(legs, cost, S_entry, T0, scen_neutral, pstop, side, tp, slip_amt, lstop)
    pp = simulate(legs, cost, S_entry, T0, scen_neutral + drift[None, :], pstop, side, tp,
                  slip_amt, lstop) if np.any(drift) else pn
    ev_n, ev_p = float(pn.mean()), float(pp.mean())
    ev_mix = conf * ev_p + (1 - conf) * ev_n
    pop_n, pop_p = float((pn > 0).mean()), float((pp > 0).mean())
    pop_mix = conf * pop_p + (1 - conf) * pop_n
    # confidence-weighted average win and loss
    wsum = lambda x, m: float(x[m].sum()) / len(x)
    pw = conf * pop_p + (1 - conf) * pop_n
    avg_win = (conf * wsum(pp, pp > 0) + (1 - conf) * wsum(pn, pn > 0)) / pw if pw > 0 else 0.0
    avg_loss = (conf * wsum(pp, pp <= 0) + (1 - conf) * wsum(pn, pn <= 0)) / (1 - pw) if pw < 1 else 0.0
    return {
        "kind": kind, "cost": round(cost, 2), "mid": round(mid, 2), "natural": round(natural, 2),
        "slip": round(abs(natural - mid) / abs(mid), 3) if abs(mid) > 1e-9 else 1.0,
        "max_gain": round(max_gain, 2), "max_loss": round(max_loss, 2),
        "rr": round(max_gain / max_loss, 2),
        "credit_width": round(-cost / width, 3) if kind == "credit" and width > 0 else None,
        "ev_path": round(ev_mix / max_loss, 3), "ev_neutral": round(ev_n / max_loss, 3),
        "ev_if_right": round(ev_p / max_loss, 3),
        "pop": round(pop_mix, 3), "pop_neutral": round(pop_n, 3), "pop_if_right": round(pop_p, 3),
        "avg_win": round(avg_win, 2), "avg_loss": round(avg_loss, 2),
        "tp_value": round(tp, 2),
    }


# ------------------------------------------------------------- divergence ----
def pivots(x, k, kind):
    """Confirmed swing highs (kind='h') or lows ('l'): extreme of k bars each side."""
    out = []
    for i in range(k, len(x) - k):
        w = x[i - k:i + k + 1]
        if (kind == "h" and x[i] == w.max() and x[i] > x[i - 1]) or \
           (kind == "l" and x[i] == w.min() and x[i] < x[i - 1]):
            out.append(i)
    return out


def find_divergence(b, side, k=3, gap=(4, 16), recent=10, tol=0.001, min_rsi=2.0):
    """Most recent live divergence. side 'bear': price higher/equal high, RSI
    lower high. 'bull': price lower/equal low, RSI higher low. A divergence whose
    second pivot has since been exceeded (bear) / undercut (bull) is broken."""
    if b is None or len(b["c"]) < 40:
        return None
    r = rsi(b["c"])
    x = b["h"] if side == "bear" else b["l"]
    piv = pivots(x, k, "h" if side == "bear" else "l")
    last = len(x) - 1
    for j in range(len(piv) - 1, 0, -1):
        i2 = piv[j]
        if last - i2 > recent:
            break
        for i in range(j - 1, -1, -1):
            i1 = piv[i]
            g = i2 - i1
            if g < gap[0]:
                continue
            if g > gap[1]:
                break
            if np.isnan(r[i1]) or np.isnan(r[i2]):
                continue
            if side == "bear":
                ok = x[i2] >= x[i1] * (1 - tol) and r[i2] <= r[i1] - min_rsi
                broken = i2 < last and b["h"][i2 + 1:].max() > x[i2]
            else:
                ok = x[i2] <= x[i1] * (1 + tol) and r[i2] >= r[i1] + min_rsi
                broken = i2 < last and b["l"][i2 + 1:].min() < x[i2]
            if ok and not broken:
                return {"from": str(b["date"][i1]), "to": str(b["date"][i2]),
                        "p1": round(float(x[i1]), 2), "p2": round(float(x[i2]), 2),
                        "rsi1": round(float(r[i1]), 1), "rsi2": round(float(r[i2]), 1)}
    return None


def in_context(b, side, level, lookback=20, fresh=10, atr_mult=2.5):
    """TOPPING (bear) / BOTTOMING (bull): the 20-bar high (low) was made in the
    last 10 bars and the close is still within 2.5 ATR of it; when a level is
    given, that extreme must sit at the level (within 1 ATR or 0.4%)."""
    if b is None or len(b["c"]) < lookback + 2:
        return False
    a = atr(b["h"], b["l"], b["c"])
    if not np.isfinite(a) or a <= 0:
        return False
    if side == "bear":
        w = b["h"][-lookback:]
        ext, at = w.max(), lookback - 1 - int(w.argmax())
        near = at < fresh and b["c"][-1] >= ext - atr_mult * a
    else:
        w = b["l"][-lookback:]
        ext, at = w.min(), lookback - 1 - int(w.argmin())
        near = at < fresh and b["c"][-1] <= ext + atr_mult * a
    if level is not None:
        near = near and abs(ext - level) <= max(a, 0.004 * level)
    return bool(near)


def divergence_read(daily, hourly, trade_side, level):
    """trade_side 'short' wants bear divergence while topping; 'long' wants bull
    divergence while bottoming. Returns status confirmed / none / opposed."""
    want = "bear" if trade_side == "short" else "bull"
    other = "bull" if want == "bear" else "bear"
    frames = {"1D": (daily, 2, 10), "1H": (hourly, 1, 14)}
    aligned, opposed, detail = 0, 0, {}
    for tf, (b, w, rec) in frames.items():
        d_w = find_divergence(b, want, recent=rec)
        d_o = find_divergence(b, other, recent=rec)
        a_ok = bool(d_w) and in_context(b, want, level if tf == "1H" else None)
        o_ok = bool(d_o) and in_context(b, other, None)
        aligned += w if a_ok else 0
        opposed += w if o_ok else 0
        detail[tf] = {"with": d_w if a_ok else None, "against": d_o if o_ok else None,
                      "bars": 0 if b is None else len(b["c"])}
    status = "opposed" if opposed and opposed >= aligned else ("confirmed" if aligned else "none")
    return {"status": status, "aligned": aligned, "opposed": opposed, "detail": detail}


def rsi_extreme(daily):
    """('oversold'|'overbought'|None, rsi, lo, hi) from the symbol's own RSI history."""
    if daily is None or len(daily["c"]) < 60:
        return None, None, 30.0, 70.0
    r = rsi(daily["c"])
    rr = r[~np.isnan(r)]
    lo, hi = (np.percentile(rr, 10), np.percentile(rr, 90)) if len(rr) >= 500 else (30.0, 70.0)
    now = float(rr[-1])
    state = "oversold" if now <= lo else ("overbought" if now >= hi else None)
    return state, round(now, 1), round(float(lo), 1), round(float(hi), 1)


# ----------------------------------------------------------------- setups ----
def load_paths(path_file):
    doc = {}
    try:
        with open(path_file, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        pass
    cfg = dict(DEFAULTS)
    cfg.update({k: v for k, v in (doc.get("settings") or {}).items() if not k.startswith("_")})
    return cfg, {k: v for k, v in (doc.get("paths") or {}).items() if not k.startswith("_")}


def path_status(path, spot, today):
    """(active, reason) for one symbol's path."""
    if not path or path.get("bias") in (None, "none"):
        return False, "no path for this symbol"
    if path.get("by") and today > date.fromisoformat(path["by"]):
        return False, f"path date {path['by']} has passed -- update mi6_paths.json"
    inv_a, inv_b = path.get("invalidate_above"), path.get("invalidate_below")
    if inv_a and spot > float(inv_a):
        return False, f"path invalidated: spot {spot:g} above {inv_a}"
    if inv_b and spot < float(inv_b):
        return False, f"path invalidated: spot {spot:g} below {inv_b}"
    if path["bias"] == "down" and path.get("target") and spot <= float(path["target"]):
        return False, f"target {path['target']} already reached"
    if path["bias"] == "up" and path.get("target") and spot >= float(path["target"]):
        return False, f"target {path['target']} already reached"
    return True, "active"


def make_setups(sym, ctx, sup, res, path, sig_d, cfg, today=None):
    """Setups allowed by the path and the gamma regime. Targets are graded levels
    between 0.4 and 1.5 two-week expected moves away (reachable inside 7-35 DTE);
    where your path says price only gets part of the way in two weeks, the path's
    two-week point is used instead, so a long-dated view never puts a short
    strike where the trade cannot reach it."""
    spot, reg = ctx["spot"], ctx.get("regime")
    today = today or date.today()
    em = lambda lvl: lvl * sig_d * math.sqrt(10)            # ~2-week expected move
    ok_dist = lambda a, b: cfg["room_em"] * em(a) <= abs(a - b) <= cfg["reach_em"] * em(a)
    bias = path.get("bias")
    out = []
    path_pt = None
    if bias in ("up", "down") and path.get("target"):
        bd = max(1, int(np.busday_count(today, date.fromisoformat(path["by"])))) if path.get("by") else 10
        path_pt = spot * math.exp(math.log(float(path["target"]) / spot) * min(1.0, 10 / bd))

    def tgt_from(levels, start, direction):
        t = next((x for x in levels if (x["strike"] - start) * direction > 0
                  and ok_dist(start, x["strike"])), None)
        if path_pt and (path_pt - start) * direction > 0 and ok_dist(start, path_pt) and (
                t is None or (path_pt - t["strike"]) * direction < 0):
            return {"strike": round(path_pt, 2), "grade": "path", "tag": "your path, 2 weeks"}
        return t

    if bias == "down":
        if res:                                            # FADE: rejection at resistance
            r0 = res[0]
            t = tgt_from(sup, r0["strike"], -1)
            if t:
                out.append({"type": "FADE", "side": "short", "level": r0["strike"],
                            "grade": r0["grade"], "tag": r0["tag"], "target": t["strike"],
                            "target_tag": t["tag"]})
        if sup and reg == "negative":                      # BREAK: through support
            s0 = sup[0]
            t = tgt_from(sup[1:], s0["strike"], -1)
            if t:
                out.append({"type": "BREAK", "side": "short", "level": s0["strike"],
                            "grade": s0["grade"], "tag": s0["tag"], "target": t["strike"],
                            "target_tag": t["tag"]})
    elif bias == "up":
        if sup:
            s0 = sup[0]
            t = tgt_from(res, s0["strike"], +1)
            if t:
                out.append({"type": "FADE", "side": "long", "level": s0["strike"],
                            "grade": s0["grade"], "tag": s0["tag"], "target": t["strike"],
                            "target_tag": t["tag"]})
        if res and reg == "negative":
            r0 = res[0]
            t = tgt_from(res[1:], r0["strike"], +1)
            if t:
                out.append({"type": "BREAK", "side": "long", "level": r0["strike"],
                            "grade": r0["grade"], "tag": r0["tag"], "target": t["strike"],
                            "target_tag": t["tag"]})
    elif bias == "range":
        pw, cw = ctx.get("put_wall"), ctx.get("call_wall")
        if reg == "positive" and pw and cw and pw < spot < cw:
            out.append({"type": "RANGE", "side": "range", "level": None, "put_wall": pw,
                        "call_wall": cw, "grade": "B", "tag": "walls"})
    for st in out:
        lvl = st.get("level")
        st["id"] = (f"{sym}-{st['type'][0]}{'S' if st['side'] == 'short' else 'L'}-{lvl:g}"
                    if lvl else f"{sym}-R-{st['put_wall']:g}-{st['call_wall']:g}")
        st["stop"] = stop_level(st, sig_d, cfg)
    return out


def stop_level(st, sig_d, cfg):
    buf = max(cfg["band"], cfg["stop_sigma"] * sig_d)
    if st["type"] == "RANGE":
        return [round(st["put_wall"] * (1 - cfg["band"]), 2), round(st["call_wall"] * (1 + cfg["band"]), 2)]
    L = st["level"]
    # FADE long / BREAK short fail when price closes back ABOVE/BELOW the level
    if (st["type"] == "FADE" and st["side"] == "long") or (st["type"] == "BREAK" and st["side"] == "long"):
        return round(L * (1 - buf), 2)
    return round(L * (1 + buf), 2)


def gate_setup(st, ctx, div, ext, cfg):
    """Reasons the SETUP (not the structure) cannot be traded."""
    why = []
    if div["status"] == "opposed":
        why.append("opposing divergence in context (momentum against the trade)")
    if st["type"] == "FADE" and ctx.get("regime") == "negative" and \
            cfg["divergence_required_negative_gamma_fade"] and div["status"] != "confirmed":
        why.append("negative gamma: a fade needs a divergence in context (walls do not hold)")
    state = ext[0]
    if st["side"] == "short" and state == "oversold":
        why.append(f"daily RSI {ext[1]} oversold (<= {ext[2]}): no short")
    if st["side"] == "long" and state == "overbought":
        why.append(f"daily RSI {ext[1]} overbought (>= {ext[3]}): no long")
    return why


# -------------------------------------------------------------- structures ----
def _near(side, target, mode="near", lo=None, hi=None):
    ks = sorted(k for k in side if (lo is None or k > lo) and (hi is None or k < hi))
    if not ks:
        return None
    if mode == "le":
        c = [k for k in ks if k <= target]
        return c[-1] if c else None
    if mode == "ge":
        c = [k for k in ks if k >= target]
        return c[0] if c else None
    return min(ks, key=lambda k: abs(k - target))


def build_structures(st, e, S, wing):
    """Candidate leg sets (each leg dict from chain_for + qty)."""
    C, P = e["C"], e["P"]
    L = lambda d, k, q: dict(d[k], qty=q)
    out = []
    if st["type"] == "RANGE":
        kp = _near(P, st["put_wall"], "le")
        kc = _near(C, st["call_wall"], "ge")
        if kp and kc:
            kpw, kcw = _near(P, kp - wing, "near", hi=kp), _near(C, kc + wing, "near", lo=kc)
            if kpw and kcw:
                out.append(("iron condor", [L(P, kpw, 1), L(P, kp, -1), L(C, kc, -1), L(C, kcw, 1)]))
        return out
    lvl, tgt = st["level"], st["target"]
    if st["side"] == "long":
        k1 = _near(C, S)
        k2 = _near(C, tgt, "le", lo=k1) if k1 else None
        if k1 and k2:
            out.append(("call vertical", [L(C, k1, 1), L(C, k2, -1)]))
            k3 = _near(C, 2 * k2 - k1)
            if k3 and k3 > k2 and abs((k3 - k2) - (k2 - k1)) <= 0.01 * k2:
                out.append(("call butterfly", [L(C, k1, 1), L(C, k2, -2), L(C, k3, 1)]))
        # credit spread with the short strike at/beyond the stop: it loses only
        # if the level the trade depends on actually fails
        ks = _near(P, st["stop"], "le")
        kw = _near(P, (ks or 0) - wing, "near", hi=ks) if ks else None
        if ks and kw:
            out.append(("put credit spread", [L(P, ks, -1), L(P, kw, 1)]))
    else:
        k1 = _near(P, S)
        k2 = _near(P, tgt, "ge", hi=k1) if k1 else None
        if k1 and k2:
            out.append(("put vertical", [L(P, k1, 1), L(P, k2, -1)]))
            k3 = _near(P, 2 * k2 - k1)
            if k3 and k3 < k2 and abs((k2 - k3) - (k1 - k2)) <= 0.01 * k2:
                out.append(("put butterfly", [L(P, k1, 1), L(P, k2, -2), L(P, k3, 1)]))
        ks = _near(C, st["stop"], "ge")
        kw = _near(C, (ks or 0) + wing, "near", lo=ks) if ks else None
        if ks and kw:
            out.append(("call credit spread", [L(C, ks, -1), L(C, kw, 1)]))
    return out


def leg_prices(legs, S, live):
    """(mid, natural, theoretical?) for the legs; off-trigger repricing keeps the
    live dollar half-spread and moves the mid with Black-Scholes at S."""
    mid = nat = 0.0
    theo = False
    for g in legs:
        if live:
            m = g["mid"]
        else:
            m = float(bs_price(g["cp"], S, g["K"], g["T"], g["iv"]))
        half = max((g["ask"] - g["bid"]) / 2, 0.0)
        mid += g["qty"] * m
        nat += g["qty"] * ((m + half) if g["qty"] > 0 else (m - half))
        theo = theo or bool(g.get("theo"))
    return mid, nat, theo


def legs_text(legs):
    return " ".join(f"{'+' if g['qty'] > 0 else '-'}{str(abs(g['qty'])) + 'x' if abs(g['qty']) > 1 else ''}"
                    f"{g['K']:g}{g['cp']}" for g in legs)


def evaluate_setup(st, ctx, chains, exps, path, sig_d, cfg, events, now_utc, today, root,
                   live=False):
    """Best structure across the allowed expiries, plus all candidates."""
    S = ctx["spot"] if (live or st["type"] == "RANGE") else st["level"]
    side = {"long": +1, "short": -1, "range": 0}[st["side"]]
    if st["type"] == "BREAK":
        side = +1 if st["side"] == "long" else -1
    conf = float(path.get("confidence", cfg["default_confidence"])) if path.get("bias") in ("up", "down") else 0.0
    cands = []
    for exp in exps:
        e = chains[exp]
        exp_d = date.fromisoformat(exp)
        h = max(1, int(np.busday_count(today, exp_d)))
        scen = scenario_paths(ctx["symbol"], h, sig_d, root, cfg["n_paths"])
        drift = path_drift(S, path, h, today, exp_d)
        for name, legs in build_structures(st, e, S, WING.get(ctx["symbol"], 5)):
            for g in legs:                       # IV solved from the leg's own mid at the pull spot
                iv = None if g.get("theo") else implied_vol(g["cp"], ctx["spot"], g["K"], g["T"], g["mid"])
                if iv is None:
                    iv = g["iv"] if 0.01 < g["iv"] < 3 else sig_d * math.sqrt(252)
                g["iv"] = iv
            mid, nat, theo = leg_prices(legs, S, live)
            m = structure_metrics(legs, S, mid, nat, legs[0]["T"], scen, drift, conf,
                                  st["stop"], side, cfg)
            if not m:
                continue
            m.update({"name": name, "expiry": exp, "dte": e["days"], "theoretical": theo,
                      "legs": [{"K": g["K"], "cp": g["cp"], "qty": g["qty"], "iv": round(g["iv"], 4)}
                               for g in legs],
                      "legs_text": legs_text(legs)})
            m["events"] = [ev["name"] for ev in events_between(events, now_utc, expiry_close_utc(exp))]
            m["fails"] = gate_structure(m, cfg, events, now_utc)
            m["rank"] = m["ev_path"] + (0.02 if st.get("div_status") == "confirmed" else 0.0)
            cands.append(m)
    if not cands:
        return None, []
    cands.sort(key=lambda m: (len(m["fails"]) == 0, m["rank"]), reverse=True)
    return cands[0], cands


def gate_structure(m, cfg, events, now_utc):
    why = []
    if m["theoretical"]:
        why.append("no live quote on a leg -- verify before trading")
    elif m["slip"] > cfg["max_slip"]:
        why.append(f"slippage {m['slip']:.0%} of mid > {cfg['max_slip']:.0%}")
    if m["kind"] == "debit":
        if m["rr"] < cfg["min_rr_debit"]:
            why.append(f"R:R {m['rr']:.2f} < {cfg['min_rr_debit']}")
        if m["pop"] < cfg["min_pop_debit"]:
            why.append(f"chance of profit {m['pop']:.0%} < {cfg['min_pop_debit']:.0%}")
    else:
        if (m["credit_width"] or 0) < cfg["min_credit_width"]:
            why.append(f"credit {m['credit_width']:.0%} of width < {cfg['min_credit_width']:.0%}")
        if m["pop"] < cfg["min_pop_credit"]:
            why.append(f"chance of profit {m['pop']:.0%} < {cfg['min_pop_credit']:.0%}")
        soon = [e for e in events_between(events, now_utc, now_utc + timedelta(hours=cfg["block_credit_hours"]))
                if any(h in e["name"] for h in cfg["credit_block_events"])]
        if soon:
            why.append(f"credit within {cfg['block_credit_hours']} h of {soon[0]['name']}")
    if m["ev_path"] < cfg["min_ev_path"]:
        why.append(f"EV on your path {m['ev_path']:+.0%} of risk < {cfg['min_ev_path']:+.0%}")
    if m["ev_neutral"] < cfg["min_ev_neutral"]:
        why.append(f"EV if the path is wrong {m['ev_neutral']:+.0%} of risk < {cfg['min_ev_neutral']:+.0%}")
    return why


def usable_expiries(chains, spot, events, cfg):
    """Liquid expiries in the DTE window, never on an OPEX/event day."""
    bad = {e["date"] for e in events if any(t in e["name"] for t in cfg["avoid_expiry_events"])}
    exps = [x for x in chains if x not in bad]
    oi = {x: sum(l["oi"] for c in "CP" for K, l in chains[x][c].items() if abs(K / spot - 1) <= 0.03)
          for x in exps}
    exps.sort(key=lambda x: -oi[x])
    return sorted(exps[:cfg["max_expiries"]])


# ------------------------------------------------------------------ sizing ----
def size_ticket(m, sym, cfg, used_bucket):
    """(contracts, note). None contracts when NAV is not set."""
    nav = cfg.get("nav")
    risk1 = m["max_loss"] * 100
    if not nav:
        return None, f"risk ${risk1:,.0f} per contract (set nav in mi6_paths.json to size)"
    n = int((nav * cfg["risk_per_trade_pct"]) // risk1)
    if sym in EQUITY_BUCKET:
        room = nav * cfg["bucket_risk_pct"] - used_bucket
        n = min(n, int(max(room, 0) // risk1))
    if n < 1:
        return 0, "does not fit the per-trade or bucket risk budget"
    return n, f"{n} x ${risk1:,.0f} = ${n * risk1:,.0f} at risk"


# -------------------------------------------------------------------- plan ----
def context_for(sym, feed, pull, now_utc, root):
    ctx = live_context(sym, feed, pull, now_utc, root)
    iv, rv = ctx.get("iv30") or 0.2, ctx.get("rv") or ctx.get("iv30") or 0.2
    return ctx, iv, rv


def build_plan(root, out_dir, paths_file, now_utc=None, feed=None, pull=None, events=None):
    now_utc = now_utc or datetime.now(timezone.utc)
    today = et_now(now_utc).date()
    cfg, paths = load_paths(paths_file)
    feed = feed if feed is not None else load_json(feed_path(root), {})
    pull = pull if pull is not None else load_json(pull_path(root), {})
    events = events if events is not None else load_events(root)
    mk = feed.get("market") or {}
    plan = {"date": today.isoformat(), "built_utc": now_utc.isoformat(), "engine": ENGINE,
            "pull_utc": (pull or {}).get("fetched_utc"), "paths_file": os.path.basename(paths_file),
            "settings": {k: cfg[k] for k in ("min_ev_path", "min_ev_neutral", "min_rr_debit",
                                             "min_credit_width", "min_pop_debit", "min_pop_credit",
                                             "max_slip", "tp_frac", "nav", "risk_per_trade_pct",
                                             "bucket_risk_pct")},
            "market": {"vix": (mk.get("vix") or {}).get("vix"),
                       "credit_z": (mk.get("credit_stress") or {}).get("z"),
                       "credit_state": (mk.get("credit_stress") or {}).get("state")},
            "events": [e for e in events if today.isoformat() <= e["date"]
                       <= (today + timedelta(days=cfg["dte_max"] + 1)).isoformat()],
            "symbols": {}}
    for sym in cfg["symbols"]:
        ctx, iv, rv = context_for(sym, feed, pull, now_utc, root)
        entry = {k: ctx.get(k) for k in ("spot", "flip", "call_wall", "put_wall", "regime")}
        entry.update({"iv30": iv, "rv20": rv})
        path = paths.get(sym) or {}
        entry["path"] = path
        if not ctx.get("spot"):
            entry["note"] = "no spot"
            plan["symbols"][sym] = entry
            continue
        active, why = path_status(path, ctx["spot"], today)
        entry["path_status"] = why
        sig_d = (cfg["vol_blend_iv"] * iv + (1 - cfg["vol_blend_iv"]) * rv) / math.sqrt(252)
        entry["sigma_daily"] = round(sig_d, 4)
        daily, hourly = daily_bars(sym, root), hourly_bars(sym, root)
        ext = rsi_extreme(daily)
        entry["rsi_daily"] = {"state": ext[0], "rsi": ext[1], "oversold": ext[2], "overbought": ext[3]}
        if not active:
            entry["setups"] = []
            plan["symbols"][sym] = entry
            continue
        chains = chain_for(pull, sym, now_utc, cfg["dte_min"], cfg["dte_max"])
        exps = usable_expiries(chains, ctx["spot"], events, cfg) if chains else []
        entry["expiries"] = exps
        sup, res = levels_for(sym, feed.get(sym) or {}, ctx, cfg["band"])
        entry["supports"], entry["resistances"] = sup[:3], res[:3]
        setups = []
        for st in make_setups(sym, ctx, sup, res, path, sig_d, cfg, today):
            div = divergence_read(daily, hourly, "short" if st["side"] == "short" else "long",
                                  st.get("level")) if st["side"] != "range" else \
                {"status": "n/a", "aligned": 0, "opposed": 0, "detail": {}}
            st["divergence"], st["div_status"] = div, div["status"]
            st["setup_fails"] = gate_setup(st, ctx, div, ext, cfg) if st["side"] != "range" else []
            if not exps:
                st["status"], st["why"] = "no chain", [f"no {cfg['dte_min']}-{cfg['dte_max']} DTE expiry"]
            else:
                best, cands = evaluate_setup(st, ctx, chains, exps, path, sig_d, cfg, events,
                                             now_utc, today, root)
                if not best:
                    st["status"], st["why"] = "no structure", ["strikes not available"]
                else:
                    st["best"] = best
                    st["alternatives"] = [{k: c[k] for k in ("name", "expiry", "legs_text", "cost", "rr",
                                                             "ev_path", "ev_neutral", "pop", "fails")}
                                          for c in cands[1:6]]
                    fails = st["setup_fails"] + best["fails"]
                    st["status"] = "armed" if not fails else ("blocked" if st["setup_fails"] else "no edge")
                    st["why"] = fails
            st["trigger"] = trigger_text(st)
            setups.append(st)
        entry["setups"] = setups
        if not setups:
            entry["note"] = ("range path: needs positive gamma with spot inside the walls"
                             if path.get("bias") == "range" else
                             "no level with a target 0.4-1.5 expected moves away in the path's direction")
        plan["symbols"][sym] = entry
    return plan


def trigger_text(st):
    if st["type"] == "RANGE":
        return f"positive gamma holds with spot inside {st['put_wall']:g}-{st['call_wall']:g} on two captures"
    L, T = st["level"], st["target"]
    if st["type"] == "FADE":
        verb = "hold above" if st["side"] == "long" else "reject below"
        return (f"test {L:g} ({st['grade']} {st['tag']}), then {verb} it on two 15-min captures "
                f"by a margin -> target {T:g} ({st['target_tag']}); stop on a close beyond {st['stop']:g}")
    verb = "close above" if st["side"] == "long" else "close below"
    return (f"{verb} {L:g} ({st['grade']} {st['tag']}) on two 15-min captures -> target {T:g} "
            f"({st['target_tag']}); stop on a close back through {st['stop']:g}")


# ----------------------------------------------------------------- monitor ----
def trigger_state(st, obs, prev_close, cfg, sig_d):
    """waiting / touched / triggered / chased / broken / done."""
    if not obs:
        return "waiting"
    band = cfg["band"]
    if st["type"] == "RANGE":
        ok = [o for o in obs[-2:] if o.get("regime") == "positive"
              and st["put_wall"] * (1 + band) < o["spot"] < st["call_wall"] * (1 - band)]
        return "triggered" if len(obs) >= 2 and len(ok) == 2 else "waiting"
    L, T = st["level"], st["target"]
    b, conf = L * band, L * band * cfg["confirm_frac"]
    chase = L * max(band, cfg["max_chase_sigma"] * sig_d)
    s = [o["spot"] for o in obs]
    up = st["side"] == "long"
    if (up and s[-1] >= T) or (not up and s[-1] <= T):
        return "done"
    if st["type"] == "FADE":
        touched = [i for i, x in enumerate(s) if (x <= L + b if up else x >= L - b)]
        if not touched:
            return "waiting"
        after = s[touched[0]:]
        if (up and min(after) < st["stop"]) or (not up and max(after) > st["stop"]):
            return "broken"
        if len(after) >= 2 and (
                (up and after[-2] >= L and after[-1] >= L + conf) or
                (not up and after[-2] <= L and after[-1] <= L - conf)):
            return "chased" if abs(s[-1] - L) > chase else "triggered"
        return "touched"
    # BREAK: must start on the other side of the level
    start = prev_close if prev_close is not None else s[0]
    if (up and start > L) or (not up and start < L):
        return "waiting"   # already through before today: no fresh break
    if len(s) >= 2 and ((up and s[-2] > L + conf and s[-1] > L + conf) or
                        (not up and s[-2] < L - conf and s[-1] < L - conf)):
        if (up and min(s[-2:]) < st["stop"]) or (not up and max(s[-2:]) > st["stop"]):
            return "broken"
        return "chased" if abs(s[-1] - L) > chase else "triggered"
    return "waiting"


def with_live_bar(b, today, spots):
    """Daily bars plus today's provisional bar from the captures, so RSI and the
    topping/bottoming read see the move that just brought price to the level."""
    if b is None or not spots or (b["date"] and b["date"][-1] >= today):
        return b
    return {"date": list(b["date"]) + [today], "o": np.append(b["o"], spots[0]),
            "h": np.append(b["h"], max(spots)), "l": np.append(b["l"], min(spots)),
            "c": np.append(b["c"], spots[-1])}


def _prev_close(sym, root, today):
    b = daily_bars(sym, root)
    if not b:
        return None
    c = [x for d, x in zip(b["date"], b["c"]) if d < today]
    return c[-1] if c else None


def monitor(root, out_dir, paths_file, now_utc=None, feed=None, pull=None, plan=None,
            events=None, state=None, write=True):
    now_utc = now_utc or datetime.now(timezone.utc)
    cal = _cal(root)
    if not cal.is_market_open(now_utc):
        return {"status": "closed", "alerts": [], "checked": []}
    today = et_now(now_utc).date()
    cfg, paths = load_paths(paths_file)
    plan = plan if plan is not None else load_json(os.path.join(out_dir, "mi6_plan_today.json"), {})
    if plan.get("date") != today.isoformat():
        return {"status": "no plan for today", "alerts": [], "checked": []}
    pull = pull if pull is not None else load_json(pull_path(root), {})
    feed = feed if feed is not None else load_json(feed_path(root), {})
    events = events if events is not None else load_events(root)
    try:
        age = (now_utc - datetime.fromisoformat(pull["fetched_utc"])).total_seconds() / 60
    except (KeyError, TypeError, ValueError):
        age = 1e9
    if age > 30:
        return {"status": f"chain pull is {age:.0f} min old -- no live pricing", "alerts": [], "checked": []}
    spath = os.path.join(out_dir, "mi6_alert_state.json")
    state = state if state is not None else load_json(spath, {})
    if state.get("date") != today.isoformat():
        state.clear()
        state.update({"date": today.isoformat(), "sent": {}, "seen": {}, "alerts": [], "bucket_risk": 0.0})
    alerts, checked = [], []
    for sym, entry in plan.get("symbols", {}).items():
        if not entry.get("setups"):
            continue
        ctx, iv, rv = context_for(sym, feed, pull, now_utc, root)
        path = paths.get(sym) or {}
        active, why = path_status(path, ctx["spot"] or 0, today) if ctx.get("spot") else (False, "no spot")
        if not active:
            checked.append(f"{sym}: {why}")
            continue
        sig_d = (cfg["vol_blend_iv"] * iv + (1 - cfg["vol_blend_iv"]) * rv) / math.sqrt(252)
        obs = list(ctx["rows"])
        if ctx["spot"] and (not obs or obs[-1]["spot"] != ctx["spot"]):
            obs.append({"spot": ctx["spot"], "regime": ctx["regime"]})
        chains = chain_for(pull, sym, now_utc, cfg["dte_min"], cfg["dte_max"])
        pc = _prev_close(sym, root, today)
        daily = hourly = ext = None
        for st in entry["setups"]:
            if st["id"] in state["sent"]:
                continue
            ts = trigger_state(st, obs, pc, cfg, sig_d)
            state["seen"][st["id"]] = ts
            line = f"{st['id']} {ts}"
            if ts != "triggered":
                checked.append(line)
                continue
            if st["side"] != "range":           # momentum can change intraday: re-read it now
                if daily is None:
                    daily = with_live_bar(daily_bars(sym, root), today, [o["spot"] for o in obs])
                    hourly = hourly_bars(sym, root)
                    ext = rsi_extreme(daily)
                div = divergence_read(daily, hourly, st["side"], st.get("level"))
                st["divergence"], st["div_status"] = div, div["status"]
                st["setup_fails"] = gate_setup(st, ctx, div, ext, cfg)
                if st["setup_fails"]:
                    checked.append(line + " -> blocked: " + "; ".join(st["setup_fails"]))
                    continue
            exps = [x for x in usable_expiries(chains, ctx["spot"], events, cfg)] if chains else []
            if not exps:
                checked.append(line + " -> no expiry")
                continue
            best, _ = evaluate_setup(st, ctx, chains, exps, path, sig_d, cfg, events, now_utc,
                                     today, root, live=True)
            if not best:
                checked.append(line + " -> no structure")
                continue
            n, size_note = size_ticket(best, sym, cfg, state.get("bucket_risk", 0.0))
            fails = list(best["fails"]) + (["size: " + size_note] if n == 0 else [])
            rec = {"id": st["id"], "symbol": sym, "setup": st, "ticket": best, "spot": ctx["spot"],
                   "regime": ctx["regime"], "contracts": n, "size_note": size_note,
                   "confidence": path.get("confidence", cfg["default_confidence"]),
                   "actionable": not fails, "fails": fails}
            if write:
                log_row(out_dir, now_utc, rec)
            if rec["actionable"]:
                rec["push"], rec["email"] = push_text(rec), email_text(rec)
                alerts.append(rec)
                state["sent"][st["id"]] = now_utc.isoformat()
                state["alerts"].append({"id": st["id"], "at": et_now(now_utc).strftime("%H:%M ET"),
                                        "push": rec["push"]})
                if sym in EQUITY_BUCKET and n:
                    state["bucket_risk"] = state.get("bucket_risk", 0.0) + n * best["max_loss"] * 100
            else:
                line += " -> not actionable: " + "; ".join(fails)   # re-checked next run
            checked.append(line)
    if write:
        with open(spath, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=1)
    return {"status": "ok", "alerts": alerts, "checked": checked,
            "doc": {"engine": ENGINE, "date": today.isoformat(),
                    "last_check": et_now(now_utc).strftime("%H:%M ET"), "status": "ok",
                    "alerts": state["alerts"], "checked": checked}}


def log_row(out_dir, now_utc, rec):
    p = os.path.join(out_dir, "mi6_ledger.csv")
    new = not os.path.exists(p)
    t, st = rec["ticket"], rec["setup"]
    with open(p, "a", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(LOG_COLS)
        w.writerow([now_utc.isoformat(), rec["id"], rec["symbol"], st["type"], st["side"],
                    rec["actionable"], rec["spot"], st.get("level"), st.get("target"),
                    json.dumps(st["stop"]), t["name"], t["expiry"], t["legs_text"], t["cost"],
                    t["max_gain"], t["max_loss"], t["rr"], t["ev_path"], t["ev_neutral"],
                    t["pop"], t["pop_neutral"], t["avg_win"], t["avg_loss"], rec["confidence"],
                    st.get("div_status"), rec["regime"], rec["contracts"], "; ".join(rec["fails"]),
                    json.dumps([g["iv"] for g in t["legs"]])])


# -------------------------------------------------------------------- text ----
def money(x):
    return f"${x * 100:,.0f}"


def exit_plan(t, st):
    if t["kind"] == "credit":
        return (f"take profit when it costs {abs(t['cost']) - t['tp_value']:.2f} to close (50% of the credit); "
                f"stop when it costs {2 * abs(t['cost']):.2f} to close (2x the credit); otherwise hold "
                f"to expiry (the EV above assumes exactly this plan)")
    stop = st["stop"]
    stop_txt = (f"{stop[0]:g}/{stop[1]:g}" if isinstance(stop, list) else f"{stop:g}")
    return (f"take profit at {money(t['tp_value'])} per spread ({t['tp_value'] / t['max_gain']:.0%} of max) "
            f"or at the target; stop on a 30-min close beyond {stop_txt}; otherwise hold to expiry "
            f"(the EV above assumes exactly this plan)")


def push_text(rec):
    t, st = rec["ticket"], rec["setup"]
    verb = "Buy" if t["kind"] == "debit" else "Sell"
    lvl = (f"{st['level']:g} -> {st['target']:g}" if st["type"] != "RANGE"
           else f"{st['put_wall']:g}-{st['call_wall']:g}")
    size = f" | {rec['contracts']} lots" if rec.get("contracts") else ""
    return (f"{TAG} {st['type']} {st['side'].upper()} {rec['symbol']} {lvl} | {verb} {t['expiry'][5:]} {t['name']} "
            f"{t['legs_text']} @ {abs(t['mid']):.2f} mid (nat {abs(t['natural']):.2f}) | risk {money(t['max_loss'])} "
            f"/ gain {money(t['max_gain'])} R:R {t['rr']:.1f} | EV {t['ev_path']:+.0%} (wrong {t['ev_neutral']:+.0%}) "
            f"| POP {t['pop']:.0%}{size}")


def email_text(rec):
    t, st = rec["ticket"], rec["setup"]
    d = st.get("divergence") or {}
    dd = d.get("detail") or {}
    div_line = "Divergence: " + d.get("status", "n/a") + "".join(
        f" | {tf}: {'with ' + v['with']['to'] if v.get('with') else ''}"
        f"{' against ' + v['against']['to'] if v.get('against') else ''}" for tf, v in dd.items()
        if v.get("with") or v.get("against"))
    return "\n".join([
        push_text(rec), "",
        f"Trigger: {st['trigger']} (spot now {rec['spot']:g}, {rec['regime']} gamma)",
        f"Structure: {t['name']}, expiry {t['expiry']} ({t['dte']} DTE), legs {t['legs_text']}",
        f"Price: {abs(t['mid']):.2f} {'debit' if t['kind'] == 'debit' else 'credit'} at mid, natural "
        f"{abs(t['natural']):.2f} (slippage {t['slip']:.0%}); modelled fill {abs(t['cost']):.2f}. "
        f"Start at mid; walk at most 15% of the width toward natural.",
        f"Max loss {money(t['max_loss'])}, max gain {money(t['max_gain'])}, R:R {t['rr']:.2f}"
        + (f", credit {t['credit_width']:.0%} of width" if t["credit_width"] else ""),
        f"Your path (confidence {float(rec['confidence']):.0%}): EV {t['ev_path']:+.0%} of risk, "
        f"POP {t['pop']:.0%}. If right: EV {t['ev_if_right']:+.0%}, POP {t['pop_if_right']:.0%}. "
        f"If wrong (no view, carry only): EV {t['ev_neutral']:+.0%}, POP {t['pop_neutral']:.0%}.",
        f"Average win {money(t['avg_win'])}, average loss {money(t['avg_loss'])} (following the exit plan)",
        div_line,
        f"Size: {rec['size_note']}",
        f"Exit: {exit_plan(t, st)}",
        "Events inside the trade: " + (", ".join(t["events"]) or "none"),
        "Ticket only -- re-check the quote before entry; nothing is placed.",
        f"Engine: {ENGINE} (mi6_v2.py)"])


def plan_text(plan):
    out = [f"{ENGINE} PLAN {plan['date']} (chain {str(plan.get('pull_utc', ''))[:16]}Z, paths: {plan.get('paths_file')})",
           f"VIX {plan['market'].get('vix')} | credit z {plan['market'].get('credit_z')} "
           f"{(plan['market'].get('credit_state') or '').upper()}",
           "Events: " + (", ".join(f"{e['date'][5:]} {e['name']}" for e in plan["events"]) or "none"), ""]
    for sym, e in plan["symbols"].items():
        p = e.get("path") or {}
        if not e.get("spot"):
            out.append(f"{sym}: no spot")
            continue
        out.append(f"{sym} {e['spot']:g} | {e.get('regime')} gamma, flip {e.get('flip') or 0:g} | walls "
                   f"{e.get('put_wall') or 0:g}/{e.get('call_wall') or 0:g} | sigma/day {e.get('sigma_daily', 0):.2%} "
                   f"| RSI {e['rsi_daily'].get('rsi')} | path {p.get('bias', 'none')} -> {p.get('target', '-')} "
                   f"by {p.get('by', '-')} @ {p.get('confidence', '-')} ({e.get('path_status')})")
        if e.get("note") and not e.get("setups"):
            out.append(f"   no setup: {e['note']}")
        for st in e.get("setups", []):
            b = st.get("best")
            out.append(f"   [{st['status'].upper()}] {st['type']} {st['side']}: {st['trigger']}"
                       f" | divergence {st.get('div_status')}")
            if b:
                out.append(f"      {b['name']} {b['expiry']} {b['legs_text']} ~{abs(b['cost']):.2f} | risk "
                           f"{money(b['max_loss'])} gain {money(b['max_gain'])} R:R {b['rr']:.2f} | EV "
                           f"{b['ev_path']:+.0%} (wrong {b['ev_neutral']:+.0%}) POP {b['pop']:.0%}")
            if st.get("why"):
                out.append("      not actionable yet: " + "; ".join(st["why"]))
        out.append("")
    return "\n".join(out)


def mi6_feed_file(out_dir):
    """The phone app's copy: <out_dir>/mi6_feed/mi6_feed.json. The gex-trading-agent
    container mounts that folder read-only (docker-compose.yml) and serves it at /mi6/.
    Local only: Schwab-derived, excluded from git."""
    return os.path.join(out_dir, "mi6_feed", "mi6_feed.json")


def write_feed(out_dir, now_utc=None, **parts):
    """Merge parts (plan=..., alerts=..., monitor=...) into the feed file, atomically
    (temp file + replace), so the container never reads a half-written file."""
    p = mi6_feed_file(out_dir)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    feed = load_json(p, {}) or {}
    feed.update(parts)
    feed["engine"] = ENGINE
    feed["updated_utc"] = (now_utc or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(feed, fh, separators=(",", ":"), default=str)
    os.replace(tmp, p)
    return p


def _r(v, n=2):
    return round(v, n) if isinstance(v, float) else v


def compact(plan):
    """The plan as the MI6 page reads it (db doc "plan/today")."""
    st_ = plan.get("settings") or {}
    out = {"engine": plan.get("engine", ENGINE), "date": plan.get("date"), "built_utc": plan.get("built_utc"),
           "pull_utc": plan.get("pull_utc"), "market": plan.get("market"), "events": plan.get("events"),
           "bar": (f"path EV >= {st_.get('min_ev_path', 0):+.0%} and if-wrong EV >= {st_.get('min_ev_neutral', 0):+.0%} "
                   f"of risk; debits R:R >= {st_.get('min_rr_debit')} and POP >= {st_.get('min_pop_debit', 0):.0%}; "
                   f"credits >= {st_.get('min_credit_width', 0):.0%} of width and POP >= {st_.get('min_pop_credit', 0):.0%}; "
                   f"slippage <= {st_.get('max_slip', 0):.0%}"),
           "symbols": {}}
    for sym, e in (plan.get("symbols") or {}).items():
        p = e.get("path") or {}
        c = {k: _r(e.get(k)) for k in ("spot", "flip", "call_wall", "put_wall", "regime", "note", "path_status")}
        c["iv30"], c["rv"] = _r(e.get("iv30"), 4), _r(e.get("rv20"), 4)
        c["expiry"] = ", ".join(e.get("expiries") or []) or None
        c["path"] = {k: p.get(k) for k in ("bias", "target", "by", "confidence")}
        c["rsi"] = (e.get("rsi_daily") or {}).get("rsi")
        for k in ("supports", "resistances"):
            c[k] = [{"strike": _r(x["strike"]), "grade": x["grade"]} for x in e.get(k) or []]
        c["setups"] = []
        for st in e.get("setups") or []:
            d = {k: _r(st.get(k)) for k in ("id", "type", "side", "level", "target", "trigger", "status",
                                             "why", "div_status")}
            b = st.get("best")
            if b:
                d["best"] = {k: _r(b.get(k), 4) for k in ("name", "kind", "expiry", "legs", "cost", "max_loss",
                                                          "max_gain", "rr", "ev_path", "ev_neutral", "pop",
                                                          "theoretical")}
                d["best"]["events_n"] = len(b.get("events") or [])
            c["setups"].append(d)
        out["symbols"][sym] = c
    return out


# ------------------------------------------------------------------ review ----
def review(root, out_dir):
    """Score logged alerts against the spot path that followed (intraday captures),
    applying the ticket's own exit plan; expiry settles on intrinsic value."""
    p = os.path.join(out_dir, "mi6_ledger.csv")
    if not os.path.exists(p):
        return "no ledger yet"
    rows = list(csv.DictReader(open(p, encoding="utf-8")))
    spots = {}
    with open(os.path.join(root, "history", "intraday_state.csv"), newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            try:
                spots.setdefault(r["symbol"], []).append(
                    (datetime.fromisoformat(r["capture_ts"].replace("Z", "+00:00")), float(r["spot"])))
            except (KeyError, ValueError):
                pass
    res = []
    for r in rows:
        try:
            t0 = datetime.fromisoformat(r["utc"])
            legs = parse_legs(r["legs"], json.loads(r["leg_iv"]))
            stop = json.loads(r["stop"])
            cost, gain, loss = float(r["cost"]), float(r["max_gain"]), float(r["max_loss"])
        except (KeyError, ValueError, TypeError):
            continue
        path = sorted(x for x in spots.get(r["symbol"], []) if x[0] > t0)
        if not path:
            continue
        exp_close = expiry_close_utc(r["expiry"]).replace(tzinfo=timezone.utc)
        T_total = (exp_close - t0).total_seconds() / (365 * 86400)
        side = {"long": 1, "short": -1, "range": 0}[r["side"]]
        outcome, pnl = "open", None
        for ts, s in path:
            if ts >= exp_close:
                break
            T = max((exp_close - ts).total_seconds() / (365 * 86400), 0)
            v = sum(g["qty"] * float(bs_price(g["cp"], s, g["K"], T, g["iv"])) for g in legs) - cost
            if cost < 0:                       # credit: 2x-credit stop, 50%-of-credit take profit
                stopped, tp = v <= cost * (DEFAULTS["credit_stop_mult"] - 1), DEFAULTS["credit_tp_frac"] * gain
            else:
                stopped = (s < stop if side > 0 else s > stop) if side else (s < stop[0] or s > stop[1])
                tp = DEFAULTS["tp_frac"] * gain
            if stopped:
                outcome, pnl = "stop", v
                break
            if v >= tp:
                outcome, pnl = "take profit", v
                break
        if outcome == "open" and path[-1][0] >= exp_close - timedelta(minutes=20):
            last = [s for ts, s in path if ts <= exp_close][-1]
            outcome, pnl = "expiry", float(payoff(legs, last)) - cost
        res.append({"id": r["id"], "actionable": r["actionable"] == "True", "outcome": outcome,
                    "R": None if pnl is None else pnl / loss, "pop": float(r["pop"]),
                    "ev": float(r["ev_path"])})
    lines = []
    for x in res:
        rtxt = "" if x["R"] is None else "%+.2fR" % x["R"]
        lines.append(f"{x['id']:<22} {'ACT' if x['actionable'] else 'no ':3} {x['outcome']:<11} "
                     f"{rtxt:>7}  model EV {x['ev']:+.2f} POP {x['pop']:.0%}")
    for flag in (True, False):
        done = [x for x in res if x["actionable"] == flag and x["R"] is not None]
        if done:
            R = np.array([x["R"] for x in done])
            lines.append(f"{'ACTIONABLE' if flag else 'NOT ACTIONABLE'}: n={len(R)} expectancy {R.mean():+.2f}R "
                         f"hit {np.mean(R > 0):.0%} avg win {R[R > 0].mean() if np.any(R > 0) else 0:+.2f}R "
                         f"avg loss {R[R <= 0].mean() if np.any(R <= 0) else 0:+.2f}R | model POP "
                         f"{np.mean([x['pop'] for x in done]):.0%} vs realized {np.mean(R > 0):.0%}")
    lines.append("Marks use entry IVs (sticky strike); read them as approximate until expiry settles them.")
    return "\n".join(lines)


def parse_legs(text, ivs):
    import re
    legs = []
    for tok, iv in zip(text.split(), ivs):
        m = re.match(r"([+-])(?:(\d+)x)?([\d.]+)([CP])", tok)
        q = (1 if m.group(1) == "+" else -1) * int(m.group(2) or 1)
        legs.append({"qty": q, "K": float(m.group(3)), "cp": m.group(4), "iv": iv})
    return legs


# ------------------------------------------------------------------- main ----
def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", nargs="?", default="show", choices=["plan", "monitor", "show", "json", "review"])
    ap.add_argument("--root", default=HERE)
    ap.add_argument("--out", default=None)
    ap.add_argument("--paths", default=None)
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    root = os.path.abspath(a.root)
    out_dir = os.path.abspath(a.out or root)
    paths_file = a.paths or os.path.join(root, "mi6_paths.json")
    sys.path.insert(0, root)
    plan_path = os.path.join(out_dir, "mi6_plan_today.json")
    if a.cmd == "plan":
        today = et_now(datetime.now(timezone.utc)).date()
        if not _cal(root).is_trading_day(today) and not a.force:
            print(f"PLAN_SKIP={today} is not an NYSE trading day")
            return 0
        plan = build_plan(root, out_dir, paths_file)
        with open(plan_path, "w", encoding="utf-8") as fh:
            json.dump(plan, fh, indent=1, default=str)
        print(plan_text(plan))
        armed = sum(1 for e in plan["symbols"].values() for s in e.get("setups", []) if s.get("status") == "armed")
        print(f"PLAN_ARMED={armed}")
        doc = compact(plan)
        print("PLAN_DOC=" + json.dumps(doc, separators=(",", ":"), default=str))
        write_feed(out_dir, plan=doc,
                   alerts={"engine": ENGINE, "date": plan["date"], "status": "waiting for the open",
                           "last_check": None, "alerts": [], "checked": []},
                   monitor={"status": "waiting for the open", "at_utc": None})
    elif a.cmd == "monitor":
        r = monitor(root, out_dir, paths_file)
        print(json.dumps({"engine": ENGINE, **{k: r[k] for k in ("status", "checked")}}, indent=1))
        if r.get("doc"):
            print("ALERTS_DOC=" + json.dumps(r["doc"], separators=(",", ":")))
        if os.path.exists(mi6_feed_file(out_dir)):      # keep the phone app's copy current
            parts = {"monitor": {"status": r["status"],
                                 "at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds")}}
            if r.get("doc"):
                parts["alerts"] = r["doc"]
            write_feed(out_dir, **parts)
        print("ALERTS_JSON=" + json.dumps([{"id": x["id"], "push": x["push"], "email": x["email"]}
                                           for x in r["alerts"]]))
    elif a.cmd == "review":
        print(review(root, out_dir))
    elif a.cmd == "json":
        print(json.dumps(load_json(plan_path, {}), default=str))
    else:
        print(plan_text(load_json(plan_path, {})) if os.path.exists(plan_path) else "no plan yet")
    return 0


if __name__ == "__main__":
    sys.exit(main())
