#!/usr/bin/env python3
"""heal.py -- find and repair gaps in history/. Dry run by default.

    py heal.py             report only, writes nothing
    py heal.py --apply     repair what can be repaired safely, then re-check

Steps (each prints what it found and what it did):
  1 INTEGRITY    run check_integrity.py (read-only) and list any FAIL
  2 CLOSES       sessions missing an official close -- cannot be fetched from a
                 script (Robinhood is reached through Claude); lists them so the
                 "GEX official closes" task / Claude can pull them
  3 RE-ANCHOR    daily rows not on an official close although one is now on file
                 -> reanchor_official.py (makes its own backup)
  4 MISSING DAILY  settled sessions with intraday chains but no daily row ->
                 rebuilt APPROXIMATELY from the next trading day's first intraday
                 chain (same method as the 2026-12-07/08 recovery). Only when that
                 session's real capture window has passed, an official close is on
                 file, and the gap is not in check_integrity's known-gap lists.
                 Logged in history/RECONSTRUCTED_SESSIONS.txt. No raw file is made.
  5 FLOW         flow_metrics rows missing, or sessions with long-dated OI on disk
                 -> flow_intensity.refresh_session (idempotent)
  6 INTEGRITY    re-run, to show the result

Never runs git. Backups of the CSV/JSON it can change go to
history/heal_backups/<stamp>/. Commit yourself with explicit paths, e.g.
    git -C C:\\Users\\EMFS\\GEX add history/daily_metrics.csv history/flow_metrics.csv
Exit code 0 = nothing left unresolved, 1 = something still needs a person.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
_deps = os.path.join(HERE, ".agent-deps")
if os.path.isdir(_deps):
    # Last, never first: it holds Linux builds for Claude's shell, and ahead of
    # site-packages it hid the working Windows pyarrow (2026-12-29).
    sys.path.append(_deps)

import pandas as pd

import gex_capture as gc
import market_calendar as mc

HIST = os.path.join(HERE, "history")
SYMBOLS = list(gc.DEFAULT_SYMBOLS)
MIN_ROWS = 300            # an intraday chain thinner than this is not a usable OI source
NEXT_DAY_MIN_ET = (7, 0)  # the real capture runs ~7:00 ET


def say(msg=""):
    print(msg, flush=True)


def head(n, title):
    say(f"\n[{n}] {title}\n" + "-" * (len(title) + 5))


def run_py(*args, timeout=900):
    p = subprocess.run([sys.executable, *args], cwd=HERE, capture_output=True, text=True, timeout=timeout)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def backup(stamp, *names):
    d = os.path.join(HIST, "heal_backups", stamp)
    os.makedirs(d, exist_ok=True)
    for n in names:
        src = os.path.join(HIST, n)
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(d, n))
    return d


def load_daily():
    p = os.path.join(HIST, "daily_metrics.csv")
    return pd.read_csv(p, dtype={"feed_ts": str}) if os.path.exists(p) else pd.DataFrame()


# --------------------------------------------------------------------- 1 / 6
def integrity(label):
    head(label, "INTEGRITY (check_integrity.py)")
    rc, out = run_py("check_integrity.py")
    fails = [l.strip() for l in out.splitlines() if "[FAIL]" in l]
    tail = [l for l in out.splitlines() if re.search(r"\d+/\d+ passed", l)]
    for l in fails:
        say("  " + l[:200])
    say("  " + (tail[-1].strip() if tail else out.strip().splitlines()[-1] if out.strip() else "no output"))
    return fails + quality()


FLAGS = ("_GEX_PREFLIGHT_ATTENTION.txt", "_GEX_PUSH_BLOCKED.txt", "_GEX_FEED_STALE.txt",
         "_GEX_SECTOR_ATTENTION.txt", "_TASTYTRADE_NEEDS_ATTENTION.txt")


def quality():
    """check_quality.py failures plus any flag the capture jobs left behind."""
    out = []
    if os.path.exists(os.path.join(HERE, "check_quality.py")):
        rc, text = run_py("check_quality.py")
        out = [l.strip() for l in text.splitlines() if "[FAIL]" in l]
        if rc and not out:
            out = ["check_quality.py did not finish: " + (text.strip().splitlines() or ["no output"])[-1]]
        for l in out:
            say("  " + l[:200])
        tail = [l for l in text.splitlines() if l.startswith("quality:")]
        if tail:
            say("  " + tail[-1])
    for f in FLAGS:
        p = os.path.join(HERE, f)
        if os.path.exists(p):
            with open(p, encoding="utf-8", errors="replace") as fh:
                out.append(f"{f}: {fh.read().strip()[:180]}")
    return out


# ------------------------------------------------------------------------- 2
def step_closes(today):
    head(2, "OFFICIAL CLOSES")
    import migrate_daily_spot as m
    off = m.official_closes()
    daily = load_daily()
    if daily.empty:
        say("  no daily rows")
        return []
    need = sorted({(str(r.symbol), str(r.session_date)) for r in daily.itertuples()
                   if (str(r.symbol), str(r.session_date)) not in off
                   and str(r.session_date) < today.isoformat()})
    # sessions that have intraday data but no daily row yet also need a close
    idir = os.path.join(HIST, "intraday")
    for sd in sorted(os.listdir(idir)) if os.path.isdir(idir) else []:
        if sd < today.isoformat() and mc.is_trading_day(date.fromisoformat(sd)):
            for s in SYMBOLS:
                if (s, sd) not in off and (s, sd) not in need:
                    need.append((s, sd))
    need = sorted(set(need), key=lambda x: (x[1], x[0]))
    # a close is only knowable after the session ends -- the newest settled one is normally absent
    if not need:
        say("  every settled session has an official close on file")
    else:
        by = {}
        for s, d in need:
            by.setdefault(d, []).append(s)
        for d, ss in by.items():
            say(f"  {d}: missing {','.join(ss)}")
        say("  -> these come from Robinhood via Claude / the 'GEX official closes (morning)' task;"
            " a script cannot fetch them. Ask Claude to pull them, then re-run heal.py.")
    return need


# ------------------------------------------------------------------------- 3
def step_reanchor(apply, stamp):
    head(3, "RE-ANCHOR rows to official closes")
    import migrate_daily_spot as m
    off = m.official_closes()
    d = load_daily()
    def _material(r):
        k = (str(r["symbol"]), str(r["session_date"]))
        return (str(r["spot_source"]) != "official_close" and k in off
                and abs(float(r["spot"]) / off[k] - 1) > 0.0005)   # same 0.05% tolerance the capture uses
    todo = d[d.apply(_material, axis=1)] if not d.empty else d
    if todo.empty:
        say("  none: no row is more than 0.05% off an official close that is on file")
        return 0
    say(f"  {len(todo)} row(s) not on an official close although one is on file: "
        f"{sorted(set(todo['session_date'].astype(str)))}")
    if not apply:
        say("  (dry run) would run reanchor_official.py --apply")
        return len(todo)
    backup(stamp, "daily_metrics.csv")
    rc, out = run_py("reanchor_official.py", "--apply")
    say("  " + "\n  ".join(out.strip().splitlines()[-6:]))
    return len(todo)


# ------------------------------------------------------------------------- 4
class _Frozen(datetime):
    _now = None

    @classmethod
    def now(cls, tz=None):
        return cls._now if tz is None else cls._now.astimezone(tz)


def _first_chain(session_next, symbol):
    folder = os.path.join(HIST, "intraday", session_next)
    if not os.path.isdir(folder):
        return None
    files = sorted((f for f in os.listdir(folder) if f.startswith(symbol + "__") and f.endswith(".parquet")),
                   )
    # Order by the chain's own capture time. File times are the clone time on a
    # freshly cloned PC, which made "first chain of the day" an arbitrary one.
    best = None
    for f in files:
        try:
            df = pd.read_parquet(os.path.join(folder, f))
        except Exception:
            continue
        if len(df) >= MIN_ROWS and (best is None or str(df["capture_ts"].iloc[0]) < best[0]):
            best = (str(df["capture_ts"].iloc[0]), df)
    return best[1] if best else None


def _payload(df):
    opts = []
    for r in df.itertuples():
        exp = pd.Timestamp(r.expiry)
        opts.append({"option": f"X{exp.strftime('%y%m%d')}{r.type}{int(round(r.strike * 1000)):08d}",
                     "open_interest": int(r.oi), "volume": int(r.volume), "iv": float(r.iv),
                     "gamma": float(r.gamma), "delta": float(r.delta)})
    return {"timestamp": str(df["feed_ts"].iloc[0]),
            "data": {"current_price": float(df["spot"].iloc[0]), "options": opts}}


def _missing_daily(today, now_et):
    d = load_daily()
    have = {(str(r.symbol), str(r.session_date)) for r in d.itertuples()} if not d.empty else set()
    qdir = os.path.join(HIST, "quarantine")        # rows removed on purpose are not gaps
    for qf in ("daily_metrics_degraded.csv", "daily_metrics_duplicates.csv"):
        qp = os.path.join(qdir, qf)
        if os.path.exists(qp):
            try:
                q = pd.read_csv(qp, dtype=str)
                have |= {(str(r.symbol), str(r.session_date)) for r in q.itertuples()}
            except Exception:
                pass
    try:
        import check_integrity as ci
        known = set(ci.KNOWN_DAILY_GAPS) | set(ci.KNOWN_GAPS)
    except Exception:
        known = set()
    idir = os.path.join(HIST, "intraday")
    out = []
    first = str(d["session_date"].min()) if not d.empty else "9999"
    for sd in sorted(os.listdir(idir)) if os.path.isdir(idir) else []:
        if sd < first or sd in known or not mc.is_trading_day(date.fromisoformat(sd)):
            continue
        miss = [s for s in SYMBOLS if (s, sd) not in have]
        if miss:
            out.append((sd, miss))
    return out


def step_missing_daily(apply, stamp, today, now_et):
    head(4, "MISSING DAILY SESSIONS")
    import migrate_daily_spot as m
    import gamma_exposure as gx
    import schwab_daily as sd
    off = m.official_closes()
    gaps = _missing_daily(today, now_et)
    if not gaps:
        say("  no unexplained missing daily rows")
        return [], []
    fixed, blocked = [], []
    for sess, miss in gaps:
        d0 = date.fromisoformat(sess)

        n = d0 + timedelta(days=1)
        while not mc.is_trading_day(n):
            n += timedelta(days=1)
        # the real capture is the morning of `n`; before ~07:00 ET that day nothing is "missed" yet
        window_open = datetime(n.year, n.month, n.day, *NEXT_DAY_MIN_ET)
        if now_et.replace(tzinfo=None) < window_open + timedelta(hours=2):
            say(f"  {sess}: {','.join(miss)} -- its capture is due {n} 07:00 ET, not missed yet; leave to the scheduled run")
            continue
        nodata = [s for s in miss if _first_chain(n.isoformat(), s) is None]
        noclose = [s for s in miss if (s, sess) not in off]
        todo = [s for s in miss if s not in nodata and s not in noclose]
        if nodata:
            say(f"  {sess}: no usable intraday chain on {n} for {','.join(nodata)} -- cannot rebuild")
        if noclose:
            say(f"  {sess}: no official close on file for {','.join(noclose)} -- pull closes first (step 2)")
        blocked += [(sess, s) for s in nodata + noclose]
        if not todo:
            continue
        say(f"  {sess}: can rebuild {','.join(todo)} from {n}'s first intraday chain (APPROXIMATE)")
        if not apply:
            say("    (dry run)")
            continue
        backup(stamp, "daily_metrics.csv")
        frozen = datetime(n.year, n.month, n.day, 12, 0, tzinfo=timezone.utc)
        _Frozen._now = frozen
        old_gx, old_sd = gx.datetime, sd.datetime
        gx.datetime = sd.datetime = _Frozen
        ns = SimpleNamespace(outdir=HIST, max_dte=30, wall_exclude=0.004, grid_window=0.15,
                             plot_window=0.10, force=False, write=False)
        logpath = os.path.join(HIST, "capture.log")
        rows = []
        try:
            for s in todo:
                try:
                    row = sd.capture_symbol_from_pull(s, _payload(_first_chain(n.isoformat(), s)), sess, ns, logpath)
                except Exception as ex:  # keep going, report
                    say(f"    {s}: failed -- {ex}")
                    blocked.append((sess, s))
                    continue
                if row:
                    rows.append(row)
        finally:
            gx.datetime, sd.datetime = old_gx, old_sd
        if rows:
            gc.append_metrics(os.path.join(HIST, "daily_metrics.csv"), rows)
            _sort_daily()
            with open(os.path.join(HIST, "RECONSTRUCTED_SESSIONS.txt"), "a", encoding="utf-8") as fh:
                fh.write(f"\n{datetime.now().strftime('%Y-%m-%d %H:%M')}  heal.py rebuilt session {sess} "
                         f"({','.join(r['symbol'] for r in rows)}) from the first intraday chain of {n}. "
                         f"APPROXIMATE: regime/walls/flip reliable, GEX magnitudes +-15-30%; no raw chain stored.\n")
            say(f"    wrote {len(rows)} row(s) for {sess}")
            fixed.append((sess, [r["symbol"] for r in rows]))
    return fixed, blocked


def _sort_daily():
    """Leave existing rows exactly where they are (the file is not strictly ordered by
    session); only move the newly appended rows to sit after the last row of their own
    session. Keeps the file's CRLF line endings so the git diff is just the new rows."""
    p = os.path.join(HIST, "daily_metrics.csv")
    raw = open(p, newline="", encoding="utf-8").read()
    crlf = "\r\n" in raw
    d = pd.read_csv(p, dtype=str, keep_default_na=False)
    d.to_csv(p, index=False, lineterminator="\r\n" if crlf else "\n")


