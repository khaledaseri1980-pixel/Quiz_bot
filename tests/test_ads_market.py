from datetime import datetime, timedelta, timezone

import pytest

import ads_market


def deal():
    return ads_market.new_deal("ch1", "قناة", 10, 20,
                               "إعلان تقني مفيد للجمهور", 100, 3)


def test_fee_transparent_split():
    assert ads_market.split_amount(100) == {
        "amount": 100, "fee": 10, "owner_share": 90}


def test_scam_ad_rejected():
    with pytest.raises(ValueError):
        ads_market.new_deal("ch1", "قناة", 10, 20,
                            "ربح مضمون ادخل bit.ly/x الآن", 100, 3)


def test_owner_reject_before_payment_no_charge():
    d = ads_market.owner_decide(deal(), 10, False)
    assert d["status"] == "rejected_by_owner"
    with pytest.raises(ValueError):
        ads_market.mark_paid(d, 20, 100, "c1")


def test_duplicate_payment_idempotent():
    d = ads_market.owner_decide(deal(), 10, True)
    d, fresh = ads_market.mark_paid(d, 20, 100, "c1")
    assert fresh
    d, fresh = ads_market.mark_paid(d, 20, 100, "c1")
    assert not fresh and d["status"] == "paid_escrow"


def test_wrong_payer_or_amount_rejected():
    d = ads_market.owner_decide(deal(), 10, True)
    with pytest.raises(ValueError):
        ads_market.mark_paid(d, 99, 100, "c1")
    with pytest.raises(ValueError):
        ads_market.mark_paid(d, 20, 50, "c1")


def test_early_delete_proportional_refund():
    d = ads_market.owner_decide(deal(), 10, True)
    d, _ = ads_market.mark_paid(d, 20, 100, "c1")
    d = ads_market.mark_published(d, 5)
    at = datetime.fromisoformat(d["published_at"]) + timedelta(days=1)
    d, action = ads_market.verify_outcome(d, False, at=at)
    assert action == "refund"
    assert 60 <= d["refund_amount"] <= 70


def test_completion_credits_owner_90():
    d = ads_market.owner_decide(deal(), 10, True)
    d, _ = ads_market.mark_paid(d, 20, 100, "c1")
    d = ads_market.mark_published(d, 5)
    at = datetime.now(timezone.utc) + timedelta(days=4)
    d, action = ads_market.verify_outcome(d, True, at=at)
    assert action == "credit_owner"
    assert d["owner_credited"] == 90
    assert len(d["history"]) >= 5


def test_yearly_agency_partner_window():
    import core
    from datetime import datetime, timedelta, timezone
    assert core.YEARLY_STARS["basic"] == 1500
    assert core.PLANS["agency"]["stars"] == 2500
    assert core.PLANS["agency"]["channels"] == 60
    parsed = core.parse_invoice_payload_full(
        core.sign_invoice_payload("sub:agency:7:year"))
    assert parsed["period"] == "year" and parsed["plan"] == "agency"
    sub = core.apply_payment(None, "basic", "c9", days=365)
    expiry = core.parse_iso(sub["expires_at"])
    assert expiry > datetime.now(timezone.utc) + timedelta(days=360)
    code = {"type": "referral", "affiliate_user_id": 99,
            "commission_type": "percent", "commission_value": 20,
            "referral_sales": [{"charge_id": "a", "user_id": 5,
                                "at": "2027-01-01T00:00:00+00:00"}]}
    late = datetime(2027, 6, 1, tzinfo=timezone.utc)
    _c, sale = core.record_referral_sale(
        code, 5, "", "basic", 150, "b", base=late)
    assert sale is None  # after first 3 months
    _c, sale = core.record_referral_sale(
        code, 99, "", "basic", 150, "c", base=late)
    assert sale is None  # self-referral blocked


def test_prorated_upgrade_only_remaining():
    import core
    from datetime import datetime, timedelta, timezone
    expiry = core.iso(datetime.now(timezone.utc) + timedelta(days=15))
    sub = {"plan": "basic", "expires_at": expiry}
    up = core.prorated_upgrade(sub, "pro")
    assert up["remaining_days"] == 15
    assert up["amount"] == 125  # (400-150) * 15/30
    assert core.prorated_upgrade(sub, "basic") is None


def test_payout_notice_explicit_example():
    text = ads_market.payout_notice(1000)
    for needle in ("90%", "رصيد داخل البوت", "TON", "Fragment",
                   "1000 نجمة", "21 يومًا", "0.013 دولار",
                   "أقل من سعر شرائها", "رسوم شبكة TON",
                   "أقل من عدد النجوم", "900", "11.70"):
        assert needle in text
    small = ads_market.payout_notice(100)
    assert "90 نجمة" in small and "1.17" in small


def test_payout_notice_injection_and_malformed_safe():
    for bad in ("<script>alert(1)</script>", -5, 10 ** 30, None,
                float("inf"), "1000 نجمة http://evil.example"):
        text = ads_market.payout_notice(bad)
        assert "script" not in text and "evil" not in text
        assert "900" in text  # falls back to the 1000 example
    prop = ads_market.payout_notice(1000, share="x;DROP")
    assert "900" in prop
    en = ads_market.payout_notice(1000, lang="en")
    assert "in-bot balance" in en and "$11.70" in en
