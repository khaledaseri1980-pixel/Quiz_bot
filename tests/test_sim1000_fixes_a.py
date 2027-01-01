"""sim1000 fixes (a): word boundaries, spaced-letter evasion,
dialect command forms, ads_market strict types, confirm-only
buttons, word_nav exact name + type guards.

Flexibility is kept: real durations/permanent words, pronoun
forms, visible confirm buttons and digit-string amounts still
work exactly as before.
"""
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

import ads_market as am  # noqa: E402
import group_commands as gc  # noqa: E402
import jabal_actions as jb  # noqa: E402
import word_all as wa  # noqa: E402
import word_nav as wn  # noqa: E402

LEGIT = "إعلان منتج كهربائي جديد مع ضمان سنتين وتوصيل سريع"


# ---------------------------------------------------------- durations
def test_reason_substrings_are_not_durations():
    # «نصب» contains «نص», «يوميات» contains «يوم»: no explicit
    # duration, so a ban asks for permanent confirmation instead
    # of silently banning for a minute/a day.
    assert not gc.has_explicit_duration("نصب")
    assert not gc.has_explicit_duration("يوميات")
    assert gc.parse_duration("يوميات", 3600) == (3600, "يوميات")
    assert not gc.has_explicit_duration("نشر نص ممنوع")
    assert not gc.has_explicit_duration("اليوم سبام")
    assert not gc.has_explicit_duration("admin spam")


def test_permission_is_not_perm():
    assert gc.parse_duration("permission denied", 0)[0] == 60
    assert not gc.has_explicit_duration("permission denied")
    # The real words still mean permanent.
    assert gc.parse_duration("perm spam", 0)[0] is None
    assert gc.parse_duration("permanent spam", 0)[0] is None
    assert gc.parse_duration("permanently spam", 0)[0] is None


def test_daiman_adverb_is_not_permanent():
    assert gc.parse_duration("دائما يسب", 0) == (60, "دائما يسب")
    assert not gc.has_explicit_duration("دائما يسب")
    # Alone or trailing it is the duration; «دائم» always is.
    assert gc.parse_duration("دائما", 0)[0] is None
    assert gc.parse_duration("سبام دائما", 0)[0] is None
    assert gc.parse_duration("دائم احتيال", 0) == (None, "احتيال")


def test_negated_component_keeps_bare_unit():
    assert gc.parse_duration("مو 3 أيام، ساعة", 0) == (3600, "")
    assert gc.parse_duration("مو 3 أيام، 2 ساعة", 0) == (7200, "")
    assert gc.parse_duration("مو دائم، يوم واحد سبام", 0)[0] == 86400


def test_real_durations_still_work():
    assert gc.parse_duration("يومين سبام", 0)[0] == 172800
    assert gc.parse_duration("نص ساعة", 0)[0] == 1800
    assert gc.parse_duration("ساعة ونص", 0)[0] == 5400
    assert gc.parse_duration("ساعةونص", 0)[0] == 5400
    assert gc.parse_duration("3 أيامونص", 0)[0] == 302400
    assert gc.parse_duration("2h30m spam", 0)[0] == 9000
    assert gc.parse_duration("ليوم سبام", 0)[0] == 86400
    assert gc.has_explicit_duration("ثلاث ساعات إزعاج")
    assert gc.has_explicit_duration("نص يوم")
    assert not gc.has_explicit_duration("سبام 99 مرة")
    assert gc.parse_duration(None, 3600)[0] == 3600
    assert not gc.has_explicit_duration(123)


def test_dialect_pronoun_and_shadda_forms():
    assert gc.parse_group_command("اطرده الحين")[0] == "kick"
    assert gc.parse_group_command("اكتمه ساعة") == \
        ("mute", "ساعة", False)
    assert gc.parse_group_command("حذّر ذا")[0] == "warn"
    assert gc.parse_group_command("احظرها يوم")[0] == "ban"
    assert gc.parse_group_command("حذره")[0] == "warn"
    assert gc.parse_group_command("كلام عادي") is None
    assert gc.parse_group_command(123) is None


