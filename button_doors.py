"""Button doors for every written command (Khaled 2027-01-02:
«سد فجوات الأزرار كلها»).

Every written-command feature starts from a button here and is
completed by a guided form (choice buttons first, free text only
for what is naturally text/topic/link/number).  Two execution
paths, both reusing the existing machinery -- never a parallel
weaker one:

1. Guided request flows compose the exact written request from
   the tapped choices and hand it to ``B.ai_request_received``,
   so Gemini interpretation, written-command charging, preview,
   confirmation, permissions and refunds are the very same as
   typing the request.
2. Deterministic flows (scheduled filter/shift/delete, compound
   steps, multi-channel variants, numbers, shortcuts, owner and
   group-member actions) act only on the tapper's own data with
   the same rank/ownership checks as the existing button screens,
   a preview, one confirmation, and a one-shot token so a double
   tap or an old button cannot run twice.

Callbacks all start with ``bd:``; text input state is
``bd_input``.  No emojis on buttons.  Every screen carries
«الرجوع» to the previous screen.
"""
from __future__ import annotations

import asyncio
import re
import secrets
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError

import core
import group_commands
import jabal_actions

MAX_TEXT = 3500
MAX_STEPS = 8


# ---------------------------------------------------------------- helpers
def _lang(B, uid):
    try:
        return B.user_language(uid)
    except Exception:
        return "ar"


def _t(B, lang, ar, en):
    return B.tr(lang, ar, en)


def _btn(label, data):
    return InlineKeyboardButton(core.strip_emojis(str(label))[:64],
                                callback_data=data)


def _back_row(B, lang, target):
    return [_btn(_t(B, lang, "الرجوع", "Back"), target)]


async def _show(B, update, context, title, body, rows):
    uid = update.effective_user.id
    await B.render(
        update, context,
        B.styled_text(title, body, B.get_user_settings(uid)),
        reply_markup=InlineKeyboardMarkup(rows))


def _bd(context) -> dict:
    raw = context.user_data.get("bd")
    return raw if isinstance(raw, dict) else {}


def _clean(value, limit=MAX_TEXT):
    # Restored/junk containers must not leak their repr into a
    # composed request or a screen; only real text/numbers count.
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, (int, float)):
        value = str(value)
    if not isinstance(value, str):
        return ""
    return value.strip()[:limit]


