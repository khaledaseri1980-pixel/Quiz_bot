import random

import batch_cycles


def items(n):
    return [{"type": "photo", "file_id": f"f{i}", "caption": str(i)}
            for i in range(n)]


def test_shuffle_avoids_repeat_across_boundary():
    rng = random.Random(7)
    for _ in range(50):
        out = batch_cycles.shuffled(items(5), rng,
                                    avoid_first_key="f2")
        assert batch_cycles.item_key(out[0]) != "f2"
        assert sorted(batch_cycles.item_key(i) for i in out) == \
            [f"f{i}" for i in range(5)]


def test_parse_options_ar_en():
    assert batch_cycles.parse_options(
        "انشر وحدة كل يوم وإذا خلصت كرر")["cycles"] == 0
    o = batch_cycles.parse_options("انشرها كل يوم بشكل عشوائي")
    assert o["order"] == "random"
    assert batch_cycles.parse_options(
        "كررها 3 دورات")["cycles"] == 3
    assert batch_cycles.parse_options(
        "repeat twice, random") == {"order": "random", "cycles": 2}
    assert batch_cycles.parse_options("مرة واحدة")["cycles"] == 1
    assert batch_cycles.parse_options("جدولها بكرة") is None


def test_stop_request_and_valid_cycles():
    assert batch_cycles.is_stop_request("أوقف دورة الدفعة")
    assert batch_cycles.is_stop_request("stop the batch cycle")
    assert not batch_cycles.is_stop_request("أوقف النشر")
    assert batch_cycles.valid_cycles(0) == 0
    assert batch_cycles.valid_cycles(9999) == 100
    assert batch_cycles.valid_cycles("x") == 1
