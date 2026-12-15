from datetime import datetime
from zoneinfo import ZoneInfo

from app.quiet_hours import next_allowed

IST = ZoneInfo("Asia/Kolkata")
WIN = {"start": "08:00", "end": "20:00", "timezone": "Asia/Kolkata"}


def at(day, h, m=0):
    return datetime(2026, 12, day, h, m, tzinfo=IST)


def test_inside_window_sends_now():
    assert next_allowed(at(14, 10), WIN) == at(14, 10)


def test_10pm_moves_to_8am_next_day():
    assert next_allowed(at(14, 22), WIN) == at(15, 8)


def test_early_morning_moves_to_8am_same_day():
    assert next_allowed(at(15, 6, 30), WIN) == at(15, 8)


def test_8pm_exactly_is_quiet():
    assert next_allowed(at(14, 20), WIN) == at(15, 8)


def test_server_timezone_does_not_matter():
    # 16:30 UTC = 22:00 IST -> 08:00 IST next day, even if input is in UTC
    utc_input = at(14, 22).astimezone(ZoneInfo("UTC"))
    assert next_allowed(utc_input, WIN) == at(15, 8)