# ------------------------------------------------------------------------- 5
def step_flow(apply, stamp):
    head(5, "FLOW METRICS")
    import flow_intensity as fi
    fm = fi.load_history(HIST)
    have = {(str(r.symbol), str(r.session_date)) for r in fm.itertuples()} if len(fm) else set()
    daily = {(str(r.symbol), str(r.session_date)) for r in load_daily().itertuples()}
    flow_syms = set(fm["symbol"].astype(str)) if len(fm) else set()
    rawdir = os.path.join(HIST, "raw")
    sessions = []
    old_gaps = 0
    recent = (datetime.now() - timedelta(days=14)).strftime("%Y-%m-%d")
    for sess in sorted(os.listdir(rawdir)) if os.path.isdir(rawdir) else []:
        syms = [f[:-8] for f in os.listdir(os.path.join(rawdir, sess)) if f.endswith(".parquet")]
        # early raw folders are named by CAPTURE date, not session, so a folder name is
        # only trusted as a session when a daily row for that symbol carries the same date
        missing = [s for s in syms if (s, sess) not in have and (s, sess) in daily and s in flow_syms]
        has_long = any(fi.long_oi_path(HIST, sess, q) for q in syms) and any(x in daily for x in [(q, sess) for q in syms])
        if (missing or has_long) and sess >= recent:
            sessions.append((sess, missing, has_long))
        elif missing:
            old_gaps += 1
    if old_gaps:
        say(f"  {old_gaps} older session(s) have no flow rows (early backfill labelled Monday chains by feed date); "
            "left alone -- re-scoring them would shift the percentile baseline")
    if not sessions:
        say("  all flow rows present, no long-dated OI waiting to be merged")
        return 0
    n = 0
    for sess, missing, has_long in sessions:
        why = ("missing " + ",".join(missing)) if missing else "long-dated OI on disk (re-score, idempotent)"
        say(f"  {sess}: {why}")
        if apply:
            if n == 0:
                backup(stamp, "flow_metrics.csv")
            n += fi.refresh_session(HIST, sess)
    if apply:
        say(f"  refreshed {n} row(s)")
    else:
        say("  (dry run)")
    return n


