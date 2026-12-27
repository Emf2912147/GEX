#!/usr/bin/env python3
"""The one report: docs/index.html.

Replaces the GEX Monitor, Sector Trade Monitor, EMF Market Monitor, Critical
Brief, Overview and trade-agent pages as the thing to read. It shows only what
held up in the 2026-12-27 audit, or is plain market state. What showed no edge
(walls, A-D level grades, flow intensity, sector pairs) is still calculated and
stored, and stays readable in docs/background.html and docs/sector.html.

    python build_report.py           reads docs/latest.json and history/

Rules the page enforces on itself:
  * price and gamma always come from the same capture;
  * every figure carries its date, and the page marks itself expired;
  * a missing value reads "no data", never nan or a guess.
"""
import argparse
import html
import json
import math
import os
from datetime import date, datetime, timedelta, timezone

import pandas as pd

import build_dashboard as bd
import market_calendar as mc
import market_risk as mr
import range_forecast as rf
import settled_gamma as sg

NAMES = {"SPX": "S&P 500", "SPY": "S&P 500 fund", "QQQ": "Nasdaq 100", "IWM": "Small caps",
         "XLK": "Technology", "SMH": "Semiconductors", "XLF": "Financials",
         "GLD": "Gold", "TLT": "Long Treasuries"}
esc = lambda x: html.escape(str(x))
finite = lambda x: isinstance(x, (int, float)) and math.isfinite(x)


def day(d, year=False):
    d = date.fromisoformat(str(d)[:10])
    return f"{d:%b} {d.day}" + (f", {d.year}" if year else "")


def px(v):
    return "no data" if not finite(v) else f"{v:,.0f}" if v >= 1000 else f"{v:,.2f}"


def next_session(d):
    d += timedelta(days=1)
    while not mc.is_trading_day(d):
        d += timedelta(days=1)
    return d


def positions(histdir, feed, sess):
    """One row per symbol, each from a single capture: the latest close's own
    capture when there is one, else the settled book."""
    live = bd.latest_intraday(histdir)
    out = []
    for s in bd.SYMBOL_ORDER:
        f = feed.get(s)
        if not isinstance(f, dict):
            continue
        r = {"sym": s, "spot": f.get("spot"), "flip": f.get("flip"),
             "net": f.get("net_gex_full"), "asof": None}
        r["asof"] = (f.get("surface") or {}).get("asof") or (f.get("levels") or {}).get("session")
        try:
            raw = bd.raw_for_session(histdir, s, r["asof"])
            if raw is not None:
                r["net"] = sg.net_gex(raw, r["spot"], after=sess)
        except Exception as ex:
            print(f"report: {s} settled net GEX unavailable ({ex})")
        try:
            cv = bd.closing_view(histdir, s, live.get(s), str(r["asof"]))
        except Exception as ex:
            cv = None
            print(f"report: {s} closing capture unusable ({ex})")
        if cv:
            b = cv["box"]
            r.update(spot=float(b["spot"]), flip=float(b["flip"]), asof=str(cv["day"]))
            chain = closing_chain(histdir, s, b)
            r["net"] = sg.net_gex(chain, r["spot"], after=sess) if chain is not None else None
        r["regime"], r["near"] = sg.regime(r["spot"], r["flip"])
        out.append(r)
    return out


def closing_chain(histdir, sym, state):
    import glob
    cap = pd.to_datetime(state["capture_ts"], utc=True)
    for p in glob.glob(os.path.join(histdir, "intraday", str(cap.date()), f"{sym}__*.parquet")):
        d = pd.read_parquet(p)
        if len(d) and pd.to_datetime(d["capture_ts"].iloc[0], utc=True) == cap:
            d["dte"] = (pd.to_datetime(d["expiry"], utc=True) - cap).dt.total_seconds() / 86400
            return d
    return None


def flip_history(metrics, latest):
    h = metrics[metrics["symbol"] == "SPX"].drop_duplicates("session_date", keep="last")
    pts = [[str(d), round(float(s), 2), round(float(f), 2)]
           for d, s, f in zip(h["session_date"], h["spot"], h["flip"]) if pd.notna(f)]
    pts.sort()
    if latest and latest["asof"] and latest["asof"] > pts[-1][0] and finite(latest["flip"]):
        pts.append([latest["asof"], round(latest["spot"], 2), round(latest["flip"], 2)])
    return pts[-90:]


