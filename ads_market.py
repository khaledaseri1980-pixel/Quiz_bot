"""Guaranteed ad marketplace: escrow ledger, consent, verification.

Money only moves as Telegram Stars paid to the bot. The channel
owner is credited an internal balance (90%) only after the ad stayed
visible for the full agreed period; early deletion refunds the
advertiser proportionally through Telegram's star refund. Every
state change is timestamped in the deal record.
"""
import re
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone

FEE_PERCENT = 10
WITHDRAW_MIN_STARS = 1000
WITHDRAW_HOLD_DAYS = 21
STAR_WITHDRAW_USD = 0.013
BANNED_PATTERNS = [
    r"ربح\s*مضمون|guaranteed\s*(profit|returns?)|double\s*your\s*(money|crypto|stars?)",
    r"استثمار\s*مضمون|عائد\s*(يومي\s*)?مضمون|عائد\s*ثابت",
    r"بدون\s*(اي\s*)?(مخاطره|خساره|مخاطر)|no[\s-]?risk|risk[\s-]?free\s*(profit|returns?|investment)",
    r"كلمه\s*(المرور|السر)|password|seed\s*phrase|عباره\s*(الاسترداد|البذره)",
    r"تحقق\s*من\s*حسابك|verify\s*your\s*account",
    r"(سجل|تسجيل)\s*دخولك?\s*(من|عبر|في)\s*الرابط|login\s*(to|via)\s*(claim|receive|get)",
    r"يضاعف\s*(نجومك|رصيدك|اموالك)|مضاعفه\s*(النجوم|الرصيد)",
    r"bit\s*\.\s*ly|tinyurl|cutt\s*\.\s*ly|t\s*\.\s*co/|shorturl|"
    r"rb\s*\.\s*gy|is\s*\.\s*gd|v\s*\.\s*gd|tiny\s*\.\s*cc|"
    r"rebrand\s*\.\s*ly|bl\s*\.\s*ink|ow\s*\.\s*ly|buff\s*\.\s*ly|"
    r"goo\s*\.\s*gl|adf\s*\.\s*ly|lnkd\s*\.\s*in|short\s*\.\s*io|"
    r"s\s*\.\s*id/|qr\s*\.\s*ae|bc\s*\.\s*vc|shorte\s*\.\s*st",
    r"قرض\s*فوري|بطاقه\s*ائتمان\s*مجانيه",
]


def _safe_int(value, default=0):
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_amount(value, default=1000):
    try:
        amount = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return amount if 10 <= amount <= 100000 else default


def payout_notice(amount=None, share=None, lang="ar"):
    """Explicit payout disclosure for the channel owner.

    Only sanitised numbers are interpolated; no user text enters the
    notice, so a crafted amount cannot inject wording or links.
    """
    if share is None:
        amount = _safe_amount(amount)
        share = split_amount(amount)["owner_share"]
    else:
        try:
            share = int(share)
        except (TypeError, ValueError, OverflowError):
            share = 900
        share = share if 0 < share <= 100000 else 900
        amount = _safe_amount(amount, default=1000)
    usd = share * STAR_WITHDRAW_USD
    if lang == "en":
        return (
            "Explicit payout notice: your 90% share is an in-bot "
            "balance, not Stars in your account. Withdrawal is in "
            "TON via Fragment only after your balance reaches "
            f"{WITHDRAW_MIN_STARS} Stars and Telegram's "
            f"{WITHDRAW_HOLD_DAYS}-day hold; a Star is worth "
            f"${STAR_WITHDRAW_USD:.3f} at withdrawal, less than its "
            "purchase price, and TON network fees are deducted, so "
            "you actually receive less than the Star count. "
            f"Example: a {amount}-Star ad gives you {share} Stars "
            f"in-bot, worth about ${usd:.2f} at withdrawal before "
            "network fees.")
    return (
        "تنبيه صريح عن الاستلام: حصتك 90% رصيد داخل البوت، "
        "وليست نجومًا في حسابك. السحب يكون بعملة TON عبر "
        f"Fragment بعد بلوغ رصيدك {WITHDRAW_MIN_STARS} نجمة "
        f"وانقضاء حجز تلجرام {WITHDRAW_HOLD_DAYS} يومًا، وقيمة "
        f"النجمة عند السحب {STAR_WITHDRAW_USD:.3f} دولار، وهي "
        "أقل من سعر شرائها، وتُخصم رسوم شبكة TON عند "
        "التحويل، فما تستلمه فعليًا أقل من عدد النجوم. "
        f"مثال: إعلان بمبلغ {amount} نجمة حصتك منه {share} "
        f"نجمة داخل البوت، قيمتها عند السحب نحو {usd:.2f} "
        "دولار قبل رسوم الشبكة.")


