"""Completeness checks, baseline choice, reconnect and recovery planning. Synthetic data only."""

import json
import sys
import types
from datetime import date, datetime

import pytest

import data_quality as dq
import recover_session as rs


def block(expiries, n=100, source="tastytrade", root="SPXW", **kw):
    rows = [[e, 7000.0 + i, "C", 10, 0, 20.0, 0.5, 0.001, 0, 0, 0, 5, root]
            for e in expiries for i in range(n)]
    return dict({"ok": True, "spot": 7000.0, "source": source, "n": len(rows), "contracts": rows}, **kw)


def write(tmp_path, session, fetched, blk):
    p = tmp_path / f"schwab_chains_{session.replace('-', '')}.json"
    p.write_text(json.dumps({"fetched_utc": fetched, "symbols": {"SPX": blk}}))
    return p


ALL = ["2026-12-18", "2026-12-23", "2026-12-31"]


def test_partial_and_empty_blocks_are_problems():
    assert dq.block_problems(block(ALL)) == []
    assert "listed contracts" in dq.block_problems(block(ALL, coverage=0.757))[0]
    zero = block(ALL)
    for r in zero["contracts"]:
        r[3] = 0
    assert "zero" in dq.block_problems(zero)[0]
    assert dq.block_problems(None) and dq.block_problems({"ok": False})


def test_missing_expiry_found_but_same_day_one_only_noted():
    old, asof = block(ALL), date(2026, 12, 18)
    assert dq.compare_problems(block(ALL[:2]), asof, old, date(2026, 12, 17)) == [
        "SPXW 2026-12-31: 0 contracts vs 100 before"]
    lost_today = block(ALL[1:])
    assert dq.compare_problems(lost_today, asof, old, date(2026, 12, 17)) == []
    assert dq.compare_problems(lost_today, asof, old, date(2026, 12, 17), today=True)


def test_one_bad_pull_is_not_used_to_judge_the_next(tmp_path):
    write(tmp_path, "2026-12-15", "2026-12-16T12:00:00+00:00", block(ALL))
    write(tmp_path, "2026-12-16", "2026-12-17T12:00:00+00:00", block(ALL))
    write(tmp_path, "2026-12-17", "2026-12-18T12:00:00+00:00", block(ALL[:2]))
    (tmp_path / "schwab_chains_20261214.json").write_text("")
    path, _, _, notes = dq.baseline_for("SPX", block(ALL), str(tmp_path), "2026-12-18",
                                        "2026-12-21T12:00:00+00:00")
    assert path.endswith("20261216.json") and "20261217" in notes[0]


def test_baseline_never_crosses_oi_families(tmp_path):
    p = write(tmp_path, "2026-12-16", "2026-12-17T12:00:00+00:00", None)
    p.write_text(json.dumps({"fetched_utc": "2026-12-17T12:00:00+00:00", "symbols": {
        "SPX": block(ALL, source="schwab"), "SPY": block(ALL, source="schwab")}}))
    args = (str(tmp_path), "2026-12-17", "2026-12-18T12:00:00+00:00")
    assert dq.baseline_for("SPY", block(ALL), *args)[0] is None
    assert dq.baseline_for("SPY", block(ALL, source="robinhood"), *args)[0] is None
    assert dq.baseline_for("SPY", block(ALL, source="schwab"), *args)[0]
    assert dq.baseline_for("SPX", block(ALL), *args)[0]        # SPX: every source is comparable


def test_spxo_is_not_required_of_another_source():
    old = block(ALL)
    old["contracts"] += block(["2026-12-30"], root="SPXO")["contracts"]
    assert dq.compare_problems(block(ALL), date(2026, 12, 18), old, date(2026, 12, 17)) == []


def test_zeroed_open_interest_is_caught():
    good, bad = block(ALL), block(ALL)
    for r in bad["contracts"][::4]:
        r[3] = 0
    assert dq.zeroed_problem(good, block(ALL)) == []
    assert "25%" in dq.zeroed_problem(bad, block(ALL))[0]


def test_recovery_plan(tmp_path):
    (tmp_path / "daily_metrics.csv").write_text(
        "symbol,session_date\n" + "".join(f"{s},2026-12-21\n" for s in dq.SYMBOLS if s != "SPX"))
    pull = {"fetched_utc": "2026-12-22T14:36:00+00:00", "symbols": {"SPX": block(["2026-12-31"])}}
    now = datetime(2026, 12, 22, 9, 40)
    assert rs.plan(now, pull, str(tmp_path)) == ("2026-12-21", ["SPX"])
    assert rs.plan(now.replace(hour=16), pull, str(tmp_path))[0] is None
    assert rs.plan(now, dict(pull, fetched_utc="2026-12-21T14:36:00+00:00"), str(tmp_path))[0] is None
    assert rs.plan(now, dict(pull, symbols={}), str(tmp_path))[0] is None


