"""The single market report and the modules under it (2026-12-27)."""
import json
import os
import re
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import pytest

import build_dashboard as bd
import build_report as br
import market_risk as mr
import range_forecast as rf
import settled_gamma as sg
import watchdog

HERE = os.path.dirname(os.path.abspath(__file__))
HIST = os.path.join(HERE, "history")


def test_regime_is_price_against_the_flip_not_net_gex():
    assert sg.regime(101, 100) == ("positive", False)
    assert sg.regime(99, 100) == ("negative", False)
    assert sg.regime(100.2, 100) == ("positive", True)
    assert sg.regime(100, float("nan"), "negative") == ("negative", False)


def test_net_gex_uses_our_spot_and_drops_expired_contracts():
    exp = pd.to_datetime(["2026-12-24T18:00Z", "2027-01-08T21:00Z"], utc=True)
    c = pd.DataFrame({"expiry": exp, "dte": [1.0, 16.0], "iv": [0.15, 0.15], "strike": [100.0, 100.0],
                      "type": ["C", "C"], "oi": [1000, 1000], "gamma": [9.0, 9.0]})
    both, later = sg.net_gex(c, 100), sg.net_gex(c, 100, after=date(2026, 12, 24))
    assert 0 < later < both
    pct = c.assign(iv=[15.0, 15.0])
    assert sg.net_gex(pct, 100) == pytest.approx(both)


def test_forecast_grows_with_vix_and_refuses_tlt_and_bad_input():
    a, b = rf.forecast("SPX", 7431, 14.8), rf.forecast("SPX", 7431, 30)
    assert 45 < a["pts"] < 65 and b["pts"] > 2 * a["pts"]
    assert a["lo_pts"] < a["pts"] < a["hi_pts"]
    assert rf.forecast("TLT", 80, 15) is None
    assert rf.forecast("SPX", 7431, None) is None and rf.forecast("SPX", 7431, 0) is None


def _series(n, start, end, last="2026-12-24"):
    d, out = date.fromisoformat(last), []
    while len(out) < n:
        if mr.mc.is_trading_day(d):
            out.append(str(d))
        d -= timedelta(days=1)
    return out[::-1], [start + (end - start) * i / (n - 1) for i in range(n)]


def test_strains_switch_on_and_stale_or_missing_data_is_neither():
    s = date(2026, 12, 24)
    got = {i["key"]: i for i in mr.compute({"USO": _series(300, 50, 200)}, s)["strains"]}
    assert got["oil"]["state"] == "on" and got["dollar"]["state"] == "no data"
    old = {i["key"]: i for i in mr.compute({"USO": _series(300, 50, 200, "2026-12-14")}, s)["strains"]}
    assert old["oil"]["state"] == "stale"


def test_twenty_day_low_compares_with_the_prior_twenty():
    d, c = _series(300, 100, 100)
    c[-1] = 99.0
    trig = {i["key"]: i for i in mr.compute({"SPX": (d, c)}, date(2026, 12, 24))["triggers"]}
    assert trig["low20"]["state"] == "on" and trig["dd10"]["state"] == "off"


def test_ten_year_yield_quoted_times_ten_is_scaled():
    d, c = _series(300, 40.0, 52.0)
    x = {i["key"]: i for i in mr.compute({"TNX": (d, c)}, date(2026, 12, 24))["strains"]}["rates"]
    assert x["shown"].startswith("5.20%")


def test_watchdog_flags_blank_options_and_missed_sessions(tmp_path):
    p = tmp_path / "t.csv"
    pd.DataFrame({"capture_ts": ["2026-12-16T23:00:00+00:00"] * 10, "ticker": list("ABCDEFGHIJ"),
                  "atm_oi": [None] * 9 + [5]}).to_csv(p, index=False)
    levels = [lv for lv, _ in watchdog.sector_coverage(str(p), datetime(2026, 12, 21, 12))]
    assert levels == ["fail", "fail"]


