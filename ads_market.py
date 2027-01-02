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
    r"(?:ال)?(?:ربح|ارباح|عوائد|عوايد|عائد|عايد)(?:ك|ها|هم|ي)?\s*مضمون\w*|"
    r"مضمون\w*\s+(?:ال)?(?:ربح|ارباح|عوائد|عوايد)|"
    r"guaranteed\s*(profit|returns?)|"
    r"double[\s-]*(?:your|ur)[\s-]*(?:money|crypto|stars?)",
    r"(?:ارسل|ابعث|شارك|ادخل|اكتب|send|share|enter)\b[^.\n]{0,25}"
    r"(?:رمز\s*التحقق|كود\s*التحقق|verification\s*code|otp\s*code)",
    r"استثمار\s*مضمون|عايد\s*(يومي\s*)?مضمون|عايد\s*ثابت",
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
    if isinstance(value, bool) or isinstance(value, float):
        return default
    try:
        amount = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return amount if 10 <= amount <= 100000 else default


def _strict_int(value, label):
    """int or digit-string only. bool is not 1 and 100.9 is not
    100: a malformed amount/days/id is rejected, never truncated
    into a different deal."""
    if isinstance(value, bool):
        raise ValueError(label)
    if isinstance(value, int):
        if abs(value) > 10 ** 19:
            raise ValueError(label)
        return value
    if isinstance(value, str) and re.fullmatch(r"[+-]?\d+",
                                                value.strip()):
        digits = value.strip().lstrip("+-").lstrip("0") or "0"
        if len(digits) > 19:
            raise ValueError(label)
        return int(value.strip())
    raise ValueError(label)


def _clean_title(title):
    """Channel title as one line: a newline in a title must never
    fake a price/terms line in a deal or profile rendering."""
    value = title if isinstance(title, str) else ""
    value = re.sub(r"[\x00-\x1f\x7f\u200b-\u200f\ufeff]+", " ",
                   value)
    return " ".join(value.split())[:120]


def payout_notice(amount=None, share=None, lang="ar"):
    """Explicit payout disclosure for the channel owner.

    Only sanitised numbers are interpolated; no user text enters the
    notice, so a crafted amount cannot inject wording or links.
    """
    if share is None:
        amount = _safe_amount(amount)
        share = split_amount(amount)["owner_share"]
    else:
        if isinstance(share, bool) or isinstance(share, float):
            share = 900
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


_HOMOGLYPHS = {"а": "a", "е": "e", "о": "o", "р": "p", "с": "c",
               "у": "y", "х": "x", "і": "i", "ј": "j", "ѕ": "s",
               "һ": "h", "ԁ": "d", "ɡ": "g", "ⅼ": "l", "ο": "o",
               "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M",
               "Н": "H", "О": "O", "Р": "P", "С": "C", "Т": "T",
               "Х": "X"}


def _normalize(text):
    """Strip tatweel/diacritics/zero-width and unify Arabic letters so
    'مضمـــون' and 'مُضْمُون' cannot slip past the scam patterns.
    Cyrillic/Greek look-alikes fold to Latin, so 'guаranteed' with
    a Cyrillic а is still guaranteed."""
    value = unicodedata.normalize(
        "NFKC", text if isinstance(text, str) else "")
    value = "".join(_HOMOGLYPHS.get(c, c) for c in value)
    value = re.sub(r"[\u064b-\u0652\u0670\u0640\u200b-\u200f\ufeff]", "",
                   value)
    value = value.translate(str.maketrans(
        {"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه", "ؤ": "و",
         "ئ": "ي"}))
    return value


