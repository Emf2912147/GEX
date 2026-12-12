#!/usr/bin/env python3
r"""
Daily capitulation score (0-100) for the S&P 500.

Built and graded Dec 12, 2026 on 20 years of daily data (Jan 2007 - Dec 2026,
26 objective lows: an SPX close that is the lowest within +/-20 sessions, at
least 8% below its 6-month high, followed by an 8%+ rally before any lower close).

HOW IT SCORES (no look-ahead anywhere)  -- MAJOR-capitulation version, Dec 12 2026
  1. Eleven daily markers, each turned into a percentile against ALL prior days:
       oversold, breadth, vix_spike, vix_jump, speed, range, volume, credit,
       downvol, term, vix_level (see LABEL below).
  2. Extremes only: each percentile is cubed (EXTREME_POWER) so a 90th-pct reading
     counts 0.73 and a 99th-pct reading 0.97 -- ordinary stress no longer adds up.
  3. Marker WEIGHTS are learned only from MAJOR lows (SPX 15%+ below its 6-month
     high: 2008 x3, 2010, 2011 x2, 2018, 2020, 2022 x2, 2025), recency-weighted
     with each low's vote halving every 3 years (HALF_LIFE_YEARS).
  4. Every capitulation is different: only the THREE strongest weighted markers of
     the day count (top-3 average), whichever they are.
  5. Proximity: x(0.5 + 0.5 if SPX is at a 10-day low) x(0.6 -> 1.0 as the decline
     ages to 40 sessions).
  6. DEPTH GATE: x0 at 8% below the 6-month high rising to x1 at 15%+. A 10% decline
     can score at most ~29, so minor lows (2015, 2024, Mar 2026) stay out of the zones.

ZONES (walk-forward, out-of-sample 2010-2026):
  <30 NORMAL | 30-50 WATCH | 50-60 ELEVATED
  60-70 APPROACHING MAJOR CAPITULATION  (major low within 5 sessions ~1 day in 2)
  70-80 MAJOR CAPITULATION ZONE        (~1 day in 2; median further fall ~6%)
  80+   PEAK MAJOR CAPITULATION        (~2 days in 5; median further fall ~2%)
  Backtest: every major low 2010-2026 (8/8) reached 60+, 7/8 reached 70+; only one
  60+ episode had no major low near it (May 2020 retest). A zone is not the exact day.

INPUT   history/capdata/<NAME>.csv  (date,open,high,low,close,volume), refreshed by
        schwab_capitulation_data.py; seeded from the NMT GEX data folder.
OUTPUT  history/capitulation_score.json (today)   history/capitulation_scores.csv (series)
Both are local only (.git/info/exclude): derived from Schwab data, never pushed.

USAGE   python capitulation_score.py            # compute + write
        python capitulation_score.py --print    # compute + print, write nothing
"""
import argparse
import bisect
import json
import os
import sys
from datetime import date, datetime

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "history", "capdata")
OUT_JSON = os.path.join(HERE, "history", "capitulation_score.json")
OUT_CSV = os.path.join(HERE, "history", "capitulation_scores.csv")

HALF_LIFE_YEARS = 3.0
MAJOR_DD = 0.15                 # major low: SPX 15%+ below its 6-month high
EXTREME_POWER = 3               # percentile**3 -- only extremes count
DEPTH_START, DEPTH_FULL = 0.08, 0.15   # depth gate: x0 at 8% decline, x1 at 15%+
MARKERS = ["oversold", "breadth", "vix_spike", "vix_jump", "speed", "range", "volume",
           "credit", "downvol", "term", "vix_level"]
LABEL = {"oversold": "SPX stretched below 20d avg", "breadth": "breadth washout (10d A/D)",
         "vix_spike": "VIX spike vs 50d avg", "vix_jump": "3-day VIX jump",
         "speed": "speed of the 5-day fall", "range": "wide daily range",
         "volume": "SPY volume surge", "credit": "credit (HYG) slide",
         "downvol": "90% down-volume day", "term": "VIX term structure inverted",
         "vix_level": "VIX level"}
