"""
Tests for vol_metrics.py and the latest.json vol enrichment.

    python -m pytest test_vol_metrics.py -q

Uses the stored 2026-10-16 chains in history/raw, so the expected values are
the ones the pipeline actually published.
"""

import json
import math
import shutil
import os

import numpy as np
import pandas as pd
import pytest

import build_dashboard as bd
import vol_metrics as vm

HERE = os.path.dirname(os.path.abspath(__file__))
HIST = os.path.join(HERE, "history")
DATE = "2026-10-16"


def chain(symbol, date=DATE):
    path = os.path.join(HIST, "raw", date, f"{symbol}.parquet")
    if not os.path.exists(path):
        pytest.skip(f"{path} not in this checkout")
    df = pd.read_parquet(path)
    df = df[df["dte"] > 0].copy()
    df["T"] = df["dte"] / 365.0
    return df, float(df["spot"].iloc[0])


# ------------------------------------------------------------------
# Pure functions
# ------------------------------------------------------------------

def test_realized_vol_matches_hand_calculation():
    rng = np.random.default_rng(7)
    rets = rng.normal(0, 0.01, 20)
    closes = pd.Series(100 * np.exp(np.cumsum(np.r_[0, rets])))
    expected = np.std(rets, ddof=1) * math.sqrt(252)
    assert vm.realized_vol(closes) == pytest.approx(expected)


def test_realized_vol_needs_21_closes():
    assert vm.realized_vol(pd.Series(np.linspace(100, 110, 20))) is None


def test_constant_maturity_interpolates_total_variance():
    term = pd.DataFrame({"T": [10 / 365, 40 / 365], "atm_iv": [0.20, 0.10]})
    iv, extrapolated = vm.constant_maturity_iv(term, 30)
    v10, v40 = 0.20 ** 2 * 10 / 365, 0.10 ** 2 * 40 / 365
    var30 = v10 + (v40 - v10) * (20 / 30)
    assert iv == pytest.approx(math.sqrt(var30 / (30 / 365)))
    assert not extrapolated


def test_constant_maturity_flags_extrapolation():
    term = pd.DataFrame({"T": [10 / 365], "atm_iv": [0.2]})
    iv, extrapolated = vm.constant_maturity_iv(term, 30)
    assert iv == 0.2 and extrapolated


# ------------------------------------------------------------------
# Real chains
# ------------------------------------------------------------------

def test_spx_metrics_are_in_a_sane_range():
    df, spot = chain("SPX")
    out = vm.compute(df, spot, df[df["dte"] <= 30])
    assert 0.05 < out["atm_iv_30d"] < 0.6
    assert 0.05 < out["atm_iv_7d"] < 0.6
    assert out["skew_25d"] > 0                 # index puts bid over calls
    assert 0.5 < out["term_ratio"] < 1.5


def test_spx_atm_iv_agrees_with_intraday_capture():
    # gex_intraday.py measured 0.14065 at the close with its own method.
    df, spot = chain("SPX")
    out = vm.compute(df, spot, df[df["dte"] <= 30])
    assert out["atm_iv_30d"] == pytest.approx(0.1407, abs=0.003)


def test_vol_trigger_sits_above_the_flip_when_profile_has_positive_gamma():
    import gamma_exposure as gx
    for sym in ("SPX", "QQQ", "TLT", "GLD"):
        df, spot = chain(sym)
        c = df[df["dte"] <= 30]
        _, net, flip = gx.gamma_profile(c, spot * 0.85, spot * 1.15)
        trig = vm.vol_trigger(c, spot)
        assert trig is not None and flip is not None, sym
        assert trig > flip, sym


def test_vol_trigger_spx_value():
    df, spot = chain("SPX")
    assert vm.vol_trigger(df[df["dte"] <= 30], spot) == pytest.approx(7790.57, abs=0.5)


# ------------------------------------------------------------------
# latest.json enrichment
# ------------------------------------------------------------------

