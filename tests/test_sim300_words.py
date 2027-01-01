"""Regression: 300 varied word requests (2027-01-01).

Local understanding layers only (Gemini mocked by design): dialect
navigation verbs, number words, relative/natural times, negation
forms, undo/archive/shortcut spellings, split schedule tails.
Full 300-case script: goals/quiz-me/hidden_files/
sim-2027-01-01-300-words/sim300.py (238/300 before, 300/300 after).
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import core
import smart_words as sw
import word_nav as wn

NOW = datetime(2027, 1, 1, 10, 0, tzinfo=ZoneInfo("Asia/Riyadh"))


def test_dialect_navigation_verbs():
    assert wn.match("افتحلي المساعدة")[0] == "help"
    assert wn.match("وديني للمساعدة")[0] == "help"
    assert wn.match("روحني الحماية")[0] == "protection"
    assert wn.match("وين الخطط")[0] == "plans"
    assert wn.match("جيب لي الإحصائيات")[0] == "stats"
    assert wn.match("ابغى اشوف قنواتي")[0] == "channels"
    assert wn.match("عايز المساعدة")[0] == "help"
    assert wn.match("بدي قنواتي")[0] == "channels"
    assert wn.match("بغيت الخطط")[0] == "plans"
    assert wn.match("plz help")[0] == "help"
    # «للإعلانات» is its own screen, not the ambiguous «الإعلانات».
    assert wn.match("للإعلانات")[0] == "ads"
    assert wn.match("الإعلانات")[0] is None
    # Real requests are never stolen.
    assert wn.match("انشر في قنواتي ذي الرسالة") == (None, [])


def test_number_words_dialect_spellings():
    assert "الساعة 1" in sw.numbers_in_words("الساعة وحده الظهر")
    assert "الساعة 2" in sw.numbers_in_words("الساعة تنتين")
    assert "الساعة 12" in sw.numbers_in_words("الساعة اثنعش")
    assert "الساعة 9" in sw.numbers_in_words("انشر الساعة تسعه")
    assert "الساعة 8" in sw.numbers_in_words("الساعة ٨ مساءً")


def test_relative_times_dialect_and_words():
    for text, mins in [("بعد دقيقة", 1), ("بعد دقيقتين", 2),
                       ("بعد 10 دقايق", 10), ("بعد خمس دقايق", 5),
                       ("بعد ثلاث ساعات", 180),
                       ("بعد ساعة إلا ربع", 45), ("بعد يوم", 1440),
                       ("بعد يومين", 2880), ("بعد أسبوع", 10080),
                       ("بعد عشرين دقيقة", 20)]:
        assert sw.relative_time(text, NOW) == NOW + timedelta(
            minutes=mins), text
    assert sw.relative_time("بعد 30 ثانية", NOW) == NOW + timedelta(
        seconds=30)
    assert sw.relative_time("انشر الحين", NOW) is None


def test_natural_times_weekday_and_tonight():
    fmt = "%Y-%m-%d %H:%M"
    assert sw.natural_time("بعد صلاة العشاء", NOW).strftime(
        fmt) == "2027-01-01 21:00"
    assert sw.natural_time("الليلة", NOW).strftime(
        fmt) == "2027-01-01 21:00"
    assert sw.natural_time("بكره بليل", NOW).strftime(
        fmt) == "2027-01-02 21:00"
    # Friday 10:00: «يوم الجمعة الصبح» already passed -> next week,
    # never tomorrow.
    assert sw.natural_time("يوم الجمعة الصبح", NOW).strftime(
        fmt) == "2027-01-08 09:00"
    assert sw.natural_time("tomorrow morning", NOW).strftime(
        fmt) == "2027-01-02 09:00"
    # Topic, not a time.
    assert sw.natural_time("منشور عن صلاة المغرب", NOW) is None


def test_negation_forms_and_controls():
    for text in ("ابدا لا تنشر", "أبدًا لا تحذف", "لا تنشرون ذا",
                 "لا تحذفون شي", "لا تكتب منشور", "لا تنشره بكرة"):
        assert sw.is_negated_publish(text), text
    for text in ("لا، انشر الحين", "مو الحين انشر بكرة",
                 "لا تنسى تنشر بكرة", "انشره بكرة بس لا تكرره"):
        assert not sw.is_negated_publish(text), text


def test_undo_archive_shortcut_reference_spellings():
    assert sw.is_undo_request("الغي آخر اجراء")
    assert sw.is_undo_request("رجع اللي حذفته")
    assert sw.archive_query("دور بالأرشيف عن المكيف") == "المكيف"
    assert sw.archive_query("ابحث في ارشيف عن المكيف") == "المكيف"
    assert sw.shortcut_learn(
        "احفظ اختصار: كهرب = كهربيديا") == ("كهرب", "كهربيديا")
    assert "20:00" in sw.resolve_references(
        "انشر نفس وقت أمس", {"last_time": "20:00"}, ["أ"])


def test_split_schedule_dialect_units_and_dual_count():
    s = core.split_schedule_instruction("نص انشر بعد دقيقه")
    assert s["delay_seconds"] == 60
    s = core.split_schedule_instruction(
        "نص انشر بعد 10 دقائق وكرره مرتين كل ساعة")
    assert s["recurrence"]["remaining"] == 2
    assert core.split_schedule_instruction(
        "نص لا تنشر بعد دقيقتين") is None
