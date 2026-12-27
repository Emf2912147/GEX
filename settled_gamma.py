#!/usr/bin/env python3
"""One definition of net GEX and of the regime, for every page and feed.

Net GEX: Black-Scholes gamma at the same price the row reports. The daily SPX
row used the feed's own gamma, struck at whatever price the feed saw the next
morning: session 2026-12-18 was stored as +21.5Bn against +3.6Bn at the close.
The stored history is left as it is; this corrects it when it is read.

Regime: price against the flip, never the sign of net GEX. The two disagreed on
9 of 74 SPX sessions because they used different gammas. Within NEAR of the flip
the side is not meaningful, and `near_flip` says so.
"""
import numpy as np
import pandas as pd

import gamma_exposure as gx

NEAR = 0.005
MAX_DTE = 30


def regime(spot, flip, fallback=None):
    """('positive' | 'negative' | fallback, near_flip)"""
    try:
        spot, flip = float(spot), float(flip)
    except (TypeError, ValueError):
        return fallback, False
    if not (np.isfinite(spot) and np.isfinite(flip) and flip > 0):
        return fallback, False
    return ("positive" if spot >= flip else "negative"), abs(spot / flip - 1) < NEAR


def net_gex(chain, spot, after=None, max_dte=MAX_DTE):
    """Dollar gamma per 1% move. `after` (a date) drops contracts that expired
    on or before it, so an expired book is not reported as still there."""
    d = chain.copy()
    d["dte"] = pd.to_numeric(d["dte"], errors="coerce")
    d["iv"] = pd.to_numeric(d["iv"], errors="coerce")
    d = d[(d["dte"] > 0) & (d["dte"] <= max_dte) & (d["iv"] > 0)]
    if after is not None:
        d = d[pd.to_datetime(d["expiry"], utc=True).dt.date > after]
    if d.empty:
        return None
    iv = d["iv"].values / (100.0 if d["iv"].median() > 3 else 1.0)
    g = gx.bs_gamma(float(spot), d["strike"].values, d["dte"].values / 365.0, iv)
    sign = np.where(d["type"].astype(str).str.upper().str[0] == "C", 1.0, -1.0)
    return float(np.nansum(sign * g * d["oi"].fillna(0).values * 100 * float(spot) ** 2 * 0.01))