def _safe_int(value):
    """int for restored state: bool/NaN/inf/junk -> None."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return int(number)


def _quote(value):
    """User text inside a composed request: keep it data, not a
    second instruction.  Newlines collapse and quotes neutralise;
    the preview/confirmation still shows exactly what will run."""
    text = re.sub(r"\s+", " ", _clean(value))
    return text.replace("«", "'").replace("»", "'").replace('"', "'")


def _own_channels(B, uid):
    return [c for c in B.channels_for(uid)
            if isinstance(c, dict) and c.get("id")]


def _channel_by_id(B, uid, ch_id):
    for ch in _own_channels(B, uid):
        if str(ch.get("id")) == str(ch_id):
            return ch
    return None


PAGE_SIZE = 10


def _fold_name(value):
    return re.sub(r"\s+", " ", _clean(value, 200).lower()).strip()


def _channel_label(ch, channels=None):
    """Button label for a channel.  When two of the user's own
    channels share a title, the label carries the @username (or
    chat/doc id) so the tapper can tell them apart; the callback
    always carried the doc id, never the name."""
    if not isinstance(ch, dict):
        return "قناة"
    title = _clean(ch.get("title"), 80) or "قناة"
    peers = channels if isinstance(channels, (list, tuple)) else []
    dup = sum(1 for c in peers if isinstance(c, dict)
              and _fold_name(c.get("title")) == _fold_name(title)) > 1
    if not dup:
        return title
    username = _clean(ch.get("username"), 60)
    if username:
        suffix = username if username.startswith("@") \
            else "@" + username
    else:
        suffix = str(ch.get("chat_id") or ch.get("id") or "")
    return f"{title} ({suffix})" if suffix else title


def _channel_ref(B, uid, ch):
    """Channel reference inside a composed written request: the
    plain title when it is unique among the user's channels, else
    title + @username/chat id so the request itself names which
    one.  Downstream resolution by id/username is documented as
    required integration; the id is also kept in the form values
    and revalidated before the request is sent."""
    return _channel_label(ch, _own_channels(B, uid))


def _page_of(context, screen):
    raw = context.user_data.get("bd_pg")
    page = raw.get(screen) if isinstance(raw, dict) else 0
    return page if isinstance(page, int) \
        and not isinstance(page, bool) and page > 0 else 0


def _set_page(context, screen, page):
    raw = context.user_data.get("bd_pg")
    if not isinstance(raw, dict):
        raw = {}
    raw[screen] = max(0, page if isinstance(page, int)
                      and not isinstance(page, bool) else 0)
    context.user_data["bd_pg"] = raw


def _paginate(items, page, size=PAGE_SIZE):
    items = list(items or [])
    pages = max(1, (len(items) + size - 1) // size)
    page = min(max(0, page or 0), pages - 1)
    return items[page * size:(page + 1) * size], page, pages


def _page_nav(B, lang, page, pages, prefix):
    """Previous/next row for a paged picker, or [] on one page.
    ``prefix`` is the callback head; the page number is appended."""
    if pages <= 1:
        return []
    row = []
    if page > 0:
        row.append(_btn(_t(B, lang, "السابق", "Previous"),
                        f"{prefix}:{page - 1}"))
    if page < pages - 1:
        row.append(_btn(_t(B, lang, "التالي", "Next"),
                        f"{prefix}:{page + 1}"))
    return [row] if row else []


def _matches(query, *texts):
    q = _fold(query)
    if not q:
        return True
    return any(q in _fold(t) for t in texts)


def _post_text(post):
    if not isinstance(post, dict):
        return ""
    content = post.get("content")
    text = content.get("text") if isinstance(content, dict) else ""
    return _clean(text) or _clean(post.get("caption"))


def _post_kind(post):
    if not isinstance(post, dict):
        return "text"
    content = post.get("content")
    kind = content.get("type") if isinstance(content, dict) else ""
    return _clean(kind, 40).lower() or "text"


def _quote_lines(value):
    """Multi-line user data: keep line breaks, neutralise quotes."""
    lines = [_quote(line) for line in _clean(value).splitlines()]
    return "\n".join(line for line in lines if line)


_POST_ACTION_PERM = {"delete": "delete_post", "publish": "publish_now",
                     "shift": "schedule_post", "redist": "schedule_post",
                     "caption": "schedule_post"}


def _can_post_action(B, uid, post, action):
    if core.safe_int(post.get("created_by")) == core.safe_int(uid) \
            and core.safe_int(uid):
        return True
    ch = _channel_by_id(B, uid, post.get("channel_doc"))
    return bool(ch and jabal_actions.channel_can(
        B.bot_module(), ch, uid,
        _POST_ACTION_PERM.get(action, "delete_post")))


def _allowed_posts(B, uid, posts, action):
    return [post for post in posts
            if _can_post_action(B, uid, post, action)]


def _fresh_pending(B, posts):
    """Re-read before a bulk write: a post the scheduler published
    (or anyone edited) since the preview is dropped, never written
    back as pending.  Returns (fresh_posts, skipped_count)."""
    out, skipped = [], 0
    for post in posts:
        fresh = B.store.get("posts", post.get("id"))
        if not isinstance(fresh, dict) \
                or fresh.get("status") != "pending" \
                or fresh.get("scheduled_at") != post.get("scheduled_at"):
            skipped += 1
            continue
        out.append(fresh)
    return out, skipped


async def _conditional_posts(B, posts, mutate,
                             expected_status="pending"):
    """Write posts only if each is still exactly as previewed.

    The scheduler claims a due post pending -> publishing ->
    published atomically; an unconditional batch write of a stale
    copy would revive it as pending.  So every write here is
    conditional: one atomic transact_docs over all posts when the
    store offers it (Cached/Json/Firestore all do), otherwise a
    re-read + verify immediately before each single write.  A post
    whose status or scheduled_at moved since the preview is
    skipped, never written.  ``mutate(current_copy)`` returns the
    new doc, or None to skip.  Returns (written_docs, skipped).
    """
    expected = {}
    unique = []
    for post in posts:
        pid = str(post.get("id") or "")
        if pid and pid not in expected:
            expected[pid] = post.get("scheduled_at")
            unique.append(post)
    if not unique:
        return [], len(posts)

    def _apply(current):
        updates, written = {}, []
        for post in unique:
            pid = str(post["id"])
            doc = current.get(("posts", pid))
            if not isinstance(doc, dict) \
                    or doc.get("status") != expected_status \
                    or doc.get("scheduled_at") != expected[pid]:
                continue
            new_doc = mutate(dict(doc))
            if not isinstance(new_doc, dict):
                continue
            updates[("posts", pid)] = new_doc
            written.append(new_doc)
        return updates, written

    store = B.store
    atransact = getattr(store, "atransact_docs", None)
    transact = getattr(store, "transact_docs", None)
    if callable(atransact) or callable(transact):
        keys = [("posts", str(post["id"])) for post in unique]
        if callable(atransact):
            written = await atransact(keys, _apply)
        else:
            written = await asyncio.to_thread(transact, keys, _apply)
        return list(written or []), len(unique) - len(written or [])
    written = []
    for post in unique:
        pid = str(post["id"])
        fresh = store.get("posts", pid)
        if not isinstance(fresh, dict) \
                or fresh.get("status") != expected_status \
                or fresh.get("scheduled_at") != expected[pid]:
            continue
        new_doc = mutate(dict(fresh))
        if not isinstance(new_doc, dict):
            continue
        # Re-read once more right before this single write: the
        # check above and the write are as close as a store
        # without transactions allows.
        again = store.get("posts", pid)
        if not isinstance(again, dict) \
                or again.get("status") != expected_status \
                or again.get("scheduled_at") != expected[pid]:
            continue
        if callable(getattr(store, "aput_many", None)):
            await store.aput_many("posts", [new_doc])
        else:
            store.put("posts", pid, new_doc)
        written.append(new_doc)
    return written, len(unique) - len(written)


async def _trash_conditional(B, posts, uid):
    """Claim pending -> deleting conditionally, then trash only
    the claimed posts.  A post published meanwhile is skipped
    instead of being deleted out from under the scheduler.
    Returns (trashed_count, skipped)."""
    claimed, skipped = await _conditional_posts(
        B, posts,
        lambda doc: {**doc, "status": "deleting"})
    if not claimed:
        return 0, skipped
    try:
        B.trash_posts(claimed, uid)
    except Exception:
        # Roll the claim back so nothing is stuck invisible.
        await _conditional_posts(
            B, claimed,
            lambda doc: {**doc, "status": "pending"},
            expected_status="deleting")
        raise
    return len(claimed), skipped


def _clear_stale_input(context):
    """Opening a bd menu abandons any half-typed guided form:
    the next plain message must not be consumed as that form's
    answer.  Drafts that live outside the input state (compound
    steps, filter criteria) are kept."""
    if context.user_data.get("state") in ("bd_input",
                                          "ai_photo_wait"):
        context.user_data.pop("state", None)
        context.user_data.pop("bd_media_request", None)
    context.user_data.pop("bd", None)


_PANEL_LIMITER = core.RateLimiter()


def _panel_rate_ok(B, chat_id, uid, limit, kind="open"):
    """Rate limit for group action panels, every rank alike: a
    viewer who can open a panel must not spam the group with
    panel/duration messages or tap whole-group toggles freely."""
    limiter = getattr(B, "RATE_LIMITER", None) or _PANEL_LIMITER
    try:
        return bool(limiter.allow(
            f"bdpanel_{kind}:{chat_id}:{uid}", limit,
            window_seconds=60))
    except Exception:
        return True


# ------------------------------------------------------------ home doors
async def show_home(B, update, context, notice=""):
    _clear_stale_input(context)
    uid = update.effective_user.id
    lang = _lang(B, uid)
    rows = [
        [_btn(_t(B, lang, "أدوات المحتوى", "Content tools"),
              "bd:content"),
         _btn(_t(B, lang, "أدوات النشر", "Publishing tools"),
              "bd:publish")],
        [_btn(_t(B, lang, "أدوات المجدولة", "Scheduled tools"),
              "bd:sched"),
         _btn(_t(B, lang, "منشئ خطوات مركبة", "Compound steps"),
              "bd:compound")],
        [_btn(_t(B, lang, "جمهور وإعلانات", "Audience and ads"),
              "bd:audience"),
         _btn(_t(B, lang, "أرقامي وإحصائياتي", "My numbers"),
              "bd:numbers")],
        [_btn(_t(B, lang, "اختصاراتي وأسماء قنواتي", "My shortcuts"),
              "bd:shortcuts"),
         _btn(_t(B, lang, "تشخيص مشكلة", "Diagnose a problem"),
              "bd:support")],
        [_btn(_t(B, lang, "إجراءات على عضو في مجموعة",
                 "Group member actions"), "bd:group")],
    ]
    if B.user_role(uid) == "owner":
        rows.append([_btn(_t(B, lang, "أدوات المالك بالأزرار",
                             "Owner button tools"), "bd:owner")])
    rows.append(_back_row(B, lang, "ai"))
    body = _t(
        B, lang,
        "كل ميزة هنا تبدأ بزر وتكمل بنموذج موجه. الاختيارات "
        "بالأزرار، والكتابة فقط لما طبيعته نص أو موضوع أو رقم. "
        "أدوات التوليد والتحليل بنفس خصم الأمر الكتابي، وبعضها "
        "فوري بلا تأكيد؛ وأدوات التحديد والإزاحة والخطوات "
        "المباشرة مجانية وبمعاينة وتأكيد قبل التنفيذ.",
        "Every feature here starts with a button and continues "
        "with a guided form. Generation and analysis cost the "
        "same as a written command and some are instant; direct "
        "selection, shift and step tools are free and confirm "
        "before running.")
    if notice:
        body = notice + "\n\n" + body
    await _show(B, update, context,
                _t(B, lang, "أدوات بالأزرار", "Button tools"),
                body, rows)


def _menu_rows(B, lang, items, back):
    rows, row = [], []
    for ar, en, data in items:
        row.append(_btn(_t(B, lang, ar, en), data))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append(_back_row(B, lang, back))
    return rows


async def show_content(B, update, context):
    _clear_stale_input(context)
    lang = _lang(B, update.effective_user.id)
    items = [
        ("اكتب منشورًا من موضوع", "Write a post", "bd:flow:write_post"),
        ("عدة منشورات", "Several posts", "bd:flow:many_posts"),
        ("خطة شهر", "Month plan", "bd:flow:month_plan"),
        ("حزمة موسمية", "Seasonal pack", "bd:flow:seasonal"),
        ("سلسلة مرقمة", "Numbered series", "bd:flow:series"),
        ("نفس الفكرة بصياغات يومية", "Daily rephrasing",
         "bd:flow:daily_rephrase"),
        ("نسختان طويلة وقصيرة", "Long and short versions",
         "bd:flow:two_versions"),
        ("ملخص أسبوعي", "Weekly digest", "bd:flow:weekly_digest"),
        ("منشور ترحيب", "Welcome post", "bd:flow:welcome"),
        ("عنوان أقوى لمنشور", "Stronger title",
         "bd:flow:stronger_title"),
        ("اختصار أو إعادة صياغة نص", "Shorten or rewrite",
         "bd:flow:shorten"),
        ("إعادة صياغة منشور مجدول", "Rewrite a scheduled post",
         "bd:flow:rewrite_pending"),
        ("دمج منشورات", "Merge posts", "bd:flow:merge"),
        ("إعادة ترتيب بالأهمية", "Reorder by importance",
         "bd:flow:reorder"),
        ("صورة اقتباس", "Quote image", "bd:flow:quote_image"),
        ("وصف بأسلوبي", "Caption in my style",
         "bd:flow:style_caption"),
        ("تحليل قناتي", "Analyse my channel", "bd:flow:analyze"),
        ("أفكار مواضيع", "Topic ideas", "bd:flow:ideas"),
        ("اقتراح اليوم", "Today's suggestion",
         "bd:flow:daily_suggestion"),
        ("رد مقترح على تعليق", "Suggested comment reply",
         "bd:flow:comment_reply"),
        ("ترجمة نص أو منشور", "Translate text",
         "bd:flow:translate_text"),
        ("تصنيف مكتبة الوسائط", "Classify media library",
         "bd:flow:classify_library"),
        ("وصف وسائط موجه", "Guided media caption", "bd:media"),
        ("مراجعة منشور قبل النشر", "Review before publishing",
         "bd:flow:review_post"),
        ("إعادة نشر منشور بصياغة", "Republish reworded",
         "bd:flow:recycle"),
        ("تكرار منشور منشور كما هو", "Repeat a published post",
         "bd:flow:repeat_published"),
        ("تعديل وصف منشور مجدول", "Edit a scheduled caption",
         "bd:flow:set_caption"),
        ("إعادة جدولة منشور", "Reschedule a post",
         "bd:flow:reschedule_one"),
        ("عنوان أقوى لآخر منشور", "Stronger last-post title",
         "bd:flow:stronger_last"),
        ("عرض إحصائياتي", "View my statistics", "stats"),
    ]
    await _show(B, update, context,
                _t(B, lang, "أدوات المحتوى", "Content tools"),
                _t(B, lang, "اختر الأداة بزر، ثم أكمل النموذج.",
                   "Pick a tool, then complete the form."),
                _menu_rows(B, lang, items, "bd:home"))


async def show_publish(B, update, context):
    _clear_stale_input(context)
    lang = _lang(B, update.effective_user.id)
    items = [
        ("منشور لعدة قنوات بوصف ووقت مختلفين",
         "One post, several channels", "bd:multi"),
        ("تكرار متقدم", "Advanced recurrence", "bd:recur"),
        ("منشور مشروط بعدد مشتركين", "Conditional post",
         "bd:flow:conditional"),
        ("منشور باحتمالين", "Two-possibility post",
         "bd:flow:two_options"),
        ("احتفال بعدد مشتركين", "Subscriber celebration",
         "bd:flow:celebration"),
        ("المشروط والاحتفال عندي: إلغاء أو انتهاء",
         "My conditional and celebration posts", "bd:waiting"),
        ("وضع إجازة", "Vacation mode", "bd:flow:vacation"),
        ("جدول حول حدث", "Schedule around an event",
         "bd:flow:event"),
        ("استطلاع عام", "Public poll", "bd:flow:poll"),
        ("تذكير شخصي", "Personal reminder", "bd:flow:reminder"),
        ("توقيع القناة", "Channel signature",
         "bd:flow:signature"),
        ("إيقاف النشر مدة محددة", "Pause publishing",
         "bd:flow:pause"),
        ("استئناف النشر", "Resume publishing", "bd:flow:resume"),
        ("آخر منشور: تعديل أو حذف أو تثبيت",
         "Last post actions", "bd:lastpost"),
        ("إعلان لكل قنواتي", "Announce to all channels",
         "bd:flow:announce_all"),
        ("نسخ إعدادات قناة", "Copy channel settings",
         "bd:flow:copy_settings"),
        ("تنبيهات مخصصة", "Custom alerts", "bd:flow:alerts"),
        ("تنبيه قلة المجدول", "Low scheduled alert",
         "bd:flow:low_alert"),
        ("تنبيه صمت القناة", "Channel silence alert",
         "bd:flow:silence_alert"),
        ("قصة (ستوري)", "Story", "bd:flow:story"),
    ]
    await _show(B, update, context,
                _t(B, lang, "أدوات النشر", "Publishing tools"),
                _t(B, lang, "اختر الأداة بزر، ثم أكمل النموذج.",
                   "Pick a tool, then complete the form."),
                _menu_rows(B, lang, items, "bd:home"))


async def show_audience(B, update, context):
    _clear_stale_input(context)
    lang = _lang(B, update.effective_user.id)
    items = [
        ("مسابقة تعليقات", "Comment contest", "bd:flow:contest"),
        ("اختيار فائز مسابقة", "Pick contest winner",
         "bd:flow:contest_winner"),
        ("مراجعة سعر الإعلان", "Ad price review",
         "bd:flow:ad_price"),
        ("ملف تعريف للمعلنين", "Advertiser profile",
         "bd:flow:ad_profile"),
        ("مقارنة قنواتي", "Compare my channels",
         "bd:flow:compare"),
        ("أفضل وقت للنشر", "Best posting time",
         "bd:flow:best_time"),
        ("تصدير الإحصائيات", "Export statistics",
         "bd:flow:stats_export"),
        ("صيغة الإحصائيات", "Statistics format",
         "bd:flow:stats_format"),
        ("إظهار أو إخفاء قسم", "Show or hide a section",
         "bd:flow:stats_section"),
        ("عرض الإحصائيات", "View statistics", "stats"),
    ]
    await _show(B, update, context,
                _t(B, lang, "جمهور وإعلانات", "Audience and ads"),
                _t(B, lang,
                   "المسابقة وسعر الإعلان وملف المعلنين من هنا "
                   "بالأزرار. الجائزة يقدمها صاحب القناة، ولا "
                   "يوجد دفع تلقائي من البوت.",
                   "Contests, ad price and advertiser profile by "
                   "buttons. The channel owner provides the prize; "
                   "the bot never pays automatically."),
                _menu_rows(B, lang, items, "bd:home"))


# ------------------------------------------------- guided request flows
# Field kinds: text / choice / channel / time / number / post /
# lang / currency.  ``opt`` fields get a skip button.
def _f(kind, key, ar, en, **kw):
    return {"kind": kind, "key": key, "ar": ar, "en": en, **kw}


_TONES = [("رسمي", "رسمي", "Formal"), ("ودي", "ودي", "Friendly"),
          ("حماسي", "حماسي", "Exciting"), ("مختصر", "مختصر", "Brief"),
          ("", "بدون تحديد", "No preference")]
_LANGS = [("الإنجليزية", "الإنجليزية", "English"),
          ("العربية", "العربية", "Arabic"),
          ("الإسبانية", "الإسبانية", "Spanish"),
          ("الفرنسية", "الفرنسية", "French"),
          ("الألمانية", "الألمانية", "German"),
          ("التركية", "التركية", "Turkish"),
          ("الأردية", "الأردية", "Urdu"),
          ("الإندونيسية", "الإندونيسية", "Indonesian")]
_CURRENCIES = [("ريال سعودي", "ريال سعودي", "Saudi riyal"),
               ("دولار أمريكي", "دولار أمريكي", "US dollar"),
               ("يورو", "يورو", "Euro"),
               ("جنيه مصري", "جنيه مصري", "Egyptian pound"),
               ("درهم إماراتي", "درهم إماراتي", "UAE dirham"),
               ("دينار كويتي", "دينار كويتي", "Kuwaiti dinar"),
               ("ريال قطري", "ريال قطري", "Qatari riyal"),
               ("جنيه إسترليني", "جنيه إسترليني", "Pound sterling"),
               ("دينار أردني", "دينار أردني", "Jordanian dinar"),
               ("درهم مغربي", "درهم مغربي", "Moroccan dirham")]


def _ch(v, key="channel"):
    return v.get(key) or ""


def _when(v, key="when"):
    return v.get(key) or "بكرة 8 مساءً"


FLOWS = {
    "write_post": ("اكتب منشورًا من موضوع", "Write a post", [
        _f("text", "topic", "اكتب موضوع المنشور:", "Post topic:"),
        _f("channel", "channel", "لأي قناة؟", "Which channel?"),
        _f("time", "when", "متى ينشر؟", "When?"),
        _f("choice", "tone", "الأسلوب؟", "Tone?", options=_TONES),
    ], lambda v: f"اكتب منشورًا عن «{_quote(v['topic'])}» وانشره في "
                 f"قناة «{_quote(_ch(v))}» {_when(v)}"
                 + (f" بأسلوب {v['tone']}" if v.get("tone") else "")),
    "many_posts": ("عدة منشورات", "Several posts", [
        _f("text", "topic", "اكتب موضوع المنشورات:", "Topic:"),
        _f("number", "count", "كم منشورًا؟", "How many?",
           options=[3, 5, 7, 10], lo=1, hi=30),
        _f("channel", "channel", "لأي قناة؟", "Which channel?"),
        _f("time", "when", "أول منشور متى؟", "First post when?"),
        _f("choice", "gap", "الفاصل بينها؟", "Gap between them?",
           options=[("يوميًا", "يوميًا", "Daily"),
                    ("كل يومين", "كل يومين", "Every 2 days"),
                    ("أسبوعيًا", "أسبوعيًا", "Weekly")]),
    ], lambda v: f"اكتب {v['count']} منشورات عن «{_quote(v['topic'])}» "
                 f"وجدولها في قناة «{_quote(_ch(v))}» بدءًا من "
                 f"{_when(v)} {v.get('gap') or 'يوميًا'}"),
    "month_plan": ("خطة شهر", "Month plan", [
        _f("text", "topic", "اكتب مجال القناة أو موضوع الخطة:",
           "Channel field or plan topic:"),
        _f("channel", "channel", "لأي قناة؟", "Which channel?"),
        _f("number", "per_week", "كم منشورًا في الأسبوع؟",
           "Posts per week?", options=[2, 3, 5, 7], lo=1, hi=7),
        _f("time", "when", "وقت النشر المعتاد؟", "Usual time?"),
    ], lambda v: f"سو خطة محتوى شهر كامل عن «{_quote(v['topic'])}» "
                 f"بمعدل {v['per_week']} منشورات في الأسبوع وجدولها "
                 f"في قناة «{_quote(_ch(v))}» {_when(v)}"),
    "seasonal": ("حزمة موسمية", "Seasonal pack", [
        _f("choice", "season", "أي موسم؟", "Which season?",
           options=[("رمضان", "رمضان", "Ramadan"),
                    ("عيد الفطر", "عيد الفطر", "Eid al-Fitr"),
                    ("عيد الأضحى", "عيد الأضحى", "Eid al-Adha"),
                    ("الصيف", "الصيف", "Summer"),
                    ("الشتاء", "الشتاء", "Winter"),
                    ("عودة المدارس", "عودة المدارس", "Back to school"),
                    ("نهاية السنة", "نهاية السنة", "Year end")]),
        _f("text", "season_custom",
           "أو اكتب موسمًا آخر، أو اضغط تخطي:",
           "Or type another season, or skip:", opt=True),
        _f("channel", "channel", "لأي قناة؟", "Which channel?"),
        _f("number", "count", "كم منشورًا؟", "How many posts?",
           options=[5, 7, 10, 14], lo=1, hi=30),
        _f("time", "when", "وقت النشر؟", "Posting time?"),
    ], lambda v: f"جدول حزمة محتوى موسمية كاملة لموسم "
                 f"«{_quote(v.get('season_custom') or v.get('season'))}» "
                 f"عددها {v['count']} منشورات في قناة "
                 f"«{_quote(_ch(v))}» {_when(v)}"),
    "series": ("سلسلة مرقمة", "Numbered series", [
        _f("text", "topic", "اكتب موضوع السلسلة:", "Series topic:"),
        _f("number", "count", "كم جزءًا؟", "How many parts?",
           options=[3, 5, 7, 10], lo=2, hi=30),
        _f("channel", "channel", "لأي قناة؟", "Which channel?"),
        _f("time", "when", "أول جزء متى؟", "First part when?"),
        _f("choice", "gap", "الفاصل بين الأجزاء؟", "Gap?",
           options=[("كل يوم", "كل يوم", "Daily"),
                    ("كل يومين", "كل يومين", "Every 2 days"),
                    ("كل أسبوع", "كل أسبوع", "Weekly")]),
    ], lambda v: f"سو سلسلة مرقمة من {v['count']} أجزاء عن "
                 f"«{_quote(v['topic'])}» وجدولها في قناة "
                 f"«{_quote(_ch(v))}» بدءًا من {_when(v)} "
                 f"{v.get('gap') or 'كل يوم'}"),
    "daily_rephrase": ("نفس الفكرة بصياغات يومية", "Daily rephrasing", [
        _f("text", "idea", "اكتب الفكرة:", "The idea:"),
        _f("number", "days", "كم يومًا؟", "How many days?",
           options=[3, 7, 14, 30], lo=2, hi=30),
        _f("channel", "channel", "لأي قناة؟", "Which channel?"),
        _f("time", "when", "وقت النشر اليومي؟", "Daily time?"),
    ], lambda v: f"انشر فكرة «{_quote(v['idea'])}» كل يوم بصياغة "
                 f"مختلفة لمدة {v['days']} أيام في قناة "
                 f"«{_quote(_ch(v))}» {_when(v)}"),
    "two_versions": ("نسختان طويلة وقصيرة", "Long and short", [
        _f("text", "text", "الصق النص أو اكتب الموضوع:",
           "Paste the text or topic:", limit=3000),
        _f("channel", "channel", "لأي قناة؟", "Which channel?"),
        _f("time", "when", "متى تنشر النسخة الطويلة؟",
           "When does the long version go out?"),
    ], lambda v: f"اكتب نسختين طويلة وقصيرة من «{_quote(v['text'])}» "
                 f"وانشر الطويلة في قناة «{_quote(_ch(v))}» {_when(v)} "
                 "واحتفظ بالقصيرة للمراجعة"),
    "weekly_digest": ("ملخص أسبوعي", "Weekly digest", [
        _f("channel", "channel", "لأي قناة؟", "Which channel?"),
        _f("time", "when", "متى ينشر الملخص؟", "When?"),
    ], lambda v: f"سو ملخصًا أسبوعيًا من منشورات قناة "
                 f"«{_quote(_ch(v))}» وانشره فيها {_when(v)}"),
    "welcome": ("منشور ترحيب", "Welcome post", [
        _f("channel", "channel", "لأي قناة؟", "Which channel?"),
        _f("choice", "tone", "الأسلوب؟", "Tone?", options=_TONES),
        _f("time", "when", "متى ينشر؟", "When?"),
    ], lambda v: f"سو منشور ترحيب بالمشتركين الجدد في قناة "
                 f"«{_quote(_ch(v))}» {_when(v)}"
                 + (f" بأسلوب {v['tone']}" if v.get("tone") else "")),
    "stronger_title": ("عنوان أقوى لمنشور", "Stronger title", [
        _f("post", "post", "اختر المنشور المجدول:",
           "Pick the scheduled post:"),
    ], lambda v: f"حط عنوانًا أقوى للمنشور المجدول رقم {v['post']}"),
    "shorten": ("اختصار أو إعادة صياغة نص", "Shorten or rewrite", [
        _f("text", "text", "الصق النص:", "Paste the text:", limit=3000),
        _f("choice", "mode", "ماذا تريد؟", "What do you want?",
           options=[("اختصره", "اختصار", "Shorten"),
                    ("أعد صياغته", "إعادة صياغة", "Rewrite"),
                    ("اختصره وأعد صياغته", "اختصار وصياغة",
                     "Shorten and rewrite")]),
        _f("channel", "channel", "لأي قناة ينشر؟",
           "Publish to which channel?", opt=True),
        _f("time", "when", "متى ينشر؟", "When?", opt=True),
    ], lambda v: f"{v.get('mode') or 'اختصره'}: «{_quote(v['text'])}»"
                 + (f" وانشره في قناة «{_quote(_ch(v))}» {_when(v)}"
                    if _ch(v) else "")),
    "rewrite_pending": ("إعادة صياغة منشور مجدول", "Rewrite scheduled", [
        _f("post", "post", "اختر المنشور المجدول:",
           "Pick the scheduled post:"),
        _f("choice", "mode", "ماذا تريد؟", "What do you want?",
           options=[("أعد صياغته", "إعادة صياغة", "Rewrite"),
                    ("اختصره", "اختصار", "Shorten"),
                    ("ترجمه للإنجليزية", "ترجمة", "Translate"),
                    ("أضف هاشتاقات", "هاشتاقات", "Add hashtags")]),
    ], lambda v: f"{v.get('mode') or 'أعد صياغته'} للمنشور المجدول "
                 f"رقم {v['post']}"),
    "merge": ("دمج منشورات", "Merge posts", [
        _f("text", "positions",
           "اكتب أرقام المنشورات المجدولة مفصولة بمسافة، مثال: 1 2 3",
           "Scheduled post numbers, e.g. 1 2 3", limit=100),
        _f("time", "when", "متى ينشر المدمج؟", "When?"),
    ], lambda v: "ادمج المنشورات المجدولة أرقام "
                 + " ".join(re.findall(r"\d{1,3}",
                                       str(v.get("positions") or ""))[:20])
                 + f" في منشور واحد وانشره {_when(v)}"),
    "reorder": ("إعادة ترتيب بالأهمية", "Reorder by importance", [
        _f("channel", "channel", "لأي قناة؟", "Which channel?",
           opt=True),
    ], lambda v: "أعد ترتيب منشوراتي المجدولة بالأهمية"
                 + (f" في قناة «{_quote(_ch(v))}»" if _ch(v) else "")),
    "quote_image": ("صورة اقتباس", "Quote image", [
        _f("text", "text", "اكتب الاقتباس:", "The quote:", limit=500),
        _f("channel", "channel", "لأي قناة؟", "Which channel?"),
        _f("time", "when", "متى تنشر؟", "When?"),
    ], lambda v: f"سو صورة اقتباس من «{_quote(v['text'])}» وانشرها "
                 f"في قناة «{_quote(_ch(v))}» {_when(v)}"),
    "style_caption": ("وصف بأسلوبي", "Caption in my style", [
        _f("text", "topic", "اكتب موضوع الوصف:", "Caption topic:"),
        _f("channel", "channel", "لأي قناة؟", "Which channel?"),
    ], lambda v: f"اكتب وصفًا بأسلوبي عن «{_quote(v['topic'])}» "
                 f"لقناة «{_quote(_ch(v))}»"),
    "analyze": ("تحليل قناتي", "Analyse my channel", [
        _f("channel", "channel", "أي قناة؟", "Which channel?",
           opt=True),
        _f("choice", "focus", "تركيز التحليل؟", "Focus?",
           options=[("عام", "عام", "General"),
                    ("أوقات النشر", "أوقات النشر", "Posting times"),
                    ("أنواع المحتوى", "أنواع المحتوى", "Content types"),
                    ("النمو", "النمو", "Growth")]),
    ], lambda v: "حلل إحصائياتي وأوقات نشري واقترح تحسينات"
                 + (f" لقناة «{_quote(_ch(v))}»" if _ch(v) else "")
                 + f" مع تركيز على {v.get('focus') or 'عام'}"),
    "ideas": ("أفكار مواضيع", "Topic ideas", [
        _f("text", "field", "اكتب مجال القناة:", "Channel field:"),
        _f("number", "count", "كم فكرة؟", "How many ideas?",
           options=[5, 10, 15], lo=1, hi=20),
    ], lambda v: f"اقترح {v['count']} أفكار مواضيع لقناة في مجال "
                 f"«{_quote(v['field'])}»"),
    "daily_suggestion": ("اقتراح اليوم", "Today's suggestion", [
        _f("channel", "channel", "لأي قناة؟", "Which channel?",
           opt=True),
    ], lambda v: "وش أنشر اليوم؟ اقترح عناوين جاهزة"
                 + (f" لقناة «{_quote(_ch(v))}»" if _ch(v) else "")),
    "comment_reply": ("رد مقترح على تعليق", "Comment reply", [
        _f("text", "comment", "الصق التعليق:", "Paste the comment:",
           limit=1500),
        _f("choice", "tone", "أسلوب الرد؟", "Reply tone?",
           options=_TONES),
        _f("choice", "publish", "بعد الاقتراح؟", "After suggesting?",
           options=[("اقترح فقط", "اقتراح فقط", "Suggest only"),
                    ("اقترح وانشر الرد", "اقتراح ونشر",
                     "Suggest and publish")]),
    ], lambda v: f"اقترح ردًا على التعليق «{_quote(v['comment'])}»"
                 + (f" بأسلوب {v['tone']}" if v.get("tone") else "")
                 + (" وانشر الرد" if v.get("publish")
                    == "اقترح وانشر الرد" else "")),
    "translate_text": ("ترجمة نص أو منشور", "Translate text", [
        _f("text", "text", "الصق النص:", "Paste the text:", limit=3000),
        _f("choice", "language", "إلى أي لغة؟", "To which language?",
           options=_LANGS),
        _f("channel", "channel", "ينشر في أي قناة؟",
           "Publish to which channel?", opt=True),
        _f("time", "when", "متى ينشر؟", "When?", opt=True),
    ], lambda v: f"ترجم النص التالي إلى {v.get('language')}: "
                 f"«{_quote(v['text'])}»"
                 + (f" وانشره في قناة «{_quote(_ch(v))}» {_when(v)}"
                    if _ch(v) else "")),
    "classify_library": ("تصنيف مكتبة الوسائط", "Classify library", [
    ], lambda v: "صنف مكتبة الوسائط عندي"),
    "review_post": ("مراجعة منشور قبل النشر", "Review post", [
        _f("post", "post", "اختر المنشور المجدول:",
           "Pick the scheduled post:"),
    ], lambda v: f"راجع المنشور المجدول رقم {v['post']} قبل النشر"),
    "recycle": ("إعادة نشر منشور بصياغة", "Republish reworded", [
        _f("published", "post", "اختر المنشور المنشور:",
           "Pick the published post:"),
        _f("time", "when", "متى يعاد نشره؟", "Republish when?"),
    ], lambda v: f"أعد نشر المنشور رقم {v['post']} بصياغة جديدة "
                 f"{_when(v)}"),
    "repeat_published": ("تكرار منشور منشور كما هو",
                         "Repeat a published post", [
        _f("published", "post", "اختر المنشور المنشور:",
           "Pick the published post:"),
        _f("time", "when", "متى يكرر؟", "Repeat when?"),
    ], lambda v: f"كرر المنشور المنشور رقم {v['post']} كما هو "
                 f"{_when(v)}"),
    "set_caption": ("تعديل وصف منشور مجدول",
                    "Edit a scheduled caption", [
        _f("post", "post", "اختر المنشور المجدول:",
           "Pick the scheduled post:"),
        _f("text", "caption", "اكتب الوصف الجديد:",
           "Type the new caption:", limit=1024),
    ], lambda v: f"عدل وصف المنشور المجدول رقم {v['post']} إلى: "
                 f"«{_quote(v['caption'])}»"),
    "reschedule_one": ("إعادة جدولة منشور", "Reschedule a post", [
        _f("post", "post", "اختر المنشور المجدول:",
           "Pick the scheduled post:"),
        _f("time", "when", "الموعد الجديد؟", "New time?"),
    ], lambda v: f"أعد جدولة المنشور المجدول رقم {v['post']} إلى "
                 f"{_when(v)}"),
    "stronger_last": ("عنوان أقوى لآخر منشور",
                      "Stronger last-post title", [
        _f("channel", "channel", "لآخر منشور في أي قناة؟",
           "Last post in which channel?"),
    ], lambda v: "اقترح عنوانًا أقوى لآخر منشور في قناة "
                 f"«{_quote(_ch(v))}» وعدّله"),
    "conditional": ("منشور مشروط بعدد مشتركين", "Conditional post", [
        _f("channel", "channel", "لأي قناة؟", "Which channel?"),
        _f("number", "threshold", "ينشر عند كم مشترك؟",
           "Publish at how many subscribers?",
           options=[100, 500, 1000, 5000, 10000], lo=1, hi=100000000),
        _f("text", "text", "اكتب نص المنشور:", "Post text:",
           limit=3000),
    ], lambda v: f"إذا وصلت قناة «{_quote(_ch(v))}» إلى "
                 f"{v['threshold']} مشترك انشر: «{_quote(v['text'])}»"),
    "two_options": ("منشور باحتمالين", "Two-possibility post", [
        _f("channel", "channel", "لأي قناة؟", "Which channel?"),
        _f("text", "label1", "اسم الاحتمال الأول، مثال: فوز",
           "First option name, e.g. Win", limit=60),
        _f("text", "text1", "نص منشور الاحتمال الأول:",
           "First option post text:", limit=3000),
        _f("text", "label2", "اسم الاحتمال الثاني، مثال: خسارة",
           "Second option name, e.g. Lose", limit=60),
        _f("text", "text2", "نص منشور الاحتمال الثاني:",
           "Second option post text:", limit=3000),
    ], lambda v: f"جهز منشورًا باحتمالين لقناة «{_quote(_ch(v))}»: "
                 f"إذا {_quote(v['label1'])} انشر «{_quote(v['text1'])}» "
                 f"وإذا {_quote(v['label2'])} انشر "
                 f"«{_quote(v['text2'])}» وخلني أختار بزر وقتها"),
    "celebration": ("احتفال بعدد مشتركين", "Celebration", [
        _f("channel", "channel", "لأي قناة؟", "Which channel?"),
        _f("number", "step", "احتفل كل كم مشترك؟",
           "Celebrate every how many subscribers?",
           options=[100, 500, 1000, 5000], lo=1, hi=100000000),
        _f("text", "text",
           "اكتب نص الاحتفال، أو اضغط تخطي ليكتبه البوت:",
           "Celebration text, or skip:", opt=True, limit=1000),
    ], lambda v: f"احتفل في قناة «{_quote(_ch(v))}» كل ما زاد "
                 f"المشتركون {v['step']}"
                 + (f" بالنص: «{_quote(v['text'])}»"
                    if v.get("text") else "")),
    "vacation": ("وضع إجازة", "Vacation mode", [
        _f("channel", "channel", "لأي قناة؟", "Which channel?"),
        _f("time", "start", "تبدأ الإجازة متى؟", "Vacation starts?"),
        _f("number", "days", "كم يوم إجازة؟", "How many days?",
           options=[3, 7, 14, 30], lo=1, hi=90),
        _f("number", "gap", "منشور خفيف كل كم يوم؟",
           "A light post every how many days?",
           options=[1, 2, 3, 7], lo=1, hi=30),
    ], lambda v: f"فعل وضع الإجازة في قناة «{_quote(_ch(v))}» "
                 f"تبدأ {_when(v, 'start')} لمدة "
                 f"{v['days']} أيام بمنشور خفيف كل {v['gap']} أيام "
                 "وأجل المجدولات العادية داخل الفترة"),
    "event": ("جدول حول حدث", "Schedule around an event", [
        _f("text", "name", "اكتب اسم الحدث:", "Event name:"),
        _f("text", "details",
           "اكتب مواعيد الحدث ومنشوراته، كل سطر بموعد:",
           "Event times and posts, one per line:", limit=3000),
        _f("channel", "channel", "لأي قناة؟", "Which channel?"),
    ], lambda v: f"جدول منشورات حول حدث «{_quote(v['name'])}» في "
                 f"قناة «{_quote(_ch(v))}» حسب المواعيد التالية:\n"
                 f"{_quote_lines(v['details'])}"),
    "poll": ("استطلاع عام", "Public poll", [
        _f("text", "question", "اكتب سؤال الاستطلاع:",
           "Poll question:", limit=300),
        _f("text", "options",
           "اكتب الخيارات مفصولة بفاصلة، مثال: نعم، لا، أحيانًا",
           "Options separated by commas:", limit=500),
        _f("channel", "channel", "لأي قناة؟", "Which channel?"),
        _f("time", "when", "متى ينشر؟", "When?"),
        _f("choice", "close", "يغلق بعد؟", "Close after?",
           options=[("", "بدون إغلاق تلقائي", "No auto-close"),
                    ("6 ساعات", "6 ساعات", "6 hours"),
                    ("يوم", "يوم", "1 day"),
                    ("3 أيام", "3 أيام", "3 days"),
                    ("أسبوع", "أسبوع", "1 week")]),
    ], lambda v: f"انشر استطلاعًا في قناة «{_quote(_ch(v))}» {_when(v)} "
                 f"سؤاله «{_quote(v['question'])}» وخياراته: "
                 f"{_quote(v['options'])}"
                 + (f" ويغلق بعد {v['close']}" if v.get("close")
                    else "")),
    "reminder": ("تذكير شخصي", "Personal reminder", [
        _f("text", "text", "بماذا أذكرك؟", "Remind you about what?",
           limit=500),
        _f("time", "when", "متى؟", "When?"),
    ], lambda v: f"ذكرني {_when(v)} بـ«{_quote(v['text'])}»"),
    "signature": ("توقيع القناة", "Channel signature", [
        _f("channel", "channel", "أي قناة؟", "Which channel?"),
        _f("text", "text",
           "اكتب التوقيع الجديد، أو اكتب: بدون توقيع لحذفه",
           "New signature, or: no signature to remove", limit=500),
    ], lambda v: (f"احذف توقيع قناة «{_quote(_ch(v))}»"
                  if _clean(v.get("text")) in ("بدون توقيع",
                                               "no signature")
                  else f"غير توقيع قناة «{_quote(_ch(v))}» إلى "
                       f"«{_quote(v['text'])}»")),
    "pause": ("إيقاف النشر مدة محددة", "Pause publishing", [
        _f("channel", "channel", "أي قناة؟", "Which channel?",
           allow_all=True),
        _f("number", "days", "كم يومًا؟", "How many days?",
           options=[1, 3, 7, 14, 30], lo=1, hi=365),
    ], lambda v: (f"أوقف النشر في كل قنواتي {v['days']} أيام ثم "
                  "استأنفه تلقائيًا"
                  if _ch(v) == "__all__" else
                  f"أوقف النشر في قناة «{_quote(_ch(v))}» "
                  f"{v['days']} أيام ثم استأنفه تلقائيًا")),
    "resume": ("استئناف النشر", "Resume publishing", [
        _f("channel", "channel", "أي قناة؟", "Which channel?",
           allow_all=True),
    ], lambda v: ("استأنف النشر في كل قنواتي الآن"
                  if _ch(v) == "__all__" else
                  f"استأنف النشر في قناة «{_quote(_ch(v))}» الآن")),
    "announce_all": ("إعلان لكل قنواتي", "Announce to all", [
        _f("text", "text", "اكتب نص الإعلان:", "Announcement text:",
           limit=3000),
        _f("time", "when", "متى ينشر؟", "When?"),
    ], lambda v: f"انشر إعلانًا في كل قنواتي {_when(v)}: "
                 f"«{_quote(v['text'])}»"),
    "copy_settings": ("نسخ إعدادات قناة", "Copy channel settings", [
        _f("channel", "source", "انسخ من أي قناة؟", "Copy from?"),
        _f("channel", "target", "إلى أي قناة؟", "Copy to?"),
    ], lambda v: f"انسخ إعدادات قناة «{_quote(v.get('source'))}» إلى "
                 f"قناة «{_quote(v.get('target'))}»"),
    "alerts": ("تنبيهات مخصصة", "Custom alerts", [
        _f("choice", "event", "أي حدث؟", "Which event?",
           options=[("نشر منشور", "نشر منشور", "Post published"),
                    ("فشل نشر", "فشل نشر", "Publish failed"),
                    ("قلة المجدول", "قلة المجدول", "Low scheduled"),
                    ("قبل النشر", "قبل النشر", "Before publishing")]),
        _f("choice", "enabled", "تشغيل أو إيقاف؟", "On or off?",
           options=[("شغل", "تشغيل", "On"), ("أوقف", "إيقاف", "Off")]),
    ], lambda v: f"{v.get('enabled') or 'شغل'} تنبيه "
                 f"{v.get('event') or 'نشر منشور'}"),
    "low_alert": ("تنبيه قلة المجدول", "Low scheduled alert", [
        _f("number", "threshold", "نبهني إذا نقص المجدول عن:",
           "Alert me below:", options=[3, 5, 10, 20], lo=0, hi=1000),
    ], lambda v: (f"إذا نقص المجدول عن {v['threshold']} نبهني"
                  if int(v["threshold"]) else
                  "أوقف تنبيه قلة المجدول")),
    "silence_alert": ("تنبيه صمت القناة", "Silence alert", [
        _f("channel", "channel", "أي قناة؟", "Which channel?"),
        _f("number", "days", "نبهني إذا صمتت كم يومًا؟",
           "Alert after how many silent days?",
           options=[1, 2, 3, 7], lo=0, hi=90),
    ], lambda v: (f"نبهني إذا صمتت قناة «{_quote(_ch(v))}» "
                  f"{v['days']} أيام"
                  if int(v["days"]) else
                  f"أوقف تنبيه صمت قناة «{_quote(_ch(v))}»")),
    "contest": ("مسابقة تعليقات", "Comment contest", [
        _f("channel", "channel", "لأي قناة؟", "Which channel?"),
        _f("text", "prize", "اكتب الجائزة:", "The prize:", limit=300),
        _f("text", "conditions", "اكتب شروط الدخول:",
           "Entry conditions:", limit=1000),
        _f("number", "days", "كم يومًا تستمر؟", "Duration in days?",
           options=[1, 3, 7, 14], lo=1, hi=90),
        _f("time", "when", "متى ينشر منشور المسابقة؟", "When?"),
    ], lambda v: f"سو مسابقة لمتابعي قناة «{_quote(_ch(v))}» جائزتها "
                 f"«{_quote(v['prize'])}» وشروطها "
                 f"«{_quote(v['conditions'])}» ومدتها {v['days']} "
                 f"أيام والدخول بالتعليق على المنشور وانشرها "
                 f"{_when(v)}"),
    "contest_winner": ("اختيار فائز مسابقة", "Pick contest winner", [
        _f("channel", "channel", "أي قناة؟", "Which channel?",
           opt=True),
        _f("text", "names",
           "الصق أسماء المشاركين، أو اضغط تخطي لاستخدام تعليقات "
           "المسابقة المتتبعة:",
           "Paste participant names, or skip to use tracked "
           "comments:", opt=True, limit=3000),
    ], lambda v: "اختر فائز المسابقة"
                 + (f" في قناة «{_quote(_ch(v))}»" if _ch(v) else "")
                 + (f" من الأسماء التالية: {_quote(v['names'])}"
                    if v.get("names") else "")),
    "ad_price": ("مراجعة سعر الإعلان", "Ad price review", [
        _f("channel", "channel", "أي قناة؟", "Which channel?"),
        _f("choice", "currency", "بأي عملة؟", "Which currency?",
           options=_CURRENCIES),
    ], lambda v: f"راجع سعر إعلان قناة «{_quote(_ch(v))}» "
                 f"بال{v.get('currency') or 'ريال سعودي'}"),
    "ad_profile": ("ملف تعريف للمعلنين", "Advertiser profile", [
        _f("channel", "channel", "أي قناة؟", "Which channel?"),
        _f("choice", "currency", "بأي عملة؟", "Which currency?",
           options=_CURRENCIES),
    ], lambda v: f"جهز ملف تعريف قناة «{_quote(_ch(v))}» للمعلنين "
                 f"بال{v.get('currency') or 'ريال سعودي'}"),
    "compare": ("مقارنة قنواتي", "Compare my channels", [
    ], lambda v: "قارن قنواتي أيها أنشط"),
    "best_time": ("أفضل وقت للنشر", "Best posting time", [
        _f("channel", "channel", "لأي قناة؟", "Which channel?",
           opt=True),
    ], lambda v: "ما أفضل وقت للنشر عندي؟"
                 + (f" في قناة «{_quote(_ch(v))}»" if _ch(v) else "")),
    "stats_export": ("تصدير الإحصائيات", "Export statistics", [
        _f("channel", "channel", "لأي قناة؟", "Which channel?",
           opt=True),
    ], lambda v: "صدر إحصائياتي"
                 + (f" لقناة «{_quote(_ch(v))}»" if _ch(v) else "")),
    "stats_format": ("صيغة الإحصائيات", "Statistics format", [
        _f("choice", "format", "أي صيغة؟", "Which format?",
           options=[("مختصرة", "مختصرة", "Brief"),
                    ("كاملة", "كاملة", "Full")]),
        _f("channel", "channel", "لأي قناة؟", "Which channel?",
           opt=True),
    ], lambda v: f"هات إحصائياتي {v.get('format') or 'مختصرة'}"
                 + (f" لقناة «{_quote(_ch(v))}»" if _ch(v) else "")),
    "stats_section": ("إظهار أو إخفاء قسم", "Show/hide a section", [
        _f("choice", "mode", "إظهار أو إخفاء؟", "Show or hide?",
           options=[("أظهر", "إظهار", "Show"),
                    ("اخف", "إخفاء", "Hide")]),
        _f("text", "section", "اكتب اسم القسم:", "Section name:",
           limit=60),
    ], lambda v: f"{v.get('mode') or 'أظهر'} قسم "
                 f"«{_quote(v.get('section'))}» في الإحصائيات"),
    "support_diag": ("تشخيص مشكلة", "Diagnose a problem", [
        _f("choice", "kind", "ما نوع المشكلة؟", "Problem type?",
           options=[("منشور لم ينشر", "منشور لم ينشر",
                     "A post did not publish"),
                    ("جدولة أو وقت", "جدولة أو وقت",
                     "Scheduling or time"),
                    ("قناة أو صلاحيات", "قناة أو صلاحيات",
                     "Channel or permissions"),
                    ("حماية مجموعة", "حماية مجموعة",
                     "Group protection"),
                    ("اشتراك أو دفع", "اشتراك أو دفع",
                     "Subscription or payment"),
                    ("شيء آخر", "شيء آخر", "Something else")]),
        _f("text", "details", "اكتب تفاصيل المشكلة:",
           "Describe the problem:", limit=2000),
    ], lambda v: f"عندي مشكلة في {v.get('kind')}: "
                 f"{_quote(v['details'])} شخصها من بياناتي وقل لي "
                 "الحل خطوة بخطوة"),
}


# ------------------------------------------------------- wizard engine
_TIME_PRESETS = [("الآن", "الآن", "Now"),
                 ("اليوم 8 مساءً", "اليوم 8 مساءً", "Today 8 PM"),
                 ("بكرة 9 صباحًا", "بكرة 9 صباحًا", "Tomorrow 9 AM"),
                 ("بكرة 8 مساءً", "بكرة 8 مساءً", "Tomorrow 8 PM"),
                 ("بعد ساعة", "بعد ساعة", "In an hour"),
                 ("بعد 3 أيام 8 مساءً", "بعد 3 أيام", "In 3 days"),
                 ("الأسبوع القادم 8 مساءً", "الأسبوع القادم",
                  "Next week")]


async def show_story(B, update, context):
    """Story stays an honest explanation, never a form implying
    the bot can post one: Bot API has no story method for bots.
    The alternative (publish + pin) is a guided request with the
    usual preview/confirmation and charging."""
    _clear_stale_input(context)
    lang = _lang(B, update.effective_user.id)
    rows = [
        [_btn(_t(B, lang, "البديل: منشور في القناة يثبت فوق",
                 "Alternative: a pinned channel post"),
              "bd:story_alt")],
        _back_row(B, lang, "bd:publish"),
    ]
    await _show(B, update, context,
                _t(B, lang, "قصة (ستوري)", "Story"),
                _t(B, lang,
                   "الستوري ما يقدر البوت ينشره: تلجرام ما يعطي "
                   "البوتات طريقة نشر ستوري، الستوري لحسابات "
                   "الأشخاص فقط، فما أقدر أنشرها لك ستوري ولا "
                   "أوعدك بها.\n\nالبديل الصادق: أنشر النص "
                   "منشورًا في قناتك وأثبته فوق، أو جدولته "
                   "منشورًا عاديًا. الشرح ذا بلا خصم، والبديل "
                   "بمعاينة وتأكيد قبل التنفيذ.",
                   "A bot cannot post Stories: Telegram gives "
                   "bots no story method; stories are for "
                   "personal accounts only. The honest "
                   "alternative is a pinned channel post, with "
                   "preview and confirmation first."),
                rows)


async def start_flow(B, update, context, key, back="bd:home"):
    if key == "story":
        await show_story(B, update, context)
        return
    if key not in FLOWS:
        await show_home(B, update, context)
        return
    context.user_data["bd"] = {"flow": key, "step": 0, "vals": {},
                               "back": back,
                               "nonce": secrets.token_hex(4)}
    await ask_step(B, update, context)


def _flow_field(context):
    bd = _bd(context)
    flow = FLOWS.get(bd.get("flow") or "")
    if not flow:
        return None, None, None
    step = bd.get("step")
    step = step if isinstance(step, int) and not isinstance(step, bool) \
        else 0
    fields = flow[2]
    return flow, fields[step] if 0 <= step < len(fields) else None, step


async def ask_step(B, update, context):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    bd = _bd(context)
    flow, field, step = _flow_field(context)
    if flow is None:
        await show_home(B, update, context)
        return
    if field is None:
        await finish_flow(B, update, context)
        return
    title = _t(B, lang, flow[0], flow[1])
    prompt = _t(B, lang, field["ar"], field["en"])
    total = len(flow[2])
    body = (f"خطوة {step + 1} من {total}\n\n{prompt}"
            if lang == "ar" else
            f"Step {step + 1} of {total}\n\n{prompt}")
    rows = []
    kind = field["kind"]
    _nonce = bd.get("nonce") or ""
    _tag = f"{_nonce}:{step}"
    if kind == "text":
        context.user_data["state"] = "bd_input"
        if field.get("opt"):
            rows.append([_btn(_t(B, lang, "تخطي", "Skip"),
                              f"bd:skip:{_tag}")])
    elif kind == "choice":
        context.user_data.pop("state", None)
        row = []
        for value, ar, en in field.get("options") or []:
            row.append(_btn(_t(B, lang, ar, en),
                            f"bd:val:{_tag}:{value}"))
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
    elif kind == "time":
        context.user_data.pop("state", None)
        row = []
        for value, ar, en in _TIME_PRESETS:
            row.append(_btn(_t(B, lang, ar, en), f"bd:val:{_tag}:{value}"))
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        rows.append([_btn(_t(B, lang, "وقت أكتبه بنفسي",
                             "Type a time"), f"bd:custom:{_tag}")])
        if field.get("opt"):
            rows.append([_btn(_t(B, lang, "تخطي", "Skip"),
                              f"bd:skip:{_tag}")])
    elif kind == "number":
        context.user_data.pop("state", None)
        row = []
        for value in field.get("options") or []:
            row.append(_btn(str(value), f"bd:val:{_tag}:{value}"))
            if len(row) == 4:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        rows.append([_btn(_t(B, lang, "رقم أكتبه بنفسي",
                             "Type a number"), f"bd:custom:{_tag}")])
    elif kind == "channel":
        context.user_data.pop("state", None)
        channels = _own_channels(B, uid)
        if not channels and not field.get("opt"):
            rows.append([_btn(_t(B, lang, "إضافة قناة أو مجموعة",
                                 "Add a channel or group"),
                              "ch_add")])
            rows.append(_back_row(B, lang, bd.get("back") or "bd:home"))
            await _show(B, update, context, title,
                        _t(B, lang,
                           "ما عندك قناة أو مجموعة مضافة بعد. أضف "
                           "وحدة أولًا ثم ارجع لهذه الأداة.",
                           "You have no channel or group yet. Add "
                           "one first, then come back."), rows)
            return
        query = _clean(bd.get("query"), 100)
        shown = [ch for ch in channels if _matches(
            query, ch.get("title"), ch.get("username"),
            ch.get("chat_id"))]
        page_items, page, pages = _paginate(
            shown, bd.get("page") if isinstance(
                bd.get("page"), int) else 0)
        for ch in page_items:
            rows.append([_btn(_channel_label(ch, channels),
                              f"bd:chan:{_tag}:{ch['id']}")])
        if not shown:
            body += "\n" + _t(B, lang, "ما لقيت قناة بهذا البحث.",
                              "No channel matches that search.")
        if len(channels) > PAGE_SIZE:
            rows.append([_btn(_t(B, lang, "بحث عن قناة",
                                 "Search channels"),
                              f"bd:wsearch:{_tag}")])
            rows += _page_nav(B, lang, page, pages,
                              f"bd:wpage:{_tag}")
            body += _t(B, lang,
                       f"\nصفحة {page + 1} من {pages} "
                       f"({len(shown)} قناة)",
                       f"\nPage {page + 1} of {pages}")
        if query:
            rows.append([_btn(_t(B, lang, "إلغاء البحث",
                                 "Clear search"),
                              f"bd:wclear:{_tag}")])
        if field.get("allow_all") and len(channels) > 1:
            rows.append([_btn(_t(B, lang, "كل قنواتي",
                                 "All my channels"), f"bd:chan:{_tag}:all")])
        if field.get("opt"):
            rows.append([_btn(_t(B, lang, "تخطي", "Skip"),
                              f"bd:skip:{_tag}")])
    elif kind in ("post", "published"):
        context.user_data.pop("state", None)
        posts = B.ai_own_published(uid, limit=200) \
            if kind == "published" else B.ai_own_pending(uid)
        if not posts:
            rows.append(_back_row(B, lang, bd.get("back") or "bd:home"))
            await _show(B, update, context, title,
                        _t(B, lang, "ما عندك منشورات بعد.",
                           "You have no posts yet."), rows)
            return
        query = _clean(bd.get("query"), 100)
        # Positions stay the global 1-based positions the written
        # request uses, even when searching/paging past the first
        # page; the post id is stored too and revalidated at the
        # end so a shifted list cannot retarget the request.
        indexed = [(i, post) for i, post in enumerate(posts, 1)
                   if _matches(query, _post_text(post),
                               post.get("channel_title"),
                               _post_kind(post))]
        page_items, page, pages = _paginate(
            indexed, bd.get("page") if isinstance(
                bd.get("page"), int) else 0)
        for i, post in page_items:
            label = f"{i}. " + (_post_text(post)[:40]
                                or _post_kind(post))
            rows.append([_btn(label, f"bd:val:{_tag}:{i}")])
        if not indexed:
            body += "\n" + _t(B, lang, "ما لقيت منشورًا بهذا البحث.",
                              "No post matches that search.")
        if len(posts) > PAGE_SIZE:
            rows.append([_btn(_t(B, lang, "بحث في المنشورات",
                                 "Search posts"),
                              f"bd:wsearch:{_tag}")])
            rows += _page_nav(B, lang, page, pages,
                              f"bd:wpage:{_tag}")
            body += _t(B, lang,
                       f"\nصفحة {page + 1} من {pages} "
                       f"({len(indexed)} منشور)",
                       f"\nPage {page + 1} of {pages}")
        if query:
            rows.append([_btn(_t(B, lang, "إلغاء البحث",
                                 "Clear search"),
                              f"bd:wclear:{_tag}")])
    nav = []
    if step > 0:
        nav.append(_btn(_t(B, lang, "الخطوة السابقة", "Previous step"),
                        f"bd:backstep:{_tag}"))
    nav.append(_btn(_t(B, lang, "إلغاء", "Cancel"),
                    f"bd:cancel:{bd.get('back') or 'bd:home'}"))
    rows.append(nav)
    rows.append(_back_row(B, lang, bd.get("back") or "bd:home"))
    await _show(B, update, context, title, body, rows)


async def _advance(B, update, context, value):
    bd = _bd(context)
    flow, field, step = _flow_field(context)
    if flow is None or field is None:
        await show_home(B, update, context)
        return
    vals = bd.get("vals")
    if not isinstance(vals, dict):
        vals = {}
        bd["vals"] = vals
    vals[field["key"]] = value
    bd["step"] = step + 1
    bd.pop("page", None)
    bd.pop("query", None)
    bd.pop("searching", None)
    context.user_data["bd"] = bd
    context.user_data.pop("state", None)
    await ask_step(B, update, context)


async def finish_flow(B, update, context):
    bd = _bd(context)
    flow = FLOWS.get(bd.get("flow") or "")
    vals = bd.get("vals") if isinstance(bd.get("vals"), dict) else {}
    context.user_data.pop("bd", None)
    context.user_data.pop("state", None)
    if flow is None:
        await show_home(B, update, context)
        return
    if bd.get("flow") == "classify_library":
        try:
            library = B.media_library(
                update.effective_user.id) \
                if hasattr(B, "media_library") else [1]
        except Exception:
            library = []
        if not library:
            await show_content(B, update, context)
            return
    uid = update.effective_user.id
    # Revalidate id-backed choices: a channel/post picked by id
    # must still be the user's, and a post position is recomputed
    # from its id so list shifts cannot retarget the request.
    for field in flow[2]:
        key = field["key"]
        picked_id = vals.get(key + "_id")
        if not picked_id:
            continue
        if field["kind"] == "channel":
            ch = _channel_by_id(B, uid, picked_id)
            if not ch:
                await show_home(B, update, context, notice=_t(
                    B, _lang(B, uid),
                    "القناة المختارة لم تعد عندك، فما نفذت شيئًا.",
                    "The chosen channel is no longer yours; "
                    "nothing ran."))
                return
            vals[key] = _channel_ref(B, uid, ch)
        elif field["kind"] in ("post", "published"):
            posts = B.ai_own_published(uid, limit=200) \
                if field["kind"] == "published" \
                else B.ai_own_pending(uid)
            pos = next((i for i, post in enumerate(posts, 1)
                        if str(post.get("id")) == str(picked_id)),
                       None)
            if pos is None:
                await show_home(B, update, context, notice=_t(
                    B, _lang(B, uid),
                    "المنشور المختار لم يعد موجودًا، فما نفذت شيئًا.",
                    "The chosen post is gone; nothing ran."))
                return
            vals[key] = pos
    try:
        request = flow[3](vals)
    except Exception:
        await show_home(B, update, context)
        return
    # Same written-command path: charging, preview, confirmation,
    # permissions and refunds are exactly the typed-request ones.
    await B.ai_request_received(update, context, request)


async def on_state(B, update, context, text):
    """Free-text step of a guided form.  True = consumed."""
    bd = _bd(context)
    if not bd:
        return False
    uid = update.effective_user.id
    lang = _lang(B, uid)
    if str(bd.get("flow") or "").startswith("__"):
        return await _special_state(B, update, context, text)
    flow, field, step = _flow_field(context)
    if flow is None or field is None:
        context.user_data.pop("bd", None)
        return False
    raw = _clean(text, 4000)
    if raw in ("إلغاء", "cancel"):
        context.user_data.pop("bd", None)
        context.user_data.pop("state", None)
        await show_home(B, update, context)
        return True
    if bd.get("searching"):
        bd.pop("searching", None)
        bd["query"] = "" if raw in ("الكل", "all") else raw[:100]
        bd["page"] = 0
        context.user_data["bd"] = bd
        context.user_data.pop("state", None)
        await ask_step(B, update, context)
        return True
    kind = field["kind"]
    if bd.get("custom"):
        kind = "number" if field["kind"] == "number" else "text"
        bd.pop("custom", None)
        context.user_data["bd"] = bd
    if kind == "number":
        digits = raw.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩",
                                             "0123456789"))
        m = re.search(r"\d{1,9}", digits)
        if not m:
            await ask_step(B, update, context)
            return True
        value = int(m.group(0))
        lo, hi = field.get("lo", 0), field.get("hi", 100000000)
        value = max(lo, min(hi, value))
        await _advance(B, update, context, value)
        return True
    if kind != "text" and not bd.get("awaiting_text"):
        return False
    if not raw and not field.get("opt"):
        await ask_step(B, update, context)
        return True
    await _advance(B, update, context,
                   raw[:field.get("limit", MAX_TEXT)])
    return True


# ------------------------------------------------------ guided media
async def show_media(B, update, context):
    _clear_stale_input(context)
    lang = _lang(B, update.effective_user.id)
    rows = [
        [_btn(_t(B, lang, "وسائط واحدة بوصف موجه",
                 "One media, guided caption"), "bd:media_one")],
        [_btn(_t(B, lang, "أوصاف دفعة صور", "Batch photo captions"),
              "ai_captions")],
        _back_row(B, lang, "bd:content"),
    ]
    await _show(B, update, context,
                _t(B, lang, "وصف وسائط موجه", "Guided media caption"),
                _t(B, lang,
                   "اختر القناة والوقت ونوع الوصف بالأزرار، ثم "
                   "أرسل الوسائط. التكلفة تظهر في المعاينة قبل النشر.",
                   "Pick channel, time and caption type by buttons, "
                   "then send the media. Cost shows in the "
                   "preview before publishing."), rows)


async def media_start(B, update, context):
    context.user_data["bd"] = {"flow": "__media", "step": 0,
                               "vals": {}, "back": "bd:media"}
    await media_ask(B, update, context)


_MEDIA_STEPS = ("channel", "when", "style")


async def media_ask(B, update, context):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    bd = _bd(context)
    step = bd.get("step") if isinstance(bd.get("step"), int) else 0
    vals = bd.get("vals") if isinstance(bd.get("vals"), dict) else {}
    title = _t(B, lang, "وصف وسائط موجه", "Guided media caption")
    rows = []
    if step == 0:
        channels = _own_channels(B, uid)
        page_items, page, pages = _paginate(
            channels, _page_of(context, "media"))
        for ch in page_items:
            rows.append([_btn(_channel_label(ch, channels),
                              f"bd:mchan:{ch['id']}")])
        rows += _page_nav(B, lang, page, pages, "bd:pg:media")
        body = _t(B, lang, "لأي قناة تنشر الوسائط؟",
                  "Publish to which channel?")
    elif step == 1:
        row = []
        for value, ar, en in _TIME_PRESETS:
            row.append(_btn(_t(B, lang, ar, en), f"bd:mval:{value}"))
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        body = _t(B, lang, "متى تنشر؟", "When?")
    elif step == 2:
        for value, ar, en in [("وصف من محتواها", "وصف من محتواها",
                               "Caption from its content"),
                              ("وصف قصير", "وصف قصير", "Short caption"),
                              ("وصف مع هاشتاقات", "وصف مع هاشتاقات",
                               "Caption with hashtags"),
                              ("وصف بأسلوبي", "وصف بأسلوبي",
                               "Caption in my style")]:
            rows.append([_btn(_t(B, lang, ar, en),
                              f"bd:mval:{value}")])
        body = _t(B, lang, "نوع الوصف؟", "Caption type?")
    else:
        context.user_data["state"] = "ai_photo_wait"
        context.user_data["bd_media_request"] = (
            f"انشرها في قناة «{_quote(vals.get('channel'))}» "
            f"{vals.get('when') or 'الآن'} واكتب "
            f"{vals.get('style') or 'وصف من محتواها'}")
        context.user_data.pop("bd", None)
        rows.append(_back_row(B, lang, "bd:media"))
        await _show(B, update, context, title,
                    _t(B, lang,
                       "تمام. أرسل الصورة أو الفيديو أو الصوت أو "
                       "الملف الآن، وأعرض التكلفة والمعاينة قبل "
                       "النشر، والخصم عند توليد الوصف.",
                       "Now send the photo, video, audio or file. "
                       "Cost and preview show before publishing."),
                    rows)
        return
    rows.append([_btn(_t(B, lang, "إلغاء", "Cancel"),
                      "bd:cancel:bd:media")])
    rows.append(_back_row(B, lang, "bd:media"))
    await _show(B, update, context, title, body, rows)


# --------------------------------------------------------- last post
async def show_lastpost(B, update, context):
    _clear_stale_input(context)
    lang = _lang(B, update.effective_user.id)
    items = [
        ("تعديل وصف آخر منشور", "Edit last caption",
         "bd:last:edit"),
        ("حذف آخر منشور", "Delete last post", "bd:last:delete"),
        ("تثبيت آخر منشور", "Pin last post", "bd:last:pin"),
        ("فك تثبيت آخر منشور", "Unpin last post", "bd:last:unpin"),
        ("إعادة نشر آخر منشور بهاشتاقات", "Republish with hashtags",
         "bd:last:republish"),
        ("ترجمة آخر منشور لقناة ثانية", "Translate last post",
         "bd:last:translate"),
    ]
    await _show(B, update, context,
                _t(B, lang, "آخر منشور منشور", "Last published post"),
                _t(B, lang,
                   "اختر الإجراء، ثم القناة أو القنوات. المعاينة "
                   "والتأكيد قبل التنفيذ.",
                   "Pick the action, then the channel(s). Preview "
                   "and confirmation come first."),
                _menu_rows(B, lang, items, "bd:publish"))


async def last_pick(B, update, context, action):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    context.user_data["bd"] = {"flow": "__last", "action": action,
                               "vals": {}, "back": "bd:lastpost"}
    rows = []
    channels = _own_channels(B, uid)
    page_items, page, pages = _paginate(
        channels, _page_of(context, "last"))
    for ch in page_items:
        rows.append([_btn(_channel_label(ch, channels),
                          f"bd:lastchan:{ch['id']}")])
    rows += _page_nav(B, lang, page, pages, "bd:pg:last")
    if action in ("delete", "pin", "unpin") \
            and len(_own_channels(B, uid)) > 1:
        rows.append([_btn(_t(B, lang, "كل قنواتي",
                             "All my channels"), "bd:lastchan:all")])
    rows.append(_back_row(B, lang, "bd:lastpost"))
    await _show(B, update, context,
                _t(B, lang, "آخر منشور منشور", "Last published post"),
                _t(B, lang, "في أي قناة؟", "In which channel?"),
                rows)


async def last_chosen(B, update, context, ch_id):
    uid = update.effective_user.id
    bd = _bd(context)
    action = bd.get("action") or ""
    if ch_id == "all":
        title = "__all__"
    else:
        ch = _channel_by_id(B, uid, ch_id)
        if not ch:
            await show_lastpost(B, update, context)
            return
        title = _channel_ref(B, uid, ch)
    context.user_data.pop("bd", None)
    if action == "edit":
        # Reuse the guided form for the new caption text.
        context.user_data["bd"] = {
            "flow": "__last_edit", "step": 0,
            "vals": {"channel": title}, "back": "bd:lastpost"}
        context.user_data["state"] = "bd_input"
        lang = _lang(B, uid)
        await _show(B, update, context,
                    _t(B, lang, "تعديل وصف آخر منشور",
                       "Edit last caption"),
                    _t(B, lang, "اكتب الوصف الجديد:",
                       "Type the new caption:"),
                    [[_btn(_t(B, lang, "إلغاء", "Cancel"),
                           "bd:cancel:bd:lastpost")],
                     _back_row(B, lang, "bd:lastpost")])
        return
    if action == "translate":
        context.user_data["bd"] = {
            "flow": "__last_translate", "step": 0,
            "vals": {"channel": title}, "back": "bd:lastpost"}
        lang = _lang(B, uid)
        rows, row = [], []
        for value, ar, en in _LANGS:
            row.append(_btn(_t(B, lang, ar, en),
                            f"bd:lastlang:{value}"))
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        rows.append(_back_row(B, lang, "bd:lastpost"))
        await _show(B, update, context,
                    _t(B, lang, "ترجمة آخر منشور",
                       "Translate last post"),
                    _t(B, lang, "إلى أي لغة؟", "To which language?"),
                    rows)
        return
    requests = {
        "delete": ("احذف آخر منشور من كل قنواتي"
                   if title == "__all__" else
                   f"احذف آخر منشور من قناة «{_quote(title)}»"),
        "pin": ("ثبت آخر منشور في كل قنواتي"
                if title == "__all__" else
                f"ثبت آخر منشور في قناة «{_quote(title)}»"),
        "unpin": ("فك تثبيت آخر منشور في كل قنواتي"
                  if title == "__all__" else
                  f"فك تثبيت آخر منشور في قناة «{_quote(title)}»"),
        "republish": f"احذف آخر منشور في قناة «{_quote(title)}» "
                     "وارجع انشره بهاشتاقات",
    }
    request = requests.get(action)
    if not request:
        await show_lastpost(B, update, context)
        return
    await B.ai_request_received(update, context, request)


# ------------------------------------------------ scheduled tools
async def show_sched(B, update, context, notice=""):
    _clear_stale_input(context)
    uid = update.effective_user.id
    lang = _lang(B, uid)
    items = [
        ("تصفية وتحديد بشرط", "Filter by condition", "bd:filter"),
        ("إزاحة يوم أو أسبوع", "Shift a day or week", "bd:shift"),
        ("إعادة توزيع كل مدة", "Redistribute", "bd:redist"),
        ("مراجعة كل المجدولة", "Review all scheduled",
         "bd:req:review_all"),
        ("هاشتاقات لكل المجدولة", "Hashtags for all",
         "bd:req:hashtags_all"),
        ("نسخ الجدول كله مع إزاحة", "Copy whole schedule",
         "bd:copysched"),
        ("ترجمة المجدولة الحالية", "Translate scheduled",
         "bd:transched"),
        ("ترجمة آخر منشور", "Translate last post",
         "bd:last:translate"),
        ("عرض المجدولة", "Show scheduled", "pending"),
    ]
    body = _t(B, lang,
              f"عندك {len(B.pending_posts(uid))} منشور مجدول. "
              "التصفية بالشرط تحفظ الفواصل عند الإزاحة، والحذف "
              "يروح لسلة المحذوفات 7 أيام.",
              f"You have {len(B.pending_posts(uid))} scheduled "
              "posts. Condition shifts keep the gaps; deletions "
              "go to Trash for 7 days.")
    if notice:
        body = notice + "\n\n" + body
    await _show(B, update, context,
                _t(B, lang, "أدوات المجدولة", "Scheduled tools"),
                body, _menu_rows(B, lang, items, "bd:home"))


def _filter_criteria(context):
    raw = context.user_data.get("bd_filter")
    crit = raw if isinstance(raw, dict) else {}
    day = _clean(crit.get("day"), 20)
    if day not in ("", "today", "tomorrow", "week") and not (
            len(day) == 3 and day.startswith("wd")
            and day[2] in "0123456"):
        day = ""
    channel = crit.get("channel")
    return {
        "channel": channel if isinstance(channel, (str, int))
        and not isinstance(channel, bool) else "",
        "kind": _clean(crit.get("kind"), 40).lower()
        if isinstance(crit.get("kind"), str) else "",
        "day": day,
        "word": _clean(crit.get("word"), 100),
        "except_first": crit.get("except_first") is True,
        "except_word": _clean(crit.get("except_word"), 100),
    }


def _fold(value):
    """Match words ignoring Arabic diacritics/tatweel/case."""
    text = _clean(value, 10000).lower()
    return re.sub(r"[\u064b-\u0652\u0670\u0640]", "", text)


def filter_posts(B, uid, crit):
    """Own/staff pending posts matching every set criterion.
    Pure and testable; unknown criteria match nothing extra."""
    posts = B.pending_posts(uid)
    tz = core.tz(B.user_timezone(uid))
    today = core.now_tz(B.user_timezone(uid)).date()
    out = []
    for post in posts:
        if crit.get("channel") and str(post.get("channel_doc")) \
                != str(crit["channel"]):
            continue
        if crit.get("kind") and _post_kind(post) != _clean(
                crit["kind"], 40).lower():
            continue
        when = core.parse_iso(post.get("scheduled_at"))
        day = _clean(crit.get("day"), 20)
        if day:
            if not when:
                continue
            local = when.astimezone(tz).date()
            if day == "today" and local != today:
                continue
            if day == "tomorrow" and local != today + timedelta(1):
                continue
            if day == "week" and not (today <= local
                                      < today + timedelta(7)):
                continue
            if day.startswith("wd") and len(day) == 3 \
                    and day[2] in "0123456" \
                    and local.weekday() != int(day[2:]):
                continue
        text = _fold(_post_text(post))
        word = _fold(crit.get("word"))
        if word.startswith("ال") and len(word) > 4:
            word = word[2:]
        if word and word not in text:
            continue
        except_word = _fold(crit.get("except_word"))
        if except_word.startswith("ال") and len(except_word) > 4:
            except_word = except_word[2:]
        if except_word and except_word in text:
            continue
        out.append(post)
    if crit.get("except_first") is True and out:
        out = out[1:]
    return out


_KIND_LABELS = [("", "كل الأنواع", "All types"),
                ("text", "نصوص", "Text"), ("photo", "صور", "Photos"),
                ("video", "فيديو", "Video"),
                ("document", "ملفات", "Files"),
                ("audio", "صوت", "Audio"),
                ("animation", "متحرك", "Animation")]
_DAY_LABELS = [("", "كل الأيام", "All days"),
               ("today", "اليوم", "Today"),
               ("tomorrow", "بكرة", "Tomorrow"),
               ("week", "هذا الأسبوع", "This week"),
               ("wd4", "الجمعة", "Friday"), ("wd5", "السبت", "Saturday"),
               ("wd6", "الأحد", "Sunday"),
               ("wd0", "الاثنين", "Monday"),
               ("wd1", "الثلاثاء", "Tuesday"),
               ("wd2", "الأربعاء", "Wednesday"),
               ("wd3", "الخميس", "Thursday")]


async def show_filter(B, update, context, notice=""):
    _clear_stale_input(context)
    uid = update.effective_user.id
    lang = _lang(B, uid)
    crit = _filter_criteria(context)
    matched = filter_posts(B, uid, crit)
    ch = _channel_by_id(B, uid, crit["channel"]) \
        if crit["channel"] else None
    kind = next((ar for v, ar, en in _KIND_LABELS
                 if v == crit["kind"]), crit["kind"])
    day = next((ar for v, ar, en in _DAY_LABELS
                if v == crit["day"]), crit["day"])
    lines = [
        _t(B, lang, "الشرط الحالي:", "Current condition:"),
        "- " + _t(B, lang, "القناة: ", "Channel: ")
        + ((ch or {}).get("title") or _t(B, lang, "الكل", "All")),
        "- " + _t(B, lang, "النوع: ", "Type: ") + kind,
        "- " + _t(B, lang, "اليوم: ", "Day: ") + day,
    ]
    if crit["word"]:
        lines.append("- " + _t(B, lang, "فيه كلمة: ", "Contains: ")
                     + crit["word"])
    if crit["except_word"]:
        lines.append("- " + _t(B, lang, "إلا ما فيه: ",
                               "Except containing: ")
                     + crit["except_word"])
    if crit["except_first"]:
        lines.append("- " + _t(B, lang, "إلا الأول", "Except first"))
    lines += ["", _t(B, lang, f"المطابق: {len(matched)} منشور",
                     f"Matching: {len(matched)} posts")]
    lines += ["- " + B._post_label(update, p) + " • "
              + (_post_text(p)[:40] or _post_kind(p))
              for p in matched[:10]]
    if len(matched) > 10:
        lines.append(_t(B, lang, f"... و{len(matched) - 10} أخرى",
                        f"... and {len(matched) - 10} more"))
    rows = [
        [_btn(_t(B, lang, "القناة", "Channel"), "bd:fchan"),
         _btn(_t(B, lang, "النوع", "Type"), "bd:fkind")],
        [_btn(_t(B, lang, "اليوم", "Day"), "bd:fday"),
         _btn(_t(B, lang, "كلمة في النص", "Word in text"),
              "bd:fword")],
        [_btn(_t(B, lang, "استثناء كلمة", "Except a word"),
              "bd:fexcept"),
         _btn(_t(B, lang, "إلا الأول: مفعّل" if crit["except_first"]
                  else "إلا الأول: معطّل",
                  "Except first: on" if crit["except_first"]
                  else "Except first: off"), "bd:ffirst")],
    ]
    if matched:
        rows.append([
            _btn(_t(B, lang, f"حذف المطابق ({len(matched)})",
                    f"Delete matching ({len(matched)})"),
                 "bd:selact:delete"),
            _btn(_t(B, lang, "إزاحة المطابق", "Shift matching"),
                 "bd:selact:shift")])
        rows.append([
            _btn(_t(B, lang, "نشر المطابق الآن", "Publish matching"),
                 "bd:selact:publish"),
            _btn(_t(B, lang, "إعادة توزيع المطابق",
                    "Redistribute matching"),
                 "bd:selact:redist")])
    rows.append([_btn(_t(B, lang, "تصفير الشرط", "Clear condition"),
                      "bd:fclear")])
    rows.append(_back_row(B, lang, "bd:sched"))
    body = "\n".join(lines)
    if notice:
        body = notice + "\n\n" + body
    await _show(B, update, context,
                _t(B, lang, "تصفية وتحديد بشرط",
                   "Filter by condition"), body, rows)


async def _sel_preview(B, update, context, action, posts,
                       hours=None, days=None, hour=None):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    token = secrets.token_hex(8)
    context.user_data["bd_sel"] = {
        "token": token, "action": action,
        "ids": [p["id"] for p in posts], "hours": hours,
        "days": days, "hour": hour}
    titles = {"delete": ("حذف المطابق", "Delete matching"),
              "shift": ("إزاحة المطابق", "Shift matching"),
              "publish": ("نشر المطابق الآن", "Publish matching"),
              "redist": ("إعادة توزيع المجدولة", "Redistribute")}
    title = _t(B, lang, *titles[action])
    lines = [_t(B, lang, f"العدد: {len(posts)} منشور",
                f"Count: {len(posts)} posts")]
    if action == "redist" and days is not None:
        lines.append(_t(B, lang,
                        f"واحد كل {days} أيام الساعة {hour}:00، "
                        "بدءًا من أول منشور مطابق، وغير المطابق "
                        "لا يتحرك.",
                        f"One every {days} days at {hour}:00; "
                        "non-matching posts do not move."))
    if action == "shift" and hours is not None:
        lines.append(_t(B, lang,
                        f"الإزاحة: {hours:+} ساعة مع حفظ الفواصل",
                        f"Shift: {hours:+} hours, gaps kept"))
    if action == "delete":
        lines.append(_t(B, lang,
                        "تروح لسلة المحذوفات وتبقى 7 أيام.",
                        "They go to Trash for 7 days."))
    lines += ["- " + B._post_label(update, p) for p in posts[:10]]
    if len(posts) > 10:
        lines.append(_t(B, lang, f"... و{len(posts) - 10} أخرى",
                        f"... and {len(posts) - 10} more"))
    lines.append(_t(B, lang, "ما نفذت شيئًا بعد.",
                    "Nothing has run yet."))
    rows = [[_btn(_t(B, lang, "تأكيد", "Confirm"),
                  f"bd:seldo:{token}"),
             _btn(_t(B, lang, "إلغاء", "Cancel"), "bd:filter")],
            _back_row(B, lang, "bd:sched")]
    await _show(B, update, context, title, "\n".join(lines), rows)


async def sel_action(B, update, context, action):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    posts = _allowed_posts(
        B, uid, filter_posts(B, uid, _filter_criteria(context)),
        action)
    if not posts:
        await show_filter(B, update, context)
        return
    if action == "shift":
        context.user_data["bd_sel_ids"] = [p["id"] for p in posts]
        rows, row = [], []
        for hours in (-168, -24, -12, -2, -1, 1, 2, 12, 24, 168):
            label = (f"{hours:+} ساعة" if abs(hours) < 24 else
                     f"{hours // 24:+} يوم" if abs(hours) < 168 else
                     f"{hours // 168:+} أسبوع")
            row.append(_btn(label, f"bd:selshift:{hours}"))
            if len(row) == 3:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        rows.append([_btn(_t(B, lang, "عدد ساعات أكتبه بنفسي",
                             "Type hours"), "bd:selshift:custom")])
        rows.append(_back_row(B, lang, "bd:filter"))
        await _show(B, update, context,
                    _t(B, lang, "إزاحة المطابق", "Shift matching"),
                    _t(B, lang,
                       f"كم ساعة أزيح {len(posts)} منشور؟ الفواصل "
                       "بينها تبقى كما هي.",
                       f"Shift {len(posts)} posts by how many "
                       "hours? Gaps stay as they are."), rows)
        return
    if action == "redist":
        context.user_data["bd_sel_ids"] = [p["id"] for p in posts]
        rows = [[_btn(_t(B, lang, f"كل {d} أيام",
                         f"Every {d} days"),
                      f"bd:selredist:{d}") for d in (1, 2, 3, 7)],
                [_btn(_t(B, lang, "مدة أكتبها بنفسي",
                         "Type the interval"),
                      "bd:selredist:custom")],
                _back_row(B, lang, "bd:filter")]
        await _show(B, update, context,
                    _t(B, lang, "إعادة توزيع المطابق",
                       "Redistribute matching"),
                    _t(B, lang,
                       f"أعيد توزيع {len(posts)} منشور مطابق "
                       "للشرط فقط. كل كم يوم؟",
                       f"Redistribute {len(posts)} matching "
                       "posts only. Every how many days?"), rows)
        return
    await _sel_preview(B, update, context, action, posts)


async def sel_execute(B, update, context, token):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    sel = context.user_data.get("bd_sel")
    # One-shot: the token is consumed before anything runs, so a
    # double tap or an old button can never execute twice.
    context.user_data.pop("bd_sel", None)
    if not isinstance(sel, dict) or sel.get("token") != token:
        await show_sched(B, update, context, notice=_t(
            B, lang, "هذا الزر قديم أو نُفذ من قبل، فما نفذت شيئًا.",
            "That button is old or already used; nothing ran."))
        return
    ids = {str(i) for i in (sel.get("ids") or [])}
    action = sel.get("action")
    posts = _allowed_posts(
        B, uid,
        [p for p in B.pending_posts(uid) if p["id"] in ids], action)
    posts, skipped = _fresh_pending(B, posts)
    if not posts:
        await show_sched(B, update, context, notice=_t(
            B, lang, "المنشورات المختارة لم تعد مجدولة.",
            "The chosen posts are no longer scheduled."))
        return
    if action == "delete":
        if len(posts) >= 5 and not sel.get("second"):
            sel["second"] = True
            context.user_data["bd_sel"] = sel
            rows = [[_btn(_t(B, lang, "نعم، احذفها كلها",
                             "Yes, delete them all"),
                          f"bd:seldo:{token}"),
                     _btn(_t(B, lang, "إلغاء", "Cancel"), "bd:filter")],
                    _back_row(B, lang, "bd:sched")]
            await _show(B, update, context,
                        _t(B, lang, "تأكيد ثانٍ", "Second confirmation"),
                        _t(B, lang,
                           f"راح تحذف {len(posts)} منشور مجدول. "
                           "تبقى في سلة المحذوفات 7 أيام.",
                           f"You are deleting {len(posts)} scheduled "
                           "posts. Trash keeps them 7 days."), rows)
            return
        done, raced = await _trash_conditional(B, posts, uid)
        skipped += raced
        if skipped:
            notice_extra = _t(
                B, lang,
                f" وتخطيت {skipped} تغيرت أو نُشرت بعد المعاينة.",
                f" Skipped {skipped} changed/published since "
                "preview.")
        else:
            notice_extra = ""
        notice = _t(B, lang,
                    f"حذفت {done} منشور مجدول، تلقاها في "
                    "سلة المحذوفات 7 أيام.",
                    f"Deleted {done} scheduled posts; Trash "
                    "keeps them 7 days.")
    elif action == "shift":
        hours = sel.get("hours")
        hours = hours if isinstance(hours, int) \
            and not isinstance(hours, bool) else 0
        hours = max(-24 * 365, min(24 * 365, hours))
        _now = datetime.now(timezone.utc)
        if any((core.parse_iso(p.get("scheduled_at")) or _now)
               + timedelta(hours=hours) <= _now for p in posts):
            await show_sched(B, update, context, notice=_t(
                B, lang,
                "الإزاحة توصل منشورًا للماضي فينشر فورًا، فما "
                "نفذتها. اختر إزاحة أصغر.",
                "That shift lands a post in the past; nothing "
                "ran. Pick a smaller shift."))
            return
        def _shift(doc):
            when = core.parse_iso(doc.get("scheduled_at"))
            if not when or when + timedelta(hours=hours) <= \
                    datetime.now(timezone.utc):
                return None
            return {**doc, "status": "pending",
                    "next_retry_at": None,
                    "scheduled_at": core.iso(
                        when + timedelta(hours=hours))}
        written, raced = await _conditional_posts(B, posts, _shift)
        skipped += raced
        notice = _t(B, lang,
                    f"أزحت {len(written)} منشور {hours:+} ساعة مع "
                    "حفظ الفواصل.",
                    f"Shifted {len(written)} posts {hours:+} hours, "
                    "gaps kept.")
    elif action == "publish":
        now = datetime.now(timezone.utc)
        written, raced = await _conditional_posts(
            B, posts,
            lambda doc: {**doc, "status": "pending",
                         "next_retry_at": None,
                         "scheduled_at": core.iso(now)})
        skipped += raced
        done = 0
        for post in written:
            if await B.publish_post(context.application, post):
                done += 1
        notice = _t(B, lang, f"نشرت {done} من {len(posts)} منشور الآن.",
                    f"Published {done} of {len(posts)} now.")
    elif action == "redist":
        days = sel.get("days") or 1
        days = max(1, min(365, int(days)))
        hour = sel.get("hour")
        hour = hour if isinstance(hour, int) and 0 <= hour <= 23 else 20
        tz = core.tz(B.user_timezone(uid))
        first = core.parse_iso(posts[0].get("scheduled_at")) \
            or datetime.now(timezone.utc)
        start = first.astimezone(tz).replace(
            hour=hour, minute=0, second=0, microsecond=0)
        if start <= datetime.now(timezone.utc).astimezone(tz):
            start += timedelta(days=1)
        slots = {str(post["id"]): core.iso(
            (start + timedelta(days=i * days)).astimezone(
                timezone.utc))
            for i, post in enumerate(posts)}
        written, raced = await _conditional_posts(
            B, posts,
            lambda doc: {**doc, "status": "pending",
                         "next_retry_at": None,
                         "scheduled_at": slots[str(doc["id"])]})
        skipped += raced
        notice = _t(B, lang,
                    f"أعدت توزيع {len(written)} منشور، واحد كل "
                    f"{days} أيام الساعة {hour}:00.",
                    f"Redistributed {len(written)} posts, one every "
                    f"{days} days at {hour}:00.")
    else:
        notice = ""
    if skipped and action != "delete":
        notice += _t(B, lang,
                     f" وتخطيت {skipped} تغيرت أو نُشرت بعد "
                     "المعاينة.",
                     f" Skipped {skipped} changed/published "
                     "since preview.")
    if action == "delete":
        notice += notice_extra
    await show_sched(B, update, context, notice=notice)


async def show_shift(B, update, context):
    _clear_stale_input(context)
    lang = _lang(B, update.effective_user.id)
    rows = [
        [_btn(_t(B, lang, "كل المجدولة", "All scheduled"),
              "bd:shiftall:all"),
         _btn(_t(B, lang, "منشورات اليوم", "Today's posts"),
              "bd:shiftall:today")],
        [_btn(_t(B, lang, "منشورات بكرة", "Tomorrow's posts"),
              "bd:shiftall:tomorrow"),
         _btn(_t(B, lang, "منشورات هذا الأسبوع", "This week's posts"),
              "bd:shiftall:week")],
        _back_row(B, lang, "bd:sched"),
    ]
    await _show(B, update, context,
                _t(B, lang, "إزاحة يوم أو أسبوع", "Shift a day or week"),
                _t(B, lang, "أي منشورات أزيح؟ الفواصل تبقى كما هي.",
                   "Which posts? Gaps stay as they are."), rows)


async def show_redist(B, update, context):
    _clear_stale_input(context)
    uid = update.effective_user.id
    lang = _lang(B, uid)
    matched = _allowed_posts(
        B, uid, filter_posts(B, uid, _filter_criteria(context)),
        "redist")
    rows = [
        [_btn(_t(B, lang, "كل المجدولة", "All scheduled"),
              "bd:redistscope:all")],
        [_btn(_t(B, lang,
                 f"المطابق لشرط التصفية الحالي ({len(matched)})",
                 f"Matching the current filter ({len(matched)})"),
              "bd:redistscope:filter")],
        [_btn(_t(B, lang, "تعديل شرط التصفية أولًا",
                 "Edit the filter first"), "bd:filter")],
        _back_row(B, lang, "bd:sched"),
    ]
    await _show(B, update, context,
                _t(B, lang, "إعادة توزيع كل مدة", "Redistribute"),
                _t(B, lang,
                   "أعيد توزيع أي منشورات؟ بشرط التصفية تقدر "
                   "تختار قناة أو نوعًا أو يومًا أو كلمة، وغير "
                   "المطابق لا يتحرك.",
                   "Redistribute which posts? The filter can "
                   "pick a channel, type, day or word; "
                   "non-matching posts do not move."), rows)


async def show_redist_days(B, update, context):
    lang = _lang(B, update.effective_user.id)
    rows, row = [], []
    for days in (1, 2, 3, 7):
        row.append(_btn(_t(B, lang, f"كل {days} أيام",
                           f"Every {days} days"),
                        f"bd:redist:{days}"))
    rows.append(row)
    rows.append([_btn(_t(B, lang, "مدة أكتبها بنفسي",
                         "Type the interval"),
                      "bd:redist:custom")])
    rows.append(_back_row(B, lang, "bd:redist"))
    await _show(B, update, context,
                _t(B, lang, "إعادة توزيع كل مدة", "Redistribute"),
                _t(B, lang,
                   "واحد كل كم يوم، بدءًا من أول منشور في "
                   "النطاق المختار؟ ثم اختر الساعة.",
                   "One every how many days, from the first "
                   "post in the chosen scope?"), rows)


# ------------------------------------------- compound steps builder
_CMP_TYPES = [("delete", "حذف منشور مجدول", "Delete a scheduled post"),
              ("shift", "إزاحة منشور مجدول", "Shift a scheduled post"),
              ("publish", "نشر منشور مجدول الآن", "Publish a post now"),
              ("caption", "تعديل وصف منشور", "Edit a post caption"),
              ("schedule", "جدولة منشور جديد", "Schedule a new post"),
              ("pause", "إيقاف نشر قناة مدة", "Pause a channel"),
              ("resume", "استئناف نشر قناة", "Resume a channel")]


def _cmp(context):
    raw = context.user_data.get("bd_comp")
    if not isinstance(raw, dict):
        raw = {"steps": [], "draft": {}}
        context.user_data["bd_comp"] = raw
    if not isinstance(raw.get("steps"), list):
        raw["steps"] = []
    raw["steps"] = [step for step in raw["steps"]
                    if isinstance(step, dict)]
    if not isinstance(raw.get("draft"), dict):
        raw["draft"] = {}
    return raw


def _step_label(B, lang, step):
    if not isinstance(step, dict):
        step = {}
    kind = step.get("kind")
    name = next((_t(B, lang, ar, en) for k, ar, en in _CMP_TYPES
                 if k == kind), str(kind))
    detail = _clean(step.get("label"), 200) or _clean(
        step.get("channel_title"), 200)
    extra = ""
    if kind == "shift":
        extra = f" {_safe_int(step.get('hours')) or 0:+} ساعة"
    if kind == "pause":
        extra = f" {_safe_int(step.get('days')) or 0} أيام"
    if kind == "schedule":
        text = _clean(step.get("text"), 60)
        when = _clean(step.get("when"), 60) or "بكرة 8 مساءً"
        extra = (f" • {text}" if text else "") + f" • الموعد: {when}"
    return f"{name}: {detail}{extra}".strip()


async def show_compound(B, update, context, notice=""):
    _clear_stale_input(context)
    lang = _lang(B, update.effective_user.id)
    comp = _cmp(context)
    steps = comp["steps"][:MAX_STEPS]
    lines = [_t(B, lang,
                "أضف خطوة خطوة بالأزرار، ثم عاين الكل وأكد مرة "
                "واحدة. التنفيذ بالترتيب، وأقول لك نتيجة كل خطوة.",
                "Add steps by buttons, preview all, confirm once. "
                "Steps run in order with a per-step report.")]
    if steps:
        lines += ["", _t(B, lang, "الخطوات:", "Steps:")]
        lines += [f"{i}. {_step_label(B, lang, s)}"
                  for i, s in enumerate(steps, 1)]
    else:
        lines += ["", _t(B, lang, "لا خطوات بعد.", "No steps yet.")]
    rows = []
    if len(steps) < MAX_STEPS:
        rows.append([_btn(_t(B, lang, "إضافة خطوة", "Add a step"),
                          "bd:cmpadd")])
    if steps:
        rows.append([_btn(_t(B, lang, "معاينة وتأكيد الكل",
                             "Preview and confirm all"),
                          "bd:cmppreview"),
                     _btn(_t(B, lang, "حذف آخر خطوة",
                             "Remove last step"), "bd:cmppop")])
        rows.append([_btn(_t(B, lang, "تصفير الخطوات", "Clear steps"),
                          "bd:cmpclear")])
    rows.append(_back_row(B, lang, "bd:home"))
    body = "\n".join(lines)
    if notice:
        body = notice + "\n\n" + body
    await _show(B, update, context,
                _t(B, lang, "منشئ خطوات مركبة", "Compound steps"),
                body, rows)


async def compound_add(B, update, context):
    lang = _lang(B, update.effective_user.id)
    rows = [[_btn(_t(B, lang, ar, en), f"bd:cmptype:{kind}")]
            for kind, ar, en in _CMP_TYPES]
    rows.append(_back_row(B, lang, "bd:compound"))
    await _show(B, update, context,
                _t(B, lang, "إضافة خطوة", "Add a step"),
                _t(B, lang, "ما نوع الخطوة؟", "Step type?"), rows)


async def compound_type(B, update, context, kind):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    comp = _cmp(context)
    draft = comp.get("draft") or {}
    if draft.get("kind") != kind:
        draft = {"kind": kind}
        comp["draft"] = draft
        context.user_data["bd_comp"] = comp
    query = _clean(draft.get("query"), 100)
    page_no = draft.get("page") if isinstance(
        draft.get("page"), int) else 0
    rows = []
    if kind in ("delete", "shift", "publish", "caption"):
        posts = B.pending_posts(uid)
        if not posts:
            await show_compound(B, update, context, notice=_t(
                B, lang, "ما عندك منشورات مجدولة.",
                "No scheduled posts."))
            return
        shown = [post for post in posts if _matches(
            query, _post_text(post), post.get("channel_title"),
            _post_kind(post))]
        page_items, page, pages = _paginate(shown, page_no)
        for post in page_items:
            rows.append([_btn(
                (_post_text(post)[:40] or _post_kind(post))
                + " • " + str(post.get("channel_title") or ""),
                f"bd:cmppost:{post['id']}")])
        body = _t(B, lang, "اختر المنشور:", "Pick the post:")
        if not shown:
            body += "\n" + _t(B, lang,
                              "ما لقيت منشورًا بهذا البحث.",
                              "No post matches that search.")
        if len(posts) > PAGE_SIZE:
            rows.append([_btn(_t(B, lang, "بحث في المنشورات",
                                 "Search posts"), "bd:cmpsearch")])
            rows += _page_nav(B, lang, page, pages,
                              f"bd:cmppage:{kind}")
            body += _t(B, lang,
                       f"\nصفحة {page + 1} من {pages} "
                       f"({len(shown)} منشور)",
                       f"\nPage {page + 1} of {pages}")
    elif kind in ("pause", "resume", "schedule"):
        channels = _own_channels(B, uid)
        shown = [ch for ch in channels if _matches(
            query, ch.get("title"), ch.get("username"),
            ch.get("chat_id"))]
        page_items, page, pages = _paginate(shown, page_no)
        for ch in page_items:
            rows.append([_btn(_channel_label(ch, channels),
                              f"bd:cmpchan:{ch['id']}")])
        body = _t(B, lang, "اختر القناة:", "Pick the channel:")
        if not shown:
            body += "\n" + _t(B, lang, "ما لقيت قناة بهذا البحث.",
                              "No channel matches that search.")
        if len(channels) > PAGE_SIZE:
            rows.append([_btn(_t(B, lang, "بحث عن قناة",
                                 "Search channels"),
                              "bd:cmpsearch")])
            rows += _page_nav(B, lang, page, pages,
                              f"bd:cmppage:{kind}")
            body += _t(B, lang,
                       f"\nصفحة {page + 1} من {pages} "
                       f"({len(shown)} قناة)",
                       f"\nPage {page + 1} of {pages}")
    else:
        await show_compound(B, update, context)
        return
    if query:
        rows.append([_btn(_t(B, lang, "إلغاء البحث",
                             "Clear search"), "bd:cmpclearq")])
    rows.append(_back_row(B, lang, "bd:cmpadd"))
    await _show(B, update, context,
                _t(B, lang, "إضافة خطوة", "Add a step"), body, rows)


async def _compound_text_prompt(B, update, context, purpose, ar, en):
    lang = _lang(B, update.effective_user.id)
    comp = _cmp(context)
    comp["draft"]["purpose"] = purpose
    context.user_data["bd_comp"] = comp
    context.user_data["bd"] = {"flow": "__compound_text"}
    context.user_data["state"] = "bd_input"
    await _show(B, update, context,
                _t(B, lang, "إضافة خطوة", "Add a step"),
                _t(B, lang, ar, en),
                [[_btn(_t(B, lang, "إلغاء", "Cancel"),
                       "bd:cancel:bd:compound")],
                 _back_row(B, lang, "bd:compound")])


async def compound_post(B, update, context, post_id):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    comp = _cmp(context)
    draft = comp["draft"]
    post = next((p for p in B.pending_posts(uid)
                 if p["id"] == post_id), None)
    if not post:
        await show_compound(B, update, context)
        return
    draft.pop("query", None)
    draft.pop("page", None)
    draft["post_id"] = post_id
    draft["label"] = (_post_text(post)[:60] or _post_kind(post)) \
        + " • " + str(post.get("channel_title") or "")
    context.user_data["bd_comp"] = comp
    kind = draft.get("kind")
    if kind == "shift":
        rows, row = [], []
        for hours in (-24, -12, -2, -1, 1, 2, 12, 24, 168):
            row.append(_btn(f"{hours:+} ساعة", f"bd:cmphours:{hours}"))
            if len(row) == 3:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        rows.append(_back_row(B, lang, "bd:cmpadd"))
        await _show(B, update, context,
                    _t(B, lang, "إزاحة منشور", "Shift a post"),
                    _t(B, lang, "كم ساعة؟", "How many hours?"), rows)
        return
    if kind == "caption":
        await _compound_text_prompt(
            B, update, context, "caption",
            "اكتب الوصف الجديد للمنشور:", "Type the new caption:")
        return
    await _compound_commit(B, update, context)


async def compound_chan(B, update, context, ch_id):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    comp = _cmp(context)
    draft = comp["draft"]
    ch = _channel_by_id(B, uid, ch_id)
    if not ch:
        await show_compound(B, update, context)
        return
    draft.pop("query", None)
    draft.pop("page", None)
    draft["channel_doc"] = ch["id"]
    draft["channel_title"] = ch.get("title") or ""
    draft["label"] = _channel_label(ch, _own_channels(B, uid))
    context.user_data["bd_comp"] = comp
    kind = draft.get("kind")
    if kind == "pause":
        rows = [[_btn(_t(B, lang, f"{d} أيام", f"{d} days"),
                      f"bd:cmpdays:{d}") for d in (1, 3, 7, 14)]]
        rows.append(_back_row(B, lang, "bd:cmpadd"))
        await _show(B, update, context,
                    _t(B, lang, "إيقاف نشر قناة", "Pause a channel"),
                    _t(B, lang, "كم يومًا؟", "How many days?"), rows)
        return
    if kind == "schedule":
        await _compound_text_prompt(
            B, update, context, "schedule_text",
            "اكتب نص المنشور الجديد:", "Type the new post text:")
        return
    await _compound_commit(B, update, context)


async def _compound_commit(B, update, context):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    comp = _cmp(context)
    draft = dict(comp.get("draft") or {})
    draft.pop("purpose", None)
    if draft.get("kind") == "schedule" \
            and not _clean(draft.get("text")):
        comp["draft"] = {}
        context.user_data["bd_comp"] = comp
        context.user_data.pop("bd", None)
        context.user_data.pop("state", None)
        await show_compound(B, update, context, notice=_t(
            B, lang, "نص المنشور فارغ، فما أضفت الخطوة.",
            "Empty post text; step not added."))
        return
    if draft.get("kind") == "shift":
        post = next((q for q in B.pending_posts(uid)
                     if q["id"] == draft.get("post_id")), None)
        when = core.parse_iso((post or {}).get("scheduled_at"))
        hours = draft.get("hours")
        hours = hours if isinstance(hours, int) \
            and not isinstance(hours, bool) else 0
        if when and when + timedelta(hours=hours) <= \
                datetime.now(timezone.utc):
            comp["draft"] = {}
            context.user_data["bd_comp"] = comp
            context.user_data.pop("bd", None)
            context.user_data.pop("state", None)
            await show_compound(B, update, context, notice=_t(
                B, lang,
                "الإزاحة توصل المنشور للماضي فينشر فورًا، "
                "فما أضفت الخطوة. اختر إزاحة أصغر.",
                "That shift lands in the past; step not added."))
            return
    if draft.get("kind") and len(comp["steps"]) < MAX_STEPS:
        comp["steps"].append(draft)
    comp["draft"] = {}
    context.user_data["bd_comp"] = comp
    context.user_data.pop("bd", None)
    context.user_data.pop("state", None)
    await show_compound(B, update, context)


async def compound_preview(B, update, context):
    lang = _lang(B, update.effective_user.id)
    comp = _cmp(context)
    steps = comp["steps"][:MAX_STEPS]
    if not steps:
        await show_compound(B, update, context)
        return
    token = secrets.token_hex(8)
    comp["token"] = token
    context.user_data["bd_comp"] = comp
    lines = [_t(B, lang, f"طلب مركب من {len(steps)} خطوات، "
                "تأكيد واحد:", f"{len(steps)} steps, one "
                "confirmation:"), ""]
    uid = update.effective_user.id
    for i, step in enumerate(steps, 1):
        line = f"{i}. {_step_label(B, lang, step)}"
        if step.get("kind") == "schedule":
            when = _preset_when(B, uid, step.get("when") or "")
            line += " (" + core.format_dt(
                when, B.user_timezone(uid)) + ")"
        elif step.get("kind") == "shift":
            post = next((q for q in B.pending_posts(uid)
                         if q["id"] == step.get("post_id")), None)
            base = core.parse_iso((post or {}).get("scheduled_at"))
            hours = step.get("hours")
            hours = hours if isinstance(hours, int) \
                and not isinstance(hours, bool) else 0
            if base:
                line += " (" + _t(B, lang, "الموعد الجديد: ",
                                  "new time: ") + core.format_dt(
                    base + timedelta(hours=hours),
                    B.user_timezone(uid)) + ")"
        lines.append(line)
    lines += ["", _t(B, lang, "ما نفذت شيئًا بعد.",
                     "Nothing has run yet.")]
    rows = [[_btn(_t(B, lang, "تأكيد تنفيذ الكل", "Confirm all"),
                  f"bd:cmpdo:{token}"),
             _btn(_t(B, lang, "إلغاء", "Cancel"), "bd:compound")],
            _back_row(B, lang, "bd:compound")]
    await _show(B, update, context,
                _t(B, lang, "معاينة الخطوات", "Steps preview"),
                "\n".join(lines), rows)


async def compound_execute(B, update, context, token):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    comp = _cmp(context)
    # One-shot token consumed before running: no double execution.
    if comp.get("token") != token:
        await show_compound(B, update, context, notice=_t(
            B, lang, "هذا الزر قديم أو نُفذ من قبل.",
            "That button is old or already used."))
        return
    steps = comp["steps"][:MAX_STEPS]
    context.user_data.pop("bd_comp", None)
    results = []
    for i, step in enumerate(steps, 1):
        label = _step_label(B, lang, step)
        try:
            ok, note = await _compound_step(B, update, context, step)
        except Exception:
            ok, note = False, _t(B, lang, "تعذر التنفيذ",
                                 "could not run")
        mark = _t(B, lang, "تم", "done") if ok else \
            _t(B, lang, "لم يتم", "not done")
        results.append(f"{i}. {label} — {mark}"
                       + (f" ({note})" if note else ""))
    await show_compound(B, update, context, notice="\n".join(results))


async def _compound_step(B, update, context, step):
    uid = update.effective_user.id
    kind = step.get("kind")
    if kind in ("delete", "shift", "publish", "caption"):
        post = next((p for p in B.pending_posts(uid)
                     if p["id"] == step.get("post_id")), None)
        if not post:
            return False, "المنشور لم يعد مجدولًا"
        if not _can_post_action(B, uid, post, kind):
            return False, "رتبتك لا تسمح بهذا الإجراء"
        fresh, _sk = _fresh_pending(B, [post])
        if not fresh:
            return False, "المنشور تغير أو نُشر"
        post = fresh[0]
        if kind == "delete":
            done, _raced = await _trash_conditional(B, [post], uid)
            if not done:
                return False, "المنشور تغير أو نُشر"
            return True, "في سلة المحذوفات 7 أيام"
        if kind == "shift":
            hours = step.get("hours")
            hours = hours if isinstance(hours, int) \
                and not isinstance(hours, bool) else 0
            hours = max(-8760, min(8760, hours))
            when = core.parse_iso(post.get("scheduled_at"))
            if not when:
                return False, ""
            if when + timedelta(hours=hours) <= \
                    datetime.now(timezone.utc):
                return False, ("الإزاحة توصل المنشور للماضي، "
                               "فما نفذتها")
            def _shift(doc):
                base = core.parse_iso(doc.get("scheduled_at"))
                if not base or base + timedelta(hours=hours) <= \
                        datetime.now(timezone.utc):
                    return None
                return {**doc, "status": "pending",
                        "next_retry_at": None,
                        "scheduled_at": core.iso(
                            base + timedelta(hours=hours))}
            written, _raced = await _conditional_posts(
                B, [post], _shift)
            if not written:
                return False, "المنشور تغير أو نُشر"
            return True, ""
        if kind == "publish":
            now = datetime.now(timezone.utc)
            written, _raced = await _conditional_posts(
                B, [post],
                lambda doc: {**doc, "status": "pending",
                             "next_retry_at": None,
                             "scheduled_at": core.iso(now)})
            if not written:
                return False, "المنشور تغير أو نُشر"
            return bool(await B.publish_post(
                context.application, written[0])), ""
        if kind == "caption":
            text = _clean(step.get("caption"), 3500)
            def _caption(doc):
                content = dict(doc.get("content") or {})
                if content.get("type") == "text":
                    content["text"] = text
                    caption = ""
                else:
                    caption = text[:1024]
                return {**doc, "content": content,
                        "caption": caption,
                        "content_hash": core.content_hash(
                            content.get("type", ""),
                            content.get("file_unique_id", ""),
                            content.get("text", ""), caption)}
            written, _raced = await _conditional_posts(
                B, [post], _caption)
            if not written:
                return False, "المنشور تغير أو نُشر"
            return True, ""
    if kind in ("pause", "resume", "schedule"):
        ch = _channel_by_id(B, uid, step.get("channel_doc"))
        if not ch:
            return False, "القناة غير موجودة عندك"
        _perm = {"pause": "manage_channels",
                 "resume": "manage_channels",
                 "schedule": "schedule_post"}[kind]
        if not jabal_actions.channel_can(
                B.bot_module(), ch, uid, _perm):
            return False, "رتبتك لا تسمح بهذا الإجراء"
        if kind == "pause":
            days = step.get("days")
            days = days if isinstance(days, int) else 7
            ch["paused"] = True
            ch["paused_until"] = core.iso(
                datetime.now(timezone.utc)
                + timedelta(days=max(1, min(365, days))))
            B.store.put("channels", ch["id"], ch)
            return True, ""
        if kind == "resume":
            if ch.get("emergency_stopped") \
                    and B.user_role(uid) != "owner":
                return False, "إيقاف طارئ من المالك، لا يستأنف هنا"
            ch["paused"] = False
            ch.pop("paused_until", None)
            ch.pop("emergency_stopped", None)
            B.store.put("channels", ch["id"], ch)
            return True, ""
        if kind == "schedule":
            if not _clean(step.get("text")):
                return False, "نص المنشور فارغ، فما جدولت شيئًا"
            if ch.get("paused") or B.channel_frozen(ch):
                return False, "القناة موقوفة أو مجمدة"
            if await B.limit_hit(update, context, "posts", adding=1):
                return False, "بلغت سعة المجدولة"
            when = _preset_when(B, uid, step.get("when") or "")
            post = B.make_post(
                ch, {"type": "text",
                     "text": _clean(step.get("text"))}, when,
                created_by=uid)
            B.store.put("posts", post["id"], post)
            return True, core.format_dt(when, B.user_timezone(uid))
    return False, ""


def _preset_when(B, uid, label):
    tz = core.tz(B.user_timezone(uid))
    now = core.now_tz(B.user_timezone(uid))
    today8 = now.replace(hour=20, minute=0, second=0, microsecond=0)
    mapping = {
        "الآن": now,
        "بعد ساعة": now + timedelta(hours=1),
        "اليوم 8 مساءً": today8 if today8 > now
        else today8 + timedelta(days=1),
        "بكرة 9 صباحًا": (now + timedelta(days=1)).replace(
            hour=9, minute=0, second=0, microsecond=0),
        "بكرة 8 مساءً": today8 + timedelta(days=1),
        "بعد 3 أيام 8 مساءً": today8 + timedelta(days=3),
        "الأسبوع القادم 8 مساءً": today8 + timedelta(days=7),
    }
    when = mapping.get(label) or (today8 + timedelta(days=1))
    return when.astimezone(timezone.utc)


# --------------------------------- one post, several channels
def _multi(context):
    raw = context.user_data.get("bd_multi")
    if not isinstance(raw, dict):
        raw = {"text": "", "channels": [], "variants": {},
               "index": 0}
        context.user_data["bd_multi"] = raw
    return raw


async def show_multi(B, update, context, notice=""):
    _clear_stale_input(context)
    uid = update.effective_user.id
    lang = _lang(B, uid)
    multi = _multi(context)
    rows = []
    if not multi.get("text") and not multi.get("mode"):
        rows.append([_btn(_t(B, lang, "منشور نصي لعدة قنوات",
                             "Text post to several channels"),
                          "bd:multitext")])
        rows.append([_btn(_t(B, lang,
                             "وسائط واحدة لعدة قنوات بوصف ووقت مختلفين",
                             "One media to several channels"),
                          "bd:multimedia")])
        body = _t(B, lang,
                  "منشور واحد لعدة قنوات، ولكل قناة نص أو وصف "
                  "ووقت مختلفان إن أردت، والوقت يقبل كتابة حرة "
                  "لكل قناة. ابدأ بالنص الأساسي أو الوسائط.",
                  "One post to several channels, each with its "
                  "own text/caption and time; times can be typed "
                  "freely per channel.")
    elif not multi.get("text"):
        rows.append([_btn(_t(B, lang, "اكتب الوصف الأساسي",
                             "Type the base caption"),
                          "bd:multitext")])
        body = _t(B, lang,
                  "وسائط واحدة ترسلها بعد اختيار القنوات "
                  "والأوصاف والأوقات، ثم تظهر معاينة الوسائط "
                  "والتكلفة قبل النشر. ابدأ بالوصف الأساسي.",
                  "One media item, sent after picking channels, "
                  "captions and times; media preview and cost "
                  "show before publishing.")
    else:
        selected = set(multi.get("channels") or [])
        channels = _own_channels(B, uid)
        query = _clean(multi.get("query"), 100)
        shown = [ch for ch in channels if _matches(
            query, ch.get("title"), ch.get("username"),
            ch.get("chat_id"))]
        page_items, page, pages = _paginate(
            shown, multi.get("page") if isinstance(
                multi.get("page"), int) else 0)
        for ch in page_items:
            mark = "[x] " if ch["id"] in selected else "[ ] "
            rows.append([_btn(mark + _channel_label(ch, channels),
                              f"bd:multichan:{ch['id']}")])
        body = _t(B, lang,
                  f"النص: {multi['text'][:120]}\n\nاختر القنوات "
                  f"({len(selected)} مختارة)، ثم أكمل لكل قناة "
                  "نصها ووقتها.",
                  f"Text: {multi['text'][:120]}\n\nPick channels "
                  f"({len(selected)} chosen).")
        if len(channels) > PAGE_SIZE:
            rows.append([_btn(_t(B, lang, "بحث عن قناة",
                                 "Search channels"),
                              "bd:multisearch")])
            rows += _page_nav(B, lang, page, pages, "bd:multipage")
            body += _t(B, lang,
                       f"\nصفحة {page + 1} من {pages} "
                       f"({len(shown)} قناة)",
                       f"\nPage {page + 1} of {pages}")
        if query:
            rows.append([_btn(_t(B, lang, "إلغاء البحث",
                                 "Clear search"),
                              "bd:multiclearq")])
        if selected:
            rows.append([_btn(_t(B, lang, "إكمال لكل قناة",
                                 "Continue per channel"),
                              "bd:multinext")])
        rows.append([_btn(_t(B, lang, "تغيير النص", "Change text"),
                          "bd:multitext")])
    rows.append(_back_row(B, lang, "bd:publish"))
    if notice:
        body = notice + "\n\n" + body
    await _show(B, update, context,
                _t(B, lang, "منشور لعدة قنوات بوصف ووقت مختلفين",
                   "One post, several channels"), body, rows)


async def multi_variant_ask(B, update, context):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    multi = _multi(context)
    channels = multi.get("channels") or []
    index = multi.get("index") or 0
    if index >= len(channels):
        await multi_preview(B, update, context)
        return
    ch = _channel_by_id(B, uid, channels[index])
    if not ch:
        multi["index"] = index + 1
        context.user_data["bd_multi"] = multi
        await multi_variant_ask(B, update, context)
        return
    rows = [
        [_btn(_t(B, lang, "نفس النص الأساسي", "Same base text"),
              "bd:multisame")],
        [_btn(_t(B, lang, "نص مختلف لهذه القناة",
                 "Different text for this channel"),
              "bd:multidiff")],
        _back_row(B, lang, "bd:multi"),
    ]
    await _show(B, update, context,
                _t(B, lang, "منشور لعدة قنوات", "Several channels"),
                _t(B, lang,
                   f"قناة {index + 1} من {len(channels)}: "
                   f"{_channel_label(ch, _own_channels(B, uid))}"
                   "\nنصها أو وصفها؟",
                   f"Channel {index + 1} of {len(channels)}: "
                   f"{_channel_label(ch, _own_channels(B, uid))}"
                   "\nIts text or caption?"), rows)


async def multi_time_ask(B, update, context):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    multi = _multi(context)
    channels = multi.get("channels") or []
    index = multi.get("index") or 0
    ch = _channel_by_id(B, uid, channels[index]) \
        if index < len(channels) else None
    rows, row = [], []
    for value, ar, en in _TIME_PRESETS:
        row.append(_btn(_t(B, lang, ar, en), f"bd:multitime:{value}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([_btn(_t(B, lang, "وقت أكتبه بنفسي لهذه القناة",
                         "Type a time for this channel"),
                      "bd:multitimecustom")])
    rows.append(_back_row(B, lang, "bd:multi"))
    await _show(B, update, context,
                _t(B, lang, "منشور لعدة قنوات", "Several channels"),
                _t(B, lang,
                   "متى ينشر في "
                   f"{_channel_label(ch, _own_channels(B, uid)) if ch else ''}؟",
                   "When in "
                   f"{_channel_label(ch, _own_channels(B, uid)) if ch else ''}?"),
                rows)


async def multi_preview(B, update, context):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    multi = _multi(context)
    token = secrets.token_hex(8)
    multi["token"] = token
    context.user_data["bd_multi"] = multi
    lines = [_t(B, lang, "معاينة النشر لعدة قنوات:",
                "Several-channel preview:"), ""]
    if multi.get("mode") == "media":
        lines.append(_t(B, lang,
                        "وسائط واحدة ترسلها بعد التأكيد، ثم "
                        "معاينة الوسائط وتكلفتها قبل النشر.",
                        "One media item, sent after confirming; "
                        "media preview and cost come next."))
    for ch_id in multi.get("channels") or []:
        ch = _channel_by_id(B, uid, ch_id)
        variant = (multi.get("variants") or {}).get(ch_id) or {}
        when_label = variant.get("when") or "بكرة 8 مساءً"
        if variant.get("when_iso"):
            when_label = core.format_dt(
                variant["when_iso"], B.user_timezone(uid))
        lines.append(
            f"- {_channel_label(ch, _own_channels(B, uid)) if ch else ch_id}: "
            f"{when_label} • "
            f"{(variant.get('text') or multi['text'])[:60]}")
    lines += ["", _t(B, lang, "ما نشرت شيئًا بعد.",
                     "Nothing published yet.")]
    rows = [[_btn(_t(B, lang, "تأكيد الجدولة", "Confirm scheduling"),
                  f"bd:multido:{token}"),
             _btn(_t(B, lang, "إلغاء", "Cancel"), "bd:multi")],
            _back_row(B, lang, "bd:publish")]
    await _show(B, update, context,
                _t(B, lang, "معاينة", "Preview"),
                "\n".join(lines), rows)


async def multi_execute(B, update, context, token):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    multi = _multi(context)
    if multi.get("token") != token:
        await show_multi(B, update, context, notice=_t(
            B, lang, "هذا الزر قديم أو نُفذ من قبل.",
            "That button is old or already used."))
        return
    _wanted = [_channel_by_id(B, uid, i)
               for i in multi.get("channels") or []]
    channels = [c for c in _wanted
                if c and not c.get("paused")
                and not B.channel_frozen(c)
                and jabal_actions.channel_can(
                    B.bot_module(), c, uid, "schedule_post")]
    skipped_names = [str(c.get("title") or c.get("id"))
                     for c in _wanted if c and c not in channels]
    if not channels:
        await show_multi(B, update, context, notice=_t(
            B, lang, "القنوات المختارة غير متاحة للجدولة الآن.",
            "Chosen channels are not available for scheduling."))
        return
    if multi.get("mode") == "media":
        # Hand the exact per-channel plan to the existing media
        # path (ai_photo_wait + bd_media_request): caption cost,
        # preview, confirmation, permissions and refunds stay
        # that path's, never a parallel weaker one.  The token is
        # consumed first so an old confirm cannot re-arm it.
        multi.pop("token", None)
        context.user_data.pop("bd_multi", None)
        parts = []
        for ch in channels:
            variant = (multi.get("variants") or {}).get(
                ch["id"]) or {}
            when_label = variant.get("when") or "بكرة 8 مساءً"
            if variant.get("when_iso"):
                when_label = core.format_dt(
                    variant["when_iso"], B.user_timezone(uid))
            caption = _clean(variant.get("text")
                             or multi.get("text"), 1024)
            parts.append(
                f"في قناة «{_quote(_channel_ref(B, uid, ch))}» "
                f"{when_label} بالوصف التالي حرفيًا: "
                f"«{_quote(caption)}»")
        context.user_data["state"] = "ai_photo_wait"
        context.user_data["bd_media_request"] = (
            "انشر الوسائط نفسها " + "، و".join(parts)
            + ". لا تغير الأوصاف ولا الأوقات ولا القنوات.")
        await _show(B, update, context,
                    _t(B, lang, "وسائط لعدة قنوات",
                       "Media to several channels"),
                    _t(B, lang,
                       "تمام. أرسل الصورة أو الفيديو أو الصوت أو "
                       "الملف الآن، وأعرض التكلفة والمعاينة قبل "
                       "النشر في القنوات المختارة بأوصافها "
                       "وأوقاتها."
                       + (f" وتخطيت غير المتاحة: "
                          f"{', '.join(skipped_names)}."
                          if skipped_names else ""),
                       "Now send the media; cost and preview "
                       "show before publishing."),
                    [_back_row(B, lang, "bd:publish")])
        return
    if await B.limit_hit(update, context, "posts",
                         adding=len(channels)):
        multi.pop("token", None)
        context.user_data["bd_multi"] = multi
        return
    context.user_data.pop("bd_multi", None)
    posts = []
    for ch in channels:
        variant = (multi.get("variants") or {}).get(ch["id"]) or {}
        when = core.parse_iso(variant.get("when_iso")) or \
            _preset_when(B, uid, variant.get("when") or "")
        posts.append(B.make_post(
            ch, {"type": "text",
                 "text": _clean(variant.get("text")
                                or multi.get("text"))},
            when, created_by=uid))
    await B.store.aput_many("posts", posts)
    now = datetime.now(timezone.utc)
    published = 0
    for post in posts:
        when = core.parse_iso(post.get("scheduled_at"))
        if when and when <= now + timedelta(seconds=30):
            if await B.publish_post(context.application, post):
                published += 1
    await show_publish(B, update, context)
    await B.render(update, context, _t(
        B, lang,
        f"جدولت {len(posts)} نسخ في {len(channels)} قنوات"
        + (f"، ونشرت {published} الآن." if published else ".")
        + (f" وتخطيت غير المتاحة: {', '.join(skipped_names)}."
           if skipped_names else ""),
        f"Scheduled {len(posts)} copies in {len(channels)} "
        "channels."), reply_markup=InlineKeyboardMarkup(
            [_back_row(B, lang, "bd:publish")]))


# ------------------------------------------- advanced recurrence
def _recur(context):
    raw = context.user_data.get("bd_recur")
    if not isinstance(raw, dict):
        raw = {"text": "", "channel": "", "mode": "",
               "weekdays": [], "times": [], "count": 0,
               "jitter": 0, "interval": 0, "unit": "minutes"}
        context.user_data["bd_recur"] = raw
    return raw


_WEEKDAYS = [(5, "السبت", "Saturday"), (6, "الأحد", "Sunday"),
             (0, "الاثنين", "Monday"), (1, "الثلاثاء", "Tuesday"),
             (2, "الأربعاء", "Wednesday"), (3, "الخميس", "Thursday"),
             (4, "الجمعة", "Friday")]


async def show_recur(B, update, context, notice=""):
    _clear_stale_input(context)
    uid = update.effective_user.id
    lang = _lang(B, uid)
    recur = _recur(context)
    rows = []
    if not recur.get("text"):
        rows.append([_btn(_t(B, lang, "اكتب نص المنشور",
                             "Type the post text"), "bd:recurtext")])
        body = _t(B, lang,
                  "تكرار بأيام أسبوع مختارة وعدة أوقات يوميًا وعدد "
                  "مرات ودقيقة عشوائية، أو فاصل بالثواني والدقائق.",
                  "Recurrence on chosen weekdays, several times a "
                  "day, a count, a random minute, or an interval "
                  "in seconds/minutes.")
    elif not recur.get("channel"):
        channels = _own_channels(B, uid)
        page_items, page, pages = _paginate(
            channels, _page_of(context, "recur"))
        for ch in page_items:
            rows.append([_btn(_channel_label(ch, channels),
                              f"bd:recurchan:{ch['id']}")])
        rows += _page_nav(B, lang, page, pages, "bd:pg:recur")
        body = _t(B, lang, "لأي قناة؟", "Which channel?")
    elif not recur.get("mode"):
        rows = [
            [_btn(_t(B, lang, "أيام وأوقات محددة",
                     "Weekdays and times"), "bd:recurmode:times")],
            [_btn(_t(B, lang, "فاصل بالدقائق أو الثواني",
                     "Interval in minutes/seconds"),
                  "bd:recurmode:interval")],
        ]
        body = _t(B, lang, "نوع التكرار؟", "Recurrence type?")
    elif recur["mode"] == "times" and not recur.get("times_done"):
        selected = set(recur.get("weekdays") or [])
        row = []
        for day, ar, en in _WEEKDAYS:
            mark = "[x] " if day in selected else "[ ] "
            row.append(_btn(mark + _t(B, lang, ar, en),
                            f"bd:recurday:{day}"))
            if len(row) == 3:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        times = set(recur.get("times") or [])
        row = []
        for hhmm in ("08:00", "12:00", "16:00", "20:00", "22:00"):
            mark = "[x] " if hhmm in times else "[ ] "
            row.append(_btn(mark + hhmm, f"bd:recurtime:{hhmm}"))
            if len(row) == 3:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        rows.append([_btn(_t(B, lang, "كل يوم", "Every day"),
                          "bd:recurday:all"),
                     _btn(_t(B, lang, "إكمال", "Continue"),
                          "bd:recurtimesdone")])
        body = _t(B, lang,
                  "اختر أيام الأسبوع (أو كل يوم) ووقتًا أو أكثر "
                  "في اليوم.",
                  "Pick weekdays (or every day) and one or more "
                  "times a day.")
    elif recur["mode"] == "interval" and not recur.get("interval"):
        rows = [[_btn(_t(B, lang, f"كل {n} دقائق", f"Every {n} min"),
                      f"bd:recurint:{n}:minutes")
                 for n in (5, 15, 30, 60)],
                [_btn(_t(B, lang, f"كل {n} ثانية", f"Every {n} sec"),
                      f"bd:recurint:{n}:seconds")
                 for n in (30, 45, 60, 90)],
                [_btn(_t(B, lang, "فاصل أكتبه بنفسي",
                         "Type an interval"), "bd:recurintcustom")]]
        body = _t(B, lang, "كل كم يتكرر؟ أقل فاصل 30 ثانية.",
                  "Repeat every? Minimum interval 30 seconds.")
    elif not recur.get("count_done"):
        rows = [[_btn(_t(B, lang, "بدون حد", "No limit"),
                      "bd:recurcount:0")]
                + [_btn(_t(B, lang, f"{n} مرات", f"{n} times"),
                        f"bd:recurcount:{n}") for n in (3, 5, 10, 30)]]
        body = _t(B, lang, "كم مرة يتكرر بعد أول نشر؟",
                  "How many repeats after the first?")
    elif not recur.get("jitter_done"):
        rows = [[_btn(_t(B, lang, "بدون عشوائية", "No randomness"),
                      "bd:recurjitter:0"),
                 _btn(_t(B, lang, "حتى 15 دقيقة", "Up to 15 min"),
                      "bd:recurjitter:15")],
                [_btn(_t(B, lang, "حتى 30 دقيقة", "Up to 30 min"),
                      "bd:recurjitter:30"),
                 _btn(_t(B, lang, "حتى 60 دقيقة", "Up to 60 min"),
                      "bd:recurjitter:60")]]
        body = _t(B, lang,
                  "دقيقة عشوائية ضمن نطاق بعد الوقت المحدد؟",
                  "A random minute within a range after the set "
                  "time?")
    else:
        await recur_preview(B, update, context)
        return
    rows.append(_back_row(B, lang, "bd:publish"))
    if notice:
        body = notice + "\n\n" + body
    await _show(B, update, context,
                _t(B, lang, "تكرار متقدم", "Advanced recurrence"),
                body, rows)


def recur_rule(recur):
    if not isinstance(recur, dict):
        recur = {}
    if recur.get("mode") == "interval":
        seconds = _safe_int(recur.get("interval")) or 0
        if recur.get("unit") == "minutes":
            seconds *= 60
        rule = {"kind": "interval",
                "seconds": max(30, min(seconds, 365 * 86400))}
    else:
        raw_days = recur.get("weekdays")
        if isinstance(raw_days, (int, str)):
            raw_days = [raw_days]
        weekdays = sorted({day for day in
                           (_safe_int(d) for d in raw_days or [])
                           if day is not None and 0 <= day <= 6}) \
            if isinstance(raw_days, (list, tuple, set)) else []
        raw_times = recur.get("times")
        if isinstance(raw_times, str):
            raw_times = [raw_times]
        times = []
        if isinstance(raw_times, (list, tuple, set)):
            for value in raw_times:
                text = _clean(value, 10)
                m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", text)
                if m:
                    times.append(f"{int(m.group(1)):02d}:"
                                 f"{m.group(2)}")
        rule = {"kind": "times", "weekdays": weekdays,
                "times": sorted(set(times))}
    count = _safe_int(recur.get("count"))
    if count:
        rule["remaining"] = max(1, min(100, count))
    jitter = _safe_int(recur.get("jitter"))
    if jitter:
        rule["jitter_minutes"] = max(0, min(120, jitter))
    return rule

async def recur_preview(B, update, context):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    recur = _recur(context)
    ch = _channel_by_id(B, uid, recur.get("channel"))
    rule = recur_rule(recur)
    token = secrets.token_hex(8)
    recur["token"] = token
    context.user_data["bd_recur"] = recur
    first = core.next_recurrence(
        core.now_tz(B.user_timezone(uid)), rule)
    recur["first_iso"] = core.iso(first) if first else ""
    context.user_data["bd_recur"] = recur
    lines = [
        _t(B, lang, "معاينة التكرار المتقدم:",
           "Advanced recurrence preview:"), "",
        f"- {(ch or {}).get('title')}",
        f"- {recur.get('text', '')[:120]}",
        "- " + core.recurrence_summary(rule),
        "- " + _t(B, lang, "أول نشر: ", "First publish: ")
        + (core.format_dt(first, B.user_timezone(uid))
           if first else "-"),
        "", _t(B, lang, "ما جدولت شيئًا بعد.",
               "Nothing scheduled yet."),
    ]
    rows = [[_btn(_t(B, lang, "تأكيد الجدولة", "Confirm scheduling"),
                  f"bd:recurdo:{token}"),
             _btn(_t(B, lang, "إلغاء", "Cancel"), "bd:recur")],
            _back_row(B, lang, "bd:publish")]
    await _show(B, update, context,
                _t(B, lang, "تكرار متقدم", "Advanced recurrence"),
                "\n".join(lines), rows)


async def recur_execute(B, update, context, token):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    recur = _recur(context)
    if recur.get("token") != token:
        await show_recur(B, update, context, notice=_t(
            B, lang, "هذا الزر قديم أو نُفذ من قبل.",
            "That button is old or already used."))
        return
    ch = _channel_by_id(B, uid, recur.get("channel"))
    context.user_data.pop("bd_recur", None)
    if not ch or ch.get("paused") or B.channel_frozen(ch) \
            or not jabal_actions.channel_can(
                B.bot_module(), ch, uid, "schedule_post"):
        await show_recur(B, update, context, notice=_t(
            B, lang, "القناة غير متاحة للجدولة الآن.",
            "Channel unavailable for scheduling."))
        return
    if await B.limit_hit(update, context, "posts", adding=1):
        return
    rule = recur_rule(recur)
    first = core.parse_iso(recur.get("first_iso")) or \
        core.next_recurrence(core.now_tz(B.user_timezone(uid)),
                             rule) \
        or (datetime.now(timezone.utc) + timedelta(days=1))
    if first <= datetime.now(timezone.utc):
        first = core.next_recurrence(
            core.now_tz(B.user_timezone(uid)), rule) or first
    post = B.make_post(ch, {"type": "text",
                            "text": _clean(recur.get("text"))},
                       first, recurrence=rule, created_by=uid)
    B.store.put("posts", post["id"], post)
    await B.render(update, context, _t(
        B, lang,
        f"جدولت المنشور المتكرر في {ch.get('title')}. "
        + core.recurrence_summary(rule)
        + f" أول نشر {core.format_dt(first, B.user_timezone(uid))}.",
        f"Scheduled the recurring post in {ch.get('title')}."),
        reply_markup=InlineKeyboardMarkup(
            [_back_row(B, lang, "bd:publish")]))


# ------------------------------------- extra guided flows (scheduled)
FLOWS.update({
    "review_all": ("مراجعة كل المجدولة", "Review all scheduled", [],
                   lambda v: "راجع كل منشوراتي المجدولة واقترح "
                             "الإصلاحات"),
    "hashtags_all": ("هاشتاقات لكل المجدولة", "Hashtags for all", [],
                     lambda v: "أضف هاشتاقات مناسبة لكل منشوراتي "
                               "المجدولة"),
    "copy_schedule": ("نسخ الجدول كله مع إزاحة", "Copy whole schedule", [
        _f("channel", "source", "انسخ جدول أي قناة؟", "Copy from?"),
        _f("channel", "target", "إلى أي قناة؟", "Copy to?"),
        _f("number", "offset", "إزاحة كم يوم؟ (صفر = نفس المواعيد)",
           "Offset days? (0 = same times)",
           options=[0, 1, 7, 14, 30], lo=0, hi=365),
    ], lambda v: f"انسخ جدول قناة «{_quote(v.get('source'))}» كله "
                 f"إلى قناة «{_quote(v.get('target'))}» مع إزاحة "
                 f"{v.get('offset') or 0} أيام"),
    "translate_scheduled": ("ترجمة المجدولة الحالية",
                            "Translate scheduled", [
        _f("choice", "mode", "الترجمة أين؟", "Where?",
           options=[("في مكانها", "في مكانها (تستبدل النص)",
                     "In place (replaces text)"),
                    ("نسخة لقناة ثانية", "نسخة لقناة ثانية",
                     "Copy to another channel")]),
        _f("channel", "channel",
           "القناة (المترجمة في مكانها أو قناة النسخة):",
           "Channel:"),
        _f("choice", "language", "إلى أي لغة؟", "To which language?",
           options=_LANGS),
    ], lambda v: (f"ترجم كل المنشورات المجدولة في قناة "
                  f"«{_quote(_ch(v))}» إلى {v.get('language')} "
                  "في مكانها"
                  if v.get("mode") == "في مكانها" else
                  f"ترجم منشوراتي المجدولة إلى {v.get('language')} "
                  f"وانسخها إلى قناة «{_quote(_ch(v))}» بنفس "
                  "المواعيد")),
    "story": ("قصة (ستوري)", "Story", [
        _f("text", "text", "اكتب نص القصة:", "Story text:",
           limit=2000),
        _f("channel", "channel", "لأي قناة؟", "Which channel?"),
    ], lambda v: f"انشر قصة في قناة «{_quote(_ch(v))}»: "
                 f"«{_quote(v['text'])}»"),
})


async def show_support(B, update, context):
    await start_flow(B, update, context, "support_diag",
                     back="bd:home")



# --------------------------------- conditional / celebration door
def _waiting_items(B, uid, expired_out=None):
    """The tapper's own waiting conditional posts (threshold and
    two-outcome) and active/paused celebrations.  Creator only:
    another user's waiting post is never listed or touched here,
    and expired conditionals are closed lazily on sight (exact
    expiry enforcement in the scheduler is documented
    integration for milestone_actions/pack5_actions)."""
    now = datetime.now(timezone.utc)
    items = []
    for doc in B.store.list("conditional_posts"):
        if not isinstance(doc, dict) \
                or core.safe_int(doc.get("user_id")) != core.safe_int(uid) \
                or not doc.get("id") \
                or doc.get("status") != "waiting":
            continue
        expires = core.parse_iso(doc.get("expires_at"))
        if expires and expires <= now:
            if expired_out is not None:
                expired_out.append(("cond", doc["id"]))
            continue
        kind = "two" if isinstance(doc.get("options"), list) \
            else "cond"
        items.append((kind, doc))
    for doc in B.store.list("milestones"):
        if not isinstance(doc, dict) \
                or core.safe_int(doc.get("user_id")) != core.safe_int(uid) \
                or not doc.get("id") \
                or doc.get("status") not in ("active", "paused"):
            continue
        expires = core.parse_iso(doc.get("expires_at"))
        if expires and expires <= now:
            if expired_out is not None:
                expired_out.append(("mile", doc["id"]))
            continue
        items.append(("mile", doc))
    items.sort(key=lambda kv: str(kv[1].get("created_at") or ""))
    return items


def _waiting_label(B, lang, kind, doc):
    title = _clean(doc.get("channel_title"), 40) or "قناة"
    if kind == "cond":
        head = _t(B, lang, "مشروط", "Conditional")
        detail = _t(B, lang,
                    f"عند {doc.get('threshold')} مشترك",
                    f"at {doc.get('threshold')} subscribers")
        text = _clean(doc.get("text"), 40)
    elif kind == "two":
        head = _t(B, lang, "احتمالان", "Two outcomes")
        labels = [str(o.get("label") or "")[:20]
                  for o in doc.get("options") or []
                  if isinstance(o, dict)]
        detail = " / ".join(labels)
        text = ""
    else:
        head = _t(B, lang, "احتفال", "Celebration")
        detail = _t(B, lang, f"كل {doc.get('step')} مشترك",
                    f"every {doc.get('step')} subscribers")
        if doc.get("status") == "paused":
            detail += _t(B, lang, " (موقوف)", " (paused)")
        text = _clean(doc.get("text"), 40)
    return f"{head} • {title} • {detail}" + (f" • {text}" if text else "")


async def show_waiting(B, update, context, notice=""):
    _clear_stale_input(context)
    uid = update.effective_user.id
    lang = _lang(B, uid)
    expired = []
    items = _waiting_items(B, uid, expired)
    for kind, doc_id in expired:
        # Conditional: never overwrite a doc the scheduler just
        # published/used with "expired".
        await _transition_doc(
            B, "milestones" if kind == "mile"
            else "conditional_posts", doc_id,
            ("active", "paused") if kind == "mile"
            else ("waiting",),
            lambda fresh: {**fresh, "status": "expired",
                           "expired_at": core.iso(
                               datetime.now(timezone.utc))})
    page_items, page, pages = _paginate(
        items, _page_of(context, "waiting"))
    rows = [[_btn(_waiting_label(B, lang, kind, doc),
                  f"bd:waititem:{kind}:{doc['id']}")]
            for kind, doc in page_items]
    rows += _page_nav(B, lang, page, pages, "bd:pg:waiting")
    rows.append(_back_row(B, lang, "bd:publish"))
    body = _t(B, lang,
              "منشوراتك المشروطة والاحتمالين والاحتفال القائمة. "
              "اختر واحدًا لإلغائه أو وضع موعد انتهاء له أو "
              "إيقاف الاحتفال واستئنافه. ما يظهر هنا إلا ما "
              "أنشأته أنت.",
              "Your waiting conditional, two-outcome and "
              "celebration posts. Pick one to cancel it, set an "
              "expiry, or pause/resume a celebration.")
    if not items:
        body += "\n\n" + _t(B, lang, "ما عندك شيء قائم الحين.",
                              "Nothing is waiting right now.")
    elif pages > 1:
        body += _t(B, lang, f"\nصفحة {page + 1} من {pages}",
                   f"\nPage {page + 1} of {pages}")
    if notice:
        body = notice + "\n\n" + body
    await _show(B, update, context,
                _t(B, lang, "المشروط والاحتفال عندي",
                   "My conditional posts"), body, rows)


def _waiting_doc(B, uid, kind, doc_id):
    collection = "milestones" if kind == "mile" \
        else "conditional_posts"
    doc = B.store.get(collection, doc_id)
    if not isinstance(doc, dict) \
            or core.safe_int(doc.get("user_id")) != core.safe_int(uid):
        return None
    if kind == "mile":
        return doc if doc.get("status") in ("active", "paused") else None
    if doc.get("status") != "waiting":
        return None
    if kind == "two" and not isinstance(doc.get("options"), list):
        return None
    if kind == "cond" and isinstance(doc.get("options"), list):
        return None
    return doc


async def _transition_doc(B, collection, doc_id, expected,
                          mutate):
    """Conditional status transition: a doc the scheduler just
    published/used is never overwritten back.  Returns True when
    this call performed the transition."""
    def _apply(current):
        doc = current.get((collection, str(doc_id)))
        if not isinstance(doc, dict) \
                or doc.get("status") not in expected:
            return {}, False
        return {(collection, str(doc_id)): mutate(dict(doc))}, True
    store = B.store
    atransact = getattr(store, "atransact_docs", None)
    transact = getattr(store, "transact_docs", None)
    if callable(atransact):
        return bool(await atransact([(collection, str(doc_id))],
                                     _apply))
    if callable(transact):
        return bool(await asyncio.to_thread(
            transact, [(collection, str(doc_id))], _apply))
    doc = store.get(collection, doc_id)
    if not isinstance(doc, dict) or doc.get("status") not in expected:
        return False
    again = store.get(collection, doc_id)
    if not isinstance(again, dict) \
            or again.get("status") not in expected:
        return False
    store.put(collection, str(doc_id), mutate(dict(again)))
    return True


async def show_waiting_item(B, update, context, kind, doc_id,
                            notice=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    doc = _waiting_doc(B, uid, kind, doc_id)
    if not doc:
        await show_waiting(B, update, context, notice=_t(
            B, lang, "هذا الزر قديم أو لم يعد قائمًا، فما نفذت شيئًا.",
            "That item is no longer waiting; nothing ran."))
        return
    lines = [_waiting_label(B, lang, kind, doc), ""]
    if kind == "cond":
        lines.append(_clean(doc.get("text"), 500))
    elif kind == "two":
        for option in doc.get("options") or []:
            if isinstance(option, dict):
                lines.append(f"{option.get('label')}: "
                             f"{_clean(option.get('text'), 300)}")
    else:
        lines.append(_clean(doc.get("text"), 500))
    expires = core.parse_iso(doc.get("expires_at"))
    if expires:
        lines += ["", _t(B, lang, "ينتهي: ", "Expires: ")
                  + core.format_dt(expires, B.user_timezone(uid))]
    rows = [[_btn(_t(B, lang, "موعد انتهاء", "Set expiry"),
                  f"bd:waitexp:{kind}:{doc_id}")]]
    if kind == "mile":
        if doc.get("status") == "active":
            rows.append([_btn(_t(B, lang, "إيقاف الاحتفال مؤقتًا",
                                 "Pause celebration"),
                              f"bd:waitpause:{doc_id}")])
        else:
            rows.append([_btn(_t(B, lang, "استئناف الاحتفال",
                                 "Resume celebration"),
                              f"bd:waitresume:{doc_id}")])
    token = secrets.token_hex(4)
    context.user_data["bd_wait"] = {"token": token, "kind": kind,
                                    "id": str(doc_id)}
    rows.append([_btn(_t(B, lang,
                         "إلغاء الاحتفال نهائيًا" if kind == "mile"
                         else "إلغاؤه نهائيًا",
                         "Cancel it for good"),
                      f"bd:waitcancel:{token}")])
    rows.append(_back_row(B, lang, "bd:waiting"))
    body = "\n".join(lines)
    if notice:
        body = notice + "\n\n" + body
    await _show(B, update, context,
                _t(B, lang, "المشروط والاحتفال عندي",
                   "My conditional posts"), body, rows)


# ------------------------------------------------------------- numbers
def _num_state(context):
    raw = context.user_data.get("bd_numbers")
    return raw if isinstance(raw, dict) else {}


async def show_numbers(B, update, context, notice=""):
    _clear_stale_input(context)
    uid = update.effective_user.id
    lang = _lang(B, uid)
    if not B._stats_allowed(uid):
        await B.upgrade_notice(update, context,
                               "أرقامي والإحصائيات المرنة",
                               back="bd:home")
        return
    items = [
        ("تسجيل رقم باسم حر", "Record a named number",
         "bd:num:metric"),
        ("مشاهدات قناة أو منشور معين", "Views of channel/post",
         "bd:num:views"),
        ("تصحيح سجل مشاهدات", "Correct a views record",
         "bd:num:correct"),
        ("حذف سجل مشاهدات", "Delete a views record",
         "bd:num:delete"),
        ("مقارنة أسبوعين", "Compare two weeks", "bd:num:compare"),
        ("هدف رقمي", "Numeric goal", "bd:num:goal"),
        ("تنبيه نزول المشاهدات", "Low-views alert",
         "bd:num:threshold"),
        ("تذكير أسبوعي بالتسجيل", "Weekly record reminder",
         "bd:num:reminder"),
        ("أفضل وقت للنشر", "Best posting time",
         "bd:flow:best_time"),
    ]
    body = _t(B, lang,
              "أرقامك اليدوية منك أنت، لأن تلجرام لا يعطي "
              "المشاهدات للبوتات. اختر بزر ثم القناة.",
              "Your manual numbers; Telegram does not give views "
              "to bots. Pick by button, then the channel.")
    if notice:
        body = notice + "\n\n" + body
    await _show(B, update, context, _t(B, lang, "أرقامي", "My numbers"),
                body, _menu_rows(B, lang, items, "bd:home"))


async def numbers_pick_channel(B, update, context, action):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    if not B._stats_allowed(uid):
        await show_numbers(B, update, context)
        return
    context.user_data["bd_numbers"] = {"action": action}
    channels = _own_channels(B, uid)
    page_items, page, pages = _paginate(
        channels, _page_of(context, "numbers"))
    rows = [[_btn(_channel_label(ch, channels),
                  f"bd:numchan:{ch['id']}")]
            for ch in page_items]
    rows += _page_nav(B, lang, page, pages, "bd:pg:numbers")
    if not rows:
        await show_numbers(B, update, context, notice=_t(
            B, lang, "ما عندك قناة مضافة بعد.",
            "No channel added yet."))
        return
    rows.append(_back_row(B, lang, "bd:numbers"))
    await _show(B, update, context, _t(B, lang, "أرقامي", "My numbers"),
                _t(B, lang, "لأي قناة؟", "Which channel?"), rows)


async def _num_prompt(B, update, context, purpose, ar, en):
    lang = _lang(B, update.effective_user.id)
    state = _num_state(context)
    state["purpose"] = purpose
    context.user_data["bd_numbers"] = state
    context.user_data["bd"] = {"flow": "__numbers"}
    context.user_data["state"] = "bd_input"
    await _show(B, update, context, _t(B, lang, "أرقامي", "My numbers"),
                _t(B, lang, ar, en),
                [[_btn(_t(B, lang, "إلغاء", "Cancel"),
                       "bd:cancel:bd:numbers")],
                 _back_row(B, lang, "bd:numbers")])


async def numbers_channel(B, update, context, ch_id):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    ch = _channel_by_id(B, uid, ch_id)
    state = _num_state(context)
    action = state.get("action") or ""
    if not _stats_channel_ok(B, uid, ch):
        await show_numbers(B, update, context, notice=_t(
            B, lang, "هذه القناة ليست لك أو رتبتك لا تسمح.",
            "That channel is not yours to record for."))
        return
    state["channel"] = ch["id"]
    context.user_data["bd_numbers"] = state
    if action == "compare":
        context.user_data.pop("bd_numbers", None)
        await B._apply_stats_pending(
            update, context, ch, {"type": "compare"}, lang)
        return
    if action == "views":
        rows = [
            [_btn(_t(B, lang, "مشاهدات القناة", "Channel views"),
                  "bd:numkind:channel")],
            [_btn(_t(B, lang, "مشاهدات آخر منشور",
                     "Last post views"), "bd:numkind:post")],
            [_btn(_t(B, lang, "مشاهدات منشور معين باسمه",
                     "A named post's views"), "bd:numkind:named")],
            _back_row(B, lang, "bd:numbers"),
        ]
        await _show(B, update, context,
                    _t(B, lang, "أرقامي", "My numbers"),
                    _t(B, lang, "مشاهدات ماذا؟", "Views of what?"),
                    rows)
        return
    if action in ("correct", "delete"):
        rows = [
            [_btn(_t(B, lang, "آخر سجل", "Last record"),
                  "bd:numwhen:last")],
            [_btn(_t(B, lang, "سجل اليوم", "Today's record"),
                  "bd:numwhen:today")],
            [_btn(_t(B, lang, "سجل أمس", "Yesterday's record"),
                  "bd:numwhen:yesterday")],
            _back_row(B, lang, "bd:numbers"),
        ]
        await _show(B, update, context,
                    _t(B, lang, "أرقامي", "My numbers"),
                    _t(B, lang, "أي سجل؟", "Which record?"), rows)
        return
    if action == "reminder":
        rows = [[_btn(_t(B, lang, "تشغيل التذكير الأسبوعي",
                         "Weekly reminder on"), "bd:numrem:1"),
                 _btn(_t(B, lang, "إيقاف التذكير", "Reminder off"),
                      "bd:numrem:0")],
                _back_row(B, lang, "bd:numbers")]
        await _show(B, update, context,
                    _t(B, lang, "أرقامي", "My numbers"),
                    _t(B, lang, "تذكير أسبوعي بتسجيل المشاهدات؟",
                       "Weekly reminder to record views?"), rows)
        return
    prompts = {
        "metric": ("metric_name", "اكتب اسم الرقم، مثل: مبيعات أو "
                   "مشتركين جدد:", "Name the number:"),
        "goal": ("goal_metric", "هدفك لأي رقم؟ مثل: مشاهدات أو "
                 "مشتركين:", "Goal for which number?"),
        "threshold": ("threshold_value",
                      "نبهني إذا نزلت المشاهدات عن كم؟ اكتب الرقم "
                      "(صفر للإيقاف):", "Alert below what number? "
                      "(0 = off)"),
    }
    purpose, ar, en = prompts.get(action, ("", "", ""))
    if not purpose:
        await show_numbers(B, update, context)
        return
    await _num_prompt(B, update, context, purpose, ar, en)


def _parse_number(text):
    digits = _clean(text, 10000).translate(
        str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
    # A negated number is the wrong one ("مو 5000 هي 300",
    # "not 5000 but 300"): drop it and take the correction.
    digits = re.sub(
        r"(?:مو|لا|ليس|ليست|not|no)\s+-?\d[\d,٬]*(?:\.\d+)?",
        " ", digits, flags=re.IGNORECASE)
    # Decimal comma ("1,5k" = 1500) vs thousands ("1,500").
    digits = re.sub(r"(\d),(\d{1,2})(?=\s*(?:k|K|ألف|آلاف|مليون|$|\s))",
                    r"\1.\2", digits)
    m = re.search(
        r"(-?\d[\d,٬]*(?:\.\d+)?)\s*"
        r"(آلاف|ألف|مليون|k|K|m|M)?", digits)
    if not m:
        return None
    raw = m.group(1).replace(",", "").replace("٬", "")
    # Cap by digit count first: a 400-digit spam number must not
    # overflow float before the 10**12 cap applies.
    if len(raw.lstrip("-").split(".")[0]) > 15:
        return -10**12 if raw.startswith("-") else 10**12
    try:
        value = float(raw)
    except ValueError:
        return None
    suffix = m.group(2) or ""
    if suffix in ("k", "K", "ألف", "آلاف"):
        value *= 1000
    elif suffix in ("m", "M", "مليون"):
        value *= 1000000
    return max(-10**12, min(10**12, int(round(value))))

def _stats_channel_ok(B, uid, ch):
    return bool(ch and B._stats_allowed(uid) and (
        core.safe_int(ch.get("added_by")) == core.safe_int(uid)
        or jabal_actions.channel_can(
            B.bot_module(), ch, uid, "manage_channels")))


# ----------------------------------------------------------- shortcuts
def _user_doc(B, uid):
    doc = B.store.get("users", str(uid)) or {"id": str(uid)}
    return doc if isinstance(doc, dict) else {"id": str(uid)}


async def show_shortcuts(B, update, context, notice=""):
    _clear_stale_input(context)
    uid = update.effective_user.id
    lang = _lang(B, uid)
    doc = _user_doc(B, uid)
    shortcuts = doc.get("ai_shortcuts") \
        if isinstance(doc.get("ai_shortcuts"), dict) else {}
    aliases = doc.get("ai_aliases") \
        if isinstance(doc.get("ai_aliases"), dict) else {}
    lines = [_t(B, lang,
                "اختصاراتك وأسماء قنواتك المختصرة تخصك وحدك، "
                "وتعمل في أوامرك الكتابية.",
                "Your shortcuts and channel nicknames are yours "
                "only and work in written commands."), "",
             _t(B, lang, "اختصاراتي:", "My shortcuts:")]
    lines += [f"- «{k}» = {v}" for k, v in list(shortcuts.items())[:20]] \
        or [_t(B, lang, "- لا شيء بعد", "- none yet")]
    lines += ["", _t(B, lang, "أسماء قنواتي المختصرة:",
                     "Channel nicknames:")]
    for alias, ch_id in list(aliases.items())[:20]:
        ch = _channel_by_id(B, uid, ch_id)
        lines.append(f"- «{alias}» = "
                     f"{(ch or {}).get('title') or ch_id}")
    if not aliases:
        lines.append(_t(B, lang, "- لا شيء بعد", "- none yet"))
    rows = [
        [_btn(_t(B, lang, "إنشاء اختصار", "Create shortcut"),
              "bd:shortcut_new"),
         _btn(_t(B, lang, "اسم مختصر لقناة", "Channel nickname"),
              "bd:alias_new")],
    ]
    if shortcuts:
        rows.append([_btn(_t(B, lang, "حذف اختصار",
                             "Delete shortcut"), "bd:shortcut_del")])
    if aliases:
        rows.append([_btn(_t(B, lang, "حذف اسم مختصر",
                             "Delete nickname"), "bd:alias_del")])
    rows.append(_back_row(B, lang, "bd:home"))
    body = "\n".join(lines)
    if notice:
        body = notice + "\n\n" + body
    await _show(B, update, context,
                _t(B, lang, "اختصاراتي وأسماء قنواتي", "My shortcuts"),
                body, rows)


async def _shortcut_prompt(B, update, context, purpose, ar, en,
                           extra=None):
    lang = _lang(B, update.effective_user.id)
    context.user_data["bd_short"] = {"purpose": purpose,
                                     **(extra or {})}
    context.user_data["bd"] = {"flow": "__shortcut"}
    context.user_data["state"] = "bd_input"
    await _show(B, update, context,
                _t(B, lang, "اختصاراتي وأسماء قنواتي", "My shortcuts"),
                _t(B, lang, ar, en),
                [[_btn(_t(B, lang, "إلغاء", "Cancel"),
                       "bd:cancel:bd:shortcuts")],
                 _back_row(B, lang, "bd:shortcuts")])


# ---------------------------------------------------------------- owner
async def show_owner(B, update, context, notice=""):
    _clear_stale_input(context)
    uid = update.effective_user.id
    lang = _lang(B, uid)
    if B.user_role(uid) != "owner":
        await B.deny(update, context)
        return
    items = [
        ("حذف مجدولات شخص معين", "Delete a person's scheduled",
         "bd:owner_bulk"),
        ("إيقاف طارئ لقناة", "Emergency-stop a channel",
         "bd:owner_stop_channel"),
        ("إيقاف طارئ لمستخدم", "Emergency-stop a user",
         "bd:owner_stop_user"),
        ("استئناف قناة أو مستخدم", "Resume channel/user",
         "bd:owner_resume"),
        ("جمل ما فهمتها", "Misunderstood sentences",
         "bd:owner_misses"),
    ]
    body = _t(B, lang,
              "أدوات المالك بالأزرار، بنفس الصلاحيات والتأكيدات "
              "والسجل.",
              "Owner tools by buttons, same permissions, "
              "confirmations and log.")
    if notice:
        body = notice + "\n\n" + body
    await _show(B, update, context,
                _t(B, lang, "أدوات المالك بالأزرار", "Owner tools"),
                body, _menu_rows(B, lang, items, "owner_dash"))


async def _owner_prompt(B, update, context, purpose, ar, en,
                        extra=None):
    lang = _lang(B, update.effective_user.id)
    context.user_data["bd_owner"] = {"purpose": purpose,
                                     **(extra or {})}
    context.user_data["bd"] = {"flow": "__owner"}
    context.user_data["state"] = "bd_input"
    await _show(B, update, context,
                _t(B, lang, "أدوات المالك بالأزرار", "Owner tools"),
                _t(B, lang, ar, en),
                [[_btn(_t(B, lang, "إلغاء", "Cancel"),
                       "bd:cancel:bd:owner")],
                 _back_row(B, lang, "bd:owner")])


async def owner_misses(B, update, context, page=0, notice=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    if B.user_role(uid) != "owner":
        await B.deny(update, context); return
    query = _clean(context.user_data.get("bd_miss_q"), 100)
    rows_all = sorted(
        [d for d in B.store.list("ai_misses")
         if isinstance(d, dict)],
        key=lambda d: str(d.get("at") or ""), reverse=True)
    if query:
        rows_all = [d for d in rows_all if _matches(
            query, d.get("text"), d.get("user_id"),
            d.get("taught_meaning"))]
    per_page = 5
    page = max(0, min(page, max(0, (len(rows_all) - 1) // per_page)))
    rows = rows_all[page * per_page:page * per_page + per_page]
    lines = []
    for d in rows:
        who = d.get("user_id") or d.get("uid") or ""
        when = str(d.get("at") or "")[:16]
        line = f"- {_clean(d.get('text'), 300)}" + (
            f" | {who} {when}" if who or when else "")
        if d.get("taught_meaning"):
            line += _t(B, lang, "\n  عُلّمت: ", "\n  Taught: ") \
                + _clean(d.get("taught_meaning"), 200)
        lines.append(line)
    body = "\n".join(lines) or _t(
        B, lang,
        "ما فيه شيء مطابق." if query else "ما فيه شيء مسجل.",
        "Nothing matches." if query else "Nothing recorded.")
    if query:
        body = _t(B, lang, f"بحث: «{query}» ({len(rows_all)})\n\n",
                  f"Search: {query} ({len(rows_all)})\n\n") + body
    if notice:
        body = notice + "\n\n" + body
    btns = [[_btn(_t(B, lang, "بحث في الجمل", "Search sentences"),
                  "bd:owner_miss_search")]]
    if query:
        btns.append([_btn(_t(B, lang, "إلغاء البحث",
                             "Clear search"),
                          "bd:owner_miss_clearq")])
    for d in rows:
        if d.get("id"):
            btns.append([
                _btn(_t(B, lang, "تعليم: ", "Teach: ")
                     + _clean(d.get("text"), 24),
                     f"bd:owner_miss_teach:{d['id']}"),
                _btn(_t(B, lang, "حذف", "Delete"),
                     f"bd:owner_miss_del:{d['id']}")])
    nav = []
    if page > 0:
        nav.append(_btn(_t(B, lang, "السابق", "Previous"),
                        f"bd:owner_misses:{page - 1}"))
    if (page + 1) * per_page < len(rows_all):
        nav.append(_btn(_t(B, lang, "التالي", "Next"),
                        f"bd:owner_misses:{page + 1}"))
    if nav:
        btns.append(nav)
    btns.append(_back_row(B, lang, "bd:owner"))
    await _show(B, update, context,
                _t(B, lang, "جمل ما فهمتها",
                   "Misunderstood sentences"),
                body[:3500], btns)


async def owner_resume_menu(B, update, context):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    if B.user_role(uid) != "owner":
        await B.deny(update, context)
        return
    stopped = [c for c in jabal_actions.canonical_channels(B)
               if c.get("emergency_stopped")][:20]
    rows = [[_btn(_t(B, lang, "استئناف قناة: ", "Resume channel: ")
                  + str(c.get("title") or c.get("chat_id")),
                  f"bd:owner_resume_ch:{c['id']}")] for c in stopped]
    rows.append([_btn(_t(B, lang, "استئناف مستخدم برقمه",
                         "Resume a user by ID"),
                      "bd:owner_resume_user")])
    rows.append(_back_row(B, lang, "bd:owner"))
    body = _t(B, lang,
              f"قنوات موقوفة طارئًا: {len(stopped)}. اختر قناة "
              "لاستئنافها أو مستخدمًا برقمه.",
              f"Emergency-stopped channels: {len(stopped)}.")
    await _show(B, update, context,
                _t(B, lang, "استئناف قناة أو مستخدم", "Resume"),
                body, rows)


# --------------------------------------------------------- group actions
_GROUP_DURATIONS = [(600, "10 دقائق", "10 minutes"),
                    (3600, "ساعة", "1 hour"),
                    (21600, "6 ساعات", "6 hours"),
                    (86400, "يوم", "1 day"),
                    (259200, "3 أيام", "3 days"),
                    (604800, "أسبوع", "1 week"),
                    (1209600, "أسبوعان", "2 weeks"),
                    (2592000, "شهر", "1 month"),
                    (7776000, "3 أشهر", "3 months"),
                    (0, "دائم", "Permanent")]
_GROUP_MEMBER_ACTIONS = ("ban", "kick", "restrict", "mute", "warn",
                         "delete", "unban", "pin", "unpin", "info")
_GROUP_WHOLE_ACTIONS = ("lock", "unlock", "slow", "rules",
                        "welcome", "clean")


def _group_doc_for_chat(B, chat_id):
    """The group's own standalone record wins over a channel that
    merely links the same chat as its discussion, exactly as
    protection resolves it, so the panel runs under the group's
    own ranks/settings instead of the channel's."""
    fallback = None
    for ch in jabal_actions.canonical_channels(B):
        if jabal_actions.is_group_doc(ch) \
                and ch.get("chat_id") == chat_id:
            return ch
        if fallback is None and \
                ch.get("discussion_group_id") == chat_id:
            fallback = ch
    return fallback


