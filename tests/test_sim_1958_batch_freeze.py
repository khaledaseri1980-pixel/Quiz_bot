"""Regression: hourly sim 2027-01-01 19:58 (batch cycles + freeze)."""
from datetime import datetime, timedelta, timezone

import batch_cycles as bc
import plan_freeze as pf


def test_negated_random_is_ordered():
    assert bc.parse_options("مو عشوائي، بالترتيب")["order"] == "ordered"
    assert bc.parse_options("not random, in order")["order"] == "ordered"
    assert bc.parse_options("اخلطها عشوائي")["order"] == "random"


def test_number_word_cycles_not_endless():
    assert bc.parse_options("كررها ثلاث مرات")["cycles"] == 3
    assert bc.parse_options("عشر دورات")["cycles"] == 10
    assert bc.parse_options("repeat three times")["cycles"] == 3


def test_giant_digit_cycles_capped():
    assert bc.parse_options("كررها " + "9" * 5000 + " دورات")["cycles"] == 100
    assert bc.valid_cycles("9" * 5000) == 100


def test_negated_stop_dialect_and_english():
    assert bc.is_stop_request("ما توقف تكرار الدفعة") is False
    assert bc.is_stop_request("never stop the batch cycle") is False
    assert bc.is_stop_request("أوقف تكرار الدفعة") is True


def test_restored_malformed_freeze_values():
    chs = [{"id": f"c{i}", "created_at": f"2026-0{i}-01"}
           for i in range(1, 4)]
    assert pf.active_channel_ids(chs, "2", ["c3"]) == ["c3", "c1"]
    assert pf.effective_protection({"raid_mode": True}, "1")["raid_mode"]
    assert not pf.effective_protection({"raid_mode": True}, "x")["raid_mode"]
    posts = [{"id": "a", "scheduled_at": "2027-01-02T10:00:00+00:00",
              "created_at": "x"},
             {"id": "c", "scheduled_at": "2027-01-03T10:00:00+00:00",
              "created_at": "x"}]
    out = pf.shifted_times(posts, datetime(2027, 1, 10, 12, 0))
    assert out["c"] - out["a"] == timedelta(days=1)
    assert pf.expiry_notice_kind("junk", datetime.now(timezone.utc)) is None
