#!/usr/bin/env python3
"""recover_session.py -- fill a hole left by this morning's daily capture.

Called by schwab_intraday_auto.bat each cycle, right after the pull. Normally it
finds nothing missing and exits at once. If a symbol has no daily row for the last
settled session, it rebuilds it from THIS pull: open interest is published once,
before the open, and does not change during the day, so an intraday pull still
carries the settled book of the session before. (Checked 2026-12-21: 6,300 of
6,300 overlapping SPX contracts identical.) Unlike heal.py it has the full strike
range and both SPX roots, and stores the raw chain.

The row goes through schwab_daily.py, so the completeness check, the vintage check
and the official-close rule all still apply. IV is the intraday reading, so the flip
is slightly approximate; the session is noted in history/RECONSTRUCTED_SESSIONS.txt.

    py recover_session.py --pull schwab_intraday_pull.json [--dry-run]

Never runs git. On success leaves _GEX_RECOVERED.txt so the bat commits the row.
Always exits 0: it must never cost the intraday capture its cycle.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import data_quality as dq
import market_calendar as mc

HERE = os.path.dirname(os.path.abspath(__file__))
HIST = os.path.join(HERE, "history")
MARKER = os.path.join(HERE, "_GEX_RECOVERED.txt")
START_MIN, END_MIN = 9 * 60 + 25, 15 * 60 + 30   # ET; later, today's own expiry starts to matter


def plan(now_et, pull, histdir):
    """(session, [symbols]) worth trying now, or (None, reason)."""
    today = now_et.date()
    minute = now_et.hour * 60 + now_et.minute
    if not mc.is_trading_day(today) or not START_MIN <= minute <= END_MIN:
        return None, "outside the recovery window"
    if dq.pull_date(pull) != today:
        return None, "the pull is not from today"
    session = mc.prev_trading_day(today).isoformat()
    missing = dq.missing_symbols(session, histdir)
    if not missing:
        return None, "nothing missing"
    todo = []
    for s in missing:
        bad = dq.block_problems((pull.get("symbols") or {}).get(s))
        if bad:
            print(f"recover: {s} {session} is missing, but this pull cannot supply it ({bad[0]})")
        else:
            todo.append(s)
    return (session, todo) if todo else (None, f"{','.join(missing)} still missing for {session}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--pull", required=True)
    ap.add_argument("--pull-dir", default=os.path.join(HERE, "..", "PROJECTS", "gex-trading-agent"))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    try:
        now_et = datetime.now(ZoneInfo("America/New_York"))
        session, todo = plan(now_et, dq.load_pull(a.pull) or {}, HIST)
        if session is None:
            print(f"recover: {todo}")
            return 0
        print(f"recover: rebuilding {','.join(todo)} for {session} from this pull")
        cmd = [sys.executable, os.path.join(HERE, "schwab_daily.py"), a.pull, "--session", session,
               "--symbols", *todo, "--pull-dir", a.pull_dir, "--late", "--tastytrade-oi"]
        if not a.dry_run:
            cmd.append("--write")
        subprocess.run(cmd, cwd=HERE, timeout=900)
        if a.dry_run:
            return 0
        still = dq.missing_symbols(session, HIST, todo)
        done = [s for s in todo if s not in still]
        if done:
            stamp = now_et.strftime("%Y-%m-%d %H:%M")
            line = (f"{stamp}  recover_session.py rebuilt session {session} ({','.join(done)}) from the "
                    f"intraday pull of {now_et.date()}: settled OI, full strike range, intraday IV. "
                    f"Raw chain stored.")
            with open(os.path.join(HIST, "RECONSTRUCTED_SESSIONS.txt"), "a", encoding="utf-8") as fh:
                fh.write("\n" + line + "\n")
            with open(MARKER, "w", encoding="utf-8") as fh:
                fh.write(line + "\n")
            print(f"recover: DONE {','.join(done)}")
        if still:
            print(f"recover: {','.join(still)} refused, see above; next cycle tries again")
    except (Exception, SystemExit) as e:
        print(f"recover: failed ({type(e).__name__}: {e}) -- intraday capture continues")
    return 0


if __name__ == "__main__":
    sys.exit(main())
