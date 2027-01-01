"""Sim 2027-01-01 17:58 regressions: group-command durations and
bot display-name impersonation variants."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import group_commands as gc  # noqa: E402
import jabal_actions as jb  # noqa: E402


def test_negated_permanent_is_temporary():
    assert gc.parse_duration("مو دائم، يوم واحد سبام", 0)[0] == 86400
    assert gc.parse_duration("غير دائم ساعتين", 0)[0] == 7200
    assert gc.parse_duration("دائم سبام", 0)[0] is None


def test_half_quarter_and_word_numbers():
    assert gc.parse_duration("نص ساعة سبام", 3600)[0] == 1800
    assert gc.parse_duration("ربع ساعة إزعاج", 3600)[0] == 900
    assert gc.parse_duration("ثلاثة أيام سبام", 3600)[0] == 259200
    assert gc.parse_duration("خمس ساعات", 3600)[0] == 18000


def test_huge_digit_runs_cap_not_crash():
    assert gc.parse_count("نظف " + "9" * 5000) == 100
    assert gc.parse_duration("9" * 5000 + " يوم", 0)[0] == 365 * 86400


def test_display_name_impersonation_variants():
    for raw in ("تيليغرام", "تلغرام", "تيليجرام", "إداره", "اداره",
                "مشــرف", "دعْم"):
        name, err = jb.clean_bot_display_name(raw)
        assert name == "" and err, raw
    assert jb.clean_bot_display_name("حارس المجموعة")[0] == \
        "حارس المجموعة"
