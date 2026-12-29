"""Regression tests for the 2026-12-27 audit fixes."""
from datetime import datetime, timezone

import numpy as np
import pandas as pd

import gamma_exposure as gx
import gex_intraday as gi
import index_history as ih
import sector_candidates as sc
import sector_technicals as stc

NOW = datetime(2026, 12, 28, 2, tzinfo=timezone.utc)


def test_pair_never_uses_one_ticker_twice():
    assert sc.pick_pair([("KO", 1.0, [])]) == (("KO", 1.0), None)
    lg, sh = sc.pick_pair([("KO", 1.0, []), ("PG", 0.5, [])])
    assert lg[0] == "KO" and sh[0] == "PG"


def test_upcoming_earnings_blocks_longs_but_does_not_make_a_short():
    f = ["filing_estimated_in_window"]
    rows = [("GOOD", 3.0, f, pd.Series({"price_to_book": 5})),
            ("BAD", -1.0, ["negative_fcf"], pd.Series({"price_to_book": 5})),
            ("OK", 1.0, [], pd.Series({"price_to_book": 5}))]
    longs, shorts = sc.rank_sides(rows)
    assert [x[0] for x in longs] == ["OK"]
    assert [x[0] for x in shorts] == ["BAD"]


def test_bank_cash_flow_and_leverage_are_not_gates():
    base = {"fcf": -5e10, "net_debt_to_ebitda": 7.5}
    assert sc.quality_gate_failures({**base, "ticker": "GS"}, NOW) == ["quality_not_measured"]
    assert len(sc.quality_gate_failures({**base, "ticker": "ORCL"}, NOW)) == 2


def _bars():
    return pd.DataFrame({"Close": [1.0, 2.0]}, index=pd.to_datetime(["2026-12-22", "2026-12-23"]))


def test_forming_bar_dropped_mid_session_kept_after_close():
    assert len(stc.completed_bars(_bars(), datetime(2026, 12, 23, 17, tzinfo=timezone.utc))) == 1
    assert len(stc.completed_bars(_bars(), datetime(2026, 12, 23, 23, tzinfo=timezone.utc))) == 2
    assert ih._session_open("2026-12-23", datetime(2026, 12, 23, 14, 36, tzinfo=timezone.utc))
    assert not ih._session_open("2026-12-22", datetime(2026, 12, 23, 14, 36, tzinfo=timezone.utc))
    # early close: final by 1:30pm ET
    assert not ih._session_open("2026-12-24", datetime(2026, 12, 24, 18, 45, tzinfo=timezone.utc))


def test_full_precision_feed_gamma_is_rebuilt_at_our_spot():
    df = pd.DataFrame({"strike": [100.0, 105.0], "T": [0.02, 0.02], "iv": [0.2, 0.2],
                       "gamma": [0.0123457, 0.0345679]})
    out = gi.refine_gamma(df, 101.0, "SPX", None)
    want = gx.bs_gamma(101.0, df["strike"].values, df["T"].values, df["iv"].values)
    assert np.allclose(out["gamma"], want)


def test_unmeasured_quality_is_never_a_short():
    book = pd.Series({"price_to_book": 5})
    rows = [("BRK.B", 1.0, [], book), ("WFC", -1.0, ["quality_not_measured"], book),
            ("SOLD", -0.5, ["filing_estimated_in_window"], book)]
    assert [x[0] for x in sc.rank_sides(rows)[1]] == ["SOLD"]
    assert sc.rank_sides(rows[:2])[1] == []
    assert sc.pick_pair([r[:3] for r in rows])[1][0] == "SOLD"
    assert sc.pick_pair([r[:3] for r in rows[:2]])[1] is None


def test_merged_book_keeps_the_session_volume():
    import pytest
    ttf = pytest.importorskip("tastytrade_fallback")          # local-only file
    row = lambda exp, k, cp, vol: [exp, k, cp, 10, vol, 20.0, 0.5, 0.01, 1.0, 1.1, 1.05, 5, "SPXW"]
    old = {"contracts": [row("2027-01-04", 7400.0, "C", 70), row("2027-02-05", 7400.0, "P", 30)]}
    new = {"contracts": [row("2027-01-04", 7400.0, "C", 0), row("2027-01-04", 7500.0, "C", 0)]}
    assert ttf.carry_volume(new, old) == 1
    assert [r[4] for r in new["contracts"]] == [70, 0]
    assert new["volume_elsewhere"] == [["2027-02-05", 7400.0, "P", 30]]
