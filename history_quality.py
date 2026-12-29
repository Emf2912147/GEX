#!/usr/bin/env python3
"""history_quality.py -- is each stored session built on the right day's open interest,
and how close is each symbol to 90 good sessions?

    py history_quality.py            # update the ledger, print the count
    py history_quality.py --report   # print only

Why (2026-12-29): every Friday row from 2026-09-04 to 2026-11-13 carried Thursday's open
interest, because the old weekend feed had not refreshed. Row counts, closes and flips all
looked normal, so no check caught it.

Test: open interest is published once, before the open, and stays fixed all day. The chains
captured on the next trading day therefore carry the settled book of the session before, and
must match that session's stored chain. Good rows match on 95%+ of contracts within 10% of
spot, stale ones on 10-60%. A session is testable from the next trading day's first capture.

The ledger lives beside the raw chain archive on this PC, never in the repo. Read-only on
everything else.
"""
from __future__ import annotations

import argparse
import csv
import os
import sys
from datetime import date, timedelta

import pandas as pd

import market_calendar as mc
import prune_history as ph

HERE = os.path.dirname(os.path.abspath(__file__))
HIST = os.path.join(HERE, "history")
TARGET = 90
MATCH, MIN_CONTRACTS = 0.95, 30
FIELDS = ["session", "symbol", "grade", "same_oi", "note"]
EXACT = ("verified", "repaired")     # right day's OI on the session's own chain
APPROX = ("approximate",)            # right day's OI, but part of the row is estimated
SYMBOLS = ["SPX", "SPY", "QQQ", "IWM", "GLD", "TLT", "SMH", "XLK", "XLF"]


def ledger_path():
    return os.path.join(ph.default_archive(), "session_quality.csv")


def load(path=None):
    path = path or ledger_path()
    if not os.path.exists(path):
        return {}
    with open(path, newline="", encoding="utf-8") as fh:
        return {(r["session"], r["symbol"]): r for r in csv.DictReader(fh)}


def save(led, path=None):
    path = path or ledger_path()
    with open(path + ".tmp", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, FIELDS)
        w.writeheader()
        w.writerows(led[k] for k in sorted(led))
    os.replace(path + ".tmp", path)


def next_session(d):
    n = date.fromisoformat(d) + timedelta(days=1)
    while not mc.is_trading_day(n):
        n += timedelta(days=1)
    return n.isoformat()


def in_session_chain(hist, day, sym):
    """Any chain captured during `day`'s session (8:00-16:00 ET), or None."""
    root = os.path.join(hist, "intraday", day)
    for f in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        if f.startswith(sym + "__") and f.endswith(".parquet"):
            try:
                x = pd.read_parquet(os.path.join(root, f), columns=["capture_ts", "expiry", "strike", "type", "oi"])
            except Exception:       # half-written or unreadable: try the next one
                continue
            t = pd.Timestamp(str(x["capture_ts"].iloc[0]))
            t = (t.tz_localize("UTC") if t.tzinfo is None else t).tz_convert("America/New_York")
            if str(t.date()) == day and 8 <= t.hour < 16:
                return x
    return None


def book(x, spot):
    x = x[(x["strike"] / spot - 1).abs() <= 0.10]
    exp = pd.to_datetime(x["expiry"]).dt.strftime("%Y-%m-%d")
    return x.groupby([exp, x["strike"].astype(float).round(3), x["type"]])["oi"].sum()


def same_share(stored, later, spot):
    """(share of listed contracts whose open interest is equal, contracts compared)."""
    j = pd.concat([book(stored, spot), book(later, spot)], axis=1, join="inner", keys=["a", "b"])
    j = j[(j["a"] > 0) | (j["b"] > 0)]
    return (float((j["a"] == j["b"]).mean()) if len(j) else 0.0), len(j)


def stored_chain(hist, d, sym):
    for root in (os.path.join(hist, "raw"), ph.default_archive()):
        p = os.path.join(root, d, sym + ".parquet")
        if os.path.exists(p):
            return pd.read_parquet(p)
    return None


def grade(hist, d, sym, spot):
    later = in_session_chain(hist, next_session(d), sym)
    if later is None:
        return "pending", "", "waiting for the next trading day's chains"
    raw = stored_chain(hist, d, sym)
    if raw is None:
        return "unchecked", "", "no stored chain"
    share, n = same_share(raw, later, spot)
    if n < MIN_CONTRACTS:
        return "unchecked", "", f"only {n} contracts to compare"
    if share >= MATCH:
        return "verified", f"{share:.2f}", ""
    return "stale", f"{share:.2f}", "open interest is not this session's"


def update(hist=HIST, path=None):
    """Grade sessions the ledger does not hold yet. Settled grades are never changed."""
    led = load(path)
    d = pd.read_csv(os.path.join(hist, "daily_metrics.csv"), dtype={"session_date": str})
    new = 0
    for r in d.itertuples():
        k = (r.session_date, r.symbol)
        if k in led and led[k]["grade"] != "pending":
            continue
        g, share, note = grade(hist, r.session_date, r.symbol, float(r.spot))
        new += k not in led or led[k]["grade"] != g
        led[k] = dict(session=r.session_date, symbol=r.symbol, grade=g, same_oi=share, note=note)
    save(led, path)
    return led, new


def problems(sessions, path=None):
    """Rows in `sessions` graded stale, for check_quality.py (and so the heal check)."""
    return [f"{s} {d}: only {r['same_oi']} of contracts match the next day's open interest"
            for (d, s), r in sorted(load(path).items()) if d in set(sessions) and r["grade"] == "stale"]


def reach(count, last):
    d = date.fromisoformat(last)
    while count < TARGET:
        d += timedelta(days=1)
        count += mc.is_trading_day(d)
    return d.isoformat()


def report(led):
    out = [f"GOOD HISTORY toward {TARGET} sessions (right day's open interest)",
           f"{'symbol':8}{'exact':>7}{'approx':>8}{'total':>7}{'stale':>7}{'pending':>9}   {TARGET} reached"]
    for s in SYMBOLS:
        g = [(d, r["grade"]) for (d, sym), r in led.items() if sym == s]
        if not g:
            continue
        n = lambda kinds: sum(x in kinds for _, x in g)     # noqa: E731
        ex, ap, wait = n(EXACT), n(APPROX), n(("pending",))
        tot = ex + ap
        when = "yes" if tot >= TARGET else reach(tot + wait, max(d for d, _ in g))
        out.append(f"{s:8}{ex:7}{ap:8}{tot:7}{n(('stale',)):7}{wait:9}   {when}")
    out.append("exact = the session's own chain; approx = right open interest, but volatility or some strikes estimated")
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Grade stored sessions and count good ones toward 90.")
    ap.add_argument("--report", action="store_true", help="print the count without updating")
    a = ap.parse_args(argv)
    if not os.path.isdir(ph.default_archive()):
        print(f"no archive folder at {ph.default_archive()} -- nothing graded")
        return 0
    led, new = (load(), 0) if a.report else update()
    print(report(led))
    bad = [k for k, r in led.items() if r["grade"] == "stale"]
    if not a.report:
        print(f"{new} grade(s) added or settled this run")
    if bad:
        print(f"stale rows on file: {', '.join(f'{s} {d}' for d, s in sorted(bad))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
