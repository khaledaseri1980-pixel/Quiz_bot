"""Sim 2027-01-02 04:58: ads marketplace + media caption holes."""
from datetime import datetime, timezone

import pytest

import ads_market as am
import media_caption as mc


def _live(**over):
    deal = {"status": "live", "amount": 100, "owner_share": 90,
            "published_at": "2027-01-01T00:00:00+00:00",
            "ends_at": "2027-01-03T00:00:00+00:00"}
    deal.update(over)
    return deal


def test_scam_variants_blocked_and_warning_allowed():
    for text in ("أرباح مضمونة كل يوم اشترك الآن معنا في القناة",
                 "ربحك مضمون معنا اشترك الآن في قناة التداول",
                 "عوائد مضمونة كل شهر اشترك معنا الآن في القناة",
                 "ارسل رمز التحقق الذي وصلك الآن لنفعّل حسابك",
                 "double-your-money today join our channel now"):
        assert not am.ad_text_safe(text)[0], text
    assert am.ad_text_safe(
        "تنبيه مهم: لا يوجد ربح مضمون في التداول، احذر الاحتيال")[0]
    assert am.ad_text_safe(
        "تنبيه: لا تشارك رمز التحقق مع أي شخص غريب أبدًا")[0]
    # Warning wording does not launder a second scam phrase.
    assert not am.ad_text_safe(
        "تنبيه لا يوجد ربح مضمون، لكن عندنا ربح مضمون اشترك")[0]


def test_restored_share_capped_and_bad_window_noop():
    deal, action = am.verify_outcome(
        _live(owner_share=10 ** 9), True,
        at=datetime(2027, 1, 4, tzinfo=timezone.utc))
    assert action == "credit_owner" and deal["owner_credited"] == 90
    deal, action = am.verify_outcome(
        _live(published_at="2027-01-10T00:00:00+00:00",
              ends_at="2027-01-02T00:00:00+00:00"), True,
        at=datetime(2027, 1, 3, tzinfo=timezone.utc))
    assert action == "noop" and "owner_credited" not in deal
    deal, action = am.verify_outcome(
        _live(amount=10 ** 9), True,
        at=datetime(2027, 1, 4, tzinfo=timezone.utc))
    assert action == "noop"


def test_corrupt_money_inputs():
    assert am.split_amount(float("inf"))["amount"] == 0
    assert am.split_amount(-100)["owner_share"] == 0
    with pytest.raises(ValueError, match="المبلغ خارج النطاق"):
        am.new_deal("c", "عروض", 11, 22,
                    "عروض اليوم في متجرنا خصومات تفضلوا بزيارتنا",
                    "9" * 5000, 3)
    deal = {"status": "awaiting_payment", "advertiser": 22,
            "amount": 100}
    with pytest.raises(ValueError):
        am.mark_paid(deal, 22, 100, {"x": 1})
    assert deal["status"] == "awaiting_payment"


def test_media_corrupt_inputs():
    assert mc.classify(None) == "unsupported"
    assert mc.classify({"type": "document", "file_name": "a.pdf ",
                        "mime_type": ""}) == "pdf"
    with pytest.raises(mc.MediaCaptionError):
        mc.estimate_cost(None)
    with pytest.raises(mc.MediaCaptionError):
        mc.validate_bytes({"type": "document", "file_name": "a.txt"},
                          "hello")
    assert mc.actual_cost(
        {"type": "document", "file_name": "a.txt", "file_size": 10},
        {"text": 123}) == 1
    assert mc.actual_cost(
        {"type": "document", "file_name": "a.pdf", "file_size": 10},
        None) == 1
