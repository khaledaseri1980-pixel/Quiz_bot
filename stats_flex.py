"""Flexible statistics by words (Khaled 2027-01-01, all ten).

Pure parsing/logic for: manual views (channel, last post, a named
post), correcting/deleting a record, comparing two weeks, a
low-views alert threshold, choosing visible sections, brief/full/
one-section formats, export, other manual numbers (sales, orders,
ad revenue), a subscriber/views goal, and a weekly record-views
reminder. Telegram never gives views to bots: every number here is
recorded by the user and labelled as such in the UI.
"""
from __future__ import annotations

import re
from datetime import timedelta

_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹",
                           "01234567890123456789")

SECTIONS = ("subscribers", "publishing", "activity", "engagement",
            "views", "manual", "goal")
SECTION_WORDS = {
    "subscribers": ("المشتركين", "المشتركون", "subscribers"),
    "publishing": ("النشر", "المنشورات", "publishing", "posts"),
    "activity": ("النشاط", "activity"),
    "engagement": ("التفاعل", "التعليقات", "engagement",
                   "reactions"),
    "views": ("المشاهدات", "views"),
    "manual": ("أرقامي", "ارقامي", "المبيعات", "manual numbers"),
    "goal": ("الهدف", "goal"),
}

KNOWN_METRICS = ("مبيعات", "طلبات", "إيراد إعلانات", "ايراد اعلانات",
                 "إيراد", "ايراد", "أرباح", "ارباح", "دخل",
                 "sales", "orders", "ad revenue", "revenue",
                 "profit", "income")


def _norm(text: str) -> str:
    return (text or "").translate(_AR_DIGITS).strip()


MAX_MANUAL_NUMBER = 10 ** 12


def parse_number(text: str):
    """First number in text, honouring 5k / 5 ألف / 2 مليون.

    Dates are not counts («مشاهدات يوم 2027-01-01 وصلت 5000» is
    5000, not 2027), a leading minus is never flipped positive
    («-500» is refused, not recorded as 500), and giant digit
    strings are capped instead of overflowing float."""
    t = _norm(text).replace(",", "").replace("٬", "")
    t = re.sub(r"\d{4}-\d{1,2}-\d{1,2}", " ", t)
    t = re.sub(r"\d{1,2}/\d{1,2}/\d{2,4}", " ", t)
    m = re.search(r"(\d+(?:\.\d+)?)\s*(k|m|ألف|الف|آلاف|مليون)?\b",
                  t, re.IGNORECASE)
    if not m:
        return None
    before = t[:m.start()].rstrip()
    if before.endswith(("-", "−")) and (
            len(before) == 1 or before[-2] in " \t:：("):
        return None
    digits = m.group(1).split(".")[0].lstrip("0")
    if len(digits) > 15:
        return MAX_MANUAL_NUMBER
    value = float(m.group(1))
    suffix = (m.group(2) or "").lower()
    if suffix in ("k", "ألف", "الف", "آلاف"):
        value *= 1000
    elif suffix in ("m", "مليون"):
        value *= 1_000_000
    return min(MAX_MANUAL_NUMBER, int(round(value)))


def _has(text, *words):
    low = _norm(text).lower()
    return any(w in low for w in words)


def parse_views_request(text: str):
    """«مشاهدات قناتي 5000» / «مشاهدات آخر منشور 300» /
    «مشاهدات منشور المحرك 300» / English equivalents.
    Returns {kind: channel|post|named, label, value} or None."""
    t = _norm(text)
    low = t.lower()
    if not _has(t, "مشاهدات", "مشاهده", "views", "view count"):
        return None
    if _has(t, "قارن", "مقارنة", "compare", "صحح", "عدّل", "عدل",
            "احذف", "امسح", "correct", "delete", "نبهني", "تنبيه",
            "alert", "هدفي", "goal"):
        return None
    value = parse_number(t)
    if value is None:
        return None
    # Named post: مشاهدات منشور <label> <number>
    m = re.search(r"مشاهدات\s+منشور\s+(.+?)\s+\d", t)
    if m and not _has(m.group(1), "آخر", "اخر"):
        return {"kind": "named", "label": m.group(1).strip(),
                "value": value}
    m = re.search(r"(?:views?\s+(?:of\s+)?post|post)\s+(.+?)\s+"
                  r"(?:views?\s+)?\d", low)
    if m and "last" not in m.group(1) and "channel" not in low:
        return {"kind": "named", "label": m.group(1).strip(),
                "value": value}
    if _has(t, "آخر منشور", "اخر منشور", "last post",
            "latest post"):
        return {"kind": "post", "label": "", "value": value}
    return {"kind": "channel", "label": "", "value": value}


