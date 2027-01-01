"""Khaled 2027-01-01: «انشر بعد دقيقتين وكرره ٣ مرات كل دقيقتين»
got daily-recurrence buttons; then «وخليه يفهم الثواني»."""
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import core  # noqa: E402

BASE = datetime(2027, 1, 1, 19, 12, tzinfo=core.tz())


def test_parse_when_seconds_minutes_hours():
    assert core.parse_when("بعد 30 ثانية", base=BASE) == \
        BASE + timedelta(seconds=30)
    assert core.parse_when("بعد دقيقتين", base=BASE) == \
        BASE + timedelta(minutes=2)
    assert core.parse_when("انشر بعد ساعتين", base=BASE) == \
        BASE + timedelta(hours=2)
    assert core.parse_when("بعد ثلاث ساعات", base=BASE) == \
        BASE + timedelta(hours=3)
    assert core.parse_when("بعد نصف ساعة", base=BASE) == \
        BASE + timedelta(minutes=30)
    # anti-spam floor: 5 seconds lands on the 30s scheduler tick
    assert core.parse_when("بعد 5 ثواني", base=BASE) == \
        BASE + timedelta(seconds=30)


def test_parse_recurrence_counted_minutes_and_seconds():
    rule = core.parse_recurrence("كرره ٣ مرات كل دقيقتين")
    assert rule == {"kind": "interval", "seconds": 120,
                    "remaining": 3}
    assert "المجموع 4" in core.recurrence_summary(rule)
    assert core.parse_recurrence("كل 45 ثانية")["seconds"] == 45
    assert core.parse_recurrence("كل ساعتين")["seconds"] == 7200
    assert core.parse_recurrence("كل يوم") == \
        {"kind": "interval", "days": 1}
    assert core.parse_recurrence("كرره ثلاث مرات كل ساعة") == \
        {"kind": "interval", "seconds": 3600, "remaining": 3}


def test_recurrence_anti_spam_floor_and_caps():
    rule = core.parse_recurrence("كل 5 ثواني")
    assert rule["seconds"] == 30 and rule["adjusted"] is True
    assert "30 ثانية" in core.recurrence_summary(rule)
    # sub-daily with no count is capped, never infinite
    assert core.parse_recurrence("كل دقيقة")["remaining"] == \
        core.MAX_REPEATS
    with pytest.raises(ValueError):
        core.parse_recurrence("كرره 5000 مرة كل دقيقة")
    with pytest.raises(ValueError):
        core.parse_recurrence("كرره 100 مرة كل 365 يوم")


def test_counted_repeat_stops_after_count():
    rule = core.parse_recurrence("كرره 3 مرات كل دقيقتين")
    when = BASE
    seen = []
    for _ in range(5):
        when = core.next_recurrence(when, rule)
        if when is None:
            break
        seen.append(when)
        rule = {**rule, "remaining": rule["remaining"] - 1}
    assert seen == [BASE + timedelta(minutes=2),
                    BASE + timedelta(minutes=4),
                    BASE + timedelta(minutes=6)]


def test_split_long_post_instruction_tail():
    text = ("قال رسول الله: كلمتان خفيفتان على اللسان، ثقيلتان في "
            "الميزان. متفق عليه. انشر بعد دقيقتين وكرره ٣ مرات "
            "كل دقيقتين")
    split = core.split_schedule_instruction(text)
    assert split["content"].endswith("متفق عليه.")
    assert split["delay_seconds"] == 120
    assert split["recurrence"] == {"kind": "interval",
                                    "seconds": 120, "remaining": 3}
    split = core.split_schedule_instruction(
        "نص انشر بعد 30 ثانية وكرره كل 45 ثانية 3 مرات")
    assert split["delay_seconds"] == 30
    assert split["recurrence"]["seconds"] == 45
    assert split["recurrence"]["remaining"] == 3
    # negation and plain content never match
    assert core.split_schedule_instruction(
        "لا تنشر بعد دقيقتين") is None
    assert core.split_schedule_instruction(
        "حديث طويل بلا أمر نشر") is None
    # below-floor delay is adjusted and flagged for the confirmation
    split = core.split_schedule_instruction("نص انشر بعد 5 ثواني")
    assert split["delay_seconds"] == 30 and split["adjusted"] is True
