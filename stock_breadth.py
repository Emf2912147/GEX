#!/usr/bin/env python3
"""How many S&P 500 stocks close above their 20, 50, 100 and 200-day averages.

Reads the daily member files the EMF monitor keeps beside this repo
(NMT GEX/data/members, one CSV per stock) and never writes there. Only the
counts are published. Averages are simple; the EMF monitor's own two
percentages use exponential averages, so they differ slightly.
"""
from __future__ import annotations

import csv
import glob
import json
import os
from collections import Counter
from datetime import date

import market_risk as mr

WINDOWS, MONTH = (20, 50, 100, 200), 20
MIN_STOCKS = 400            # fewer than this is a broken download, not a market
TAIL = 32768                # about 500 sessions; the files go back 20 years


def members_dir():
    here = os.path.dirname(os.path.abspath(__file__))
    return os.environ.get("EMF_MEMBERS_DIR") or os.path.join(os.path.dirname(here), "NMT GEX", "data", "members")


def closes(path):
    """[(date, close)] on weekdays, oldest first, on today's share count.

    The member files are extended a month at a time, so closes from before a
    split stay on the old share count (SNDK, 8 for 1, 2026-10-20). An overnight
    gap within 5% of a whole-number ratio is taken as a split."""
    with open(path, "rb") as fh:
        size = fh.seek(0, os.SEEK_END)
        fh.seek(max(0, size - TAIL))
        lines = fh.read().decode("utf-8", "replace").splitlines()
    rows = {}
    for r in csv.reader(lines[1:]):       # first line is the header or cut short
        try:
            if date.fromisoformat(r[0]).weekday() < 5:
                rows[r[0]] = (float(r[1]), float(r[4]))
        except (ValueError, IndexError):
            continue
    days = sorted(rows)
    out, k = [], 1.0
    for i in range(len(days) - 1, -1, -1):
        o, c = rows[days[i]]
        out.append((days[i], c * k))
        prev = rows[days[i - 1]][1] if i else 0
        if prev > 0 and o > 0:
            q = max(o / prev, prev / o)
            if round(q) >= 2 and abs(q / round(q) - 1) <= 0.05:
                k *= round(q) if o > prev else 1 / round(q)
    return out[::-1]


def compute(series):
    """series: {ticker: [(date, close)]}. None unless most stocks are present."""
    series = {t: s for t, s in series.items() if s}
    if not series:
        return None
    asof = Counter(s[-1][0] for s in series.values()).most_common(1)[0][0]
    live = {t: [c for _, c in s] for t, s in series.items() if s[-1][0] == asof}
    if len(live) < MIN_STOCKS:
        return None

    def count(n, back):
        above = of = 0
        for c in live.values():
            c = c[:len(c) - back]
            if len(c) >= n:
                of += 1
                above += c[-1] > sum(c[-n:]) / n
        return above, of
    out = []
    for n in WINDOWS:
        (a, of), (pa, pof) = count(n, 0), count(n, MONTH)
        out.append({"days": n, "above": a, "of": of, "month_ago": pa, "month_ago_of": pof})
    return {"asof": asof, "stocks": len(live), "windows": out}


def breadth_block(docsdir=None, folder=None, now=None):
    if docsdir:                            # one read per session is enough
        try:
            with open(os.path.join(docsdir, "latest.json"), encoding="utf-8") as fh:
                prev = (json.load(fh).get("market") or {}).get("stock_breadth")
            if prev and prev["asof"] == str(mr.last_session(now)):
                return prev
        except (OSError, ValueError, KeyError):
            pass
    files = glob.glob(os.path.join(folder or members_dir(), "*.csv"))
    return compute({os.path.basename(f)[:-4]: closes(f) for f in files}) if files else None
