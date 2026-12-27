#!/usr/bin/env python3
"""
Build the mobile dashboard from captured GEX history.

Reads history/daily_metrics.csv and the most recent raw chain per symbol,
renders one chart per symbol, and writes docs/background.html, the full
strike-level detail. docs/index.html is the market report (build_report.py),
which this script builds last, from the feed it has just written.

    python build_dashboard.py

Charts are rendered from the RAW chain that was just captured, not by
re-fetching, so the page can never disagree with the stored history.
"""

import argparse
import glob
import html
import json
import math
import os
from datetime import datetime, timezone

import matplotlib
matplotlib.use("Agg")
import numpy as np
import pandas as pd

import gamma_exposure as gx
import market_calendar as cal
import vol_metrics as vm
import dealer_flows as dfl
import flow_intensity as fi
import credit_stress as cs
try:
    import dealer_sign as ds              # sign model (information only)
except ImportError:                       # not deployed yet: feed builds without it
    ds = None
import support_resistance as sr
import settled_gamma as sg
import market_risk as mr

SYMBOL_ORDER = ["SPX", "SPY", "QQQ", "IWM", "XLK", "SMH", "XLF", "GLD", "TLT"]
TRAIL = 90          # sparkline lookback, observations

# Strike binning per symbol. SPX lists 5/10/25 increments in one chain; the
# ETFs list 1-point strikes, so a 25 bin would collapse the plot window into
# three buckets.
# GLD lists $1 strikes near the money (~376 on 2026-10-07), so 2.5 gives the
# same ~30 bars across the plot window as IWM. TLT lists $1 monthlies and $0.50
# weeklies (~77); a 0.5 bin would alternate weekly-only and weekly+monthly
# bars, so it is binned at 1.
# SMH lists $5 strikes on the monthlies (~559 on 2026-10-15): 5 gives ~22 bars
# across the plot window. XLF (~55) is TLT's case -- $1 monthlies, $0.50
# weeklies -- so it is binned at 1 for the same reason.
# XLK (~189 on 2026-10-15) lists $1 strikes near the money; 2.5 gives ~15
# bars across the plot window, the same treatment as IWM.
BIN_SIZE = {"SPX": 25, "SPY": 5, "QQQ": 5, "IWM": 2.5, "XLK": 2.5, "SMH": 5, "XLF": 1,
            "GLD": 2.5, "TLT": 1}
DEFAULT_BIN = 5


# --------------------------------------------------------------------------
# Data
# --------------------------------------------------------------------------

def load_metrics(histdir):
    path = os.path.join(histdir, "daily_metrics.csv")
    if not os.path.exists(path):
        return pd.DataFrame()
    df = pd.read_csv(path)
    df["feed_ts"] = df["feed_ts"].astype(str)
    return df.sort_values("feed_ts")


def latest_raw(histdir, symbol):
    """Newest stored chain for a symbol, whichever format it landed in."""
    hits = sorted(glob.glob(os.path.join(histdir, "raw", "*", f"{symbol}.parquet")))
    hits += sorted(glob.glob(os.path.join(histdir, "raw", "*", f"{symbol}.csv.gz")))
    if not hits:
        return None
    path = sorted(hits, key=lambda p: os.path.basename(os.path.dirname(p)))[-1]
    if path.endswith(".parquet"):
        return pd.read_parquet(path)
    return pd.read_csv(path)


def raw_for_session(histdir, symbol, session):
    """The stored chain of exactly this session, or None. Anything that WRITES a
    per-session metric must use this: latest_raw() returned the 12-16 book for
    the 12-17 SPX row, and its flow numbers were filed under 12-17 (2026-12-18)."""
    base = os.path.join(histdir, "raw", str(session), symbol)
    if os.path.exists(base + ".parquet"):
        return pd.read_parquet(base + ".parquet")
    if os.path.exists(base + ".csv.gz"):
        return pd.read_csv(base + ".csv.gz")
    return None


def strike_view(raw, row, max_dte=30, plot_window=0.10, grid_window=0.15,
                wall_exclude=0.004, bin_size=None):
    """Everything both the PNG and the inline bars need, computed once."""
    df = raw.copy()
    df["dte"] = pd.to_numeric(df["dte"], errors="coerce")
    df = df[df["dte"] > 0]
    spot = float(row["spot"])
    chain = df[df["dte"] <= max_dte].copy()
    if chain.empty:
        return None
    chain["T"] = chain["dte"] / 365.0
    if bin_size is None:
        bin_size = BIN_SIZE.get(str(row["symbol"]), DEFAULT_BIN)

    glo, ghi = spot * (1 - grid_window), spot * (1 + grid_window)
    grid, net, flip = gx.gamma_profile(chain, glo, ghi)

    plo, phi = spot * (1 - plot_window), spot * (1 + plot_window)
    win = chain[(chain["strike"] >= plo) & (chain["strike"] <= phi)]
    if win.empty:
        return None
    _, calls, puts = gx.gex_by_strike(win, spot, False, bin_size)
    cw, pw, fell_back = gx.find_walls(calls, puts, spot, wall_exclude)
    return dict(spot=spot, calls=calls, puts=puts, grid=grid, net=net,
                flip=flip, call_wall=cw, put_wall=pw, fell_back=fell_back,
                bin_size=bin_size)


def closing_view(histdir, sym, state, settled_session):
    """The session's closing capture, for the chart and the capture box, or None.

    Used only between a close and the arrival of that session's settled book:
    until then the chart would show the session before (requested 2026-12-25).
    During market hours it returns None and the chart stays on the settled book.

    Flip, walls and net GEX are the capture's own (computed from the full chain);
    the bars come from its stored snapshot, without that day's expired options.
    Display only:
    nothing here is written to history/ or latest.json."""
    if state is None:
        return None
    cap = pd.to_datetime(state["capture_ts"], utc=True)
    et = cal.et_wall_clock(cap.to_pydatetime())
    day = et.date()
    if (str(day) <= str(settled_session) or not cal.is_trading_day(day)
            or et.time() < cal.session_close(day)):
        return None
    chain = None
    for p in glob.glob(os.path.join(histdir, "intraday", str(day), f"{sym}__*.parquet")):
        ts = pd.read_parquet(p, columns=["capture_ts"])["capture_ts"]
        if len(ts) and pd.to_datetime(ts.iloc[0], utc=True) == cap:
            chain = pd.read_parquet(p)
            break
    if chain is None:
        return None
    exp = pd.to_datetime(chain["expiry"], utc=True)
    chain["dte"] = (exp - cap).dt.total_seconds() / 86400.0
    chain = chain[exp.dt.date > day]
    row = {"symbol": sym, "spot": float(state["spot"])}
    bars = strike_view(chain, row)
    if bars is None:
        return None
    flip = pd.to_numeric(state.get("flip"), errors="coerce")
    bars["flip"] = float(flip) if pd.notna(flip) else None
    band = None
    iv = pd.to_numeric(state.get("atm_iv_30"), errors="coerce")
    if pd.notna(iv) and iv > 0:
        half = row["spot"] * float(iv) * math.sqrt(30 / 365)
        band = (row["spot"] - half, row["spot"] + half)
    return {"bars": bars, "band": band, "day": day,
            "box": dict(state),
            "note": f"Prices and volatility at the {day:%a %b} {day.day} close; open interest "
                    f"settled {settled_session}. Expired options left out."}


