#!/usr/bin/env python3
"""Fail loudly when the capture pipeline stops running.

WHY THIS EXISTS
    Every guard in this repo checks whether captured data is GOOD. None of
    them notice when no data is captured at all, because a workflow that never
    fires produces no log line, no bad row, and no failed run -- nothing to
    inspect. That has now happened twice:

        2026-09-23  intraday stopped after one 13:14 cycle, resumed 17:43 the
                    NEXT day. ~28 hours. Session 2026-09-23 is permanently
                    lost; the chain feed serves no history.
        2026-10-05  intraday stopped at 18:36 after 13 cycles. The last 85
                    minutes of the session, including the close, are gone.

    Both times the final run logged "ok=4 failed=0". Nothing broke. GitHub's
    scheduler simply stopped firing -- its own docs call scheduled runs
    best-effort, and under load they drift or are dropped.

WHAT IT DOES
    Compares what SHOULD be on disk by now against what is, and exits 1 when
    they disagree. A failing workflow emails the repo owner, which is the only
    channel that reaches you without you going to look.

    Being a separate workflow matters: it does not share a process, a step, or
    a failure mode with the thing it watches.

HONEST LIMITATION
    The watchdog is itself a scheduled workflow, so the same scheduler that
    drops intraday runs can drop this one. It cannot detect its own absence.
    What it does buy is that TWO independent schedules must fail silently
    before an outage goes unnoticed, instead of one. If you want a guarantee
    rather than an improvement, the check has to run somewhere that is not
    GitHub Actions.
"""

import argparse
import datetime as dt
import os
import sys

import pandas as pd

from market_calendar import (et_wall_clock, is_trading_day, session_close, session_for,
                             should_capture)

HERE = os.path.dirname(os.path.abspath(__file__))
HIST = os.path.join(HERE, "history")

# Eastern wall-clock time. These were UTC (13:30 / 20:00) until 2026-10-08,
# which is an hour early for the whole of winter.
OPEN_ET = dt.time(9, 30)
CLOSE_ET = dt.time(16, 0)
CADENCE_MIN = 15
# Actions drops and delays runs routinely, so demand well under the nominal
# rate. Observed good sessions land 20-27 cycles against a nominal 27; 60%
# of nominal flags a real outage without crying wolf over ordinary drift.
MIN_FRACTION = 0.60
# Rows a complete daily capture writes: one per symbol in
# gex_capture.DEFAULT_SYMBOLS (GLD and TLT added 2026-10-08, SMH and XLF
# 2026-10-15, XLK 2026-10-16).
DAILY_SYMBOLS = 9
# Longest acceptable silence mid-session. Four consecutive missed cycles.
MAX_SILENCE_MIN = 60
# Per-symbol coverage. A cycle can succeed while one symbol is refused (stale
# or Greek-less chain), which the cycle count above cannot see. XLK from
# 2026-10-16 landed in about half the day's cycles while every other symbol
# landed in all of them. Flag a symbol present in under two thirds of today's
# cycles, once enough cycles exist for the fraction to mean something.
MIN_SYMBOL_FRACTION = 2 / 3
MIN_CYCLES_FOR_SYMBOL_CHECK = 8

problems = []


def fail(msg):
    problems.append(msg)
    print(f"FAIL  {msg}")


def ok(msg):
    print(f"ok    {msg}")


def symbol_gaps(today_rows, cycles, expected=()):
    """Symbols captured in under MIN_SYMBOL_FRACTION of today's cycles.

    `expected` (symbols seen in recent sessions) catches a symbol missing from
    every cycle today; a symbol retired from the capture list drops out of it
    within a few sessions, so it does not alarm forever."""
    if cycles < MIN_CYCLES_FOR_SYMBOL_CHECK:
        return []
    counts = today_rows.groupby("symbol")["capture_ts"].nunique().to_dict()
    out = []
    for sym in sorted(set(counts) | set(expected)):
        n = counts.get(sym, 0)
        if n < cycles * MIN_SYMBOL_FRACTION:
            out.append(f"{sym} captured in only {n} of {cycles} cycles today "
                       f"(its chain served late or empty -- see "
                       f"history/intraday.log)")
    return out


