#!/usr/bin/env python3
"""data_quality.py -- is a chain pull COMPLETE, and which earlier pull may judge it?

Pure checks on pull files (schwab_chains_*.json / schwab_intraday_pull.json).
Holds no market data and writes nothing.

WHY (2026-12-18): the tastytrade connection dropped after two of three
channels, 9,050 of 11,952 SPX contracts came back, and the partial book was
accepted as good. It cost session 12-17, and then, used as the next day's
baseline, made the healthy 12-18 book look 2.93x too big and rejected that too.

    py data_quality.py --check PULL [--symbols SPX]   per-symbol verdict; exit 1 if any is bad
    py data_quality.py --missing 2026-12-21           symbols with no daily row, comma separated
"""
from __future__ import annotations

import argparse
import csv
import glob
import json
import os
import re
import sys
from datetime import date

HERE = os.path.dirname(os.path.abspath(__file__))
SYMBOLS = ["SPX", "SPY", "QQQ", "IWM", "XLK", "SMH", "XLF", "GLD", "TLT"]

MIN_COVERAGE = 0.97       # contracts received / contracts listed, when the source reports it
MIN_EXPIRY_RATIO = 0.60   # an expiry this far under its earlier contract count was cut short
MIN_BASELINE_RATIO = 0.75 # a pull thinner than this vs its neighbours may not judge others
MAX_DTE = 30
LOOKBACK = 8              # earlier pulls considered as a baseline
TRUE_OI = {"tastytrade", "robinhood"}   # Schwab zeroes much in-the-money OI; these do not
INDEX_ROOTS = {"SPX", "SPXW"}           # AM- and PM-settled books share dates
# Schwab's SPX open interest used to be all zero. On 2026-12-21 it matched
# tastytrade on 11,438 of 11,438 contracts, so for SPX every source is judged
# against the same baseline; zeroed_problem() catches it if Schwab regresses.
ANY_FAMILY = {"SPX"}
MAX_EXTRA_ZERO = 0.10


def family(block):
    """Pulls are only comparable within a family: Schwab's OI against full OI
    reads as a 1.7x jump on some ETFs although nothing changed."""
    return "full" if (block or {}).get("source") in TRUE_OI else "schwab"


def pull_date(pull):
    try:
        return date.fromisoformat(str(pull.get("fetched_utc", ""))[:10])
    except ValueError:
        return None


def expiry_counts(block, asof, max_dte=MAX_DTE):
    """{(expiry, root): contracts} for expiries after `asof`, within max_dte."""
    out = {}
    for r in (block or {}).get("contracts") or []:
        try:
            exp = str(r[0])
            days = (date.fromisoformat(exp) - asof).days
        except (ValueError, TypeError, IndexError):
            continue
        if not 0 <= days <= max_dte:
            continue
        root = str(r[12]) if len(r) > 12 else ""
        # SPXO is a tiny extra product (2,940 OI against 7.2M) that tastytrade
        # lists and Schwab does not. Counting it made Schwab's whole SPX book look
        # incomplete on 2026-12-23, the one morning it was needed.
        if root.startswith("SPX") and root not in INDEX_ROOTS:
            continue
        key = (exp, root if root in INDEX_ROOTS else "")
        out[key] = out.get(key, 0) + 1
    return out


def total_oi(block):
    return sum((r[3] or 0) for r in (block or {}).get("contracts") or [] if len(r) > 3)


def block_problems(block):
    """Faults visible in the block alone."""
    if not block or not block.get("ok"):
        return ["missing or not ok"]
    bad = []
    if not block.get("contracts"):
        bad.append("no contracts")
    elif total_oi(block) <= 0:
        bad.append("open interest is zero on every contract")
    if not block.get("spot"):
        bad.append("no spot price")
    cov = block.get("coverage")
    if cov is not None and cov < MIN_COVERAGE:
        bad.append(f"only {cov:.1%} of listed contracts received")
    return bad


def compare_problems(block, asof, base, base_asof, today=False):
    """Expiries the baseline had, still alive, that are gone or cut short.

    today=False looks only at expiries after the pull date and is grounds to
    refuse. today=True looks only at the one expiring that same day: worth a log
    line, but 2026-12-16 lost it with every other expiry intact, so not a refusal."""
    old = expiry_counts(base, base_asof)
    new = expiry_counts(block, asof)
    bad = []
    for (exp, root), n in sorted(old.items()):
        d = date.fromisoformat(exp)
        if n < 20 or (d != asof if today else d <= asof):
            continue
        got = new.get((exp, root), 0)
        if got < MIN_EXPIRY_RATIO * n:
            bad.append(f"{root + ' ' if root else ''}{exp}: {got:,} contracts vs {n:,} before")
    return bad