def _squash_spaced(text):
    """Join runs of spaced single letters: «ر ب ح مضمون» and
    "g u a r a n t e e d profit" become checkable phrases."""
    tokens = text.split()
    out, run = [], ""
    for token in tokens:
        # Dotted/dashed single letters: «ر.ب.ح» / "g.u.a.r..." join
        # the same way spaced letters do.
        if re.fullmatch(r"(?:[^\W\d_][.\-_])+[^\W\d_]", token):
            token = re.sub(r"[.\-_]", "", token)
        if len(token) == 1 and token.isalpha():
            run += token
        else:
            if run:
                out.append(run)
                run = ""
            out.append(token)
    if run:
        out.append(run)
    return " ".join(out)


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def ad_text_safe(text):
    """Return (ok, reason). Blocks scam patterns and shorteners."""
    value = _normalize(text)
    if len(value.strip()) < 10:
        return False, "نص الإعلان قصير جدًا"
    if len(value) > 2000:
        return False, "نص الإعلان طويل جدًا"
    squashed = _squash_spaced(value)
    # A plain anti-scam warning («تحقق من حسابك البنكي قبل
    # التحويل لأي شخص غريب») is legitimate (sim1000): exempt
    # only that phrase, and only with a warning context and no
    # link, prize, login or code ask anywhere in the text.  Any
    # other banned pattern still blocks the whole ad.
    if re.search(r"(تحقق\s*من\s*حسابك|verify\s*your\s*account)",
                 value, re.I) and re.search(
            r"(قبل\s*التحويل|لاي\s*شخص\s*غريب|لا\s*تشارك|احذر|"
            r"تنبيه|تحذير|before\s*(transferring|sending)|"
            r"never\s*share|warning)", value, re.I) and not re.search(
            r"(https?://|www\.|t\s*\.\s*me/|رابط|link|جائزه|"
            r"هديه|مجاني|نجوم|سجل\s*دخول|كلمه\s*(المرور|السر)|"
            r"رمز\s*التحقق|prize|gift|free|login|password|code)",
            value, re.I):
        value = re.sub(r"تحقق\s*من\s*حسابك|verify\s*your\s*account",
                       "تنبيه", value, flags=re.I)
        squashed = _squash_spaced(value)
    # A plain anti-scam warning that negates the scam («لا يوجد
    # ربح مضمون... احذر», "no guaranteed profit, beware", «لا
    # تشارك رمز التحقق») is legitimate: strip only the negated
    # phrase, only with a warning context and no link/prize/
    # login ask.  A second, unnegated scam phrase still blocks.
    if re.search(r"(تنبيه|تحذير|احذر|warning|beware|scam)", value,
                 re.I) and not re.search(
            r"(https?://|www\.|t\s*\.\s*me/|رابط|link|جائزه|"
            r"هديه|سجل\s*دخول|prize|gift|login)", value, re.I):
        value = re.sub(
            r"(?:لا\s*(?:يوجد|توجد)|ليس\s*هناك|ما\s*فيه|لا)\s+"
            r"(?:ال)?(?:ربح|ارباح|عوائد|عوايد)(?:ك)?\s*مضمون\w*",
            "تنبيه", value)
        value = re.sub(
            r"\bno\s+guaranteed\s+(?:profit|returns?)\b",
            "warning", value, flags=re.I)
        value = re.sub(
            r"لا\s+(?:تشارك|ترسل|تبعث)\s+"
            r"(?:رمز\s*التحقق|كود\s*التحقق)",
            "تنبيه", value)
        squashed = _squash_spaced(value)
    for pattern in BANNED_PATTERNS:
        if re.search(pattern, value, re.I) or \
                re.search(pattern, squashed, re.I):
            return False, "النص يحتوي نمطًا محظورًا للاحتيال"
    links = re.findall(
        r"https?://[^\s]+|t\s*\.\s*me/[^\s]+|"
        r"\b[a-z0-9-]+\.(?:com|net|org|io|co|me|xyz|top|site|online|"
        r"info|biz|app|dev|link|click)\b[^\s]*", value, re.I)
    if len(links) > 3:
        return False, "روابط كثيرة في الإعلان"
    return True, ""