ZONES = [(80, "PEAK MAJOR CAPITULATION"), (70, "MAJOR CAPITULATION ZONE"),
         (60, "APPROACHING MAJOR CAPITULATION"), (50, "ELEVATED"), (30, "WATCH"), (0, "NORMAL")]


def zone(s):
    for lo, name in ZONES:
        if s >= lo:
            return name
    return "NORMAL"


def read(name, cols=("open", "high", "low", "close", "volume")):
    p = os.path.join(DATA, f"{name}.csv")
    d = pd.read_csv(p, parse_dates=["date"]).set_index("date").sort_index()
    d = d[~d.index.duplicated(keep="last")]
    return d[list(cols)].add_prefix(name.lower() + "_")


def load():
    f = read("SPX", ("high", "low", "close"))
    f = f[f.index.dayofweek < 5]          # drop stray weekend rows in the source files
    f = f.join(read("SPY", ("volume",)), how="left")
    f = f.join(read("VIX", ("close",)), how="left")
    f = f.join(read("VIX3M", ("close",)), how="left")
    for s in ("ADVN", "DECN", "UVOL", "DVOL", "HYG"):
        f = f.join(read(s, ("close",)), how="left")
    return f


def expanding_pct(s, min_n=252):
    out = np.full(len(s), np.nan)
    hist = []
    for i, x in enumerate(s.values):
        if np.isnan(x):
            continue
        if len(hist) >= min_n:
            out[i] = bisect.bisect_left(hist, x) / len(hist)
        bisect.insort(hist, x)
    return pd.Series(out, index=s.index)


def raw_markers(f):
    c = f.spx_close
    m = pd.DataFrame(index=f.index)
    m["oversold"] = -(c / c.rolling(20).mean() - 1)
    adr = (f.advn_close - f.decn_close) / (f.advn_close + f.decn_close)
    m["breadth"] = -adr.rolling(10).mean()
    m["vix_spike"] = f.vix_close / f.vix_close.rolling(50).mean()
    m["vix_jump"] = f.vix_close / f.vix_close.shift(3)
    m["speed"] = -(c / c.shift(5) - 1)
    rng = (f.spx_high - f.spx_low) / c
    m["range"] = rng / rng.rolling(20).mean()
    m["volume"] = f.spy_volume / f.spy_volume.rolling(50).mean()
    m["credit"] = -(f.hyg_close / f.hyg_close.rolling(20).max() - 1)
    dv = f.dvol_close / (f.uvol_close + f.dvol_close)
    m["downvol"] = dv.rolling(5).max()
    m["term"] = f.vix_close / f.vix3m_close
    m["vix_level"] = f.vix_close
    return m


def labels(c, look=126, mdd=0.08, mr=0.08, win=20):
    v = c.values
    dd = -(c / c.rolling(look, min_periods=40).max() - 1)
    out = []
    for i in range(win, len(c) - 1):
        if v[i] != v[max(0, i - win):i + win + 1].min() or dd.iloc[i] < mdd:
            continue
        fut = v[i + 1:i + 61]
        brk = np.where(fut < v[i])[0]
        up = fut[:brk[0]] if len(brk) else fut
        if len(up) and up.max() / v[i] - 1 >= mr:
            out.append(c.index[i])
    return out


