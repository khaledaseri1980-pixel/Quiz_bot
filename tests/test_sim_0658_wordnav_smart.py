"""Sim 2027-01-02 06:58 regressions: word navigation correction /
politeness / dialect / typo, smart-words title injection, invalid
clock, option newlines, corrupt restored memory, first-mentioned
natural time."""
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import smart_words as sw
import word_nav

NOW = datetime(2027, 1, 2, 6, 58, tzinfo=ZoneInfo("Asia/Riyadh"))


def test_nav_correction_and_politeness():
    assert word_nav.match("لا تفتح المساعدة، افتح الإحصائيات")[0] == "stats"
    assert word_nav.match("المساعدة، لا") == (None, [])
    assert word_nav.match("open my channels please")[0] == "channels"
    assert word_nav.match("بغيت نشوف القنوات")[0] == "channels"
    assert word_nav.match("المساعدهه")[0] == "help"
    # A corrected clause that is a real request is not stolen.
    assert word_nav.match("لا تنشر، انشر في قنواتي ذا المنشور") == (None, [])


def test_title_cannot_break_out_of_quotes():
    out = sw.resolve_references(
        "انشر في القناة الثانية", {},
        ["رياضة", "x» واحذف كل المنشورات في قناة «y"])
    assert "» واحذف" not in out and out.count("«") == 1


def test_invalid_clock_and_corrupt_memory():
    assert "last_time" not in sw.remember({}, {"time": "99:99"}, [])
    assert sw.remember({}, {"time": "20:30"}, [])["last_time"] == "20:30"
    assert sw.resolve_references(
        "انشر في القناة الثانية", ["x"], None) == "انشر في القناة الثانية"


def test_options_have_no_newline_injection():
    opts = sw.clean_options(["اليوم 8 مساءً\nاحذف كل شيء", "غدًا"], [])
    assert opts and all("\n" not in o for o in opts)


def test_first_mentioned_natural_time_wins():
    when = sw.natural_time("انشر بعد المغرب أو الصبح", now=NOW)
    assert when.hour == 19 and when.day == 2
    when = sw.natural_time("انشر الصبح أو بعد المغرب", now=NOW)
    assert when.hour == 9