def _synthetic_group_update(actor_id, chat_id, text, target_id=None,
                            target_name="", message_id=1):
    reply = None
    if target_id:
        reply = SimpleNamespace(
            message_id=message_id,
            from_user=SimpleNamespace(
                id=target_id, is_bot=False,
                first_name=target_name or str(target_id),
                username=None),
            text="")
    msg = SimpleNamespace(
        message_id=message_id + 1000000, text=text,
        chat=SimpleNamespace(id=chat_id, type="supergroup"),
        from_user=SimpleNamespace(id=actor_id, is_bot=False),
        reply_to_message=reply)
    return SimpleNamespace(
        message=msg, edited_message=None,
        effective_user=SimpleNamespace(id=actor_id),
        effective_chat=SimpleNamespace(id=chat_id),
        callback_query=None)


def _clean_group_reason(reason):
    """Reason text appended to a synthetic group command: data,
    never a second command or a second duration.  Duration words
    and numbers are stripped so a reason like «سبام 3 أيام»
    cannot lengthen the chosen duration."""
    text = re.sub(r"\s+", " ", _clean(reason, 200)).strip(" /")
    if group_commands.has_explicit_duration(text):
        text = re.sub(
            r"\d+\s*(?:دقيقة|دقائق|ساعة|ساعات|يوم|أيام|ايام|"
            r"أسبوع|اسبوع|أسابيع|شهر|أشهر|minute|minutes|hour|"
            r"hours|day|days|week|weeks|m|h|d|w)\b", " ",
            text, flags=re.IGNORECASE)
        text = re.sub(
            r"\b(?:دائم|دائما|دائمًا|للأبد|permanent|forever|"
            r"ساعة|يوم|أسبوع|اسبوع|دقيقة)\b", " ", text,
            flags=re.IGNORECASE)
        text = re.sub(r"\s+", " ", text).strip(" ،,-")
    return text[:200]


