#!/usr/bin/env python3
"""Price-based warning signs, carried over from the EMF Market Monitor.

Two lists, both from daily closes:
  triggers  signs that a decline is already under way
  strains   market stresses, with the October monitor's own thresholds

Context, not a forecast: the October monitor's odds rested on 14 past cases and
also needed breadth data this repo does not hold, so no level (1-5) and no
probability is produced here. A reading older than MAX_AGE sessions is "stale"
and is neither on nor off -- the October page kept comparing a new price with an
old flip and missed its own trigger on 2026-10-14.

Closes are read fresh through index_history and never stored; docs/latest.json
carries the computed block and doubles as the cache, as credit_stress does.
"""
from __future__ import annotations

import json
import math
import os
from datetime import date, datetime, timezone

import market_calendar as mc

SYMBOLS = ("SPX", "VIX", "QQQ", "USO", "DBC", "UUP", "FXY", "HYG", "IEF", "TNX")
YEAR, QUARTER, MAX_AGE, CACHE_H = 252, 63, 2, 6.0


def sessions_between(a: date, b: date) -> int:
    """Trading sessions after a, up to and including b."""
    n, d = 0, b
    while d > a:
        n += mc.is_trading_day(d)
        d = date.fromordinal(d.toordinal() - 1)
    return n


def _chg(c, n):
    return c[-1] / c[-1 - n] - 1 if len(c) > n else None


def _vol_pct(c, years=3, log=True):
    """Percentile of the latest 20-session volatility in its own history."""
    r = [math.log(b / a) if log else b - a for a, b in zip(c, c[1:])]
    v = []
    for i in range(20, len(r) + 1):
        w = r[i - 20:i]
        m = sum(w) / 20
        v.append(math.sqrt(sum((x - m) ** 2 for x in w) / 19))
    v = v[-YEAR * years:]
    return sum(x <= v[-1] for x in v) / len(v) if len(v) >= YEAR else None


def _item(key, label, value, on, shown, rule, asof, last_session):
    stale = asof is None or sessions_between(date.fromisoformat(asof), last_session) > MAX_AGE
    state = "no data" if value is None else "stale" if stale else "on" if on else "off"
    return {"key": key, "label": label, "value": value, "state": state,
            "shown": shown if value is not None else "", "rule": rule, "asof": asof}


