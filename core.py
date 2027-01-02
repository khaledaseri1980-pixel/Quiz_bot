"""Pure logic for the Telegram channel automation bot.

Stdlib only so it can be unit-tested / simulated without Telegram or
Firebase installed. bot.py and store.py build on top of this.
"""
from __future__ import annotations

import csv
import functools
import gzip
import hashlib
import io
import json
import hmac
import ipaddress
import os
import random
import re
import uuid
from urllib.parse import urlparse
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

DEFAULT_TZ = "Asia/Riyadh"

# Bot ranks (Jabal-inspired, Khaled 2027-01-01). One channel is ONE
# record: the first adder is its owner in the bot; later adders join
# as staff with a rank the owner approves. Ranks, strongest first:
# owner (المالك) > admin (مسؤول البوت) > manager
# (نائب النشر) > supervisor (حارس النقاش) > editor (ناشر) >
# vip (مساعد) > viewer (متابع). Names are this bot's own
# (Khaled 2027-01-01: not Jabal's rank names).
ROLES = ("owner", "admin", "manager", "supervisor", "editor",
         "vip", "viewer")
# action -> minimum role rank allowed
_ROLE_RANK = {"viewer": 0, "vip": 1, "editor": 2, "supervisor": 3,
              "manager": 4, "admin": 5, "owner": 6}
_ACTION_MIN = {
    "view": "viewer",
    "schedule": "vip",
    "schedule_post": "vip",
    "publish_now": "vip",
    "manage_media": "editor",
    "manage_templates": "editor",
    "manage_channels": "manager",
    "manage_roles": "owner",
    "backup": "owner",
    "restore": "owner",
    "delete_post": "editor",
    "moderate": "supervisor",
    "manage_rules": "supervisor",
    "control_group": "manager",
    "manage_blacklist": "manager",
}


def role_can(role: str | None, action: str) -> bool:
    if role not in _ROLE_RANK:
        return False
    if role in ("owner", "admin"):
        return True  # owner/admin: every feature, no plan limits
    need = _ACTION_MIN.get(action, "owner")
    return _ROLE_RANK[role] >= _ROLE_RANK[need]


def new_id(prefix: str = "") -> str:
    return f"{prefix}{uuid.uuid4().hex[:16]}"


