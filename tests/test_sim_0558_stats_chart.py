"""Sim 2027-01-02 05:58 regressions: stats negation + chart."""
from datetime import datetime, timezone

import stats_chart as sc
import stats_flex as sf


def test_negated_counts_and_words():
    assert sf.parse_views_request(
        "مشاهدات قناتي مو 5000 هي 300")["value"] == 300
    assert sf.parse_views_request(
        "channel views not 5000 but 300")["value"] == 300
    assert sf.parse_number("1,5k") == 1500
    assert sf.parse_number("1,500") == 1500
    assert sf.parse_goal("هدفي ألف مشترك")["target"] == 1000
    assert sf.parse_manual_metric("سجل مبيعات مو 20 هي 15")["value"] == 15
    assert sf.parse_manual_metric("سجل api_key 123") is None


def test_negated_actions():
    assert sf.parse_threshold("لا تنبهني إذا نزلت المشاهدات عن 1000") == 0
    assert sf.parse_correction("لا تصحح مشاهدات أمس إلى 450") is None
    assert sf.parse_reminder_toggle("لا تذكرني كل أسبوع بالمشاهدات") is False
    assert sf.parse_export("لا تصدر إحصائيات المشاهدات") is False
    assert sf.parse_section_toggle("لا تظهر المشاهدات") == {
        "section": "views", "visible": False}
    assert sf.parse_section_toggle("اخف التفاعل واظهر المشاهدات") == {
        "section": "engagement", "visible": False}
    assert sf.parse_stats_format("هات النشر بس مو المشتركين") == {
        "mode": "section", "section": "publishing"}


def test_corrupt_stats_and_chart():
    out = sf.compare_weeks(
        [{"kind": "post", "at": "2027-01-01T00:00:00+00:00",
          "value": True},
         {"kind": "post", "at": "2027-01-01T00:00:00+00:00",
          "value": float("inf")},
         {"kind": "post", "at": "2027-01-01T00:00:00+00:00",
          "value": 10 ** 30}],
        datetime(2027, 1, 2))
    assert out["post"]["this"] == sf.MAX_MANUAL_NUMBER
    assert sf.goal_progress({"metric": "views", "target": True},
                             0, 10) is None
    png = sc.channel_chart(["3", "x", float("inf")], ["أ"],
                           [2] * 24, [10, float("inf"), "20"])
    assert png.startswith(b"\x89PNG") and len(png) > 1000
    assert sc.channel_chart([1] * 14, ["ي"] * 14, [2] * 24,
                            [10, 20]).startswith(b"\x89PNG")
