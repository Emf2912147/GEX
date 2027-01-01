"""Layout of the Morning Levels emails. Synthetic data."""

import re

import morning_email as me


def symbol(**kw):
    r = {"last": 100.0, "last_at": "2026-12-24T13:06:44-05:00", "call_wall": 110.0, "put_wall": 97.5,
         "gamma": {"regime": "negative", "net_gex": -2.5e9, "net_rank_pct": 2.6, "sessions": 40, "flip": 101.5},
         "iv": {"iv30_now": .168, "iv30_avg": .228, "pctile": 1.2}, "vol": None,
         "divergence": {"state": "neutral", "rsi_hourly": 55.0}, "flows": None}
    r.update(kw)
    return r


def email(close=True, **kw):
    o = {"symbols": {"AAA": symbol(**kw), "BBB": {"error": "no intraday captures"}}, "stale": False,
         "book_session": "2026-12-23", "prev_session": "2026-12-24", "flow_market": None}
    return me.content(o, close)


def test_ordinals():
    assert [me.ordinal(x) for x in (1, 2, 3, 11, 12, 13, 21, 81, 100)] == [
        "1st", "2nd", "3rd", "11th", "12th", "13th", "21st", "81st", "100th"]


def test_text_is_narrow_and_says_the_real_capture_time():
    t = me.text(email())
    assert max(map(len, t.splitlines())) <= me.WIDTH
    assert "1:06" in t and "4:00" not in t
    assert re.search(r"^Put wall +97.5  -2.5%$", t, re.M) and "3rd percentile" in t


def test_html_carries_the_same_figures_as_the_text():
    c = email()
    h = me.to_html(c)
    for _, rs in c["symbols"]:
        for label, value, small, _ in rs:
            assert label in h and me.html.escape(value) in h and me.html.escape(small) in h
    assert "<style" not in h and h.count("<div") == h.count("</div>")


def test_graded_email_marks_a_crossed_wall():
    x = lambda k, wall=None: {"strike": k, "grade": "B", "label": "solid", "wall": wall}
    r = symbol(resistance=[x(105.0)], support=[x(95.0), x(90.0, "put_wall")], walls_crossed=[x(99.0, "call_wall")])
    del r["call_wall"], r["put_wall"]
    got = {label: small for label, _, small, _ in me.rows(r)}
    assert "crossed" in got["Call wall"] and "crossed" not in got["Put wall"] and "Resistance" in got


def test_feed_session_is_the_oldest_one_shown():
    import morning_brief as mb
    feed = {s: {"levels": {"session": "2026-12-28"}} for s in mb.SYMBOLS}
    assert mb.feed_session(feed) == "2026-12-28"
    feed["IWM"]["levels"]["session"] = "2026-12-24"
    assert mb.feed_session(feed) == "2026-12-24"
    feed["IWM"] = {"levels": None}                      # rebuilt session, no graded levels
    assert mb.feed_session(feed) == "2026-12-28"
    assert mb.feed_session({}) is None


def test_price_levels_run_highest_to_lowest():
    x = lambda k, wall=None: {"strike": k, "grade": "B", "label": "solid", "wall": wall}
    r = symbol(resistance=[x(105.0), x(110.0, "call_wall")], support=[x(98.0), x(90.0), x(95.0, "put_wall")],
               walls_crossed=[])
    del r["call_wall"], r["put_wall"]
    for rs, want in ((me.rows(r), ["Call wall", "Resistance", "Flip", "Price", "Support", "Put wall", "Support"]),
                     (me.rows(symbol()), ["Call wall", "Flip", "Price", "Put wall"])):
        ladder = rs[:[label for label, *_ in rs].index("Gamma")]
        assert [label for label, *_ in ladder] == want
        values = [float(v.replace(",", "")) for _, v, *_ in ladder]
        assert values == sorted(values, reverse=True)


def cap(score=0.0, dd=6.23, **kw):
    return {**{"score": score, "change_5d": 0.0, "max_10d": 13.6, "spx_close": 7331.44, "dd_from_6m_high_pct": dd,
               "markers_only_score": 14.5, "depth_factor": 0.0, "major_dd_pct": 15.0, "at_10d_low": False,
               "top_markers": [{"label": "3-day VIX jump", "percentile": 88}, {"label": "90% down-volume day", "percentile": 72},
                               {"label": "wide daily range", "percentile": 63}]}, **kw}


