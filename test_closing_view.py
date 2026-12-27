"""The chart moves to the closing capture after a close, and back once it settles."""

import pandas as pd

import build_dashboard as bd


def setup(tmp_path, cap):
    day = str(pd.Timestamp(cap).tz_convert("America/New_York").date())
    d = tmp_path / "intraday" / day
    d.mkdir(parents=True)
    rows = []
    for exp in (day, "2027-01-15"):
        for k in range(90, 111):
            for t in "CP":
                # the expiring book is all calls, the surviving one mostly puts
                oi = (5000 if t == "C" else 0) if exp == day else (100 if t == "C" else 900)
                rows.append({"symbol": "TST", "capture_ts": cap, "spot": 100.0,
                             "expiry": pd.Timestamp(exp + " 21:00"), "strike": float(k), "type": t,
                             "oi": oi, "iv": 0.2, "gamma": 0.05, "delta": 0.5, "volume": 0})
    pd.DataFrame(rows).to_parquet(d / "TST__010000.parquet")
    return pd.Series({"symbol": "TST", "capture_ts": cap, "spot": 100.0, "flip": 1.0, "atm_iv_30": 0.2,
                      "call_wall": 1, "put_wall": 1, "net_gex_window": 1.0, "regime": "positive"})


def test_early_close_uses_the_capture_and_drops_expired_options(tmp_path):
    st = setup(tmp_path, "2026-12-24T18:06:44+00:00")
    v = bd.closing_view(str(tmp_path), "TST", st, "2026-12-23")
    assert str(v["day"]) == "2026-12-24"
    # bars: the expiring book is gone (it held all the big call bars)
    assert v["bars"]["calls"].sum() < abs(v["bars"]["puts"].sum())
    # flip and figures: the capture's own, which saw the full chain
    assert v["bars"]["flip"] == 1.0 and v["box"]["net_gex_window"] == 1.0
    assert v["band"][0] < 100 < v["band"][1]


def test_settled_book_takes_over_when_it_arrives(tmp_path):
    st = setup(tmp_path, "2026-12-24T18:06:44+00:00")
    assert bd.closing_view(str(tmp_path), "TST", st, "2026-12-24") is None


def test_not_used_while_the_market_is_open(tmp_path):
    st = setup(tmp_path, "2026-12-23T18:06:44+00:00")          # 1:06 PM on a full day
    assert bd.closing_view(str(tmp_path), "TST", st, "2026-12-22") is None
    assert bd.closing_view(str(tmp_path), "TST", None, "2026-12-22") is None