def _normalize(text):
    """Strip tatweel/diacritics/zero-width and unify Arabic letters so
    'مضمـــون' and 'مُضْمُون' cannot slip past the scam patterns."""
    value = unicodedata.normalize("NFKC", str(text or ""))
    value = re.sub(r"[\u064b-\u0652\u0670\u0640\u200b-\u200f\ufeff]", "",
                   value)
    value = value.translate(str.maketrans(
        {"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه", "ؤ": "و",
         "ئ": "ي"}))
    return value


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def ad_text_safe(text):
    """Return (ok, reason). Blocks scam patterns and shorteners."""
    value = _normalize(text)
    if len(value.strip()) < 10:
        return False, "نص الإعلان قصير جدًا"
    if len(value) > 2000:
        return False, "نص الإعلان طويل جدًا"
    for pattern in BANNED_PATTERNS:
        if re.search(pattern, value, re.I):
            return False, "النص يحتوي نمطًا محظورًا للاحتيال"
    links = re.findall(
        r"https?://[^\s]+|t\s*\.\s*me/[^\s]+|"
        r"\b[a-z0-9-]+\.(?:com|net|org|io|co|me|xyz|top|site|online|"
        r"info|biz|app|dev|link|click)\b[^\s]*", value, re.I)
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
    if int(advertiser) <= 0 or int(channel_owner) <= 0:
        raise ValueError("معرّف مستخدم غير صالح")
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
    if not isinstance(deal.get("history"), list):
        deal["history"] = []
    deal["history"].append(
        {"status": status, "note": note, "at": now_iso()})
    deal["updated_at"] = now_iso()
    return deal


def owner_decide(deal, owner_id, approve):
    if deal["status"] != "pending_owner":
        raise ValueError("الصفقة ليست بانتظار موافقة صاحب القناة")
    if _safe_int(owner_id, -1) != _safe_int(deal.get("channel_owner"), -2):
        raise ValueError("ليس صاحب القناة")
    return transition(deal, "awaiting_payment" if approve
                      else "rejected_by_owner",
                      "approved" if approve else "rejected")


def mark_paid(deal, advertiser, amount, charge_id):
    """Idempotent: same charge never credits twice."""
    if not str(charge_id or "").strip():
        raise ValueError("معرّف دفع فارغ")
    if deal.get("charge_id") == charge_id:
        return deal, False
    if deal["status"] != "awaiting_payment":
        raise ValueError("الصفقة ليست بانتظار الدفع")
    if _safe_int(advertiser, -1) != _safe_int(deal.get("advertiser"), -2):
        raise ValueError("الدافع ليس المعلن")
    if _safe_int(amount, -1) != _safe_int(deal.get("amount"), -2):
        raise ValueError("المبلغ لا يطابق الاتفاق")
    deal["charge_id"] = charge_id
    deal["paid_at"] = now_iso()
    return transition(deal, "paid_escrow", "stars held"), True


def mark_published(deal, message_id):
    if deal["status"] != "paid_escrow":
        raise ValueError("لا نشر قبل حجز الدفع")
    deal["message_id"] = _safe_int(message_id)
    deal["published_at"] = now_iso()
    days = min(30, max(1, _safe_int(deal.get("days"), 1)))
    deal["ends_at"] = (datetime.now(timezone.utc)
                       + timedelta(days=days)).isoformat()
    return transition(deal, "live", "published")


def verify_outcome(deal, still_visible, at=None):
    """Decide completion or proportional refund. Pure and testable."""
    if deal["status"] != "live":
        return deal, "noop"
    at = at or datetime.now(timezone.utc)
    try:
        ends = datetime.fromisoformat(str(deal.get("ends_at")))
        published = datetime.fromisoformat(str(deal.get("published_at")))
    except (TypeError, ValueError):
        return deal, "noop"
    if ends.tzinfo is None:
        ends = ends.replace(tzinfo=timezone.utc)
    if published.tzinfo is None:
        published = published.replace(tzinfo=timezone.utc)
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    if at >= ends and not still_visible:
        # Deleted before the end (only discovered at/after it):
        # credit only up to the last confirmed-visible moment.
        try:
            last_seen = datetime.fromisoformat(
                str(deal.get("last_verified_at")))
            if last_seen.tzinfo is None:
                last_seen = last_seen.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            last_seen = published
        total = max((ends - published).total_seconds(), 1)
        elapsed = max(min((last_seen - published).total_seconds(),
                          total), 0)
        amount = _safe_int(deal.get("amount"))
        if amount <= 0:
            return deal, "noop"
        refund = int(round(amount * (1 - elapsed / total)))
        deal["refund_amount"] = refund
        earned = max(0, amount - refund)
        deal["owner_credited"] = earned - earned * FEE_PERCENT // 100
        return transition(deal, "refunded_early_delete",
                          f"refund {refund}"), "refund"
    if at >= ends:
        # The full period elapsed and the ad is still visible:
        # deletion after the end does not claw back the share.
        share = _safe_int(deal.get("owner_share"))
        if share <= 0:
            share = split_amount(
                _safe_int(deal.get("amount")))["owner_share"] \
                if _safe_int(deal.get("amount")) > 0 else 0
        deal["owner_credited"] = share
        return transition(deal, "completed",
                          "full period verified"), "credit_owner"
    if not still_visible:
        total = max((ends - published).total_seconds(), 1)
        elapsed = max(min((at - published).total_seconds(), total), 0)
        amount = _safe_int(deal.get("amount"))
        if amount <= 0:
            return deal, "noop"
        refund = int(round(amount * (1 - elapsed / total)))
        deal["refund_amount"] = refund
        earned = max(0, amount - refund)
        deal["owner_credited"] = earned - earned * FEE_PERCENT // 100
        return transition(deal, "refunded_early_delete",
                          f"refund {refund}"), "refund"
    deal["last_verified_at"] = at.isoformat()
    return deal, "still_live"
