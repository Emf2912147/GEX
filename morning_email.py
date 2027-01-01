#!/usr/bin/env python3
"""morning_email.py -- the layout of the Morning Levels emails.

Requested by Eugenio 2026-12-25: one label and one figure per line, a block per
symbol, readable on a phone. morning_brief.py still computes everything; this only
lays it out. Both versions come from the same rows, so they cannot disagree:

    text   narrow aligned columns (at most WIDTH characters, so a phone does not wrap)
    html   the same rows as a two-column table
"""
from __future__ import annotations

import html
import textwrap

WIDTH = 36
LABEL = 12
GREEN, RED, GREY = "#1a9850", "#d6453d", "#8a8a8a"


def ordinal(p):
    p = int(round(p))
    suf = "th" if 10 <= p % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(p % 10, "th")
    return f"{p}{suf}"


def usd(x, sign=False):
    s = "-" if x < 0 else "+" if sign else ""
    x = abs(float(x))
    return f"{s}${x / 1e9:.1f}bn" if x >= 1e9 else f"{s}${x / 1e6:.0f}m"


def num(x):
    """7,500 / 660 / 267.5: decimals only when the strike has them."""
    return f"{x:,.0f}" if float(x).is_integer() else f"{x:,.2f}".rstrip("0")


def day(iso):
    """2026-12-24... -> Thu Dec 24"""
    import datetime as dt
    d = dt.date.fromisoformat(str(iso)[:10])
    return f"{d:%a %b} {d.day}"


def clock(iso):
    h, m = int(iso[11:13]), iso[14:16]
    return f"{h % 12 or 12}:{m} {'AM' if h < 12 else 'PM'}"


def rows(r, ratio=None):
    """[(label, value, small print, tone)] for one symbol. tone: '', 'pos', 'neg'."""
    out, px, g = [], r["last"], r["gamma"]
    add = lambda label, value, small="", tone="": out.append((label, value, small, tone))
    dist = lambda k: f"{(k / px - 1) * 100:+.1f}%"
    grade = lambda x: f", {x['label']} ({x['grade']})" if x.get("grade") else ""

    # Every price level in one ladder, highest first (Eugenio, 2026-12-25).
    ladder = [(px, "Price", f"{px:,.2f}", "")]
    level = lambda name, k, small, fmt=num: ladder.append((k, name, fmt(k), small))
    if g.get("flip") is not None:
        level("Flip", g["flip"], dist(g["flip"]), "{:,.2f}".format)
    if "call_wall" in r:                                    # closing-data email
        level("Call wall", r["call_wall"], dist(r["call_wall"]))
        level("Put wall", r["put_wall"], dist(r["put_wall"]))
    else:                                                   # settled, graded email
        levels = r["resistance"] + r["support"] + r["walls_crossed"]
        for name, key in (("Call wall", "call_wall"), ("Put wall", "put_wall")):
            x = next((x for x in levels if x["wall"] == key), None)
            if x:
                crossed = ", price has crossed it" if x in r["walls_crossed"] else ""
                level(name, x["strike"], dist(x["strike"]) + grade(x) + crossed)
        for name, side in (("Resistance", r["resistance"]), ("Support", r["support"])):
            for x in side:
                if not x["wall"]:
                    level(name, x["strike"], dist(x["strike"]) + grade(x))
    for _k, name, value, small in sorted(ladder, key=lambda x: -x[0]):
        add(name, value, small)
    neg = g["regime"] == "negative"
    add("Gamma", "Negative" if neg else "Positive", "", "neg" if neg else "pos")
    rank = g.get("net_rank_pct")
    add("Net GEX", usd(g["net_gex"]), f"{ordinal(rank)} percentile of {g['sessions']} sessions"
        if rank is not None else "")

    iv = r.get("iv")
    if iv:
        small = f"average {iv['iv30_avg'] * 100:.1f}%, {ordinal(iv['pctile'])} percentile"
        v = r.get("vol") or {}
        if v.get("term_ratio"):
            small += f"; 7d/30d {v['term_ratio']:.2f}"
        if v.get("iv_rv_ratio"):
            small += f"; IV/RV {v['iv_rv_ratio']:.2f}"
        add("30-day IV", f"{iv['iv30_now'] * 100:.1f}%", small)

    dv = r["divergence"]
    if dv["state"] == "n/a":
        add("Hourly RSI", "n/a", dv["note"])
    elif dv["state"] == "neutral":
        add("Hourly RSI", f"{dv['rsi_hourly']}", "no divergence")
    else:
        d, bear = dv["detail"], dv["state"] == "negative"
        add("Hourly RSI", f"{dv['rsi_hourly']}",
            f"{'bearish' if bear else 'bullish'} divergence: price {num(d['price'][0])} to "
            f"{num(d['price'][1])}, RSI {d['rsi'][0]} to {d['rsi'][1]}, "
            f"{day(d['from'])} to {day(d['to'])}", "neg" if bear else "pos")

    f = r.get("flows")
    if f and "charm_usd_day" in f:
        if f.get("grade") is None:
            add("Flows", "Not graded", f.get("note") or "no history")
        else:
            add("Flows", f"{f['score']:.0f}/100", f"grade {f['grade']} ({f['label']}), {f['direction']}"
                + (f"; {f['note']}" if f.get("note") else ""))
        fr, nx, c = f.get("front"), f.get("next"), f["charm_usd_day"]
        split = lambda k: (f"; {day(fr['expiry'])[4:]} {usd(fr[k], True)}, "
                           f"{day(nx['expiry'])[4:]} {usd(nx[k], True)}") if fr and nx else ""
        pct = lambda k: f", {ordinal(f[k])} pct" if f.get(k) is not None else ""
        add("Charm", f"{usd(c, True)}/day", f"dealer {'buying' if c >= 0 else 'selling'}"
            + pct("charm_pct") + split("charm_usd_day"))
        vp, gap = f.get("vanna_potential_usd"), f.get("vol_gap_pts")
        if vp is not None and gap is not None:
            add("Vanna", usd(vp, True), f"dealer {'buying' if vp >= 0 else 'selling'} if IV "
                f"{'falls' if gap > 0 else 'rises'} {abs(gap):.1f} pts to realized" + pct("vanna_pct")
                + (split("vanna_usd_per_volpt").replace("; ", "; per vol pt: ", 1)))
        n = f.get("sessions_to_opex")
        if fr and n is not None:
            small = f"{n} session{'s' if n != 1 else ''} away"
            if f.get("rolloff_risk") and f.get("front_charm_share") is not None:
                small += f"; {f['front_charm_share'] * 100:.0f}% of the charm bid ends there"
            add("Next opex", day(fr["expiry"])[4:], small)
    elif "flows" in r:
        add("Flows", "n/a")

    if ratio:
        parts = []
        if g.get("flip"):
            parts.append((g["flip"], "flip"))
        for name in ("support", "resistance"):
            if r.get(name):
                parts.append((r[name][0]["strike"], name))
        parts = [f"{name} {k * ratio:,.0f}" for k, name in sorted(parts, reverse=True)]
        add("NDX equiv", f"{px * ratio:,.0f}", ", ".join(parts + ["check NQ basis"]))
    return out


