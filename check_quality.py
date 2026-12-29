#!/usr/bin/env python3
"""check_quality.py -- are the newest daily rows built from the right, whole book?

Read-only companion to check_integrity.py. That script audits the shape of the
whole history; this one looks inside the last few sessions' chains, where the
2026-12-17/18 SPX faults were and nothing looked. heal.py runs both, so the
morning heal check reports a failure here as NEEDS A PERSON.

Exit 0 = all pass, 1 = at least one FAIL.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import date

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import pandas as pd

import data_quality as dq

HIST = os.path.join(HERE, "history")
SESSIONS = 5

# (symbol, session) judged and accepted, with the reason. Keep it short.
ACCEPTED = {
    ("SPX", "2026-12-17"),  # rebuilt 2026-12-21: AM-settled 12-18 expiry and far strikes unrecoverable
}

results = []


def check(name, bad):
    results.append((not bad, name))
    print(f"  [{'PASS' if not bad else 'FAIL'}] {name}" + (f" -- {'; '.join(bad[:4])}" if bad else "")
          + (f"; +{len(bad) - 4} more" if len(bad) > 4 else ""))


def read_raw(hist, session, sym):
    base = os.path.join(hist, "raw", session, sym)
    if os.path.exists(base + ".parquet"):
        return pd.read_parquet(base + ".parquet")
    if os.path.exists(base + ".csv.gz"):
        return pd.read_csv(base + ".csv.gz")
    return None


def by_expiry(raw):
    r = raw[raw["dte"] <= dq.MAX_DTE]
    return pd.to_datetime(r["expiry"], utc=True).dt.date.value_counts().to_dict()


def main(hist=HIST):
    results.clear()
    d = pd.read_csv(os.path.join(hist, "daily_metrics.csv"), dtype={"feed_ts": str})
    d["session_date"] = d["session_date"].astype(str)
    sess = sorted(d["session_date"].unique())[-(SESSIONS + 1):]
    recent = sess[1:]
    print(f"\nQUALITY of the last {len(recent)} daily sessions ({recent[0]} to {recent[-1]})")

    have = set(zip(d["symbol"], d["session_date"]))
    check("every symbol has a row in every recent session",
          [f"{s} {x}" for x in recent for s in dq.SYMBOLS
           if (s, x) not in have and (s, x) not in ACCEPTED])

    raws = {}
    no_raw, short, iv_bad = [], [], []
    for x in sess:
        for s in dq.SYMBOLS:
            if (s, x) in have:
                try:
                    raws[s, x] = read_raw(hist, x, s)
                except Exception as e:
                    raws[s, x] = None
                    print(f"         {s} {x}: chain unreadable ({type(e).__name__})")
    for i, x in enumerate(recent, 1):
        for s in dq.SYMBOLS:
            if (s, x) not in have or (s, x) in ACCEPTED:
                continue
            r = raws.get((s, x))
            if r is None:
                no_raw.append(f"{s} {x}")
                continue
            iv = r.loc[(r["iv"] > 0) & (r["dte"] <= dq.MAX_DTE), "iv"]
            if iv.empty or not 0.03 <= float(iv.median()) <= 1.5:
                iv_bad.append(f"{s} {x} median {float(iv.median()) if len(iv) else 0:.4f}")
            prev = next((raws[s, p] for p in reversed(sess[:i])
                         if raws.get((s, p)) is not None and (s, p) not in ACCEPTED), None)
            if prev is None:
                continue
            old, new = by_expiry(prev), by_expiry(r)
            # an expiry on or before the capture morning may be gone; later ones may not
            asof = date.fromisoformat(str(r["feed_ts"].iloc[0]).split("schwab:")[-1][:10])
            for exp, n in sorted(old.items()):
                if exp > asof and n >= 20 and new.get(exp, 0) < dq.MIN_EXPIRY_RATIO * n:
                    short.append(f"{s} {x}: expiry {exp} has {new.get(exp, 0)} contracts, {n} before")
    check("a stored chain behind every recent row", no_raw)
    check("no expiry missing or cut short in a stored chain", short)
    check("implied volatility in a sane range (decimal units)", iv_bad)

    thin, odd = [], []
    for s, g in d.sort_values("session_date").groupby("symbol"):
        g = g.drop_duplicates("session_date", keep="last").reset_index(drop=True)
        for i, row in g.iterrows():
            if row["session_date"] not in recent or (s, row["session_date"]) in ACCEPTED:
                continue
            base = g["contracts_dte"].iloc[max(0, i - 10):i].median()
            if i >= 5 and row["contracts_dte"] < 0.75 * base:
                thin.append(f"{s} {row['session_date']}: {row['contracts_dte']:,.0f} vs {base:,.0f}")
            flip = pd.to_numeric(row["flip"], errors="coerce")
            if pd.isna(flip) or abs(flip / row["spot"] - 1) > 0.145:
                odd.append(f"{s} {row['session_date']}: flip {row['flip']} vs spot {row['spot']}")
    check("no thin book (under 75% of its trailing median)", thin)
    check("gamma flip found, and not on the edge of the search range", odd)

    fp = os.path.join(hist, "flow_metrics.csv")
    if os.path.exists(fp):
        f = pd.read_csv(fp)
        f["session_date"] = f["session_date"].astype(str)
        # Only figures summed over the option book itself. rv20 comes from closes and
        # is carried over until the first intraday run; vol_gap_pts is capped at 10.
        # Both repeat on healthy mornings (false alarm on the first run, 2026-12-22).
        nums = [c for c in ("front_charm_usd_day", "front_vanna_usd_per_volpt",
                            "next_charm_usd_day", "next_vanna_usd_per_volpt") if c in f.columns]
        copied = []
        for s, g in f.sort_values("session_date").groupby("symbol"):
            g = g.reset_index(drop=True)
            for i in range(1, len(g)):
                if g.at[i, "session_date"] in recent and nums:
                    same = sum(g.at[i, c] == g.at[i - 1, c] and g.at[i, c] != 0 for c in nums)
                    if same >= 2:
                        copied.append(f"{s} {g.at[i, 'session_date']} repeats {g.at[i - 1, 'session_date']} "
                                      f"in {same} columns")
        check("no flow row scored from the previous session's book", copied)
        syms = set(f["symbol"])
        fh = set(zip(f["symbol"], f["session_date"]))
        check("a flow row for every stored chain",
              [f"{s} {x}" for (s, x), r in raws.items()
               if x in recent and r is not None and s in syms and (s, x) not in fh])

    if os.path.abspath(hist) == HIST:
        import history_quality as hq      # graded by the capture job, one session behind
        check("open interest belongs to its own session", hq.problems(recent))

    lp = os.path.join(os.path.dirname(hist), "docs", "latest.json")
    if os.path.exists(lp):
        with open(lp, encoding="utf-8") as fh_:
            feed = json.load(fh_)
        last = d.sort_values("feed_ts").groupby("symbol").tail(1).set_index("symbol")
        check("published feed matches the newest daily rows",
              [f"{s}: feed flip {feed[s].get('flip')} vs row {last.at[s, 'flip']}"
               for s in dq.SYMBOLS if s in feed and s in last.index
               and str(feed[s].get("flip")) != "nan"
               and abs(float(feed[s].get("flip") or 0) - float(last.at[s, "flip"] or 0)) > 0.01])

    bad = [n for ok, n in results if not ok]
    print(f"\nquality: {len(results) - len(bad)} of {len(results)} checks ok")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
