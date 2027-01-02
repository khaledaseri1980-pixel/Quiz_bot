"""Limit-overflow behaviour (Khaled, 2027-01-01).

When a request is bigger than what the user's limit allows right
now, the bot must never silently run part of it, never charge for
what did not run, and never throw the user's work away.  It shows
how much can run now and how much would wait, and lets the user
choose: run the possible part now and keep the rest in a waiting
queue (executed when the limit renews, a pack is bought, or the
plan is upgraded), or cancel.  Existing scheduled posts keep
publishing; hitting a limit never deletes them.

This module is pure logic + bilingual copy so the four literal
cases can be simulated in tests:

1. 15 photos sent, scheduled-post limit 10.
2. Captions asked for 15 photos, written-command balance 10.
3. 25 written commands asked, balance 20.
4. Balance finished mid-week.
"""
from __future__ import annotations

from datetime import datetime, timedelta


def split_amount(requested: int, available: int) -> tuple[int, int]:
    """(can_run_now, must_wait).  Never negative, never over."""
    def _safe(value):
        # Restored/corrupt values: bool is not a count, inf is a
        # large finite cap, giant ints never reach the display or
        # the waiting queue unbounded.
        if isinstance(value, bool):
            return 0
        if isinstance(value, float):
            if value != value or value == float("-inf"):
                return 0
            if value == float("inf"):
                return 1_000_000
        try:
            return max(0, min(1_000_000, int(value)))
        except (TypeError, ValueError, OverflowError):
            return 0
    requested, available = _safe(requested), _safe(available)
    now = min(requested, available)
    return now, requested - now


def next_daily_reset(now_local: datetime) -> datetime:
    """Next local midnight: when the daily written-command cap resets."""
    return (now_local + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0)


def next_monthly_reset(now_local: datetime) -> datetime:
    """First local midnight of next month: monthly balance reset."""
    if now_local.month == 12:
        return now_local.replace(
            year=now_local.year + 1, month=1, day=1,
            hour=0, minute=0, second=0, microsecond=0)
    return now_local.replace(
        month=now_local.month + 1, day=1,
        hour=0, minute=0, second=0, microsecond=0)


def _en(lang: str) -> bool:
    return str(lang or "").lower().startswith("en")


def overflow_text(kind: str, requested: int, available: int,
                  lang: str = "ar", reset_label: str = "") -> str:
    """Choice screen copy: how much runs now, how much waits.

    kind: "posts" (scheduled-post capacity), "captions" (photo
    captions) or "requests" (written commands).
    """
    now, waiting = split_amount(requested, available)
    # Display only sanitised numbers: restored/corrupt values must
    # not be echoed raw (negative, text, or a giant int).
    requested = now + waiting
    available = split_amount(available, available)[0]
    if _en(lang):
        what = {"posts": "scheduled posts",
                "captions": "photo captions",
                "requests": "written commands"}.get(kind, "items")
        lines = [
            f"You asked for {requested} {what}, and your limit "
            f"right now allows {available}.",
            "",
            f"Can run now: {now}",
            f"Would wait: {waiting}",
            "",
            "Nothing has run yet and nothing was charged. "
            "Choose: run the possible part now and keep the rest "
            "in a waiting queue that runs when your limit renews, "
            "you buy a pack, or you upgrade — or cancel.",
        ]
        if reset_label:
            lines += ["", f"Your limit renews: {reset_label}."]
        lines += ["", "Your already scheduled posts keep "
                      "publishing; hitting the limit never "
                      "deletes them.",
                  "",
                  "Your request needs more than your remaining "
                  "balance. You can run what fits now and let "
                  "the rest wait, or get extra requests free by "
                  "inviting a friend: 20 requests for you and 20 "
                  "for them after their first real use. Or "
                  "continue with the buttons."]
        return "\n".join(lines)
    what = {"posts": "منشور مجدول",
            "captions": "وصف صورة",
            "requests": "أمر كتابي"}.get(kind, "عنصر")
    lines = [
        f"طلبت {requested} {what}، وحدك الحين يسمح بـ{available}.",
        "",
        f"يقدر يتنفذ الآن: {now}",
        f"بينتظر: {waiting}",
        "",
        "ما تنفذ شيء بعد ولا انخصم شيء. اختر: تنفيذ الممكن الآن "
        "وحفظ الباقي في قائمة انتظار تنفذ عند تجدد حدك أو شراء "
        "باقة أو ترقية خطتك، أو إلغاء.",
    ]
    if reset_label:
        lines += ["", f"يتجدد حدك: {reset_label}."]
    lines += ["", "مجدولاتك القائمة تبقى تنشر، وبلوغ الحد ما "
                  "يحذفها أبدًا.",
              "",
              "طلبك يحتاج أكثر من باقي رصيدك. تقدر تنفذ الممكن "
              "الحين وينتظر الباقي، أو تحصل على طلبات إضافية "
              "مجانًا بدعوة صديق: 20 طلبًا لك و20 له بعد أول "
              "استخدام حقيقي. أو أكمل من الأزرار."]
    return "\n".join(lines)