@pytest.mark.parametrize("copied", [False, True])
def test_flow_copy_check_ignores_carried_over_volatility(tmp_path, capsys, copied):
    import check_quality as cq
    hist = tmp_path / "history"
    hist.mkdir()
    days = ["2026-12-16", "2026-12-17", "2026-12-18"]
    (hist / "daily_metrics.csv").write_text(
        "symbol,session_date,feed_ts,spot,flip,contracts_dte\n"
        + "".join(f"SPX,{d},{d},7000,6990,100\n" for d in days))
    (hist / "flow_metrics.csv").write_text(
        "session_date,symbol,rv20,vol_gap_pts,front_charm_usd_day,front_vanna_usd_per_volpt\n"
        + "".join(f"{d},SPX,0.3,-10,{5 if copied else i + 1},{6 if copied else i + 2}\n"
                  for i, d in enumerate(days)))
    cq.main(str(hist))
    line = next(l for l in capsys.readouterr().out.splitlines() if "flow row scored" in l)
    assert ("[FAIL]" in line) is copied


# ---- local-only modules: skipped where they are absent (GitHub) -------------

@pytest.fixture
def tt(monkeypatch):
    pytest.importorskip("tastytrade_oi")
    import tastytrade_oi as mod
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    monkeypatch.setattr(mod, "log", lambda m: None)
    return mod


def full(sym):
    return {"openInterest": 1, "delta": 0.5}


def test_reconnect_asks_only_for_what_is_missing(tt):
    asked = []

    def make(symbols):
        asked.append(len(symbols))
        cut = symbols[:75] if len(asked) == 1 else symbols
        return types.SimpleNamespace(run=lambda t: {s: full(s) for s in cut})

    syms = [f"s{i}" for i in range(100)]
    got = tt.collect_all(make, syms, 60, include_greeks=True)
    assert asked == [100, 25] and len(got) == 100


def test_clean_pass_costs_nothing_extra(tt):
    calls = []

    def make(symbols):
        calls.append(1)
        return types.SimpleNamespace(run=lambda t: {s: full(s) for s in symbols})
    tt.collect_all(make, ["a", "b"], 60, include_greeks=True)
    assert len(calls) == 1


def test_first_connection_failure_is_retried_and_total_failure_exits(tt):
    calls = []

    def make(symbols):
        calls.append(1)

        def run(t):
            if len(calls) == 1:
                raise SystemExit(2)
            return {s: full(s) for s in symbols}
        return types.SimpleNamespace(run=run)
    assert len(tt.collect_all(make, ["a"], 60)) == 1

    def dead(symbols):
        raise SystemExit(2)
    with pytest.raises(SystemExit):
        tt.collect_all(dead, ["a"], 60)


def test_dropped_socket_ends_the_wait(tt):
    c = tt.DXLinkCollector("wss://x", "t", ["a", "b"])

    class WS:
        def __init__(self, url, on_open, on_message, on_error, on_close):
            self.on_error = on_error

        def run_forever(self, **kw):
            c.authorized.set()
            c.results["a"] = {"openInterest": 1}
            self.on_error(self, "reset")

        def close(self):
            pass
    old, tt.websocket.WebSocketApp = tt.websocket.WebSocketApp, WS
    try:
        assert c.run(3600) == {"a": {"openInterest": 1}}
    finally:
        tt.websocket.WebSocketApp = old


def test_incomplete_fallback_never_replaces_a_block(tt, monkeypatch, tmp_path):
    fb = pytest.importorskip("tastytrade_fallback")
    p = tmp_path / "pull.json"
    p.write_text(json.dumps({"fetched_utc": "x", "symbols": {"SPX": {"ok": True, "n": 5}}}))
    monkeypatch.setattr(tt, "FLAG", str(tmp_path / "flag"))
    bad = {"SPX": {"ok": False, "n": 9050, "coverage": 0.757, "contracts": [], "spot": 1}}
    monkeypatch.setattr(fb, "build_blocks", lambda *a: bad)
    monkeypatch.setattr(sys, "argv", ["x", "--symbols", "SPX", "--merge-into", str(p)])
    assert fb.main() == 1
    assert json.loads(p.read_text())["symbols"]["SPX"]["n"] == 5


def test_tastytrade_outage_does_not_end_the_daily_run(monkeypatch):
    sd = pytest.importorskip("schwab_daily")

    def boom(*a):
        raise SystemExit(2)
    monkeypatch.setattr(sd, "tt_fb", types.SimpleNamespace(build_blocks=boom))
    said = []
    assert sd.fetch_tastytrade_oi_blocks(["SPY"], 30, 60, said.append) == {}
    assert said