def health(histdir, feed, rows, sess, now):
    """[(passed, text)] -- the checks whose absence let bad figures through."""
    out = []

    def age(d):
        return mr.sessions_between(date.fromisoformat(str(d)[:10]), sess)
    asofs = {r["asof"] for r in rows}
    old = [r["sym"] for r in rows if not r["asof"] or age(r["asof"]) > 1]
    out.append((not old, f"Gamma is current for all {len(rows)} symbols" if not old
                else f"Gamma is out of date for {', '.join(old)}"))
    out.append((len(asofs) == 1, "Every symbol comes from the same session" if len(asofs) == 1
                else "Symbols come from different sessions: " + ", ".join(sorted(map(str, asofs)))))
    bad = [r["sym"] for r in rows if finite(r["net"]) and r["regime"] and not r["near"]
           and (r["net"] > 0) != (r["regime"] == "positive")]
    out.append((not bad, "Net gamma agrees with the flip" if not bad
                else f"Net gamma and the flip disagree for {', '.join(bad)}"))
    gap = [k for k, v in feed.items() if isinstance(v, dict) and finite(v.get("net_gex_feed"))
           and abs(v["net_gex_feed"] - v["net_gex_full"]) > 0.25 * max(abs(v["net_gex_full"]), 1e9)]
    out.append((not gap, "Stored net gamma matches the recalculation" if not gap
                else f"Stored daily net gamma was off for {', '.join(gap)}; corrected here"))
    try:
        import watchdog
        for lv, msg in watchdog.sector_coverage(
                os.path.join(histdir, "sector", "sector_technicals.csv"), mc.et_wall_clock(now)):
            out.append((lv == "ok", msg[0].upper() + msg[1:]))
    except Exception as ex:
        out.append((False, f"Sector coverage could not be checked ({ex})"))
    try:
        c = pd.read_csv(os.path.join(histdir, "sector", "sector_candidates.csv"))
        c = c[c["capture_ts"] == c["capture_ts"].max()]
        dup = c[c["long_ticker"].notna() & (c["long_ticker"] == c["short_ticker"])]["long_ticker"].tolist()
        out.append((not dup, "No background pair uses one ticker twice" if not dup
                    else f"Background pairs list {', '.join(dup)} as both long and short"))
    except Exception:
        pass
    m = feed.get("market") or {}
    for k, label in (("credit_stress", "Credit"), ("long_vol", "Long-dated volatility")):
        b = m.get(k)
        fresh = bool(b) and not b.get("stale") and b.get("asof") and age(b["asof"]) <= 1
        out.append((fresh, f"{label} data is current" if fresh else f"{label} data is missing or old"))
    sb = m.get("stock_breadth") or {}
    fresh = bool(sb) and age(sb["asof"]) <= 1
    out.append((fresh, "Moving-average counts are current" if fresh else "Moving-average counts are missing or old"))
    risk = m.get("risk") or {}
    miss = [i["label"].lower() for i in risk.get("triggers", []) + risk.get("strains", [])
            if i["state"] in ("no data", "stale")]
    out.append((bool(risk) and not miss, "All warning signs have data" if risk and not miss
                else "No current data for " + (", ".join(miss) or "the warning signs")))
    return out


def risk_rows(items):
    order = {"on": 0, "off": 1, "stale": 2, "no data": 3}
    return "".join(
        f"<tr class='{'on' if i['state'] == 'on' else ''}'><td class=name>{esc(i['label'])}</td>"
        f"<td>{esc(i['shown'] or '')}</td><td>{esc(i['rule'])}</td>"
        f"<td class=st>{'On' if i['state'] == 'on' else 'Off' if i['state'] == 'off' else esc(i['state'].capitalize())}</td></tr>"
        for i in sorted(items, key=lambda i: order[i["state"]]))


