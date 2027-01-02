"""In-group moderation commands by reply (Khaled 2027-01-01:
«سويها كلها» — /حظر /تقييد /تحذير /حذف /كتم /فك، و/طرد
/تثبيت /قفل /فتح /بطيء /معلومات /قوانين /ترحيب /تنظيف).

Security model: a command runs only for a bot-ranked staff member
whose rank meets the per-action minimum the channel/group owner
configured (defaults below), never against the owner, a higher or
equal rank, a Telegram creator, or (unless the actor is the owner)
a Telegram administrator. Permanent bans and bulk cleaning need an
explicit confirmation tap by the same actor, expiring in 5 minutes.
Every action is logged to protection_log + staff log and reported
to the owner/control group. Bare words (no slash) only count when
replying, so ordinary chat is never hijacked.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone

from telegram import ChatPermissions, InlineKeyboardButton, \
    InlineKeyboardMarkup
from telegram.error import TelegramError

import core

# action -> (arabic label, english label, default minimum rank)
ACTIONS = {
    "ban": ("حظر", "Ban", "manager"),
    "kick": ("طرد", "Kick", "manager"),
    "restrict": ("تقييد", "Restrict", "supervisor"),
    "mute": ("كتم", "Mute", "supervisor"),
    "warn": ("تحذير", "Warn", "supervisor"),
    "delete": ("حذف", "Delete", "supervisor"),
    "unban": ("فك الحظر والتقييد", "Unban/unrestrict", "manager"),
    "pin": ("تثبيت", "Pin", "supervisor"),
    "unpin": ("فك التثبيت", "Unpin", "supervisor"),
    "lock": ("قفل كلام الأعضاء", "Lock chat", "manager"),
    "unlock": ("فتح كلام الأعضاء", "Unlock chat", "manager"),
    "slow": ("الوضع البطيء", "Slow mode", "supervisor"),
    "info": ("معلومات العضو", "Member info", "supervisor"),
    "rules": ("القوانين", "Rules", "viewer"),
    "welcome": ("ترحيب يدوي", "Manual welcome", "supervisor"),
    "clean": ("تنظيف الرسائل", "Clean messages", "manager"),
}
ALIASES = {
    "حظر": "ban", "احظر": "ban", "ban": "ban",
    "طرد": "kick", "اطرد": "kick", "kick": "kick",
    "تقييد": "restrict", "قيد": "restrict", "قيّد": "restrict",
    "restrict": "restrict",
    "كتم": "mute", "اكتم": "mute", "mute": "mute",
    "تحذير": "warn", "حذر": "warn", "warn": "warn",
    "حذف": "delete", "احذف": "delete", "delete": "delete",
    "del": "delete",
    "فك": "unban", "فك_الحظر": "unban", "unban": "unban",
    "unmute": "unban", "unrestrict": "unban",
    "تثبيت": "pin", "ثبت": "pin", "ثبّت": "pin", "pin": "pin",
    "فك_التثبيت": "unpin", "unpin": "unpin",
    "قفل": "lock", "اقفل": "lock", "lock": "lock",
    "فتح": "unlock", "افتح": "unlock", "unlock": "unlock",
    "بطيء": "slow", "slow": "slow", "slowmode": "slow",
    "معلومات": "info", "info": "info",
    "قوانين": "rules", "القوانين": "rules", "rules": "rules",
    "ترحيب": "welcome", "رحب": "welcome", "رحّب": "welcome",
    "welcome": "welcome",
    "تنظيف": "clean", "نظف": "clean", "نظّف": "clean",
    "clean": "clean", "purge": "clean",
}
# Actions that need a replied-to target message.
NEEDS_REPLY = {"ban", "kick", "restrict", "mute", "warn",
               "delete", "unban", "pin", "unpin", "info"}
RANK_ORDER = ("viewer", "vip", "editor", "supervisor", "manager",
              "admin", "owner")
# State-changing moderation: the actor's real Telegram adminship
# is proven at execution time (short proof cache in
# jabal_actions), so a guardian/deputy/owner removed since the
# last hourly recheck cannot delete, ban or restrict.  Reading
# rules/info/welcome never pays for that call.
SENSITIVE_ACTIONS = frozenset({
    "ban", "kick", "restrict", "mute", "warn", "delete",
    "unban", "pin", "unpin", "lock", "unlock", "slow", "clean"})
SLOW_ALLOWED = (0, 10, 30, 60, 300, 900, 3600)
CONFIRM_TTL = 300  # seconds


def _jb():
    import jabal_actions
    return jabal_actions


def commands_mode(ch):
    """slash (lightest default) | both | off. Owner-controlled."""
    if "group_commands_on" in (ch or {}) and not core.safe_bool(
            (ch or {}).get("group_commands_on"), True):
        return "off"
    mode = (ch or {}).get("group_cmd_mode")
    return mode if mode in ("slash", "both", "off") else "slash"


def commands_enabled(ch):
    return commands_mode(ch) != "off"


def min_rank(ch, action):
    cfg = (ch or {}).get("group_cmd_ranks")
    if isinstance(cfg, dict):
        rank = cfg.get(action)
        if rank in RANK_ORDER:
            return rank
    # Unknown/restored action fails closed: owner only, never crash.
    return ACTIONS.get(action, (None, None, "owner"))[2]


def rank_at_least(rank, minimum):
    return rank in RANK_ORDER and minimum in RANK_ORDER and \
        RANK_ORDER.index(rank) >= RANK_ORDER.index(minimum)


def _alias_for(head):
    """Alias for a command head, tolerating shadda/diacritics and a
    dialect pronoun suffix: «حذّر»/«اطرده»/«اكتمه»/«احظرها»."""
    clean = re.sub(r"[\u064b-\u0652\u0670\u0640]", "", head or "")
    candidates = [head, clean]
    if clean.startswith("و") and len(clean) > 2:
        candidates.append(clean[1:])
    for cand in list(candidates):
        for suffix in ("ها", "هم", "هن", "ني", "ه"):
            if cand.endswith(suffix) and len(cand) > len(suffix) + 2:
                candidates.append(cand[:-len(suffix)])
    for cand in candidates:
        if cand in ALIASES:
            return ALIASES[cand]
    return None


def parse_group_command(text):
    """(action, rest, slashed) or None. Pure, no side effects."""
    if not isinstance(text, str):
        return None
    raw = text.strip()
    if not raw:
        return None
    slashed = raw.startswith("/")
    body = raw[1:] if slashed else raw
    parts = body.split(None, 1)
    head = parts[0].split("@", 1)[0].strip().lower()
    # «فك التثبيت» / «فك الحظر» as two words.
    rest = parts[1].strip() if len(parts) > 1 else ""
    if re.sub(r"[\u064b-\u0652\u0670\u0640]", "", head) == "فك" \
            and rest:
        first = rest.split(None, 1)
        joined = "فك_" + re.sub(
            r"[\u064b-\u0652\u0670\u0640]", "", first[0])
        if joined in ALIASES:
            return ALIASES[joined], \
                (first[1].strip() if len(first) > 1 else ""), slashed
    action = _alias_for(head)
    if not action:
        return None
    return action, rest, slashed


def command_mention(text):
    """@BotName in a slashed command head, or ''."""
    raw = text.strip() if isinstance(text, str) else ""
    if not raw.startswith("/"):
        return ""
    head = raw[1:].split(None, 1)[0]
    return head.split("@", 1)[1].lower() if "@" in head else ""


_DURATION_UNITS = {
    "دقيقة": 60, "دقائق": 60, "دقيقه": 60, "minute": 60,
    "minutes": 60, "min": 60, "m": 60,
    "ساعة": 3600, "ساعات": 3600, "ساعه": 3600, "hour": 3600,
    "hours": 3600, "h": 3600,
    "يوم": 86400, "أيام": 86400, "ايام": 86400, "day": 86400,
    "days": 86400, "d": 86400,
    "أسبوع": 604800, "اسبوع": 604800, "أسابيع": 604800,
    "week": 604800, "weeks": 604800, "w": 604800,
}
_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
# A duration word must stand alone: «نصب» is not «نص», «يوميات» is
# not «يوم», "permission" is not "perm", "admin" is not "min".
# Attached «ونص/ونصف» after a unit («3 أيامونص») still counts, and
# a following digit («2h30m») is a compound, not a letter. Arabic
# punctuation («،») is not a letter and never blocks a unit.
_LETTER = r"[^\W\d_]"
_UNIT_END = (r"(?=(?:ونص|ونصف)(?!%s)|(?!%s))"
             % (_LETTER, _LETTER))
_TOKEN_STRIP = " ،,؛;:.«»\"'()[]{}!?؟-"


def _tokens(text):
    """Punctuation-stripped lower-case tokens of a duration text."""
    out = []
    for token in (text or "").lower().split():
        token = token.strip(_TOKEN_STRIP)
        token = re.sub(r"[\u064b-\u0652\u0670\u0640]", "", token)
        if token:
            out.append(token)
    return out


def _bare_token(token):
    """Token with a leading conjunction/preposition removed when the
    remainder is a known duration word («ويوم»/«ليوم» -> «يوم»).
    «اليوم» (today) is deliberately not reduced to «يوم»."""
    if token[:1] in ("و", "ف", "ب", "ل") and len(token) > 2:
        rest = token[1:]
        if rest in _DURATION_UNITS or rest in (
                "نص", "نصف", "ربع", "دائم", "دائما", "للأبد",
                "ساعتين", "يومين", "أسبوعين", "اسبوعين"):
            return rest
    return token


def _permanent_match(text):
    """Match object for an explicit permanent word, or None.

    «دائم»/permanent/forever/perm must be whole words. «دائما» at
    the start followed by a description («دائما يسب») is an adverb
    about the member, not a duration; alone or trailing
    («سبام دائما») it is the duration."""
    tokens = _tokens(text)
    for i, token in enumerate(tokens):
        word = _bare_token(token)
        if word in ("دائم", "للأبد", "permanent", "permanently",
                    "forever", "perm"):
            return word
        if word in ("دائما", "دائمًا") and \
                (i > 0 or len(tokens) == 1):
            return word
    return None

_BARE_PHRASES = (
    (("نص", "ساعة"), 1800), (("نصف", "ساعة"), 1800),
    (("ربع", "ساعة"), 900), (("نص", "يوم"), 43200),
    (("نصف", "يوم"), 43200), (("ربع", "يوم"), 21600),
    (("نص", "أسبوع"), 302400), (("نصف", "أسبوع"), 302400),
    (("ربع", "أسبوع"), 151200), (("ساعتين", "ونص"), 9000),
    (("ساعتين", "ونصف"), 9000), (("ساعة", "ونص"), 5400),
    (("ساعة", "ونصف"), 5400), (("ساعة", "وربع"), 4500),
    (("يوم", "ونص"), 129600), (("يوم", "ونصف"), 129600),
    (("أسبوع", "ونص"), 907200), (("اسبوع", "ونص"), 907200),
    (("an", "hour"), 3600), (("a", "day"), 86400),
    (("a", "week"), 604800), (("a", "minute"), 60),
    (("ساعتين",), 7200), (("يومين",), 172800),
    (("أسبوعين",), 1209600), (("اسبوعين",), 1209600),
    (("دقيقة",), 60), (("دقيقه",), 60), (("دقائق",), 60),
    (("ساعة",), 3600), (("ساعه",), 3600), (("ساعات",), 3600),
    (("يوم",), 86400), (("أسبوع",), 604800),
    (("اسبوع",), 604800), (("minute",), 60),
    (("hour",), 3600), (("day",), 86400), (("week",), 604800),
)


def _word_norm(word):
    token = word.strip(_TOKEN_STRIP).lower()
    return re.sub(r"[\u064b-\u0652\u0670\u0640]", "", token)


def _bare_duration(text):
    """(seconds, reason) for a bare unit phrase («ساعة»/«نص يوم»/
    «يوم ونص») as whole tokens, else (None, text). «يوميات» and
    «نصب» never match."""
    words = (text or "").split()
    norms = [_word_norm(w) for w in words]
    for phrase, unit in _BARE_PHRASES:
        n = len(phrase)
        for i in range(len(norms) - n + 1):
            window = norms[i:i + n]
            if _bare_token(window[0]) == phrase[0] and \
                    tuple(window[1:]) == phrase[1:]:
                reason = " ".join(words[:i] + words[i + n:])
                return unit, reason.strip(" ،,-")
    # Attached half: «ساعةونص» / «يومونصف».
    for i, norm in enumerate(norms):
        for suffix in ("ونصف", "ونص"):
            if norm.endswith(suffix) and \
                    _bare_token(norm[:-len(suffix)]) in _DURATION_UNITS:
                base = _DURATION_UNITS[_bare_token(
                    norm[:-len(suffix)])]
                reason = " ".join(words[:i] + words[i + 1:])
                return base + base // 2, reason.strip(" ،,-")
    return None, text



def parse_duration(rest, default_seconds):
    """(seconds or None for permanent, reason). Caps at 365 days;
    Telegram treats <30s or >366d ban/restrict as permanent, so
    temporary durations are clamped into [60s, 365d]. Duration
    words must stand alone: «نصب»/«يوميات»/"permission" are
    reasons, never durations."""
    if not isinstance(rest, str):
        rest = ""
    try:
        default_seconds = int(default_seconds)
    except (TypeError, ValueError):
        default_seconds = 0
    text = rest.strip().translate(_AR_DIGITS)
    # Decimal comma / Arabic decimal separator: «1,5 ساعة» = 1.5h,
    # never the 5 after the comma alone.
    text = text.replace("٫", ".")
    text = re.sub(r"(\d),(\d)", r"\1.\2", text)
    # «مو دائم، يوم واحد» / «مو للأبد» / "never ban forever": a
    # negated permanent is a temporary ban, never permanent.
    text = re.sub(
        r"(مو|مش|غير|لا|ما|never|not|non|no)[\s\-]+"
        r"(?:تحظره|تحظرها|تحظر|يبقى|يكون|ban|be)?[\s\-]*"
        r"(دائمًا|دائما|دائم|للأبد|permanently|permanent|forever|"
        r"perm)(?!\w)",
        " ", text, flags=re.I)
    text = " ".join(text.split())
    low = text.lower()
    permanent = _permanent_match(text)
    if permanent:
        words = text.split()
        for i, word in enumerate(words):
            if _bare_token(_word_norm(word)) == permanent:
                del words[i]
                break
        return None, _clean_reason(" ".join(words))
    seconds, reason = None, text
    # Compound durations sum: "2h30m", «2 ساعة 30 دقيقة». A negated
    # component («مو 3 أيام، ساعة») is dropped, never added; the
    # remaining bare unit then carries the duration.
    matches = list(re.finditer(
        r"(-?\d+(?:\.\d+)?)\s*(دقيقة|دقائق|دقيقه|ساعة|ساعات|ساعه|يوم|أيام|ايام|"
        r"أسبوع|اسبوع|أسابيع|minutes?|min|hours?|days?|weeks?|"
        r"[mhdw])(?![a-z])" + _UNIT_END, low))
    if matches:
        total, kept = 0, []
        for match in matches:
            before = low[max(0, match.start() - 8):match.start()]
            negated = bool(re.search(
                r"(مو|مش|لا|ما|not|never)\s*$", before))
            digits = match.group(1).replace(".", "").lstrip("-")
            if negated:
                pass
            elif len(digits) > 7:
                # Absurd digit runs cap at the maximum, no crash.
                total = 365 * 86400
            elif float(match.group(1)) > 0:
                total += int(float(match.group(1)) *
                             _DURATION_UNITS[match.group(2)])
            # Negative/zero component is a typo, never its abs value.
            span_start = match.start()
            if negated:
                # Drop the negation word with its component so the
                # reason is not left as a bare «مو».
                neg = re.search(
                    r"(مو|مش|لا|ما|not|never)\s*$", before)
                if neg:
                    span_start = match.start() - len(before) + \
                        neg.start()
            kept.append((span_start, match.end()))
        pieces, pos = [], 0
        for start, end in kept:
            pieces.append(text[pos:start])
            pos = end
        pieces.append(text[pos:])
        reason = " ".join("".join(pieces).split())
        if total > 0:
            seconds = total
            half = re.search(
                r"(?<![^\W\d_])(?:ونصف|ونص)(?!\w)", reason)
            if half:
                last_unit = _DURATION_UNITS[matches[-1].group(2)]
                seconds = total + last_unit // 2
                reason = (reason[:half.start()] +
                          reason[half.end():]).strip()
        else:
            # Every numeric component was negated/zero: a remaining
            # bare unit («مو 3 أيام، ساعة») is the duration.
            bare, bare_reason = _bare_duration(reason)
            if bare is not None:
                seconds, reason = bare, bare_reason
                if set(_tokens(reason)) <= {
                        "مو", "مش", "لا", "ما", "not", "never"}:
                    reason = ""
            else:
                seconds = default_seconds
    else:
        word_match = re.search(
            r"(?:ال)?(واحدة|واحد|اثنتين|اثنين|تنين|ثلاثة|ثلاث|أربعة|اربعة|"
            r"أربع|اربع|خمسة|خمس|ستة|ست|سبعة|سبع|ثمانية|ثماني|"
            r"تسعة|تسع|عشرة|عشر)\s+"
            r"(دقائق|دقيقة|ساعات|ساعة|أيام|ايام|يوم|أسابيع|أسبوع|اسبوع)"
            + _UNIT_END, low)
        if word_match:
            numbers = {"واحد": 1, "واحدة": 1, "اثنين": 2,
                       "اثنتين": 2, "تنين": 2, "ثلاث": 3,
                       "ثلاثة": 3, "أربع": 4, "اربع": 4,
                       "أربعة": 4, "اربعة": 4, "خمس": 5,
                       "خمسة": 5, "ست": 6, "ستة": 6, "سبع": 7,
                       "سبعة": 7, "ثماني": 8, "ثمانية": 8,
                       "تسع": 9, "تسعة": 9, "عشر": 10, "عشرة": 10}
            units = {"دقيقة": 60, "دقائق": 60, "ساعة": 3600,
                     "ساعات": 3600, "يوم": 86400, "أيام": 86400,
                     "ايام": 86400, "أسبوع": 604800,
                     "اسبوع": 604800, "أسابيع": 604800}
            seconds = numbers[word_match.group(1)] * \
                units[word_match.group(2)]
            reason = (text[:word_match.start()] +
                      text[word_match.end():]).strip()
            half = re.search(
                r"(?<![^\W\d_])(?:ونصف|ونص)(?!\w)", reason)
            if half:
                # «ثلاثة أيام ونص» = 3.5 days, half is not dropped.
                seconds += units[word_match.group(2)] // 2
                reason = (reason[:half.start()] +
                          reason[half.end():]).strip()
        else:
            bare, bare_reason = _bare_duration(text)
            if bare is not None:
                seconds, reason = bare, bare_reason
    if seconds is None:
        seconds = default_seconds
    seconds = max(60, min(seconds, 365 * 86400))
    return seconds, _clean_reason(reason)

def _clean_reason(reason):
    reason = re.sub(r"^(ذا|هذا|هذي|دي|ده)\b\s*", "",
                    (reason or "").strip())
    return reason.strip(" ،,-")[:200]


def has_explicit_duration(rest):
    """True when the moderator named a duration (or permanent) as
    whole words. «ثلاث ساعات»/«دقيقة»/«نص يوم» count; a bare
    number or a reason that merely contains a unit substring
    («سبام 99 مرة»/«نصب»/«يوميات»/"permission") does not, so it
    stays a permanent-ban confirmation instead of a silent
    one-minute ban."""
    if not isinstance(rest, str) or not rest.strip():
        return False
    text = rest.translate(_AR_DIGITS).lower()
    if _permanent_match(text):
        return True
    if re.search(
            r"\d\s*(?:دقيقة|دقائق|دقيقه|ساعة|ساعات|ساعه|يوم|أيام|ايام|"
            r"أسبوع|اسبوع|أسابيع|minutes?|min|hours?|days?|weeks?|"
            r"[mhdw])(?![a-z])" + _UNIT_END, text):
        return True
    tokens = [_bare_token(t) for t in _tokens(text)]
    units = {"دقيقة", "دقيقه", "دقائق", "ساعة", "ساعه", "ساعات",
             "ساعتين", "يوم", "يومين", "أيام", "ايام", "أسبوع",
             "اسبوع", "أسبوعين", "اسبوعين", "أسابيع", "minute",
             "minutes", "min", "hour", "hours", "day", "days",
             "week", "weeks"}
    for i, token in enumerate(tokens):
        if token in units:
            return True
        # A fraction counts only with its unit («نص ساعة»/
        # «ساعة ونص»), never «نشر نص ممنوع».
        if token in ("نص", "نصف", "ربع", "ونص", "ونصف", "وربع"):
            neighbours = tokens[max(0, i - 1):i] + tokens[i + 1:i + 2]
            if any(n in units for n in neighbours):
                return True
        if (token.endswith("ونصف") and token[:-4] in units) or \
                (token.endswith("ونص") and token[:-3] in units):
            return True
    return False


def parse_count(rest, default=10, cap=100):
    text = rest.translate(_AR_DIGITS) \
        if isinstance(rest, str) else ""
    match = re.search(r"(-?)\s*(\d+)", text)
    if not match:
        return default
    if match.group(1) == "-":
        # «تنظيف -5» is a typo: safest minimum, never 5 deletions.
        return 1
    match = re.search(r"\d+", text[match.start():])
    if len(match.group()) > 6:  # absurd digit run: cap, never crash
        return cap
    return max(1, min(int(match.group()), cap))


def _duration_label(seconds):
    if seconds is None:
        return "دائم"
    if seconds % 604800 == 0:
        return f"{seconds // 604800} أسبوع"
    if seconds % 86400 == 0:
        return f"{seconds // 86400} يوم"
    if seconds % 3600 == 0:
        return f"{seconds // 3600} ساعة"
    return f"{max(1, seconds // 60)} دقيقة"


async def _member_status(bot, chat_id, user_id):
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return getattr(member, "status", "") or ""
    except Exception:
        return ""


_PERMISSION_FIELDS = (
    "can_send_messages", "can_send_audios", "can_send_documents",
    "can_send_photos", "can_send_videos", "can_send_video_notes",
    "can_send_voice_notes", "can_send_polls",
    "can_send_other_messages", "can_add_web_page_previews",
    "can_invite_users", "can_change_info", "can_pin_messages",
    "can_manage_topics")
# Never handed back by an unban/unrestrict, whatever the group
# default says: these are admin-flavoured, not member rights.
_NEVER_GRANT = {"can_invite_users", "can_change_info",
                "can_pin_messages", "can_manage_topics"}


def _safe_permissions():
    """Plain member rights: talk and send media, nothing else."""
    return ChatPermissions(
        can_send_messages=True, can_send_audios=True,
        can_send_documents=True, can_send_photos=True,
        can_send_videos=True, can_send_video_notes=True,
        can_send_voice_notes=True, can_send_polls=False,
        can_send_other_messages=False,
        can_add_web_page_previews=False, can_invite_users=False,
        can_change_info=False, can_pin_messages=False,
        can_manage_topics=False)


async def _member_permissions(bot, chat_id):
    """Permissions an unban/unrestrict restores: the group's own
    defaults (so a locked or media-off group stays that way for
    this member too), capped so invite/info/pin/topics are never
    granted.  Falls back to plain safe member rights when the
    chat defaults cannot be read.  Never the full bundle."""
    try:
        chat = await bot.get_chat(chat_id)
        defaults = getattr(chat, "permissions", None)
    except Exception:
        defaults = None
    if defaults is None:
        return _safe_permissions()
    values = {}
    for field in _PERMISSION_FIELDS:
        if field in _NEVER_GRANT:
            values[field] = False
            continue
        value = getattr(defaults, field, None)
        # Unknown default: messages on, everything else off.
        values[field] = bool(value) if value is not None \
            else field == "can_send_messages"
    return ChatPermissions(**values)


async def _guard(B, ch, actor_id, action, target_id, bot, chat_id,
                 force_fresh=False):
    """(allowed, refusal). Strict rank + Telegram-admin shield."""
    jb = _jb()
    if getattr(B, "is_banned", lambda _uid: False)(actor_id):
        return False, "حسابك موقوف من البوت."
    actor_rank = jb.channel_rank(B, ch, actor_id)
    if action == "rules" and min_rank(ch, action) == "viewer":
        return True, ""  # anyone may read the rules
    if actor_rank not in ("owner", "admin"):
        if ch.get("owner_access_ok") is False or \
                not core.safe_bool(ch.get("owner_access_ok", True), True):
            return False, "صلاحية صاحب المجموعة موقوفة حاليًا."
        entry = next((e for e in jb.staff_of(ch)
                      if core.safe_int(e.get("user_id"))
                      == core.safe_int(actor_id)), None)
        if entry is not None and jb.staff_restricted(entry):
            return False, "رتبتك مقيدة مؤقتًا من صاحب المجموعة."
    if actor_rank is None or not rank_at_least(
            actor_rank, min_rank(ch, action)):
        return False, (f"أمر «{ACTIONS[action][0]}» يحتاج رتبة "
                       f"{jb.rank_label(min_rank(ch, action))} وفوق.")
    if action in SENSITIVE_ACTIONS:
        # Fail closed on doubt: unverifiable adminship refuses.
        fresh, _ch = await jb.verify_actor_fresh(
            B, bot, ch, actor_id, force=force_fresh)
        if not fresh:
            return False, ("ما قدرت أؤكد إشرافيتك الفعلية في "
                           "القناة/المجموعة، فما نفذت الأمر. إذا "
                           "رجعت مشرفًا بصلاحية نشر أعد المحاولة.")
    if target_id and action not in ("pin", "unpin", "info",
                                    "welcome", "rules"):
        if target_id == actor_id:
            return False, "ما تقدر تنفذ الأمر على نفسك."
        if core.safe_int(ch.get("added_by")) == target_id:
            return False, "ما ينفذ الأمر على صاحب المجموعة."
        target_rank = jb.channel_rank(B, ch, target_id)
        if target_rank and RANK_ORDER.index(target_rank) >= \
                RANK_ORDER.index(actor_rank) and \
                actor_rank != "owner":
            return False, "ما ينفذ الأمر على رتبة مساوية أو أعلى منك."
        if action in ("ban", "kick", "restrict", "mute", "warn",
                      "delete"):
            status = await _member_status(bot, chat_id, target_id)
            if status == "creator":
                return False, "ما ينفذ الأمر على منشئ المجموعة."
            if status == "administrator" and actor_rank != "owner":
                return False, ("ما ينفذ الأمر على مشرف تلجرام "
                               "إلا بأمر صاحب المجموعة.")
    return True, ""


async def _log(B, bot, ch, actor_id, action, detail):
    jb = _jb()
    try:
        jb.log_protection(B, ch, actor_id, f"group_cmd_{action}",
                          detail)
    except Exception:
        pass
    await jb.log_staff_notify(B, bot, ch, actor_id,
                              f"أمر مجموعة: {ACTIONS[action][0]}",
                              detail)
    owner = core.safe_int(ch.get("added_by"))
    if owner and owner != actor_id and \
            not jb.control_group_of(B, owner):
        await jb._send(B, bot, owner,
                       f"سجل أوامر المجموعة | {ch.get('title')}\n"
                       f"{ACTIONS[action][0]} بواسطة {actor_id}\n"
                       f"{detail}")


def _target_name(user):
    name = " ".join(filter(None, [getattr(user, "first_name", ""),
                                  getattr(user, "last_name", "")]))
    return name or str(getattr(user, "id", ""))


UNDO_FOR = {"ban": "unban", "mute": "unban", "restrict": "unban",
            "warn": "warn_remove", "pin": "unpin", "unpin": "pin",
            "lock": "unlock", "unlock": "lock", "slow": "slow_off"}


def _undo_markup(B, ch, actor_id, chat_id, action, target_id=None,
                 message_id=None):
    """Instant undo button after a reversible action (5 min)."""
    inverse = UNDO_FOR.get(action)
    if not inverse:
        return None
    pending_id = uuid.uuid4().hex[:16]
    B.store.put("group_cmd_pending", pending_id, {
        "id": pending_id, "kind": "undo", "inverse": inverse,
        "action": action, "channel_doc": ch["id"],
        "chat_id": chat_id, "actor_id": actor_id,
        "target_id": target_id, "message_id": message_id,
        "expires_at": core.iso(datetime.now(timezone.utc)
                               + timedelta(seconds=CONFIRM_TTL))})
    return InlineKeyboardMarkup([[InlineKeyboardButton(
        "تراجع فوري", callback_data=f"jb:gcmd_undo:{pending_id}")]])


async def _run_undo(B, context, ch, pending):
    bot = context.bot
    chat_id, target = pending["chat_id"], pending.get("target_id")
    inverse = pending.get("inverse")
    if inverse == "unban":
        await bot.unban_chat_member(chat_id, target,
                                    only_if_banned=True)
        await bot.restrict_chat_member(
            chat_id, target, permissions=await _member_permissions(bot, chat_id))
        return f"تراجعت: فك الحظر والتقييد عن {target}."
    if inverse == "warn_remove":
        doc_id = f"{ch['id']}_{target}"
        doc = B.store.get("group_warnings", doc_id) or {}
        doc["count"] = max(0, core.safe_int(doc.get("count")) - 1)
        history = doc.get("history") \
            if isinstance(doc.get("history"), list) else []
        doc["history"] = history[:-1]
        B.store.put("group_warnings", doc_id, doc)
        return f"تراجعت: حذفت آخر تحذير عن {target}."
    if inverse == "unpin":
        await bot.unpin_chat_message(
            chat_id, message_id=pending.get("message_id"))
        return "تراجعت: فككت التثبيت."
    if inverse == "pin":
        await bot.pin_chat_message(chat_id,
                                   pending.get("message_id"))
        return "تراجعت: أعدت التثبيت."
    if inverse in ("lock", "unlock"):
        locked = inverse == "lock"
        await bot.set_chat_permissions(
            chat_id, ChatPermissions(can_send_messages=False)
            if locked else _safe_permissions())
        return "تراجعت: " + ("قفلت الكلام." if locked
                              else "فتحت الكلام.")
    if inverse == "slow_off":
        await bot.set_chat_slow_mode_delay(chat_id, 0)
        return "تراجعت: أوقفت الوضع البطيء."
    return "ما فيه تراجع لهذا الإجراء."


async def handle(B, update, context, ch):
    """Run a group command if the message is one. True = handled."""
    jb = _jb()
    # Edited messages never run admin commands: editing an old
    # message into a ban/clean command must not execute it.
    # (Protection still rescans edited content separately.)
    if getattr(update, "edited_message", None) is not None \
            and update.message is None:
        return False
    msg = update.message
    if msg is None:
        return False
    if not ch.get("id"):
        ch = dict(ch)
        ch["id"] = f"chat{msg.chat.id}"
    text = (getattr(msg, "text", None) or "").strip()
    parsed = parse_group_command(text)
    if not parsed:
        return False
    action, rest, slashed = parsed
    mention = command_mention(text)
    if mention:
        own = str(getattr(context.bot, "username", "") or "").lower()
        if mention != own:
            return False  # command addressed to another bot
    reply = getattr(msg, "reply_to_message", None)
    if not slashed and reply is None:
        return False  # bare words only count as a reply command
    mode = commands_mode(ch)
    if mode == "off" or (mode == "slash" and not slashed):
        return False
    chat_id = msg.chat.id
    actor_id = update.effective_user.id
    target = getattr(reply, "from_user", None) if reply else None
    target_id = getattr(target, "id", None)
    staff = jb.channel_rank(B, ch, actor_id) is not None
    if action in NEEDS_REPLY and not target_id:
        if staff:  # ordinary members spamming commands get silence
            await jb._send(B, context.bot, chat_id,
                           f"أمر «{ACTIONS[action][0]}» يكون بالرد على "
                           "رسالة العضو.")
        return True
    if getattr(target, "is_bot", False) and action not in (
            "pin", "unpin", "info", "welcome"):
        if staff:
            await jb._send(B, context.bot, chat_id,
                           "ما ينفذ الأمر على بوت.")
        return True
    ok, refusal = await _guard(B, ch, actor_id, action,
                               target_id, context.bot, chat_id)
    if not ok:
        # Silent for non-staff spam of commands; tell staff why.
        if jb.channel_rank(B, ch, actor_id) is not None:
            await jb._send(B, context.bot, chat_id, refusal)
        return True
    limiter = getattr(B, "RATE_LIMITER", None)
    if limiter is not None and not limiter.allow(
            f"gcmd:{chat_id}:{actor_id}", 20, window_seconds=60):
        await jb._send(B, context.bot, chat_id,
                       "وصلت حد أوامر المجموعة، انتظر دقيقة.")
        return True
    bot = context.bot
    name = _target_name(target) if target else ""
    try:
        if action == "delete":
            await bot.delete_message(chat_id, reply.message_id)
            note = f"حذفت رسالة {name} ({target_id})."
        elif action == "warn":
            seconds, reason = parse_duration(rest, 0)
            doc_id = f"{ch['id']}_{target_id}"
            doc = B.store.get("group_warnings", doc_id) or {
                "id": doc_id, "channel_doc": ch["id"],
                "user_id": target_id, "count": 0, "history": []}
            doc["count"] = core.safe_int(doc.get("count")) + 1
            history = doc.get("history") \
                if isinstance(doc.get("history"), list) else []
            history.append({"by": actor_id, "reason": reason,
                            "at": core.iso(datetime.now(
                                timezone.utc))})
            doc["history"] = history[-50:]
            B.store.put("group_warnings", doc_id, doc)
            note = (f"تحذير {doc['count']} لـ{name} ({target_id})"
                    + (f": {reason}" if reason else "."))
        elif action in ("mute", "restrict"):
            default = 3600 if action == "mute" else 86400
            seconds, reason = parse_duration(rest, default)
            until = None if seconds is None else \
                datetime.now(timezone.utc) + timedelta(
                    seconds=seconds)
            perms = ChatPermissions(can_send_messages=False) \
                if action == "mute" else ChatPermissions(
                    can_send_messages=True,
                    can_send_audios=False, can_send_documents=False,
                    can_send_photos=False, can_send_videos=False,
                    can_send_video_notes=False,
                    can_send_voice_notes=False, can_send_polls=False,
                    can_send_other_messages=False,
                    can_add_web_page_previews=False)
            await bot.restrict_chat_member(
                chat_id, target_id, permissions=perms,
                until_date=until)
            note = (f"{ACTIONS[action][0]} {name} ({target_id}) "
                    f"مدة {_duration_label(seconds)}"
                    + (f": {reason}" if reason else "."))
        elif action == "ban":
            seconds, reason = parse_duration(rest, 0)
            if seconds is None or not has_explicit_duration(rest):
                # No explicit duration = permanent: confirm first.
                pending_id = uuid.uuid4().hex[:16]
                B.store.put("group_cmd_pending", pending_id, {
                    "id": pending_id, "kind": "ban",
                    "channel_doc": ch["id"], "chat_id": chat_id,
                    "actor_id": actor_id, "target_id": target_id,
                    "reason": reason,
                    "expires_at": core.iso(
                        datetime.now(timezone.utc)
                        + timedelta(seconds=CONFIRM_TTL))})
                rows = [[InlineKeyboardButton(
                    "تأكيد الحظر الدائم",
                    callback_data=f"jb:gcmd_do:{pending_id}"),
                    InlineKeyboardButton(
                        "إلغاء",
                        callback_data=f"jb:gcmd_no:{pending_id}")]]
                await jb._send(
                    B, bot, chat_id,
                    f"تأكيد حظر {name} ({target_id}) دائمًا؟"
                    + (f"\nالسبب: {reason}" if reason else "")
                    + "\nالتأكيد من نفس المشرف خلال 5 دقائق.",
                    InlineKeyboardMarkup(rows))
                return True
            until = datetime.now(timezone.utc) + timedelta(
                seconds=seconds)
            await bot.ban_chat_member(chat_id, target_id,
                                      until_date=until)
            note = (f"حظر {name} ({target_id}) مدة "
                    f"{_duration_label(seconds)}"
                    + (f": {reason}" if reason else "."))
        elif action == "kick":
            _s, reason = parse_duration(rest, 0)
            await bot.ban_chat_member(chat_id, target_id)
            await bot.unban_chat_member(chat_id, target_id,
                                        only_if_banned=True)
            note = (f"طرد {name} ({target_id})، يقدر يرجع برابط "
                    "دعوة" + (f": {reason}" if reason else "."))
        elif action == "unban":
            await bot.unban_chat_member(chat_id, target_id,
                                        only_if_banned=True)
            await bot.restrict_chat_member(
                chat_id, target_id,
                permissions=await _member_permissions(
                    bot, chat_id))
            note = f"فك الحظر والتقييد عن {name} ({target_id})."
        elif action == "pin":
            await bot.pin_chat_message(chat_id, reply.message_id)
            note = "ثبّتت الرسالة."
        elif action == "unpin":
            await bot.unpin_chat_message(
                chat_id, message_id=reply.message_id)
            note = "فككت تثبيت الرسالة."
        elif action == "lock":
            await bot.set_chat_permissions(
                chat_id, ChatPermissions(can_send_messages=False))
            note = "قفلت كلام الأعضاء. الفتح بأمر /فتح."
        elif action == "unlock":
            await bot.set_chat_permissions(
                chat_id, _safe_permissions())
            note = "فتحت كلام الأعضاء."
        elif action == "slow":
            # Slow-mode values are plain seconds (10/30/60...),
            # not durations clamped to a minute.
            plain = re.search(r"(\d+)\s*(ثانية|ثواني|seconds?|s)?\s*$",
                              (rest or "").strip().translate(_AR_DIGITS),
                              re.I)
            if plain and not re.search(
                    r"دقيقة|ساعة|يوم|minute|hour", rest or "", re.I):
                seconds = int(plain.group(1))
            else:
                seconds, _r = parse_duration(rest, 60)
            if re.search(r"إيقاف|ايقاف|off", rest or "", re.I):
                seconds = 0
            delay = min(SLOW_ALLOWED,
                        key=lambda v: abs(v - (seconds or 0)))
            await bot.set_chat_slow_mode_delay(chat_id, delay)
            note = ("أوقفت الوضع البطيء." if delay == 0 else
                    f"الوضع البطيء: رسالة كل {delay} ثانية.")
        elif action == "info":
            note = await _info_text(B, ch, target, bot, chat_id)
        elif action == "rules":
            note = jb.rules_text(ch, B.user_language(
                ch.get("added_by")))
        elif action == "welcome":
            who = name if target else "بالجميع"
            note = jb.welcome_text(
                ch, who, B.user_language(ch.get("added_by")))
        elif action == "clean":
            count = parse_count(rest)
            pending_id = uuid.uuid4().hex[:16]
            B.store.put("group_cmd_pending", pending_id, {
                "id": pending_id, "kind": "clean",
                "channel_doc": ch["id"], "chat_id": chat_id,
                "actor_id": actor_id, "count": count,
                "from_message_id": msg.message_id,
                "expires_at": core.iso(
                    datetime.now(timezone.utc)
                    + timedelta(seconds=CONFIRM_TTL))})
            rows = [[InlineKeyboardButton(
                f"تأكيد حذف آخر {count} رسالة",
                callback_data=f"jb:gcmd_do:{pending_id}"),
                InlineKeyboardButton(
                    "إلغاء",
                    callback_data=f"jb:gcmd_no:{pending_id}")]]
            await jb._send(
                B, bot, chat_id,
                f"تأكيد تنظيف آخر {count} رسالة قبل أمرك؟ "
                "الحذف ما يتراجع، والتأكيد من نفس المشرف "
                "خلال 5 دقائق.",
                InlineKeyboardMarkup(rows))
            return True
        else:  # pragma: no cover - parse only yields known actions
            return False
    except TelegramError as exc:
        await jb._send(B, bot, chat_id,
                       "تعذر تنفيذ الأمر، تأكد أن البوت مشرف "
                       f"بصلاحيات الحذف والتقييد والحظر. ({exc})")
        return True
    await _log(B, bot, ch, actor_id, action, note)
    markup = _undo_markup(
        B, ch, actor_id, chat_id, action, target_id,
        reply.message_id if reply else None)
    await jb._send(B, bot, chat_id,
                   jb.signed_text(ch, note), markup)
    return True


async def _info_text(B, ch, target, bot, chat_id):
    jb = _jb()
    target_id = target.id
    status = await _member_status(bot, chat_id, target_id)
    rank = jb.channel_rank(B, ch, target_id)
    warnings = B.store.get("group_warnings",
                           f"{ch['id']}_{target_id}") or {}
    strikes = B.store.get("protection_strikes",
                          f"{ch['id']}_{target_id}") or {}
    member = B.store.get("protection_members",
                         f"{ch['id']}_{target_id}") or {}
    lines = [f"معلومات {_target_name(target)} ({target_id})",
             f"حالة تلجرام: {status or 'غير معروفة'}",
             "رتبة البوت: " + (jb.rank_label(rank)
                                 if rank else "عضو"),
             f"تحذيرات المشرفين: "
             f"{core.safe_int(warnings.get('count'))}",
             f"مخالفات الحماية: {core.safe_int(strikes.get('count'))}",
             f"رسائل مرصودة: {core.safe_int(member.get('messages'))}"]
    if member.get("first_seen"):
        lines.append(f"أول ظهور مرصود: "
                     f"{str(member['first_seen'])[:10]}")
    return "\n".join(lines)


async def on_callback(B, update, context, data):
    """jb:gcmd* callbacks: settings screen + confirmations."""
    jb = _jb()
    uid = update.effective_user.id
    lang = jb._lang(B, uid)
    parts = data.split(":")
    head = parts[1] if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""
    arg2 = parts[3] if len(parts) > 3 else ""
    if head in ("gcmd_do", "gcmd_no", "gcmd_undo"):
        pending = B.store.get("group_cmd_pending", arg)
        if not pending:
            return True
        ch = jb.canonical_channel(B, pending.get("channel_doc"))
        actor_ok = uid == pending.get("actor_id") or (
            ch and jb.channel_rank(B, ch, uid) == "owner")
        expires = core.parse_iso(pending.get("expires_at"))
        if not actor_ok or not expires or \
                expires < datetime.now(timezone.utc):
            if expires and expires < datetime.now(timezone.utc):
                B.store.delete("group_cmd_pending", arg)
            return True
        if head != "gcmd_no" and uid != pending.get("actor_id"):
            # The owner confirming/undoing someone else's pending
            # action is themselves acting: prove their adminship
            # live too.  The pending record stays for a retry
            # inside its TTL; _guard below re-proves the original
            # actor, so a revoked requester still blocks it.
            if not ch:
                return True
            fresh, _ch = await jb.verify_actor_fresh(
                B, context.bot, ch, uid, force=True)
            if not fresh:
                await jb._send(
                    B, context.bot, pending["chat_id"],
                    "ما قدرت أؤكد إشرافيتك الفعلية، فما نفذت "
                    "التأكيد.")
                return True
        B.store.delete("group_cmd_pending", arg)
        if head == "gcmd_undo":
            if pending.get("kind") != "undo" or not ch:
                return True
            ok, refusal = await _guard(
                B, ch, pending["actor_id"],
                pending.get("action") or "warn",
                pending.get("target_id"), context.bot,
                pending["chat_id"], force_fresh=True)
            if not ok:
                await jb._send(B, context.bot, pending["chat_id"],
                               refusal)
                return True
            try:
                note = await _run_undo(B, context, ch, pending)
            except TelegramError as exc:
                await jb._send(B, context.bot, pending["chat_id"],
                               f"تعذر التراجع. ({exc})")
                return True
            await _log(B, context.bot, ch, pending["actor_id"],
                       pending.get("action") or "warn",
                       "تراجع فوري: " + note)
            await jb._send(B, context.bot, pending["chat_id"],
                           jb.signed_text(ch, note))
            return True
        if head == "gcmd_no":
            await jb._send(B, context.bot, pending["chat_id"],
                           "أُلغي الأمر.")
            return True
        # Re-check rank/shield at confirmation time, not just ask.
        kind = pending.get("kind")
        action = "ban" if kind == "ban" else "clean"
        ok, refusal = await _guard(
            B, ch, pending["actor_id"], action,
            pending.get("target_id"), context.bot,
            pending["chat_id"], force_fresh=True)
        if not ok:
            await jb._send(B, context.bot, pending["chat_id"],
                           refusal)
            return True
        try:
            if kind == "ban":
                await context.bot.ban_chat_member(
                    pending["chat_id"], pending["target_id"])
                note = (f"حظر دائم {pending['target_id']}"
                        + (f": {pending['reason']}"
                           if pending.get("reason") else "."))
            else:
                count = parse_count(str(pending.get("count")))
                start = core.safe_int(
                    pending.get("from_message_id"))
                ids = list(range(start - 1,
                                 max(0, start - 1 - count), -1))
                deleted = 0
                bulk = getattr(context.bot, "delete_messages", None)
                if bulk is not None:
                    try:
                        await bulk(pending["chat_id"], ids)
                        deleted = len(ids)
                    except TelegramError:
                        deleted = 0
                if not deleted:
                    for mid in ids:
                        try:
                            await context.bot.delete_message(
                                pending["chat_id"], mid)
                            deleted += 1
                        except TelegramError:
                            pass
                note = f"تنظيف: حُذفت {deleted} رسالة."
        except TelegramError as exc:
            await jb._send(B, context.bot, pending["chat_id"],
                           f"تعذر التنفيذ. ({exc})")
            return True
        await _log(B, context.bot, ch, pending["actor_id"],
                   action, note)
        markup = _undo_markup(
            B, ch, pending["actor_id"], pending["chat_id"], action,
            pending.get("target_id"))
        await jb._send(B, context.bot, pending["chat_id"], note,
                       markup)
        return True
    ch = jb.canonical_channel(B, arg)
    if not ch or not jb.channel_can(B, ch, uid, "moderate"):
        await jb.show_hub(B, update, context)
        return True
    if head == "gcmd_toggle":
        fresh, ch = await jb.verify_actor_fresh(
            B, context.bot, ch, uid)
        if not fresh:
            await show_settings(B, update, context, ch["id"],
                                notice="ما قدرت أؤكد إشرافيتك "
                                       "الفعلية، فما غيرت الوضع.")
            return True
        if jb.channel_rank(B, ch, uid) != "owner":
            await show_settings(B, update, context, ch["id"],
                                notice=jb._t(
                                    B, lang,
                                    "وضع أوامر المجموعة لصاحب "
                                    "المجموعة فقط.",
                                    "Only the owner sets the "
                                    "command mode."))
            return True
        cycle = ("slash", "both", "off")
        mode = cycle[(cycle.index(commands_mode(ch)) + 1) % 3]
        ch["group_cmd_mode"] = mode
        ch["group_commands_on"] = mode != "off"
        B.store.put("channels", ch["id"], ch)
        await jb.log_staff_notify(
            B, context.bot, ch, uid, "أوامر المجموعة",
            {"slash": "أوامر الشرطة فقط",
             "both": "الشرطة والكلام العادي",
             "off": "مطفأة كلها"}[mode])
    elif head == "gcmd_rank" and arg2 in ACTIONS:
        fresh, ch = await jb.verify_actor_fresh(
            B, context.bot, ch, uid)
        if not fresh:
            await show_settings(B, update, context, ch["id"],
                                notice="ما قدرت أؤكد إشرافيتك "
                                       "الفعلية، فما غيرت الرتبة.")
            return True
        # Only the owner re-tunes who may run which command.
        if jb.channel_rank(B, ch, uid) != "owner":
            await show_settings(B, update, context, ch["id"],
                                notice=jb._t(
                                    B, lang,
                                    "ضبط رتب الأوامر لصاحب "
                                    "المجموعة فقط.",
                                    "Only the owner tunes command "
                                    "ranks."))
            return True
        cfg = dict(ch.get("group_cmd_ranks") or {}) \
            if isinstance(ch.get("group_cmd_ranks"), dict) else {}
        cycle = RANK_ORDER
        current = min_rank(ch, arg2)
        cfg[arg2] = cycle[(cycle.index(current) + 1) % len(cycle)] \
            if current in cycle else "supervisor"
        ch["group_cmd_ranks"] = cfg
        B.store.put("channels", ch["id"], ch)
        await jb.log_staff_notify(
            B, context.bot, ch, uid, "أوامر المجموعة",
            f"{ACTIONS[arg2][0]}: {jb.rank_label(cfg[arg2])} وفوق")
    await show_settings(B, update, context, ch["id"])
    return True


async def show_settings(B, update, context, ch_id, notice=""):
    jb = _jb()
    uid = update.effective_user.id
    lang = jb._lang(B, uid)
    ch = jb.canonical_channel(B, ch_id)
    if not ch or not jb.channel_can(B, ch, uid, "moderate"):
        await jb.show_hub(B, update, context)
        return
    mode_labels = {"slash": ("أوامر الشرطة فقط", "Slash only"),
                   "both": ("الشرطة والكلام العادي",
                            "Slash and plain words"),
                   "off": ("مطفأة كلها", "All off")}
    rows = [[jb._btn(
        jb._t(B, lang, "أوامر المجموعة: ", "Group commands: ")
        + jb._t(B, lang, *mode_labels[commands_mode(ch)]),
        f"jb:gcmd_toggle:{ch['id']}")]]
    for action, (ar, en, _default) in ACTIONS.items():
        rows.append([jb._btn(
            f"{en if lang == 'en' else ar}: "
            f"{jb.rank_label(min_rank(ch, action), lang)}"
            + jb._t(B, lang, " وفوق", " and above"),
            f"jb:gcmd_rank:{ch['id']}:{action}")])
    rows.append(jb._back(B, lang, f"jb:protect:{ch['id']}"))
    body = jb._t(
        B, lang,
        "أوامر المشرفين داخل المجموعة بالرد على رسالة العضو: "
        "/حظر /طرد /تقييد /كتم /تحذير /حذف /فك /تثبيت، وبلا "
        "شرطة «احظر ذا». و/قفل /فتح /بطيء /معلومات /قوانين "
        "/ترحيب /تنظيف. الحظر الدائم والتنظيف بتأكيد، وكل "
        "إجراء ينسجل ويوصل صاحب المجموعة. اضغط أي أمر لتبديل "
        "أدنى رتبة تقدر تنفذه (لصاحب المجموعة).",
        "Staff commands in the group by replying to a member: "
        "/ban /kick /restrict /mute /warn /delete /unban /pin, "
        "or bare words. Plus /lock /unlock /slow /info /rules "
        "/welcome /clean. Permanent ban and clean need "
        "confirmation; every action is logged to the owner. "
        "Tap a command to cycle its minimum rank (owner only).")
    await B.render(update, context,
                   (notice + "\n\n" if notice else "") + body,
                   reply_markup=InlineKeyboardMarkup(rows))
