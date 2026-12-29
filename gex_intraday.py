#!/usr/bin/env python3
"""
Intraday GEX / flow capture.

Companion to gex_capture.py, NOT a replacement. The two capture different
things because the feed carries different information on different clocks:

    gex_capture.py   once daily, after OCC settlement lands
                     -> POSITIONING. Settled open interest, full chain, raw.

    gex_intraday.py  every ~15 min during RTH
                     -> FLOW. Volume accumulating through the session, plus
                        the state vector (flip, walls, skew, ATM IV, term).

Open interest does not move until the next settlement, so re-capturing full
chains intraday adds nothing to positioning -- that is the reasoning already
in gex_capture.py's docstring, and it is why this script stores a SLIM,
WINDOWED snapshot rather than another copy of the chain.

Three things this gets right that a naive intraday run of gex_capture.py
does not:

 1. Snapshots do not overwrite each other. gex_capture.py writes to
    history/raw/<feed-date>/<SYM>.parquet -- a path derived from the DATE
    only -- so running it every 15 minutes leaves exactly one surviving
    snapshot per day and makes volume deltas impossible to reconstruct.
    This writes one file per feed timestamp.

 2. Unchanged bars are skipped, on TWO tests. A feed does not always
    refresh on our cadence. Capturing it again would create a phantom bar
    with zero volume delta and a real elapsed time, which reads as "flow
    stopped" when nothing happened at all. The obvious guard is the feed
    timestamp -- but the feed also republishes itself with a FRESH timestamp
    and identical content, so the timestamp guard alone is not enough. Spot
    and net GEX are compared against the last row as well; see same_values().

 3. Elapsed time is recorded per snapshot. GitHub Actions cron drifts and
    occasionally skips runs entirely, so bars are NOT evenly spaced. Any
    flow measure built on this must normalise by elapsed minutes rather
    than assume a 15-minute bar.

 4. A chain with no Greeks in it is RETRIED, then REFUSED -- never stored.
    The old delayed feed served a structurally valid payload with every gamma
    and every IV zeroed on the first post-open cycle, most days; every metric downstream
    then degrades silently into a normal-looking row (net GEX exactly 0,
    flip pinned to the search grid's floor, both walls on one strike).
    See check_chain_integrity() and fetch_valid_chain().

WHAT THIS SCRIPT REFUSES TO DO
    Guards, all the same principle -- write nothing rather than write something
    wrong, because a wrong row is indistinguishable from a right one once it is
    on disk and the agent reading it downstream has no way to tell:

      unchanged feed        -> skip     (nothing happened)
      unchanged content     -> skip     (nothing happened, feed republished)
      Greeks missing        -> retry, then REFUSE (write nothing at all)

    Severity on that last one is by SCOPE, not by occurrence. A couple of
    symbols refused at the post-open rollover is the known daily condition:
    logged, counted, not an alarm. EVERY symbol refused means the feed is
    unusable, and that exits non-zero.

    The distinction matters more than it looks. An earlier version failed the
    run on any refusal, which -- once the condition turned out to be daily --
    would have painted the workflow red every single day, and a signal that is
    always on is not a signal. Same lesson already learned the hard way with
    _RADER_NEEDS_ATTENTION.txt.

VIX CAPTURE
    Same 15-minute cycle also records the VIX complex into its own file
    (history/vix_state.csv). Source, in order (vix_source says which):
      tastytrade  tastytrade_vix.py (PC-only, tastytrade DXLink): VIX, VIX9D,
                  VIX3M, VVIX and the front two /VX futures. The preferred
                  source (Eugenio, 2026-11-25).
      yahoo       index_history: VIX and VIX9D only, no futures. Used when
                  the tastytrade module is absent or its snapshot fails.
    The 20-day change reads the VIX daily history from index_history
    (tastytrade daily candles first, Yahoo as the fallback).

    DEDUPE HERE IS CONTENT-ONLY. That is a simplification rather than a fix --
    an earlier note in this file claimed the quotes endpoint's last_trade_time
    never advances intraday, and that was simply wrong; see the corrected
    history in capture_vix().

    The two legs DO refresh independently, and that one is real: on 2026-09-11
    the 13:12 UTC row had VIX down 10.1% with vix9d_chg_1d_pct exactly 0.0,
    which read as backwardation, spread +1.67. An hour later, with both legs
    live, the same pair read contango, spread -1.43 -- a full sign flip caused
    by nothing but which file had refreshed. term_state is therefore suppressed
    to "unreliable(vix9d-stale)" in that situation; see term_structure_state().

    True VX futures term structure IS recorded when tastytrade supplies it:
    vx1/vx2 (front two monthly /VX, two-sided mid where quoted), their slope
    vx_slope_1_2 = vx2 - vx1, vx_term_state, and vx1_basis = vx1 - VIX.
    term_state itself stays the VIX9D-vs-VIX reading below, so every reader
    of it keeps its meaning; the futures curve sits beside it.
    VIX9D vs VIX30 is used as the term-structure proxy instead: it answers
    the same shape question (short-dated vol richer or cheaper than 30-day)
    without needing futures settlements. It is a substitute, not the real
    thing, and is labelled as such in the output.

    The 20d change is computed fresh each run from the full VIX daily
    history rather than stored -- keeping decades of daily closes in a git
    repo just to read the last 20 rows would be exactly the kind of unbounded
    growth gex_intraday.py's slim-snapshot design exists to avoid. Only the
    derived scalar is written to disk.

REALIZED VOL CAPTURE
    WHY THIS EXISTS
        The state vector carries ATM IV but had no realized vol to price it
        against, so every "is vol rich or cheap" question -- the vol axis of
        the decision table, and the whole edge/mispricing scan -- had to stop
        and ask a human for an HV20 number off a broker screen. That works,
        but it is manual, it is unrepeatable, and it cannot be backtested.

        The blocker was never the data: free daily closes exist. Earlier
        attempts failed because they went through a fetch-and-summarise path
        that silently truncated a multi-decade file. Fetch the series with an
        ordinary HTTP client and parse it deterministically and the problem
        disappears -- which is exactly how the VIX 20d change above works.

    SOURCE
        Daily closes come from index_history: tastytrade daily candles
        (regular hours) first, Yahoo as the fallback. Since 2026-11-25 every
        symbol reads its OWN series -- SPY its own closes, not the S&P 500 --
        so rv_proxy is False throughout; tastytrade carries all nine GEX
        symbols. (Before that, Yahoo-era mapping: SPY -> SPX, IWM -> RUT, and
        no row at all for QQQ or the sector ETFs.) rv_source still names the
        series used, so the column stays honest if a proxy ever returns.

    CADENCE
        Realized vol changes once a day, at the close; the capture runs every
        15 minutes. So this fetches at most ONCE PER SYMBOL PER UTC DAY, on
        the first cycle of the day, and skips without touching the network
        afterwards. A row is written on every such first cycle even when
        rv_asof_date has not advanced (a holiday, or the source not having
        posted yet): the alternative -- skip and retry -- re-fetches the series
        every 15 minutes all day on exactly the days the data is not there.
        rv_asof_date states what the numbers are actually through, so a
        repeated as-of date is visible rather than hidden.

    NOTE ON HV: annualised with 252 trading days, sample stdev of log returns.
    Broker platforms differ slightly in lookback and annualisation convention,
    so expect the same neighbourhood as a ThinkOrSwim "Hist. Vol." reading,
    not an identical decimal.

Layout:
    history/
      intraday/<feed-date>/<SYMBOL>__<HHMMSS>.parquet   slim snapshots
      intraday_state.csv                                append-only state vector
      vix_state.csv                                     append-only VIX/VIX9D
      realized_vol.csv                                  append-only HV + skew
      intraday.log

Usage:
    python gex_intraday.py                    # SPX SPY QQQ IWM + VIX + realized vol
    python gex_intraday.py --symbols SPX QQQ
    python gex_intraday.py --no-vix            # skip the VIX capture
    python gex_intraday.py --no-rv             # skip the realized-vol capture
    python gex_intraday.py --dry-run
"""

import argparse
import os
import re
import sys
import time
import traceback
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd

import gamma_exposure as gx
import index_history as ixh
import market_calendar as cal

# Bump when the slim schema or the state-vector definitions change.
SCHEMA_VERSION = 1


class StaleFeedError(Exception):
    """The chain is far older than the moment we asked for it."""


class ChainIntegrityError(Exception):
    """The payload parsed cleanly but carries no usable Greeks.

    Raised instead of returning a skip, because this is a FAILURE and the run
    summary must say so. A skip means "nothing changed"; this means "the feed
    lied and we refused it" -- collapsing the two would hide the fault in a
    number that normally reads zero.
    """