def split_amount(amount):
    # Restored/corrupt amounts (inf, negative, bool, giant) split
    # as zero or the deal cap, never crash or invent a share.
    if isinstance(amount, bool):
        amount = 0
    try:
        amount = int(amount)
    except (TypeError, ValueError, OverflowError):
        amount = 0
    amount = min(100000, max(0, amount))
    fee = amount * FEE_PERCENT // 100
    return {"amount": amount, "fee": fee,
            "owner_share": amount - fee}


def new_deal(channel_doc, channel_title, channel_owner, advertiser,
             ad_text, amount, days):
    ok, reason = ad_text_safe(ad_text)
    if not ok:
        raise ValueError(reason)
    amount = _strict_int(amount, "المبلغ خارج النطاق المسموح")
    days = _strict_int(days, "المدة خارج النطاق المسموح")
    advertiser = _strict_int(advertiser, "معرّف مستخدم غير صالح")
    channel_owner = _strict_int(channel_owner,
                                "معرّف مستخدم غير صالح")
    if amount < 10 or amount > 100000:
        raise ValueError("المبلغ خارج النطاق المسموح")
    if days < 1 or days > 30:
        raise ValueError("المدة خارج النطاق المسموح")
    if advertiser <= 0 or channel_owner <= 0:
        raise ValueError("معرّف مستخدم غير صالح")
    if advertiser == channel_owner:
        raise ValueError("لا تشتري إعلانًا في قناتك")
    deal = {
        "id": uuid.uuid4().hex, "channel_doc": channel_doc,
        "channel_title": _clean_title(channel_title),
        "channel_owner": channel_owner,
        "advertiser": advertiser, "ad_text": str(ad_text)[:2000],
        **split_amount(amount), "days": days,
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
    try:
        owner_id = _strict_int(owner_id, "ليس صاحب القناة")
    except ValueError:
        raise ValueError("ليس صاحب القناة") from None
    if owner_id != _safe_int(deal.get("channel_owner"), -2):
        raise ValueError("ليس صاحب القناة")
    # Only a real True approves: "false"/1/"yes" from a malformed
    # or forged payload must never approve a deal.
    approved = approve is True
    return transition(deal, "awaiting_payment" if approved
                      else "rejected_by_owner",
                      "approved" if approved else "rejected")


def mark_paid(deal, advertiser, amount, charge_id):
    """Idempotent: same charge never credits twice."""
    if not isinstance(charge_id, str) or not charge_id.strip() \
            or len(charge_id) > 200:
        raise ValueError("معرّف دفع فارغ")
    if deal.get("charge_id") == charge_id:
        return deal, False
    if deal["status"] != "awaiting_payment":
        raise ValueError("الصفقة ليست بانتظار الدفع")
    try:
        advertiser = _strict_int(advertiser, "الدافع ليس المعلن")
        amount = _strict_int(amount, "المبلغ لا يطابق الاتفاق")
    except ValueError as exc:
        raise ValueError(str(exc)) from None
    if advertiser != _safe_int(deal.get("advertiser"), -2):
        raise ValueError("الدافع ليس المعلن")
    if amount != _safe_int(deal.get("amount"), -2):
        raise ValueError("المبلغ لا يطابق الاتفاق")
    deal["charge_id"] = charge_id
    deal["paid_at"] = now_iso()
    return transition(deal, "paid_escrow", "stars held"), True


def mark_published(deal, message_id):
    if deal["status"] != "paid_escrow":
        raise ValueError("لا نشر قبل حجز الدفع")
    message_id = _strict_int(message_id, "معرّف رسالة غير صالح")
    if message_id <= 0:
        raise ValueError("معرّف رسالة غير صالح")
    deal["message_id"] = message_id
    deal["published_at"] = now_iso()
    days = min(30, max(1, _safe_int(deal.get("days"), 1)))
    deal["ends_at"] = (datetime.now(timezone.utc)
                       + timedelta(days=days)).isoformat()
    return transition(deal, "live", "published")


def verify_outcome(deal, still_visible, at=None):
    """Decide completion or proportional refund. Pure and testable."""
    if deal["status"] != "live":
        return deal, "noop"
    # Only a real True means visible: "false" must refund, never
    # credit the owner for an ad that is gone.
    still_visible = still_visible is True
    if at is not None and not isinstance(at, datetime):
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
    if ends <= published:
        # Corrupt restored window: never credit/refund on it.
        return deal, "noop"
    if not 10 <= _safe_int(deal.get("amount")) <= 100000:
        return deal, "noop"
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
        expected = split_amount(
            _safe_int(deal.get("amount")))["owner_share"]
        share = _safe_int(deal.get("owner_share"))
        # A restored share above the deal amount never credits
        # more than the agreed 90%.
        share = min(share, expected) if share > 0 else expected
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


# ------------------------------------------- ad-balance withdrawals
# The in-bot balance (ad_balances/{uid}.balance) had no withdrawal
# path at all: owners were told to ask support, with no hold, no
# record and nothing stopping a double payout.  This is the safe
# in-bot half only -- it does NOT pay anything externally:
#   request: atomically move amount balance -> held and create an
#            ad_withdrawals record (status "held"), idempotent on
#            a caller-supplied key, so a double-tap or a retry
#            after a crash returns the same record, never a
#            second deduction.
#   settle:  support/owner confirms the external payout (TON via
#            Fragment) was actually sent by hand; held is cleared
#            and the record closes as "settled" with who/when and
#            an optional external reference.
#   reject / expire: held returns to balance exactly once
#            ("returned"); an expired hold can no longer settle.
# Credits keep adding to .balance only, so existing credit paths
# and the balance display stay correct; held money is separate
# and cannot be spent or withdrawn twice.
import hashlib as _hashlib

WITHDRAW_MAX_STARS = 1000000
WITHDRAW_HOLD_TTL_HOURS = 24 * 7
_WITHDRAW_KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]{8,128}$")


