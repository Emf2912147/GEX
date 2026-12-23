#!/usr/bin/env python3
"""sector_evening.py -- evening sector capture on the PC, with options data.

Replaces the GitHub run as the main source for history/sector (2026-12-22). GitHub
has had no options feed since 2026-11-20, so open interest, walls, IV and gamma were
blank for every name. This PC can reach Schwab, through the container that owns the
login. Run by Task Scheduler on weekdays at 6:40 PM ET ("GEX Sector Evening").

    py sector_evening.py --check    fetch the chains and report; changes nothing in history/
    py sector_evening.py            the real run: capture, rank, page, commit, push
    py sector_evening.py --force    same, even if this session is already captured

If the chains cannot be had, nothing is written: GitHub's later run then stores its
price-only copy, exactly as before. Problems go to _GEX_SECTOR_ATTENTION.txt, which
heal.py repeats in the morning check.

The raw chains stay on this PC (sector_chains*.json is gitignored). Only the figures
worked out from them are committed, and only to files git already tracks.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import market_calendar as mc
import sector_guard as sg

HERE = os.path.dirname(os.path.abspath(__file__))
SECTOR = os.path.join(HERE, "history", "sector")
CHAINS = os.path.join(HERE, "sector_chains.json")
FLAG = os.path.join(HERE, "_GEX_SECTOR_ATTENTION.txt")
LOG = os.path.join(HERE, "sector_evening_log.txt")
CONTAINER = "gex-trading-agent"
MIN_CHAINS = 0.85     # share of names that must return a chain
MIN_USABLE = 0.25     # below this the open interest is no better than GitHub's price-only copy
OI_BAND = 0.15        # tastytrade open interest is fetched for strikes this close to spot
OI_MAX_DTE = 30       # plus the monthly used for the liquidity read
MIN_AGREE = 0.80      # tastytrade must match Schwab on contracts where Schwab has a figure
AFTER_CLOSE = timedelta(minutes=45)
PATHS = ["history/sector", "docs/sector.html"]


class Stop(Exception):
    """Give up; the message goes to the log and the attention flag."""


def say(msg):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    print(line.encode("ascii", "replace").decode(), flush=True)
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def trim_log(keep=2000):
    try:
        with open(LOG, encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
        if len(lines) > keep:
            with open(LOG, "w", encoding="utf-8") as fh:
                fh.writelines(lines[-keep:])
    except OSError:
        pass


def run(cmd, timeout=600, **kw):
    p = subprocess.run(cmd, cwd=HERE, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout, **kw)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def tail(text, n=3):
    return " | ".join(l.strip() for l in text.strip().splitlines()[-n:])[:400]


def git(*args, timeout=180):
    lock = os.path.join(HERE, ".git", "index.lock")
    end = time.time() + 120
    while os.path.exists(lock) and time.time() < end:   # another job is mid-commit
        time.sleep(5)
    return run(["git", *args], timeout=timeout)


def sync():
    rc, out = git("-c", "rebase.autoStash=true", "pull", "--rebase", "origin", "main")
    if rc:
        git("rebase", "--abort")
        raise Stop(f"git pull failed: {tail(out)}")


def fetch(tickers, script=None):
    """Chains for `tickers` through the container: {TICKER: chain}. {} on failure."""
    script = script or os.path.join(HERE, "sector_chains.py")
    with open(script, "rb") as src:
        p = subprocess.run(["docker", "exec", "-i", CONTAINER, "python", "-",
                            "--tickers", ",".join(tickers)],
                           stdin=src, capture_output=True, timeout=1500)
    notes = [l for l in p.stderr.decode("utf-8", "replace").splitlines() if l.strip()]
    for l in notes[-8:]:
        say("   " + l.strip()[:200])
    try:
        return json.loads(p.stdout.decode("utf-8")).get("chains") or {}
    except ValueError:
        return {}


def fetch_all(tickers, fetcher=fetch, passes=3, pause=60):
    """Ask again for the names that did not come back."""
    got, todo = {}, list(tickers)
    for n in range(1, passes + 1):
        if n > 1:
            say(f"pass {n}: {len(todo)} name(s) still missing")
            time.sleep(pause)
        got.update(fetcher(todo))
        todo = [t for t in tickers if t not in got]
        if not todo:
            break
    return got, todo


def wanted_contracts(chains, today):
    """{ticker: {(yymmdd + C/P + strike): option}} for the contracts the figures rest on."""
    import sector_technicals as st
    out = {}
    for t, c in chains.items():
        d = c.get("data") or {}
        spot = d.get("current_price")
        rows = [(o, st.parse_option(o)) for o in d.get("options") or []]
        rows = [(o, p) for o, p in rows if p]
        if not spot or not rows:
            continue
        monthly = st.pick_expiry({p[0] for _, p in rows}, today)
        out[t] = {o["option"][-15:]: o for o, (exp, k) in rows
                  if abs(k / spot - 1) <= OI_BAND
                  and (0 <= (exp - today).days <= OI_MAX_DTE or exp == monthly)}
    return out


def apply_oi(want, oi):
    """Write tastytrade's figures over Schwab's. oi = {ticker: {key: number}}.
    Returns (patched, agreement) and changes nothing if the two sources disagree."""
    pairs = [(o, oi[t][k]) for t, m in want.items() for k, o in m.items() if k in oi.get(t, {})]
    both = [(o["open_interest"], v) for o, v in pairs if o["open_interest"] > 0]
    agree = sum(1 for a, b in both if a == b) / len(both) if both else 0.0
    if agree < MIN_AGREE:
        return 0, agree
    for o, v in pairs:
        o["open_interest"] = float(v)
        o["oi_confirmed"] = True        # so sector_technicals trusts a real zero
    return len(pairs), agree


def patch_oi(chains):
    """Fill Schwab's zeroed open interest from tastytrade. Never fatal.

    Measured 2026-12-22 on 121 names within 15% of spot: Schwab read 0 on 71% of
    in-the-money contracts against 44% out of the money, the fault first seen on the
    ETFs in November, which left half the names without usable figures."""
    try:
        import tastytrade_oi as tt
    except Exception as e:
        say(f"tastytrade not available ({type(e).__name__}) -- Schwab's open interest stands")
        return
    had_flag = os.path.exists(tt.FLAG)
    try:
        want = wanted_contracts(chains, mc.et_wall_clock(datetime.now(timezone.utc)).date())
        access = tt.get_access_token(*tt.load_env())
        streamers, failed = {}, []
        for t, m in want.items():
            try:
                listed = tt.get_streamer_symbols(access, t.replace(".", "%2F"))
            except SystemExit:
                failed.append(t)
                continue
            for occ, s in listed.items():
                # a root ending in a digit is an adjusted contract, not this one
                if occ[-15:] in m and not occ[:-15].strip()[-1:].isdigit():
                    streamers[s] = (t, occ[-15:])
        if failed:
            say(f"   tastytrade lists no chain for {','.join(failed)}")
        if not streamers:
            say("tastytrade returned no contracts -- Schwab's open interest stands")
            return
        channels = -(-len(streamers) // tt.DXLinkCollector.MAX_ITEMS_PER_CHANNEL)
        say(f"filling open interest from tastytrade: {len(streamers):,} contracts "
            f"(about {round(1.5 * channels) + 1} minutes)")

        def new_collector(symbols):
            token, url = tt.get_dxlink_token(access)
            return tt.DXLinkCollector(url, token, symbols)

        got = tt.collect_all(new_collector, list(streamers), 90 * channels, attempts=2)
        oi = {}
        for s, rec in got.items():
            try:
                v = float(rec.get("openInterest"))
            except (TypeError, ValueError):
                continue
            if s in streamers and v == v and 0 <= v < float("inf"):
                t, key = streamers[s]
                oi.setdefault(t, {})[key] = v
        n, agree = apply_oi(want, oi)
        say(f"open interest: {n:,} contracts from tastytrade; it matches Schwab on {agree:.0%} "
            f"of those where Schwab has a figure" + ("" if n else " -- too low, NOT applied"))
        if not had_flag and os.path.exists(tt.FLAG):
            os.remove(tt.FLAG)          # one name without a chain is not an outage
    except (Exception, SystemExit) as e:
        say(f"tastytrade step failed ({type(e).__name__}: {e}) -- Schwab's open interest stands")


def usable(chains):
    """(names whose open interest passes sector_technicals' own check, withheld names)."""
    import sector_technicals as st
    good, held = [], []
    for t, c in chains.items():
        d = c.get("data") or {}
        spot, opts = d.get("current_price"), d.get("options") or []
        zero, near = st.oi_integrity(spot, opts)
        (held if not near or zero > st.OI_ZERO_LIVE_MAX else good).append(t)
    return good, held


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    trim_log()
    now = datetime.now(timezone.utc)
    close, session = sg.last_close_utc(now)
    say(f"=== sector evening, session {session}{' (check only)' if a.check else ''}")
    try:
        if not a.check and not a.force:
            if now < close + AFTER_CLOSE or mc.et_wall_clock(now).date() != session:
                say("not a trading evening -- nothing to do")
                return 0
            if already_has_options(close):
                say("this session is already captured with options data -- nothing to do")
                return 0
        if importlib.util.find_spec("yfinance") is None:
            raise Stop("Python package missing: run  py -m pip install --user yfinance openpyxl")
        if mc.is_market_open(now):
            raise Stop("the market is open -- this capture is for after the close")
        if not a.check:
            sync()

        import sector_technicals as st
        tickers = [t for t, _ in st.load_universe(os.path.join(SECTOR, "sector_fundamentals.csv"), None)]
        if not tickers:
            raise Stop("no sector universe in sector_fundamentals.csv")
        say(f"fetching option chains for {len(tickers)} names (about 2-5 minutes)")
        chains, missing = fetch_all(tickers)
        if len(chains) < MIN_CHAINS * len(tickers):
            raise Stop(f"only {len(chains)} of {len(tickers)} option chains arrived "
                       f"(Schwab login or Docker?) -- nothing written")
        say(f"open interest from Schwab alone is usable on {len(usable(chains)[0])} of {len(chains)} names")
        patch_oi(chains)
        good, held = usable(chains)
        say(f"chains {len(chains)}/{len(tickers)}; open interest usable on {len(good)}, withheld on {len(held)}"
            + (f"; missing {','.join(missing)}" if missing else ""))
        if held:
            say(f"   withheld: {','.join(held)}")
        tmp = CHAINS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"fetched_utc": now.isoformat(), "chains": chains}, fh, separators=(",", ":"))
        os.replace(tmp, CHAINS)
        if a.check:
            say("check only: nothing in history/ was changed")
            return 0
        if len(good) < MIN_USABLE * len(tickers):
            raise Stop(f"open interest is usable on only {len(good)} of {len(tickers)} names -- nothing written")

        before = sg.last_capture(os.path.join(SECTOR, "sector_technicals.csv"))
        rc, out = run([sys.executable, "sector_technicals.py", "--outdir", SECTOR, "--chains", CHAINS], 900)
        say("technicals: " + tail(out, 1))
        after = sg.last_capture(os.path.join(SECTOR, "sector_technicals.csv"))
        if rc or after is None or after == before:
            raise Stop(f"sector_technicals.py failed: {tail(out)}")
        warn = []
        for name, cmd in (("candidates", ["sector_candidates.py", "--outdir", SECTOR]),
                          ("page", ["build_sector_monitor.py"])):
            rc, out = run([sys.executable, *cmd], 300)
            say(f"{name}: " + tail(out, 1))
            if rc:
                warn.append(f"{name} step failed: {tail(out)}")

        # -u: only files git already tracks, so no raw data file can slip in
        git("add", "-u", "--", *PATHS)
        rc, out = git("-c", "user.name=Sector evening (EMFS PC)", "-c", "user.email=emfiallos@gmail.com",
                      "commit", "-m", f"sector-agent: technicals with options, session {session} (PC)",
                      "--", *PATHS)
        if rc:
            raise Stop(f"commit failed: {tail(out)}")
        sync()
        rc, out = git("push", "origin", "main")
        if rc:
            raise Stop(f"push failed (commit is safe on this PC): {tail(out)}")
        say("pushed to GitHub")
        if warn:
            raise Stop("; ".join(warn))
        if os.path.exists(FLAG):
            os.remove(FLAG)
        say("=== done")
        return 0
    except Exception as e:
        msg = str(e) if isinstance(e, Stop) else f"{type(e).__name__}: {e}"
        say("PROBLEM -- " + msg)
        if not a.check:
            with open(FLAG, "w", encoding="utf-8") as fh:
                fh.write(f"{datetime.now():%Y-%m-%d %H:%M}  {msg}\n")
        return 1


def already_has_options(close):
    import pandas as pd
    p = os.path.join(SECTOR, "sector_technicals.csv")
    if not os.path.exists(p):
        return False
    d = pd.read_csv(p, usecols=["capture_ts", "atm_oi"])
    ts = pd.to_datetime(d["capture_ts"], format="mixed", utc=True)
    return bool(d.loc[ts >= pd.Timestamp(close), "atm_oi"].notna().any())


if __name__ == "__main__":
    sys.exit(main())