def flow_members(m):
    """Which indexes the market flow score averages; an ungraded one is left out of it."""
    every = ("SPX", "QQQ", "IWM")
    used = [s for s in every if s in (m.get("symbols") or every)]
    names = ", ".join(used[:-1]) + (" and " if used[1:] else "") + used[-1]
    missing = [s for s in every if s not in used]
    return names + (f" only; {' and '.join(missing)} not graded" if missing else " together")


def content(o, close, ratio=None, vix=None, closed=""):
    """Everything the email says, before layout."""
    ok = {s: r for s, r in o["symbols"].items() if "error" not in r}
    at = max((r["last_at"] for r in ok.values() if r.get("last_at")), default=None)
    stamp = f"{day(at)}, {clock(at)} ET" if at else "n/a"
    if close:
        intro = [f"Closing captures: {stamp}.",
                 "Near-term walls. " + (closed or "No settled walls or grades in this version.")]
    else:
        intro = [f"Prices: {stamp}.", f"Walls, gamma and flows: settled book of {day(o['book_session'])}."]
    warn = ""
    if o.get("stale"):
        warn = (f"WARNING: newest capture is {day(o['last_capture_day'])}, expected {day(o['prev_session'])}."
                if close else f"WARNING: newest settled book is {day(o['book_session'])}, expected "
                              f"{day(o['prev_session'])}. Levels may be a session old.")
    if o.get("capture_late"):
        warn = (f"WARNING: this morning's 7:00 capture is late or failed. These are the "
                f"{day(o['prev_session'])} closing levels.")
    m, market = o.get("flow_market"), []
    if m and "error" not in m:
        market = [("Flows", f"{m['score']:.0f}/100", f"grade {m['grade']} ({m['label']}), {m['direction']}; "
                   + flow_members(m), "")]
    if vix:
        market.append(("VIX", f"{vix['vix']}", f"9-day {vix['vix9d']}, {vix['term_state'].split('(')[0]}", ""))
    return {"title": "Morning levels" + (" (closing data)" if close else ""), "intro": intro, "warn": warn,
            "market": market,
            "symbols": [(s, rows(r, ratio if s == "QQQ" else None) if "error" not in r
                         else [("Error", r["error"], "", "neg")]) for s, r in o["symbols"].items()],
            "foot": "Flow dollars are model estimates. Information only, not a trade signal."}