def safe_int(value, default: int = 0) -> int:
    """int() that never raises on stored/restored junk (sim 12:58)."""
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def safe_bool(value, default: bool = False) -> bool:
    """Bool from stored junk: the string 'false' is False, not True."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("true", "1", "yes", "on", "نعم"):
            return True
        if v in ("false", "0", "no", "off", "", "لا"):
            return False
    return default


def safe_float(value, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if out == out and out not in (float("inf"), float("-inf")) else default


def tz(name: str = DEFAULT_TZ) -> ZoneInfo:
    try:
        return ZoneInfo(name or DEFAULT_TZ)
    except Exception:
        return ZoneInfo(DEFAULT_TZ)


def now_tz(name: str = DEFAULT_TZ) -> datetime:
    return datetime.now(tz(name))


def parse_time_of_day(text: str) -> tuple[int, int]:
    """'20:00' / '8 مساء' / '8 بليل' / '8pm' / '٩:٤٠ صباحا'.

    «بكره 8 بليل» is 20:00, never 08:00 (sim1000): بليل/الليل/
    العشاء/المغرب/العصر/الظهر/evening/night are evening markers,
    الصبح/الفجر/morning are morning markers."""
    s = (text or "").strip()
    s = s.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
    low = s.lower()
    pm = any(w in low for w in (
        "مساء", "بليل", "بالليل", "ليلا", "ليلًا", "الليل", "العشاء",
        "العشا", "المغرب", "العصر", "الظهر", "ظهرا", "evening",
        "night", "pm", "م."))
    am = any(w in low for w in (
        "صباح", "الصبح", "صبحا", "الفجر", "فجرا", "morning", "am",
        "ص."))
    m = re.search(r"(?<!\d)(\d{1,2})(?!\d)(?:[:.](\d{1,2}))?", s)
    if not m:
        raise ValueError("وقت غير مفهوم، مثال: 20:00 أو 8 مساء")
    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    if not m.group(2):
        frac = re.match(r"\s*(?:و\s*(نص|نصف|ربع)|إلا\s*(نص|نصف|ربع))"
                        r"(?!\w)", s[m.end():])
        if frac:
            part = 15 if (frac.group(1) or frac.group(2)) == "ربع" \
                else 30
            if frac.group(2):
                hour, minute = hour - 1, 60 - part
            else:
                minute = part
    if pm and hour < 12:
        hour += 12
    if am and not pm and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("وقت خارج النطاق")
    return hour, minute


# A named period with no clock («بكرة المغرب», «tomorrow evening»)
# gets this fixed local time; a stated clock always wins above.
_PERIOD_TIMES = (
    (("بعد الفجر", "الفجر", "dawn"), (5, 30)),
    (("الصبح", "الصباح", "صباحا", "صباحًا", "morning"), (9, 0)),
    (("الظهر", "ظهرا", "noon"), (13, 0)),
    (("العصر", "عصرا", "afternoon"), (16, 0)),
    (("بعد المغرب", "المغرب"), (19, 0)),
    (("بعد العشاء", "العشاء", "العشا"), (21, 0)),
    (("آخر الليل", "اخر الليل"), (23, 0)),
    (("نص الليل", "منتصف الليل", "midnight"), (0, 0)),
    (("الليلة", "الليله", "بليل", "بالليل", "الليل", "tonight",
      "night"), (21, 0)),
    (("مساء", "evening"), (19, 0)),
)


def _period_time(text: str) -> tuple[int, int] | None:
    low = (text or "").strip().lower()
    for words, when in _PERIOD_TIMES:
        if any(w in low for w in words):
            return when
    return None


# ------------------------------------------------- durations by words
# «بعد 30 ثانية» / «كل دقيقتين» / «كرره ٣ مرات كل ساعتين»: a duration
# phrase in Arabic (digits, Arabic-Indic digits, or number words) or
# English. The scheduler ticks every 30 seconds, so 30s is also the
# anti-spam floor for a first publish and for any repeat interval:
# asking for less is adjusted up and the confirmation says so.
MIN_INTERVAL_SECONDS = 30
MAX_REPEATS = 100

_AR_NUMBERS = {
    "واحد": 1, "واحدة": 1, "وحدة": 1, "اثنين": 2, "اثنتين": 2,
    "ثلاث": 3, "ثلاثة": 3, "أربع": 4, "اربعة": 4, "أربعة": 4,
    "خمس": 5, "خمسة": 5, "ست": 6, "ستة": 6, "سبع": 7, "سبعة": 7,
    "ثمان": 8, "ثمانية": 8, "تسع": 9, "تسعة": 9, "عشر": 10,
    "عشرة": 10, "عشرين": 20, "ثلاثين": 30, "أربعين": 40,
    "اربعين": 40, "خمسين": 50, "ستين": 60,
}
_UNIT_SECONDS = {
    "ثانية": 1, "ثانيه": 1, "ثواني": 1, "ثوانٍ": 1, "ثوان": 1, "second": 1,
    "seconds": 1, "sec": 1, "secs": 1,
    "دقيقة": 60, "دقيقه": 60, "دقائق": 60, "دقايق": 60, "minute": 60,
    "minutes": 60, "min": 60, "mins": 60,
    "ساعة": 3600, "ساعه": 3600, "ساعات": 3600, "hour": 3600, "hours": 3600,
    "يوم": 86400, "أيام": 86400, "ايام": 86400, "day": 86400,
    "days": 86400,
    "أسبوع": 604800, "اسبوع": 604800, "أسابيع": 604800,
    "week": 604800, "weeks": 604800,
    # «بعد شهر» / «after a month» (sim1000): a month is 30 days
    # for scheduling/recurrence, a year 365.
    "شهر": 2592000, "شهور": 2592000, "أشهر": 2592000,
    "اشهر": 2592000, "month": 2592000, "months": 2592000,
    "سنة": 31536000, "سنوات": 31536000, "year": 31536000,
    "years": 31536000,
}
_DUAL_SECONDS = {
    "ثانيتين": 2, "دقيقتين": 120, "ساعتين": 7200,
    "يومين": 172800, "أسبوعين": 1209600, "اسبوعين": 1209600,
    "شهرين": 5184000, "سنتين": 63072000,
}
_DURATION_RE = re.compile(
    r"(?P<num>\d+|an?|" + "|".join(sorted(_AR_NUMBERS, key=len, reverse=True))
    + r")?\s*(?P<unit>" + "|".join(
        sorted(_UNIT_SECONDS, key=len, reverse=True)) + r")\b"
    r"|(?P<dual>" + "|".join(_DUAL_SECONDS) + r")\b"
    r"|(?P<half>نصف|نص|ربع)\s+(?P<halfunit>ساعة|دقيقة)\b")


def _norm_digits(text: str) -> str:
    return (text or "").translate(
        str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))


def parse_duration_seconds(text: str) -> int | None:
    """First duration phrase in text -> seconds, or None.

    «دقيقتين» 120, «30 ثانية» 30, «ثلاث ساعات» 10800, «ساعة» 3600,
    «نصف ساعة» 1800. A bare unit means one of it."""
    s = _norm_digits(text or "").lower()
    m = _DURATION_RE.search(s)
    if not m:
        return None
    if m.group("half"):
        base = _UNIT_SECONDS[m.group("halfunit")]
        return base // 4 if m.group("half") == "ربع" else base // 2
    if m.group("dual"):
        total = _DUAL_SECONDS[m.group("dual")]
        unit = total // 2
    else:
        raw = m.group("num")
        if raw is None or raw in ("a", "an"):
            count = 1
        elif raw.isdigit():
            if len(raw) > 6:
                return None  # never int() an attacker-sized string
            count = int(raw)
        else:
            count = _AR_NUMBERS.get(raw, 1)
        if count <= 0 or count > 100000:
            return None
        unit = _UNIT_SECONDS[m.group("unit")]
        total = count * unit
    # «ساعة ونص» / «كل ساعة ونص» / «3 ساعات وربع» / «ساعة إلا ربع»:
    # the fraction is part of the duration, never dropped.
    frac = re.match(r"\s*(?:و\s*(نص|نصف|ربع)|إلا\s*(نص|نصف|ربع))"
                    r"(?!\w)", s[m.end():])
    if frac:
        part = unit // (4 if (frac.group(1) or frac.group(2)) == "ربع"
                        else 2)
        total += -part if frac.group(2) else part
    return total if total > 0 else None


def duration_text(seconds: int) -> str:
    """Human Arabic duration for confirmations: «دقيقتين» style."""
    seconds = max(0, int(seconds))
    for size, one, two, few, many in (
            (604800, "أسبوع", "أسبوعين", "أسابيع", "أسبوعًا"),
            (86400, "يوم", "يومين", "أيام", "يومًا"),
            (3600, "ساعة", "ساعتين", "ساعات", "ساعة"),
            (60, "دقيقة", "دقيقتين", "دقائق", "دقيقة"),
            (1, "ثانية", "ثانيتين", "ثوانٍ", "ثانية")):
        if seconds >= size and seconds % size == 0:
            n = seconds // size
            if n == 1:
                return one
            if n == 2:
                return two
            return f"{n} {few if n <= 10 else many}"
    return f"{seconds} ثانية"


def parse_when(text: str, tz_name: str = DEFAULT_TZ,
               base: datetime | None = None) -> datetime:
    """Parse a scheduling time.

    Accepts: 'الآن'/'now', '+2h'/'+30m'/'+1d', 'اليوم 20:00',
    'بكرة 9:40' / 'غدا 09:40', '2027-01-05 20:00', '05/01/2027 20:00',
    or a bare '20:00' meaning today (tomorrow if already past).
    """
    s = (text or "").strip()
    s_norm = s.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
    zone = tz(tz_name)
    base = base.astimezone(zone) if base else datetime.now(zone)
    low = s_norm.lower()
    if low in ("الآن", "الان", "now", "فوري", "مباشرة"):
        return base
    m = re.fullmatch(r"\+(\d+)\s*([smhd])", low)
    if m:
        if len(m.group(1)) > 6:
            raise ValueError("وقت بعيد جدًا، أقصى إزاحة سنة")
        n, unit = int(m.group(1)), m.group(2)
        delta = {"s": timedelta(seconds=n),
                 "m": timedelta(minutes=n), "h": timedelta(hours=n),
                 "d": timedelta(days=n)}[unit]
        if delta > timedelta(days=366):
            raise ValueError("وقت بعيد جدًا، أقصى إزاحة سنة")
        return base + max(delta, timedelta(
            seconds=MIN_INTERVAL_SECONDS))
    # «بعد 30 ثانية» / «بعد ساعة ونص» / «بعد شهر» / «after a month»
    # anywhere in the typed time («انشر بعد دقيقتين»), and a bare
    # duration («ساعة ونص») in a time field: relative, floored at
    # the scheduler tick so a 5-second ask lands on the next tick.
    # «السبت بعد المغرب» has no duration unit, so it falls through
    # to the weekday handling below.
    bare_duration = re.fullmatch(
        r"(?:" + _DURATION_RE.pattern + r")"
        + r"(?:\s*(?:و\s*(?:نص|نصف|ربع)|إلا\s*(?:نص|نصف|ربع)))?",
        low)
    if "بعد" in s_norm or low.startswith(("in ", "after ")) \
            or bare_duration:
        secs = parse_duration_seconds(s_norm)
        if secs is not None:
            if secs > 366 * 86400:
                raise ValueError("وقت بعيد جدًا، أقصى إزاحة سنة")
            return base + timedelta(
                seconds=max(secs, MIN_INTERVAL_SECONDS))
    def _checked(d: datetime) -> datetime:
        # An explicit past/far date is a typo, not "publish now":
        # immediate publishing has its own words/buttons above.
        if d <= base:
            raise ValueError(
                "الوقت في الماضي، فما جدولته. اكتب وقتًا قادمًا "
                "مثل «بكرة 8 مساءً» أو اختر بالأزرار، وللنشر "
                "الفوري اكتب «الآن».")
        if d > base + timedelta(days=366):
            raise ValueError("وقت بعيد جدًا، أقصى جدولة سنة من اليوم")
        return d

    def _rest_time(rest: str, default=(20, 0)) -> tuple[int, int]:
        rest = rest.strip(" :،,")
        if not rest:
            return default
        if not any(c.isdigit() for c in rest):
            period = _period_time(rest)
            if period is not None:
                return period
        return parse_time_of_day(rest)

    for word, days in (("اليوم", 0), ("today", 0), ("الليلة", 0),
                       ("الليله", 0), ("tonight", 0), ("بكرة", 1),
                       ("بكره", 1), ("بكرا", 1), ("باكر", 1),
                       ("غدا", 1), ("غدًا", 1), ("غدوة", 1),
                       ("tomorrow", 1)):
        if low == word or low.startswith(word + " ") \
                or low.startswith(word + ":"):
            rest = s_norm[len(word):]
            h, mi = _rest_time(rest, _period_time(word) or (20, 0))
            d = (base + timedelta(days=days)).replace(
                hour=h, minute=mi, second=0, microsecond=0)
            return _checked(d)
    # A named weekday («الخميس الصبح», «السبت بعد المغرب»,
    # «يوم الجمعة 8 مساءً», «Friday evening»): that weekday, today
    # if still ahead, else next week -- never ignored/tomorrow.
    _weekdays = {"الاثنين": 0, "الثلاثاء": 1, "ثلاثاء": 1,
                 "الأربعاء": 2, "الاربعاء": 2, "أربعاء": 2,
                 "الخميس": 3, "خميس": 3, "الجمعة": 4, "جمعة": 4,
                 "السبت": 5, "سبت": 5, "الأحد": 6, "الاحد": 6,
                 "monday": 0, "tuesday": 1, "wednesday": 2,
                 "thursday": 3, "friday": 4, "saturday": 5,
                 "sunday": 6}
    wm = re.match(r"(?:يوم\s+|next\s+)?(" + "|".join(
        sorted(_weekdays, key=len, reverse=True))
        + r")(?=\s|:|$)\s*:?\s*(.*)$", low)
    if wm:
        h, mi = _rest_time(wm.group(2))
        delta = (_weekdays[wm.group(1)] - base.weekday()) % 7
        d = (base + timedelta(days=delta)).replace(
            hour=h, minute=mi, second=0, microsecond=0)
        if d <= base:
            d += timedelta(days=7)
        return _checked(d)
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M",
                "%d-%m-%Y %H:%M", "%Y/%m/%d %H:%M"):
        try:
            parsed = datetime.strptime(s_norm, fmt).replace(tzinfo=zone)
        except ValueError:
            continue
        return _checked(parsed)
    # A date with no clock («2027-01-05») is that date at 20:00,
    # never today at 20:00 (sim1000); a period/clock may follow.
    dm = re.fullmatch(
        r"(\d{4}-\d{1,2}-\d{1,2}|\d{4}/\d{1,2}/\d{1,2}|"
        r"\d{1,2}/\d{1,2}/\d{4}|\d{1,2}-\d{1,2}-\d{4})"
        r"(?:[ T]+(.+))?", s_norm)
    if dm:
        for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d/%m/%Y", "%d-%m-%Y"):
            try:
                day = datetime.strptime(dm.group(1), fmt)
                break
            except ValueError:
                continue
        else:
            raise ValueError("تاريخ غير صالح، مثال: 2027-01-05")
        h, mi = _rest_time(dm.group(2) or "")
        return _checked(day.replace(hour=h, minute=mi, tzinfo=zone))
    # bare time of day, or a bare period («المغرب» = today 19:00,
    # tomorrow if already past, like a bare clock)
    if not any(c.isdigit() for c in s_norm) \
            and _period_time(s_norm) is not None:
        h, mi = _period_time(s_norm)
    else:
        h, mi = parse_time_of_day(s_norm)
    d = base.replace(hour=h, minute=mi, second=0, microsecond=0)
    if d <= base:
        d += timedelta(days=1)
    return d


def distribute_batch(count: int, start: datetime,
                     interval_days: int = 1) -> list[datetime]:
    """15 images -> one per day (or every N days) from `start`."""
    if count < 1:
        raise ValueError("عدد العناصر لازم يكون 1 على الأقل")
    if interval_days < 1:
        raise ValueError("الفاصل بالأيام لازم يكون 1 على الأقل")
    return [start + timedelta(days=i * interval_days) for i in range(count)]


def _next_recurrence_base(current: datetime, rule: dict | None) -> datetime | None:
    """rule: {kind: daily|weekly|interval, days: n, weekdays: [0..6 Mon=0]}

    A malformed stored/restored rule returns None instead of
    crashing the publish tick for every other due post."""
    if not current or not isinstance(rule, dict) or not rule:
        return None

    def _weekdays() -> set[int]:
        raw = rule.get("weekdays")
        if not isinstance(raw, (list, tuple, set)):
            return set()
        return {d for d in raw
                if isinstance(d, int) and not isinstance(d, bool)
                and 0 <= d <= 6}

    # A counted repeat («كرره 3 مرات») stops when its repeats run
    # out; the publisher decrements `remaining` on each follow-up.
    if "remaining" in rule and safe_int(rule.get("remaining"), 0) <= 0:
        return None
    kind = rule.get("kind")
    if kind == "daily":
        return current + timedelta(days=1)
    if kind == "weekly":
        return current + timedelta(days=7)
    if kind == "interval":
        if rule.get("seconds") is not None:
            secs = safe_int(rule.get("seconds"), 0)
            return current + timedelta(seconds=max(
                MIN_INTERVAL_SECONDS, min(secs, 365 * 86400)))
        days = safe_int(rule.get("days"), 1)
        return current + timedelta(days=max(1, min(days, 365)))
    if kind == "weekdays":
        days = _weekdays()
        if not days:
            return None
        for step in range(1, 8):
            cand = current + timedelta(days=step)
            if cand.weekday() in days:
                return cand
    if kind == "times":
        # Advanced (Basic+): specific weekdays + several times a day.
        # rule: {weekdays: [0..6] or [], times: ["08:00", "20:00"]}
        raw_times = rule.get("times")
        times = []
        if isinstance(raw_times, (list, tuple, set)):
            for hhmm in raw_times:
                m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(hhmm).strip())
                if m and int(m.group(1)) <= 23 and int(m.group(2)) <= 59:
                    times.append((int(m.group(1)), int(m.group(2))))
        if not times:
            return None
        days = _weekdays()
        for step in range(0, 8):
            day = current + timedelta(days=step)
            if days and day.weekday() not in days:
                continue
            for hour, minute in sorted(set(times)):
                cand = day.replace(hour=hour, minute=minute,
                                   second=0, microsecond=0)
                if cand > current:
                    return cand
        return None
    return None


def next_recurrence(current: datetime, rule: dict | None) -> datetime | None:
    """Next occurrence, plus an optional random minute within
    ``jitter_minutes`` (0..120) after the set time.  The result is
    always after ``current`` so a jittered repeat never fires in
    the past or twice for the same slot."""
    nxt = _next_recurrence_base(current, rule)
    if nxt is None or not isinstance(rule, dict):
        return nxt
    jitter = safe_int(rule.get("jitter_minutes"), 0)
    jitter = max(0, min(120, jitter))
    if jitter:
        nxt = nxt + timedelta(minutes=random.randint(0, jitter))
        if nxt <= current:
            nxt = current + timedelta(minutes=1)
    return nxt


def parse_recurrence(text: str) -> dict | None:
    s = (text or "").strip().lower()
    s = s.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
    if s in ("", "لا", "مرة وحدة", "مرة واحدة", "بدون تكرار", "none", "no"):
        return None
    # Explicit negation wins over the keyword it negates:
    # «لا تكرر يوميا» is one-off, not daily. A stated alternative
    # («مو يوميا، أسبوعيا») survives in the cleaned text.
    negated = False
    for pattern in (
            r"بدون\s+تكرار(\s+(يوميًا|يوميا|أسبوعيًا|اسبوعيا|أسبوعيا))?",
            r"لا\s+تكرر(\s+(يوميًا|يوميا|أسبوعيًا|اسبوعيا|أسبوعيا))?",
            r"(مو|مش)\s+(يوميًا|يوميا|أسبوعيًا|اسبوعيا|أسبوعيا)",
            r"(don't|do not|no)\s+repeat(\s+(daily|weekly))?",
            r"not\s+(daily|weekly)",
            r"مرة\s+(وحدة|واحدة)"):
        s, hits = re.subn(pattern, " ", s)
        negated = negated or bool(hits)
    s = s.strip(" ،,")
    # English forms share the Arabic paths below («every 3 days»,
    # «every Friday», «every hour and a half», sim1000).
    for en, ar in (("every", "كل"), ("daily", "يوميا"),
                   ("weekly", "أسبوعيا"), ("monday", "الاثنين"),
                   ("tuesday", "الثلاثاء"), ("wednesday", "الأربعاء"),
                   ("thursday", "الخميس"), ("friday", "الجمعة"),
                   ("saturday", "السبت"), ("sunday", "الأحد"),
                   ("seconds", "ثانية"), ("second", "ثانية"),
                   ("minutes", "دقيقة"), ("minute", "دقيقة"),
                   ("hours", "ساعة"), ("hour", "ساعة"),
                   ("days", "أيام"), ("day", "يوم"),
                   ("weeks", "أسابيع"), ("week", "أسبوع"),
                   ("months", "شهور"), ("month", "شهر"),
                   ("years", "سنوات"), ("year", "سنة")):
        s = re.sub(r"\b" + en + r"\b", ar, s)
    s = s.replace("and a half", "ونص").replace("and a quarter", "وربع")
    # Counted / sub-daily repeats: «كرره ٣ مرات كل دقيقتين»,
    # «كل 45 ثانية», «كل ساعتين», «كل يومين 5 مرات». Anti-spam:
    # interval floored at 30s (adjusted flag so the confirmation
    # explains), repeats capped, and a sub-daily repeat with no
    # count is capped too instead of running forever.
    count = 2 if re.search(r"مرتين\b|\btwice\b", s) else None
    if count is None and re.search(r"\bonce\b", s):
        count = 1
    cm = re.search(
        r"(?:كرر\w*\s+)?(\d+|" + "|".join(
            sorted(_AR_NUMBERS, key=len, reverse=True))
        + r")\s*(?:مرات|مرة|times?)\b", s)
    if cm:
        raw = cm.group(1)
        if raw.isdigit() and len(raw) > 6:
            raise ValueError(
                f"عدد التكرارات بين 1 و{MAX_REPEATS} مرة، "
                "مثال: كرره 3 مرات كل دقيقتين")
        count = int(raw) if raw.isdigit() else _AR_NUMBERS[raw]
        if not 1 <= count <= MAX_REPEATS:
            raise ValueError(
                f"عدد التكرارات بين 1 و{MAX_REPEATS} مرة، "
                "مثال: كرره 3 مرات كل دقيقتين")
    names = {"الاثنين": 0, "الثلاثاء": 1, "ثلاثاء": 1,
             "الأربعاء": 2, "الاربعاء": 2, "أربعاء": 2,
             "الخميس": 3, "خميس": 3, "الجمعة": 4, "جمعة": 4,
             "السبت": 5, "سبت": 5, "الأحد": 6, "الاحد": 6}
    found = sorted({v for k, v in names.items()
                    if re.search(r"(?<!\w)[وف]?" + re.escape(k)
                                 + r"(?!\w)", s)})
    time_hits = re.findall(r"(\d{1,2})\s*[:：]\s*(\d{2})", s)
    # «كل جمعة» / «كل يوم جمعة» is weekly on Friday, never daily
    # and never an error (sim1000).
    if re.search(r"كل\s+(?:يوم\s+)?(?:" + "|".join(
            sorted(names, key=len, reverse=True)) + r")(?!\w)", s):
        if time_hits:
            times = set()
            for h, mi in time_hits:
                if int(h) > 23 or int(mi) > 59:
                    raise ValueError("وقت التكرار خارج النطاق، "
                                     "مثال: كل جمعة 20:00")
                times.add(f"{int(h):02d}:{int(mi):02d}")
            rule = {"kind": "times", "weekdays": found,
                    "times": sorted(times)}
        else:
            rule = {"kind": "weekdays", "weekdays": found}
        if count is not None:
            rule["remaining"] = count
        return rule
    every = re.search(r"كل\s+(.+)$", s)
    if every:
        secs = parse_duration_seconds(every.group(1))
        if secs is not None and found:
            # «كل 3 أيام الجمعة» names both an interval and a
            # weekday; never silently drop the weekday.
            raise ValueError(
                "التكرار فيه فاصل ويوم أسبوع معًا، اختر واحدًا: "
                "«كل 3 أيام» أو «كل جمعة»")
        if secs is not None:
            adjusted = secs < MIN_INTERVAL_SECONDS
            secs = max(secs, MIN_INTERVAL_SECONDS)
            if secs > 365 * 86400:
                raise ValueError(
                    "فاصل التكرار أقصاه سنة، مثال: كل 3 أيام")
            if count is not None and secs * count > 366 * 86400:
                raise ValueError(
                    "التكرار كله يتجاوز سنة، قلّل العدد أو الفاصل")
            rule = {"kind": "interval"}
            if secs % 86400 == 0 and secs >= 86400:
                rule["days"] = secs // 86400
            else:
                rule["seconds"] = secs
            if count is not None:
                rule["remaining"] = count
            elif secs < 86400:
                rule["remaining"] = MAX_REPEATS
            if adjusted:
                rule["adjusted"] = True
            return rule
    if count is not None and ("يوميا" in s or "يوميًا" in s):
        return {"kind": "daily", "remaining": count}
    if "يوميا" in s or "يوميًا" in s or s == "daily":
        return {"kind": "daily"}
    if "أسبوعيا" in s or "اسبوعيا" in s or "أسبوعيًا" in s or s == "weekly":
        return {"kind": "weekly"}
    m = re.search(r"كل\s*(\d+)\s*(يوم|أيام|ايام)", s)
    if m:
        if len(m.group(1)) > 6:
            raise ValueError("فاصل التكرار بين 1 و365 يومًا، "
                             "مثال: كل 3 أيام")
        days = int(m.group(1))
        if not 1 <= days <= 365:
            raise ValueError("فاصل التكرار بين 1 و365 يومًا، "
                             "مثال: كل 3 أيام")
        return {"kind": "interval", "days": days}
    if count == 1 and not found and not time_hits:
        return None  # «repeat once» / «مرة واحدة»: no recurrence
    if time_hits:
        times = set()
        for h, m in time_hits:
            if int(h) > 23 or int(m) > 59:
                raise ValueError("وقت التكرار خارج النطاق، "
                                 "مثال: السبت 20:00")
            times.add(f"{int(h):02d}:{int(m):02d}")
        return {"kind": "times", "weekdays": sorted(set(found)),
                "times": sorted(times)}
    if found:
        return {"kind": "weekdays", "weekdays": sorted(set(found))}
    if negated:
        return None
    raise ValueError(
        "تكرار غير مفهوم، مثال: كرره 3 مرات كل دقيقتين / "
        "كل 45 ثانية / كل ساعتين / يوميًا / كل 3 أيام / "
        "بدون تكرار. أقل فاصل 30 ثانية حتى لا يصير سبامًا")


def recurrence_summary(rule: dict | None) -> str:
    """Arabic one-liner for confirmations; '' when no repeat."""
    if not isinstance(rule, dict) or not rule:
        return ""
    kind = rule.get("kind")
    if kind == "daily":
        base = "يتكرر كل يوم"
    elif kind == "weekly":
        base = "يتكرر كل أسبوع"
    elif kind == "interval":
        if rule.get("seconds") is not None:
            secs = max(MIN_INTERVAL_SECONDS,
                       safe_int(rule.get("seconds"), 0))
            base = f"يتكرر كل {duration_text(secs)}"
        else:
            days = max(1, safe_int(rule.get("days"), 1))
            base = f"يتكرر كل {duration_text(days * 86400)}"
    elif kind == "weekdays":
        base = "يتكرر في أيام محددة"
    elif kind == "times":
        base = "يتكرر في أوقات محددة"
    else:
        return ""
    jitter = max(0, min(120, safe_int(rule.get("jitter_minutes"), 0)))
    if jitter:
        base += f"، بدقيقة عشوائية حتى {jitter} دقيقة بعد الوقت"
    if "remaining" in rule:
        left = safe_int(rule.get("remaining"), 0)
        base += f"، {left} تكرار بعد أول نشر (المجموع {left + 1})"
    if rule.get("adjusted"):
        base += ("، وضبطت الفاصل إلى 30 ثانية وهو أقل فاصل "
                 "مسموح حتى لا يصير سبامًا")
    return base


_SCHEDULE_TAIL_RE = re.compile(
    r"(?P<content>.*?)\s*"
    r"(?<!لا )(?<!لا\s)(?:انشره|انشرها|انشر|جدوله|جدولها|جدول)\s+"
    r"بعد\s+(?P<delay>[^.،,\n]+?)"
    r"(?:\s*و?\s*(?P<repeat>كرره|كررها|كرر)\s+(?P<rest>[^.،,\n]+))?"
    r"\s*[.。]?\s*$", re.DOTALL)


def split_schedule_instruction(text: str) -> dict | None:
    """«<post text> انشر بعد دقيقتين وكرره ٣ مرات كل دقيقتين».

    A long post with the instruction at its tail (Khaled's hadith
    message) must not be swallowed whole as content by the waiting
    state, nor sent to Gemini to guess: split it deterministically.
    Returns {content, delay_seconds, recurrence, adjusted} or None
    when there is no clear publish-after instruction. Negation
    («لا تنشر») never matches; the caller still confirms first."""
    s = (text or "").strip()
    if not s or "لا تنشر" in s or "لا تكرر" in s:
        return None
    m = _SCHEDULE_TAIL_RE.match(s)
    if not m:
        return None
    # The delay phrase must be ONLY a duration: «انشر بعد دقيقتين
    # ثم ضحك وكمل كلامه» is ordinary speech, not an instruction.
    delay_text = _norm_digits(m.group("delay")).strip().lower()
    if not re.fullmatch(
            r"(?:(?:\d+|" + "|".join(
                sorted(_AR_NUMBERS, key=len, reverse=True))
            + r")?\s*(?:" + "|".join(
                sorted(_UNIT_SECONDS, key=len, reverse=True)) + r")"
            r"|" + "|".join(_DUAL_SECONDS)
            + r"|(?:نصف|نص|ربع)\s+(?:ساعة|دقيقة))"
            r"(?:\s*(?:و\s*(?:نص|نصف|ربع)|إلا\s*(?:نص|نصف|ربع)))?",
            delay_text):
        return None
    delay = parse_duration_seconds(delay_text)
    if delay is None:
        return None
    if delay > 366 * 86400:
        raise ValueError("وقت بعيد جدًا، أقصى جدولة سنة من اليوم")
    recurrence = None
    if m.group("repeat"):
        rest = _norm_digits(m.group("rest") or "").strip().lower()
        if not re.fullmatch(
                r"(?:مرتين\s+|(?:\d+|" + "|".join(
                    sorted(_AR_NUMBERS, key=len, reverse=True))
                + r")\s*(?:مرات|مرة)\s+)?كل\s+.+"
                r"|كل\s+.+\s+(?:\d+|" + "|".join(
                    sorted(_AR_NUMBERS, key=len, reverse=True))
                + r")\s*(?:مرات|مرة)", rest):
            return None
        recurrence = parse_recurrence("كرر " + rest)
    if not (m.group("content") or "").strip():
        return None
    adjusted = delay < MIN_INTERVAL_SECONDS
    return {"content": (m.group("content") or "").strip(),
            "delay_seconds": max(delay, MIN_INTERVAL_SECONDS),
            "recurrence": recurrence,
            "adjusted": adjusted}


_PLACEHOLDER = re.compile(r"\{(\w+)\}")

# Arabic variable names users insert with buttons; the old English
# spellings keep working for templates written by hand earlier.
TEMPLATE_ALIASES = {"العنوان": "title", "الوصف": "title",
                    "القناة": "channel", "التاريخ": "date",
                    "الرقم": "n", "العدد": "total"}


def render_template(body: str, variables: dict | None = None) -> str:
    variables = variables or {}

    def repl(m: re.Match) -> str:
        key = TEMPLATE_ALIASES.get(m.group(1), m.group(1))
        return str(variables[key]) if key in variables else m.group(0)

    return _PLACEHOLDER.sub(repl, body or "")


def content_hash(content_type: str, file_unique_id: str = "",
                 text: str = "", caption: str = "") -> str:
    parts = [content_type or "", file_unique_id or "",
             (text or "").strip(), (caption or "").strip()]
    raw = "".join(f"{len(x)}:{x}" for x in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def is_duplicate(logs: list[dict], channel_id, digest: str,
                 window_hours: float = 24 * 30,
                 base: datetime | None = None) -> bool:
    """True if same content already published to same channel in window."""
    base = base or datetime.now(timezone.utc)
    cutoff = base - timedelta(hours=window_hours)
    for log in logs:
        if str(log.get("channel_id")) != str(channel_id):
            continue
        if log.get("content_hash") != digest:
            continue
        if log.get("status") != "published":
            continue
        ts = log.get("published_at") or log.get("created_at")
        when = parse_iso(ts)
        if when is None or when >= cutoff:
            return True
    return False


def parse_iso(value) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).isoformat() if dt else None


_EMOJI_RE = re.compile(
    r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u2B00-\u2BFF"
    r"\u23E9-\u23FA\u25AA-\u25FE\u2190-\u21FF\u2934-\u2935]")


def strip_emojis(text: str) -> str:
    """Button labels never carry emojis (UI rule)."""
    return re.sub(r"\s+", " ", _EMOJI_RE.sub("", text or "")).strip()


def valid_button_url(url: str) -> bool:
    """A button link Telegram can actually open: scheme + host,
    no spaces/control characters, bounded length. Suspicious but
    well-formed links stay warn-only elsewhere, never blocked."""
    url = (url or "").strip()
    if not url or len(url) > 2048:
        return False
    if any(ord(c) <= 32 or ord(c) == 127 or c in '<>|^`{}"\\'
           for c in url):
        return False
    m = re.match(r"(https?|tg)://([^/?#]+)", url, re.IGNORECASE)
    if not m:
        return False
    host = m.group(2).rsplit("@", 1)[-1].split(":")[0]
    if not host:
        return False
    if m.group(1).lower() in ("http", "https"):
        return "." in host or host.lower() == "localhost"
    return True


def parse_inline_buttons(text: str) -> list[list[dict]]:
    """Lines 'النص | https://...' ; ';;' separates buttons in one row."""
    rows: list[list[dict]] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.lower() in ("لا", "بدون", "none"):
            continue
        row = []
        for part in line.split(";;"):
            if "|" not in part:
                raise ValueError(
                    "ما فهمت الزر. اكتبه كذا:\n"
                    "اشترك | https://t.me/YourChannel\n"
                    "يعني: اسم الزر، ثم |، ثم الرابط.")
            label, url = [p.strip() for p in part.split("|", 1)]
            label = strip_emojis(label)
            if len(label) > 100:
                raise ValueError(
                    "اسم الزر طويل جدًا (الأقصى 100 حرف). "
                    "قصّره مثل: اشترك في القناة")
            if not label or not valid_button_url(url):
                raise ValueError(
                    "الرابط غير صالح. لازم يبدأ بـ https:// مثل:\n"
                    "الموقع | https://example.com")
            row.append({"text": label, "url": url})
        if row:
            rows.append(row)
    return rows


def validate_channel_ref(text: str) -> str:
    s = (text or "").strip()
    # New users naturally paste the channel link they copied
    # (https://t.me/Name) instead of the @username; accept the
    # public link form only. Invite links (t.me/+hash, joinchat)
    # stay rejected: they prove nothing about ownership, and the
    # admin checks in add_channel still gate every accepted ref.
    link = re.fullmatch(
        r"(?:https?://)?(?:t\.me|telegram\.me)/"
        r"([A-Za-z][A-Za-z0-9_]{4,31})/?", s)
    if link:
        return "@" + link.group(1)
    if re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{4,31}", s):
        return s if s.startswith("@") else "@" + s
    if re.fullmatch(r"-100\d{6,}", s):
        return s
    raise ValueError("أرسل معرف القناة مثل @Kahrabidia أو رابطها "
                     "https://t.me/Kahrabidia أو رقمها -100... "
                     "أو حوّل رسالة منها")


def retry_delay_seconds(attempt: int) -> int:
    """attempt 1.. -> 60, 300, 900 capped."""
    return min(60 * (5 ** max(0, attempt - 1)), 900)


def compute_stats(posts: list[dict], logs: list[dict],
                  channels: list[dict]) -> dict:
    per_channel = {}
    for ch in channels:
        cid = str(ch.get("chat_id"))
        per_channel[cid] = {"title": ch.get("title") or cid, "pending": 0,
                            "published": 0, "failed": 0, "skipped": 0,
                            "last_published": None, "next_scheduled": None}
    for p in posts:
        bucket = per_channel.setdefault(
            str(p.get("channel_id")),
            {"title": str(p.get("channel_id")), "pending": 0,
             "published": 0, "failed": 0, "skipped": 0,
             "last_published": None, "next_scheduled": None})
        status = p.get("status", "pending")
        if status == "skipped_duplicate":
            bucket["skipped"] += 1
        elif status in bucket:
            bucket[status] += 1
        if status == "pending" and p.get("scheduled_at"):
            ts = str(p["scheduled_at"])
            if bucket["next_scheduled"] is None or \
                    ts < str(bucket["next_scheduled"]):
                bucket["next_scheduled"] = p["scheduled_at"]
    for log in logs:
        if log.get("status") != "published":
            continue
        bucket = per_channel.get(str(log.get("channel_id")))
        if bucket is None:
            continue
        ts = log.get("published_at")
        if ts and (bucket["last_published"] is None
                   or str(ts) > str(bucket["last_published"])):
            bucket["last_published"] = ts
    totals = {"pending": sum(b["pending"] for b in per_channel.values()),
              "published": sum(b["published"] for b in per_channel.values()),
              "failed": sum(b["failed"] for b in per_channel.values())}
    return {"channels": per_channel, "totals": totals}


def low_stock_channels(stats: dict, threshold: int = 3) -> list[dict]:
    out = []
    for cid, b in stats.get("channels", {}).items():
        if b.get("pending", 0) < threshold:
            out.append({"channel_id": cid, "title": b.get("title"),
                        "pending": b.get("pending", 0)})
    return out


def due_posts(posts: list[dict], base: datetime | None = None) -> list[dict]:
    base = base or datetime.now(timezone.utc)
    due = []
    for p in posts:
        if p.get("status") != "pending":
            continue
        when = parse_iso(p.get("scheduled_at"))
        retry_at = parse_iso(p.get("next_retry_at"))
        if when and when <= base and (retry_at is None or retry_at <= base):
            due.append(p)
    return sorted(due, key=lambda p: str(p.get("scheduled_at")))


BACKUP_COLLECTIONS = ("channels", "templates", "posts", "media", "roles")

# Restore caps, sized from the largest plan (agency: 60 channels,
# 1,000 templates, 15,000 scheduled posts, 50,000 media items) with
# headroom because one backup covers every user, not one account.
# The byte caps are the hard anti-zip-bomb bound: a file Telegram can
# hand back (20 MB) may expand to at most 128 MB, checked while
# decompressing, never after loading it whole.
BACKUP_COLLECTION_LIMITS = {"channels": 10_000, "templates": 20_000,
                            "posts": 100_000, "media": 100_000,
                            "roles": 10_000}
BACKUP_MAX_DOCUMENTS = 200_000
BACKUP_MAX_COMPRESSED_BYTES = 20_000_000
BACKUP_MAX_DECOMPRESSED_BYTES = 128_000_000
_BACKUP_MAX_NODES = 12_000_000
_BACKUP_MAX_STRING = 100_000

_BACKUP_SECRET_KEY_RE = re.compile(
    r"token|secret|password|passwd|pwd|api_?key|gemini_?key"
    r"|credential|auth|private_?key|session|cookie|bearer|^key$",
    re.IGNORECASE)
_BACKUP_SECRET_VALUE_RE = re.compile(
    r"AIza[0-9A-Za-z_-]{20,}|\bsk-[0-9A-Za-z_-]{16,}"
    r"|\b\d{6,}:[A-Za-z0-9_-]{30,}\b")
_BACKUP_LABELLED_SECRET_RE = re.compile(
    r"\b(password|passwd|pwd|api[_-]?key|secret|token|key)"
    r"(\s*[:=]\s*)\S+", re.IGNORECASE)
_BACKUP_AR_LABELLED_SECRET_RE = re.compile(
    r"(كلمة\s+(?:المرور|السر))(\s*[:=]\s*)\S+")
_BACKUP_BEARER_RE = re.compile(
    r"\b(Bearer)(\s+)[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_BACKUP_DROP = object()


@functools.lru_cache(maxsize=8192)
def _backup_key_is_secret(key: str) -> bool:
    # Field names repeat across tens of thousands of documents, so
    # the verdict is cached instead of re-running the regex per doc.
    return bool(_BACKUP_SECRET_KEY_RE.search(key))


def _clean_backup_string(value: str):
    """Scrub a backup string, or _BACKUP_DROP if it is secret-shaped.

    One pass replaces the old export+restore double strip (core regex
    per key/value, then bot.py scrubbing every string again), which
    dominated backup time at Teams scale (20k media docs).
    """
    if ("AIza" in value or "sk-" in value or ":" in value) \
            and _BACKUP_SECRET_VALUE_RE.search(value):
        return _BACKUP_DROP
    if ":" in value or "=" in value:
        value = _BACKUP_LABELLED_SECRET_RE.sub(r"\1\2***", value)
        if "كلمة" in value:
            value = _BACKUP_AR_LABELLED_SECRET_RE.sub(
                r"\1\2***", value)
    if "earer" in value or "EARER" in value:
        value = _BACKUP_BEARER_RE.sub(r"\1\2***", value)
    return value


def _strip_backup_value(value, depth, strict, counter):
    if depth > 30:
        if strict:
            raise ValueError("النسخة متداخلة بعمق غير آمن")
        return None
    if counter is not None:
        counter[0] += 1
        if counter[0] > _BACKUP_MAX_NODES:
            raise ValueError("النسخة كبيرة جدًا")
    if isinstance(value, dict):
        if strict and len(value) > 500:
            raise ValueError("مستند في النسخة كبير جدًا")
        out = {}
        for key, item in value.items():
            if _backup_key_is_secret(str(key)):
                continue
            cleaned = _strip_backup_value(
                item, depth + 1, strict, counter)
            if cleaned is not _BACKUP_DROP:
                out[key] = cleaned
        return out
    if isinstance(value, list):
        if strict and len(value) > 5000:
            raise ValueError("قائمة في النسخة كبيرة جدًا")
        out = []
        for item in value:
            cleaned = _strip_backup_value(
                item, depth + 1, strict, counter)
            out.append("***" if cleaned is _BACKUP_DROP else cleaned)
        return out
    if isinstance(value, str):
        if strict and len(value) > _BACKUP_MAX_STRING:
            raise ValueError("نص في النسخة كبير جدًا")
        return _clean_backup_string(value)
    return value


def make_backup(data: dict, exported_at: datetime | None = None) -> dict:
    # Export strips secrets in the same single pass as restore, but
    # enforces no size caps: a legitimately large store must still
    # produce a backup file instead of collapsing at export time.
    # Roles are never exported/restored (see validate_backup).
    clean = {}
    for name in BACKUP_COLLECTIONS:
        if name == "roles":
            clean[name] = []
            continue
        items = data.get(name) or []
        clean[name] = [
            _strip_backup_value(item, 0, False, None)
            for item in items if isinstance(item, dict)]
    return {
        "app": "telegram-automation-bot",
        "version": 1,
        "exported_at": iso(exported_at or datetime.now(timezone.utc)),
        "data": clean,
    }


def validate_backup(payload) -> dict:
    if not isinstance(payload, dict) \
            or payload.get("app") != "telegram-automation-bot":
        raise ValueError("ملف النسخة الاحتياطية غير صالح")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ValueError("ملف النسخة الاحتياطية ناقص")
    clean = {}
    total = 0
    counter = [0]
    for name in BACKUP_COLLECTIONS:
        items = data.get(name, [])
        if not isinstance(items, list):
            raise ValueError(f"قسم {name} في النسخة غير صالح")
        if len(items) > BACKUP_COLLECTION_LIMITS[name]:
            raise ValueError(f"قسم {name} في النسخة كبير جدًا")
        total += len(items)
        if total > BACKUP_MAX_DOCUMENTS:
            raise ValueError("النسخة كبيرة جدًا")
        if name == "roles":
            # Roles are never restored: a crafted backup must not
            # mint an admin/owner (security audit 2027-01-01).
            # Re-grant from the roles screen after a restore. The
            # items are not even stripped: they are discarded.
            clean[name] = []
            continue
        docs = []
        for item in items:
            if not isinstance(item, dict):
                raise ValueError(f"قسم {name} في النسخة غير صالح")
            # Never restore secrets even if present in the file, at
            # any nesting depth (a nested api_key survived before).
            docs.append(_strip_backup_value(item, 0, True, counter))
        clean[name] = docs
    return clean


def encode_backup(payload: dict, scrub_values=()) -> bytes:
    """Compact JSON, gzip-compressed: a Teams-scale backup that was
    ~32 MB indented ships in a few MB and stays restorable.

    scrub_values are exact live secrets (the bot's own API keys):
    one C-speed replace over the serialized text, instead of
    scrubbing every string in the tree a second time.
    """
    text = json.dumps(payload, ensure_ascii=False,
                      separators=(",", ":"))
    for secret in scrub_values:
        if secret:
            text = text.replace(secret, "***")
    return gzip.compress(text.encode("utf-8"),
                         compresslevel=6, mtime=0)


def parse_backup_bytes(raw, scrub_values=()) -> dict:
    """Decode a backup file (gzip or legacy plain JSON) and validate.

    Both byte caps are enforced before/without trusting the file:
    compressed size first, then the decompressed stream is read in
    chunks and aborted past the cap (zip-bomb bound).
    """
    if not isinstance(raw, (bytes, bytearray)):
        raise ValueError("ملف النسخة الاحتياطية غير صالح")
    if len(raw) > BACKUP_MAX_COMPRESSED_BYTES:
        raise ValueError("ملف النسخة أكبر من 20 ميجا.")
    if raw[:2] == b"\x1f\x8b":
        chunks, size = [], 0
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(bytes(raw))) as fh:
                while True:
                    chunk = fh.read(1_000_000)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > BACKUP_MAX_DECOMPRESSED_BYTES:
                        raise ValueError(
                            "النسخة بعد فك الضغط أكبر من الحد الآمن "
                            "(128 ميجا).")
                    chunks.append(chunk)
        except ValueError:
            raise
        except (OSError, EOFError) as exc:
            raise ValueError("ملف النسخة المضغوط تالف.") from exc
        raw = b"".join(chunks)
    try:
        text = bytes(raw).decode("utf-8")
        for secret in scrub_values:
            if secret:
                text = text.replace(secret, "***")
        payload = json.loads(text)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("ملف النسخة الاحتياطية غير صالح") from exc
    return validate_backup(payload)


def format_dt(value, tz_name: str = DEFAULT_TZ, lang: str = "ar") -> str:
    dt = parse_iso(value) if not isinstance(value, datetime) else value
    if dt is None:
        return "-"
    local = dt.astimezone(tz(tz_name))
    hour = local.hour % 12 or 12
    if str(lang or "").lower().startswith("en"):
        suffix = "am" if local.hour < 12 else "pm"
    else:
        suffix = "صباحًا" if local.hour < 12 else "مساءً"
    return (f"{local:%Y-%m-%d} {hour}:{local.minute:02d} {suffix}")


# Preset channel-post buttons: user picks a label, then sends only the link.
PRESET_BUTTONS = [
    ("subscribe", "اشترك في القناة"),
    ("watch", "شاهد المقطع"),
    ("website", "الموقع"),
    ("share", "شارك المنشور"),
    ("download", "حمّل الملف"),
    ("order", "اطلب الآن"),
]


def preset_button(key: str, url: str) -> list[list[dict]]:
    """One preset button row from a label key + a user-sent link."""
    label = dict(PRESET_BUTTONS).get(key)
    if not label:
        raise ValueError("زر جاهز غير معروف.")
    url = (url or "").strip()
    if not valid_button_url(url):
        raise ValueError(
            "أرسل الرابط بس، ولازم يبدأ بـ https:// مثل:\n"
            "https://t.me/YourChannel")
    return [[{"text": strip_emojis(label), "url": url}]]


# Warn-only link check (owner decision 2027-01-01: suspicious button
# links are allowed, with a warning only, never blocked). Heuristics
# stay conservative so ordinary links pass without a warning.
_SHORTENER_HOSTS = {
    "bit.ly", "tinyurl.com", "t.co", "goo.gl", "rb.gy", "cutt.ly",
    "is.gd", "ow.ly", "buff.ly", "shorturl.at", "rebrand.ly",
    "bl.ink", "tiny.cc", "s.id", "short.io",
}
_SUSPICIOUS_TLDS = {
    "zip", "mov", "click", "loan", "quest", "sbs", "cfd", "gq",
    "tk", "ml", "cf", "ga", "buzz", "rest", "work", "top",
}
# brand token -> official registrable domains that may carry it
_BRAND_DOMAINS = {
    "google": {"google.com", "google.com.sa", "youtube.com"},
    "youtube": {"youtube.com", "youtu.be"},
    "telegram": {"telegram.org", "t.me"},
    "whatsapp": {"whatsapp.com", "wa.me"},
    "facebook": {"facebook.com", "fb.com"},
    "instagram": {"instagram.com"},
    "paypal": {"paypal.com"},
    "apple": {"apple.com", "icloud.com"},
    "microsoft": {"microsoft.com", "live.com", "outlook.com"},
    "amazon": {"amazon.com", "amazon.sa", "amazon.ae"},
    "netflix": {"netflix.com"},
    "binance": {"binance.com"},
    "alrajhi": {"alrajhibank.com.sa"},
    "rajhi": {"alrajhibank.com.sa"},
    "stcpay": {"stcpay.com.sa"},
    "snapchat": {"snapchat.com"},
    "tiktok": {"tiktok.com"},
}
_LEET = str.maketrans({"0": "o", "1": "l", "3": "e", "4": "a",
                       "5": "s", "7": "t", "@": "a"})


def _registrable(host: str) -> str:
    parts = [p for p in host.split(".") if p]
    if len(parts) >= 3 and parts[-2] in ("com", "net", "org", "gov",
                                         "edu") and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def suspicious_link_reasons(url: str) -> list[str]:
    """Arabic reasons a button link looks like phishing; [] = clean.

    Warning only: callers must still let the user continue."""
    if not isinstance(url, str):
        return ["الرابط ما فيه نطاق واضح"] if url else []
    url = url.strip()
    if not url or url.lower().startswith("tg://"):
        return []
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return ["الرابط ما فيه نطاق واضح"]
    reasons: list[str] = []
    if parsed.scheme.lower() == "http":
        reasons.append("الرابط غير مشفر (http بدل https)")
    if parsed.username or parsed.password:
        reasons.append("الرابط فيه اسم مستخدم قبل النطاق، "
                       "وهذي حيلة تخفي النطاق الحقيقي")
    try:
        ipaddress.ip_address(host)
        reasons.append("الرابط يستخدم رقم IP بدل اسم موقع")
        return reasons
    except ValueError:
        pass
    if "xn--" in host:
        reasons.append("النطاق مكتوب بصيغة مشفرة (punycode) "
                       "قد تخفي حروفًا تشبه علامة معروفة")
    if host in _SHORTENER_HOSTS or _registrable(host) in _SHORTENER_HOSTS:
        reasons.append("رابط مختصر يخفي وجهته الحقيقية")
    tld = host.rsplit(".", 1)[-1]
    if tld in _SUSPICIOUS_TLDS:
        reasons.append(f"امتداد النطاق (.{tld}) غير مألوف "
                       "ويُستخدم كثيرًا في التصيد")
    registrable = _registrable(host)
    squashed = re.sub(r"[^a-z0-9]", "", host.translate(_LEET))
    for brand, official in _BRAND_DOMAINS.items():
        if brand in squashed and registrable not in official:
            reasons.append(
                f"النطاق يشبه اسم «{brand}» لكنه مو النطاق الرسمي")
            break
    labels = host.split(".")
    if len(labels) >= 5:
        reasons.append("النطاق فيه فروع كثيرة تخفي اسمه الحقيقي")
    if host.count("-") >= 3:
        reasons.append("النطاق فيه شرطات كثيرة، "
                       "علامة شائعة في روابط التصيد")
    return reasons


def suspicious_buttons(rows) -> list[tuple[dict, list[str]]]:
    """(button, reasons) for every suspicious button in rows."""
    out = []
    for row in rows or []:
        if not isinstance(row, (list, tuple)):
            continue
        for btn in row:
            if not isinstance(btn, dict):
                continue
            reasons = suspicious_link_reasons(btn.get("url", ""))
            if reasons:
                out.append((btn, reasons))
    return out


def buttons_preview_text(rows) -> str:
    """Human preview of post buttons before saving."""
    flat = [b for row in (rows or []) if isinstance(row, (list, tuple))
            for b in row if isinstance(b, dict)]
    if not flat:
        return "بدون أزرار تحت المنشور."
    lines = ["معاينة الأزرار تحت المنشور:"]
    for b in flat:
        lines.append(f"- {b.get('text', '')} يفتح: {b.get('url', '')}")
    lines.append("الأزرار اللي تحت هذي الرسالة هي نفسها اللي بتظهر "
                 "في القناة، جرّب تضغطها.")
    return "\n".join(lines)


# ---------------------------------------------------------------- plans
# Telegram Stars subscriptions. "posts" = pending scheduled posts the
# user may hold at once. Owner is unlimited (handled in bot.py).
PLANS = {
    "free": {"name": "المجانية", "stars": 0, "channels": 1, "posts": 10,
             "templates": 1},
    "basic": {"name": "الأساسية", "stars": 150, "channels": 3, "posts": 100,
              "templates": 20},
    "pro": {"name": "الاحترافية", "stars": 400, "channels": 10,
            "posts": 1000, "templates": 100},
    "teams": {"name": "الفرق", "stars": 1000, "channels": 25,
              "posts": 5000, "templates": 500},
    "agency": {"name": "الوكالات", "stars": 2500, "channels": 60,
               "posts": 15000, "templates": 1000},
}
YEARLY_STARS = {key: info["stars"] * 10
                for key, info in PLANS.items() if info["stars"]}
SETUP_SERVICE_STARS = 500
# Temporarily hidden from users (2027-01-01); code and old requests stay.
SETUP_SERVICE_VISIBLE = False
SUBSCRIPTION_DAYS = 30

# One-time add-on packs (Stars), on top of any plan including free.
# Extra channel is permanent; post/AI balances never expire at month
# end and are used after the plan allowance.
ADDONS = {
    "channel1": {"name": "قناة إضافية دائمة", "name_en": "Permanent extra channel",
                 "stars": 100, "kind": "channels", "amount": 1, "desc": "تضيف قناة فوق حد خطتك للأبد، حتى لو رجعت للمجاني.", "desc_en": "Adds one channel above your plan limit, forever."},
    "posts100": {"name": "100 منشور مجدول إضافي", "name_en": "100 extra scheduled posts",
                 "stars": 50, "kind": "posts", "amount": 100, "desc": "ترفع سعة منشوراتك المجدولة 100 فوق خطتك، ما تنتهي.", "desc_en": "Raises scheduled-post capacity by 100 above your plan; never expires."},
    "posts500": {"name": "500 منشور مجدول إضافي", "name_en": "500 extra scheduled posts",
                 "stars": 200, "kind": "posts", "amount": 500, "desc": "ترفع سعة منشوراتك المجدولة 500 فوق خطتك، ما تنتهي.", "desc_en": "Raises scheduled-post capacity by 500 above your plan; never expires."},
    "ai100": {"name": "100 أمر كتابي إضافي", "name_en": "100 extra written commands",
              "stars": 50, "kind": "ai", "amount": 100, "desc": "100 أمر كتابي إضافي، ما ينتهي ويُستهلك بعد رصيد خطتك الشهري.", "desc_en": "100 extra written commands; never expire, used after your monthly plan allowance."},
    "ai500": {"name": "500 أمر كتابي إضافي", "name_en": "500 extra written commands",
              "stars": 200, "kind": "ai", "amount": 500, "desc": "500 أمر كتابي إضافي، ما ينتهي ويُستهلك بعد رصيد خطتك الشهري.", "desc_en": "500 extra written commands; never expire, used after your monthly plan allowance."},
}


def _invoice_secret() -> str:
    # Fail closed: never accept an unsigned payload. In production the
    # bot token is the secret and the bot cannot run without it; the
    # local fallback only keeps offline tests signing/verifying.
    return (os.environ.get("AUTOMATION_INVOICE_SECRET")
            or os.environ.get("TELEGRAM_BOT_TOKEN")
            or "local-dev-invoice-secret").strip()


def sign_invoice_payload(payload: str) -> str:
    secret = _invoice_secret()
    if not secret:
        return payload
    sig = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()[:24]
    return f"{payload}#{sig}"


def _unsigned_invoice_payload(payload: str):
    payload = payload or ""
    secret = _invoice_secret()
    if "#" in payload:
        body, _, sig = payload.rpartition("#")
        if not secret:
            return None
        expected = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()[:24]
        return body if hmac.compare_digest(sig, expected) else None
    return None if secret else payload


def parse_addon_payload(payload: str) -> dict | None:
    payload = _unsigned_invoice_payload(payload)
    if payload is None:
        return None
    m = re.fullmatch(
        r"addon:(channel1|posts100|posts500|ai100|ai500):(\d{1,19})"
        r"(?::([A-Z0-9_-]{2,32}):(\d{1,9}))?", payload)
    if not m:
        return None
    if int(m.group(2)) <= 0:
        return None
    return {"addon": m.group(1), "user_id": int(m.group(2)),
            "code": m.group(3) or "",
            "amount": int(m.group(4)) if m.group(4) else None}


PLAN_RANK = {"free": 0, "basic": 1, "pro": 2, "teams": 3,
             "agency": 4}


def _segment_keys(index: int) -> tuple[str, str]:
    """Storage keys for segment `index` (0 = running plan).

    A subscription is a chain of non-overlapping segments:
    plan/expires_at, then queued_plan/queued_expires_at, then
    queued2_*, queued3_* ... Each segment starts where the
    previous one ends, so a renewal/purchase made while a plan
    is queued can be appended after it instead of overlapping
    (and silently eating) the queued time."""
    if index == 0:
        return "plan", "expires_at"
    prefix = "queued" if index == 1 else f"queued{index}"
    return f"{prefix}_plan", f"{prefix}_expires_at"


def _raw_segments(sub) -> list:
    """[(plan, expiry)] as stored, junk/expired entries included."""
    out = []
    if not isinstance(sub, dict):
        return out
    for index in range(21):
        plan_key, expiry_key = _segment_keys(index)
        if plan_key not in sub and expiry_key not in sub:
            if index > 1:
                break
            continue
        out.append((sub.get(plan_key), parse_iso(sub.get(expiry_key))))
    return out


def _live_segments(sub, base: datetime) -> list:
    """Future segments in order: [[plan, expiry], ...].

    A segment whose expiry is not after the previous kept
    segment's expiry is already fully overlapped (legacy data
    from before queued time was preserved); it carries no
    recoverable duration and is dropped rather than widened."""
    kept = []
    for plan, expiry in _raw_segments(sub):
        if plan not in PLANS or plan == "free" \
                or not expiry or expiry <= base:
            continue
        if kept and expiry <= kept[-1][1]:
            continue
        kept.append([plan, expiry])
    return kept


def _store_segments(sub, segments: list) -> dict:
    """Write segments back, preserving unrelated stored fields."""
    result = dict(sub) if isinstance(sub, dict) else {}
    for index in range(21):
        for key in _segment_keys(index):
            result.pop(key, None)
    for index, (plan, expiry) in enumerate(segments):
        plan_key, expiry_key = _segment_keys(index)
        result[plan_key] = plan
        result[expiry_key] = iso(expiry)
    return result


def _merge_adjacent(segments: list) -> list:
    merged = []
    for plan, expiry in segments:
        if merged and merged[-1][0] == plan:
            merged[-1][1] = max(merged[-1][1], expiry)
        else:
            merged.append([plan, expiry])
    return merged


def _place_paid_segment(segments: list, plan_key: str, days: int,
                        base: datetime, replace_first: bool,
                        insert_before_queued: bool = False) -> list:
    """Add `days` of `plan_key` without eating queued time.

    - Renewing the running plan extends it and shifts every
      queued segment later by the same amount (durations kept).
    - Buying a higher plan upgrades the running segment now:
      a payment stacks the bought days on its remaining time,
      an owner grant replaces its remaining time with the
      granted days; queued segments shift by the same delta.
    - Buying more of the last (queued) plan extends that queue.
    - Any other (lower) plan is appended after the last queued
      segment, never overlapping it."""
    span = timedelta(days=days)
    if not segments:
        return [[plan_key, base + span]]
    first_plan, first_expiry = segments[0]
    if insert_before_queued \
            and PLAN_RANK[plan_key] > PLAN_RANK[first_plan]:
        # The running segment is itself a queued plan that has
        # come due; a higher owner grant runs first and shifts
        # it later instead of replacing (eating) its remainder.
        for segment in segments:
            segment[1] += span
        segments.insert(0, [plan_key, base + span])
    elif plan_key == first_plan:
        segments[0][1] = first_expiry + span
        for segment in segments[1:]:
            segment[1] += span
    elif PLAN_RANK[plan_key] > PLAN_RANK[first_plan]:
        new_expiry = (base + span if replace_first
                      else first_expiry + span)
        delta = new_expiry - first_expiry
        segments[0] = [plan_key, new_expiry]
        for segment in segments[1:]:
            segment[1] += delta
    elif plan_key == segments[-1][0]:
        segments[-1][1] += span
    else:
        segments.append([plan_key, segments[-1][1] + span])
    return _merge_adjacent(segments)


def effective_plan(sub: dict | None,
                   base: datetime | None = None) -> str:
    """Paid plan key while unexpired, otherwise free."""
    if not sub:
        return "free"
    base = base or datetime.now(timezone.utc)
    for plan, expiry in _raw_segments(sub):
        if plan in PLANS and plan != "free" \
                and expiry and expiry > base:
            return plan
    return "free"


def plan_limits(plan_key: str) -> dict:
    return PLANS.get(plan_key, PLANS["free"])


def within_limit(current: int, limit: int | None, adding: int = 1) -> bool:
    if isinstance(adding, bool) or not isinstance(adding, (int, float)) or adding < 0:
        return False
    return limit is None or current + adding <= limit


def renewed_expiry(sub: dict | None,
                   base: datetime | None = None,
                   days: int = SUBSCRIPTION_DAYS) -> datetime:
    """Renewal stacks: extend from current expiry if still active."""
    base = base or datetime.now(timezone.utc)
    expiry = parse_iso((sub or {}).get("expires_at"))
    start = expiry if expiry and expiry > base else base
    return start + timedelta(days=days)


def apply_payment(sub: dict | None, plan_key: str, charge_id: str,
                  base: datetime | None = None,
                  days: int = SUBSCRIPTION_DAYS) -> dict:
    if plan_key not in PLANS or plan_key == "free":
        raise ValueError("خطة مدفوعة غير معروفة")
    if isinstance(days, bool) or not isinstance(days, (int, float)) or days != days or days in (float("inf"), float("-inf")):
        raise ValueError("مدة غير صالحة")
    if days <= 0:
        raise ValueError("المدة لازم تكون موجبة")
    days = min(int(days), 4000)
    base = base or datetime.now(timezone.utc)
    # Never eat a queued plan: renewal/upgrade shifts the queue
    # later with its duration intact, a lower purchase queues
    # after it (audit fix: renewing the running plan used to
    # overlap the queued segment until it vanished).
    segments = _place_paid_segment(
        _live_segments(sub, base), plan_key, days, base,
        replace_first=False)
    result = _store_segments(sub, segments)
    result.pop("manual", None)
    result["last_charge_id"] = charge_id
    result["updated_at"] = iso(base)
    return result


def parse_invoice_payload(payload: str) -> tuple[str, int] | None:
    full = parse_invoice_payload_full(payload)
    return (full["plan"], full["user_id"]) if full else None


def parse_invoice_payload_full(payload: str) -> dict | None:
    m = re.fullmatch(
        r"sub:(basic|pro|teams|agency):(\d{1,19})(?::(year))?(?::([A-Z0-9_-]{2,32}):(\d{1,9}))?",
        _unsigned_invoice_payload(payload) or "")
    if not m:
        return None
    if int(m.group(2)) <= 0:
        return None
    return {"plan": m.group(1), "user_id": int(m.group(2)),
            "period": m.group(3) or "month",
            "code": m.group(4) or "",
            "amount": int(m.group(5)) if m.group(5) else None}


# ------------------------------------------- join our channels / ads
# After their first real use, free-plan users join our channels;
# paid plans and the owner/admin are exempt, and any future in-bot ads are shown to the
# free plan only.
FORCED_JOIN_CHANNELS = (
    {"username": "EnglishIdiomDaily",
     "title": "Daily English Idioms | تعبير إنجليزي يومي"},
    {"username": "Kahrabidia", "title": "كهربيديا | موسوعة الكهرباء"},
)
PAID_EXEMPTION_NOTE = ("الخطة المدفوعة تعفيك من الانضمام إلى "
                       "قنواتنا ومن الإعلانات.")


def needs_forced_join(plan_key: str) -> bool:
    """Only the free plan is gated; paid/owner plans are exempt."""
    return plan_key == "free"


def ads_visible(plan_key: str) -> bool:
    """Future in-bot ads are shown to the free plan only."""
    return plan_key == "free"


# ------------------------------------------------- anti-spam fair limits
# actions = button presses + messages per minute; schedules_per_hour =
# posts created per hour. Owner/admin are unlimited (handled in bot.py).
FAIR_LIMITS = {
    "free": {"actions_per_minute": 40, "schedules_per_hour": 30},
    "basic": {"actions_per_minute": 60, "schedules_per_hour": 120},
    "pro": {"actions_per_minute": 90, "schedules_per_hour": 400},
    "teams": {"actions_per_minute": 120, "schedules_per_hour": 1000},
    "agency": {"actions_per_minute": 180, "schedules_per_hour": 2000},
}


def fair_limit(plan_key: str, kind: str) -> int:
    return FAIR_LIMITS.get(str(plan_key or "").lower(),
                           FAIR_LIMITS["free"]).get(
        kind, FAIR_LIMITS["free"].get(kind, 0))


class RateLimiter:
    """Sliding-window limiter keyed by user; pure and testable."""

    def __init__(self):
        self._events: dict = {}

    def allow(self, key, limit: int, window_seconds: float = 60,
              base: datetime | None = None) -> bool:
        base = base or datetime.now(timezone.utc)
        cutoff = base - timedelta(seconds=window_seconds)
        if len(self._events) > 10000:
            for k in [k for k, ev in self._events.items()
                      if not ev or ev[-1] <= base - timedelta(hours=1)]:
                self._events.pop(k, None)
            # Bound memory without resetting a user at their limit:
            # evict expired, then oldest low-count keys first. A key
            # with many in-window events (at/near a limit) is kept.
            for k in [k for k, ev in self._events.items()
                      if k != key and (not ev or ev[-1] <= cutoff)]:
                if len(self._events) <= 10000:
                    break
                self._events.pop(k, None)
            if len(self._events) > 10000:
                _cands = sorted(
                    ((len([t for t in ev if t > cutoff]), ev[-1], k)
                     for k, ev in self._events.items()
                     if k != key and ev),
                    key=lambda x: (x[0], x[1]))
                for _count, _last, k in _cands:
                    if len(self._events) <= 10000 or _count > 2:
                        break
                    self._events.pop(k, None)
        events = [t for t in self._events.get(key, []) if t > cutoff]
        if len(events) >= limit:
            self._events[key] = events
            return False
        events.append(base)
        self._events[key] = events
        return True

    def retry_after_seconds(self, key, window_seconds: float = 60,
                            base: datetime | None = None) -> int:
        base = base or datetime.now(timezone.utc)
        events = self._events.get(key, [])
        if not events:
            return 0
        return max(1, int((events[0] + timedelta(seconds=window_seconds)
                           - base).total_seconds()) + 1)


# ------------------------------------------------- owner dashboard
def _doc_user_id(doc):
    if not isinstance(doc, dict):
        return None
    for field in ("user_id", "created_by", "added_by", "id"):
        value = doc.get(field)
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and value > 0:
            return value
        if isinstance(value, str) and value.strip().isdigit() \
                and int(value.strip()) > 0:
            return int(value.strip())
    return None


def _dicts(docs):
    return [d for d in (docs or []) if isinstance(d, dict)]


def owner_users(users, subscriptions, channels, posts,
                base: datetime | None = None) -> list[dict]:
    """Per-user rows for the owner, most recently active first.

    Only fields already stored on the user document are exposed
    (name/username/first_seen/last_seen) plus plan and counts.
    """
    base = base or datetime.now(timezone.utc)
    rows: dict[int, dict] = {}

    def row(uid: int) -> dict:
        return rows.setdefault(uid, {
            "id": uid, "username": "", "first_name": "",
            "plan": "free", "expires_at": "",
            "first_seen": "", "last_seen": "",
            "channels_count": 0, "posts_pending": 0, "banned": False,
            "posts_published": 0})

    for doc in _dicts(users):
        uid = _doc_user_id(doc)
        if not uid:
            continue
        r = row(uid)
        r["username"] = str(doc.get("username") or "").lstrip("@")
        r["first_name"] = str(doc.get("first_name") or "")
        r["first_seen"] = str(doc.get("first_seen") or "")
        r["last_seen"] = str(doc.get("last_seen") or "")
        r["banned"] = safe_bool(doc.get("banned"))
    for sub in _dicts(subscriptions):
        uid = _doc_user_id(sub)
        if not uid:
            continue
        r = row(uid)
        plan = effective_plan(sub, base)
        # Keep the strongest active plan if duplicates ever exist.
        order = list(PLANS)
        if order.index(plan) >= order.index(r["plan"]):
            r["plan"] = plan
            r["expires_at"] = (str(sub.get("expires_at") or "")
                               if plan != "free" else "")
    for ch in _dicts(channels):
        uid = ch.get("added_by")
        if uid is not None and str(uid).isdigit():
            row(int(uid))["channels_count"] += 1
    for post in _dicts(posts):
        uid = post.get("created_by")
        if uid is None or not str(uid).isdigit():
            continue
        if post.get("status") == "pending":
            row(int(uid))["posts_pending"] += 1
        elif post.get("status") == "published":
            row(int(uid))["posts_published"] += 1

    def sort_key(r):
        seen = parse_iso(r["last_seen"]) or parse_iso(r["first_seen"])
        return (seen is not None, seen or base, r["id"])

    return sorted(rows.values(), key=sort_key, reverse=True)


def owner_dashboard(users, subscriptions, payments, channels, posts,
                    logs, base: datetime | None = None) -> dict:
    """Aggregate users / subscriptions / revenue for the owner."""
    base = base or datetime.now(timezone.utc)
    user_ids = set()
    for docs in (users, subscriptions, payments):
        for doc in docs or []:
            uid = _doc_user_id(doc)
            if uid:
                user_ids.add(uid)
    for doc in list(channels or []) + list(posts or []):
        uid = _doc_user_id(doc)
        if uid:
            user_ids.add(uid)
    by_plan = {key: 0 for key in PLANS}
    # One user counts once, under their strongest active plan, even if
    # duplicate subscription docs exist (conversion must stay <=100).
    best: dict = {}
    for sub in _dicts(subscriptions):
        uid = _doc_user_id(sub)
        plan = effective_plan(sub, base)
        if not uid or plan == "free":
            continue
        if uid not in best or PLAN_RANK.get(plan, 0) > PLAN_RANK.get(
                best[uid][0], 0):
            best[uid] = (plan, sub)
    active_paid = len(best)
    expiring_7d = 0
    for plan, sub in best.values():
        by_plan[plan] += 1
        expiry = parse_iso(sub.get("expires_at"))
        if expiry and expiry <= base + timedelta(days=7):
            expiring_7d += 1
    by_plan["free"] = max(0, len(user_ids) - active_paid)
    total = len(user_ids)
    payments = _dicts(payments)
    # Refunded / refund-pending money is not revenue and not a
    # payment (audit fix); manual grants never were either.
    revenue_total = sum(safe_int(p.get("stars")) for p in payments
                        if not safe_bool(p.get("manual"))
                        and not is_refund_payment(p))
    revenue_30d = sum(
        safe_int(p.get("stars")) for p in payments
        if not safe_bool(p.get("manual"))
        and not is_refund_payment(p)
        and parse_iso(p.get("paid_at"))
        and parse_iso(p.get("paid_at")) >= base - timedelta(days=30))

    def _count(field, cutoff):
        return sum(1 for u in _dicts(users)
                   if (parse_iso(u.get(field)) or cutoff - timedelta(days=1))
                   >= cutoff)

    zone = tz(DEFAULT_TZ)
    local_base = base.astimezone(zone)
    today_start = datetime(local_base.year, local_base.month,
                           local_base.day, tzinfo=zone)
    status_counts = {"pending": 0, "published": 0, "failed": 0}
    for post in _dicts(posts):
        if post.get("status") in status_counts:
            status_counts[post["status"]] += 1
    return {
        "total_users": total,
        "new_users_7d": _count("first_seen", base - timedelta(days=7)),
        "new_users_30d": _count("first_seen", base - timedelta(days=30)),
        "active_today": _count("last_seen", today_start),
        "active_7d": _count("last_seen", base - timedelta(days=7)),
        "active_30d": _count("last_seen", base - timedelta(days=30)),
        "active_paid": active_paid,
        "conversion_rate": round(active_paid * 100 / total, 1) if total else 0.0,
        "expiring_7d": expiring_7d,
        "by_plan": by_plan,
        "plan_percentages": {
            key: round(count * 100 / total, 1) if total else 0.0
            for key, count in by_plan.items()},
        "avg_channels_per_user": (
            round(len(_dicts(channels)) / total, 2) if total else 0.0),
        "revenue_stars_total": revenue_total,
        "revenue_stars_30d": revenue_30d,
        "payments_count": sum(1 for p in payments
                                  if not safe_bool(p.get("manual"))
                                  and not is_refund_payment(p)),
        "channels": len(_dicts(channels)),
        "posts": status_counts,
        "published_logs": sum(1 for log in _dicts(logs)
                              if log.get("status") == "published"),
        "failed_logs": sum(1 for log in _dicts(logs)
                           if log.get("status") == "failed"),
    }


def plan_category_stats(user_rows, payments, ai_usage, month: str,
                        channels=(), templates=(), media=(),
                        ai_caps=None, base=None) -> dict:
    """Per-plan owner statistics (Khaled 2027-01-01: فرز لكل فئة
    والكل، كل البيانات الممكنة مرتبة). Each category: users,
    channels, groups, pending scheduled, published, smart
    requests used/left this month, templates, media, revenue,
    expiring within 7 days, active today, new in 7 days, banned.
    Revenue by the payment's own plan when known, else payer's
    current plan; manual grants excluded. Malformed docs never
    crash or widen a category."""
    base = base or datetime.now(timezone.utc)
    fields = ("users", "channels", "groups", "pending", "published",
              "ai_month", "ai_left", "templates", "media", "revenue",
              "expiring_7d", "active_today", "new_7d", "banned")
    cats = {key: {f: 0 for f in fields} for key in PLANS}
    plan_of = {}
    today = base.date()
    for r in _dicts(user_rows):
        uid = _doc_user_id({"id": r.get("id")})
        if not uid or uid in plan_of:
            continue
        plan = str(r.get("plan") or "free").strip().lower()
        if plan not in PLANS:
            plan = "free"
        plan_of[uid] = plan
        c = cats[plan]
        c["users"] += 1
        c["pending"] += max(0, safe_int(r.get("posts_pending")))
        c["published"] += max(0, safe_int(r.get("posts_published")))
        if safe_bool(r.get("banned")):
            c["banned"] += 1
        expiry = parse_iso(r.get("expires_at"))
        if plan != "free" and expiry and \
                base <= expiry <= base + timedelta(days=7):
            c["expiring_7d"] += 1
        seen = parse_iso(r.get("last_seen"))
        if seen and seen.date() == today:
            c["active_today"] += 1
        first = parse_iso(r.get("first_seen"))
        if first and first >= base - timedelta(days=7):
            c["new_7d"] += 1
    for ch in _dicts(channels):
        plan = plan_of.get(safe_int(ch.get("added_by")))
        if not plan:
            continue
        if str(ch.get("chat_type") or "") in ("group", "supergroup"):
            cats[plan]["groups"] += 1
        else:
            cats[plan]["channels"] += 1
    for name, docs in (("templates", templates), ("media", media)):
        for d in _dicts(docs):
            plan = plan_of.get(safe_int(d.get("added_by")))
            if plan:
                cats[plan][name] += 1
    for d in _dicts(ai_usage):
        if str(d.get("day") or "") != str(month):
            continue
        plan = plan_of.get(safe_int(d.get("user_id")))
        if plan:
            cats[plan]["ai_month"] += max(
                0, safe_int(d.get("credits") or d.get("count")))
    caps = ai_caps or {}
    for key, c in cats.items():
        cap = max(0, safe_int(caps.get(key))) * c["users"]
        c["ai_left"] = max(0, cap - c["ai_month"])
    for pay in _dicts(payments):
        if safe_bool(pay.get("manual")) or is_refund_payment(pay):
            continue
        plan = str(pay.get("plan") or "").strip().lower()
        if plan not in PLANS:
            plan = plan_of.get(safe_int(pay.get("user_id")), "free")
        cats[plan]["revenue"] += safe_int(pay.get("stars"))
    total = {f: sum(c[f] for c in cats.values()) for f in fields}
    return {"categories": cats, "all": total}


def csv_safe_cell(value):
    if isinstance(value, str) and (value[:1] in ("\t", "\r") or value.lstrip(" \t\r")[:1] in ("=", "+", "-", "@", "|", "%")):
        return "'" + value
    return value


class _SafeCsvWriter:
    def __init__(self, writer):
        self._writer = writer
    def writerow(self, row):
        return self._writer.writerow([csv_safe_cell(v) for v in row])


def stats_export_csv(dashboard: dict, payments, users=None,
                     codes=None, entries=None) -> str:
    # entries: optional {code: {"sales": [...], "payouts": [...]}}
    # split-ledger rows (list_code_entries); without it the legacy
    # embedded lists are exported exactly as before.
    """Owner stats export: summary, plans, users, then payments."""
    out = io.StringIO()
    writer = _SafeCsvWriter(csv.writer(out, lineterminator="\n"))
    writer.writerow(["section", "key", "value"])
    for key in ("total_users", "new_users_7d", "new_users_30d",
                "active_today", "active_7d", "active_30d",
                "active_paid", "conversion_rate", "expiring_7d",
                "avg_channels_per_user",
                "revenue_stars_total", "revenue_stars_30d",
                "payments_count", "channels", "published_logs",
                "failed_logs"):
        writer.writerow(["summary", key, dashboard.get(key, 0)])
    for plan, count in (dashboard.get("by_plan") or {}).items():
        writer.writerow(["plan", plan, count])
    for plan, pct in (dashboard.get("plan_percentages") or {}).items():
        writer.writerow(["plan_percentage", plan, pct])
    for status, count in (dashboard.get("posts") or {}).items():
        writer.writerow(["posts", status, count])
    writer.writerow(["id", "username", "first_name", "plan",
                     "expires_at", "first_seen", "last_seen",
                     "channels_count"])
    for u in users or []:
        if not isinstance(u, dict):
            continue
        writer.writerow([u.get(k, "") for k in (
            "id", "username", "first_name", "plan", "expires_at",
            "first_seen", "last_seen", "channels_count")])
    writer.writerow(["payment_id", "user_id", "plan", "stars", "paid_at",
                     "discount_code", "referral_code",
                     "affiliate_name", "commission_stars"])
    for p in payments or []:
        if not isinstance(p, dict):
            continue
        writer.writerow([p.get(k, "") for k in
                         ("id", "user_id", "plan", "stars", "paid_at",
                          "discount_code", "referral_code",
                          "affiliate_name", "commission_stars")])
    writer.writerow(["referral_code", "affiliate_name",
                     "affiliate_username", "affiliate_user_id",
                     "discount_type", "discount_value",
                     "commission_type", "commission_value", "active",
                     "paying_users", "sales_count", "gross_stars",
                     "commission_total", "commission_paid",
                     "commission_remaining"])
    for code in codes or []:
        if not is_referral_code(code):
            continue
        stats = referral_stats(code)
        writer.writerow([
            code.get("code", ""), code.get("affiliate_name", ""),
            code.get("affiliate_username", ""),
            code.get("affiliate_user_id", ""), code.get("type", ""),
            code.get("value", 0), code.get("commission_type", ""),
            code.get("commission_value", 0),
            bool(code.get("active", True)), stats["paying_users"],
            stats["sales_count"], stats["gross_stars"],
            stats["commission_total"], stats["commission_paid"],
            stats["commission_remaining"]])
    writer.writerow(["referral_sale_charge_id", "referral_code",
                     "affiliate_name", "user_id", "username", "plan",
                     "amount_stars", "commission_stars", "at"])
    for code in codes or []:
        if not is_referral_code(code):
            continue
        split = (entries or {}).get(code.get("code")) or {}
        for sale in split.get("sales") \
                if split.get("sales") is not None \
                else code.get("referral_sales") or []:
            if not isinstance(sale, dict):
                continue
            writer.writerow([
                sale.get("charge_id", ""), code.get("code", ""),
                code.get("affiliate_name", ""), sale.get("user_id", ""),
                sale.get("username", ""), sale.get("plan", ""),
                sale.get("amount", 0), sale.get("commission", 0),
                sale.get("at", "")])
    writer.writerow(["commission_payout_id", "referral_code",
                     "affiliate_name", "amount_stars", "at"])
    for code in codes or []:
        if not is_referral_code(code):
            continue
        split = (entries or {}).get(code.get("code")) or {}
        for payout in split.get("payouts") \
                if split.get("payouts") is not None \
                else code.get("commission_payouts") or []:
            if not isinstance(payout, dict):
                continue
            writer.writerow([
                payout.get("id", ""), code.get("code", ""),
                code.get("affiliate_name", ""),
                payout.get("amount", 0), payout.get("at", "")])
    return out.getvalue()

def search_owner_users(rows, query: str) -> list[dict]:
    """Match owner user rows by id, @username or first name."""
    q = (query or "").strip().lstrip("@").lower()
    if not q:
        return []
    out = []
    for r in rows or []:
        if (q == str(r.get("id"))
                or q in str(r.get("username") or "").lower()
                or q in str(r.get("first_name") or "").lower()):
            out.append(r)
    return out


def broadcast_audience(rows, audience: str, owner_ids=()) -> list[int]:
    """Recipient ids for a broadcast; owners and banned excluded.

    Stored junk never crashes it and never widens the audience: rows
    without a positive integer id are skipped, duplicates collapse,
    an unknown plan is NOT paid, and banned='false' is not banned.
    """
    owners = {safe_int(x) for x in owner_ids or ()}
    audience = str(audience or "").strip().lower()
    out, seen = [], set()
    for r in _dicts(rows):
        uid = _doc_user_id({"id": r.get("id")})
        if not uid or uid in owners or uid in seen:
            continue
        if safe_bool(r.get("banned")):
            continue
        plan = str(r.get("plan") or "free").strip().lower()
        if plan not in PLANS:
            plan = "free"
        if audience == "all" or plan == audience or (
                audience == "paid" and plan != "free"):
            seen.add(uid)
            out.append(uid)
    return out


def grant_subscription(sub: dict | None, plan_key: str, days: int,
                       base: datetime | None = None) -> dict:
    """Manual grant/extend: same active plan stacks, else replaces."""
    if plan_key not in PLANS or plan_key == "free":
        raise ValueError("خطة مدفوعة غير معروفة")
    if isinstance(days, bool) or not isinstance(days, (int, float)) or days != days or days in (float("inf"), float("-inf")):
        raise ValueError("مدة غير صالحة")
    if days <= 0:
        raise ValueError("المدة لازم تكون موجبة")
    days = min(int(days), 4000)
    if days <= 0:
        raise ValueError("المدة لازم تكون موجبة")
    base = base or datetime.now(timezone.utc)
    # Same queue preservation as a payment; only the upgrade
    # rule differs (a grant replaces the running segment's
    # remaining time instead of stacking on it, as before).
    running_expiry = parse_iso((sub or {}).get("expires_at"))
    running_live = (sub or {}).get("plan") in PLANS \
        and (sub or {}).get("plan") != "free" \
        and running_expiry and running_expiry > base
    segments = _place_paid_segment(
        _live_segments(sub, base), plan_key, days, base,
        replace_first=True,
        insert_before_queued=not running_live)
    result = _store_segments(sub, segments)
    result["manual"] = True
    result["updated_at"] = iso(base)
    return result


def cancel_subscription(base: datetime | None = None) -> dict:
    base = base or datetime.now(timezone.utc)
    return {"plan": "free", "expires_at": iso(base),
            "manual": True, "cancelled_at": iso(base),
            "updated_at": iso(base)}


def period_stats(users, payments, posts, logs,
                 base: datetime | None = None) -> dict:
    """Growth / revenue / publishing for 1, 7 and 30 day windows."""
    base = base or datetime.now(timezone.utc)
    out = {}
    for days in (1, 7, 30):
        cutoff = base - timedelta(days=days)
        out[days] = {
            "new_users": sum(
                1 for u in _dicts(users)
                if (parse_iso(u.get("first_seen")) or cutoff) >= cutoff
                and parse_iso(u.get("first_seen"))),
            "revenue_stars": sum(
                safe_int(p.get("stars")) for p in _dicts(payments)
                if not safe_bool(p.get("manual"))
                and not is_refund_payment(p)
                and parse_iso(p.get("paid_at"))
                and parse_iso(p.get("paid_at")) >= cutoff),
            "payments": sum(
                1 for p in _dicts(payments)
                if not safe_bool(p.get("manual"))
                and not is_refund_payment(p)
                and parse_iso(p.get("paid_at"))
                and parse_iso(p.get("paid_at")) >= cutoff),
            "posts_created": sum(
                1 for p in _dicts(posts)
                if parse_iso(p.get("created_at"))
                and parse_iso(p.get("created_at")) >= cutoff),
            "posts_published": sum(
                1 for log in _dicts(logs)
                if log.get("status") == "published"
                and parse_iso(log.get("published_at"))
                and parse_iso(log.get("published_at")) >= cutoff),
        }
    return out


def top_channels(channels, posts, limit: int = 5) -> list[dict]:
    counts: dict = {}
    for post in _dicts(posts):
        if post.get("status") == "published":
            key = post.get("channel_id")
            counts[key] = counts.get(key, 0) + 1
    rows = [{"title": ch.get("title") or str(ch.get("chat_id")),
             "username": ch.get("username") or "",
             "published": counts.get(ch.get("chat_id"), 0),
             "added_by": ch.get("added_by")}
            for ch in _dicts(channels)]
    rows.sort(key=lambda r: r["published"], reverse=True)
    return rows[:limit]


def top_publishers(rows, limit: int = 5) -> list[dict]:
    return sorted(rows or [],
                  key=lambda r: r.get("posts_published", 0),
                  reverse=True)[:limit]


def subscription_expiry_lists(subscriptions, rows,
                              base: datetime | None = None) -> dict:
    """Expiring within 7 days + expired within the last 30 days."""
    base = base or datetime.now(timezone.utc)
    by_id = {_doc_user_id({"id": r.get("id")}): r for r in _dicts(rows)
             if _doc_user_id({"id": r.get("id")})}
    expiring, expired = [], []
    for sub in _dicts(subscriptions):
        uid = _doc_user_id(sub)
        expiry = parse_iso(sub.get("expires_at"))
        if not uid or not expiry or sub.get("plan") not in PLANS \
                or sub.get("plan") == "free":
            continue
        item = {**by_id.get(uid, {"id": uid, "username": "",
                                  "first_name": ""}),
                "plan": sub["plan"], "expires_at": sub.get("expires_at")}
        if base < expiry <= base + timedelta(days=7):
            expiring.append(item)
        elif base - timedelta(days=30) <= expiry <= base:
            expired.append(item)
    expiring.sort(key=lambda r: r["expires_at"])
    expired.sort(key=lambda r: r["expires_at"], reverse=True)
    return {"expiring": expiring, "expired": expired}


def is_refund_payment(payment) -> bool:
    """Money that did not stay: refunded, or refund on its way.

    Owner revenue/statistics exclude both (audit fix); a
    refund_pending charge was never granted, so counting it
    overstated revenue until the sweep settled it."""
    if not isinstance(payment, dict):
        return False
    return (str(payment.get("type") or "").strip().lower() == "refund"
            or str(payment.get("status") or "").strip().lower()
            in ("refunded", "refund_pending")
            or safe_int(payment.get("stars")) < 0)


def users_export_csv(rows) -> str:
    out = io.StringIO()
    writer = _SafeCsvWriter(csv.writer(out, lineterminator="\n"))
    writer.writerow(["id", "username", "first_name", "plan",
                     "expires_at", "first_seen", "last_seen",
                     "channels_count", "posts_pending",
                     "posts_published", "banned"])
    for u in rows or []:
        writer.writerow([u.get(k, "") for k in (
            "id", "username", "first_name", "plan", "expires_at",
            "first_seen", "last_seen", "channels_count",
            "posts_pending", "posts_published", "banned")])
    return out.getvalue()


# ------------------------------------------------- discount codes
DISCOUNT_TYPES = ("percent", "fixed", "final", "free", "none")
COMMISSION_TYPES = ("percent", "fixed")
DISCOUNT_AUDIENCES = ("all", "new", "first_paid", "specific")


def normalize_discount_code(value: str) -> str:
    return re.sub(r"\s+", "", (value or "")).upper()


def valid_discount_code(value: str) -> bool:
    return bool(re.fullmatch(r"[A-Z0-9_-]{4,32}",
                             normalize_discount_code(value)))


def compute_discount_price(code: dict, base_price: int) -> int:
    """Final Stars price; never below 1 unless explicitly free."""
    kind = code.get("type")
    value = safe_int(code.get("value"))
    if kind == "free":
        return 0
    if kind == "none":
        return base_price
    if kind == "percent":
        pct = min(100, max(0, value))
        price = int(base_price * (100 - pct) / 100 + 0.5)
    elif kind == "fixed":
        price = base_price - value
    elif kind == "final":
        price = value
    else:
        price = base_price
    floor = max(1, safe_int(code.get("min_price"), 1) or 1)
    return min(base_price, max(floor, price))


def validate_discount(code: dict | None, plan_key: str, user_id: int,
                      username: str = "", used_by_user: int = 0,
                      is_new: bool = False, is_first_paid: bool = False,
                      base: datetime | None = None,
                      base_price: int | None = None):
    """Return (ok, error_key, final_price).

    base_price overrides the plan price (add-on packs); a code
    restricted to specific plans does not apply to add-ons.
    """
    base = base or datetime.now(timezone.utc)
    if base_price is None:
        base_price = PLANS.get(plan_key, PLANS["free"])["stars"]
    if not code:
        return False, "not_found", base_price
    if not safe_bool(code.get("active", True)):
        return False, "inactive", base_price
    starts = parse_iso(code.get("starts_at"))
    ends = parse_iso(code.get("ends_at"))
    if starts and base < starts:
        return False, "not_started", base_price
    if ends and base > ends:
        return False, "expired", base_price
    plans = code.get("plans") or []
    if isinstance(plans, str):
        plans = [plans]  # exact match, never substring (sim 12:58)
    elif not isinstance(plans, (list, tuple)):
        plans = []
    if plans and plan_key not in plans:
        return False, "plan_not_included", base_price
    total_limit = safe_int(code.get("total_limit"))
    if total_limit and safe_int(code.get("used_count")) >= total_limit:
        return False, "exhausted", base_price
    per_user = safe_int(code.get("per_user_limit"))
    if per_user and used_by_user >= per_user:
        return False, "already_used", base_price
    audience = code.get("audience") or "all"
    if audience == "new" and not is_new:
        return False, "new_only", base_price
    if audience == "first_paid" and not is_first_paid:
        return False, "first_only", base_price
    if audience == "specific":
        target = str(code.get("specific_user") or "").strip().lstrip("@")
        if not target or target.lower() not in (str(user_id),
                                  (username or "").lower()):
            return False, "specific_only", base_price
    return True, "", compute_discount_price(code, base_price)


def discount_used_by_user(code: dict, user_id: int) -> int:
    return sum(1 for r in code.get("redemptions") or []
               if isinstance(r, dict)
               and safe_int(r.get("user_id")) == safe_int(user_id))


def redeem_discount(code: dict, user_id: int, plan_key: str,
                    price_before: int, price_after: int,
                    charge_id: str,
                    base: datetime | None = None) -> tuple[dict, bool]:
    """Consume once per charge_id. Returns (updated_code, consumed)."""
    redemptions = [r for r in code.get("redemptions") or []
                   if isinstance(r, dict)]
    if any(r.get("charge_id") == charge_id
           and (charge_id or (r.get("user_id") == safe_int(user_id)
                              and r.get("plan") == plan_key))
           for r in redemptions):
        return code, False
    base = base or datetime.now(timezone.utc)
    redemptions.append({
        "user_id": safe_int(user_id), "plan": plan_key,
        "price_before": safe_int(price_before),
        "price_after": safe_int(price_after),
        "charge_id": charge_id, "at": iso(base)})
    # used_count must never shrink when the embedded list was
    # migrated out to split docs (len would reset the total
    # limit); keep whichever count is larger.
    updated = {**code, "redemptions": redemptions,
               "used_count": max(len(redemptions),
                                 safe_int(code.get("used_count")) + 1),
               "updated_at": iso(base)}
    return updated, True


def is_referral_code(code: dict | None) -> bool:
    return bool(code and code.get("referral"))


def compute_commission(code: dict, amount: int) -> int:
    """Commission in Stars from the actual amount paid after discount."""
    amount = max(0, safe_int(amount))
    value = max(0, safe_int(code.get("commission_value")))
    if not amount or not value:
        return 0
    if code.get("commission_type") == "percent":
        return int(amount * min(100, value) / 100 + 0.5)
    if code.get("commission_type") == "fixed":
        return min(value, amount)  # never owe more than was paid
    return 0


def _same_affiliate(code: dict, user_id: int, username: str = "") -> bool:
    affiliate_id = code.get("affiliate_user_id")
    if affiliate_id not in (None, "") and str(affiliate_id).isdigit() \
            and int(affiliate_id) == safe_int(user_id):
        return True
    affiliate_username = str(
        code.get("affiliate_username") or "").strip().lstrip("@").lower()
    return bool(affiliate_username and username
                and affiliate_username == username.strip().lstrip("@").lower())


def record_referral_sale(code: dict, user_id: int, username: str,
                         plan_key: str, amount: int, charge_id: str,
                         base: datetime | None = None):
    """Record one commission per real Stars charge.

    Returns (updated_code, sale_or_None). Free/manual payments never call
    this from the bot, amount<=0 is rejected here too, and the affiliate
    cannot earn from their own purchase when identified by id/username.
    """
    if not isinstance(code, dict):
        return code, None
    identified = bool(str(code.get("affiliate_user_id") or "").strip()
                      or str(code.get("affiliate_username") or "").strip())
    if not is_referral_code(code) or safe_int(amount) <= 0 \
            or not identified or _same_affiliate(code, user_id, username):
        return code, None
    sales = _dicts(code.get("referral_sales")
                   if isinstance(code.get("referral_sales"), list) else [])
    if any(s.get("charge_id") == charge_id for s in sales):
        return code, None
    base = base or datetime.now(timezone.utc)
    first = [parse_iso(s.get("at")) for s in sales
             if safe_int(s.get("user_id")) == safe_int(user_id)]
    first = [f for f in first if f]
    if first and base > min(first) + timedelta(days=90):
        return code, None  # partner commission: first 3 months only
    commission = compute_commission(code, safe_int(amount))
    sale = {
        "charge_id": charge_id, "user_id": safe_int(user_id),
        "username": (username or "").lstrip("@"), "plan": plan_key,
        "amount": safe_int(amount), "commission": commission,
        "commission_type": code.get("commission_type") or "",
        "commission_value": safe_int(code.get("commission_value")),
        "affiliate_name": code.get("affiliate_name") or "",
        "at": iso(base)}
    sales.append(sale)
    updated = {**code, "referral_sales": sales, "updated_at": iso(base)}
    return updated, sale


def _ledger_agg(code) -> dict:
    """Aggregates of split-out ledger entries (see split-ledger
    section below).  Legacy embedded lists are counted on top by
    referral_stats, so pre/post-migration docs both read right."""
    agg = code.get("ledger_agg") if isinstance(code, dict) else None
    agg = agg if isinstance(agg, dict) else {}
    return {key: max(0, safe_int(agg.get(key))) for key in (
        "redemptions_count", "sales_count", "gross_stars",
        "commission_total", "paying_users", "commission_paid")}


def referral_stats(code) -> dict:
    if not isinstance(code, dict):
        code = {}
    sales = [s for s in _dicts(
        code.get("referral_sales")
        if isinstance(code.get("referral_sales"), list) else [])
        if not is_refund_payment(s)]
    payouts = _dicts(code.get("commission_payouts")
                     if isinstance(code.get("commission_payouts"), list)
                     else [])
    agg = _ledger_agg(code)
    total = agg["commission_total"] + sum(
        max(0, safe_int(s.get("commission"))) for s in sales)
    paid = agg["commission_paid"] + sum(
        max(0, safe_int(p.get("amount"))) for p in payouts)
    return {
        # Split-entry buyers already in legacy sales are not
        # counted in agg (apply_discount_tx rule), so adding the
        # legacy distinct set never double-counts a buyer.
        "paying_users": agg["paying_users"] + len(
            {safe_int(s.get("user_id")) for s in sales
             if safe_int(s.get("user_id"))}),
        "sales_count": agg["sales_count"] + len(sales),
        "gross_stars": agg["gross_stars"] + sum(
            max(0, safe_int(s.get("amount"))) for s in sales),
        "commission_total": total,
        "commission_paid": paid,
        "commission_remaining": max(0, total - paid),
    }


def record_commission_payout(code: dict, amount: int, payout_id: str,
                             base: datetime | None = None):
    """Record a full/partial payout once; never above the remaining due."""
    if not isinstance(code, dict):
        return code, None
    payouts = _dicts(code.get("commission_payouts")
                     if isinstance(code.get("commission_payouts"), list)
                     else [])
    if any(p.get("id") == payout_id for p in payouts):
        return code, None
    amount = safe_int(amount)
    if amount <= 0 or amount > referral_stats(code)["commission_remaining"]:
        return code, None
    base = base or datetime.now(timezone.utc)
    payout = {"id": payout_id, "amount": amount, "at": iso(base)}
    payouts.append(payout)
    return {**code, "commission_payouts": payouts,
            "updated_at": iso(base)}, payout


# ------------------------------------------- split discount ledgers
# redemptions / referral_sales / commission_payouts used to live as
# lists inside the discount_codes doc: with thousands of uses that
# one document approaches Firestore's 1 MiB cap and every payment
# rewrites the whole history.  Split form: one doc per entry in
# discount_redemptions / referral_sales / commission_payouts, a
# per-(code,user) counter in discount_user_counts, a per-(code,
# buyer) marker in referral_buyers, and running totals in the code
# doc's ledger_agg.  Entry ids are deterministic hashes of
# (kind, code, charge/payout id), so replays, double-taps and a
# re-run migration all land on the same doc instead of duplicating.
# Legacy embedded lists keep working: referral_stats adds them on
# top of ledger_agg, apply_discount_tx dedupes against both, and
# migrate_discount_code copies then strips them.  The old pure
# functions above stay for compatibility but still append to the
# embedded lists; new callers should use the tx functions here.
LEDGER_COLLECTIONS = {"redemptions": "discount_redemptions",
                      "sales": "referral_sales",
                      "payouts": "commission_payouts"}


def _ledger_key(value, label):
    if not isinstance(value, str) or not value.strip() \
            or len(value) > 200 \
            or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError(label)
    return value.strip()


def _checked_code_name(code_name):
    name = normalize_discount_code(
        code_name if isinstance(code_name, str) else "")
    if not valid_discount_code(name):
        raise ValueError("كود خصم غير صالح")
    return name


def _entry_id(kind, code_name, key):
    digest = hashlib.sha256(
        f"{kind}\x00{code_name}\x00{key}".encode()).hexdigest()
    return f"{kind[:4]}_{digest}"


def discount_entry_id(kind, code_name, key):
    """Deterministic doc id for one ledger entry."""
    if kind not in LEDGER_COLLECTIONS:
        raise ValueError("نوع قيد غير معروف")
    return _entry_id(kind, _checked_code_name(code_name),
                     _ledger_key(key, "معرّف قيد غير صالح"))


def discount_user_count_id(code_name, user_id):
    return _entry_id("count", _checked_code_name(code_name),
                     str(safe_int(user_id)))


def referral_buyer_id(code_name, user_id):
    return _entry_id("buyer", _checked_code_name(code_name),
                     str(safe_int(user_id)))


def discount_tx_keys(code_name, charge_id, user_id):
    """Extra transact_docs keys for one discounted payment, to be
    added to the caller's existing payment transaction keys."""
    name = _checked_code_name(code_name)
    charge = _ledger_key(charge_id, "معرّف دفع غير صالح")
    if safe_int(user_id) <= 0:
        raise ValueError("معرّف مستخدم غير صالح")
    return [("discount_codes", name),
            ("discount_redemptions",
             _entry_id("redemptions", name, charge)),
            ("referral_sales", _entry_id("sales", name, charge)),
            ("discount_user_counts",
             discount_user_count_id(name, user_id)),
            ("referral_buyers", referral_buyer_id(name, user_id))]


