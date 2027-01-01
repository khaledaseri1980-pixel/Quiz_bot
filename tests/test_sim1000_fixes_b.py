"""Sim1000 fixes B: counted repeats, Egyptian negation, weekday
names, بليل, ونص durations, date-only, weekday/every recurrence,
tomorrow evening / after a month, select_posts safety, glossary."""
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import batch_cycles as bc  # noqa: E402
import core  # noqa: E402
import glossary  # noqa: E402
import smart_words as sw  # noqa: E402
import understanding as u  # noqa: E402

BASE = datetime(2027, 1, 1, 10, 0, tzinfo=core.tz())  # Friday
FMT = "%Y-%m-%d %H:%M"


def test_counted_repeat_never_endless_and_capped():
    assert bc.parse_options("كرر 3 مرة")["cycles"] == 3
    assert bc.parse_options("كرر 999 مرة")["cycles"] == bc.MAX_CYCLES
    assert bc.parse_options("كرر " + "9" * 5000 + " مرة")["cycles"] == 100
    assert bc.parse_options("repeat once")["cycles"] == 1
    assert bc.parse_options("كرر مرة")["cycles"] == 1
    assert bc.parse_options("repeat three times")["cycles"] == 3
    # Controls: bare repeat stays endless, frequency is not a count.
    assert bc.parse_options("إذا خلصت كرر")["cycles"] == 0
    assert "cycles" not in (bc.parse_options("repeat once a day") or {})


def test_egyptian_negation_and_correction_kept():
    assert sw.is_negated_publish("لا تنشرش ذا")
    assert sw.is_negated_publish("لا تنشرهاش")
    assert sw.is_negated_publish("متنشرش ذا")
    assert sw.corrected_command(
        "لا تنشرش بس احذف الثاني") == "احذف الثاني"
    assert sw.corrected_command(
        "لا تنشر الأول لكن جدول الثاني بكرة") == "جدول الثاني بكرة"
    assert not sw.is_negated_publish("لا تنسى تنشر بكرة")
    assert not sw.is_negated_publish("لا، انشر الحين")


def test_bare_weekday_name_is_that_day():
    # Friday 2027-01-01 10:00.
    assert sw.natural_time("الخميس الصبح", BASE).strftime(FMT) == \
        "2027-01-07 09:00"
    assert sw.natural_time("السبت بعد المغرب", BASE).strftime(FMT) == \
        "2027-01-02 19:00"
    assert sw.natural_time("الجمعة الصبح", BASE).strftime(FMT) == \
        "2027-01-08 09:00"  # today already passed -> next week
    assert core.parse_when("الخميس الصبح", base=BASE).strftime(FMT) == \
        "2027-01-07 09:00"
    assert core.parse_when("السبت بعد المغرب", base=BASE).strftime(FMT) == \
        "2027-01-02 19:00"
    assert core.parse_when("الجمعة الصبح", base=BASE).strftime(FMT) == \
        "2027-01-08 09:00"
    # A stated clock wins over the period default hint.
    assert sw.natural_time("بكره 8 بليل", BASE) is None


def test_bilayl_is_evening():
    assert core.parse_when("بكره 8 بليل", base=BASE).strftime(FMT) == \
        "2027-01-02 20:00"
    assert core.parse_time_of_day("8 ونص بليل") == (20, 30)
    assert core.parse_time_of_day("8 الصبح") == (8, 0)


def test_half_duration_never_dropped():
    assert core.parse_duration_seconds("ساعة ونص") == 5400
    assert core.parse_duration_seconds("نص ساعة") == 1800
    assert core.parse_when("بعد ساعة ونص", base=BASE) == \
        BASE + timedelta(minutes=90)
    assert core.parse_when("ساعة ونص", base=BASE) == \
        BASE + timedelta(minutes=90)
    rule = core.parse_recurrence("كل ساعة ونص")
    assert rule["seconds"] == 5400 and rule["remaining"] == 100
    assert sw.relative_time("بعد 3 ساعات ونص", BASE) == \
        BASE + timedelta(minutes=210)
    split = core.split_schedule_instruction(
        "نص المنشور انشر بعد ساعة ونص وكرره كل ساعة ونص")
    assert split["delay_seconds"] == 5400
    assert split["recurrence"]["seconds"] == 5400


def test_date_without_time_is_that_date():
    assert core.parse_when("2027-01-05", base=BASE).strftime(FMT) == \
        "2027-01-05 20:00"
    assert core.parse_when("2027-01-05 الصبح", base=BASE).strftime(FMT) == \
        "2027-01-05 09:00"
    assert core.parse_when("05/01/2027", base=BASE).strftime(FMT) == \
        "2027-01-05 20:00"


