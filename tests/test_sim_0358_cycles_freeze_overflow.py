"""Sim 2027-01-02 03:58 regressions: batch cycles, plan freeze,
limit overflow with negated/decimal counts and corrupt values."""
import json
from datetime import datetime, timezone

import batch_cycles as bc
import limit_overflow as lo
import plan_freeze as pf

CH = [{"id": "a", "created_at": "2026-01-01"},
      {"id": "b", "created_at": "2026-02-01"},
      {"id": "c", "created_at": "2026-03-01"}]


def test_negated_word_count_does_not_win():
    assert bc.parse_options("كررها ثلاث مرات مو مرتين")["cycles"] == 3
    assert bc.parse_options("repeat three times not twice")["cycles"] == 3
    assert bc.parse_options("مو مرتين، ثلاث مرات")["cycles"] == 3
    assert bc.parse_options("مو 5 مرات، كررها 3 مرات")["cycles"] == 3


def test_decimal_and_negative_cycles():
    assert bc.parse_options("كررها 1,5 مرة")["cycles"] == 2
    assert bc.parse_options("repeat 3.5 times")["cycles"] == 4
    assert bc.parse_options("repeat -3 times")["cycles"] == 1


def test_valid_cycles_corrupt_values():
    assert bc.valid_cycles(False) == 1  # never endless
    assert bc.valid_cycles(0) == 0
    assert bc.valid_cycles(float("inf")) == bc.MAX_CYCLES
    assert bc.valid_cycles(float("-inf")) == 1
    assert bc.valid_cycles(float("nan")) == 1


def test_split_amount_corrupt_and_giant():
    assert lo.split_amount(25, float("inf")) == (25, 0)
    assert lo.split_amount(True, 5) == (0, 0)
    assert lo.split_amount(10**30, 5)[1] <= 10**6


def test_queue_doc_strips_secrets():
    doc = lo.queue_doc(7, "posts",
                       {"text": "عرض", "api_key": "SECRET",
                        "nested": [{"token": "x", "keep": 1}]},
                       "2027", "q1")
    assert "SECRET" not in json.dumps(doc)
    assert doc["payload"]["nested"][0] == {"keep": 1}


def test_active_channels_corrupt_selection_and_capacity():
    assert pf.active_channel_ids(CH, 1, selected="cb") == ["a"]
    assert pf.active_channel_ids(CH, float("inf")) == ["a", "b", "c"]
    assert pf.active_channel_ids(CH, True) == []


def test_frozen_posts_malformed_docs():
    posts = [{"id": "p1", "status": "pending", "channel_doc": ["x"],
              "created_by": 7},
             {"id": ["bad"], "status": "pending", "created_by": 7}]
    assert pf.frozen_post_ids(posts, {7: 0}, {"x"}) == {"p1"}
    assert pf.frozen_post_ids(
        [{"id": "p2", "status": "pending", "created_by": 7}],
        {7: float("inf")}, set()) == set()


def test_protection_and_shifted_malformed():
    assert pf.effective_protection("ab", 0)["ad_detection"] is False
    assert pf.effective_protection({}, True)["ad_detection"] is False
    now = datetime(2027, 1, 2, 0, 58, tzinfo=timezone.utc)
    shifted = pf.shifted_times(
        [{"id": "p1", "scheduled_at": "2027-01-01T00:00:00+00:00"},
         {"id": "p1", "scheduled_at": "2027-01-02T00:00:00+00:00"}],
        now)
    assert shifted["p1"].day == 2
    # Infinite restored gap is capped, never crashes.
    assert pf.shifted_times(
        [{"id": "p1", "scheduled_at": "2027-01-01T00:00:00+00:00"}],
        now, float("inf"))["p1"] > now