def discount_used_by_user_tx(current, code_name, user_id) -> int:
    """Per-user use count inside a transaction snapshot: split
    counter when present, else the legacy embedded list."""
    name = _checked_code_name(code_name)
    counter = current.get(
        ("discount_user_counts", discount_user_count_id(name, user_id)))
    if isinstance(counter, dict):
        return (max(0, safe_int(counter.get("legacy_count")))
                + max(0, safe_int(counter.get("new_count"))))
    code = current.get(("discount_codes", name)) or {}
    return discount_used_by_user(code, user_id)


def _legacy_list(code, field):
    value = code.get(field) if isinstance(code, dict) else None
    return _dicts(value) if isinstance(value, list) else []


def apply_discount_tx(current, code_name, user_id, username,
                      plan_key, price_before, price_after, charge_id,
                      base=None):
    """Consume a discount (+ referral sale) inside the caller's
    transaction.  Pure over the `current` snapshot: returns
    (updates, result) to merge into the caller's own updates, so
    payment + redemption + sale commit or roll back together.
    Nothing is appended to the code doc's embedded lists."""
    name = _checked_code_name(code_name)
    charge = _ledger_key(charge_id, "معرّف دفع غير صالح")
    uid = safe_int(user_id)
    if uid <= 0 or isinstance(user_id, bool) \
            or isinstance(price_before, (bool, float)) \
            or isinstance(price_after, (bool, float)):
        raise ValueError("معرّف مستخدم غير صالح")
    username = username if isinstance(username, str) else ""
    code = current.get(("discount_codes", name))
    if not isinstance(code, dict):
        return {}, {"consumed": False, "reason": "not_found",
                    "sale": None}
    red_key = ("discount_redemptions",
               _entry_id("redemptions", name, charge))
    legacy_red = _legacy_list(code, "redemptions")
    if current.get(red_key) is not None or any(
            r.get("charge_id") == charge for r in legacy_red):
        return {}, {"consumed": False, "reason": "duplicate",
                    "sale": None}
    base = base or datetime.now(timezone.utc)
    agg = _ledger_agg(code)
    updates = {}
    redemption = {"id": red_key[1], "code": name, "user_id": uid,
                  "plan": str(plan_key)[:32],
                  "price_before": max(0, safe_int(price_before)),
                  "price_after": max(0, safe_int(price_after)),
                  "charge_id": charge, "at": iso(base)}
    updates[red_key] = redemption
    agg["redemptions_count"] += 1
    count_key = ("discount_user_counts",
                 discount_user_count_id(name, uid))
    counter = current.get(count_key)
    if isinstance(counter, dict):
        legacy_count = max(0, safe_int(counter.get("legacy_count")))
        new_count = max(0, safe_int(counter.get("new_count"))) + 1
    else:
        # First split use before migration: seed the legacy part
        # from the embedded list so per-user limits stay exact.
        legacy_count = discount_used_by_user(code, uid)
        new_count = 1
    updates[count_key] = {"id": count_key[1], "code": name,
                          "user_id": uid,
                          "legacy_count": legacy_count,
                          "new_count": new_count,
                          "updated_at": iso(base)}
    sale = None
    legacy_sales = _legacy_list(code, "referral_sales")
    identified = bool(str(code.get("affiliate_user_id") or "").strip()
                      or str(code.get("affiliate_username")
                             or "").strip())
    if is_referral_code(code) and safe_int(price_after) > 0 \
            and identified \
            and not _same_affiliate(code, uid, username) \
            and not any(s.get("charge_id") == charge
                        for s in legacy_sales):
        buyer_key = ("referral_buyers", referral_buyer_id(name, uid))
        buyer = current.get(buyer_key)
        buyer = buyer if isinstance(buyer, dict) else None
        firsts = [parse_iso(s.get("at")) for s in legacy_sales
                  if safe_int(s.get("user_id")) == uid]
        if buyer and parse_iso(buyer.get("first_at")):
            firsts.append(parse_iso(buyer.get("first_at")))
        firsts = [f for f in firsts if f]
        if not (firsts and base > min(firsts) + timedelta(days=90)):
            commission = compute_commission(
                code, safe_int(price_after))
            sale_key = ("referral_sales",
                        _entry_id("sales", name, charge))
            if current.get(sale_key) is None:
                sale = {"id": sale_key[1], "code": name,
                        "charge_id": charge, "user_id": uid,
                        "username": (username or "").lstrip("@")[:64],
                        "plan": str(plan_key)[:32],
                        "amount": safe_int(price_after),
                        "commission": commission,
                        "commission_type":
                            code.get("commission_type") or "",
                        "commission_value":
                            safe_int(code.get("commission_value")),
                        "affiliate_name":
                            str(code.get("affiliate_name") or "")[:120],
                        "at": iso(base)}
                updates[sale_key] = sale
                agg["sales_count"] += 1
                agg["gross_stars"] += sale["amount"]
                agg["commission_total"] += commission
                in_legacy = any(
                    safe_int(s.get("user_id")) == uid
                    and not is_refund_payment(s)
                    for s in legacy_sales)
                if buyer is None and not in_legacy:
                    agg["paying_users"] += 1
                first_at = min(firsts) if firsts else base
                updates[buyer_key] = {
                    "id": buyer_key[1], "code": name, "user_id": uid,
                    "first_at": iso(first_at),
                    "legacy_sales": max(
                        0, safe_int((buyer or {}).get("legacy_sales"))),
                    "new_sales": max(
                        0, safe_int((buyer or {}).get("new_sales"))) + 1,
                    "updated_at": iso(base)}
    updated = {**code, "ledger_agg": agg, "updated_at": iso(base),
               "used_count": max(
                   safe_int(code.get("used_count")) + 1,
                   agg["redemptions_count"] + len(legacy_red))}
    updates[("discount_codes", name)] = updated
    return updates, {"consumed": True, "reason": "", "sale": sale,
                     "redemption": redemption, "code": updated}