# Keep in step with gex_capture.DEFAULT_SYMBOLS. GLD and TLT added 2026-10-08,
# SMH and XLF 2026-10-15, XLK 2026-10-16; since 2026-11-25 all of them have their own
# entry in RV_HISTORY below.
DEFAULT_SYMBOLS = ["SPX", "SPY", "QQQ", "IWM", "XLK", "SMH", "XLF", "GLD", "TLT"]

# OCC symbol: root + YYMMDD + C/P + strike * 1000, zero padded to 8.
OPT_RE = re.compile(r"^(?P<root>[A-Z]+)(?P<ymd>\d{6})(?P<cp>[CP])(?P<strike>\d{8})$")

# Slim snapshot schema. Deliberately keeps bid/ask, which parse_chain in
# gamma_exposure.py drops -- without a quote at snapshot time there is no
# way to ever improve on a pure volume proxy for trade side.
SNAPSHOT_COLUMNS = [
    "symbol", "feed_ts", "capture_ts", "elapsed_s", "spot",
    "expiry", "strike", "type", "volume", "oi",
    "bid", "ask", "iv", "delta", "gamma",
]

STATE_COLUMNS = [
    "feed_ts", "feed_date", "capture_ts", "elapsed_s", "symbol", "spot",
    "contracts_kept", "net_gex_window", "flip", "flip_pct_vs_spot",
    "call_wall", "put_wall", "regime",
    "atm_iv_30", "atm_iv_60", "term_slope", "rr25", "skew_state",
    "session_call_volume", "session_put_volume", "session_pc_volume",
    "dte_window", "strike_window", "schema_version",
]

# ---- VIX capture ----------------------------------------------------------
# Index quotes and daily history come from index_history (Yahoo). History is
# read fresh each run and never stored; see the VIX CAPTURE docstring section.
_PULL_CACHE: dict = {}

VIX_COLUMNS = [
    "feed_ts", "feed_date", "capture_ts", "elapsed_s",
    "vix", "vix_chg_1d_pct", "vix_20d_change_pct", "vix_20d_high",
    "vix9d", "vix9d_chg_1d_pct",
    "term_spread_9d_vs_30d", "term_state",
    "schema_version",
    # Added 2026-11-25 with the tastytrade source. Appended after
    # schema_version so older rows simply read blank in these columns.
    "vix_source", "vix3m", "vvix",
    "vx1_symbol", "vx1_expiry", "vx1", "vx2_symbol", "vx2_expiry", "vx2",
    "vx_slope_1_2", "vx_term_state", "vx1_basis",
]

# ---- realized vol ---------------------------------------------------------
# Trading days per year, for annualising. 252 is the convention the decision
# table's RICH/CHEAP axis assumes when it compares ATM IV against HV.
TRADING_DAYS = 252

# symbol -> (index_history series to read, is_proxy). Each symbol reads its own
# series (tastytrade, Yahoo fallback); see the REALIZED VOL CAPTURE docstring.
RV_HISTORY = {sym: (sym, False) for sym in
              ("SPX", "SPY", "QQQ", "IWM", "XLK", "SMH", "XLF", "GLD", "TLT", "VIX")}

# Lookback for the asymmetry block. 60 sessions is long enough to hold a usable
# number of down days while still describing the current regime rather than
# last year's.
RV_ASYM_LOOKBACK = 60
RV_MIN_PER_SIDE = 5

RV_COLUMNS = [
    "symbol", "capture_ts", "rv_asof_date", "rv_source", "rv_proxy",
    "hv10", "hv20", "hv60",
    "rv_down_up_ratio_60", "rv_tail_ratio_60", "rv_skew_60",
    "n_closes", "schema_version",
]


def log(path, msg):
    line = f"{datetime.now(timezone.utc).isoformat(timespec='seconds')}  {msg}"
    print(line)
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")


# --------------------------------------------------------------------------
# parsing


def parse_chain_full(payload):
    """Like gx.parse_chain but keeps bid/ask.

    Returns (df, spot, feed_ts). Raw quotes are preserved because the flow
    methodology is expected to change -- the repo's own principle is that
    derived numbers are a cache and raw inputs are not recoverable later.
    """
    data = payload.get("data", {})
    spot = data.get("current_price") or data.get("close")
    if not spot:
        sys.exit("No spot price in the chain payload.")

    feed_ts = payload.get("timestamp", "unknown")
    rows = []
    for o in data.get("options", []):
        m = OPT_RE.match(o.get("option", "") or "")
        if not m:
            continue
        ymd = m.group("ymd")
        try:
            expiry = cal.session_close_utc(
                date(2000 + int(ymd[0:2]), int(ymd[2:4]), int(ymd[4:6])))
        except ValueError:
            continue
        rows.append({
            "expiry": expiry,
            "strike": int(m.group("strike")) / 1000.0,
            "type": m.group("cp"),
            "oi": o.get("open_interest") or 0,
            "volume": o.get("volume") or 0,
            "bid": o.get("bid") or 0.0,
            "ask": o.get("ask") or 0.0,
            "iv": o.get("iv") or 0.0,
            "gamma": o.get("gamma") or 0.0,
            "delta": o.get("delta") or 0.0,
        })

    if not rows:
        sys.exit("Parsed zero contracts. Check the pull and the payload conversion.")

    df = pd.DataFrame(rows)
    now = datetime.now(timezone.utc)
    df["dte"] = (df["expiry"] - now).dt.total_seconds() / 86400.0
    # Options that expired today leave the gamma, not the day's volume: without
    # this the capture after the close loses most of the session's flow.
    gone = df[(df["expiry"].dt.date == now.date()) & (df["dte"] <= 0) & (df["volume"] > 0)]
    df = df[df["dte"] > 0].copy()
    if df.empty:
        sys.exit("Every contract in the feed has already expired.")
    df["T"] = df["dte"] / 365.0
    df.attrs["expired_today"] = list(zip(gone["type"], gone["strike"], gone["volume"]))
    # Traded contracts a merged SPX book leaves out (tastytrade_fallback.carry_volume).
    df.attrs["volume_elsewhere"] = [
        (cp, k, v, (cal.session_close_utc(date.fromisoformat(exp)) - now).total_seconds() / 86400.0)
        for exp, k, cp, v in data.get("volume_elsewhere") or []]
    return df, float(spot), feed_ts


# --------------------------------------------------------------------------
# dedupe / bar spacing


def last_snapshot(state_path, symbol):
    """The most recent row already on file for this symbol, or None.

    Returns feed_ts, capture_ts, spot and net_gex_window, because deduping on
    the timestamp alone is not enough -- see the content check in
    capture_symbol().
    """
    empty = {"feed_ts": None, "capture_ts": None, "spot": None, "net_gex": None}
    if not os.path.exists(state_path):
        return empty
    try:
        prior = pd.read_csv(
            state_path,
            usecols=["symbol", "feed_ts", "capture_ts", "spot", "net_gex_window"],
            dtype=str,
        )
    except Exception:
        return empty
    mine = prior[prior["symbol"] == symbol]
    if mine.empty:
        return empty
    row = mine.iloc[-1]
    return {
        "feed_ts": row["feed_ts"],
        "capture_ts": row["capture_ts"],
        "spot": row["spot"],
        "net_gex": row["net_gex_window"],
    }


def same_values(prev, spot, net_gex):
    """True when the feed has republished byte-identical numbers.

    Observed 2026-09-09: runs four minutes apart on a closed market returned
    DIFFERENT feed timestamps with IDENTICAL spot and net GEX. A timestamp-only
    guard lets those through and manufactures a bar with real elapsed time and
    zero flow -- the same phantom-bar failure the timestamp guard exists to
    prevent, arriving by a different door.

    Both fields must match. Spot alone would suppress a genuine repositioning
    at an unchanged print; net GEX alone would suppress a move that happens to
    leave the aggregate flat.
    """
    prior_spot, prior_gex = prev.get("spot"), prev.get("net_gex")
    if prior_spot in (None, "") or prior_gex in (None, ""):
        return False
    try:
        return (abs(float(prior_spot) - round(spot, 4)) < 1e-9 and
                abs(float(prior_gex) - round(net_gex, 2)) < 1e-6)
    except (TypeError, ValueError):
        return False


def greek_fill(chain):
    """(gamma fill, iv fill) -- share of contracts carrying a usable Greek."""
    if chain.empty:
        return 0.0, 0.0
    return float((chain["gamma"] != 0).mean()), float((chain["iv"] > 0).mean())


