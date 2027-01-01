import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("AUTOMATION_INVOICE_SECRET", "sim-secret")
from datetime import datetime, timezone
import core as c
NOW = datetime(2027, 1, 1, 22, 58, tzinfo=timezone.utc)

def test_specific_discount_empty_target_fails_closed():
    ok, err, _ = c.validate_discount(
        {"active": True, "type": "percent", "value": 90,
         "audience": "specific", "specific_user": ""},
        "pro", 222, "", base=NOW)
    assert not ok and err == "specific_only"

def test_giant_invoice_user_id_rejected_not_crash():
    payload = c.sign_invoice_payload("sub:pro:" + "9" * 5000)
    assert c.parse_invoice_payload(payload) is None
    payload = c.sign_invoice_payload("addon:ai100:" + "9" * 5000)
    assert c.parse_addon_payload(payload) is None

def test_backup_strips_camelcase_secrets():
    clean = c.validate_backup({"app": "telegram-automation-bot", "data": {
        "channels": [{"cfg": {"apiKey": "S1", "privateKey": "S2",
                              "session": "S3", "title": "ok"}}],
        "templates": [], "posts": [], "media": [],
        "roles": [{"role": "owner"}]}})
    assert "S1" not in repr(clean) and "S2" not in repr(clean)
    assert "S3" not in repr(clean) and clean["roles"] == []

def test_negative_payout_does_not_inflate_remaining():
    stats = c.referral_stats({
        "referral_sales": [{"user_id": 1, "amount": 400, "commission": 40}],
        "commission_payouts": [{"amount": -100}]})
    assert stats["commission_remaining"] == 40

def test_safe_int_infinity():
    assert c.safe_int(float("inf"), 7) == 7

def test_suspicious_buttons_tolerates_junk():
    out = c.suspicious_buttons(
        [[{"text": "x", "url": "https://bit.ly/abc"}], "junk",
         [{"url": 123}]])
    assert len(out) >= 1