def record_commission_payout_tx(store, code_name, amount, payout_id,
                                base=None):
    """Record a commission payout as its own doc, atomically with
    the code totals.  Returns (payout_or_None, reason); a repeated
    payout_id is a duplicate, never a second payment record."""
    name = _checked_code_name(code_name)
    pid = _ledger_key(payout_id, "معرّف دفع عمولة غير صالح")
    if isinstance(amount, (bool, float)):
        raise ValueError("مبلغ دفع عمولة غير صالح")
    amount = safe_int(amount)
    base = base or datetime.now(timezone.utc)
    entry_key = ("commission_payouts", _entry_id("payouts", name, pid))

    def fn(current):
        code = current.get(("discount_codes", name))
        if not isinstance(code, dict) or not is_referral_code(code):
            return {}, (None, "not_found")
        if current.get(entry_key) is not None or any(
                p.get("id") == pid
                for p in _legacy_list(code, "commission_payouts")):
            return {}, (None, "duplicate")
        if amount <= 0 or amount > referral_stats(
                code)["commission_remaining"]:
            return {}, (None, "amount")
        payout = {"id": entry_key[1], "code": name,
                  "payout_id": pid, "amount": amount, "at": iso(base)}
        agg = _ledger_agg(code)
        agg["commission_paid"] += amount
        updated = {**code, "ledger_agg": agg, "updated_at": iso(base)}
        return {entry_key: payout,
                ("discount_codes", name): updated}, (payout, "")

    return store.transact_docs(
        [("discount_codes", name), entry_key], fn)