def parse_correction(text: str):
    """«صحح مشاهدات أمس إلى 450» / «احذف آخر تسجيل مشاهدات».
    Returns {action: correct|delete, when: yesterday|today|last,
    value} or None. Preview+confirmation happen in the bot."""
    t = _norm(text)
    if not _has(t, "مشاهدات", "views"):
        return None
    when = ("yesterday" if _has(t, "أمس", "امس", "yesterday")
            else "today" if _has(t, "اليوم", "today") else "last")
    negated_delete = bool(re.search(
        r"(?:لا|مو|ما|ليس|not|don'?t|never)\s+"
        r"(?:احذف|امسح|delete|remove)", t, re.IGNORECASE))
    if _has(t, "احذف", "امسح", "delete", "remove") \
            and not negated_delete:
        return {"action": "delete", "when": when, "value": None}
    if _has(t, "صحح", "عدّل", "عدل", "غيّر", "غير", "correct",
            "fix", "change"):
        value = parse_number(t)
        if value is not None:
            return {"action": "correct", "when": when,
                    "value": value}
    return None


def parse_compare(text: str) -> bool:
    return (_has(text, "مشاهدات", "views")
            and _has(text, "قارن", "مقارنة", "compare")
            and _has(text, "أسبوع", "اسبوع", "week"))


def parse_threshold(text: str):
    """«نبهني إذا نزلت المشاهدات عن 1000» -> 1000; stop -> 0."""
    t = _norm(text)
    if not _has(t, "مشاهدات", "views"):
        return None
    if _has(t, "أوقف تنبيه", "اوقف تنبيه", "إيقاف تنبيه",
            "stop alert", "disable alert"):
        return 0
    if _has(t, "نبهني", "تنبيه", "alert") and _has(
            t, "نزلت", "تنزل", "أقل", "اقل", "below", "drop",
            "under"):
        value = parse_number(t)
        return value if value else None
    return None


def parse_goal(text: str):
    """«هدفي 1000 مشترك» / «هدفي مشاهدات 10000» / English."""
    t = _norm(text)
    if not _has(t, "هدفي", "هدف", "my goal", "goal"):
        return None
    t = re.sub(r"(?:مو|ليس|لا|not|never)\s+\d[\d.,]*\s*"
               r"(?:ألف|الف|آلاف|مليون|k|m)?\b", " ", t,
               flags=re.IGNORECASE)
    value = parse_number(t)
    if not value:
        return None
    metric = ("views" if _has(t, "مشاهدات", "views")
              else "subscribers")
    return {"metric": metric, "target": value}


def parse_manual_metric(text: str):
    """«سجل مبيعات 20» / «سجل إيراد إعلانات 500» / «طلباتي 15» /
    'record sales 20'. Returns {name, value} or None."""
    t = _norm(text)
    low = t.lower()
    if _has(t, "مشاهدات", "views", "هدفي", "goal", "نبهني",
            "alert"):
        return None
    value = parse_number(t)
    if value is None:
        return None
    for name in KNOWN_METRICS:
        if name in low:
            return {"name": name, "value": value}
    m = re.search(r"(?:سجل|تسجيل|record)\s+(.+?)\s+\d", t,
                  re.IGNORECASE)
    if m:
        name = m.group(1).strip(" :")
        if name and len(name) <= 40:
            return {"name": name, "value": value}
    return None


def parse_stats_format(text: str):
    """«هاتها مختصرة» brief / «هاتها كاملة» full /
    «هات المشتركين بس» one section. Returns dict or None."""
    t = _norm(text)
    low = t.lower()
    stats_context = _has(t, "هاتها", "إحصائيات", "احصائيات",
                         "stats", "statistics")
    if stats_context and _has(t, "مختصرة", "مختصر", "brief",
                              "short version"):
        return {"mode": "brief"}
    if _has(t, "كاملة", "كامل", "full", "complete"):
        if _has(t, "إحصائيات", "احصائيات", "هاتها", "هات",
                "stats", "statistics"):
            return {"mode": "full"}
    if _has(t, "هات", "اعرض", "show") and _has(
            t, "بس", "فقط", "only"):
        for section, words in SECTION_WORDS.items():
            if any(w in low for w in words):
                return {"mode": "section", "section": section}
    return None