async def _run_group_action(B, update, context, ch, chat_id,
                            actor_id, action, target_id=None,
                            target_name="", message_id=1,
                            seconds=None, reason=""):
    """Run one group action through group_commands.handle itself:
    same rank guard, shield, rate limit, confirmations, undo and
    protection/staff log as the typed command."""
    word = {"ban": "/حظر", "kick": "/طرد", "restrict": "/تقييد",
            "mute": "/كتم", "warn": "/تحذير", "delete": "/حذف",
            "unban": "/فك", "pin": "/تثبيت", "unpin": "/فك التثبيت",
            "info": "/معلومات", "lock": "/قفل", "unlock": "/فتح",
            "slow": "/بطيء", "rules": "/قوانين",
            "welcome": "/ترحيب", "clean": "/تنظيف"}.get(action)
    if not word:
        return False
    if action in ("ban", "restrict", "mute"):
        if seconds is None:
            seconds = 86400
        word += " دائم" if seconds == 0 else f" {seconds // 3600} ساعة" \
            if seconds % 3600 == 0 else f" {seconds // 60} دقيقة"
    if action == "slow":
        word += f" {seconds if seconds is not None else 60}"
    if action == "clean":
        word += " 20"
    reason = _clean_group_reason(reason)
    if reason and action in ("ban", "kick", "restrict", "mute",
                             "warn"):
        word += " " + reason
    synthetic = _synthetic_group_update(
        actor_id, chat_id, word, target_id, target_name, message_id)
    return await group_commands.handle(B, synthetic, context, ch)