def list_code_entries(store, code_name, kind, limit=15):
    """Latest ledger entries for display/export: split docs merged
    with any not-yet-migrated legacy list, deduped by charge /
    payout id (split wins), newest first.  Isolation: only this
    code's entries are read (filtered query, not a full scan)."""
    name = _checked_code_name(code_name)
    if kind not in LEDGER_COLLECTIONS:
        raise ValueError("نوع قيد غير معروف")
    limit = max(1, min(500, safe_int(limit, 15) or 15))
    field = {"redemptions": "redemptions", "sales": "referral_sales",
             "payouts": "commission_payouts"}[kind]
    id_field = "id" if kind == "payouts" else "charge_id"
    merged = {}
    code = store.get("discount_codes", name) or {}
    for entry in _legacy_list(code, field):
        key = entry.get(id_field)
        if key:
            merged[str(key)] = dict(entry)
    if hasattr(store, "list_where"):
        split = store.list_where(LEDGER_COLLECTIONS[kind], "code", name)
    else:
        split = [d for d in store.list(LEDGER_COLLECTIONS[kind])
                 if isinstance(d, dict) and d.get("code") == name]
    for entry in _dicts(split):
        key = entry.get("payout_id") if kind == "payouts" \
            else entry.get("charge_id")
        if key:
            merged[str(key)] = dict(entry)
    rows = sorted(merged.values(),
                  key=lambda e: str(e.get("at") or ""), reverse=True)
    return rows[:limit]