def zeroed_problem(block, base):
    """Contracts that carried open interest in the baseline and read 0 now."""
    key = lambda r: (str(r[0]), r[1], r[2], r[12] if len(r) > 12 else "")
    old = {key(r): (r[3] or 0) for r in (base or {}).get("contracts") or []}
    live = [(r[3] or 0) for r in (block or {}).get("contracts") or [] if old.get(key(r), 0) > 0]
    if len(live) < 200:
        return []
    share = sum(1 for x in live if x == 0) / len(live)
    return [f"open interest reads 0 on {share:.0%} of contracts that had some"] if share > MAX_EXTRA_ZERO else []


_cache = {}


def load_pull(path):
    """Parsed pull, or None when empty/unreadable (2026-11-30's file is 0 bytes)."""
    if path not in _cache:
        try:
            with open(path, encoding="utf-8") as fh:
                _cache[path] = json.load(fh)
        except (OSError, ValueError):
            _cache[path] = None
    return _cache[path]


def older_pulls(pull_dir, session, fetched_utc):
    """Newest first: pull files for sessions before `session`, fetched before this one."""
    cut = str(session).replace("-", "")
    out = []
    for p in sorted(glob.glob(os.path.join(pull_dir, "schwab_chains_*.json")), reverse=True):
        m = re.search(r"schwab_chains_(\d{8})\.json$", p)
        if not m or m.group(1) >= cut:
            continue
        d = load_pull(p)
        if d and pull_date(d) and str(d["fetched_utc"]) < str(fetched_utc):
            out.append(p)
        if len(out) >= LOOKBACK:
            break
    return out


def baseline_for(symbol, block, pull_dir, session, fetched_utc):
    """(path, block, asof, notes): the newest earlier pull of the same family that is
    itself complete. path None = nothing suitable."""
    notes, cands = [], []
    for p in older_pulls(pull_dir, session, fetched_utc):
        d = load_pull(p)
        b = (d.get("symbols") or {}).get(symbol)
        if b and b.get("ok") and (symbol in ANY_FAMILY or family(b) == family(block)):
            asof = pull_date(d)
            cands.append((p, b, asof, sum(expiry_counts(b, asof).values())))
    counts = sorted(c[3] for c in cands)
    typical = counts[len(counts) // 2] if counts else 0
    for i, (p, b, asof, n) in enumerate(cands):
        why = block_problems(b)
        if not why and len(cands) >= 3 and n < MIN_BASELINE_RATIO * typical:
            why = [f"{n:,} contracts vs a typical {typical:,}"]
        if not why and i + 1 < len(cands):
            _, b2, asof2, _ = cands[i + 1]
            why = compare_problems(b, asof, b2, asof2)
        if why:
            notes.append(f"{os.path.basename(p)} not used as baseline ({why[0]})")
            continue
        return p, b, asof, notes
    return None, None, None, notes


def missing_symbols(session, histdir, symbols=SYMBOLS):
    have = set()
    path = os.path.join(histdir, "daily_metrics.csv")
    if os.path.exists(path):
        with open(path, newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                if r.get("session_date") == str(session):
                    have.add(r.get("symbol"))
    return [s for s in symbols if s not in have]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--check", metavar="PULL")
    g.add_argument("--missing", metavar="SESSION")
    ap.add_argument("--symbols", default=",".join(SYMBOLS))
    ap.add_argument("--full-feed", action="store_true",
                    help="with --check: a Schwab block counts as bad (its gamma is rounded, so "
                         "net GEX comes out on a different basis; fine only as a last resort)")
    ap.add_argument("--outdir", default=os.path.join(HERE, "history"))
    a = ap.parse_args(argv)
    syms = [s.strip().upper() for s in a.symbols.split(",") if s.strip()]
    if a.missing:
        print(",".join(missing_symbols(a.missing, a.outdir, syms)) or "NONE")
        return 0
    pull = load_pull(a.check) or {}
    rc = 0
    for s in syms:
        b = (pull.get("symbols") or {}).get(s)
        bad = block_problems(b)
        if a.full_feed and not bad and family(b) != "full":
            bad = ["still Schwab's own block"]
        print(f"{s}: {'OK' if not bad else 'BAD -- ' + '; '.join(bad)}")
        rc |= bool(bad)
    return rc


if __name__ == "__main__":
    sys.exit(main())