# ---------------------------------------------------------------- layouts
def _text_rows(rs):
    L = []
    for label, value, small, _tone in rs:
        if small and LABEL + len(value) + 2 + len(small) <= WIDTH:
            L.append(f"{label:<{LABEL}}{value}  {small}")
            continue
        L.append(f"{label:<{LABEL}}{value}")
        if small:
            L += textwrap.wrap(small, WIDTH - 2, initial_indent="  ", subsequent_indent="  ")
    return L


def text(c, banner="", extra=()):
    rule = "-" * WIDTH
    L = [banner, ""] if banner else []
    L += [c["title"].upper()]
    for p in c["intro"]:
        L += textwrap.wrap(p, WIDTH)
    if c["warn"]:
        L += [""] + textwrap.wrap(c["warn"], WIDTH)
    if c["market"]:
        L += ["", "MARKET"] + _text_rows(c["market"])
    for s, rs in c["symbols"]:
        L += [rule, s] + _text_rows(rs)
    for sec in extra:
        if isinstance(sec, dict):                       # a full section, laid out like a symbol
            L += [rule, sec["title"].upper()] + textwrap.wrap(sec["warn"], WIDTH) + _text_rows(sec["rows"])
            L += [w for n in sec["notes"] for w in textwrap.wrap(n, WIDTH)]
    L += [rule] + textwrap.wrap(c["foot"], WIDTH)
    for block in extra:
        if block and not isinstance(block, dict):
            L += [rule] + [w for line in block.splitlines()
                           for w in (textwrap.wrap(line.strip(), WIDTH) or [""])]
    return "\n".join(L)


# Styles sit on the elements themselves: Gmail may drop a <style> block. No background
# and no black or white, so the email follows the reader's light or dark theme.
SEC = "<div style='border-top:1px solid #9a9a9a;margin-top:14px;padding-top:12px'>"
P = f"<p style='font-size:13px;color:{GREY};margin:0 4px 4px'>"


def _html_rows(rs):
    e, out = html.escape, []
    for label, value, small, tone in rs:
        v = e(value)
        if label == "Price":
            v = f"<b>{v}</b>"
        elif label == "Gamma" or label == "Error":
            v = f"<b style='color:{GREEN if tone == 'pos' else RED}'>{v}</b>"
        elif tone == "here":                            # the zone we are in
            v = f"<b>{v}</b>"
        out.append(f"<tr><td width=104 valign=top style='color:{GREY}'>{e(label)}</td><td>{v}"
                   + (f"{'&nbsp; ' if len(value) + len(small) <= 26 else '<br>'}"
                      f"<span style='font-size:13px;color:{GREY}'>{e(small).replace('&lt;-', '&larr;')}</span>" if small else "")
                   + "</td></tr>")
    return "<table width='100%' cellpadding=4 cellspacing=0>" + "".join(out) + "</table>"


def _heading(s, size=18):
    return f"<div style='font-size:{size}px;font-weight:bold;margin:0 4px 4px'>{html.escape(s)}</div>"


def to_html(c, banner="", extra=()):
    e = html.escape
    alert = lambda s: f"<div style='color:{RED};font-weight:bold;margin:8px 4px'>{s}</div>"
    H = ["<div style='font-family:Arial,Helvetica,sans-serif;font-size:16px;line-height:1.35;max-width:520px'>"]
    if banner:
        H.append(alert("<br>".join(e(x.strip()) for x in banner.splitlines() if x.strip("= "))))
    H.append(_heading(c["title"], 20) + "".join(f"{P}{e(p)}</p>" for p in c["intro"]))
    if c["warn"]:
        H.append(alert(e(c["warn"])))
    if c["market"]:
        H.append(f"{SEC}{_heading('Market')}{_html_rows(c['market'])}</div>")
    for s, rs in c["symbols"]:
        H.append(f"{SEC}{_heading(s)}{_html_rows(rs)}</div>")
    for sec in extra:
        if isinstance(sec, dict):
            H.append(f"{SEC}{_heading(sec['title'])}{alert(e(sec['warn'])) if sec['warn'] else ''}{_html_rows(sec['rows'])}"
                     + "".join(f"{P}{e(n)}</p>" for n in sec["notes"]) + "</div>")
    H.append(f"{SEC}{P}{e(c['foot'])}</p>")
    for block in extra:
        if block and not isinstance(block, dict):
            H.append("".join(f"{P}{e(x.strip())}</p>" for x in block.splitlines() if x.strip()))
    return "\n".join(H + ["</div></div>"])
