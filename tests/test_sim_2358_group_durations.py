"""Sim 2027-01-01 23:58: group-command duration parsing."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import group_commands as gc


def test_negated_permanent_is_temporary():
    assert gc.parse_duration("مؤقت مو للأبد يوم", 0)[0] == 86400
    assert gc.parse_duration("never ban forever, 1 day", 0)[0] == 86400
    assert gc.parse_duration("دائم احتيال", 0)[0] is None


def test_decimal_and_fractions():
    assert gc.parse_duration("1,5 ساعة", 0)[0] == 5400
    assert gc.parse_duration("١٫٥ ساعة", 0)[0] == 5400
    assert gc.parse_duration("نص يوم", 0)[0] == 43200
    assert gc.parse_duration("ربع يوم", 0)[0] == 21600
    assert gc.parse_duration("يوم ونص", 0)[0] == 129600
    assert gc.parse_duration("ثلاثة أيام ونص", 0)[0] == 302400


def test_compound_and_explicit_duration():
    assert gc.parse_duration("2h30m spam", 0)[0] == 9000
    assert gc.has_explicit_duration("ثلاث ساعات إزعاج")
    assert gc.has_explicit_duration("دقيقة")
    assert not gc.has_explicit_duration("سبام 99 مرة")


def test_count_and_unknown_rank_fail_closed():
    assert gc.parse_count("-5 رسائل") == 1
    assert gc.parse_count("٠ رسائل") == 1
    assert gc.min_rank({}, "unknown_action") == "owner"
