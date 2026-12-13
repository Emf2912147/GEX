"""mi6_v2.py tests (local-only, not committed). Run: py -m pytest test_mi6_v2.py -q"""
import json
import math
from datetime import date, datetime, timedelta, timezone

import numpy as np

import mi6_v2 as m

NOW = datetime(2026, 11, 30, 16, 0, tzinfo=timezone.utc)      # Mon 11:00 ET
TODAY = date(2026, 11, 30)


def _chain(spot=100.0, iv=0.2, exp="2026-12-24", spread=0.02, skew=0.0):
    T = (m.expiry_close_utc(exp) - NOW.replace(tzinfo=None)).total_seconds() / (365 * 86400)
    e = {"C": {}, "P": {}, "days": (date.fromisoformat(exp) - TODAY).days, "T": T}
    for K in range(70, 131):
        v = iv + skew * (spot - K) / spot
        for c in "CP":
            mid = float(m.bs_price(c, spot, K, T, v))
            e[c][float(K)] = {"K": float(K), "cp": c, "bid": max(mid - spread, 0.01),
                              "ask": mid + spread, "mid": mid, "iv": v, "oi": 1000, "exp": exp,
                              "T": T, "theo": False}
    return e


def test_bs_put_call_parity_and_known_value():
    S, K, T, v, r = 100, 95, 0.1, 0.25, m.RATE
    c = float(m.bs_price("C", S, K, T, v))
    p = float(m.bs_price("P", S, K, T, v))
    assert abs((c - p) - (S - K * math.exp(-r * T))) < 1e-5
    assert abs(c - 6.4786) < 2e-3                      # textbook value for these inputs


def test_engine_is_standalone_and_tagged():
    src = open(m.__file__, encoding="utf-8").read()
    assert "import core_plan" not in src and "from core_plan" not in src
    assert m.ENGINE == "MI6 v2"


def test_compact_plan_doc_for_page():
    plan = {"engine": m.ENGINE, "date": "2026-11-30", "built_utc": NOW.isoformat(), "market": {},
            "events": [], "settings": {k: m.DEFAULTS[k] for k in ("min_ev_path", "min_ev_neutral",
                                       "min_rr_debit", "min_credit_width", "min_pop_debit",
                                       "min_pop_credit", "max_slip")},
            "symbols": {"SPY": {"spot": 100.123, "regime": "positive", "iv30": 0.2, "rv20": 0.18,
                                "expiries": ["2026-12-24"], "path": {"bias": "up"},
                                "rsi_daily": {"rsi": 50}, "supports": [{"strike": 99.0, "grade": "A"}],
                                "setups": [{"id": "SPY-FL-99", "type": "FADE", "side": "long",
                                            "status": "armed", "why": [], "trigger": "t",
                                            "best": {"name": "call vertical", "kind": "debit",
                                                     "legs": [], "ev_path": 0.2, "events": ["CPI"]}}]}}}
    d = m.compact(plan)
    assert d["engine"] == "MI6 v2" and d["symbols"]["SPY"]["spot"] == 100.12
    assert d["symbols"]["SPY"]["setups"][0]["best"]["events_n"] == 1
    json.dumps(d)


def test_scenarios_are_martingale_with_target_vol(tmp_path):
    p = m.scenario_paths("SPX", 10, 0.01, str(tmp_path), 2000)   # no data: Student-t fallback
    S = np.exp(p)
    assert abs(S[:, -1].mean() - 1) < 1e-6                         # no drift in price
    assert abs(p[:, -1].std() - 0.01 * math.sqrt(10)) < 0.002


def test_path_drift_reaches_target_by_date():
    d = m.path_drift(100.0, {"bias": "down", "target": 90, "by": "2026-12-14"}, 15, TODAY,
                     date(2026, 12, 21))
    bd = int(np.busday_count(TODAY, date(2026, 12, 14)))
    assert abs(d[bd - 1] - math.log(0.9)) < 1e-12 and abs(d[-1] - math.log(0.9)) < 1e-12