def migrate_discount_code(store, code_name, chunk=400):
    """Copy a code's embedded lists to split docs, then strip the
    copied entries from the code doc.  Safe to re-run and safe
    against concurrent payments: entry ids are deterministic
    (copying twice overwrites the same doc), counters merge inside
    transactions, and the final strip only removes entries that
    were copied -- anything appended meanwhile stays embedded and
    is picked up by the next run.  Malformed entries without a
    charge/payout id are left embedded, never dropped."""
    name = _checked_code_name(code_name)
    chunk = max(10, min(400, safe_int(chunk, 400) or 400))
    code = store.get("discount_codes", name)
    if not isinstance(code, dict):
        return {"ok": False, "reason": "not_found", "code": name}
    report = {"ok": True, "code": name, "copied": {},
              "skipped": 0, "stripped": {}}
    copied_ids = {"redemptions": set(), "sales": set(),
                  "payouts": set()}
    legacy = {"redemptions": _legacy_list(code, "redemptions"),
              "sales": _legacy_list(code, "referral_sales"),
              "payouts": _legacy_list(code, "commission_payouts")}
    for kind, entries in legacy.items():
        docs = []
        for entry in entries:
            key = entry.get("id") if kind == "payouts" \
                else entry.get("charge_id")
            if not isinstance(key, str) or not key.strip() \
                    or len(key) > 200:
                report["skipped"] += 1
                continue
            key = key.strip()
            doc = {**entry, "code": name,
                   "id": _entry_id(kind, name, key)}
            if kind == "payouts":
                doc["payout_id"] = key
            docs.append(doc)
            copied_ids[kind].add(key)
        for start in range(0, len(docs), chunk):
            store.put_many(LEDGER_COLLECTIONS[kind],
                           docs[start:start + chunk])
        report["copied"][kind] = len(docs)
    # Per-user counters / buyer markers, merged transactionally in
    # batches so a concurrent payment's increment is never lost.
    per_user = {}
    for entry in legacy["redemptions"]:
        uid = safe_int(entry.get("user_id"))
        if uid > 0:
            per_user.setdefault(uid, [0, 0, None])[0] += 1
    for entry in legacy["sales"]:
        uid = safe_int(entry.get("user_id"))
        if uid > 0:
            row = per_user.setdefault(uid, [0, 0, None])
            row[1] += 1
            at = parse_iso(entry.get("at"))
            if at and (row[2] is None or at < row[2]):
                row[2] = at
    uids = sorted(per_user)
    for start in range(0, len(uids), 200):
        batch = uids[start:start + 200]
        keys = []
        for uid in batch:
            keys.append(("discount_user_counts",
                         discount_user_count_id(name, uid)))
            keys.append(("referral_buyers",
                         referral_buyer_id(name, uid)))

        def merge(current, batch=batch):
            updates = {}
            for uid in batch:
                legacy_count, legacy_sales, first_at = per_user[uid]
                ckey = ("discount_user_counts",
                        discount_user_count_id(name, uid))
                counter = current.get(ckey)
                counter = counter if isinstance(counter, dict) else {}
                updates[ckey] = {
                    "id": ckey[1], "code": name, "user_id": uid,
                    "legacy_count": legacy_count,
                    "new_count": max(
                        0, safe_int(counter.get("new_count")))}
                bkey = ("referral_buyers",
                        referral_buyer_id(name, uid))
                buyer = current.get(bkey)
                buyer = buyer if isinstance(buyer, dict) else {}
                firsts = [f for f in (first_at,
                                      parse_iso(buyer.get("first_at")))
                          if f]
                updates[bkey] = {
                    "id": bkey[1], "code": name, "user_id": uid,
                    "first_at": iso(min(firsts)) if firsts else None,
                    "legacy_sales": legacy_sales,
                    "new_sales": max(
                        0, safe_int(buyer.get("new_sales")))}
            return updates, True

        store.transact_docs(keys, merge)
    # Final strip: only copied entries leave the code doc, and
    # ledger_agg grows by exactly what was stripped from the
    # fresh doc, so totals never double-count or drop.
    def strip(current):
        fresh = current.get(("discount_codes", name))
        if not isinstance(fresh, dict):
            return {}, {}
        agg = _ledger_agg(fresh)
        updated = dict(fresh)
        stripped = {}
        for kind, field in (("redemptions", "redemptions"),
                            ("sales", "referral_sales"),
                            ("payouts", "commission_payouts")):
            entries = _legacy_list(fresh, field)
            id_field = "id" if kind == "payouts" else "charge_id"
            gone = [e for e in entries
                    if str(e.get(id_field) or "").strip()
                    in copied_ids[kind]]
            gone_ids = {id(e) for e in gone}
            kept = [e for e in entries if id(e) not in gone_ids]
            updated[field] = kept
            stripped[kind] = len(gone)
            if kind == "redemptions":
                agg["redemptions_count"] += len(gone)
            elif kind == "sales":
                live = [s for s in gone if not is_refund_payment(s)]
                agg["sales_count"] += len(live)
                agg["gross_stars"] += sum(
                    max(0, safe_int(s.get("amount"))) for s in live)
                agg["commission_total"] += sum(
                    max(0, safe_int(s.get("commission")))
                    for s in live)
                agg["paying_users"] += len(
                    {safe_int(s.get("user_id")) for s in live
                     if safe_int(s.get("user_id"))})
            else:
                agg["commission_paid"] += sum(
                    max(0, safe_int(p.get("amount"))) for p in gone)
        updated["ledger_agg"] = agg
        updated["ledger_migrated"] = True
        updated["used_count"] = max(
            safe_int(fresh.get("used_count")),
            agg["redemptions_count"]
            + len(updated.get("redemptions") or []))
        updated["updated_at"] = iso(datetime.now(timezone.utc))
        return {("discount_codes", name): updated}, stripped

    report["stripped"] = store.transact_docs(
        [("discount_codes", name)], strip)
    return report