def et_label(ts):
    """UTC time (aware, or naive UTC) -> '2026-10-19 4:52 PM ET'.

    Eastern wall clock, so EDT or EST by date. Anything unparseable is
    shown as given rather than dropped.
    """
    try:
        t = pd.Timestamp(ts)
        if t.tzinfo is None:
            t = t.tz_localize("UTC")
        local = cal.et_wall_clock(t.to_pydatetime())
    except Exception:
        return str(ts)
    return f"{local:%Y-%m-%d} {local:%I:%M %p}".replace(" 0", " ") + " ET"


def render_chart(raw, row, outpath, max_dte=30, plot_window=0.10,
                 grid_window=0.15, wall_exclude=0.004, bin_size=None):
    v = strike_view(raw, row, max_dte, plot_window, grid_window, wall_exclude,
                    bin_size)
    if v is None:
        return False
    spot, calls, puts = v["spot"], v["calls"], v["puts"]
    grid, net, flip = v["grid"], v["net"], v["flip"]
    cw, pw, bin_size = v["call_wall"], v["put_wall"], v["bin_size"]

    os.makedirs(os.path.dirname(outpath), exist_ok=True)
    gx.plot(row["symbol"], et_label(row["feed_ts"]), spot, calls, puts, grid, net, flip,
            outpath, "open interest (prior close)", bin_size, cw, pw)
    return True


# --------------------------------------------------------------------------
# Sparkline — one series, so no legend; the card heading names it.
# --------------------------------------------------------------------------

def sparkline(values, width=260, height=44, pad=4):
    vals = [v for v in values if v is not None and not pd.isna(v)]
    if len(vals) < 2:
        return '<div class="spark-empty">not enough history yet</div>'
    lo, hi = min(vals), max(vals)
    rng = (hi - lo) or 1.0
    n = len(vals)
    pts, zero_y = [], None
    for i, v in enumerate(vals):
        x = pad + i * (width - 2 * pad) / (n - 1)
        y = height - pad - (v - lo) / rng * (height - 2 * pad)
        pts.append(f"{x:.1f},{y:.1f}")
    if lo <= 0 <= hi:
        zero_y = height - pad - (0 - lo) / rng * (height - 2 * pad)
    last_x, last_y = pts[-1].split(",")
    zero = (f'<line x1="0" y1="{zero_y:.1f}" x2="{width}" y2="{zero_y:.1f}" '
            f'class="spark-zero"/>') if zero_y is not None else ""
    return (
        f'<svg class="spark" viewBox="0 0 {width} {height}" '
        f'preserveAspectRatio="none" role="img" '
        f'aria-label="trend, {n} observations, latest {vals[-1]:+.2%}">'
        f'{zero}<polyline points="{" ".join(pts)}" class="spark-line"/>'
        f'<circle cx="{last_x}" cy="{last_y}" r="3.5" class="spark-dot"/></svg>'
    )


# --------------------------------------------------------------------------
# Strike bars -- inline SVG, not a raster. The PNG is 1820px wide and gets
# squeezed to a phone, which makes every bar 2-3px and the wall labels
# sub-pixel. SVG scales, so the walls stay legible at any width.
# --------------------------------------------------------------------------

def strike_bars(sym, calls, puts, spot, call_wall, put_wall, flip,
                width=320, height=170, pad=10, foot=16, band=None,
                title="Gamma by strike", note=""):
    """Two SVGs -- split (call up / put down) and net -- plus a toggle."""
    net = calls.add(puts, fill_value=0.0)
    strikes = sorted(set(calls.index) | set(puts.index))
    if len(strikes) < 2:
        return ""

    x0, x1 = pad, width - pad
    lo_k, hi_k = strikes[0], strikes[-1]
    span = (hi_k - lo_k) or 1.0
    step = span / max(len(strikes) - 1, 1)
    bw = max((x1 - x0) / len(strikes) * 0.78, 1.2)

    def sx(k):
        return x0 + (k - lo_k) / span * (x1 - x0)

    def panel(series_list, mode):
        """series_list: [(Series, css class, walls-to-flag)] as signed bars."""
        vals = [v for s, _c, _f in series_list for v in s.values]
        hi = max(max(vals, default=0.0), 0.0)
        lo = min(min(vals, default=0.0), 0.0)
        rng = (hi - lo) or 1.0
        top, bot = pad, height - pad - foot

        def sy(v):
            return bot - (v - lo) / rng * (bot - top)

        zero = sy(0.0)
        out = []
        # +/-1 sigma band behind the bars (support_resistance.py)
        if band is not None:
            blo, bhi = max(band[0], lo_k), min(band[1], hi_k)
            if bhi > blo:
                out.append(f'<rect x="{sx(blo):.1f}" y="{top}" '
                           f'width="{sx(bhi) - sx(blo):.1f}" height="{bot - top}" '
                           f'class="gb-band"/>')
                out.append(f'<text x="{sx(blo) + 2:.1f}" y="{top + 18}" '
                           f'class="gb-ax">&#177;1&#963;</text>')
        out.append(f'<line x1="{x0}" y1="{zero:.1f}" x2="{x1}" y2="{zero:.1f}" '
                   f'class="gb-zero"/>')

        for series, cls, flag in series_list:
            for k, v in series.items():
                if v == 0:
                    continue
                y = sy(v)
                h = abs(y - zero)
                if h < 0.6:
                    continue
                # Only outline a wall on the series it belongs to: in split
                # view the put bar at the call wall is not itself a wall.
                wall = k in flag
                c = f"{cls} gb-wall" if wall else cls
                out.append(f'<rect x="{sx(k) - bw / 2:.1f}" y="{min(y, zero):.1f}" '
                           f'width="{bw:.1f}" height="{h:.1f}" class="{c}"/>')

        out.append(f'<line x1="{sx(spot):.1f}" y1="{top}" x2="{sx(spot):.1f}" '
                   f'y2="{bot}" class="gb-spot"/>')
        if flip is not None and lo_k <= flip <= hi_k:
            out.append(f'<line x1="{sx(flip):.1f}" y1="{top}" '
                       f'x2="{sx(flip):.1f}" y2="{bot}" class="gb-flip"/>')

        # Wall labels, clamped inside the viewBox so they never clip.
        for k, label, cls in ((call_wall, "call wall", "gb-lab-c"),
                              (put_wall, "put wall", "gb-lab-p")):
            if k is None or not (lo_k <= k <= hi_k):
                continue
            tx = min(max(sx(k), x0 + 26), x1 - 26)
            ty = top + 9 if cls == "gb-lab-c" else bot - 3
            out.append(f'<text x="{tx:.1f}" y="{ty:.1f}" class="gb-lab {cls}">'
                       f'{label} {k:,.0f}</text>')

        # Axis: first, spot, last.
        for k in (lo_k, hi_k):
            anchor = "start" if k == lo_k else "end"
            out.append(f'<text x="{sx(k):.1f}" y="{height - 4}" '
                       f'class="gb-ax" text-anchor="{anchor}">{k:,.0f}</text>')
        out.append(f'<text x="{sx(spot):.1f}" y="{height - 4}" '
                   f'class="gb-ax gb-ax-spot" text-anchor="middle">'
                   f'{spot:,.0f}</text>')

        return (f'<svg class="gbars" data-mode="{mode}" viewBox="0 0 {width} {height}" '
                f'role="img" aria-label="{sym} gamma by strike, {mode} view">'
                + "".join(out) + "</svg>")

    split = panel([(calls, "gb-call", {call_wall}),
                   (puts, "gb-put", {put_wall})], "split")
    netsv = panel([(net, "gb-net", {call_wall, put_wall})], "net")
    return (f'<div class="gbwrap" data-show="split">'
            f'<div class="gbhead"><span class="gbtitle">{title}</span>'
            f'<button class="gbtog" type="button" '
            f'onclick="gbToggle(this)">net</button></div>'
            f'{split}{netsv}'
            + (f'<p class="sub note">{note}</p>' if note else "") + '</div>')