def test_capitulation_says_which_zone_we_are_in():
    import capitulation_score as cs
    import morning_brief as mb
    assert [z[0] for z in mb.CAP_ZONES] == [z[0] for z in cs.ZONES]
    for score, name, away in ((0, "NORMAL", 30), (29.9, "NORMAL", 1), (30, "WATCH", 20), (59.6, "ELEVATED", 1),
                              (60, "APPROACHING MAJOR", 10), (70, "MAJOR ZONE", 10), (80, "PEAK", None), (100, "PEAK", None)):
        rows = mb.capitulation_section(cap(score))["rows"]
        assert rows[0][:2] == ("Zone now", name)
        assert [r[1].upper() for r in rows if "you are here" in r[2]] == [name]
        assert (f"{away} points below" in rows[1][2]) if away else rows[1][2] == ""
        assert name.split()[0] in cs.zone(score)         # same zone as the score file's own name
    ladder = [r[0] for r in rows[2:8]]
    assert ladder == ["80+", "70-80", "60-70", "50-60", "30-50", "0-30"]


def test_capitulation_section_in_both_versions():
    import morning_brief as mb
    c = email()
    for warn in ("", "Data is only through 2026-12-28."):
        sec = mb.capitulation_section(cap(), warn)
        t, h = me.text(c, "", ["", sec]), me.to_html(c, "", ["", sec])
        assert max(map(len, t.splitlines())) <= me.WIDTH
        assert "Zone now    NORMAL" in t and "0-30        Normal  <- you are here" in t and "10% level" not in t
        assert all(len(r[0]) < me.LABEL for r in sec["rows"])
        assert "<b>NORMAL</b>" in h and h.count("you are here") == 1 and "&larr; you are here" in h
        assert "72nd percentile" in h and "63rd percentile" in h and "WARNING" not in t
        assert (warn in h) and h.count("<div") == h.count("</div")
        assert h.index("Capitulation") < h.index(c["foot"][:20])
    sec = mb.capitulation_section(cap(20, 11.0, depth_factor=0.43))
    assert "They count 43% now." in sec["notes"][0]


def test_spx_from_the_top(tmp_path):
    import morning_brief as mb
    p = tmp_path / "SPX.csv"
    p.write_text("date,open,high,low,close,volume\n2026-10-06,1,1,1,7818.93,0\n2026-10-10,1,1,1,9999,0\n2026-12-30,1,1,1,7331.44,0\n")
    at = "2026-12-31T16:06:49-05:00"
    rows = lambda last: {r[0]: r[1:3] for r in mb.top_section({"last": last, "last_at": at}, p)["rows"]}
    r = rows(7265.61)
    assert r["Top"] == ("7,818.93", "highest close, Tue Oct 6, 2026")       # the stray Saturday row does not count
    assert r["10% level"][0] == "7,037.04" and r["SPX"] == ("7,265.61", "Thu Dec 31; 7.1% below the top")
    assert r["Distance"] == ("229 points", "a 3.1% drop reaches the 10% level")
    assert rows(6893.46)["Distance"] == ("144 points", "SPX is 2.0% below the 10% level")
    assert rows(7900.0)["Top"] == ("7,900.00", "highest close, Thu Dec 31, 2026") and rows(7900.0)["SPX"][1].endswith("at the top")
    assert mb.top_section(None, p) == "" and mb.top_section({"error": "x"}, p) == "" and mb.top_section({"last": 1, "last_at": at}, tmp_path / "no") == ""
    sec = mb.top_section({"last": 7265.61, "last_at": at}, p)
    t, h = me.text(email(), "", ["", sec]), me.to_html(email(), "", ["", sec])
    assert max(map(len, t.splitlines())) <= me.WIDTH and "10% level   7,037.04" in t and "<b>7,037.04</b>" in h


def test_the_zone_cannot_change_above_the_10_percent_level():
    import capitulation_score as cs
    top = 100 * (0.10 - cs.DEPTH_START) / (cs.DEPTH_FULL - cs.DEPTH_START)      # best possible score at 10% down
    assert cs.zone(top) == "NORMAL" and cs.zone(100 * (0.102 - cs.DEPTH_START) / (cs.DEPTH_FULL - cs.DEPTH_START)) == "WATCH"


