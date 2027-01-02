"""Sim 2027-01-02 11:58: button-doors junk-state guards."""
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import button_doors as bd


def _ctx(data):
    return SimpleNamespace(user_data=data)


def test_filter_criteria_junk():
    crit = bd._filter_criteria(_ctx({"bd_filter": {
        "channel": {"x": 1}, "kind": 123, "day": "wdX",
        "except_first": "false", "word": ["قهوة"]}}))
    assert crit == {"channel": "", "kind": "", "day": "",
                    "word": "", "except_first": False,
                    "except_word": ""}


def test_post_text_kind_junk():
    assert bd._post_text({"content": "نص", "caption": "بديل"}) == "بديل"
    assert bd._post_text({"content": {"text": 123}}) == "123"
    assert bd._post_kind({"content": ["photo"]}) == "text"
    assert bd._post_kind({"content": {"type": "Photo"}}) == "photo"
    assert bd._clean(["a"]) == "" and bd._quote({"x": 1}) == ""


def test_parse_number_cases():
    assert bd._parse_number("9" * 400) == 10**12
    assert bd._parse_number("1,5k") == 1500
    assert bd._parse_number("1,500") == 1500
    assert bd._parse_number("مو 5000 هي 300") == 300
    assert bd._parse_number("not 5000 but 300") == 300
    assert bd._parse_number("٥ آلاف") == 5000
    assert bd._parse_number("-500") == -500
    assert bd._parse_number("٢ مليون") == 2000000


def test_recur_rule_junk():
    assert bd.recur_rule({"mode": "times",
                          "weekdays": [99, "x", True, 4],
                          "times": ["99:99", "08:00", 123]}) == {
        "kind": "times", "weekdays": [4], "times": ["08:00"]}
    assert bd.recur_rule({"mode": "times", "weekdays": [4],
                          "times": "08:00"})["times"] == ["08:00"]
    assert bd.recur_rule({"mode": "interval", "interval": "x"})[
        "seconds"] == 30
    assert bd.recur_rule({"mode": "interval", "interval": True,
                          "unit": "minutes"})["seconds"] == 30
    assert bd.recur_rule({"mode": "interval", "interval": 5,
                          "unit": "minutes", "count": "x",
                          "jitter": float("nan")}) == {
        "kind": "interval", "seconds": 300}


def test_step_label_and_compound_junk():
    B = SimpleNamespace(tr=lambda lang, ar, en: ar)
    assert isinstance(bd._step_label(
        B, "ar", {"kind": "shift", "hours": "x", "label": "منشور"}),
        str)
    comp = bd._cmp(_ctx({"bd_comp": {"steps": ["x", {"kind": "pause"}],
                                     "draft": {}}}))
    assert comp["steps"] == [{"kind": "pause"}]