# --------------------------------------------------------------------------
# Page
# --------------------------------------------------------------------------

CSS = """
:root{
  --bg:#fbfbfa; --surface:#fff; --border:#e4e2dd; --ink:#1a1a18;
  --ink-2:#55534e; --ink-3:#85827b;
  --pos:#2e9e5b; --neg:#c0392b; --flip:#8e44ad; --line:#2c3e50;
  --pos-bg:#eaf6ef; --neg-bg:#fbeceb;
}
@media (prefers-color-scheme:dark){
  :root:not([data-theme="light"]){
    --bg:#16161a; --surface:#1e1e23; --border:#33333b; --ink:#f0efec;
    --ink-2:#b3b0a8; --ink-3:#807d76;
    --pos:#4cc07c; --neg:#e15c4c; --flip:#b07cd6; --line:#93a7bd;
    --pos-bg:#1a2f22; --neg-bg:#33201d;
  }
}
:root[data-theme="dark"]{
  --bg:#16161a; --surface:#1e1e23; --border:#33333b; --ink:#f0efec;
  --ink-2:#b3b0a8; --ink-3:#807d76;
  --pos:#4cc07c; --neg:#e15c4c; --flip:#b07cd6; --line:#93a7bd;
  --pos-bg:#1a2f22; --neg-bg:#33201d;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
  font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
  -webkit-text-size-adjust:100%}
.wrap{max-width:720px;margin:0 auto;padding:16px 14px 48px}
header{margin:4px 0 18px}
h1{font-size:20px;margin:0 0 4px;letter-spacing:-0.01em}
.sub{color:var(--ink-3);font-size:12.5px;margin:0}
.card{background:var(--surface);border:1px solid var(--border);
  border-radius:12px;padding:14px;margin-bottom:14px}
.card-top{display:flex;align-items:baseline;justify-content:space-between;gap:10px}
.sym{font-size:19px;font-weight:650;letter-spacing:-0.01em}
.spot{color:var(--ink-2);font-variant-numeric:tabular-nums;font-size:14px}
.badge{display:inline-flex;align-items:center;gap:5px;font-size:11.5px;
  font-weight:600;padding:3px 9px;border-radius:999px;white-space:nowrap}
.badge.pos{background:var(--pos-bg);color:var(--pos)}
.badge.neg{background:var(--neg-bg);color:var(--neg)}
.grid{display:grid;grid-template-columns:repeat(2,1fr);gap:10px 14px;margin:13px 0 4px}
.metric{min-width:0}
.k{font-size:11px;color:var(--ink-3);text-transform:uppercase;
  letter-spacing:0.04em;margin-bottom:2px}
.v{font-size:16px;font-variant-numeric:tabular-nums;letter-spacing:-0.01em}
.v small{font-size:12px;color:var(--ink-2);font-weight:400}
.spark{width:100%;height:44px;display:block;margin-top:4px}
.spark-line{fill:none;stroke:var(--line);stroke-width:1.6;
  stroke-linejoin:round;stroke-linecap:round}
.spark-dot{fill:var(--line)}
.spark-zero{stroke:var(--border);stroke-width:1;stroke-dasharray:3 3}
.spark-empty{color:var(--ink-3);font-size:12px;padding:12px 0}
.live{margin-top:10px;padding:9px 11px;border-radius:10px;
  background:var(--surface);border:1px solid var(--border)}
.live-h{font-size:11px;color:var(--ink-3);letter-spacing:.03em;
  text-transform:uppercase;margin-bottom:5px}
.live-ts{text-transform:none;letter-spacing:0}
.live-row{display:flex;justify-content:space-between;gap:10px;
  font-size:13px;padding:2px 0}
.live-row .pos{color:var(--pos)}
.live-row .neg{color:var(--neg)}
.note{font-size:11px;opacity:.75;margin-top:2px}
.gbwrap{margin-top:10px;padding-top:10px;border-top:1px solid var(--border)}
.gbhead{display:flex;align-items:center;justify-content:space-between;
  margin-bottom:2px}
.gbtitle{font-size:12px;color:var(--ink-3);letter-spacing:.02em}
.gbtog{font:inherit;font-size:11px;padding:3px 9px;border-radius:999px;
  border:1px solid var(--border);background:var(--surface);color:var(--ink-2);
  cursor:pointer;min-height:26px}
.gbtog:active{background:var(--border)}
.gbars{width:100%;height:auto;display:block}
.gbwrap[data-show="split"] .gbars[data-mode="net"]{display:none}
.gbwrap[data-show="net"] .gbars[data-mode="split"]{display:none}
.gb-call{fill:var(--pos);opacity:.80}
.gb-put{fill:var(--neg);opacity:.80}
.gb-net{fill:var(--line);opacity:.70}
.gb-wall{opacity:1;stroke:var(--ink);stroke-width:.9}
.gb-zero{stroke:var(--border);stroke-width:1}
.gb-spot{stroke:var(--ink);stroke-width:1.2;stroke-dasharray:3 3}
.gb-flip{stroke:var(--flip);stroke-width:1.4}
.gb-lab{font-size:8.5px;font-weight:600;text-anchor:middle}
.gb-lab-c{fill:var(--pos)}
.gb-lab-p{fill:var(--neg)}
.gb-ax{font-size:8px;fill:var(--ink-3)}
.gb-ax-spot{fill:var(--ink-2);font-weight:600}
.gb-band{fill:var(--flip);opacity:.07}

.sr{margin-top:10px;padding-top:10px;border-top:1px solid var(--border)}
.sr-h{display:flex;justify-content:space-between;align-items:baseline;gap:8px;
  flex-wrap:wrap}
.sr-t{font-size:12px;color:var(--ink-3);letter-spacing:.02em}
.sr-b{font-size:11.5px;color:var(--ink-2);font-variant-numeric:tabular-nums}
.sr table{margin-top:4px;font-size:12.5px}
.sr td,.sr th{padding:5px 4px}
.sr th{font-size:10px}
.sr td.lv{white-space:nowrap}
.sr .sd{display:inline-block;width:15px;font-size:10px;font-weight:700;
  text-align:center;border-radius:4px;margin-right:5px;padding:1px 0}
.sr .sd-R{background:var(--pos-bg);color:var(--pos)}
.sr .sd-S{background:var(--neg-bg);color:var(--neg)}
.sr .wtag{font-size:10px;color:var(--ink-3);margin-left:3px}
.sr .sub2{display:block;font-size:10.5px;color:var(--ink-3);line-height:1.2}
.sr tr.spotrow td{color:var(--ink-3);font-size:11px;border-bottom:1px dashed var(--border);
  padding:3px 4px;text-align:left}
.meter{display:inline-block;width:26px;height:4px;border-radius:3px;
  background:var(--border);vertical-align:middle;margin-left:4px;overflow:hidden}
.meter i{display:block;height:100%;background:var(--line)}
.gr{display:inline-block;min-width:74px;text-align:center;font-size:11px;
  font-weight:650;padding:2px 7px;border-radius:999px;white-space:nowrap}
.gr-A{background:var(--pos-bg);color:var(--pos)}
.gr-B{background:color-mix(in srgb,var(--pos-bg) 45%,var(--surface));color:var(--ink)}
.gr-C{background:color-mix(in srgb,var(--border) 55%,var(--surface));color:var(--ink-2)}
.gr-D{background:var(--neg-bg);color:var(--neg)}
.ps-strong{color:var(--pos);font-weight:600}
.ps-steady{color:var(--ink)}
.ps-shifting,.ps-fresh{color:var(--neg)}
.ps-new{color:var(--ink-3)}
.sr-empty{font-size:12px;color:var(--ink-3);padding:6px 0}

.coil{margin-top:9px;font-size:12.5px;line-height:1.45;color:var(--flip);
  display:flex;gap:6px;align-items:flex-start}
.coil svg{flex:0 0 auto;margin-top:2px}
.sparkwrap{margin-top:10px;padding-top:10px;border-top:1px solid var(--border)}
details{margin-top:10px}
summary{cursor:pointer;font-size:13px;color:var(--ink-2);padding:4px 0}
.chartbox{overflow-x:auto;margin-top:8px}
.chartbox img{width:100%;min-width:520px;border-radius:8px;display:block}
table{width:100%;border-collapse:collapse;font-size:12.5px;margin-top:8px}
th,td{text-align:right;padding:5px 6px;border-bottom:1px solid var(--border);
  font-variant-numeric:tabular-nums}
th:first-child,td:first-child{text-align:left}
th{color:var(--ink-3);font-weight:600;font-size:11px;text-transform:uppercase}
footer{color:var(--ink-3);font-size:12px;line-height:1.65;margin-top:26px;
  border-top:1px solid var(--border);padding-top:14px}
footer b{color:var(--ink-2);font-weight:600}
.empty{background:var(--surface);border:1px dashed var(--border);
  border-radius:12px;padding:26px 16px;text-align:center;color:var(--ink-3)}
"""


