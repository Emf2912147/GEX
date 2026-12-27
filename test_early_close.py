"""Early-close (13:00 ET) sessions: calendar, intraday window, watchdog."""
from datetime import date, datetime, time, timezone

import market_calendar as cal


def test_early_close_dates():
    assert cal.early_closes(2026) == {date(2026, 11, 27), date(2026, 12, 24)}
    assert date(2026, 7, 3) not in cal.early_closes(2026)      # observed holiday
    assert cal.early_closes(2027) == {date(2027, 11, 26)}      # Dec 24 2027 closed


def test_session_close_and_open():
    assert cal.session_close(date(2026, 11, 27)) == time(13, 0)
    assert cal.session_close(date(2026, 11, 30)) == time(16, 0)
    assert cal.is_market_open(datetime(2026, 11, 27, 17, 59))      # 12:59 ET
    assert not cal.is_market_open(datetime(2026, 11, 27, 18, 0))   # 13:00 ET
    assert cal.is_trading_day(date(2026, 11, 27))                  # still a session


def parse_at(monkeypatch, y, m, d, hh, mm):
    import gex_intraday as gi

    class At(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(y, m, d, hh, mm, tzinfo=timezone.utc)
    monkeypatch.setattr(gi, "datetime", At)
    same = f"{y % 100:02d}{m:02d}{d:02d}"
    df, _, _ = gi.parse_chain_full({"timestamp": "x", "data": {"current_price": 100.0, "options": [
        {"option": f"SPY{same}C00100000", "volume": 70}, {"option": "SPY280915C00100000", "volume": 30}]}})
    return len(df), df.attrs["expired_today"]


def test_same_day_options_last_until_the_close(monkeypatch):
    gone = [("C", 100.0, 70)]
    assert parse_at(monkeypatch, 2026, 12, 23, 20, 51) == (2, [])        # 3:51 PM, winter
    assert parse_at(monkeypatch, 2026, 12, 23, 21, 6) == (1, gone)       # 4:06 PM
    assert parse_at(monkeypatch, 2026, 9, 23, 19, 51) == (2, [])         # 3:51 PM, summer
    assert parse_at(monkeypatch, 2026, 9, 23, 20, 6) == (1, gone)        # 4:06 PM
    assert parse_at(monkeypatch, 2026, 12, 24, 17, 51) == (2, [])        # 12:51 PM, early close
    assert parse_at(monkeypatch, 2026, 12, 24, 18, 6) == (1, gone)       # 1:06 PM


def test_one_expiry_rule_for_every_parser():
    import gamma_exposure as gx
    assert cal.session_close_utc(date(2026, 12, 24)).hour == 18 == gx._expiry_dt("261224").hour
    assert cal.session_close_utc(date(2028, 7, 3)).hour == 17
    assert cal.session_close_utc(date(2026, 12, 28)).hour == 21 == gx._expiry_dt("261228").hour
    assert cal.session_close_utc(date(2026, 9, 23)).hour == 20


def test_morning_email_takes_the_book_left_after_the_close():
    import pandas as pd
    import morning_brief as mb
    st = pd.DataFrame({"symbol": "QQQ", "flip": [1.0, 2.0],
                       "capture_ts": ["2026-12-23T20:51:45+00:00", "2026-12-23T21:06:45+00:00"]})
    st["t"] = pd.to_datetime(st["capture_ts"], utc=True).dt.tz_convert(mb.ET)
    assert mb.closing_book(st, "QQQ", st.iloc[0])["flip"] == 2.0