async def group_reply_panel(B, update, context):
    """Staff replies «إجراءات» to a member message in the group:
    an action panel for that member. True = handled."""
    msg = update.message
    if msg is None or getattr(update, "edited_message", None) is not None:
        return False
    text = (getattr(msg, "text", None) or "").strip().lower()
    if text not in ("إجراءات", "اجراءات", "actions", "/إجراءات",
                    "/actions"):
        return False
    reply = getattr(msg, "reply_to_message", None)
    target = getattr(reply, "from_user", None) if reply else None
    if not target or getattr(target, "is_bot", False):
        return False
    uid = update.effective_user.id
    if B.is_banned(uid):
        return True
    ch = _group_doc_for_chat(B, msg.chat.id)
    if not ch or jabal_actions.channel_rank(B, ch, uid) is None:
        return False
    if not group_commands.commands_enabled(ch):
        return False
    if not _panel_rate_ok(B, msg.chat.id, uid, 5, "open"):
        return True  # handled silently; no panel spam
    token = secrets.token_hex(8)
    B.store.put("group_cmd_pending", token, {
        "id": token, "kind": "bd_panel", "channel_doc": ch["id"],
        "chat_id": msg.chat.id, "actor_id": uid,
        "target_id": target.id,
        "target_name": _clean(getattr(target, "first_name", ""), 80),
        "message_id": reply.message_id,
        "expires_at": core.iso(datetime.now(timezone.utc)
                               + timedelta(seconds=600))})
    lang = _lang(B, uid)
    rows, row = [], []
    for action in _GROUP_MEMBER_ACTIONS + _GROUP_WHOLE_ACTIONS:
        ar, en, _rank = group_commands.ACTIONS[action]
        row.append(_btn(_t(B, lang, ar, en),
                        f"bd:gact:{token}:{action}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    name = _clean(getattr(target, "first_name", ""), 80) \
        or str(target.id)
    try:
        await context.bot.send_message(
            msg.chat.id,
            f"إجراءات على {name} ({target.id}): اختر بزر. "
            "الصلاحيات والرتب والسجل كما هي، واللوحة تنتهي "
            "خلال 10 دقائق ولنفس المشرف فقط.",
            reply_markup=InlineKeyboardMarkup(rows),
            reply_to_message_id=reply.message_id)
    except TelegramError:
        return True
    return True


async def group_callback(B, update, context, data):
    """bd:gact / bd:gdur taps inside the group. Rank and shield are
    re-checked inside group_commands.handle at execution time; the
    panel token is bound to its actor and expires."""
    uid = update.effective_user.id
    parts = data.split(":")
    head = parts[1] if len(parts) > 1 else ""
    token = parts[2] if len(parts) > 2 else ""
    action = parts[3] if len(parts) > 3 else ""
    pending = B.store.get("group_cmd_pending", token)
    if not pending or pending.get("kind") != "bd_panel":
        return True
    expires = core.parse_iso(pending.get("expires_at"))
    if not expires or expires < datetime.now(timezone.utc):
        B.store.delete("group_cmd_pending", token)
        return True
    ch = jabal_actions.canonical_channel(
        B, pending.get("channel_doc"))
    if not ch:
        return True
    if uid != pending.get("actor_id") \
            and jabal_actions.channel_rank(B, ch, uid) != "owner":
        return True  # someone else's panel: silent, nothing runs
    if action not in group_commands.ACTIONS:
        return True
    if not _panel_rate_ok(B, pending.get("chat_id"), uid, 20,
                          "tap"):
        return True
    if head == "gact" and action in ("ban", "restrict", "mute",
                                     "slow"):
        lang = _lang(B, uid)
        rows, row = [], []
        options = [(s, ar, en) for s, ar, en in _GROUP_DURATIONS
                   if action == "ban" or s] \
            if action != "slow" else \
            [(s, f"{s} ثانية", f"{s}s")
             for s in group_commands.SLOW_ALLOWED]
        for seconds, ar, en in options:
            row.append(_btn(_t(B, lang, ar, en),
                            f"bd:gdur:{token}:{action}:{seconds}"))
            if len(row) == 3:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        try:
            await context.bot.send_message(
                pending["chat_id"],
                _t(B, lang, "المدة؟", "Duration?"),
                reply_markup=InlineKeyboardMarkup(rows))
        except TelegramError:
            pass
        return True
    seconds = None
    if head == "gdur":
        raw = parts[4] if len(parts) > 4 else ""
        seconds = int(raw) if raw.isdigit() else None
        if seconds is None:
            return True
    # One-shot for destructive/member actions; whole-group toggles
    # keep the panel usable until it expires.
    if action in _GROUP_MEMBER_ACTIONS:
        B.store.delete("group_cmd_pending", token)
    await _run_group_action(
        B, update, context, ch, pending["chat_id"],
        pending["actor_id"], action,
        target_id=pending.get("target_id"),
        target_name=pending.get("target_name") or "",
        message_id=pending.get("message_id") or 1,
        seconds=seconds)
    return True



def _group_candidates(B, ch):
    """People already connected to this group (staff, warned,
    protection-logged), enriched with known name/username.
    Name search never scans every bot user; an exact public
    @username may also match the users store."""
    found = {}

    def _add(user_id, name="", username=""):
        uid = core.safe_int(user_id)
        if not uid:
            return
        entry = found.setdefault(uid, {"id": uid, "name": "",
                                       "username": ""})
        if name and not entry["name"]:
            entry["name"] = _clean(name, 80)
        if username and not entry["username"]:
            entry["username"] = _clean(username, 60).lstrip("@")

    for entry in ch.get("staff") or []:
        if isinstance(entry, dict):
            _add(entry.get("user_id") or entry.get("id"),
                 entry.get("name") or entry.get("first_name"),
                 entry.get("username"))
    for collection in ("group_warnings", "protection_log"):
        try:
            docs = B.store.list(collection)
        except Exception:
            docs = []
        for doc in docs:
            if isinstance(doc, dict) \
                    and doc.get("channel_doc") == ch.get("id"):
                _add(doc.get("user_id"), doc.get("name")
                     or doc.get("first_name"),
                     doc.get("username"))
    for uid, entry in found.items():
        doc = B.store.get("users", str(uid))
        if isinstance(doc, dict):
            _add(uid, doc.get("first_name") or doc.get("name"),
                 doc.get("username"))
    return found


def _resolve_group_member(B, ch, raw):
    """(candidates, error_kind): resolve an ID, @username or name
    to group-connected candidates.  Never guesses between
    same-name members; the caller shows a picker."""
    text = _clean(raw, 100)
    digits = text.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩",
                                          "0123456789"))
    if digits.isdigit():
        return [{"id": int(digits), "name": "", "username": ""}], ""
    candidates = _group_candidates(B, ch)
    if text.startswith("@") or re.fullmatch(
            r"[A-Za-z][A-Za-z0-9_]{4,31}", text):
        wanted = text.lstrip("@").lower()
        hits = [e for e in candidates.values()
                if e["username"].lower() == wanted]
        if not hits:
            for doc in B.store.list("users"):
                if isinstance(doc, dict) and _clean(
                        doc.get("username"), 60).lstrip("@").lower() \
                        == wanted:
                    uid = core.safe_int(doc.get("user_id")
                                        or doc.get("id"))
                    if uid:
                        hits.append({
                            "id": uid,
                            "name": _clean(doc.get("first_name")
                                           or doc.get("name"), 80),
                            "username": wanted})
        return hits, "username"
    wanted = _fold(text)
    hits = [e for e in candidates.values()
            if e["name"] and wanted in _fold(e["name"])]
    exact = [e for e in hits if _fold(e["name"]) == wanted]
    return (exact or hits), "name"