def check_feed_freshness(symbol, feed_ts, now, max_lag_s, max_skew_s):
    """Refuse a chain whose feed_ts is far behind the capture. Raises StaleFeedError.

    WHY THIS EXISTS
        2026-09-23 13:14:15: every symbol came back carrying a feed_ts from
        03:35-03:56 UTC -- between 9.3 and 9.6 HOURS stale. The payload was
        structurally perfect: Greeks populated, nonzero net gamma, flip not
        pinned, regime agreeing with sign, all four symbols present. Every
        existing guard passed it. The spot was Tuesday's close to the cent,
        so the row recorded Tuesday's gamma structure under a Wednesday
        timestamp, and the next capture did not land until 17:43 the
        following day -- roughly 28 hours reading a stale surface as current.

        Missing data announces itself. This did not.

    THRESHOLD
        Measured over the first 1,131 stored rows, capture-minus-feed runs a
        median of 39 seconds, p90 1.1 min, p99 5.6 min. Only five rows exceed
        30 min and four of those are the incident above. 15 minutes therefore
        sits ~2.7x above the p99 of normal operation and ~37x below the
        failure it is built to catch.

    CLOCK SKEW
        Two stored rows show feed_ts slightly AHEAD of capture_ts (to -1.4
        min): the feed's clock and the runner's disagree a little. A small
        negative lag is normal and must not be treated as an error; a large
        one means something is genuinely wrong with one of the two clocks.
    """
    try:
        feed = datetime.fromisoformat(str(feed_ts))
    except (TypeError, ValueError):
        # "unknown" or a schema change. Not evidence of staleness, so do not
        # refuse on it -- but say so loudly, because the guard is now blind.
        return None
    if feed.tzinfo is None:
        feed = feed.replace(tzinfo=timezone.utc)

    lag = (now - feed).total_seconds()
    if lag > max_lag_s:
        raise StaleFeedError(
            f"feed_ts {feed_ts} is {lag / 60:.1f} min behind the capture "
            f"(limit {max_lag_s / 60:.0f} min) -- serving a stale chain")
    if lag < -max_skew_s:
        raise StaleFeedError(
            f"feed_ts {feed_ts} is {-lag / 60:.1f} min AHEAD of the capture "
            f"-- clock skew beyond {max_skew_s / 60:.0f} min")
    return lag


# Per-symbol freshness limits, in seconds, for symbols whose chain has been
# routinely served late. XLK (captured from 2026-10-16) arrived 15-30 min
# behind in about two thirds of its misses and was refused in roughly a third
# of all cycles under the 15-minute limit; on 2026-10-21 Eugenio chose to
# accept XLK up to 30 min old rather than lose those cycles. Every row still
# records its feed_ts, so the age of each reading stays visible. Nothing
# older than this is ever written.
SYMBOL_MAX_FEED_LAG = {"XLK": 1800}


def feed_lag_limit(symbol, default):
    """Freshness limit for a symbol: its override, or the global default."""
    return max(default, SYMBOL_MAX_FEED_LAG.get(symbol.upper(), 0))


def check_chain_integrity(symbol, chain, min_fill):
    """Refuse a chain whose Greeks came back empty. Raises ChainIntegrityError.

    WHY THIS EXISTS
        2026-09-10 13:45:29: the delayed feed served SPX and QQQ chains with every gamma and
        every IV zeroed. SPY and IWM were fine in the same cycle, so this is
        per-symbol and not a whole-feed outage. It recurred the very next
        session at 13:46:09, that time hitting SPX and SPY -- same cycle
        position, different symbols. See fetch_valid_chain() for what that
        timing means and why the response is a retry rather than a refusal.
        Nothing downstream noticed:

          gex_by_strike()  summed to exactly 0.0
          gamma_profile()  found no zero crossing and returned the FLOOR of its
                           search grid, so flip came out at exactly 0.85 x spot
          find_walls()     collapsed both walls onto the same lowest strike
          _atm_iv()        filters on iv > 0, found none, returned NaN
          regime           "negative", because 0 > 0 is False

        Every one of those is a silent degradation that produces a
        normal-LOOKING row: real spot, real contract count, a confident regime
        label, a flip and two walls. The run logged "ok=4 skipped=0 failed=0".
        Two corrupt state rows and two corrupt parquet snapshots were written
        and pushed. The Trade Agent reads the most recent row per symbol, so a
        row like that is one unlucky timing away from being the basis of a
        trade.

    WHAT IS CHECKED
        The primary test has no threshold to tune and cannot false-positive:
        if NOT ONE contract in the window carries a non-zero gamma, or not one
        carries a positive IV, the payload is empty of the only thing it is
        being read for. A real chain of thousands of contracts cannot look like
        that.

        `min_fill` is the secondary, tunable guard, for PARTIAL zeroing -- a
        failure mode not yet observed. It is deliberately LOW. The honest
        position is that the true fill rate of a healthy chain has not been
        measured (reading the stored parquet snapshots needs pyarrow, and this
        session could reach neither PyPI nor the raw files), so a high floor
        would be a guess that rejects good data. Instead every run now LOGS its
        observed fill, which turns the log into the measuring instrument: after
        a week of sessions, set this from the observed distribution rather than
        from anyone's intuition.
    """
    g_fill, iv_fill = greek_fill(chain)
    if g_fill == 0.0 or iv_fill == 0.0:
        raise ChainIntegrityError(
            f"{symbol}: chain carries no usable Greeks "
            f"(gamma fill {g_fill:.1%}, IV fill {iv_fill:.1%} over "
            f"{len(chain):,} contracts) -- refusing to write"
        )
    if g_fill < min_fill:
        raise ChainIntegrityError(
            f"{symbol}: gamma fill {g_fill:.1%} is below the {min_fill:.0%} "
            f"floor over {len(chain):,} contracts -- refusing to write"
        )
    return g_fill, iv_fill


def elapsed_seconds(prev_capture_ts, now):
    if not prev_capture_ts:
        return ""
    try:
        prev = datetime.fromisoformat(prev_capture_ts)
    except (ValueError, TypeError):
        # TypeError: pd.read_csv(dtype=str) still yields NaN (a float) for
        # an empty field, and fromisoformat rejects a non-str. One
        # unreadable previous row took the whole VIX capture down on
        # 2026-11-23 (failed=1 for that cycle). elapsed_s is provenance,
        # not a metric -- losing it is never worth losing the row.
        return ""
    if prev.tzinfo is None:
        prev = prev.replace(tzinfo=timezone.utc)
    return int((now - prev).total_seconds())


# --------------------------------------------------------------------------
# VIX / VIX9D


def vix_snapshot(logpath):
    """The VIX complex from tastytrade_vix.py, or None (then Yahoo is used).

    tastytrade_vix lives on the PC only, next to the tastytrade login, so it
    is imported lazily -- the same arrangement as schwab_daily for chains.
    """
    try:
        import tastytrade_vix as tvx
    except ImportError:
        return None
    try:
        snap = tvx.snapshot()
    except Exception as e:                    # login, network, feed -- anything
        log(logpath, f"VIX: tastytrade snapshot failed ({type(e).__name__}: "
                     f"{str(e)[:120]}), falling back to Yahoo")
        return None
    if not snap.get("indices", {}).get("VIX") or not snap["indices"].get("VIX9D"):
        log(logpath, "VIX: tastytrade returned no VIX/VIX9D, falling back to Yahoo")
        return None
    return snap


def fetch_vix_quote(symbol, snap=None):
    """{current_price, prev_day_close, last_trade_time} for VIX / VIX9D /
    VIX3M / VVIX: from the tastytrade snapshot when it has the symbol, else
    index_history (Yahoo)."""
    q = ((snap or {}).get("indices") or {}).get(symbol)
    if q and q.get("current_price") is not None:
        return q
    return ixh.quote(symbol)


def vx_curve(snap):
    """Front two /VX futures from the snapshot -> the vx_* columns, or {}."""
    futs = (snap or {}).get("futures") or []
    if len(futs) < 2:
        return {}
    f1, f2 = futs[0], futs[1]
    slope = f2["price"] - f1["price"]
    state = ("contango" if slope > 0.005 else
             "backwardation" if slope < -0.005 else "flat")
    return {"vx1_symbol": f1.get("symbol"), "vx1_expiry": f1.get("expiry"),
            "vx1": round(f1["price"], 4),
            "vx2_symbol": f2.get("symbol"), "vx2_expiry": f2.get("expiry"),
            "vx2": round(f2["price"], 4),
            "vx_slope_1_2": round(slope, 4), "vx_term_state": state}


def fetch_history_closes(symbol):
    """(dates, closes) for a daily-close history, oldest first, from
    index_history (tastytrade first, Yahoo fallback).

    index_history returns (None, None) rather than a number it had to guess
    at: a wrong realized vol flows straight into the RICH/CHEAP axis of the
    decision table, and absent beats wrong.
    """
    return ixh.daily_closes(symbol)


def fetch_20d_change(symbol, today_price):
    """20-session change and fresh-20d-high flag, from the daily history.

    closes[-20] is the close from 20 sessions ago relative to today (the
    history is settled EOD data and does not yet contain today's
    still-forming session). Returns (None, None) rather than guessing when
    the history is short -- a silently wrong number is worse than a blank one.
    """
    _, closes = fetch_history_closes(symbol)
    if not closes or len(closes) < 20:
        return None, None
    look = closes[-20:]
    baseline = closes[-20]
    if not baseline:
        return None, None
    chg_20d = today_price / baseline - 1
    is_20d_high = today_price > max(look)
    return chg_20d, is_20d_high


