"""Regression: hourly sim 2027-01-01 20:58 (media caption + stats).

Over-long videos with float/giant-string durations were priced at
the cap instead of refused; renamed WAV/MP4 passed as photos;
negative manual numbers flipped positive; a date's year was taken
as views; giant digit views crashed; malformed restored stats
logs crashed compare_weeks/goal_progress; negated delete/show and
a negated goal number did the opposite of what was asked.
"""
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
os.environ.setdefault("GEMINI_API_KEY", "test-key-not-real")

import media_caption as mc
import stats_flex as sf


def _err(fn):
    try:
        fn()
    except mc.MediaCaptionError as exc:
        return str(exc)
    return None


def test_overlong_duration_forms_refused():
    for duration in ("601.5", "9" * 5000, 601):
        assert _err(lambda d=duration: mc.estimate_cost(
            {"type": "video", "duration": d,
             "file_size": 1000})) == "too_long_video"
    assert mc.estimate_cost({"type": "video", "duration": 210,
                             "file_size": 10 ** 6}) == (5, "video")


def test_renamed_media_not_photo():
    assert _err(lambda: mc.validate_bytes(
        {"type": "document", "file_name": "x.webp"},
        b"RIFF\x24\x00\x00\x00WAVEfmt ")) == "unreadable"
    assert _err(lambda: mc.validate_bytes(
        {"type": "document", "file_name": "x.jpg"},
        b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 16)) == "unreadable"
    ok = mc.validate_bytes({"type": "document", "file_name": "x.webp"},
                           b"RIFF\x24\x00\x00\x00WEBPVP8 ")
    assert ok["mime"] == "image/webp"
    assert _err(lambda: mc.validate_bytes(
        {"type": "document", "file_name": "x.txt"},
        b"a" * 9000 + b"\x00binary")) == "unreadable"
    assert 1 <= mc.actual_cost(
        {"type": "document", "file_name": "x.pdf", "file_size": 1000},
        {"pages": "x"}) <= 7


def test_manual_numbers_never_flip_or_crash():
    assert sf.parse_views_request("مشاهدات قناتي -500") is None
    assert sf.parse_manual_metric("سجل مبيعات -20") is None
    assert sf.parse_number("مشاهدات " + "9" * 5000) == 10 ** 12
    views = sf.parse_views_request(
        "مشاهدات نهار 2027-01-01 وصلات 5000")
    assert views["value"] == 5000
    assert sf.parse_threshold(
        "نبهني إذا نزلت المشاهدات عن 0") is None


def test_negations_do_what_was_asked():
    fix = sf.parse_correction("مو احذف مشاهدات أمس، صححها إلى 450")
    assert fix["action"] == "correct" and fix["value"] == 450
    goal = sf.parse_goal(
        "my goal is not 1000 subscribers, my goal 5000 subscribers")
    assert goal["target"] == 5000
    toggle = sf.parse_section_toggle("لا أظهر المشاهدات في الإحصائيات")
    assert toggle == {"section": "views", "visible": False}


def test_malformed_restored_stats():
    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    out = sf.compare_weeks(
        [{"kind": "channel", "value": "900",
          "at": "2026-12-31T10:00:00"},
         {"kind": "channel", "value": 100,
          "at": "2026-12-30T10:00:00+00:00"},
         {"kind": "post", "value": "x",
          "at": "2026-12-31T10:00:00+00:00"}, "junk"], now)
    assert out["channel"]["this"] == 900
    progress = sf.goal_progress(
        {"metric": "views", "target": "1000"}, 10, "500")
    assert progress["percent"] == 50