def _withdraw_id(uid, idempotency_key):
    digest = _hashlib.sha256(
        f"ad_withdrawal\x00{uid}\x00{idempotency_key}".encode()
    ).hexdigest()
    return f"wd_{digest}"


def _clean_ref(value, limit=120):
    text = value if isinstance(value, str) else ""
    text = re.sub(r"[\x00-\x1f\x7f\u200b-\u200f\ufeff]+", " ", text)
    return " ".join(text.split())[:limit]


def ad_balance_view(doc):
    """(available, held) from a balance doc, junk-safe."""
    doc = doc if isinstance(doc, dict) else {}
    return (max(0, _safe_int(doc.get("balance"))),
            max(0, _safe_int(doc.get("held"))))


def _balance_doc(current, uid):
    doc = current.get(("ad_balances", str(uid)))
    doc = dict(doc) if isinstance(doc, dict) else {}
    doc.setdefault("id", str(uid))
    doc["balance"] = max(0, _safe_int(doc.get("balance")))
    doc["held"] = max(0, _safe_int(doc.get("held")))
    return doc


def _withdraw_history(record, status, actor, note=""):
    history = record.get("history")
    history = list(history) if isinstance(history, list) else []
    history.append({"status": status, "actor": actor,
                    "note": _clean_ref(note), "at": now_iso()})
    record["history"] = history[-20:]
    record["status"] = status
    record["updated_at"] = now_iso()
    return record