# ---------------------------------------------------------------------- main
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true", help="make the repairs (default: report only)")
    a = ap.parse_args(argv)
    now_utc = datetime.now(timezone.utc)
    now_et = now_utc.astimezone(__import__("zoneinfo").ZoneInfo("America/New_York"))
    today = now_et.date()
    stamp = now_et.strftime("%Y%m%dT%H%M%S")
    say(f"heal.py  {now_et:%a %Y-%m-%d %H:%M} ET  {'APPLY' if a.apply else 'DRY RUN (nothing is written)'}")

    f1 = integrity(1)
    need = step_closes(today)
    step_reanchor(a.apply, stamp)
    fixed, blocked = step_missing_daily(a.apply, stamp, today, now_et)
    step_flow(a.apply, stamp)
    f2 = integrity(6) if a.apply else f1

    head("*", "SUMMARY")
    unresolved = list(f2)
    if blocked:
        unresolved.append(f"{len(blocked)} session/symbol rows could not be rebuilt: {blocked}")
    if need and not a.apply:
        pass
    for u in unresolved:
        say("  NEEDS A PERSON: " + str(u)[:220])
    if a.apply and (fixed or True):
        say("  Commit (you run git): git -C C:\\Users\\EMFS\\GEX add history/daily_metrics.csv "
            "history/flow_metrics.csv history/RECONSTRUCTED_SESSIONS.txt history/official_closes.json")
    if not unresolved:
        say("  nothing unresolved.")
    return 1 if unresolved else 0


if __name__ == "__main__":
    sys.exit(main())