def fmt(v, nd=2):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return "&mdash;"
    if pd.isna(f):
        return "&mdash;"
    return f"{f:,.{nd}f}"


def latest_intraday(histdir):
    """Most recent intraday row per symbol, or {} if the file is absent.

    The settled-OI view this page is built from is ALWAYS one session behind:
    Monday's open interest does not settle until Tuesday morning, so the
    11:30 UTC build renders Monday. That is correct and unavoidable, but on
    Tuesday afternoon a reader sees Monday's spot under today's date and
    reasonably assumes it is current -- the same category of error the
    session_date work was meant to end.

    intraday_state.csv already holds live positioning through the session.
    Showing both, each labelled, is the honest fix.
    """
    path = os.path.join(histdir, "intraday_state.csv")
    if not os.path.exists(path):
        return {}
    try:
        s = pd.read_csv(path)
    except Exception:
        return {}
    if s.empty:
        return {}
    s = s.sort_values("capture_ts")
    return {r["symbol"]: r for _, r in s.groupby("symbol").tail(1).iterrows()}


def intraday_block(sym, live, settled_spot, closing=False):
    """Second panel on each card: where things stood at the last capture."""
    r = live.get(sym)
    if r is None:
        return ""
    try:
        spot = float(r["spot"])
        net = float(r["net_gex_window"]) / 1e9
        flip = float(r["flip"])
        ts = pd.to_datetime(r["capture_ts"], utc=True)
    except (TypeError, ValueError, KeyError):
        return ""
    drift = (spot / settled_spot - 1) if settled_spot else 0.0
    pos = str(r.get("regime")) == "positive"
    return (
        f"<div class='live'>"
        f"<div class='live-h'>{'Closing capture' if closing else 'Last intraday capture'} "
        f"<span class='live-ts'>{et_label(ts)}</span></div>"
        f"<div class='live-row'>"
        f"<span><b>{fmt(spot)}</b> spot <small>({drift:+.2%} vs settled)</small></span>"
        f"<span class='{'pos' if pos else 'neg'}'>{'positive' if pos else 'negative'}</span>"
        f"</div>"
        f"<div class='live-row'><span>flip {fmt(flip)}</span>"
        f"<span>net GEX {net:,.2f} $Bn <small>(window)</small></span></div>"
        f"<div class='live-row'><span>walls {fmt(r.get('call_wall'))} / "
        f"{fmt(r.get('put_wall'))}</span>"
        f"<span>IV30 {r.get('atm_iv_30', '')}</span></div>"
        f"</div>")


def _k(v):
    """Strike label: no decimals unless the strike has them (GLD 387.5)."""
    return f"{v:,.0f}" if float(v).is_integer() else f"{v:,.1f}"


def sr_block(L):
    """Graded support / resistance inside +/-1 sigma (support_resistance.py)."""
    if L is None:
        return ""
    head = (f"<div class='sr-h'><span class='sr-t'>Support &amp; resistance "
            f"&middot; within &plusmn;1&sigma; (30d)</span>"
            f"<span class='sr-b'>{fmt(L['lo'], 0 if L['spot'] > 500 else 1)} &ndash; "
            f"{fmt(L['hi'], 0 if L['spot'] > 500 else 1)} "
            f"<small>&middot; IV30 {L['iv']:.1%}</small></span></div>")
    rows_r, rows_s = L["resistance"], L["support"]
    if not rows_r and not rows_s:
        return (f"<div class='sr'>{head}<div class='sr-empty'>No option "
                f"concentration inside the band.</div></div>")

    def tr(x):
        tag = {"call_wall": "call wall", "put_wall": "put wall"}.get(x["wall"], "")
        tag = f"<span class='wtag'>{tag}</span>" if tag else ""
        st = x["strength"]
        if st == "new":
            sub = f"{x['days']} prior"
        else:
            sub = f"held {x['held']}/{x['days']}"
        tip = (f"{'call' if x['net'] > 0 else 'put'}-heavy; net gamma "
               f"{x['net'] / 1e9:+,.2f} $Bn/1%; OI {x['oi']:,.0f}; "
               f"{x['dmoves']:+.1f} daily moves; streak {x['streak']}")
        if x.get("last_exp") and x.get("days_post") is not None:
            tip += (f"; {x['held_post']}/{x['days_post']} held since "
                    f"{x['last_exp']:%m/%d} expiration")
        return (f"<tr title='{html.escape(tip)}'>"
                f"<td class='lv'><span class='sd sd-{x['side']}'>{x['side']}</span>"
                f"<b>{_k(x['strike'])}</b>{tag}"
                f"<span class='sub2'>OI {x['oi'] / 1e3:,.0f}k</span></td>"
                f"<td>{x['dist']:+.1%}<span class='sub2'>{x['sig']:+.2f}&sigma;</span></td>"
                f"<td><span class='ps-{st}'>{st}</span><span class='sub2'>{sub}</span></td>"
                f"<td><span class='gr gr-{x['grade']}'>{x['grade']} {x['label']}</span>"
                f"<span class='sub2'>density {x['density']:.2f}"
                f"<span class='meter'><i style='width:{x['density'] * 100:.0f}%'>"
                f"</i></span></span></td></tr>")

    body = "".join(tr(x) for x in sorted(rows_r, key=lambda x: -x["strike"]))
    body += (f"<tr class='spotrow'><td colspan='4'>spot {_k(L['spot'])} "
             f"&middot; session {L['session']}</td></tr>")
    body += "".join(tr(x) for x in sorted(rows_s, key=lambda x: -x["strike"]))
    return (f"<div class='sr'>{head}<table><thead><tr><th>Level</th>"
            f"<th>From spot</th><th>Persistence</th>"
            f"<th>Grade</th></tr></thead><tbody>{body}</tbody></table></div>")