def test_fair_vertical_has_near_zero_neutral_ev(tmp_path):
    """Priced at the same vol the scenarios use, with no slippage, a vertical is
    worth about what it costs: neutral EV near zero (the model is not biased)."""
    e = _chain(spread=0.0)
    legs = [dict(e["P"][100.0], qty=1), dict(e["P"][95.0], qty=-1)]
    mid = legs[0]["mid"] - legs[1]["mid"]
    h = int(np.busday_count(TODAY, date(2026, 12, 24)))
    rng = np.random.default_rng(1)
    z = rng.standard_normal((20000, h))
    sig_d = 0.2 * math.sqrt(e["T"] / h)          # same total variance as the option price
    paths = np.cumsum(z, axis=1) * sig_d
    paths -= np.log(np.mean(np.exp(paths), axis=0))[None, :]
    cfg = dict(m.DEFAULTS, slip_frac=0.0, tp_frac=99)
    r = m.structure_metrics(legs, 100.0, mid, mid, e["T"], paths, np.zeros(h), 0.0, 1e9, -1, cfg)
    assert abs(r["ev_neutral"]) < 0.02


def test_path_drift_raises_ev_in_its_direction(tmp_path):
    e = _chain()
    legs = [dict(e["P"][100.0], qty=1), dict(e["P"][94.0], qty=-1)]
    mid = legs[0]["mid"] - legs[1]["mid"]
    h = int(np.busday_count(TODAY, date(2026, 12, 24)))
    scen = m.scenario_paths("SPX", h, 0.2 / math.sqrt(252), str(tmp_path), 2000)
    cfg = dict(m.DEFAULTS)
    down = m.path_drift(100.0, {"bias": "down", "target": 94, "by": "2026-12-24"}, h, TODAY,
                        date(2026, 12, 24))
    r = m.structure_metrics(legs, 100.0, mid, mid + 0.1, e["T"], scen, down, 0.6, 102.0, -1, cfg)
    assert r["ev_if_right"] > r["ev_neutral"] and r["pop_if_right"] > r["pop_neutral"]
    assert r["ev_path"] == round(0.6 * r["ev_if_right"] + 0.4 * r["ev_neutral"], 3) or \
        abs(r["ev_path"] - (0.6 * r["ev_if_right"] + 0.4 * r["ev_neutral"])) < 0.002


def test_stop_cuts_losses_versus_holding(tmp_path):
    e = _chain()
    legs = [dict(e["C"][100.0], qty=1), dict(e["C"][106.0], qty=-1)]
    mid = legs[0]["mid"] - legs[1]["mid"]
    h = int(np.busday_count(TODAY, date(2026, 12, 24)))
    scen = m.scenario_paths("SPX", h, 0.2 / math.sqrt(252), str(tmp_path), 2000)
    hold = m.simulate(legs, mid, 100.0, e["T"], scen, -1e9, +1, 1e9, 0.0)
    stop = m.simulate(legs, mid, 100.0, e["T"], scen, 98.0, +1, 1e9, 0.0)
    assert stop.min() > hold.min() - 1e-9


def test_divergence_bear_needs_topping_context():
    # rally to a double top with fading momentum, then a small dip
    up = np.linspace(80, 100, 40)
    pull = np.linspace(100, 95, 6)
    retest = np.linspace(95, 100.2, 8)
    dip = np.linspace(100.2, 99.0, 4)
    c = np.concatenate([up, pull, retest, dip])
    b = {"date": list(range(len(c))), "o": c, "h": c + 0.3, "l": c - 0.3, "c": c}
    d = m.find_divergence(b, "bear", gap=(4, 20), recent=10)
    assert d is not None and d["rsi2"] < d["rsi1"]
    assert m.in_context(b, "bear", None)
    assert not m.in_context(b, "bull", None)
    r = m.divergence_read(b, None, "short", None)
    assert r["status"] == "confirmed"
    r2 = m.divergence_read(b, None, "long", None)
    assert r2["status"] in ("opposed", "none")


def test_gate_negative_gamma_fade_requires_divergence():
    st = {"type": "FADE", "side": "short"}
    why = m.gate_setup(st, {"regime": "negative"}, {"status": "none"}, (None, 50, 30, 70), m.DEFAULTS)
    assert any("negative gamma" in w for w in why)
    why = m.gate_setup(st, {"regime": "negative"}, {"status": "confirmed"}, (None, 50, 30, 70), m.DEFAULTS)
    assert why == []
    why = m.gate_setup(st, {"regime": "positive"}, {"status": "none"}, (None, 50, 30, 70), m.DEFAULTS)
    assert why == []
    why = m.gate_setup({"type": "BREAK", "side": "short"}, {"regime": "negative"},
                       {"status": "none"}, ("oversold", 25, 30, 70), m.DEFAULTS)
    assert any("oversold" in w for w in why)