def last_vix_row(state_path):
    """Mirrors last_snapshot() -- the most recent VIX/VIX9D row on file, or
    None-filled, so the same two-test dedupe (timestamp + content) applies."""
    empty = {"feed_ts": None, "capture_ts": None, "vix": None, "vix9d": None}
    if not os.path.exists(state_path):
        return empty
    try:
        prior = pd.read_csv(
            state_path, usecols=["feed_ts", "capture_ts", "vix", "vix9d"], dtype=str,
        )
    except Exception:
        return empty
    if prior.empty:
        return empty
    row = prior.iloc[-1]
    return {
        "feed_ts": row["feed_ts"], "capture_ts": row["capture_ts"],
        "vix": row["vix"], "vix9d": row["vix9d"],
    }


def same_vix_values(prev, vix, vix9d):
    """Mirrors same_values() -- content dedupe for the republished-feed case."""
    prior_vix, prior_vix9d = prev.get("vix"), prev.get("vix9d")
    if prior_vix in (None, "") or prior_vix9d in (None, ""):
        return False
    try:
        return (abs(float(prior_vix) - round(vix, 4)) < 1e-9 and
                abs(float(prior_vix9d) - round(vix9d, 4)) < 1e-9)
    except (TypeError, ValueError):
        return False


# A VIX move this large with VIX9D exactly unchanged means the two legs are not
# from the same moment. 0.5% is well outside quote noise and well inside a real
# session move.
VIX_STALE_LEG_MOVE = 0.005


def term_structure_state(vix_chg_1d, vix9d_chg_1d, term_spread):
    """contango / backwardation -- or a refusal to call it.

    The two legs are separate quotes and do not always update in lockstep. Observed 2026-09-11: VIX had moved -10.1% on the day while
    vix9d_chg_1d was EXACTLY 0.0 -- VIX9D had not begun ticking. Comparing a
    live leg against a stale one flipped the reading from contango (yesterday)
    to backwardation, purely as an artifact of which file had refreshed.

    Backwardation is a meaningful signal -- short-dated vol bid over 30-day,
    the shape that argues against calendars and diagonals (gate G4). Publishing
    a fake one is worse than publishing nothing, so this returns an explicit
    unreliable marker rather than a regime label. Downstream readers looking
    for "contango"/"backwardation" will not match it, which is the point: an
    unusable reading should fail to match, not quietly pass as a regime.
    """
    legs_mismatched = (
        vix_chg_1d is not None and vix9d_chg_1d is not None
        and abs(vix_chg_1d) > VIX_STALE_LEG_MOVE and vix9d_chg_1d == 0.0
    )
    if legs_mismatched:
        return "unreliable(vix9d-stale)"
    return "backwardation(short-rich)" if term_spread > 0 else "contango(short-cheap)"


def capture_vix(args, logpath, now):
    snap = vix_snapshot(logpath)
    vix_data = fetch_vix_quote("VIX", snap)
    vix9d_data = fetch_vix_quote("VIX9D", snap)

    vix = vix_data.get("current_price")
    vix9d = vix9d_data.get("current_price")
    if vix is None or vix9d is None:
        log(logpath, "VIX: current_price missing from one or both quotes, skipped")
        return None
    vix, vix9d = float(vix), float(vix9d)
    vix_prev_close = vix_data.get("prev_day_close")
    vix9d_prev_close = vix9d_data.get("prev_day_close")

    feed_ts = vix_data.get("last_trade_time") or vix_data.get("timestamp") or "unknown"

    # ---- wait for VIX9D's first print of the session ---------------------
    # VIX is calculated in the overnight session, VIX9D only from the
    # 9:30 open, and the feed runs ~15 minutes behind. So the 9:07, 9:22 and
    # 9:37 ET cycles paired a live VIX with VIX9D still at YESTERDAY's close
    # (last_trade_time 16:15 the prior day): three rows a morning, every
    # morning, flagged unreliable(vix9d-stale) -- 2026-10-13/14/15 all show
    # it. term_structure_state() already refused to call a regime on them,
    # but the rows still went into vix_state.csv carrying a fake term spread
    # and a vix9d_chg_1d of exactly 0. Nothing is written until VIX9D has
    # printed in the current session; the first row lands ~9:52 ET.
    # term_structure_state() stays as the backstop for any later mismatch.
    v9_date = str(vix9d_data.get("last_trade_time") or "")[:10]
    session_today = str(cal.et_wall_clock(now).date())
    if v9_date and v9_date < session_today and not args.force:
        log(logpath, f"VIX: VIX9D has not printed this session yet (last "
                     f"{vix9d_data.get('last_trade_time')}), row deferred "
                     f"(VIX {vix:.2f})")
        return None

    state_path = os.path.join(args.outdir, "vix_state.csv")
    prev = last_vix_row(state_path)

    # ---- dedupe: CONTENT ONLY --------------------------------------------
    # A simplification, NOT a bug fix. Read the history before changing it
    # back, because the reasoning here was wrong once already.
    #
    # 2026-09-11 this was believed to be fixing a defect: vix_state.csv held
    # exactly one row for the day, and last_trade_time was observed still
    # reading the prior close ("2026-09-10T16:15:01") well after the open. The
    # conclusion drawn -- that last_trade_time never advances intraday, so a
    # feed_ts gate freezes the series after the first row -- was WRONG on both
    # counts. Later the same session the file held four rows with feed_ts
    # advancing normally (09:57, 10:15, 10:39 ET, each about 15 minutes behind
    # the capture, which is just the delayed feed). The single stuck value at
    # 13:12 UTC was correct: that cycle ran PRE-OPEN, before any print existed.
    # The corroborating "live" fetch had hit a stale CDN node serving the
    # previous day's file.
    #
    # Content-only is kept anyway because it is the honest test -- if neither
    # leg has moved there is nothing to record, whatever any timestamp says --
    # and it subsumes what the feed_ts gate did. But it buys little, and the
    # real lesson is the one above: one observation plus one ad-hoc fetch of a
    # CDN-served file is not evidence about how a field behaves over a session.
    #
    # feed_ts is still written to every row for provenance.
    if same_vix_values(prev, vix, vix9d) and not args.force:
        log(logpath, f"VIX: {vix:.2f}/{vix9d:.2f} unchanged from the last row, "
                     f"nothing written (feed_ts {feed_ts})")
        return None

    elapsed = elapsed_seconds(prev["capture_ts"], now)
    capture_ts = now.isoformat(timespec="seconds")
    feed_date = str(feed_ts)[:10]

    vix_chg_1d = (vix / float(vix_prev_close) - 1) if vix_prev_close else None
    vix9d_chg_1d = (vix9d / float(vix9d_prev_close) - 1) if vix9d_prev_close else None

    chg_20d, is_20d_high = None, None
    try:
        chg_20d, is_20d_high = fetch_20d_change("VIX", vix)
    except Exception as e:
        log(logpath, f"VIX: 20d-change lookup failed ({e}), leaving blank")

    term_spread = vix9d - vix
    term_state = term_structure_state(vix_chg_1d, vix9d_chg_1d, term_spread)

    row = {
        "feed_ts": str(feed_ts),
        "feed_date": feed_date,
        "capture_ts": capture_ts,
        "elapsed_s": elapsed,
        "vix": round(vix, 4),
        "vix_chg_1d_pct": round(vix_chg_1d, 6) if vix_chg_1d is not None else "",
        "vix_20d_change_pct": round(chg_20d, 6) if chg_20d is not None else "",
        "vix_20d_high": bool(is_20d_high) if is_20d_high is not None else "",
        "vix9d": round(vix9d, 4),
        "vix9d_chg_1d_pct": round(vix9d_chg_1d, 6) if vix9d_chg_1d is not None else "",
        "term_spread_9d_vs_30d": round(term_spread, 4),
        "term_state": term_state,
        "schema_version": SCHEMA_VERSION,
        "vix_source": "tastytrade" if snap else "yahoo",
    }
    if snap:
        for key, sym in (("vix3m", "VIX3M"), ("vvix", "VVIX")):
            q = snap["indices"].get(sym) or {}
            if q.get("current_price") is not None:
                row[key] = round(float(q["current_price"]), 4)
        curve = vx_curve(snap)
        if curve:
            row.update(curve)
            row["vx1_basis"] = round(curve["vx1"] - vix, 4)

    if not args.dry_run:
        append_vix_state(state_path, [row])
        d1 = f"{vix_chg_1d*100:+.1f}%" if vix_chg_1d is not None else "n/a"
        d20 = f"{chg_20d*100:+.1f}%" if chg_20d is not None else "n/a"
        log(logpath, f"VIX: {vix:.2f} ({d1} 1d, {d20} 20d)  VIX9D: {vix9d:.2f}  "
                     f"term {term_state}{_vx_txt(row)} [{row['vix_source']}] -> vix_state.csv")
    else:
        log(logpath, f"VIX: {vix:.2f}  VIX9D: {vix9d:.2f}{_vx_txt(row)} "
                     f"[{row['vix_source']}] (dry run, not written)")

    return row