def delete_code_ledger(store, code_name):
    """Remove a code's split entries/counters/buyers.  Call when
    the code itself is deleted, or a later code reusing the name
    would resurrect the old entries (dedupe/stats/display)."""
    name = _checked_code_name(code_name)
    removed = {}
    for collection in ("discount_redemptions", "referral_sales",
                       "commission_payouts", "discount_user_counts",
                       "referral_buyers"):
        if hasattr(store, "list_where"):
            rows = store.list_where(collection, "code", name)
        else:
            rows = [d for d in store.list(collection)
                    if isinstance(d, dict) and d.get("code") == name]
        ids = [str(d["id"]) for d in _dicts(rows) if d.get("id")]
        removed[collection] = store.delete_many(collection, ids) \
            if ids else 0
    return removed


def auto_backup_due(last_sent_date: str | None, today: str) -> bool:
    """One automatic backup per day."""
    return last_sent_date != today


def prorated_upgrade(sub, target_plan, base=None):
    """Instant upgrade price: only the difference for remaining days.

    Only the running segment is upgraded and charged for. A
    queued segment after it is neither charged for nor touched
    (upgrading into the queued plan itself simply makes the
    running segment that plan, then the queue continues it).
    When the running segment is itself a queued plan that has
    come due (expires_at already past), no prorated offer is
    made: the upgrade handler only renames the running plan,
    so it could not honour the queued remainder -- a full
    purchase through apply_payment preserves it instead."""
    import math
    base = base or datetime.now(timezone.utc)
    if not isinstance(sub, dict):
        return None
    current = effective_plan(sub, base)
    if target_plan not in PLANS or current == "free" \
            or PLAN_RANK.get(target_plan, 0) <= PLAN_RANK.get(current, 0):
        return None
    expiry = parse_iso(sub.get("expires_at"))
    if not expiry or expiry <= base or sub.get("plan") != current:
        return None
    segments = _live_segments(sub, base)
    queued_plan = segments[1][0] if len(segments) > 1 else None
    remaining_days = max(1, math.ceil(
        (expiry - base).total_seconds() / 86400))
    diff = PLANS[target_plan]["stars"] - PLANS[current]["stars"]
    yearly_diff = YEARLY_STARS[target_plan] - YEARLY_STARS[current]
    if remaining_days > 30:
        # A yearly (or stacked) subscription: prorate the yearly
        # difference over a year, never charging more in total than
        # buying the target plan yearly outright.
        amount = math.ceil(yearly_diff * min(remaining_days, 365) / 365)
    else:
        amount = math.ceil(diff * remaining_days / 30)
    amount = max(1, min(amount, yearly_diff))
    return {"from": current, "to": target_plan,
            "remaining_days": remaining_days, "amount": amount,
            "expiry": iso(expiry), "queued_plan": queued_plan}