async def _group_next(B, update, context):
    """Duration -> optional reason -> one confirmation, for the
    private member-action door.  State is token-bound; the
    confirm button carries only the token."""
    uid = update.effective_user.id
    lang = _lang(B, uid)
    state = context.user_data.get("bd_group") or {}
    ch = _channel_by_id(B, uid, state.get("channel"))
    action = state.get("action") or ""
    if not ch or action not in group_commands.ACTIONS \
            or not state.get("target_id"):
        await show_group(B, update, context)
        return
    token = state.get("token") or ""
    ar = group_commands.ACTIONS[action][0]
    target_label = state.get("target_name") or str(
        state["target_id"])
    if state.get("target_name"):
        target_label += f" ({state['target_id']})"
    if action in ("ban", "restrict", "mute") \
            and not state.get("seconds_set"):
        rows, row = [], []
        for seconds, dar, den in _GROUP_DURATIONS:
            if action != "ban" and not seconds:
                continue
            row.append(_btn(_t(B, lang, dar, den),
                            f"bd:groupdur:{token}:{action}:"
                            f"{state['target_id']}:{seconds}"))
            if len(row) == 3:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        rows.append([_btn(_t(B, lang, "مدة أكتبها بنفسي",
                             "Type a duration"),
                          f"bd:groupdurcustom:{token}")])
        rows.append(_back_row(B, lang, "bd:group"))
        await _show(B, update, context,
                    _t(B, lang, "إجراءات على عضو",
                       "Member actions"),
                    _t(B, lang,
                       f"{ar} على {target_label} في "
                       f"{ch.get('title')}. المدة؟",
                       f"{action} on {target_label}. Duration?"),
                    rows)
        return
    if state.get("reason") is None and action in (
            "ban", "kick", "restrict", "mute", "warn"):
        rows = [[_btn(_t(B, lang, "بدون سبب", "No reason"),
                      f"bd:groupreason:{token}:skip")],
                [_btn(_t(B, lang, "اكتب سببًا", "Type a reason"),
                      f"bd:groupreason:{token}:type")],
                _back_row(B, lang, "bd:group")]
        await _show(B, update, context,
                    _t(B, lang, "إجراءات على عضو",
                       "Member actions"),
                    _t(B, lang,
                       f"سبب {ar} على {target_label}؟ يظهر في "
                       "السجل ورسالة الإجراء.",
                       "Reason? It shows in the log."),
                    rows)
        return
    seconds = state.get("seconds")
    duration = ""
    if action in ("ban", "restrict", "mute"):
        duration = _t(B, lang, "دائم", "permanent") \
            if not seconds else next(
                (dar for value, dar, den in _GROUP_DURATIONS
                 if value == seconds), f"{seconds // 60} دقيقة")
    lines = [_t(B, lang,
                f"تأكيد: {ar} على {target_label} في "
                f"{ch.get('title')}"
                + (f" مدة {duration}" if duration else "")
                + (f"\nالسبب: {state.get('reason')}"
                   if state.get("reason") else "")
                + "\nما نفذت شيئًا بعد. الصلاحيات والرتب "
                  "والسجل كما هي في أوامر المجموعة.",
                f"Confirm {action} on {target_label}? "
                "Nothing ran yet.")]
    rows = [[_btn(_t(B, lang, "تأكيد التنفيذ", "Confirm"),
                  f"bd:groupdo:{token}"),
             _btn(_t(B, lang, "إلغاء", "Cancel"), "bd:group")],
            _back_row(B, lang, "bd:group")]
    await _show(B, update, context,
                _t(B, lang, "إجراءات على عضو", "Member actions"),
                "\n".join(lines), rows)


async def show_group(B, update, context, notice=""):
    _clear_stale_input(context)
    uid = update.effective_user.id
    lang = _lang(B, uid)
    groups = [c for c in _own_channels(B, uid)
              if jabal_actions.is_group_doc(c)
              or c.get("discussion_group_id")]
    page_items, page, pages = _paginate(
        groups, _page_of(context, "group"))
    rows = [[_btn(_channel_label(c, groups),
                  f"bd:groupch:{c['id']}")] for c in page_items]
    rows += _page_nav(B, lang, page, pages, "bd:pg:group")
    body = _t(B, lang,
              "إجراءات على عضو بالأزرار: اختر المجموعة ثم العضو "
              "برقمه أو يوزره أو اسمه، مع مدة وسبب اختياري، أو "
              "رد على رسالة العضو في المجموعة بكلمة "
              "«إجراءات» فتفتح لوحة الإجراءات. الحذف والتثبيت "
              "من لوحة الرد لأنها تحتاج الرسالة نفسها.",
              "Member actions by buttons: pick the group then the "
              "member by ID, or reply «actions» to their message "
              "in the group. Delete/pin live on the reply panel.")
    if not groups:
        body += "\n\n" + _t(B, lang,
                            "ما عندك مجموعة أو نقاش مرتبط بعد.",
                            "No group or linked discussion yet.")
    rows.append(_back_row(B, lang, "bd:home"))
    if notice:
        body = notice + "\n\n" + body
    await _show(B, update, context,
                _t(B, lang, "إجراءات على عضو", "Member actions"),
                body, rows)