def test_weekday_and_every_recurrence():
    assert core.parse_recurrence("كل يوم جمعة") == \
        {"kind": "weekdays", "weekdays": [4]}
    assert core.parse_recurrence("كل جمعة") == \
        {"kind": "weekdays", "weekdays": [4]}
    assert core.parse_recurrence("كل جمعة وسبت")["weekdays"] == [4, 5]
    assert core.parse_recurrence("every 3 days") == \
        {"kind": "interval", "days": 3}
    assert core.parse_recurrence("every Friday") == \
        {"kind": "weekdays", "weekdays": [4]}
    assert core.parse_recurrence("كل يوم") == \
        {"kind": "interval", "days": 1}
    assert core.parse_recurrence("repeat once") is None
    try:
        core.parse_recurrence("كل 3 أيام الجمعة")
        raise AssertionError("weekday silently dropped")
    except ValueError:
        pass


def test_tomorrow_evening_and_after_a_month():
    assert sw.natural_time("tomorrow evening", BASE).strftime(FMT) == \
        "2027-01-02 19:00"
    assert core.parse_when("tomorrow evening", base=BASE).strftime(FMT) == \
        "2027-01-02 19:00"
    assert core.parse_when("بكرة المغرب", base=BASE).strftime(FMT) == \
        "2027-01-02 19:00"
    assert core.parse_when("بعد شهر", base=BASE) == BASE + timedelta(days=30)
    assert core.parse_when("After month", base=BASE) == \
        BASE + timedelta(days=30)
    assert core.parse_when("after a month", base=BASE) == \
        BASE + timedelta(days=30)
    assert sw.relative_time("بعد شهر", BASE) == BASE + timedelta(days=30)
    assert sw.relative_time("After month", BASE) == BASE + timedelta(days=30)
    assert core.parse_recurrence("كل شهر") == {"kind": "interval", "days": 30}


POSTS = [
    {"channel_title": "أخبار الرياضة", "caption": "مباراة",
     "content": {"type": "photo"},
     "scheduled_at": "2027-01-08T17:00:00+00:00"},
    {"channel_title": "أخبار المطبخ", "caption": "قهوة",
     "content": {"type": "photo"},
     "scheduled_at": "2027-01-08T17:00:00+00:00"},
]


def _select(**kw):
    action = {"action": "select_posts", "operation": "delete",
              "filter": {"type": "photo"}}
    action.update(kw)
    return u.expand_selection(action, POSTS, "Asia/Riyadh")


def test_except_positions_as_text_are_honoured():
    assert _select(except_positions=["1"])["positions"] == [2]
    assert _select(except_positions=["الأول"])["positions"] == [2]
    assert _select(except_positions="1")["positions"] == [2]
    # Junk exceptions ask instead of deleting the excepted post.
    assert _select(except_positions=["x"])["action"] == "clarify"
    assert _select(except_positions=[99])["action"] == "clarify"


def test_one_letter_channel_filter_matches_nothing_wide():
    out = u.expand_selection(
        {"action": "select_posts", "operation": "delete",
         "filter": {"channel": "ا"}}, POSTS, "Asia/Riyadh")
    assert out["action"] == "clarify"  # both titles contain ا
    out = u.expand_selection(
        {"action": "select_posts", "operation": "delete",
         "filter": {"channel": "الأخبار"}}, POSTS, "Asia/Riyadh")
    assert out["positions"] == [1, 2]


def test_shift_hours_validated_and_asked():
    for bad in (-999999, 999999, "x", None, 0, True, float("nan")):
        out = u.expand_selection(
            {"action": "select_posts", "operation": "shift",
             "shift_hours": bad, "filter": {"type": "photo"}},
            POSTS, "Asia/Riyadh")
        assert out["action"] == "clarify", bad
        assert u.problem_with(
            {"action": "select_posts", "operation": "shift",
             "shift_hours": bad, "filter": {"type": "photo"}},
            POSTS, BASE, "Asia/Riyadh"), bad
    # Missing entirely asks how many hours.
    out = u.expand_selection(
        {"action": "select_posts", "operation": "shift",
         "filter": {"type": "photo"}}, POSTS, "Asia/Riyadh")
    assert out["action"] == "clarify" and "كم ساعة" in out["message"]
    # A numeric string from the model is coerced, within bounds.
    out = u.expand_selection(
        {"action": "select_posts", "operation": "shift",
         "shift_hours": "-2", "filter": {"type": "photo"}},
        POSTS, "Asia/Riyadh")
    assert out == {"action": "reschedule_batch", "positions": [1, 2],
                   "shift_hours": -2}


def test_glossary_new_delete_words():
    for text in ("اشيل ذا", "أشيل ذا", "نمسح ذا", "emsa7 da"):
        assert "delete" in glossary.hints(text), text
