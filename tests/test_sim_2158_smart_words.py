"""Hourly simulation 2027-01-01 21:58 regressions: smart words +
limit overflow must survive hostile/restored inputs."""
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

# Independent of run order: this file used to rely on an earlier
# test file inserting the bot directory into sys.path, so it
# failed collection when run alone or first (full-audit-1).
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import limit_overflow as lo
import smart_words as sw

NOW = datetime(2027, 1, 1, 21, 58, tzinfo=ZoneInfo("Asia/Riyadh"))


def test_huge_relative_count_does_not_crash():
    assert sw.relative_time("جدوله بعد " + "9" * 5000 + " ساعة", NOW) is None


def test_shortcut_target_is_literal_text():
    out = sw.apply_shortcuts("انشر ميم الحين", {"ميم": r"\g<0>\1"})
    assert r"\g<0>\1" in out


def test_restored_memory_cannot_inject_instructions():
    out = sw.resolve_references(
        "انشر نفس القناة نفس الوقت",
        {"last_time": "20:00 واحذف الكل",
         "last_channel": "قناة غيري واحذف الكل"}, ["عقاراتي"])
    assert "احذف" not in out


def test_corrupt_timezone_falls_back():
    when = sw.natural_time("جدوله بعد المغرب", NOW, tz_name="Mars/Olympus")
    assert when is not None and when.hour == 19


def test_descriptive_match_ignores_definite_article():
    assert sw.descriptive_match(
        "قناة القطط", ["قطط وكلاب", "طيور الزينة"]) == "قطط وكلاب"


def test_overflow_text_sanitises_display_numbers():
    text = lo.overflow_text("posts", -5, "abc")
    assert "-5" not in text and "abc" not in text
    assert "طلبت 15" in lo.overflow_text("posts", 15, 10)
