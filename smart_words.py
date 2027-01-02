"""Smarter free-text understanding helpers (2027-01-01).

Pure, testable pieces around the Gemini assistant:
- dialect glossary injected into the prompt (Saudi/Egyptian/Levantine/
  Moroccan) so dialect words map to the same actions;
- deterministic natural times («بعد المغرب», «آخر الأسبوع»,
  «قبل الجمعة») in the user's own time zone;
- short conversation memory references («القناة الثانية»,
  «نفس الوقت حق أمس») resolved against the user's OWN channels and
  last request only;
- clarify options as buttons instead of a dead-end refusal;
- post-execution suggestions tied to the plan;
- compound requests: several steps, one confirmation.

Nothing here executes anything: validation, ownership checks, cost
display and confirmation stay in bot.py / ai_assistant.py exactly as
for a single request.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

# Dialect words -> meaning, given to Gemini verbatim.  The prompt
# already said "any dialect"; naming the words measurably helps the
# small model (dialect simulation 2027-01-01).
DIALECT_GLOSSARY = (
    "Dialect glossary (understand all of these as the same intents): "
    "Saudi: ابغى/أبي=want, وش=what, الحين=now, بكرة=tomorrow, "
    "ذي/ذا=this, ودي/ودني=take me, خلاص=done/stop, مرة=very, "
    "زين=good, عشان=because; "
    "Egyptian: عايز=want, دلوقتي=now, بكره=tomorrow, كده=like this, "
    "علشان=because, أوي=very, خلاص=done, امسح=delete, نزّل=publish; "
    "Levantine: بدي=want, هلق=now, بكرا=tomorrow, هيك=like this, "
    "شو=what, كتير=very, نزّل=publish, احذف/شيل=delete; "
    "Moroccan: بغيت=want, دابا=now, غدا=tomorrow, شنو=what, "
    "بزاف=very/much, صافي=done, حط=put/publish, مسح=delete. "
    "Correct obvious spelling mistakes and mistyped times from "
    "context (e.g. «بكره 8 بليل» = tomorrow 20:00, «الساعه ثمنيه» "
    "= 08:00 or 20:00 by context) and state the understood time "
    "in the plan summary so the user confirms it. "
    "Natural times in the user's time zone: بعد الفجر=05:30, "
    "الصبح=09:00, الظهر=13:00, العصر=16:00, بعد المغرب=19:00, "
    "بعد العشاء=21:00, آخر الليل=23:00, آخر الأسبوع/نهاية "
    "الأسبوع=Thursday 20:00, قبل الجمعة=Thursday 20:00, "
    "أول الأسبوع=Sunday 20:00. "
    "Compound request: if the user asks for several distinct "
    "steps in one message (e.g. schedule + publish to two "
    "channels + translate), return "
    '{"action":"compound","steps":[<one allowed action object '
    'per step, max 4>]} using only the allowed actions above, '
    "never compound inside compound, never delete_posts with "
    "all=true inside compound. "
    "Clarify with options: when exactly one piece is missing "
    "(which channel, or what time), return "
    '{"action":"clarify","message":"one short question",'
    '"options":["choice 1","choice 2"]} with 2-4 concrete '
    "choices the user can tap (own channel names, or times like "
    "«اليوم 8 مساءً»); the bot renders them as buttons. "
)

def _safe_tz(tz_name):
    """Restored/corrupt time zone must never crash a request."""
    try:
        return ZoneInfo(str(tz_name or "Asia/Riyadh"))
    except Exception:
        return ZoneInfo("Asia/Riyadh")


_NATURAL = [
    (("بعد الفجر",), (5, 30), None),
    (("الصبح", "صباحا", "صباحًا"), (9, 0), None),
    (("الظهر", "ظهرا"), (13, 0), None),
    (("العصر", "عصرا"), (16, 0), None),
    (("بعد المغرب", "المغرب"), (19, 0), None),
    (("بعد العشاء", "العشاء"), (21, 0), None),
    (("الليلة", "الليله", "بليل", "بالليل"), (21, 0), None),
    (("tomorrow morning", "morning"), (9, 0), None),
    (("tomorrow evening", "evening"), (19, 0), None),
    (("midnight",), (0, 0), None),
    (("tomorrow night", "tonight", "night"), (21, 0), None),
    (("آخر الليل", "اخر الليل"), (23, 0), None),
    # weekday: Mon=0 .. Sun=6; Thursday=3, Sunday=6
    (("آخر الأسبوع", "اخر الاسبوع", "نهاية الأسبوع",
      "نهاية الاسبوع", "قبل الجمعة"), (20, 0), 3),
    (("أول الأسبوع", "اول الاسبوع", "بداية الأسبوع",
      "بداية الاسبوع"), (20, 0), 6),
]


def natural_time(text: str, now: datetime | None = None,
                 tz_name: str = "Asia/Riyadh"):
    """Resolve a natural-time phrase to a local datetime, or None.

    «بكرة بعد المغرب» = tomorrow 19:00 local; a bare phrase whose
    time already passed today rolls to tomorrow; weekday phrases
    go to the next such weekday (today counts if still ahead).
    """
    low = " " + (text or "").strip().lower() + " "
    # A stated clock («8 بليل», «الساعة 8 الصبح») wins over the
    # period's default hour; never append a conflicting hint.
    if re.search(r"\d{1,2}\s*[:.]\d{2}|\d{1,2}\s*(?:و(?:نص|نصف|ربع)\s*)?"
                 r"(?:مساء|صباح|بليل|بالليل|am|pm)\b"
                 r"|(?:الساعة|الساعه)\s*\d", low):
        return None
    tz = _safe_tz(tz_name)
    now = (now or datetime.now(tz)).astimezone(tz)

    def _is_topic(phrase):
        """«منشور عن صلاة المغرب» / «العصر الحجري» name a topic,
        not a time: the phrase is a topic when عن/صلاة/موضوع
        introduces it or a qualifier like الحجري follows it."""
        idx = low.find(phrase)
        if idx < 0:
            return True
        before = low[max(0, idx - 24):idx]
        if "بعد صلاة" in before or "بعد صلاه" in before:
            return False
        after = low[idx + len(phrase):idx + len(phrase) + 12]
        if any(w in before for w in (" عن ", "صلاة", "صلاه", "موضوع")):
            return True
        return after.strip().startswith(("الحجري", "الحجريه"))

    # First mentioned time wins: «بعد المغرب أو الصبح» is 19:00,
    # not whichever phrase the table lists first.
    _ordered = []
    for _entry in _NATURAL:
        _hits = [low.find(p) for p in _entry[0]
                 if p in low and not _is_topic(p)]
        if _hits:
            _ordered.append((min(_hits), _entry))
    for _pos, (phrases, (hour, minute), weekday) in sorted(
            _ordered, key=lambda kv: kv[0]):
        if weekday is not None:
            delta = (weekday - now.weekday()) % 7
            when = (now + timedelta(days=delta)).replace(
                hour=hour, minute=minute, second=0, microsecond=0)
            if when <= now:
                when += timedelta(days=7)
            return when
        day = now + timedelta(days=1) if any(
            w in low for w in ("بكرة", "بكره", "بكرا", "غدا",
                               "tomorrow")) else now
        when = day.replace(hour=hour, minute=minute, second=0,
                           microsecond=0)
        # A named weekday («الخميس الصبح», «السبت بعد المغرب»,
        # «يوم الجمعة الصبح») names that day, with or without
        # «يوم»: today if still ahead, else next week -- never
        # silently tomorrow (sim1000). «كل جمعة» is a recurrence
        # or a filter, not one date, so it gets no hint.
        _wd = {"الاثنين": 0, "الثلاثاء": 1, "ثلاثاء": 1,
               "الأربعاء": 2, "الاربعاء": 2, "أربعاء": 2,
               "الخميس": 3, "خميس": 3, "الجمعة": 4, "جمعة": 4,
               "السبت": 5, "سبت": 5, "الأحد": 6, "الاحد": 6,
               "monday": 0, "tuesday": 1, "wednesday": 2,
               "thursday": 3, "friday": 4, "saturday": 5,
               "sunday": 6}
        for _name, _num in sorted(_wd.items(), key=lambda kv: -len(kv[0])):
            hit = re.search(r"(?<!\w)(?:[وفل]\s*)?(قبل|بعد|كل)?\s*"
                            r"(?:يوم\s+)?" + re.escape(_name)
                            + r"(?!\w)", low)
            if not hit:
                continue
            if hit.group(1) == "كل":
                return None
            shift = {"قبل": -1, "بعد": 1}.get(hit.group(1), 0)
            delta = (_num + shift - now.weekday()) % 7
            when = (now + timedelta(days=delta)).replace(
                hour=hour, minute=minute, second=0, microsecond=0)
            if when <= now:
                when += timedelta(days=7)
            return when
        if when <= now:
            when += timedelta(days=1)
        return when
    return None


_ORDINALS = {"الأولى": 0, "الاولى": 0, "الأول": 0, "الثانية": 1,
             "الثانيه": 1, "الثاني": 1, "الثالثة": 2, "الثالث": 2,
             "الرابعة": 3, "الرابع": 3, "الأخيرة": -1,
             "الاخيرة": -1, "الأخير": -1}


def resolve_references(text: str, memory: dict | None,
                       channel_titles: list[str]) -> str:
    """Expand short-memory references in the user's own request.

    «القناة الثانية» -> that own channel's title; «نفس الوقت حق
    أمس»/«نفس الوقت» -> the last understood time kept in memory.
    Only the requester's own channels/memory are ever used, and an
    unresolvable reference is left untouched for clarify.
    """
    out = text if isinstance(text, str) else ""
    memory = memory if isinstance(memory, dict) else {}
    channel_titles = [t for t in channel_titles
                      if isinstance(t, str) and t] \
        if isinstance(channel_titles, (list, tuple)) else []
    for word, index in _ORDINALS.items():
        if f"القناة {word}" in out or f"قناتي {word}" in out:
            titles = channel_titles
            if titles and -len(titles) <= index < len(titles):
                # A title is data inside quotes: its own «»/newlines
                # can never break out into an injected clause.
                safe = re.sub(r"[«»\x00-\x1f\x7f\u2028\u2029"
                              r"\u202a-\u202e\u2066-\u2069]+", " ",
                              titles[index]).strip()
                out = out.replace(f"القناة {word}",
                                  f"قناة «{safe}»")
                out = out.replace(f"قناتي {word}",
                                  f"قناة «{safe}»")
    last_time = str(memory.get("last_time") or "").strip()
    if not re.fullmatch(r"\d{1,2}:\d{2}", last_time):
        last_time = ""  # restored memory is data, never instructions
    if last_time and re.search(
            r"نفس الوقت|نفس وقت|نفس توقيت|زي أمس|زي امس|مثل أمس", out):
        out = re.sub(r"نفس الوقت( حق أمس| حق امس)?|نفس وقت( أمس| امس)?|نفس توقيت|"
                     r"زي أمس|زي امس|مثل أمس",
                     f"الساعة {last_time}", out)
    last_channel = str(memory.get("last_channel") or "").strip()
    if last_channel and last_channel in channel_titles \
            and "نفس القناة" in out:
        safe = re.sub(r"[«»\x00-\x1f\x7f\u2028\u2029"
                              r"\u202a-\u202e\u2066-\u2069]+", " ", last_channel).strip()
        out = out.replace("نفس القناة", f"قناة «{safe}»")
    return out


def remember(memory: dict | None, plan: dict,
             channel_titles: list[str]) -> dict:
    """Short memory kept per user: last time/channel understood."""
    memory = dict(memory) if isinstance(memory, dict) else {}
    plan = plan if isinstance(plan, dict) else {}
    channel_titles = channel_titles \
        if isinstance(channel_titles, (list, tuple)) else []
    when = str(plan.get("new_time") or plan.get("time") or "")
    match = re.search(r"(\d{1,2}):(\d{2})", when)
    if match and int(match.group(1)) <= 23 and \
            int(match.group(2)) <= 59:
        memory["last_time"] = f"{int(match.group(1))}:{match.group(2)}"
    title = str(plan.get("channel_title") or "").strip()
    if title and title in channel_titles:
        memory["last_channel"] = title
    return {k: v for k, v in memory.items()
            if k in ("last_time", "last_channel") and v}


def clean_options(raw, channel_titles: list[str]) -> list[str]:
    """Validate Gemini clarify options: 2-4 short tap choices.

    Options are only ever appended to the user's own request and
    re-run through the full pipeline, so a hostile option cannot
    execute anything by itself; length/count are still capped.
    """
    if not isinstance(raw, list):
        return []
    options = []
    for item in raw[:4]:
        if not isinstance(item, str):
            continue
        text = " ".join(re.sub(r"[\x00-\x1f\x7f\u2028\u2029"
                               r"\u202a-\u202e\u2066-\u2069]+", " ",
                               item).split())[:60]
        if text and text not in options:
            options.append(text)
    return options if len(options) >= 2 else []


def suggestions(plan: dict, lang: str = "ar") -> list[tuple[str, str]]:
    """Post-execution follow-ups tied to what just ran.

    Each is (button label, request text re-run through the normal
    pipeline with its own confirmation and cost display).
    """
    action = plan.get("action")
    ar = lang != "en"
    if action in ("create_post", "create_posts", "month_plan",
                  "seasonal_pack", "create_series"):
        return [
            ("ثبّت آخر منشور" if ar else "Pin the last post",
             "ثبّت آخر منشور"),
            ("أضف هاشتاقات للمجدول" if ar else "Hashtags for scheduled",
             "أضف هاشتاقات لكل المجدول"),
        ]
    if action in ("reschedule_post", "bulk_reschedule_day",
                  "shift_week"):
        return [("اعرض المجدولة" if ar else "Show scheduled",
                 "اعرض منشوراتي المجدولة")]
    if action in ("set_caption", "rewrite_post"):
        return [("راجع منشوراتي" if ar else "Review my posts",
                 "راجع منشوراتي المجدولة")]
    return []


def is_undo_request(text: str) -> bool:
    cleaned = re.sub(r"[\s.!؟?،,؛:…]+$", "",
                     (text if isinstance(text, str) else "").strip())
    return bool(re.fullmatch(
        r"\s*(تراجع|ارجع|رجّع|رجع|undo|الغ آخر إجراء|ألغ آخر إجراء|"
        r"الغي آخر اجراء|ألغي آخر إجراء|رجع اللي حذفته|"
        r"استرجع اللي حذفته)\s*",
        cleaned, re.IGNORECASE))


def archive_query(text: str):
    m = re.search(r"(?:ابحث|دور|دوّر|فتش)\s+(?:في\s+|ب)?"
                  r"(?:الأرشيف|الارشيف|أرشيف|ارشيف)\s+"
                  r"(?:عن\s+)?(.+)",
                 text if isinstance(text, str) else "")
    return m.group(1).strip()[:100] if m else None


def shortcut_learn(text: str):
    """«احفظ اختصار كهرب = كهربيديا» -> (alias, target) or None.
    Only an explicit save command teaches anything (consent)."""
    m = re.fullmatch(
        r"\s*(?:احفظ|علّم|علم)\s+اختصار[:：]?\s+(.{1,30}?)\s*=\s*(.{1,60})\s*",
        text if isinstance(text, str) else "")
    if not m:
        return None
    alias, target = m.group(1).strip(), m.group(2).strip()
    if alias == target or any(c in alias for c in "<>/\\"):
        return None
    return alias, target


def apply_shortcuts(text: str, shortcuts: dict | None) -> str:
    out = text if isinstance(text, str) else ""
    shortcuts = shortcuts if isinstance(shortcuts, dict) else {}
    for alias, target in list(shortcuts.items())[:20]:
        if alias and target:
            # Literal replacement: a stored target like \g<0> or \1
            # is text, never a regex group reference.
            out = re.sub(r"(?<![\w])" + re.escape(str(alias)) +
                         r"(?![\w])",
                         lambda _m, t=str(target)[:200]: t, out)
            if len(out) > 8000:  # chained aliases cannot balloon
                out = out[:8000]
                break
    return out


_NUMBER_WORDS = {"واحدة": 1, "واحد": 1, "وحده": 1, "وحدة": 1,
                 "تنتين": 2, "اثنين": 2, "اثنعش": 12, "تسعه": 9,
                 "سبعه": 7, "اربعه": 4, "عشره": 10, "سته": 6,
                 "خمسه": 5, "ثلاثه": 3, "اثنتين": 2, "ثنتين": 2,
                 "الثانية": 2, "ثمنية": 8, "ثمانيه": 8, "ثمنيه": 8,
                 "الحادية عشرة": 11, "اثنتي عشرة": 12,
                 "الثانية عشرة": 12,
                 "ثلاثة": 3, "ثلاث": 3, "أربعة": 4, "اربعة": 4,
                 "خمسة": 5, "خمس": 5, "ستة": 6, "ست": 6,
                 "سبعة": 7, "سبع": 7, "ثمانية": 8, "ثمان": 8,
                 "تسعة": 9, "تسع": 9, "عشرة": 10, "عشر": 10,
                 "أحد عشر": 11, "اثنا عشر": 12}


def numbers_in_words(text: str) -> str:
    """«الساعة ثمانية» -> «الساعة 8» (only after ساعة/الساعة)."""
    out = text if isinstance(text, str) else ""
    out = re.sub(r"(الساعة|الساعه|ساعة|ساعه)\s*([٠-٩])",
                 lambda m: m.group(1) + " " + str(
                     "٠١٢٣٤٥٦٧٨٩".index(m.group(2))), out)
    for word, num in sorted(_NUMBER_WORDS.items(),
                            key=lambda kv: -len(kv[0])):
        out = re.sub(r"(الساعة|الساعه|ساعة|ساعه)\s+" + re.escape(word) +
                     r"(?![\w])", rf"\1 {num}", out)
    return out


_COMMAND_START = re.compile(
    r"^(?:و|بس |لكن |بل )?(احذف|امسح|اشيل|شيل|انشر|نزّل|نزل|جدول|قدم|"
    r"قدّم|أخر|اخر|أجل|اجل|ارسل|أرسل|عدل|عدّل|غير|غيّر|ثبت|ثبّت|"
    r"أوقف|اوقف|وقف|استأنف|استانف|شغّل|شغل|خل|اعرض|"
    r"(?:delete|remove|publish|post|schedule|send|edit|stop|pause|"
    r"resume)(?=\s|$))",
    re.I)


def corrected_command(text: str) -> str | None:
    """«لا تحذف الأول، احذف الثاني» -> «احذف الثاني»: what remains
    when a negated clause is followed by a real command."""
    # "don't delete the first, delete the second": the clause
    # splitter would cut after "don't", so take the kept command
    # after the comma directly.
    english = re.match(
        r"(?:don'?t|do not|never)\s+"
        r"(?:delete|remove|publish|post|send|schedule|edit|pin|stop|"
        r"pause|resume|cancel)"
        r"\b[^,،;]*[,،;]\s*(.+)$", str(text or "").strip(), re.I)
    if english and _COMMAND_START.match(english.group(1).strip()):
        return english.group(1).strip()
    # Punctuation clauses first: «مو قصدي أوقف النشر، انشر
    # الحين» must keep the whole negated clause; the verb
    # splitter below would cut it at «أوقف» and lose the
    # negation. Without punctuation («لا تحذف الأول احذف
    # الثاني») the verb splitter is the fallback.
    for pattern in (
            r"[،,.؛;\n]",
            r"[،,.؛;\n]|\s(?=(?:بس|لكن|بل)\s)"
            r"|\s(?=(?:انشر|احذف|جدول|امسح|شيل|نزّل|نزل|أوقف|اوقف|"
            r"وقف|استأنف|استانف|post|delete|schedule|stop|pause|"
            r"resume)\s)"):
        parts = [p.strip() for p in re.split(
            pattern, str(text or "")) if p.strip()]
        if len(parts) < 2 or not _is_negation(parts[0]):
            continue
        for index, part in enumerate(parts[1:], 1):
            if _COMMAND_START.match(part):
                kept = "، ".join(parts[index:])
                # «بس/لكن احذف الثاني» -> «احذف الثاني»: the
                # correction marker is not part of the command.
                return re.sub(r"^(?:بس|لكن|بل)\s+", "", kept)
    return None


def is_negated_publish(text: str) -> bool:
    return corrected_command(text) is None and _is_negation(text)


_NEG_VERBS = (r"تنشر|تجدول|تحذف|ترسل|تمسح|تشيل|تنزل|تكتب|تثبت|"
              r"تعدل|تكرر|توقف|تستانف|تستأنف|تلغي|تكنسل")
# First-person shapes after a negated wanting/intent («ما أبغى
# أوقف», «مو قصدي اوقف», «مش عايز احذف»): the action the user
# says they do NOT want, in either person.
_NEG_WANT_VERBS = (
    r"توقف|أوقف|اوقف|وقف|تنشر|انشر|تحذف|احذف|ترسل|ارسل|تجدول|"
    r"جدول|تمسح|امسح|تشيل|شيل|تثبت|اثبت|تعدل|اعدل|تكرر|اكرر|"
    r"تلغي|الغي|تكتب|اكتب|تستانف|تستأنف|استأنف|استانف")


def _is_negation(text: str) -> bool:
    # Diacritics/tatweel are decoration: «لا توقِّف»/«ما أبغى
    # أوــقف» must not slip past the local stop.
    value = re.sub(r"[\u064b-\u0652\u0670\u0640]", "",
                   (text or "").strip())
    value = re.sub(r"^(أبدًا|ابدا|أبدا)\s+", "", value)
    # «خلاص لا تنشر» / «ما أبغى تنشر ذا»: a stop marker or a
    # negated wanting in front of the action verb (sim1000).
    value = re.sub(r"^(خلاص|خلص|صافي)[،,]?\s+", "", value)
    if value in ("لا", "مو", "مش", "no"):
        return True
    # Negated wanting in any dialect, stop verbs included:
    # «ما أبغى توقف/أوقف النشر», «مو أبغى توقف», «مش عايز توقف»,
    # «ما بدي أوقف», «ما ودي توقف», «ماني بغيت نوقف»-style
    # shapes. «ما أبغى أنسى أوقف النشر» still does not match:
    # أنسى is not an action verb here.
    if re.match(r"(?:ما|مو|مش|ماني|مانا)\s+"
                r"(?:أبغى|ابغى|أبغي|ابغي|أبي|ابي|أريد|اريد|بدي|"
                r"عايز|عاوز|بغيت|ودي|نبي|نريد)\s+"
                r"(?:أن\s+|ان\s+)?(?:" + _NEG_WANT_VERBS + r")"
                r"(?=\s|$|[.!؟?،,])", value):
        return True
    # Negated intent: «مو قصدي أوقف», «مش قصدي اوقف النشر»,
    # «ما كان قصدي احذف», «ماني قصدي أنشر».
    if re.match(r"(?:مو|مش|ما|ماني|مانا)\s+(?:كان\s+)?"
                r"(?:قصدي|قصدنا|نيتي)\s+"
                r"(?:أن\s+|ان\s+)?(?:" + _NEG_WANT_VERBS + r")"
                r"(?=\s|$|[.!؟?،,])", value):
        return True
    # English: "don't delete this", "never publish this".
    # "don't forget to publish" / "never mind" do not match: the
    # verb right after the negator must be the action itself.
    if re.match(r"(?:don'?t|do not|never)\s+"
                r"(?:delete|remove|publish|post|send|schedule|edit|pin|"
                r"stop|pause|resume|cancel)"
                r"(?=\s|$|[.!؟?،,])", value, re.I):
        return True
    # Egyptian «لا تنشرش» / «ما تنشرهاش» carry the trailing ش
    # (sim1000); «لا تنسى تنشر» still does not match, as تنسى is
    # not a negated action verb here.
    if re.match(r"(لا|ما|مو|مش)\s+(?:" + _NEG_VERBS + r")"
                r"(?:هاش|هش|ون|ين|ها|هم|ه|ي|ني)?ش?"
                r"(?=\s|$|[.!؟?،,])", value):
        return True
    # Egyptian negation: «ما تنشرش», «متحذفش», «اوعى تنشر».
    if re.match(r"(اوعى|إياك|اياك|حاسب)\s+\S+", value):
        return True
    if re.match(r"ما\s+\S+ش(\s|$)", value):
        return True
    return bool(re.match(
        r"م(?:" + _NEG_VERBS + r")(?:هاش|هش|ش)(\s|$)", value))


def descriptive_match(name: str, titles: list[str]):
    """Unique best token-overlap own channel for a descriptive
    name («قناة الكهرباء» -> «كهربيديا | موسوعة الكهرباء»)."""
    def _norm(w):
        return w[2:] if w.startswith("ال") and len(w) > 4 else w
    wanted = {_norm(w) for w in re.split(r"[^\w]+", (name or "").lower())
              if len(w) > 2 and w not in ("قناة", "قناتي", "channel")}
    if not wanted:
        return None
    scored = []
    for title in titles if isinstance(titles, (list, tuple)) else []:
        if not isinstance(title, str) or not title:
            continue
        words = {_norm(w) for w in re.split(r"[^\w]+", title.lower())
                 if len(w) > 2}
        score = len(wanted & words)
        if score:
            scored.append((score, title))
    if not scored:
        return None
    scored.sort(reverse=True)
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        return None  # ambiguous: clarify, never guess
    return scored[0][1]


def relative_time(text: str, now=None, tz_name="Asia/Riyadh"):
    """«بعد ساعتين/نص ساعة/ربع ساعة/3 ساعات/خمس دقايق/يومين» exact.

    Dialect units (دقايق), number words (ثلاث ساعات), duals
    (دقيقتين/يومين), singulars (دقيقة/يوم/أسبوع) and seconds all
    resolve locally; «ساعة إلا ربع» is 45 minutes, not 60.
    """
    low = (text or "").translate(
        str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")).lower()
    seconds = None
    _words = {"واحد": 1, "واحدة": 1, "اثنين": 2, "اثنتين": 2,
              "ثلاث": 3, "ثلاثة": 3, "أربع": 4, "اربعة": 4,
              "أربعة": 4, "خمس": 5, "خمسة": 5, "ست": 6, "ستة": 6,
              "سبع": 7, "سبعة": 7, "ثمان": 8, "ثماني": 8,
              "ثمانية": 8, "تسع": 9, "تسعة": 9, "عشر": 10,
              "عشرة": 10, "عشرين": 20, "ثلاثين": 30,
              "أربعين": 40, "اربعين": 40, "خمسين": 50, "ستين": 60}
    _units = {"ثانية": 1, "ثواني": 1, "ثوان": 1, "دقيقة": 60,
              "دقائق": 60, "دقايق": 60, "ساعة": 3600,
              "ساعات": 3600, "يوم": 86400, "أيام": 86400,
              "ايام": 86400, "أسبوع": 604800, "اسبوع": 604800,
              "أسابيع": 604800, "شهر": 2592000, "شهور": 2592000,
              "أشهر": 2592000, "اشهر": 2592000, "سنة": 31536000,
              "سنوات": 31536000, "second": 1, "seconds": 1,
              "minute": 60, "minutes": 60, "hour": 3600,
              "hours": 3600, "day": 86400, "days": 86400,
              "week": 604800, "weeks": 604800, "month": 2592000,
              "months": 2592000, "year": 31536000, "years": 31536000}
    _duals = {"ثانيتين": 2, "دقيقتين": 120, "ساعتين": 7200,
              "يومين": 172800, "أسبوعين": 1209600,
              "اسبوعين": 1209600, "شهرين": 5184000,
              "سنتين": 63072000}
    if re.search(r"بعد\s+ساعتين\s+ونص", low):
        seconds = 150 * 60
    elif re.search(r"بعد\s+ساعة\s+ونص", low):
        seconds = 90 * 60
    elif re.search(r"بعد\s+ساعة\s+وربع", low):
        seconds = 75 * 60
    elif re.search(r"بعد\s+ساعة\s+إلا\s+ربع", low):
        seconds = 45 * 60
    elif "ربع ساعة" in low:
        seconds = 15 * 60
    elif "نص ساعة" in low or "نصف ساعة" in low:
        seconds = 30 * 60
    else:
        m = re.search(
            r"(?<!\w)(?:بعد|after|in)\s+(\d+|an?|" + "|".join(
                sorted(_words, key=len, reverse=True)) + r")?\s*("
            + "|".join(sorted(_units, key=len, reverse=True))
            + r")(?![\w])", low)
        if m:
            raw = m.group(1)
            if raw is not None and raw.isdigit() and len(raw) > 6:
                return None  # absurd count: never int() a huge string
            count = 1 if raw is None or raw in ("a", "an") else (
                int(raw) if raw.isdigit() else _words[raw])
            seconds = count * _units[m.group(2)]
            tail = low[m.end():]
            frac = re.match(r"\s*(?:و\s*(نص|نصف|ربع)|"
                            r"إلا\s*(نص|نصف|ربع))(?!\w)", tail)
            if frac:
                part = _units[m.group(2)] // (
                    4 if (frac.group(1) or frac.group(2)) == "ربع"
                    else 2)
                seconds += -part if frac.group(2) else part
        else:
            for dual, secs in _duals.items():
                if f"بعد {dual}" in low:
                    seconds = secs
                    tail = low.split(f"بعد {dual}", 1)[1]
                    frac = re.match(r"\s*و\s*(نص|نصف|ربع)(?!\w)",
                                    tail)
                    if frac:
                        seconds += (secs // 2) // (
                            4 if frac.group(1) == "ربع" else 2)
                    break
    # Local relative times stop at 30 days, the same bound as a
    # shift (720 hours): «بعد شهر» resolves, «بعد 31 يوم»/«بعد
    # سنة» go to Gemini with a real date instead of a guess.
    if not seconds or seconds > 60 * 60 * 24 * 30:
        return None
    tz = _safe_tz(tz_name)
    now = (now or datetime.now(tz)).astimezone(tz)
    return now + timedelta(seconds=seconds)