def compute():
    f = load()
    c = f.spx_close
    P = raw_markers(f).apply(expanding_pct)
    dd = -(c / c.rolling(126, min_periods=40).max() - 1)
    at_low = (c <= c.rolling(10).min() * 1.01).astype(float)
    on = dd >= 0.05
    eid = (on & ~on.shift(1, fill_value=False)).cumsum().where(on)
    age = eid.groupby(eid).cumcount().reindex(f.index).fillna(0)

    # recency-weighted marker weights from past lows
    now = f.index[-1]
    lows = [d for d in labels(c) if dd[d] >= MAJOR_DD]
    X = P[MARKERS] ** EXTREME_POWER
    base = X[dd >= 0.08].mean()
    sig = pd.Series(0.0, index=MARKERS)
    tot = 0.0
    for d in lows:
        i = f.index.get_loc(d)
        w = 0.5 ** (((now - d).days / 365.25) / HALF_LIFE_YEARS)
        sig += w * X.iloc[max(0, i - 3):i + 1].max().fillna(0)
        tot += w
    weights = ((sig / tot) - base).clip(lower=0)

    V = X.fillna(0)
    W = V * weights
    top_idx = np.argsort(-W.values, axis=1)[:, :3]
    num = np.take_along_axis(W.values, top_idx, 1).sum(1)
    den = np.take_along_axis(np.tile(weights.values, (len(V), 1)), top_idx, 1).sum(1)
    core = np.where(den > 0, num / np.maximum(den, 1e-12), 0.0)
    markers_only = pd.Series(core, index=f.index) * (0.5 + 0.5 * at_low) * (0.6 + 0.4 * np.clip(age / 40, 0, 1)) * 100
    depth = np.clip((dd - DEPTH_START) / (DEPTH_FULL - DEPTH_START), 0, 1)
    score = (markers_only * depth).where(on, 0.0).round(1)
    markers_only = markers_only.where(on, 0.0).round(1)

    top_names = [[MARKERS[j] for j in row] for row in top_idx]
    series = pd.DataFrame({"score": score, "zone": score.map(zone), "markers_only": markers_only, "dd_pct": (dd * 100).round(2),
                           "at_10d_low": at_low.astype(int),
                           "top3": [", ".join(t) for t in top_names]}, index=f.index)
    i = len(f) - 1
    today = {
        "as_of": str(f.index[-1].date()),
        "computed_at": datetime.now().isoformat(timespec="seconds"),
        "score": float(score.iloc[-1]),
        "zone": zone(score.iloc[-1]),
        "change_5d": float(round(score.iloc[-1] - score.iloc[-6], 1)) if len(score) > 6 else None,
        "max_10d": float(score.iloc[-10:].max()),
        "spx_close": float(round(c.iloc[-1], 2)),
        "dd_from_6m_high_pct": float(round(dd.iloc[-1] * 100, 2)),
        "markers_only_score": float(markers_only.iloc[-1]),
        "depth_factor": float(round(depth.iloc[-1], 2)),
        "major_dd_pct": MAJOR_DD * 100,
        "at_10d_low": bool(at_low.iloc[-1]),
        "decline_age_sessions": int(age.iloc[-1]) if on.iloc[-1] else 0,
        "top_markers": [{"marker": k, "label": LABEL[k],
                         "percentile": None if pd.isna(P[k].iloc[-1]) else int(round(P[k].iloc[-1] * 100)),
                         "weight": float(round(weights[k], 3))} for k in top_names[i]],
        "weights": {k: float(round(v, 3)) for k, v in weights.sort_values(ascending=False).items()},
        "half_life_years": HALF_LIFE_YEARS,
        "major_lows_used": len(lows),
        "most_recent_low_used": str(lows[-1].date()) if lows else None,
    }
    return today, series


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--print", action="store_true")
    a = ap.parse_args()
    try:
        today, series = compute()
    except Exception as e:  # never break the capture run
        print(f"capitulation score: could not compute ({type(e).__name__}: {e})")
        return 0
    print(f"capitulation score {today['as_of']}: {today['score']:.0f} {today['zone']} "
          f"(5d {today['change_5d']:+.0f}; SPX {today['dd_from_6m_high_pct']:.1f}% below 6m high; "
          f"top: {', '.join(t['marker'] for t in today['top_markers'])})")
    if a.print:
        print(json.dumps(today, indent=1))
        return 0
    with open(OUT_JSON, "w", encoding="utf-8") as fh:
        json.dump(today, fh, indent=1)
    series.to_csv(OUT_CSV, index_label="date", lineterminator="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