def breadth_section(b):
    """Stocks above their moving averages, with the same count a month earlier."""
    if not b:
        return ""
    w = {x["days"]: x for x in b["windows"]}
    rows = ""
    for n, x in sorted(w.items()):
        p, q = x["above"] / x["of"], x["month_ago"] / x["month_ago_of"]
        rows += (f"<tr><td class=name>{n}-day average</td><td class=bb><div class=rb><i style='width:{p:.0%}'></i>"
                 f"<u style='left:{q:.0%}'></u></div></td><td class=n><b>{x['above']} of {x['of']}</b> ({p:.0%})</td>"
                 f"<td class=n>{x['month_ago']} of {x['month_ago_of']} ({q:.0%})<span class=ph> 20 sessions earlier</span></td></tr>")
    x = w[200]
    return (f"<section><style>.bb{{width:34%;padding-right:28px}}.bb .rb{{position:relative;background:var(--wash)}}"
            f".bb u{{position:absolute;top:-4px;height:18px;width:2px;background:var(--ink)}}.ph{{display:none}}"
            f"@media(max-width:600px){{.bb{{width:auto;padding-right:0}}.ph{{display:inline}}}}</style>"
            f"<h2>{x['above']} of {x['of']} S&amp;P 500 stocks are above their 200-day average</h2>"
            f"<p style='margin-top:10px'>Closes of {day(b['asof'])}, against simple averages. The upright mark on each bar is "
            f"the level 20 sessions earlier.</p><table class=stack style='margin-top:14px'><thead><tr><th>Stocks above their</th>"
            f"<th></th><th>Now</th><th>20 sessions earlier</th></tr></thead><tbody>{rows}</tbody></table></section>")


def monitor_section(state, gauges, sess):
    """The EMF Market Monitor's slower reading, when its state.json is supplied.

    Off by default: that monitor lives in a private folder and docs/ is public,
    so nothing here is read or published unless --monitor names the file."""
    crit = next((s for s in state.get("signals", []) if s.get("key") == "crit"), None)
    lvl, asof = state.get("stage"), str(state.get("as_of"))[:10]
    if not lvl or mr.sessions_between(date.fromisoformat(asof), sess) > mr.MAX_AGE:
        return ""
    rows = []
    if finite(state.get("gap")):
        rows.append(("NYSE breadth", f"{abs(state['gap']):.1f} full days of advances below its high",
                     "2 or more counts as failing"))
    if lvl >= 4 and crit and crit.get("n"):
        rows.append(("A further 10% fall within six months", f"{crit['k']} of {crit['n']} past cases",
                     f"Any six months: {crit['base']:.0%}. Allowing for so few cases, {crit['lo']:.0%} to {crit['hi']:.0%}"))
        t = next((r for r in state.get("timing", {}).get("rows", []) if r[0] == state["timing"].get("route")), None)
        if t and t[0] == "strains":
            rows.append(("The same fall within two months", f"{t[2]['2 mo']['k']} of {t[2]['n']} past cases",
                         "Cases like today's, held up by strains alone"))
    if gauges and finite(gauges.get("recession12")):
        rows.append(("Recession starting within 12 months", f"{gauges['recession12']:.0f}%",
                     "Leading indicators; ordinary odds are 20%"))
    trs = "".join(f"<tr><td class=name>{esc(a)}</td><td><b>{esc(c)}</b></td><td>{esc(d)}</td></tr>" for a, c, d in rows)
    since = f", since {day(state['level_since'])}" if state.get("level_since") else ""
    return (f"<section><h2>The slower monitor is at level {lvl} of 5</h2><p style='margin-top:10px'>"
            f"{esc(state.get('stage_name', ''))}{since}. It looks months ahead and says whether a fall is likely, not when. "
            f"Its record is one 20-year sample with few cases, so read the odds as rough.</p>"
            f"<table class=stack style='margin-top:14px'><thead><tr><th>Reading</th><th>Now</th><th>For comparison</th>"
            f"</tr></thead><tbody>{trs}</tbody></table></section>")