def request_ad_withdrawal(store, uid, amount, idempotency_key,
                          now=None, hold_hours=WITHDRAW_HOLD_TTL_HOURS):
    """Reserve a withdrawal hold.  Returns a result dict:
    {ok, reason, withdrawal, available, held}.  Business refusals
    (below minimum, insufficient) return ok=False; malformed input
    raises ValueError.  Same (uid, idempotency_key) always returns
    the original record without deducting again; reusing the key
    with a different amount is refused, never silently changed."""
    uid = _strict_int(uid, "معرّف مستخدم غير صالح")
    amount = _strict_int(amount, "مبلغ سحب غير صالح")
    if uid <= 0:
        raise ValueError("معرّف مستخدم غير صالح")
    if not isinstance(idempotency_key, str) \
            or not _WITHDRAW_KEY_RE.match(idempotency_key):
        raise ValueError("مفتاح منع تكرار غير صالح")
    hold_hours = _strict_int(hold_hours, "مدة حجز غير صالحة")
    if not 1 <= hold_hours <= 24 * 30:
        raise ValueError("مدة حجز غير صالحة")
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    wid = _withdraw_id(uid, idempotency_key)
    wkey = ("ad_withdrawals", wid)
    bkey = ("ad_balances", str(uid))

    def fn(current):
        existing = current.get(wkey)
        balance = _balance_doc(current, uid)
        if isinstance(existing, dict):
            if _safe_int(existing.get("user_id")) != uid:
                return {}, {"ok": False, "reason": "key_conflict",
                            "withdrawal": None,
                            "available": balance["balance"],
                            "held": balance["held"]}
            if _safe_int(existing.get("amount")) != amount:
                return {}, {"ok": False, "reason": "key_conflict",
                            "withdrawal": existing,
                            "available": balance["balance"],
                            "held": balance["held"]}
            return {}, {"ok": True, "reason": "duplicate",
                        "withdrawal": existing,
                        "available": balance["balance"],
                        "held": balance["held"]}
        if amount < WITHDRAW_MIN_STARS:
            return {}, {"ok": False, "reason": "below_minimum",
                        "withdrawal": None,
                        "available": balance["balance"],
                        "held": balance["held"]}
        if amount > WITHDRAW_MAX_STARS:
            return {}, {"ok": False, "reason": "above_maximum",
                        "withdrawal": None,
                        "available": balance["balance"],
                        "held": balance["held"]}
        if amount > balance["balance"]:
            return {}, {"ok": False, "reason": "insufficient",
                        "withdrawal": None,
                        "available": balance["balance"],
                        "held": balance["held"]}
        balance["balance"] -= amount
        balance["held"] += amount
        balance["updated_at"] = now_iso()
        record = {"id": wid, "user_id": uid, "amount": amount,
                  "status": "held", "history": [],
                  "created_at": now.isoformat(),
                  "expires_at": (now + timedelta(
                      hours=hold_hours)).isoformat()}
        _withdraw_history(record, "held", uid, "requested")
        return {bkey: balance, wkey: record}, {
            "ok": True, "reason": "", "withdrawal": record,
            "available": balance["balance"], "held": balance["held"]}

    return store.transact_docs([bkey, wkey], fn)


