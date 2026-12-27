#!/usr/bin/env python3
"""SPX implied volatility from option prices, for books served by Schwab.

Schwab's SPX volatility is typically 5% away from what its own bid and ask
imply, tastytrade's 0.2% (185 captures, 2026-12-14 to 12-24). The intraday job
alternates between the two, so the flip and 30-day volatility jumped at every
switch. Here a Schwab book's volatility is solved from its quotes instead.

On a monthly expiration Schwab also goes on listing the morning-settled SPX
contracts after the open, with frozen quotes. They carry no gamma once settled,
so they are left out.

SPX only: its options are European, so put-call parity gives the forward and
no dividend or early-exercise assumption is needed.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

import numpy as np
import pandas as pd

import gamma_exposure as gx
import market_calendar as cal

ROOTS = {"SPX", "SPXW"}
OWN_IV = {"tastytrade", "robinhood"}    # sources whose volatility is kept
RATE = 0.043                            # only discounts; the forward comes from the quotes
MIN_PAIRS, MIN_SOLVED = 5, 10
_erf = np.vectorize(math.erf, otypes=[float])


def ndtr(x):
    return 0.5 * (1 + _erf(x / math.sqrt(2)))


def _price(F, K, T, v, call, df):
    s = v * np.sqrt(T)
    d1 = np.log(F / K) / s + s / 2
    return df * np.where(call, F * ndtr(d1) - K * ndtr(d1 - s), K * ndtr(s - d1) - F * ndtr(-d1))


def _solve(p, F, K, T, call, df):
    lo, hi = np.full(len(p), 0.01), np.full(len(p), 4.0)
    for _ in range(45):
        mid = (lo + hi) / 2
        low = _price(F, K, T, mid, call, df) < p
        lo, hi = np.where(low, mid, lo), np.where(low, hi, mid)
    v = (lo + hi) / 2
    return np.where((v > 0.0101) & (v < 3.99), v, np.nan)


def solve_expiry(strike, call, bid, ask, T):
    """{strike: volatility} for one expiry of one settlement type, or {}.

    Uses the out-of-the-money side of each strike, and one volatility per strike."""
    d = pd.DataFrame({"K": strike, "c": call, "b": bid, "a": ask}).astype(
        {"K": float, "b": float, "a": float})
    d = d[(d.b > 0) & (d.a >= d.b)]
    d["m"] = (d.b + d.a) / 2
    d = d[(d.a - d.b) <= np.maximum(0.5 * d.m, 0.3)]
    if d.empty or not T > 0:
        return {}
    df = np.exp(-RATE * T)
    p = d.groupby(["K", "c"]).m.first().unstack()
    if True not in p or False not in p:
        return {}
    pair = p.dropna()
    if len(pair) < MIN_PAIRS:
        return {}
    near = (pair[True] - pair[False]).abs().nsmallest(15).index      # around the forward
    F = float(np.median(near + (pair.loc[near, True] - pair.loc[near, False]) / df))
    o = d[np.where(d.c, d.K >= F, d.K < F)]
    if len(o) < MIN_SOLVED:
        return {}
    v = _solve(o.m.values, F, o.K.values, T, o.c.values.astype(bool), df)
    s = pd.Series(v, index=o.K.values).dropna().sort_index()
    return s[~s.index.duplicated()].to_dict() if len(s) >= MIN_SOLVED else {}


def fix_block(block, now=None):
    """Same block with SPX volatility solved from its quotes. Returned unchanged
    when the source's own volatility is sound, or there is nothing to solve.

    Strikes between solved ones are interpolated; outside them, and in any expiry
    whose quotes cannot be solved, the feed's figure stays."""
    rows = (block or {}).get("contracts") or []
    if (block or {}).get("source") in OWN_IV or not rows:
        return block
    if not any(len(r) > 12 and r[12] in ROOTS for r in rows):
        return block
    now = now or datetime.now(timezone.utc)
    et = cal.et_wall_clock(now)
    if (et.hour, et.minute) >= (9, 30):
        today = str(et.date())
        live = [r for r in rows if not (len(r) > 12 and r[12] == "SPX" and str(r[0])[:10] == today)]
        if len(live) < len(rows):
            block, rows = {**block, "contracts": live, "settled_dropped": len(rows) - len(live)}, live
    groups = {}
    for i, r in enumerate(rows):
        if len(r) > 12 and r[12] in ROOTS:
            groups.setdefault((str(r[0]), r[12]), []).append(i)
    out, solved = list(rows), 0
    for (exp, _root), idx in groups.items():
        # The clock gx.parse_chain uses, so volatility and time stay a matched pair.
        T = (gx._expiry_dt(exp[2:].replace("-", "")) - now).total_seconds() / 86400 / 365
        num = lambda x: float(x) if isinstance(x, (int, float)) else 0.0
        K = np.array([num(rows[i][1]) for i in idx])
        v = solve_expiry(K, np.array([rows[i][2] == "C" for i in idx]),
                         [num(rows[i][8]) for i in idx], [num(rows[i][9]) for i in idx], T)
        if not v:
            continue
        ks = np.array(sorted(v))
        iv = np.interp(K, ks, [v[k] for k in ks], left=np.nan, right=np.nan)
        for i, x in zip(idx, iv):
            if np.isfinite(x):
                r = list(rows[i])
                r[5] = float(x) * 100.0
                out[i] = r
                solved += 1
    return {**block, "contracts": out, "iv_solved": solved} if solved else block