def _vx_txt(row):
    if row.get("vx1") is None:
        return ""
    return (f"  VX {row['vx1']:.2f}/{row['vx2']:.2f} {row['vx_term_state']} "
            f"(basis {row['vx1_basis']:+.2f})")


def _migrate_vix_header(state_path):
    """Widen an older vix_state.csv to VIX_COLUMNS, once. Every existing value
    is kept as the exact text on file (read as strings); new columns are blank
    for older rows. Readers all go by column name, so nothing shifts."""
    with open(state_path, encoding="utf-8", newline="") as fh:
        header = fh.readline().strip().split(",")
    if header == VIX_COLUMNS:
        return
    old = pd.read_csv(state_path, dtype=str, keep_default_na=False)
    missing = [c for c in old.columns if c not in VIX_COLUMNS]
    if missing:
        raise RuntimeError(f"vix_state.csv has columns this code does not know: {missing}")
    old.reindex(columns=VIX_COLUMNS, fill_value="").to_csv(state_path, index=False)


def append_vix_state(state_path, rows):
    df = pd.DataFrame(rows, columns=VIX_COLUMNS)
    header = not os.path.exists(state_path)
    if not header:
        _migrate_vix_header(state_path)
    df.to_csv(state_path, mode="a", header=header, index=False)


# --------------------------------------------------------------------------
# realized vol


def log_returns(closes):
    """Close-to-close log returns. n closes -> n-1 returns."""
    arr = np.asarray(closes, dtype=float)
    if arr.size < 2:
        return np.array([])
    return np.diff(np.log(arr))


def hv(returns, n, trading_days=TRADING_DAYS):
    """Annualised realized vol over the last n returns, as a DECIMAL.

    Decimal, not percent, to match atm_iv_30/atm_iv_60 in the state vector --
    the two get divided by each other constantly and a unit mismatch there
    would be invisible and wrong rather than obvious and wrong.

    Sample stdev (ddof=1). Needs n returns, i.e. n+1 closes; returns None
    rather than a vol computed from a shorter window than advertised.
    """
    if len(returns) < n or n < 2:
        return None
    sd = float(pd.Series(returns[-n:]).std(ddof=1))
    if not np.isfinite(sd):
        return None
    return sd * float(np.sqrt(trading_days))


def move_asymmetry(returns, n=RV_ASYM_LOOKBACK, min_side=RV_MIN_PER_SIDE):
    """How lopsided the realized moves have actually been, over n sessions.

    This is the missing half of the edge scan. RR25 says what the surface is
    CHARGING for downside relative to upside; these say what the underlying has
    actually DONE. Skew steeper than the realized asymmetry justifies means the
    put wing is expensive; flatter means downside convexity is underpriced.
    Neither reading means anything without the other, which is why the state
    vector carrying RR25 but no realized counterpart left the comparison
    permanently unanswerable.

    Three views, because one number would hide too much:
      down_up   mean down-day size / mean up-day size. The everyday asymmetry.
      tail      deep down move / deep up move. The wing comparison, and the
                closest analogue to what a 25-delta risk reversal prices.
      skew      sample skewness of the return distribution. Negative = a long
                left tail, the shape that justifies put skew existing at all.

    The tail ratio is computed on EACH SIDE'S OWN distribution -- the 10th
    percentile of the down days against the 90th percentile of the up days --
    not as two percentiles of the pooled series. The pooled version has a
    failure mode that a unit test caught and that would have been very hard to
    spot in production: when down days are rarer than 10% of the window, the
    10th percentile of all returns sits ABOVE every negative return, so a
    series of 55 small gains and 5 crashes reports a tail ratio of exactly
    1.00 -- "perfectly symmetric, no edge" -- about as wrong as an answer can
    be while still looking like a reasonable number. Conditioning on each side
    is well defined however lopsided the day count is. A put wing and a call
    wing are each priced off their own side too, so this is also the closer
    analogue.

    All three are None when the window is too short or too one-sided to mean
    anything -- a "ratio" computed from two down days is noise wearing a
    number's clothing.
    """
    if len(returns) < n:
        return None, None, None
    w = pd.Series(returns[-n:])

    ups, downs = w[w > 0], w[w < 0]
    enough = len(ups) >= min_side and len(downs) >= min_side

    down_up = None
    if enough:
        up_mean = float(ups.mean())
        if up_mean > 0:
            down_up = float(downs.abs().mean()) / up_mean

    tail = None
    if enough:
        down_tail = abs(float(downs.quantile(0.10)))   # deep in the down tail
        up_tail = float(ups.quantile(0.90))            # deep in the up tail
        if up_tail > 0:
            tail = down_tail / up_tail

    skew = float(w.skew())
    if not np.isfinite(skew):
        skew = None

    return down_up, tail, skew


def captured_today(rv_path, symbol, now):
    """True when realized vol for this symbol was already written today (UTC).

    The gate that keeps a once-a-day number from pulling a multi-megabyte file
    32 times a day. Deliberately keyed on capture_ts rather than rv_asof_date:
    asking "has the as-of date advanced" cannot be answered without doing the
    fetch first, which is the cost this exists to avoid.
    """
    if not os.path.exists(rv_path):
        return False
    try:
        prior = pd.read_csv(rv_path, usecols=["symbol", "capture_ts"], dtype=str)
    except Exception:
        return False
    mine = prior[prior["symbol"] == symbol]
    if mine.empty:
        return False
    last_ts = str(mine.iloc[-1]["capture_ts"])
    return last_ts[:10] == now.date().isoformat()


def capture_realized_vol(args, logpath, now):
    """One realized-vol row per mapped symbol per day. Never raises."""
    rv_path = os.path.join(args.outdir, "realized_vol.csv")
    rows = []

    for sym in args.symbols:
        sym = sym.upper()
        mapping = RV_HISTORY.get(sym)
        if mapping is None:
            log(logpath, f"RV {sym}: no daily-close series mapped for this "
                         f"symbol, skipped (see RV_HISTORY)")
            continue
        if captured_today(rv_path, sym, now) and not args.force:
            continue

        source, is_proxy = mapping
        try:
            dates, closes = fetch_history_closes(source)
        except Exception as e:
            log(logpath, f"RV {sym}: history fetch failed ({e}), skipped")
            continue

        if not closes:
            log(logpath, f"RV {sym}: {source} history returned no usable "
                         f"closes, skipped")
            continue

        rets = log_returns(closes)
        hv10, hv20, hv60 = hv(rets, 10), hv(rets, 20), hv(rets, 60)
        down_up, tail, skew = move_asymmetry(rets)

        rows.append({
            "symbol": sym,
            "capture_ts": now.isoformat(timespec="seconds"),
            "rv_asof_date": dates[-1] if dates else "",
            "rv_source": source,
            "rv_proxy": bool(is_proxy),
            "hv10": round(hv10, 6) if hv10 is not None else "",
            "hv20": round(hv20, 6) if hv20 is not None else "",
            "hv60": round(hv60, 6) if hv60 is not None else "",
            "rv_down_up_ratio_60": round(down_up, 4) if down_up is not None else "",
            "rv_tail_ratio_60": round(tail, 4) if tail is not None else "",
            "rv_skew_60": round(skew, 4) if skew is not None else "",
            "n_closes": len(closes),
            "schema_version": SCHEMA_VERSION,
        })

        proxy_note = f" (via {source})" if is_proxy else ""
        hv20_txt = f"{hv20 * 100:.2f}%" if hv20 is not None else "n/a"
        asym_txt = f"{down_up:.2f}x" if down_up is not None else "n/a"
        log(logpath,
            f"RV {sym}{proxy_note}: HV20 {hv20_txt}  down/up {asym_txt}  "
            f"through {dates[-1] if dates else '?'}  ({len(closes):,} closes)")

    if rows and not args.dry_run:
        append_rv_state(rv_path, rows)
        log(logpath, f"appended {len(rows)} realized-vol row(s) -> realized_vol.csv")
    elif rows:
        log(logpath, f"{len(rows)} realized-vol row(s) (dry run, not written)")

    return rows


def append_rv_state(rv_path, rows):
    df = pd.DataFrame(rows, columns=RV_COLUMNS)
    header = not os.path.exists(rv_path)
    df.to_csv(rv_path, mode="a", header=header, index=False)


