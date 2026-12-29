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


def test_market_flow_names_only_the_graded_indexes():
    assert me.flow_members({"symbols": ["SPX", "QQQ", "IWM"]}) == "SPX, QQQ and IWM together"
    assert me.flow_members({"symbols": ["QQQ", "IWM"]}) == "QQQ and IWM only; SPX not graded"
    assert me.flow_members({"symbols": ["IWM"]}) == "IWM only; SPX and QQQ not graded"
    assert me.flow_members({}) == "SPX, QQQ and IWM together"