def _finish_withdrawal(store, withdrawal_id, actor, action,
                       external_ref="", note="", now=None):
    """Shared settle/return transition; exactly-once by status."""
    if not isinstance(withdrawal_id, str) \
            or not re.fullmatch(r"wd_[0-9a-f]{64}", withdrawal_id):
        raise ValueError("معرّف سحب غير صالح")
    actor = _strict_int(actor, "معرّف منفّذ غير صالح")
    # actor 0 = system expiry sweep only; settle/reject need a
    # real person (authorization itself is the caller's check).
    if actor < 0 or (actor == 0 and action != "expire"):
        raise ValueError("معرّف منفّذ غير صالح")
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    wkey = ("ad_withdrawals", withdrawal_id)
    # The balance key depends on the record's owner, read first;
    # the transaction re-checks ownership before moving money.
    record0 = store.get("ad_withdrawals", withdrawal_id)
    if not isinstance(record0, dict):
        return {"ok": False, "reason": "not_found",
                "withdrawal": None}
    uid = _safe_int(record0.get("user_id"))
    if uid <= 0:
        return {"ok": False, "reason": "corrupt",
                "withdrawal": record0}
    bkey = ("ad_balances", str(uid))

    def fn(current):
        record = current.get(wkey)
        if not isinstance(record, dict) \
                or _safe_int(record.get("user_id")) != uid:
            return {}, {"ok": False, "reason": "not_found",
                        "withdrawal": None}
        balance = _balance_doc(current, uid)
        if record.get("status") != "held":
            return {}, {"ok": False, "reason": "already_finished",
                        "withdrawal": record,
                        "available": balance["balance"],
                        "held": balance["held"]}
        amount = _safe_int(record.get("amount"))
        if amount <= 0 or amount > balance["held"]:
            # Held total does not cover this record: refuse to
            # invent or double-return money; needs owner review.
            return {}, {"ok": False, "reason": "held_mismatch",
                        "withdrawal": record,
                        "available": balance["balance"],
                        "held": balance["held"]}
        try:
            expires = datetime.fromisoformat(
                str(record.get("expires_at")))
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            expires = None
        expired = expires is not None and now > expires
        record = dict(record)
        if action == "settle":
            if expired:
                return {}, {"ok": False, "reason": "expired",
                            "withdrawal": record,
                            "available": balance["balance"],
                            "held": balance["held"]}
            balance["held"] -= amount
            record["settled_by"] = actor
            record["settled_at"] = now.isoformat()
            record["external_ref"] = _clean_ref(external_ref)
            _withdraw_history(record, "settled", actor, note)
        elif action == "expire":
            if not expired:
                return {}, {"ok": False, "reason": "not_expired",
                            "withdrawal": record,
                            "available": balance["balance"],
                            "held": balance["held"]}
            balance["held"] -= amount
            balance["balance"] += amount
            _withdraw_history(record, "returned", actor,
                              note or "hold expired")
        else:  # reject / cancel: money returns to available
            balance["held"] -= amount
            balance["balance"] += amount
            _withdraw_history(record, "returned", actor, note)
        balance["updated_at"] = now_iso()
        return {bkey: balance, wkey: record}, {
            "ok": True, "reason": "", "withdrawal": record,
            "available": balance["balance"], "held": balance["held"]}

    return store.transact_docs([bkey, wkey], fn)


def settle_ad_withdrawal(store, withdrawal_id, actor,
                         external_ref="", note="", now=None):
    """Confirm the external payout was sent by hand.  This never
    sends money itself; it only closes the hold as settled."""
    return _finish_withdrawal(store, withdrawal_id, actor, "settle",
                              external_ref, note, now)


def reject_ad_withdrawal(store, withdrawal_id, actor, note="",
                         now=None):
    """Cancel/reject a held withdrawal; amount returns to balance."""
    return _finish_withdrawal(store, withdrawal_id, actor, "reject",
                              "", note, now)


def release_expired_ad_withdrawal(store, withdrawal_id, actor=0,
                                  now=None):
    """Return an expired hold to balance (lazy expiry sweep)."""
    return _finish_withdrawal(
        store, withdrawal_id, actor, "expire",
        "", "hold expired", now)


def list_ad_withdrawals(store, uid, limit=20):
    """This user's withdrawal records only, newest first."""
    uid = _strict_int(uid, "معرّف مستخدم غير صالح")
    if uid <= 0:
        raise ValueError("معرّف مستخدم غير صالح")
    limit = max(1, min(200, _safe_int(limit, 20) or 20))
    if hasattr(store, "list_where"):
        rows = store.list_where("ad_withdrawals", "user_id", uid)
    else:
        rows = [d for d in store.list("ad_withdrawals")
                if isinstance(d, dict)
                and _safe_int(d.get("user_id")) == uid]
    rows = [d for d in rows if isinstance(d, dict)]
    rows.sort(key=lambda d: str(d.get("created_at") or ""),
              reverse=True)
    return rows[:limit]