# --------------------------------------------------------------------------
# surface metrics


def _atm_iv(chain, spot, target_dte, tol=12.0):
    """ATM implied vol near a target DTE, averaged across the call and put."""
    near = chain[(chain["dte"] - target_dte).abs() <= tol]
    if near.empty:
        return np.nan
    exp = near.loc[(near["dte"] - target_dte).abs().idxmin(), "expiry"]
    slice_ = near[(near["expiry"] == exp) & (near["iv"] > 0)]
    if slice_.empty:
        return np.nan
    out = []
    for cp in ("C", "P"):
        side = slice_[slice_["type"] == cp]
        if side.empty:
            continue
        out.append(float(side.loc[(side["strike"] - spot).abs().idxmin(), "iv"]))
    return float(np.mean(out)) if out else np.nan


def _rr25(chain, target_dte=30.0, tol=12.0):
    """25-delta risk reversal: IV(25d call) - IV(25d put).

    Negative means the downside tail is bid, which is the normal index state.
    Magnitude is what the decision table's skew axis reads.
    """
    near = chain[(chain["dte"] - target_dte).abs() <= tol]
    if near.empty:
        return np.nan
    exp = near.loc[(near["dte"] - target_dte).abs().idxmin(), "expiry"]
    slice_ = near[(near["expiry"] == exp) & (near["iv"] > 0)]
    if slice_.empty:
        return np.nan

    def iv_at_25(cp):
        side = slice_[slice_["type"] == cp].copy()
        if side.empty:
            return np.nan
        side["absd"] = side["delta"].abs()
        side = side[(side["absd"] > 0.02) & (side["absd"] < 0.98)]
        if side.empty:
            return np.nan
        return float(side.loc[(side["absd"] - 0.25).abs().idxmin(), "iv"])

    c, p = iv_at_25("C"), iv_at_25("P")
    if np.isnan(c) or np.isnan(p):
        return np.nan
    return c - p


def _skew_state(rr, steep_threshold):
    """STEEP / FLAT for the decision table's skew axis.

    Threshold is a parameter, not a constant, because it has to be calibrated
    against actual observed distribution once history exists. Until then the
    label is provisional and should not be treated as locked.
    """
    if rr is None or (isinstance(rr, float) and np.isnan(rr)):
        return ""
    return "STEEP" if rr <= -steep_threshold else "FLAT"


# --------------------------------------------------------------------------
# capture


def fetch_valid_chain(symbol, args, logpath, now):
    """Fetch and parse a chain, waiting for the Greeks if they are merely late.

    WHY A RETRY AND NOT JUST A REFUSAL
        The zeroed-Greek payload is not random. Measured across the first two
        sessions of the series, it lands on the FIRST POST-OPEN CYCLE both
        days -- 13:45:29 then 13:46:09, +15 and +16 minutes past a 13:30 open
        -- and hits two of the four symbols each time, though not the same two
        (SPX+QQQ, then SPX+SPY).

        13:45 is not a coincidence: the feed is ~15 minutes delayed, so that is
        the exact moment it first serves data timestamped from the live
        session. The Greeks appear to be LATE rather than absent -- quotes and
        contracts are published, the analytics follow a beat behind, and
        whichever symbols are mid-recompute come back empty.

        Late is recoverable. Refusing outright throws away the first post-open
        bar of every trading day, which is one of the more interesting ones;
        waiting a few seconds and asking again most likely gets it. So: retry,
        then refuse only if the second look is empty too.

        The wait is a starting guess, not a measurement -- how long the feed takes
        to populate them has not been observed. Both outcomes are logged
        ("RECOVERED on attempt N" / "REFUSED"), so the right value can be read
        off a few weeks of logs instead of argued about.
    """
    err = None
    for attempt in range(args.integrity_retries + 1):
        if attempt:
            log(logpath, f"{symbol}: {err}")
            log(logpath, f"{symbol}: waiting {args.integrity_retry_wait}s and "
                         f"refetching (attempt {attempt} of "
                         f"{args.integrity_retries}) -- Greeks are usually late, "
                         f"not missing")
            time.sleep(args.integrity_retry_wait)

        payload = chain_payload_from_pull(args.pull, symbol)
        df, spot, feed_ts = parse_chain_full(payload)
        df = gx.normalize_iv(df, quiet=True)
        metric_chain = df[df["dte"] <= args.max_dte]

        try:
            lag = check_feed_freshness(symbol, feed_ts, now,
                                       feed_lag_limit(symbol, args.max_feed_lag),
                                       args.max_feed_skew)
            if lag is None:
                log(logpath, f"{symbol}: WARNING feed_ts {feed_ts!r} "
                             f"unparseable -- staleness unchecked this cycle")
            g_fill, iv_fill = check_chain_integrity(
                symbol, metric_chain, args.min_greek_fill)
        except (ChainIntegrityError, StaleFeedError) as e:
            err = e
            continue

        if attempt:
            log(logpath, f"{symbol}: RECOVERED on attempt {attempt} -- gamma "
                         f"{g_fill:.1%} / iv {iv_fill:.1%}, feed_ts {feed_ts}")
        return df, spot, feed_ts, g_fill, iv_fill

    raise err


def chain_payload_from_pull(path, symbol):
    """One symbol's chain out of a schwab_fetch.py pull, as the payload
    gx.parse_chain expects.

    schwab_daily.to_chain_payload already does this conversion for the daily
    capture, so the intraday path reuses it rather than growing a second,
    divergent parser. The file is cached per (path, mtime): one pull holds
    every symbol, and re-reading a multi-megabyte JSON nine times a cycle is
    pure waste.
    """
    import json
    import os as _os

    import schwab_daily as _sd

    key = (path, _os.path.getmtime(path))
    cached = _PULL_CACHE.get("key"), _PULL_CACHE.get("doc")
    if cached[0] != key:
        with open(path, encoding="utf-8") as fh:
            _PULL_CACHE["doc"] = json.load(fh)
        _PULL_CACHE["key"] = key
    doc = _PULL_CACHE["doc"]

    block = (doc.get("symbols") or {}).get(symbol.upper())
    if not block:
        raise ChainIntegrityError(f"{symbol}: not in pull {_os.path.basename(path)}")
    if not block.get("ok"):
        raise ChainIntegrityError(
            f"{symbol}: pull block not ok ({block.get('error') or 'no reason given'})")

    # feed_ts is the pull's own fetch time: when these quotes were taken.
    # check_feed_freshness() then applies the same staleness gate it applies
    # to any chain, so a stalled pull is caught rather than published.
    payload = _sd.to_chain_payload(block, doc.get("fetched_utc") or "unknown")
    payload["data"]["volume_elsewhere"] = block.get("volume_elsewhere") or []
    return payload


def refine_gamma(df, spot, symbol, logpath):
    """Recompute gamma from IV when the feed's gamma is degraded (2026-12-03).

    Schwab rounds gamma to 3 decimals and marks missing Greeks with -999. On
    the 12-01 book every ETF gamma sat on the 0.001 grid and ~45% read exactly
    0, which distorted net GEX, regime and walls (QQQ -0.07Bn vs +0.99Bn from
    IV). gx.bs_gamma is the model the flip already uses, so walls, net GEX and
    flip now share one gamma.

    Applied to every feed since 2026-12-27. A full-precision feed (tastytrade,
    SPX) used to be left as is, but its gamma is struck at the feed's own live
    price, not at `spot`: SPX session 2026-12-18 read +21.5Bn against +3.6Bn at
    the official close, and the sign disagreed with the flip on 9 sessions.
    """
    if df.empty or "T" not in df.columns:
        return df
    neg = df["gamma"].astype(float) < 0
    if neg.any():
        df = df.copy()
        df.loc[neg, "gamma"] = 0.0
        log(logpath, f"{symbol}: {int(neg.sum()):,} sentinel/negative gamma value(s) zeroed")
    zero_share = float((df["gamma"].astype(float) == 0).mean())
    ok = (df["iv"] > 0) & (df["T"] > 0)
    if not ok.any():
        return df
    g = gx.bs_gamma(spot, df["strike"].values, df["T"].values, df["iv"].values)
    df = df.copy()
    df.loc[ok, "gamma"] = g[ok.values]
    log(logpath, f"{symbol}: gamma recomputed from IV on {int(ok.sum()):,}/{len(df):,} "
                 f"(feed zero {zero_share:.0%} -> {float((df['gamma'] == 0).mean()):.0%})")
    return df