@pytest.fixture(scope="module")
def feed(tmp_path_factory):
    out = tmp_path_factory.mktemp("docs")
    # A copy: building the feed writes flow_metrics.csv and sign_metrics.csv.
    hist = tmp_path_factory.mktemp("h") / "history"
    shutil.copytree(HIST, hist, ignore=shutil.ignore_patterns("intraday", "*.log"))
    bd.build_latest_json(str(hist), str(out))
    return json.loads((out / "latest.json").read_text())


def test_existing_fields_are_untouched(feed):
    for sym, rec in feed.items():
        if sym == "market" or not isinstance(rec, dict):   # skip metadata (generated_utc, published_utc)
            continue
        for key in ("spot", "flip", "call_wall", "put_wall", "regime",
                    "net_gex_full", "flip_pct_vs_spot"):
            assert key in rec, (sym, key)


def test_every_symbol_has_a_vol_block(feed):
    for sym, rec in feed.items():
        if sym == "market" or not isinstance(rec, dict):   # skip metadata (generated_utc, published_utc)
            continue
        vol = rec["vol"]
        for key in ("atm_iv_7d", "atm_iv_30d", "term_ratio", "skew_25d",
                    "vol_trigger", "rv_20d", "iv_rv_ratio", "rv_source"):
            assert key in vol, (sym, key)


def test_rv_prefers_index_history_and_falls_back_to_captured_closes(feed):
    assert feed["SPX"]["vol"]["rv_source"] == "index_history:SPX"
    # Since 2026-11-25 each symbol's realized_vol.csv row uses its own series;
    # until a symbol has a fresh row, this repo's own closes stand in.
    for sym in ("SPY", "QQQ", "IWM", "XLK", "SMH", "XLF", "GLD", "TLT"):
        assert feed[sym]["vol"]["rv_source"] in (f"index_history:{sym}", "index_history:SPX",
                                                 "index_history:RUT", "captured_closes"), sym
    assert feed["QQQ"]["vol"]["rv_20d"] is not None


def test_missing_rv_is_reported_as_null_not_guessed(feed):
    # A symbol without 21 closes reports rv_20d as null, and then the ratio
    # is null too. (TLT, added 2026-10-08, was the example until it had them.)
    for sym, rec in feed.items():
        if sym == "market" or not isinstance(rec, dict):   # skip metadata (generated_utc, published_utc)
            continue
        if rec["vol"]["rv_20d"] is None:
            assert rec["vol"]["iv_rv_ratio"] is None, sym
        else:
            assert rec["vol"]["rv_20d"] > 0, sym


def test_market_vix_block(feed):
    vix = feed["market"]["vix"]
    assert vix["vix"] > 0
    assert "term_state" in vix


# ------------------------------------------------------------------
# IV smile (agent prices its spreads from it)
# ------------------------------------------------------------------

def test_smile_targets_the_weekly_nearest_seven_days():
    df, spot = chain("TLT")
    sm = vm.smile(df, spot)
    assert sm["expiry_utc"].startswith("2026-10-23")
    assert vm.SMILE_MIN_DTE <= sm["dte"] <= 14


def test_smile_strikes_stay_inside_the_band():
    df, spot = chain("SPX")
    sm = vm.smile(df, spot)
    assert min(sm["strikes"]) >= spot * (1 - vm.SMILE_BAND)
    assert max(sm["strikes"]) <= spot * (1 + vm.SMILE_BAND)
    assert len(sm["strikes"]) == len(sm["put_iv"]) == len(sm["call_iv"])


def test_smile_carries_source_iv_unchanged():
    df, spot = chain("TLT")
    sm = vm.smile(df, spot)
    i = sm["strikes"].index(79.0)
    assert sm["put_iv"][i] == pytest.approx(0.138, abs=1e-3)


def test_every_symbol_has_a_smile_in_the_feed(feed):
    for sym, rec in feed.items():
        if sym == "market" or not isinstance(rec, dict):   # skip metadata (generated_utc, published_utc)
            continue
        sm = rec["vol"]["smile"]
        assert sm is not None and len(sm["strikes"]) >= 5, sym