def compute(series, last_session):
    """series: {symbol: (dates, closes)}. Missing symbols become 'no data'."""
    def get(s):
        d, c = series.get(s) or (None, None)
        # A feed once served a Sunday (2026-12-06) as a session; one phantom day
        # shifts every look-back and moved a volatility strain across its line.
        ok = [(x, y) for x, y in zip(d or [], c or []) if date.fromisoformat(x).weekday() < 5]
        return ([x for x, _ in ok], [y for _, y in ok])

    trig, strain = [], []
    d, c = get("SPX")
    a = d[-1] if d else None
    low20 = min(c[-21:-1]) if len(c) > 21 else None
    trig.append(_item("low20", "S&P 500 at a 20-day closing low", low20,
                      bool(low20) and c[-1] < low20, f"{c[-1]:,.0f} vs {low20:,.0f}" if low20 else "",
                      "close below the lowest of the prior 20", a, last_session))
    peak = max(c[-YEAR:]) if len(c) >= YEAR else None
    dd = c[-1] / peak - 1 if peak else None
    trig.append(_item("dd10", "S&P 500 down 10% from its one-year high", dd,
                      dd is not None and dd <= -0.10, f"{dd:+.1%} from {peak:,.0f}" if peak else "",
                      "close 10% or more below the highest close in a year", a, last_session))
    vd, v = get("VIX")
    vj = _chg(v, 5)
    trig.append(_item("vixjump", "VIX jump", vj, vj is not None and vj >= 0.30 and v[-1] >= 18,
                      f"{v[-1]:.1f}, {vj:+.0%} in 5 sessions" if vj is not None else "",
                      "up 30% in 5 sessions and at 18 or more", vd[-1] if vd else None, last_session))

    def yoy(sym, key, label, bar):
        dd_, cc = get(sym)
        x = _chg(cc, YEAR)
        strain.append(_item(key, label, x, x is not None and x >= bar,
                            f"{x:+.1%} in a year" if x is not None else "",
                            f"{sym} up {bar:.0%} or more in a year", dd_[-1] if dd_ else None, last_session))

    yoy("USO", "oil", "Oil spike", 0.50)
    yoy("DBC", "commodities", "Commodity surge", 0.25)
    yoy("UUP", "dollar", "Dollar surge", 0.10)
    td, t = get("TNX")
    if t and t[-1] > 20:                       # some sources quote the yield x10
        t = [x / 10 for x in t]
    x = t[-1] - t[-1 - YEAR] if len(t) > YEAR else None
    strain.append(_item("rates", "Rates rising fast", x, x is not None and x >= 1.0,
                        f"{t[-1]:.2f}%, {x:+.2f} points in a year" if x is not None else "",
                        "10-year yield up 1 point or more in a year", td[-1] if td else None, last_session))
    r = _vol_pct(t, log=False) if t else None
    strain.append(_item("ratesvol", "Treasury volatility", r, r is not None and r >= 0.80,
                        f"higher than {r:.0%} of 3 years" if r is not None else "",
                        "10-year yield volatility in its top 20% of 3 years", td[-1] if td else None, last_session))
    fx = [(s, _vol_pct(get(s)[1])) for s in ("UUP", "FXY") if get(s)[1]]
    fx = [z for z in fx if z[1] is not None]
    best = max(fx, key=lambda z: z[1]) if fx else None
    strain.append(_item("fxvol", "Currency volatility", best and best[1], bool(best) and best[1] >= 0.90,
                        f"{'dollar' if best[0] == 'UUP' else 'yen'} above {best[1]:.0%} of 3 years" if best else "",
                        "dollar or yen volatility in its top 10% of 3 years",
                        get(best[0])[0][-1] if best else None, last_session))
    qd, qc = get("QQQ")
    x = qc[-1] / (sum(qc[-200:]) / 200) - 1 if len(qc) >= 200 else None
    strain.append(_item("leaders", "Leaders stretched", x, x is not None and x >= 0.15,
                        f"{x:+.1%} vs 200-day average" if x is not None else "",
                        "QQQ 15% or more above its 200-day average", qd[-1] if qd else None, last_session))
    hd, h = get("HYG")
    idt = dict(zip(*get("IEF"))) if get("IEF")[1] else {}
    pair = [(k, p / idt[k]) for k, p in zip(hd, h) if idt.get(k)]
    x = pair[-1][1] / pair[-1 - QUARTER][1] - 1 if len(pair) > QUARTER else None
    strain.append(_item("credit", "Credit widening", x, x is not None and x <= -0.03,
                        f"{x:+.1%} in 3 months" if x is not None else "",
                        "high yield down 3% or more against Treasuries in 3 months",
                        pair[-1][0] if pair else None, last_session))
    return {"triggers": trig, "strains": strain}


def _fetch(sym):
    import index_history as ih
    return ih.daily_closes(sym, "5y", min_bars=60)


def last_session(now=None):
    """The latest session whose close has passed."""
    et = mc.et_wall_clock(now or datetime.now(timezone.utc))
    d = et.date()
    if mc.is_trading_day(d) and et >= datetime.combine(d, mc.session_close(d)):
        return d
    return mc.prev_trading_day(d)


def risk_block(docsdir=None, fetch=None, now=None, source=None):
    now = now or datetime.now(timezone.utc)
    prev = None
    if docsdir:
        try:
            with open(os.path.join(docsdir, "latest.json"), encoding="utf-8") as fh:
                prev = (json.load(fh).get("market") or {}).get("risk")
        except (OSError, ValueError):
            prev = None
    sess = last_session(now)
    if fetch is None and prev and prev.get("session") == str(sess):
        try:
            age = (now - datetime.fromisoformat(prev["fetched_utc"])).total_seconds() / 3600
            if 0 <= age < CACHE_H:
                return prev
        except (KeyError, ValueError, TypeError):
            pass
    series = {}
    for s in SYMBOLS:
        try:
            series[s] = (fetch or _fetch)(s)
        except Exception as ex:                      # one feed must not cost the rest
            print(f"market risk: {s} unavailable ({ex})")
    out = compute(series, sess)
    out.update({"session": str(sess), "fetched_utc": now.isoformat(),
                "source": source or "index_history daily closes"})
    return out