def credit_spark(hist, width=260, height=44, pad=4, threshold=-2.0):
    """z history with the -2 stress line and the zero line."""
    vals = [h["z"] for h in hist if h.get("z") is not None]
    if len(vals) < 2:
        return '<div class="spark-empty">not enough history yet</div>'
    lo, hi = min(min(vals), threshold - 0.25), max(max(vals), 0.25)
    rng = (hi - lo) or 1.0
    n = len(vals)

    def y(v):
        return height - pad - (v - lo) / rng * (height - 2 * pad)
    pts = [f"{pad + i * (width - 2 * pad) / (n - 1):.1f},{y(v):.1f}"
           for i, v in enumerate(vals)]
    lx, ly = pts[-1].split(",")
    dot = "var(--neg)" if vals[-1] < threshold else "var(--line)"
    return (
        f'<svg class="spark" viewBox="0 0 {width} {height}" preserveAspectRatio="none" '
        f'role="img" aria-label="credit z-score, {n} sessions, latest {vals[-1]:+.2f}">'
        f'<line x1="0" y1="{y(0):.1f}" x2="{width}" y2="{y(0):.1f}" class="spark-zero"/>'
        f'<line x1="0" y1="{y(threshold):.1f}" x2="{width}" y2="{y(threshold):.1f}" '
        f'style="stroke:var(--neg);stroke-width:1;stroke-dasharray:4 3"/>'
        f'<polyline points="{" ".join(pts)}" class="spark-line"/>'
        f'<circle cx="{lx}" cy="{ly}" r="3.5" style="fill:{dot}"/></svg>'
    )


def credit_card(b):
    """Market-wide credit stress card (credit_stress.py)."""
    if not b:
        return ""
    state = b.get("state", "")
    cls = "neg" if state == "stress" else "pos" if state == "calm" else ""
    badge = {"stress": "stress &middot; z below -2", "watch": "watch &middot; z below -1",
             "calm": "calm"}.get(state, html.escape(state))
    stale = ' <small>(stale)</small>' if b.get("stale") else ""
    chg = b.get("z_change_5d")
    chg_s = f"{chg:+.2f}" if chg is not None else "&mdash;"
    below = b.get("sessions_below_threshold") or 0
    cross = b.get("last_cross_below") or "&mdash;"
    return f"""
<section class="card">
  <div class="card-top">
    <div><span class="sym">Credit stress</span>
      <span class="spot">&nbsp;HYG/IEF &middot; z{b.get('len', 60)}{stale}</span></div>
    <span class="badge {cls}">{badge}</span>
  </div>
  <div class="grid">
    <div class="metric"><div class="k">Z-score</div>
      <div class="v">{b['z']:+.2f}<small> {html.escape(b.get('trend', ''))}</small></div></div>
    <div class="metric"><div class="k">5-session change</div>
      <div class="v">{chg_s}</div></div>
    <div class="metric"><div class="k">Ratio vs 60d mean</div>
      <div class="v">{b['ratio_vs_mean_pct']:+.2f}%<small> {b['ratio']:.4f}</small></div></div>
    <div class="metric"><div class="k">Sessions below -2</div>
      <div class="v">{below}<small> last cross {cross}</small></div></div>
  </div>
  <div class="sparkwrap">
    <div class="k">Z-score &middot; last {len(b.get('history') or [])} sessions &middot; dashed red = -2 &middot; as of {html.escape(str(b.get('asof', '')))}</div>
    {credit_spark(b.get('history') or [], threshold=b.get('threshold', -2.0))}
  </div>
  <p class="sub note">High yield vs Treasuries of similar duration. Falling z = credit
    underperforming = rising default-risk pricing. Information only, not a trade gate.</p>
</section>"""


def card(row, hist, has_chart, bars="", live=None, levels="", closing=None):
    sym = row["symbol"]
    spot = float(row["spot"])
    pos = sg.regime(spot, row.get("flip"), str(row["regime"]))[0] == "positive"
    badge = "above the flip &middot; positive gamma" if pos else "below the flip &middot; negative gamma"
    net_bn = float(row["net_gex_full"]) / 1e9

    flip = row.get("flip", "")
    flip_pct = row.get("flip_pct_vs_spot", "")
    try:
        flip_s = f"{float(flip):,.2f}"
        fp = float(flip_pct)
        flip_sub = f"<small> {fp:+.2%} vs spot</small>"
        near = abs(fp) < 0.005
    except (TypeError, ValueError):
        flip_s, flip_sub, near = "&mdash;", "", False

    h = hist[hist["symbol"] == sym].tail(TRAIL)
    spark = sparkline(pd.to_numeric(h["flip_pct_vs_spot"], errors="coerce").tolist())

    rows = ""
    for _, r in h.tail(7)[::-1].iterrows():
        # session_date, not feed_date: feed_date is the day the file was
        # FETCHED, which is one day ahead of the session it describes.
        _sess = r.get("session_date") or r.get("feed_date")
        rows += (f"<tr><td>{html.escape(str(_sess))}</td>"
                 f"<td>{fmt(r['spot'])}</td><td>{fmt(r['flip'])}</td>"
                 f"<td>{fmt(float(r['net_gex_full'])/1e9)}</td>"
                 f"<td>{html.escape(str(r['regime']))}</td></tr>")

    coil = ("<div class='coil'>"
            "<svg width='13' height='13' viewBox='0 0 16 16' aria-hidden='true'>"
            "<circle cx='8' cy='8' r='7' fill='none' stroke='currentColor' "
            "stroke-width='1.5'/><path d='M8 4.5v4.2M8 11.2v.6' "
            "stroke='currentColor' stroke-width='1.5' stroke-linecap='round'/>"
            "</svg><span>Spot is within 0.5% of the flip &mdash; regime "
            "boundary, expect chop.</span></div>") if near else ""

    bars_html = bars or ""
    intraday_html = intraday_block(sym, {sym: closing["box"]} if closing else live or {},
                                   spot, bool(closing))

    chart = ""
    if has_chart:
        chart = (f"<details><summary>Chart</summary><div class='chartbox'>"
                 f"<img src='charts/{sym}.png' alt='{sym} gamma exposure by strike' "
                 f"loading='lazy'></div></details>")

    return f"""
<section class="card">
  <div class="card-top">
    <div><span class="sym">{sym}</span>
      <span class="spot">&nbsp;{fmt(spot)}</span></div>
    <span class="badge {'pos' if pos else 'neg'}">{badge}</span>
  </div>
  <div class="grid">
    <div class="metric"><div class="k">Gamma flip</div>
      <div class="v">{flip_s}{flip_sub}</div></div>
    <div class="metric"><div class="k">Net GEX</div>
      <div class="v">{net_bn:,.2f}<small> $Bn / 1%</small></div></div>
    <div class="metric"><div class="k">Call wall</div>
      <div class="v">{fmt(row.get('call_wall'))}</div></div>
    <div class="metric"><div class="k">Put wall</div>
      <div class="v">{fmt(row.get('put_wall'))}</div></div>
  </div>
  {coil}
  {intraday_html}
  {levels}
  {bars_html}
  <div class="sparkwrap">
    <div class="k">Flip distance from spot &middot; last {len(h)} obs</div>
    {spark}
  </div>
  <details><summary>Recent history</summary>
    <table><thead><tr><th>Session</th><th>Spot</th><th>Flip</th>
      <th>Net GEX $Bn</th><th>Regime</th></tr></thead>
      <tbody>{rows}</tbody></table>
  </details>
  {chart}
</section>"""