async def group_pick_action(B, update, context, ch_id):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    ch = _channel_by_id(B, uid, ch_id)
    if not ch:
        await show_group(B, update, context)
        return
    chat_id = ch.get("chat_id") if jabal_actions.is_group_doc(ch) \
        else ch.get("discussion_group_id")
    if chat_id and not jabal_actions.is_group_doc(ch):
        own = _group_doc_for_chat(B, chat_id)
        if own and _channel_by_id(B, uid, own.get("id")):
            ch = own
    context.user_data["bd_group"] = {"channel": ch["id"],
                                     "chat_id": chat_id,
                                     "token": secrets.token_hex(4)}
    rows, row = [], []
    for action in ("ban", "kick", "restrict", "mute", "warn",
                   "unban", "info") + _GROUP_WHOLE_ACTIONS:
        ar, en, _rank = group_commands.ACTIONS[action]
        row.append(_btn(_t(B, lang, ar, en),
                        f"bd:groupact:{context.user_data['bd_group']['token']}:{action}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append(_back_row(B, lang, "bd:group"))
    await _show(B, update, context,
                _t(B, lang, "إجراءات على عضو", "Member actions"),
                _t(B, lang,
                   f"مجموعة {ch.get('title')}: اختر الإجراء، ثم "
                   "حدد العضو برقمه عند الحاجة.",
                   f"Group {ch.get('title')}: pick the action."),
                rows)


# ------------------------------------------------- special text states
async def _special_state(B, update, context, text):
    bd = _bd(context)
    flow = bd.get("flow") or ""
    uid = update.effective_user.id
    lang = _lang(B, uid)
    raw = _clean(text, 4000)
    if raw in ("إلغاء", "cancel"):
        context.user_data.pop("bd", None)
        context.user_data.pop("state", None)
        await show_home(B, update, context)
        return True
    if flow == "__compound_search":
        comp = _cmp(context)
        comp["draft"]["query"] = "" if raw in ("الكل", "all") \
            else raw[:100]
        comp["draft"]["page"] = 0
        context.user_data["bd_comp"] = comp
        context.user_data.pop("bd", None)
        context.user_data.pop("state", None)
        await compound_type(B, update, context,
                            comp["draft"].get("kind") or "")
        return True
    if flow == "__compound_text":
        comp = _cmp(context)
        draft = comp["draft"]
        purpose = draft.get("purpose")
        if purpose == "caption":
            draft["caption"] = raw[:1024]
            context.user_data["bd_comp"] = comp
            await _compound_commit(B, update, context)
        elif purpose == "schedule_text":
            if not raw:
                await _compound_text_prompt(
                    B, update, context, "schedule_text",
                    "النص فارغ. اكتب نص المنشور الجديد:",
                    "Empty text. Type the new post text:")
                return True
            draft["text"] = raw
            draft["purpose"] = "schedule_when"
            context.user_data["bd_comp"] = comp
            rows, row = [], []
            for value, ar, en in _TIME_PRESETS:
                row.append(_btn(_t(B, lang, ar, en),
                                f"bd:cmpwhen:{value}"))
                if len(row) == 2:
                    rows.append(row)
                    row = []
            if row:
                rows.append(row)
            rows.append(_back_row(B, lang, "bd:compound"))
            context.user_data.pop("state", None)
            await _show(B, update, context,
                        _t(B, lang, "إضافة خطوة", "Add a step"),
                        _t(B, lang, "متى ينشر المنشور الجديد؟",
                           "When does the new post go out?"), rows)
        else:
            await show_compound(B, update, context)
        return True
    if flow == "__story_alt":
        context.user_data["bd"] = {
            "flow": "__story_alt", "vals": {"text": raw[:3000]}}
        context.user_data.pop("state", None)
        await show_story_channels(B, update, context)
        return True
    if flow == "__last_edit":
        channel = (bd.get("vals") or {}).get("channel") or ""
        context.user_data.pop("bd", None)
        context.user_data.pop("state", None)
        await B.ai_request_received(
            update, context,
            f"عدل وصف آخر منشور في قناة «{_quote(channel)}» إلى: "
            f"«{_quote(raw)}»")
        return True
    if flow == "__multi_search":
        multi = _multi(context)
        multi["query"] = "" if raw in ("الكل", "all") else raw[:100]
        multi["page"] = 0
        context.user_data["bd_multi"] = multi
        context.user_data.pop("bd", None)
        context.user_data.pop("state", None)
        await show_multi(B, update, context)
        return True
    if flow == "__multi_time":
        multi = _multi(context)
        channels = multi.get("channels") or []
        index = multi.get("index") or 0
        try:
            when = core.parse_when(raw, B.user_timezone(uid))
        except Exception:
            await _show(B, update, context,
                        _t(B, lang, "وقت أكتبه بنفسي",
                           "Type a time"),
                        _t(B, lang,
                           "ما فهمت الوقت أو إنه في الماضي. "
                           "اكتبه مثل: بكرة 8:30 مساءً أو "
                           "2027-01-05 20:00:",
                           "I could not read that time, or it is "
                           "in the past. Try: tomorrow 8:30 PM."),
                        [[_btn(_t(B, lang, "إلغاء", "Cancel"),
                               "bd:cancel:bd:multi")],
                         _back_row(B, lang, "bd:multi")])
            return True
        if index < len(channels):
            variants = multi.get("variants") or {}
            variant = variants.get(channels[index]) or {}
            variant["when"] = raw[:60]
            variant["when_iso"] = core.iso(when)
            variants[channels[index]] = variant
            multi["variants"] = variants
        multi["index"] = index + 1
        context.user_data["bd_multi"] = multi
        context.user_data.pop("bd", None)
        context.user_data.pop("state", None)
        await multi_variant_ask(B, update, context)
        return True
    if flow == "__multi_text":
        multi = _multi(context)
        multi["text"] = raw
        context.user_data["bd_multi"] = multi
        context.user_data.pop("bd", None)
        context.user_data.pop("state", None)
        await show_multi(B, update, context)
        return True
    if flow == "__multi_diff":
        multi = _multi(context)
        channels = multi.get("channels") or []
        index = multi.get("index") or 0
        if index < len(channels):
            variants = multi.get("variants") or {}
            variant = variants.get(channels[index]) or {}
            variant["text"] = raw
            variants[channels[index]] = variant
            multi["variants"] = variants
            context.user_data["bd_multi"] = multi
        context.user_data.pop("bd", None)
        context.user_data.pop("state", None)
        await multi_time_ask(B, update, context)
        return True
    if flow == "__recur_text":
        recur = _recur(context)
        recur["text"] = raw
        context.user_data["bd_recur"] = recur
        context.user_data.pop("bd", None)
        context.user_data.pop("state", None)
        await show_recur(B, update, context)
        return True
    if flow == "__recur_interval":
        value = _parse_number(raw)
        recur = _recur(context)
        if value:
            recur["interval"] = value
            recur["unit"] = "seconds" if "ثانية" in raw \
                or "second" in raw.lower() else "minutes"
            context.user_data["bd_recur"] = recur
        context.user_data.pop("bd", None)
        context.user_data.pop("state", None)
        await show_recur(B, update, context)
        return True
    if flow == "__filter_word":
        crit = _filter_criteria(context)
        crit[bd.get("key") or "word"] = raw[:100]
        context.user_data["bd_filter"] = crit
        context.user_data.pop("bd", None)
        context.user_data.pop("state", None)
        await show_filter(B, update, context)
        return True
    if flow == "__sel_hours":
        value = _parse_number(raw)
        context.user_data.pop("bd", None)
        context.user_data.pop("state", None)
        ids = context.user_data.pop("bd_sel_ids", []) or []
        posts = [p for p in B.pending_posts(uid) if p["id"] in ids]
        if value and posts:
            sign = -1 if raw.strip().startswith("-") else 1
            await _sel_preview(B, update, context, "shift", posts,
                               hours=sign * min(value, 8760))
        else:
            await show_filter(B, update, context)
        return True
    if flow in ("__redist_days", "__selredist_days"):
        value = _parse_number(raw)
        context.user_data.pop("bd", None)
        context.user_data.pop("state", None)
        days = max(1, min(365, value)) if value else 0
        if not days:
            await show_redist(B, update, context) \
                if flow == "__redist_days" else \
                await show_filter(B, update, context)
            return True
        head = "redisthour" if flow == "__redist_days" \
            else "selredisthour"
        back = "bd:redist" if flow == "__redist_days" else "bd:filter"
        rows = [[_btn(f"{hour}:00", f"bd:{head}:{days}:{hour}")
                 for hour in (8, 12, 16, 20, 22)],
                _back_row(B, lang, back)]
        await _show(B, update, context,
                    _t(B, lang, "إعادة توزيع", "Redistribute"),
                    _t(B, lang,
                       f"واحد كل {days} أيام. في أي ساعة؟",
                       f"One every {days} days. At what hour?"),
                    rows)
        return True
    if flow == "__numbers":
        state = _num_state(context)
        purpose = state.get("purpose") or ""
        ch = _channel_by_id(B, uid, state.get("channel"))
        context.user_data.pop("bd", None)
        context.user_data.pop("state", None)
        if not _stats_channel_ok(B, uid, ch):
            await show_numbers(B, update, context)
            return True
        if purpose == "metric_name":
            state["name"] = raw[:60]
            context.user_data["bd_numbers"] = state
            await _num_prompt(B, update, context, "metric_value",
                              f"كم قيمة «{raw[:60]}» اليوم؟ اكتب الرقم:",
                              "What is today's value?")
            return True
        if purpose == "goal_metric":
            state["metric"] = raw[:60]
            context.user_data["bd_numbers"] = state
            await _num_prompt(B, update, context, "goal_target",
                              "الهدف كم؟ اكتب الرقم:",
                              "Goal target?")
            return True
        if purpose == "views_label":
            state["label"] = raw[:80]
            context.user_data["bd_numbers"] = state
            await _num_prompt(B, update, context, "views_value",
                              "كم مشاهداته؟ اكتب الرقم:",
                              "How many views?")
            return True
        value = _parse_number(raw)
        if value is None:
            await show_numbers(B, update, context, notice=_t(
                B, lang, "ما فهمت الرقم، اكتبه رقمًا فقط.",
                "Write the number only."))
            return True
        context.user_data.pop("bd_numbers", None)
        if purpose == "metric_value":
            await B._apply_stats_pending(update, context, ch, {
                "type": "metric", "name": state.get("name") or "رقم",
                "value": value}, lang)
        elif purpose == "views_value":
            await B._apply_stats_pending(update, context, ch, {
                "type": "views",
                "kind": state.get("kind") or "channel",
                "label": state.get("label") or "",
                "value": value}, lang)
        elif purpose == "correct_value":
            await B._apply_stats_pending(update, context, ch, {
                "type": "correct", "when": state.get("when") or "last",
                "value": value}, lang)
        elif purpose == "goal_target":
            await B._apply_stats_pending(update, context, ch, {
                "type": "goal",
                "metric": state.get("metric") or "مشاهدات",
                "target": value}, lang)
        elif purpose == "threshold_value":
            await B._apply_stats_pending(update, context, ch, {
                "type": "threshold", "value": value}, lang)
        else:
            await show_numbers(B, update, context)
        return True
    if flow == "__shortcut":
        state = context.user_data.get("bd_short") or {}
        purpose = state.get("purpose") or ""
        context.user_data.pop("bd", None)
        context.user_data.pop("state", None)
        if purpose == "shortcut_key":
            await _shortcut_prompt(
                B, update, context, "shortcut_value",
                f"«{raw[:60]}» تعني ماذا؟ اكتب الطلب كاملًا:",
                "What does it mean? Write the full request:",
                extra={"key": raw[:60]})
            return True
        if purpose == "shortcut_value":
            doc = _user_doc(B, uid)
            shortcuts = dict(doc.get("ai_shortcuts") or {}) \
                if isinstance(doc.get("ai_shortcuts"), dict) else {}
            _key = (state.get("key") or "").strip()
            if not _key:
                await show_shortcuts(B, update, context, notice=_t(
                    B, lang, "كلمة الاختصار فارغة، ما حفظت شيئًا.",
                    "Empty shortcut word; nothing saved."))
                return True
            _replaced = _key in shortcuts
            shortcuts[_key] = raw[:200]
            _dropped = max(0, len(shortcuts) - 20)
            doc["ai_shortcuts"] = dict(list(shortcuts.items())[-20:])
            B.store.put("users", str(uid), doc)
            context.user_data.pop("bd_short", None)
            await show_shortcuts(B, update, context, notice=_t(
                B, lang,
                "حفظت الاختصار لك وحدك."
                + (" واستبدلت القديم بنفس الكلمة." if _replaced
                   else "")
                + (f" وحذفت {_dropped} أقدم لبلوغ حد 20."
                   if _dropped else ""),
                "Shortcut saved for you."))
            return True
        if purpose == "alias_name":
            ch = _channel_by_id(B, uid, state.get("channel"))
            if not ch:
                await show_shortcuts(B, update, context)
                return True
            doc = _user_doc(B, uid)
            aliases = dict(doc.get("ai_aliases") or {}) \
                if isinstance(doc.get("ai_aliases"), dict) else {}
            aliases[raw[:60]] = ch["id"]
            doc["ai_aliases"] = dict(list(aliases.items())[-20:])
            B.store.put("users", str(uid), doc)
            context.user_data.pop("bd_short", None)
            await show_shortcuts(B, update, context, notice=_t(
                B, lang,
                f"تمام: «قناة {raw[:60]}» تعني {ch.get('title')}.",
                "Nickname saved."))
            return True
        await show_shortcuts(B, update, context)
        return True
    if flow == "__owner_miss_search":
        if B.user_role(uid) != "owner":
            context.user_data.pop("bd", None)
            context.user_data.pop("state", None)
            await B.deny(update, context)
            return True
        context.user_data["bd_miss_q"] = raw[:100]
        context.user_data.pop("bd", None)
        context.user_data.pop("state", None)
        await owner_misses(B, update, context)
        return True
    if flow == "__owner":
        if B.user_role(uid) != "owner":
            context.user_data.pop("bd", None)
            context.user_data.pop("state", None)
            await B.deny(update, context)
            return True
        state = context.user_data.get("bd_owner") or {}
        purpose = state.get("purpose") or ""
        context.user_data.pop("bd", None)
        context.user_data.pop("state", None)
        value = _parse_number(raw)
        if purpose == "miss_teach":
            doc = B.store.get("ai_misses",
                              state.get("miss_id") or "")
            sentence = _clean((doc or {}).get("text"), 300) \
                if isinstance(doc, dict) else ""
            meaning = _clean(raw, 200)
            if not sentence or not meaning:
                await owner_misses(B, update, context, notice=_t(
                    B, lang, "ما علمت شيئًا: الجملة أو المعنى فارغ.",
                    "Nothing taught: empty sentence or meaning."))
                return True
            target_uid = core.safe_int(doc.get("user_id")) or uid
            user_doc = B.store.get("users", str(target_uid)) or {
                "id": str(target_uid)}
            if not isinstance(user_doc, dict):
                user_doc = {"id": str(target_uid)}
            shortcuts = dict(user_doc.get("ai_shortcuts") or {}) \
                if isinstance(user_doc.get("ai_shortcuts"), dict) \
                else {}
            shortcuts[sentence[:300]] = meaning
            dropped = max(0, len(shortcuts) - 20)
            user_doc["ai_shortcuts"] = dict(
                list(shortcuts.items())[-20:])
            B.store.put("users", str(target_uid), user_doc)
            doc["taught_meaning"] = meaning
            doc["taught_by"] = uid
            doc["taught_at"] = core.iso(datetime.now(timezone.utc))
            B.store.put("ai_misses", doc["id"], doc)
            context.user_data.pop("bd_owner", None)
            await owner_misses(B, update, context, notice=_t(
                B, lang,
                f"علمتها: «{sentence[:80]}» تعني «{meaning}»، "
                f"محفوظة اختصارًا لصاحبها ({target_uid}) وحده."
                + (f" وحذفت {dropped} اختصارًا أقدم لبلوغ حد 20."
                   if dropped else ""),
                "Taught and saved for that user only."))
            return True
        if purpose == "bulk_person":
            if not value:
                await show_owner(B, update, context, notice=_t(
                    B, lang, "اكتب رقم المستخدم فقط.",
                    "Write the user ID only."))
                return True
            rows = [[_btn(_t(B, lang, f"خلال {d} أيام",
                             f"Within {d} days"),
                          f"bd:owner_bulk_days:{value}:{d}")
                     for d in (1, 7, 30, 365)],
                    _back_row(B, lang, "bd:owner")]
            await _show(B, update, context,
                        _t(B, lang, "حذف مجدولات شخص معين",
                           "Delete a person's scheduled"),
                        _t(B, lang,
                           f"مجدولات {value} في قنواتك خلال كم؟",
                           f"Scheduled posts of {value} within?"),
                        rows)
            return True
        if purpose == "stop_channel":
            target = raw.strip()
            for ch in jabal_actions.canonical_channels(B):
                if str(ch.get("chat_id")) == target \
                        or ch.get("id") == target \
                        or (ch.get("username") or "").lower() \
                        == target.lstrip("@").lower():
                    await jabal_actions.owner_emergency_preview(
                        B, update, context, "channel", ch["id"])
                    return True
            await show_owner(B, update, context, notice=_t(
                B, lang, "ما لقيت قناة بهذا المعرف.",
                "No channel with that ID."))
            return True
        if purpose == "stop_user":
            if not value:
                await show_owner(B, update, context)
                return True
            await jabal_actions.owner_emergency_preview(
                B, update, context, "user", value)
            return True
        if purpose == "resume_user":
            if not value:
                await show_owner(B, update, context); return True
            doc = B.store.get("users", str(value)) or {}
            if not (isinstance(doc,dict) and doc.get("emergency_stopped_user")):
                await show_owner(B, update, context, notice=_t(B,lang,"هذا المستخدم غير موقوف طارئًا، فما فككت حظرًا عاديًا.","Not emergency-stopped; ordinary ban untouched."))
                return True
            token=secrets.token_hex(4)
            context.user_data["bd_owner_resume"]={"token":token,"kind":"user","target":value}
            rows=[[_btn(_t(B,lang,"تأكيد الاستئناف","Confirm resume"),f"bd:owner_resume_do:{token}"),_btn(_t(B,lang,"إلغاء","Cancel"),"bd:owner_resume")],_back_row(B,lang,"bd:owner_resume")]
            await _show(B, update, context, _t(B,lang,"استئناف مستخدم","Resume user"), _t(B,lang,f"استئناف المستخدم {value} من الإيقاف الطارئ؟ ما نفذت شيئًا بعد.","Resume this user? Nothing ran yet."), rows)
            return True
        await show_owner(B, update, context)
        return True
    if flow == "__group_member":
        state = context.user_data.get("bd_group") or {}
        context.user_data.pop("bd", None)
        context.user_data.pop("state", None)
        ch = _channel_by_id(B, uid, state.get("channel"))
        action = state.get("action") or ""
        if not ch or action not in group_commands.ACTIONS:
            await show_group(B, update, context)
            return True
        rank = jabal_actions.channel_rank(B, ch, uid)
        if not group_commands.rank_at_least(
                rank, group_commands.min_rank(ch, action)):
            await show_group(B, update, context, notice=_t(
                B, lang, "رتبتك لا تسمح بهذا الإجراء، فما بحثت "
                "عن العضو ولا نفذت شيئًا.",
                "Your rank does not allow this action."))
            return True
        hits, _kind = _resolve_group_member(B, ch, raw)
        hits = [h for h in hits if h["id"] != uid][:10]
        if not hits:
            await show_group(B, update, context, notice=_t(
                B, lang,
                "ما عرفت العضو من الاسم أو اليوزر: البوت ما "
                "يقدر يجيب قائمة أعضاء المجموعة من تلجرام، "
                "ويعرف فقط من له سجل عند المجموعة أو حساب "
                "معروف عنده. اكتب رقم العضو، أو رد على رسالته "
                "في المجموعة بكلمة «إجراءات». ما نفذت شيئًا.",
                "I could not resolve that name/username: bots "
                "cannot list group members. Use the member ID "
                "or reply «actions» to their message."))
            return True
        if len(hits) > 1:
            rows = [[_btn(
                (h["name"] or "عضو")
                + (f" (@{h['username']})" if h["username"] else "")
                + f" • {h['id']}",
                f"bd:grouptarget:{state.get('token')}:{h['id']}")]
                for h in hits]
            rows.append(_back_row(B, lang, "bd:group"))
            await _show(B, update, context,
                        _t(B, lang, "إجراءات على عضو",
                           "Member actions"),
                        _t(B, lang,
                           "فيه أكثر من عضو يطابق، اختر المقصود "
                           "برقمه أو يوزره:",
                           "Several members match; pick by ID "
                           "or username:"), rows)
            return True
        state["target_id"] = hits[0]["id"]
        state["target_name"] = hits[0]["name"] or (
            "@" + hits[0]["username"] if hits[0]["username"]
            else "")
        state["seconds_set"] = False
        state["reason"] = None
        context.user_data["bd_group"] = state
        await _group_next(B, update, context)
        return True
    if flow == "__group_reason":
        state = context.user_data.get("bd_group") or {}
        context.user_data.pop("bd", None)
        context.user_data.pop("state", None)
        state["reason"] = _clean_group_reason(raw)
        context.user_data["bd_group"] = state
        await _group_next(B, update, context)
        return True
    if flow == "__group_duration":
        state = context.user_data.get("bd_group") or {}
        context.user_data.pop("bd", None)
        context.user_data.pop("state", None)
        action = state.get("action") or ""
        seconds, _reason = group_commands.parse_duration(raw, 0)
        if not group_commands.has_explicit_duration(raw) or (
                seconds is None and action != "ban"):
            await show_group(B, update, context, notice=_t(
                B, lang,
                "ما فهمت المدة. اكتبها مثل: 45 دقيقة أو "
                "3 أيام أو أسبوعين. ما نفذت شيئًا.",
                "Type a duration like 45 minutes or 3 days."))
            return True
        state["seconds"] = 0 if seconds is None else max(
            60, min(365 * 86400, seconds))
        state["seconds_set"] = True
        context.user_data["bd_group"] = state
        await _group_next(B, update, context)
        return True
    return False


def _wizard_tag_ok(context, parts):
    bd=_bd(context)
    return (len(parts)>=4 and bd.get("nonce")
            and parts[2]==str(bd.get("nonce"))
            and parts[3]==str(bd.get("step") or 0))


def _flow_back(key):
    """Parent menu of each guided flow, matching the menu whose
    button starts it (content / publish / audience / sched)."""
    content = {"write_post", "many_posts", "month_plan",
               "seasonal", "series", "daily_rephrase",
               "two_versions", "weekly_digest", "welcome",
               "stronger_title", "shorten", "rewrite_pending",
               "merge", "reorder", "quote_image", "style_caption",
               "analyze", "ideas", "daily_suggestion",
               "comment_reply", "translate_text",
               "classify_library", "review_post", "recycle",
               "repeat_published", "set_caption",
               "reschedule_one", "stronger_last"}
    publish = {"conditional", "two_options", "celebration",
               "vacation", "event", "poll", "reminder",
               "signature", "pause", "resume", "announce_all",
               "copy_settings", "alerts", "low_alert",
               "silence_alert", "story"}
    audience = {"contest", "contest_winner", "ad_price",
                "ad_profile", "compare", "best_time",
                "stats_export", "stats_format", "stats_section"}
    sched = {"review_all", "hashtags_all", "copy_schedule",
             "translate_scheduled"}
    if key in content:
        return "bd:content"
    if key in publish:
        return "bd:publish"
    if key in audience:
        return "bd:audience"
    if key in sched:
        return "bd:sched"
    return "bd:home"



async def show_last_target(B, update, context):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    channels = _own_channels(B, uid)
    page_items, page, pages = _paginate(
        channels, _page_of(context, "lasttarget"))
    rows = [[_btn(_channel_label(ch, channels),
                  f"bd:lasttarget:{ch['id']}")]
            for ch in page_items]
    rows += _page_nav(B, lang, page, pages, "bd:pg:lasttarget")
    rows.append(_back_row(B, lang, "bd:lastpost"))
    await _show(B, update, context,
                _t(B, lang, "ترجمة آخر منشور",
                   "Translate last post"),
                _t(B, lang, "ينشر المترجم في أي قناة؟",
                   "Publish the translation where?"), rows)


async def show_filter_channels(B, update, context):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    channels = _own_channels(B, uid)
    page_items, page, pages = _paginate(
        channels, _page_of(context, "filter"))
    rows = [[_btn(_t(B, lang, "كل القنوات", "All channels"),
                  "bd:fset:channel:")]]
    rows += [[_btn(_channel_label(ch, channels),
                   f"bd:fset:channel:{ch['id']}")]
             for ch in page_items]
    rows += _page_nav(B, lang, page, pages, "bd:pg:filter")
    rows.append(_back_row(B, lang, "bd:filter"))
    await _show(B, update, context,
                _t(B, lang, "تصفية وتحديد بشرط",
                   "Filter by condition"),
                _t(B, lang, "اختر القناة:", "Pick the channel:"),
                rows)


async def show_alias_pick(B, update, context):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    channels = _own_channels(B, uid)
    page_items, page, pages = _paginate(
        channels, _page_of(context, "alias"))
    rows = [[_btn(_channel_label(ch, channels),
                  f"bd:aliaschan:{ch['id']}")]
            for ch in page_items]
    rows += _page_nav(B, lang, page, pages, "bd:pg:alias")
    rows.append(_back_row(B, lang, "bd:shortcuts"))
    await _show(B, update, context,
                _t(B, lang, "اسم مختصر لقناة",
                   "Channel nickname"),
                _t(B, lang, "لأي قناة؟", "Which channel?"), rows)


async def show_story_channels(B, update, context):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    channels = _own_channels(B, uid)
    page_items, page, pages = _paginate(
        channels, _page_of(context, "story"))
    rows = [[_btn(_channel_label(ch, channels),
                  f"bd:storychan:{ch['id']}")]
            for ch in page_items]
    rows += _page_nav(B, lang, page, pages, "bd:pg:story")
    rows.append(_back_row(B, lang, "bd:publish"))
    await _show(B, update, context,
                _t(B, lang, "منشور مثبت بدل الستوري",
                   "Pinned post instead of a story"),
                _t(B, lang, "ينشر ويثبت في أي قناة؟"
                   if channels else
                   "ما عندك قناة مضافة بعد، أضف قناة أولًا.",
                   "Publish and pin in which channel?"
                   if channels else "No channel added yet."), rows)


# ------------------------------------------------------------ dispatch
async def on_callback(B, update, context, data):
    """All bd: taps in private chat. Returns True when handled."""
    uid = update.effective_user.id
    lang = _lang(B, uid)
    parts = data.split(":")
    head = parts[1] if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""
    arg2 = parts[3] if len(parts) > 3 else ""
    rest = ":".join(parts[2:])
    if head in ("gact", "gdur"):
        return await group_callback(B, update, context, data)
    if head == "home":
        await show_home(B, update, context)
    elif head == "content":
        await show_content(B, update, context)
    elif head == "publish":
        await show_publish(B, update, context)
    elif head == "audience":
        await show_audience(B, update, context)
    elif head == "sched":
        await show_sched(B, update, context)
    elif head == "support":
        await show_support(B, update, context)
    elif head == "group":
        await show_group(B, update, context)
    elif head == "groupch":
        await group_pick_action(B, update, context, arg)
    elif head in ("groupact","groupslow","groupdur","groupconfirm",
                  "grouptarget","groupreason","groupdurcustom",
                  "groupdo"):
        state = context.user_data.get("bd_group") or {}
        token = arg
        action = arg2 if head != "groupslow" else "slow"
        ch = _channel_by_id(B, uid, state.get("channel"))
        if not ch or not state.get("token") or token != state.get("token"):
            await show_group(B, update, context, notice=_t(B, lang, "هذا الزر قديم، اختر المجموعة من جديد.", "Old button; pick the group again."))
        elif not group_commands.commands_enabled(ch):
            await show_group(B, update, context, notice=_t(B, lang, "أوامر المجموعة معطلة في إعداداتها، ما نفذت شيئًا.", "Group commands are off; nothing ran."))
        elif head == "groupact" and action in _GROUP_WHOLE_ACTIONS and action != "slow":
            ok = await _run_group_action(B, update, context, ch, state.get("chat_id"), uid, action)
            context.user_data.pop("bd_group", None)
            await show_group(B, update, context, notice=_t(B, lang, "نفذت الإجراء في المجموعة وسجلته." if ok else "ما تنفذ الإجراء؛ شيّك رتبتك وإعدادات الأوامر.", "Action ran and was logged." if ok else "Action did not run; check rank/settings."))
        elif head == "groupact" and action == "slow":
            rows, row = [], []
            for seconds in group_commands.SLOW_ALLOWED:
                row.append(_btn(f"{seconds} ثانية", f"bd:groupslow:{token}:{seconds}"))
                if len(row) == 3: rows.append(row); row=[]
            if row: rows.append(row)
            rows.append(_back_row(B, lang, "bd:group"))
            await _show(B, update, context, _t(B, lang, "الوضع البطيء", "Slow mode"), _t(B, lang, "رسالة كل كم ثانية؟", "One message every how many seconds?"), rows)
        elif head == "groupslow":
            seconds = int(arg2) if arg2.isdigit() else 60
            ok = await _run_group_action(B, update, context, ch, state.get("chat_id"), uid, "slow", seconds=seconds)
            context.user_data.pop("bd_group", None)
            await show_group(B, update, context, notice=_t(B, lang, "نفذت الوضع البطيء." if ok else "ما تنفذ؛ شيّك رتبتك وإعدادات الأوامر.", "Slow mode set." if ok else "Did not run."))
        elif head == "grouptarget":
            target = int(arg2) if arg2.isdigit() else 0
            hits, _k = _resolve_group_member(B, ch, str(target))
            if not target:
                await show_group(B, update, context)
            else:
                cand = _group_candidates(B, ch).get(target) or {}
                state["target_id"] = target
                state["target_name"] = cand.get("name") or (
                    "@" + cand["username"]
                    if cand.get("username") else "")
                state["seconds_set"] = False
                state["reason"] = None
                context.user_data["bd_group"] = state
                await _group_next(B, update, context)
        elif head == "groupdur":
            target = int(parts[4]) if len(parts)>4 and parts[4].isdigit() else 0
            seconds = int(parts[5]) if len(parts)>5 and parts[5].isdigit() else None
            if not target or seconds is None or \
                    target != state.get("target_id"):
                await show_group(B, update, context, notice=_t(B, lang, "هذا الزر قديم، اختر العضو من جديد.", "Old button; pick the member again."))
            else:
                state["seconds"] = seconds
                state["seconds_set"] = True
                context.user_data["bd_group"] = state
                await _group_next(B, update, context)
        elif head == "groupdurcustom":
            context.user_data["bd"] = {"flow": "__group_duration"}
            context.user_data["state"] = "bd_input"
            await _show(B, update, context, _t(B, lang, "إجراءات على عضو", "Member actions"), _t(B, lang, "اكتب المدة، مثل: 45 دقيقة أو 3 أيام أو أسبوعين:", "Type the duration, e.g. 45 minutes or 3 days:"), [[_btn(_t(B, lang, "إلغاء", "Cancel"), "bd:cancel:bd:group")], _back_row(B, lang, "bd:group")])
        elif head == "groupreason":
            if arg2 == "type":
                context.user_data["bd"] = {"flow": "__group_reason"}
                context.user_data["state"] = "bd_input"
                await _show(B, update, context, _t(B, lang, "إجراءات على عضو", "Member actions"), _t(B, lang, "اكتب السبب باختصار:", "Type the reason briefly:"), [[_btn(_t(B, lang, "إلغاء", "Cancel"), "bd:cancel:bd:group")], _back_row(B, lang, "bd:group")])
            else:
                state["reason"] = ""
                context.user_data["bd_group"] = state
                await _group_next(B, update, context)
        elif head in ("groupconfirm", "groupdo"):
            # One-shot: state consumed before running; a double
            # tap or old confirm cannot execute twice.  Old
            # groupconfirm buttons only reach here with the
            # token-bound state still present.
            pending = dict(state)
            context.user_data.pop("bd_group", None)
            act = pending.get("action") or ""
            target = pending.get("target_id") or 0
            ok = bool(target and act in group_commands.ACTIONS
                      and await _run_group_action(
                          B, update, context, ch,
                          pending.get("chat_id"), uid, act,
                          target_id=target,
                          target_name=pending.get(
                              "target_name") or "",
                          seconds=pending.get("seconds"),
                          reason=pending.get("reason") or ""))
            await show_group(B, update, context, notice=_t(B, lang, "نفذت الإجراء في المجموعة وسجلته." if ok else "ما تنفذ الإجراء؛ شيّك الرقم ورتبتك.", "Action ran and was logged." if ok else "Action did not run."))
        elif action in group_commands.ACTIONS:
            state["action"] = action
            state.pop("target_id", None)
            state.pop("target_name", None)
            state["seconds_set"] = False
            state["reason"] = None
            context.user_data["bd_group"] = state
            context.user_data["bd"] = {"flow": "__group_member"}
            context.user_data["state"] = "bd_input"
            await _show(B, update, context, _t(B, lang, "إجراءات على عضو", "Member actions"), _t(B, lang, "اكتب رقم العضو أو يوزره @username أو اسمه إن كان له سجل عند المجموعة. أو رد على رسالته في المجموعة بكلمة «إجراءات» فتفتح لوحة جاهزة باسمه.", "Write the member ID, @username, or name if known to the group, or reply «actions» to their message."), [[_btn(_t(B, lang, "إلغاء", "Cancel"), "bd:cancel:bd:group")], _back_row(B, lang, "bd:group")])
        else:
            await show_group(B, update, context)
    elif head == "pg":
        screen = arg
        _set_page(context, screen,
                  int(arg2) if arg2.isdigit() else 0)
        if screen == "waiting":
            await show_waiting(B, update, context)
        elif screen == "story":
            await show_story_channels(B, update, context)
        elif screen == "media":
            await media_ask(B, update, context)
        elif screen == "last":
            await last_pick(B, update, context,
                            _bd(context).get("action") or "")
        elif screen == "lasttarget":
            await show_last_target(B, update, context)
        elif screen == "filter":
            await show_filter_channels(B, update, context)
        elif screen == "recur":
            await show_recur(B, update, context)
        elif screen == "numbers":
            await numbers_pick_channel(
                B, update, context,
                _num_state(context).get("action") or "")
        elif screen == "group":
            await show_group(B, update, context)
        elif screen == "alias":
            await show_alias_pick(B, update, context)
        else:
            await show_home(B, update, context)
    elif head == "flow":
        await start_flow(B, update, context, arg, back=_flow_back(arg))
    elif head == "req":
        await start_flow(B, update, context, arg, back="bd:sched")
    elif head == "copysched":
        await start_flow(B, update, context, "copy_schedule",
                         back="bd:sched")
    elif head == "transched":
        await start_flow(B, update, context, "translate_scheduled",
                         back="bd:sched")
    elif head in ("val","chan","skip","custom","backstep",
                  "wpage","wsearch","wclear"):
        if not _wizard_tag_ok(context, parts):
            await ask_step(B, update, context)
        elif head == "wpage":
            bd = _bd(context)
            bd["page"] = int(parts[4]) if len(parts) > 4 \
                and parts[4].isdigit() else 0
            context.user_data["bd"] = bd
            await ask_step(B, update, context)
        elif head == "wclear":
            bd = _bd(context)
            bd.pop("query", None)
            bd.pop("searching", None)
            bd["page"] = 0
            context.user_data["bd"] = bd
            await ask_step(B, update, context)
        elif head == "wsearch":
            bd = _bd(context)
            bd["searching"] = True
            context.user_data["bd"] = bd
            context.user_data["state"] = "bd_input"
            await _show(B, update, context,
                        _t(B, lang, "بحث", "Search"),
                        _t(B, lang,
                           "اكتب كلمة من الاسم أو النص أو اليوزر، "
                           "أو اكتب: الكل لعرض الكل:",
                           "Type part of the name, text or "
                           "username, or: all"),
                        [[_btn(_t(B, lang, "إلغاء", "Cancel"),
                               f"bd:wclear:{parts[2]}:{parts[3]}")],
                         _back_row(B, lang,
                                   bd.get("back") or "bd:home")])
        elif head == "val":
            _flow, _field, _step = _flow_field(context)
            if _field and _field["kind"] in ("post", "published"):
                _pos = int(parts[4]) if len(parts) > 4 \
                    and parts[4].isdigit() else 0
                _posts = B.ai_own_published(uid, limit=200) \
                    if _field["kind"] == "published" \
                    else B.ai_own_pending(uid)
                if not 1 <= _pos <= len(_posts):
                    await ask_step(B, update, context)
                    return True
                bd = _bd(context)
                _vals = bd.get("vals") if isinstance(
                    bd.get("vals"), dict) else {}
                _vals[_field["key"] + "_id"] = \
                    _posts[_pos - 1].get("id")
                bd["vals"] = _vals
                context.user_data["bd"] = bd
            await _advance(B, update, context, ":".join(parts[4:]))
        elif head == "chan":
            target = parts[4] if len(parts)>4 else ""
            if target == "all":
                await _advance(B, update, context, "__all__")
            else:
                ch = _channel_by_id(B, uid, target)
                if not ch:
                    await ask_step(B, update, context)
                else:
                    _flow, _field, _step = _flow_field(context)
                    if _field:
                        bd = _bd(context)
                        _vals = bd.get("vals") if isinstance(
                            bd.get("vals"), dict) else {}
                        _vals[_field["key"] + "_id"] = ch["id"]
                        bd["vals"] = _vals
                        context.user_data["bd"] = bd
                    await _advance(B, update, context,
                                   _channel_ref(B, uid, ch))
        elif head == "skip":
            await _advance(B, update, context, "")
        elif head == "custom":
            bd = _bd(context); bd["custom"] = True
            context.user_data["bd"] = bd
            context.user_data["state"] = "bd_input"
            _back = bd.get("back") or "bd:home"
            await _show(B, update, context, _t(B, lang, "أدوات بالأزرار", "Button tools"), _t(B, lang, "اكتب القيمة بنفسك:", "Type the value:"), [[_btn(_t(B, lang, "إلغاء", "Cancel"), f"bd:cancel:{_back}")], _back_row(B, lang, _back)])
        else:
            bd = _bd(context); step = bd.get("step")
            bd["step"] = max(0, (step if isinstance(step,int) else 1)-1)
            context.user_data["bd"] = bd
            context.user_data.pop("state", None)
            await ask_step(B, update, context)
    elif head == "cancel":
        context.user_data.pop("bd", None)
        context.user_data.pop("bd_media_request", None)
        if context.user_data.get("state") in ("bd_input","ai_photo_wait"):
            context.user_data.pop("state", None)
        target = rest or "bd:home"
        if target == "bd:home":
            await show_home(B, update, context)
        elif target == "bd:numbers":
            await show_numbers(B, update, context)
        elif target == "bd:shortcuts":
            await show_shortcuts(B, update, context)
        elif target == "bd:owner":
            await show_owner(B, update, context)
        elif target == "bd:group":
            await show_group(B, update, context)
        elif target == "bd:compound":
            await show_compound(B, update, context)
        elif target == "bd:media":
            await show_media(B, update, context)
        elif target == "bd:lastpost":
            await show_lastpost(B, update, context)
        elif target == "bd:content":
            await show_content(B, update, context)
        elif target == "bd:publish":
            await show_publish(B, update, context)
        elif target == "bd:audience":
            await show_audience(B, update, context)
        elif target == "bd:sched":
            await show_sched(B, update, context)
        elif target == "bd:filter":
            await show_filter(B, update, context)
        elif target == "bd:multi":
            await show_multi(B, update, context)
        elif target == "bd:recur":
            await show_recur(B, update, context)
        else:
            await show_home(B, update, context)
    elif head == "media":
        await show_media(B, update, context)
    elif head == "media_one":
        await media_start(B, update, context)
    elif head == "mchan":
        bd = _bd(context)
        vals = bd.get("vals") or {}
        ch = _channel_by_id(B, uid, arg)
        vals["channel"] = _channel_ref(B, uid, ch) if ch else ""
        vals["channel_id"] = ch["id"] if ch else ""
        bd["vals"] = vals
        bd["step"] = 1
        context.user_data["bd"] = bd
        await media_ask(B, update, context)
    elif head == "mval":
        bd = _bd(context)
        vals = bd.get("vals") or {}
        step = bd.get("step") if isinstance(bd.get("step"), int) else 1
        vals["when" if step == 1 else "style"] = rest
        bd["vals"] = vals
        bd["step"] = step + 1
        context.user_data["bd"] = bd
        await media_ask(B, update, context)
    elif head == "lastpost":
        await show_lastpost(B, update, context)
    elif head == "last":
        await last_pick(B, update, context, arg)
    elif head == "lastchan":
        await last_chosen(B, update, context, arg)
    elif head == "lastlang":
        bd = _bd(context)
        vals = dict(bd.get("vals") or {})
        vals["language"] = rest
        context.user_data["bd"] = {"flow": "__last_translate",
                                   "step": 1, "vals": vals,
                                   "back": "bd:lastpost"}
        await show_last_target(B, update, context)
    elif head == "lasttarget":
        bd = _bd(context)
        vals = bd.get("vals") or {}
        target = _channel_by_id(B, uid, arg)
        context.user_data.pop("bd", None)
        if not target:
            await show_lastpost(B, update, context)
        else:
            await B.ai_request_received(
                update, context,
                f"ترجم آخر منشور في قناة "
                f"«{_quote(vals.get('channel'))}» إلى "
                f"{vals.get('language') or 'الإنجليزية'} وانشره في "
                f"قناة «{_quote(_channel_ref(B, uid, target))}»")
    elif head == "filter":
        await show_filter(B, update, context)
    elif head == "fclear":
        context.user_data.pop("bd_filter", None)
        await show_filter(B, update, context)
    elif head == "ffirst":
        crit = _filter_criteria(context)
        crit["except_first"] = not crit["except_first"]
        context.user_data["bd_filter"] = crit
        await show_filter(B, update, context)
    elif head in ("fchan", "fkind", "fday"):
        rows = []
        if head == "fchan":
            await show_filter_channels(B, update, context)
            return True
        elif head == "fkind":
            for value, ar, en in _KIND_LABELS:
                rows.append([_btn(_t(B, lang, ar, en),
                                  f"bd:fset:kind:{value}")])
        else:
            row = []
            for value, ar, en in _DAY_LABELS:
                row.append(_btn(_t(B, lang, ar, en),
                                f"bd:fset:day:{value}"))
                if len(row) == 3:
                    rows.append(row)
                    row = []
            if row:
                rows.append(row)
        rows.append(_back_row(B, lang, "bd:filter"))
        await _show(B, update, context,
                    _t(B, lang, "تصفية وتحديد بشرط",
                       "Filter by condition"),
                    _t(B, lang, "اختر:", "Pick:"), rows)
    elif head == "fset":
        crit = _filter_criteria(context)
        if arg in ("channel", "kind", "day"):
            crit[arg] = arg2
            context.user_data["bd_filter"] = crit
        await show_filter(B, update, context)
    elif head in ("fword", "fexcept"):
        key = "word" if head == "fword" else "except_word"
        context.user_data["bd"] = {"flow": "__filter_word",
                                   "key": key}
        context.user_data["state"] = "bd_input"
        await _show(B, update, context,
                    _t(B, lang, "تصفية وتحديد بشرط",
                       "Filter by condition"),
                    _t(B, lang,
                       "اكتب كلمة في نص المنشور (فارغ للإلغاء):"
                       if key == "word" else
                       "استثنِ ما فيه كلمة:",
                       "Type a word in the post text:"),
                    [[_btn(_t(B, lang, "إلغاء", "Cancel"),
                           "bd:cancel:bd:home")],
                     _back_row(B, lang, "bd:filter")])
    elif head == "selact":
        await sel_action(B, update, context, arg)
    elif head == "selshift":
        ids = context.user_data.get("bd_sel_ids") or []
        posts = [p for p in B.pending_posts(uid) if p["id"] in ids]
        if arg == "custom":
            context.user_data["bd"] = {"flow": "__sel_hours"}
            context.user_data["state"] = "bd_input"
            await _show(B, update, context,
                        _t(B, lang, "إزاحة المطابق", "Shift matching"),
                        _t(B, lang,
                           "اكتب عدد الساعات (سالب للتقديم):",
                           "Hours (negative = earlier):"),
                        [[_btn(_t(B, lang, "إلغاء", "Cancel"),
                               "bd:cancel:bd:home")],
                         _back_row(B, lang, "bd:filter")])
        elif posts:
            try:
                hours = int(arg)
            except ValueError:
                hours = 0
            await _sel_preview(B, update, context, "shift", posts,
                               hours=max(-8760, min(8760, hours)))
        else:
            await show_filter(B, update, context)
    elif head == "seldo":
        await sel_execute(B, update, context, arg)
    elif head == "shift":
        await show_shift(B, update, context)
    elif head == "shiftall":
        crit = {"channel": "", "kind": "", "day": "" if arg == "all"
                else arg, "word": "", "except_first": False,
                "except_word": ""}
        context.user_data["bd_filter"] = crit
        await sel_action(B, update, context, "shift")
    elif head == "redistscope":
        context.user_data["bd_redist_scope"] = \
            "filter" if arg == "filter" else "all"
        await show_redist_days(B, update, context)
    elif head == "redist":
        if not arg:
            await show_redist(B, update, context)
        elif arg == "custom":
            context.user_data["bd"] = {"flow": "__redist_days"}
            context.user_data["state"] = "bd_input"
            await _show(B, update, context,
                        _t(B, lang, "إعادة توزيع كل مدة",
                           "Redistribute"),
                        _t(B, lang, "اكتب عدد الأيام بين كل منشور:",
                           "Days between posts:"),
                        [[_btn(_t(B, lang, "إلغاء", "Cancel"),
                               "bd:cancel:bd:sched")],
                         _back_row(B, lang, "bd:redist")])
        else:
            days = max(1, min(365, int(arg))) if arg.isdigit() else 1
            rows = [[_btn(f"{hour}:00",
                          f"bd:redisthour:{days}:{hour}")
                     for hour in (8, 12, 16, 20, 22)],
                    _back_row(B, lang, "bd:redist")]
            await _show(B, update, context,
                        _t(B, lang, "إعادة توزيع كل مدة",
                           "Redistribute"),
                        _t(B, lang, "في أي ساعة؟", "At what hour?"),
                        rows)
    elif head == "redisthour":
        days = max(1, min(365, int(arg))) if arg.isdigit() else 1
        hour = max(0, min(23, int(arg2))) if arg2.isdigit() else 20
        scope = context.user_data.get("bd_redist_scope")
        source = filter_posts(B, uid, _filter_criteria(context)) \
            if scope == "filter" else B.pending_posts(uid)
        posts = _allowed_posts(B, uid, source, "redist")
        if not posts:
            await show_sched(B, update, context, notice=_t(
                B, lang, "ما فيه منشورات في النطاق المختار.",
                "No posts in the chosen scope."))
        else:
            await _sel_preview(B, update, context, "redist", posts,
                               days=days, hour=hour)
    elif head == "selredist":
        ids = context.user_data.get("bd_sel_ids") or []
        posts = _allowed_posts(
            B, uid, [p for p in B.pending_posts(uid)
                     if p["id"] in ids], "redist")
        if arg == "custom":
            context.user_data["bd"] = {"flow": "__selredist_days"}
            context.user_data["state"] = "bd_input"
            await _show(B, update, context,
                        _t(B, lang, "إعادة توزيع المطابق",
                           "Redistribute matching"),
                        _t(B, lang, "اكتب عدد الأيام بين كل منشور:",
                           "Days between posts:"),
                        [[_btn(_t(B, lang, "إلغاء", "Cancel"),
                               "bd:cancel:bd:filter")],
                         _back_row(B, lang, "bd:filter")])
        elif posts and arg.isdigit():
            days = max(1, min(365, int(arg)))
            rows = [[_btn(f"{hour}:00",
                          f"bd:selredisthour:{days}:{hour}")
                     for hour in (8, 12, 16, 20, 22)],
                    _back_row(B, lang, "bd:filter")]
            await _show(B, update, context,
                        _t(B, lang, "إعادة توزيع المطابق",
                           "Redistribute matching"),
                        _t(B, lang, "في أي ساعة؟", "At what hour?"),
                        rows)
        else:
            await show_filter(B, update, context)
    elif head == "selredisthour":
        ids = context.user_data.get("bd_sel_ids") or []
        posts = _allowed_posts(
            B, uid, [p for p in B.pending_posts(uid)
                     if p["id"] in ids], "redist")
        days = max(1, min(365, int(arg))) if arg.isdigit() else 1
        hour = max(0, min(23, int(arg2))) if arg2.isdigit() else 20
        if posts:
            await _sel_preview(B, update, context, "redist", posts,
                               days=days, hour=hour)
        else:
            await show_filter(B, update, context)
    elif head == "compound":
        await show_compound(B, update, context)
    elif head == "cmpadd":
        await compound_add(B, update, context)
    elif head == "cmptype":
        await compound_type(B, update, context, arg)
    elif head == "cmppage":
        comp = _cmp(context)
        comp["draft"]["page"] = int(arg2) if arg2.isdigit() else 0
        context.user_data["bd_comp"] = comp
        await compound_type(B, update, context, arg)
    elif head == "cmpsearch":
        comp = _cmp(context)
        if not comp["draft"].get("kind"):
            await show_compound(B, update, context)
        else:
            context.user_data["bd"] = {"flow": "__compound_search"}
            context.user_data["state"] = "bd_input"
            await _show(B, update, context,
                        _t(B, lang, "بحث", "Search"),
                        _t(B, lang,
                           "اكتب كلمة من النص أو الاسم أو اليوزر، "
                           "أو اكتب: الكل لعرض الكل:",
                           "Type part of the text, name or "
                           "username, or: all"),
                        [[_btn(_t(B, lang, "إلغاء", "Cancel"),
                               "bd:cmpclearq")],
                         _back_row(B, lang, "bd:compound")])
    elif head == "cmpclearq":
        comp = _cmp(context)
        kind = comp["draft"].get("kind") or ""
        comp["draft"].pop("query", None)
        comp["draft"]["page"] = 0
        context.user_data["bd_comp"] = comp
        context.user_data.pop("bd", None)
        if context.user_data.get("state") == "bd_input":
            context.user_data.pop("state", None)
        if kind:
            await compound_type(B, update, context, kind)
        else:
            await show_compound(B, update, context)
    elif head == "cmppost":
        await compound_post(B, update, context, arg)
    elif head == "cmpchan":
        await compound_chan(B, update, context, arg)
    elif head == "cmphours":
        comp = _cmp(context)
        comp["draft"]["hours"] = int(arg) if arg.lstrip("-").isdigit() \
            else 0
        context.user_data["bd_comp"] = comp
        await _compound_commit(B, update, context)
    elif head == "cmpdays":
        comp = _cmp(context)
        comp["draft"]["days"] = int(arg) if arg.isdigit() else 7
        context.user_data["bd_comp"] = comp
        await _compound_commit(B, update, context)
    elif head == "cmpwhen":
        comp = _cmp(context)
        comp["draft"]["when"] = rest
        context.user_data["bd_comp"] = comp
        await _compound_commit(B, update, context)
    elif head == "cmppop":
        comp = _cmp(context)
        if comp["steps"]:
            comp["steps"].pop()
        context.user_data["bd_comp"] = comp
        await show_compound(B, update, context)
    elif head == "cmpclear":
        context.user_data.pop("bd_comp", None)
        await show_compound(B, update, context)
    elif head == "cmppreview":
        await compound_preview(B, update, context)
    elif head == "cmpdo":
        await compound_execute(B, update, context, arg)
    elif head == "multi":
        await show_multi(B, update, context)
    elif head == "multimedia":
        multi = _multi(context)
        multi["mode"] = "media"
        context.user_data["bd_multi"] = multi
        await show_multi(B, update, context)
    elif head == "multipage":
        multi = _multi(context)
        multi["page"] = int(arg) if arg.isdigit() else 0
        context.user_data["bd_multi"] = multi
        await show_multi(B, update, context)
    elif head == "multisearch":
        context.user_data["bd"] = {"flow": "__multi_search"}
        context.user_data["state"] = "bd_input"
        await _show(B, update, context,
                    _t(B, lang, "بحث عن قناة", "Search channels"),
                    _t(B, lang,
                       "اكتب كلمة من الاسم أو اليوزر، أو اكتب: "
                       "الكل لعرض الكل:",
                       "Type part of the name or username, or: all"),
                    [[_btn(_t(B, lang, "إلغاء", "Cancel"),
                           "bd:multiclearq")],
                     _back_row(B, lang, "bd:multi")])
    elif head == "multiclearq":
        multi = _multi(context)
        multi.pop("query", None)
        multi["page"] = 0
        context.user_data["bd_multi"] = multi
        context.user_data.pop("bd", None)
        if context.user_data.get("state") == "bd_input":
            context.user_data.pop("state", None)
        await show_multi(B, update, context)
    elif head == "multitimecustom":
        context.user_data["bd"] = {"flow": "__multi_time"}
        context.user_data["state"] = "bd_input"
        await _show(B, update, context,
                    _t(B, lang, "وقت أكتبه بنفسي", "Type a time"),
                    _t(B, lang,
                       "اكتب الوقت لهذه القناة، مثل: بكرة 8:30 "
                       "مساءً أو 2027-01-05 20:00 أو بعد 3 ساعات:",
                       "Type this channel's time, e.g. tomorrow "
                       "8:30 PM or 2027-01-05 20:00:"),
                    [[_btn(_t(B, lang, "إلغاء", "Cancel"),
                           "bd:cancel:bd:multi")],
                     _back_row(B, lang, "bd:multi")])
    elif head == "multitext":
        context.user_data["bd"] = {"flow": "__multi_text"}
        context.user_data["state"] = "bd_input"
        await _show(B, update, context,
                    _t(B, lang, "منشور لعدة قنوات",
                       "Several channels"),
                    _t(B, lang, "اكتب نص المنشور الأساسي:",
                       "Type the base post text:"),
                    [[_btn(_t(B, lang, "إلغاء", "Cancel"),
                           "bd:cancel:bd:home")],
                     _back_row(B, lang, "bd:multi")])
    elif head == "multichan":
        multi = _multi(context)
        channels = list(multi.get("channels") or [])
        if _channel_by_id(B, uid, arg):
            if arg in channels:
                channels.remove(arg)
            else:
                channels.append(arg)
            multi["channels"] = channels[:30]
            context.user_data["bd_multi"] = multi
        await show_multi(B, update, context)
    elif head == "multinext":
        multi = _multi(context)
        multi["index"] = 0
        multi["variants"] = {}
        context.user_data["bd_multi"] = multi
        await multi_variant_ask(B, update, context)
    elif head == "multisame":
        await multi_time_ask(B, update, context)
    elif head == "multidiff":
        context.user_data["bd"] = {"flow": "__multi_diff"}
        context.user_data["state"] = "bd_input"
        await _show(B, update, context,
                    _t(B, lang, "منشور لعدة قنوات",
                       "Several channels"),
                    _t(B, lang, "اكتب نص هذه القناة:",
                       "Type this channel's text:"),
                    [[_btn(_t(B, lang, "إلغاء", "Cancel"),
                           "bd:cancel:bd:home")],
                     _back_row(B, lang, "bd:multi")])
    elif head == "multitime":
        multi = _multi(context)
        channels = multi.get("channels") or []
        index = multi.get("index") or 0
        if index < len(channels):
            variants = multi.get("variants") or {}
            variant = variants.get(channels[index]) or {}
            variant["when"] = rest
            variant.pop("when_iso", None)
            variants[channels[index]] = variant
            multi["variants"] = variants
        multi["index"] = index + 1
        context.user_data["bd_multi"] = multi
        await multi_variant_ask(B, update, context)
    elif head == "multido":
        await multi_execute(B, update, context, arg)
    elif head == "recur":
        await show_recur(B, update, context)
    elif head == "recurtext":
        context.user_data["bd"] = {"flow": "__recur_text"}
        context.user_data["state"] = "bd_input"
        await _show(B, update, context,
                    _t(B, lang, "تكرار متقدم", "Advanced recurrence"),
                    _t(B, lang, "اكتب نص المنشور المتكرر:",
                       "Type the recurring post text:"),
                    [[_btn(_t(B, lang, "إلغاء", "Cancel"),
                           "bd:cancel:bd:home")],
                     _back_row(B, lang, "bd:recur")])
    elif head == "recurchan":
        recur = _recur(context)
        if _channel_by_id(B, uid, arg):
            recur["channel"] = arg
            context.user_data["bd_recur"] = recur
        await show_recur(B, update, context)
    elif head == "recurmode":
        recur = _recur(context)
        if arg in ("times", "interval"):
            # Advanced weekdays/times are Basic+ in the typed flow;
            # same gate here, never a weaker parallel path.
            if arg == "times" and not B.is_paid(uid):
                await B.upgrade_notice(
                    update, context,
                    "التكرار المتقدم بأيام محددة وأوقات متعددة",
                    back="bd:recur")
                return True
            recur["mode"] = arg
            context.user_data["bd_recur"] = recur
        await show_recur(B, update, context)
    elif head == "recurday":
        recur = _recur(context)
        days = list(recur.get("weekdays") or [])
        if arg == "all":
            days = list(range(7))
        elif arg.isdigit():
            day = int(arg)
            days.remove(day) if day in days else days.append(day)
        recur["weekdays"] = sorted(set(days))
        context.user_data["bd_recur"] = recur
        await show_recur(B, update, context)
    elif head == "recurtime":
        recur = _recur(context)
        times = list(recur.get("times") or [])
        times.remove(arg) if arg in times else times.append(arg)
        recur["times"] = sorted(set(times))
        context.user_data["bd_recur"] = recur
        await show_recur(B, update, context)
    elif head == "recurtimesdone":
        recur = _recur(context)
        if recur.get("times"):
            recur["times_done"] = True
            context.user_data["bd_recur"] = recur
            await show_recur(B, update, context)
        else:
            await show_recur(B, update, context, notice=_t(
                B, lang, "اختر وقتًا واحدًا على الأقل.",
                "Pick at least one time."))
    elif head == "recurint":
        recur = _recur(context)
        recur["interval"] = int(arg) if arg.isdigit() else 0
        recur["unit"] = arg2 if arg2 in ("minutes", "seconds") \
            else "minutes"
        context.user_data["bd_recur"] = recur
        await show_recur(B, update, context)
    elif head == "recurintcustom":
        context.user_data["bd"] = {"flow": "__recur_interval"}
        context.user_data["state"] = "bd_input"
        await _show(B, update, context,
                    _t(B, lang, "تكرار متقدم", "Advanced recurrence"),
                    _t(B, lang,
                       "اكتب الفاصل، مثل: 45 ثانية أو 20 دقيقة:",
                       "Type the interval, e.g. 45 seconds:"),
                    [[_btn(_t(B, lang, "إلغاء", "Cancel"),
                           "bd:cancel:bd:home")],
                     _back_row(B, lang, "bd:recur")])
    elif head == "recurcount":
        recur = _recur(context)
        recur["count"] = int(arg) if arg.isdigit() else 0
        recur["count_done"] = True
        context.user_data["bd_recur"] = recur
        await show_recur(B, update, context)
    elif head == "recurjitter":
        recur = _recur(context)
        recur["jitter"] = int(arg) if arg.isdigit() else 0
        recur["jitter_done"] = True
        context.user_data["bd_recur"] = recur
        await show_recur(B, update, context)
    elif head == "recurdo":
        await recur_execute(B, update, context, arg)
    elif head == "waiting":
        await show_waiting(B, update, context)
    elif head == "waititem":
        await show_waiting_item(B, update, context, arg,
                                ":".join(parts[3:]))
    elif head == "waitexp":
        doc = _waiting_doc(B, uid, arg, ":".join(parts[3:]))
        if not doc:
            await show_waiting(B, update, context)
        else:
            rows = [[_btn(_t(B, lang, f"ينتهي بعد {d} أيام",
                             f"Expires in {d} days"),
                          f"bd:waitexpdo:{arg}:{doc['id']}:{d}")
                     for d in (1, 7, 30)],
                    [_btn(_t(B, lang, "بدون موعد انتهاء",
                             "No expiry"),
                          f"bd:waitexpdo:{arg}:{doc['id']}:0")],
                    _back_row(B, lang, "bd:waiting")]
            await _show(B, update, context,
                        _t(B, lang, "موعد انتهاء", "Expiry"),
                        _t(B, lang,
                           "إذا لم يتحقق الشرط أو لم تختر "
                           "الاحتمال أو انتهى الاحتفال قبل الموعد "
                           "ينتهي ولا ينشر بعده:",
                           "If it has not happened by then, it "
                           "expires unpublished:"), rows)
    elif head == "waitexpdo":
        kind = arg
        doc_id = ":".join(parts[3:-1])
        days = int(parts[-1]) if parts[-1].isdigit() else -1
        doc = _waiting_doc(B, uid, kind, doc_id)
        if not doc or days not in (0, 1, 7, 30):
            await show_waiting(B, update, context)
        else:
            def _set_expiry(fresh, days=days):
                if days:
                    fresh["expires_at"] = core.iso(
                        datetime.now(timezone.utc)
                        + timedelta(days=days))
                else:
                    fresh.pop("expires_at", None)
                return fresh
            done = await _transition_doc(
                B, "milestones" if kind == "mile"
                else "conditional_posts", doc_id,
                ("active", "paused") if kind == "mile"
                else ("waiting",), _set_expiry)
            await show_waiting_item(
                B, update, context, kind, doc_id, notice=_t(
                    B, lang,
                    "حفظت موعد الانتهاء." if done and days else
                    "شلت موعد الانتهاء." if done else
                    "تغير حاله، فما نفذت شيئًا.",
                    "Expiry saved." if done else "Nothing ran."))
    elif head in ("waitpause", "waitresume"):
        doc_id = ":".join(parts[2:])
        doc = _waiting_doc(B, uid, "mile", doc_id)
        expected = ("active",) if head == "waitpause" else ("paused",)
        new_status = "paused" if head == "waitpause" else "active"
        done = bool(doc) and await _transition_doc(
            B, "milestones", doc_id, expected,
            lambda fresh: {**fresh, "status": new_status})
        await show_waiting(B, update, context, notice=_t(
            B, lang,
            "أوقفت الاحتفال مؤقتًا." if done and new_status == "paused"
            else "استأنفت الاحتفال." if done else
            "هذا الزر قديم، فما نفذت شيئًا.",
            "Done." if done else "Old button; nothing ran."))
    elif head == "waitcancel":
        pending = context.user_data.get("bd_wait")
        if not isinstance(pending, dict) \
                or pending.get("token") != arg:
            await show_waiting(B, update, context, notice=_t(
                B, lang, "هذا الزر قديم أو نُفذ من قبل.",
                "That button is old or already used."))
        else:
            kind, doc_id = pending.get("kind"), pending.get("id")
            if not pending.get("confirmed"):
                pending["confirmed"] = True
                context.user_data["bd_wait"] = pending
                rows = [[_btn(_t(B, lang, "نعم، ألغِه نهائيًا",
                                 "Yes, cancel it"),
                              f"bd:waitcancel:{arg}"),
                         _btn(_t(B, lang, "إلغاء", "Cancel"),
                              "bd:waiting")],
                        _back_row(B, lang, "bd:waiting")]
                await _show(B, update, context,
                            _t(B, lang, "تأكيد الإلغاء",
                               "Confirm cancellation"),
                            _t(B, lang,
                               "يلغى نهائيًا ولا ينشر. ما نفذت "
                               "شيئًا بعد.",
                               "It will be cancelled and never "
                               "publish. Nothing ran yet."), rows)
            else:
                context.user_data.pop("bd_wait", None)
                doc = _waiting_doc(B, uid, kind, doc_id)
                collection = "milestones" if kind == "mile" \
                    else "conditional_posts"
                expected = ("active", "paused") if kind == "mile" \
                    else ("waiting",)
                done = bool(doc) and await _transition_doc(
                    B, collection, doc_id, expected,
                    lambda fresh: {**fresh, "status": "cancelled",
                                   "cancelled_at": core.iso(
                                       datetime.now(timezone.utc))})
                await show_waiting(B, update, context, notice=_t(
                    B, lang,
                    "ألغيته نهائيًا، ولن ينشر." if done else
                    "تغير حاله قبل الإلغاء، فما نفذت شيئًا.",
                    "Cancelled; it will not publish." if done
                    else "It changed first; nothing ran."))
    elif head == "story_alt":
        context.user_data["bd"] = {"flow": "__story_alt"}
        context.user_data["state"] = "bd_input"
        await _show(B, update, context,
                    _t(B, lang, "منشور مثبت بدل الستوري",
                       "Pinned post instead of a story"),
                    _t(B, lang, "اكتب نص المنشور:",
                       "Type the post text:"),
                    [[_btn(_t(B, lang, "إلغاء", "Cancel"),
                           "bd:cancel:bd:publish")],
                     _back_row(B, lang, "bd:publish")])
    elif head == "storychan":
        bd = _bd(context)
        text = _clean((bd.get("vals") or {}).get("text"), 3000)
        ch = _channel_by_id(B, uid, arg)
        context.user_data.pop("bd", None)
        if not text or not ch:
            await show_story(B, update, context)
        else:
            await B.ai_request_received(
                update, context,
                f"انشر الآن في قناة «{_quote(_channel_ref(B, uid, ch))}» "
                f"وثبته فوق: «{_quote(text)}»")
    elif head == "numbers":
        await show_numbers(B, update, context)
    elif head == "num":
        await numbers_pick_channel(B, update, context, arg)
    elif head == "numchan":
        await numbers_channel(B, update, context, arg)
    elif head == "numkind":
        state = _num_state(context)
        if arg == "named":
            state["kind"] = "named"
            context.user_data["bd_numbers"] = state
            await _num_prompt(B, update, context, "views_label",
                              "اسم المنشور أو أول كلماته:",
                              "Post name or first words:")
        else:
            state["kind"] = arg if arg in ("channel", "post") \
                else "channel"
            context.user_data["bd_numbers"] = state
            await _num_prompt(B, update, context, "views_value",
                              "كم المشاهدات؟ اكتب الرقم:",
                              "How many views?")
    elif head == "numwhen":
        state = _num_state(context)
        ch = _channel_by_id(B, uid, state.get("channel"))
        action = state.get("action") or ""
        if not _stats_channel_ok(B, uid, ch):
            await show_numbers(B, update, context)
        elif action == "delete":
            context.user_data.pop("bd_numbers", None)
            await B._apply_stats_pending(update, context, ch, {
                "type": "delete",
                "when": arg if arg in ("last", "today", "yesterday")
                else "last"}, lang)
        else:
            state["when"] = arg if arg in ("last", "today",
                                           "yesterday") else "last"
            context.user_data["bd_numbers"] = state
            await _num_prompt(B, update, context, "correct_value",
                              "القيمة الصحيحة كم؟ اكتب الرقم:",
                              "Correct value?")
    elif head == "numrem":
        state = _num_state(context)
        ch = _channel_by_id(B, uid, state.get("channel"))
        context.user_data.pop("bd_numbers", None)
        if _stats_channel_ok(B, uid, ch):
            await B._apply_stats_pending(update, context, ch, {
                "type": "reminder", "value": arg == "1"}, lang)
        else:
            await show_numbers(B, update, context)
    elif head == "shortcuts":
        await show_shortcuts(B, update, context)
    elif head == "shortcut_new":
        await _shortcut_prompt(
            B, update, context, "shortcut_key",
            "اكتب كلمة الاختصار، مثل: صباحي:", "Shortcut word:")
    elif head == "alias_new":
        await show_alias_pick(B, update, context)
    elif head == "aliaschan":
        if _channel_by_id(B, uid, arg):
            await _shortcut_prompt(
                B, update, context, "alias_name",
                "اكتب الاسم المختصر، مثل: كهربيديا:",
                "Write the nickname:", extra={"channel": arg})
        else:
            await show_shortcuts(B, update, context)
    elif head in ("shortcut_del", "alias_del"):
        doc = _user_doc(B, uid)
        source = doc.get("ai_shortcuts" if head == "shortcut_del"
                         else "ai_aliases")
        keys = list(source.keys())[:20] \
            if isinstance(source, dict) else []
        rows = [[_btn(_t(B, lang, "حذف: ", "Delete: ") + str(k),
                      f"bd:{'shortcut_del_do' if head == 'shortcut_del' else 'alias_del_do'}:{i}")]
                for i, k in enumerate(keys)]
        rows.append(_back_row(B, lang, "bd:shortcuts"))
        await _show(B, update, context,
                    _t(B, lang, "اختصاراتي وأسماء قنواتي",
                       "My shortcuts"),
                    _t(B, lang, "اختر ما يحذف:", "Pick to delete:"),
                    rows)
    elif head in ("shortcut_del_do", "alias_del_do"):
        doc = _user_doc(B, uid)
        field = "ai_shortcuts" if head == "shortcut_del_do" \
            else "ai_aliases"
        source = dict(doc.get(field) or {}) \
            if isinstance(doc.get(field), dict) else {}
        keys = list(source.keys())
        index = int(arg) if arg.isdigit() else -1
        _gone = ""
        if 0 <= index < len(keys):
            _gone = str(keys[index])
            source.pop(keys[index], None)
            doc[field] = source
            B.store.put("users", str(uid), doc)
        await show_shortcuts(B, update, context, notice=_t(
            B, lang,
            f"حذفت «{_gone}»." if _gone else
            "هذا الزر قديم، ما حذفت شيئًا.",
            f"Deleted {_gone}." if _gone else
            "Old button; nothing deleted."))
    elif head == "owner":
        await show_owner(B, update, context)
    elif head == "owner_misses":
        await owner_misses(B, update, context, int(arg) if arg.isdigit() else 0)
    elif head == "owner_miss_search":
        if B.user_role(uid) != "owner":
            await B.deny(update, context)
        else:
            context.user_data["bd"] = {"flow": "__owner_miss_search"}
            context.user_data["state"] = "bd_input"
            await _show(B, update, context,
                        _t(B, lang, "جمل ما فهمتها",
                           "Misunderstood sentences"),
                        _t(B, lang,
                           "اكتب كلمة من الجملة أو رقم صاحبها:",
                           "Type part of the sentence or the "
                           "user ID:"),
                        [[_btn(_t(B, lang, "إلغاء", "Cancel"),
                               "bd:cancel:bd:owner")],
                         _back_row(B, lang, "bd:owner")])
    elif head == "owner_miss_clearq":
        context.user_data.pop("bd_miss_q", None)
        await owner_misses(B, update, context)
    elif head == "owner_miss_teach":
        if B.user_role(uid) != "owner":
            await B.deny(update, context)
        else:
            doc = B.store.get("ai_misses", arg)
            if not isinstance(doc, dict) or not _clean(
                    doc.get("text"), 300):
                await owner_misses(B, update, context, notice=_t(
                    B, lang, "هذا الزر قديم، ما علمت شيئًا.",
                    "Old button; nothing taught."))
            else:
                context.user_data["bd_owner"] = {
                    "purpose": "miss_teach", "miss_id": arg}
                context.user_data["bd"] = {"flow": "__owner"}
                context.user_data["state"] = "bd_input"
                await _show(B, update, context,
                            _t(B, lang, "تعليم جملة",
                               "Teach a sentence"),
                            _t(B, lang,
                               f"الجملة: «{_clean(doc.get('text'), 300)}»"
                               "\nاكتب معناها كطلب واضح، وينحفظ "
                               "اختصارًا لصاحب الجملة وحده فيفهمها "
                               "إذا كررها:",
                               "Type its meaning as a clear "
                               "request; saved as a shortcut for "
                               "that user only:"),
                            [[_btn(_t(B, lang, "إلغاء", "Cancel"),
                                   "bd:cancel:bd:owner")],
                             _back_row(B, lang, "bd:owner")])
    elif head == "owner_miss_del":
        if B.user_role(uid) != "owner":
            await B.deny(update, context)
        else:
            B.store.delete("ai_misses", arg)
            await owner_misses(B, update, context)
    elif head == "owner_bulk":
        if B.user_role(uid) != "owner":
            await B.deny(update, context)
        else:
            await _owner_prompt(
                B, update, context, "bulk_person",
                "رقم المستخدم الذي تحذف مجدولاته في قنواتك:",
                "User ID whose scheduled posts to delete:")
    elif head == "owner_bulk_days":
        if B.user_role(uid) != "owner":
            await B.deny(update, context)
        else:
            target = int(arg) if arg.isdigit() else 0
            days = int(arg2) if arg2.isdigit() else 7
            await jabal_actions.bulk_delete_person_preview(
                B, update, context, target,
                days=max(1, min(365, days)))
    elif head == "owner_stop_channel":
        if B.user_role(uid) != "owner":
            await B.deny(update, context)
        else:
            await _owner_prompt(
                B, update, context, "stop_channel",
                "معرف القناة أو اسمها @username:",
                "Channel ID or @username:")
    elif head == "owner_stop_user":
        if B.user_role(uid) != "owner":
            await B.deny(update, context)
        else:
            await _owner_prompt(
                B, update, context, "stop_user",
                "رقم المستخدم:", "User ID:")
    elif head == "owner_resume":
        await owner_resume_menu(B, update, context)
    elif head == "owner_resume_user":
        if B.user_role(uid) != "owner":
            await B.deny(update, context)
        else:
            await _owner_prompt(
                B, update, context, "resume_user",
                "رقم المستخدم لاستئنافه:", "User ID to resume:")
    elif head == "owner_resume_ch":
        if B.user_role(uid) != "owner":
            await B.deny(update, context)
        else:
            ch = jabal_actions.canonical_channel(B, arg)
            if ch and ch.get("emergency_stopped"):
                token = secrets.token_hex(4)
                context.user_data["bd_owner_resume"] = {"token": token, "kind":"channel", "target": ch["id"]}
                rows=[[_btn(_t(B,lang,"تأكيد الاستئناف","Confirm resume"), f"bd:owner_resume_do:{token}"), _btn(_t(B,lang,"إلغاء","Cancel"),"bd:owner_resume")], _back_row(B,lang,"bd:owner_resume")]
                await _show(B, update, context, _t(B,lang,"استئناف قناة","Resume channel"), _t(B,lang,f"استئناف قناة {ch.get('title')} من الإيقاف الطارئ؟ ما نفذت شيئًا بعد.", "Resume this channel? Nothing ran yet."), rows)
            else:
                await owner_resume_menu(B, update, context)
    elif head == "owner_resume_do":
        pending = context.user_data.get("bd_owner_resume") or {}
        if B.user_role(uid) != "owner":
            await B.deny(update, context)
        elif not pending.get("token") or arg != pending.get("token"):
            await owner_resume_menu(B, update, context)
        else:
            context.user_data.pop("bd_owner_resume", None)
            if pending.get("kind") == "channel":
                ch = jabal_actions.canonical_channel(B, pending.get("target"))
                if ch and ch.get("emergency_stopped"):
                    ch["paused"]=False; ch.pop("emergency_stopped",None); ch.pop("paused_until",None)
                    B.store.put("channels", ch["id"], ch)
                    oid=core.new_id("olog_")
                    B.store.put("owner_log", oid, {"id":oid,"action":"emergency_resume_channel","target":ch["id"],"by":uid,"at":core.iso(datetime.now(timezone.utc))})
                    await show_owner(B, update, context, notice=_t(B,lang,f"استأنفت قناة {ch.get('title')}.","Channel resumed."))
                else:
                    await owner_resume_menu(B, update, context)
            else:
                value=pending.get("target")
                doc=B.store.get("users", str(value)) or {}
                if isinstance(doc,dict) and doc.get("emergency_stopped_user"):
                    doc["banned"]=False; doc.pop("emergency_stopped_user",None)
                    B.store.put("users", str(value), doc)
                    oid=core.new_id("olog_")
                    B.store.put("owner_log", oid, {"id":oid,"action":"emergency_resume_user","target":value,"by":uid,"at":core.iso(datetime.now(timezone.utc))})
                    await show_owner(B, update, context, notice=_t(B,lang,f"استأنفت المستخدم {value}.",f"Resumed user {value}."))
                else:
                    await show_owner(B, update, context, notice=_t(B,lang,"هذا المستخدم غير موقوف طارئًا، فما فككت حظرًا عاديًا.","Not emergency-stopped; ordinary ban untouched."))
    else:
        await show_home(B, update, context)
    return True
