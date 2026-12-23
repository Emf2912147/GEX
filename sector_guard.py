#!/usr/bin/env python3
"""sector_guard.py -- should the GitHub sector run do anything?

The PC now captures the sector names each evening WITH options data
(sector_evening.py); GitHub cannot reach an options feed and is only the
price-only stand-in for an evening the PC missed. A stand-in written after the PC's
capture would become the newest one and blank the options columns again.

The old rule, "skip if the last capture is under 4 hours old", also failed on its
own terms: GitHub starts these jobs hours late, so the backup run kept landing just
past the limit and stored a second copy (14 of 22 run days to 2026-12-22).

New rule: skip if there is a capture from after the last session's close, however
long ago. Prints skip= and rescore= for GITHUB_OUTPUT. rescore is true when the
technicals are current but newer fundamentals have not been ranked yet (Fridays).
"""
from __future__ import annotations

import csv
import os
import sys
from datetime import datetime, timedelta, timezone

import market_calendar as mc

HERE = os.path.dirname(os.path.abspath(__file__))
SECTOR = os.path.join(HERE, "history", "sector")


def last_close_utc(now):
    """UTC time of the latest NYSE close at or before `now`."""
    et = mc.et_wall_clock(now)
    d = et.date()
    if not mc.is_trading_day(d) or et < datetime.combine(d, mc.session_close(d)):
        d = mc.prev_trading_day(d)
    return (datetime.combine(d, mc.session_close(d)) - mc.et_offset(d)).replace(tzinfo=timezone.utc), d


def last_capture(path):
    """Newest capture_ts in the file, or None."""
    best = None
    try:
        with open(path, newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                try:
                    ts = datetime.fromisoformat(str(r["capture_ts"]).replace("Z", "+00:00"))
                except (KeyError, ValueError):
                    continue
                ts = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
                best = ts if best is None or ts > best else best
    except OSError:
        pass
    return best


def decide(now, sector=SECTOR):
    close, session = last_close_utc(now)
    tech = last_capture(os.path.join(sector, "sector_technicals.csv"))
    fund = last_capture(os.path.join(sector, "sector_fundamentals.csv"))
    ranked = last_capture(os.path.join(sector, "sector_candidates_stock.csv"))
    skip = bool(tech and tech >= close)
    rescore = bool(skip and fund and (ranked is None or fund > ranked))
    return skip, rescore, f"session {session}, last capture {tech}, fundamentals {fund}, ranked {ranked}"


def main():
    try:
        skip, rescore, why = decide(datetime.now(timezone.utc))
    except Exception as e:                      # never lose a run to the guard
        skip, rescore, why = False, False, f"guard failed ({type(e).__name__}: {e}) -> run"
    print(f"{why} -> skip={skip} rescore={rescore}")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
            fh.write(f"skip={'true' if skip else 'false'}\nrescore={'true' if rescore else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
