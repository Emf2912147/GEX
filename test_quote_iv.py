"""SPX volatility solved from quotes; settled morning contracts dropped."""
from datetime import datetime, timedelta, timezone

import numpy as np

import quote_iv as q

NOW = datetime(2026, 12, 18, 16, 0, tzinfo=timezone.utc)          # 11:00 ET, monthly expiration


def _rows(exp, root, vol, feed_iv, hours):
    T = hours / 24 / 365
    K = np.arange(7000, 7601, 25.0)
    out = []
    for cp in "CP":
        p = q._price(7300.0, K, T, vol, np.full(len(K), cp == "C"), np.exp(-q.RATE * T))
        out += [[exp, k, cp, 10, 0, feed_iv, 0, 0, round(max(x - .05, .05), 2), round(x + .05, 2), x, 0, root]
                for k, x in zip(K, p)]
    return out


def _block(**kw):
    hours = (datetime(2027, 1, 8, 21, tzinfo=timezone.utc) - NOW) / timedelta(hours=1)
    return {"ok": True, "spot": 7300.0, "contracts": _rows("2027-01-08", "SPXW", 0.12, 15.0, hours), **kw}


def test_volatility_comes_back_from_the_quotes():
    b = q.fix_block(_block(), NOW)
    near = [r[5] for r in b["contracts"] if abs(r[1] - 7300) <= 150]
    assert max(abs(v - 12.0) for v in near) < 0.15


def test_other_sources_and_other_symbols_are_left_alone():
    t = _block(source="tastytrade")
    assert q.fix_block(t, NOW) is t
    s = _block()
    for r in s["contracts"]:
        r[12] = "SPY"
    assert q.fix_block(s, NOW) is s


def test_no_quotes_keeps_the_feed_figure():
    b = _block()
    for r in b["contracts"]:
        r[8] = r[9] = 0.0
    assert {r[5] for r in q.fix_block(b, NOW)["contracts"]} == {15.0}


def test_settled_morning_contracts_drop_only_after_the_open():
    b = _block()
    b["contracts"] += _rows("2026-12-18", "SPX", 0.2, -999.0, 5)
    roots = lambda x: {(r[0], r[12]) for r in x["contracts"]}
    assert ("2026-12-18", "SPX") not in roots(q.fix_block(b, NOW))
    assert ("2026-12-18", "SPX") in roots(q.fix_block(b, NOW - timedelta(hours=4)))
