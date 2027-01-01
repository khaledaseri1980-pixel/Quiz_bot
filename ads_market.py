"""Guaranteed ad marketplace: escrow ledger, consent, verification.

Money only moves as Telegram Stars paid to the bot. The channel
owner is credited an internal balance (90%) only after the ad stayed
visible for the full agreed period; early deletion refunds the
advertiser proportionally through Telegram's star refund. Every
state change is timestamped in the deal record.
"""
import re
import uuid
from datetime import datetime, timedelta, timezone

FEE_PERCENT = 10
BANNED_PATTERNS = [
    r"ربح\s*مضمون|guaranteed\s*profit|double\s*your\s*(money|crypto)",
    r"استثمار\s*مضمون|عائد\s*يومي\s*مضمون",
    r"كلمة\s*المرور|password|seed\s*phrase|عبارة\s*الاسترداد",
    r"تحقق\s*من\s*حسابك|verify\s*your\s*account",
    r"bit\.ly|tinyurl|cutt\.ly|t\.co/|shorturl",
    r"قرض\s*فوري|بطاقة\s*ائتمان\s*مجانية",
]


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def ad_text_safe(text):
    """Return (ok, reason). Blocks scam patterns and shorteners."""
    value = str(text or "")
    if len(value.strip()) < 10:
        return False, "نص الإعلان قصير جدًا"
    if len(value) > 2000:
        return False, "نص الإعلان طويل جدًا"
    for pattern in BANNED_PATTERNS:
        if re.search(pattern, value, re.I):
            return False, "النص يحتوي نمطًا محظورًا للاحتيال"
    links = re.findall(r"https?://[^\s]+|t\.me/[^\s]+", value, re.I)
    if len(links) > 3:
        return False, "روابط كثيرة في الإعلان"
    return True, ""


def split_amount(amount):
    fee = int(amount) * FEE_PERCENT // 100
    return {"amount": int(amount), "fee": fee,
            "owner_share": int(amount) - fee}


def new_deal(channel_doc, channel_title, channel_owner, advertiser,
             ad_text, amount, days):
    ok, reason = ad_text_safe(ad_text)
    if not ok:
        raise ValueError(reason)
    if int(amount) < 10 or int(amount) > 100000:
        raise ValueError("المبلغ خارج النطاق المسموح")
    if int(days) < 1 or int(days) > 30:
        raise ValueError("المدة خارج النطاق المسموح")
    if int(advertiser) == int(channel_owner):
        raise ValueError("لا تشتري إعلانًا في قناتك")
    deal = {
        "id": uuid.uuid4().hex, "channel_doc": channel_doc,
        "channel_title": channel_title,
        "channel_owner": int(channel_owner),
        "advertiser": int(advertiser), "ad_text": str(ad_text)[:2000],
        **split_amount(amount), "days": int(days),
        "status": "pending_owner", "history": [],
        "created_at": now_iso()}
    return transition(deal, "pending_owner", "created")


def transition(deal, status, note=""):
    deal["status"] = status
    deal.setdefault("history", []).append(
        {"status": status, "note": note, "at": now_iso()})
    deal["updated_at"] = now_iso()
    return deal


def owner_decide(deal, owner_id, approve):
    if deal["status"] != "pending_owner":
        raise ValueError("الصفقة ليست بانتظار موافقة صاحب القناة")
    if int(owner_id) != int(deal["channel_owner"]):
        raise ValueError("ليس صاحب القناة")
    return transition(deal, "awaiting_payment" if approve
                      else "rejected_by_owner",
                      "approved" if approve else "rejected")


def mark_paid(deal, advertiser, amount, charge_id):
    """Idempotent: same charge never credits twice."""
    if deal.get("charge_id") == charge_id and charge_id:
        return deal, False
    if deal["status"] != "awaiting_payment":
        raise ValueError("الصفقة ليست بانتظار الدفع")
    if int(advertiser) != int(deal["advertiser"]):
        raise ValueError("الدافع ليس المعلن")
    if int(amount) != int(deal["amount"]):
        raise ValueError("المبلغ لا يطابق الاتفاق")
    deal["charge_id"] = charge_id
    deal["paid_at"] = now_iso()
    return transition(deal, "paid_escrow", "stars held"), True


def mark_published(deal, message_id):
    if deal["status"] != "paid_escrow":
        raise ValueError("لا نشر قبل حجز الدفع")
    deal["message_id"] = int(message_id)
    deal["published_at"] = now_iso()
    deal["ends_at"] = (datetime.now(timezone.utc)
                       + timedelta(days=int(deal["days"]))).isoformat()
    return transition(deal, "live", "published")


def verify_outcome(deal, still_visible, at=None):
    """Decide completion or proportional refund. Pure and testable."""
    if deal["status"] != "live":
        return deal, "noop"
    at = at or datetime.now(timezone.utc)
    ends = datetime.fromisoformat(deal["ends_at"])
    published = datetime.fromisoformat(deal["published_at"])
    if not still_visible:
        total = max((ends - published).total_seconds(), 1)
        elapsed = max(min((at - published).total_seconds(), total), 0)
        refund = int(round(deal["amount"] * (1 - elapsed / total)))
        deal["refund_amount"] = refund
        return transition(deal, "refunded_early_delete",
                          f"refund {refund}"), "refund"
    if at >= ends:
        deal["owner_credited"] = deal["owner_share"]
        return transition(deal, "completed",
                          "full period verified"), "credit_owner"
    deal["last_verified_at"] = at.isoformat()
    return deal, "still_live"