def exhausted_text(lang: str = "ar", daily_reset_label: str = "",
                   monthly_reset_label: str = "",
                   daily_left: bool = True) -> str:
    """Balance finished (e.g. mid-week): exact reset, what stays
    free, and the pack/upgrade path.  Buttons are added by bot.py.
    """
    if _en(lang):
        lines = ["Your written-command balance is finished."]
        if daily_reset_label and not daily_left:
            lines += ["", f"Today's limit resets: "
                          f"{daily_reset_label} (your time)."]
        if monthly_reset_label:
            lines += ["", f"This month's balance renews: "
                          f"{monthly_reset_label} (your time)."]
        lines += [
            "",
            "What keeps working for free: all buttons, manual "
            "scheduling within its limit, your scheduled posts "
            "keep publishing, statistics you recorded, and "
            "protection you enabled.",
            "",
            "You have used up this month's requests, but you "
            "can get extra requests free: invite a friend "
            "with your personal link, and once they actually "
            "start using the bot, you each get 20 free "
            "requests and 15 extra permanent scheduled-post "
            "slots. Or continue with the buttons — manual "
            "scheduling and your scheduled posts keep working "
            "as usual. Nothing was charged for the request "
            "that did not run.",
        ]
        return "\n".join(lines)
    lines = ["خلص رصيد أوامرك الكتابية."]
    if daily_reset_label and not daily_left:
        lines += ["", f"حد اليوم يتجدد: {daily_reset_label} "
                      "بتوقيتك."]
    if monthly_reset_label:
        lines += ["", f"رصيد الشهر يتجدد: {monthly_reset_label} "
                      "بتوقيتك."]
    lines += [
        "",
        "اللي يبقى يعمل مجانًا: كل الأزرار، والجدولة اليدوية "
        "ضمن حدها، ومجدولاتك تبقى تنشر، وإحصائياتك المسجلة، "
        "والحماية اللي فعلتها.",
        "",
        "خلصت طلباتك لهذا الشهر، لكن تقدر تحصل على طلبات "
        "إضافية مجانًا: ادعُ صديقًا من رابطك الخاص، وإذا بدأ "
        "يستخدم البوت فعلًا، يأخذ كل واحد منكم 20 طلبًا "
        "مجانيًا و15 سعة جدولة إضافية دائمة. أو أكمل من "
        "الأزرار، فالجدولة اليدوية ومنشوراتك المجدولة تشتغل "
        "عادي. وما انخصم شيء عن الطلب اللي ما تنفذ.",
    ]
    return "\n".join(lines)


def queue_doc(user_id: int, kind: str, payload: dict,
              created_at: str, doc_id: str) -> dict:
    """One waiting-queue entry.  payload carries everything needed
    to execute later without asking the user again.  Secret-shaped
    keys are stripped at any depth before it is stored."""
    _secret = ("token", "secret", "password", "api_key", "apikey",
               "session", "cookie", "bearer", "authorization")
    def _clean(value):
        if isinstance(value, dict):
            return {k: _clean(v) for k, v in value.items()
                    if not any(s in str(k).lower() for s in _secret)}
        if isinstance(value, list):
            return [_clean(v) for v in value]
        return value
    return {"id": doc_id, "user_id": user_id, "kind": kind,
            "payload": _clean(payload) if isinstance(payload, dict)
            else {}, "status": "waiting",
            "created_at": created_at}