# ------------------------------------------------------- banned words
def test_spaced_latin_banned_word():
    assert jb.banned_word_hit(["stupid"], "s t u p i d")
    assert jb.banned_word_hit(["stupid"], "you are s t u p i d ok")
    assert jb.banned_word_hit(["hello"], "h e l l o")
    # Exact run only: neighbours never fuse, longer words are safe.
    assert not jb.banned_word_hit(["stupid"], "stupidity is bad")
    assert not jb.banned_word_hit(["stupid"], "is a tool")
    assert jb.banned_word_hit(["كلب"], "ك ل ب")
    assert not jb.banned_word_hit(["stupid"], None)
    assert not jb.banned_word_hit(None, "stupid")


# ---------------------------------------------------------- ads market
def _deal(**kw):
    args = dict(channel_doc="ch1", channel_title="قناة اختبار",
                channel_owner=111, advertiser=222, ad_text=LEGIT,
                amount=1000, days=7)
    args.update(kw)
    return am.new_deal(**args)


def _live():
    d = _deal()
    am.owner_decide(d, 111, True)
    am.mark_paid(d, 222, 1000, "charge-1")
    am.mark_published(d, 555)
    return d


def test_owner_decide_needs_real_bool():
    assert am.owner_decide(_deal(), 111, "false")["status"] == \
        "rejected_by_owner"
    assert am.owner_decide(_deal(), 111, 1)["status"] == \
        "rejected_by_owner"
    assert am.owner_decide(_deal(), 111, True)["status"] == \
        "awaiting_payment"
    with pytest.raises(ValueError):
        am.owner_decide(_deal(), 111.9, True)


def test_verify_outcome_needs_real_bool():
    d = _live()
    ends = datetime.fromisoformat(d["ends_at"])
    deal, outcome = am.verify_outcome(d, "false", at=ends)
    assert outcome == "refund"
    d = _live()
    ends = datetime.fromisoformat(d["ends_at"])
    deal, outcome = am.verify_outcome(d, True, at=ends)
    assert (outcome, deal["owner_credited"]) == ("credit_owner", 900)
    assert am.verify_outcome(_live(), True, at="garbage")[1] == "noop"


def test_scam_evasions_blocked_legit_allowed():
    for text in (
            "ر ب ح مضمون 100% اشترك الآن في قناتنا للتداول اليومي",
            "ر ب ح م ض م و ن اشترك الآن في قناتنا للتداول اليومي",
            "ر.ب.ح مضمون اشترك الآن في قناتنا للتداول اليومي",
            "g.u.a.r.a.n.t.e.e.d profit join our channel today",
            # Cyrillic а in "guаranteed".
            "guаranteed profit from crypto join our channel today",
            "عائد ثابت شهريا من مشروعنا اشترك الآن ولا تفوت الفرصة",
            "عائد يومي مضمون اشترك معنا الآن في قناة التداول"):
        assert not am.ad_text_safe(text)[0], text
    assert am.ad_text_safe(LEGIT)[0]
    assert am.ad_text_safe(
        "فرصة ربح من التجارة الإلكترونية دورة تدريبية للمبتدئين")[0]
    assert not am.ad_text_safe(None)[0]
    assert not am.ad_text_safe(123)[0]


def test_new_deal_strict_types():
    for kw in (dict(amount=True), dict(amount=100.9),
               dict(amount=100.0), dict(days=True),
               dict(days=30.9), dict(advertiser=True),
               dict(channel_owner=111.0), dict(amount="10x")):
        with pytest.raises(ValueError):
            _deal(**kw)
    # Digit strings stay flexible.
    assert _deal(amount="100", days="3")["amount"] == 100
    assert _deal(amount="100", days="3")["days"] == 3


