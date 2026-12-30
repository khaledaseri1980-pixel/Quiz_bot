"""بوت أتمتة قنوات تلجرام | Telegram Channel Automation Bot.

Manages channels, schedules text/photo/video/file posts (immediate,
scheduled, recurring, batch distribution), templates, a media library
(Telegram file_id in Firestore; Firebase Storage optional), dedup log, low-stock/failure
alerts, stats, inline buttons, admin roles and backup/restore.

Data lives in Firebase Firestore (see store.py / README). Without
Firebase credentials it falls back to a local JSON file for testing.
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

from telegram import (InlineKeyboardButton, InlineKeyboardMarkup, Update)
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

import core
from store import make_store

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
OWNER_IDS = {int(x) for x in os.environ.get(
    "AUTOMATION_OWNER_IDS", "").replace(" ", "").split(",") if x.isdigit()}
TZ_NAME = os.environ.get("AUTOMATION_TZ", core.DEFAULT_TZ)
LOW_THRESHOLD = int(os.environ.get("AUTOMATION_LOW_THRESHOLD", "3"))
DEDUP_WINDOW_HOURS = float(os.environ.get("AUTOMATION_DEDUP_HOURS", "720"))
MAX_ATTEMPTS = 3
HELP_IMAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "assets", "help-steps.webp")


def _contact_url(*env_names):
    for name in env_names:
        value = os.environ.get(name, "").strip()
        if not value:
            continue
        if value.startswith(("https://", "http://")):
            return value
        return "https://t.me/" + value.lstrip("@")
    return ""


def contact_url():
    return _contact_url("AUTOMATION_CONTACT_URL",
                        "AUTOMATION_CONTACT_USERNAME")


def ads_url():
    return _contact_url("AUTOMATION_ADS_URL", "AUTOMATION_ADS_USERNAME") or contact_url()

store, media_storage = make_store()


# ---------------------------------------------------------------- roles
def user_role(user_id: int) -> str | None:
    if user_id in OWNER_IDS:
        return "owner"
    doc = store.get("roles", str(user_id))
    return doc.get("role") if doc else None


def allowed(user_id: int, action: str) -> bool:
    return core.role_can(user_role(user_id), action)


async def deny(update: Update):
    text = ("ما عندك صلاحية. اطلب من صاحب البوت يضيفك "
            f"(رقمك: {update.effective_user.id}).")
    if update.callback_query:
        await update.callback_query.answer(text, show_alert=True)
    elif update.message:
        await update.message.reply_text(text)


# ---------------------------------------------------------------- menus
def main_menu(role: str | None) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("القنوات", callback_data="channels"),
         InlineKeyboardButton("جدولة منشور", callback_data="schedule")],
        [InlineKeyboardButton("دفعة صور/وسائط", callback_data="batch"),
         InlineKeyboardButton("مكتبة الوسائط", callback_data="media")],
        [InlineKeyboardButton("القوالب", callback_data="templates"),
         InlineKeyboardButton("المجدولة", callback_data="pending")],
        [InlineKeyboardButton("الإحصائيات", callback_data="stats"),
         InlineKeyboardButton("سجل النشر", callback_data="log")],
    ]
    ads = ads_url()
    rows.append([
        InlineKeyboardButton("المساعدة", callback_data="help"),
        InlineKeyboardButton("للإعلانات", url=ads) if ads else
        InlineKeyboardButton("للإعلانات", callback_data="ads"),
    ])
    if core.role_can(role, "backup"):
        rows.append([InlineKeyboardButton("نسخة احتياطية",
                                          callback_data="backup")])
    if core.role_can(role, "manage_roles"):
        rows.append([InlineKeyboardButton("الأدمن والصلاحيات",
                                          callback_data="roles")])
    return InlineKeyboardMarkup(rows)


BACK = InlineKeyboardMarkup(
    [[InlineKeyboardButton("الرجوع", callback_data="home")]])


async def show_home(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    role = user_role(update.effective_user.id)
    if not core.role_can(role, "view"):
        text = ("بوت أتمتة قنوات تلجرام.\n"
                f"رقمك: {update.effective_user.id}\n"
                "أرسله لصاحب البوت عشان يضيفك بصلاحية.")
        markup = InlineKeyboardMarkup([[
            InlineKeyboardButton("المساعدة", callback_data="help"),
            InlineKeyboardButton("للإعلانات", url=ads_url())
            if ads_url() else
            InlineKeyboardButton("للإعلانات", callback_data="ads")]])
        if update.callback_query:
            await update.callback_query.edit_message_text(text, reply_markup=markup)
        else:
            await update.message.reply_text(text, reply_markup=markup)
        return
    text = ("بوت أتمتة القنوات\n"
            "جدولة منشورات، دفعات صور يومية، قوالب، مكتبة وسائط، "
            "تنبيهات وإحصائيات.\n"
            f"صلاحيتك: {role or 'بدون صلاحية'} • التخزين: {store.backend}")
    if update.callback_query:
        await update.callback_query.edit_message_text(
            text, reply_markup=main_menu(role))
    else:
        await update.message.reply_text(text, reply_markup=main_menu(role))


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update.effective_user.id, "view"):
        await update.message.reply_text(
            "بوت أتمتة قنوات تلجرام.\n"
            f"رقمك: {update.effective_user.id}\n"
            "أرسله لصاحب البوت عشان يضيفك بصلاحية.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("المساعدة", callback_data="help"),
                 InlineKeyboardButton("للإعلانات", url=ads_url())
                 if ads_url() else
                 InlineKeyboardButton("للإعلانات", callback_data="ads")]]))
        return
    await show_home(update, context)


async def cmd_myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"رقمك: {update.effective_user.id}")


def help_menu() -> InlineKeyboardMarkup:
    contact = contact_url()
    rows = [[InlineKeyboardButton("شرح الاستخدام",
                                  callback_data="help_guide")]]
    rows.append([InlineKeyboardButton("تواصل معنا", url=contact)
                 if contact else
                 InlineKeyboardButton("تواصل معنا", callback_data="contact")])
    rows.append([InlineKeyboardButton("الرجوع", callback_data="home")])
    return InlineKeyboardMarkup(rows)


async def show_help(update: Update, context):
    text = ("المساعدة\n"
            "اختر شرح الاستخدام لعرض خطوات البوت بالصور، "
            "أو تواصل معنا للتواصل مع صاحب البوت.")
    if update.callback_query:
        await update.callback_query.edit_message_text(
            text, reply_markup=help_menu())
    else:
        await update.message.reply_text(text, reply_markup=help_menu())


async def show_help_guide(update: Update, context):
    caption = ("شرح الاستخدام\n"
               "1. أضف البوت أدمن في قناتك بصلاحية نشر.\n"
               "2. من القنوات أضف معرف قناتك.\n"
               "3. من جدولة منشور أو دفعة صور ارفع المحتوى.\n"
               "4. اختر وقت النشر والتكرار والأزرار.\n"
               "5. راجع المعاينة وأكد الجدولة.")
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("تواصل معنا", url=contact_url())
         if contact_url() else
         InlineKeyboardButton("تواصل معنا", callback_data="contact")],
        [InlineKeyboardButton("الرجوع للمساعدة", callback_data="help")],
    ])
    try:
        with open(HELP_IMAGE, "rb") as fh:
            await update.callback_query.message.reply_photo(
                fh, caption=caption, reply_markup=markup)
    except OSError:
        await update.callback_query.message.reply_text(
            caption, reply_markup=markup)


async def show_contact(update: Update, context, ads=False):
    url = ads_url() if ads else contact_url()
    label = "للإعلانات" if ads else "تواصل معنا"
    if url:
        text = f"{label}: {url}"
        markup = InlineKeyboardMarkup([
            [InlineKeyboardButton(label, url=url)],
            [InlineKeyboardButton("الرجوع", callback_data="home")]])
    else:
        text = ("رابط التواصل غير مضبوط بعد. "
                "يضبطه صاحب البوت من إعدادات الاستضافة.")
        markup = BACK
    await update.callback_query.edit_message_text(text, reply_markup=markup)


# ---------------------------------------------------------------- channels
def channels() -> list[dict]:
    return sorted(store.list("channels"),
                  key=lambda c: c.get("created_at") or "")


async def show_channels(update: Update, context):
    rows = []
    for ch in channels():
        state = "" if ch.get("paused") else ""
        rows.append([InlineKeyboardButton(
            f"{state} {ch.get('title')} ({ch.get('username') or ch['chat_id']})",
            callback_data=f"ch:{ch['id']}")])
    rows.append([InlineKeyboardButton("إضافة قناة",
                                      callback_data="ch_add")])
    rows.append([InlineKeyboardButton("الرجوع", callback_data="home")])
    await update.callback_query.edit_message_text(
        "قنواتك:", reply_markup=InlineKeyboardMarkup(rows))


async def channel_detail(update: Update, context, ch_id: str):
    ch = store.get("channels", ch_id)
    if not ch:
        await update.callback_query.answer("القناة غير موجودة", show_alert=True)
        return
    stats = core.compute_stats(store.list("posts"), store.list("logs"),
                               [ch])["channels"][str(ch["chat_id"])]
    text = (f"{ch.get('title')}\n"
            f"المعرف: {ch.get('username') or ch['chat_id']}\n"
            f"الحالة: {'موقوفة مؤقتًا' if ch.get('paused') else 'شغالة'}\n"
            f"مجدول: {stats['pending']} • منشور: {stats['published']} • "
            f"فاشل: {stats['failed']}")
    rows = [
        [InlineKeyboardButton("إيقاف مؤقت" if not ch.get("paused")
                              else "تشغيل",
                              callback_data=f"ch_pause:{ch_id}"),
         InlineKeyboardButton("جدولة فيها",
                              callback_data=f"sched_ch:{ch_id}")],
        [InlineKeyboardButton("دفعة وسائط لها",
                              callback_data=f"batch_ch:{ch_id}"),
         InlineKeyboardButton("حذف القناة",
                              callback_data=f"ch_del:{ch_id}")],
        [InlineKeyboardButton("الرجوع", callback_data="channels")],
    ]
    await update.callback_query.edit_message_text(
        text, reply_markup=InlineKeyboardMarkup(rows))


async def add_channel(update: Update, context, ref: str):
    """Verify the bot can post to the channel, then save it."""
    bot = context.bot
    try:
        chat = await bot.get_chat(ref)
    except TelegramError as exc:
        await update.message.reply_text(
            f"ما قدرت أوصل للقناة {ref}: {exc}\n"
            "تأكد أن البوت أدمن فيها وأن المعرف صحيح.")
        return
    try:
        member = await bot.get_chat_member(chat.id, bot.id)
        can_post = getattr(member, "can_post_messages", None)
        if member.status not in ("administrator", "creator") or can_post is False:
            await update.message.reply_text(
                "البوت مو أدمن بصلاحية نشر في هذي القناة. "
                "ضيفه أدمن وفعّل «نشر الرسائل» ثم حاول مرة ثانية.")
            return
    except TelegramError as exc:
        await update.message.reply_text(f"تعذر التحقق من صلاحية البوت: {exc}")
        return
    doc = {
        "id": core.new_id("ch_"), "chat_id": chat.id,
        "title": chat.title or str(chat.id),
        "username": f"@{chat.username}" if chat.username else "",
        "paused": False, "created_at": core.iso(datetime.now(timezone.utc)),
        "added_by": update.effective_user.id,
    }
    store.put("channels", doc["id"], doc)
    context.user_data.clear()
    await update.message.reply_text(
        f"أضفت القناة: {doc['title']} ({doc['username'] or doc['chat_id']})",
        reply_markup=main_menu(user_role(update.effective_user.id)))


def channel_picker(prefix: str) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(f"{ch.get('title')}",
                                  callback_data=f"{prefix}:{ch['id']}")]
            for ch in channels() if not ch.get("paused")]
    rows.append([InlineKeyboardButton("الرجوع", callback_data="home")])
    return InlineKeyboardMarkup(rows)


# ---------------------------------------------------------------- posts
def make_post(channel: dict, content: dict, when: datetime,
              caption: str = "", buttons=None, recurrence=None,
              template_id: str = "", batch_id: str = "",
              batch_index: int = 0, batch_total: int = 0) -> dict:
    digest = core.content_hash(content.get("type", ""),
                               content.get("file_unique_id", ""),
                               content.get("text", ""), caption)
    return {
        "id": core.new_id("post_"), "channel_id": channel["chat_id"],
        "channel_doc": channel["id"], "channel_title": channel.get("title"),
        "content": content, "caption": caption,
        "buttons": buttons or [], "recurrence": recurrence,
        "template_id": template_id, "batch_id": batch_id,
        "batch_index": batch_index, "batch_total": batch_total,
        "content_hash": digest, "status": "pending", "attempts": 0,
        "scheduled_at": core.iso(when), "next_retry_at": None,
        "created_at": core.iso(datetime.now(timezone.utc)),
    }


def extract_content(message) -> dict | None:
    if message.photo:
        photo = message.photo[-1]
        return {"type": "photo", "file_id": photo.file_id,
                "file_unique_id": photo.file_unique_id}
    if message.video:
        v = message.video
        return {"type": "video", "file_id": v.file_id,
                "file_unique_id": v.file_unique_id}
    if message.document:
        d = message.document
        return {"type": "document", "file_id": d.file_id,
                "file_unique_id": d.file_unique_id,
                "file_name": d.file_name or ""}
    if message.animation:
        a = message.animation
        return {"type": "animation", "file_id": a.file_id,
                "file_unique_id": a.file_unique_id}
    if message.text:
        return {"type": "text", "text": message.text}
    return None


async def start_schedule(update: Update, context, ch_id: str | None = None):
    if not channels():
        await update.callback_query.edit_message_text(
            "ما عندك قنوات بعد. أضف قناة أولًا من «القنوات».",
            reply_markup=BACK)
        return
    if ch_id is None:
        await update.callback_query.edit_message_text(
            "اختر القناة:", reply_markup=channel_picker("sched_ch"))
        return
    ch = store.get("channels", ch_id)
    context.user_data.update({"state": "sched_content", "channel": ch})
    await update.callback_query.edit_message_text(
        f"جدولة في {ch.get('title')}\n"
        "أرسل المنشور الآن: نص أو صورة أو فيديو أو ملف.\n"
        "التعليق اللي مع الوسائط يصير وصف المنشور.", reply_markup=BACK)


async def schedule_content_received(update: Update, context):
    content = extract_content(update.message)
    if not content:
        await update.message.reply_text("أرسل نص أو صورة أو فيديو أو ملف.")
        return
    caption = update.message.caption or ""
    context.user_data.update({"content": content, "caption": caption,
                              "state": "sched_when"})
    rows = [
        [InlineKeyboardButton("نشر فوري", callback_data="when:now"),
         InlineKeyboardButton("وقت محدد", callback_data="when:custom")],
        [InlineKeyboardButton("تطبيق قالب", callback_data="when:template")],
        [InlineKeyboardButton("الرجوع", callback_data="home")],
    ]
    await update.message.reply_text(
        "متى ينشر؟\nأو اكتب الوقت مباشرة مثل: بكرة 8 مساءً / "
        "2027-01-05 20:00 / +2h",
        reply_markup=InlineKeyboardMarkup(rows))


async def ask_recurrence(update: Update, context):
    context.user_data["state"] = "sched_recurrence"
    rows = [
        [InlineKeyboardButton("مرة وحدة", callback_data="rec:none"),
         InlineKeyboardButton("يوميًا", callback_data="rec:daily")],
        [InlineKeyboardButton("أسبوعيًا", callback_data="rec:weekly"),
         InlineKeyboardButton("كل N أيام", callback_data="rec:custom")],
    ]
    await update.effective_message.reply_text(
        "التكرار؟ أو اكتبه: كل 3 أيام / أيام السبت والاثنين",
        reply_markup=InlineKeyboardMarkup(rows))


async def ask_buttons(update: Update, context):
    """Simple choice screen: preset, custom, or skip. No format needed."""
    context.user_data["state"] = "sched_buttons"
    ch = context.user_data.get("channel") or {}
    rows = []
    if ch.get("username"):
        rows.append([InlineKeyboardButton(
            "زر اشترك في القناة (تلقائي)", callback_data="btn:auto")])
    preset = core.PRESET_BUTTONS[1:]  # subscribe handled by auto/custom
    for i in range(0, len(preset), 2):
        rows.append([InlineKeyboardButton(
            f"زر: {label}", callback_data=f"btn:preset:{key}")
            for key, label in preset[i:i + 2]])
    rows.append([InlineKeyboardButton("أكتب أزراري بنفسي",
                                      callback_data="btn:custom")])
    rows.append([InlineKeyboardButton("بدون أزرار، تخطى",
                                      callback_data="btn:none")])
    await update.effective_message.reply_text(
        "أزرار تحت المنشور (اختياري)\n"
        "يعني زر يضغطه المتابع فيفتح رابط. مثال: زر «اشترك في القناة» "
        "يفتح قناتك، وزر «الموقع» يفتح موقعك.\n\n"
        "اختر زر جاهز وبعدها أطلب منك الرابط بس، أو اكتب أزرارك بنفسك، "
        "أو تخطى بدون أزرار.",
        reply_markup=InlineKeyboardMarkup(rows))


async def preview_buttons(update: Update, context):
    """Show the real buttons and ask to confirm before saving."""
    context.user_data["state"] = "sched_buttons_preview"
    rows = context.user_data.get("buttons") or []
    markup_rows = [[InlineKeyboardButton(btn["text"], url=btn["url"])
                    for btn in row] for row in rows]
    markup_rows.append([
        InlineKeyboardButton("تأكيد الجدولة", callback_data="btn:confirm"),
        InlineKeyboardButton("تعديل الأزرار", callback_data="btn:edit")])
    markup_rows.append([InlineKeyboardButton(
        "بدون أزرار، تخطى", callback_data="btn:none")])
    await update.effective_message.reply_text(
        core.buttons_preview_text(rows),
        reply_markup=InlineKeyboardMarkup(markup_rows))


async def confirm_schedule(update: Update, context):
    data = context.user_data
    ch, when = data["channel"], data["when"]
    caption = data.get("caption", "")
    if data.get("template_body"):
        caption = core.render_template(data["template_body"], {
            "title": caption, "channel": ch.get("title", ""),
            "date": when.strftime("%Y-%m-%d")})
        if data["content"]["type"] == "text" and not data["content"].get("text"):
            data["content"]["text"] = caption
            caption = ""
    post = make_post(ch, data["content"], when, caption,
                     data.get("buttons"), data.get("recurrence"),
                     data.get("template_id", ""))
    # dedup warning (not a hard block for an explicit manual schedule)
    dup = core.is_duplicate(store.list("logs"), ch["chat_id"],
                            post["content_hash"], DEDUP_WINDOW_HOURS)
    store.put("posts", post["id"], post)
    context.user_data.clear()
    immediate = when <= datetime.now(timezone.utc) + timedelta(seconds=30)
    note = "\nتنبيه: نفس المحتوى نُشر قبل في هذي القناة." if dup else ""
    await update.effective_message.reply_text(
        ("بينشر الآن." if immediate else
         f"مجدول: {core.format_dt(when, TZ_NAME)} في {ch.get('title')}")
        + note,
        reply_markup=main_menu(user_role(update.effective_user.id)))
    if immediate:
        await publish_due(context.application)


# ---------------------------------------------------------------- batch
async def start_batch(update: Update, context, ch_id: str | None = None):
    if not channels():
        await update.callback_query.edit_message_text(
            "ما عندك قنوات بعد. أضف قناة أولًا.", reply_markup=BACK)
        return
    if ch_id is None:
        await update.callback_query.edit_message_text(
            "دفعة وسائط لأي قناة؟", reply_markup=channel_picker("batch_ch"))
        return
    ch = store.get("channels", ch_id)
    context.user_data.update({"state": "batch_collect", "channel": ch,
                              "batch_items": []})
    await update.callback_query.edit_message_text(
        f"دفعة لـ{ch.get('title')}\n"
        "أرسل الصور/الفيديوهات/الملفات واحد ورا الثاني "
        "(مثال: 15 صورة)، وبعد ما تخلص اضغط «تم».",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("تم، جدّلها", callback_data="batch_done")],
            [InlineKeyboardButton("الرجوع", callback_data="home")]]))


async def batch_item_received(update: Update, context):
    content = extract_content(update.message)
    if not content or content["type"] == "text":
        await update.message.reply_text("الدفعة وسائط فقط: صورة/فيديو/ملف.")
        return
    content["caption"] = update.message.caption or ""
    items = context.user_data.setdefault("batch_items", [])
    items.append(content)
    await update.message.reply_text(
        f"استلمت {len(items)}. أرسل الباقي أو اضغط «تم».",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton(f"تم ({len(items)}) وجدّلها",
                                 callback_data="batch_done")]]))


async def batch_ask_config(update: Update, context):
    items = context.user_data.get("batch_items", [])
    if not items:
        await update.callback_query.answer("ما أرسلت وسائط بعد",
                                           show_alert=True)
        return
    context.user_data["state"] = "batch_config"
    await update.callback_query.edit_message_text(
        f"عندك {len(items)} عنصر.\n"
        "اكتب بداية الجدولة والفاصل، مثال:\n"
        "بكرة 8 مساءً\n"
        "أو: 2027-01-05 20:00 كل 2 يوم\n"
        "الافتراضي: عنصر كل يوم بنفس الوقت.")


async def batch_create(update: Update, context, text: str):
    data = context.user_data
    items, ch = data["batch_items"], data["channel"]
    interval = 1
    import re
    m = re.search(r"كل\s*(\d+)\s*(يوم|أيام|ايام)", text)
    if m:
        interval = int(m.group(1))
        text = text[:m.start()].strip()
    start = core.parse_when(text or "بكرة 20:00", TZ_NAME)
    times = core.distribute_batch(len(items), start, interval)
    batch_id = core.new_id("batch_")
    template_body = data.get("batch_template", "")
    for i, (item, when) in enumerate(zip(items, times), start=1):
        caption = item.pop("caption", "")
        if template_body:
            caption = core.render_template(template_body, {
                "title": caption, "n": i, "total": len(items),
                "channel": ch.get("title", ""),
                "date": when.strftime("%Y-%m-%d")})
        post = make_post(ch, item, when, caption, batch_id=batch_id,
                         batch_index=i, batch_total=len(items))
        store.put("posts", post["id"], post)
        save_media_item(item, caption, update.effective_user.id)
    context.user_data.clear()
    await update.message.reply_text(
        f"جدّلت {len(items)} عنصر في {ch.get('title')}:\n"
        f"الأول {core.format_dt(times[0], TZ_NAME)}\n"
        f"الأخير {core.format_dt(times[-1], TZ_NAME)}",
        reply_markup=main_menu(user_role(update.effective_user.id)))


# ---------------------------------------------------------------- templates
async def show_templates(update: Update, context):
    rows = []
    for t in store.list("templates"):
        rows.append([InlineKeyboardButton(f"{t.get('name')}",
                                          callback_data=f"tpl:{t['id']}")])
    rows.append([InlineKeyboardButton("قالب جديد",
                                      callback_data="tpl_add")])
    rows.append([InlineKeyboardButton("الرجوع", callback_data="home")])
    await update.callback_query.edit_message_text(
        "القوالب\nمتغيرات: {title} {channel} {date} {n} {total}",
        reply_markup=InlineKeyboardMarkup(rows))


async def template_detail(update: Update, context, tpl_id: str):
    t = store.get("templates", tpl_id)
    if not t:
        await update.callback_query.answer("القالب غير موجود", show_alert=True)
        return
    rows = [[InlineKeyboardButton("حذف", callback_data=f"tpl_del:{tpl_id}")],
            [InlineKeyboardButton("الرجوع", callback_data="templates")]]
    await update.callback_query.edit_message_text(
        f"{t.get('name')}\n\n{t.get('body')}",
        reply_markup=InlineKeyboardMarkup(rows))


# ---------------------------------------------------------------- media lib
def save_media_item(content: dict, caption: str, user_id: int) -> dict:
    digest = core.content_hash(content.get("type", ""),
                               content.get("file_unique_id", ""), "", "")
    for existing in store.list("media"):
        if existing.get("content_hash") == digest:
            return existing  # dedup library
    doc = {"id": core.new_id("media_"), "content": content,
           "caption": caption, "content_hash": digest,
           "storage_path": "", "added_by": user_id,
           "created_at": core.iso(datetime.now(timezone.utc))}
    store.put("media", doc["id"], doc)
    return doc


async def upload_to_storage(context, doc: dict):
    """Optional best-effort copy to Firebase Storage, only if a bucket
    was configured (Blaze). Default: no-op, file_id in Firestore."""
    if not media_storage.enabled or doc.get("storage_path"):
        return
    try:
        tg_file = await context.bot.get_file(doc["content"]["file_id"])
        data = bytes(await tg_file.download_as_bytearray())
        ext = {"photo": "jpg", "video": "mp4", "animation": "mp4"}.get(
            doc["content"]["type"], "bin")
        path = f"media/{doc['id']}.{ext}"
        if media_storage.upload(path, data):
            doc["storage_path"] = path
            store.put("media", doc["id"], doc)
    except Exception as exc:
        print(f"[media] storage upload skipped: {exc}")


async def show_media(update: Update, context):
    items = sorted(store.list("media"),
                   key=lambda m: m.get("created_at") or "", reverse=True)
    rows = []
    for m in items[:30]:
        label = (m.get("caption") or m["content"].get("file_name")
                 or m["content"]["type"])[:40]
        rows.append([InlineKeyboardButton(
            label, callback_data=f"media:{m['id']}")])
    rows.append([InlineKeyboardButton("رفع للمكتبة",
                                      callback_data="media_add")])
    rows.append([InlineKeyboardButton("الرجوع", callback_data="home")])
    await update.callback_query.edit_message_text(
        f"مكتبة الوسائط ({len(items)})\n"
        f"التخزين: {'Firebase Storage' if media_storage.enabled else 'معرف تلجرام'}",
        reply_markup=InlineKeyboardMarkup(rows))


async def media_detail(update: Update, context, media_id: str):
    m = store.get("media", media_id)
    if not m:
        await update.callback_query.answer("غير موجود", show_alert=True)
        return
    rows = [
        [InlineKeyboardButton("جدولة من المكتبة",
                              callback_data=f"media_sched:{media_id}"),
         InlineKeyboardButton("حذف",
                              callback_data=f"media_del:{media_id}")],
        [InlineKeyboardButton("الرجوع", callback_data="media")],
    ]
    await update.callback_query.edit_message_text(
        f"{m['content']['type']}\n{m.get('caption') or ''}\n"
        f"أضيف: {core.format_dt(m.get('created_at'), TZ_NAME)}",
        reply_markup=InlineKeyboardMarkup(rows))


# ---------------------------------------------------------------- lists
async def show_pending(update: Update, context):
    posts = [p for p in store.list("posts") if p.get("status") == "pending"]
    posts.sort(key=lambda p: p.get("scheduled_at") or "")
    rows = []
    for p in posts[:30]:
        rows.append([InlineKeyboardButton(
            f"{core.format_dt(p['scheduled_at'], TZ_NAME)} • "
            f"{p.get('channel_title')} • {p['content']['type']}",
            callback_data=f"post:{p['id']}")])
    rows.append([InlineKeyboardButton("الرجوع", callback_data="home")])
    await update.callback_query.edit_message_text(
        f"المنشورات المجدولة ({len(posts)})",
        reply_markup=InlineKeyboardMarkup(rows))


async def post_detail(update: Update, context, post_id: str):
    p = store.get("posts", post_id)
    if not p:
        await update.callback_query.answer("غير موجود", show_alert=True)
        return
    text = (f"{core.format_dt(p['scheduled_at'], TZ_NAME)}\n"
            f"القناة: {p.get('channel_title')}\n"
            f"النوع: {p['content']['type']}\n"
            f"{p['content'].get('text') or p.get('caption') or ''}")
    rows = [
        [InlineKeyboardButton("انشر الآن",
                              callback_data=f"post_now:{post_id}"),
         InlineKeyboardButton("إلغاء",
                              callback_data=f"post_del:{post_id}")],
        [InlineKeyboardButton("الرجوع", callback_data="pending")],
    ]
    await update.callback_query.edit_message_text(
        text[:3500], reply_markup=InlineKeyboardMarkup(rows))


async def show_stats(update: Update, context):
    stats = core.compute_stats(store.list("posts"), store.list("logs"),
                               channels())
    lines = ["الإحصائيات"]
    for ch in channels():
        b = stats["channels"].get(str(ch["chat_id"]), {})
        subs = ""
        try:
            count = await context.bot.get_chat_member_count(ch["chat_id"])
            subs = f" • مشتركين {count}"
        except TelegramError:
            pass
        lines.append(
            f"\n{ch.get('title')}{subs}\n"
            f"مجدول {b.get('pending', 0)} • منشور {b.get('published', 0)} • "
            f"فاشل {b.get('failed', 0)}\n"
            f"آخر نشر: {core.format_dt(b.get('last_published'), TZ_NAME)}")
    t = stats["totals"]
    lines.append(f"\nالإجمالي: مجدول {t['pending']} • منشور {t['published']} "
                 f"• فاشل {t['failed']}")
    await update.callback_query.edit_message_text(
        "\n".join(lines), reply_markup=BACK)


async def show_log(update: Update, context):
    logs = sorted(store.list("logs"),
                  key=lambda l: l.get("published_at") or "", reverse=True)[:20]
    lines = ["آخر سجل نشر"]
    for log in logs:
        icon = "" if log.get("status") == "published" else ""
        lines.append(f"{icon} {core.format_dt(log.get('published_at'), TZ_NAME)}"
                     f" • {log.get('channel_title')} • {log.get('type')}"
                     + (f" • {log.get('error')}" if log.get("error") else ""))
    if not logs:
        lines.append("لا شيء بعد.")
    await update.callback_query.edit_message_text(
        "\n".join(lines)[:3500], reply_markup=BACK)


# ---------------------------------------------------------------- roles/backup
async def show_roles(update: Update, context):
    rows = []
    for r in store.list("roles"):
        rows.append([InlineKeyboardButton(
            f"{r.get('user_id')} — {r.get('role')}",
            callback_data=f"role_del:{r['user_id']}")])
    rows.append([InlineKeyboardButton("إضافة بصلاحية",
                                      callback_data="role_add")])
    rows.append([InlineKeyboardButton("الرجوع", callback_data="home")])
    await update.callback_query.edit_message_text(
        "الأدمن والصلاحيات\nowner > admin > editor > viewer\n"
        "اضغط اسم لحذفه.", reply_markup=InlineKeyboardMarkup(rows))


async def send_backup(update: Update, context):
    data = {name: store.list(name) for name in core.BACKUP_COLLECTIONS}
    payload = core.make_backup(data)
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode()
    await context.bot.send_document(
        update.effective_chat.id,
        document=io.BytesIO(raw),
        filename=f"automation-backup-{datetime.now():%Y%m%d-%H%M}.json",
        caption="نسخة احتياطية (قنوات/قوالب/مجدولة/وسائط/صلاحيات). "
                "للاستعادة: /restore ثم أرسل الملف.")


async def restore_backup(update: Update, context):
    doc = update.message.document
    if not doc:
        await update.message.reply_text("أرسل ملف النسخة الاحتياطية JSON.")
        return
    tg_file = await doc.get_file()
    raw = bytes(await tg_file.download_as_bytearray())
    try:
        clean = core.validate_backup(json.loads(raw.decode("utf-8")))
    except (ValueError, UnicodeDecodeError) as exc:
        await update.message.reply_text(f"{exc}")
        return
    counts = {}
    for name, items in clean.items():
        for item in items:
            doc_id = item.get("id") or item.get("user_id")
            if doc_id:
                store.put(name, str(doc_id), item)
        counts[name] = len(items)
    context.user_data.clear()
    await update.message.reply_text(f"استعدت النسخة: {counts}")


# ---------------------------------------------------------------- publisher
def buttons_markup(post: dict) -> InlineKeyboardMarkup | None:
    rows = [[InlineKeyboardButton(core.strip_emojis(b["text"]), url=b["url"])
             for b in row]
            for row in post.get("buttons") or []]
    return InlineKeyboardMarkup(rows) if rows else None


async def publish_post(app: Application, post: dict) -> bool:
    ch = store.get("channels", post.get("channel_doc", ""))
    if ch and ch.get("paused"):
        return False  # stays pending until resumed
    content, caption = post["content"], post.get("caption") or None
    markup = buttons_markup(post)
    # dedup gate: never re-post identical content to same channel in window
    if core.is_duplicate(store.list("logs"), post["channel_id"],
                         post["content_hash"], DEDUP_WINDOW_HOURS):
        post["status"] = "skipped_duplicate"
        store.put("posts", post["id"], post)
        await alert_admins(app, f"تخطيت منشور مكرر في "
                                f"{post.get('channel_title')}.")
        return False
    try:
        kind = content["type"]
        if kind == "text":
            msg = await app.bot.send_message(
                post["channel_id"], content.get("text") or caption or "",
                reply_markup=markup)
        elif kind == "photo":
            msg = await app.bot.send_photo(
                post["channel_id"], content["file_id"], caption=caption,
                reply_markup=markup)
        elif kind == "video":
            msg = await app.bot.send_video(
                post["channel_id"], content["file_id"], caption=caption,
                reply_markup=markup)
        elif kind == "animation":
            msg = await app.bot.send_animation(
                post["channel_id"], content["file_id"], caption=caption,
                reply_markup=markup)
        else:
            msg = await app.bot.send_document(
                post["channel_id"], content["file_id"], caption=caption,
                reply_markup=markup)
    except TelegramError as exc:
        post["attempts"] = int(post.get("attempts", 0)) + 1
        if post["attempts"] >= MAX_ATTEMPTS:
            post["status"] = "failed"
            store.put("logs", core.new_id("log_"), {
                "channel_id": post["channel_id"],
                "channel_title": post.get("channel_title"),
                "type": content["type"], "status": "failed",
                "content_hash": post["content_hash"], "error": str(exc)[:300],
                "published_at": core.iso(datetime.now(timezone.utc))})
            await alert_admins(
                app, f"فشل نشر منشور في {post.get('channel_title')} "
                     f"بعد {MAX_ATTEMPTS} محاولات: {exc}")
        else:
            delay = core.retry_delay_seconds(post["attempts"])
            post["next_retry_at"] = core.iso(
                datetime.now(timezone.utc) + timedelta(seconds=delay))
        store.put("posts", post["id"], post)
        return False
    post["status"] = "published"
    post["published_at"] = core.iso(datetime.now(timezone.utc))
    post["message_id"] = msg.message_id
    store.put("posts", post["id"], post)
    store.put("logs", core.new_id("log_"), {
        "channel_id": post["channel_id"],
        "channel_title": post.get("channel_title"),
        "type": content["type"], "status": "published",
        "content_hash": post["content_hash"], "message_id": msg.message_id,
        "published_at": post["published_at"]})
    # recurring: queue next occurrence
    nxt = core.next_recurrence(core.parse_iso(post["scheduled_at"]),
                               post.get("recurrence"))
    if nxt:
        if nxt <= datetime.now(timezone.utc):
            nxt = core.next_recurrence(datetime.now(timezone.utc),
                                       post["recurrence"]) or nxt
        channel_doc = ch or {"id": post.get("channel_doc"),
                             "chat_id": post["channel_id"],
                             "title": post.get("channel_title")}
        follow = make_post(channel_doc, content, nxt, post.get("caption", ""),
                           post.get("buttons"), post.get("recurrence"),
                           post.get("template_id", ""))
        store.put("posts", follow["id"], follow)
    return True


async def publish_due(app: Application):
    for post in core.due_posts(store.list("posts")):
        await publish_post(app, post)


async def alert_admins(app: Application, text: str):
    targets = set(OWNER_IDS)
    for r in store.list("roles"):
        if r.get("role") in ("owner", "admin"):
            targets.add(int(r["user_id"]))
    for uid in targets:
        try:
            await app.bot.send_message(uid, text)
        except TelegramError:
            pass


async def low_stock_check(app: Application):
    stats = core.compute_stats(store.list("posts"), store.list("logs"),
                               channels())
    low = [c for c in core.low_stock_channels(stats, LOW_THRESHOLD)
           if not (store.get("channels", "") or {}).get("paused")]
    # only alert once per channel per day
    today = core.now_tz(TZ_NAME).strftime("%Y-%m-%d")
    marker = store.get("settings", "low_alerts") or {"id": "low_alerts"}
    sent = marker.get("sent", {})
    fresh = []
    for item in low:
        key = str(item["channel_id"])
        if sent.get(key) != today:
            fresh.append(item)
            sent[key] = today
    if fresh:
        marker["sent"] = sent
        store.put("settings", "low_alerts", marker)
        lines = ["منشورات مجدولة قليلة:"]
        lines += [f"• {i['title']}: باقي {i['pending']}" for i in fresh]
        await alert_admins(app, "\n".join(lines))


# ---------------------------------------------------------------- callbacks
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    uid = update.effective_user.id
    data = query.data or ""
    action_map = {"channels": "view", "schedule": "schedule",
                  "batch": "schedule", "media": "view",
                  "templates": "view", "pending": "view", "stats": "view",
                  "log": "view", "backup": "backup", "roles": "manage_roles",
                  "ch_add": "manage_channels", "tpl_add": "manage_templates",
                  "media_add": "manage_media", "role_add": "manage_roles"}
    head = data.split(":")[0]
    if head in action_map and not allowed(uid, action_map[head]):
        await deny(update)
        return
    if data == "help":
        await show_help(update, context)
    elif data == "help_guide":
        await show_help_guide(update, context)
    elif data == "contact":
        await show_contact(update, context)
    elif data == "ads":
        await show_contact(update, context, ads=True)
    elif data == "home":
        await show_home(update, context)
    elif data == "channels":
        await show_channels(update, context)
    elif data == "ch_add":
        context.user_data["state"] = "add_channel"
        await query.edit_message_text(
            "أرسل معرف القناة مثل @Kahrabidia أو حوّل رسالة منها.\n"
            "لازم البوت يكون أدمن فيها بصلاحية نشر.", reply_markup=BACK)
    elif data.startswith("ch_pause:"):
        if not allowed(uid, "manage_channels"):
            return await deny(update)
        ch = store.get("channels", data.split(":", 1)[1])
        if ch:
            ch["paused"] = not ch.get("paused")
            store.put("channels", ch["id"], ch)
            await channel_detail(update, context, ch["id"])
    elif data.startswith("ch_del:"):
        if not allowed(uid, "manage_channels"):
            return await deny(update)
        store.delete("channels", data.split(":", 1)[1])
        await show_channels(update, context)
    elif data.startswith("ch:"):
        await channel_detail(update, context, data.split(":", 1)[1])
    elif data == "schedule":
        await start_schedule(update, context)
    elif data.startswith("sched_ch:"):
        if not allowed(uid, "schedule"):
            return await deny(update)
        await start_schedule(update, context, data.split(":", 1)[1])
    elif data == "batch":
        await start_batch(update, context)
    elif data.startswith("batch_ch:"):
        if not allowed(uid, "schedule"):
            return await deny(update)
        await start_batch(update, context, data.split(":", 1)[1])
    elif data == "batch_done":
        await batch_ask_config(update, context)
    elif data == "templates":
        await show_templates(update, context)
    elif data == "tpl_add":
        context.user_data["state"] = "template_name"
        await query.edit_message_text("اسم القالب؟", reply_markup=BACK)
    elif data.startswith("tpl_del:"):
        if not allowed(uid, "manage_templates"):
            return await deny(update)
        store.delete("templates", data.split(":", 1)[1])
        await show_templates(update, context)
    elif data.startswith("tpl:"):
        await template_detail(update, context, data.split(":", 1)[1])
    elif data == "media":
        await show_media(update, context)
    elif data == "media_add":
        context.user_data["state"] = "media_upload"
        await query.edit_message_text(
            "أرسل صورة أو فيديو أو ملف لحفظه في المكتبة.", reply_markup=BACK)
    elif data.startswith("media_sched:"):
        if not allowed(uid, "schedule"):
            return await deny(update)
        m = store.get("media", data.split(":", 1)[1])
        if not m:
            return
        context.user_data.update({"content": m["content"],
                                  "caption": m.get("caption", "")})
        await query.edit_message_text(
            "اختر القناة:", reply_markup=channel_picker("media_ch"))
    elif data.startswith("media_ch:"):
        ch = store.get("channels", data.split(":", 1)[1])
        context.user_data.update({"channel": ch, "state": "sched_when"})
        await query.edit_message_text(
            "متى ينشر؟ اكتب: الآن / بكرة 8 مساءً / 2027-01-05 20:00",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("نشر فوري", callback_data="when:now")],
                [InlineKeyboardButton("الرجوع", callback_data="home")]]))
    elif data.startswith("media_del:"):
        if not allowed(uid, "manage_media"):
            return await deny(update)
        m = store.get("media", data.split(":", 1)[1])
        if m:
            media_storage.delete(m.get("storage_path", ""))
            store.delete("media", m["id"])
        await show_media(update, context)
    elif data.startswith("media:"):
        await media_detail(update, context, data.split(":", 1)[1])
    elif data == "pending":
        await show_pending(update, context)
    elif data.startswith("post_now:"):
        if not allowed(uid, "publish_now"):
            return await deny(update)
        p = store.get("posts", data.split(":", 1)[1])
        if p:
            p["scheduled_at"] = core.iso(datetime.now(timezone.utc))
            p["next_retry_at"] = None
            store.put("posts", p["id"], p)
            await publish_due(context.application)
        await show_pending(update, context)
    elif data.startswith("post_del:"):
        if not allowed(uid, "delete_post"):
            return await deny(update)
        store.delete("posts", data.split(":", 1)[1])
        await show_pending(update, context)
    elif data.startswith("post:"):
        await post_detail(update, context, data.split(":", 1)[1])
    elif data == "stats":
        await show_stats(update, context)
    elif data == "log":
        await show_log(update, context)
    elif data == "backup":
        await send_backup(update, context)
    elif data == "roles":
        await show_roles(update, context)
    elif data == "role_add":
        context.user_data["state"] = "role_add"
        await query.edit_message_text(
            "اكتب رقم المستخدم والصلاحية، مثال:\n123456789 editor\n"
            "الصلاحيات: admin / editor / viewer", reply_markup=BACK)
    elif data.startswith("role_del:"):
        if not allowed(uid, "manage_roles"):
            return await deny(update)
        store.delete("roles", data.split(":", 1)[1])
        await show_roles(update, context)
    elif data == "when:now":
        context.user_data["when"] = datetime.now(timezone.utc)
        await ask_recurrence(update, context)
    elif data == "when:custom":
        context.user_data["state"] = "sched_when"
        await query.edit_message_text(
            "اكتب الوقت: بكرة 8 مساءً / 2027-01-05 20:00 / +2h",
            reply_markup=BACK)
    elif data == "when:template":
        rows = [[InlineKeyboardButton(t.get("name"),
                                      callback_data=f"usetpl:{t['id']}")]
                for t in store.list("templates")]
        rows.append([InlineKeyboardButton("بدون قالب",
                                          callback_data="usetpl:none")])
        await query.edit_message_text(
            "اختر قالب الوصف:", reply_markup=InlineKeyboardMarkup(rows))
    elif data.startswith("usetpl:"):
        tpl_id = data.split(":", 1)[1]
        if tpl_id != "none":
            t = store.get("templates", tpl_id)
            if t:
                context.user_data.update({"template_body": t["body"],
                                          "template_id": tpl_id})
        context.user_data["state"] = "sched_when"
        await query.edit_message_text(
            "متى ينشر؟ اكتب: الآن / بكرة 8 مساءً / 2027-01-05 20:00",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("نشر فوري", callback_data="when:now")],
                [InlineKeyboardButton("الرجوع", callback_data="home")]]))
    elif data.startswith("rec:"):
        kind = data.split(":", 1)[1]
        if kind == "custom":
            context.user_data["state"] = "sched_recurrence"
            await query.edit_message_text("اكتب: كل 3 أيام", reply_markup=BACK)
            return
        context.user_data["recurrence"] = (
            None if kind == "none" else {"kind": kind})
        await ask_buttons(update, context)
    elif data == "btn:none":
        context.user_data["buttons"] = []
        await confirm_schedule(update, context)
    elif data == "btn:confirm":
        await confirm_schedule(update, context)
    elif data == "btn:edit":
        await ask_buttons(update, context)
    elif data == "btn:auto":
        ch = context.user_data.get("channel") or {}
        username = (ch.get("username") or "").lstrip("@")
        if not username:
            await query.edit_message_text(
                "قناتك بدون معرف عام، اختر زر جاهز وأرسل رابطه.")
            await ask_buttons(update, context)
            return
        context.user_data["buttons"] = core.preset_button(
            "subscribe", f"https://t.me/{username}")
        await preview_buttons(update, context)
    elif data.startswith("btn:preset:"):
        key = data.split(":", 2)[2]
        label = dict(core.PRESET_BUTTONS).get(key, "")
        context.user_data.update({"state": "sched_button_link",
                                  "preset_key": key})
        await query.edit_message_text(
            f"اخترت زر «{label}».\n"
            "أرسل الرابط اللي يفتحه الزر بس، مثل:\n"
            "https://t.me/YourChannel",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("الرجوع لاختيار الأزرار",
                                      callback_data="btn:edit")]]))
    elif data == "btn:custom":
        context.user_data["state"] = "sched_buttons_custom"
        await query.edit_message_text(
            "اكتب كل زر في سطر بهذي الطريقة:\n"
            "اسم الزر | الرابط\n\n"
            "مثال جاهز للنسخ:\n"
            "الموقع | https://kahrabidia.com ;; "
            "اشترك | https://t.me/Kahrabidia\n\n"
            "العلامة ;; تعني زرين جنب بعض في نفس السطر. "
            "وكل سطر جديد يعني صف أزرار جديد تحت اللي قبله.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("بدون أزرار، تخطى",
                                      callback_data="btn:none")],
                [InlineKeyboardButton("الرجوع لاختيار الأزرار",
                                      callback_data="btn:edit")]]))


# ---------------------------------------------------------------- messages
async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    msg = update.message
    if msg is None:
        return
    state = context.user_data.get("state")
    # forwarded channel message while adding a channel
    if state == "add_channel":
        origin = getattr(msg, "forward_origin", None)
        chat = getattr(origin, "chat", None) if origin else None
        if chat is not None:
            await add_channel(update, context, chat.id)
            return
        try:
            ref = core.validate_channel_ref(msg.text or "")
        except ValueError as exc:
            await msg.reply_text(str(exc))
            return
        await add_channel(update, context, ref)
        return
    if not allowed(uid, "view"):
        await deny(update)
        return
    try:
        if state == "sched_content":
            await schedule_content_received(update, context)
        elif state == "sched_when":
            context.user_data["when"] = core.parse_when(msg.text or "", TZ_NAME)
            await ask_recurrence(update, context)
        elif state == "sched_recurrence":
            context.user_data["recurrence"] = core.parse_recurrence(
                msg.text or "")
            await ask_buttons(update, context)
        elif state == "sched_button_link":
            context.user_data["buttons"] = core.preset_button(
                context.user_data.get("preset_key", ""), msg.text or "")
            await preview_buttons(update, context)
        elif state in ("sched_buttons", "sched_buttons_custom"):
            # typed buttons directly (custom screen or shortcut)
            context.user_data["buttons"] = core.parse_inline_buttons(
                msg.text or "")
            if context.user_data["buttons"]:
                await preview_buttons(update, context)
            else:
                await confirm_schedule(update, context)
        elif state == "batch_collect":
            if (msg.text or "").strip() in ("تم", "done", "/done"):
                context.user_data["state"] = "batch_config"
                await msg.reply_text(
                    "اكتب بداية الجدولة، مثال: بكرة 8 مساءً\n"
                    "أو: 2027-01-05 20:00 كل 2 يوم")
            else:
                await batch_item_received(update, context)
        elif state == "batch_config":
            await batch_create(update, context, msg.text or "")
        elif state == "template_name":
            context.user_data.update({"template_name": (msg.text or "").strip(),
                                      "state": "template_body"})
            await msg.reply_text(
                "نص القالب. متغيرات: {title} {channel} {date} {n} {total}\n"
                "مثال:\n{title}\n\nتابعنا في {channel} #كهربيديا")
        elif state == "template_body":
            doc = {"id": core.new_id("tpl_"),
                   "name": context.user_data.get("template_name", "قالب"),
                   "body": msg.text or "",
                   "created_at": core.iso(datetime.now(timezone.utc))}
            store.put("templates", doc["id"], doc)
            context.user_data.clear()
            await msg.reply_text(f"حفظت القالب: {doc['name']}",
                                 reply_markup=main_menu(user_role(uid)))
        elif state == "media_upload":
            content = extract_content(msg)
            if not content or content["type"] == "text":
                await msg.reply_text("أرسل صورة أو فيديو أو ملف.")
                return
            doc = save_media_item(content, msg.caption or "", uid)
            await upload_to_storage(context, doc)
            context.user_data.clear()
            await msg.reply_text("حفظته في مكتبة الوسائط.",
                                 reply_markup=main_menu(user_role(uid)))
        elif state == "role_add":
            parts = (msg.text or "").split()
            if len(parts) != 2 or not parts[0].isdigit() \
                    or parts[1] not in ("admin", "editor", "viewer"):
                await msg.reply_text("الصيغة: 123456789 editor")
                return
            store.put("roles", parts[0],
                      {"user_id": int(parts[0]), "role": parts[1]})
            context.user_data.clear()
            await msg.reply_text(f"أضفت {parts[0]} بصلاحية {parts[1]}",
                                 reply_markup=main_menu(user_role(uid)))
        elif state == "restore":
            await restore_backup(update, context)
        else:
            await show_home(update, context)
    except ValueError as exc:
        await msg.reply_text(f"خطأ: {exc}")


async def cmd_backup(update: Update, context):
    if not allowed(update.effective_user.id, "backup"):
        return await deny(update)
    await send_backup(update, context)


async def cmd_restore(update: Update, context):
    if not allowed(update.effective_user.id, "restore"):
        return await deny(update)
    context.user_data["state"] = "restore"
    await update.message.reply_text("أرسل ملف النسخة الاحتياطية JSON.")


async def cmd_stats(update: Update, context):
    if not allowed(update.effective_user.id, "view"):
        return await deny(update)
    # reuse stats renderer via a fake callback-less path
    stats = core.compute_stats(store.list("posts"), store.list("logs"),
                               channels())
    t = stats["totals"]
    await update.message.reply_text(
        f"مجدول {t['pending']} • منشور {t['published']} • فاشل {t['failed']}")


# ---------------------------------------------------------------- runtime
def start_health_server():
    port = int(os.environ.get("PORT", "10000"))

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"ok": True, "store": store.backend}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    threading.Thread(
        target=lambda: HTTPServer(("0.0.0.0", port), Handler).serve_forever(),
        daemon=True).start()


async def scheduler_loop(app: Application):
    tick = 0
    while True:
        try:
            await publish_due(app)
            tick += 1
            if tick % 120 == 0:  # hourly low-stock check
                await low_stock_check(app)
        except Exception as exc:
            print(f"[scheduler] {exc}")
        await asyncio.sleep(30)


async def post_init(app: Application):
    asyncio.create_task(scheduler_loop(app))
    print(f"[bot] store={store.backend} "
          f"storage={'firebase' if media_storage.enabled else 'telegram-id'}")


def main():
    if not TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN غير مضبوط في البيئة")
    if not OWNER_IDS:
        print("[bot] تحذير: AUTOMATION_OWNER_IDS فاضي، "
              "ما أحد يقدر يدير البوت")
    start_health_server()
    app = Application.builder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("myid", cmd_myid))
    app.add_handler(CommandHandler("help", show_help))
    app.add_handler(CommandHandler("backup", cmd_backup))
    app.add_handler(CommandHandler("restore", cmd_restore))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, on_message))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