def build(histdir, docsdir, now=None, monitor=None, gauges=None):
    now = now or datetime.now(timezone.utc)
    with open(os.path.join(docsdir, "latest.json"), encoding="utf-8") as fh:
        feed = json.load(fh)
    metrics = bd.load_metrics(histdir)
    sess = mr.last_session(now)
    rows = positions(histdir, feed, sess)
    if not rows:
        raise ValueError("no symbols in latest.json")
    spx = next((r for r in rows if r["sym"] == "SPX"), rows[0])
    asof = date.fromisoformat(spx["asof"])
    nxt = next_session(asof)
    # Two sessions after the one described, the page says it has expired.
    exp_day = next_session(nxt)
    expires = datetime.combine(exp_day, mc.session_close(exp_day)) - mc.et_offset(exp_day)
    m = feed.get("market") or {}
    vix = m.get("vix") or {}
    v = vix.get("vix")
    vix_ok = finite(v) and mr.sessions_between(date.fromisoformat(str(vix["asof"])[:10]), sess) <= 1
    for r in rows:
        r["fc"] = rf.forecast(r["sym"], r["spot"], v) if vix_ok else None
    fc = spx["fc"]

    when = f"{nxt:%A}" if (nxt - date.fromisoformat(str(mc.et_wall_clock(now).date()))).days < 7 else day(nxt)
    if fc:
        title = f"Expect the S&P 500 to cover about {fc['pts']:.0f} points on {when}"
        lede = (f"That is the distance from the day&rsquo;s high to its low, with 8 days in 10 between "
                f"{fc['lo_pts']:.0f} and {fc['hi_pts']:.0f}. It is a size, not a direction.")
    else:
        title, lede = "No range forecast today", "The VIX reading is missing or old."
    gap = spx["spot"] / spx["flip"] - 1 if finite(spx["flip"]) else None
    pos = ("" if gap is None else
           f"{abs(spx['spot'] - spx['flip']):,.0f} points {'above' if gap >= 0 else 'below'} its gamma flip"
           + (", close enough that the side means little" if spx["near"] else ""))

    top = max((r["fc"]["pct"] for r in rows if r["fc"]), default=1)
    trs = ""
    for r in rows:
        f = r["fc"]
        side = "At the flip" if r["near"] else {"positive": "Above", "negative": "Below"}.get(r["regime"], "no data")
        g = f"{r['spot'] / r['flip'] - 1:+.1%}" if finite(r["flip"]) else ""
        rng = (f"<div class=rb><i style='width:{f['pct'] / top * 100:.0f}%'></i></div>"
               f"<b>{f['pct']:.1%}</b> {f['pts']:,.0f} pts" if f and r["spot"] >= 1000 else
               f"<div class=rb><i style='width:{f['pct'] / top * 100:.0f}%'></i></div>"
               f"<b>{f['pct']:.1%}</b> ${f['pts']:,.2f}" if f else "No forecast")
        n = r["net"] / 1e9 if finite(r["net"]) else None
        net = "no data" if n is None else f"{n:+,.1f}" if abs(n) >= 1 else f"{n:+.2f}"
        trs += (f"<tr><td class=name><b>{r['sym']}</b><span>{esc(NAMES.get(r['sym'], ''))}</span></td>"
                f"<td class=rng>{rng}</td><td class=n>{px(r['spot'])}</td><td class=n>{px(r['flip'])}</td>"
                f"<td class={'neg' if side == 'Below' else 'pos'}>{side} <span class=n>{g}</span></td>"
                f"<td class=n>{net}</td></tr>")

    # volatility ------------------------------------------------------------
    lv = (m.get("long_vol") or {}).get("tenors") or {}
    curve = [("9 days", vix.get("vix9d")), ("30 days", v), ("3 months", (lv.get("vix3m") or {}).get("level") or vix.get("vix3m")),
             ("6 months", (lv.get("vix6m") or {}).get("level")), ("1 year", (lv.get("vix1y") or {}).get("level"))]
    curve = [(a, b) for a, b in curve if finite(b)]
    cmax = max([b for _, b in curve], default=1)
    bars = "".join(f"<div><span>{a}</span><i style='width:{b / cmax * 78:.0f}%'></i><b>{b:.1f}</b></div>" for a, b in curve)
    vnotes = []
    if finite(vix.get("vix9d")) and finite(v):
        vnotes.append("Near-term volatility is " + ("below" if vix["vix9d"] < v else "above") +
                      " the 30-day level, " + ("the normal shape." if vix["vix9d"] < v else "a sign of immediate stress."))
    p3 = lv.get("vix3m") or {}
    if finite(p3.get("pct_1y")):
        vnotes.append(f"Three-month volatility is higher than {p3['pct_1y']:.0f}% of the past year"
                      + (f" and {p3['pct_5y']:.0f}% of the past five." if finite(p3.get("pct_5y")) else "."))
    vol = (feed.get("SPX") or {}).get("vol") or {}
    lvx = (feed.get("SPX") or {}).get("live") or {}
    iv = lvx.get("atm_iv_30") if finite(lvx.get("atm_iv_30")) else vol.get("atm_iv_30d")
    if finite(iv) and finite(vol.get("rv_20d")):
        vnotes.append(f"S&P options price {iv:.0%} volatility for the next month; the last 20 sessions ran at {vol['rv_20d']:.0%}.")
    cr = m.get("credit_stress") or {}
    credit = ""
    if finite(cr.get("z")):
        word = {"calm": "calm", "watch": "on watch", "stress": "stressed"}.get(cr.get("state"), cr.get("state"))
        credit = (f"<h3>Credit is {esc(word)}</h3><p>High-yield bonds against Treasuries sit {abs(cr['z']):.1f} standard "
                  f"deviations {'below' if cr['z'] < 0 else 'above'} their 60-day average as of {day(cr['asof'])}"
                  + (f", from {cr['z_5d_ago']:+.1f} five sessions earlier" if finite(cr.get("z_5d_ago")) else "")
                  + ". Below &minus;2 counts as stress.</p><svg id=credit role=img aria-label='Credit score, last 60 sessions'></svg>")

    risk = m.get("risk") or {"triggers": [], "strains": []}
    n_on = lambda k: sum(i["state"] == "on" for i in risk[k])
    n_ok = lambda k: sum(i["state"] in ("on", "off") for i in risk[k])
    nums = ["No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight"]
    rh = (f"{nums[n_on('triggers')]} decline signal{'' if n_on('triggers') == 1 else 's'} and "
          f"{nums[n_on('strains')].lower()} market strain{'' if n_on('strains') == 1 else 's'} are on"
          if risk["triggers"] else "Warning signs unavailable")

    checks = health(histdir, feed, rows, sess, now)
    fails = [t for good, t in checks if not good]
    hh = f"{sum(g for g, _ in checks)} of {len(checks)} data checks passed"
    chk = "".join(f"<li class={'ok' if g else 'bad'}>{esc(t)}</li>" for g, t in sorted(checks, key=lambda c: c[0]))

    data = {"spx": flip_history(metrics, spx), "expires": expires.strftime("%Y-%m-%dT%H:%M:00Z"),
            "credit": [[h["date"], h["z"]] for h in cr.get("history") or [] if finite(h.get("z"))]}
    page = TEMPLATE
    for k, val in {
        "TITLE": esc(title), "LEDE": lede, "ASOF": f"{asof:%A}, {day(asof, True)}", "BUILT": esc(bd.et_label(now)),
        "SPOT": px(spx["spot"]), "POS": esc(pos), "VIX": f"{v:.1f}" if finite(v) else "no data",
        "RANGE": f"{fc['pct']:.1%}" if fc else "none", "NEXT": when, "ROWS": trs, "BARS": bars,
        "BREADTH": breadth_section(m.get("stock_breadth")),
        "VNOTES": "".join(f"<p>{esc(x)}</p>" for x in vnotes), "CREDIT": credit, "RISKH": esc(rh),
        "TRIG": risk_rows(risk["triggers"]), "STRAIN": risk_rows(risk["strains"]),
        "COVER": f"{n_ok('triggers') + n_ok('strains')} of {len(risk['triggers']) + len(risk['strains'])} have current data.",
        "HEALTHH": esc(hh), "CHECKS": chk,
        "MONITOR": monitor_section(monitor, gauges, sess) if monitor else "",
        "WARN": f"<p class=warn>{esc('. '.join(fails))}.</p>" if any("out of date" in f or "disagree" in f for f in fails) else "",
        "DATA": json.dumps(data, separators=(",", ":")).replace("<", "\\u003c"),
    }.items():
        page = page.replace("{{" + k + "}}", val)
    if "nan" in page.lower().replace("finance", "").replace("financ", "").split("<script")[0].split() or "{{" in page:
        raise ValueError("report contains an unfilled or non-numeric value")
    out = os.path.join(docsdir, "index.html")
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(page)
    print(f"report -> {out} ({len(page) / 1024:.0f} KB; {hh})")
    return out