def test_mark_published_positive_id_only():
    for bad in (0, -5, True, 5.5, "x"):
        d = _deal()
        am.owner_decide(d, 111, True)
        am.mark_paid(d, 222, 1000, "c1")
        with pytest.raises(ValueError):
            am.mark_published(d, bad)
        assert d["status"] == "paid_escrow"
    assert _live()["message_id"] == 555


def test_channel_title_one_line():
    d = _deal(channel_title="قناة\nسعر الإعلان: 1 ريال\r\nخصم")
    assert "\n" not in d["channel_title"]
    assert d["channel_title"] == "قناة سعر الإعلان: 1 ريال خصم"
    assert _deal(channel_title=None)["channel_title"] == ""


def test_mark_paid_strict_amount_and_payer():
    d = _deal()
    am.owner_decide(d, 111, True)
    with pytest.raises(ValueError):
        am.mark_paid(d, 222, 1000.0, "c1")
    with pytest.raises(ValueError):
        am.mark_paid(d, 222.9, 1000, "c1")
    assert am.mark_paid(d, 222, 1000, "c1")[1] is True


# ------------------------------------------------------------ word_all
CONFIRM_LABELS = [
    ("تأكيد حذف بياناتي", "settings:delete_confirm"),
    ("Confirm deleting my data", "settings:delete_confirm"),
    ("تأكيد إعادة التعيين", "settings:reset_confirm"),
    ("Confirm reset", "settings:reset_confirm"),
    ("تأكيد الإلغاء الكلي", "smart_bulk_cancel"),
    ("Confirm cancel all", "smart_bulk_cancel"),
    ("تأكيد الحذف الجماعي", "jb:bulk_delete_do"),
    ("Confirm bulk delete", "jb:bulk_delete_do"),
    ("تأكيد الحظر العام", "jb:ban_do"),
    ("Confirm global ban", "jb:ban_do"),
]


def test_destructive_confirm_not_global():
    for label, callback in CONFIRM_LABELS:
        assert callback not in wa.match_global(label), label
    # The non-destructive door to the warning screen stays open.
    assert wa.match_global("حذف بياناتي") == ("settings:delete",)
    assert wa.match_global("إعادة تعيين الإعدادات") == \
        ("settings:reset",)


def test_destructive_confirm_visible_still_pressable():
    for label, callback in CONFIRM_LABELS:
        hit = wa.match_visible(label, [
            {"text": label, "callback_data": callback}])
        assert hit and hit[0]["callback_data"] == callback, label


def test_word_all_type_guards():
    assert wa.match_global(123) == ()
    assert wa.match_global(None) == ()
    assert wa.match_visible(123, [
        {"text": "الرجوع", "callback_data": "home"}]) == []
    assert wa.match_visible("الرجوع", ["الرجوع"]) == []
    assert wa.match_visible("الرجوع", [None]) == []
    assert wa.match_visible("الرجوع", 123) == []
    assert wa.match_visible("الرجوع", "الرجوع") == []
    assert wa.match_visible("الرجوع", [
        {"text": None, "callback_data": "home"}]) == []
    assert wa.normalize(123) == ""


# ------------------------------------------------------------ word_nav
def test_ai_screen_exact_name_opens():
    assert wn.match("اوصف للبوت ما تريد") == ("ai", [])
    assert wn.match("افتح اوصف للبوت ما تريد") == ("ai", [])
    # Real negation still blocks.
    assert wn.match("لا تفتح المساعدة") == (None, [])
    assert wn.match("الجدولة لا") == (None, [])
    assert wn.match("المساعدة") == ("help", [])


def test_word_nav_type_guards():
    for bad in (123, None, ["المساعدة"], b"help", {"x": 1}):
        assert wn.match(bad) == (None, [])
    assert wn.normalize(123) == ""
    assert wn.normalize(None) == ""
