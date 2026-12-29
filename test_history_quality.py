"""history_quality.py: day-old open interest is caught, and settled grades stay put. Synthetic data."""

import os

import pandas as pd

import history_quality as hq


def chain(oi, ts, spot=100.0):
    k = [90 + i * 0.25 for i in range(81)]
    return pd.DataFrame({"symbol": "SPX", "capture_ts": ts, "expiry": pd.Timestamp("2027-01-15 21:00"),
                         "strike": k, "type": "C", "oi": [oi + i for i in range(81)], "spot": spot})


def store(tmp_path, stored_oi, next_oi):
    raw, intra = tmp_path / "raw" / "2026-12-18", tmp_path / "intraday" / "2026-12-21"
    raw.mkdir(parents=True)
    intra.mkdir(parents=True)
    chain(stored_oi, "2026-12-21T12:00:00+00:00").to_parquet(raw / "SPX.parquet")
    chain(1, "2026-12-21T01:00:00+00:00").to_parquet(intra / "SPX__010000.parquet")     # Sunday night: ignored
    chain(next_oi, "2026-12-21T14:36:00+00:00").to_parquet(intra / "SPX__360000.parquet")
    pd.DataFrame({"session_date": ["2026-12-18"], "symbol": ["SPX"], "spot": [100.0]}).to_csv(
        tmp_path / "daily_metrics.csv", index=False)
    return str(tmp_path), str(tmp_path / "ledger.csv")


def test_matching_open_interest_is_verified_and_day_old_is_stale(tmp_path):
    hist, led = store(tmp_path / "a", 500, 500)
    assert hq.update(hist, led)[0]["2026-12-18", "SPX"]["grade"] == "verified"
    hist, led = store(tmp_path / "b", 400, 500)
    assert hq.update(hist, led)[0]["2026-12-18", "SPX"]["grade"] == "stale"
    assert len(hq.problems(["2026-12-18"], led)) == 1 and not hq.problems(["2026-12-21"], led)


def test_a_settled_grade_is_never_regraded_but_pending_is(tmp_path):
    hist, led = store(tmp_path, 400, 500)
    row = dict(session="2026-12-18", symbol="SPX", grade="repaired", same_oi="", note="")
    hq.save({("2026-12-18", "SPX"): row}, led)
    assert hq.update(hist, led)[0]["2026-12-18", "SPX"]["grade"] == "repaired"
    hq.save({("2026-12-18", "SPX"): {**row, "grade": "pending"}}, led)
    assert hq.update(hist, led)[0]["2026-12-18", "SPX"]["grade"] == "stale"


def test_pending_until_the_next_trading_day_has_chains(tmp_path):
    hist, led = store(tmp_path, 500, 500)
    os.rename(os.path.join(hist, "intraday", "2026-12-21"), os.path.join(hist, "intraday", "2026-12-22"))
    assert hq.update(hist, led)[0]["2026-12-18", "SPX"]["grade"] == "pending"


def test_the_90th_session_skips_holidays():
    assert hq.reach(89, "2026-12-31") == "2027-01-04"