def capture_symbol(symbol, args, logpath, now):
    # Fetch and validate first. A chain with no Greeks in it never reaches the
    # dedupe, the metrics, or the disk -- see fetch_valid_chain().
    df, spot, feed_ts, g_fill, iv_fill = fetch_valid_chain(
        symbol, args, logpath, now)
    expired_today = df.attrs.pop("expired_today", [])
    expired_today = expired_today + [(t, k, v) for t, k, v, dte in df.attrs.pop("volume_elsewhere", [])
                                     if dte <= args.dte_window]
    log(logpath, f"{symbol}: greek fill gamma {g_fill:.1%} / iv {iv_fill:.1%}")
    # Integrity was judged on the feed's own Greeks above; only now refine.
    df = refine_gamma(df, spot, symbol, logpath)

    state_path = os.path.join(args.outdir, "intraday_state.csv")
    prev = last_snapshot(state_path, symbol)

    if prev["feed_ts"] == str(feed_ts) and not args.force:
        log(logpath, f"{symbol}: feed_ts {feed_ts} unchanged, skipping "
                     "(phantom bar avoided)")
        return None, None

    elapsed = elapsed_seconds(prev["capture_ts"], now)
    capture_ts = now.isoformat(timespec="seconds")
    feed_date = str(feed_ts)[:10]

    # ---- window ---------------------------------------------------------
    # Everything the flip, walls, skew and near-term flow depend on lives
    # inside this window. Storing the full chain 27x a day would add roughly
    # 600MB/month to a git repo that keeps every version forever.
    lo, hi = spot * (1 - args.strike_window), spot * (1 + args.strike_window)
    kept = df[(df["dte"] <= args.dte_window) &
              (df["strike"] >= lo) & (df["strike"] <= hi)].copy()

    if kept.empty:
        log(logpath, f"{symbol}: nothing inside the capture window, skipped")
        return None, None

    # ---- state vector ---------------------------------------------------
    # Computed BEFORE anything is written, because net_gex_window is half the
    # content check below and a skipped bar must leave no parquet behind.
    metric_chain = df[df["dte"] <= args.max_dte].copy()

    glo, ghi = spot * (1 - args.grid_window), spot * (1 + args.grid_window)
    _, _, flip = gx.gamma_profile(metric_chain, glo, ghi)

    plo, phi = spot * (1 - args.plot_window), spot * (1 + args.plot_window)
    windowed = metric_chain[(metric_chain["strike"] >= plo) &
                            (metric_chain["strike"] <= phi)]
    win_ps, calls, puts = gx.gex_by_strike(windowed, spot)
    call_wall, put_wall, _ = gx.find_walls(calls, puts, spot, args.wall_exclude)

    net_gex_window = float(win_ps.sum())
    atm30 = _atm_iv(df, spot, 30.0)
    atm60 = _atm_iv(df, spot, 60.0)
    rr = _rr25(df)

    gone = [(t, v) for t, k, v in expired_today if lo <= k <= hi]
    cvol = float(kept.loc[kept["type"] == "C", "volume"].sum()) + sum(v for t, v in gone if t == "C")
    pvol = float(kept.loc[kept["type"] == "P", "volume"].sum()) + sum(v for t, v in gone if t == "P")

    # ---- content check --------------------------------------------------
    if same_values(prev, spot, net_gex_window) and not args.force:
        log(logpath,
            f"{symbol}: feed_ts advanced to {feed_ts} but spot and net GEX are "
            f"unchanged from the last row -- republished feed, no-change bar "
            f"avoided (nothing written)")
        return None, None

    # ---- slim snapshot --------------------------------------------------
    snap = kept.copy()
    snap["symbol"] = symbol
    snap["feed_ts"] = str(feed_ts)
    snap["capture_ts"] = capture_ts
    snap["elapsed_s"] = elapsed
    snap["spot"] = spot
    snap["expiry"] = snap["expiry"].dt.tz_convert("UTC").dt.tz_localize(None)
    snap = snap[SNAPSHOT_COLUMNS]

    if not args.dry_run:
        outdir = os.path.join(args.outdir, "intraday", feed_date)
        os.makedirs(outdir, exist_ok=True)
        stamp = re.sub(r"[^0-9]", "", str(feed_ts))[-6:] or capture_ts[11:19].replace(":", "")
        path = os.path.join(outdir, f"{symbol}__{stamp}.parquet")
        try:
            snap.to_parquet(path, compression="zstd", index=False)
        except (ImportError, ValueError):
            path = path.replace(".parquet", ".csv.gz")
            snap.to_csv(path, index=False, compression="gzip")
        log(logpath, f"{symbol}: {len(snap):,} contracts -> {os.path.basename(path)}")
    else:
        log(logpath, f"{symbol}: {len(snap):,} contracts (dry run, not written)")

    state = {
        "feed_ts": str(feed_ts),
        "feed_date": feed_date,
        "capture_ts": capture_ts,
        "elapsed_s": elapsed,
        "symbol": symbol,
        "spot": round(spot, 4),
        "contracts_kept": len(kept),
        "net_gex_window": round(net_gex_window, 2),
        "flip": round(flip, 4) if flip is not None else "",
        "flip_pct_vs_spot": round(flip / spot - 1, 6) if flip is not None else "",
        "call_wall": call_wall if call_wall is not None else "",
        "put_wall": put_wall if put_wall is not None else "",
        "regime": "positive" if net_gex_window > 0 else "negative",
        "atm_iv_30": round(atm30, 6) if not np.isnan(atm30) else "",
        "atm_iv_60": round(atm60, 6) if not np.isnan(atm60) else "",
        "term_slope": round(atm60 - atm30, 6) if not (np.isnan(atm30) or np.isnan(atm60)) else "",
        "rr25": round(rr, 6) if not np.isnan(rr) else "",
        "skew_state": _skew_state(rr, args.skew_steep),
        "session_call_volume": cvol,
        "session_put_volume": pvol,
        "session_pc_volume": round(pvol / cvol, 4) if cvol else "",
        "dte_window": args.dte_window,
        "strike_window": args.strike_window,
        "schema_version": SCHEMA_VERSION,
    }
    return snap, state


def append_state(state_path, rows):
    df = pd.DataFrame(rows, columns=STATE_COLUMNS)
    header = not os.path.exists(state_path)
    df.to_csv(state_path, mode="a", header=header, index=False)


# --------------------------------------------------------------------------