@pytest.fixture(scope="module")
def page(tmp_path_factory):
    root = tmp_path_factory.mktemp("rep")
    docs, hist = root / "docs", root / "history"
    import shutil
    shutil.copytree(HIST, hist, ignore=shutil.ignore_patterns("*.log"))
    docs.mkdir()
    m = pytest.MonkeyPatch()
    m.setattr(mr, "_fetch", lambda s: (None, None))
    bd.build_latest_json(str(hist), str(docs))
    m.undo()
    return (docs / "index.html").read_text(encoding="utf-8"), json.loads((docs / "latest.json").read_text())


def test_report_is_built_with_the_feed_and_has_no_holes(page):
    text = page[0]
    assert "{{" not in text
    assert not re.search(r">[^<]*\bnan\b", text, re.I)


def test_items_without_an_edge_are_off_the_report_but_still_in_the_feed(page):
    text, feed = page
    body = re.sub(r"<(style|script).*?</\1>", "", text, flags=re.S).lower()
    for gone in ("call wall", "put wall", "support &amp; resistance", "mean-reverting", "flow intensity", "grade"):
        assert gone not in body
    assert feed["SPX"]["call_wall"] and "levels" in feed["SPX"]


def test_feed_regime_matches_the_flip(page):
    for k, v in page[1].items():
        if isinstance(v, dict) and v.get("flip"):
            assert v["regime"] == ("positive" if v["spot"] >= v["flip"] else "negative"), k


def test_page_expires_after_the_second_following_session(tmp_path, page):
    exp = json.loads(re.search(r'id="d" type="application/json">(.*?)</script>', page[0], re.S).group(1))["expires"]
    asof = pd.Timestamp(json.loads(re.search(r'id="d" type="application/json">(.*?)</script>', page[0], re.S).group(1))["spx"][-1][0])
    want = br.next_session(br.next_session(asof.date()))
    assert exp[:10] == str(want)


def test_phantom_weekend_session_is_ignored():
    d, c = _series(300, 100, 130)
    i = max(k for k, x in enumerate(d) if date.fromisoformat(x).weekday() == 0)
    sun = str(date.fromordinal(date.fromisoformat(d[i]).toordinal() - 1))
    odd = (d[:i] + [sun] + d[i:], c[:i] + [c[i - 1]] + c[i:])
    assert mr.compute({"USO": (d, c)}, date(2026, 12, 24)) == mr.compute({"USO": odd}, date(2026, 12, 24))


def test_monitor_section_is_opt_in_and_drops_old_readings(page):
    assert "slower monitor" not in page[0]
    st = {"stage": 4, "stage_name": "Critical", "as_of": "2026-12-24", "gap": -5.1,
          "signals": [{"key": "crit", "k": 11, "n": 14, "base": 0.23, "lo": 0.52, "hi": 0.8}]}
    assert "11 of 14" in br.monitor_section(st, None, date(2026, 12, 24))
    assert br.monitor_section({**st, "as_of": "2026-12-14"}, None, date(2026, 12, 24)) == ""


def _member(n, last, split_at=None):
    days = [str(d.date()) for d in pd.bdate_range(end="2026-12-24", periods=n)]
    return "date,open,high,low,close,volume\n" + "".join(
        f"{d},{v},{v},{v},{v},1\n" for d, v in ((d, (800 if split_at and i < split_at else 100) if i < n - 1 else last)
                                             for i, d in enumerate(days)))


def test_stock_breadth_counts_and_split_adjustment(tmp_path, monkeypatch):
    import stock_breadth as sb
    monkeypatch.setattr(sb, "MIN_STOCKS", 2)
    (tmp_path / "UP.csv").write_text(_member(300, 110))
    (tmp_path / "DOWN.csv").write_text(_member(300, 90))
    (tmp_path / "SPLIT.csv").write_text(_member(300, 110, split_at=250))   # 8 for 1
    (tmp_path / "NEW.csv").write_text(_member(60, 110))
    got = {w["days"]: (w["above"], w["of"]) for w in sb.breadth_block(folder=str(tmp_path))["windows"]}
    assert got == {20: (3, 4), 50: (3, 4), 100: (2, 3), 200: (2, 3)}
    assert sb.breadth_block(folder=str(tmp_path / "none")) is None