def test_setups_follow_the_path_and_regime():
    sup = [{"strike": 98.0, "grade": "A", "tag": "put_wall"}, {"strike": 94.0, "grade": "B", "tag": "solid"}]
    res = [{"strike": 102.0, "grade": "A", "tag": "strong"}, {"strike": 106.0, "grade": "B", "tag": "call_wall"}]
    ctx = {"spot": 100.0, "regime": "negative", "put_wall": 98.0, "call_wall": 106.0}
    sig = 0.012
    down = m.make_setups("SPY", ctx, sup, res, {"bias": "down", "target": 94}, sig, m.DEFAULTS)
    assert {(s["type"], s["side"]) for s in down} == {("FADE", "short"), ("BREAK", "short")}
    assert all(s["side"] == "short" for s in down)
    up = m.make_setups("SPY", dict(ctx, regime="positive"), sup, res, {"bias": "up"}, sig, m.DEFAULTS)
    assert {(s["type"], s["side"]) for s in up} == {("FADE", "long")}     # no BREAK in positive gamma
    rng = m.make_setups("SPY", dict(ctx, regime="positive"), sup, res, {"bias": "range"}, sig, m.DEFAULTS)
    assert [s["type"] for s in rng] == ["RANGE"]
    assert m.make_setups("SPY", ctx, sup, res, {"bias": "none"}, sig, m.DEFAULTS) == []


def test_far_path_target_is_capped_to_reach():
    """A 6-month target never becomes a 2-week short strike: the path's
    two-week point is used when no graded level is within reach."""
    sup = [{"strike": 98.0, "grade": "A", "tag": "put_wall"}]
    res = [{"strike": 102.0, "grade": "A", "tag": "strong"}]
    ctx = {"spot": 100.0, "regime": "negative"}
    s = m.make_setups("SPY", ctx, sup, res, {"bias": "down", "target": 50, "by": "2027-06-30"},
                      0.012, m.DEFAULTS, TODAY)
    brk = [x for x in s if x["type"] == "BREAK"]
    assert brk and 90 < brk[0]["target"] < 98 and brk[0]["target_tag"].startswith("your path")


def test_trigger_needs_test_confirmation_and_no_chase():
    cfg = m.DEFAULTS
    st = {"type": "FADE", "side": "long", "level": 100.0, "target": 105.0, "stop": 99.3}
    sig = 0.012
    assert m.trigger_state(st, [{"spot": 101.5}, {"spot": 101.2}], None, cfg, sig) == "waiting"
    assert m.trigger_state(st, [{"spot": 101.5}, {"spot": 100.1}], None, cfg, sig) == "touched"
    assert m.trigger_state(st, [{"spot": 100.1}, {"spot": 100.2}, {"spot": 100.3}], None, cfg, sig) == "triggered"
    assert m.trigger_state(st, [{"spot": 100.1}, {"spot": 99.2}, {"spot": 100.3}], None, cfg, sig) == "broken"
    assert m.trigger_state(st, [{"spot": 100.1}, {"spot": 100.4}, {"spot": 100.9}], None, cfg, sig) == "chased"
    br = {"type": "BREAK", "side": "short", "level": 100.0, "target": 95.0, "stop": 100.6}
    assert m.trigger_state(br, [{"spot": 100.5}, {"spot": 99.8}, {"spot": 99.85}], 100.4, cfg, sig) == "triggered"
    assert m.trigger_state(br, [{"spot": 99.5}, {"spot": 99.4}], 99.6, cfg, sig) == "waiting"   # broke before today


def test_path_status_invalidation_and_expiry():
    p = {"bias": "down", "target": 90, "by": "2026-12-31", "invalidate_above": 110}
    assert m.path_status(p, 100, TODAY)[0]
    assert not m.path_status(p, 111, TODAY)[0]
    assert not m.path_status(p, 89, TODAY)[0]
    assert not m.path_status(p, 100, date(2027, 1, 4))[0]
    assert not m.path_status({}, 100, TODAY)[0]


def test_structures_and_gates_end_to_end(tmp_path):
    e = _chain(skew=0.3)
    st = {"type": "FADE", "side": "short", "level": 100.0, "target": 95.0, "stop": 100.8,
          "div_status": "confirmed"}
    names = {n for n, _ in m.build_structures(st, e, 100.0, 5)}
    assert names == {"put vertical", "put butterfly", "call credit spread"}
    ctx = {"symbol": "SPY", "spot": 100.0}
    best, cands = m.evaluate_setup(st, ctx, {"2026-12-24": e}, ["2026-12-24"],
                                   {"bias": "down", "target": 95, "by": "2026-12-24", "confidence": 0.6},
                                   0.2 / math.sqrt(252), dict(m.DEFAULTS), [], NOW, TODAY, str(tmp_path))
    assert best is not None and len(cands) == 3
    for c in cands:
        assert {"ev_path", "ev_neutral", "pop", "rr", "fails"} <= set(c)