def main():
    p = argparse.ArgumentParser(description="Capture intraday GEX / flow snapshots.")
    p.add_argument("--symbols", nargs="+", default=DEFAULT_SYMBOLS)
    p.add_argument("--pull", required=True,
                   help="the schwab_fetch.py pull JSON to read chains from "
                        "(written each cycle by schwab_intraday_auto.bat)")
    p.add_argument("--outdir", default=None)
    p.add_argument("--dte-window", type=float, default=45,
                   help="DTE ceiling for the stored slim snapshot (default 45)")
    p.add_argument("--strike-window", type=float, default=0.15,
                   help="strikes kept, as a fraction either side of spot (default 0.15)")
    p.add_argument("--max-feed-lag", type=float, default=900,
                   help="refuse a chain whose feed_ts is more than this many "
                        "seconds behind the capture (default 900 = 15 min)")
    p.add_argument("--max-feed-skew", type=float, default=300,
                   help="tolerate feed_ts this many seconds AHEAD of capture "
                        "before calling it clock skew (default 300)")
    p.add_argument("--max-dte", type=float, default=30,
                   help="DTE filter for the derived state vector, matching "
                        "gex_capture.py's default so the two series are comparable")
    p.add_argument("--wall-exclude", type=float, default=0.004)
    p.add_argument("--grid-window", type=float, default=0.15)
    p.add_argument("--plot-window", type=float, default=0.10)
    p.add_argument("--integrity-retries", type=int, default=1,
                   help="refetches to attempt when a chain comes back without "
                        "Greeks (default 1; the failure is usually the feed "
                        "being a beat behind at the post-open rollover)")
    p.add_argument("--integrity-retry-wait", type=float, default=30.0,
                   help="seconds to wait before a refetch (default 30; a "
                        "starting guess -- read the logged RECOVERED/REFUSED "
                        "outcomes to calibrate it)")
    p.add_argument("--late-retry-wait", type=float, default=60.0,
                   help="seconds to wait before the one late retry of a "
                        "symbol whose feed was stale")
    p.add_argument("--min-greek-fill", type=float, default=0.10,
                   help="minimum share of in-window contracts carrying a "
                        "non-zero gamma before a chain is accepted (default "
                        "0.10; deliberately low -- recalibrate from the logged "
                        "fill rates once a few weeks exist)")
    p.add_argument("--skew-steep", type=float, default=0.02,
                   help="provisional RR25 threshold for STEEP; calibrate once "
                        "history exists (default 0.02)")
    p.add_argument("--force", action="store_true",
                   help="capture even if the feed timestamp has not changed")
    p.add_argument("--no-vix", dest="no_vix", action="store_true",
                   help="skip the VIX/VIX9D capture")
    p.add_argument("--no-rv", dest="no_rv", action="store_true",
                   help="skip the realized-vol capture")
    p.add_argument("--ignore-calendar", action="store_true",
                   help="run even on a day the NYSE calendar says is closed")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    if args.outdir is None:
        args.outdir = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "history")
    os.makedirs(args.outdir, exist_ok=True)
    logpath = os.path.join(args.outdir, "intraday.log")
    now = datetime.now(timezone.utc)

    # On a closed day a feed serves the prior session's file, so every symbol
    # would fail the freshness guard -- four hard failures and a red run every
    # 15 minutes, all day. The cron is already Mon-Fri; this covers holidays.
    if not cal.is_trading_day(now.date()) and not args.ignore_calendar:
        log(logpath, f"--- intraday skipped  {now.date():%Y-%m-%d %a}: "
                     f"not an NYSE session")
        return 0

    # Session-hours gate. The calendar gate above answers "is today a trading
    # day"; this answers "is it still the trading day".
    #
    # GitHub runs scheduled workflows best-effort and under load defers them
    # by hours, not minutes. On 2026-10-06 a run cronned for the session fired
    # at 22:57 UTC -- almost three hours after the 20:00 close -- and wrote
    # four rows of post-market quotes stamped with that session's date. The
    # chain was fresh, so the staleness guard passed it; the quotes were real,
    # so nothing looked wrong. But a row at 22:57 is not a session
    # observation, and anything grouping by day reads it as that day's close.
    #
    # Window runs to 17:15 ET, not 16:00. The last slot is 16:52 ET and
    # across every healthy session on file the final capture lands between
    # 16:46 and 16:58 ET -- legitimate end-of-session observations that must
    # not be dropped (the feed is 15 minutes delayed, so 16:22 is the first
    # capture that can carry the closing print). 17:15 clears the latest good
    # capture by 17 minutes while still catching the 22:57 UTC case by nearly
    # two hours.
    # BOTH ends. The first version of this gate had only the upper bound,
    # which let an overnight run straight through: a 00:21 UTC run on
    # 2026-10-07 captured SPY at 779.09 -- Tuesday EVENING after-hours quotes
    # -- because 00:21 is "before" 21:15 of the same calendar day. A deferred
    # run is equally wrong whichever side of the session it lands on.
    #
    # Lower bound 09:00 ET: the first slot is 09:07 and the open is 09:30, so
    # the earliest legitimate capture is a pre-open one at 09:07. Those are
    # deliberate and present across every healthy session on file.
    #
    # EASTERN TIME, NOT UTC. This window was first written as 13:00-21:15 UTC,
    # which is right only while US clocks are on summer time. From 2026-11-01
    # the session sits an hour later in UTC and that version would have cut
    # the 16:22-16:52 ET captures -- including the first one carrying the
    # close -- every day until March.
    et = cal.et_wall_clock(now)
    session_start = et.replace(hour=9, minute=0, second=0, microsecond=0)
    # 75 minutes past the close: 17:15 ET on a normal day, 14:15 ET on a
    # 13:00 early close (day after Thanksgiving, Christmas Eve, July 3).
    _close = cal.session_close(et.date())
    session_end = (et.replace(hour=_close.hour, minute=_close.minute, second=0, microsecond=0)
                   + timedelta(minutes=75))
    if not args.ignore_calendar and not (session_start <= et <= session_end):
        if et < session_start:
            off = (session_start - et).total_seconds() / 60
            where = f"{off:.0f} min before the session window"
        else:
            off = (et - session_end).total_seconds() / 60
            where = f"{off:.0f} min past the session window"
        log(logpath, f"--- intraday skipped  {now:%H:%M} UTC ({et:%H:%M} ET) is "
                     f"{where} -- a deferred run, not a session observation")
        return 0

    log(logpath, f"--- intraday capture  symbols={' '.join(args.symbols)}"
                 f"{'  (dry run)' if args.dry_run else ''}")

    states, failures, refusals, skipped, refused = [], [], [], 0, 0
    attempted = len(args.symbols)
    late = []

    def one(sym, last_try):
        nonlocal skipped, refused
        try:
            _, state = capture_symbol(sym, args, logpath, now)
            if state is None:
                skipped += 1
                return
            states.append(state)
            if last_try:
                log(logpath, f"{sym}: RECOVERED on the late retry")
            log(logpath,
                f"{sym}: spot {state['spot']:,.2f}  netGEX(win) "
                f"{state['net_gex_window']/1e9:,.2f}Bn  flip {state['flip']}  "
                f"walls {state['call_wall']}/{state['put_wall']}  "
                f"{state['regime']}  RR25 {state['rr25']} "
                f"({state['skew_state']})  P/C {state['session_pc_volume']}")
        except StaleFeedError as e:
            # One symbol's chain served late while the others in the
            # same cycle are current (XLK from 2026-10-16: 15 to 240 min
            # behind, about half its cycles). The 15-minute guard is right to
            # refuse it -- a late chain is never written as current -- but it
            # is a per-symbol feed condition, not a pipeline failure, so it is
            # handled like a Greek-less chain (below): a refusal, counted and
            # logged, not a red run. Before refusing, the symbol gets one more
            # try after the others are done (so they keep their grid timing)
            # and late_retry_wait seconds; the 30 s in-place refetch recovered
            # 5 of 38 such cases, so a later look is worth one extra fetch.
            if not last_try:
                log(logpath, f"{sym}: stale -- {e}; one more try after the "
                             f"other symbols")
                late.append(sym)
                return
            refused += 1
            refusals.append(f"{sym}: {e}")
            log(logpath, f"{sym}: REFUSED -- still stale on the late retry: {e}")
        except ChainIntegrityError as e:
            # A refusal, not a crash: the payload was structurally sound and
            # empty of Greeks, and a refetch did not rescue it.
            #
            # NOT counted in `failures`, and that is a deliberate reversal of
            # how this was first written. The original reasoning -- make it a
            # failure so the run goes non-zero and nobody mistakes it for a
            # clean cycle -- assumed this was rare. It is not: it lands on the
            # first post-open cycle every session measured so far. A workflow
            # that reports red every single day for a condition already
            # understood is the `_RADER_NEEDS_ATTENTION.txt` mistake again --
            # flag a known standing condition daily and you train yourself to
            # scroll past the flag, which costs you the day it means something.
            #
            # Escalation is by SCOPE instead, below: a couple of symbols
            # refused is the known rollover blip; EVERY symbol refused is the
            # feed being broken, and that still goes red.
            refused += 1
            refusals.append(str(e))
            log(logpath, f"REFUSED -- {e}")
        except SystemExit as e:
            failures.append(f"{sym}: {e}")
            log(logpath, f"{sym}: FAILED -- {e}")
        except Exception as e:
            failures.append(f"{sym}: {e}")
            log(logpath, f"{sym}: FAILED -- {e}\n{traceback.format_exc()}")

    for sym in args.symbols:
        one(sym.upper(), last_try=False)
    if late:
        log(logpath, f"late retry for {' '.join(late)} in "
                     f"{args.late_retry_wait:.0f}s")
        time.sleep(args.late_retry_wait)
        for sym in late:
            one(sym, last_try=True)

    if states and not args.dry_run:
        append_state(os.path.join(args.outdir, "intraday_state.csv"), states)
        log(logpath, f"appended {len(states)} state row(s)")

    vix_row = None
    if not args.no_vix:
        try:
            vix_row = capture_vix(args, logpath, now)
        except Exception as e:
            failures.append(f"VIX: {e}")
            log(logpath, f"VIX: FAILED -- {e}\n{traceback.format_exc()}")

    # Independent of the chain capture on purpose: realized vol comes from the
    # daily-close history, so a symbol whose chain fetch failed above still
    # gets its HV, and a failure here can never cost us the flow snapshot.
    rv_rows = []
    if not args.no_rv:
        try:
            rv_rows = capture_realized_vol(args, logpath, now)
        except Exception as e:
            failures.append(f"RV: {e}")
            log(logpath, f"RV: FAILED -- {e}\n{traceback.format_exc()}")

    # Every symbol refused means this is not the post-open rollover blip, it is
    # the feed being unusable -- that is worth going red for. A subset is the
    # known condition: recorded, counted, visible in the log, but not an alarm.
    total_refusal = refused and refused == attempted
    if total_refusal:
        log(logpath, f"ALL {attempted} symbols refused -- this is not the usual "
                     f"post-open rollover, the feed is unusable this cycle")

    log(logpath, f"--- intraday done  ok={len(states)}  skipped={skipped}  "
                 f"failed={len(failures)}"
                 f"{f'  REFUSED={refused}' if refused else ''}"
                 f"{'  (ALL SYMBOLS)' if total_refusal else ''}"
                 f"{'  vix=written' if vix_row else ''}"
                 f"{f'  rv={len(rv_rows)}' if rv_rows else ''}")
    return 1 if (failures or total_refusal) else 0


if __name__ == "__main__":
    sys.exit(main())
