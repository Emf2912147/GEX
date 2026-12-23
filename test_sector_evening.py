"""Sector guard timing and the evening fetch loop. Synthetic data, no network."""

from datetime import datetime, timezone

import sector_evening as se
import sector_guard as sg

U = timezone.utc


def files(tmp_path, tech=None, fund=None, ranked=None):
    for name, ts in (("technicals", tech), ("fundamentals", fund), ("candidates_stock", ranked)):
        if ts:
            (tmp_path / f"sector_{name}.csv").write_text(f"capture_ts,ticker\n{ts},AAA\n")
    return str(tmp_path)


def test_last_close_winter_summer_early_and_weekend():
    f = lambda *a: sg.last_close_utc(datetime(*a, tzinfo=U))[0]
    assert f(2026, 12, 23, 1, 15) == datetime(2026, 12, 22, 21, 0, tzinfo=U)
    assert f(2026, 12, 22, 20, 59) == datetime(2026, 12, 21, 21, 0, tzinfo=U)
    assert f(2026, 7, 15, 1, 15) == datetime(2026, 7, 14, 20, 0, tzinfo=U)
    assert f(2026, 12, 25, 1, 15) == datetime(2026, 12, 24, 18, 0, tzinfo=U)     # 13:00 close
    assert f(2026, 12, 27, 12, 0) == datetime(2026, 12, 24, 18, 0, tzinfo=U)     # holiday, weekend


def test_github_skips_however_late_it_starts(tmp_path):
    d = files(tmp_path, tech="2026-12-22T23:45:00+00:00", ranked="2026-12-22T23:46:00+00:00")
    for hour in (1, 7, 11):
        assert sg.decide(datetime(2026, 12, 23, hour, tzinfo=U), d)[:2] == (True, False)


def test_github_still_covers_an_evening_the_pc_missed(tmp_path):
    d = files(tmp_path, tech="2026-12-21T23:45:00+00:00")
    assert sg.decide(datetime(2026, 12, 23, 1, 15, tzinfo=U), d)[0] is False
    assert sg.decide(datetime(2026, 12, 23, 1, 15, tzinfo=U), str(tmp_path / "none"))[0] is False


def test_friday_fundamentals_trigger_a_rescore_once(tmp_path):
    args = dict(tech="2026-12-18T23:45:00+00:00", fund="2026-12-19T05:43:00+00:00")
    now = datetime(2026, 12, 19, 6, tzinfo=U)
    assert sg.decide(now, files(tmp_path, ranked="2026-12-18T23:46:00+00:00", **args))[:2] == (True, True)
    assert sg.decide(now, files(tmp_path, ranked="2026-12-19T06:10:00+00:00", **args))[:2] == (True, False)


def test_missing_names_are_asked_for_again(monkeypatch):
    monkeypatch.setattr(se.time, "sleep", lambda s: None)
    monkeypatch.setattr(se, "say", lambda m: None)
    asked = []

    def fetcher(t):
        asked.append(list(t))
        return {x: {} for x in (t[:1] if len(asked) == 1 else t) if x != "GONE"}
    got, missing = se.fetch_all(["A", "B", "GONE"], fetcher)
    assert asked == [["A", "B", "GONE"], ["B", "GONE"], ["GONE"]]
    assert sorted(got) == ["A", "B"] and missing == ["GONE"]