TEMPLATE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>EMF Market Report</title>
<meta name="claude:search" content="EMF Market Report: one daily page with the S&amp;P 500's expected next-session range, price against the gamma flip for nine index and sector symbols, the volatility curve, credit, and market warning signs. Replaces the GEX Monitor, Market Monitor and Critical Brief.">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Instrument+Sans:wght@400;600&family=Sofia+Sans+Condensed:wght@800&display=swap">
<style>
:root{color-scheme:light dark;--bg:light-dark(#fff,#120d0b);--ink:light-dark(#0d0d0d,#f6efec);--dim:light-dark(#595959,#b5a8a2);--line:light-dark(#d9d9d9,#3a2f2a);--hot:#ff4a1c;--hott:light-dark(#c42e05,#ff7a55);--wash:light-dark(#ffe3da,#3b1b10)}
:root[data-theme=light]{color-scheme:light}:root[data-theme=dark]{color-scheme:dark}
*{box-sizing:border-box;min-width:0}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 "Instrument Sans",system-ui,sans-serif;overflow-x:clip}
h1,h2,.big{font-family:"Sofia Sans Condensed","Arial Narrow",sans-serif;font-weight:800;line-height:1.05;text-wrap:balance;margin:0}
h1{font-size:clamp(34px,6vw,56px);max-width:18ch}h2{font-size:clamp(28px,4vw,38px)}h3{font-size:17px;margin:0 0 6px}p{margin:0 0 10px;max-width:66ch}
main,header,footer{max-width:1240px;margin:auto;padding-inline:max(16px,env(safe-area-inset-left))}
section{padding-block:36px;border-top:2px solid var(--ink)}
.dim,td span,small{color:var(--dim)}.n{font-variant-numeric:tabular-nums}
@media (prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;transition:none!important}}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:15px}
th{text-align:left;font-weight:600;font-size:13px;color:var(--dim);padding:8px 12px 8px 0}td{padding:10px 12px 10px 0;border-top:1px solid var(--line);vertical-align:top}
#expired{display:none;background:var(--hot);color:#140500;padding:14px 16px;font-weight:600;text-align:center}
@media(max-width:600px){table{font-size:14px}.stack thead{display:none}.stack tr{display:grid;padding-block:10px;border-top:1px solid var(--line)}.stack td{border:0;padding:1px 0}}
</style></head><body>
<div id="expired" role="alert">This edition has expired. Its figures describe {{ASOF}}; wait for the next build before using them.</div>
<style>
header{padding-block:22px 0}.meta{font-size:14px;display:flex;flex-wrap:wrap;gap:2px 18px;margin-bottom:18px}
.top{display:grid;grid-template-columns:minmax(0,1.5fr) minmax(0,1fr);gap:20px 48px;align-items:end}
.lede{font-size:18px;margin-top:14px}.figs{display:grid;grid-template-columns:repeat(3,1fr);gap:16px}.big{font-size:40px}.figs span{font-size:14px;color:var(--dim);display:block;line-height:1.35}
#hero{display:block;width:100%;height:clamp(260px,42vh,420px);margin-top:26px}
.warn{color:var(--hott);font-weight:600;margin-top:12px}
@media(max-width:800px){.top{grid-template-columns:1fr}.big{font-size:32px}}
</style>
<header>
<div class="meta"><b>EMF Market Report</b><span class="dim">Describes the close of {{ASOF}}</span><span class="dim">Built {{BUILT}}</span></div>
<div class="top"><div><h1>{{TITLE}}</h1><p class="lede">{{LEDE}}</p>{{WARN}}</div>
<div class="figs"><div><div class="big n">{{SPOT}}</div><span>S&amp;P 500, {{POS}}</span></div>
<div><div class="big n">{{RANGE}}</div><span>expected range, {{NEXT}}</span></div>
<div><div class="big n">{{VIX}}</div><span>VIX, which sets the range</span></div></div></div>
</header>
<svg id="hero" role="img" aria-label="S&amp;P 500 closes against the gamma flip, with sessions below the flip shaded"></svg>
<main>
<section><style>.rng{min-width:120px;padding-right:28px}.rb{height:10px;margin:5px 0 4px}.rb i{display:block;height:100%;background:var(--hot)}td.name b{display:block}td.neg{color:var(--hott);font-weight:600}.t1{margin-top:18px}</style>
<h2>What to expect from each market</h2>
<p style="margin-top:10px">The flip is the price where estimated dealer hedging changes sign. Below it, hedging tends to push moves further. Days below it have been wider since September, but most of that is the VIX: the flip has not proved it adds to the forecast.</p>
<div class="scroll t1"><table><thead><tr><th>Market</th><th>Expected range, {{NEXT}}</th><th>Price</th><th>Flip</th><th>Against the flip</th><th>Net gamma, $bn per 1%</th></tr></thead><tbody>{{ROWS}}</tbody></table></div>
<p class="dim" style="margin-top:12px;font-size:14px">Net gamma leaves out contracts that have already expired. Within 0.5% of the flip, the side is not meaningful. TLT has no forecast because the VIX does not predict its range.</p>
</section>
<section><style>.two{display:grid;grid-template-columns:1fr 1fr;gap:32px 56px}.curve div{display:grid;grid-template-columns:76px minmax(0,1fr);align-items:center;position:relative;margin-bottom:8px}.curve span{font-size:14px}.curve i{height:26px;background:var(--ink)}.curve div:nth-child(2) i{background:var(--hot)}.curve b{position:absolute;right:0;font-variant-numeric:tabular-nums}#credit{display:block;width:100%;height:150px}@media(max-width:800px){.two{grid-template-columns:1fr}}</style>
<h2>Volatility and credit</h2><div class="two" style="margin-top:20px"><div><h3>Expected volatility by horizon</h3><div class="curve">{{BARS}}</div>{{VNOTES}}</div><div>{{CREDIT}}</div></div></section>
{{BREADTH}}
<section><style>.st{white-space:nowrap}tr.on td{background:var(--wash)}tr.on .st{color:var(--hott);font-weight:600}tr.on .name{font-weight:600;padding-left:8px}.rk th:first-child{width:26%}.rk h3{margin-top:22px}</style>
<h2>{{RISKH}}</h2><p style="margin-top:10px">These describe conditions. They carry no odds of their own. {{COVER}}</p>
<div class="rk"><h3>Signs a decline is under way</h3><table class="stack"><thead><tr><th>Signal</th><th>Now</th><th>Turns on when</th><th>State</th></tr></thead><tbody>{{TRIG}}</tbody></table>
<h3>Market strains</h3><table class="stack"><thead><tr><th>Strain</th><th>Now</th><th>Turns on when</th><th>State</th></tr></thead><tbody>{{STRAIN}}</tbody></table></div></section>
{{MONITOR}}
<section><style>#ck{columns:2;column-gap:56px;padding:0;margin:18px 0 0;list-style:none}#ck li{padding:7px 0;border-top:1px solid var(--line);break-inside:avoid}#ck .bad{color:var(--hott);font-weight:600}#ck li::before{content:"Pass";display:inline-block;width:60px;color:var(--dim);font-weight:400}#ck .bad::before{content:"Check";color:inherit;font-weight:600}@media(max-width:800px){#ck{columns:1}}</style>
<h2>{{HEALTHH}}</h2><ul id="ck">{{CHECKS}}</ul></section>
</main>
<footer><section style="font-size:14px"><p>Option positions settle overnight, so gamma describes the previous close, and it assumes dealers are long calls and short puts. The range forecast was fitted on September to December 2026, which holds one selloff and one rebound. This is market information, not advice.</p>
<p class="dim">Held in the background: <a href="background.html" style="color:inherit">strike-level detail</a> and <a href="sector.html" style="color:inherit">sector candidates</a>.</p></section></footer>
<script id="d" type="application/json">{{DATA}}</script>
<script>{
const D=JSON.parse(document.getElementById('d').textContent);
if(Date.now()>Date.parse(D.expires))document.getElementById('expired').style.display='block';
const css=n=>`var(--${n})`,fmt=s=>new Date(s+'T12:00:00').toLocaleDateString('en-US',{month:'short',day:'numeric'});
const hero=document.getElementById('hero');
const draw=()=>{
 const P=D.spx,w=hero.clientWidth,h=hero.clientHeight;if(!w||P.length<2)return;
 const pad=w<600?16:Math.max(24,(w-1240)/2+16),R=w<600?16:pad,t=34,b=26;
 const all=P.flatMap(p=>[p[1],p[2]]),lo=Math.min(...all)*.997,hi=Math.max(...all)*1.003;
 const x=i=>pad+i*(w-pad-R)/(P.length-1),y=v=>t+(hi-v)/(hi-lo)*(h-t-b);
 let s='';const step=(w-pad-R)/(P.length-1);
 P.forEach((p,i)=>{if(p[1]<p[2])s+=`<rect x="${x(i)-step/2-.3}" y="0" width="${step+.6}" height="${h-b}" fill="${css('hot')}"/>`});
 const line=(k,c,sw,d)=>`<polyline fill="none" stroke="${c}" stroke-width="${sw}" ${d?`stroke-dasharray="${d}"`:''} stroke-linejoin="round" points="${P.map((p,i)=>x(i).toFixed(1)+','+y(p[k]).toFixed(1)).join(' ')}"/>`;
 s+=line(2,css('ink'),1.5,'5 4')+line(1,css('bg'),7)+line(1,css('ink'),3);
 const L=P.length-1,e=P[L];s+=`<circle cx="${x(L)}" cy="${y(e[1])}" r="5" fill="${css('ink')}" stroke="${css('bg')}" stroke-width="2"/>`;
 const T=(X,Y,a,m)=>`<text x="${X}" y="${Y}" text-anchor="${a}" font-size="13" font-weight="600" fill="${css('ink')}" stroke="${css('bg')}" stroke-width="4" paint-order="stroke">${m}</text>`;
 let hiI=0,loI=0;P.forEach((p,i)=>{if(p[1]>P[hiI][1])hiI=i;if(p[1]<P[loI][1])loI=i});
 const n=v=>Math.round(v).toLocaleString('en-US'),anc=i=>x(i)<90?'start':x(i)>w-90?'end':'middle';
 s+=T(x(hiI),Math.max(16,y(P[hiI][1])-12),anc(hiI),n(P[hiI][1])+' on '+fmt(P[hiI][0]));
 s+=T(x(loI),Math.min(h-b-6,y(P[loI][1])+22),anc(loI),n(P[loI][1])+' on '+fmt(P[loI][0]));
 s+=T(x(L),y(e[2])+(e[1]>=e[2]?20:-12),'end','Flip '+n(e[2]));
 const k=w<600?3:6;for(let i=0;i<=k;i++){const j=Math.round(i*L/k);s+=`<text x="${x(j)}" y="${h-7}" font-size="13" fill="${css('dim')}" text-anchor="${i==0?'start':i==k?'end':'middle'}">${fmt(P[j][0])}</text>`}
 const sh=P.findIndex(p=>p[1]<p[2]);if(sh>=0)s+=`<text x="${pad}" y="16" font-size="13" fill="${css('ink')}" stroke="${css('bg')}" stroke-width="4" paint-order="stroke">Shaded: below the flip</text>`;
 hero.innerHTML=s};
const ch=document.getElementById('credit');
const drawC=()=>{if(!ch||D.credit.length<2)return;const P=D.credit,w=ch.clientWidth,h=150,v=P.map(p=>p[1]),lo=Math.min(-2.4,...v),hi=Math.max(.5,...v),x=i=>i*(w-8)/(P.length-1)+2,y=a=>18+(hi-a)/(hi-lo)*(h-44);
 ch.innerHTML=`<rect x="0" y="${y(-2)}" width="${w}" height="${y(lo)-y(-2)+4}" fill="${css('wash')}"/><line x1="0" x2="${w}" y1="${y(0)}" y2="${y(0)}" stroke="${css('line')}"/><polyline fill="none" stroke="${css('ink')}" stroke-width="2.5" points="${P.map((p,i)=>x(i)+','+y(p[1])).join(' ')}"/><circle cx="${x(P.length-1)}" cy="${y(v[v.length-1])}" r="4.5" fill="${css('hot')}"/><text x="4" y="${y(-2)+15}" font-size="13" fill="${css('dim')}">Stress, below &#8722;2</text><text x="0" y="${h-4}" font-size="13" fill="${css('dim')}">${fmt(P[0][0])}</text><text x="${w}" y="${h-4}" text-anchor="end" font-size="13" fill="${css('dim')}">${fmt(P[P.length-1][0])}</text>`};
const ro=new ResizeObserver(()=>{draw();drawC()});ro.observe(hero);if(ch)ro.observe(ch);
}</script></body></html>
"""


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    p = argparse.ArgumentParser(description="Build docs/index.html, the market report.")
    p.add_argument("--histdir", default=os.path.join(here, "history"))
    p.add_argument("--docsdir", default=os.path.join(here, "docs"))
    p.add_argument("--monitor", help="EMF Market Monitor state.json; adds its section. Not for the public docs/")
    p.add_argument("--gauges", help="EMF emf_history.csv, for the recession reading")
    a = p.parse_args()
    if a.monitor and os.path.abspath(a.docsdir) == os.path.join(here, "docs"):
        p.error("--monitor needs a --docsdir outside this repo: docs/ is public")
    mon = json.load(open(a.monitor, encoding="utf-8")) if a.monitor else None
    g = pd.read_csv(a.gauges).iloc[-1].to_dict() if a.gauges else None
    build(a.histdir, a.docsdir, monitor=mon, gauges=g)


if __name__ == "__main__":
    main()
