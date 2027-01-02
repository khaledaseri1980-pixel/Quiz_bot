"""Helpers that make Gemini's reading of a request safer and richer."""
from __future__ import annotations

import re
from datetime import datetime

import core
import smart_words

WEEKDAYS = ("Monday/الاثنين", "Tuesday/الثلاثاء", "Wednesday/الأربعاء",
            "Thursday/الخميس", "Friday/الجمعة", "Saturday/السبت",
            "Sunday/الأحد")

EXAMPLES = (
    "Examples of colloquial requests and their JSON:\n"
    "«ودّه بكرة» (post 2 was just discussed) -> "
    '{"action":"reschedule_post","position":2,"shift_hours":24}\n'
    "«شيل اللي عن القهوة» -> delete_posts with the position whose text "
    "is about coffee\n"
    "«أجّل حق الخميس ساعتين» -> reschedule_post on the Thursday post, "
    "shift_hours 2\n"
    "«امسح صور قناة الأخبار» -> "
    '{"action":"select_posts","operation":"delete",'
    '"filter":{"channel":"الأخبار","type":"photo"}}\n'
    "«كل منشورات الجمعة أخّرها ساعة إلا الأول» -> "
    '{"action":"select_posts","operation":"shift","shift_hours":1,'
    '"filter":{"weekday":4},"except_positions":[1]}\n'
    "«احذف القهوة، وأخّر الباقي كله ساعة إلا المباراة» "
    "(posts: 1 المباراة, 2 القهوة, 3 and 4 others) -> "
    '{"action":"compound","steps":['
    '{"action":"delete_posts","positions":[2]},'
    '{"action":"select_posts","operation":"shift","shift_hours":1,'
    '"filter":{"all":true},"except_positions":[1,2]}]} '
    "(«الباقي كله إلا N»: filter all:true and list EVERY excluded "
    "position explicitly in except_positions, including a post "
    "another step deletes, so it is not also shifted)\n"
    "«زبطه» with no clear target -> clarify with options\n"
    "«ودّه بعدين» with NO post just discussed -> clarify "
    "«أي منشور؟» with options; never guess the first post\n"
)

SELECT_RULE = (
    '- {"action":"select_posts","operation":"delete"|"shift",'
    '"shift_hours":H,"filter":{"all":true,"channel":"name",'
    '"weekday":0-6 (Monday=0),'
    '"type":"text|photo|video|audio|document","keyword":"word"},'
    '"except_positions":[N]} for every pending post matching ALL the '
    "filter fields. Use it for conditions; at least one filter field, "
    "never omit the filter or use {}. For «الباقي كله/الكل إلا N» "
    '(the rest/all except N) use "filter":{"all":true} with '
    "except_positions listing every excluded position explicitly, "
    "including any post another compound step deletes.\n")


_ALERT_UNSAFE = re.compile(
    r"[\x00-\x1f\x7f\u2028\u2029\u202a-\u202e\u2066-\u2069"
    r"\u200b-\u200f\ufeff]+")


def safe_alert_label(value, fallback: str = "بدون اسم",
                     limit: int = 64) -> str:
    """One-line, length-capped label for owner-alert text.

    A crafted first name / username / channel title must not
    forge extra alert lines (line injection) or reorder the
    alert with bidi controls. Non-text junk (dict/list from a
    restored record) is the fallback, never its repr.

    bot.py integration (full-audit-1, bot.py not edited here):
    bot._alert_label already covers first names; the remaining
    raw handles (``handle = f" @{tg.username}"``) should use
    ``" @" + safe_alert_label(username, "")`` when username is
    non-empty, or _alert_label should delegate to this."""
    if not isinstance(value, (str, int, float)) \
            or isinstance(value, bool):
        return fallback
    text = " ".join(_ALERT_UNSAFE.sub(" ", str(value)).split())
    try:
        limit = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        limit = 64
    return text[:limit].strip() or fallback


def weekday(value, tz_name: str) -> str:
    when = core.parse_iso(value)
    return WEEKDAYS[when.astimezone(core.tz(tz_name)).weekday()] \
        if when else "-"


def post_text(post: dict) -> str:
    if not isinstance(post, dict):
        return ""
    content = post.get("content")
    caption = post.get("caption")
    # A restored non-text caption (dict/list) is junk, not post text:
    # repr-ing it leaked its contents into matching/summaries.
    text = caption if isinstance(caption, str) and caption else (
        content.get("text") if isinstance(content, dict) else content)
    return " ".join(str(text or "").split()) if isinstance(
        text, (str, int, float)) else ""