def build(histdir, docsdir, charts=True):
    metrics = load_metrics(histdir)
    os.makedirs(docsdir, exist_ok=True)
    built = et_label(datetime.now(timezone.utc))

    if metrics.empty:
        body = ("<div class='empty'>No captures yet. The dashboard fills in "
                "after the first successful run.</div>")
        feed = session = "&mdash;"
    else:
        feed = html.escape(str(metrics["feed_ts"].iloc[-1]))
        # The session the settled book describes -- what a reader actually
        # needs. feed_ts is the fetch time and is a full session later.
        session = html.escape(str(metrics["session_date"].iloc[-1])
                              if "session_date" in metrics.columns
                              else metrics["feed_date"].iloc[-1])
        body = ""
        try:
            body += credit_card(cs.credit_block(docsdir))
        except Exception as e:                      # pragma: no cover
            print(f"credit stress card failed -- {e}")
        live = latest_intraday(histdir)
        order = [s for s in SYMBOL_ORDER if s in set(metrics["symbol"])]
        order += [s for s in sorted(set(metrics["symbol"])) if s not in SYMBOL_ORDER]
        for sym in order:
            sub = metrics[metrics["symbol"] == sym]
            row = sub.iloc[-1]
            ok, bars, lv, L = False, "", "", None
            try:
                L = sr.levels(histdir, metrics, sym,
                              BIN_SIZE.get(sym, DEFAULT_BIN), row)
                lv = sr_block(L)
            except Exception as e:
                print(f"{sym}: levels failed -- {e}")
            close_v = None
            try:
                close_v = closing_view(histdir, sym, live.get(sym), str(row.get("session_date", "")))
                if close_v is not None:
                    v = close_v["bars"]
                    bars = strike_bars(sym, v["calls"], v["puts"], v["spot"], v["call_wall"],
                                       v["put_wall"], v["flip"], band=close_v["band"],
                                       title=f"Gamma by strike &middot; {close_v['day']:%a %b} "
                                             f"{close_v['day'].day} close",
                                       note=close_v["note"])
            except Exception as e:
                close_v, bars = None, ""
                print(f"{sym}: closing view failed, chart stays on the settled book -- {e}")
            raw = latest_raw(histdir, sym)
            if raw is not None:
                try:
                    v = None if close_v is not None else strike_view(raw, row)
                    if v is not None:
                        bars = strike_bars(sym, v["calls"], v["puts"], v["spot"],
                                           v["call_wall"], v["put_wall"], v["flip"],
                                           band=(L["lo"], L["hi"]) if L else None)
                except Exception as e:
                    print(f"{sym}: bars failed -- {e}")
                if charts:
                    try:
                        ok = render_chart(raw, row,
                                          os.path.join(docsdir, "charts", f"{sym}.png"))
                    except Exception as e:
                        print(f"{sym}: chart failed -- {e}")
            body += card(row, metrics, ok, bars, live, lv, close_v)

    page = f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="light dark">
<meta name="apple-mobile-web-app-capable" content="yes">
<title>GEX background data</title>
<style>{CSS}</style>
<script>
function gbToggle(btn){{
  var w = btn.closest('.gbwrap');
  var toNet = w.getAttribute('data-show') === 'split';
  w.setAttribute('data-show', toNet ? 'net' : 'split');
  btn.textContent = toNet ? 'split' : 'net';
}}
</script>
</head><body>
<div class="wrap">
  <header>
    <h1>GEX background data</h1>
    <p class="sub"><a href="index.html" style="color:var(--ink-2)">&larr; Market report</a></p>
    <p class="sub note"><b>Kept for the record, not for decisions.</b> Tested on Sep&ndash;Dec 2026: walls and A&ndash;D level grades held no more often than random levels, and the regime did not predict mean reversion.</p>
    <p class="sub">Session <b>{session}</b> &middot; settled open interest &middot; built {built}</p>
    <p class="sub note">Settled OI is always one session behind: a session&rsquo;s book settles the next morning. Each card also shows the last intraday capture. After a close, the chart uses the closing capture until that book settles.</p>
    <p class="sub"><a href="sector.html" style="color:var(--ink-2)">Sector candidates (background) &rarr;</a></p>
  </header>
  {body}
  <footer>
    <b>Dates are session dates.</b> A file fetched on the 5th carries the
    4th session's settled open interest, and is shown as the 4th.<br>
    <b>Open interest settles overnight</b>, so this is prior-close
    positioning, not live. Chains come from Schwab.<br>
    <b>Dealers assumed long calls, short puts</b> &mdash; the standard public
    convention, not a measurement of real positioning.<br>
    <b>Walls ignore strikes within 0.4% of spot.</b> Gamma peaks at the money,
    so without that exclusion the "wall" is just the ATM strike.<br>
    <b>Support &amp; resistance</b> lists option concentrations inside
    &plusmn;1&sigma;, where &sigma; = spot &times; ATM IV30 &times;
    &radic;(30/365), from the settled chain. <b>Density</b> (0&ndash;1) =
    0.6&times;&radic;(net gamma &divide; largest bin within &plusmn;10%) +
    0.4&times;&radic;(open interest &divide; largest), so the bigger wall
    scores near 1 and a round-number OI pile still registers.
    <b>Persistence</b> uses the Sector Monitor&rsquo;s wall-strength rules
    over the last ten sessions: a session counts as held when a bin within one
    strike of the level was a top-quartile concentration with the same gamma
    sign; <b>strong</b> = held 80%+ of weighted sessions or 6+ in a row,
    <b>steady</b> = 50%+ or 3+, <b>shifting</b> = less, <b>fresh</b> = not a
    level last session, <b>new</b> = under three sessions of history.
    Sessions before a monthly expiration count half, before a quarterly a
    quarter. <b>Grade</b> = 50&times;persistence + 50&times;density, cut at the
    Sector Monitor&rsquo;s 75 / 60 / 45: A strong, B solid, C moderate,
    D weak (no history caps at B). &ldquo;d&rdquo; is distance in daily moves
    (IV30&divide;16). Levels are prior-close positioning, like the walls.<br>
    <b>Chart panels use different gamma sources</b> &mdash; bars from the chain's
    reported gamma, the profile from Black-Scholes with IV held fixed. The
    flip location is robust; the profile's magnitudes are not comparable to
    the bars.
  </footer>
</div>
</body></html>"""

    out = os.path.join(docsdir, "background.html")
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(page)
    print(f"dashboard -> {out}  ({len(page)/1024:.1f} KB, "
          f"{0 if metrics.empty else len(metrics)} metric rows)")
    return out


def main():
    p = argparse.ArgumentParser(description="Build the GEX dashboard page.")
    here = os.path.dirname(os.path.abspath(__file__))
    p.add_argument("--histdir", default=os.path.join(here, "history"))
    p.add_argument("--docsdir", default=os.path.join(here, "docs"))
    p.add_argument("--no-charts", action="store_true")
    a = p.parse_args()
    build(a.histdir, a.docsdir, charts=not a.no_charts)

def _json_finite(value):
    """Recursively replace non-finite floats with None, for valid JSON."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _json_finite(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_finite(v) for v in value]
    return value