def test_a_market_holiday_does_not_make_the_score_look_old():
    import datetime as dt
    import morning_brief as mb
    for as_of, today, old in (("2026-12-24", "2026-12-28", False), ("2026-12-30", "2026-12-31", False), ("2026-12-29", "2026-12-31", True),
                              ("2026-12-31", "2027-01-01", False), ("2026-12-31", "2027-01-04", False), ("2026-12-30", "2027-01-04", True),
                              ("2027-01-08", "2027-01-09", False), ("2027-01-15", "2027-01-19", False)):
        assert mb.capitulation_is_old(as_of, dt.date.fromisoformat(today)) is old, (as_of, today)


def test_capitulation_block_reads_the_score_file(tmp_path, monkeypatch):
    import json
    import morning_brief as mb
    (tmp_path / "history").mkdir()
    monkeypatch.setattr(mb, "__file__", str(tmp_path / "morning_brief.py"))
    assert mb.capitulation_block() == ("", "")
    put = lambda **kw: (tmp_path / "history" / "capitulation_score.json").write_text(json.dumps({**cap(**kw), "zone": "X"}))
    put(as_of="2020-01-02")
    banner, sec = mb.capitulation_block()
    assert banner == "" and sec["rows"][0][1] == "NORMAL" and "2020-01-02" in sec["warn"]
    put(score=72, dd=16.0, as_of="2099-01-02")
    banner, sec = mb.capitulation_block()
    assert "72/100" in banner and sec["rows"][0][1] == "MAJOR ZONE" and sec["warn"] == ""


def test_price_comes_from_the_capture_just_after_the_close():
    import pandas as pd
    import morning_brief as mb
    def newest(*stamps):
        s = pd.DataFrame({"symbol": "QQQ", "t": pd.to_datetime(list(stamps)).tz_localize("America/New_York"), "spot": range(len(stamps))})
        r = mb.newest_price(s, "QQQ")
        return None if r is None else r["t"].strftime("%H:%M")
    assert newest("2026-12-31 15:51", "2026-12-31 16:06") == "16:06"
    assert newest("2026-12-31 15:51", "2026-12-31 18:20") == "15:51"       # after-hours prices do not count
    assert newest("2026-12-24 12:51", "2026-12-24 13:06") == "13:06"       # early close
    assert newest("2026-12-24 12:51", "2026-12-24 14:06") == "12:51"
    assert mb.newest_price(pd.DataFrame({"symbol": [], "t": pd.to_datetime([]), "spot": []}), "QQQ") is None


def test_without_a_fresh_capture_the_email_uses_closing_data():
    import datetime as dt
    import morning_brief as mb
    fri, sat, mon = dt.date(2027, 1, 1), dt.date(2027, 1, 2), dt.date(2027, 1, 4)
    assert mb.closed_today(mon) == "" and mb.closed_today(dt.date(2026, 12, 31)) == ""
    assert mb.closed_today(fri) == mb.closed_today(sat) == "The market is closed today. Settled walls and grades return Mon Jan 4."
    old, good = {"stale": True, "vix": {"vix": 17.6}, "n": "book"}, lambda: {"stale": False, "n": "close"}
    for d, late in ((fri, False), (sat, False), (mon, True)):
        o, closing = mb.newest_version(old, good, d)
        assert closing and o["n"] == "close" and o["vix"]["vix"] == 17.6 and o["capture_late"] is late
    assert mb.newest_version(old, lambda: {"stale": True}, mon) == (old, False)     # nothing newer: keep the WARNING
    fresh = {"stale": False}
    assert mb.newest_version(fresh, good, mon) == (fresh, False)


def test_a_late_capture_is_flagged():
    o = {"symbols": {"AAA": symbol()}, "stale": False, "prev_session": "2026-12-31", "flow_market": None}
    assert "WARNING" not in me.text(me.content(o, True, closed="The market is closed today."))
    assert "WARNING" in me.text(me.content({**o, "capture_late": True}, True))      # the task puts it in the subject


def test_market_flow_names_only_the_graded_indexes():
    assert me.flow_members({"symbols": ["SPX", "QQQ", "IWM"]}) == "SPX, QQQ and IWM together"
    assert me.flow_members({"symbols": ["QQQ", "IWM"]}) == "QQQ and IWM only; SPX not graded"
    assert me.flow_members({"symbols": ["IWM"]}) == "IWM only; SPX and QQQ not graded"
    assert me.flow_members({}) == "SPX, QQQ and IWM together"