def _norm(text) -> str:
    # Diacritics/tatweel are decoration: «قَهْوَة»/«قهــوة» must match
    # a post saying «قهوة», not silently match nothing.
    text = re.sub("[\u064b-\u0652\u0670\u0640]", "",
                  str(text or "").strip().lower())
    return re.sub("[أإآ]", "ا", text)


def _loose(text) -> str:
    # «الأخبار» must match a channel titled «أخبار ...» and vice versa
    return " ".join(w[2:] if w.startswith("ال") and len(w) > 3 else w
                    for w in _norm(text).split())


def _matches(needle, haystack) -> bool:
    """Substring match, except a 1-2 letter filter («ا») must be a
    whole word: as a substring it would match almost every channel
    title and silently widen a delete (sim1000)."""
    want = _loose(needle)
    if not want:
        return False
    have = _loose(haystack)
    if len(want) <= 2:
        return want in [w.strip("«»\"'()[]|،,.:؛-")
                        for w in have.split()]
    return want in have


MAX_SHIFT_HOURS = 720  # same bound ai_assistant validation uses


def _shift_value(value):
    """Coerced shift_hours, or None when missing/textual junk/
    zero/absurd: «2» from the model is fine, -999999/None/'x'
    must become a question, never a move (sim1000)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        text = value.strip().translate(
            str.maketrans("٠١٢٣٤٥٦٧٨٩٫٬", "0123456789.,")).replace(
                ",", "")
        if len(text) > 12 or not re.fullmatch(
                r"[+-]?\d+(?:\.\d+)?", text):
            return None
        value = float(text)
    if not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")) \
            or not value or not -MAX_SHIFT_HOURS <= value \
            <= MAX_SHIFT_HOURS:
        return None
    return int(value) if float(value).is_integer() else value


_ORDINALS = {"الأول": 1, "الاول": 1, "الأولى": 1, "الاولى": 1,
             "الثاني": 2, "الثانية": 2, "الثالث": 3, "الثالثة": 3,
             "الرابع": 4, "الرابعة": 4, "الخامس": 5, "الخامسة": 5,
             "السادس": 6, "السادسة": 6, "السابع": 7, "السابعة": 7,
             "الثامن": 8, "الثامنة": 8, "التاسع": 9, "التاسعة": 9,
             "العاشر": 10, "العاشرة": 10}


def _except_positions(raw, total: int):
    """Set of excluded positions, or None when any entry is junk.

    Model output may carry them as strings («1») or ordinal words
    («الأول»): ignoring those deleted the very post the user
    excepted (sim1000). A bool is junk too: True == 1 in Python,
    so ignoring it deleted post 1; it becomes a question, as does
    anything else unreadable/out of range."""
    if raw is None:
        return set()
    if isinstance(raw, (int, str)) and not isinstance(raw, bool):
        raw = [raw]
    if not isinstance(raw, (list, tuple)) or len(raw) > 1000:
        return None
    skip = set()
    for item in raw:
        if isinstance(item, bool):
            return None
        if isinstance(item, float) and item.is_integer():
            item = int(item)
        if isinstance(item, str):
            text = item.strip().translate(
                str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
            if text in _ORDINALS:
                item = _ORDINALS[text]
            elif re.fullmatch(r"\d{1,6}", text):
                item = int(text)
            else:
                return None
        if not isinstance(item, int) or not 1 <= item <= total:
            return None
        skip.add(item)
    return skip


_DESTRUCTIVE = {"delete_posts", "delete_matching",
                "delete_last_channels"}
_LIST_WORDS = ("ورني", "ورّني", "اعرض", "أعرض", "شوف", "قائمة",
               "المجدولة", "وش عندي", "ما عندي", "list", "show",
               "display")
_DELETE_WORDS = ("احذف", "امسح", "اشيل", "شيل", "الغ", "ألغ",
                 "delete", "remove", "cancel all")
# Every delete verb/noun shape, pronoun suffixes included
# («لا تشيلها»): a negated one must never authorise a delete plan,
# and a noun («حذف كل المجدولة») is a real delete request, not a
# list request (sim 2027-01-02 08:58).
_DELETE_RE = re.compile(
    r"(?:تحذف|يحذف|نحذف|احذف|تمسح|يمسح|نمسح|امسح|تشيل|يشيل|نشيل|"
    r"اشيل|شيل|تلغي|يلغي|الغي|الغاء|حذف|مسح|delete|deletion|"
    r"remove|removal)(?:ها|هم|هن|ه|ني|نا)?(?![\w])")
_NEG_BEFORE = re.compile(
    r"(?:^|\s)(?:لا|ولا|ما|مش|مو|never|not|no|don'?t|do not|"
    r"doesn'?t)\s+(?:\w+\s+)?$")


def _delete_intent(low: str) -> tuple[bool, bool]:
    """(positive delete asked, negated delete mentioned)."""
    positive = negated = False
    for match in _DELETE_RE.finditer(low):
        before = low[max(0, match.start() - 24):match.start()]
        after = low[match.end():match.end() + 6]
        if _NEG_BEFORE.search(before) or after.startswith((" لا", " مو")):
            negated = True
        else:
            positive = True
    return positive, negated


_PRONOUN_VERB_RE = re.compile(
    r"^(?:و|ف)?(?:ود|اخر|اجل|احذف|امسح|شيل|انشر|نزل|غير|عدل|"
    r"قدم|خل|خلي|زبط|صلح|كرر|وقف|حيد|صيفط|طرش|دز|حط|رسل|"
    r"ابعث|ابعت|الغي|كنسل|طير|بدل|ثبت|انسخ)"
    r"(?:ه|ها|هم|هن|هما|و|يه|يها|يهن)$")
_VAGUE_WORDS = {"زبطه", "سوها", "غيره", "عدله", "صلحه", "هذا",
                "ذا", "ده", "دي", "هاد", "هيك", "كذا", "ذاك"}
_ORDINAL_WORDS = {"الاول", "الأول", "الاولى", "الأولى", "الثاني",
                  "الثانية", "الثالث", "الثالثة", "الرابع",
                  "الرابعة", "الخامس", "الخامسة", "السادس",
                  "السابعة", "السابع", "الثامن", "التاسع",
                  "العاشر", "الاخير", "الأخير", "first", "second",
                  "third", "fourth", "fifth", "last"}
_ALL_WORDS = {"كل", "الكل", "كلها", "كلهم", "جميع", "جميعها",
              "الباقي", "all", "everything"}
_WEEKDAY_WORDS = {"الاثنين": 0, "الثلاثاء": 1, "الاربعاء": 2,
                  "الأربعاء": 2, "الخميس": 3, "الجمعة": 4,
                  "السبت": 5, "الاحد": 6, "الأحد": 6,
                  "monday": 0, "tuesday": 1, "wednesday": 2,
                  "thursday": 3, "friday": 4, "saturday": 5,
                  "sunday": 6}
# Words too common to name one post, even when they appear in a
# post's own text («احذفه اليوم» with three «اليوم» posts).
_GENERIC_WORDS = {"اليوم", "الليلة", "بكرة", "غدا", "الحين", "الان",
                  "الآن", "منشور", "منشورات", "قناة", "قنوات",
                  "جديد", "جديدة", "عرض", "عروض", "بعدين", "قبل",
                  "بعد", "ساعة", "ساعات", "يوم", "ايام", "أيام",
                  "اسبوع", "أسبوع", "وقت", "مرة", "واحد", "هذا",
                  "هذه", "اللي", "الذي", "التي", "على", "الى",
                  "إلى", "في", "من", "عن", "مع", "حق", "the",
                  "post", "posts", "channel", "today", "tomorrow",
                  "new", "please"}
_EN_PRONOUN_VERBS = {"delete", "remove", "move", "post", "publish",
                     "edit", "change", "pin", "copy", "delay",
                     "shift", "reschedule", "cancel", "send"}
_CREATION_RE = re.compile(
    r"(?:اكتب|جهز|جهّز|حضر|سو|سوي|انشئ|أنشئ|اصنع|ولد|write|"
    r"create|make|prepare)\s+(?:لي\s+)?(?:منشور|محتوى|نص|اعلان|"
    r"إعلان|رسالة|قصة|وصفة|post|content|text|ad)(?:ًا|ا)?\b")


def _request_words(request_text) -> list:
    text = _norm(str(request_text or "")[:2000])
    words = [w.strip("«»\"'()[]{}.,،:؛!?؟-—|/\\")
             for w in text.split()]
    return [w for w in words if w]


def _post_word_sets(posts) -> list:
    sets = []
    for post in posts:
        words = {w for w in _loose(post_text(post)).split()
                 if len(w) >= 3}
        title = post.get("channel_title")
        if isinstance(title, str):
            words |= {w for w in _loose(title).split()
                      if len(w) >= 3}
        sets.append(words)
    return sets


def identifies_target(request_text, posts) -> bool:
    """The words positively name one post (or all of them): an
    ordinal, «الكل», an explicit post number, a weekday with
    exactly one matching post, or a word that appears in exactly
    one post. A duration («٣ ساعات») or a common word («اليوم»
    in three posts) names nothing (sim 2027-01-02 09:58)."""
    posts = [p for p in (posts or []) if isinstance(p, dict)]
    words = _request_words(request_text)
    if any(w in _ORDINAL_WORDS or w in _ALL_WORDS for w in words):
        return True
    for i, w in enumerate(words):
        if w.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩",
                                      "0123456789")).isdigit():
            near = words[max(0, i - 1):i] + words[i + 1:i + 2]
            if any(n in ("منشور", "رقم", "#", "post", "number")
                   for n in near):
                return True
    for w in words:
        if w in _WEEKDAY_WORDS:
            matches = sum(
                1 for post in posts
                if (when := core.parse_iso(post.get("scheduled_at")))
                and when.weekday() == _WEEKDAY_WORDS[w])
            if matches == 1:
                return True
    sets = _post_word_sets(posts)
    for w in words:
        loose = _loose(w)
        if loose in _GENERIC_WORDS or w in _GENERIC_WORDS:
            continue
        if sum(1 for words_set in sets if loose in words_set) == 1:
            return True
    return False


def ambiguous_target(request_text, posts) -> bool:
    """«ودّه بعدين» with several posts and no named target.

    A bare pronoun verb names no post, however politely padded
    («احذفه لو سمحت بسرعة قبل ما يشوفه أحد»); the model must not
    guess the first one (real Gemini eval 2027-01-01, widened
    sim 2027-01-02 09:58). Only words that truly identify one
    post pass: an ordinal, «الكل», a post number, a weekday
    matching at most one post, or a word unique to one post.
    Creating a new post («اكتب منشورًا… وودّه بكرة») is not
    ambiguous, and neither is a negated verb alone. One pending
    post is unambiguous."""
    posts = [p for p in (posts or []) if isinstance(p, dict)]
    if len(posts) <= 1:
        return False
    words = _request_words(request_text)
    if not words:
        return False
    if _CREATION_RE.search(_norm(str(request_text or "")[:2000])):
        return False
    if identifies_target(request_text, posts):
        return False
    # A named weekday with no matching post is a specific
    # description, not a guess: let the model say none exists.
    # Two posts that weekday is a guess again.
    for w in words:
        if w in _WEEKDAY_WORDS:
            matches = sum(
                1 for post in posts
                if (when := core.parse_iso(post.get("scheduled_at")))
                and when.weekday() == _WEEKDAY_WORDS[w])
            if matches == 0:
                return False
    # «أجّل حق الجمعة» with two Friday posts: the weekday is a
    # description matching several posts, pronoun or not.
    bare_verbs = {"احذف", "امسح", "شيل", "اجل", "اخر", "قدم",
                  "انشر", "نزل", "غير", "عدل", "كرر", "وقف",
                  "ثبت", "انسخ", "الغي", "حيد"} | _EN_PRONOUN_VERBS
    if any(w in bare_verbs or _PRONOUN_VERB_RE.match(w)
           for w in words):
        for w in words:
            if w in _WEEKDAY_WORDS and sum(
                    1 for post in posts
                    if (when := core.parse_iso(
                        post.get("scheduled_at")))
                    and when.weekday() == _WEEKDAY_WORDS[w]) >= 2:
                return True
    negations = {"لا", "ما", "مش", "مو", "never", "not", "no",
                 "don't", "dont"}
    for i, w in enumerate(words):
        negated = i > 0 and words[i - 1] in negations
        if negated:
            continue
        if _PRONOUN_VERB_RE.match(w) or w in _VAGUE_WORDS:
            return True
        if w in _EN_PRONOUN_VERBS and any(
                n in ("it", "this", "that")
                for n in words[i + 1:i + 3]):
            return True
    return False

def _is_delete_all_step(step) -> bool:
    """A step that deletes every pending post, un-narrowed."""
    if not isinstance(step, dict):
        return False
    if step.get("action") == "delete_posts":
        return step.get("all") is True
    if step.get("action") == "select_posts" \
            and step.get("operation") == "delete":
        rule = step.get("filter")
        if not isinstance(rule, dict) or rule.get("all") is not True:
            return False
        if any(k in rule for k in
               ("channel", "weekday", "type", "keyword")):
            return False
        excepted = step.get("except_positions")
        return not (isinstance(excepted, (list, tuple))
                    and len(excepted) > 0)
    return False


_EXCEPTION_RE = re.compile(
    r"(?:^|\s)(?:الا|ما عدا|باستثناء|غير|except(?:\s+for)?|"
    r"but\s+not)\s+(?:the\s+)?"
    r"(?:ال)?(?:اول|اولى|ثاني|ثانية|ثالث|رابع|خامس|سادس|سابع|"
    r"ثامن|تاسع|عاشر|اخير|منشور|رقم|first|second|third|last|"
    r"post|\d)")
_EXCEPTION_NAMED_RE = re.compile(
    r"(?:^|\s)(?:الا|ما عدا|باستثناء|except(?:\s+for)?)\s+"
    r"ال(?!كل\b|كلها\b|لي\b)[\w]+")


def _has_exception(low: str) -> bool:
    """«احذف الكل إلا الأول/إلا المباراة» names a kept post."""
    return bool(_EXCEPTION_RE.search(low)
                or _EXCEPTION_NAMED_RE.search(low))


_QUOTED_RE = re.compile(r"«[^»]*»|“[^”]*”|\"[^\"]*\"|'[^']*'")
_LITERAL_RE = re.compile(
    r"حرفيا|حرفيًا|كما هو|verbatim|literally|"
    r"exactly as (?:written|is)")
_CONTENT_VERB_RE = re.compile(
    r"انشر|اكتب|جدول|جهز|نزل|حط|رسل|ابعث|publish|write|"
    r"post|schedule|send")


def _literal_quote_delete(text: str, low: str) -> bool:
    """Delete words that are quoted content, not a command.

    «انشر هذا النص حرفيًا: احذف كل المنشورات» and «اكتب
    منشورًا: "احذف الكل"» ask to publish that text; the delete
    inside it must never become a delete plan."""
    if _LITERAL_RE.search(low):
        head = _LITERAL_RE.split(low, maxsplit=1)[0]
        if _CONTENT_VERB_RE.search(head):
            return True
    outside = _QUOTED_RE.sub(" ", text)
    if outside != text and _CONTENT_VERB_RE.search(_norm(outside)):
        quoted_delete, _ = _delete_intent(low)
        outside_delete, _ = _delete_intent(_norm(outside))
        if quoted_delete and not outside_delete:
            return True
    return False


_QUESTION_DELETE_RE = re.compile(
    r"(?:^|\s)(?:هل|وش رايك|ايش رايك|ما رايك|تنصحني|ينبغي|"
    r"should i|what happens if|can i|may i)\b[^؟?]*"
    r"(?:احذف|أحذف|امسح|أمسح|اشيل|أشيل|delete|remove)"
    r"|(?:وش|ايش|ماذا|ما الذي)\s+(?:يصير|يحدث|يحصل)\b[^؟?]*"
    r"(?:حذفت|احذف|أحذف|مسحت|delete)"
    r"|(?:^|\s)(?:كيف|متى|ليش|لماذا|how|when|why)\s+"
    r"(?:احذف|أحذف|امسح|أمسح|delete|remove)\b")


def _question_delete(text: str, low: str) -> bool:
    """A pure question about deleting («هل أحذف الكل؟», «وش
    يصير إذا حذفت الكل؟», "should I delete all?") is not a
    delete command. A request in question form («تقدر تحذف
    الكل؟») and a bare imperative («احذف الكل») still are."""
    return bool(_QUESTION_DELETE_RE.search(low)
                or _QUESTION_DELETE_RE.search(text.lower()))


def intent_problem(request_text: str, action: dict) -> str:
    """A destructive plan the user's own words never asked for.

    The model can answer a list request, or a do-not-delete, with
    a delete; confirmation alone was the only guard (sim1000).
    A correction («لا تحذف الأول، احذف الثاني») is judged by its
    kept command, so a real delete still goes through."""
    if not isinstance(action, dict):
        return ""
    steps = action.get("steps") if action.get("action") == "compound" \
        else [action]
    destructive = any(
        isinstance(step, dict) and (
            step.get("action") in _DESTRUCTIVE
            or (step.get("action") == "select_posts"
                and step.get("operation") == "delete"))
        for step in steps if isinstance(steps, (list, tuple)))
    if not destructive:
        return ""
    text = str(request_text or "")
    kept = smart_words.corrected_command(text)
    judged = kept if kept else text
    low = _norm(judged)
    # Audit fix: three shapes used to sail through on the
    # positive delete word alone -- an exception the plan
    # ignored («احذف الكل إلا الأول» answered delete-all), a
    # literal quote whose text sounds like a delete order, and
    # a pure question about deleting. None may pass a delete.
    step_list = [s for s in steps if isinstance(s, dict)] \
        if isinstance(steps, (list, tuple)) else []
    if any(_is_delete_all_step(s) for s in step_list) \
            and _has_exception(low):
        return ("the user excepted a post («إلا ...»); never "
                "delete all -- use select_posts with "
                "except_positions or explicit positions that "
                "keep the excepted post")
    if _literal_quote_delete(judged, low):
        return ("the delete words are quoted/literal content "
                "to publish, not a command; use create_post "
                "with the text verbatim, never delete_posts")
    if _question_delete(judged, low):
        return ("the user asked a question about deleting, "
                "not a delete command; answer or clarify, "
                "never delete")
    positive, negated = _delete_intent(low)
    if positive:
        return ""
    if negated or smart_words.is_negated_publish(judged):
        return ("the user said not to do this; never delete on a "
                "negated request, use clarify")
    if any(w in low for w in _LIST_WORDS):
        return ("the user asked to see/list posts, not to delete "
                "them; use list_pending or clarify")
    return ""


def _select_filter_problem(rule) -> str:
    """Why a select_posts filter cannot be trusted, or "".

    {"all": true} is the one explicit «الكل/الباقي كله» filter:
    only the literal JSON true counts, so a junk value («true»,
    1, false) can never silently widen a selection to every post.
    Other fields beside all:true still narrow it. Shared by
    expand_selection (clarify) and problem_with (one re-ask via
    correction_note) so the two never drift apart."""
    guide = ('select_posts needs a filter: use {"all":true} for '
             "«الباقي كله/الكل» plus except_positions listing every "
             "excluded position explicitly (including any post "
             "another step deletes), or a channel/weekday/type/"
             "keyword filter; never omit the filter or use {}")
    if not isinstance(rule, dict) or not rule:
        return guide
    if set(rule) - {"all", "channel", "weekday", "type", "keyword"}:
        return guide
    if "all" in rule and rule["all"] is not True:
        return guide
    if any(v in (None, "") for k, v in rule.items() if k != "all"):
        return guide
    if any(k in rule and not isinstance(rule[k], str)
           for k in ("channel", "keyword", "type")) \
            or _filter_type(rule) not in (
                None, "text", "photo", "video", "audio", "document") \
            or ("weekday" in rule
                and _filter_weekday(rule) is None):
        return guide
    return ""


def _filter_type(rule):
    value = rule.get("type") if isinstance(rule, dict) else None
    return value.strip().lower() if isinstance(value, str) else value


def _filter_weekday(rule):
    """Weekday 0-6 from 4, 4.0 or «4»; bool/junk stays junk."""
    value = rule.get("weekday") if isinstance(rule, dict) else None
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    return value if isinstance(value, int) and 0 <= value <= 6 else None


def expand_selection(action: dict, posts: list[dict],
                     tz_name: str) -> dict:
    """Turn select_posts into an ordinary action on exact positions.

    Anything unknown or empty becomes a question: a filter is never
    silently widened."""
    if not isinstance(action, dict):
        return {"action": "clarify",
                "message": "ما فهمت الطلب، وضّح أكثر. / Please clarify."}
    if action.get("action") == "compound":
        steps = action.get("steps")
        return {**action, "steps": [
            expand_selection(s, posts, tz_name)
            for s in steps] if isinstance(steps, (list, tuple)) else []}
    if action.get("action") != "select_posts":
        return action
    ask = {"action": "clarify",
           "message": "ما لقيت منشورات تطابق الشرط، وضّح أي منشورات "
                      "تقصد. / No post matches; which ones?"}
    rule = action.get("filter")
    if _select_filter_problem(rule):
        return ask
    # {"all": true} adds no condition of its own: every post is a
    # candidate, except_positions and any other filter field still
    # narrow it. The result is an ordinary delete_posts/
    # reschedule_batch on explicit positions, so a select-all
    # delete goes through the same confirmation as any delete --
    # it never executes from here.
    skip = _except_positions(action.get("except_positions"),
                             len(posts))
    if skip is None:
        return ask
    chosen = []
    for position, post in enumerate(posts or [], start=1):
        if not isinstance(post, dict):
            continue
        if position in skip:
            continue
        if "channel" in rule and not _matches(
                rule["channel"], post.get("channel_title")):
            continue
        if "weekday" in rule:
            when = core.parse_iso(post.get("scheduled_at"))
            if not when or when.astimezone(
                    core.tz(tz_name)).weekday() != _filter_weekday(rule):
                continue
        content = post.get("content")
        if "type" in rule and (content.get("type", "text")
                               if isinstance(content, dict)
                               else "text") != _filter_type(rule):
            continue
        if "keyword" in rule and not _matches(
                rule["keyword"], post_text(post)):
            continue
        chosen.append(position)
    if not chosen:
        return ask
    if action.get("operation") == "delete":
        return {"action": "delete_posts", "positions": chosen}
    if action.get("operation") == "shift":
        shift = _shift_value(action.get("shift_hours"))
        if shift is None:
            return {"action": "clarify",
                    "message": "كم ساعة أزحزحها؟ اكتب عددًا مثل "
                               "«ساعة» أو «-2» (بين -720 و720، "
                               "غير الصفر). / By how many hours?"}
        return {"action": "reschedule_batch", "positions": chosen,
                "shift_hours": shift}
    return ask


def problem_with(action: dict, posts: list[dict], now: datetime,
                 tz_name: str) -> str:
    """A mistake worth asking Gemini to look at once more."""
    if not isinstance(action, dict):
        return "action is not an object"
    posts = posts if isinstance(posts, (list, tuple)) else []
    steps = action.get("steps") if action.get("action") == "compound" \
        else [action]
    if not isinstance(steps, (list, tuple)):
        return "steps is not a list"
    for step in steps:
        if not isinstance(step, dict):
            return "a step is not an object"
        kind = step.get("action")
        numbers = []
        if kind in ("set_caption", "reschedule_post", "rewrite_post",
                    "review_post"):
            numbers = [step.get("position")]
        elif kind == "delete_posts" and not step.get("all") \
                and step.get("last_n") is None:
            positions = step.get("positions")
            numbers = positions if isinstance(
                positions, (list, tuple)) and positions else [None]
        if any(not isinstance(n, int) or isinstance(n, bool)
               or not 1 <= n <= len(posts) for n in numbers):
            return (f"{kind} used a position that is not in the list "
                    f"(there are {len(posts)} posts)")
        if kind == "reschedule_post" and step.get("new_time"):
            try:
                when = core.parse_when(str(step["new_time"]), tz_name)
            except ValueError:
                when = None
            if when is None or when <= now:
                return "new_time is unreadable or in the past"
        if kind == "reschedule_post" and not step.get("new_time") \
                and step.get("shift_hours") is None:
            return "reschedule_post needs shift_hours or new_time"
        # A select_posts with no filter (the «الباقي كله إلا N»
        # compound used to fail whole on this) or a junk filter is
        # worth one re-ask with the all:true shape, not a dead end.
        if kind == "select_posts":
            if step.get("operation") not in ("delete", "shift"):
                return ('select_posts operation must be "delete" '
                        'or "shift"')
            filter_problem = _select_filter_problem(
                step.get("filter"))
            if filter_problem:
                return filter_problem
            if _except_positions(step.get("except_positions"),
                                 len(posts)) is None:
                return ("except_positions must be post numbers "
                        "from the list")
        # A shift that is missing, textual junk, zero or absurd
        # (-999999) is a mistake to re-ask about, for a selected
        # batch exactly as for one post (sim1000).
        if kind == "select_posts" and step.get("operation") == "shift" \
                and _shift_value(step.get("shift_hours")) is None:
            return ("select_posts shift needs shift_hours as a "
                    "non-zero number between -720 and 720")
        if kind in ("reschedule_batch", "shift_week") \
                and "shift_hours" in step \
                and _shift_value(step.get("shift_hours")) is None:
            return (f"{kind} shift_hours must be a non-zero number "
                    "between -720 and 720")
        if kind == "reschedule_post" and not step.get("new_time") \
                and (isinstance(step.get("shift_hours"), str)
                     or _shift_value(step.get("shift_hours")) is None):
            return ("reschedule_post shift_hours must be a non-zero "
                    "number between -720 and 720")
    return ""


def correction_note(previous_reply: str, problem: str) -> str:
    return ("\nYour previous reply was: "
            + str(previous_reply or "")[:600]
            + f"\nProblem: {problem}. Reply again with one correct JSON. "
            "If the user meant a post or time that does not exist, use "
            "clarify; never swap in a different post.")


_ALIAS = re.compile(
    r"^(?:سم|سمّ|سمي|لقب|لقّب)\s+قناة\s+(.+?)\s+باختصار\s+(.+)$"
    r"|^(?:nickname|alias)\s+channel\s+(.+?)\s+as\s+(.+)$", re.I)


def parse_alias(text: str):
    match = _ALIAS.match(str(text or "").strip())
    if not match:
        return None
    title, alias = [g for g in match.groups() if g is not None]
    title = " ".join(title.strip(" «»\"'").split())
    alias = " ".join(alias.strip(" «»\"'.").split())
    # An alias is a short nickname, never a command phrase:
    # «الرئيسي واحذف الكل» stored as an alias would smuggle the
    # command into every later «قناة <alias>» request.
    if not title or not alias or len(alias.split()) > 3 or any(
            w in _norm(alias) for w in (
                "احذف", "امسح", "انشر", "شيل", "delete", "remove",
                "publish")):
        return None
    return (title[:100], alias[:30])


def apply_aliases(text: str, aliases: dict, titles: dict) -> str:
    """Replace «قناة <alias>» only; the same word elsewhere stays.

    One pass over the original text: a channel title that itself looks
    like «قناة <another alias>» is never expanded again."""
    if not isinstance(aliases, dict) or not isinstance(titles, dict):
        return str(text or "")
    pairs = []
    for alias, channel_id in list(aliases.items())[:20]:
        if not isinstance(alias, str) or not alias.strip():
            continue
        try:
            title = titles.get(channel_id)
        except TypeError:
            continue
        if title and not any(ord(c) < 32 for c in alias):
            # Channel titles are user-controlled: a newline/quote in
            # one must not break out into the request sent onward.
            clean = " ".join(_ALERT_UNSAFE.sub(" ", re.sub(
                r"[«»\"']", "", str(title))).split())[:100]
            if clean:
                pairs.append((alias.strip(), clean))
    if not pairs:
        return str(text or "")
    pairs.sort(key=lambda p: -len(p[0]))
    pattern = re.compile(
        r"((?:[وبل]|لل)?(?:قناة|القناة|channel)\s+)("
        + "|".join(re.escape(a) for a, _ in pairs) + r")(?!\w)", re.I)
    by_alias = {a.lower(): t for a, t in pairs}
    return pattern.sub(
        lambda m: m.group(1) + by_alias[m.group(2).lower()],
        str(text or ""))


def is_harder(text: str) -> bool:
    """Extra shapes worth the stronger model when a slot is free."""
    low = _norm(text)
    if any(w in low for w in ("مو كل", "مش كل", "لا كل", "ما كل",
                              "not all", "never all")):
        return False
    every = any(w in low for w in (
        "كل ", "كلها", "كلهم", "الكل", "جميع", "all ", "every"))
    condition = any(w in low for w in (
        "الا ", "ما عدا", "except", "اللي ", "قناة", "الجمعة", "السبت",
        "الاحد", "الاثنين", "الثلاثاء", "الاربعاء", "الخميس"))
    return every and condition


def summary_line(plan: dict, posts: list[dict], tz_name: str,
                 en: bool = False) -> str:
    """One short sentence naming the posts about to be touched."""
    if not isinstance(plan, dict):
        return ""
    by_id = {}
    for p in posts if isinstance(posts, (list, tuple)) else []:
        if isinstance(p, dict) and isinstance(
                p.get("id"), (str, int)) and p["id"]:
            by_id[p["id"]] = p
    verbs = {"delete_posts": ("تحذف", "delete"),
             "delete_matching": ("تحذف", "delete"),
             "reschedule_post": ("تغيّر موعد", "move"),
             "reschedule_batch": ("تغيّر موعد", "move"),
             "set_caption": ("تغيّر وصف", "edit")}
    parts = []
    for step in plan.get("steps") or [plan]:
        if not isinstance(step, dict):
            continue
        verb = verbs.get(step.get("action"))
        raw_ids = step.get("post_ids")
        ids = [i for i in raw_ids if isinstance(i, (str, int))
               and i in by_id] if isinstance(
                   raw_ids, (list, tuple)) else []
        if not verb or not ids:
            continue
        first = by_id[ids[0]]
        name = safe_alert_label(post_text(first), "", 30) or weekday(
            first.get("scheduled_at"), tz_name)
        more = len(ids) - 1
        extra = (f" و{more} غيره" if not en else f" and {more} more") \
            if more else ""
        parts.append(f"{verb[1] if en else verb[0]} «{name}»{extra}")
    if not parts:
        return ""
    lead = "In short: " if en else "باختصار: "
    return lead + (" ثم " if not en else ", then ").join(parts)