def parse_section_toggle(text: str):
    """«اخف التفاعل» / «أظهر المشاهدات» -> {section, visible}."""
    t = _norm(text)
    low = t.lower()
    hide = _has(t, "اخف", "أخف", "إخفاء", "hide")
    show = _has(t, "اظهر", "أظهر", "إظهار", "show")
    if re.search(r"(?:لا|مو|ما|ليس|not|don'?t|never)\s+"
                 r"(?:اظهر|أظهر|إظهار|show)", t, re.IGNORECASE):
        show, hide = False, True
    elif re.search(r"(?:لا|مو|ما|ليس|not|don'?t|never)\s+"
                   r"(?:اخف|أخف|إخفاء|hide)", t, re.IGNORECASE):
        hide, show = False, True
    if not (hide or show):
        return None
    if _has(t, "إحصائيات", "احصائيات", "statistics", "stats") \
            and not any(w in low for words in SECTION_WORDS.values()
                        for w in words):
        return None
    for section, words in SECTION_WORDS.items():
        if any(w in low for w in words):
            return {"section": section, "visible": bool(show)}
    return None


def parse_export(text: str) -> bool:
    return (_has(text, "صدر", "صدّر", "تصدير", "export")
            and _has(text, "إحصائيات", "احصائيات", "مشاهدات",
                     "stats", "statistics", "views"))


def parse_reminder_toggle(text: str):
    """Weekly record-views reminder on/off. True/False/None."""
    t = _norm(text)
    if not _has(t, "مشاهدات", "views"):
        return None
    if _has(t, "أوقف تذكير", "اوقف تذكير", "إيقاف تذكير",
            "stop reminder"):
        return False
    if _has(t, "ذكرني", "تذكير", "remind") and _has(
            t, "أسبوع", "اسبوع", "weekly", "كل أسبوع", "every week"):
        return True
    return None


def compare_weeks(views_log, now):
    """This week vs last week from manual records.
    Channel views are snapshots: latest value in each window.
    Post views are per-post: summed in each window.
    Returns dict with None where data is insufficient."""
    def parse_at(entry):
        from datetime import datetime, timezone
        try:
            at = datetime.fromisoformat(
                str(entry.get("at")).replace("Z", "+00:00"))
        except (TypeError, ValueError, AttributeError):
            return None
        # Restored naive stamps are read as UTC, never crash.
        return at if at.tzinfo else at.replace(tzinfo=timezone.utc)

    def safe_value(entry):
        try:
            return max(0, int(float(entry.get("value"))))
        except (TypeError, ValueError, OverflowError,
                AttributeError):
            return None

    week = timedelta(days=7)
    result = {}
    log = [e for e in (views_log or []) if isinstance(e, dict)]
    for kind in ("channel", "post"):
        entries = sorted(
            (parse_at(e), safe_value(e)) for e in log
            if (e.get("kind") == kind
                or (kind == "post" and e.get("kind") == "named"))
            and parse_at(e) is not None
            and safe_value(e) is not None)
        this = [v for at, v in entries if now - week < at <= now]
        last = [v for at, v in entries
                if now - 2 * week < at <= now - week]
        if kind == "channel":
            this_v = this[-1] if this else None
            last_v = last[-1] if last else None
        else:
            this_v = sum(this) if this else None
            last_v = sum(last) if last else None
        delta = (this_v - last_v
                 if this_v is not None and last_v is not None
                 else None)
        result[kind] = {"this": this_v, "last": last_v,
                        "delta": delta}
    return result


def goal_progress(goal, subscribers, latest_views):
    if not isinstance(goal, dict):
        return None
    try:
        target = int(float(goal.get("target")))
    except (TypeError, ValueError, OverflowError):
        return None
    if target <= 0:
        return None
    raw = (latest_views if goal.get("metric") == "views"
           else subscribers)
    try:
        current = max(0, int(float(raw))) if raw is not None else None
    except (TypeError, ValueError, OverflowError):
        current = None
    if current is None:
        return {"current": None, "target": target,
                "percent": None, "remaining": None}
    return {"current": current, "target": target,
            "percent": min(100, round(current * 100 / target)),
            "remaining": max(0, target - current)}