def test_expiry_on_opex_is_skipped():
    ch = {"2026-12-18": _chain(exp="2026-12-18"), "2026-12-24": _chain(exp="2026-12-24")}
    ev = [{"date": "2026-12-18", "time": "09:30", "name": "Quarterly OPEX (quad witching)"}]
    assert m.usable_expiries(ch, 100.0, ev, m.DEFAULTS) == ["2026-12-24"]


def test_monitor_alerts_once_and_logs(tmp_path):
    import json
    e = _chain(spot=100.5)
    paths = {"settings": {"nav": 1_000_000}, "paths": {"SPY": {"bias": "up", "target": 106,
             "by": "2026-12-24", "confidence": 0.6}}}
    pf = tmp_path / "paths.json"
    pf.write_text(json.dumps(paths))
    st = {"id": "SPY-FL-100", "type": "FADE", "side": "long", "level": 100.0, "target": 105.0,
          "stop": 99.3, "grade": "A", "tag": "put_wall", "target_tag": "call_wall", "trigger": "t"}
    plan = {"date": "2026-11-30", "symbols": {"SPY": {"setups": [st]}}}
    rows = [{"ts": NOW, "spot": x, "regime": "positive", "flip": 98.0, "call_wall": 106.0,
             "put_wall": 100.0} for x in (101.5, 100.1, 100.3, 100.5)]
    saved = (m.chain_for, m.intraday_today)
    m.chain_for = lambda p, s, n, lo=7, hi=35: {"2026-12-24": e}
    m.intraday_today = lambda s, d, root=None: rows
    try:
        feed = {"SPY": {"vol": {"atm_iv_30d": 0.2, "rv_20d": 0.2}}, "market": {}}
        pull = {"fetched_utc": (NOW - timedelta(minutes=5)).isoformat(), "symbols": {}}
        state = {}
        r = m.monitor(str(tmp_path), str(tmp_path), str(pf), NOW, feed=feed, pull=pull, plan=plan,
                      events=[], state=state, write=True)
        assert r["status"] == "ok"
        n_alert = len(r["alerts"])
        n_not = sum("not actionable" in c for c in r["checked"])
        assert n_alert + n_not == 1
        if n_alert:
            a = r["alerts"][0]
            assert a["push"].startswith("[MI6 v2] FADE LONG SPY") and "EV" in a["push"]
            assert "If wrong" in a["email"] and "Size:" in a["email"] and "Engine: MI6 v2" in a["email"]
            r2 = m.monitor(str(tmp_path), str(tmp_path), str(pf), NOW, feed=feed, pull=pull,
                           plan=plan, events=[], state=state, write=False)
            assert r2["alerts"] == []                    # once per setup per day
        assert (tmp_path / "mi6_ledger.csv").exists()     # every evaluated trigger is logged
    finally:
        m.chain_for, m.intraday_today = saved


def test_sizing_respects_trade_and_bucket_budgets():
    cfg = dict(m.DEFAULTS, nav=1_000_000)
    t = {"max_loss": 5.0}                      # $500 per contract
    assert m.size_ticket(t, "SPY", cfg, 0.0)[0] == 10        # 0.5% of NAV
    assert m.size_ticket(t, "SPY", cfg, 19_000.0)[0] == 2    # bucket 2% leaves $1,000
    assert m.size_ticket(t, "TLT", cfg, 19_000.0)[0] == 10   # TLT is outside the bucket
    assert m.size_ticket(t, "SPY", dict(m.DEFAULTS), 0.0)[0] is None


def test_feed_file_for_phone_app_is_merged_and_atomic(tmp_path):
    p = m.write_feed(str(tmp_path), NOW, plan={"date": "2026-11-30", "symbols": {}},
                     alerts={"alerts": []})
    assert p.endswith("mi6_feed.json") and not (tmp_path / "mi6_feed" / "mi6_feed.json.tmp").exists()
    m.write_feed(str(tmp_path), NOW, alerts={"alerts": [{"id": "SPX-FS-7100"}]})
    feed = json.loads((tmp_path / "mi6_feed" / "mi6_feed.json").read_text())
    assert feed["engine"] == "MI6 v2" and feed["plan"]["date"] == "2026-11-30"   # plan kept
    assert feed["alerts"]["alerts"][0]["id"] == "SPX-FS-7100"                    # alerts replaced