def sector_coverage(path, et_now, floor=0.80, max_sessions=2):
    """[(level, message)] on the newest sector capture: its age, and the share of
    names that came with options data."""
    try:
        t = pd.read_csv(path, usecols=["capture_ts", "ticker", "atm_oi"])
    except (OSError, ValueError) as e:
        return [("fail", f"sector capture unreadable ({e})")]
    if t.empty:
        return [("fail", "sector capture file is empty")]
    ts = pd.to_datetime(t["capture_ts"], format="mixed", utc=True)
    new = t[ts == ts.max()].drop_duplicates("ticker")
    day = et_wall_clock(ts.max().to_pydatetime()).date()
    missed = sum(is_trading_day(day + dt.timedelta(days=n))
                 for n in range(1, (et_now.date() - day).days))
    out = []
    if missed >= max_sessions:
        out.append(("fail", f"sector capture is {missed} sessions old (last {day})"))
    share = float(new["atm_oi"].notna().mean())
    out.append(("ok" if share >= floor else "fail",
                f"sector options data on {share:.0%} of {len(new)} names ({day})"))
    return out


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--now", help="ISO UTC override, for testing")
    a = p.parse_args()

    now = (dt.datetime.fromisoformat(a.now) if a.now
           else dt.datetime.now(dt.timezone.utc))
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    today = now.date()
    et_now = et_wall_clock(now)
    # The intraday checks run on the EASTERN date. On the UTC date, any run
    # after 8 PM ET (midnight UTC) asked about "today" -- tomorrow in New
    # York, with no session yet -- and reported "0 intraday cycles today"
    # for a session that had in fact captured 32 of 32 (seen 2026-10-15).
    # The daily checks stay on the UTC date, as they always have.
    et_today = et_now.date()
    print(f"watchdog {now:%Y-%m-%d %H:%M} UTC ({today:%a}) = "
          f"{et_now:%Y-%m-%d %H:%M} ET\n")

    s = pd.read_csv(os.path.join(HIST, "intraday_state.csv"))
    s["ts"] = pd.to_datetime(s["capture_ts"], utc=True)
    et_dates = {t: et_wall_clock(t.to_pydatetime()).date() for t in s["ts"].unique()}
    s["et_date"] = s["ts"].map(et_dates)

    # ---- intraday ----------------------------------------------------------
    if not is_trading_day(et_today):
        ok(f"{et_today} is not an NYSE session -- intraday not expected")
    elif et_now.time() < OPEN_ET:
        ok("before the open -- intraday not expected yet")
    else:
        today_rows = s[s["et_date"] == et_today]
        cycles = today_rows["capture_ts"].nunique()

        close_et = session_close(et_today)        # 13:00 on an early close
        elapsed = (min(et_now.time(), close_et).hour * 60
                   + min(et_now.time(), close_et).minute
                   - OPEN_ET.hour * 60 - OPEN_ET.minute)
        expected = max(int(elapsed / CADENCE_MIN), 1)
        floor = max(int(expected * MIN_FRACTION), 1)

        if cycles < floor:
            fail(f"only {cycles} intraday cycles today, expected about "
                 f"{expected} by now (floor {floor})")
        else:
            ok(f"{cycles} intraday cycles today (expected ~{expected})")

        recent = sorted(d for d in s["et_date"].unique() if d < et_today)[-3:]
        expected = set(s.loc[s["et_date"].isin(recent), "symbol"])
        for msg in symbol_gaps(today_rows, cycles, expected):
            fail(msg)

        # A stall mid-session is the 2026-10-05 signature: plenty of cycles
        # banked, then silence. The count check alone would pass that.
        if len(today_rows):
            silence = (now - today_rows["ts"].max()).total_seconds() / 60
            if et_now.time() <= close_et and silence > MAX_SILENCE_MIN:
                fail(f"no capture for {silence:.0f} min "
                     f"(last {today_rows['ts'].max():%H:%M} UTC) -- "
                     f"the scheduler has stalled mid-session")
            else:
                ok(f"last capture {silence:.0f} min ago")
        elif et_now.time() > dt.time(10, 30):
            fail("no intraday rows at all today")

    # ---- daily -------------------------------------------------------------
    d = pd.read_csv(os.path.join(HIST, "daily_metrics.csv"))
    if should_capture(today):
        session = str(session_for(today))
        got = len(d[d["session_date"].astype(str) == session])
        if now.time() < dt.time(12, 30):
            ok(f"daily for session {session} not due yet")
        elif got < DAILY_SYMBOLS:
            fail(f"daily capture for session {session}: {got}/{DAILY_SYMBOLS} symbols")
        else:
            ok(f"daily capture for session {session} complete")
    else:
        ok(f"no daily capture due on {today:%a}")

    # ---- sector ------------------------------------------------------------
    # Options data was blank for every name from 2026-11-19 to 12-18 and nothing
    # said so: the file kept growing, only its options columns were empty.
    for level, msg in sector_coverage(os.path.join(HIST, "sector", "sector_technicals.csv"), et_now):
        (ok if level == "ok" else fail)(msg)

    # ---- staleness backstop -------------------------------------------------
    # Catches a multi-day outage even if the per-day logic above is somehow
    # satisfied -- the 2026-09-23 case, where the gap spanned sessions.
    last = s["et_date"].max()
    gap = sum(1 for n in range(1, (et_today - last).days + 1)
              if is_trading_day(et_today - dt.timedelta(days=n - 1)) and n > 1)
    if gap >= 2:
        fail(f"last intraday capture was {last} -- {gap} sessions with nothing")
    else:
        ok(f"last intraday capture {last}")

    print()
    if problems:
        print(f"{len(problems)} PROBLEM(S):")
        for x in problems:
            print(f"  - {x}")
        print("\nCheck history/capture.log and history/intraday.log. Data not "
              "captured cannot be recovered -- no source serves past chains.")
        return 1
    print("pipeline healthy")
    return 0


if __name__ == "__main__":
    sys.exit(main())
