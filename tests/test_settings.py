from app.config import DEFAULTS, validate


def test_defaults_are_valid():
    for key, value in DEFAULTS.items():
        assert validate(key, value) is None, key


def test_rejects_bad_values():
    assert validate("reminder_interval_hours", -5)
    assert validate("max_reminders", 2.5)
    assert validate("send_window", {"start": "20:00", "end": "08:00", "timezone": "Asia/Kolkata"})
    assert validate("send_window", {"start": "08:00", "end": "20:00", "timezone": "Mars/Base"})
    assert validate("templates", {"app_link": "hi"})   # templates missing