def levels_block(L):
    """sr.levels() -> the JSON the feed publishes: nearest first, per side."""
    def lv(x):
        return {"strike": round(float(x["strike"]), 4), "grade": x["grade"],
                "label": x["label"], "strength": x.get("strength"),
                "wall": x.get("wall") or None, "score": x["score"],
                "dist_pct": round(float(x["dist"]) * 100, 2),
                "sigma": round(float(x["sig"]), 2)}
    return {"session": str(L["session"]), "spot": round(float(L["spot"]), 4),
            "band_lo": round(float(L["lo"]), 4), "band_hi": round(float(L["hi"]), 4),
            "atm_iv": round(float(L["iv"]), 4), "sessions_used": int(L["n_sessions"]),
            "support": [lv(x) for x in L["support"]],
            "resistance": [lv(x) for x in L["resistance"]]}


def build_latest_json(histdir, docsdir):
    """
    Build lightweight JSON feed for the trading agent.
    """

    metrics_file = os.path.join(
        histdir,
        "daily_metrics.csv"
    )

    if not os.path.exists(metrics_file):
        print("latest.json skipped - daily_metrics.csv not found")
        return

    df = pd.read_csv(metrics_file)

    if df.empty:
        print("latest.json skipped - no rows")
        return

    latest = (
        df.sort_values("feed_ts")
        .groupby("symbol")
        .tail(1)
    )

    # generated_utc must describe the DATA, not the moment this file was
    # written. It used to be datetime.now(), so a feed whose captures had all
    # failed still advertised itself as current: the old intraday job died
    # 2026-11-20 and kept committing every 15 min with a fresh timestamp, and
    # gex-trading-agent's is_stale (age vs generated_utc) therefore never
    # fired -- three-day-old gamma read as live on the phone. The newest
    # quote time actually represented in the file is the honest answer.
    def _feed_ts_utc(value):
        # feed_ts may carry a source prefix: "schwab:2026-11-21T10:37:40+00:00"
        text = str(value)
        if text[:4].isdigit() is False and ":" in text:
            text = text.split(":", 1)[1]
        return pd.to_datetime(text, utc=True, errors="coerce")

    _data_ts = latest["feed_ts"].map(_feed_ts_utc).dropna()
    _published = datetime.now(timezone.utc).isoformat()

    output = {
        # Newest quote time in this file. None only if no row parsed.
        "generated_utc":
            _data_ts.max().isoformat() if len(_data_ts) else None,

        # When the file itself was written -- what generated_utc used to
        # report. Kept so a publish can still be traced.
        "published_utc":
            _published,
    }

    # Market-wide stress read for the calendar gate: VIX9D above VIX.
    stress = False
    try:
        _vix = vm.vix_block(histdir)
        stress = bool(_vix and str(_vix.get("term_state") or "").startswith("backwardation"))
    except Exception as ex:                         # pragma: no cover
        print(f"latest.json: stress read skipped ({ex})")

    for _, row in latest.iterrows():

        output[str(row["symbol"])] = {

            "spot":
                float(row["spot"]),

            "flip":
                float(row["flip"]),

            "call_wall":
                float(row["call_wall"]),

            "put_wall":
                float(row["put_wall"]),

            "regime":
                str(row["regime"]),

            "net_gex_full":
                float(row["net_gex_full"]),

            "flip_pct_vs_spot":
                float(row["flip_pct_vs_spot"])
        }

        # One regime rule everywhere: price against the flip (settled_gamma.py).
        side, near = sg.regime(row["spot"], row["flip"], str(row["regime"]))
        output[str(row["symbol"])].update({"regime": side, "near_flip": near})

        # Additive vol fields (vol_metrics.py). A failure here must never
        # cost the agent its walls and flip, so it is contained per symbol.
        sym = str(row["symbol"])
        session = str(row.get("session_date", ""))
        try:
            own_raw = raw_for_session(histdir, sym, session)
        except Exception as ex:                     # pragma: no cover
            own_raw = None
            print(f"latest.json: {sym} chain for {session} unreadable ({ex})")
        # Vol, surface and flows below fall back to the newest stored book when
        # this session has none; say so rather than let it pass as current.
        output[sym]["chain_is_session"] = own_raw is not None
        if own_raw is None:
            print(f"latest.json: {sym} has no stored chain for {session} -- "
                  f"flow intensity and sign model skipped, vol fields use an older book")
        # Net GEX at the row's own price. The daily SPX row carries the feed's
        # gamma, struck at a different price; the stored figure is kept beside it.
        try:
            if own_raw is not None:
                net = sg.net_gex(own_raw, row["spot"])
                if net is not None:
                    output[sym]["net_gex_feed"] = float(row["net_gex_full"])
                    output[sym]["net_gex_full"] = net
        except Exception as ex:                     # pragma: no cover
            print(f"latest.json: net GEX left as stored for {sym} ({ex})")
        try:
            raw = latest_raw(histdir, sym)
            if raw is not None:
                output[sym]["vol"] = vm.symbol_vol_block(histdir, raw, row, df)
        except Exception as ex:                     # pragma: no cover
            print(f"latest.json: vol block skipped for {sym} ({ex})")

        # Term structure across expirations (vol_surface.py), same containment.
        try:
            raw = latest_raw(histdir, sym)
            if raw is not None:
                surface = vm.symbol_surface_block(raw, row, stress=stress)
                if surface is not None:
                    output[sym]["surface"] = surface
        except Exception as ex:                     # pragma: no cover
            print(f"latest.json: surface block skipped for {sym} ({ex})")

        # Dealer vanna / charm flows (dealer_flows.py), same containment.
        try:
            raw = latest_raw(histdir, sym)
            if raw is not None:
                output[sym]["flows"] = dfl.flows_block(
                    histdir, raw, sym, str(row.get("session_date", "")))
        except Exception as ex:                     # pragma: no cover
            print(f"latest.json: flows block skipped for {sym} ({ex})")

        # Flow intensity: today's vanna/charm flows ranked against their own
        # history (flow_intensity.py), 0-100 and A-F. Information only.
        try:
            raw = own_raw
            if raw is not None:
                intensity = fi.block(histdir, raw, sym, str(row.get("session_date", "")), df)
                if intensity is not None:
                    output[sym]["flow_intensity"] = intensity
        except Exception as ex:                     # pragma: no cover
            print(f"latest.json: flow intensity skipped for {sym} ({ex})")

        # Sign model: the same chain read with dealer signs estimated from net
        # buying pressure (dealer_sign.py) instead of the +1 call / -1 put
        # convention. The gap between the two flips measures how much of the
        # regime call rests on that convention. Information only.
        try:
            raw = own_raw if ds is not None else None
            if raw is not None:
                sign_model = ds.block(
                    histdir, raw, sym, str(row.get("session_date", "")), df)
                if sign_model is not None:
                    output[sym]["sign_model"] = sign_model
        except Exception as ex:                     # pragma: no cover
            print(f"latest.json: sign model skipped for {sym} ({ex})")

    # Live positioning from intraday_state.csv. The symbol blocks above are the
    # SETTLED read (daily_metrics.csv, prior session's OI, built ~07:00 ET), and
    # until this block existed they were the only thing in the feed: the
    # intraday job rebuilt latest.json every 15 min but never put intraday data
    # in it. Every consumer reading spot/flip/regime therefore got the prior
    # session's close all day -- on 2026-11-27 the feed said QQQ 633.93,
    # flip 647.71, NEGATIVE while the 14:21 ET capture had 650.05, 648.63,
    # POSITIVE. The dashboard page already showed both (intraday_block); the
    # agent feed did not. Additive: settled fields are unchanged.
    try:
        live_rows = latest_intraday(histdir)
    except Exception as ex:                         # pragma: no cover
        live_rows = {}
        print(f"latest.json: live block skipped ({ex})")
    _live_ts = []
    for sym, r in (live_rows or {}).items():
        sym = str(sym)
        if not isinstance(output.get(sym), dict):
            continue
        try:
            cap = pd.to_datetime(r["capture_ts"], utc=True)
            settled_ts = _data_ts.get(
                latest.index[latest["symbol"] == sym][0]) if (latest["symbol"] == sym).any() else None
            # A capture older than the settled build adds nothing and would
            # read as newer than it is; leave it out.
            if settled_ts is not None and pd.notna(settled_ts) and cap <= settled_ts:
                continue

            def _f(key):
                v = r.get(key)
                try:
                    v = float(v)
                except (TypeError, ValueError):
                    return None
                return v if np.isfinite(v) else None

            output[sym]["live"] = {
                "capture_ts": cap.isoformat(),
                "feed_ts": str(r.get("feed_ts")),
                "spot": _f("spot"),
                "flip": _f("flip"),
                "call_wall": _f("call_wall"),
                "put_wall": _f("put_wall"),
                "regime": sg.regime(_f("spot"), _f("flip"), str(r.get("regime")))[0],
                "near_flip": sg.regime(_f("spot"), _f("flip"))[1],
                "net_gex_window": _f("net_gex_window"),
                "flip_pct_vs_spot": _f("flip_pct_vs_spot"),
                "atm_iv_30": _f("atm_iv_30"),
                "rr25": _f("rr25"),
                "skew_state": None if pd.isna(r.get("skew_state")) else str(r.get("skew_state")),
            }
            _live_ts.append(cap)
        except Exception as ex:                     # pragma: no cover
            print(f"latest.json: live block skipped for {sym} ({ex})")
    # Newest intraday capture in the file; null when no live block was added
    # (overnight, weekends, or the intraday job is down -- compare its age).
    output["live_utc"] = max(_live_ts).isoformat() if _live_ts else None

    # Graded support / resistance inside +/-1 sigma (support_resistance.py) --
    # the same levels the GEX Monitor cards show, published for the app and
    # the agents. Same containment: a failure costs only this block.
    try:
        _sr_metrics = load_metrics(histdir)
    except Exception as ex:                         # pragma: no cover
        _sr_metrics = None
        print(f"latest.json: levels skipped ({ex})")
    if _sr_metrics is not None and not _sr_metrics.empty:
        for sym in [k for k, v in output.items() if isinstance(v, dict) and k != "market"]:
            try:
                sub = _sr_metrics[_sr_metrics["symbol"] == sym]
                if sub.empty:
                    continue
                L = sr.levels(histdir, _sr_metrics, sym,
                              BIN_SIZE.get(sym, DEFAULT_BIN), sub.iloc[-1])
                if L:
                    output[sym]["levels"] = levels_block(L)
            except Exception as ex:                 # pragma: no cover
                print(f"latest.json: levels skipped for {sym} ({ex})")

    try:
        mkt = fi.composite({s: (output.get(s) or {}).get("flow_intensity") for s in fi.COMPOSITE})
        if mkt is not None:
            output.setdefault("market", {})["flow_intensity"] = mkt
    except Exception as ex:                         # pragma: no cover
        print(f"latest.json: market flow intensity skipped ({ex})")

    try:
        vix = vm.vix_block(histdir)
        if vix is not None:
            output.setdefault("market", {})["vix"] = vix
    except Exception as ex:                         # pragma: no cover
        print(f"latest.json: vix block skipped ({ex})")

    # Long-dated vol vs its own history (VIX3M / VIX6M / VIX1Y).
    try:
        long_vol = vm.long_vol_block(docsdir)
        if long_vol is not None:
            output.setdefault("market", {})["long_vol"] = long_vol
    except Exception as ex:                         # pragma: no cover
        print(f"latest.json: long-vol block skipped ({ex})")

    # Credit stress: HYG/IEF ratio z-score vs its 60-session mean.
    try:
        credit = cs.credit_block(docsdir)
        if credit is not None:
            output.setdefault("market", {})["credit_stress"] = credit
    except Exception as ex:                         # pragma: no cover
        print(f"latest.json: credit stress skipped ({ex})")

    # Price-based warning signs (market_risk.py), same containment.
    try:
        output.setdefault("market", {})["risk"] = mr.risk_block(docsdir)
    except Exception as ex:                         # pragma: no cover
        print(f"latest.json: market risk skipped ({ex})")

    # Stocks above their moving averages; needs the EMF member files on the PC.
    try:
        import stock_breadth
        sb = stock_breadth.breadth_block(docsdir)
        if sb:
            output.setdefault("market", {})["stock_breadth"] = sb
    except Exception as ex:                         # pragma: no cover
        print(f"latest.json: stock breadth skipped ({ex})")

    outfile = os.path.join(
        docsdir,
        "latest.json"
    )

    with open(
        outfile,
        "w",
        encoding="utf-8"
    ) as fh:

        # NaN/Infinity are NOT valid JSON. Python emits them as bare tokens and
        # its own json.loads accepts them back, so this file looked healthy from
        # every Python consumer while being unparseable to everything else --
        # Dart's jsonDecode threw on "flip":NaN and took the phone app's Market
        # tab down on 2026-11-23. The API layer sanitizes on the way out
        # (_json_safe in api_response_v1.py), but the published feed is read
        # directly by other things too, so it must be valid at the source.
        # allow_nan=False would raise instead; null is what a number that could
        # not be computed should look like.
        json.dump(
            _json_finite(output),
            fh,
            indent=2
        )

    print(f"agent feed -> {outfile}")

    # The market report is built from the feed just written, here rather than in
    # main(), so any script that refreshes the feed refreshes the report too. A
    # failure must not cost the agents their feed: the last good page stays up
    # and marks itself expired.
    try:
        import build_report
        build_report.build(histdir, docsdir)
    except Exception as ex:
        print(f"REPORT NOT REBUILT -- {type(ex).__name__}: {ex}")


def main():

    p = argparse.ArgumentParser(
        description="Build the GEX dashboard page."
    )

    here = os.path.dirname(
        os.path.abspath(__file__)
    )

    p.add_argument(
        "--histdir",
        default=os.path.join(
            here,
            "history"
        )
    )

    p.add_argument(
        "--docsdir",
        default=os.path.join(
            here,
            "docs"
        )
    )

    p.add_argument(
        "--no-charts",
        action="store_true"
    )

    a = p.parse_args()

    build(
        a.histdir,
        a.docsdir,
        charts=not a.no_charts
    )

    build_latest_json(
        a.histdir,
        a.docsdir
    )


if __name__ == "__main__":
    main()
