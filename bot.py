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
import contextvars
import hashlib
import hmac
import io
import json
import os
import re
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from telegram import (BotCommand, ChatAdministratorRights,
                      InlineKeyboardButton, InlineKeyboardMarkup,
                      InputMediaPhoto, KeyboardButton,
                      KeyboardButtonRequestChat,
                      KeyboardButtonRequestUsers, LabeledPrice,
                      ReplyKeyboardMarkup, ReplyKeyboardRemove, Update)
from telegram.constants import ParseMode
from telegram.error import RetryAfter, TelegramError
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler,
                          MessageReactionHandler,
                          PreCheckoutQueryHandler, filters)
from telegram.request import HTTPXRequest

import ai_assistant
import contest_ads_actions
import milestone_actions
import pack5_actions
import word_actions
import stats_chart
import stats_flex
import jabal_actions
import limit_overflow
import batch_cycles
import plan_freeze
import media_caption
import word_nav
import word_all
import smart_words
import core
from store import make_store

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
# Guide channel username (without @), set by Khaled after he
# creates the channel; the button stays hidden while unset.
_guide_raw = os.environ.get(
    "AUTOMATION_GUIDE_CHANNEL",
    "AutomaticPostingGuide").strip().lstrip("@")
GUIDE_CHANNEL = _guide_raw if re.fullmatch(
    r"[A-Za-z0-9_]{5,32}", _guide_raw) else ""
OWNER_IDS = {int(x) for x in os.environ.get(
    "AUTOMATION_OWNER_IDS", "").replace(" ", "").split(",") if x.isdigit()}
TZ_NAME = os.environ.get("AUTOMATION_TZ", core.DEFAULT_TZ)
LOW_THRESHOLD = int(os.environ.get("AUTOMATION_LOW_THRESHOLD", "3"))
DEDUP_WINDOW_HOURS = float(os.environ.get("AUTOMATION_DEDUP_HOURS", "720"))
MAX_ATTEMPTS = 3
HELP_IMAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "assets", "help-steps.webp")
RATE_LIMITER = core.RateLimiter()

# One global send pacer for publishing, broadcasts, and alerts:
# ~20 messages/second overall (under Telegram's ~30/s), at most
# one per second to the same chat.  RetryAfter is honoured by
# callers with its exact duration.
_SEND_LOCK = asyncio.Lock()
_SEND_STATE = {"next_global": 0.0, "per_chat": {}}


async def send_pace(chat_id=None):
    async with _SEND_LOCK:
        now = time.monotonic()
        wait = max(0.0, _SEND_STATE["next_global"] - now)
        if chat_id is not None:
            wait = max(wait, _SEND_STATE["per_chat"].get(
                chat_id, 0.0) - now)
        start = now + wait
        _SEND_STATE["next_global"] = start + 0.05
        if chat_id is not None:
            if len(_SEND_STATE["per_chat"]) > 10000:
                _SEND_STATE["per_chat"] = {
                    k: v for k, v in
                    _SEND_STATE["per_chat"].items() if v > now}
            _SEND_STATE["per_chat"][chat_id] = start + 1.0
    if wait > 0:
        await asyncio.sleep(wait)
STARTED_AT = datetime.now(timezone.utc)
BUILD_ID = "2027-01-01-double-full-audit"
_LAST_SCHEDULER_TICK = None  # time.monotonic() of last scheduler loop

# Per-tap memoisation. One button tap used to re-read the same user /
# role / subscription / settings / collection many times (visible()
# alone read the role once per listed item), and every synchronous
# store call on a cache miss blocked the event loop -- including the
# callback ack of every other tap. Now the tap wrapper prefetches the
# needed docs/lists in parallel off the event loop, and helpers below
# serve repeats from this memo. Entries carry the store's per-
# collection write version, so a write inside the same tap (delete a
# post, then re-render the list) invalidates exactly that collection.
_TAP_CACHE: contextvars.ContextVar = contextvars.ContextVar(
    "tap_cache", default=None)
_TAP_STATS = {"count": 0, "last_ms": 0.0, "avg_ms": 0.0,
              "slowest_ms": 0.0, "last_head": "",
              "last_cache_misses": 0, "last_cache_hits": 0}


def _store_version(collection: str) -> int:
    versions = getattr(store, "versions", None) or {}
    return versions.get(collection, 0)


def _tap_get(collection: str, doc_id) -> dict | None:
    cache = _TAP_CACHE.get()
    if cache is None:
        return store.get(collection, str(doc_id))
    key = (collection, str(doc_id))
    entry = cache["docs"].get(key)
    if entry is not None and entry[0] == _store_version(collection):
        return entry[1]
    doc = store.get(collection, str(doc_id))
    cache["docs"][key] = (_store_version(collection), doc)
    return doc


def _tap_list(collection: str) -> list[dict]:
    cache = _TAP_CACHE.get()
    if cache is None:
        return store.list(collection)
    entry = cache["lists"].get(collection)
    if entry is not None and entry[0] == _store_version(collection):
        return entry[1]
    docs = store.list(collection)
    cache["lists"][collection] = (_store_version(collection), docs)
    return docs


def _new_tap_cache() -> dict:
    return {"docs": {}, "lists": {}, "settings": {}, "role": {},
            "plan": {}}


# Collections each screen actually needs, prefetched in parallel
# before the handler runs so no synchronous Firestore read can block
# the event loop (or the ack) mid-tap.
_TAP_LISTS = {
    "channels": ("channels",), "ch": ("channels",),
    "ch_add": ("channels",), "ch_pause": ("channels",),
    "schedule": ("channels",), "sched_ch": ("channels",),
    "batch": ("channels",), "welcome_start": ("channels",),
    "media": ("media",), "media_filter": ("media",),
    "media_page": ("media",), "media_search": ("media",),
    "media_clear_search": ("media",), "media_query": ("media",),
    "sched_media": ("media",), "batch_media": ("media",),
    "templates": ("templates",),
    "pending": ("posts",), "pending_select": ("posts",),
    "pending_toggle": ("posts",), "pending_action": ("posts",),
    "post": ("posts",), "stats": ("posts", "logs", "channels"),
    "log": ("logs", "posts"),
    "plans": ("channels", "posts"), "plan_detail": ("channels", "posts"),
    "set": ("templates",),
    "dev": ("users", "channels", "posts", "logs", "payments",
            "subscriptions", "templates", "media"),
    "backup": ("channels", "templates", "posts", "media"),
    "roles": ("roles",),
}


async def _prefetch_tap(uid: int, head: str):
    """Load this tap's docs/lists in parallel, off the event loop.

    Memory-cache hits are taken without any network call; misses run
    in worker threads concurrently. Owner skips role/subscription
    reads (owner short-circuits them everywhere)."""
    cache = _TAP_CACHE.get()
    if cache is None:
        return
    jobs = []

    async def load_doc(collection, doc_id):
        peek = getattr(store, "peek_doc", None)
        if peek is not None:
            found, doc = peek(collection, str(doc_id))
            if found:
                cache["docs"][(collection, str(doc_id))] = (
                    _store_version(collection), doc)
                return
        aget = getattr(store, "aget", None)
        doc = await (aget(collection, str(doc_id)) if aget
                     else asyncio.to_thread(store.get, collection,
                                            str(doc_id)))
        cache["docs"][(collection, str(doc_id))] = (
            _store_version(collection), doc)

    async def load_list(collection):
        peek = getattr(store, "peek_list", None)
        if peek is not None:
            found, docs = peek(collection)
            if found:
                cache["lists"][collection] = (
                    _store_version(collection), docs)
                return
        alist = getattr(store, "alist", None)
        docs = await (alist(collection) if alist
                      else asyncio.to_thread(store.list, collection))
        cache["lists"][collection] = (_store_version(collection), docs)

    jobs.append(load_doc("users", uid))
    if uid not in OWNER_IDS:
        jobs.append(load_doc("roles", uid))
        jobs.append(load_doc("subscriptions", uid))
    names = _TAP_LISTS.get(head, ())
    if uid in OWNER_IDS and head in ("plans", "plan_detail"):
        names = ()  # owner screen shows no channel/post counts
    for name in names:
        jobs.append(load_list(name))
    await asyncio.gather(*jobs, return_exceptions=True)


def _record_tap_stats(head: str, started: float, hits0: int,
                      misses0: int):
    ms = (time.monotonic() - started) * 1000
    _TAP_STATS["count"] += 1
    _TAP_STATS["last_ms"] = ms
    _TAP_STATS["slowest_ms"] = max(_TAP_STATS["slowest_ms"], ms)
    _TAP_STATS["avg_ms"] += (ms - _TAP_STATS["avg_ms"]) / _TAP_STATS["count"]
    _TAP_STATS["last_head"] = head
    _heads = _TAP_STATS.setdefault("heads", {})
    _heads[head] = _heads.get(head, 0) + 1
    _TAP_STATS["last_cache_hits"] = getattr(store, "hits", 0) - hits0
    _TAP_STATS["last_cache_misses"] = getattr(store, "misses", 0) - misses0


_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{4,31}$")


def normalize_contact_url(value: str) -> str:
    """Normalize a contact/ads target, or "" if it is not usable.

    Accepted: a Telegram username with or without @, a t.me /
    telegram.me link to a username, tg://user?id=<numeric id>,
    tg://resolve?domain=<username>, or any other https:// link.
    A bare number (phone number or numeric user id) is rejected:
    https://t.me/<number> opens "no account with this number", so it
    must never become a button URL. Use the @username instead, or
    the explicit tg://user?id= form for a numeric id.
    """
    value = (value or "").strip().strip("<>")
    if not value or any(c.isspace() for c in value):
        return ""
    low = value.lower()
    if low.startswith("tg://user?id="):
        uid = value.split("=", 1)[1].strip()
        return f"tg://user?id={uid}" if uid.isdigit() else ""
    if low.startswith("tg://resolve?domain="):
        value = value.split("=", 1)[1].strip()
        low = value.lower()
    for prefix in ("https://", "http://"):
        if low.startswith(prefix):
            rest = value[len(prefix):]
            host, _, path = rest.partition("/")
            if host.lower() in ("t.me", "telegram.me", "www.t.me",
                                "www.telegram.me"):
                value = path.split("?")[0].split("#")[0]
                break
            return value if "." in host else ""
    else:
        for host in ("t.me/", "telegram.me/", "www.t.me/",
                     "www.telegram.me/"):
            if low.startswith(host):
                value = value[len(host):].split("?")[0].split("#")[0]
                break
    username = value.strip("/").lstrip("@")
    if _USERNAME_RE.match(username):
        return "https://t.me/" + username
    return ""


_CONTACT_WARNING_SEEN = set()


def _contact_url(*env_names):
    """Resolve an optional contact/ads link without ever raising.

    A missing or invalid value is only a missing optional link: it
    returns "" so /start, Help and every other screen still render.
    Only the explicit Contact/Ads screens explain the misconfiguration.
    """
    for name in env_names:
        value = os.environ.get(name, "").strip()
        if not value:
            continue
        url = normalize_contact_url(value)
        if url:
            return url
        warning_key = (name, value)
        if warning_key not in _CONTACT_WARNING_SEEN:
            _CONTACT_WARNING_SEEN.add(warning_key)
            print(f"WARNING: {name} is not a valid Telegram username/link "
                  f"and was ignored. Set it to your @username (not a phone "
                  f"number or numeric id), a https://t.me/username link, "
                  f"or tg://user?id=<numeric id>.")
    return ""


def contact_url():
    return _contact_url("AUTOMATION_CONTACT_URL",
                        "AUTOMATION_CONTACT_USERNAME")


def support_contact_url():
    """Owner's personal Telegram account for support, or "".

    Khaled 2027-01-01: «خلي الدعم على حسابي». Only
    AUTOMATION_CONTACT_USERNAME is honoured here, and only as a
    plain Telegram username (with or without @, or a t.me link to
    one). Any other value -- another site, a phone number, spaces,
    a path, a query -- yields "" so the support screen explains
    the misconfiguration instead of showing a broken or foreign
    link. The username is regex-validated before it is placed in
    the URL, so no injection through the env value is possible.
    """
    value = os.environ.get("AUTOMATION_CONTACT_USERNAME", "").strip()
    if not value or any(c.isspace() for c in value):
        return ""
    low = value.lower()
    for host in ("https://t.me/", "http://t.me/",
                 "https://telegram.me/", "http://telegram.me/",
                 "t.me/", "telegram.me/"):
        if low.startswith(host):
            value = value[len(host):]
            break
    username = value.strip("/").lstrip("@")
    if _USERNAME_RE.match(username):
        return "https://t.me/" + username
    return ""


def ads_url():
    return _contact_url("AUTOMATION_ADS_URL", "AUTOMATION_ADS_USERNAME") or contact_url()


def guide_channel_url():
    """The one guide-and-updates channel (Khaled 2027-01-01:
    «انت حاط قناة شرح وقناة تحديثات وهم نفس القناة»)."""
    return f"https://t.me/{GUIDE_CHANNEL}" if GUIDE_CHANNEL else ""


store, media_storage = make_store()

# ------------------------------------------------------- language/settings
SUPPORTED_LANGUAGES = ("ar", "en")
TIMEZONE_CHOICES = [
    ("Asia/Riyadh", "الرياض", "Riyadh"),
    ("Asia/Dubai", "دبي", "Dubai"),
    ("Asia/Kuwait", "الكويت", "Kuwait"),
    ("Asia/Qatar", "الدوحة", "Doha"),
    ("Africa/Cairo", "القاهرة", "Cairo"),
    ("Asia/Amman", "عمّان", "Amman"),
    ("Asia/Beirut", "بيروت", "Beirut"),
    ("Africa/Casablanca", "الدار البيضاء", "Casablanca"),
    ("Europe/London", "لندن", "London"),
    ("America/New_York", "نيويورك", "New York"),
    ("UTC", "UTC", "UTC"),
]
DEFAULT_USER_SETTINGS = {
    "language": "ar",
    "timezone": TZ_NAME,
    "default_time": "20:00",
    "default_recurrence": "none",
    "default_template_id": "",
    "notify_success": False,
    "notify_failure": True,
    "notify_low": True,
    "notify_before_publish": False,
    "weekly_report": True,
    "custom_alerts": [],
    "low_threshold": 3,
    "dedup_days": 30,
    "appearance_layout": "balanced",   # balanced | compact | list
    "appearance_style": "organized",   # organized | simple | minimal
    "label_style": "short",            # short | clear
    "owner_alerts": True,
    "owner_notify_new_user": True,
    "owner_notify_payment": True,
    "owner_notify_referral": True,
    "auto_backup": True,
    "ad_currency": "",  # "" auto: SAR Arabic, USD English
    "active_channel_ids": [],  # channels kept active when over capacity
    "strong_routing": True,  # complex requests get extra processing
}

# Exact Arabic UI button labels -> English. Dynamic labels are handled
# by patterns in localize_button_label(). User content (channel/template
# names, post button text) is never translated.
BUTTON_TRANSLATIONS_EN = {
    "أكتب أزراري بنفسي": "Write my own buttons",
    "إضافة بصلاحية": "Add with role", "إضافة قناة": "Add channel",
    "إضافة مثال جاهز": "Add ready example", "إلغاء": "Cancel",
    "ابدأ أول منشور": "Start first post", "ابدأ الآن": "Start now",
    "اختر قالبًا للدفعة": "Choose batch template",
    "استخدام في منشور جديد": "Use in a new post",
    "الأدمن والصلاحيات": "Admins and ranks",
    "الإحصائيات": "Statistics", "الاشتراك": "Subscription",
    "الاشتراك المدفوع يعفيني": "Paid plan exempts me",
    "الاشتراك والترقية": "Subscription and upgrade",
    "التالي": "Next", "الخصوصية": "Privacy", "الرجوع": "Back",
    "الرجوع لاختيار الأزرار": "Back to button choices",
    "الرجوع للمساعدة": "Back to Help",
    "الرجوع للمكتبة": "Back to library",
    "الرجوع لمقارنة الخطط": "Back to plan comparison",
    "السابق": "Previous", "الشروط والأحكام": "Terms and Conditions",
    "الشروط والخصوصية": "Terms and Privacy",
    "القائمة الرئيسية": "Main menu", "القنوات": "Channels",
    "القوالب": "Templates", "المجدولة": "Scheduled",
    "المساعدة": "Help", "المنشورات المجدولة": "Scheduled posts",
    "انشر الآن": "Publish now", "بحث": "Search",
    "بدون أزرار، تخطى": "No buttons, skip",
    "بدون قالب": "No template", "تأكيد الجدولة": "Confirm schedule",
    "تحققت من الاشتراك": "I have joined",
    "تصدير الإحصائيات": "Export statistics",
    "تصفير الفلاتر": "Reset filters", "تطبيق قالب": "Apply template",
    "تعديل الأزرار": "Edit buttons",
    "تغيير البداية": "Change start", "تغيير الفاصل": "Change interval",
    "تغيير موعد النشر": "Change publish time",
    "تغيير اللغة": "Change language",
    "تكرار آخر أكتبه": "Type another recurrence",
    "أبني أزراري بالأزرار": "Build my buttons with buttons",
    "أضف زرًا آخر": "Add another button",
    "تم، جدولها": "Done, schedule them", "تواصل معنا": "Contact us",
    "جدولة فيها": "Schedule here",
    "جدولة من المكتبة": "Schedule from library",
    "جدولة منشور": "Schedule a post", "حذف": "Delete",
    "حذف القناة": "Delete channel", "حسب القناة": "By channel",
    "خطتي الحالية": "My current plan",
    "دفعة صور/وسائط": "Photo/media batch",
    "دفعة وسائط لها": "Media batch for it",
    "رفع للمكتبة": "Upload to library",
    "زر اشترك في القناة (تلقائي)": "Join channel button (automatic)",
    "سجل النشر": "Publishing log", "شرح الاستخدام": "How to use",
    "قالب جديد": "New template",
    "قناة الشرح والتحديثات": "Guide and updates channel",
    "كل 3 أيام": "Every 3 days", "كل 5 أيام": "Every 5 days",
    "كل أسبوع": "Every week", "كل القنوات": "All channels",
    "كل يوم": "Every day", "كل يومين": "Every 2 days",
    "للإعلانات": "For advertising", "لوحة المالك": "Owner dashboard",
    "المستخدمون": "Users", "الخطط والاشتراكات": "Plans and subscriptions",
    "تحديث": "Refresh", "الإحصائيات التفصيلية": "Detailed statistics",
    "المدفوعات": "Payments", "رسالة جماعية": "Broadcast message",
    "التنبيهات": "Alerts", "تصدير البيانات": "Export data",
    "بحث عن مستخدم": "Search users",
    "تصدير الإحصائيات الكاملة": "Export full statistics",
    "تصدير المستخدمين": "Export users",
    "منح أو تمديد اشتراك": "Grant or extend subscription",
    "إلغاء الاشتراك": "Cancel subscription",
    "حظر المستخدم": "Ban user", "إلغاء الحظر": "Unban user",
    "تأكيد": "Confirm", "إرسال الآن": "Send now",
    "أكواد الخصم والإحالة": "Discount and referral codes", "إحصائيات المستخدمين": "User statistics", "لديّ رمز خصم": "I have a discount code",
    "إلغاء الكود": "Remove code",
    "أدوات المطور": "Developer tools",
    "حالة النظام": "System status",
    "آخر الأخطاء": "Recent failures",
    "تحديث قائمة الأوامر": "Refresh command menu",
    "تحديث الإحصائيات": "Refresh statistics",
    "تشغيل النشر المستحق": "Run due publishing",
    "فحص الصحة": "Health check",
    "تنبيه تجريبي": "Test alert",
    "مرة وحدة": "Once only", "مسح البحث": "Clear search",
    "مكتبة الوسائط": "Media library",
    "نسخة احتياطية": "Backup", "نسخة احتياطية الآن": "Backup now",
    "تنزيل نسخة احتياطية": "Download backup",
    "استعادة نسخة احتياطية": "Restore backup",
    "الإعدادات": "Settings", "المظهر": "Appearance",
    "اللغة": "Language", "المنطقة الزمنية": "Time zone",
    "وقت النشر الافتراضي": "Default publish time",
    "التكرار الافتراضي": "Default recurrence",
    "التنبيهات": "Notifications", "منع التكرار": "Duplicate prevention",
    "القالب الافتراضي": "Default template",
    "تصدير بياناتي": "Export my data", "حذف بياناتي": "Delete my data",
    "إعادة تعيين الإعدادات": "Reset settings",
    "إيقاف مؤقت": "Pause", "تشغيل": "Resume",
    "نشر فوري": "Publish immediately", "بعد ساعة": "In 1 hour",
    "بعد 3 ساعات": "In 3 hours", "اليوم 8 مساءً": "Today 8 PM",
    "بكرة 9 صباحًا": "Tomorrow 9 AM",
    "بكرة 8 مساءً": "Tomorrow 8 PM",
    "بعد يومين 8 مساءً": "In 2 days 8 PM",
    "وقت آخر أكتبه": "Type another time",
    "اختر يوم وساعة": "Pick day and time",
    "اختر عدد الأيام": "Pick number of days",
    "وقتي الافتراضي": "My default time",
    "تكراري الافتراضي": "My default recurrence",
    "الكل": "All", "الناجح": "Successful", "الفاشل": "Failed",
    "اشترك في القناة": "Join the channel",
    "شاهد المقطع": "Watch the video", "الموقع": "Website",
    "شارك المنشور": "Share the post", "حمّل الملف": "Download file",
    "اطلب الآن": "Order now", "رابط": "Link", "قناة": "Channel",
    "قالب": "Template",
    "تخطيط الأزرار": "Button layout",
    "أسلوب الشاشات": "Screen style",
    "أسماء الأزرار": "Button labels",
    "معاينة المظهر": "Preview appearance",
    "تأكيد حذف بياناتي": "Confirm deleting my data",
    "تحديد للإلغاء": "Select to cancel", "إلغاء الكل": "Cancel all",
    "تحديد منشورات": "Select posts", "نشر الكل الآن": "Publish all now",
    "تغيير موعد الكل": "Reschedule all",
    "تأكيد النشر الآن": "Confirm publish now",
    "تأكيد تغيير الموعد": "Confirm reschedule",
    "الرجوع لتغيير الموعد": "Back to reschedule",
    "تحديد الكل": "Select all", "إلغاء التحديد": "Clear selection",
    "تأكيد الإلغاء": "Confirm cancellation",
    "الرجوع للتحديد": "Back to selection",
    "الرجوع للمجدولة": "Back to scheduled",
    "تأكيد إعادة التعيين": "Confirm reset",
    "العربية": "Arabic",
    "رابط دعوتي": "My invite link",
    "بحث في المجدولة": "Search scheduled",
    "انشره في قناة ثانية": "Post it to another channel",
    "تعديل الوصف": "Edit caption",
    "قدّم ساعة": "Move 1 hour earlier",
    "أخّر ساعة": "Move 1 hour later",
    "تأكيد الحذف": "Confirm delete",
    "مشاركة رابط الدعوة": "Share invite link",
    "عملة أسعار الإعلانات": "Ad price currency",
}
# Common UI headings/phrases in screen text. Longest first when applied.
TEXT_TRANSLATIONS_EN = {
    "بوت أتمتة القنوات": "Channel Automation Bot",
    "اختر القناة:": "Choose a channel:",
    "قنواتك:": "Your channels:",
    "متى ينشر؟ اختر بزر، ما يحتاج تكتب شيئًا.":
        "When should it publish? Choose with a button; no typing needed.",
    "التكرار؟ اختر بزر، ما يحتاج تكتب شيئًا.":
        "Recurrence? Choose with a button; no typing needed.",
    "القناة غير موجودة.": "Channel not found.",
    "ما عندك قنوات بعد. أضف قناة أولًا من «القنوات».":
        "You have no channels yet. Add one first from Channels.",
    "ما عندك قنوات بعد. أضف قناة أولًا.":
        "You have no channels yet. Add a channel first.",
    "أرسل نص أو صورة أو فيديو أو ملف.":
        "Send text, a photo, a video, or a file.",
    "غير موجود.": "Not found.",
    "المعرف:": "Username:", "الحالة:": "Status:",
    "موقوفة مؤقتًا": "Paused", "شغالة": "Active",
    "مجدول:": "Scheduled:", "منشور:": "Published:", "فاشل:": "Failed:",
    "خطتك:": "Your plan:", "التخزين:": "Storage:",
}


def normalize_language(value) -> str:
    value = str(value or "").strip().lower()
    return "en" if value.startswith("en") else "ar"


def get_user_settings(user_id: int) -> dict:
    cache = _TAP_CACHE.get()
    if cache is not None:
        entry = cache["settings"].get(user_id)
        if entry is not None and entry[0] == _store_version("users"):
            return dict(entry[1])
    doc = _tap_get("users", user_id) or {}
    settings = dict(DEFAULT_USER_SETTINGS)
    saved = doc.get("settings") or {}
    if isinstance(saved, dict):
        settings.update({k: v for k, v in saved.items()
                         if k in DEFAULT_USER_SETTINGS})
    # Older builds / direct language field compatibility.
    if "language" not in saved and doc.get("language"):
        settings["language"] = doc["language"]
    settings["language"] = normalize_language(settings.get("language"))
    if settings.get("timezone") not in {x[0] for x in TIMEZONE_CHOICES} \
            and settings.get("timezone") != TZ_NAME:
        settings["timezone"] = TZ_NAME
    if settings.get("appearance_layout") not in ("balanced", "compact",
                                                  "list"):
        settings["appearance_layout"] = "balanced"
    if settings.get("appearance_style") not in ("organized", "simple",
                                                 "minimal"):
        settings["appearance_style"] = "organized"
    if settings.get("label_style") not in ("short", "clear"):
        settings["label_style"] = "short"
    if settings.get("ad_currency") not in \
            ("",) + tuple(contest_ads_actions.CURRENCIES):
        settings["ad_currency"] = ""
    # Corrupted/legacy/restored values must never crash a screen:
    # sanitize every remaining setting the same way as the ones above.
    try:
        _h, _m = core.parse_time_of_day(
            str(settings.get("default_time") or ""))
        settings["default_time"] = f"{_h:02d}:{_m:02d}"
    except ValueError:
        settings["default_time"] = DEFAULT_USER_SETTINGS["default_time"]
    _alerts = settings.get("custom_alerts")
    settings["custom_alerts"] = (
        [a for a in _alerts if isinstance(a, dict)]
        if isinstance(_alerts, list) else [])
    for _key, _hi in (("dedup_days", 365), ("low_threshold", 100)):
        _v = settings.get(_key)
        if not isinstance(_v, int) or isinstance(_v, bool) \
                or not 0 <= _v <= _hi:
            settings[_key] = DEFAULT_USER_SETTINGS[_key]
    _rec = settings.get("default_recurrence")
    if _rec not in ("none", "daily", "weekly") and not (
            isinstance(_rec, str) and _rec.startswith("interval:")
            and _rec[9:].isdigit() and 1 <= int(_rec[9:]) <= 365):
        settings["default_recurrence"] = "none"
    if not isinstance(settings.get("default_template_id"), str):
        settings["default_template_id"] = ""
    _active = settings.get("active_channel_ids")
    settings["active_channel_ids"] = (
        list(dict.fromkeys(
            x for x in _active if isinstance(x, str)))[:50]
        if isinstance(_active, list) else [])
    for _key, _default in DEFAULT_USER_SETTINGS.items():
        if isinstance(_default, bool) and \
                not isinstance(settings.get(_key), bool):
            settings[_key] = _default
    if cache is not None:
        cache["settings"][user_id] = (_store_version("users"),
                                      dict(settings))
    return settings


def update_user_setting(user_id: int, key: str, value) -> dict:
    if key not in DEFAULT_USER_SETTINGS:
        raise ValueError(f"unknown setting: {key}")
    doc = store.get("users", str(user_id)) or {
        "id": str(user_id), "user_id": user_id, "welcomed": True}
    settings = get_user_settings(user_id)
    settings[key] = normalize_language(value) if key == "language" else value
    doc["settings"] = settings
    doc["language"] = settings["language"]
    store.put("users", str(user_id), doc)
    return settings


def reset_user_settings(user_id: int) -> dict:
    doc = store.get("users", str(user_id)) or {
        "id": str(user_id), "user_id": user_id, "welcomed": True}
    settings = dict(DEFAULT_USER_SETTINGS)
    doc["settings"] = settings
    doc["language"] = settings["language"]
    store.put("users", str(user_id), doc)
    return settings


def user_language(user_id: int) -> str:
    return get_user_settings(user_id)["language"]


def detect_request_language(text: str, fallback: str) -> str:
    """Reply language from the request itself (Khaled 2027-01-01):
    whoever writes in English gets an English reply even when the
    saved interface language is Arabic, and vice versa. Detection
    only steers this reply; the saved interface language is never
    changed. Mixed text follows the majority script."""
    arabic = sum(1 for ch in (text or "")
                 if "\u0600" <= ch <= "\u06ff")
    latin = sum(1 for ch in (text or "")
                if ch.isascii() and ch.isalpha())
    if latin >= 3 and latin > arabic:
        return "en"
    if arabic and arabic >= latin:
        return "ar"
    return fallback


def ai_reply_language(user_id: int, context) -> str:
    """Language for the current assistant flow: the detected request
    language when set, else the saved interface language."""
    lang = (getattr(context, "user_data", None) or {}).get(
        "ai_reply_lang")
    return lang if lang in ("ar", "en") else user_language(user_id)


def user_timezone(user_id: int) -> str:
    return get_user_settings(user_id).get("timezone") or TZ_NAME


def tr(lang: str, arabic: str, english: str) -> str:
    return english if normalize_language(lang) == "en" else arabic


def localize_button_label(label: str, lang: str) -> str:
    if normalize_language(lang) != "en" or not label:
        return label
    if label in BUTTON_TRANSLATIONS_EN:
        return BUTTON_TRANSLATIONS_EN[label]
    patterns = [
        (r"^اشترك في (.+)$", r"Join \1"),
        (r"^تم \((\d+)\) وجدّلها$", r"Done (\1), schedule them"),
        (r"^الكل \((\d+)\)$", r"All (\1)"),
        (r"^إلغاء المحدد \((\d+)\)$", r"Cancel selected (\1)"),
        (r"^انشر المحدد الآن \((\d+)\)$",
         r"Publish selected now (\1)"),
        (r"^تغيير موعد المحدد \((\d+)\)$",
         r"Reschedule selected (\1)"),
        (r"^الصور \((\d+)\)$", r"Photos (\1)"),
        (r"^الفيديو \((\d+)\)$", r"Videos (\1)"),
        (r"^الملفات \((\d+)\)$", r"Files (\1)"),
        (r"^المتحرك \((\d+)\)$", r"Animations (\1)"),
        (r"^زر: (.+)$", None),
        (r"^خطتك الحالية: (.+) - (\d+) نجمة$",
         r"Current plan: \1 - \2 Stars"),
        (r"^تجديد خطتي الحالية - (\d+) نجمة$",
         r"Renew my plan - \1 Stars"),
        (r"^اشترك الآن - (\d+) نجمة$", r"Subscribe now - \1 Stars"),
        (r"^جدد الآن - (\d+) نجمة$", r"Renew now - \1 Stars"),
        (r"^(.+) - (\d+) نجمة$", r"\1 - \2 Stars"),
        (r"^(.+) \(الحالية\)$", r"\1 (current)"),
        (r"^تنبيه نجاح النشر: مفعّل$", r"Publish success alerts: On"),
        (r"^تنبيه نجاح النشر: معطّل$", r"Publish success alerts: Off"),
        (r"^تنبيه فشل النشر والتكرار: مفعّل$",
         r"Failure and duplicate alerts: On"),
        (r"^تنبيه فشل النشر والتكرار: معطّل$",
         r"Failure and duplicate alerts: Off"),
        (r"^تنبيه قلة المنشورات المجدولة: مفعّل$",
         r"Low scheduled posts alerts: On"),
        (r"^تنبيه قلة المنشورات المجدولة: معطّل$",
         r"Low scheduled posts alerts: Off"),
        (r"^تنبيهات المالك والأدمن: مفعّل$", r"Owner/admin alerts: On"),
        (r"^تنبيهات المالك والأدمن: معطّل$", r"Owner/admin alerts: Off"),
        (r"^النسخ الاحتياطي التلقائي اليومي: مفعّل$",
         r"Daily automatic backup: On"),
        (r"^النسخ الاحتياطي التلقائي اليومي: معطّل$",
         r"Daily automatic backup: Off"),
    ]
    plan_names = {"المجانية": "Free", "الأساسية": "Basic",
                  "الاحترافية": "Professional", "الفرق": "Teams"}
    for pattern, replacement in patterns:
        match = re.match(pattern, label)
        if not match:
            continue
        if replacement is None:  # preset post-button choice
            inner = BUTTON_TRANSLATIONS_EN.get(match.group(1),
                                              match.group(1))
            return f"Button: {inner}"
        result = match.expand(replacement)
        for ar, en in plan_names.items():
            result = result.replace(ar, en)
        return result
    return label


def localize_markup(markup, lang: str):
    if markup is None or normalize_language(lang) != "en":
        return markup
    rows = []
    for row in markup.inline_keyboard:
        new_row = []
        for button in row:
            kwargs = {}
            if getattr(button, "callback_data", None):
                kwargs["callback_data"] = button.callback_data
            if getattr(button, "url", None):
                kwargs["url"] = button.url
            new_row.append(InlineKeyboardButton(
                localize_button_label(button.text, lang), **kwargs))
        rows.append(new_row)
    return InlineKeyboardMarkup(rows)


def localize_text(text: str, lang: str) -> str:
    if normalize_language(lang) != "en" or not text:
        return text
    for arabic, english in sorted(TEXT_TRANSLATIONS_EN.items(),
                                   key=lambda item: -len(item[0])):
        text = text.replace(arabic, english)
    return text


def reflow_markup(markup, layout: str):
    """Appearance layout for panel menus: balanced/compact/list.

    A trailing Back row is preserved so navigation stays predictable.
    """
    if markup is None or layout == "balanced":
        return markup  # designed layout, usually two columns
    elif layout == "compact":
        columns = 3
    elif layout == "list":
        columns = 1
    else:
        return markup
    rows = [list(row) for row in markup.inline_keyboard]
    trailing = []
    if rows and len(rows[-1]) == 1 and \
            (rows[-1][0].callback_data in ("home", "settings", "help",
                                           "legal", "language",
                                           "appearance")
             or rows[-1][0].text in ("الرجوع", "Back")):
        trailing = [rows.pop()]
    buttons = [button for row in rows for button in row]
    # Do not make very long labels unreadable in compact mode.
    if columns == 3 and any(len(b.text) > 24 for b in buttons):
        columns = 2
    new_rows = [buttons[i:i + columns]
                for i in range(0, len(buttons), columns)]
    return InlineKeyboardMarkup(new_rows + trailing)


def styled_text(title: str, body: str, settings: dict) -> str:
    style = (settings or {}).get("appearance_style", "organized")
    if style == "minimal":
        return f"{title}\n{body}".strip()
    if style == "simple":
        return f"{title}\n\n{body}".strip()
    return f"{title}\n────────────\n{body}".strip()


# ---------------------------------------------------------------- panel
# Smooth navigation: callback screens edit the panel in place. After
# the user sends a message, the panel moves under that latest message
# (old panel deleted) so buttons are never lost above user content.
# The panel id survives state clears.
def back_markup(target: str = "home", label: str = "الرجوع"):
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(label, callback_data=target)]])


def _cancel_panel_task(context):
    task = context.user_data.pop("_panel_task", None)
    if task is not None and not task.done():
        task.cancel()


def _record_ui_update(update, context) -> bool:
    """Record the newest UI update; False when this one is stale.

    Updates run concurrently for speed, so an older Contact/Ads tap can
    finish after a newer /start (for example after Render wakes up).
    Telegram update_ids increase, therefore a strictly smaller id than
    the newest one already handled must not overwrite the newer screen.
    Equal ids are allowed because a command wrapper and its handler can
    both record the same update. Fake/legacy updates without an id are
    never rejected.
    """
    update_id = getattr(update, "update_id", None)
    if not isinstance(update_id, int):
        return True
    newest = context.user_data.get("_ui_update_id")
    if isinstance(newest, int) and update_id < newest:
        return False
    context.user_data["_ui_update_id"] = update_id
    return True


def clear_if_command(update, context):
    """A typed command abandons any half-finished button flow."""
    if getattr(update, "callback_query", None) is None:
        _record_ui_update(update, context)
        clear_state(context)


def clear_state(context):
    """Clear flow state but keep the panel message identity."""
    _cancel_panel_task(context)
    panel = {k: context.user_data.get(k)
             for k in ("_panel_chat_id", "_panel_message_id", "_language",
                       "ai_reply_lang",
                       "_tracked_user", "_tracked_at", "_ui_update_id",
                       "_word_buttons", "_word_buttons_at",
                       "_forced_ok_until")}
    context.user_data.clear()
    context.user_data.update({k: v for k, v in panel.items() if v})


def _remember_panel(context, message):
    if message is not None and getattr(message, "message_id", None):
        context.user_data["_panel_chat_id"] = message.chat_id
        context.user_data["_panel_message_id"] = message.message_id


async def _replace_panel(update, context, text, reply_markup):
    """Send the panel at the bottom, then remove the old one.

    Sending first means a failed send never leaves the user with no
    panel at all, and the new panel always sits under the latest
    message (user content, a document, an invoice, ...).
    """
    old_id = context.user_data.get("_panel_message_id")
    old_chat = context.user_data.get("_panel_chat_id")
    if not old_id and update.callback_query is not None:
        old_id = update.callback_query.message.message_id
        old_chat = update.callback_query.message.chat_id
    chat_id = update.effective_chat.id if update.effective_chat else old_chat
    msg = await context.bot.send_message(
        chat_id, text, reply_markup=reply_markup)
    _remember_panel(context, msg)
    if old_id and old_chat is not None and old_id != msg.message_id:
        # Deleting the old panel is housekeeping: never make the user
        # wait a second Telegram round-trip for it.
        async def _delete_old():
            try:
                await context.bot.delete_message(
                    chat_id=old_chat, message_id=old_id)
            except TelegramError:
                pass
        app = getattr(context, "application", None)
        if app is not None:
            app.create_task(_delete_old())
        else:
            asyncio.create_task(_delete_old())
    return msg


async def render(update: Update, context, text: str,
                 reply_markup=None, fresh: bool = False,
                 _delayed: bool = False):
    """Show a screen by editing the existing panel message when possible.

    Callback screens edit the pressed message in place. Screens reached
    after the user types/sends content move the panel under their
    latest message. Album (media-group) items are coalesced: one panel
    is sent under the finished album instead of deleting/re-sending a
    panel for every photo. A transient edit failure never deletes the
    panel or piles up a new message.
    """
    # A screen from an older update must never overwrite a newer
    # command's screen: updates run concurrently, so a slow old tap
    # (e.g. updates) can finish rendering after /protection.
    _uid_seen = getattr(update, "update_id", None)
    _newest = context.user_data.get("_ui_update_id")
    if isinstance(_uid_seen, int) and isinstance(_newest, int) \
            and _uid_seen < _newest:
        return None
    user = getattr(update, "effective_user", None)
    lang = context.user_data.get("_language")
    if user is not None and not lang:
        # Only the first screen of a session reads the saved language;
        # set_language/reset update _language in place afterwards.
        lang = user_language(user.id)
        context.user_data["_language"] = lang
    text = localize_text(text, lang or "ar")
    if len(text) > 4096:  # Telegram text limit: edit must not fail
        text = text[:4093].rstrip() + "..."
    reply_markup = localize_markup(reply_markup, lang or "ar")
    # Every button by words: remember the visible keyboard so typing
    # any label presses that very button (word_all / try_word_all).
    try:
        _rows = getattr(reply_markup, "inline_keyboard", None) or []
        context.user_data["_word_buttons"] = [
            {"text": b.text, "callback_data": b.callback_data,
             "url": b.url}
            for row in _rows for b in row]
        context.user_data["_word_buttons_at"] = time.time()
    except Exception:
        pass
    query = update.callback_query
    if query is not None and not fresh:
        _cancel_panel_task(context)
        panel_id = context.user_data.get("_panel_message_id")
        panel_chat = context.user_data.get("_panel_chat_id")
        # Tap on an old panel above the current one: update the current
        # panel at the bottom and strip the old buttons, so screens do
        # not jump back up the chat or multiply.
        if panel_id and panel_chat is not None \
                and query.message.message_id != panel_id:
            try:
                msg = await context.bot.edit_message_text(
                    text, chat_id=panel_chat, message_id=panel_id,
                    reply_markup=reply_markup)
                async def _strip_old():
                    try:
                        await query.edit_message_reply_markup(
                            reply_markup=None)
                    except TelegramError:
                        pass
                app = getattr(context, "application", None)
                if app is not None:
                    app.create_task(_strip_old())
                else:
                    asyncio.create_task(_strip_old())
                _remember_panel(
                    context, msg if hasattr(msg, "message_id") else
                    type("M", (), {"chat_id": panel_chat,
                                   "message_id": panel_id})())
                return msg
            except TelegramError as exc:
                if "not modified" in str(exc).lower():
                    return query.message
                # Current panel is gone/photo: fall through to editing
                # the pressed message itself.
        try:
            msg = await query.edit_message_text(
                text, reply_markup=reply_markup)
            _remember_panel(context, msg if hasattr(msg, "message_id")
                            else query.message)
            return msg
        except TelegramError as exc:
            low = str(exc).lower()
            if "not modified" in low:
                _remember_panel(context, query.message)
                return query.message
            if "no text" in low or "message can't be edited" in low \
                    or "message can not be edited" in low:
                # Photo/document panel cannot turn into text: replace
                # it once, at the bottom.
                return await _replace_panel(update, context, text,
                                            reply_markup)
            # Transient failure (flood/network): keep the same panel
            # instead of deleting it and piling up a new message.
            print(f"[bot] panel edit failed, keeping panel: {exc}")
            _remember_panel(context, query.message)
            return query.message
    # Album items arrive one by one; coalesce them into a single panel
    # under the finished album.
    message = update.effective_message
    if not _delayed and query is None and message is not None \
            and getattr(message, "media_group_id", None):
        _cancel_panel_task(context)

        async def _later():
            await asyncio.sleep(1.2)
            context.user_data.pop("_panel_task", None)
            await render(update, context, text,
                         reply_markup=reply_markup, _delayed=True)

        context.user_data["_panel_task"] = asyncio.create_task(_later())
        return None
    _cancel_panel_task(context)
    # User just sent a message (or a document/invoice was just sent):
    # move the panel under that latest message.
    return await _replace_panel(update, context, text, reply_markup)



# ---------------------------------------------------------------- roles
# Global roles that may be stored in the roles collection. "owner" is
# deliberately absent: owner status comes only from the environment
# (AUTOMATION_OWNER_IDS), never from a database document, a restored
# backup, or a crafted callback (security audit 2027-01-01).
STORED_ROLES = ("admin", "manager", "supervisor", "editor", "vip",
                "viewer")


def user_role(user_id: int) -> str | None:
    if user_id in OWNER_IDS:
        return "owner"
    cache = _TAP_CACHE.get()
    if cache is not None:
        entry = cache["role"].get(user_id)
        if entry is not None and entry[0] == _store_version("roles"):
            return entry[1]
    doc = _tap_get("roles", user_id)
    role = doc.get("role") if doc else None
    if role not in STORED_ROLES:
        role = None  # stored "owner"/unknown values grant nothing
    if cache is not None:
        cache["role"][user_id] = (_store_version("roles"), role)
    return role


def allowed(user_id: int, action: str) -> bool:
    role = user_role(user_id)
    # Full backup (every user's data), restore, and global role
    # management are owner-only; admin does not inherit them.
    if action in ("restore", "manage_roles", "backup"):
        return role == "owner"
    if role in ("owner", "admin"):
        return True  # all other features, unlimited
    if role:
        return core.role_can(role, action)
    # Any Telegram user gets the free plan in their own scoped workspace.
    return action in ("view", "schedule", "publish_now", "manage_media",
                      "manage_templates", "manage_channels", "delete_post")


# ---------------------------------------------------------------- plans
def is_team(user_id: int) -> bool:
    return user_role(user_id) is not None


def subscription(user_id: int) -> dict | None:
    return _tap_get("subscriptions", user_id)


def is_unlimited(user_id: int) -> bool:
    return user_role(user_id) in ("owner", "admin")


def user_plan(user_id: int) -> str:
    if is_unlimited(user_id):
        return "owner"  # internal unlimited marker for owner and admin
    cache = _TAP_CACHE.get()
    if cache is not None:
        entry = cache["plan"].get(user_id)
        if entry is not None and entry[0] == _store_version(
                "subscriptions"):
            return entry[1]
    plan = core.effective_plan(subscription(user_id))
    if cache is not None:
        cache["plan"][user_id] = (_store_version("subscriptions"), plan)
    return plan


def user_addons(user_id: int) -> dict:
    doc = _tap_get("addons", user_id) or {}
    return {"extra_channels": core.safe_int(doc.get("extra_channels") or 0),
            "posts_balance": core.safe_int(doc.get("posts_balance") or 0),
            "ai_balance": core.safe_int(doc.get("ai_balance") or 0)}


def grant_addon(user_id: int, addon_key: str, charge_id: str) -> bool:
    """Apply a purchased pack once per charge id. False if duplicate."""
    info = core.ADDONS[addon_key]
    doc = store.get("addons", str(user_id)) or {
        "id": str(user_id), "user_id": user_id, "extra_channels": 0,
        "posts_balance": 0, "ai_balance": 0, "purchases": []}
    if any(p.get("charge_id") == charge_id
           for p in doc.get("purchases") or []):
        return False
    field = {"channels": "extra_channels", "posts": "posts_balance",
             "ai": "ai_balance"}[info["kind"]]
    doc[field] = int(doc.get(field) or 0) + info["amount"]
    doc["purchases"] = list(doc.get("purchases") or []) + [{
        "addon": addon_key, "charge_id": charge_id,
        "at": core.iso(datetime.now(timezone.utc))}]
    store.put("addons", str(user_id), doc)
    return True


def plan_limit(user_id: int, kind: str):
    if is_unlimited(user_id):
        return None  # owner/admin unlimited, no plan limits
    base = core.plan_limits(user_plan(user_id))[kind]
    addons = user_addons(user_id)
    if kind == "channels":
        return base + addons["extra_channels"]
    if kind == "posts":
        return base + addons["posts_balance"]
    return base


# ------------------------------------------------ plan freeze
# Khaled 2027-01-01: «جمّد ما فوق السعة ولا تحذفه».  Channels and
# scheduled posts above what the current plan includes freeze
# (never delete) until renewal, a pack, or pending falling back
# within capacity.  See plan_freeze.py for the pure logic.
def own_channel_docs(uid: int) -> list[dict]:
    return sorted(
        (c for c in _tap_list("channels")
         if str(c.get("added_by")) == str(uid)),
        key=lambda c: (str(c.get("created_at") or ""),
                       str(c.get("id") or "")))


def active_channel_ids(uid: int) -> list[str]:
    return plan_freeze.active_channel_ids(
        own_channel_docs(uid), plan_limit(uid, "channels"),
        get_user_settings(uid).get("active_channel_ids"))


def channel_frozen(ch: dict | None) -> bool:
    if not ch:
        return False
    owner = core.safe_int(ch.get("added_by"), 0)
    if not owner or is_unlimited(owner):
        return False
    return ch.get("id") not in active_channel_ids(owner)


def frozen_channel_id_set(all_channels=None) -> set:
    docs = all_channels if all_channels is not None \
        else _tap_list("channels")
    owners = {core.safe_int(c.get("added_by"), 0) for c in docs
              if isinstance(c, dict)}
    owners.discard(0)
    active = {uid: set(active_channel_ids(uid)) for uid in owners}
    return {c["id"] for c in docs
            if isinstance(c, dict) and c.get("id")
            and core.safe_int(c.get("added_by"), 0) in active
            and not is_unlimited(core.safe_int(c.get("added_by"), 0))
            and c["id"] not in active[core.safe_int(
                c.get("added_by"), 0)]}


def frozen_posts(posts=None) -> set:
    docs = posts if posts is not None else _tap_list("posts")
    creators = {p.get("created_by") for p in docs
                if p.get("status") == "pending"}
    capacity = {}
    for creator in creators:
        _cid = core.safe_int(creator, 0)
        capacity[creator] = (None if not _cid else
                             plan_limit(_cid, "posts"))
    return plan_freeze.frozen_post_ids(
        docs, capacity, frozen_channel_id_set())


def freeze_summary(uid: int, frozen_ids=None) -> dict:
    own = own_channel_docs(uid)
    active = set(active_channel_ids(uid))
    frozen_ch = [c for c in own if c["id"] not in active]
    posts = [p for p in _tap_list("posts")
             if str(p.get("created_by")) == str(uid)
             and p.get("status") == "pending"]
    if frozen_ids is None:
        frozen_ids = frozen_posts()
    return {"channels": own, "active": active,
            "frozen_channels": frozen_ch,
            "pending": len(posts),
            "frozen_posts": sum(1 for p in posts
                                 if p["id"] in frozen_ids)}


async def show_freeze(update, context, notice: str = ""):
    uid = update.effective_user.id
    lang = user_language(uid)
    info = freeze_summary(uid)
    cap_ch = plan_limit(uid, "channels")
    cap_posts = plan_limit(uid, "posts")
    lines = [tr(lang, "القنوات الفعالة والمجمدة",
                "Active and frozen channels"), ""]
    if not info["frozen_channels"] and not info["frozen_posts"]:
        lines.append(tr(
            lang,
            "كل قنواتك ومنشوراتك المجدولة ضمن ما تشمله خطتك، "
            "ولا شيء مجمد.",
            "All your channels and scheduled posts are within "
            "what your plan includes; nothing is frozen."))
    else:
        lines.append(tr(
            lang,
            f"ما تشمله خطتك الحالية: {cap_ch} قناة و"
            f"{cap_posts} منشور مجدول. ما فوق ذلك مجمد ولا "
            "ينحذف: قنواته وإعداداته وطاقمه ومنشوراته محفوظة، "
            "ويرجع يعمل إذا جددت أو اشتريت باقة أو نقص "
            "المعلق عن سعتك.",
            f"Your current plan includes {cap_ch} channel(s) and "
            f"{cap_posts} scheduled post(s). Anything above that "
            "is frozen, never deleted: channels, settings, staff "
            "and posts are kept, and it works again when you "
            "renew, buy a pack, or pending falls within "
            "capacity."))
        lines.append(tr(
            lang,
            f"المجمد الآن: {len(info['frozen_channels'])} قناة "
            f"و{info['frozen_posts']} منشور.",
            f"Frozen now: {len(info['frozen_channels'])} "
            f"channel(s) and {info['frozen_posts']} post(s)."))
    lines += ["", tr(
        lang,
        "اختر القنوات التي تبقى فعالة ضمن سعتك:",
        "Choose which channels stay active within your "
        "capacity:")]
    rows = []
    for ch in info["channels"]:
        state = tr(lang, "فعالة", "Active") \
            if ch["id"] in info["active"] else tr(
                lang, "مجمدة", "Frozen")
        rows.append([InlineKeyboardButton(
            f"{core.strip_emojis(ch.get('title') or '') or 'قناة'}"
            f" - {state}",
            callback_data=f"freeze_ch:{ch['id']}")])
    rows.append([InlineKeyboardButton(
        tr(lang, "تجديد الاشتراك", "Renew subscription"),
        callback_data="plans"),
        InlineKeyboardButton(
            tr(lang, "شراء باقة", "Buy a pack"),
            callback_data="addons")])
    rows.append([InlineKeyboardButton(
        tr(lang, "الرجوع", "Back"), callback_data="home")])
    await render(update, context,
                 (notice + "\n\n" if notice else "")
                 + "\n".join(lines),
                 reply_markup=InlineKeyboardMarkup(rows))


async def toggle_active_channel(update, context, ch_id: str):
    uid = update.effective_user.id
    own = own_channel_docs(uid)
    if ch_id not in {c["id"] for c in own}:
        await show_freeze(update, context)
        return
    capacity = plan_limit(uid, "channels")
    selected = [cid for cid in active_channel_ids(uid)]
    if ch_id in selected:
        if capacity is not None and len(own) <= capacity:
            await show_freeze(update, context, notice=tr(
                user_language(uid),
                "كل قنواتك ضمن ما تشمله خطتك فهي فعالة كلها. "
                "لإيقاف قناة مؤقتًا استخدم زر «إيقاف مؤقت» في "
                "إعدادات القناة.",
                "All your channels are within what your plan "
                "includes, so all stay active. To pause one, "
                "use pause publishing in the channel settings."))
            return
        if len(selected) <= 1 and capacity:
            await show_freeze(update, context, notice=tr(
                user_language(uid),
                "اختر قناة بديلة أولًا حتى لا تبقى بلا قناة "
                "فعالة.",
                "Choose a replacement channel first so one stays "
                "active."))
            return
        selected.remove(ch_id)
    else:
        if capacity is not None and len(selected) >= capacity:
            if capacity == 1:
                selected = [ch_id]
            else:
                await show_freeze(update, context, notice=tr(
                    user_language(uid),
                    "بلغت عدد القنوات الفعالة في خطتك. أوقف "
                    "قناة أولًا أو جدّد أو اشترِ باقة قناة.",
                    "Your active-channel capacity is full. "
                    "Deactivate one first, renew, or buy a "
                    "channel pack."))
                return
        else:
            selected.append(ch_id)
    update_user_setting(uid, "active_channel_ids", selected)
    await show_freeze(update, context)


def visible(doc: dict, user_id: int, field: str) -> bool:
    # Own docs first: no role read per listed item. Only the owner
    # and bot operator see other users' documents; a stored global
    # rank (manager/editor/viewer...) never opens everyone's data.
    # Channel staff reach shared posts via channel rank instead.
    return doc.get(field) == user_id or user_role(user_id) in (
        "owner", "admin")


def channels_for(user_id: int) -> list[dict]:
    # One record per channel; staff see the same record with their
    # rank (Jabal pack, Khaled 2027-01-01).
    return jabal_actions.accessible_channels(bot_module(), user_id)


def posts_for(user_id: int) -> list[dict]:
    # Own posts, plus the shared schedule of channels where the
    # user is staff with publisher rank or above.
    staff_docs = {
        c["id"] for c in jabal_actions.canonical_channels(
            bot_module())
        if jabal_actions.channel_can(
            bot_module(), c, user_id, "delete_post")}
    return [p for p in _tap_list("posts")
            if visible(p, user_id, "created_by")
            or p.get("channel_doc") in staff_docs]


def pending_count(user_id: int) -> int:
    return sum(1 for p in _tap_list("posts")
               if p.get("created_by") == user_id
               and p.get("status") == "pending")


def channel_count(user_id: int) -> int:
    return sum(1 for c in _tap_list("channels")
               if c.get("added_by") == user_id)


async def limit_hit(update, context, kind: str, adding: int = 1) -> bool:
    """True (and message shown) when the plan limit would be exceeded."""
    uid = update.effective_user.id
    limit = plan_limit(uid, kind)
    current = channel_count(uid) if kind == "channels" else pending_count(uid)
    if core.within_limit(current, limit, adding):
        return False
    lang = user_language(uid)
    label = tr(lang, "قناة" if kind == "channels" else "منشور مجدول",
               "channels" if kind == "channels" else "scheduled posts")
    plan_name = (PLAN_NAMES_EN.get(user_plan(uid), user_plan(uid))
                 if lang == "en" else
                 core.plan_limits(user_plan(uid))["name"])
    await render(update, context, tr(
        lang,
        f"بلغت سعة خطتك ({plan_name}): {current}/{limit} {label}.\n"
        "رقّ خطتك أو جدّدها من زر الاشتراك عشان تكمل.",
        f"You reached your plan limit ({plan_name}): "
        f"{current}/{limit} {label}.\n"
        "Upgrade or renew from Subscription to continue."),
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("الاشتراك والترقية",
                                  callback_data="plans")],
            [InlineKeyboardButton("الرجوع", callback_data="home")]]))
    return True


# ------------------------------------------------ limit overflow
# Khaled 2027-01-01: a request bigger than the limit never runs
# partly in silence, never charges for what did not run, and never
# loses the user's work.  The user chooses: run what fits now and
# queue the rest (runs on renewal / pack / upgrade), or cancel.
def _reset_labels(uid: int, lang: str):
    now_local = core.now_tz(user_timezone(uid))
    daily = core.format_dt(limit_overflow.next_daily_reset(now_local),
                           user_timezone(uid), lang)
    monthly = core.format_dt(
        limit_overflow.next_monthly_reset(now_local),
        user_timezone(uid), lang)
    return daily, monthly


def overflow_markup(lang: str, confirm_data: str):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            tr(lang, "نفذ الممكن الآن واحفظ الباقي انتظار",
               "Run what fits now, queue the rest"),
            callback_data=confirm_data)],
        [InlineKeyboardButton(
            tr(lang, "شراء باقة", "Buy a pack"),
            callback_data="addons"),
         InlineKeyboardButton(
             tr(lang, "الاشتراك والترقية", "Upgrade plan"),
             callback_data="plans")],
        [InlineKeyboardButton(
            tr(lang, "رابط دعوتي", "My invite link"),
            callback_data="invite:home")],
        [InlineKeyboardButton(
            tr(lang, "إلغاء", "Cancel"),
            callback_data="overflow_cancel")]])


async def show_exhausted(update, context, lang: str = "",
                         daily_left: bool = True):
    """Balance finished (e.g. mid-week): exact reset time in the
    user's timezone, what keeps working free, pack + upgrade."""
    uid = update.effective_user.id
    lang = lang or user_language(uid)
    daily, monthly = _reset_labels(uid, lang)
    await render(update, context, limit_overflow.exhausted_text(
        lang, daily, monthly, daily_left=daily_left),
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(
                tr(lang, "شراء باقة", "Buy a pack"),
                callback_data="addons"),
             InlineKeyboardButton(
                 tr(lang, "الاشتراك والترقية", "Upgrade plan"),
                 callback_data="plans")],
            [InlineKeyboardButton(
                tr(lang, "رابط دعوتي", "My invite link"),
                callback_data="invite:home")],
            [InlineKeyboardButton(
                tr(lang, "الرجوع", "Back"), callback_data="home")]]))


def queue_limit_overflow(uid: int, kind: str, payload: dict) -> dict:
    doc = limit_overflow.queue_doc(
        uid, kind, payload,
        core.iso(datetime.now(timezone.utc)),
        core.new_id("queue_"))
    store.put("limit_queue", doc["id"], doc)
    return doc


# Parallel-overflow guard (Khaled's rule: audit every new feature
# for holes).  Two simultaneous requests must not both pass the
# same limit check: capacity/balance is reserved atomically under
# a lock before execution and released after the posts are saved
# or the charge is recorded.  Reservations are in-memory only; a
# restart drops them together with the in-flight execution.
_LIMIT_LOCK = asyncio.Lock()
_RESERVED = {"ai": {}, "posts": {}, "templates": {}}


def _reserved(kind: str, uid: int) -> int:
    return int(_RESERVED[kind].get(uid) or 0)


async def _reserve(kind: str, uid: int, amount: int,
                   available) -> bool:
    """Atomically reserve amount if it fits available (None =
    unlimited).  False when a parallel request took it first."""
    if amount <= 0:
        return True
    async with _LIMIT_LOCK:
        avail = available() if callable(available) else available
        if avail is not None and amount > avail:
            return False
        _RESERVED[kind][uid] = _reserved(kind, uid) + amount
        return True


def _release(kind: str, uid: int, amount: int) -> None:
    if amount > 0:
        _RESERVED[kind][uid] = max(
            0, _reserved(kind, uid) - amount)


def posts_capacity_left(uid: int):
    limit = plan_limit(uid, "posts")
    if limit is None:
        return None
    return max(0, limit - pending_count(uid)
               - _reserved("posts", uid))



PLAN_COPY = {
    "free": {
        "audience": "مناسبة لتجربة البوت وبدء جدولة قناة واحدة.",
        "sections": [
            ("ما تشمله خطتك", ["قناة واحدة", "10 منشورات مجدولة",
                         "10 طلب بالكلام بالشهر"]),
            ("النشر والجدولة", ["جدولة نصوص وصور وفيديو وملفات",
                                  "دفعة صور أو وسائط توزع على الأيام",
                                  "تكرار يومي أو كل كم يوم أو أسبوعي",
                                  "زر رابط واحد تحت المنشور",
                                  "قالب وصف واحد يُبنى بالأزرار"]),
            ("الإدارة بالكلام", ["عرض المجدول وتعديل وصفه وتقديمه وتأخيره وحذفه",
                                   "بحث في المجدول وتعديله بمرونة",
                                   "تثبيت آخر منشور وفك تثبيته",
                                   "إيقاف النشر مؤقتًا واستئنافه",
                                   "تذكير شخصي وتنبيهات تختارها",
                                   "مراجعة المنشورات المجدولة وكشف أخطائها",
                                   "مقارنة قنواتك وتصنيف مكتبة الوسائط",
                                   "إنذار صمت إذا وقف نشر قناتك"]),
            ("أدوات", ["سلة محذوفات 7 أيام", "مكتبة وسائط",
                        "سجل نشر", "رابط دعوة يكسبك طلبات مجانية وسعة جدولة إضافية"]),
            ("ملاحظة", ["بعد أول استخدام، الانضمام إلى قنواتنا @EnglishIdiomDaily و@Kahrabidia لمواصلة الاستخدام المجاني",
                         "قد تظهر فيها إعلانات"]),
        ],
    },
    "basic": {
        "audience": "مناسبة لصاحب قناة ينشر بانتظام ويريد مساحة أكبر وقدرة على الكتابة والنشر بالكلام.",
        "sections": [
            ("ما تشمله خطتك", ["3 قنوات", "100 منشور مجدول",
                         "200 طلب بالكلام بالشهر"]),
            ("كل مزايا الخطة المجانية، إضافة إلى", ["إعفاء من الانضمام إلى قنواتنا ومن الإعلانات",
                                             "ما يصل إلى 4 أزرار روابط تحت المنشور",
                                             "ما يصل إلى 20 قالب وصف",
                                             "تنبيه فشل فوري مع زر إعادة محاولة",
                                             "تنبيه قبل نشر المنشور المهم"]),
            ("الكتابة والنشر بالكلام", ["كتابة منشور ووصف صورة وفيديو وصوت وملف من محتواه، بتكلفة موزونة تظهر قبل التنفيذ",
                                          "نشر صورة في قناة أو عدة قنوات أو كل قنواتك، بوصف مختلف لكل قناة",
                                          "إعادة صياغة واختصار وترجمة آخر منشور",
                                          "تعديل وصف منشور بعد نشره وحذفه من عدة قنوات",
                                          "استطلاع رأي ومسابقة للمتابعين",
                                          "اقتباس كصورة مصممة بألوان قناتك",
                                          "ملخص رابط جاهز للنشر"]),
            ("الإدارة والأتمتة", ["تحليل أداء قناتك ونصيحة نشر",
                                   "تكرار أسبوعي وتعديل جماعي لأوقات يوم كامل",
                                   "نشر مشروط بعدد المشتركين واحتفال تلقائي عند كل عتبة",
                                   "وضع إجازة بمحتوى خفيف",
                                   "إعلان موحد لكل قنواتك ونسخ إعدادات قناة لقناة",
                                   "اقتراح ما تنشره اليوم",
                                   "منشور ترحيب ووصف بأسلوبك وصياغة مختلفة كل يوم",
                                   "ملخص أسبوعي لمنشوراتك ينشر منشورًا واحدًا",
                                   "منشورا احتمالين تختار بينهما بضغطة، وجدولة حول حدث أو مباراة",
                                   "نسخة مختصرة وطويلة من مقال لقناتين"]),
        ],
    },
    "pro": {
        "audience": "مناسبة لمن يدير قنوات نشطة وينشر محتوى كثيرًا ويريد إحصائيات وخطط محتوى كاملة.",
        "sections": [
            ("ما تشمله خطتك", ["10 قنوات", "1000 منشور مجدول",
                         "800 طلب بالكلام بالشهر"]),
            ("كل مزايا الخطة الأساسية، إضافة إلى", ["ما يصل إلى 100 قالب وصف",
                                             "إعفاء من الانضمام إلى قنواتنا ومن الإعلانات",
                                             "إحصائيات القناة جداول ورسوم بيانية: مشتركون ونمو وتفاعلات وتعليقات مرصودة",
                                             "مراجعة أسعار إعلانات قناتك وملف تعريف جاهز للمعلنين",
                                             "أفضل وقت للنشر من بيانات قناتك"]),
            ("المحتوى الكامل", ["خطة محتوى أسبوع أو شهر كامل تُجدول دفعة واحدة",
                                  "سلسلة منشورات مرقمة ومحتوى موسمي لأي موسم تسميه يتخصص لقناتك",
                                  "أفكار مواضيع جديدة لقناتك",
                                  "إعادة تدوير منشوراتك القديمة بصياغة جديدة",
                                  "رد مقترح على تعليق ونشره بعد تأكيدك"]),
            ("القنوات المتعددة", ["ترجمة قناة كاملة أو كل المجدول للغة ثانية",
                                     "نسخ جدولة قناة لقناة ثانية مع إزاحة زمنية",
                                     "وسوم مناسبة لجميع المنشورات المجدولة دفعة واحدة",
                                     "إعادة نشر من رابط تلجرام في قناتك"]),
        ],
    },
    "teams": {
        "audience": "مناسبة للفرق ومديري القنوات الذين لديهم قنوات ومحتوى كثير.",
        "sections": [
            ("ما تشمله خطتك", ["25 قناة", "5000 منشور مجدول",
                         "2000 طلب بالكلام بالشهر"]),
            ("المزايا", ["ما يصل إلى 500 قالب وصف",
                          "كل مزايا الاحترافية",
                          "إحصائيات وخطط محتوى وترجمة قنوات ومسابقات",
                          "إعفاء من الانضمام إلى قنواتنا ومن الإعلانات",
                          "سلة محذوفات وتنبيهات فشل وقبل النشر"]),
            ("لمن تناسب", ["إدارة قنوات كثيرة من حساب واحد",
                             "محتوى مجدول لأسابيع أو أشهر مقبلة",
                             "طلبات بالكلام بكثافة يومية دون قلق بشأن الرصيد"]),
        ],
    },
    "agency": {
        "audience": "مناسبة للوكالات ومديري حسابات كثيرة يديرون قنوات عملاء متعددين من حساب واحد.",
        "sections": [
            ("ما تشمله خطتك", ["60 قناة", "15000 منشور مجدول",
                         "5000 طلب بالكلام بالشهر"]),
            ("المزايا", ["ما يصل إلى 1000 قالب وصف",
                          "كل مزايا الفرق",
                          "إحصائيات وخطط محتوى وترجمة قنوات ومسابقات",
                          "إعفاء من الانضمام إلى قنواتنا ومن الإعلانات",
                          "سلة محذوفات وتنبيهات فشل وقبل النشر"]),
            ("لمن تناسب", ["إدارة قنوات عملاء كثيرين من حساب واحد",
                             "محتوى مجدول لأشهر مقبلة لكل عميل",
                             "طلبات بالكلام بكثافة عالية دون قلق بشأن الرصيد"]),
        ],
    },
}


PLAN_NAMES_EN = {"free": "Free", "basic": "Basic",
                 "agency": "Agency",
                 "pro": "Professional", "teams": "Teams"}
PLAN_COPY_EN = {
    "free": {
        "audience": "For trying the bot and scheduling one channel.",
        "sections": [
            ("What your plan includes", ["1 channel", "10 scheduled posts",
                        "10 word requests/month"]),
            ("Publishing and scheduling",
             ["Schedule text, photos, video and files",
              "Media batches spread across days",
              "Daily, every-few-days or weekly recurrence",
              "1 link button under a post",
              "1 caption template built with buttons"]),
            ("Manage by words",
             ["View, edit, move earlier/later and delete scheduled posts",
              "Search scheduled posts and edit flexibly",
              "Pin and unpin the last post",
              "Pause and resume publishing",
              "Personal reminders and alerts you choose",
              "Review scheduled posts and find their errors",
              "Compare your channels and classify the media library",
              "Silence alarm if your channel stops publishing"]),
            ("Tools", ["7-day trash", "Media library", "Publishing log",
                       "Invite link that earns free requests and post slots"]),
            ("Note", ["After your first use, join our channels @EnglishIdiomDaily and @Kahrabidia to keep using the free plan",
                      "May show ads"]),
        ],
    },
    "basic": {
        "audience": "For a channel owner who publishes regularly and wants more room plus writing and publishing by words.",
        "sections": [
            ("What your plan includes", ["3 channels", "100 scheduled posts",
                        "200 word requests/month"]),
            ("Everything in Free, plus",
             ["No need to join our channels, and no ads",
              "Up to 4 link buttons under a post",
              "Up to 20 caption templates",
              "Instant failure alert with a retry button",
              "Alert before an important post publishes"]),
            ("Write and publish by words",
             ["Write posts and caption photos, video, audio and files from their content, weighted cost shown first",
              "Publish a photo to one, several or all your channels, with a different caption each",
              "Rewrite, shorten and translate the last post",
              "Edit a published caption and delete from several channels",
              "Polls and follower contests",
              "Quote as a designed image in your channel colours",
              "Link summary ready to publish"]),
            ("Management and automation",
             ["Channel performance analysis and publishing advice",
              "Weekly recurrence and bulk retiming of a whole day",
              "Publish at a subscriber milestone and automatic milestone celebrations",
              "Vacation mode with lighter content",
              "One announcement to all channels and copying channel settings",
              "A suggestion for what to publish today",
              "Welcome post, captions in your style, different wording daily",
              "Weekly summary of your posts published as one post",
              "Two outcome posts you pick between with one tap, and scheduling around an event or match",
              "Short and long versions of an article for two channels"]),
        ],
    },
    "pro": {
        "audience": "For active channels with lots of content that need statistics and full content plans.",
        "sections": [
            ("What your plan includes", ["10 channels", "1000 scheduled posts",
                        "800 word requests/month"]),
            ("Everything in Basic, plus",
             ["Up to 100 caption templates",
              "No need to join our channels, and no ads",
              "Channel statistics as tables and charts: subscribers, growth, tracked reactions and comments",
              "Ad-price review for your channel and a ready advertiser profile",
              "Best publishing time from your channel data"]),
            ("Full content",
             ["A week or full month content plan scheduled in one go",
              "Numbered post series and seasonal content for any season you name, customised to your channel",
              "New topic ideas for your channel",
              "Recycle old posts with fresh wording",
              "Suggested comment reply, published after your confirmation"]),
            ("Multiple channels",
             ["Translate a whole channel or all scheduled posts to another language",
              "Copy one channel schedule to another with a time offset",
              "Suitable hashtags for all scheduled posts at once",
              "Repost from a Telegram link into your channel"]),
        ],
    },
    "teams": {
        "audience": "For teams and channel managers with many channels and lots of content.",
        "sections": [
            ("What your plan includes", ["25 channels", "5000 scheduled posts",
                        "2000 word requests/month"]),
            ("Features", ["Up to 500 caption templates",
                          "Every Professional feature, no exceptions",
                          "Statistics, content plans, channel translation and contests",
                          "No need to join our channels, and no ads",
                          "Trash, failure alerts and pre-publish alerts"]),
            ("Best for", ["Managing many channels from one account",
                          "Content scheduled weeks or months ahead",
                          "Heavy daily word requests without worrying about balance"]),
        ],
    },
    "agency": {
        "audience": "For agencies and account managers running many client channels from one account.",
        "sections": [
            ("What your plan includes", ["60 channels", "15000 scheduled posts",
                        "5000 word requests/month"]),
            ("Features", ["Up to 1000 caption templates",
                          "Every Teams feature, no exceptions",
                          "Statistics, content plans, channel translation and contests",
                          "No need to join our channels, and no ads",
                          "Trash, failure alerts and pre-publish alerts"]),
            ("Best for", ["Managing many client channels from one account",
                          "Content scheduled months ahead for each client",
                          "Very heavy daily word requests without worrying about balance"]),
        ],
    },
}


def _plan_button(key: str, current: str) -> InlineKeyboardButton:
    info = core.PLANS[key]
    label = f"{info['name']} - {info['stars']} نجمة"
    if key == current:
        label = f"خطتك الحالية: {label}"
    return InlineKeyboardButton(core.strip_emojis(label),
                                callback_data=f"plan_detail:{key}")



# ------------------------------------------------------- personal invites
# Distinct from marketer referral codes (commission on paid sales):
# every user gets a personal invite link; both sides earn free smart
# requests once the invited person actually uses the bot (adds a
# channel or schedules a post), which blunts fake-account farming.
INVITE_REWARD = 20
INVITE_POSTS_REWARD = 15  # permanent extra scheduled-post capacity
INVITE_REWARD_CAP = 100  # max rewarded invitees per inviter, lifetime
INVITE_DAILY_CAP = 10  # max rewarded invitees per inviter per day


def _invite_signature(uid: int) -> str:
    """HMAC over the inviter id, keyed by a server-side secret.

    The link used to be a bare ``inv_<uid>``, which anyone could forge
    for any user id (credit rewards to themselves via a second account,
    or to a stranger). Now only links this bot minted verify. The key
    is AUTOMATION_INVITE_SECRET when set, else the bot token (already
    a server secret); rotating either invalidates old invite links.
    The local-dev fallback only applies where no token exists, i.e.
    tests -- a running bot always has its token.
    """
    secret = (os.environ.get("AUTOMATION_INVITE_SECRET")
              or os.environ.get("TELEGRAM_BOT_TOKEN")
              or "local-dev-invite-secret")
    return hmac.new(secret.encode(), f"invite:{uid}".encode(),
                    hashlib.sha256).hexdigest()[:16]


def invite_token(uid: int) -> str:
    return f"inv_{uid}_{_invite_signature(uid)}"


def invite_link(uid: int, bot_username: str = "") -> str:
    username = (bot_username or os.environ.get(
        "AUTOMATION_BOT_USERNAME", "") or "Quizyourself_bot").lstrip("@")
    return f"https://t.me/{username}?start={invite_token(uid)}"


def parse_invite_arg(args) -> int | None:
    """Inviter id only from a correctly signed token.

    Unsigned ``inv_<uid>`` (the old format, trivially forged), a
    swapped uid, or a tampered signature all return None.
    """
    for arg in args or []:
        match = re.fullmatch(r"inv_(\d+)_([0-9a-f]{16})",
                             str(arg).strip())
        if match and hmac.compare_digest(
                match.group(2), _invite_signature(int(match.group(1)))):
            return int(match.group(1))
    return None


def invite_stats(uid: int) -> dict:
    invited = [u for u in store.list("users")
               if u.get("invited_by") == uid]
    rewarded = [u for u in invited if u.get("invite_rewarded")]
    return {"invited": len(invited), "activated": len(rewarded),
            "earned": len(rewarded) * INVITE_REWARD,
            "earned_posts": len(rewarded) * INVITE_POSTS_REWARD}


def _grant_invite_requests(uid: int, invitee_id: int) -> bool:
    """+INVITE_REWARD smart requests and +INVITE_POSTS_REWARD
    permanent scheduled-post capacity, once per invitee (charge-id
    idempotency, same addons balances as purchased packs)."""
    charge_id = f"invite:{invitee_id}:{uid}"
    doc = store.get("addons", str(uid)) or {
        "id": str(uid), "user_id": uid, "extra_channels": 0,
        "posts_balance": 0, "ai_balance": 0, "purchases": []}
    if any(x.get("charge_id") == charge_id
           for x in doc.get("purchases") or []):
        return False
    doc["ai_balance"] = core.safe_int(doc.get("ai_balance") or 0) + INVITE_REWARD
    doc["posts_balance"] = (core.safe_int(doc.get("posts_balance") or 0)
                            + INVITE_POSTS_REWARD)
    doc["purchases"] = list(doc.get("purchases") or []) + [{
        "addon": "invite_reward", "charge_id": charge_id,
        "at": core.iso(datetime.now(timezone.utc))}]
    store.put("addons", str(uid), doc)
    return True


async def maybe_reward_invite(context, uid: int) -> bool:
    """Reward inviter+invitee on the invitee's first real use:
    a channel added or a post scheduled/published. Once only."""
    doc = store.get("users", str(uid)) or {}
    inviter = doc.get("invited_by")
    if not inviter or doc.get("invite_rewarded") or inviter == uid:
        return False
    inviter = int(inviter)
    # The inviter must be a real, unbanned user of this bot; a forged
    # or stale id must never accumulate a balance.
    if not store.get("users", str(inviter)) or is_banned(inviter) \
            or is_banned(uid):
        return False
    # Permanent per-invitee claim record, separate from the user doc:
    # deleting/resetting the account and rejoining through another
    # link cannot earn a second reward for the same Telegram id.
    if store.get("invite_claims", str(uid)):
        doc["invite_rewarded"] = True
        store.put("users", str(uid), doc)
        return False
    used = any(c.get("added_by") == uid for c in store.list("channels")) \
        or any(x.get("created_by") == uid for x in store.list("posts"))
    if not used:
        return False
    claims = [c for c in store.list("invite_claims")
              if c.get("inviter") == inviter]
    if max(len(claims), invite_stats(inviter)["activated"]) \
            >= INVITE_REWARD_CAP:
        doc["invite_rewarded"] = True
        store.put("users", str(uid), doc)
        return False
    today = datetime.now(timezone.utc).date().isoformat()
    if sum(1 for c in claims
           if str(c.get("at", "")).startswith(today)) \
            >= INVITE_DAILY_CAP:
        # Slows fake-account farming; stays pending and can still be
        # rewarded on a later day when the invitee next uses the bot.
        return False
    store.put("invite_claims", str(uid), {
        "id": str(uid), "invitee": uid, "inviter": inviter,
        "at": core.iso(datetime.now(timezone.utc))})
    doc["invite_rewarded"] = True
    store.put("users", str(uid), doc)
    _grant_invite_requests(int(inviter), uid)
    _grant_invite_requests(uid, uid)
    bot = getattr(context, "bot", None)
    if bot is not None:
        for target, text in (
                (int(inviter),
                 f"انضم صديق دعوته وبدأ يستخدم البوت. "
                 f"أضفت لك {INVITE_REWARD} طلب ذكي مجاني و"
                 f"{INVITE_POSTS_REWARD} سعة جدولة إضافية دائمة."),
                (uid,
                 f"أهلًا بك. أضفت لك {INVITE_REWARD} طلب ذكي "
                 f"مجاني و{INVITE_POSTS_REWARD} سعة جدولة "
                 "إضافية دائمة هدية الدعوة.")):
            try:
                await bot.send_message(target, text)
            except Exception:
                pass
    return True


async def show_invite(update, context, back: str = "plans"):
    uid = update.effective_user.id
    lang = user_language(uid)
    username = getattr(getattr(context, "bot", None), "username", "") or ""
    link = invite_link(uid, username)
    stats = invite_stats(uid)
    if lang == "en":
        lines = ["My invite link", "",
                 "Invite friends to the bot. When a friend joins "
                 "through your link and actually starts using it "
                 "(adds a channel or schedules a post), you both "
                 f"get {INVITE_REWARD} free smart requests and "
                 f"{INVITE_POSTS_REWARD} extra permanent "
                 "scheduled-post slots.", "",
                 "Your link (tap to copy):", link, "",
                 f"Invited: {stats['invited']}",
                 f"Activated: {stats['activated']}",
                 f"Requests earned: {stats['earned']}",
                 f"Extra post slots earned: {stats['earned_posts']}"]
    else:
        lines = ["رابط دعوتي", "",
                 "ادعُ أصحابك للبوت. إذا انضم صديقك من رابطك وبدأ "
                 "يستخدمه فعلًا (أضاف قناة أو جدول منشورًا)، "
                 f"تأخذان أنت وهو {INVITE_REWARD} طلب ذكي مجاني و"
                 f"{INVITE_POSTS_REWARD} سعة جدولة إضافية دائمة "
                 "لكل واحد.", "",
                 "رابطك (اضغطه للنسخ):", link, "",
                 f"عدد المدعوين: {stats['invited']}",
                 f"فعّلوا واستخدموا البوت: {stats['activated']}",
                 f"طلبات كسبتها: {stats['earned']}",
                 f"سعة جدولة إضافية كسبتها: {stats['earned_posts']}"]
    from urllib.parse import quote as _quote
    share = ("https://t.me/share/url?url=" + _quote(link)
             + "&text=" + _quote(tr(
                 lang,
                 "مدير قناتك في تلجرام بالكلام: قول للبوت وش تبي "
                 "وهو يجدول منشوراتك، يكتب الوصف والهاشتاقات، "
                 "ينشر في قناة أو عدة قنوات، ويتابع إحصائيات "
                 "قناتك. ادخل من رابطي وابدأ استخدامه، وكل واحد "
                 f"منا يأخذ {INVITE_REWARD} طلبًا مجانيًا و"
                 f"{INVITE_POSTS_REWARD} سعة جدولة إضافية دائمة.",
                 "Manage your Telegram channel just by asking: "
                 "the bot schedules your posts, writes captions "
                 "and hashtags, publishes to one or several "
                 "channels, and tracks your channel statistics. "
                 "Join through my link and start using it, and "
                 f"we each get {INVITE_REWARD} free requests and "
                 f"{INVITE_POSTS_REWARD} extra permanent "
                 "scheduled-post slots.")))
    rows = [[InlineKeyboardButton(
                tr(lang, "مشاركة رابط الدعوة", "Share invite link"),
                url=share)],
            [InlineKeyboardButton(tr(lang, "الرجوع", "Back"),
                                  callback_data=back)]]
    await render(update, context, "\n".join(lines),
                 reply_markup=InlineKeyboardMarkup(rows))


async def show_plans(update: Update, context):
    if await _maintenance_block(update, context):
        return
    clear_if_command(update, context)
    uid = update.effective_user.id
    plan = user_plan(uid)
    sub = subscription(uid)
    if user_language(uid) == "en":
        lines = ["Subscription", "",
                 "Prepare your content once and let your channel "
                 "publish regularly while you relax.", ""]
        if plan == "owner":
            role_name = "Bot owner" if user_role(uid) == "owner" else "Admin"
            lines += ["Current plan", "",
                      f"{role_name} - all features unlimited.", ""]
        else:
            info = core.plan_limits(plan)
            lines += ["Current plan", "", PLAN_NAMES_EN[plan],
                      f"Channels: {channel_count(uid)} of {plan_limit(uid, 'channels')}",
                      f"Scheduled posts: {pending_count(uid)} of {plan_limit(uid, 'posts')}"]
            lines += addon_balance_lines(uid, "en")
            if plan != "free" and sub:
                lines.append("Expires: " + core.format_dt(
                    sub.get("expires_at"), user_timezone(uid)))
            lines.append("")
        lines += ["Plan comparison (30 days)", ""]
        for key in ("free", "basic", "pro", "teams", "agency"):
            info = core.PLANS[key]
            price = "Free" if key == "free" else f"{info['stars']} Stars"
            tags = []
            if key == plan:
                tags.append("Current plan")
            suffix = f" ({', '.join(tags)})" if tags else ""
            lines.append(f"{PLAN_NAMES_EN[key]} - {price}{suffix}")
            lines.append(f"   {info['channels']} channels | "
                         f"{info['posts']} scheduled posts | "
                         f"{ai_assistant.MONTHLY_CREDIT_LIMITS[key]} "
                         "smart requests/month, up to "
                         f"{ai_assistant.AI_DAILY_LIMITS[key]}/day | "
                         f"media library {MEDIA_LIBRARY_CAPS[key]}")
            lines.append("")
        lines += ["Why upgrade?", "",
                  "- More channels and scheduled posts.",
                  "- Prepare content batches for days or weeks at once.",
                  "- Templates, buttons, notifications, statistics, "
                  "and a publishing log.",
                  "",
                  "Our channels and ads", "",
                  "Free plan only, after your first use. Any paid plan exempts you.",
                  "",
                  "Payment and renewal", "",
                  "Payment uses Telegram Stars and activates immediately.",
                  "Renewing before expiry adds 30 days to your "
                  "remaining time.",
                  "", "Add-on packs (one-time, never expire)", "",
                  "Extra channel, scheduled-post capacity, or "
                  "smart requests on top of any plan.", "",
                  "Choose a plan or a pack:"]
        rows = []
        if plan in ("basic", "pro", "teams", "agency"):
            rows.append([InlineKeyboardButton(
                f"Renew my plan - {core.PLANS[plan]['stars']} Stars",
                callback_data=f"plan_buy:{plan}")])
        rows += [[InlineKeyboardButton(
                      "Free plan benefits",
                      callback_data="plan_detail:free"),
                  InlineKeyboardButton(
                      f"Basic - {core.PLANS['basic']['stars']} Stars",
                      callback_data="plan_detail:basic")],
                 [InlineKeyboardButton(
                      f"Professional - {core.PLANS['pro']['stars']} Stars",
                      callback_data="plan_detail:pro"),
                  InlineKeyboardButton(
                      f"Teams - {core.PLANS['teams']['stars']} Stars",
                      callback_data="plan_detail:teams")],
                 [InlineKeyboardButton(
                      f"Agency - {core.PLANS['agency']['stars']} Stars",
                      callback_data="plan_detail:agency")] + (
                  [InlineKeyboardButton(
                      "Channel setup service - 500 Stars",
                      callback_data="setup_service")]
                  if core.SETUP_SERVICE_VISIBLE else []),
                 [InlineKeyboardButton("My current plan",
                                       callback_data="plan_detail:current")]]
        rows.append([InlineKeyboardButton(
            "Add-on packs", callback_data="addons"),
            InlineKeyboardButton("My invite link",
                                 callback_data="invite:plans")])
        _over = (plan_limit(uid, "channels") is not None
                 and (channel_count(uid) > plan_limit(uid, "channels")
                      or pending_count(uid) > plan_limit(uid, "posts")))
        _fr = freeze_summary(uid) if _over else {
            "frozen_channels": [], "frozen_posts": 0}
        if _fr["frozen_channels"] or _fr["frozen_posts"]:
            rows.append([InlineKeyboardButton(
                "Active and frozen channels",
                callback_data="freeze")])
        rows.append([InlineKeyboardButton("Back",
                                          callback_data="home")])
        await render(update, context, "\n".join(lines),
                     reply_markup=InlineKeyboardMarkup(rows))
        return
    lines = [
        "الاشتراك",
        "",
        "جهّز محتواك مرة واحدة، ودع قناتك تنشر بانتظام وأنت مرتاح.",
        "",
    ]
    if plan == "owner":
        role_name = "المالك" if user_role(uid) == "owner" else "مسؤول البوت"
        lines += ["خطتك الحالية", "", f"{role_name} - كل الميزات بدون حدود.", ""]
    else:
        info = core.plan_limits(plan)
        lines += [
            "خطتك الحالية", "",
            info["name"],
            f"القنوات: {channel_count(uid)} من {plan_limit(uid, 'channels')}",
            f"المنشورات المجدولة: {pending_count(uid)} من {plan_limit(uid, 'posts')}",
        ]
        lines += addon_balance_lines(uid)
        if plan != "free" and sub:
            lines.append(
                f"تنتهي: {core.format_dt(sub.get('expires_at'), user_timezone(uid))}")
        lines.append("")
    lines += ["مقارنة الخطط (30 يوم)", ""]
    for key in ("free", "basic", "pro", "teams", "agency"):
        info = core.PLANS[key]
        price = "مجانية" if key == "free" else f"{info['stars']} نجمة"
        tags = []
        if key == plan:
            tags.append("خطتك الحالية")
        suffix = f" ({'، '.join(tags)})" if tags else ""
        lines.append(f"{info['name']} - {price}{suffix}")
        lines.append(
            f"   {info['channels']} قناة | {info['posts']} منشور مجدول"
            f" | {ai_assistant.MONTHLY_CREDIT_LIMITS[key]} طلب ذكي/شهر"
            f" وبما يصل إلى {ai_assistant.AI_DAILY_LIMITS[key]} يوميًا"
            f" | مكتبة وسائط {MEDIA_LIBRARY_CAPS[key]}")
        lines.append("")
    lines += [
        "لماذا الترقية؟",
        "",
        "- قنوات ومنشورات مجدولة أكثر.",
        "- تجهيز دفعات محتوى لأيام أو أسابيع من مرة واحدة.",
        "- قوالب وأزرار وتنبيهات وإحصائيات وسجل نشر.",
        "",
        "قنواتنا والإعلانات",
        "",
        "للخطة المجانية فقط وبعد أول استخدام، وأي خطة مدفوعة تعفيك منها.",
        "",
        "الدفع والتجديد",
        "",
        "الدفع بالنجوم داخل تلجرام، والتفعيل مباشرة بعد الدفع.",
        "التجديد قبل الانتهاء يضيف 30 يومًا إلى المدة المتبقية.",
        "السنوي المخفض يعادل 10 شهور بدل 12 لكل خطة مدفوعة، "
        "وباقة الوكالات لقنوات عملاء كثيرين مع تقارير لكل عميل"
        + ("، وخدمة إعداد قناة كاملة مرة واحدة 500 نجمة."
           if core.SETUP_SERVICE_VISIBLE else "."),
        "",
        "باقات إضافية (دفعة واحدة، لا تنتهي)",
        "",
        "قناة إضافية دائمة، أو سعة منشورات، أو طلبات ذكية، "
        "تُضاف إلى أي خطة، حتى المجانية.",
        "",
        "اختر خطة أو باقة:",
    ]
    rows = []
    if plan in ("basic", "pro", "teams", "agency"):
        info = core.PLANS[plan]
        rows.append([InlineKeyboardButton(
            core.strip_emojis(
                f"تجديد خطتي الحالية - {info['stars']} نجمة"),
            callback_data=f"plan_buy:{plan}")])
    rows += [
        [InlineKeyboardButton("مزايا المجانية",
                              callback_data="plan_detail:free"),
         _plan_button("basic", plan)],
        [_plan_button("pro", plan), _plan_button("teams", plan)],
        [_plan_button("agency", plan)] + (
         [InlineKeyboardButton(
             "خدمة إعداد قناة كاملة - 500 نجمة",
             callback_data="setup_service")]
         if core.SETUP_SERVICE_VISIBLE else []),
        [InlineKeyboardButton("خطتي الحالية",
                             callback_data="plan_detail:current")],
        [InlineKeyboardButton("إهداء اشتراك لغيري",
                              callback_data="gift_buy"),
         InlineKeyboardButton("استبدال كود هدية",
                              callback_data="gift_redeem")],
        [InlineKeyboardButton("نقاط الولاء",
                              callback_data="loyalty")],
    ]
    rows.append([InlineKeyboardButton(
        "الباقات الإضافية", callback_data="addons"),
        InlineKeyboardButton("رابط دعوتي",
                             callback_data="invite:plans")])
    _over = (plan_limit(uid, "channels") is not None
             and (channel_count(uid) > plan_limit(uid, "channels")
                  or pending_count(uid) > plan_limit(uid, "posts")))
    _fr = freeze_summary(uid) if _over else {
        "frozen_channels": [], "frozen_posts": 0}
    if _fr["frozen_channels"] or _fr["frozen_posts"]:
        rows.append([InlineKeyboardButton(
            "القنوات الفعالة والمجمدة", callback_data="freeze")])
    rows.append([InlineKeyboardButton("الرجوع",
                                      callback_data="home")])
    await render(update, context, "\n".join(lines),
                 reply_markup=InlineKeyboardMarkup(rows))


async def show_plan_detail(update: Update, context, plan_key: str):
    uid = update.effective_user.id
    plan = user_plan(uid)
    if plan_key == "current":
        plan_key = "free" if plan == "owner" else plan
    info = core.PLANS.get(plan_key)
    if not info:
        await show_plans(update, context)
        return
    if user_language(uid) == "en":
        copy_en = PLAN_COPY_EN[plan_key]
        title = f"{PLAN_NAMES_EN[plan_key]} plan"
        lines = [title, "", copy_en["audience"], "",
                 "Price: Free" if plan_key == "free" else
                 f"Price: {info['stars']} Stars for 30 days",
                 "", "Plan benefits in detail:"]
        for heading, items in copy_en["sections"]:
            lines += ["", heading, ""]
            lines += [f"- {item}" for item in items]
        lines += ["", "Protection", "", "- " + {
            "free": "Lock links and banned words in one group, "
                    "welcome, rules, reports",
            "basic": "All protection for one group, ad detection "
                     "with graduated penalties, action log, "
                     "global ban",
            "pro": "Several groups, per-group settings, main "
                   "management across all",
            "teams": "All protection and management, bigger limits",
            "agency": "All protection and management across up to 60 channels/groups",
        }[plan_key]]
        if plan == "owner":
            role_name = "owner" if user_role(uid) == "owner" else "bot operator"
            lines += ["", f"You are the {role_name}; all features are "
                      "unlimited, so you do not need a subscription."]
        elif plan_key == plan:
            lines += ["", "This is your current plan."]
            sub = subscription(uid)
            if plan_key != "free" and sub:
                lines += ["Expires: " + core.format_dt(
                              sub.get("expires_at"), user_timezone(uid)),
                          "Renewing now adds 30 days to your remaining time."]
        elif plan_key != "free":
            lines += ["", "The subscription activates immediately after "
                      "paying with Telegram Stars."]
        rows = []
        if plan != "owner" and plan_key != "free":
            verb = "Renew now" if plan_key == plan else "Subscribe now"
            applied = applied_discount(context, uid, plan_key)
            if applied:
                lines += ["", f"Discount code {applied[0]['code']}: "
                          f"{info['stars']} -> {applied[1]} Stars"]
            price = applied[1] if applied else info["stars"]
            rows.append([InlineKeyboardButton(
                f"{verb} - {price} Stars",
                callback_data=f"plan_buy:{plan_key}")])
            rows.append([InlineKeyboardButton(
                "I have a discount code",
                callback_data=f"discount_enter:{plan_key}")])
            if applied:
                rows.append([InlineKeyboardButton(
                    "Remove code",
                    callback_data=f"discount_clear:{plan_key}")])
        rows.append([InlineKeyboardButton(
            "Back to plan comparison", callback_data="plans")])
        await render(update, context, "\n".join(lines),
                     reply_markup=InlineKeyboardMarkup(rows))
        return
    copy = PLAN_COPY[plan_key]
    title = f"الخطة {info['name']}"
    lines = [title, "", copy["audience"], ""]
    if plan_key == "free":
        lines.append("السعر: مجانية")
    else:
        lines.append(f"السعر: {info['stars']} نجمة لمدة 30 يوم")
    lines += ["", "مزايا الخطة بالتفصيل:"]
    for heading, items in copy["sections"]:
        lines += ["", heading, ""]
        lines += [f"- {item}" for item in items]
    lines += ["", "الحماية", "", "- " + {
        "free": "قفل الروابط والكلمات الممنوعة في مجموعة واحدة، "
                "ترحيب، قوانين، بلاغات",
        "basic": "الحماية كاملة لمجموعة واحدة، وكشف الإعلانات بعقوبات "
                 "متدرجة، سجل إجراءات، حظر عام",
        "pro": "حماية عدة مجموعات وإعدادات لكل مجموعة وإدارة "
               "رئيسية بإجراء واحد على الكل",
        "teams": "كل الحماية والإدارة بحدود أكبر",
        "agency": "كل الحماية والإدارة لما يصل إلى 60 قناة ومجموعة",
    }[plan_key]]
    if plan == "owner":
        role_name = "المالك" if user_role(uid) == "owner" else "مسؤول البوت"
        lines += ["", f"أنت {role_name} وكل الميزات متاحة لك بدون حدود، "
                  "فلا تحتاج إلى اشتراك."]
    elif plan_key == plan:
        lines += ["", "هذه خطتك الحالية."]
        sub = subscription(uid)
        if plan_key != "free" and sub:
            lines += [
                f"تنتهي: {core.format_dt(sub.get('expires_at'), user_timezone(uid))}",
                "إذا جددت الآن أُضيف 30 يومًا إلى المدة المتبقية.",
            ]
    elif plan_key != "free":
        lines += ["", "يُفعَّل الاشتراك مباشرة بعد الدفع بالنجوم "
                  "داخل تلجرام."]
    rows = []
    if plan != "owner" and plan_key != "free":
        verb = "جدد الآن" if plan_key == plan else "اشترك الآن"
        applied = applied_discount(context, uid, plan_key)
        if applied:
            lines += ["", f"رمز الخصم {applied[0]['code']}: "
                      f"السعر قبل {info['stars']} نجمة، "
                      f"بعد الخصم {applied[1]} نجمة"]
        price = applied[1] if applied else info["stars"]
        buy_label = (f"تفعيل مجاني بالكود" if applied and price == 0
                     else f"{verb} - {price} نجمة")
        rows.append([InlineKeyboardButton(
            core.strip_emojis(buy_label),
            callback_data=f"plan_buy:{plan_key}")])
        upgrade = core.prorated_upgrade(subscription(uid), plan_key)
        if upgrade:
            rows.append([InlineKeyboardButton(
                core.strip_emojis(
                    f"ترقية فورية بفرق السعر - {upgrade['amount']} "
                    f"نجمة عن {upgrade['remaining_days']} يومًا باقيًا"),
                callback_data=f"plan_upgrade:{plan_key}")])
        rows.append([InlineKeyboardButton(
            core.strip_emojis(
                f"سنوي مخفض - {core.YEARLY_STARS[plan_key]} نجمة "
                f"(يعادل 10 شهور بدل 12)"),
            callback_data=f"plan_buy_year:{plan_key}")])
        rows.append([InlineKeyboardButton(
            "لديّ رمز خصم",
            callback_data=f"discount_enter:{plan_key}")])
        if applied:
            rows.append([InlineKeyboardButton(
                "إلغاء الكود",
                callback_data=f"discount_clear:{plan_key}")])
    rows.append([InlineKeyboardButton("الرجوع لمقارنة الخطط",
                                      callback_data="plans")])
    await render(update, context, "\n".join(lines),
                 reply_markup=InlineKeyboardMarkup(rows))


async def buy_plan(update: Update, context, plan_key: str):
    uid = update.effective_user.id
    info = core.PLANS.get(plan_key)
    if not info or plan_key == "free" or is_unlimited(uid):
        await show_plans(update, context)
        return
    applied = applied_discount(context, uid, plan_key)
    if applied and applied[1] == 0:
        return await confirm_free_discount(update, context, plan_key)
    lang = user_language(uid)
    plan_name = PLAN_NAMES_EN[plan_key] if lang == "en" else info["name"]
    amount = applied[1] if applied else info["stars"]
    payload = f"sub:{plan_key}:{uid}" + (
        f":{applied[0]['code']}:{amount}" if applied else "")
    await context.bot.send_invoice(
        chat_id=update.effective_chat.id,
        title=tr(lang, f"اشتراك {plan_name}",
                 f"{plan_name} plan")[:32],
        description=tr(lang,
                       f"30 يوم: {info['channels']} قنوات و"
                       f"{info['posts']} منشور مجدول.",
                       f"30 days: {info['channels']} channels and "
                       f"{info['posts']} scheduled posts."),
        payload=core.sign_invoice_payload(payload),
        provider_token="", currency="XTR",
        prices=[LabeledPrice(tr(lang, f"اشتراك {plan_name}",
                                f"{plan_name} subscription"),
                             amount)],
        start_parameter=f"sub-{plan_key}")
    await render(update, context,
                 tr(lang, "الفاتورة فوق. بعد الدفع يتفعل اشتراكك مباشرة.",
                    "The invoice is above. Your plan activates right "
                    "after payment."),
                 reply_markup=back_markup("plans"), fresh=True)


def _process_payment(uid, username, charge, amount, code_name,
                     discount_plan, base_price, grant_kind, grant_key,
                     days=core.SUBSCRIPTION_DAYS):
    """One atomic transaction: payment record + code consumption
    + grant. A crash or duplicate notification can never grant
    twice, and a discount code at its limit is consumed by
    exactly one payer. Banned/code-invalid payments are recorded
    as refund_pending with no grant."""
    ctx = discount_context(uid, username)
    keys = [("payments", charge), ("users", str(uid)),
            ("subscriptions" if grant_kind == "plan" else "addons",
             str(uid))]
    if code_name:
        keys.append(("discount_codes", code_name))

    def fn(current):
        if current[("payments", charge)]:
            return {}, {"status": "duplicate"}
        user = current[("users", str(uid))] or {}
        payment_doc = {"id": charge, "user_id": uid,
                       "stars": amount,
                       "paid_at": core.iso(datetime.now(timezone.utc))}
        if amount == 0:
            payment_doc["manual"] = True
            payment_doc["type"] = "discount_free"
        if grant_kind == "plan":
            payment_doc["plan"] = grant_key
        else:
            payment_doc["addon"] = grant_key
        if user.get("banned"):
            payment_doc["status"] = "refund_pending"
            payment_doc["reason"] = "banned"
            return {("payments", charge): payment_doc}, \
                {"status": "refund_pending", "reason": "banned"}
        updates = {}
        referral_sale = None
        code_doc = None
        if code_name:
            code_doc = current[("discount_codes", code_name)]
            used = core.discount_used_by_user(code_doc, uid) \
                if code_doc else 0
            ok, _err, final = core.validate_discount(
                code_doc, discount_plan, uid,
                username=ctx["username"], used_by_user=used,
                is_new=ctx["is_new"],
                is_first_paid=ctx["is_first_paid"],
                base_price=base_price)
            if not ok or final != amount:
                payment_doc["status"] = "refund_pending"
                payment_doc["reason"] = "discount_invalid"
                payment_doc["discount_code"] = code_name
                return {("payments", charge): payment_doc}, \
                    {"status": "refund_pending",
                     "reason": "discount_invalid"}
            updated, consumed = core.redeem_discount(
                code_doc, uid, discount_plan, base_price, amount,
                charge)
            if not consumed:
                return {}, {"status": "duplicate"}
            updated, referral_sale = core.record_referral_sale(
                updated, uid, username, discount_plan, amount, charge)
            code_doc = updated
            updates[("discount_codes", code_name)] = updated
            payment_doc["discount_code"] = code_name
            payment_doc["price_before"] = base_price
            if referral_sale:
                payment_doc["referral_code"] = code_name
                payment_doc["affiliate_name"] = \
                    updated.get("affiliate_name") or ""
                payment_doc["commission_stars"] = \
                    referral_sale["commission"]
        if grant_kind == "plan":
            previous = current[("subscriptions", str(uid))]
            sub = core.apply_payment(previous, grant_key, charge,
                                     days=days)
            sub["user_id"] = uid
            updates[("subscriptions", str(uid))] = sub
            result_doc = sub
        else:
            info = core.ADDONS[grant_key]
            doc = current[("addons", str(uid))] or {
                "id": str(uid), "user_id": uid,
                "extra_channels": 0, "posts_balance": 0,
                "ai_balance": 0, "purchases": []}
            if any(x.get("charge_id") == charge
                   for x in doc.get("purchases") or []):
                return {}, {"status": "duplicate"}
            field = {"channels": "extra_channels",
                     "posts": "posts_balance",
                     "ai": "ai_balance"}[info["kind"]]
            doc[field] = int(doc.get(field) or 0) + info["amount"]
            doc["purchases"] = list(doc.get("purchases") or []) + [{
                "addon": grant_key, "charge_id": charge,
                "at": core.iso(datetime.now(timezone.utc))}]
            updates[("addons", str(uid))] = doc
            result_doc = doc
        updates[("payments", charge)] = payment_doc
        return updates, {"status": "granted", "doc": result_doc,
                         "referral_sale": referral_sale,
                         "code_doc": code_doc}

    return store.transact_docs(keys, fn)


async def _refund_pending(context, uid, charge):
    refund = getattr(context.bot, "refund_star_payment", None)
    if refund is None:
        return False
    try:
        await refund(uid, charge)
    except Exception:
        return False
    doc = store.get("payments", charge) or {}
    doc["status"] = "refunded"
    store.put("payments", charge, doc)
    return True


async def _auto_refund(context, uid, charge, amount, reason):
    """Record then refund a payment that granted nothing.

    Money taken without a grant is never left for manual review
    when Telegram can simply return it."""
    existing = store.get("payments", charge) if charge else None
    if existing and existing.get("status") == "refunded":
        return True
    if existing and existing.get("status") not in (
            "refund_pending", "refund_failed"):
        return False  # already granted/recorded: never double-refund
    doc = dict(existing or {})
    doc.update({"id": charge, "user_id": uid,
                "stars": amount, "status": "refund_pending",
                "reason": reason,
                "paid_at": doc.get("paid_at") or core.iso(
                    datetime.now(timezone.utc))})
    if charge:
        store.put("payments", charge, doc)
    refunded = False
    refund = getattr(context.bot, "refund_star_payment", None)
    if refund is not None and charge:
        try:
            await refund(uid, charge)
            refunded = True
        except Exception:
            refunded = False
    doc["status"] = "refunded" if refunded else "refund_failed"
    if charge:
        store.put("payments", charge, doc)
    try:
        await notify_owners(
            context.bot,
            f"دفع بلا منح ({reason}): {uid} | {amount} نجمة | "
            f"{'تم الاسترداد تلقائيًا' if refunded else 'الاسترداد فشل ويحتاج مراجعة'}",
            "owner_notify_payment", exclude_uid=uid)
    except Exception:
        pass
    return refunded


async def on_pre_checkout(update: Update, context):
    query = update.pre_checkout_query
    unsigned = core._unsigned_invoice_payload(
        query.invoice_payload) or ""
    if unsigned.startswith("upgrade:"):
        parts = unsigned.split(":", 4)
        upgrade = core.prorated_upgrade(
            subscription(query.from_user.id), parts[1]) \
            if len(parts) == 5 else None
        ok = bool(upgrade and core.safe_int(parts[2]) == query.from_user.id
                  and core.safe_int(parts[3]) == upgrade["amount"]
                  and parts[4] == upgrade["expiry"]
                  and query.total_amount == upgrade["amount"]
                  and query.currency == "XTR"
                  and not is_banned(query.from_user.id))
        await query.answer(ok=ok, error_message=None if ok else
                           "فاتورة ترقية غير صالحة أو تغير الحساب.")
        return
    if unsigned.startswith("gift:"):
        parts = unsigned.split(":")
        info = core.PLANS.get(parts[1]) if len(parts) == 4 else None
        ok = bool(info and core.safe_int(parts[2]) == query.from_user.id
                  and core.safe_int(parts[3]) == info["stars"]
                  and query.total_amount == info["stars"]
                  and query.currency == "XTR"
                  and not is_banned(query.from_user.id))
        await query.answer(ok=ok, error_message=None if ok else
                           "فاتورة هدية غير صالحة.")
        return
    if unsigned.startswith("setup:"):
        parts = unsigned.split(":")
        ok = bool(core.SETUP_SERVICE_VISIBLE and len(parts) == 3
                  and core.safe_int(parts[1]) == query.from_user.id
                  and core.safe_int(parts[2]) == core.SETUP_SERVICE_STARS
                  and query.total_amount
                  == core.SETUP_SERVICE_STARS
                  and query.currency == "XTR"
                  and not is_banned(query.from_user.id))
        await query.answer(ok=ok, error_message=None if ok else
                           "فاتورة إعداد غير صالحة.")
        return
    if unsigned.startswith("admarket:"):
        parts = unsigned.split(":")
        deal = store.get("ad_deals", parts[1]) if len(parts) == 4 \
            else None
        ok = bool(deal and deal.get("status") == "awaiting_payment"
                  and core.safe_int(parts[2]) == query.from_user.id
                  and deal.get("advertiser") == query.from_user.id
                  and core.safe_int(parts[3]) == deal.get("amount")
                  and query.total_amount == deal.get("amount")
                  and query.currency == "XTR"
                  and not is_banned(query.from_user.id))
        await query.answer(
            ok=ok, error_message=None if ok else
            "فاتورة سوق إعلانات غير صالحة.")
        return
    addon = core.parse_addon_payload(query.invoice_payload)
    if addon:
        ok = bool(addon["user_id"] == query.from_user.id
                  and not is_banned(query.from_user.id)
                  and query.currency == "XTR")
        if ok and addon["code"]:
            valid, _e, final, _c = check_discount(
                addon["code"], f"addon:{addon['addon']}",
                query.from_user.id,
                getattr(query.from_user, "username", "") or "")
            ok = bool(valid and final == addon["amount"]
                      and query.total_amount == final and final > 0)
        elif ok:
            ok = query.total_amount == \
                core.ADDONS[addon["addon"]]["stars"]
        await query.answer(
            ok=ok, error_message=None if ok else
            "فاتورة غير صالحة، حاول من زر الاشتراك.")
        return
    parsed = core.parse_invoice_payload_full(query.invoice_payload)
    ok = bool(parsed and parsed["user_id"] == query.from_user.id
              and not is_banned(query.from_user.id)
              and query.currency == "XTR")
    if ok and parsed["code"]:
        valid, _e, final, _c = check_discount(
            parsed["code"], parsed["plan"], query.from_user.id,
            getattr(query.from_user, "username", "") or "")
        ok = bool(valid and final == parsed["amount"]
                  and query.total_amount == final and final > 0)
    elif ok:
        ok = query.total_amount == (
            core.YEARLY_STARS[parsed["plan"]]
            if parsed.get("period") == "year"
            else core.PLANS[parsed["plan"]]["stars"])
    await query.answer(ok=ok,
                       error_message=None if ok else "فاتورة غير صالحة، حاول من زر الاشتراك.")


async def on_successful_payment(update: Update, context):
    payment = update.message.successful_payment
    unsigned = core._unsigned_invoice_payload(
        payment.invoice_payload) or ""
    if unsigned.startswith("upgrade:"):
        parts = unsigned.split(":", 4)
        uid = update.effective_user.id
        charge = payment.telegram_payment_charge_id
        if store.get("payments", charge):
            await show_plans(update, context)
            return
        upgrade = core.prorated_upgrade(
            subscription(uid), parts[1]) if len(parts) == 5 else None
        if not upgrade or core.safe_int(parts[2]) != uid \
                or core.safe_int(parts[3]) != upgrade["amount"] \
                or payment.total_amount != upgrade["amount"] \
                or payment.currency != "XTR":
            refunded = await _auto_refund(
                context, uid, charge, payment.total_amount,
                "upgrade_mismatch")
            await render(update, context,
                         "تغير حساب الترقية، و"
                         + ("تم استرداد نجومك تلقائيًا."
                            if refunded else
                            "سجلنا الدفع للمراجعة والاسترداد."),
                         reply_markup=BACK, fresh=True)
            return
        sub = subscription(uid) or {}
        sub["plan"] = parts[1]
        sub["last_charge_id"] = charge
        store.put("subscriptions", str(uid), sub)
        store.put("payments", charge, {
            "id": charge, "user_id": uid, "type": "upgrade",
            "plan": parts[1], "stars": payment.total_amount,
            "paid_at": core.iso(datetime.now(timezone.utc))})
        await render(update, context,
                     f"تمت ترقيتك فورًا إلى "
                     f"{core.PLANS[parts[1]]['name']} بفرق السعر "
                     "عن المدة الباقية فقط.",
                     reply_markup=BACK, fresh=True)
        return
    if unsigned.startswith("gift:"):
        parts = unsigned.split(":")
        uid = update.effective_user.id
        charge = payment.telegram_payment_charge_id
        existing = [d for d in store.list("gift_codes")
                    if d.get("charge_id") == charge]
        if existing:
            await render(update, context,
                         f"كود هديتك: {existing[0]['id']}",
                         reply_markup=BACK, fresh=True)
            return
        info = core.PLANS.get(parts[1]) if len(parts) == 4 else None
        if not info or parts[1] == "free" \
                or core.safe_int(parts[2]) != uid \
                or core.safe_int(parts[3]) != info["stars"] \
                or payment.total_amount != info["stars"] \
                or payment.currency != "XTR":
            refunded = await _auto_refund(
                context, uid, charge, payment.total_amount,
                "gift_mismatch")
            await render(update, context,
                         "دفعة الهدية لا تطابق الفاتورة، و"
                         + ("تم استرداد نجومك تلقائيًا."
                            if refunded else
                            "سجلنا الدفع للمراجعة والاسترداد."),
                         reply_markup=BACK, fresh=True)
            return
        import secrets as _secrets
        code = "GIFT-" + _secrets.token_hex(10).upper()
        store.put("gift_codes", code, {
            "id": code, "plan": parts[1], "buyer": uid,
            "charge_id": charge, "amount": payment.total_amount,
            "redeemed_by": None,
            "at": core.iso(datetime.now(timezone.utc))})
        await render(update, context,
                     f"تم شراء الهدية. كودها:\n{code}\n"
                     "أرسله لمن تهديه، يستخدم مرة واحدة فقط.",
                     reply_markup=BACK, fresh=True)
        return
    if unsigned.startswith("setup:"):
        uid = update.effective_user.id
        charge = payment.telegram_payment_charge_id
        if store.get("setup_requests", charge):
            await show_plans(update, context)
            return
        parts = unsigned.split(":")
        if len(parts) != 3 or core.safe_int(parts[1]) != uid \
                or core.safe_int(parts[2]) \
                != core.SETUP_SERVICE_STARS \
                or payment.total_amount != core.SETUP_SERVICE_STARS \
                or payment.currency != "XTR":
            refunded = await _auto_refund(
                context, uid, charge, payment.total_amount,
                "setup_mismatch")
            await render(update, context,
                         "دفعة الإعداد لا تطابق الفاتورة، و"
                         + ("تم استرداد نجومك تلقائيًا."
                            if refunded else
                            "سجلنا الدفع للمراجعة والاسترداد."),
                         reply_markup=BACK, fresh=True)
            return
        request = {"id": charge, "user_id": uid,
                   "status": "received",
                   "amount": payment.total_amount,
                   "at": core.iso(datetime.now(timezone.utc)),
                   "history": [{"status": "received",
                                "at": core.iso(
                                    datetime.now(timezone.utc))}]}
        store.put("setup_requests", charge, request)
        await notify_owners(
            context.bot,
            f"طلب خدمة إعداد قناة كاملة من {uid} بقيمة "
            f"{payment.total_amount} نجمة. الحالة: مستلم.",
            "owner_notify_payment", exclude_uid=uid)
        await render(update, context,
                     "استلمنا طلب إعداد قناتك. الحالة: مستلم، "
                     "ونتواصل معك لإكمال الحماية والجدولة "
                     "والقوالب.",
                     reply_markup=BACK, fresh=True)
        return
    if unsigned.startswith("admarket:"):
        import ads_market
        parts = unsigned.split(":")
        deal = store.get("ad_deals", parts[1]) if len(parts) == 4 \
            else None
        uid = update.effective_user.id
        charge = payment.telegram_payment_charge_id
        if not deal or payment.currency != "XTR":
            refunded = await _auto_refund(
                context, uid, charge, payment.total_amount,
                "admarket_unknown")
            await render(update, context,
                         "ما قدرت أتحقق من الدفع، و"
                         + ("تم استرداد نجومك تلقائيًا."
                            if refunded else
                            "سجلنا الدفع للمراجعة والاسترداد."),
                         reply_markup=BACK, fresh=True)
            return
        try:
            deal, fresh = ads_market.mark_paid(
                deal, uid, payment.total_amount, charge)
        except ValueError:
            refunded = await _auto_refund(
                context, uid, charge, payment.total_amount,
                "admarket_mismatch")
            await render(update, context,
                         "الدفع لا يطابق الصفقة، و"
                         + ("تم استرداد نجومك تلقائيًا."
                            if refunded else
                            "سجلنا الدفع للمراجعة والاسترداد."),
                         reply_markup=BACK, fresh=True)
            return
        store.put("ad_deals", deal["id"], deal)
        if deal.get("status") == "paid_escrow":
            published = await _publish_ad_deal(context.bot, deal)
            if published:
                deal = published
            else:
                await render(update, context,
                             "استلمت الدفع وحجزته، والنشر "
                             "يتعاد تلقائيًا؛ إن تعذر نهائيًا "
                             "يسترد مبلغك كاملًا.",
                             reply_markup=BACK, fresh=True)
                return
            fresh = True
        if fresh:
            for target, text in (
                    (deal["advertiser"],
                     "نشر إعلانك والمبلغ محجوز حتى إتمام المدة "
                     "والتحقق من بقائه ظاهرًا."),
                    (deal["channel_owner"],
                     "نشر الإعلان في قناتك. حصتك 90% تضاف "
                     "لرصيدك بعد إتمام المدة والتحقق.\n"
                     + ads_market.payout_notice(
                         deal.get("amount")))):
                try:
                    await context.bot.send_message(target, text)
                except Exception:
                    pass
        await render(update, context,
                     "تم حجز الدفع ونشر الإعلان بضمان البوت.",
                     reply_markup=BACK, fresh=True)
        return
    addon = core.parse_addon_payload(payment.invoice_payload)
    if addon:
        await on_addon_payment(update, context, addon, payment)
        return
    parsed = core.parse_invoice_payload_full(payment.invoice_payload)
    uid = update.effective_user.id
    expected = (parsed["amount"] if parsed and parsed["code"]
                else core.YEARLY_STARS[parsed["plan"]]
                if parsed and parsed.get("period") == "year"
                else core.PLANS[parsed["plan"]]["stars"]
                if parsed else None)
    if not parsed or parsed["user_id"] != uid \
            or payment.currency != "XTR" \
            or payment.total_amount != expected:
        refunded = await _auto_refund(
            context, uid, payment.telegram_payment_charge_id,
            payment.total_amount, "plan_mismatch")
        await render(update, context,
                     "ما قدرت أتحقق من الدفع، و"
                     + ("تم استرداد نجومك تلقائيًا."
                        if refunded else
                        "سجلنا الدفع للمراجعة والاسترداد. "
                        "تواصل معنا من المساعدة."),
                     reply_markup=BACK, fresh=True)
        return
    charge = payment.telegram_payment_charge_id
    plan_key = parsed["plan"]
    previous = subscription(uid)
    was_paid = core.effective_plan(previous) != "free"
    result = _process_payment(
        uid, getattr(update.effective_user, "username", "") or "",
        charge, payment.total_amount, parsed["code"], plan_key,
        core.YEARLY_STARS[plan_key]
        if parsed.get("period") == "year"
        else core.PLANS[plan_key]["stars"], "plan", plan_key,
        days=365 if parsed.get("period") == "year"
        else core.SUBSCRIPTION_DAYS)
    if result["status"] == "duplicate":
        await show_plans(update, context)
        return
    if result["status"] == "refund_pending":
        refunded = await _refund_pending(context, uid, charge)
        await notify_owners(context.bot,
            f"دفع بلا منح ({result.get('reason')}): {uid} | "
            f"{payment.total_amount} نجمة | "
            f"{'تم الاسترداد' if refunded else 'الاسترداد يحتاج مراجعة'}",
            "owner_notify_payment", exclude_uid=uid)
        await render(update, context,
                     "ما تم تفعيل الاشتراك، و"
                     + ("تم استرداد نجومك." if refunded else
                        "سجلنا الدفع للمراجعة والاسترداد."),
                     reply_markup=BACK, fresh=True)
        return
    sub = result["doc"]
    referral_sale = result.get("referral_sale")
    referral_code_doc = result.get("code_doc")
    context.user_data.pop("discount", None)
    tg = update.effective_user
    handle = f" @{tg.username}" if getattr(tg, "username", "") else ""
    await notify_owners(
        context.bot,
        f"{'تجديد' if was_paid else 'شراء'} اشتراك: "
        f"{getattr(tg, 'first_name', '') or 'بدون اسم'}{handle} "
        f"({uid})\nالخطة: {core.PLANS[plan_key]['name']} | "
        f"{payment.total_amount} نجمة\n"
        f"ينتهي: {_fmt_date(sub['expires_at'])}"
        + (f"\nرمز الخصم: {parsed['code']}" if parsed["code"] else ""),
        "owner_notify_payment", exclude_uid=uid)
    if referral_sale:
        await notify_owners(
            context.bot,
            f"عملية إحالة جديدة بالكود {parsed['code']}\n"
            f"المسوّق: {referral_code_doc.get('affiliate_name') or '-'} | "
            f"المشتري: {uid}\n"
            f"الخطة: {core.PLANS[plan_key]['name']} | "
            f"الدفع: {payment.total_amount} نجمة | "
            f"العمولة المستحقة: {referral_sale['commission']} نجمة",
            "owner_notify_referral", exclude_uid=uid)
    loyalty = store.get("loyalty", str(uid)) or {
        "id": str(uid), "points": 0, "ledger": []}
    if charge not in [e.get("charge_id")
                      for e in loyalty.get("ledger") or []]:
        _month = datetime.now(timezone.utc).strftime("%Y-%m")
        _earned_month = sum(
            core.safe_int(e.get("change"))
            for e in loyalty.get("ledger") or []
            if isinstance(e, dict)
            and e.get("reason") == "subscription"
            and str(e.get("at") or "")[:7] == _month)
        earned = max(0, min(100 - _earned_month,
                            payment.total_amount // 10))
        loyalty["points"] = core.safe_int(loyalty.get("points") or 0) + earned
        loyalty.setdefault("ledger", []).append(
            {"change": earned, "reason": "subscription",
             "charge_id": charge,
             "at": core.iso(datetime.now(timezone.utc))})
        store.put("loyalty", str(uid), loyalty)
    await render(update, context,
        f"تم تفعيل اشتراك {core.PLANS[plan_key]['name']}.\n"
        f"ينتهي: {core.format_dt(sub['expires_at'], user_timezone(uid))}",
        reply_markup=main_menu_for(uid), fresh=True)



# ------------------------------------------------- add-on packs
def addon_balance_lines(uid: int, lang: str = "ar") -> list[str]:
    addons = user_addons(uid)
    if lang == "en":
        return [f"Extra permanent channels: {addons['extra_channels']}",
                f"Extra scheduled-post capacity: {addons['posts_balance']}",
                f"Extra smart-request balance: {addons['ai_balance']}"]
    return [f"قنوات إضافية دائمة: {addons['extra_channels']}",
            f"سعة منشورات مجدولة إضافية: {addons['posts_balance']}",
            f"رصيد طلبات ذكية إضافي: {addons['ai_balance']}"]


def addon_rows(lang: str = "ar"):
    def btn(key):
        info = core.ADDONS[key]
        name = info["name_en"] if lang == "en" else info["name"]
        unit = "Stars" if lang == "en" else "نجمة"
        return InlineKeyboardButton(
            core.strip_emojis(f"{name} - {info['stars']} {unit}"),
            callback_data=f"addon_detail:{key}")
    return [[btn("channel1"), btn("ai100")],
            [btn("posts100"), btn("posts500")]]


ADDON_SECTIONS = (
    ("قنوات إضافية", "Extra channels", ("channel1",)),
    ("منشورات مجدولة إضافية", "Extra scheduled posts",
     ("posts100", "posts500")),
    ("طلبات ذكية إضافية", "Extra smart requests",
     ("ai100", "ai500")),
)


async def show_addons(update, context):
    """Organized add-on packs: balance on top, clear sections, one
    explained pack per block, one buy button each."""
    uid = update.effective_user.id
    lang = user_language(uid)
    lines = [tr(lang, "الباقات الإضافية", "Add-on packs"), "",
             tr(lang,
                "باقات تُشترى مرة وحدة بالنجوم وتنضاف فوق خطتك "
                "الحالية، حتى لو مجانية، وما تنتهي بنهاية الشهر.",
                "One-time Stars packs added on top of your current "
                "plan, even free. They never expire at month end."),
             "", tr(lang, "رصيدك الحالي", "Your current balance"), ""]
    lines += addon_balance_lines(uid, lang)
    rows = []
    for title_ar, title_en, keys in ADDON_SECTIONS:
        lines += ["", tr(lang, title_ar, title_en), ""]
        for key in keys:
            info = core.ADDONS[key]
            name = info["name_en"] if lang == "en" else info["name"]
            desc = info.get("desc_en") if lang == "en" \
                else info.get("desc")
            unit = "Stars" if lang == "en" else "نجمة"
            lines.append(f"{name} - {info['stars']} {unit}")
            lines.append(desc or "")
            lines.append("")
            rows.append([InlineKeyboardButton(
                core.strip_emojis(tr(
                    lang, f"شراء: {name} - {info['stars']} نجمة",
                    f"Buy: {name} - {info['stars']} Stars")),
                callback_data=f"addon_detail:{key}")])
    rows.append([InlineKeyboardButton(
        tr(lang, "الرجوع للاشتراك", "Back to subscription"),
        callback_data="plans")])
    await render(update, context, "\n".join(lines).strip(),
                 reply_markup=InlineKeyboardMarkup(rows))


async def show_addon_detail(update, context, addon_key: str):
    uid = update.effective_user.id
    lang = user_language(uid)
    info = core.ADDONS.get(addon_key)
    if not info:
        await show_plans(update, context)
        return
    name = info["name_en"] if lang == "en" else info["name"]
    applied = applied_discount(context, uid, f"addon:{addon_key}")
    price = applied[1] if applied else info["stars"]
    lines = [name, "",
             (info.get("desc_en") if lang == "en"
              else info.get("desc")) or "",
             "",
             tr(lang,
                "باقة تُشترى مرة وحدة بالنجوم وتنضاف فوق خطتك "
                "الحالية، حتى لو مجانية. ما تنتهي بنهاية الشهر.",
                "One-time Stars pack added on top of your current "
                "plan, even free. It does not expire at month end."),
             "",
             tr(lang, f"السعر: {price} نجمة",
                f"Price: {price} Stars")]
    if applied:
        lines.append(tr(
            lang,
            f"رمز الخصم {applied[0]['code']}: قبل {info['stars']} "
            f"نجمة، بعد {price} نجمة",
            f"Discount {applied[0]['code']}: {info['stars']} -> "
            f"{price} Stars"))
    lines += ["", tr(lang, "رصيدك الحالي:", "Your current balance:")]
    lines += addon_balance_lines(uid, lang)
    rows = []
    if not is_unlimited(uid):
        rows.append([InlineKeyboardButton(
            core.strip_emojis(tr(
                lang, f"اشترِ الآن - {price} نجمة",
                f"Buy now - {price} Stars")),
            callback_data=f"addon_buy:{addon_key}")])
        rows.append([InlineKeyboardButton(
            tr(lang, "لديّ رمز خصم", "I have a discount code"),
            callback_data=f"discount_enter:addon:{addon_key}")])
        if applied:
            rows.append([InlineKeyboardButton(
                tr(lang, "إلغاء الكود", "Remove code"),
                callback_data=f"discount_clear:addon:{addon_key}")])
    rows.append([InlineKeyboardButton(
        tr(lang, "الرجوع للباقات", "Back to packs"),
        callback_data="addons")])
    await render(update, context, "\n".join(lines),
                 reply_markup=InlineKeyboardMarkup(rows))


async def buy_addon(update, context, addon_key: str):
    uid = update.effective_user.id
    lang = user_language(uid)
    info = core.ADDONS.get(addon_key)
    if not info or is_unlimited(uid):
        await show_plans(update, context)
        return
    applied = applied_discount(context, uid, f"addon:{addon_key}")
    if applied and applied[1] == 0:
        charge = core.new_id("codefree_")
        code = applied[0]
        updated, consumed = core.redeem_discount(
            code, uid, f"addon:{addon_key}", info["stars"], 0, charge)
        if not consumed:
            await show_plans(update, context)
            return
        store.put("discount_codes", code["code"], updated)
        grant_addon(uid, addon_key, charge)
        store.put("payments", charge, {
            "id": charge, "user_id": uid, "addon": addon_key,
            "stars": 0, "manual": True, "type": "discount_free",
            "discount_code": code["code"],
            "price_before": info["stars"],
            "paid_at": core.iso(datetime.now(timezone.utc))})
        context.user_data.pop("discount", None)
        await show_plans(update, context)
        return
    amount = applied[1] if applied else info["stars"]
    name = info["name_en"] if lang == "en" else info["name"]
    payload = f"addon:{addon_key}:{uid}" + (
        f":{applied[0]['code']}:{amount}" if applied else "")
    await context.bot.send_invoice(
        chat_id=update.effective_chat.id,
        title=name[:32],
        description=tr(lang,
                       "باقة مرة وحدة تنضاف فوق خطتك ولا تنتهي "
                       "بنهاية الشهر.",
                       "One-time pack on top of your plan; does not "
                       "expire at month end."),
        payload=core.sign_invoice_payload(payload),
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(name, amount)],
        start_parameter=f"addon-{addon_key}")
    await render(update, context, tr(
        lang, "الفاتورة فوق. بعد الدفع تنضاف الباقة مباشرة.",
        "The invoice is above. The pack is added right after "
        "payment."), reply_markup=back_markup("plans"), fresh=True)


async def on_addon_payment(update, context, parsed, payment):
    uid = update.effective_user.id
    info = core.ADDONS[parsed["addon"]]
    expected = parsed["amount"] if parsed["code"] else info["stars"]
    if parsed["user_id"] != uid or payment.currency != "XTR" \
            or payment.total_amount != expected:
        refunded = await _auto_refund(
            context, uid, payment.telegram_payment_charge_id,
            payment.total_amount, "addon_mismatch")
        await render(update, context,
                     "ما قدرت أتحقق من الدفع، و"
                     + ("تم استرداد نجومك تلقائيًا."
                        if refunded else
                        "سجلنا الدفع للمراجعة والاسترداد. "
                        "تواصل معنا من المساعدة."),
                     reply_markup=BACK, fresh=True)
        return
    charge = payment.telegram_payment_charge_id
    result = _process_payment(
        uid, getattr(update.effective_user, "username", "") or "",
        charge, payment.total_amount, parsed["code"],
        f"addon:{parsed['addon']}", info["stars"], "addon",
        parsed["addon"])
    if result["status"] == "duplicate":
        await show_plans(update, context)
        return
    if result["status"] == "refund_pending":
        refunded = await _refund_pending(context, uid, charge)
        await notify_owners(context.bot,
            f"دفع باقة بلا منح ({result.get('reason')}): {uid} | "
            f"{payment.total_amount} نجمة | "
            f"{'تم الاسترداد' if refunded else 'الاسترداد يحتاج مراجعة'}",
            "owner_notify_payment", exclude_uid=uid)
        await render(update, context,
                     "ما تمت إضافة الباقة، و"
                     + ("تم استرداد نجومك." if refunded else
                        "سجلنا الدفع للمراجعة والاسترداد."),
                     reply_markup=BACK, fresh=True)
        return
    context.user_data.pop("discount", None)
    tg = update.effective_user
    handle = f" @{tg.username}" if getattr(tg, "username", "") else ""
    await notify_owners(
        context.bot,
        f"شراء باقة إضافية: {getattr(tg, 'first_name', '') or 'بدون اسم'}"
        f"{handle} ({uid})\nالباقة: {info['name']} | "
        f"{payment.total_amount} نجمة",
        "owner_notify_payment", exclude_uid=uid)
    await render(update, context,
                 f"تمت إضافة باقة {info['name']} لحسابك.\n\n"
                 + "\n".join(addon_balance_lines(uid)),
                 reply_markup=main_menu_for(uid), fresh=True)

async def deny(update: Update, context):
    text = tr(user_language(update.effective_user.id),
              "ما عندك صلاحية. اطلب من صاحب البوت يضيفك "
              f"(رقمك: {update.effective_user.id}).",
              "You do not have permission. Ask the bot owner to add "
              f"you (your ID: {update.effective_user.id}).")
    await render(update, context, text, reply_markup=back_markup())



# ---------------------------------------------------------------- users
def track_user(update, context=None) -> tuple[dict, bool]:
    """Record the user once; refresh last_seen at most hourly.

    With a context, repeat calls inside the hour are served from the
    session instead of a store read on every tap/message."""
    tg_user = update.effective_user
    uid = tg_user.id
    if context is not None:
        cached = context.user_data.get("_tracked_user")
        stamp = context.user_data.get("_tracked_at", 0)
        import time as _time
        if cached and _time.monotonic() - stamp < 3600:
            return cached, False
    doc = _tap_get("users", uid)
    now = datetime.now(timezone.utc)
    if doc is None:
        doc = {"id": str(uid), "user_id": uid,
               "username": getattr(tg_user, "username", "") or "",
               "first_name": getattr(tg_user, "first_name", "") or "",
               "first_seen": core.iso(now), "last_seen": core.iso(now),
               "welcomed": False, "owner_notified_new": False,
               "language": normalize_language(
                   getattr(tg_user, "language_code", "ar")),
               "settings": {**DEFAULT_USER_SETTINGS,
                            "language": normalize_language(
                                getattr(tg_user, "language_code", "ar"))}}
        store.put("users", str(uid), doc)
        if context is not None:
            import time as _time
            context.user_data["_tracked_user"] = doc
            context.user_data["_tracked_at"] = _time.monotonic()
        return doc, True
    last = core.parse_iso(doc.get("last_seen"))
    if last is None or now - last > timedelta(hours=1):
        doc["last_seen"] = core.iso(now)
        doc["username"] = getattr(tg_user, "username", "") or doc.get("username", "")
        store.put("users", str(uid), doc)
    if context is not None:
        import time as _time
        context.user_data["_tracked_user"] = doc
        context.user_data["_tracked_at"] = _time.monotonic()
    return doc, False


async def _warn_owner_once(app, key: str, text: str):
    today = core.now_tz(TZ_NAME).strftime("%Y-%m-%d")
    marker = store.get("settings", "owner_warnings") or {"id": "owner_warnings"}
    sent = marker.get("sent", {})
    if sent.get(key) == today:
        return
    sent[key] = today
    marker["sent"] = sent
    store.put("settings", "owner_warnings", marker)
    await alert_admins(app, text)


async def missing_forced_channels(context, uid: int) -> list[dict]:
    """Our channels a free user has not joined yet.

    Paid plans and owner/admin never reach here (exempt). Membership
    is cached 12h. If Telegram cannot answer (e.g. the bot is not an
    admin of one of our channels yet) we fail open and warn the owner
    once a day instead of locking every free user out.
    """
    doc = _tap_get("users", uid) or {}
    verified = core.parse_iso(doc.get("forced_verified_at"))
    _age = (datetime.now(timezone.utc) - verified
            if verified else None)
    if _age is not None and _age < timedelta(hours=12):
        # Session expires 12h after the original verification,
        # not 12h after this read.
        context.user_data["_forced_ok_until"] = (
            time.monotonic()
            + max(0.0, 12 * 3600 - _age.total_seconds()))
        return []
    missing = []
    members = await asyncio.gather(
        *(context.bot.get_chat_member("@" + ch["username"], uid)
          for ch in core.FORCED_JOIN_CHANNELS),
        return_exceptions=True)
    for ch, member in zip(core.FORCED_JOIN_CHANNELS, members):
        if isinstance(member, Exception):
            exc = member
            print(f"[forced-join] cannot check @{ch['username']}: {exc}")
            await _warn_owner_once(
                context.application, "forced_" + ch["username"],
                f"ما قدرت أتحقق من الانضمام إلى قنواتنا في @{ch['username']}. "
                "أضف البوت أدمن في القناة عشان يشتغل التحقق. "
                "حاليًا أسمح للمستخدمين المجانيين بالدخول بدون تحقق.")
            continue
        status = getattr(member, "status", "")
        joined = status in ("member", "administrator", "creator") or (
            status == "restricted" and getattr(member, "is_member", False))
        if not joined:
            missing.append(ch)
    if not missing and doc:
        doc["forced_verified_at"] = core.iso(datetime.now(timezone.utc))
        store.put("users", str(uid), doc)
        context.user_data["_forced_ok_until"] = time.monotonic() + 12 * 3600
    return missing


def forced_join_markup(missing) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(
        core.strip_emojis(f"اشترك في {ch['title']}"),
        url="https://t.me/" + ch["username"])] for ch in missing]
    rows.append([InlineKeyboardButton("تحققت من الاشتراك",
                                      callback_data="join_check")])
    rows.append([InlineKeyboardButton(
        "الاشتراك المدفوع يعفيني", callback_data="plans")])
    # Help, terms/privacy and language keep their own "/" commands;
    # they are not cross-linked from this gate.
    return InlineKeyboardMarkup(rows)


def forced_join_missing_text(missing, lang="ar") -> str:
    """Explicit 'you have not joined yet' list of missing channels."""
    lines = []
    for ch in missing:
        lines.append(tr(lang,
                        f"- لم تشترك في: {ch['title']} "
                        f"(@{ch['username']})",
                        f"- You have not joined: {ch['title']} "
                        f"(@{ch['username']})"))
    return "\n".join(lines)


def forced_join_text(missing, lang="ar", just_checked=False) -> str:
    names = (" and " if lang == "en" else " و").join(
        "@" + ch["username"] for ch in core.FORCED_JOIN_CHANNELS)
    missing_block = ""
    if missing:
        header = tr(lang,
                    "" if just_checked
                    else "القنوات المطلوبة:\n",
                    "" if just_checked
                    else "Required channels:\n")
        missing_block = header + forced_join_missing_text(missing, lang) \
            + "\n\n"
    return tr(lang,
        "انضم إلى قنواتنا لمواصلة الاستخدام المجاني\n\n"
        + missing_block
        + "جرّبت البوت وأكملت أول استخدام، وأهلًا بك. "
        f"للمتابعة في الخطة المجانية انضم إلى قنواتنا {names}، "
        "ثم اضغط «تحققت من الاشتراك».\n\n"
        + core.PAID_EXEMPTION_NOTE + "\n"
        "يعني: إذا اشتركت في أي خطة مدفوعة، ما نطلب منك الانضمام "
        "إلى قنواتنا، وما تظهر لك إعلانات داخل البوت. "
        "الانضمام إلى قنواتنا والإعلانات للخطة المجانية فقط.",
        "Join our channels to keep using the free plan\n\n"
        + missing_block
        + "You have tried the bot and completed your first use, "
        f"welcome. To continue on the free plan, join our channels "
        f"{names}, then tap I have joined.\n\n"
        "A paid plan means no need to join our channels and no "
        "in-bot ads. Joining our channels and ads apply to the "
        "free plan only.")


async def show_forced_join(update, context, missing, just_checked=False):
    lang = user_language(update.effective_user.id)
    await render(update, context,
                 forced_join_text(missing, lang, just_checked=just_checked),
                 reply_markup=forced_join_markup(missing),
                 fresh=update.callback_query is None)


def first_real_use_done(uid: int, context=None) -> bool:
    """True once the user has really used the bot: added a channel
    or group of their own, or scheduled a post (Khaled 2027-01-01:
    the join-our-channels gate comes after the first real use).

    The marker is persisted on first detection, so deleting the
    channel and posts afterwards cannot reset the gate. Staff
    access to someone else's channel is not the user's own use."""
    if context is not None and context.user_data.get("_first_use_done"):
        return True
    doc = _tap_get("users", uid) or {}
    if doc.get("first_use_at"):
        if context is not None:
            context.user_data["_first_use_done"] = True
        return True
    used = any(str(ch.get("added_by")) == str(uid)
               for ch in _tap_list("channels")) or any(
        str(p.get("created_by")) == str(uid)
        for p in _tap_list("posts"))
    if used:
        doc = dict(doc)
        doc.setdefault("id", str(uid))
        doc.setdefault("user_id", uid)
        doc["first_use_at"] = core.iso(datetime.now(timezone.utc))
        store.put("users", str(uid), doc)
        if context is not None:
            context.user_data["_first_use_done"] = True
            cached = context.user_data.get("_tracked_user")
            if isinstance(cached, dict) and \
                    cached.get("user_id") == uid:
                cached["first_use_at"] = doc["first_use_at"]
    return used


async def ensure_access(update, context) -> bool:
    """Free-plan join-our-channels gate; paid/owner/admin exempt.

    Deferred until after the first real use (adding a channel or
    group, or scheduling a post): before that a free user browses,
    adds and schedules once with no gate. A membership verified in
    this session (same 12h window the stored forced_verified_at
    already allowed) skips the checks on internal navigation."""
    if context.user_data.get("_forced_ok_until", 0) > time.monotonic():
        return True
    uid = update.effective_user.id
    if not core.needs_forced_join(user_plan(uid)):
        return True
    doc = _tap_get("users", uid) or {}
    verified = core.parse_iso(doc.get("forced_verified_at"))
    if verified and datetime.now(timezone.utc) - verified < \
            timedelta(hours=12):
        context.user_data["_forced_ok_until"] = \
            time.monotonic() + 12 * 3600
        return True
    if not first_real_use_done(uid, context):
        return True
    missing = await missing_forced_channels(context, uid)
    if not missing:
        return True
    await show_forced_join(update, context, missing)
    return False


async def anti_spam_ok(update, context, limit_multiplier=1) -> bool:
    """Fair-use rate limit; owner/admin unlimited."""
    uid = update.effective_user.id
    if is_unlimited(uid):
        return True
    limit = core.fair_limit(user_plan(uid), "actions_per_minute") * limit_multiplier * owner_controls()["fair_multiplier"]
    if RATE_LIMITER.allow(uid, limit):
        return True
    wait = RATE_LIMITER.retry_after_seconds(uid)
    await render(update, context,
        f"هدّي شوي: بلغت سعة الاستخدام العادل لخطتك "
        f"({limit} إجراء بالدقيقة). حاول بعد {wait} ثانية.\n"
        "الخطط المدفوعة حدودها أعلى.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("الاشتراك والترقية",
                                  callback_data="plans")],
            [InlineKeyboardButton("الرجوع", callback_data="home")]]),
        fresh=update.callback_query is None)
    return False


async def schedule_rate_ok(update, context, adding: int = 1) -> bool:
    """Cap posts created per hour per plan (anti-spam fair use)."""
    uid = update.effective_user.id
    if is_unlimited(uid):
        return True
    limit = core.fair_limit(user_plan(uid), "schedules_per_hour")
    cutoff = datetime.now(timezone.utc) - timedelta(hours=1)
    recent = sum(1 for p in store.list("posts")
                 if p.get("created_by") == uid
                 and (core.parse_iso(p.get("created_at")) or cutoff) > cutoff)
    if recent + adding <= limit:
        return True
    await render(update, context,
        f"بلغت سعة إنشاء المنشورات لخطتك ({limit} منشور بالساعة). "
        "انتظر شوي أو رقّ خطتك من زر الاشتراك.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("الاشتراك والترقية",
                                  callback_data="plans")],
            [InlineKeyboardButton("الرجوع", callback_data="home")]]))
    return False


async def show_welcome(update, context):
    """One-time first-entry intro, shown before the forced-join gate.

    Telegram has no centred panel, so the intro is a short, spaced
    message in the middle of the chat: title, one benefit line and
    three steps. It is marked seen as soon as it is shown, so later
    /start taps go straight to the gate/home. Tapping Start now runs
    the normal callback path, which applies banned/forced-join and
    permission checks before any publishing screen.
    """
    uid = update.effective_user.id
    lang = user_language(uid)
    doc = store.get("users", str(uid)) or {"id": str(uid), "user_id": uid}
    doc["welcomed"] = True
    store.put("users", str(uid), doc)
    cached = context.user_data.get("_tracked_user")
    if isinstance(cached, dict) and cached.get("user_id") == uid:
        cached["welcomed"] = True
    text = tr(lang,
        "أهلًا بك في بوت أتمتة القنوات\n\n"
        "جهّز منشوراتك مرة وحدة، والبوت ينشرها في قناتك "
        "في الوقت اللي تختاره.\n\n"
        "الجدولة: تجهّز المنشور الآن، ويُنشر في الوقت الذي "
        "تختاره دون حضورك. والأتمتة: أعمال متكررة تتم وحدها "
        "بقواعد تضعها مرة واحدة، مثل صورة كل يوم أو حذف "
        "الروابط المخالفة.\n\n"
        "كيف تبدأ؟\n\n"
        "1. أضف البوت أدمن في قناتك بصلاحية نشر.\n\n"
        "2. ارفع نصًا أو صورة أو مقطعًا.\n\n"
        "3. اختر وقت النشر، والبوت يتكفل بالباقي.\n\n"
        "أو اكتب للبوت وش تبي مباشرة، وهو ينفذه لك بعد معاينة "
        "وتأكيد. وكل المزايا في /features.\n\n"
        "والبوت نشر وحماية معًا: حماية مجموعة النقاش من الروابط "
        "والإعلانات والكلمات الممنوعة من /protection، وكل حماية "
        "اختيارية ومطفأة حتى تفعّلها.\n\n"
        "شرح كامل بالأمثلة وتحديثات البوت في قناة الشرح والتحديثات.",
        "Welcome to the Channel Automation Bot\n\n"
        "Prepare your posts once, and the bot publishes them to "
        "your channel at the time you choose.\n\n"
        "Scheduling: prepare a post now and it is published at "
        "the time you choose, without you being there. Automation: "
        "repeated work happens by itself under rules you set once, "
        "such as one photo a day or removing violating links.\n\n"
        "How to start\n\n"
        "1. Add the bot as a channel admin with posting permission.\n\n"
        "2. Upload text, a photo, or a video.\n\n"
        "3. Choose a publish time, and the bot handles the rest.\n\n"
        "Or just write what you want and the bot does it after "
        "your preview and confirmation. All features: /features.\n\n"
        "Publishing and protection together: discussion "
        "protection from links, ads, and banned words in "
        "/protection, all optional and off until you enable it.\n\n"
        "Full guide with examples and bot updates in the "
        "guide and updates channel.")
    rows = [[InlineKeyboardButton("ابدأ الآن",
                                  callback_data="welcome_start")],
            [InlineKeyboardButton("شرح الاستخدام",
                                  callback_data="help_guide")]]
    if GUIDE_CHANNEL:
        rows.append([InlineKeyboardButton(
            tr(lang, "قناة الشرح والتحديثات",
               "Guide and updates channel"),
            url=f"https://t.me/{GUIDE_CHANNEL}")])
    await render(update, context, text,
        reply_markup=InlineKeyboardMarkup(rows),
        fresh=update.callback_query is None)

# ---------------------------------------------------------------- owner
_OWNER_SNAPSHOT: dict = {"at": 0.0, "data": None, "store_id": None}
_OWNER_SNAPSHOT_TTL = 15.0
_OWNER_COLLECTIONS = ("users", "subscriptions", "payments", "channels",
                      "posts", "logs", "discount_codes", "ai_usage",
                      "ad_deals", "setup_requests", "support_tickets",
                      "templates", "media")


def invalidate_owner_snapshot() -> None:
    _OWNER_SNAPSHOT["at"] = 0.0
    _OWNER_SNAPSHOT["data"] = None
    _OWNER_SNAPSHOT["store_id"] = None


async def _store_list(name: str) -> list[dict]:
    alist = getattr(store, "alist", None)
    if alist is not None:
        return await alist(name)
    return await asyncio.to_thread(store.list, name)


async def _store_put(name: str, doc_id: str, doc: dict):
    aput = getattr(store, "aput", None)
    if aput is not None:
        return await aput(name, doc_id, doc)
    return await asyncio.to_thread(store.put, name, doc_id, doc)


def _build_owner_snapshot(collections: dict) -> dict:
    collections = {name: [d for d in (docs or [])
                           if isinstance(d, dict)]
                   for name, docs in (collections or {}).items()}
    for name in _OWNER_COLLECTIONS:
        collections.setdefault(name, [])
    return {
        "collections": collections,
        "dashboard": core.owner_dashboard(
            collections["users"], collections["subscriptions"],
            collections["payments"], collections["channels"],
            collections["posts"], collections["logs"]),
        "users": core.owner_users(
            collections["users"], collections["subscriptions"],
            collections["channels"], collections["posts"]),
    }


async def owner_snapshot(force: bool = False) -> dict:
    """One parallel, briefly cached read set for every owner screen.

    Owner screens used to call store.list() for the same collections
    several times in one tap, synchronously on the event loop, which
    made buttons feel stuck on Firestore. Collections are now fetched
    in parallel through the async store API and the computed snapshot
    is reused for a few seconds; owner mutations invalidate it.
    """
    import time as _time
    now = _time.monotonic()
    cached = _OWNER_SNAPSHOT["data"]
    if _OWNER_SNAPSHOT.get("store_id") != id(store):
        cached = None
    if cached is not None and not force and \
            now - _OWNER_SNAPSHOT["at"] < _OWNER_SNAPSHOT_TTL:
        return cached
    async def load(name):
        alist = getattr(store, "alist", None)
        if alist is not None:
            return await alist(name)
        return await asyncio.to_thread(store.list, name)
    values = await asyncio.gather(
        *(load(name) for name in _OWNER_COLLECTIONS))
    data = _build_owner_snapshot(dict(zip(_OWNER_COLLECTIONS, values)))
    _OWNER_SNAPSHOT["at"] = _time.monotonic()
    _OWNER_SNAPSHOT["data"] = data
    _OWNER_SNAPSHOT["store_id"] = id(store)
    return data


def owner_dashboard_data() -> dict:
    cached = _OWNER_SNAPSHOT["data"]
    if cached is not None and _OWNER_SNAPSHOT.get("store_id") == id(store):
        return cached["dashboard"]
    return core.owner_dashboard(
        store.list("users"), store.list("subscriptions"),
        store.list("payments"), store.list("channels"),
        store.list("posts"), store.list("logs"))


def owner_users_data() -> list[dict]:
    cached = _OWNER_SNAPSHOT["data"]
    if cached is not None and _OWNER_SNAPSHOT.get("store_id") == id(store):
        return cached["users"]
    return core.owner_users(
        store.list("users"), store.list("subscriptions"),
        store.list("channels"), store.list("posts"))


def _fmt_date(value) -> str:
    dt = core.parse_iso(value)
    return dt.astimezone(core.tz(TZ_NAME)).strftime("%Y-%m-%d") if dt else "-"


def _user_label(u: dict) -> str:
    name = core.strip_emojis(u.get("first_name") or "") or "بدون اسم"
    handle = f" @{u['username']}" if u.get("username") else ""
    return f"{name}{handle}"


async def show_owner_dashboard(update, context):
    if user_role(update.effective_user.id) != "owner":
        return await deny(update, context)
    snap = await owner_snapshot()
    d = snap["dashboard"]
    by_plan = d["by_plan"]
    pct = d["plan_percentages"]
    lines = [
        "لوحة المالك", "",
        f"المستخدمون: {d['total_users']}",
        f"جدد آخر 7 أيام: {d['new_users_7d']} | "
        f"آخر 30 يوم: {d['new_users_30d']}",
        f"نشطون اليوم: {d['active_today']} | "
        f"آخر 7 أيام: {d['active_7d']} | آخر 30 يوم: {d['active_30d']}",
        "",
        f"اشتراكات مدفوعة فعالة: {d['active_paid']} "
        f"(نسبة التحويل: {d['conversion_rate']}%)",
        f"- مجانية: {by_plan['free']} ({pct['free']}%)",
        f"- أساسية: {by_plan['basic']} ({pct['basic']}%)",
        f"- احترافية: {by_plan['pro']} ({pct['pro']}%)",
        f"- فرق: {by_plan['teams']} ({pct['teams']}%)",
        f"- وكالات: {by_plan['agency']} ({pct['agency']}%)",
        f"تنتهي خلال 7 أيام: {d['expiring_7d']}",
        "",
        f"الإيرادات بالنجوم: {d['revenue_stars_total']} إجمالي، "
        f"{d['revenue_stars_30d']} آخر 30 يوم "
        f"({d['payments_count']} عملية دفع)",
        "",
        f"القنوات المدارة: {d['channels']} "
        f"(متوسط {d['avg_channels_per_user']} لكل مستخدم)",
        f"المنشورات: مجدول {d['posts']['pending']}، "
        f"منشور {d['posts']['published']}، فاشل {d['posts']['failed']}",
        f"سجل النشر: ناجح {d['published_logs']}، "
        f"فاشل {d['failed_logs']}",
    ]
    recent = snap["users"][:5]
    if recent:
        lines += ["", "أحدث نشاط:"]
        for u in recent:
            lines.append(
                f"- {_user_label(u)} | "
                f"{core.PLANS[u['plan']]['name']} | "
                f"آخر نشاط {_fmt_date(u['last_seen'])}")
    rows = [[InlineKeyboardButton(t, callback_data=f"owner_group:{k}")]
            for k, t in OWNER_GROUPS]
    rows.append([InlineKeyboardButton("تحديث",
                                      callback_data="owner_dash")])
    rows.append([InlineKeyboardButton("الرجوع",
                                      callback_data="settings")])
    await render(update, context, "\n".join(lines),
                 reply_markup=InlineKeyboardMarkup(rows))


async def cmd_owner(update, context):
    """Hidden /owner command: owner only, not in the command menu."""
    track_user(update, context)
    if user_role(update.effective_user.id) != "owner":
        return await deny(update, context)
    await show_owner_dashboard(update, context)


async def show_owner_users(update, context, page: int = 0):
    if user_role(update.effective_user.id) != "owner":
        return await deny(update, context)
    users = (await owner_snapshot())["users"]
    per_page = 10
    pages = max(1, (len(users) + per_page - 1) // per_page)
    page = min(max(0, page), pages - 1)
    lines = [f"المستخدمون ({len(users)}) - صفحة {page + 1} من {pages}",
             "مرتبون حسب الأحدث نشاطًا.", ""]
    chunk = users[page * per_page:(page + 1) * per_page]
    if not chunk:
        lines.append("لا يوجد مستخدمون بعد.")
    for u in chunk:
        plan = core.PLANS[u["plan"]]["name"]
        expiry = (f" حتى {_fmt_date(u['expires_at'])}"
                  if u["plan"] != "free" and u["expires_at"] else "")
        lines += [
            _user_label(u),
            f"المعرف: {u['id']} | الخطة: {plan}{expiry}",
            f"القنوات: {u['channels_count']} | مجدول: "
            f"{u['posts_pending']} | منشور: {u['posts_published']}",
            f"التسجيل: {_fmt_date(u['first_seen'])} | "
            f"آخر نشاط: {_fmt_date(u['last_seen'])}",
            "",
        ]
    rows = [[InlineKeyboardButton("بحث عن مستخدم",
                                  callback_data="owner_search")]]
    for u in chunk:
        label = core.strip_emojis(
            f"{_user_label(u)} ({u['id']})")[:40] or str(u["id"])
        rows.append([InlineKeyboardButton(
            label, callback_data=f"owner_user:{u['id']}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(
            "السابق", callback_data=f"owner_users:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(
            "التالي", callback_data=f"owner_users:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton("الرجوع",
                                      callback_data="owner_dash")])
    await render(update, context, "\n".join(lines).rstrip(),
                 reply_markup=InlineKeyboardMarkup(rows))


async def show_owner_plans(update, context):
    if user_role(update.effective_user.id) != "owner":
        return await deny(update, context)
    snap = await owner_snapshot()
    d = snap["dashboard"]
    lines = ["الخطط والاشتراكات", "",
             f"إجمالي المستخدمين: {d['total_users']}",
             f"مدفوع فعال: {d['active_paid']} "
             f"(نسبة التحويل: {d['conversion_rate']}%)", ""]
    for key in ("free", "basic", "pro", "teams", "agency"):
        lines.append(f"- {core.PLANS[key]['name']}: "
                     f"{d['by_plan'][key]} "
                     f"({d['plan_percentages'][key]}%)")
    lists = core.subscription_expiry_lists(
        snap["collections"]["subscriptions"], snap["users"])
    lines += ["", f"تنتهي خلال 7 أيام: {len(lists['expiring'])}"]
    for u in lists["expiring"][:10]:
        lines.append(f"- {_user_label(u)} | "
                     f"{core.PLANS[u['plan']]['name']} | "
                     f"تنتهي {_fmt_date(u['expires_at'])}")
    lines += ["", f"انتهت مؤخرًا (آخر 30 يوم): {len(lists['expired'])}"]
    for u in lists["expired"][:10]:
        lines.append(f"- {_user_label(u)} | "
                     f"{core.PLANS[u['plan']]['name']} | "
                     f"انتهت {_fmt_date(u['expires_at'])}")
    await render(update, context, "\n".join(lines),
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("إحصائيات المستخدمين",
                                  callback_data="owner_users:0"),
             InlineKeyboardButton("تحديث", callback_data="owner_plans")],
            [InlineKeyboardButton("الرجوع",
                                  callback_data="owner_dash")]]))


async def export_owner_stats(update, context):
    if user_role(update.effective_user.id) != "owner":
        return await deny(update, context)
    snap = await owner_snapshot()
    csv_text = core.stats_export_csv(
        snap["dashboard"], snap["collections"]["payments"],
        snap["users"], snap["collections"]["discount_codes"])
    await context.bot.send_document(
        update.effective_chat.id,
        document=io.BytesIO(csv_text.encode("utf-8-sig")),
        filename=f"automation-stats-{datetime.now():%Y%m%d-%H%M}.csv",
        caption="إحصائيات المالك: ملخص المستخدمين والخطط والنشاط "
                "والإيرادات والمستخدمين والمدفوعات وأكواد الإحالة والعمولات.")
    await render(update, context, "صدّرت الإحصائيات في الملف اللي فوق.",
                 reply_markup=back_markup("owner_dash"), fresh=True)



def _is_owner(update) -> bool:
    return user_role(update.effective_user.id) == "owner"


def _owner_row(uid: int) -> dict | None:
    for row in owner_users_data():
        if row["id"] == uid:
            return row
    return None


async def show_owner_user_card(update, context, uid: int,
                               notice: str = ""):
    if not _is_owner(update):
        return await deny(update, context)
    u = _owner_row(uid)
    if u is None:
        await render(update, context, "المستخدم غير موجود.",
                     reply_markup=back_markup("owner_users:0"))
        return
    plan = core.PLANS[u["plan"]]["name"]
    expiry = (f" حتى {_fmt_date(u['expires_at'])}"
              if u["plan"] != "free" and u["expires_at"] else "")
    lines = []
    if notice:
        lines += [notice, ""]
    snap = await owner_snapshot()
    cols = snap["collections"]
    mine = [c for c in cols["channels"]
            if core.safe_int(c.get("added_by")) == uid]
    chans = [c for c in mine if not is_group_doc(c)]
    groups = [c for c in mine if is_group_doc(c)]

    def names(docs):
        out = []
        for c in docs[:10]:
            title = core.strip_emojis(
                str(c.get("title") or "بدون اسم")) or "بدون اسم"
            handle = f" @{c['username']}" if c.get("username") else ""
            out.append(f"- {title}{handle}")
        if len(docs) > 10:
            out.append(f"و{len(docs) - 10} أخرى")
        return out or ["- لا يوجد"]

    templates = sum(1 for t in cols.get("templates") or []
                    if core.safe_int(t.get("added_by")) == uid)
    media = sum(1 for m in cols.get("media") or []
                if core.safe_int(m.get("added_by")) == uid)
    pays = sorted(
        (p for p in cols["payments"]
         if core.safe_int(p.get("user_id")) == uid
         and not core.safe_bool(p.get("manual"))),
        key=lambda p: str(p.get("paid_at") or ""), reverse=True)
    paid_total = sum(core.safe_int(p.get("stars")) for p in pays)
    first = core.parse_iso(u.get("first_seen"))
    days = (max(0, (datetime.now(timezone.utc) - first).days)
            if first else None)
    used_ai = ai_credits_used_month(uid)
    left_ai = ai_credits_remaining(uid)
    cap_ai = ai_assistant.MONTHLY_CREDIT_LIMITS.get(u["plan"], 10)
    lines += [
        "بطاقة مستخدم", "",
        _user_label(u),
        f"المعرف: {u['id']}",
        f"الخطة: {plan}{expiry}",
        f"الحالة: {'محظور' if u.get('banned') else 'نشط'}",
        "",
        f"قنواته ({len(chans)}):",
        *names(chans),
        f"مجموعاته ({len(groups)}):",
        *names(groups),
        "",
        f"مجدول قادم: {u['posts_pending']} | "
        f"منشور: {u['posts_published']} | "
        f"قوالب: {templates} | وسائط: {media}",
        "طلبات ذكية هذا الشهر: "
        + (f"مستعمل {used_ai} | متوفر بدون حد"
           if left_ai is None else
           f"مستعمل {used_ai} من {cap_ai} | متوفر {left_ai}"),
        "الباقات الإضافية:",
        *("- " + line for line in addon_balance_lines(uid)),
        "",
        f"مدفوعاته: {len(pays)} عملية | مجموعها {paid_total} نجمة",
    ]
    for pay in pays[:3]:
        plan_name = core.PLANS.get(
            str(pay.get("plan") or ""), {}).get(
                "name", pay.get("addon") or "-")
        lines.append(f"- {_fmt_date(pay.get('paid_at'))} | "
                     f"{plan_name} | {pay.get('stars') or 0} نجمة")
    lines += [
        "",
        f"يستخدم البوت منذ: {_fmt_date(u['first_seen'])}"
        + (f" ({days} يوم)" if days is not None else ""),
        f"آخر نشاط: {_fmt_date(u['last_seen'])}",
    ]
    rows = []
    if uid in OWNER_IDS:
        lines += ["", "هذا حساب المالك، كل الميزات بدون حدود."]
    else:
        rows.append([InlineKeyboardButton(
            "منح أو تمديد اشتراك", callback_data=f"owner_grant:{uid}")])
        if u["plan"] != "free":
            rows.append([InlineKeyboardButton(
                "إلغاء الاشتراك",
                callback_data=f"owner_cancel_sub:{uid}")])
        rows.append([InlineKeyboardButton(
            "تعليق مؤقت بمدة",
            callback_data=f"ownc:suspend:{uid}")])
        if u.get("banned"):
            rows.append([InlineKeyboardButton(
                "إلغاء الحظر", callback_data=f"owner_unban:{uid}")])
        else:
            rows.append([InlineKeyboardButton(
                "حظر المستخدم", callback_data=f"owner_ban:{uid}")])
    rows.append([InlineKeyboardButton("الرجوع",
                                      callback_data="owner_users:0")])
    await render(update, context, "\n".join(lines),
                 reply_markup=InlineKeyboardMarkup(rows))


async def show_owner_search(update, context):
    if not _is_owner(update):
        return await deny(update, context)
    context.user_data["state"] = "owner_search"
    await render(update, context,
                 "اكتب اسم المستخدم أو @username أو رقمه للبحث.",
                 reply_markup=back_markup("owner_users:0"))


async def owner_search_received(update, context, query: str):
    if not _is_owner(update):
        return await deny(update, context)
    context.user_data.pop("state", None)
    results = core.search_owner_users(owner_users_data(), query)[:10]
    if not results:
        await render(update, context,
                     f"ما لقيت مستخدم يطابق: {query}",
                     reply_markup=InlineKeyboardMarkup([
                         [InlineKeyboardButton(
                             "بحث عن مستخدم",
                             callback_data="owner_search")],
                         [InlineKeyboardButton(
                             "الرجوع", callback_data="owner_users:0")]]),
                     fresh=True)
        return
    rows = [[InlineKeyboardButton(
        core.strip_emojis(f"{_user_label(u)} ({u['id']})")[:40]
        or str(u["id"]), callback_data=f"owner_user:{u['id']}")]
        for u in results]
    rows.append([InlineKeyboardButton("الرجوع",
                                      callback_data="owner_users:0")])
    await render(update, context,
                 f"نتائج البحث عن: {query} ({len(results)})",
                 reply_markup=InlineKeyboardMarkup(rows), fresh=True)


async def show_owner_grant(update, context, uid: int):
    if not _is_owner(update):
        return await deny(update, context)
    rows = [[InlineKeyboardButton(
        core.PLANS[key]["name"],
        callback_data=f"owner_grant_plan:{uid}:{key}")]
        for key in ("basic", "pro", "teams", "agency")]
    rows.append([InlineKeyboardButton("الرجوع",
                                      callback_data=f"owner_user:{uid}")])
    await render(update, context, "اختر الخطة اللي تمنحها أو تمددها:",
                 reply_markup=InlineKeyboardMarkup(rows))


async def show_owner_grant_days(update, context, uid: int, plan: str):
    if not _is_owner(update):
        return await deny(update, context)
    if plan not in ("basic", "pro", "teams", "agency"):
        return await show_owner_grant(update, context, uid)
    rows = [[InlineKeyboardButton(
        f"{days} يوم",
        callback_data=f"owner_grant_confirm:{uid}:{plan}:{days}")]
        for days in (7, 30, 90, 365)]
    rows.append([InlineKeyboardButton("الرجوع",
                                      callback_data=f"owner_grant:{uid}")])
    await render(update, context,
                 f"خطة {core.PLANS[plan]['name']}. اختر المدة:",
                 reply_markup=InlineKeyboardMarkup(rows))


async def confirm_owner_grant(update, context, uid: int, plan: str,
                              days: int):
    """First tap shows confirmation; the confirm callback executes."""
    if not _is_owner(update):
        return await deny(update, context)
    u = _owner_row(uid)
    if u is None or uid in OWNER_IDS:
        await render(update, context, "ما يمدي منح هذا المستخدم.",
                     reply_markup=back_markup("owner_users:0"))
        return
    await render(update, context,
                 f"تأكيد منح {_user_label(u)} خطة "
                 f"{core.PLANS[plan]['name']} لمدة {days} يوم؟\n"
                 "إذا عنده نفس الخطة فعالة، تتمدد من تاريخ انتهائها.",
                 reply_markup=InlineKeyboardMarkup([
                     [InlineKeyboardButton(
                         "تأكيد",
                         callback_data=(
                             f"owner_grant_do:{uid}:{plan}:{days}"))],
                     [InlineKeyboardButton(
                         "الرجوع",
                         callback_data=f"owner_grant:{uid}")]]))


async def do_owner_grant(update, context, uid: int, plan: str,
                         days: int):
    if not _is_owner(update):
        return await deny(update, context)
    if uid in OWNER_IDS:
        return await show_owner_user_card(update, context, uid)
    _owner_log("منح اشتراك", f"{uid} {plan} {days} يوم")
    sub = core.grant_subscription(subscription(uid), plan, days)
    sub["user_id"] = uid
    store.put("subscriptions", str(uid), sub)
    rec_id = core.new_id("manual_")
    store.put("payments", rec_id, {
        "id": rec_id, "user_id": uid, "plan": plan, "stars": 0,
        "manual": True, "type": "manual_grant", "days": days,
        "granted_by": update.effective_user.id,
        "paid_at": core.iso(datetime.now(timezone.utc))})
    await show_owner_user_card(
        update, context, uid,
        notice=f"منحت خطة {core.PLANS[plan]['name']} لمدة {days} يوم. "
               f"تنتهي {_fmt_date(sub['expires_at'])}.")


async def confirm_owner_cancel_sub(update, context, uid: int):
    if not _is_owner(update):
        return await deny(update, context)
    u = _owner_row(uid)
    name = _user_label(u) if u else str(uid)
    await render(update, context,
                 f"تأكيد إلغاء اشتراك {name} ورجوعه للمجانية فورًا؟",
                 reply_markup=InlineKeyboardMarkup([
                     [InlineKeyboardButton(
                         "تأكيد",
                         callback_data=f"owner_cancel_do:{uid}")],
                     [InlineKeyboardButton(
                         "الرجوع",
                         callback_data=f"owner_user:{uid}")]]))


async def do_owner_cancel_sub(update, context, uid: int):
    if not _is_owner(update):
        return await deny(update, context)
    old = subscription(uid) or {}
    sub = core.cancel_subscription()
    sub["user_id"] = uid
    store.put("subscriptions", str(uid), sub)
    rec_id = core.new_id("manual_")
    store.put("payments", rec_id, {
        "id": rec_id, "user_id": uid,
        "plan": old.get("plan") or "free", "stars": 0,
        "manual": True, "type": "manual_cancel",
        "granted_by": update.effective_user.id,
        "paid_at": core.iso(datetime.now(timezone.utc))})
    await show_owner_user_card(update, context, uid,
                               notice="ألغيت الاشتراك.")


async def confirm_owner_ban(update, context, uid: int, ban: bool):
    if not _is_owner(update):
        return await deny(update, context)
    u = _owner_row(uid)
    name = _user_label(u) if u else str(uid)
    action = "حظر" if ban else "إلغاء حظر"
    note = ("بيوقف استخدام البوت فورًا، وبياناته ما تنحذف."
            if ban else "بيرجع يقدر يستخدم البوت.")
    await render(update, context,
                 f"تأكيد {action} {name}؟\n{note}",
                 reply_markup=InlineKeyboardMarkup([
                     [InlineKeyboardButton(
                         "تأكيد",
                         callback_data=(
                             f"owner_{'ban' if ban else 'unban'}_do:{uid}"))],
                     [InlineKeyboardButton(
                         "الرجوع",
                         callback_data=f"owner_user:{uid}")]]))


async def do_owner_ban(update, context, uid: int, ban: bool):
    if not _is_owner(update):
        return await deny(update, context)
    if uid in OWNER_IDS:
        return await show_owner_user_card(
            update, context, uid, notice="المالك ما ينحظر.")
    doc = store.get("users", str(uid)) or {
        "id": str(uid), "user_id": uid, "username": "",
        "first_name": "", "settings": dict(DEFAULT_USER_SETTINGS)}
    _owner_log("حظر" if ban else "فك حظر", str(uid))
    doc["banned"] = ban
    doc["banned_at"] = core.iso(datetime.now(timezone.utc)) if ban else ""
    doc["banned_by"] = update.effective_user.id if ban else ""
    store.put("users", str(uid), doc)
    await show_owner_user_card(
        update, context, uid,
        notice="حظرت المستخدم." if ban else "ألغيت الحظر.")


def is_banned(user_id: int) -> bool:
    if user_id in OWNER_IDS:
        return False
    doc = _tap_get("users", user_id) or {}
    return core.safe_bool(doc.get("banned"))


async def show_banned(update, context):
    rows = []
    url = contact_url()
    if url:
        rows.append([InlineKeyboardButton("تواصل معنا", url=url)])
    await render(update, context,
                 "حسابك موقوف من استخدام البوت حاليًا. "
                 "إذا تشوف إن ذا خطأ، تواصل مع إدارة البوت.",
                 reply_markup=InlineKeyboardMarkup(rows) if rows else None,
                 fresh=update.callback_query is None)


async def show_owner_stats(update, context):
    if not _is_owner(update):
        return await deny(update, context)
    snap = await owner_snapshot()
    cols = snap["collections"]
    periods = core.period_stats(
        cols["users"], cols["payments"], cols["posts"], cols["logs"])
    lines = ["الإحصائيات التفصيلية", ""]
    for days, label in ((1, "آخر يوم"), (7, "آخر 7 أيام"),
                        (30, "آخر 30 يوم")):
        s = periods[days]
        lines += [f"{label}:",
                  f"- مستخدمون جدد: {s['new_users']}",
                  f"- إيرادات: {s['revenue_stars']} نجمة "
                  f"({s['payments']} عملية دفع)",
                  f"- منشورات أنشئت: {s['posts_created']} | "
                  f"نشرت: {s['posts_published']}", ""]
    lines.append("أكثر القنوات نشاطًا (حسب المنشور):")
    tops = [c for c in core.top_channels(
        cols["channels"], cols["posts"]) if c["published"]]
    if tops:
        for c in tops:
            title = core.strip_emojis(c["title"]) or "قناة"
            lines.append(f"- {title}: {c['published']} منشور")
    else:
        lines.append("- لا توجد منشورات منشورة بعد.")
    usage = store.list("ai_usage")
    now_local = core.now_tz(TZ_NAME)
    today = now_local.strftime("%Y-%m-%d")
    month = now_local.strftime("%Y-%m")
    day_docs = [d for d in usage if d.get("day") == today]
    month_docs = [d for d in usage if d.get("day") == month]
    lines += ["", "استهلاك الطلبات بالكلام:",
              f"- اليوم: {sum(int(d.get('count') or 0) for d in day_docs)} طلب"
              f" | {sum(int(d.get('credits') or 0) for d in day_docs)} رصيد",
              f"- هذا الشهر: {sum(int(d.get('count') or 0) for d in month_docs)} طلب"
              f" | {sum(int(d.get('credits') or 0) for d in month_docs)} رصيد",
              "- أكثر المستخدمين استهلاكًا هذا الشهر:"]
    top_ai = sorted(month_docs,
                    key=lambda d: core.safe_int(d.get("credits") or 0),
                    reverse=True)[:5]
    if top_ai:
        names = {str(u.get("id")): u for u in cols["users"]}
        for d in top_ai:
            user = names.get(str(d.get("user_id")), {})
            label = user.get("username") or user.get("first_name") \
                or d.get("user_id")
            lines.append(f"  {label}: {int(d.get('credits') or 0)} رصيد"
                         f" ({int(d.get('count') or 0)} طلب)")
    else:
        lines.append("  لا يوجد استهلاك بعد.")
    features = {}
    for d in month_docs:
        for name, count in (d.get("features") or {}).items():
            features[name] = features.get(name, 0) + int(count or 0)
    lines.append("- أكثر ميزات المساعد استخدامًا هذا الشهر: "
                 + (", ".join(f"{k} ({v})" for k, v in sorted(
                     features.items(), key=lambda x: -x[1])[:5])
                    or "لا يوجد بعد"))
    users = cols["users"]
    channel_owners = {c.get("added_by") for c in cols["channels"]}
    post_creators = {p.get("created_by") for p in cols["posts"]}
    no_channel = sum(1 for u in users
                     if core.safe_int(u.get("id") or 0) not in channel_owners)
    channel_no_posts = sum(
        1 for uid_ in channel_owners if uid_ not in post_creators)
    lines += ["", "تقرير الأسبوع ونقاط التوقف:",
              f"- مستخدمون جدد آخر 7 أيام: {periods[7]['new_users']}",
              f"- إجمالي المستخدمين: {len(users)}",
              f"- بلا قناة مضافة: {no_channel}",
              f"- عندهم قناة وبلا أي منشور: {channel_no_posts}"]
    lines += ["", "أكثر المستخدمين نشرًا:"]
    publishers = [u for u in core.top_publishers(snap["users"])
                  if u["posts_published"]]
    if publishers:
        for u in publishers:
            lines.append(f"- {_user_label(u)}: "
                         f"{u['posts_published']} منشور")
    else:
        lines.append("- لا يوجد نشر بعد.")
    await render(update, context, "\n".join(lines),
                 reply_markup=InlineKeyboardMarkup([
                     [InlineKeyboardButton("تحديث",
                                           callback_data="owner_stats")],
                     [InlineKeyboardButton("الرجوع",
                                           callback_data="owner_dash")]]))


async def show_owner_plan_stats(update, context):
    """Per-category statistics: free/basic/pro/teams/agency and
    all, every possible figure organised (Khaled 2027-01-01)."""
    if not _is_owner(update):
        return await deny(update, context)
    snap = await owner_snapshot()
    cols = snap["collections"]
    month = core.now_tz(TZ_NAME).strftime("%Y-%m")
    stats = core.plan_category_stats(
        snap["users"], cols["payments"], cols["ai_usage"], month,
        channels=cols["channels"], templates=cols.get("templates"),
        media=cols.get("media"),
        ai_caps=ai_assistant.MONTHLY_CREDIT_LIMITS)
    total_users = max(1, stats["all"]["users"])

    def block(title, c):
        pct = round(c["users"] * 100 / total_users, 1)
        return [
            f"{title}: {c['users']} مستخدم ({pct}%)",
            f"قنوات {c['channels']} | مجموعات {c['groups']} | "
            f"مجدول قادم {c['pending']} | منشور {c['published']}",
            f"طلبات ذكية هذا الشهر: مستعمل {c['ai_month']} | "
            f"باقي {c['ai_left']} | قوالب {c['templates']} | "
            f"وسائط {c['media']}",
            f"إيراد {c['revenue']} نجمة | قرب انتهاء "
            f"{c['expiring_7d']} | نشط اليوم {c['active_today']} | "
            f"جدد 7 أيام {c['new_7d']} | محظورون {c['banned']}",
            ""]

    lines = ["إحصائيات كل فئة", ""]
    for key in ("free", "basic", "pro", "teams", "agency"):
        lines += block(core.PLANS[key]["name"],
                       stats["categories"][key])
    lines += block("الكل", stats["all"])
    lines.append("باقي الطلبات من سعة خطط الفئة هذا الشهر، "
                 "والإيراد منسوب لخطة عملية الدفع.")
    await render(update, context, "\n".join(lines),
                 reply_markup=InlineKeyboardMarkup([
                     [InlineKeyboardButton(
                         "تحديث", callback_data="owner_plan_stats")],
                     [InlineKeyboardButton(
                         "إعلان موجه", callback_data="owner_broadcast")],
                     [InlineKeyboardButton(
                         "الرجوع", callback_data="owner_dash")]]))


async def show_owner_payments(update, context, page: int = 0):
    if not _is_owner(update):
        return await deny(update, context)
    payments = sorted((await owner_snapshot())["collections"]["payments"],
                      key=lambda p: p.get("paid_at") or "",
                      reverse=True)
    refunds = [p for p in payments if core.is_refund_payment(p)]
    per_page = 10
    pages = max(1, (len(payments) + per_page - 1) // per_page)
    page = min(max(0, page), pages - 1)
    lines = [f"المدفوعات ({len(payments)}) - صفحة {page + 1} من {pages}",
             f"استردادات مسجلة: {len(refunds)}"
             + ("" if refunds else " (لا توجد استردادات مسجلة)"), ""]
    chunk = payments[page * per_page:(page + 1) * per_page]
    if not chunk:
        lines.append("لا توجد عمليات دفع بعد.")
    for p in chunk:
        if p.get("manual"):
            kind = ("منح يدوي" if p.get("type") == "manual_grant"
                    else "إلغاء يدوي")
            amount = kind
        elif core.is_refund_payment(p):
            amount = f"استرداد {abs(int(p.get('stars') or 0))} نجمة"
        else:
            amount = f"{p.get('stars') or 0} نجمة"
        plan = core.PLANS.get(p.get("plan") or "free", {}).get(
            "name", p.get("plan") or "-")
        lines.append(f"- {_fmt_date(p.get('paid_at'))} | "
                     f"مستخدم {p.get('user_id')} | {plan} | {amount}")
    rows = []
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(
            "السابق", callback_data=f"owner_payments:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(
            "التالي", callback_data=f"owner_payments:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton("الرجوع",
                                      callback_data="owner_dash")])
    await render(update, context, "\n".join(lines),
                 reply_markup=InlineKeyboardMarkup(rows))


BROADCAST_AUDIENCES = (
    ("all", "كل المستخدمين"), ("free", "المجانيون"),
    ("paid", "المدفوعون"), ("basic", "الأساسية"),
    ("pro", "الاحترافية"), ("teams", "الفرق"),
    ("agency", "الوكالات"), ("user", "مستخدم معين"))


def _broadcast_recipients(context, audience):
    """Sorted recipient rows for an audience (Khaled 2027-01-01:
    فرز كل فئة). Sorted by plan (strongest first), then name,
    then id. A specific user is resolved by stored id and must
    exist, not be banned and not be an owner."""
    rows = owner_users_data()
    if audience == "user":
        uid = core.safe_int(context.user_data.get("owner_bc_user"))
        ids = [uid] if uid else []
    else:
        ids = core.broadcast_audience(rows, audience, OWNER_IDS)
    by_id = {}
    for r in rows:
        rid = core.safe_int(r.get("id"))
        if rid and rid not in by_id:
            by_id[rid] = r
    out = []
    for uid in ids:
        r = by_id.get(uid)
        if r is None or core.safe_bool(r.get("banned")) \
                or uid in OWNER_IDS:
            continue
        out.append(r)
    out.sort(key=lambda r: (
        -core.PLAN_RANK.get(str(r.get("plan") or "free"), 0),
        str(r.get("first_name") or "").lower(),
        core.safe_int(r.get("id"))))
    return out


def _broadcast_sorted_lines(recipients, limit=15):
    lines = []
    for r in recipients[:limit]:
        plan = core.PLANS.get(str(r.get("plan") or "free"),
                              core.PLANS["free"])["name"]
        lines.append(f"- {_user_label(r)} | {r.get('id')} | {plan}")
    if len(recipients) > limit:
        lines.append(f"و{len(recipients) - limit} آخرين")
    return "\n".join(lines) or "لا مستلمين في ذي الفئة."


async def show_owner_broadcast(update, context):
    if not _is_owner(update):
        return await deny(update, context)
    rows_data = (await owner_snapshot())["users"]
    rows = []
    for key, label in BROADCAST_AUDIENCES:
        if key == "user":
            rows.append([InlineKeyboardButton(
                "مستخدم معين", callback_data="owner_bc_aud:user")])
            continue
        count = len(core.broadcast_audience(rows_data, key, OWNER_IDS))
        rows.append([InlineKeyboardButton(
            f"{label} ({count})",
            callback_data=f"owner_bc_aud:{key}")])
    rows.append([InlineKeyboardButton(
        "سجل الإعلانات", callback_data="ownl:broadcasts:0")])
    rows.append([InlineKeyboardButton("الرجوع",
                                      callback_data="owner_dash")])
    await render(update, context,
                 "إعلان موجه\n\nاختر الفئة: المشتركون، المجانيون، "
                 "خطة بعينها، أو مستخدم معين بمعرفه. المالك "
                 "والمحظورون مستثنون تلقائيًا، والمستلمون يظهرون "
                 "مفرزين بالخطة والاسم قبل الإرسال.",
                 reply_markup=InlineKeyboardMarkup(rows))


async def owner_broadcast_audience_chosen(update, context, audience):
    if not _is_owner(update):
        return await deny(update, context)
    if audience not in dict(BROADCAST_AUDIENCES):
        return await show_owner_broadcast(update, context)
    context.user_data["owner_bc_audience"] = audience
    label = dict(BROADCAST_AUDIENCES)[audience]
    if audience == "user":
        context.user_data.pop("owner_bc_user", None)
        context.user_data["state"] = "owner_broadcast_user"
        await render(update, context,
                     "اكتب معرف المستخدم الرقمي أو يوزره "
                     "مثل @name.",
                     reply_markup=back_markup("owner_broadcast"))
        return
    context.user_data["state"] = "owner_broadcast_text"
    recipients = _broadcast_recipients(context, audience)
    await render(update, context,
                 f"الفئة: {label} ({len(recipients)} مستلم)\n"
                 "المستلمون مفرزون بالخطة والاسم:\n"
                 + _broadcast_sorted_lines(recipients)
                 + "\n\nاكتب نص الإعلان الآن.",
                 reply_markup=back_markup("owner_broadcast"))


async def owner_broadcast_user_received(update, context, text: str):
    if not _is_owner(update):
        return await deny(update, context)
    query = (text or "").strip().lstrip("@")
    rows = owner_users_data()
    match = None
    for r in rows:
        if query == str(r.get("id")) or (
                query and query.lower()
                == str(r.get("username") or "").lower()):
            match = r
            break
    if match is None:
        await render(update, context,
                     "ما لقيت مستخدمًا بذا المعرف أو اليوزر في "
                     "مستخدمي البوت. اكتبه من جديد، ما أرسلت شيئًا.",
                     reply_markup=back_markup("owner_broadcast"),
                     fresh=True)
        return
    uid = core.safe_int(match.get("id"))
    if uid in OWNER_IDS or core.safe_bool(match.get("banned")):
        await render(update, context,
                     "ذا المستخدم مالك أو محظور، ما يوصله الإعلان. "
                     "اختر غيره.",
                     reply_markup=back_markup("owner_broadcast"),
                     fresh=True)
        return
    context.user_data["owner_bc_user"] = uid
    context.user_data["state"] = "owner_broadcast_text"
    plan = core.PLANS.get(str(match.get("plan") or "free"),
                          core.PLANS["free"])["name"]
    await render(update, context,
                 f"المستلم: {_user_label(match)} | {uid} | {plan}\n"
                 "اكتب نص الإعلان الآن.",
                 reply_markup=back_markup("owner_broadcast"),
                 fresh=True)


async def owner_broadcast_text_received(update, context, text: str):
    if not _is_owner(update):
        return await deny(update, context)
    text = (text or "").strip()
    if len(text) > 4096:
        await render(update, context,
                     f"نص الرسالة {len(text)} حرف، وحد تلجرام "
                     "4096 حرف. قصّره واكتبه من جديد، ما أرسلت شيئًا.",
                     reply_markup=back_markup("owner_broadcast"),
                     fresh=True)
        return
    if not text:
        await render(update, context, "اكتب نص الرسالة أول.",
                     reply_markup=back_markup("owner_broadcast"),
                     fresh=True)
        return
    audience = context.user_data.get("owner_bc_audience", "all")
    context.user_data["owner_bc_text"] = text
    context.user_data.pop("state", None)
    recipients = _broadcast_recipients(context, audience)
    label = dict(BROADCAST_AUDIENCES).get(audience, audience)
    await render(update, context,
                 f"معاينة الإعلان\n\n{text}\n\n"
                 f"الفئة: {label} | المستلمون: {len(recipients)}\n"
                 + _broadcast_sorted_lines(recipients, limit=10),
                 reply_markup=InlineKeyboardMarkup([
                     [InlineKeyboardButton(
                         "إرسال الآن", callback_data="owner_bc_send")],
                     [InlineKeyboardButton(
                         "إلغاء", callback_data="owner_broadcast")]]),
                 fresh=True)


_BROADCAST_LOCK = asyncio.Lock()


async def do_owner_broadcast(update, context):
    if not _is_owner(update):
        return await deny(update, context)
    # One broadcast at a time: a parallel second send (double tap
    # or a second prepared ad) never goes out while one is running.
    if _BROADCAST_LOCK.locked():
        await render(update, context,
                     "في إعلان يُرسل الحين، انتظر يخلص ثم أرسل "
                     "التالي. ما أرسلت ذا.",
                     reply_markup=back_markup("owner_broadcast"))
        return
    async with _BROADCAST_LOCK:
        await _do_owner_broadcast_locked(update, context)


async def _do_owner_broadcast_locked(update, context):
    text = context.user_data.pop("owner_bc_text", "") or ""
    audience = context.user_data.pop("owner_bc_audience", "all")
    if not text or len(text) > 4096:
        return await show_owner_broadcast(update, context)
    recipients = [core.safe_int(r.get("id"))
                  for r in _broadcast_recipients(context, audience)]
    context.user_data.pop("owner_bc_user", None)
    sent = failed = 0
    for uid in recipients:
        await send_pace(uid)
        try:
            await context.bot.send_message(uid, text)
            sent += 1
        except RetryAfter as exc:
            await asyncio.sleep(float(exc.retry_after) + 1)
            try:
                await context.bot.send_message(uid, text)
                sent += 1
            except TelegramError:
                failed += 1
        except TelegramError:
            failed += 1
    _arc = store.get("settings", "broadcast_archive") or {
        "id": "broadcast_archive", "entries": []}
    _arc["entries"] = (list(_arc.get("entries") or [])[-49:] + [{
        "at": core.iso(datetime.now(timezone.utc)),
        "audience": audience, "text": text[:500],
        "sent": sent, "failed": failed,
        "recipients": [int(r) for r in recipients][:500]}])
    store.put("settings", "broadcast_archive", _arc)
    _owner_log("بث جماعي", f"{audience} نجح {sent} فشل {failed}")
    await render(update, context,
                 f"اكتمل الإرسال الجماعي.\nنجح: {sent} | فشل: {failed}\n"
                 "الفشل غالبًا لأن المستخدم حظر البوت أو ما بدأه.",
                 reply_markup=back_markup("owner_dash"))


OWNER_ALERT_TOGGLES = (
    ("owner_alerts", "تنبيهات المالك العامة"),
    ("owner_notify_new_user", "تنبيه مستخدم جديد"),
    ("owner_notify_payment", "تنبيه شراء أو تجديد اشتراك"),
    ("owner_notify_referral", "تنبيه عملية إحالة وعمولة"))


async def show_owner_alerts(update, context):
    if not _is_owner(update):
        return await deny(update, context)
    settings = get_user_settings(update.effective_user.id)
    rows = []
    for key, label in OWNER_ALERT_TOGGLES:
        state = "مفعّل" if settings.get(key, True) else "معطّل"
        rows.append([InlineKeyboardButton(
            f"{label}: {state}",
            callback_data=f"owner_alert_toggle:{key}")])
    rows.append([InlineKeyboardButton("الرجوع",
                                      callback_data="owner_dash")])
    await render(update, context,
                 "التنبيهات\n\nتنبيه فوري عند تسجيل مستخدم جديد "
                 "وعند شراء أو تجديد اشتراك وعملية إحالة جديدة.",
                 reply_markup=InlineKeyboardMarkup(rows))


async def toggle_owner_alert(update, context, key: str):
    if not _is_owner(update):
        return await deny(update, context)
    if key not in dict(OWNER_ALERT_TOGGLES):
        return await show_owner_alerts(update, context)
    uid = update.effective_user.id
    doc = store.get("users", str(uid)) or {
        "id": str(uid), "user_id": uid,
        "settings": dict(DEFAULT_USER_SETTINGS)}
    settings = {**DEFAULT_USER_SETTINGS, **(doc.get("settings") or {})}
    settings[key] = not settings.get(key, True)
    doc["settings"] = settings
    store.put("users", str(uid), doc)
    await show_owner_alerts(update, context)


async def notify_owners(bot, text: str, kind: str,
                        exclude_uid: int | None = None):
    """Instant owner alert, respecting the owner's alert settings."""
    for uid in OWNER_IDS:
        if uid == exclude_uid:
            continue
        settings = get_user_settings(uid)
        if not settings.get("owner_alerts", True):
            continue
        if kind and not settings.get(kind, True):
            continue
        await send_pace(uid)
        try:
            await bot.send_message(uid, text)
        except RetryAfter as exc:
            await asyncio.sleep(float(exc.retry_after) + 1)
            try:
                await bot.send_message(uid, text)
            except TelegramError:
                pass
        except TelegramError:
            pass


async def track_and_notify(update, context=None):
    """Track the user; alert owners once for a brand-new user only.

    Old user documents have no owner_notified_new flag and are treated
    as already notified, so restarts never re-alert for old users.
    """
    doc, _is_new = track_user(update, context)
    uid = update.effective_user.id
    if doc.get("owner_notified_new") is False and uid not in OWNER_IDS:
        doc["owner_notified_new"] = True
        store.put("users", str(uid), doc)
        agg = store.get("settings", "new_user_agg") or {
            "id": "new_user_agg", "hour": "", "count": 0,
            "pending": 0, "last_summary": ""}
        hour = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H")
        if agg.get("hour") != hour:
            agg.update({"hour": hour, "count": 0})
        agg["count"] = core.safe_int(agg.get("count") or 0) + 1
        if agg["count"] > 5:
            agg["pending"] = core.safe_int(agg.get("pending") or 0) + 1
            last = core.parse_iso(agg.get("last_summary"))
            store.put("settings", "new_user_agg", agg)
            if last and datetime.now(timezone.utc) - last \
                    < timedelta(hours=1):
                return doc, _is_new
            pending = agg["pending"]
            agg["pending"] = 0
            agg["last_summary"] = core.iso(
                datetime.now(timezone.utc))
            store.put("settings", "new_user_agg", agg)
            if context is not None and getattr(context, "bot", None):
                await notify_owners(
                    context.bot,
                    f"مستخدمون جدد: {pending} مستخدم جديد "
                    "إضافي في الساعة الأخيرة (تجميع).",
                    "owner_notify_new_user", exclude_uid=uid)
            return doc, _is_new
        store.put("settings", "new_user_agg", agg)
        if context is not None and getattr(context, "bot", None):
            handle = (f" @{doc['username']}"
                      if doc.get("username") else "")
            await notify_owners(
                context.bot,
                f"مستخدم جديد في البوت: "
                f"{doc.get('first_name') or 'بدون اسم'}{handle}\n"
                f"المعرف: {uid}",
                "owner_notify_new_user", exclude_uid=uid)
    return doc, _is_new


async def show_owner_export_menu(update, context):
    if not _is_owner(update):
        return await deny(update, context)
    await render(update, context, "تصدير البيانات",
                 reply_markup=InlineKeyboardMarkup([
                     [InlineKeyboardButton(
                         "تصدير الإحصائيات الكاملة",
                         callback_data="owner_export")],
                     [InlineKeyboardButton(
                         "تصدير المستخدمين",
                         callback_data="owner_export_users")],
                     [InlineKeyboardButton(
                         "الرجوع", callback_data="owner_dash")]]))


async def export_owner_users(update, context):
    if not _is_owner(update):
        return await deny(update, context)
    csv_text = core.users_export_csv((await owner_snapshot())["users"])
    await context.bot.send_document(
        update.effective_chat.id,
        document=io.BytesIO(csv_text.encode("utf-8-sig")),
        filename=f"automation-users-{datetime.now():%Y%m%d-%H%M}.csv",
        caption="بيانات مستخدمي البوت: الخطة والقنوات والنشاط والحظر.")
    await render(update, context, "صدّرت المستخدمين في الملف اللي فوق.",
                 reply_markup=back_markup("owner_export_menu"),
                 fresh=True)



# ---------------------------------------------------------- discount codes
DISCOUNT_ERRORS = {
    "not_found": "الكود غير صالح لهذا الشراء.",
    "inactive": "الكود غير صالح لهذا الشراء.",
    "not_started": "الكود غير صالح لهذا الشراء.",
    "expired": "الكود منتهي.",
    "plan_not_included": "الكود ما يشمل هذي الخطة.",
    "exhausted": "استُنفدت مرات استخدام الرمز.",
    "already_used": "استخدمت هذا الكود من قبل ووصلت حدك.",
    "new_only": "الكود مخصص للمستخدمين الجدد فقط.",
    "first_only": "الكود مخصص لأول اشتراك فقط.",
    "specific_only": "الكود غير صالح لهذا الشراء.",
}


def get_discount_code(raw: str) -> dict | None:
    code = core.normalize_discount_code(raw)
    return store.get("discount_codes", code) if code else None


def discount_context(uid: int, username: str = "") -> dict:
    doc = store.get("users", str(uid)) or {}
    first_seen = core.parse_iso(doc.get("first_seen"))
    is_new = bool(first_seen and first_seen
                  >= datetime.now(timezone.utc) - timedelta(days=30))
    had_paid = any(
        core.safe_int(p.get("user_id") or 0) == uid and not p.get("manual")
        and core.safe_int(p.get("stars") or 0) > 0
        for p in store.list("payments"))
    had_any_sub = had_paid or any(
        core.safe_int(p.get("user_id") or 0) == uid
        and p.get("type") in ("manual_grant", "discount_free")
        for p in store.list("payments"))
    return {"is_new": is_new, "is_first_paid": not had_any_sub,
            "username": username or doc.get("username") or ""}


def check_discount(raw: str, plan_key: str, uid: int,
                   username: str = ""):
    code = get_discount_code(raw)
    ctx = discount_context(uid, username)
    used = core.discount_used_by_user(code, uid) if code else 0
    base_price = None
    if plan_key.startswith("addon:"):
        info = core.ADDONS.get(plan_key.split(":", 1)[1])
        base_price = info["stars"] if info else 0
    ok, error, final = core.validate_discount(
        code, plan_key, uid, username=ctx["username"],
        used_by_user=used, is_new=ctx["is_new"],
        is_first_paid=ctx["is_first_paid"], base_price=base_price)
    return ok, error, final, code


def applied_discount(context, uid: int, plan_key: str):
    """(code_doc, final_price) if a valid code is applied, else None."""
    applied = (context.user_data.get("discount") or {}) \
        if context is not None else {}
    if applied.get("plan") != plan_key or not applied.get("code"):
        return None
    ok, _error, final, code = check_discount(
        applied["code"], plan_key, uid)
    return (code, final) if ok else None


async def show_discount_enter(update, context, plan_key: str):
    if plan_key.startswith("addon:"):
        addon_key = plan_key.split(":", 1)[1]
        if addon_key not in core.ADDONS:
            return await show_plans(update, context)
        context.user_data["discount_plan"] = plan_key
        context.user_data["state"] = "discount_code"
        await render(update, context,
                     f"اكتب رمز الخصم لباقة "
                     f"{core.ADDONS[addon_key]['name']}.",
                     reply_markup=back_markup(
                         f"addon_detail:{addon_key}"))
        return
    if plan_key not in ("basic", "pro", "teams", "agency"):
        return await show_plans(update, context)
    context.user_data["discount_plan"] = plan_key
    context.user_data["state"] = "discount_code"
    await render(update, context,
                 f"اكتب رمز الخصم لخطة {core.PLANS[plan_key]['name']}.",
                 reply_markup=back_markup(f"plan_detail:{plan_key}"))


async def discount_code_received(update, context, text: str):
    uid = update.effective_user.id
    # Brute-force guard (attack simulation 2027-01-01): this state
    # is handled before the general anti-spam check, so cap code
    # guesses directly -- 5 attempts per 10 minutes per user.
    if not is_unlimited(uid) and (
            not RATE_LIMITER.allow(f"discount:{uid}", 5,
                                   window_seconds=600)
            or not RATE_LIMITER.allow("discount:global", 60,
                                      window_seconds=600)):
        await render(update, context,
                     "محاولات كثيرة لأكواد الخصم. انتظر عشر دقائق "
                     "ثم حاول مرة ثانية.",
                     reply_markup=back_markup("plans"),
                     fresh=True)
        return
    plan_key = context.user_data.get("discount_plan") or "pro"
    context.user_data.pop("state", None)
    username = getattr(update.effective_user, "username", "") or ""
    ok, error, final, code = check_discount(
        text, plan_key, uid, username)
    if not ok:
        await render(update, context,
                     DISCOUNT_ERRORS.get(error, "الكود غير صالح."),
                     reply_markup=InlineKeyboardMarkup([
                         [InlineKeyboardButton(
                             "لديّ رمز خصم",
                             callback_data=f"discount_enter:{plan_key}")],
                         [InlineKeyboardButton(
                             "الرجوع",
                             callback_data=(
                                 "addon_detail:" + plan_key[6:]
                                 if plan_key.startswith("addon:")
                                 else f"plan_detail:{plan_key}"))]]),
                     fresh=True)
        return
    context.user_data["discount"] = {
        "code": code["code"], "plan": plan_key}
    before = (core.ADDONS[plan_key[6:]]["stars"]
              if plan_key.startswith("addon:")
              else core.PLANS[plan_key]["stars"])
    await render(update, context,
                 f"تم تطبيق الكود {code['code']}.\n"
                 f"السعر قبل الخصم: {before} نجمة\n"
                 f"السعر بعد الخصم: {final} نجمة\n"
                 f"وفّرت: {before - final} نجمة",
                 reply_markup=InlineKeyboardMarkup([
                     [InlineKeyboardButton(
                         "متابعة الاشتراك",
                         callback_data=f"plan_detail:{plan_key}")],
                     [InlineKeyboardButton(
                         "إلغاء الكود",
                         callback_data=f"discount_clear:{plan_key}")]]),
                 fresh=True)


async def clear_discount(update, context, plan_key: str):
    context.user_data.pop("discount", None)
    if plan_key.startswith("addon:"):
        await show_addon_detail(update, context, plan_key[6:])
        return
    await show_plan_detail(update, context, plan_key)


async def confirm_free_discount(update, context, plan_key: str):
    uid = update.effective_user.id
    applied = applied_discount(context, uid, plan_key)
    if not applied or applied[1] != 0:
        return await show_plan_detail(update, context, plan_key)
    code = applied[0]
    await render(update, context,
                 f"الكود {code['code']} يعطيك خطة "
                 f"{core.PLANS[plan_key]['name']} مجانًا لمدة 30 يوم.\n"
                 "تأكيد التفعيل؟",
                 reply_markup=InlineKeyboardMarkup([
                     [InlineKeyboardButton(
                         "تأكيد التفعيل",
                         callback_data=f"discount_free_do:{plan_key}")],
                     [InlineKeyboardButton(
                         "الرجوع",
                         callback_data=f"plan_detail:{plan_key}")]]))


async def do_free_discount(update, context, plan_key: str):
    uid = update.effective_user.id
    if is_banned(uid) or is_unlimited(uid):
        return await show_plans(update, context)
    applied = applied_discount(context, uid, plan_key)
    if not applied or applied[1] != 0:
        return await show_plan_detail(update, context, plan_key)
    code = applied[0]
    charge = context.user_data.setdefault(
        "free_plan_charge:" + plan_key, core.new_id("codefree_"))
    result = _process_payment(
        uid, getattr(update.effective_user, "username", "") or "",
        charge, 0, code["code"], plan_key,
        core.PLANS[plan_key]["stars"], "plan", plan_key)
    context.user_data.pop("free_plan_charge:" + plan_key, None)
    if result["status"] != "granted":
        return await show_plans(update, context)
    sub = result["doc"]
    context.user_data.pop("discount", None)
    tg = update.effective_user
    handle = f" @{tg.username}" if getattr(tg, "username", "") else ""
    await notify_owners(
        context.bot,
        f"تفعيل مجاني بكود خصم: "
        f"{getattr(tg, 'first_name', '') or 'بدون اسم'}{handle} ({uid})\n"
        f"الكود: {code['code']} | الخطة: {core.PLANS[plan_key]['name']}",
        "owner_notify_payment", exclude_uid=uid)
    await render(update, context,
                 f"تم تفعيل اشتراك {core.PLANS[plan_key]['name']} "
                 f"بالكود {code['code']}.\n"
                 f"ينتهي: {_fmt_date(sub['expires_at'])}",
                 reply_markup=main_menu_for(uid), fresh=True)


# ------------------------------------------------- owner code management
def _code_summary(code: dict) -> str:
    kind = {"percent": f"خصم {code.get('value')}%",
            "fixed": f"خصم {code.get('value')} نجمة",
            "final": f"سعر نهائي {code.get('value')} نجمة",
            "free": "مجاني 100%",
            "none": "بدون خصم"}.get(code.get("type"), "-")
    plans = code.get("plans") or []
    plans_text = ("كل الخطط" if not plans else "، ".join(
        core.PLANS[p]["name"] for p in plans if p in core.PLANS))
    total = core.safe_int(code.get("total_limit") or 0)
    per = core.safe_int(code.get("per_user_limit") or 0)
    audience = {"all": "كل المستخدمين", "new": "جدد فقط",
                "first_paid": "أول اشتراك فقط",
                "specific": f"مستخدم محدد: {code.get('specific_user')}"}
    lines = [
        f"الكود: {code['code']}",
        f"الحالة: {'مفعّل' if code.get('active', True) else 'معطّل'}",
        f"النوع: {kind}",
        f"الخطط: {plans_text}",
        f"الاستخدام: {code.get('used_count') or 0}"
        + (f" من {total}" if total else " (غير محدود)"),
        f"لكل مستخدم: {per if per else 'غير محدود'}",
        f"البداية: {_fmt_date(code.get('starts_at'))} | "
        f"النهاية: {_fmt_date(code.get('ends_at'))}",
        f"أقل سعر: {code.get('min_price') or 1} نجمة",
        f"التقييد: {audience.get(code.get('audience') or 'all')}",
    ]
    if code.get("referral"):
        identity = []
        if code.get("affiliate_username"):
            identity.append(f"@{code['affiliate_username']}")
        if code.get("affiliate_user_id"):
            identity.append(f"المعرف {code['affiliate_user_id']}")
        commission = (
            f"{code.get('commission_value')}% من مبلغ الدفع بعد الخصم"
            if code.get("commission_type") == "percent"
            else f"{code.get('commission_value')} نجمة لكل اشتراك مدفوع")
        lines += [
            "النوع: كود إحالة وعمولة",
            f"صاحب الكود: {code.get('affiliate_name') or '-'}"
            + (f" ({' | '.join(identity)})" if identity else ""),
            f"عمولة صاحب الكود: {commission}",
        ]
    if code.get("note"):
        lines.append(f"ملاحظة: {code['note']}")
    return "\n".join(lines)


async def show_owner_codes(update, context):
    if not _is_owner(update):
        return await deny(update, context)
    codes = sorted((await owner_snapshot())["collections"]["discount_codes"],
                   key=lambda c: c.get("created_at") or "",
                   reverse=True)
    rows = [
        [InlineKeyboardButton("إنشاء كود خصم",
                              callback_data="owner_code_new"),
         InlineKeyboardButton("إنشاء كود إحالة وعمولة",
                              callback_data="owner_ref_new")],
        [InlineKeyboardButton("المسوّقون والعمولات",
                              callback_data="owner_marketers")],
    ]
    for code in codes[:30]:
        state = "مفعّل" if code.get("active", True) else "معطّل"
        total = core.safe_int(code.get("total_limit") or 0)
        usage = f"{code.get('used_count') or 0}" + (
            f"/{total}" if total else "")
        rows.append([InlineKeyboardButton(
            core.strip_emojis(
                f"{code['code']} - {state} - استخدام {usage}"
                + (f" - إحالة {code.get('affiliate_name') or ''}"
                   if code.get("referral") else ""))[:45],
            callback_data=f"owner_code:{code['code']}")])
    rows.append([InlineKeyboardButton("الرجوع",
                                      callback_data="owner_dash")])
    await render(update, context,
                 f"أكواد الخصم والإحالة ({len(codes)})",
                 reply_markup=InlineKeyboardMarkup(rows))


async def show_owner_code_detail(update, context, raw: str,
                                 notice: str = ""):
    if not _is_owner(update):
        return await deny(update, context)
    code = get_discount_code(raw)
    if not code:
        await render(update, context, "الكود غير موجود.",
                     reply_markup=back_markup("owner_codes"))
        return
    redemptions = code.get("redemptions") or []
    revenue = sum(core.safe_int(r.get("price_after") or 0) for r in redemptions)
    lines = []
    if notice:
        lines += [notice, ""]
    lines += [_code_summary(code), "",
              f"إيراد النجوم من الكود: {revenue}"]
    if code.get("referral"):
        stats = core.referral_stats(code)
        lines += [
            f"المستخدمون الدافعون: {stats['paying_users']} | "
            f"عمليات مدفوعة: {stats['sales_count']}",
            f"إجمالي المبيعات: {stats['gross_stars']} نجمة",
            f"العمولة المستحقة إجمالًا: {stats['commission_total']} نجمة",
            f"العمولة المدفوعة: {stats['commission_paid']} نجمة",
            f"العمولة المتبقية: {stats['commission_remaining']} نجمة",
        ]
    lines += ["لنسخ الكود اضغط عليه:", f"`{code['code']}`"]
    if redemptions:
        lines += ["", "أحدث الاستخدامات:"]
        for r in list(reversed(redemptions))[:10]:
            plan = core.PLANS.get(r.get("plan") or "free", {}).get(
                "name", r.get("plan"))
            lines.append(
                f"- {_fmt_date(r.get('at'))} | مستخدم {r.get('user_id')} "
                f"| {plan} | {r.get('price_before')} إلى "
                f"{r.get('price_after')} نجمة")
    toggle = "تعطيل الكود" if code.get("active", True) \
        else "تفعيل الكود"
    rows = [
        [InlineKeyboardButton(
            "تعديل الكود",
            callback_data=f"owner_code_edit:{code['code']}"),
         InlineKeyboardButton(
             toggle, callback_data=f"owner_code_toggle:{code['code']}")],
        [InlineKeyboardButton(
            "حذف الكود",
            callback_data=f"owner_code_delete:{code['code']}")],
    ]
    if code.get("referral"):
        rows += [
            [InlineKeyboardButton(
                "تسجيل دفع عمولة",
                callback_data=f"owner_ref_payout:{code['code']}"),
             InlineKeyboardButton(
                 "سجل العمولات",
                 callback_data=f"owner_ref_history:{code['code']}")],
            [InlineKeyboardButton("المسوّقون والعمولات",
                                  callback_data="owner_marketers")],
        ]
    rows.append([InlineKeyboardButton("الرجوع",
                                      callback_data="owner_codes")])
    await render(update, context, "\n".join(lines),
                 reply_markup=InlineKeyboardMarkup(rows))



async def show_owner_marketers(update, context):
    if not _is_owner(update):
        return await deny(update, context)
    codes = [c for c in (await owner_snapshot())["collections"]["discount_codes"]
             if c.get("referral")]
    codes.sort(key=lambda c: core.referral_stats(c)[
        "commission_remaining"], reverse=True)
    lines = [f"المسوّقون والعمولات ({len(codes)})", ""]
    if not codes:
        lines.append("لا توجد أكواد إحالة بعد.")
    rows = [[InlineKeyboardButton(
        "إنشاء كود إحالة وعمولة", callback_data="owner_ref_new")]]
    for code in codes[:30]:
        stats = core.referral_stats(code)
        identity = (f" @{code['affiliate_username']}"
                    if code.get("affiliate_username") else "")
        lines += [
            f"{code.get('affiliate_name') or 'بدون اسم'}{identity} | "
            f"الكود {code['code']}",
            f"دافعون: {stats['paying_users']} | مبيعات: "
            f"{stats['gross_stars']} نجمة | مستحق: "
            f"{stats['commission_total']} | مدفوع: "
            f"{stats['commission_paid']} | متبقٍ: "
            f"{stats['commission_remaining']} نجمة",
            "",
        ]
        rows.append([InlineKeyboardButton(
            core.strip_emojis(
                f"{code.get('affiliate_name') or code['code']} - "
                f"{code['code']} - متبقٍ "
                f"{stats['commission_remaining']}")[:45],
            callback_data=f"owner_code:{code['code']}")])
    rows.append([InlineKeyboardButton("الرجوع",
                                      callback_data="owner_codes")])
    await render(update, context, "\n".join(lines).rstrip(),
                 reply_markup=InlineKeyboardMarkup(rows))


async def show_referral_history(update, context, raw: str):
    if not _is_owner(update):
        return await deny(update, context)
    code = get_discount_code(raw)
    if not code or not code.get("referral"):
        return await show_owner_marketers(update, context)
    stats = core.referral_stats(code)
    lines = [f"سجل عمولات {code['code']}",
             f"صاحب الكود: {code.get('affiliate_name') or '-'}",
             f"المستحق: {stats['commission_total']} | المدفوع: "
             f"{stats['commission_paid']} | المتبقي: "
             f"{stats['commission_remaining']} نجمة", "",
             "أحدث عمليات الإحالة المدفوعة:"]
    sales = list(reversed(code.get("referral_sales") or []))[:15]
    if not sales:
        lines.append("لا توجد عمليات بعد.")
    for sale in sales:
        plan = core.PLANS.get(sale.get("plan") or "free", {}).get(
            "name", sale.get("plan"))
        handle = f" @{sale['username']}" if sale.get("username") else ""
        lines.append(
            f"- {_fmt_date(sale.get('at'))} | مستخدم "
            f"{sale.get('user_id')}{handle} | {plan} | دفع "
            f"{sale.get('amount')} | عمولة {sale.get('commission')} نجمة")
    lines += ["", "دفعات العمولة المسجلة:"]
    payouts = list(reversed(code.get("commission_payouts") or []))[:15]
    if not payouts:
        lines.append("لا توجد دفعات بعد.")
    for payout in payouts:
        lines.append(f"- {_fmt_date(payout.get('at'))} | "
                     f"{payout.get('amount')} نجمة")
    await render(update, context, "\n".join(lines),
                 reply_markup=InlineKeyboardMarkup([
                     [InlineKeyboardButton(
                         "تسجيل دفع عمولة",
                         callback_data=f"owner_ref_payout:{code['code']}")],
                     [InlineKeyboardButton(
                         "الرجوع",
                         callback_data=f"owner_code:{code['code']}")]]))


async def show_referral_payout(update, context, raw: str):
    if not _is_owner(update):
        return await deny(update, context)
    code = get_discount_code(raw)
    if not code or not code.get("referral"):
        return await show_owner_marketers(update, context)
    remaining = core.referral_stats(code)["commission_remaining"]
    rows = []
    if remaining:
        rows += [
            [InlineKeyboardButton(
                f"دفع الكل - {remaining} نجمة",
                callback_data=f"owner_ref_pay_confirm:{code['code']}:"
                              f"{remaining}")],
            [InlineKeyboardButton(
                "دفع مبلغ جزئي",
                callback_data=f"owner_ref_pay_partial:{code['code']}")],
        ]
    rows.append([InlineKeyboardButton(
        "الرجوع", callback_data=f"owner_code:{code['code']}")])
    await render(update, context,
                 f"تسجيل دفع عمولة {code['code']}\n"
                 f"صاحب الكود: {code.get('affiliate_name') or '-'}\n"
                 f"المتبقي المستحق: {remaining} نجمة\n\n"
                 "هذا تسجيل محاسبي فقط، والدفع الفعلي للمسوّق "
                 "يتم خارج البوت.",
                 reply_markup=InlineKeyboardMarkup(rows))


async def confirm_referral_payout(update, context, raw: str,
                                  amount: int):
    if not _is_owner(update):
        return await deny(update, context)
    code = get_discount_code(raw)
    if not code or not code.get("referral"):
        return await show_owner_marketers(update, context)
    remaining = core.referral_stats(code)["commission_remaining"]
    if amount <= 0 or amount > remaining:
        return await show_referral_payout(update, context, raw)
    await render(update, context,
                 f"تأكيد تسجيل دفع {amount} نجمة لصاحب الكود "
                 f"{code['code']}؟\nالمتبقي قبل الدفع: {remaining} نجمة",
                 reply_markup=InlineKeyboardMarkup([
                     [InlineKeyboardButton(
                         "تأكيد تسجيل الدفع",
                         callback_data=f"owner_ref_pay_do:{code['code']}:"
                                       f"{amount}")],
                     [InlineKeyboardButton(
                         "الرجوع",
                         callback_data=f"owner_ref_payout:{code['code']}")]]))


async def do_referral_payout(update, context, raw: str, amount: int):
    if not _is_owner(update):
        return await deny(update, context)
    code = get_discount_code(raw)
    if not code or not code.get("referral"):
        return await show_owner_marketers(update, context)
    updated, payout = core.record_commission_payout(
        code, amount, core.new_id("commission_"))
    if not payout:
        return await show_referral_payout(update, context, raw)
    store.put("discount_codes", code["code"], updated)
    await show_owner_code_detail(
        update, context, raw,
        notice=f"سجلت دفع عمولة {amount} نجمة.")


def _draft(context) -> dict:
    return context.user_data.setdefault("code_draft", {})


async def show_owner_code_new(update, context):
    if not _is_owner(update):
        return await deny(update, context)
    context.user_data.pop("code_draft", None)
    await render(update, context, "إنشاء كود خصم جديد",
                 reply_markup=InlineKeyboardMarkup([
                     [InlineKeyboardButton(
                         "توليد كود عشوائي",
                         callback_data="owner_code_random")],
                     [InlineKeyboardButton(
                         "أكتب كودًا بنفسي",
                         callback_data="owner_code_manual")],
                     [InlineKeyboardButton(
                         "إنشاء كود إحالة وعمولة",
                         callback_data="owner_ref_new")],
                     [InlineKeyboardButton(
                         "الرجوع", callback_data="owner_codes")]]))


async def show_owner_ref_new(update, context):
    if not _is_owner(update):
        return await deny(update, context)
    context.user_data["code_draft"] = {"plans": [], "referral": True}
    await render(update, context,
                 "إنشاء كود إحالة وعمولة جديد\n"
                 "المستخدم يقدر ياخذ خصمًا، وصاحب الكود ياخذ "
                 "عمولة على كل اشتراك مدفوع فعليًا.",
                 reply_markup=InlineKeyboardMarkup([
                     [InlineKeyboardButton(
                         "توليد كود عشوائي",
                         callback_data="owner_code_random")],
                     [InlineKeyboardButton(
                         "أكتب كودًا بنفسي",
                         callback_data="owner_code_manual")],
                     [InlineKeyboardButton(
                         "الرجوع", callback_data="owner_codes")]]))


async def show_referral_affiliate_name(update, context):
    if not _is_owner(update):
        return await deny(update, context)
    draft = _draft(context)
    context.user_data["state"] = "owner_ref_name"
    current = draft.get("affiliate_name") or ""
    await render(update, context,
                 f"الكود: {draft.get('code')}\n"
                 "اكتب اسم صاحب الكود أو المسوّق."
                 + (f"\nالحالي: {current}" if current else ""),
                 reply_markup=back_markup("owner_codes"))


async def show_referral_affiliate_identity(update, context):
    if not _is_owner(update):
        return await deny(update, context)
    context.user_data["state"] = "owner_ref_identity"
    await render(update, context,
                 "اكتب @username صاحب الكود أو رقم معرفه في تلجرام "
                 "(اختياري، ويساعد منع عمولته إذا اشترى بكوده بنفسه).",
                 reply_markup=InlineKeyboardMarkup([
                     [InlineKeyboardButton(
                         "تخطي بدون معرف",
                         callback_data="owner_ref_identity_skip")],
                     [InlineKeyboardButton(
                         "الرجوع", callback_data="owner_codes")]]))


async def show_referral_commission_type(update, context):
    if not _is_owner(update):
        return await deny(update, context)
    await render(update, context,
                 "اختر عمولة صاحب الكود:",
                 reply_markup=InlineKeyboardMarkup([
                     [InlineKeyboardButton(
                         "نسبة من مبلغ الدفع",
                         callback_data="owner_ref_comm_type:percent")],
                     [InlineKeyboardButton(
                         "مبلغ ثابت لكل اشتراك مدفوع",
                         callback_data="owner_ref_comm_type:fixed")],
                     [InlineKeyboardButton(
                         "الرجوع", callback_data="owner_codes")]]))


async def owner_referral_commission_type(update, context, kind: str):
    if not _is_owner(update):
        return await deny(update, context)
    if kind not in core.COMMISSION_TYPES:
        return await show_referral_commission_type(update, context)
    _draft(context)["commission_type"] = kind
    context.user_data["state"] = "owner_ref_comm_value"
    prompt = ("اكتب نسبة العمولة من 1 إلى 100. تنحسب من مبلغ "
              "الدفع الفعلي بعد الخصم." if kind == "percent"
              else "اكتب مبلغ العمولة الثابت بالنجوم لكل اشتراك مدفوع.")
    await render(update, context, prompt,
                 reply_markup=back_markup("owner_codes"))


async def owner_code_random(update, context):
    if not _is_owner(update):
        return await deny(update, context)
    import secrets
    alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
    while True:
        code = "".join(secrets.choice(alphabet) for _ in range(8))
        if not get_discount_code(code):
            break
    referral = bool(_draft(context).get("referral"))
    context.user_data["code_draft"] = {
        "code": code, "plans": [], "referral": referral}
    if referral:
        return await show_referral_affiliate_name(update, context)
    await show_code_type(update, context)


async def owner_code_manual(update, context):
    if not _is_owner(update):
        return await deny(update, context)
    referral = bool(_draft(context).get("referral"))
    context.user_data["code_draft"] = {
        "plans": [], "referral": referral}
    context.user_data["state"] = "owner_code_text"
    await render(update, context,
                 "اكتب الكود (حروف وأرقام و- أو _، من 2 إلى 32).",
                 reply_markup=back_markup("owner_code_new"))


async def show_code_type(update, context):
    draft = _draft(context)
    if draft.get("referral"):
        rows = [
            [InlineKeyboardButton(
                "خصم نسبة مئوية",
                callback_data="owner_code_type:percent"),
             InlineKeyboardButton(
                 "خصم مبلغ ثابت",
                 callback_data="owner_code_type:fixed")],
            [InlineKeyboardButton(
                "بدون خصم للمستخدم",
                callback_data="owner_code_type:none")],
            [InlineKeyboardButton("الرجوع",
                                  callback_data="owner_codes")],
        ]
        prompt = "اختر خصم المستخدم اللي يستخدم كود الإحالة:"
    else:
        rows = [
            [InlineKeyboardButton("نسبة مئوية",
                                  callback_data="owner_code_type:percent"),
             InlineKeyboardButton("مبلغ ثابت بالنجوم",
                                  callback_data="owner_code_type:fixed")],
            [InlineKeyboardButton("سعر نهائي مخصص",
                                  callback_data="owner_code_type:final"),
             InlineKeyboardButton("مجاني 100%",
                                  callback_data="owner_code_type:free")],
            [InlineKeyboardButton("الرجوع",
                                  callback_data="owner_codes")],
        ]
        prompt = "اختر نوع الخصم:"
    await render(update, context,
                 f"الكود: {draft.get('code')}\n{prompt}",
                 reply_markup=InlineKeyboardMarkup(rows))


async def owner_code_type_chosen(update, context, kind: str):
    if not _is_owner(update):
        return await deny(update, context)
    if kind not in core.DISCOUNT_TYPES:
        return await show_code_type(update, context)
    draft = _draft(context)
    if draft.get("referral") and kind not in ("percent", "fixed", "none"):
        return await show_code_type(update, context)
    draft["type"] = kind
    if kind == "none":
        draft["value"] = 0
        draft["min_price"] = 1
        return await show_referral_commission_type(update, context)
    if kind == "free":
        draft["value"] = 0
        draft["min_price"] = 0
        return await show_code_plans(update, context)
    context.user_data["state"] = "owner_code_value"
    prompt = {"percent": "اكتب نسبة الخصم من 1 إلى 100.",
              "fixed": "اكتب مبلغ الخصم بالنجوم.",
              "final": "اكتب السعر النهائي بالنجوم."}[kind]
    await render(update, context, prompt,
                 reply_markup=back_markup("owner_codes"))


async def show_code_plans(update, context):
    draft = _draft(context)
    selected = draft.get("plans") or []
    rows = [[InlineKeyboardButton(
        "كل الخطط", callback_data="owner_code_plans_all")]]
    for key in ("basic", "pro", "teams", "agency"):
        mark = "مختارة: " if key in selected else ""
        rows.append([InlineKeyboardButton(
            f"{mark}{core.PLANS[key]['name']}",
            callback_data=f"owner_code_plan_toggle:{key}")])
    rows.append([InlineKeyboardButton(
        "تم، التالي", callback_data="owner_code_plans_done")])
    rows.append([InlineKeyboardButton("الرجوع",
                                      callback_data="owner_codes")])
    await render(update, context,
                 "اختر الخطط المشمولة. بدون اختيار يعني كل الخطط.",
                 reply_markup=InlineKeyboardMarkup(rows))


async def show_code_total_limit(update, context):
    rows = [
        [InlineKeyboardButton("غير محدود",
                              callback_data="owner_code_total:0"),
         InlineKeyboardButton("10 مرات",
                              callback_data="owner_code_total:10")],
        [InlineKeyboardButton("50 مرة",
                              callback_data="owner_code_total:50"),
         InlineKeyboardButton("100 مرة",
                              callback_data="owner_code_total:100")],
        [InlineKeyboardButton("رقم مخصص",
                              callback_data="owner_code_total:custom")],
        [InlineKeyboardButton("الرجوع", callback_data="owner_codes")],
    ]
    await render(update, context, "أقصى استخدام إجمالي:",
                 reply_markup=InlineKeyboardMarkup(rows))


async def show_code_per_user(update, context):
    rows = [
        [InlineKeyboardButton("مرة واحدة لكل مستخدم",
                              callback_data="owner_code_per:1"),
         InlineKeyboardButton("غير محدود",
                              callback_data="owner_code_per:0")],
        [InlineKeyboardButton("رقم مخصص",
                              callback_data="owner_code_per:custom")],
        [InlineKeyboardButton("الرجوع", callback_data="owner_codes")],
    ]
    await render(update, context, "أقصى استخدام لكل مستخدم:",
                 reply_markup=InlineKeyboardMarkup(rows))


async def show_code_validity(update, context):
    draft = _draft(context)
    rows = []
    if draft.get("editing"):
        rows.append([InlineKeyboardButton(
            "إبقاء التواريخ الحالية",
            callback_data="owner_code_validity:keep")])
    rows += [
        [InlineKeyboardButton("بدون انتهاء",
                              callback_data="owner_code_validity:none"),
         InlineKeyboardButton("7 أيام",
                              callback_data="owner_code_validity:7")],
        [InlineKeyboardButton("30 يوم",
                              callback_data="owner_code_validity:30"),
         InlineKeyboardButton("90 يوم",
                              callback_data="owner_code_validity:90")],
        [InlineKeyboardButton("تاريخ نهاية يدوي",
                              callback_data="owner_code_validity:custom")],
        [InlineKeyboardButton("الرجوع", callback_data="owner_codes")],
    ]
    await render(update, context, "مدة صلاحية الكود:",
                 reply_markup=InlineKeyboardMarkup(rows))


async def show_code_start(update, context):
    rows = [
        [InlineKeyboardButton("يبدأ الآن",
                              callback_data="owner_code_start:now")],
        [InlineKeyboardButton("تاريخ بداية يدوي",
                              callback_data="owner_code_start:custom")],
        [InlineKeyboardButton("الرجوع", callback_data="owner_codes")],
    ]
    await render(update, context, "متى يبدأ الكود؟",
                 reply_markup=InlineKeyboardMarkup(rows))


async def show_code_min_price(update, context):
    if _draft(context).get("type") == "free":
        return await show_code_audience(update, context)
    rows = [
        [InlineKeyboardButton("دون أقل سعر (1 نجمة)",
                              callback_data="owner_code_min:1"),
         InlineKeyboardButton("10 نجوم",
                              callback_data="owner_code_min:10")],
        [InlineKeyboardButton("50 نجمة",
                              callback_data="owner_code_min:50"),
         InlineKeyboardButton("رقم مخصص",
                              callback_data="owner_code_min:custom")],
        [InlineKeyboardButton("الرجوع", callback_data="owner_codes")],
    ]
    await render(update, context, "أقل سعر بعد الخصم:",
                 reply_markup=InlineKeyboardMarkup(rows))


async def show_code_audience(update, context):
    rows = [
        [InlineKeyboardButton("كل المستخدمين",
                              callback_data="owner_code_aud:all")],
        [InlineKeyboardButton("مستخدمون جدد فقط",
                              callback_data="owner_code_aud:new"),
         InlineKeyboardButton("أول اشتراك فقط",
                              callback_data="owner_code_aud:first_paid")],
        [InlineKeyboardButton("مستخدم محدد",
                              callback_data="owner_code_aud:specific")],
        [InlineKeyboardButton("الرجوع", callback_data="owner_codes")],
    ]
    await render(update, context, "من يقدر يستخدم الكود؟",
                 reply_markup=InlineKeyboardMarkup(rows))


async def show_code_note(update, context):
    rows = [
        [InlineKeyboardButton("بدون ملاحظة",
                              callback_data="owner_code_note:none")],
        [InlineKeyboardButton("أكتب ملاحظة أو حملة",
                              callback_data="owner_code_note:write")],
        [InlineKeyboardButton("الرجوع", callback_data="owner_codes")],
    ]
    await render(update, context, "ملاحظة داخلية للكود؟",
                 reply_markup=InlineKeyboardMarkup(rows))


async def show_code_preview(update, context):
    draft = _draft(context)
    preview = {**draft, "active": True,
               "used_count": draft.get("used_count") or 0}
    if draft.get("validity_days"):
        preview["ends_at"] = core.iso(
            datetime.now(timezone.utc)
            + timedelta(days=int(draft["validity_days"])))
    await render(update, context,
                 "معاينة الكود قبل الحفظ:\n\n" + _code_summary(preview),
                 reply_markup=InlineKeyboardMarkup([
                     [InlineKeyboardButton(
                         "حفظ الكود", callback_data="owner_code_save")],
                     [InlineKeyboardButton(
                         "إلغاء", callback_data="owner_codes")]]))


async def save_owner_code(update, context):
    if not _is_owner(update):
        return await deny(update, context)
    draft = _draft(context)
    code_name = core.normalize_discount_code(draft.get("code") or "")
    if not core.valid_discount_code(code_name):
        await render(update, context, "الكود غير صالح.",
                     reply_markup=back_markup("owner_codes"))
        return
    existing = get_discount_code(code_name)
    if existing and not draft.get("editing"):
        await render(update, context,
                     "الكود موجود من قبل. اختر كودًا ثاني.",
                     reply_markup=back_markup("owner_code_new"))
        return
    now = datetime.now(timezone.utc)
    if draft.get("keep_dates") and existing:
        starts_at = existing.get("starts_at") or ""
        ends_at = existing.get("ends_at") or ""
    else:
        starts_at = draft.get("starts_at") or core.iso(now)
        if draft.get("ends_at"):
            ends_at = draft["ends_at"]
        elif draft.get("validity_days"):
            start_dt = core.parse_iso(starts_at) or now
            ends_at = core.iso(start_dt + timedelta(
                days=int(draft["validity_days"])))
        else:
            ends_at = ""
    doc = {
        "id": code_name, "code": code_name,
        "type": draft.get("type") or "percent",
        "value": core.safe_int(draft.get("value") or 0),
        "plans": list(draft.get("plans") or []),
        "total_limit": core.safe_int(draft.get("total_limit") or 0),
        "per_user_limit": core.safe_int(draft.get("per_user_limit") or 0),
        "starts_at": starts_at, "ends_at": ends_at,
        "min_price": core.safe_int(draft.get("min_price") or 0),
        "audience": draft.get("audience") or "all",
        "specific_user": draft.get("specific_user") or "",
        "note": draft.get("note") or "",
        "active": (existing.get("active", True)
                   if existing else True),
        "used_count": (existing.get("used_count") or 0
                       if existing else 0),
        "redemptions": (existing.get("redemptions") or []
                        if existing else []),
        "created_at": (existing.get("created_at") or core.iso(now)
                       if existing else core.iso(now)),
        "updated_at": core.iso(now),
        "referral": bool(draft.get("referral")),
        "affiliate_name": (draft.get("affiliate_name") or "")[:100],
        "affiliate_username": (
            draft.get("affiliate_username") or "").lstrip("@")[:64],
        "affiliate_user_id": draft.get("affiliate_user_id") or "",
        "commission_type": draft.get("commission_type") or "",
        "commission_value": core.safe_int(draft.get("commission_value") or 0),
        "referral_sales": (existing.get("referral_sales") or []
                           if existing else []),
        "commission_payouts": (existing.get("commission_payouts") or []
                               if existing else []),
    }
    store.put("discount_codes", code_name, doc)
    context.user_data.pop("code_draft", None)
    context.user_data.pop("state", None)
    await show_owner_code_detail(update, context, code_name,
                                 notice="حفظت الكود.")


async def owner_code_edit(update, context, raw: str):
    if not _is_owner(update):
        return await deny(update, context)
    code = get_discount_code(raw)
    if not code:
        return await show_owner_codes(update, context)
    context.user_data["code_draft"] = {**code, "editing": True}
    if code.get("referral"):
        return await show_referral_affiliate_name(update, context)
    await show_code_type(update, context)


async def owner_code_toggle(update, context, raw: str):
    if not _is_owner(update):
        return await deny(update, context)
    code = get_discount_code(raw)
    if code:
        code["active"] = not code.get("active", True)
        code["updated_at"] = core.iso(datetime.now(timezone.utc))
        store.put("discount_codes", code["code"], code)
    await show_owner_code_detail(update, context, raw,
                                 notice="حدّثت حالة الكود.")


async def confirm_owner_code_delete(update, context, raw: str):
    if not _is_owner(update):
        return await deny(update, context)
    code = core.normalize_discount_code(raw)
    await render(update, context,
                 f"تأكيد حذف الكود {code} نهائيًا؟",
                 reply_markup=InlineKeyboardMarkup([
                     [InlineKeyboardButton(
                         "تأكيد الحذف",
                         callback_data=f"owner_code_delete_do:{code}")],
                     [InlineKeyboardButton(
                         "الرجوع",
                         callback_data=f"owner_code:{code}")]]))


async def do_owner_code_delete(update, context, raw: str):
    if not _is_owner(update):
        return await deny(update, context)
    store.delete("discount_codes", core.normalize_discount_code(raw))
    await show_owner_codes(update, context)


def _parse_owner_date(text: str, end_of_day: bool = False):
    try:
        day = datetime.strptime((text or "").strip(), "%Y-%m-%d")
    except ValueError:
        return None
    zone = core.tz(TZ_NAME)
    if end_of_day:
        day = day.replace(hour=23, minute=59, second=59)
    return core.iso(day.replace(tzinfo=zone))


async def owner_code_text_received(update, context, state: str,
                                   text: str):
    if not _is_owner(update):
        return await deny(update, context)
    draft = _draft(context)
    text = (text or "").strip()

    async def retry(message):
        await render(update, context, message,
                     reply_markup=back_markup("owner_codes"),
                     fresh=True)

    if state == "owner_code_text":
        code = core.normalize_discount_code(text)
        if not core.valid_discount_code(code):
            return await retry(
                "الكود لازم يكون 2-32 حرف أو رقم أو - أو _.")
        if get_discount_code(code):
            return await retry("الكود موجود من قبل. اكتب كودًا ثاني.")
        draft["code"] = code
        context.user_data.pop("state", None)
        if draft.get("referral"):
            return await show_referral_affiliate_name(update, context)
        return await show_code_type(update, context)
    if state == "owner_ref_name":
        if not text:
            context.user_data["state"] = state
            return await retry("اكتب اسم صاحب الكود.")
        draft["affiliate_name"] = text[:100]
        context.user_data.pop("state", None)
        return await show_referral_affiliate_identity(update, context)
    if state == "owner_ref_identity":
        identity = text.strip()
        if identity.isdigit():
            draft["affiliate_user_id"] = int(identity)
            draft["affiliate_username"] = ""
        elif identity:
            draft["affiliate_username"] = identity.lstrip("@")[:64]
            draft["affiliate_user_id"] = ""
        context.user_data.pop("state", None)
        return await show_code_type(update, context)
    if state.startswith("owner_ref_pay_amount:"):
        code_name = state.split(":", 1)[1]
        raw_amount = text.translate(
            str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
        if not raw_amount.isdigit() or int(raw_amount) < 1:
            context.user_data["state"] = state
            return await retry("اكتب مبلغ العمولة بالنجوم.")
        context.user_data.pop("state", None)
        return await confirm_referral_payout(
            update, context, code_name, int(raw_amount))
    if state == "owner_code_note":
        draft["note"] = text[:200]
        context.user_data.pop("state", None)
        return await show_code_preview(update, context)
    if state == "owner_code_specific":
        if not text:
            return await retry("اكتب رقم المستخدم أو @username.")
        draft["specific_user"] = text.lstrip("@")[:64]
        context.user_data.pop("state", None)
        return await show_code_note(update, context)
    if state in ("owner_code_end_date", "owner_code_start_date"):
        parsed = _parse_owner_date(
            text, end_of_day=state == "owner_code_end_date")
        if not parsed:
            return await retry("اكتب التاريخ بصيغة 2027-01-31.")
        context.user_data.pop("state", None)
        if state == "owner_code_end_date":
            draft["ends_at"] = parsed
            draft.pop("validity_days", None)
            return await show_code_start(update, context)
        draft["starts_at"] = parsed
        return await show_code_min_price(update, context)
    # numeric states
    raw = text.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
    if not raw.isdigit():
        return await retry("اكتب رقمًا صحيحًا.")
    value = int(raw)
    context.user_data.pop("state", None)
    if state == "owner_code_value":
        kind = draft.get("type")
        if kind == "percent" and not 1 <= value <= 100:
            context.user_data["state"] = state
            return await retry("النسبة لازم تكون من 1 إلى 100.")
        if value < 1:
            context.user_data["state"] = state
            return await retry("القيمة لازم تكون أكبر من صفر.")
        draft["value"] = value
        if draft.get("referral"):
            return await show_referral_commission_type(update, context)
        return await show_code_plans(update, context)
    if state == "owner_ref_comm_value":
        kind = draft.get("commission_type")
        if kind == "percent" and not 1 <= value <= 100:
            context.user_data["state"] = state
            return await retry("نسبة العمولة لازم تكون من 1 إلى 100.")
        if value < 1:
            context.user_data["state"] = state
            return await retry("قيمة العمولة لازم تكون أكبر من صفر.")
        draft["commission_value"] = value
        return await show_code_plans(update, context)
    if state == "owner_code_total":
        draft["total_limit"] = value
        return await show_code_per_user(update, context)
    if state == "owner_code_per":
        draft["per_user_limit"] = value
        return await show_code_validity(update, context)
    if state == "owner_code_min":
        draft["min_price"] = max(1, value)
        return await show_code_audience(update, context)
    return await show_owner_codes(update, context)


# ------------------------------------------------ owner lists (2027-01-01)
# Khaled: four owner-list rounds, all owner-only, grouped so the
# dashboard stays uncluttered. Existing screens are reused (all
# users, payments, tickets, search, alerts, conversion in the
# dashboard) instead of duplicated.
OWNER_GROUPS = (
    ("today", "لوحة اليوم"),
    ("users", "المستخدمون والمشتركون"),
    ("channels", "القنوات والإعلانات"),
    ("money", "المال والشركاء"),
    ("system", "النظام والدعم"),
)
_PROTECTION_KEYS = (
    "lock_links", "link_strict", "disguised_links", "hidden_link_lock",
    "invite_lock", "lock_forwards", "forward_strict", "lock_media",
    "lock_animated", "lock_comments", "mass_mention_lock",
    "long_repeat_lock", "ad_detection", "fake_watch",
    "impersonation_watch", "new_account_watch", "profile_watch",
    "mass_join_alert", "raid_mode", "daily_summary")
CHURN_REASONS = (
    ("price", "السعر"), ("unused", "ما استخدمته كفاية"),
    ("missing", "ميزة ناقصة"), ("hard", "صعب الاستخدام"),
    ("other", "سبب آخر"))
_STAR_SAR = 0.013 * 3.75  # payout $0.013/star, approx SAR


def _owner_log(action: str, detail: str = ""):
    try:
        doc = store.get("settings", "owner_action_log") or {
            "id": "owner_action_log", "entries": []}
        entries = list(doc.get("entries") or [])[-199:]
        entries.append({"at": core.iso(datetime.now(timezone.utc)),
                        "action": str(action)[:80],
                        "detail": str(detail)[:200]})
        doc["entries"] = entries
        store.put("settings", "owner_action_log", doc)
    except Exception:
        pass


def _paid_by_user(payments):
    out = {}
    for p in payments or []:
        if not isinstance(p, dict) or core.safe_bool(p.get("manual")) \
                or core.is_refund_payment(p):
            continue
        uid = core.safe_int(p.get("user_id"))
        if not uid:
            continue
        e = out.setdefault(uid, {"total": 0, "last": 0,
                                 "last_at": ""})
        e["total"] += core.safe_int(p.get("stars"))
        paid_at = str(p.get("paid_at") or "")
        if paid_at >= e["last_at"]:
            e["last"] = core.safe_int(p.get("stars"))
            e["last_at"] = paid_at
    return out


def _ai_month_by_user(usage, month):
    out = {}
    for d in usage or []:
        if not isinstance(d, dict) or d.get("day") != month:
            continue
        uid = core.safe_int(d.get("user_id"))
        if uid:
            out[uid] = (core.safe_int(d.get("credits")),
                        core.safe_int(d.get("count")))
    return out


async def _owner_page(update, context, title, lines, page, back,
                      extra_rows=None, per_page=10):
    pages = max(1, (len(lines) + per_page - 1) // per_page)
    page = min(max(0, page), pages - 1)
    chunk = lines[page * per_page:(page + 1) * per_page]
    body = [f"{title} ({len(lines)}) - صفحة {page + 1} من {pages}",
            ""] + (chunk or ["لا شيء هنا بعد."])
    rows = list(extra_rows or [])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(
            "السابق", callback_data=f"{back}:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(
            "التالي", callback_data=f"{back}:{page + 1}"))
    if nav:
        rows.append(nav)
    _kind = back.split(":")[1] if back.startswith("ownl:") else ""
    _group = ("channels" if _kind in
              ("channels", "topchannels", "removed", "deals",
               "adreports", "setup", "silent", "surveys")
              else "money" if _kind in
              ("revenue", "codes", "partners", "goal", "compare",
               "besttime", "broadcasts")
              else "system" if _kind in
              ("errors", "gemini", "source", "actionlog", "ratings")
              else "users")
    rows.append([InlineKeyboardButton(
        "الرجوع", callback_data=f"owner_group:{_group}"
        if back.startswith("ownl:") else "owner_dash")])
    await render(update, context, "\n".join(body)[:3900],
                 reply_markup=InlineKeyboardMarkup(rows))


async def show_owner_group(update, context, group):
    if not _is_owner(update):
        return await deny(update, context)
    menus = {
        "users": [
            [("المشتركون المدفوعون", "ownl:paid:0"),
             ("كافة المستخدمين", "owner_users:0")],
            [("غير المشتركين", "ownl:free:0"),
             ("قريب انتهاء اشتراكهم", "ownl:expiring:0")],
            [("أعلى استخدامًا للطلبات الذكية", "ownl:topai:0"),
             ("أحدث المستخدمين", "ownl:new:0")],
            [("المحظورون", "ownl:banned:0"),
             ("إيرادات اليوم والشهر", "ownl:revenue:0")],
            [("التحويل وأسباب عدم التجديد", "ownl:churn:0"),
             ("الخاملون من شهر", "ownl:inactive:0")],
            [("أكثر المزايا استخدامًا", "ownl:features:0"),
             ("بحث عن مستخدم", "owner_search")],
            [("وصلوا حدهم", "ownl:atlimit:0"),
             ("إعلان موجه", "owner_broadcast")],
            [("إحصائيات كل فئة", "owner_plan_stats"),
             ("الخطط والاشتراكات", "owner_plans")]],
        "channels": [
            [("قنوات البوت كلها", "ownl:channels:0"),
             ("أعلى القنوات مشتركين", "ownl:topchannels:0")],
            [("قنوات أزيل البوت منها", "ownl:removed:0"),
             ("صفقات سوق الإعلانات", "ownl:deals:0")],
            [("قنوات بلا نشر من أسبوع", "ownl:silent:0"),
             ("استبيانات الرضا", "ownl:surveys:0")],
            [("بلاغات إعلانات السوق", "ownl:adreports:0"),
             ("طلبات إعداد القناة", "ownl:setup:0")]],
        "money": [
            [("آخر عمليات الدفع", "owner_payments:0"),
             ("إيرادات اليوم والشهر", "ownl:revenue:0")],
            [("أكواد الخصم المستخدمة وباقيها", "ownl:codes:0"),
             ("أعلى الشركاء وعمولاتهم", "ownl:partners:0")],
            [("أكواد الخصم والإحالة", "owner_codes"),
             ("تقرير أسبوعي ملفًا", "ownl:weekly")],
            [("الهدف الشهري", "ownl:goal:0"),
             ("مقارنة شهر بشهر", "ownl:compare:0")],
            [("أفضل يوم وساعة مبيعات", "ownl:besttime:0"),
             ("نسخة احتياطية عند الطلب", "ownl:backup")],
            [("تصدير البيانات", "owner_export_menu")]],
        "system": [
            [("تقييمات الدعم", "ownl:ratings:0"),
             ("بلاغات الدعم المفتوحة", "jb:owner_tickets")],
            [("أكثر الأخطاء تكرارًا", "ownl:errors:0")],
            [("استهلاك Gemini اليوم", "ownl:gemini:0"),
             ("مصدر المستخدمين الجدد", "ownl:source:0")],
            [("التنبيهات", "owner_alerts"),
             ("سجل إجراءات المالك", "ownl:actionlog:0")],
            [("إعلان تحديث", "jb:owner_update"),
             ("تحذير أمني للمستخدمين", "jb:owner_security")],
            [("الإحصائيات التفصيلية", "owner_stats"),
             ("تحكم المالك", "ownc:menu")]],
    }
    if group == "today":
        return await show_owner_today(update, context)
    if group not in menus:
        return await show_owner_dashboard(update, context)
    title = dict(OWNER_GROUPS)[group]
    rows = [[InlineKeyboardButton(t, callback_data=c)
             for t, c in row] for row in menus[group]]
    rows.append([InlineKeyboardButton("الرجوع",
                                      callback_data="owner_dash")])
    await render(update, context, title,
                 reply_markup=InlineKeyboardMarkup(rows))


async def show_owner_today(update, context):
    if not _is_owner(update):
        return await deny(update, context)
    snap = await owner_snapshot()
    cols, d = snap["collections"], snap["dashboard"]
    now = datetime.now(timezone.utc)
    today = core.now_tz(TZ_NAME).strftime("%Y-%m-%d")
    rev_today = sum(core.safe_int(p.get("stars") or 0)
                    for p in cols["payments"]
                    if not p.get("manual")
                    and not core.is_refund_payment(p)
                    and str(p.get("paid_at") or "")[:10] >=
                    (now - timedelta(days=1)).strftime("%Y-%m-%d"))
    usage = cols.get("ai_usage") or []
    ai_today = sum(core.safe_int(x.get("count") or 0) for x in usage
                   if x.get("day") == today)
    open_tickets = [t for t in cols.get("support_tickets") or []
                    if t.get("status") == "open"]
    failed_today = [l for l in cols["logs"]
                    if l.get("status") == "failed"
                    and str(l.get("published_at") or "")[:10] ==
                    now.strftime("%Y-%m-%d")]
    lines = ["لوحة اليوم", "",
             f"مستخدمون جدد اليوم: {d['active_today']} نشط، "
             f"جدد آخر 7 أيام: {d['new_users_7d']}",
             f"اشتراكات مدفوعة فعالة: {d['active_paid']} "
             f"(التحويل {d['conversion_rate']}%)",
             f"إيرادات آخر يوم: {rev_today} نجمة",
             f"طلبات ذكية اليوم: {ai_today}",
             f"بلاغات مفتوحة بلا رد: {len(open_tickets)}",
             f"أخطاء نشر اليوم: {len(failed_today)}",
             f"تنتهي خلال 7 أيام: {d['expiring_7d']}",
             f"القنوات المدارة: {d['channels']}"]
    await render(update, context, "\n".join(lines),
                 reply_markup=InlineKeyboardMarkup([
                     [InlineKeyboardButton(
                         "تحديث", callback_data="owner_group:today")],
                     [InlineKeyboardButton(
                         "الرجوع", callback_data="owner_dash")]]))


async def show_owner_list(update, context, kind, page=0):
    if not _is_owner(update):
        return await deny(update, context)
    snap = await owner_snapshot()
    cols, users = snap["collections"], snap["users"]
    now = datetime.now(timezone.utc)
    month = core.now_tz(TZ_NAME).strftime("%Y-%m")
    paid = _paid_by_user(cols["payments"])
    ai = _ai_month_by_user(cols.get("ai_usage"), month)
    extra = None
    if kind == "paid":
        rows = [u for u in users if u["plan"] != "free"]
        lines = [f"- {_user_label(u)} | "
                 f"{core.PLANS[u['plan']]['name']} | تنتهي "
                 f"{_fmt_date(u['expires_at'])} | آخر دفع "
                 f"{paid.get(u['id'], {}).get('last', 0)} نجمة "
                 f"(إجمالي {paid.get(u['id'], {}).get('total', 0)})"
                 for u in rows]
        title = "المشتركون المدفوعون"
    elif kind == "free":
        rows = [u for u in users if u["plan"] == "free"]
        rows.sort(key=lambda u: -ai.get(u["id"], (0, 0))[0])
        lines = [f"- {_user_label(u)} | قنوات {u['channels_count']}"
                 f"/1 | مجدول {u['posts_pending']}/10 | طلبات ذكية "
                 f"{ai.get(u['id'], (0, 0))[0]}/10 هذا الشهر | "
                 f"آخر نشاط {_fmt_date(u['last_seen'])}"
                 for u in rows]
        title = "غير المشتركين (الأقرب لحد الطلبات أولًا)"
    elif kind == "expiring":
        rows = [u for u in users if u["plan"] != "free"
                and core.parse_iso(u["expires_at"])
                and now < core.parse_iso(u["expires_at"])
                <= now + timedelta(days=3)]
        rows.sort(key=lambda u: u["expires_at"])
        lines = [f"- {_user_label(u)} | "
                 f"{core.PLANS[u['plan']]['name']} | تنتهي "
                 f"{_fmt_date(u['expires_at'])}" for u in rows]
        title = "قريب انتهاء اشتراكهم خلال 3 أيام"
    elif kind == "topai":
        rows = sorted(users, key=lambda u: -ai.get(u["id"], (0, 0))[0])
        lines = [f"- {_user_label(u)} | {ai.get(u['id'], (0, 0))[0]}"
                 f" رصيد ({ai.get(u['id'], (0, 0))[1]} طلب) | "
                 f"{core.PLANS[u['plan']]['name']}"
                 for u in rows if ai.get(u["id"], (0, 0))[0]]
        title = "أعلى المستخدمين استخدامًا للطلبات الذكية هذا الشهر"
    elif kind == "new":
        def age(u):
            seen = core.parse_iso(u["first_seen"])
            return (now - seen).days if seen else 9999
        today_n = [u for u in users if age(u) < 1]
        week_n = [u for u in users if age(u) < 7]
        lines = [f"اليوم: {len(today_n)} | هذا الأسبوع: "
                 f"{len(week_n)}", ""] + [
            f"- {_user_label(u)} | سجل {_fmt_date(u['first_seen'])}"
            f" | {core.PLANS[u['plan']]['name']}" for u in week_n]
        title = "أحدث المستخدمين"
    elif kind == "banned":
        raw = {str(u.get("id")): u for u in cols["users"]}
        rows = [u for u in users if u.get("banned")]
        lines = [f"- {_user_label(u)} | المعرف {u['id']} | السبب: "
                 f"{raw.get(str(u['id']), {}).get('ban_reason') or 'غير مسجل'}"
                 for u in rows]
        title = "المحظورون (فك الحظر من بطاقة المستخدم)"
        extra = [[InlineKeyboardButton(
            f"فك حظر {_user_label(u)}"[:40],
            callback_data=f"owner_unban:{u['id']}")]
            for u in rows[page * 10:(page + 1) * 10]]
    elif kind == "revenue":
        def rev(days):
            cut = now - timedelta(days=days)
            ps = [p for p in cols["payments"]
                  if not core.safe_bool(p.get("manual"))
                  and not core.is_refund_payment(p)
                  and core.parse_iso(p.get("paid_at"))
                  and core.parse_iso(p.get("paid_at")) >= cut]
            return sum(core.safe_int(p.get("stars")) for p in ps), len(ps)
        d1, n1 = rev(1)
        d30, n30 = rev(30)
        lines = [f"اليوم (آخر 24 ساعة): {d1} نجمة ({n1} عملية) "
                 f"≈ {d1 * _STAR_SAR:.1f} ريال تقديريًا",
                 f"الشهر (آخر 30 يوم): {d30} نجمة ({n30} عملية) "
                 f"≈ {d30 * _STAR_SAR:.1f} ريال تقديريًا", "",
                 "التقدير على أساس 0.013 دولار للنجمة عند السحب، "
                 "قبل رسوم التحويل."]
        title = "إيرادات اليوم والشهر"
    elif kind == "churn":
        d = snap["dashboard"]
        doc = store.get("settings", "churn_reasons") or {}
        counts = {}
        for r in doc.get("entries") or []:
            if isinstance(r, dict):
                counts[r.get("reason")] = counts.get(
                    r.get("reason"), 0) + 1
        lines = [f"معدل تحويل المجاني لمدفوع: "
                 f"{d['conversion_rate']}% "
                 f"({d['active_paid']} مدفوع من {d['total_users']})",
                 "", "أسباب عدم التجديد (سؤال اختياري عند قرب "
                 "الانتهاء):"] + [
            f"- {label}: {counts.get(key, 0)}"
            for key, label in CHURN_REASONS]
        title = "التحويل وأسباب عدم التجديد"
    elif kind == "inactive":
        rows = [u for u in users
                if core.parse_iso(u["last_seen"])
                and core.parse_iso(u["last_seen"])
                < now - timedelta(days=30)
                and not u.get("banned") and u["id"] not in OWNER_IDS]
        lines = [f"- {_user_label(u)} | آخر نشاط "
                 f"{_fmt_date(u['last_seen'])} | "
                 f"{core.PLANS[u['plan']]['name']}" for u in rows]
        title = "خاملون من شهر"
        extra = [[InlineKeyboardButton(
            "رسالة استرجاع (بتأكيدك قبل الإرسال)",
            callback_data="ownl:winback_confirm")]] if rows else None
    elif kind == "features":
        heads = _TAP_STATS.get("heads") or {}
        lines = [f"- {k}: {v} ضغطة" for k, v in
                 sorted(heads.items(), key=lambda x: -x[1])[:30]]
        lines += ["", "من سجل ضغطات الأزرار منذ آخر تشغيل للبوت."]
        title = "أكثر المزايا استخدامًا"
    elif kind in ("channels", "topchannels", "removed"):
        owners = {u["id"]: u for u in users}
        chans = list(cols["channels"])
        def subs(c):
            hist = [h.get("subscribers")
                    for h in (c.get("stats_history")
                              if isinstance(c.get("stats_history"),
                                            list) else [])
                    if isinstance(h, dict)
                    and isinstance(h.get("subscribers"), int)
                    and not isinstance(h.get("subscribers"), bool)]
            return hist[-1] if hist else None
        if kind == "topchannels":
            chans = [c for c in chans if subs(c) is not None]
            chans.sort(key=lambda c: -subs(c))
        if kind == "removed":
            chans = [c for c in chans
                     if c.get("bot_access_ok") is False]
        lines = []
        for c in chans:
            own = owners.get(c.get("added_by"))
            prot = sum(1 for k in _PROTECTION_KEYS if c.get(k))
            lines.append(
                f"- {core.strip_emojis(str(c.get('title') or 'قناة'))} "
                f"{c.get('username') or ''} | صاحبها "
                f"{_user_label(own) if own else c.get('added_by')} | "
                f"مشتركون {subs(c) if subs(c) is not None else 'غير مرصود'}"
                f" | حماية مفعلة {prot} | "
                f"{'البوت مزال' if c.get('bot_access_ok') is False else 'البوت مشرف'}")
        title = {"channels": "قنوات البوت كلها",
                 "topchannels": "أعلى قنوات البوت مشتركين (المرصود)",
                 "removed": "قنوات أزيل البوت منها"}[kind]
    elif kind == "deals":
        deals = sorted(cols.get("ad_deals") or [],
                       key=lambda x: str(x.get("created_at") or ""),
                       reverse=True)
        done = [x for x in deals if x.get("status") in
                ("completed", "settled", "paid_out")]
        fee = sum(core.safe_int(x.get("stars") or x.get("amount"))
                  for x in done) // 10
        lines = [f"جارية: {len(deals) - len(done)} | مكتملة: "
                 f"{len(done)} | نسبة المالك 10% من المكتملة: "
                 f"{fee} نجمة", ""] + [
            f"- {x.get('status')} | {x.get('stars') or x.get('amount') or 0}"
            f" نجمة | معلن {x.get('advertiser')} | صاحب قناة "
            f"{x.get('channel_owner')}" for x in deals]
        title = "صفقات سوق الإعلانات"
    elif kind == "adreports":
        tickets = [t for t in cols.get("support_tickets") or []
                   if t.get("status") == "open"]
        lines = [f"- {t.get('kind') or 'بلاغ'} | من {t.get('user_id')}"
                 f" | {str(t.get('text') or '')[:120]}"
                 for t in tickets]
        title = "بلاغات مفتوحة للمراجعة (الحظر من بطاقة المستخدم)"
    elif kind == "setup":
        reqs = sorted(cols.get("setup_requests") or [],
                      key=lambda x: str(x.get("at") or ""),
                      reverse=True)
        lines = [f"- {r.get('status')} | مستخدم {r.get('user_id')} | "
                 f"{r.get('amount')} نجمة | {_fmt_date(r.get('at'))}"
                 for r in reqs]
        title = "طلبات إعداد القناة وحالتها"
    elif kind == "codes":
        lines = []
        for c in cols["discount_codes"]:
            used = core.safe_int(c.get("used_count")) or len(
                c.get("uses") if isinstance(c.get("uses"), list)
                else [])
            total = c.get("total_limit")
            lines.append(
                f"- {c.get('code') or c.get('id')} | استخدم {used}"
                f"{' من ' + str(total) if total else ''} | "
                f"{'فعال' if c.get('active', True) else 'موقف'}")
        title = "أكواد الخصم المستخدمة وباقيها"
    elif kind == "partners":
        rows = []
        for c in cols["discount_codes"]:
            if c.get("referral_sales"):
                s = core.referral_stats(c)
                rows.append((s["commission_total"], c, s))
        rows.sort(key=lambda x: -x[0])
        lines = [f"- {c.get('affiliate_name') or c.get('code')} | "
                 f"مبيعات {s['sales_count']} | عمولة {s['commission_total']}"
                 f" نجمة | باقي {s['commission_remaining']}"
                 for _t, c, s in rows]
        title = "أعلى الشركاء وعمولاتهم"
    elif kind == "errors":
        counts = {}
        for l in cols["logs"]:
            if l.get("status") == "failed":
                key = str(l.get("error") or "-")[:120]
                counts[key] = counts.get(key, 0) + 1
        lines = [f"- {v} مرة: {k}" for k, v in
                 sorted(counts.items(), key=lambda x: -x[1])]
        title = "أكثر أخطاء النشر تكرارًا"
    elif kind == "gemini":
        today = core.now_tz(TZ_NAME).strftime("%Y-%m-%d")
        usage = cols.get("ai_usage") or []
        day = [x for x in usage if x.get("day") == today]
        count = sum(core.safe_int(x.get("count") or 0) for x in day)
        credits = sum(core.safe_int(x.get("credits") or 0) for x in day)
        lines = [f"طلبات اليوم: {count} | أرصدة: {credits}",
                 "الحصة المجانية التقديرية: 500 طلب يوميًا لكل "
                 "نموذج Lite، وبنموذجين يصل المجموع نحو 1000.",
                 f"المتبقي تقديريًا اليوم: نحو {max(0, 1000 - count)}"
                 " طلب.", "",
                 "تقدير من سجل البوت، والحد الفعلي عند Google "
                 "ويتجدد منتصف الليل بتوقيت المحيط الهادئ."]
        title = "استهلاك Gemini اليوم"
    elif kind == "source":
        raw = cols["users"]
        invited = [u for u in raw if u.get("invited_by")]
        lines = [f"دخلوا بدعوة مستخدم: {len(invited)} من "
                 f"{len(raw)}", f"دخلوا مباشرة أو مصدر غير مبين: "
                 f"{len(raw) - len(invited)}", "",
                 "تلجرام لا يبين مصدر الدخول المباشر للبوت، "
                 "فالمبين هو الدعوات فقط."]
        title = "مصدر المستخدمين الجدد"
    elif kind == "goal":
        goal = core.safe_int(
            (store.get("settings", "monthly_goal") or {})
            .get("stars"), 5000) or 5000
        cut = now.replace(day=1, hour=0, minute=0, second=0)
        rev = sum(core.safe_int(x.get("stars")) for x in cols["payments"]
                  if not x.get("manual")
                  and (core.parse_iso(x.get("paid_at")) or cut) >= cut)
        pct = round(rev * 100 / goal) if goal else 0
        lines = [f"هدف الشهر: {goal} نجمة",
                 f"تحقق: {rev} نجمة ({pct}%)",
                 f"الباقي: {max(0, goal - rev)} نجمة"]
        title = "الهدف الشهري وتقدمه"
        extra = [[InlineKeyboardButton(
            f"اجعل الهدف {g}", callback_data=f"ownl:goalset:{g}")]
            for g in (1000, 5000, 10000)]
    elif kind == "goalset":
        store.put("settings", "monthly_goal",
                  {"id": "monthly_goal", "stars": page})
        _owner_log("هدف شهري", str(page))
        return await show_owner_list(update, context, "goal", 0)
    elif kind == "compare":
        def month_rev(offset):
            y, m = now.year, now.month - offset
            while m < 1:
                m += 12; y -= 1
            key = f"{y:04d}-{m:02d}"
            ps = [x for x in cols["payments"] if not x.get("manual")
                  and str(x.get("paid_at") or "")[:7] == key]
            new = [u for u in cols["users"]
                   if str(u.get("first_seen") or "")[:7] == key]
            return key, sum(core.safe_int(x.get("stars")) for x in ps), len(new)
        cur, prev = month_rev(0), month_rev(1)
        lines = [f"هذا الشهر {cur[0]}: {cur[1]} نجمة، جدد {cur[2]}",
                 f"الشهر الماضي {prev[0]}: {prev[1]} نجمة، جدد {prev[2]}",
                 f"فرق الإيرادات: {cur[1] - prev[1]:+} نجمة"]
        title = "مقارنة شهر بشهر"
    elif kind == "besttime":
        days, hours = {}, {}
        for x in cols["payments"]:
            dt = core.parse_iso(x.get("paid_at"))
            if dt and not x.get("manual"):
                local = dt.astimezone(core.tz(TZ_NAME))
                days[local.strftime("%A")] = days.get(
                    local.strftime("%A"), 0) + core.safe_int(x.get("stars"))
                hours[local.hour] = hours.get(local.hour, 0) + \
                    core.safe_int(x.get("stars"))
        lines = ["أفضل الأيام مبيعات:"] + [
            f"- {k}: {v} نجمة" for k, v in
            sorted(days.items(), key=lambda x: -x[1])] + [
            "", "أفضل الساعات:"] + [
            f"- {k}:00 : {v} نجمة" for k, v in
            sorted(hours.items(), key=lambda x: -x[1])[:5]]
        title = "أفضل يوم وساعة مبيعات"
    elif kind == "silent":
        last = {}
        for post in cols["posts"]:
            if post.get("status") == "published":
                key = post.get("channel_doc") or post.get("channel_id")
                at = post.get("published_at") or post.get("scheduled_at") or ""
                if at > last.get(key, ""):
                    last[key] = at
        rows = []
        for c in cols["channels"]:
            at = core.parse_iso(last.get(c.get("id")) or
                                last.get(c.get("chat_id")) or "")
            if not at or at < now - timedelta(days=7):
                rows.append(c)
        lines = [f"- {core.strip_emojis(str(c.get('title') or 'قناة'))} "
                 f"{c.get('username') or ''} | آخر نشر مرصود "
                 f"{_fmt_date(last.get(c.get('id')) or '') or 'لا يوجد'}"
                 for c in rows]
        title = "قنوات بلا نشر من أسبوع"
    elif kind == "atlimit":
        today = core.now_tz(TZ_NAME).strftime("%Y-%m-%d")
        day_ai = {int(x["user_id"]): core.safe_int(x.get("credits") or 0)
                  for x in cols.get("ai_usage") or []
                  if x.get("day") == today
                  and str(x.get("user_id") or "").isdigit()}
        limits = dict(ai_assistant.MONTHLY_CREDIT_LIMITS)
        rows = [u for u in users
                if ai.get(u["id"], (0, 0))[0] >= limits.get(u["plan"], 10)
                or u["posts_pending"] >= core.PLANS[u["plan"]]["posts"]]
        lines = [f"- {_user_label(u)} | {core.PLANS[u['plan']]['name']}"
                 f" | طلبات شهر {ai.get(u['id'], (0, 0))[0]}"
                 f"/{limits.get(u['plan'], 10)} | مجدول "
                 f"{u['posts_pending']}/{core.PLANS[u['plan']]['posts']}"
                 for u in rows]
        title = "مستخدمون وصلوا حدهم"
    elif kind == "ratings":
        rates = [t for t in cols.get("support_tickets") or []
                 if t.get("type") == "rating"]
        scores = [core.safe_int(t.get("score")) for t in rates
                  if 1 <= core.safe_int(t.get("score")) <= 5]
        lines = [f"تقييمات الدعم: {len(scores)}",
                 f"المتوسط: {round(sum(scores)/len(scores),1) if scores else '-'}"]
        title = "تقييمات الدعم"
    elif kind == "surveys":
        chans = [c for c in cols["channels"]
                 if c.get("satisfaction_monthly")]
        lines = [f"قنوات مفعلة استبيان رضا شهري: {len(chans)}"] + [
            f"- {core.strip_emojis(str(c.get('title') or 'قناة'))}"
            for c in chans] + [
            "", "نتائج التصويت نفسها تظهر في منشور الاستطلاع "
            "في كل قناة، ولا يخزنها البوت مركزيًا."]
        title = "استبيانات الرضا مجمعة"
    elif kind == "broadcasts":
        doc = store.get("settings", "broadcast_archive") or {}
        entries = [e for e in reversed(
            doc.get("entries") if isinstance(
                doc.get("entries"), list) else [])
            if isinstance(e, dict)]
        lines = [f"- {_fmt_date(e.get('at'))} | جمهور "
                 f"{e.get('audience')} | وصل {e.get('sent')} وفشل "
                 f"{e.get('failed')} | المستلمون: "
                 f"{', '.join(str(r) for r in (e.get('recipients') or [])[:20])}"
                 f" | {str(e.get('text') or '')[:100]}"
                 for e in entries]
        title = "أرشيف البثوث ومن وصلته"
    elif kind == "actionlog":
        doc = store.get("settings", "owner_action_log") or {}
        entries = [e for e in reversed(
            doc.get("entries") if isinstance(
                doc.get("entries"), list) else [])
            if isinstance(e, dict)]
        lines = [f"- {_fmt_date(e.get('at'))} | {e.get('action')} "
                 f"{e.get('detail') or ''}" for e in entries]
        title = "سجل إجراءات المالك"
    else:
        return await show_owner_dashboard(update, context)
    await _owner_page(update, context, title, lines, page,
                      f"ownl:{kind}", extra_rows=extra)


async def owner_weekly_report(update, context):
    if not _is_owner(update):
        return await deny(update, context)
    snap = await owner_snapshot()
    cols, d = snap["collections"], snap["dashboard"]
    now = datetime.now(timezone.utc)
    cut = now - timedelta(days=7)
    rev = sum(core.safe_int(p.get("stars") or 0) for p in cols["payments"]
              if not p.get("manual")
              and (core.parse_iso(p.get("paid_at")) or cut) >= cut)
    lines = ["تقرير أسبوعي", f"حتى {_fmt_date(core.iso(now))}", "",
             f"المستخدمون: {d['total_users']} (جدد 7 أيام: "
             f"{d['new_users_7d']})",
             f"مدفوع فعال: {d['active_paid']} "
             f"(التحويل {d['conversion_rate']}%)",
             f"إيرادات 7 أيام: {rev} نجمة ≈ {rev * _STAR_SAR:.1f} "
             "ريال تقديريًا",
             f"القنوات: {d['channels']} | منشورات مجدولة: "
             f"{d['posts']['pending']} | منشورة: "
             f"{d['posts']['published']}", "", "المستخدمون:"]
    for u in snap["users"]:
        lines.append(f"{u['id']},{u.get('username') or ''},"
                     f"{u['plan']},{u['channels_count']},"
                     f"{u['first_seen']},{u['last_seen']}")
    await context.bot.send_document(
        update.effective_chat.id,
        document=io.BytesIO("\n".join(lines).encode("utf-8-sig")),
        filename=f"weekly-report-{now:%Y%m%d}.txt",
        caption="التقرير الأسبوعي: مستخدمون وإيرادات ونمو.")
    _owner_log("تقرير أسبوعي")
    await render(update, context, "أرسلت التقرير الأسبوعي فوق.",
                 reply_markup=back_markup("owner_group:money"),
                 fresh=True)


async def owner_backup(update, context):
    if not _is_owner(update):
        return await deny(update, context)
    import json as _json
    snap = await owner_snapshot()
    data = {k: v for k, v in snap["collections"].items()}
    payload = _json.dumps(data, ensure_ascii=False, default=str)
    await context.bot.send_document(
        update.effective_chat.id,
        document=io.BytesIO(payload.encode("utf-8")),
        filename=f"bot-backup-{datetime.now():%Y%m%d-%H%M}.json",
        caption="نسخة احتياطية عند الطلب. فيها بيانات مستخدمين، "
                "احفظها في مكان آمن ولا تشاركها.")
    _owner_log("نسخة احتياطية")
    await render(update, context, "أرسلت النسخة الاحتياطية فوق.",
                 reply_markup=back_markup("owner_group:money"),
                 fresh=True)


async def owner_winback(update, context, confirm=False):
    if not _is_owner(update):
        return await deny(update, context)
    snap = await owner_snapshot()
    now = datetime.now(timezone.utc)
    rows = [u for u in snap["users"]
            if core.parse_iso(u["last_seen"])
            and core.parse_iso(u["last_seen"]) < now - timedelta(days=30)
            and not u.get("banned") and u["id"] not in OWNER_IDS]
    if not confirm:
        await render(update, context,
                     f"رسالة استرجاع إلى {len(rows)} مستخدم خامل "
                     "من شهر. لن ترسل إلا بتأكيدك الآن.",
                     reply_markup=InlineKeyboardMarkup([
                         [InlineKeyboardButton(
                             "تأكيد الإرسال",
                             callback_data="ownl:winback_do")],
                         [InlineKeyboardButton(
                             "إلغاء", callback_data="ownl:inactive:0")]]))
        return
    sent = failed = 0
    for u in rows:
        await send_pace(u["id"])
        try:
            await context.bot.send_message(
                u["id"], "اشتقنا لك. بوت النشر التلقائي صار فيه "
                "حماية وإدارة وإعلانات أكثر، وقنواتك ومنشوراتك "
                "محفوظة كما هي. افتح البوت وجرّب الجديد.")
            sent += 1
        except TelegramError:
            failed += 1
    _owner_log("رسالة استرجاع", f"نجح {sent} فشل {failed}")
    await render(update, context,
                 f"أرسلت الاسترجاع: نجح {sent} | فشل {failed}.",
                 reply_markup=back_markup("ownl:inactive:0"))


async def churn_reason_chosen(update, context, key):
    if key not in dict(CHURN_REASONS):
        return
    uid = update.effective_user.id
    doc = store.get("settings", "churn_reasons") or {
        "id": "churn_reasons", "entries": []}
    entries = [e for e in (doc.get("entries")
                           if isinstance(doc.get("entries"), list)
                           else [])
               if isinstance(e, dict)
               and e.get("user_id") != uid][-499:]
    entries.append({"user_id": uid, "reason": key,
                    "at": core.iso(datetime.now(timezone.utc))})
    doc["entries"] = entries
    store.put("settings", "churn_reasons", doc)
    await render(update, context, "شكرًا، وصلنا سببك.",
                 reply_markup=BACK)




_CONTROLS_CACHE = {"at": 0.0, "data": None}


def owner_controls() -> dict:
    import time as _t
    if _CONTROLS_CACHE["data"] is not None and \
            _t.monotonic() - _CONTROLS_CACHE["at"] < 30:
        return _CONTROLS_CACHE["data"]
    doc = _tap_get("settings", "owner_controls") or {}
    if not isinstance(doc, dict):
        doc = {}
    fair = core.safe_float(doc.get("fair_multiplier"), 1.0)
    result = {
            "registrations_open": core.safe_bool(
                doc.get("registrations_open", True), True),
            "maintenance": core.safe_bool(doc.get("maintenance")),
            "maintenance_msg": str(doc.get("maintenance_msg") or
                                   "البوت في صيانة مؤقتة، نرجع قريبًا."),
            "pause_publishing": core.safe_bool(
                doc.get("pause_publishing")),
            "fair_multiplier": fair if 0 < fair <= 10 else 1.0,
            "growth_threshold": max(
                1, core.safe_int(doc.get("growth_threshold"), 20)
                or 20)}
    _CONTROLS_CACHE["at"] = _t.monotonic()
    _CONTROLS_CACHE["data"] = result
    return result


def _save_controls(**kw):
    doc = store.get("settings", "owner_controls") or {
        "id": "owner_controls"}
    doc.update(kw)
    store.put("settings", "owner_controls", doc)
    _CONTROLS_CACHE["data"] = None
    _GATE_CACHE.clear()
    _owner_log("ضبط تحكم المالك", str(kw)[:150])
    return owner_controls()


_GATE_CACHE = {}


def _gate_message_inner(uid, is_new=False):
    """Maintenance / closed registration / temporary suspension.
    Owner is never gated."""
    if uid in OWNER_IDS:
        return None
    doc = _tap_get("users", uid) or {}
    until = core.parse_iso(doc.get("suspended_until") or "")
    if until and until > datetime.now(timezone.utc):
        return ("حسابك معلق مؤقتًا حتى "
                f"{_fmt_date(doc.get('suspended_until'))}.")
    c = owner_controls()
    if c["maintenance"]:
        return c["maintenance_msg"]
    if is_new and not c["registrations_open"]:
        return ("التسجيلات الجديدة موقوفة مؤقتًا. "
                "جرّب لاحقًا، وشكرًا لاهتمامك.")
    return None


def gate_message(uid, is_new=False):
    import time as _t
    if uid in OWNER_IDS:
        return None
    hit = _GATE_CACHE.get(uid)
    if hit and _t.monotonic() - hit[0] < 30 and not is_new:
        return hit[1]
    result = _gate_message_inner(uid, is_new)
    _GATE_CACHE[uid] = (_t.monotonic(), result)
    return result


async def show_owner_controls(update, context, notice=""):
    if not _is_owner(update):
        return await deny(update, context)
    c = owner_controls()
    def st(v):
        return "مفعّل" if v else "معطّل"
    lines = ["تحكم المالك", ""]
    if notice:
        lines += [notice, ""]
    lines += [
        f"التسجيلات الجديدة: {'مفتوحة' if c['registrations_open'] else 'موقوفة مؤقتًا'}",
        f"وضع الصيانة: {st(c['maintenance'])}",
        f"رسالة الصيانة: {c['maintenance_msg']}",
        f"إيقاف النشر المجدول: {st(c['pause_publishing'])}",
        f"مضاعف حدود الاستخدام العامة: {c['fair_multiplier']}x",
        f"تنبيه نمو غير معتاد عند: {c['growth_threshold']} "
        "مستخدم جديد في ساعة",
        "", "كل إجراء واسع يطلب تأكيدك قبل تنفيذه."]
    rows = [
        [InlineKeyboardButton(
            "إيقاف التسجيلات" if c["registrations_open"]
            else "فتح التسجيلات",
            callback_data="ownc:confirm:registrations")],
        [InlineKeyboardButton(
            "إيقاف وضع الصيانة" if c["maintenance"]
            else "تفعيل وضع الصيانة",
            callback_data="ownc:confirm:maintenance")],
        [InlineKeyboardButton(
            "استئناف النشر" if c["pause_publishing"]
            else "إيقاف النشر مؤقتًا",
            callback_data="ownc:confirm:publishing")],
        [InlineKeyboardButton("حدود الاستخدام: نصف",
                              callback_data="ownc:fair:0.5"),
         InlineKeyboardButton("حدود الاستخدام: طبيعي",
                              callback_data="ownc:fair:1")],
        [InlineKeyboardButton("حدود الاستخدام: ضعف",
                              callback_data="ownc:fair:2"),
         InlineKeyboardButton("أرشيف البثوث",
                              callback_data="ownl:broadcasts:0")],
        [InlineKeyboardButton("الرجوع",
                              callback_data="owner_group:system")]]
    await render(update, context, "\n".join(lines),
                 reply_markup=InlineKeyboardMarkup(rows))


async def owner_control_action(update, context, action, arg=""):
    if not _is_owner(update):
        return await deny(update, context)
    c = owner_controls()
    if action == "confirm":
        labels = {"registrations": "تغيير حالة التسجيلات الجديدة",
                  "maintenance": "تغيير وضع الصيانة",
                  "publishing": "تغيير إيقاف النشر المجدول"}
        await render(update, context,
                     f"تأكيد: {labels.get(arg, arg)}؟ "
                     "ذا إجراء واسع على كل المستخدمين.",
                     reply_markup=InlineKeyboardMarkup([
                         [InlineKeyboardButton(
                             "تأكيد التنفيذ",
                             callback_data=f"ownc:do:{arg}")],
                         [InlineKeyboardButton(
                             "إلغاء", callback_data="ownc:menu")]]))
        return
    if action == "do":
        if arg == "registrations":
            _save_controls(
                registrations_open=not c["registrations_open"])
        elif arg == "maintenance":
            _save_controls(maintenance=not c["maintenance"])
        elif arg == "publishing":
            _save_controls(pause_publishing=not c["pause_publishing"])
        return await show_owner_controls(update, context, "تم التنفيذ.")
    if action == "fair":
        try:
            value = float(arg)
        except ValueError:
            value = 1
        if value not in (0.5, 1.0, 2.0):
            value = 1.0
        _save_controls(fair_multiplier=value)
        return await show_owner_controls(update, context, "تم الضبط.")
    return await show_owner_controls(update, context)


async def owner_suspend(update, context, uid, days=None):
    if not _is_owner(update):
        return await deny(update, context)
    if uid in OWNER_IDS:
        return await show_owner_user_card(update, context, uid)
    if days is None:
        rows = [[InlineKeyboardButton(
            f"تعليق {d} يوم" if d == 1 else f"تعليق {d} أيام",
            callback_data=f"ownc:suspend_do:{uid}:{d}")]
            for d in (1, 7, 30)]
        rows.append([InlineKeyboardButton(
            "رفع التعليق", callback_data=f"ownc:suspend_do:{uid}:0")])
        rows.append([InlineKeyboardButton(
            "الرجوع", callback_data=f"owner_user:{uid}")])
        await render(update, context, "تعليق مؤقت للمستخدم، اختر المدة:",
                     reply_markup=InlineKeyboardMarkup(rows))
        return
    doc = store.get("users", str(uid)) or {"id": str(uid),
                                           "user_id": uid}
    doc["suspended_until"] = (
        core.iso(datetime.now(timezone.utc) + timedelta(days=days))
        if days else "")
    store.put("users", str(uid), doc)
    _owner_log("تعليق مؤقت", f"{uid} {days} يوم")
    await show_owner_user_card(
        update, context, uid,
        notice="تم التعليق المؤقت." if days else "رُفع التعليق.")


async def growth_alert_check(app):
    _bal = sum(core.safe_int(x.get("stars"))
               for x in store.list("payments")
               if not x.get("manual"))
    if _bal >= 1000:
        _wm = store.get("settings", "withdraw_alert") or {
            "id": "withdraw_alert", "level": 0}
        _level = _bal // 1000
        if _level > core.safe_int(_wm.get("level") or 0):
            _wm["level"] = _level
            store.put("settings", "withdraw_alert", _wm)
            await notify_owners(
                app.bot,
                f"رصيد النجوم المسجل {_bal} نجمة، بلغ حد السحب "
                "الأدنى 1000 نجمة.",
                "owner_alerts")
    c = owner_controls()
    cut = datetime.now(timezone.utc) - timedelta(hours=1)
    new = [u for u in store.list("users")
           if (core.parse_iso(u.get("first_seen")) or cut) >= cut]
    if len(new) < c["growth_threshold"]:
        return
    marker = store.get("settings", "growth_alert") or {
        "id": "growth_alert", "day": ""}
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if marker.get("day") == today:
        return
    marker["day"] = today
    store.put("settings", "growth_alert", marker)
    await notify_owners(
        app.bot,
        f"تنبيه نمو غير معتاد: {len(new)} مستخدم جديد في ساعة "
        f"واحدة (الحد {c['growth_threshold']}).",
        "owner_alerts")


# ---------------------------------------------------------- devtools
# Hidden owner-only command: /devtools is NOT in the /start menu and
# NOT in the Telegram "/" command menu (setMyCommands). Only the
# owner (AUTOMATION_OWNER_IDS) can open it; admins cannot.
def devtools_menu(settings: dict | None = None) -> InlineKeyboardMarkup:
    settings = settings or dict(DEFAULT_USER_SETTINGS)
    rows = [
        [InlineKeyboardButton("حالة النظام", callback_data="dev:status"),
         InlineKeyboardButton("آخر الأخطاء", callback_data="dev:failures")],
        [InlineKeyboardButton("تحديث قائمة الأوامر",
                              callback_data="dev:commands"),
         InlineKeyboardButton("فحص الصحة", callback_data="dev:health")],
        [InlineKeyboardButton("تشغيل النشر المستحق",
                              callback_data="dev:publish_due"),
         InlineKeyboardButton("تنبيه تجريبي", callback_data="dev:test_alert")],
        [InlineKeyboardButton("إعلان موجه",
                              callback_data="owner_broadcast"),
         InlineKeyboardButton("سجل الإعلانات",
                              callback_data="ownl:broadcasts:0")],
        [InlineKeyboardButton("الرجوع", callback_data="home")],
    ]
    return reflow_markup(InlineKeyboardMarkup(rows),
                         settings.get("appearance_layout", "balanced"))


def _strong_used_today() -> int:
    """Today's strong-request counter, read-only and bounded.

    Malformed stored values never break devtools or inflate the
    display beyond a sane bound."""
    try:
        doc = store.get("ai_usage", _strong_day_id()) or {}
    except Exception:
        return 0
    return max(0, min(999, core.safe_int(doc.get("strong_count") or 0)))


def dev_today_lines(users) -> str:
    """Today's additions at a glance, owner-only, no secrets."""
    used = _strong_used_today()
    limit = ai_assistant.STRONG_DAILY_LIMIT
    first_use = sum(1 for u in users
                    if isinstance(u, dict) and u.get("first_use_at"))
    try:
        setup_count = len(store.list("setup_requests"))
    except Exception:
        setup_count = 0
    gate = " و".join("@" + ch["username"]
                      for ch in core.FORCED_JOIN_CHANNELS)
    caps = ai_assistant.MONTHLY_CREDIT_LIMITS
    return (
        "\nإضافات اليوم:\n"
        f"الطلبات المعقدة (فلاش قوي): للمشتركين فقط | "
        f"المستعمل اليوم {used}/{limit} | "
        f"المتبقي {max(0, limit - used)}"
        + (" | متوقف اليوم لبلوغ الحد" if used >= limit else "")
        + "\n"
        f"بوابة قنواتنا: بعد أول استخدام حقيقي | {gate} | "
        f"أكملوا أول استخدام: {first_use}\n"
        "خدمة إعداد قناة كاملة: "
        + ("ظاهرة" if core.SETUP_SERVICE_VISIBLE
           else "مخفية مؤقتًا")
        + f" | طلبات مسجلة: {setup_count}\n"
        f"سعة الطلبات الذكية شهريًا: مجاني {caps['free']} | "
        f"أساسية {caps['basic']} | احترافية {caps['pro']} | "
        f"فرق {caps['teams']} | وكالات {caps['agency']}\n")


def dev_health_text() -> str:
    """Comprehensive owner health check: scheduler, store, Gemini."""
    payload = health_payload()
    age = payload.get("scheduler_age_seconds")
    scheduler = ("لم ينبض بعد" if age is None else
                 f"ينبض، آخر نبضة قبل {age} ثانية"
                 + (" (متأخر)" if age > 90 else ""))
    used = _strong_used_today()
    return (
        "فحص الصحة الشامل:\n"
        f"الحالة: {'سليم' if payload['ok'] else 'فيه عطل'} | "
        f"النسخة: {payload['build']}\n"
        f"المجدول: {scheduler}\n"
        f"التخزين: {payload['store']}\n"
        "جيماني: " + ("المفتاح مضبوط" if ai_assistant.api_key()
                       else "المفتاح غير مضبوط")
        + f" | النموذج: {ai_assistant.model_name()} | "
        f"البديل: {ai_assistant.GEMINI_FALLBACK_MODEL}\n"
        f"الفلاش القوي اليوم: {used}/"
        f"{ai_assistant.STRONG_DAILY_LIMIT} للمشتركين فقط\n"
        f"آخر خطأ جيماني: {ai_assistant.last_error_text()}")


def dev_status_text() -> str:
    uptime = datetime.now(timezone.utc) - STARTED_AT
    hours, rem = divmod(int(uptime.total_seconds()), 3600)
    minutes = rem // 60
    lists = {name: _tap_list(name) for name in
             ("users", "channels", "posts", "logs", "payments",
              "subscriptions", "templates", "media")}
    counts = {name: len(docs) for name, docs in lists.items()}
    pending = sum(1 for post in lists["posts"]
                  if post.get("status") == "pending")
    failed = sum(1 for log in lists["logs"]
                 if log.get("status") == "failed")
    tap = _TAP_STATS
    return (
        "أدوات المطور\n\n"
        f"النسخة: {BUILD_ID}\n"
        f"مدة التشغيل: {hours} ساعة و{minutes} دقيقة\n"
        f"آخر ضغطة زر: {tap['last_ms']:.0f}ms "
        f"({tap['last_head'] or '-'}) | متوسط: {tap['avg_ms']:.0f}ms | "
        f"أبطأ: {tap['slowest_ms']:.0f}ms | ضغطات: {tap['count']}\n"
        f"قراءات آخر ضغطة: من Firestore "
        f"{tap['last_cache_misses']} | من الكاش "
        f"{tap['last_cache_hits']}\n"
        f"التخزين: {store.backend}\n"
        "الوسائط: " + ("Firebase Storage" if media_storage.enabled
                       else "معرف تلجرام file_id") + "\n"
        f"المنطقة الزمنية: {TZ_NAME}\n"
        "المساعد الذكي: " + ("مفعّل (GEMINI_API_KEY مضبوط)"
                             if ai_assistant.api_key()
                             else "غير مفعّل (GEMINI_API_KEY غير مضبوط)")
        + "\n"
        f"نموذج Gemini: {ai_assistant.model_name()} "
        f"(بديل: {ai_assistant.GEMINI_FALLBACK_MODEL})\n"
        f"آخر خطأ Gemini: {ai_assistant.last_error_text()}\n"
        f"المالكون المضبوطون: {len(OWNER_IDS)}\n"
        f"المستخدمون: {counts['users']} | القنوات: {counts['channels']}\n"
        f"المنشورات: {counts['posts']} (مجدول قادم: {pending})\n"
        f"سجل النشر: {counts['logs']} (فاشل: {failed})\n"
        f"الاشتراكات: {counts['subscriptions']} | "
        f"الدفعات: {counts['payments']}\n"
        f"القوالب: {counts['templates']} | الوسائط: {counts['media']}\n"
        + dev_today_lines(lists["users"])
        + "الأوامر: " + " ".join("/" + c for c, _ in BOT_COMMANDS["ar"])
        + " و/devtools (مخفي)")


def dev_failures_text(limit: int = 10) -> str:
    failed = [log for log in store.list("logs")
              if log.get("status") == "failed"]
    failed.sort(key=lambda l: l.get("published_at") or "", reverse=True)
    if not failed:
        return "أدوات المطور\n\nلا توجد أخطاء نشر مسجلة."
    lines = ["أدوات المطور", "", f"آخر {min(limit, len(failed))} أخطاء:"]
    for log in failed[:limit]:
        when = core.format_dt(log.get("published_at"), TZ_NAME) \
            if log.get("published_at") else "-"
        error = core.strip_emojis(str(log.get("error") or "-"))[:160]
        lines.append(f"- {when} | {log.get('channel_title') or 'قناة'}"
                     f"\n  {error}")
    return "\n".join(lines)[:3500]


async def show_devtools(update, context, notice: str = "",
                        fresh: bool = False):
    if user_role(update.effective_user.id) != "owner":
        return await deny(update, context)
    settings = get_user_settings(update.effective_user.id)
    text = dev_status_text()
    if notice:
        text = notice + "\n\n" + text
    await render(update, context, text,
                 reply_markup=devtools_menu(settings),
                 fresh=fresh or update.callback_query is None)


async def cmd_devtools(update: Update, context):
    """Hidden /devtools command, owner only, not in any menu."""
    track_user(update)
    await show_devtools(update, context)


async def on_devtools_action(update, context, action: str):
    if user_role(update.effective_user.id) != "owner":
        return await deny(update, context)
    if action == "status":
        await show_devtools(update, context)
    elif action == "failures":
        settings = get_user_settings(update.effective_user.id)
        await render(update, context, dev_failures_text(),
                     reply_markup=devtools_menu(settings))
    elif action == "commands":
        try:
            await setup_bot_commands(context.bot)
            notice = "حدّثت قائمة أوامر تلجرام."
        except TelegramError as exc:
            notice = f"فشل تحديث قائمة الأوامر: {exc}"
        await show_devtools(update, context, notice=notice)
    elif action == "health":
        await show_devtools(update, context,
                            notice=dev_health_text())
    elif action == "publish_due":
        await publish_due(context.application)
        await show_devtools(update, context,
                            notice="شغّلت فحص النشر المستحق الآن.")
    elif action == "test_alert":
        await context.bot.send_message(
            update.effective_user.id,
            "تنبيه تجريبي من أدوات المطور: التنبيهات تعمل.")
        await show_devtools(update, context,
                            notice="أرسلت تنبيهًا تجريبيًا لحسابك.",
                            fresh=True)
    else:
        await show_devtools(update, context)


# ---------------------------------------------------------------- menus
def main_menu(role: str | None, lang: str = "ar",
              settings: dict | None = None) -> InlineKeyboardMarkup:
    settings = settings or dict(DEFAULT_USER_SETTINGS)
    clear = settings.get("label_style") == "clear"
    def label(short_ar, short_en, clear_ar, clear_en):
        return tr(lang, clear_ar if clear else short_ar,
                  clear_en if clear else short_en)
    rows = [
        [InlineKeyboardButton(label("القنوات والمجموعات",
                                    "Channels & groups",
                                    "إدارة القنوات والمجموعات",
                                    "Manage channels & groups"),
                              callback_data="channels"),
         InlineKeyboardButton(label("جدولة منشور", "Schedule a post",
                                    "جدولة منشور جديد",
                                    "Schedule a new post"),
                              callback_data="schedule")],
        [InlineKeyboardButton(label("دفعة صور/وسائط", "Photo/media batch",
                                    "إرسال دفعة وسائط",
                                    "Send a media batch"),
                              callback_data="batch"),
         InlineKeyboardButton(label("مكتبة الوسائط", "Media library",
                                    "فتح مكتبة الوسائط",
                                    "Open media library"),
                              callback_data="media")],
        [InlineKeyboardButton(label("القوالب", "Templates",
                                    "إدارة القوالب", "Manage templates"),
                              callback_data="templates"),
         InlineKeyboardButton(label("المجدولة", "Scheduled",
                                    "المنشورات المجدولة",
                                    "Scheduled posts"),
                              callback_data="pending")],
    ]
    # /start stays core-only. Help, terms, privacy, settings,
    # language, log and statistics live only in Telegram's "/"
    # command menu; owner/admin settings live inside Settings.
    ads = ads_url()
    rows.append([
        InlineKeyboardButton(label("الاشتراك", "Subscription",
                                    "الاشتراك والخطط",
                                    "Subscription and plans"),
                              callback_data="plans"),
        InlineKeyboardButton(label("للإعلانات", "For advertising",
                                    "الإعلانات", "Advertising"),
                              url=ads) if ads else
        InlineKeyboardButton(label("للإعلانات", "For advertising",
                                    "الإعلانات", "Advertising"),
                              callback_data="ads"),
    ])
    # Last row under the eight core buttons: the direct request
    # entry, labelled with Khaled's line, beside the guide channel
    # button Khaled asked to show on /start itself. Sharing one row
    # keeps the main screen at five rows with no extra crowding.
    # Tapping describe only explains with examples; users can also
    # just type or send a photo with their request in chat.
    last_row = [InlineKeyboardButton(
        label("اوصف للبوت ما تريد", "Describe what you want",
              "اوصف للبوت ما تريد وينفذه لك",
              "Describe what you want and it is done"),
        callback_data="ai")]
    if GUIDE_CHANNEL:
        last_row.append(InlineKeyboardButton(
            tr(lang, "قناة الشرح والتحديثات",
               "Guide & updates"),
            url=f"https://t.me/{GUIDE_CHANNEL}"))
    rows.append(last_row)
    return reflow_markup(InlineKeyboardMarkup(rows),
                         settings.get("appearance_layout", "balanced"))


def main_menu_for(user_id: int) -> InlineKeyboardMarkup:
    settings = get_user_settings(user_id)
    return main_menu(user_role(user_id), settings["language"], settings)


BACK = back_markup()


async def show_home(update: Update, context: ContextTypes.DEFAULT_TYPE,
                    notice: str = ""):
    clear_state(context)
    fresh = update.callback_query is None
    uid = update.effective_user.id
    settings = get_user_settings(uid)
    lang = settings["language"]
    role = user_role(uid)
    plan = user_plan(uid)
    plan_names_en = {"free": "Free", "basic": "Basic",
                     "pro": "Professional", "teams": "Teams",
                     "agency": "Agency"}
    if role == "owner":
        plan_name = tr(lang, "مالك، كل الميزات بدون حدود",
                       "Owner, all features unlimited")
    elif role == "admin":
        plan_name = tr(lang, "مسؤول البوت، كل الميزات بدون حدود",
                       "Bot operator, all features unlimited")
    else:
        plan_name = (plan_names_en.get(plan, plan) if lang == "en"
                     else core.plan_limits(plan)["name"])
    title = tr(lang, "بوت أتمتة القنوات", "Channel Automation Bot")
    # Khaled: the bot's own guide channel must show on /start itself,
    # as one clear line (the @username is tappable in Telegram) plus
    # the button in the last menu row. Hidden entirely if unset or
    # invalid, so no broken link ever shows.
    guide_line = ""
    if GUIDE_CHANNEL:
        guide_line = tr(
            lang,
            f"شرح كامل بالأمثلة وتحديثات البوت في قناة الشرح "
            f"والتحديثات: @{GUIDE_CHANNEL}\n",
            f"Full guide with examples and bot updates in the guide "
            f"and updates channel: @{GUIDE_CHANNEL}\n")
    if settings.get("appearance_style") == "minimal":
        body = guide_line + tr(lang, f"خطتك: {plan_name}",
                               f"Your plan: {plan_name}")
    else:
        body = tr(lang,
                  "جدولة منشورات، دفعات صور يومية، قوالب، مكتبة وسائط.\n"
                  "أو اوصف للبوت ما تريد مباشرة في المحادثة، "
                  "وينفذه لك بعد تأكيدك.\n"
                  "المساعدة والإعدادات والشروط والسجل والإحصائيات "
                  "تلقاها في زر الأوامر / تحت.\n",
                  "Schedule posts, daily photo batches, templates, "
                  "and a media library.\n"
                  "Help, settings, terms, log, and statistics are in "
                  "the / command menu below.\n") + guide_line + tr(
                  lang,
                  f"خطتك: {plan_name}",
                  f"Your plan: {plan_name}")
    text = styled_text(title, body, settings)
    if notice:
        text = notice + "\n\n" + text
    await render(update, context, text,
                 reply_markup=main_menu(role, lang, settings),
                 fresh=fresh)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _record_ui_update(update, context):
        return  # a newer tap/screen already superseded this /start
    doc, _is_new = await track_and_notify(update, context)
    inviter = parse_invite_arg(getattr(context, "args", None))
    if _is_new and inviter and inviter != update.effective_user.id \
            and not doc.get("invited_by") \
            and store.get("users", str(inviter)) \
            and not is_banned(inviter) \
            and not store.get("invite_claims",
                              str(update.effective_user.id)):
        doc["invited_by"] = inviter
        doc["invited_at"] = core.iso(datetime.now(timezone.utc))
        store.put("users", str(update.effective_user.id), doc)
    if is_banned(update.effective_user.id):
        await show_banned(update, context)
        return
    _gate = gate_message(update.effective_user.id,
                         is_new=not doc.get("welcomed"))
    if _gate:
        await render(update, context, _gate, fresh=True)
        return
    # First entry: the simple intro comes before the forced-join
    # gate. It is shown once; tapping Start now (or a later /start)
    # goes through ensure_access as usual.
    if not doc.get("welcomed"):
        await show_welcome(update, context)
        return
    if not await ensure_access(update, context):
        return
    await show_home(update, context)


async def cmd_myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await render(update, context, f"رقمك: {update.effective_user.id}",
                 reply_markup=BACK, fresh=True)


def help_menu(lang: str = "ar",
              settings: dict | None = None) -> InlineKeyboardMarkup:
    settings = settings or dict(DEFAULT_USER_SETTINGS)
    contact = contact_url()
    rows = []
    if GUIDE_CHANNEL:
        rows.append([InlineKeyboardButton(
            tr(lang, "قناة الشرح والتحديثات",
               "Guide and updates channel"),
            url=f"https://t.me/{GUIDE_CHANNEL}")])
    rows.append([InlineKeyboardButton(
        tr(lang, "شرح الاستخدام", "How to use"),
        callback_data="help_guide")])
    rows.append([
        InlineKeyboardButton("فهرس الشرح", callback_data="jb:index"),
        InlineKeyboardButton("الدعم والبلاغات",
                             callback_data="jb:support")])
    rows.append([
        InlineKeyboardButton("تحذيرات أمنية",
                             callback_data="jb:security"),
        InlineKeyboardButton("تواصل معنا", url=contact) if contact else
        InlineKeyboardButton("تواصل معنا", callback_data="contact")])
    rows.append([
        InlineKeyboardButton("بحث في الشرح",
                             callback_data="guide_search"),
        InlineKeyboardButton("عندي مشكلة",
                             callback_data="diagnose")])
    rows.append([
        InlineKeyboardButton("جولة تعريفية",
                             callback_data="tour"),
        InlineKeyboardButton("حالة الخدمة",
                             callback_data="service_status")])
    rows.append([InlineKeyboardButton("الرجوع", callback_data="home")])
    return reflow_markup(InlineKeyboardMarkup(rows),
                         settings.get("appearance_layout", "balanced"))



GUIDE_TOPICS = [
    ("معنى الجدولة والأتمتة",
     "الجدولة: تجهّز المنشور الآن وتختار وقت نشره، فينشره "
     "البوت في ذلك الوقت دون حضورك. مثال: تجهّز منشور الغد "
     "اليوم، فيظهر غدًا 8 مساءً.\n"
     "الأتمتة: تجعل الأعمال المتكررة تتم وحدها وفق قواعد "
     "تضعها مرة واحدة. مثال: دفعة صور تُنشر صورة كل يوم، "
     "وحماية تحذف الروابط المخالفة تلقائيًا."),
    ("جدولة منشور", "جدولة منشور: القنوات ثم جدولة منشور، "
     "اختر القناة والوقت والمحتوى، أو اكتب طلبك مباشرة."),
    ("حماية النقاش", "حماية النقاش: /protection ثم حماية مجموعة "
     "النقاش، والبوت لازم مشرف في المجموعة."),
    ("الاشتراك والخطط", "الاشتراك: زر الاشتراك يعرض الخطط "
     "والسنوي المخفض وباقة الوكالات وهدية الاشتراك."),
    ("سوق الإعلانات", "سوق الإعلانات المضمون: لوحة القناة ثم "
     "سوق الإعلانات، والدفع محجوز حتى إتمام المدة والتحقق."),
    ("القوالب", "القوالب: زر القوالب لإنشاء قالب وإعادة استخدامه "
     "بمتغيرات بالأزرار."),
    ("الإحصائيات", "الإحصائيات: من لوحة القناة والإدارة، "
     "والمشاهدات اليدوية موضحة أنها من تسجيلك."),
]

TERMS_TEXT = (
    "الشروط والأحكام\n\n"
    "1. البوت أداة لجدولة ونشر محتواك في قنواتك، وأنت المسؤول عن "
    "المحتوى اللي تنشره وعن امتلاك حقوقه.\n"
    "2. ممنوع استخدام البوت في السبام أو المحتوى المخالف لأنظمة "
    "تلجرام أو القوانين المعمول بها.\n"
    "3. الاشتراكات المدفوعة بالنجوم لمدة 30 يوم، والتجديد يضيف "
    "30 يوم فوق المدة الباقية. الباقات الإضافية دفعة وحدة "
    "وما تنتهي.\n"
    "4. بعد أول استخدام، الخطة المجانية تتطلب الانضمام إلى "
    "قنواتنا لمواصلة الاستخدام، وقد تظهر فيها إعلانات. الخطة "
    "المدفوعة تعفيك من الانضمام إلى قنواتنا ومن الإعلانات.\n"
    "5. سعة الطلبات الذكية شهريًا: مجاني 10، أساسي 200، "
    "احترافي 800، فرق 2000، وكالات 5000. وحدود الخطط "
    "والاستخدام العادل مطبقة لمنع إساءة الاستخدام، "
    "ويحق لصاحب البوت إيقاف أي حساب مسيء.\n"
    "6. النشر المجدول يعتمد على توفر تلجرام والاستضافة، وقد يتأخر "
    "عند أعطال خارجة عن إرادتنا، والمنشورات المحفوظة لا تضيع.\n"
    "7. استمرارك في استخدام البوت يعني موافقتك على هذي الشروط.")
TERMS_TEXT_EN = (
    "Terms and Conditions\n\n"
    "1. The bot schedules and publishes your content to your "
    "channels. You are responsible for that content and for owning "
    "the rights to it.\n"
    "2. Do not use the bot for spam or content that violates "
    "Telegram rules or applicable law.\n"
    "3. Paid subscriptions use Telegram Stars for 30 days. Renewing "
    "adds 30 days to any remaining time. Add-on packs are one-time "
    "and never expire.\n"
    "4. After your first use, the free plan requires joining our "
    "channels to keep using it and may show ads. A paid plan means "
    "no need to join our channels and no ads.\n"
    "5. Smart requests/month: Free 10, Basic 200, Professional 800, "
    "Teams 2000, Agency 5000. Plan limits and fair-use limits "
    "prevent abuse. The bot owner may suspend abusive accounts.\n"
    "6. Scheduled publishing depends on Telegram and hosting "
    "availability and may be delayed during outages outside our "
    "control. Saved posts are not lost.\n"
    "7. Continuing to use the bot means you accept these terms.")

PRIVACY_TEXT = (
    "الخصوصية\n\n"
    "1. نحفظ فقط ما يحتاجه تشغيل البوت: رقم حسابك ومعرفك، قنواتك، "
    "منشوراتك المجدولة، قوالبك، معرفات وسائطك في تلجرام، "
    "واشتراكك وعمليات دفع النجوم وإعداداتك.\n"
    "2. البيانات محفوظة في Firebase Firestore، ولا نبيعها ولا "
    "نشاركها مع طرف ثالث للتسويق.\n"
    "3. الوسائط نفسها تبقى على خوادم تلجرام، ونحفظ معرفها "
    "فقط لإعادة نشرها لك.\n"
    "4. الدفع يتم بالنجوم داخل تلجرام، ولا نستلم ولا نحفظ بيانات "
    "بطاقتك البنكية.\n"
    "5. طلباتك بالكلام والوسائط والملفات اللي ترسلها للوصف تُعالج لتنفيذ "
    "طلبك فقط، والأرقام اللي تسجلها بنفسك (مثل المشاهدات) "
    "تنحفظ مع إحصائياتك.\n"
    "6. تقدر تصدّر بياناتك أو تحذفها من الإعدادات، أو تطلب المساعدة "
    "من زر «تواصل معنا» في المساعدة.\n"
    "7. الحماية اختيارية: إذا فعّلتها يقرأ البوت تعليقات مجموعة "
    "النقاش لحذف المخالف، ويراقب اسم العضو الجديد وبايوه عند "
    "الدخول لتنبيه الطاقم، ويحفظ سجل إجراءات الطاقم والقائمة "
    "السوداء وبلاغات الإساءة. تلجرام ما يعطي البوت عمر الحساب ولا "
    "مشاهدات المنشورات. الدعم والاقتراحات على حساب مالك البوت "
    "الشخصي من «الدعم والبلاغات» في المساعدة، وبلاغ الإساءة "
    "يبقى تذكرة داخل البوت.")
PRIVACY_TEXT_EN = (
    "Privacy\n\n"
    "1. We store only what the bot needs to work: your account ID "
    "and username, channels, scheduled posts, templates, Telegram "
    "media IDs, subscription, Stars payments, and settings.\n"
    "2. Data is stored in Firebase Firestore. We do not sell it or "
    "share it with third parties for marketing.\n"
    "3. Media files remain on Telegram servers; we store only their "
    "IDs so the bot can publish them again for you.\n"
    "4. Payment uses Telegram Stars. We never receive or store your "
    "bank card details.\n"
    "5. Your word requests and media/files you send for captions are "
    "processed only to carry out your request, and numbers you "
    "record yourself (such as views) are stored with your "
    "statistics.\n"
    "6. You can export or delete your data from Settings, or ask "
    "for help through Contact us in Help.\n"
    "7. Protection is optional: when enabled, the bot reads "
    "discussion comments to delete violations, watches a new "
    "member name and bio on join to alert staff, and stores the "
    "staff action log, blacklist, and abuse reports. Telegram "
    "does not give bots account age or post views. Support and "
    "suggestions go to the bot owner's personal account through "
    "Support and reports in Help; abuse reports stay as tickets "
    "inside the bot.")


def legal_menu(lang: str = "ar",
               settings: dict | None = None) -> InlineKeyboardMarkup:
    settings = settings or dict(DEFAULT_USER_SETTINGS)
    rows = [
        [InlineKeyboardButton("الشروط والأحكام",
                              callback_data="legal_terms"),
         InlineKeyboardButton("الخصوصية",
                              callback_data="legal_privacy")],
        [InlineKeyboardButton("الرجوع", callback_data="home")],
    ]
    return reflow_markup(InlineKeyboardMarkup(rows),
                         settings.get("appearance_layout", "balanced"))


async def show_legal(update, context):
    uid = update.effective_user.id
    settings = get_user_settings(uid)
    lang = settings["language"]
    body = tr(lang,
              "اختر الشروط والأحكام أو سياسة الخصوصية. تقدر تقراها "
              "قبل الاشتراك في الخطة المجانية أو المدفوعة.",
              "Choose the Terms and Conditions or Privacy Policy. "
              "You can read them before using the free or paid plan.")
    await render(update, context,
                 styled_text(tr(lang, "الشروط والخصوصية",
                                "Terms and Privacy"), body, settings),
                 reply_markup=legal_menu(lang, settings),
                 fresh=update.callback_query is None)


def legal_detail_menu(current: str, lang: str = "ar",
                      settings: dict | None = None) -> InlineKeyboardMarkup:
    """Only a back button under /terms and /privacy.

    Terms and privacy are separate "/" commands. Neither screen
    cross-links to the other legal page, Help, Settings, or language.
    """
    settings = settings or dict(DEFAULT_USER_SETTINGS)
    rows = [[InlineKeyboardButton("الرجوع", callback_data="home")]]
    return reflow_markup(InlineKeyboardMarkup(rows),
                         settings.get("appearance_layout", "balanced"))

async def show_terms(update, context):
    clear_if_command(update, context)
    uid = update.effective_user.id
    settings = get_user_settings(uid)
    lang = settings["language"]
    await render(update, context,
                 TERMS_TEXT_EN if lang == "en" else TERMS_TEXT,
                 reply_markup=legal_detail_menu("terms", lang, settings),
                 fresh=update.callback_query is None)


async def show_privacy(update, context):
    clear_if_command(update, context)
    uid = update.effective_user.id
    settings = get_user_settings(uid)
    lang = settings["language"]
    await render(update, context,
                 PRIVACY_TEXT_EN if lang == "en" else PRIVACY_TEXT,
                 reply_markup=legal_detail_menu("privacy", lang, settings),
                 fresh=update.callback_query is None)


def language_menu(current: str,
                  settings: dict | None = None) -> InlineKeyboardMarkup:
    settings = settings or dict(DEFAULT_USER_SETTINGS)
    current = normalize_language(current)
    rows = [[
        InlineKeyboardButton(
            "العربية" + (" (الحالية)" if current == "ar" else ""),
            callback_data="lang:ar"),
        InlineKeyboardButton(
            "English" + (" (current)" if current == "en" else ""),
            callback_data="lang:en")],
        [InlineKeyboardButton("الرجوع", callback_data="home")]]
    return reflow_markup(InlineKeyboardMarkup(rows),
                         settings.get("appearance_layout", "balanced"))


async def show_language(update, context):
    clear_if_command(update, context)
    uid = update.effective_user.id
    settings = get_user_settings(uid)
    lang = settings["language"]
    body = tr(lang,
              "اختر لغة واجهة البوت. تنحفظ لغتك في حسابك وتظهر في "
              "القوائم والأزرار والمساعدة والشروط والخصوصية والإعدادات.",
              "Choose the bot interface language. Your choice is saved "
              "to your account and used in menus, buttons, Help, "
              "Terms and Privacy, and Settings.")
    await render(update, context,
                 styled_text(tr(lang, "تغيير اللغة", "Change language"),
                             body, settings),
                 reply_markup=language_menu(lang, settings),
                 fresh=update.callback_query is None)


async def set_language(update, context, lang: str):
    uid = update.effective_user.id
    lang = normalize_language(lang)
    update_user_setting(uid, "language", lang)
    context.user_data["_language"] = lang
    await show_home(update, context, notice=tr(
        lang, "تم تغيير اللغة إلى العربية.",
        "Language changed to English."))


async def show_help(update: Update, context):
    clear_if_command(update, context)
    uid = update.effective_user.id
    settings = get_user_settings(uid)
    lang = settings["language"]
    body = tr(lang,
              "اختر شرح الاستخدام لعرض خطوات البوت بالصور والنص، "
              "أو تواصل معنا للتواصل مع صاحب البوت، أو قناة "
              "التحديثات لأخبار البوت. ساعات الدعم من 9 صباحًا "
              "إلى 11 مساءً بتوقيت السعودية.",
              "Choose How to use for picture and text steps, Contact "
              "us to reach the bot owner, or Updates channel for bot "
              "news.")
    await render(update, context,
                 styled_text(tr(lang, "المساعدة", "Help"), body, settings),
                 reply_markup=help_menu(lang, settings),
                 fresh=update.callback_query is None)


FEATURE_CATEGORIES = [
    ("word", "النشر بالكلام", "Publishing by words",
     "1. اطلب بالكلام مباشرة\n"
     "اكتب بلهجتك أو بالإنجليزية بدون أوامر، والبوت يفهم وينفذ "
     "بعد معاينة وتأكيد منك.\n"
     "مثال: «جدول ذي الصورة بكرة 8 بالليل واكتب وصف مناسب»\n\n"
     "2. إدارة المنشورات بالكلام\n"
     "حذف وتعديل وصف وتقديم وتأخير وإعادة نشر بهاشتاقات.\n"
     "مثال: «احذفها وارجع انشرها بهاشتاقات»\n\n"
     "3. تثبيت واستطلاع وتذكير\n"
     "ثبّت آخر منشور، سوّ استطلاع رأي، أو ذكّر نفسك بوقت.\n"
     "مثال: «سوّ استطلاع عن أفضل وقت للنشر وانشره»\n\n"
     "4. إيقاف واستئناف بالكلام\n"
     "أوقف النشر مدة تحددها، المجدول يتأجل ما ينحذف.\n"
     "مثال: «أوقف النشر أسبوع»\n\n"
     "5. نشر مشروط واحتفال بالمشتركين\n"
     "منشور ينزل إذا وصل المشتركون رقمًا تحدده، واحتفال "
     "تلقائي عند كل عتبة.\n"
     "مثال: «انشرها إذا وصل المشتركون 1000»\n\n"
     "6. وضع إجازة وإعلان موحد\n"
     "محتوى خفيف أقل تكرارًا والعادي يتأجل، أو إعلان واحد "
     "لكل قنواتك.\n"
     "مثال: «جدول إجازتي أسبوعين محتوى خفيف»\n\n"
     "7. منشورا احتمالين وجدولة حول حدث\n"
     "منشور فوز ومنشور خسارة جاهزان، ضغطة وحدة وقت النتيجة "
     "تنشر المختار. أو منشورات قبل مباراة وبعدها بمواعيدك.\n"
     "مثال: «جهز منشورين إذا فاز فريقي أو خسر»\n\n"
     "8. رد تعليق ينشر بعد تأكيدك\n"
     "الصق تعليقًا والبوت يكتب ردًا بأسلوبك ويعرضه، ولا ينشره "
     "إلا بضغطتك.\n"
     "مثال: «اكتب ردًا على ذا التعليق وانشره»",
     "1. Just describe what you want\n"
     "Write in your dialect or English, no commands; the bot acts "
     "after your preview and confirmation.\n"
     "Example: \"Schedule this tomorrow 8 pm, write a caption\"\n\n"
     "2. Manage posts by words\n"
     "Delete, edit captions, move earlier or later, repost with "
     "hashtags.\n"
     "Example: \"Delete it and repost with hashtags\"\n\n"
     "3. Pin, poll, and reminder\n"
     "Pin the last post, create a poll, or set yourself a reminder.\n"
     "Example: \"Make a poll about best posting time and post it\"\n\n"
     "4. Pause and resume by words\n"
     "Pause publishing for a period you choose; scheduled posts "
     "wait, they are not deleted.\n"
     "Example: \"Pause publishing for a week\"\n\n"
     "5. Conditional and milestone posts\n"
     "A post that goes out at a subscriber count you set, and an "
     "automatic celebration at every milestone.\n"
     "Example: \"Publish it when subscribers reach 1000\"\n\n"
     "6. Vacation mode and one announcement\n"
     "Light, less frequent content with regular posts postponed, "
     "or one announcement to every channel.\n"
     "Example: \"Schedule my two-week vacation, light content\"\n\n"
     "7. Two outcome posts and event scheduling\n"
     "A win post and a lose post ready; one tap at the result "
     "publishes your pick. Or posts before and after a match "
     "at your times.\n"
     "Example: \"Prepare two posts if my team wins or loses\"\n\n"
     "8. Comment reply published after your confirmation\n"
     "Paste a comment; the bot writes a reply in your style and "
     "previews it, publishing only when you tap.\n"
     "Example: \"Write a reply to this comment and publish it\""),
    ("multi", "الإدارة", "Management",
     "1. نشر واحد لعدة قنوات بأوصاف مختلفة\n"
     "صورة وحدة لقناتين أو أكثر أو كل قنواتك، لكل قناة وصفها "
     "بلغتها أو المناسب لها، بتأكيد واحد.\n"
     "مثال: «انشرها في كل قنواتي، وصف عربي ووصف إنجليزي»\n\n"
     "2. حذف وتعديل من عدة قنوات\n"
     "احذف آخر منشور أو عدّل وصفه في قناتين أو كل القنوات.\n"
     "مثال: «احذفها من القناتين»\n\n"
     "3. ترجمة قناة ونسخ جدولها\n"
     "ترجم المجدولة لقناة ثانية بنفس الأوقات أو انسخ الجدول.\n"
     "مثال: «ترجم منشوراتي للإنجليزي وحطها بقناتي الثانية»\n\n"
     "4. نسخ منشور لقناة ثانية\n"
     "من السجل بضغطة، بدون إعادة رفع أو كتابة.\n"
     "مثال: من «سجل النشر» اضغط «انشره في قناة ثانية»\n\n"
     "5. ترجمة كل المجدول في مكانه\n"
     "كل منشوراتك المجدولة تترجم للغة تختارها، نفس المنشورات "
     "والأوقات بدون نسخ لقناة ثانية.\n"
     "مثال: «غيّر لغة كل المجدول للإنجليزي»",
     "1. One post to many channels, different captions\n"
     "One photo to two or more channels, or all of them, each with "
     "its own language or fitting caption, one confirmation.\n"
     "Example: \"Post it to all my channels, Arabic and English\"\n\n"
     "2. Delete and edit across channels\n"
     "Delete the last post or edit its caption in two channels or "
     "all of them.\n"
     "Example: \"Delete it from both channels\"\n\n"
     "3. Translate a channel, copy its schedule\n"
     "Translate scheduled posts to another channel at the same "
     "times, or copy the whole schedule.\n"
     "Example: \"Translate my posts to English, second channel\"\n\n"
     "4. Copy a post to another channel\n"
     "From the log in one tap, no re-upload or rewriting.\n"
     "Example: in Publishing log tap \"Post to another channel\"\n\n"
     "5. Translate all scheduled posts in place\n"
     "Every scheduled post translated to your chosen language, "
     "same posts and times, no copy to another channel.\n"
     "Example: \"Change all scheduled posts to English\""),
    ("schedule", "الأتمتة", "Automation",
     "1. دفعات صور مرة وحدة\n"
     "ارفع صورًا كثيرة والبوت يوزعها يوميًا أو كل كم يوم، وكل "
     "صورة بوصفها.\n"
     "مثال: «جدول ذي الصور كل يوم 8 وحدة ورا الثانية»\n\n"
     "2. تكرار مرن\n"
     "يومي أو أسبوعي أو أيام مختارة أو عدة أوقات باليوم.\n"
     "مثال: «انشره كل اثنين وخميس 8 بالليل»\n\n"
     "3. بحث وتعديل مرن\n"
     "اكتب كلمة ويطلع المنشور المطابق بأزرار تعديل وحذف وتقديم "
     "وتأخير ونشر الآن.\n"
     "مثال: «احذف منشور المحرك»\n\n"
     "4. قوالب بالأزرار بدون أكواد\n"
     "العنوان والقناة والتاريخ والرقم بأزرار، والترقيم تلقائي.\n"
     "مثال: من «القوالب» اضغط «أبني قالبي بالأزرار»\n\n"
     "5. ترتيب حسب الأهمية ونسخ إعدادات قناة\n"
     "رتّب المجدولة بالأهمية بنفس المواعيد، وانسخ توقيع قناة "
     "ووقتها وقالبها لقناة ثانية.\n"
     "مثال: «رتب منشوراتي المجدولة حسب الأهمية»\n\n"
     "6. مكتبة وسائط وأزرار روابط\n"
     "كل ما ترفعه محفوظ بوصفه للبحث وإعادة الجدولة، وأزرار "
     "روابط تحت المنشور مع تحذير فقط من الرابط المريب.\n"
     "مثال: من «مكتبة الوسائط» ابحث بكلمة من الوصف\n\n"
     "7. تصنيف المكتبة ومعاينتها بصورها\n"
     "عناصرك تتصنف حسب الموضوع وتترقم بوقت إضافتها، وزر "
     "معاينة يرسل كل صورة نفسها وزر اختيار تحتها.\n"
     "مثال: «رتّب صوري حسب الموضوع»\n\n"
     "8. إنذار صمت القناة\n"
     "تنبيه إذا وقف نشر قناتك مدة تحددها، مرة وحدة لكل فترة "
     "صمت، ويوقف بالكلام.\n"
     "مثال: «نبهني إذا وقف النشر يوم»\n\n"
     "9. تجاوز السعة دون ضياع عملك\n"
     "طلبت أكثر من حدك؟ البوت يعرض كم يقدر ينفذ الآن وكم "
     "ينتظر، وتختار تنفيذ الممكن وحفظ الباقي قائمة انتظار "
     "تنفذ عند التجدد أو باقة أو ترقية، أو إلغاء. ما ينخصم "
     "عن ما لم ينفذ، ومجدولاتك تبقى تنشر.\n"
     "مثال: أرسل 15 صورة وحدك 10",
     "1. Photo batches in one go\n"
     "Upload many photos; the bot spreads them daily or every few "
     "days, each with its caption.\n"
     "Example: \"Schedule these daily at 8 pm, one after another\"\n\n"
     "2. Flexible repeats\n"
     "Daily, weekly, chosen weekdays, or several times a day.\n"
     "Example: \"Post it every Monday and Thursday 8 pm\"\n\n"
     "3. Search and flexible editing\n"
     "Type a word and get the matching post with edit, delete, "
     "move, and publish-now buttons.\n"
     "Example: \"Delete the engine post\"\n\n"
     "4. Templates by buttons, no codes\n"
     "Title, channel, date, and number as buttons; numbering is "
     "automatic.\n"
     "Example: in Templates tap \"Build my template\"\n\n"
     "5. Order by importance, copy channel settings\n"
     "Reorder scheduled posts by importance in the same slots, and "
     "copy a channel signature, time, and template to another.\n"
     "Example: \"Order my scheduled posts by importance\"\n\n"
     "6. Media library and link buttons\n"
     "Uploads kept with captions for search and rescheduling, and "
     "link buttons under posts with a warning only for suspicious "
     "links.\n"
     "Example: in Media library search a caption word\n\n"
     "7. Library classification and photo preview\n"
     "Items classified by topic and numbered with their added "
     "time; a preview button sends each photo itself with a "
     "select button under it.\n"
     "Example: \"Sort my photos by topic\"\n\n"
     "8. Channel silence alarm\n"
     "An alert if your channel stops publishing for a period "
     "you set, once per silence period, stopped by words.\n"
     "Example: \"Alert me if publishing stops for a day\"\n\n"
     "9. Over your limit, work never lost\n"
     "Asked for more than your limit? The bot shows how much "
     "runs now and how much waits; you choose run-and-queue "
     "(runs on renewal, a pack, or upgrade) or cancel. Nothing "
     "charged for what did not run; scheduled posts keep "
     "publishing.\n"
     "Example: send 15 photos with a limit of 10"),
    ("content", "الكتابة والمحتوى", "Writing and content",
     "1. وصف من محتوى الوسائط نفسها\n"
     "البوت يشوف الصورة أو الفيديو، يفرّغ الصوت، ويقرأ "
     "الملف، ويكتب وصفًا مناسبًا وهاشتاقات. الصورة بطلب "
     "واحد، والفيديو والصوت والملف تكلفتها موزونة حسب "
     "المدة أو الحجم وتظهر لك قبل التنفيذ، بما يصل إلى 10 دقائق "
     "و14 ميجا للوصف.\n"
     "مثال: «انشر ذا الفيديو واكتب الوصف اللي تشوفه مناسب»\n\n"
     "2. خطة محتوى ومحتوى موسمي\n"
     "أسبوع أو شهر منشورات مجدولة بطلب واحد، أو حزمة محتوى "
     "لأي موسم تسميه: رمضان، العيد، اليوم الوطني، العودة "
     "للمدارس، نهاية السنة، موسم رياضي أو غيره، تتخصص "
     "لقناتك وتتجدول دفعة واحدة بعد معاينتك.\n"
     "مثال: «جدول محتوى موسمي كامل للموسم الرياضي»\n\n"
     "3. إعادة صياغة وترجمة وتلخيص رابط\n"
     "صياغة جديدة، ترجمة، أو ملخص رابط ينشر في قناتك.\n"
     "مثال: «انشر ذا الرابط بملخص»\n\n"
     "4. أفكار مواضيع وردود تعليقات\n"
     "عناوين لمجال قناتك ورد بأسلوبك يعرض عليك أولًا، ولا ينشر "
     "إلا بموافقتك.\n"
     "مثال: «علّق عندي: المحتوى صار ممل، شو أرد؟»\n\n"
     "5. إعادة نشر وتدوير محتوى\n"
     "كرر منشورًا سابقًا أو جدّد صياغته من السجل.\n"
     "مثال: «كرر منشور أمس اليوم»\n\n"
     "6. اقتباس كصورة مصممة ودمج منشورين\n"
     "نصك يصير صورة بألوان قناتك بمعاينة حقيقية، ومنشوران "
     "يندمجان في واحد.\n"
     "مثال: «انشر ذا النص كصورة»\n\n"
     "7. عنوان أقوى واقتراح اليوم\n"
     "عنوان أقوى لآخر منشور يعدّله بعد تأكيدك، واقتراح وش "
     "تنشر اليوم من قناتك وجدولك.\n"
     "مثال: «قول لي وش أنشر اليوم»\n\n"
     "8. ملخص أسبوعي ونسختا مقال\n"
     "ملخص منشورات أسبوعك ينشر منشورًا واحدًا، أو مقال بنسخة "
     "مختصرة لقناة وطويلة لقناة ثانية بتأكيد واحد.\n"
     "مثال: «سوّ ملخص أسبوعي لمنشوراتي وانشره»",
     "1. Captions from the media itself\n"
     "The bot sees the photo or video, transcribes audio, and "
     "reads the file, then writes a fitting caption and "
     "hashtags. A photo costs 1 request; video, audio and "
     "files are weighted by duration or size and shown before "
     "anything runs, capped at 10 minutes and 14 MB.\n"
     "Example: \"Post this video with a fitting caption\"\n\n"
     "2. Content plan and seasonal content\n"
     "A week or month of scheduled posts in one request, or a "
     "content pack for any season you name: Ramadan, Eid, "
     "National Day, back to school, year end, a sports season "
     "or any other, customised to your channel and scheduled "
     "in one batch after your preview.\n"
     "Example: \"Schedule a full seasonal pack for the sports "
     "season\"\n\n"
     "3. Rewrite, translate, summarise a link\n"
     "Fresh wording, translation, or a link summary for your "
     "channel.\n"
     "Example: \"Post this link with a summary\"\n\n"
     "4. Topic ideas and comment replies\n"
     "Titles for your field and a suggested reply in your style, "
     "sent only if you approve.\n"
     "Example: \"Someone said my content is boring, reply?\"\n\n"
     "5. Repost and recycle content\n"
     "Repeat a past post or refresh its wording from the log.\n"
     "Example: \"Repeat yesterday's post today\"\n\n"
     "6. Quote image and merging posts\n"
     "Your text becomes a designed image in your channel colours "
     "with a real preview; two posts merge into one.\n"
     "Example: \"Post this text as an image\"\n\n"
     "7. Stronger title and today's suggestion\n"
     "A stronger title for the last post, edited after your "
     "confirmation, and what to post today from your channel and "
     "schedule.\n"
     "Example: \"Tell me what to post today\"\n\n"
     "8. Weekly summary and two article versions\n"
     "A summary of your week published as one post, or an "
     "article in a short version for one channel and long for "
     "another, one confirmation.\n"
     "Example: \"Make a weekly summary of my posts and post it\""),
    ("stats", "الإحصائيات والتقارير", "Statistics and reports",
     "1. إحصائيات مرتبة ورسم واضح\n"
     "أقسام تختار اللي يظهر منها، مختصرة أو كاملة أو قسم واحد، "
     "وتصدير ملف وصورة.\n"
     "مثال: «هات إحصائيات قناتي» أو «هاتها مختصرة»\n\n"
     "2. أفضل وقت للنشر\n"
     "اقتراح من نشاط قناتك، ويُعلن عامًا إن قلّت البيانات.\n"
     "مثال: «متى أفضل وقت أنشر؟»\n\n"
     "3. تقرير أسبوعي\n"
     "ملخص كل جمعة: نُشر والمجدول ونمو المشتركين.\n"
     "مثال: يصلك تلقائيًا، ويُوقف من الإعدادات\n\n"
     "4. سجل نشر منظم\n"
     "كل منشور بحالته ووقته وقناته، مع بحث وتصفية.\n"
     "مثال: /log\n\n"
     "5. مشاهدات وأرقام تسجلها بنفسك\n"
     "تلجرام ما يعطي المشاهدات للبوتات، فتسجلها بالكلام وتترتب "
     "مع إحصائياتك: تصحيح وحذف بمعاينة، مقارنة أسبوعين، تنبيه "
     "نزول، هدف يتابع تقدمه، تذكير أسبوعي، وأي رقم آخر مثل "
     "المبيعات.\n"
     "مثال: «مشاهدات قناتي 5000» أو «هدفي 1000 مشترك»",
     "1. Neat statistics and a clear chart\n"
     "Sections you choose to show, brief, full, or one section, "
     "plus file and image export.\n"
     "Example: \"Show my channel statistics\"\n\n"
     "2. Best posting time\n"
     "Suggested from your channel activity, declared general when "
     "data is thin.\n"
     "Example: \"When is the best time to post?\"\n\n"
     "3. Weekly report\n"
     "A Friday summary: published, scheduled, subscriber growth.\n"
     "Example: arrives automatically, switchable in Settings\n\n"
     "4. Organised publishing log\n"
     "Every post with its status, time, and channel, searchable.\n"
     "Example: /log\n\n"
     "5. Views and numbers you record yourself\n"
     "Telegram gives no views to bots, so you record them by "
     "words and they are arranged with your statistics: correct "
     "or delete with preview, compare two weeks, low alert, a "
     "tracked goal, weekly reminder, and any other number like "
     "sales.\n"
     "Example: \"My channel views 5000\" or \"My goal 1000 "
     "subscribers\""),
    ("ads", "الإعلانات", "Advertising",
     "1. سوق إعلانات مضمون\n"
     "اعرض مساحة إعلانية في قناتك بسعرك ومدتك، أو اشتر إعلانًا "
     "في قناة غيرك. موافقة صاحب القناة قبل أي دفع، والدفع "
     "بالنجوم محجوز عند البوت ولا يصله إلا بعد إتمام المدة "
     "كاملة والتحقق من بقاء الإعلان، والحذف المبكر يرد للمعلن "
     "حقه نسبيًا تلقائيًا. نسبة البوت 10% وحصة صاحب القناة "
     "90%، معروضة بشفافية قبل الدفع، وفحص يمنع إعلانات "
     "الاحتيال والروابط المختصرة.\n"
     "مثال: من لوحة قناتك اضغط «سوق الإعلانات المضمون»\n\n"
     "2. تبادل إعلاني بين قناتين\n"
     "قناتك تعلن لقناة ثانية وهي تعلن لك، بموافقة الطرفين "
     "وجدولة وحذف بعد مدة تتفقان عليها.\n"
     "مثال: من «جمهور وإعلانات» اضغط «تبادل إعلاني مع قناة»\n\n"
     "3. سعر إعلان مقترح ومراجعة أسعارك\n"
     "نطاق سعري من المشتركين والتفاعل المرصود فقط، مع السبب "
     "وتصريح إن قلّت البيانات، وبالعملة اللي تختارها من "
     "الإعدادات أو تذكرها في الطلب.\n"
     "مثال: «راجع أسعار إعلاناتي بالدولار»\n\n"
     "4. ملف تعريف للمعلنين\n"
     "نص جاهز للإرسال بأرقام حقيقية مرصودة، بلا مشاهدات مدعاة.\n"
     "مثال: «جهز ملف تعريف قناتي للمعلنين»\n\n"
     "5. مسابقات وهدايا الجمهور\n"
     "مسابقة بشروط ومدة، مشاركون من تعليقات النقاش إن وصلت "
     "للبوت، سحب موثق وفائز بعد تأكيدك وإعلان بمعاينة، وهدايا "
     "للجمهور بزر مشاركة وسحب موثق والجائزة تسلمها بنفسك.\n"
     "مثال: «سوّ مسابقة لمتابعيني» ثم «اختر فائز المسابقة»",
     "1. Guaranteed ad marketplace\n"
     "Offer ad space in your channel at your price and duration, "
     "or buy an ad in another channel. The channel owner approves "
     "before any payment; Stars stay held by the bot and reach "
     "the owner only after the full period with the ad verified "
     "still visible, and early deletion refunds the advertiser "
     "proportionally, automatically. The bot fee is 10% and the "
     "owner share 90%, shown before payment, with scam-ad and "
     "shortened-link checks.\n"
     "Example: in your channel panel tap \"Guaranteed ad "
     "marketplace\"\n\n"
     "2. Ad exchange between two channels\n"
     "Your channel promotes another and it promotes yours, with "
     "both sides approving, scheduled, and deleted after an "
     "agreed period.\n"
     "Example: in Audience and ads tap \"Ad exchange\"\n\n"
     "3. Suggested ad price and price review\n"
     "A price range from tracked subscribers and engagement "
     "only, with reasons and a thin-data note, in the currency "
     "you choose in Settings or name in the request.\n"
     "Example: \"Review my ad prices in dollars\"\n\n"
     "4. Advertiser profile\n"
     "Ready-to-send text with real tracked numbers, no claimed "
     "views.\n"
     "Example: \"Prepare my channel profile for advertisers\"\n\n"
     "5. Audience contests and giveaways\n"
     "A contest with terms and duration, participants from "
     "discussion comments when they reach the bot, a documented "
     "draw and winner after your confirmation with a previewed "
     "announcement, plus audience giveaways with a join button "
     "and documented draw; you hand over the prize yourself.\n"
     "Example: \"Run a contest for my followers\", then "
     "\"Pick the contest winner\""),
    ("plans", "الخطط والمكافآت", "Plans and rewards",
     "1. خطط بالنجوم\n"
     "طلبات ذكية شهريًا: مجاني 10، أساسي 200، احترافي 800، فرق 2000، وكالات 5000. والإحصائيات للاحترافي وفوق.\n"
     "مثال: /plans\n\n"
     "2. باقات إضافية ما تنتهي\n"
     "قناة إضافية أو منشورات أو طلبات فوق أي خطة.\n"
     "مثال: من «الاشتراك» اختر «الباقات الإضافية»\n\n"
     "3. رابط دعوة شخصي\n"
     "ادعُ أصحابك واكسب طلبات مجانية وسعة جدولة إضافية عند استخدامهم البوت.\n"
     "مثال: من «الاشتراك» انسخ رابط دعوتك\n\n"
     "4. أكواد خصم وإحالة\n"
     "خصم عند الاشتراك وعمولة للمسوّقين على المبيعات.\n"
     "مثال: عند الدفع اضغط «لديّ رمز خصم»",
     "1. Plans in Stars\n"
     "Smart requests/month: Free 10, Basic 200, Professional 800, "
     "Teams 2000, Agency 5000. Statistics for Professional "
     "and above.\n"
     "Example: /plans\n\n"
     "2. Add-on packs that never expire\n"
     "An extra channel, posts, or requests above any plan.\n"
     "Example: in Subscription choose \"Add-on packs\"\n\n"
     "3. Personal invite link\n"
     "Invite friends and earn free requests and extra post slots when they use the bot.\n"
     "Example: copy your invite link from Subscription\n\n"
     "4. Discount and referral codes\n"
     "A discount at checkout and marketer commission on sales.\n"
     "Example: at payment tap \"I have a discount code\""),
    ("safety", "الأمان والتحكم", "Safety and control",
     "1. معاينة وتأكيد قبل كل تنفيذ\n"
     "لا نشر ولا حذف إلا بعد ما تشوف وتؤكد.\n"
     "مثال: راجع المعاينة واضغط «تأكيد»\n\n"
     "2. بياناتك لك وحدك\n"
     "البوت يشتغل على قنواتك ومنشوراتك فقط، ويرفض طلبات "
     "بيانات غيرك أو مفاتيحه.\n"
     "مثال: جرّب «احذف بيانات المستخدمين» وشوف الرفض\n\n"
     "3. سلة محذوفات وتنبيهات\n"
     "المحذوف يرجع خلال 7 أيام، وتنبيه قبل المنشور المهم "
     "وعند فشل النشر.\n"
     "مثال: علّم منشورًا مهمًا عند جدولته\n\n"
     "4. تحذير الروابط المريبة\n"
     "تنبيه قبل النشر مع خيار المتابعة، بدون منع.\n"
     "مثال: رابط يشبه موقع بنك يطلع له تحذير",
     "1. Preview and confirmation first\n"
     "Nothing publishes or deletes until you see it and confirm.\n"
     "Example: review the preview and tap \"Confirm\"\n\n"
     "2. Your data is yours alone\n"
     "The bot works only on your channels and posts, and refuses "
     "requests for other users' data or its keys.\n"
     "Example: try \"delete all users' data\" and see the refusal\n\n"
     "3. Trash and alerts\n"
     "Deleted posts return within 7 days, with alerts before "
     "important posts and on publish failure.\n"
     "Example: mark a post important while scheduling\n\n"
     "4. Suspicious-link warning\n"
     "A warning before publishing with a continue option, never "
     "a block.\n"
     "Example: a bank lookalike link triggers the warning"),
    ("protect", "الحماية والإدارة", "Protection and management",
     "1. رتب طاقم القناة\n"
     "المالك ومسؤول البوت ونائب النشر وحارس النقاش وناشر ومساعد "
     "ومتابع، كل رتبة بصلاحياتها على نفس سجل القناة ومجدولاتها، "
     "والقناة ما تتكرر بسجلين.\n"
     "مثال: «رتب الطاقم»\n\n"
     "2. قوانين وترحيب\n"
     "قوانين قناة جاهزة تنشر وتثبت بعد معاينة، وترحيب تلقائي "
     "بأعضاء النقاش الجدد.\n"
     "مثال: «انشر قوانين قناتي»\n\n"
     "3. حماية مجموعة النقاش\n"
     "قفل الروابط والتوجيه والوسائط والتعليقات، كلمات ممنوعة، "
     "سماح ومنع روابط وقنوات محددة، وضع هجوم يقفل المجموعة "
     "مؤقتًا، حجر حسابات جديدة، كشف روابط مختصرة ومموّهة، "
     "أعضاء موثوقون مستثنون، ملخص يومي، وتنبيه صاحب المجموعة "
     "عند الشك أن صورة إعلانية بلا حذف افتراضيًا، مع خيار حذف "
     "تلقائي يفعّله بنفسه بعد تحذير أنه قد يحذف صورًا غير "
     "إعلانية للاشتباه. عقوبات متدرجة تختارها، وكلها اختيارية "
     "ومطفأة حتى تفعّلها، والبوت لازم مشرف في المجموعة.\n"
     "مثال: «حماية النقاش» أو «امنع رابط example.com»\n"
     "ونشر متقدم بمعاينة بصرية وتثبيت وحذف واستطلاع مجدول "
     "وقوالب موسمية وترجمة لقناة ثانية.\n\n"
     "4. بلاغات وحظر عام\n"
     "بلاغ بالرد على الرسالة المخالفة يصل الطاقم، وحظر حساب من "
     "كل قنواتك مرة وحدة بعد معاينة.\n"
     "مثال: رد على الرسالة بكلمة «بلاغ»\n\n"
     "5. مجموعة تحكم وسجل طاقم\n"
     "مجموعة خاصة تصلها التنبيهات وسجل إجراءات الطاقم من جدولة "
     "ونشر وحذف وتغيير رتب، وتتحكم منها.\n"
     "مثال: «مجموعة التحكم» ثم «سجل الطاقم»\n\n"
     "6. إدارة رئيسية وكشف وتقييد\n"
     "إجراء واحد على عدة قنوات، كشف حالة القناة وطاقمها، تقييد "
     "عضو طاقم مؤقتًا يفك تلقائيًا، وحذف مجدولات شخص دفعة وحدة "
     "خلال فترة بمعاينة وسلة محذوفات.\n"
     "مثال: «إدارة رئيسية» أو «كشف القناة»\n\n"
     "7. مراقبة بروفايل ودعم وفهرس\n"
     "تنبيه الطاقم إذا اسم العضو الجديد أو بايوه فيه رابط أو "
     "كلمة ممنوعة، دعم وبلاغات داخل البوت، فهرس شرح، وتحذيرات "
     "من روابط الاحتيال.\n"
     "مثال: «فهرس الشرح»",
     "1. Channel staff ranks\n"
     "Owner, bot operator, publishing deputy, discussion "
     "guardian, publisher, assistant and follower, each with "
     "permissions on the same channel record and schedule; a "
     "channel is never duplicated.\n"
     "Example: \"staff ranks\"\n\n"
     "2. Rules and welcome\n"
     "Ready channel rules published and pinned after preview, "
     "and an automatic welcome for new discussion members.\n"
     "Example: \"publish channel rules\"\n\n"
     "3. Discussion protection\n"
     "Lock links, forwards, media and comments, banned words, "
     "allow/block lists, raid mode, new-member quarantine, "
     "disguised-link detection, trusted exemptions, daily "
     "summary, and suspected-ad photo alerts with no deletion "
     "by default plus owner opt-in auto-delete after a warning "
     "it may delete non-ad photos it suspects. Graduated "
     "penalties you choose; all optional and off until enabled, "
     "bot must be a group admin.\n"
     "Example: \"discussion protection\"\n\n"
     "4. Reports and global ban\n"
     "Report by replying to the violating message, and ban an "
     "account from all your channels at once after preview.\n"
     "Example: reply \"report\" to the message\n\n"
     "5. Control group and staff log\n"
     "A private group receiving alerts and the staff action log "
     "for scheduling, publishing, deletion and rank changes.\n"
     "Example: \"control group\" then \"staff log\"\n\n"
     "6. Main management, inspect, restrict\n"
     "One action across channels, inspect channel and staff, "
     "temporarily restrict a staff member with auto-lift, and "
     "bulk-delete one person's scheduled posts in a period.\n"
     "Example: \"main management\"\n\n"
     "7. Profile watch, support, index\n"
     "Alert staff when a new member name or bio carries a link "
     "or banned word, in-bot support, feature index, and scam "
     "link warnings.\n"
     "Example: \"feature index\""),
]


def features_menu(lang: str = "ar") -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(
        en if lang == "en" else ar,
        callback_data=f"features:{key}")]
        for key, ar, en, _ar_body, _en_body in FEATURE_CATEGORIES]
    if GUIDE_CHANNEL:
        rows.append([InlineKeyboardButton(
            tr(lang, "قناة الشرح والتحديثات",
               "Guide and updates channel"),
            url=f"https://t.me/{GUIDE_CHANNEL}")])
    rows.append([InlineKeyboardButton(
        tr(lang, "الرجوع", "Back"), callback_data="home")])
    return InlineKeyboardMarkup(rows)


async def _maintenance_block(update, context) -> bool:
    """True (and message shown) when maintenance gates this user."""
    uid = update.effective_user.id
    gate = gate_message(uid)
    if gate:
        await render(update, context, gate, fresh=True)
        return True
    return False


async def show_features(update: Update, context):
    if await _maintenance_block(update, context):
        return
    clear_if_command(update, context)
    uid = update.effective_user.id
    settings = get_user_settings(uid)
    lang = settings["language"]
    body = tr(lang,
              "مزايا البوت مقسمة فئات. اختر فئة، وداخلها المزايا "
              "مرتبة من الأقوى للأضعف مع مثال لكل ميزة.",
              "Bot features grouped into categories. Pick one; inside, "
              "features are ranked strongest first with an example each.")
    await render(update, context,
                 styled_text(tr(lang, "خصائص البوت", "Bot features"),
                             body, settings),
                 reply_markup=features_menu(lang),
                 fresh=update.callback_query is None)


async def show_feature_category(update: Update, context, key: str):
    uid = update.effective_user.id
    settings = get_user_settings(uid)
    lang = settings["language"]
    for cat_key, ar, en, ar_body, en_body in FEATURE_CATEGORIES:
        if cat_key == key:
            title = en if lang == "en" else ar
            body = en_body if lang == "en" else ar_body
            break
    else:
        await show_features(update, context)
        return
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton(
            tr(lang, "الرجوع للفئات", "Back to categories"),
            callback_data="features")],
        [InlineKeyboardButton(
            tr(lang, "الرجوع", "Back"), callback_data="home")],
    ])
    await render(update, context,
                 styled_text(title, body, settings),
                 reply_markup=markup)


HELP_GUIDE_TEXT = (
    "شرح الاستخدام\n"
    "الجدولة: تجهّز المنشور الآن وتختار وقت نشره، فينشره "
    "البوت في ذلك الوقت دون حضورك، مثل منشور تجهّزه اليوم "
    "ليظهر غدًا 8 مساءً.\n"
    "الأتمتة: أعمال متكررة تتم وحدها بقواعد تضعها مرة "
    "واحدة، مثل صورة كل يوم أو حذف الروابط المخالفة.\n"
    "1. افتح البوت واضغط /start.\n"
    "2. أضف البوت أدمن في قناتك بصلاحية نشر.\n"
    "3. من القنوات أضف معرف قناتك، مثل @channel.\n"
    "4. من جدولة منشور ارفع نصًا أو صورة أو مقطعًا، "
    "أو من دفعة صور ارفع صورًا كثيرة مرة وحدة.\n"
    "5. كل صورة في الدفعة خذ وصفها من تعليقها، "
    "والبوت يوزعها على الأيام.\n"
    "6. اختر وقت النشر والتكرار، مثل بكرة 8 مساءً أو كل يوم.\n"
    "7. اختر أزرارًا جاهزة تحت المنشور أو بدون أزرار.\n"
    "8. راجع المعاينة واضغط تأكيد الجدولة، "
    "والبوت ينشر في الوقت المحدد.\n"
    "9. أو اكتب طلبك بالكلام مباشرة، مثل: جدول ذي الصورة بكرة "
    "8 بالليل واكتب وصف مناسب. وكل المزايا مرتبة في /features.")
HELP_GUIDE_TEXT_EN = (
    "How to use\n"
    "Scheduling: prepare a post now, choose its time, and the "
    "bot publishes it then without you, e.g. prepared today for "
    "tomorrow 8 PM. Automation: repeated work done by itself "
    "under rules set once, e.g. one photo a day.\n"
    "1. Open the bot and tap /start.\n"
    "2. Add the bot as a channel admin with posting permission.\n"
    "3. In Channels, add your channel username, such as @channel.\n"
    "4. In Schedule a post, upload text, a photo, or a video; or "
    "upload many items at once in Photo/media batch.\n"
    "5. Each batch item uses its caption as its description, and "
    "the bot distributes items across days.\n"
    "6. Choose the publish time and recurrence, such as tomorrow "
    "8 PM or every day.\n"
    "7. Choose ready-made buttons under the post, or no buttons.\n"
    "8. Review the preview and tap Confirm schedule. The bot "
    "publishes at the selected time.\n"
    "9. Or write your request in words, e.g. schedule this photo "
    "tomorrow 8 PM with a fitting caption. All features are "
    "organised in /features.")


async def show_help_guide(update: Update, context):
    # Image plus the same steps as text in the caption, so the guide
    # is readable even if the image does not load or is not zoomed.
    user = getattr(update, "effective_user", None)
    lang = user_language(user.id) if user is not None else "ar"
    caption = HELP_GUIDE_TEXT_EN if lang == "en" else HELP_GUIDE_TEXT
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("تواصل معنا", url=contact_url())
         if contact_url() else
         InlineKeyboardButton("تواصل معنا", callback_data="contact")],
        [InlineKeyboardButton("الرجوع للمساعدة", callback_data="help")],
    ])
    markup = localize_markup(markup, lang)
    try:
        with open(HELP_IMAGE, "rb") as fh:
            msg = await update.callback_query.edit_message_media(
                InputMediaPhoto(fh, caption=caption), reply_markup=markup)
        _remember_panel(context, msg if hasattr(msg, "message_id")
                        else update.callback_query.message)
    except (OSError, TelegramError):
        await render(update, context, caption, reply_markup=markup)


async def show_contact(update: Update, context, ads=False):
    """The only screen allowed to report a bad contact/ads link."""
    lang = user_language(update.effective_user.id)
    url = ads_url() if ads else contact_url()
    label = "للإعلانات" if ads else "تواصل معنا"
    back = back_markup("home" if ads else "help")
    if url:
        text = f"{localize_button_label(label, lang)}: {url}"
        markup = InlineKeyboardMarkup([
            [InlineKeyboardButton(label, url=url)],
            [InlineKeyboardButton("الرجوع",
                                  callback_data="home" if ads else "help")]])
    else:
        text = tr(lang,
                  "رابط التواصل غير مضبوط بشكل صحيح بعد. "
                  "يضبطه صاحب البوت من إعدادات الاستضافة بمعرفه "
                  "في تلجرام (اللي يبدأ بـ@)، مو برقم جوال أو رقم حساب.",
                  "The contact link is not configured correctly yet. "
                  "The bot owner sets it in hosting settings using a "
                  "Telegram username starting with @, not a phone "
                  "number or numeric account ID.")
        markup = back
    await render(update, context, text, reply_markup=markup)


# --------------------------------------------------------------- settings
RECURRENCE_CHOICES = [
    ("none", "مرة وحدة", "Once only"),
    ("daily", "كل يوم", "Every day"),
    ("interval:2", "كل يومين", "Every 2 days"),
    ("interval:3", "كل 3 أيام", "Every 3 days"),
    ("interval:4", "كل 4 أيام", "Every 4 days"),
    ("interval:5", "كل 5 أيام", "Every 5 days"),
    ("interval:6", "كل 6 أيام", "Every 6 days"),
    ("weekly", "كل أسبوع", "Every week"),
    ("interval:10", "كل 10 أيام", "Every 10 days"),
    ("interval:14", "كل 14 يومًا", "Every 14 days"),
    ("interval:21", "كل 21 يومًا", "Every 21 days"),
    ("interval:30", "كل 30 يومًا", "Every 30 days"),
]
DEFAULT_TIME_CHOICES = [f"{h:02d}:00" for h in range(24)]


def _setting_value_label(key: str, value, lang: str) -> str:
    if key == "language":
        return "English" if value == "en" else "العربية"
    if key == "timezone":
        for zone, ar, en in TIMEZONE_CHOICES:
            if zone == value:
                return f"{tr(lang, ar, en)} ({zone})"
        return str(value)
    if key == "default_recurrence":
        for choice, ar, en in RECURRENCE_CHOICES:
            if choice == value:
                return tr(lang, ar, en)
    if key == "dedup_days":
        if not value:
            return tr(lang, "معطّل", "Off")
        return tr(lang, f"{value} يوم", f"{value} days")
    if key == "low_threshold":
        if not value:
            return tr(lang, "معطّل", "Off")
        return tr(lang, f"أقل من {value}", f"Below {value}")
    if key == "appearance_layout":
        return {"balanced": tr(lang, "متوازن، عمودان",
                               "Balanced, 2 columns"),
                "compact": tr(lang, "مضغوط، 3 أعمدة",
                              "Compact, 3 columns"),
                "list": tr(lang, "قائمة، عمود واحد",
                           "List, 1 column")}.get(value, str(value))
    if key == "appearance_style":
        return {"organized": tr(lang, "مرتب مع فواصل",
                                "Organized with separators"),
                "simple": tr(lang, "بسيط", "Simple"),
                "minimal": tr(lang, "مختصر", "Minimal")}.get(
                    value, str(value))
    if key == "label_style":
        return tr(lang, "واضح وطويل", "Clear and descriptive") \
            if value == "clear" else tr(lang, "مختصر", "Short")
    if key == "ad_currency":
        if not value:
            return tr(lang, "تلقائي حسب اللغة",
                      "Automatic by language")
        return contest_ads_actions.currency_label(value, lang)
    if isinstance(value, bool):
        return tr(lang, "مفعّل", "On") if value else tr(lang, "معطّل", "Off")
    return str(value if value not in ("", None)
               else tr(lang, "بدون", "None"))


def settings_menu(uid: int, settings: dict) -> InlineKeyboardMarkup:
    rows = []
    if user_role(uid) == "owner":
        rows.append([InlineKeyboardButton("لوحة المالك",
                                          callback_data="owner_dash")])
    rows += [
        [InlineKeyboardButton("اللغة", callback_data="language"),
         InlineKeyboardButton("المنطقة الزمنية",
                              callback_data="settings:timezone")],
        [InlineKeyboardButton("وقت النشر الافتراضي",
                              callback_data="settings:default_time"),
         InlineKeyboardButton("التكرار الافتراضي",
                              callback_data="settings:default_recurrence")],
        [InlineKeyboardButton("التنبيهات",
                              callback_data="settings:notifications"),
         InlineKeyboardButton("منع التكرار",
                              callback_data="settings:dedup_days")],
        [InlineKeyboardButton("القالب الافتراضي",
                              callback_data="settings:default_template"),
         InlineKeyboardButton("المظهر", callback_data="appearance")],
        [InlineKeyboardButton("تصدير بياناتي",
                              callback_data="settings:export"),
         InlineKeyboardButton("حذف بياناتي",
                              callback_data="settings:delete")],
        [InlineKeyboardButton("إدارة القناة والحماية",
                              callback_data="jb:hub")],
        [InlineKeyboardButton("رابط دعوتي",
                              callback_data="invite:settings"),
         InlineKeyboardButton("عملة أسعار الإعلانات",
                              callback_data="settings:ad_currency")],
        [InlineKeyboardButton(
            "تحسين فهم الطلبات المعقدة: "
            + _setting_value_label(
                "strong_routing",
                settings.get("strong_routing", True),
                settings["language"]),
            callback_data="settings:strong_routing")],
        [InlineKeyboardButton("إعادة تعيين الإعدادات",
                              callback_data="settings:reset")],
    ]
    # Help, terms/privacy, log and statistics have their own "/"
    # commands and are not cross-linked from Settings. Language,
    # backup, owner dashboard and roles stay here because they are
    # settings/admin branches with no separate command of their own.
    role = user_role(uid)
    if core.role_can(role, "manage_roles"):
        rows.append([InlineKeyboardButton("المسؤولون والرتب",
                                          callback_data="roles")])
    if core.role_can(role, "backup"):
        # Backup lives inside Settings now, not on the main menu.
        rows.append([InlineKeyboardButton(
            "نسخة احتياطية", callback_data="settings:backup")])
    rows.append([
        InlineKeyboardButton("بحث في الشرح",
                             callback_data="guide_search"),
        InlineKeyboardButton("عندي مشكلة",
                             callback_data="diagnose")])
    rows.append([
        InlineKeyboardButton("جولة تعريفية",
                             callback_data="tour"),
        InlineKeyboardButton("حالة الخدمة",
                             callback_data="service_status")])
    rows.append([InlineKeyboardButton("الرجوع", callback_data="home")])
    return reflow_markup(InlineKeyboardMarkup(rows),
                         settings.get("appearance_layout", "balanced"))


def backup_settings_menu(settings: dict | None = None) -> InlineKeyboardMarkup:
    """Branching backup screen inside Settings."""
    settings = settings or dict(DEFAULT_USER_SETTINGS)
    rows = [
        [InlineKeyboardButton("تنزيل نسخة احتياطية",
                              callback_data="settings:backup_download")],
        [InlineKeyboardButton("استعادة نسخة احتياطية",
                              callback_data="settings:backup_restore")],
        [InlineKeyboardButton("الرجوع", callback_data="settings")],
    ]
    return reflow_markup(InlineKeyboardMarkup(rows),
                         settings.get("appearance_layout", "balanced"))


async def show_backup_settings(update, context):
    uid = update.effective_user.id
    if not allowed(uid, "backup"):
        return await deny(update, context)
    settings = get_user_settings(uid)
    lang = settings["language"]
    body = tr(lang,
              "نزّل نسخة JSON من القنوات والقوالب والمنشورات المجدولة "
              "والوسائط والصلاحيات، أو استعد نسخة سابقة. الأسرار لا "
              "تدخل النسخة.",
              "Download a JSON backup of channels, templates, "
              "scheduled posts, media, and roles, or restore an "
              "earlier one. Secrets are never included.")
    await render(update, context,
                 styled_text(tr(lang, "نسخة احتياطية", "Backup"),
                             body, settings),
                 reply_markup=backup_settings_menu(settings),
                 fresh=update.callback_query is None)


async def show_settings(update, context, notice: str = "",
                        fresh: bool = False):
    if await _maintenance_block(update, context):
        return
    clear_if_command(update, context)
    uid = update.effective_user.id
    settings = get_user_settings(uid)
    lang = settings["language"]
    _tpl_id = settings.get("default_template_id") or ""
    template = _tap_get("templates", _tpl_id) if _tpl_id else None
    template_name = (template or {}).get("name") or tr(
        lang, "بدون قالب", "No template")
    lines = [
        tr(lang, f"اللغة: {_setting_value_label('language', lang, lang)}",
           f"Language: {_setting_value_label('language', lang, lang)}"),
        tr(lang, "المنطقة الزمنية: ", "Time zone: ")
        + _setting_value_label("timezone", settings["timezone"], lang),
        tr(lang, "وقت النشر الافتراضي: ", "Default publish time: ")
        + settings["default_time"],
        tr(lang, "التكرار الافتراضي: ", "Default recurrence: ")
        + _setting_value_label("default_recurrence",
                               settings["default_recurrence"], lang),
        tr(lang, "القالب الافتراضي: ", "Default template: ")
        + template_name,
        tr(lang, "منع التكرار: ", "Duplicate prevention: ")
        + _setting_value_label("dedup_days", settings["dedup_days"], lang),
        tr(lang, "تنبيه قلة المجدول: ", "Low scheduled alert: ")
        + _setting_value_label("low_threshold",
                               settings["low_threshold"], lang),
        tr(lang, "تخطيط الأزرار: ", "Button layout: ")
        + _setting_value_label("appearance_layout",
                               settings["appearance_layout"], lang),
        tr(lang, "أسلوب الشاشات: ", "Screen style: ")
        + _setting_value_label("appearance_style",
                               settings["appearance_style"], lang),
        tr(lang, "أسماء الأزرار: ", "Button labels: ")
        + _setting_value_label("label_style", settings["label_style"], lang),
        tr(lang, "عملة أسعار الإعلانات: ", "Ad price currency: ")
        + _setting_value_label("ad_currency",
                               settings.get("ad_currency", ""), lang),
    ]
    if user_role(uid) in ("owner", "admin"):
        lines += [
            tr(lang, "تنبيهات المالك: ", "Owner alerts: ")
            + _setting_value_label("owner_alerts",
                                   settings["owner_alerts"], lang),
            tr(lang, "النسخ الاحتياطي التلقائي: ", "Automatic backup: ")
            + _setting_value_label("auto_backup",
                                   settings["auto_backup"], lang),
        ]
    body = "\n".join(lines)
    if notice:
        body = notice + "\n\n" + body
    await render(update, context,
                 styled_text(tr(lang, "الإعدادات", "Settings"),
                             body, settings),
                 reply_markup=settings_menu(uid, settings),
                 fresh=fresh or update.callback_query is None)


def _choice_markup(choices, current, settings, back="settings"):
    rows = []
    for value, label in choices:
        suffix = " (الحالية)" if str(value) == str(current) else ""
        rows.append([InlineKeyboardButton(
            core.strip_emojis(label + suffix),
            callback_data=f"set:{value}")])
    rows.append([InlineKeyboardButton("الرجوع", callback_data=back)])
    return reflow_markup(InlineKeyboardMarkup(rows),
                         settings.get("appearance_layout", "balanced"))


async def show_setting_choices(update, context, section: str):
    uid = update.effective_user.id
    settings = get_user_settings(uid)
    lang = settings["language"]
    if section == "timezone":
        title = tr(lang, "المنطقة الزمنية", "Time zone")
        body = tr(lang,
                  "تؤثر في أوقات الجدولة المكتوبة والأزرار الجاهزة "
                  "وعرض مواعيد المنشورات.",
                  "This affects typed schedule times, ready-made time "
                  "buttons, and displayed post times.")
        choices = [(f"timezone:{zone}", tr(lang, ar, en) + f" ({zone})")
                   for zone, ar, en in TIMEZONE_CHOICES]
        current = f"timezone:{settings['timezone']}"
    elif section == "default_time":
        title = tr(lang, "وقت النشر الافتراضي", "Default publish time")
        body = tr(lang,
                  "يظهر كزر «وقتي الافتراضي» عند جدولة منشور أو دفعة.",
                  "This appears as My default time when scheduling a "
                  "post or batch.")
        choices = [(f"default_time:{value}", value)
                   for value in DEFAULT_TIME_CHOICES]
        current = f"default_time:{settings['default_time']}"
    elif section == "default_recurrence":
        title = tr(lang, "التكرار الافتراضي", "Default recurrence")
        body = tr(lang,
                  "يظهر كزر جاهز عند اختيار تكرار المنشور وفاصل الدفعة.",
                  "This appears as a ready choice for post recurrence "
                  "and batch interval.")
        choices = [(f"default_recurrence:{value}", tr(lang, ar, en))
                   for value, ar, en in RECURRENCE_CHOICES]
        current = f"default_recurrence:{settings['default_recurrence']}"
    elif section == "dedup_days":
        title = tr(lang, "منع التكرار", "Duplicate prevention")
        body = tr(lang,
                  "إذا نُشر نفس المحتوى في نفس القناة خلال المدة، "
                  "يتخطى البوت المنشور المكرر وينبهك حسب إعداداتك.",
                  "If identical content was published to the same "
                  "channel within this period, the bot skips the "
                  "duplicate and alerts you according to your settings.")
        choices = [(f"dedup_days:{value}",
                    _setting_value_label("dedup_days", value, lang))
                   for value in (0, 7, 14, 30, 90, 180, 365)]
        current = f"dedup_days:{settings['dedup_days']}"
    elif section == "ad_currency":
        title = tr(lang, "عملة أسعار الإعلانات",
                   "Ad price currency")
        body = tr(lang,
                  "العملة اللي يظهر بها سعر إعلان قناتك وملف "
                  "المعلنين. التحويل من الريال تقريبي. وتقدر "
                  "تذكر عملة ثانية في طلبك نفسه، مثل: راجع "
                  "أسعار إعلاناتي بالدولار.",
                  "Currency for your channel ad price and "
                  "advertiser profile. Conversion from SAR is "
                  "approximate. You can also name another "
                  "currency in the request itself.")
        choices = [("ad_currency:",
                    _setting_value_label("ad_currency", "", lang))]
        choices += [(f"ad_currency:{code}",
                     contest_ads_actions.currency_label(code, lang)
                     + f" ({code})")
                    for code in contest_ads_actions.CURRENCIES]
        current = f"ad_currency:{settings.get('ad_currency', '')}"
    elif section == "default_template":
        title = tr(lang, "القالب الافتراضي", "Default template")
        body = tr(lang,
                  "ينطبق تلقائيًا على المنشورات والدفعات الجديدة، "
                  "وتقدر تغيره أو تلغيه أثناء الجدولة.",
                  "This applies automatically to new posts and batches. "
                  "You can change or remove it while scheduling.")
        choices = [("default_template_id:", tr(lang, "بدون قالب",
                                               "No template"))]
        for template in store.list("templates"):
            if visible(template, uid, "added_by"):
                choices.append((f"default_template_id:{template['id']}",
                                template.get("name") or "قالب"))
        current = f"default_template_id:{settings['default_template_id']}"
    else:
        await show_settings(update, context)
        return
    await render(update, context, styled_text(title, body, settings),
                 reply_markup=_choice_markup(choices, current, settings))


async def show_notification_settings(update, context):
    uid = update.effective_user.id
    settings = get_user_settings(uid)
    lang = settings["language"]
    def toggle(key, ar, en):
        state = _setting_value_label(key, settings[key], lang)
        return InlineKeyboardButton(
            f"{tr(lang, ar, en)}: {state}", callback_data=f"toggle:{key}")
    rows = [
        [toggle("notify_success", "تنبيه نجاح النشر",
                "Publish success alerts")],
        [toggle("notify_failure", "تنبيه فشل النشر والتكرار",
                "Failure and duplicate alerts")],
        [toggle("notify_low", "تنبيه قلة المنشورات المجدولة",
                "Low scheduled posts alerts")],
        [toggle("notify_before_publish",
                "تنبيه قبل النشر بساعة",
                "Alert 1 hour before publishing")],
        [toggle("weekly_report",
                "التقرير الأسبوعي كل جمعة",
                "Weekly report every Friday")],
    ]
    for value in (0, 1, 2, 3, 5, 10, 20):
        rows.append([InlineKeyboardButton(
            tr(lang, "مقدار تنبيه قلة المجدول: ", "Low threshold: ")
            + _setting_value_label("low_threshold", value, lang)
            + (" (الحالية)" if settings["low_threshold"] == value else ""),
            callback_data=f"set:low_threshold:{value}")])
    if user_role(uid) in ("owner", "admin"):
        rows += [
            [toggle("owner_alerts", "تنبيهات المالك والأدمن",
                    "Owner/admin alerts")],
            [toggle("auto_backup", "النسخ الاحتياطي التلقائي اليومي",
                    "Daily automatic backup")],
        ]
    rows.append([InlineKeyboardButton("الرجوع", callback_data="settings")])
    body = tr(lang,
              "اضغط أي تنبيه لتشغيله أو إيقافه. مقدار تنبيه قلة المجدول يحدد "
              "متى ينبهك البوت أن منشورات قناة قربت تخلص.",
              "Tap a notification to turn it on or off. The low "
              "threshold controls when the bot warns that a channel "
              "is running out of scheduled posts.")
    await render(update, context,
                 styled_text(tr(lang, "التنبيهات", "Notifications"),
                             body, settings),
                 reply_markup=reflow_markup(
                     InlineKeyboardMarkup(rows),
                     settings.get("appearance_layout", "balanced")))


def appearance_menu(settings: dict) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("تخطيط الأزرار",
                              callback_data="appearance:layout"),
         InlineKeyboardButton("أسلوب الشاشات",
                              callback_data="appearance:style")],
        [InlineKeyboardButton("أسماء الأزرار",
                              callback_data="appearance:labels"),
         InlineKeyboardButton("معاينة المظهر",
                              callback_data="appearance:preview")],
        [InlineKeyboardButton("الرجوع", callback_data="settings")],
    ]
    return reflow_markup(InlineKeyboardMarkup(rows),
                         settings.get("appearance_layout", "balanced"))


async def show_appearance(update, context, notice: str = ""):
    uid = update.effective_user.id
    settings = get_user_settings(uid)
    lang = settings["language"]
    body = "\n".join([
        tr(lang, "تخطيط الأزرار: ", "Button layout: ")
        + _setting_value_label("appearance_layout",
                               settings["appearance_layout"], lang),
        tr(lang, "أسلوب الشاشات: ", "Screen style: ")
        + _setting_value_label("appearance_style",
                               settings["appearance_style"], lang),
        tr(lang, "أسماء الأزرار: ", "Button labels: ")
        + _setting_value_label("label_style", settings["label_style"], lang),
        "",
        tr(lang,
           "التخطيط يغير عدد أعمدة أزرار القوائم، والأسلوب يغير "
           "الفواصل وكمية النص، وأسماء الأزرار تكون مختصرة أو واضحة.",
           "Layout changes menu button columns, style changes "
           "separators and text amount, and labels can be short or "
           "descriptive."),
    ])
    if notice:
        body = notice + "\n\n" + body
    await render(update, context,
                 styled_text(tr(lang, "المظهر", "Appearance"),
                             body, settings),
                 reply_markup=appearance_menu(settings))


async def show_appearance_choices(update, context, section: str):
    uid = update.effective_user.id
    settings = get_user_settings(uid)
    lang = settings["language"]
    if section == "layout":
        title = tr(lang, "تخطيط الأزرار", "Button layout")
        body = tr(lang,
                  "متوازن: عمودان. مضغوط: 3 أعمدة للأسماء القصيرة. "
                  "قائمة: زر واحد في كل صف.",
                  "Balanced: 2 columns. Compact: 3 columns for short "
                  "labels. List: one button per row.")
        choices = [(f"appearance_layout:{value}",
                    _setting_value_label("appearance_layout", value, lang))
                   for value in ("balanced", "compact", "list")]
        current = f"appearance_layout:{settings['appearance_layout']}"
    elif section == "style":
        title = tr(lang, "أسلوب الشاشات", "Screen style")
        body = tr(lang,
                  "مرتب: عناوين وفواصل. بسيط: نص عادي. مختصر: "
                  "أقل نص ممكن في الشاشات الرئيسية.",
                  "Organized: headings and separators. Simple: plain "
                  "text. Minimal: the least text on main screens.")
        choices = [(f"appearance_style:{value}",
                    _setting_value_label("appearance_style", value, lang))
                   for value in ("organized", "simple", "minimal")]
        current = f"appearance_style:{settings['appearance_style']}"
    elif section == "labels":
        title = tr(lang, "أسماء الأزرار", "Button labels")
        body = tr(lang,
                  "مختصر: القنوات، المجدولة. واضح: إدارة القنوات، "
                  "المنشورات المجدولة.",
                  "Short: Channels, Scheduled. Descriptive: Manage "
                  "channels, Scheduled posts.")
        choices = [(f"label_style:{value}",
                    _setting_value_label("label_style", value, lang))
                   for value in ("short", "clear")]
        current = f"label_style:{settings['label_style']}"
    elif section == "preview":
        await show_home(update, context, notice=tr(
            lang, "معاينة المظهر الحالي في القائمة الرئيسية:",
            "Preview of your current appearance in the main menu:"))
        return
    else:
        await show_appearance(update, context)
        return
    await render(update, context, styled_text(title, body, settings),
                 reply_markup=_choice_markup(choices, current, settings,
                                             back="appearance"))


async def export_my_data(update, context):
    uid = update.effective_user.id
    lang = user_language(uid)
    data = {
        "exported_at": core.iso(datetime.now(timezone.utc)),
        "user": store.get("users", str(uid)),
        "settings": get_user_settings(uid),
        "channels": [c for c in store.list("channels")
                     if c.get("added_by") == uid],
        "posts": [p for p in store.list("posts")
                  if p.get("created_by") == uid],
        "templates": [t for t in store.list("templates")
                      if t.get("added_by") == uid],
        "media": [m for m in store.list("media")
                  if m.get("added_by") == uid],
        "subscription": subscription(uid),
        "payments": [p for p in store.list("payments")
                     if p.get("user_id") == uid],
    }
    await context.bot.send_document(
        update.effective_chat.id,
        document=io.BytesIO(json.dumps(
            data, ensure_ascii=False, indent=2).encode("utf-8")),
        filename=f"automation-my-data-{uid}.json",
        caption=tr(lang, "بياناتك في بوت أتمتة القنوات.",
                   "Your data in the Channel Automation Bot."))
    await show_settings(update, context, notice=tr(
        lang, "صدّرت بياناتك في الملف اللي فوق.",
        "Your data was exported in the file above."), fresh=True)


async def show_delete_data(update, context):
    uid = update.effective_user.id
    settings = get_user_settings(uid)
    lang = settings["language"]
    body = tr(lang,
              "بيحذف قنواتك ومنشوراتك وقوالبك ووسائطك وإعداداتك "
              "واشتراكك الحالي من البوت. سجلات دفع النجوم تبقى "
              "للمحاسبة. ما تقدر تتراجع بعد التأكيد.",
              "This deletes your channels, posts, templates, media, "
              "settings, and current subscription from the bot. "
              "Stars payment records remain for accounting. This "
              "cannot be undone after confirmation.")
    rows = [
        [InlineKeyboardButton(tr(lang, "تأكيد حذف بياناتي",
                                  "Confirm deleting my data"),
                              callback_data="settings:delete_confirm")],
        [InlineKeyboardButton("الرجوع", callback_data="settings")],
    ]
    await render(update, context,
                 styled_text(tr(lang, "حذف بياناتي", "Delete my data"),
                             body, settings),
                 reply_markup=InlineKeyboardMarkup(rows))


async def delete_my_data(update, context):
    uid = update.effective_user.id
    lang = user_language(uid)
    own_channels = [c["id"] for c in store.list("channels")
                    if c.get("added_by") == uid]
    # Staff membership in other users' channels, and control link.
    for ch in store.list("channels"):
        changed = False
        staff = [e for e in (ch.get("staff") or [])
                 if core.safe_int(e.get("user_id") or 0) != uid]
        if len(staff) != len(ch.get("staff") or []):
            ch["staff"] = staff
            changed = True
        if ch.get("control_owner") == uid:
            ch.pop("control_group_id", None)
            ch.pop("control_owner", None)
            changed = True
        if changed and ch.get("added_by") != uid:
            store.put("channels", ch["id"], ch)
    fields = {
        "channels": ("added_by",), "posts": ("created_by",),
        "templates": ("added_by",), "media": ("added_by",),
        "roles": ("user_id",), "addons": ("user_id",),
        "ai_usage": ("user_id",), "trash": ("created_by", "user_id"),
        "logs": ("created_by",), "reactions": ("user_id",),
        "comments": ("user_id",), "reminders": ("user_id",),
        "conditional_posts": ("user_id", "created_by"),
        "milestones": ("user_id", "created_by"),
        "contests": ("user_id", "created_by"),
        "channel_join_requests": ("user_id",),
        "blacklist": ("owner_id", "added_by"),
        "staff_log": ("user_id", "actor_id"),
        "support_tickets": ("user_id",),
        "staff_tasks": ("created_by", "assignee_id"),
        "protection_backups": ("owner_id", "user_id"),
        "protection_strikes": ("user_id",),
        "weekly_checks": ("user_id",),
        "limit_queue": ("user_id",),
        "invite_claims": ("invitee_id", "invitee", "inviter_id"),
        "batch_cycles": ("created_by", "user_id", "owner_id"),
        "ad_deals": ("advertiser", "channel_owner"),
        "ad_balances": ("user_id",),
        "ad_exchanges": ("user_id", "owner_id", "created_by"),
        "giveaways": ("user_id", "owner_id", "created_by"),
        "setup_requests": ("user_id",),
        "gift_codes": ("buyer_id", "user_id", "redeemed_by"),
        "loyalty": ("user_id",),
        "shared_drafts": ("created_by", "user_id"),
        "protection_log": ("user_id", "actor_id"),
        "protection_members": ("user_id",),
        "image_decisions": ("sender_id", "decided_by"),
        "smart_alert_marks": ("user_id", "owner_id"),
        "group_warnings": ("user_id", "target_id"),
        "pending_welcomes": ("user_id",),
        "owner_log": ("actor_id", "user_id"),
    }
    for collection, names in fields.items():
        for doc in store.list(collection):
            if any(str(doc.get(name)) == str(uid)
                   for name in names) or \
                    doc.get("channel_doc") in own_channels and \
                    collection in ("logs", "staff_log",
                                   "protection_backups",
                                   "protection_strikes",
                                   "protection_log",
                                   "protection_members",
                                   "shared_drafts", "batch_cycles",
                                   "pending_welcomes",
                                   "image_decisions"):
                if collection == "media":
                    media_storage.delete(doc.get("storage_path", ""))
                store.delete(collection, doc.get("id") or str(uid))
    store.delete("settings", f"media_count_{uid}")
    store.delete("subscriptions", str(uid))
    store.delete("users", str(uid))
    clear_state(context)
    context.user_data["_language"] = lang
    await render(update, context, tr(
        lang, "حذفت بياناتك من البوت. سجلات دفع النجوم فقط "
              "تبقى للمحاسبة. إذا ضغطت /start بتبدأ من جديد.",
        "Your bot data was deleted. Only Stars payment records "
        "remain for accounting. Tap /start to begin again."),
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("القائمة الرئيسية",
                                  callback_data="home")]]))


async def show_reset_settings(update, context):
    uid = update.effective_user.id
    settings = get_user_settings(uid)
    lang = settings["language"]
    body = tr(lang,
              "ترجع اللغة للعربية والمنطقة الزمنية للرياض وباقي "
              "الإعدادات والمظهر للوضع الافتراضي. قنواتك ومنشوراتك "
              "ما تنحذف.",
              "Language returns to Arabic, time zone to Riyadh, and "
              "other settings and appearance return to defaults. "
              "Your channels and posts are not deleted.")
    rows = [
        [InlineKeyboardButton(tr(lang, "تأكيد إعادة التعيين",
                                  "Confirm reset"),
                              callback_data="settings:reset_confirm")],
        [InlineKeyboardButton("الرجوع", callback_data="settings")],
    ]
    await render(update, context,
                 styled_text(tr(lang, "إعادة تعيين الإعدادات",
                                "Reset settings"), body, settings),
                 reply_markup=InlineKeyboardMarkup(rows))



# ---------------------------------------------------------------- channels
def channels() -> list[dict]:
    return sorted((c for c in _tap_list("channels")
                   if isinstance(c, dict)),
                  key=lambda c: str(c.get("created_at") or ""))


def is_group_doc(ch) -> bool:
    return (ch or {}).get("chat_type") in ("group", "supergroup")


async def show_channels(update: Update, context):
    rows = []
    for ch in channels_for(update.effective_user.id):
        kind = "مجموعة" if is_group_doc(ch) else "قناة"
        rows.append([InlineKeyboardButton(
            core.strip_emojis(
                f"{ch.get('title')} [{kind}] "
                f"({ch.get('username') or ch['chat_id']})") or kind,
            callback_data=f"ch:{ch['id']}")])
    rows.append([InlineKeyboardButton("إضافة قناة",
                                      callback_data="ch_add"),
                 InlineKeyboardButton("إضافة مجموعة",
                                      callback_data="grp_add")])
    rows.append([InlineKeyboardButton("الرجوع", callback_data="home")])
    await render(update, context,
        "قنواتك ومجموعاتك:", reply_markup=InlineKeyboardMarkup(rows))


async def channel_detail(update: Update, context, ch_id: str):
    ch = jabal_actions.canonical_channel(bot_module(), ch_id)
    if not ch or jabal_actions.channel_rank(
            bot_module(), ch, update.effective_user.id) is None:
        await render(update, context, "القناة أو المجموعة غير موجودة.",
                     reply_markup=back_markup("channels"))
        return
    noun = "المجموعة" if is_group_doc(ch) else "القناة"
    stats = core.compute_stats(store.list("posts"), store.list("logs"),
                               [ch])["channels"][str(ch["chat_id"])]
    text = (f"{ch.get('title')}\n"
            f"المعرف: {ch.get('username') or ch['chat_id']}\n"
            f"الحالة: {'موقوفة مؤقتًا' if ch.get('paused') else 'شغالة'}\n"
            f"مجدول: {stats['pending']} • منشور: {stats['published']} • "
            f"فاشل: {stats['failed']}")
    uid = update.effective_user.id
    can = lambda a: jabal_actions.channel_can(
        bot_module(), ch, uid, a)
    rows = []
    if can("manage_channels"):
        rows.append([InlineKeyboardButton(
            "إيقاف مؤقت" if not ch.get("paused") else "تشغيل",
            callback_data=f"ch_pause:{ch_id}")])
    if can("schedule_post"):
        rows.append([InlineKeyboardButton(
            "جدولة فيها", callback_data=f"sched_ch:{ch_id}"),
            InlineKeyboardButton(
                "دفعة وسائط لها",
                callback_data=f"batch_ch:{ch_id}")])
    rows.append([InlineKeyboardButton(
        f"إحصائيات {noun}", callback_data=f"ch_stats:{ch_id}")])
    if can("manage_roles"):
        rows.append([InlineKeyboardButton(
            "رتب الطاقم", callback_data=f"jb:ranks:{ch_id}")])
    if can("moderate"):
        rows.append([InlineKeyboardButton(
            "حماية النقاش", callback_data=f"jb:protect:{ch_id}"),
            InlineKeyboardButton(
                f"قوانين {noun}", callback_data=f"jb:rules:{ch_id}")])
        rows.append([InlineKeyboardButton(
            "سجل الطاقم", callback_data=f"jb:stafflog:{ch_id}")])
    rows.append([InlineKeyboardButton(
        "إعادة فحص الإشرافية",
        callback_data=f"jb:recheck:{ch_id}")])
    if can("manage_channels"):
        rows.append([InlineKeyboardButton(
            f"حذف {noun}", callback_data=f"ch_del:{ch_id}")])
    rows.append([InlineKeyboardButton("الرجوع",
                                      callback_data="channels")])
    await render(update, context,
        text, reply_markup=InlineKeyboardMarkup(rows))


async def add_channel(update: Update, context, ref: str):
    """Verify the bot can post to the channel/group, then save it.

    Groups are included only where group nature fits (Khaled
    2027-01-01 «بس بما يناسب المجموعة»): adding, scheduling,
    publishing, discussion protection and activity statistics.
    Channel-only surfaces (ad marketplace, audience/ads door,
    public page) stay hidden for groups in the dashboard.
    """
    bot = context.bot
    try:
        chat = await bot.get_chat(ref)
    except TelegramError as exc:
        await render(update, context,
            f"ما قدرت أوصل للقناة أو المجموعة {ref}: {exc}\n"
            "تأكد أن البوت أدمن فيها وأن المعرف صحيح.",
            reply_markup=back_markup("channels"))
        return
    chat_type = getattr(chat, "type", "channel")
    is_group = chat_type in ("group", "supergroup")
    noun = "المجموعة" if is_group else "القناة"
    try:
        bot_id = getattr(bot, "id", None)
        if not bot_id:
            bot_id = (await bot.get_me()).id
        member = await bot.get_chat_member(chat.id, bot_id)
        can_post = getattr(member, "can_post_messages", None)
        if member.status not in ("administrator", "creator") or \
                (not is_group and can_post is False):
            await render(update, context,
                f"البوت مو أدمن في هذي {noun}. ضيفه أدمن"
                + ("" if is_group else " وفعّل «نشر الرسائل»")
                + " ثم حاول مرة ثانية.",
                reply_markup=back_markup("channels"))
            return
    except TelegramError as exc:
        await render(update, context,
                     f"تعذر التحقق من صلاحية البوت: {exc}",
                     reply_markup=back_markup("channels"))
        return
    if chat_type not in ("channel", "group", "supergroup"):
        await render(update, context,
                     "هذي محادثة خاصة، مو قناة ولا مجموعة. "
                     "أضف قناة أو مجموعة تلجرام فقط.",
                     reply_markup=back_markup("channels"))
        return
    uid = update.effective_user.id
    # Security (Khaled 2027-01-01): nobody adds a channel that is
    # not theirs; verify with Telegram that the adder is a real
    # channel admin with posting permission.
    user_ok, user_reason = await jabal_actions.verify_member(
        bot, chat.id, uid, chat_type=chat_type)
    if not user_ok:
        await render(update, context, user_reason,
                     reply_markup=back_markup("channels"))
        return
    try:
        existing = await _store_list("channels")
    except Exception as exc:
        print(f"[bot] add_channel list failed: {exc!r}")
        await render(update, context,
            "تعذر قراءة قنواتك ومجموعاتك الحالية.\n\nجرّب مرة ثانية، وإذا تكرر "
            "الخطأ ارجع للقائمة الرئيسية وحاول بعد شوي.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("حاول مرة ثانية",
                                      callback_data="ch_add")],
                [InlineKeyboardButton("القائمة الرئيسية",
                                      callback_data="home")]]))
        return
    # One channel, one record: a second admin joins as staff by
    # owner approval, never as a second owner with own schedule.
    canonical = [c for c in jabal_actions.canonical_channels(
        bot_module()) if c["chat_id"] == chat.id]
    if canonical and canonical[0].get("added_by") != uid:
        record = canonical[0]
        # Creator recovery: recorded owner lost adminship and the
        # real Telegram creator re-adds the channel.  Only the
        # creator can reclaim; an ordinary admin still joins by
        # approval, so staff cannot seize the record.
        if record.get("owner_access_ok") is False and \
                await jabal_actions.is_creator(bot, chat.id, uid):
            old_owner = record.get("added_by")
            record["added_by"] = uid
            record["owner_access_ok"] = True
            record["bot_access_ok"] = True
            record["staff"] = [
                e for e in (record.get("staff") or [])
                if core.safe_int(e.get("user_id") or 0) not in (uid, old_owner)]
            record["recovered_at"] = core.iso(
                datetime.now(timezone.utc))
            store.put("channels", record["id"], record)
            await render(update, context,
                         f"استعدت: {record.get('title')}. "
                         "صرت مالكها في البوت من جديد.",
                         reply_markup=main_menu_for(uid))
            return
        await jabal_actions.request_join(bot_module(), update,
                                         context, record)
        return
    if any(c.get("chat_id") == chat.id and c.get("added_by") == uid
           for c in existing):
        await render(update, context, f"هذي {noun} مضافة عندك من قبل.",
                     reply_markup=back_markup("channels"))
        return
    if await limit_hit(update, context, "channels"):
        return
    doc = {
        "id": f"ch_{chat.id}", "chat_id": chat.id,
        "chat_type": chat_type,
        "title": chat.title or str(chat.id),
        "username": f"@{chat.username}" if chat.username else "",
        "paused": False, "created_at": core.iso(datetime.now(timezone.utc)),
        "added_by": update.effective_user.id,
    }
    if is_group:
        # A standalone group is its own discussion: protection
        # enforcement finds it by discussion_group_id == chat_id.
        doc["discussion_group_id"] = chat.id
    try:
        def _claim(cur):
            if cur[("channels", doc["id"])]:
                return {}, False
            return {("channels", doc["id"]): doc}, True
        claimed = store.transact_docs(
            [("channels", doc["id"])], _claim)
        if not claimed:
            await render(update, context,
                         f"هذي {noun} مضافة من قبل.",
                         reply_markup=back_markup("channels"))
            return
    except Exception as exc:
        print(f"[bot] add_channel save failed: {exc!r}")
        await render(update, context,
            f"وصلت ل{noun} وتأكدت من الصلاحية، لكن تعذر حفظها.\n\n"
            "جرّب مرة ثانية. إذا تكرر الخطأ فالمشكلة غالبًا في "
            "الاتصال بقاعدة البيانات.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("حاول مرة ثانية",
                                      callback_data="ch_add")],
                [InlineKeyboardButton("القائمة الرئيسية",
                                      callback_data="home")]]))
        return
    invalidate_owner_snapshot()
    clear_state(context)
    await maybe_reward_invite(context, uid)
    await render(update, context,
        f"أضفت {noun}: {doc['title']} ({doc['username'] or doc['chat_id']})",
        reply_markup=main_menu_for(update.effective_user.id))


def channel_picker(prefix: str, user_id: int,
                   back_target: str = "home") -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(
        core.strip_emojis(ch.get("title") or "قناة") or "قناة",
        callback_data=f"{prefix}:{ch['id']}")]
        for ch in channels_for(user_id) if not ch.get("paused")
        and not channel_frozen(ch)
        and jabal_actions.channel_can(
            bot_module(), ch, user_id, "schedule_post")]
    rows.append([InlineKeyboardButton("الرجوع", callback_data=back_target)])
    return InlineKeyboardMarkup(rows)


# ---------------------------------------------------------------- posts
def make_post(channel: dict, content: dict, when: datetime,
              caption: str = "", buttons=None, recurrence=None,
              template_id: str = "", batch_id: str = "",
              batch_index: int = 0, batch_total: int = 0,
              created_by: int | None = None) -> dict:
    digest = core.content_hash(content.get("type", ""),
                               content.get("file_unique_id", ""),
                               content.get("text", ""), caption)
    try:
        jabal_actions.log_staff(
            bot_module(), channel, created_by, "جدولة",
            f"جدولة منشور في {channel.get('title')}")
    except Exception:
        pass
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
        "created_by": created_by,
    }


MEDIA_MAX_BYTES = {"photo": 10 * 1024 * 1024,
                   "video": 50 * 1024 * 1024,
                   "animation": 50 * 1024 * 1024,
                   "document": 50 * 1024 * 1024,
                   "audio": 50 * 1024 * 1024,
                   "voice": 50 * 1024 * 1024}


def extract_content(message) -> dict | None:
    for kind in ("photo", "video", "document", "animation",
                 "audio", "voice"):
        obj = getattr(message, kind, None)
        if obj:
            item = obj[-1] if kind == "photo" else obj
            size = int(getattr(item, "file_size", 0) or 0)
            if size > MEDIA_MAX_BYTES[kind]:
                return None
    # Duration/size/mime ride along: caption cost and caps are
    # computed from them before any download or Gemini call.
    if message.photo:
        photo = message.photo[-1]
        return {"type": "photo", "file_id": photo.file_id,
                "file_unique_id": photo.file_unique_id,
                "file_size": int(getattr(photo, "file_size", 0) or 0)}
    if message.video:
        v = message.video
        return {"type": "video", "file_id": v.file_id,
                "file_unique_id": v.file_unique_id,
                "file_size": int(getattr(v, "file_size", 0) or 0),
                "duration": int(getattr(v, "duration", 0) or 0),
                "mime_type": getattr(v, "mime_type", "") or ""}
    if message.document:
        d = message.document
        return {"type": "document", "file_id": d.file_id,
                "file_unique_id": d.file_unique_id,
                "file_name": getattr(d, "file_name", "") or "",
                "file_size": int(getattr(d, "file_size", 0) or 0),
                "mime_type": getattr(d, "mime_type", "") or ""}
    if message.animation:
        a = message.animation
        return {"type": "animation", "file_id": a.file_id,
                "file_unique_id": a.file_unique_id,
                "file_size": int(getattr(a, "file_size", 0) or 0),
                "duration": int(getattr(a, "duration", 0) or 0),
                "mime_type": getattr(a, "mime_type", "") or ""}
    if getattr(message, "audio", None):
        a = message.audio
        return {"type": "audio", "file_id": a.file_id,
                "file_unique_id": a.file_unique_id,
                "file_name": getattr(a, "file_name", "") or "",
                "file_size": int(getattr(a, "file_size", 0) or 0),
                "duration": int(getattr(a, "duration", 0) or 0),
                "mime_type": getattr(a, "mime_type", "") or ""}
    if getattr(message, "voice", None):
        v = message.voice
        return {"type": "voice", "file_id": v.file_id,
                "file_unique_id": v.file_unique_id,
                "file_size": int(getattr(v, "file_size", 0) or 0),
                "duration": int(getattr(v, "duration", 0) or 0),
                "mime_type": getattr(v, "mime_type", "") or "audio/ogg"}
    if message.text:
        return {"type": "text", "text": message.text}
    return None


async def start_schedule(update: Update, context, ch_id: str | None = None):
    if not channels_for(update.effective_user.id):
        await render(update, context,
            "ما عندك قنوات بعد. أضف قناة أولًا من «القنوات».",
            reply_markup=BACK)
        return
    if ch_id is None:
        await render(update, context,
            "اختر القناة:", reply_markup=channel_picker("sched_ch", update.effective_user.id))
        return
    ch = jabal_actions.canonical_channel(bot_module(), ch_id)
    if not ch or not jabal_actions.channel_can(
            bot_module(), ch, update.effective_user.id,
            "schedule_post"):
        await show_channels(update, context)
        return
    context.user_data.update({"state": "sched_content", "channel": ch})
    if context.user_data.pop("pending_understood", None) \
            and context.user_data.get("content"):
        await show_schedule_understanding(update, context)
        return
    default_tpl = get_user_settings(
        update.effective_user.id).get("default_template_id")
    if default_tpl and not context.user_data.get("template_body"):
        template = store.get("templates", default_tpl)
        if template and visible(template, update.effective_user.id,
                                "added_by"):
            context.user_data.update({
                "template_body": template["body"],
                "template_id": template["id"]})
    await render(update, context,
        f"جدولة في {ch.get('title')}\n"
        "أرسل المنشور الآن: نص أو صورة أو فيديو أو ملف.\n"
        "التعليق اللي مع الوسائط يصير وصف المنشور. "
        "أو اختر منشورًا جاهزًا من مكتبة الوسائط بزر.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("اختر من مكتبة الوسائط",
                                  callback_data="sched_media")],
            [InlineKeyboardButton("الرجوع", callback_data="schedule")]]))


async def schedule_content_received(update: Update, context):
    content = extract_content(update.message)
    if not content:
        await render(update, context, "أرسل نص أو صورة أو فيديو أو ملف.",
                     reply_markup=back_markup("schedule"))
        return
    caption = update.message.caption or ""
    # «<حديث طويل> انشر بعد دقيقتين وكرره ٣ مرات كل دقيقتين»:
    # the instruction tail is not part of the post. Split it and
    # confirm the understanding instead of swallowing the whole
    # message as content and asking daily-recurrence buttons.
    if content.get("type") == "text":
        split = core.split_schedule_instruction(content.get("text"))
        if split and split["content"]:
            context.user_data.update({
                "content": {"type": "text", "text": split["content"]},
                "caption": "",
                "when": datetime.now(timezone.utc) + timedelta(
                    seconds=split["delay_seconds"]),
                "recurrence": split["recurrence"],
                "sched_adjusted": split["adjusted"]})
            await show_schedule_understanding(update, context)
            return
    context.user_data.update({"content": content, "caption": caption})
    await show_when(update, context, back_target="schedule")


async def show_schedule_understanding(update, context):
    """Confirmation that shows exactly what was understood:
    channel, first publish time, repeat interval and count."""
    data = context.user_data
    uid = update.effective_user.id
    ch = data.get("channel") or {}
    when = data.get("when") or datetime.now(timezone.utc)
    content = data.get("content") or {}
    preview = (content.get("text") or data.get("caption")
               or "منشور وسائط").strip()[:300]
    lines = ["فهمت طلبك:",
             f"القناة: {ch.get('title') or 'قناتك'}",
             "أول نشر: " + core.format_dt(
                 when, user_timezone(uid))]
    summary = core.recurrence_summary(data.get("recurrence"))
    lines.append(summary or "بدون تكرار، مرة وحدة")
    if data.get("sched_adjusted"):
        lines.append(
            "ضبطت أول نشر إلى بعد 30 ثانية وهو أقل وقت مسموح "
            "حتى لا يصير سبامًا.")
    lines += ["", preview, "", "أكد الجدولة أو ألغِ، ما جدولت شيئًا بعد."]
    context.user_data["state"] = "sched_understood"
    await render(update, context, "\n".join(lines),
                 reply_markup=InlineKeyboardMarkup([
                     [InlineKeyboardButton(
                         "تأكيد الجدولة", callback_data="btn:confirm")],
                     [InlineKeyboardButton(
                         "الرجوع", callback_data="schedule")]]))


def preset_when(key: str, tz_name: str = TZ_NAME) -> datetime:
    """Ready-made start times behind buttons, no typing needed."""
    now = core.now_tz(tz_name)
    if key == "1h":
        return now + timedelta(hours=1)
    if key == "3h":
        return now + timedelta(hours=3)
    day_hour = {"today20": (0, 20), "tom9": (1, 9), "tom20": (1, 20),
                "d2_20": (2, 20)}.get(key, (1, 20))
    days, hour = day_hour
    when = (now + timedelta(days=days)).replace(
        hour=hour, minute=0, second=0, microsecond=0)
    if when <= now:  # "اليوم 8 مساءً" after 8pm means tomorrow 8pm
        when += timedelta(days=1)
    return when


def default_when(user_id: int) -> datetime:
    """Next occurrence of the user's default publish time."""
    settings = get_user_settings(user_id)
    now = core.now_tz(settings["timezone"])
    hour, minute = core.parse_time_of_day(settings["default_time"])
    when = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if when <= now:
        when += timedelta(days=1)
    return when


def recurrence_from_setting(value: str):
    if value == "daily":
        return {"kind": "daily"}
    if value == "weekly":
        return {"kind": "weekly"}
    if value.startswith("interval:"):
        try:
            days = int(value.split(":", 1)[1])
        except (TypeError, ValueError):
            return None
        return {"kind": "interval", "days": max(1, min(days, 365))}
    return None


def default_batch_interval(user_id: int) -> int:
    value = get_user_settings(user_id).get("default_recurrence", "none")
    if value == "weekly":
        return 7
    if value.startswith("interval:"):
        try:
            return max(1, min(int(value.split(":", 1)[1]), 365))
        except (TypeError, ValueError):
            return 1
    return 1


WHEN_BUTTONS = [
    [("نشر فوري", "when:now"), ("بعد ساعة", "when:preset:1h")],
    [("بعد 3 ساعات", "when:preset:3h"),
     ("اليوم 8 مساءً", "when:preset:today20")],
    [("بكرة 9 صباحًا", "when:preset:tom9"),
     ("بكرة 8 مساءً", "when:preset:tom20")],
    [("بعد يومين 8 مساءً", "when:preset:d2_20"),
     ("اختر يوم وساعة", "when:custom")],
]


def when_markup(extra_rows=None, back_target="home"):
    rows = [[InlineKeyboardButton(label, callback_data=data)
             for label, data in row] for row in WHEN_BUTTONS]
    rows.extend(extra_rows or [])
    rows.append([InlineKeyboardButton("الرجوع", callback_data=back_target)])
    return InlineKeyboardMarkup(rows)


async def show_when(update: Update, context, back_target: str = "home",
                    notice: str = ""):
    context.user_data["state"] = "sched_when"
    await render(update, context,
                 (notice + "\n\n" if notice else "")
                 + "متى ينشر؟ اختر بزر، ما يحتاج تكتب شيئًا.",
                 reply_markup=when_markup(
                     [[InlineKeyboardButton(
                         "وقتي الافتراضي", callback_data="when:default"),
                       InlineKeyboardButton(
                         "تطبيق قالب", callback_data="when:template")]],
                     back_target))


async def ask_recurrence(update: Update, context):
    context.user_data["state"] = "sched_recurrence"
    rows = [
        [InlineKeyboardButton("تكراري الافتراضي",
                              callback_data="rec:default")],
        [InlineKeyboardButton("مرة وحدة", callback_data="rec:none"),
         InlineKeyboardButton("كل يوم", callback_data="rec:daily")],
        [InlineKeyboardButton("كل يومين", callback_data="rec:interval:2"),
         InlineKeyboardButton("كل 3 أيام", callback_data="rec:interval:3")],
        [InlineKeyboardButton("كل 5 أيام", callback_data="rec:interval:5"),
         InlineKeyboardButton("كل أسبوع", callback_data="rec:weekly")],
        [InlineKeyboardButton("كل 5 دقائق",
                              callback_data="rec:interval_s:300"),
         InlineKeyboardButton("كل ساعة",
                              callback_data="rec:interval_s:3600")],
        [InlineKeyboardButton("اختر عدد الأيام",
                              callback_data="rec:custom")],
        [InlineKeyboardButton("الرجوع", callback_data="back:when")],
    ]
    await render(update, context,
        "التكرار؟ اختر بزر، ما يحتاج تكتب شيئًا.\n"
        "أو اكتب مثل: كرره 3 مرات كل دقيقتين، أو كل 45 ثانية. "
        "أقل فاصل 30 ثانية حتى لا يصير سبامًا.",
        reply_markup=InlineKeyboardMarkup(rows))



# ------------------------------------------------- button date/time picker
# Every time choice can be made with buttons: day -> hour -> minute ->
# confirm. Typing a time stays available only as an explicit option.
def _hour_label(hour: int) -> str:
    if hour == 0:
        return "12 ليلًا"
    if hour < 12:
        return f"{hour} صباحًا"
    if hour == 12:
        return "12 ظهرًا"
    return f"{hour - 12} مساءً"


def _day_label(offset: int, tz_name: str) -> str:
    date = (core.now_tz(tz_name) + timedelta(days=offset)).strftime("%d-%m")
    names = {0: "اليوم", 1: "بكرة", 2: "بعد يومين"}
    return f"{names.get(offset, f'بعد {offset} أيام')} ({date})"


def picker_datetime(context, uid: int) -> datetime:
    pick = context.user_data.get("dtp") or {}
    tz_name = user_timezone(uid)
    base = core.now_tz(tz_name) + timedelta(days=int(pick.get("day", 1)))
    return base.replace(hour=int(pick.get("hour", 20)),
                        minute=int(pick.get("minute", 0)),
                        second=0, microsecond=0)


async def start_datetime_picker(update, context, target: str,
                                post_id: str = "", mode: str = ""):
    context.user_data["dtp"] = {"target": target, "post_id": post_id,
                                "mode": mode, "day": 1, "hour": 20,
                                "minute": 0}
    await show_dtp_day(update, context)


async def show_dtp_day(update, context):
    uid = update.effective_user.id
    tz_name = user_timezone(uid)
    offsets = [0, 1, 2, 3, 4, 5, 6, 7, 14, 30]
    rows = [[InlineKeyboardButton(_day_label(o, tz_name),
                                  callback_data=f"dtp:day:{o}")
             for o in offsets[i:i + 2]]
            for i in range(0, len(offsets), 2)]
    rows.append([InlineKeyboardButton(
        "أكتب الوقت بنفسي (اختياري)", callback_data="dtp:type")])
    rows.append([InlineKeyboardButton("الرجوع",
                                      callback_data="dtp:cancel")])
    await render(update, context,
                 "اختر اليوم بزر، وبعدها الساعة والدقيقة. "
                 "ما يحتاج تكتب شيئًا.",
                 reply_markup=InlineKeyboardMarkup(rows))


async def show_dtp_hour(update, context):
    pick = context.user_data.get("dtp") or {}
    rows = [[InlineKeyboardButton(_hour_label(h),
                                  callback_data=f"dtp:hour:{h}")
             for h in range(start, start + 4)]
            for start in range(0, 24, 4)]
    rows.append([InlineKeyboardButton("الرجوع لاختيار اليوم",
                                      callback_data="dtp:back_day")])
    await render(update, context,
                 f"اليوم: {_day_label(int(pick.get('day', 1)), user_timezone(update.effective_user.id))}\n"
                 "اختر الساعة بزر.",
                 reply_markup=InlineKeyboardMarkup(rows))


async def show_dtp_minute(update, context):
    rows = [[InlineKeyboardButton(f"{m:02d}",
                                  callback_data=f"dtp:min:{m}")
             for m in range(start, start + 20, 5)]
            for start in (0, 20, 40)]
    rows.append([InlineKeyboardButton("الرجوع لاختيار الساعة",
                                      callback_data="dtp:back_hour")])
    await render(update, context, "اختر الدقيقة بزر.",
                 reply_markup=InlineKeyboardMarkup(rows))


async def show_dtp_confirm(update, context):
    uid = update.effective_user.id
    when = picker_datetime(context, uid)
    past = when <= datetime.now(timezone.utc)
    rows = [
        [InlineKeyboardButton("تأكيد هذا الموعد",
                              callback_data="dtp:confirm")],
        [InlineKeyboardButton("تغيير اليوم", callback_data="dtp:back_day"),
         InlineKeyboardButton("تغيير الساعة",
                              callback_data="dtp:back_hour")],
        [InlineKeyboardButton("تغيير الدقيقة",
                              callback_data="dtp:back_min")],
        [InlineKeyboardButton("الرجوع", callback_data="dtp:cancel")],
    ]
    await render(update, context,
                 "الموعد المختار:\n"
                 + core.format_dt(when, user_timezone(uid))
                 + ("\nهذا الوقت مرّ، فبينشر فورًا عند التأكيد."
                    if past else ""),
                 reply_markup=InlineKeyboardMarkup(rows))


async def apply_datetime_picker(update, context):
    uid = update.effective_user.id
    pick = context.user_data.get("dtp") or {}
    if not pick:
        return
    when = picker_datetime(context, uid)
    context.user_data.pop("dtp", None)
    target = pick.get("target")
    if target == "sched":
        context.user_data["when"] = when
        await ask_recurrence(update, context)
    elif target == "batch":
        context.user_data["batch_start"] = when
        await batch_ask_interval(update, context)
    elif target == "post":
        await post_apply_reschedule(update, context,
                                    pick.get("post_id", ""), when)
    elif target == "bulk":
        context.user_data["pending_bulk_when"] = core.iso(when)
        await show_pending_bulk_confirm(
            update, context, "reschedule", pick.get("mode", "selected"))
    else:
        await show_home(update, context)


async def show_interval_picker(update, context, target: str):
    context.user_data["intp_target"] = target
    rows = [[InlineKeyboardButton(
                "كل يوم" if d == 1 else "كل يومين" if d == 2
                else f"كل {d} أيام",
                callback_data=f"intp:{target}:{d}")
             for d in range(start, min(start + 5, 31))]
            for start in range(1, 31, 5)]
    back = "back:recurrence" if target == "rec" else "batch_interval_ask"
    rows.append([InlineKeyboardButton("الرجوع", callback_data=back)])
    await render(update, context,
                 "اختر عدد الأيام بزر. ما يحتاج تكتب شيئًا.",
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
    if context.user_data.get("buttons_building"):
        rows.append([InlineKeyboardButton(
            "أكتبها بنفسي (اختياري)", callback_data="btn:type")])
    else:
        rows.append([InlineKeyboardButton("أبني أزراري بالأزرار",
                                          callback_data="btn:custom")])
    rows.append([InlineKeyboardButton("بدون أزرار، تخطى",
                                      callback_data="btn:none")])
    rows.append([InlineKeyboardButton("الرجوع",
                                      callback_data="back:recurrence")])
    _when = context.user_data.get("when")
    _summary = core.recurrence_summary(
        context.user_data.get("recurrence"))
    _understood = ""
    if _when:
        _understood = ("فهمت: أول نشر "
                       + core.format_dt(
                           _when, user_timezone(update.effective_user.id))
                       + (f"، {_summary}" if _summary
                          else "، بدون تكرار") + ".\n\n")
    await render(update, context,
        _understood
        + "أزرار تحت المنشور (اختياري)\n"
        "يعني زر يضغطه المتابع فيفتح رابط. مثال: زر «اشترك في القناة» "
        "يفتح قناتك، وزر «الموقع» يفتح موقعك.\n\n"
        "اختر زر جاهز وبعدها اختر رابطه بزر، أو ابنِ أكثر من زر، "
        "أو تخطى بدون أزرار. الكتابة اختيارية بس.",
        reply_markup=InlineKeyboardMarkup(rows))


async def preview_buttons(update: Update, context):
    """Show the real buttons and ask to confirm before saving.

    Suspicious links get a clear warning here, before scheduling or
    publishing, with continue/edit choices. Warning only, never a
    block (owner decision 2027-01-01)."""
    context.user_data["state"] = "sched_buttons_preview"
    rows = context.user_data.get("buttons") or []
    markup_rows = [[InlineKeyboardButton(
        core.strip_emojis(btn["text"]) or "رابط", url=btn["url"])
                    for btn in row] for row in rows]
    suspicious = core.suspicious_buttons(rows)
    text = core.buttons_preview_text(rows)
    if suspicious:
        lines = ["", "تنبيه: رابط يبدو مريبًا"]
        for btn, reasons in suspicious:
            lines.append(f"- زر «{btn['text']}»: {btn['url']}")
            lines.extend(f"  {reason}." for reason in reasons)
        lines.append(
            "تأكد إن الرابط من مصدر تثق فيه قبل ما ينشر، "
            "لأن متابعينك بيضغطونه من قناتك. تقدر تكمل "
            "إذا أنت متأكد، أو تعدّل الأزرار.")
        text += "\n" + "\n".join(lines)
    markup_rows.append([
        InlineKeyboardButton(
            "متابعة رغم التحذير" if suspicious else "تأكيد الجدولة",
            callback_data="btn:confirm"),
        InlineKeyboardButton("أضف زرًا آخر", callback_data="btn:add")])
    markup_rows.append([
        InlineKeyboardButton("تعديل الأزرار", callback_data="btn:edit")])
    markup_rows.append([InlineKeyboardButton(
        "بدون أزرار، تخطى", callback_data="btn:none")])
    markup_rows.append([InlineKeyboardButton(
        "الرجوع", callback_data="btn:edit")])
    await render(update, context, text,
                 reply_markup=InlineKeyboardMarkup(markup_rows))


async def confirm_schedule(update: Update, context):
    data = context.user_data
    ch, when = data["channel"], data["when"]
    caption = data.get("caption", "")
    if data.get("template_body"):
        title = caption or data["content"].get("text", "")
        caption = core.render_template(data["template_body"], {
            "title": title, "channel": ch.get("title", ""),
            "date": when.strftime("%Y-%m-%d"), "n": 1, "total": 1})
        if data["content"]["type"] == "text":
            data["content"]["text"] = caption
            caption = ""
    if await limit_hit(update, context, "posts"):
        return
    if not await schedule_rate_ok(update, context):
        return
    post = make_post(ch, data["content"], when, caption,
                     data.get("buttons"), data.get("recurrence"),
                     data.get("template_id", ""),
                     created_by=update.effective_user.id)
    # dedup warning (not a hard block for an explicit manual schedule)
    dedup_days = get_user_settings(
        update.effective_user.id).get("dedup_days", 30)
    dup = bool(dedup_days) and core.is_duplicate(
        store.list("logs"), ch["chat_id"], post["content_hash"],
        float(dedup_days) * 24)
    store.put("posts", post["id"], post)
    await maybe_reward_invite(context, update.effective_user.id)
    clear_state(context)
    immediate = when <= datetime.now(timezone.utc) + timedelta(seconds=30)
    note = "\nتنبيه: نفس المحتوى نُشر قبل في هذي القناة." if dup else ""
    await render(update, context,
        ("بينشر الآن." if immediate else
         f"مجدول: {core.format_dt(when, user_timezone(update.effective_user.id))} في {ch.get('title')}")
        + note,
        reply_markup=main_menu_for(update.effective_user.id))
    if immediate:
        await publish_due(context.application)


# ---------------------------------------------------------------- batch
async def start_batch(update: Update, context, ch_id: str | None = None):
    if not channels_for(update.effective_user.id):
        await render(update, context,
            "ما عندك قنوات بعد. أضف قناة أولًا.", reply_markup=BACK)
        return
    if ch_id is None:
        markup = channel_picker("batch_ch", update.effective_user.id)
        if own_batch_cycles(update.effective_user.id):
            lang = user_language(update.effective_user.id)
            markup = InlineKeyboardMarkup(
                list(markup.inline_keyboard) + [[InlineKeyboardButton(
                    tr(lang, "دورات الدفعات الشغالة",
                       "Active batch cycles"),
                    callback_data="batch_cycles_list")]])
        await render(update, context,
            "دفعة وسائط لأي قناة؟", reply_markup=markup)
        return
    ch = jabal_actions.canonical_channel(bot_module(), ch_id)
    if not ch or not jabal_actions.channel_can(
            bot_module(), ch, update.effective_user.id,
            "schedule_post"):
        await show_channels(update, context)
        return
    context.user_data.update({"state": "batch_collect", "channel": ch,
                              "batch_items": []})
    default_tpl = get_user_settings(
        update.effective_user.id).get("default_template_id")
    if default_tpl:
        template = store.get("templates", default_tpl)
        if template and visible(template, update.effective_user.id,
                                "added_by"):
            context.user_data.update({
                "batch_template": template["body"],
                "batch_template_id": template["id"],
                "batch_template_name": template.get("name", "قالب")})
    await render(update, context,
        f"دفعة لـ{ch.get('title')}\n"
        "أرسل الصور/الفيديوهات/الملفات واحد ورا الثاني "
        "(مثال: 15 صورة)، وبعد ما تخلص اضغط زر «تم» اللي يظهر تحت آخر رسالة.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("تم، جدولها", callback_data="batch_done"),
             InlineKeyboardButton("أضف من مكتبة الوسائط",
                                  callback_data="batch_media")],
            [InlineKeyboardButton("الرجوع", callback_data="batch")]]))


async def batch_item_received(update: Update, context):
    content = extract_content(update.message)
    if not content or content["type"] == "text":
        await render(update, context, "الدفعة وسائط فقط: صورة/فيديو/ملف.",
                     reply_markup=InlineKeyboardMarkup([
                         [InlineKeyboardButton(
                             "تم، جدولها", callback_data="batch_done")],
                         [InlineKeyboardButton(
                             "الرجوع", callback_data="home")]]))
        return
    content["caption"] = update.message.caption or ""
    items = context.user_data.setdefault("batch_items", [])
    if len(items) >= 100:
        await render(update, context,
                     "الدفعة حدها 100 عنصر. اضغط «تم» لجدولة "
                     "اللي أرسلته، ثم ابدأ دفعة جديدة.",
                     reply_markup=InlineKeyboardMarkup([[
                         InlineKeyboardButton(
                             f"تم ({len(items)}) وجدّلها",
                             callback_data="batch_done")]]))
        return
    items.append(content)
    await render(update, context,
        f"استلمت {len(items)}. أرسل الباقي، أو اضغط زر «تم» تحت آخر رسالة.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(f"تم ({len(items)}) وجدّلها",
                                  callback_data="batch_done"),
             InlineKeyboardButton("أضف من مكتبة الوسائط",
                                  callback_data="batch_media")],
            [InlineKeyboardButton("الرجوع", callback_data="home")]]))


async def batch_ask_config(update: Update, context):
    items = context.user_data.get("batch_items", [])
    if not items:
        await render(update, context,
                     "ما أرسلت وسائط بعد. أرسل الصور أولًا ثم اضغط زر «تم».",
                     reply_markup=InlineKeyboardMarkup([
                         [InlineKeyboardButton(
                             "تم، جدولها", callback_data="batch_done")],
                         [InlineKeyboardButton(
                             "الرجوع", callback_data="home")]]))
        return
    context.user_data["state"] = "batch_config"
    chosen = context.user_data.get("batch_template_name", "")
    rows = [[InlineKeyboardButton(label, callback_data="batch_start:" + data.split(":")[-1])
             for label, data in row if data != "when:now"]
            for row in WHEN_BUTTONS]
    rows = [r for r in rows if r]
    rows.append([InlineKeyboardButton("وقتي الافتراضي",
                                      callback_data="batch_start:default"),
                 InlineKeyboardButton("اختر قالبًا للدفعة",
                                      callback_data="batch_tpl")])
    rows.append([InlineKeyboardButton("الرجوع", callback_data="back:batch")])
    await render(update, context,
        f"عندك {len(items)} عنصر.\n"
        + (f"القالب المختار: {chosen}\n" if chosen else "")
        + "متى يبدأ أول عنصر؟ اختر بزر، وبعدها أخيّرك كل كم يوم "
          "ينزل عنصر، بدون ما تكتب شيئًا.",
        reply_markup=InlineKeyboardMarkup(rows))


async def batch_ask_interval(update: Update, context):
    context.user_data["state"] = "batch_config"
    start = context.user_data.get("batch_start")
    rows = [
        [InlineKeyboardButton("تكراري الافتراضي",
                              callback_data="batch_interval:default")],
        [InlineKeyboardButton("كل يوم", callback_data="batch_interval:1"),
         InlineKeyboardButton("كل يومين", callback_data="batch_interval:2")],
        [InlineKeyboardButton("كل 3 أيام", callback_data="batch_interval:3"),
         InlineKeyboardButton("كل 5 أيام", callback_data="batch_interval:5")],
        [InlineKeyboardButton("كل أسبوع", callback_data="batch_interval:7"),
         InlineKeyboardButton("اختر عدد الأيام",
                              callback_data="batch_interval:custom")],
        [InlineKeyboardButton("الرجوع", callback_data="batch_done")],
    ]
    await render(update, context,
        f"أول عنصر: {core.format_dt(start, user_timezone(update.effective_user.id)) if start else ''}\n"
        "كل كم يوم ينزل عنصر؟ اختر بزر.",
        reply_markup=InlineKeyboardMarkup(rows))


async def batch_confirm_screen(update: Update, context):
    items = context.user_data.get("batch_items", [])
    start = context.user_data.get("batch_start")
    interval = context.user_data.get("batch_interval", 1)
    times = core.distribute_batch(len(items), start, interval) if items and start else []
    label = {1: "كل يوم", 2: "كل يومين", 7: "كل أسبوع"}.get(
        interval, f"كل {interval} أيام")
    lang = user_language(update.effective_user.id)
    order = context.user_data.get("batch_order", "ordered")
    cycles = batch_cycles.valid_cycles(
        context.user_data.get("batch_cycles", 1))
    rows = [
        [InlineKeyboardButton(
            tr(lang, "بالترتيب", "In order")
            + (tr(lang, " (الحالي)", " (current)") if order == "ordered" else ""),
            callback_data="batch_order:ordered"),
         InlineKeyboardButton(
            tr(lang, "عشوائي", "Random")
            + (tr(lang, " (الحالي)", " (current)") if order == "random" else ""),
            callback_data="batch_order:random")],
        [InlineKeyboardButton(
            tr(lang, "مرة واحدة", "Once")
            + (tr(lang, " (الحالي)", " (current)") if cycles == 1 else ""),
            callback_data="batch_cycles:1"),
         InlineKeyboardButton(
            tr(lang, "تكرار", "Repeat")
            + (tr(lang, " (الحالي)", " (current)") if cycles != 1 else ""),
            callback_data="batch_cycles:0")],
    ]
    if cycles != 1:
        rows.append([
            InlineKeyboardButton(
                tr(lang, "بلا نهاية", "Endless")
                + (tr(lang, " (الحالي)", " (current)") if cycles == 0 else ""),
                callback_data="batch_cycles:0"),
            InlineKeyboardButton(
                tr(lang, "دورتان", "2 cycles")
                + (tr(lang, " (الحالي)", " (current)") if cycles == 2 else ""),
                callback_data="batch_cycles:2"),
            InlineKeyboardButton(
                tr(lang, "3 دورات", "3 cycles")
                + (tr(lang, " (الحالي)", " (current)") if cycles == 3 else ""),
                callback_data="batch_cycles:3"),
            InlineKeyboardButton(
                tr(lang, "5 دورات", "5 cycles")
                + (tr(lang, " (الحالي)", " (current)") if cycles == 5 else ""),
                callback_data="batch_cycles:5")])
    rows += [
        [InlineKeyboardButton("تأكيد الجدولة", callback_data="batch_confirm")],
        [InlineKeyboardButton("تغيير البداية", callback_data="batch_done"),
         InlineKeyboardButton("تغيير الفاصل",
                              callback_data="batch_interval_ask")],
        [InlineKeyboardButton("الرجوع", callback_data="back:batch")],
    ]
    cycle_line = tr(
        lang,
        ("مرة واحدة." if cycles == 1 else
         "تتكرر بلا نهاية حتى توقفها من شاشة الدفعة." if cycles == 0
         else f"تتكرر {cycles} دورات."),
        ("Once." if cycles == 1 else
         "Repeats endlessly until you stop it from the batch screen."
         if cycles == 0 else f"Repeats {cycles} cycles."))
    await render(update, context,
        f"جدولة {len(items)} عنصر، عنصر {label}.\n"
        + (f"الأول: {core.format_dt(times[0], user_timezone(update.effective_user.id))}\n"
           f"الأخير: {core.format_dt(times[-1], user_timezone(update.effective_user.id))}\n" if times else "")
        + cycle_line + "\n"
        + tr(lang,
             f"التكلفة: {len(items)} من سعة الجدولة أثناء الانتظار، "
             "وبدون طلبات ذكية. كل دورة جديدة تنحسب منشوراتها "
             "على السعة من جديد.",
             f"Cost: {len(items)} of scheduled-post capacity while "
             "waiting, no smart requests. Each new cycle counts "
             "against capacity again."),
        reply_markup=InlineKeyboardMarkup(rows))


def _batch_posts(uid, ch, items, start, interval,
                 template_body="", template_id="",
                 index_offset=0, total=None, batch_id=None):
    """Build (not save) batch posts; shared by direct scheduling
    and by limit-queue promotion."""
    times = core.distribute_batch(len(items), start, interval)
    batch_id = batch_id or core.new_id("batch_")
    total = total or (index_offset + len(items))
    posts = []
    for i, (item, when) in enumerate(zip(items, times), start=1):
        item = dict(item)
        caption = item.pop("caption", "")
        if template_body:
            caption = core.render_template(template_body, {
                "title": caption, "n": index_offset + i,
                "total": total, "channel": ch.get("title", ""),
                "date": when.strftime("%Y-%m-%d")})
        if item.get("type") != "text":
            caption = caption[:1024]  # Telegram media caption cap
        posts.append(make_post(
            ch, item, when, caption, template_id=template_id,
            batch_id=batch_id, batch_index=index_offset + i,
            batch_total=total, created_by=uid))
        try:
            save_media_item(item, caption, uid)
        except ValueError:
            pass  # library full: scheduling still proceeds
    return posts, times



def own_batch_cycles(uid):
    out = []
    for d in store.list("batch_cycles"):
        if d.get("status") != "active":
            continue
        if str(d.get("user_id")) == str(uid):
            out.append(d)
            continue
        ch = store.get("channels", d.get("channel_id") or "") or {}
        if str(ch.get("added_by")) == str(uid):
            out.append(d)
    return out


def _save_batch_cycle(uid, ch, items, start, interval, order,
                      cycles, template="", template_id="",
                      last_key=""):
    """Persist a repeating batch. Only the next cycle is ever
    materialised as posts; this doc is the cycle definition."""
    if cycles == 1:
        return None
    doc = {
        "id": core.new_id("bcycle_"), "user_id": uid,
        "channel_id": ch.get("id"), "items": [dict(i) for i in items],
        "interval": max(1, min(365, core.safe_int(interval, 1)
                               or 1)), "order": order,
        "cycles_total": cycles, "cycles_done": 1,
        "next_start": core.iso(start + timedelta(
            days=max(1, min(365, core.safe_int(interval, 1)
                            or 1)) * len(items))),
        "template": template, "template_id": template_id,
        "last_key": last_key, "status": "active",
        "notified_for": 0,
        "created_at": core.iso(datetime.now(timezone.utc))}
    store.put("batch_cycles", doc["id"], doc)
    return doc


async def show_batch_cycles(update, context):
    uid = update.effective_user.id
    lang = user_language(uid)
    cycles = own_batch_cycles(uid)
    rows = []
    for d in cycles[:20]:
        ch = store.get("channels", d.get("channel_id") or "") or {}
        total = d.get("cycles_total") or 0
        label = tr(
            lang,
            f"إيقاف دورة {ch.get('title', '')} "
            f"({len(d.get('items') or [])} عنصر، "
            + ("بلا نهاية" if not total else
               f"دورة {d.get('cycles_done', 1)} من {total}") + ")",
            f"Stop cycle {ch.get('title', '')} "
            f"({len(d.get('items') or [])} items, "
            + ("endless" if not total else
               f"cycle {d.get('cycles_done', 1)} of {total}") + ")")
        rows.append([InlineKeyboardButton(
            label[:60], callback_data=f"batch_cycle_stop:{d['id']}")])
    rows.append([InlineKeyboardButton(
        tr(lang, "الرجوع", "Back"), callback_data="batch")])
    await render(update, context, tr(
        lang,
        f"دورات الدفعات الشغالة ({len(cycles)}). إيقاف الدورة "
        "يمنع الدورات الجاية، والمنشورات المجدولة الحالية تبقى.",
        f"Active batch cycles ({len(cycles)}). Stopping prevents "
        "future cycles; already scheduled posts stay."),
        reply_markup=InlineKeyboardMarkup(rows))


async def stop_batch_cycle(update, context, cycle_id):
    uid = update.effective_user.id
    lang = user_language(uid)
    doc = store.get("batch_cycles", cycle_id)
    # Isolation: creator, or the channel's owner (staff cycles).
    ch = store.get("channels",
                   (doc or {}).get("channel_id") or "") or {}
    if not doc or (str(doc.get("user_id")) != str(uid)
                   and str(ch.get("added_by")) != str(uid)):
        await render(update, context, tr(
            lang, "ما لقيت دورة بهذا الاسم عندك.",
            "No such cycle on your account."),
            reply_markup=back_markup("batch"))
        return
    store.delete("batch_cycles", cycle_id)
    await show_batch_cycles(update, context)


async def advance_batch_cycles(app) -> int:
    """Scheduler tick: materialise the next cycle when due.

    Capacity is checked (and reserved) before creating posts, so
    a cycle never exceeds the scheduled-post limit; when full it
    waits and notifies once per cycle. Channel permission is
    rechecked every cycle (removed staff lose the cycle)."""
    advanced = 0
    now = datetime.now(timezone.utc)
    for doc in store.list("batch_cycles"):
        if doc.get("status") != "active":
            continue
        due = core.parse_iso(doc.get("next_start") or "")
        if not due or due > now:
            continue
        uid = core.safe_int(doc.get("user_id"))
        items = doc.get("items") or []
        if not isinstance(items, list) or not all(
                isinstance(i, dict) for i in items):
            store.delete("batch_cycles", doc["id"])
            continue
        total = core.safe_int(doc.get("cycles_total"))
        done = core.safe_int(doc.get("cycles_done"), 1) or 1
        interval = max(1, min(365,
                               core.safe_int(doc.get("interval"), 1)))
        if not items or (total and done >= total):
            store.delete("batch_cycles", doc["id"])
            continue
        ch = store.get("channels", doc.get("channel_id") or "")
        if ch and channel_frozen(ch):
            if core.safe_int(doc.get("frozen_notified_for")) != done:
                doc["frozen_notified_for"] = done
                store.put("batch_cycles", doc["id"], doc)
                try:
                    await app.bot.send_message(uid, tr(
                        user_language(uid),
                        "دورة دفعتك تنتظر لأن القناة مجمدة فوق "
                        "ما تشمله خطتك. ما انحذف شيء، وتكمل "
                        "إذا جددت أو اشتريت باقة قناة.",
                        "Your batch cycle is waiting because the "
                        "channel is frozen above your plan. "
                        "Nothing was deleted; it resumes when you "
                        "renew or buy a channel pack."))
                except Exception:
                    pass
            continue
        if not ch or not jabal_actions.channel_can(
                bot_module(), ch, uid, "schedule_post"):
            store.delete("batch_cycles", doc["id"])
            try:
                await app.bot.send_message(uid, tr(
                    user_language(uid),
                    "أوقفت دورة دفعة لأن القناة ما عادت موجودة "
                    "أو صلاحيتك فيها تغيرت.",
                    "Stopped a batch cycle: the channel is gone "
                    "or your permission changed."))
            except Exception:
                pass
            continue
        capacity = posts_capacity_left(uid)
        if capacity is not None and len(items) > capacity:
            if core.safe_int(doc.get("notified_for")) != done:
                doc["notified_for"] = done
                store.put("batch_cycles", doc["id"], doc)
                try:
                    await app.bot.send_message(uid, tr(
                        user_language(uid),
                        f"دورة دفعتك الجاية ({len(items)} منشور) "
                        "تنتظر سعة جدولة. بتتجدول تلقائيًا إذا "
                        "توفرت سعة، بدون طلبات ذكية إضافية.",
                        f"Your next batch cycle ({len(items)} posts) "
                        "is waiting for scheduled-post capacity. "
                        "It will schedule automatically when space "
                        "frees up, with no extra smart requests."))
                except Exception:
                    pass
            continue
        if not await _reserve("posts", uid, len(items),
                              posts_capacity_left(uid)):
            continue  # parallel request took capacity; retry tick
        start = max(due, now + timedelta(minutes=5))
        ordered = batch_cycles.ordered_items(
            items, doc.get("order", "ordered"),
            avoid_first_key=doc.get("last_key") or None)
        try:
            posts, _times = _batch_posts(
                uid, ch, ordered, start, interval,
                doc.get("template", ""), doc.get("template_id", ""))
            await store.aput_many("posts", posts)
        finally:
            _release("posts", uid, len(items))
        doc["cycles_done"] = done + 1
        doc["last_key"] = batch_cycles.item_key(ordered[-1])
        doc["next_start"] = core.iso(start + timedelta(
            days=interval * len(items)))
        if total and doc["cycles_done"] >= total:
            store.delete("batch_cycles", doc["id"])
        else:
            store.put("batch_cycles", doc["id"], doc)
        advanced += 1
    return advanced


async def batch_create(update: Update, context, text: str = ""):
    data = context.user_data
    items, ch = data["batch_items"], data["channel"]
    interval = max(1, min(365, core.safe_int(
        data.get("batch_interval"), 1) or 1))
    start = data.get("batch_start")
    uid = update.effective_user.id
    if text:
        import re
        m = re.search(r"كل\s*(\d+)\s*(يوم|أيام|ايام)", text)
        if m:
            interval = max(1, min(365, int(m.group(1))))
            text = text[:m.start()].strip()
        start = core.parse_when(text or "بكرة 20:00", user_timezone(uid))
    if start is None:
        start = default_when(uid)
    # Direct words («انشر وحدة كل يوم وإذا خلصت كرر», «بشكل
    # عشوائي») set order/cycles; buttons set them in user_data.
    # Either way scheduling itself costs no smart requests; a
    # direct request is charged once by the request path.
    if text:
        opts = batch_cycles.parse_options(text) or {}
        if "order" in opts:
            data["batch_order"] = opts["order"]
        if "cycles" in opts:
            data["batch_cycles"] = opts["cycles"]
    order = data.get("batch_order", "ordered")
    cycles = batch_cycles.valid_cycles(data.get("batch_cycles", 1))
    items = batch_cycles.ordered_items(items, order)
    data["batch_items"] = items
    capacity = posts_capacity_left(uid)
    if capacity is not None and len(items) > capacity:
        # Over the scheduled-post limit (e.g. 15 photos, limit
        # 10): no silent partial run, no lost work.  Show the
        # split and let the user choose.
        lang = user_language(uid)
        context.user_data["overflow_pending"] = {
            "kind": "batch", "items": [dict(i) for i in items],
            "channel": ch, "interval": interval,
            "start": core.iso(start),
            "template": data.get("batch_template", ""),
            "template_id": data.get("batch_template_id", ""),
            "order": order, "cycles": cycles,
            "all_items": [dict(i) for i in items],
            "cycle_start": core.iso(start)}
        await render(update, context, limit_overflow.overflow_text(
            "posts", len(items), capacity, lang),
            reply_markup=overflow_markup(lang, "overflow_batch"))
        return
    if not await schedule_rate_ok(update, context, adding=len(items)):
        return
    if not await _reserve("posts", uid, len(items),
                          posts_capacity_left(uid)):
        # A parallel request took the capacity first: re-show
        # the split instead of exceeding the limit.
        await batch_create(update, context)
        return
    try:
        new_posts, times = _batch_posts(
            uid, ch, items, start, interval,
            data.get("batch_template", ""),
            data.get("batch_template_id", ""))
        await store.aput_many("posts", new_posts)
    finally:
        _release("posts", uid, len(items))
    _save_batch_cycle(
        uid, ch, items, start, interval, order, cycles,
        data.get("batch_template", ""),
        data.get("batch_template_id", ""),
        last_key=batch_cycles.item_key(items[-1]) if items else "")
    clear_state(context)
    lang = user_language(uid)
    extra = ""
    if cycles != 1:
        extra = tr(lang,
                   "\nالدورة شغالة: إذا خلصت تبدأ من جديد"
                   + (" بلا نهاية حتى توقفها من شاشة الدفعة."
                      if cycles == 0 else f" حتى {cycles} دورات.")
                   + " كل دورة تنحسب على سعة الجدولة فقط.",
                   "\nCycle on: it restarts when finished"
                   + (" endlessly until you stop it from the batch screen."
                      if cycles == 0 else f" for {cycles} cycles.")
                   + " Each cycle counts against capacity only.")
    if order == "random":
        extra += tr(lang, "\nالترتيب عشوائي، وخلط جديد كل دورة.",
                    "\nRandom order, reshuffled each cycle.")
    await render(update, context,
        f"جدولت {len(items)} عنصر في {ch.get('title')}:\n"
        f"الأول {core.format_dt(times[0], user_timezone(uid))}\n"
        f"الأخير {core.format_dt(times[-1], user_timezone(uid))}"
        + extra,
        reply_markup=main_menu_for(uid))


async def overflow_batch_confirm(update, context):
    """Run what fits now, queue the rest; nothing is lost."""
    uid = update.effective_user.id
    lang = user_language(uid)
    pending = context.user_data.pop("overflow_pending", None)
    if not pending or pending.get("kind") != "batch":
        await render(update, context, tr(
            lang, "ما فيه طلب انتظار عندك الحين.",
            "No waiting request right now."),
            reply_markup=main_menu_for(uid))
        return
    items, ch = pending["items"], pending["channel"]
    capacity = posts_capacity_left(uid)
    now_count, waiting = limit_overflow.split_amount(
        len(items), len(items) if capacity is None else capacity)
    start = core.parse_iso(pending["start"]) or default_when(uid)
    interval = int(pending.get("interval") or 1)
    if now_count and not await _reserve(
            "posts", uid, now_count, posts_capacity_left(uid)):
        now_count, waiting = 0, len(items)
    if now_count:
        try:
            posts, _ = _batch_posts(
                uid, ch, items[:now_count], start, interval,
                pending.get("template", ""),
                pending.get("template_id", ""), total=len(items))
            await store.aput_many("posts", posts)
        finally:
            _release("posts", uid, now_count)
    if waiting:
        queue_limit_overflow(uid, "batch", {
            "items": items[now_count:], "channel": ch,
            "interval": interval,
            "start": core.iso(start + timedelta(
                days=interval * now_count)),
            "template": pending.get("template", ""),
            "template_id": pending.get("template_id", ""),
            "index_offset": now_count, "total": len(items)})
    _all = pending.get("all_items") or items
    _save_batch_cycle(
        uid, ch, _all,
        core.parse_iso(pending.get("cycle_start") or "") or start,
        interval, pending.get("order", "ordered"),
        batch_cycles.valid_cycles(pending.get("cycles", 1)),
        pending.get("template", ""), pending.get("template_id", ""),
        last_key=batch_cycles.item_key(_all[-1]) if _all else "")
    clear_state(context)
    await render(update, context, tr(
        lang,
        f"جدولت {now_count} الآن في {ch.get('title')}، و{waiting} "
        "في قائمة الانتظار تنجدول تلقائيًا عند توفر سعة "
        "(تجدد أو نشر مجدول أو باقة أو ترقية). ما ضاع شيء.",
        f"Scheduled {now_count} now in {ch.get('title')}; "
        f"{waiting} are queued and will schedule automatically "
        "when capacity frees up. Nothing was lost."),
        reply_markup=main_menu_for(uid))


async def promote_limit_queue(app) -> int:
    """Scheduler tick: execute queued overflow work whose limit
    now allows it (renewal, pack bought, upgrade, posts
    published).  Returns how many queue entries advanced."""
    advanced = 0
    for doc in store.list("limit_queue"):
        if doc.get("status") != "waiting":
            continue
        uid = core.safe_int(doc.get("user_id") or 0)
        payload = doc.get("payload") or {}
        try:
            if doc.get("kind") == "batch":
                capacity = posts_capacity_left(uid)
                items = payload.get("items") or []
                if not items:
                    store.delete("limit_queue", doc["id"])
                    continue
                now_count, waiting = limit_overflow.split_amount(
                    len(items),
                    len(items) if capacity is None else capacity)
                if not now_count:
                    continue
                ch = store.get("channels",
                               (payload.get("channel") or {}).get(
                                   "id", ""))
                if ch and channel_frozen(ch):
                    continue  # frozen, kept waiting, never deleted
                if not ch or not jabal_actions.channel_can(
                        bot_module(), ch, uid, "schedule"):
                    # Channel gone or the user's rank was removed
                    # while waiting: never schedule into it.
                    store.delete("limit_queue", doc["id"])
                    await app.bot.send_message(uid, tr(
                        user_language(uid),
                        "ألغيت دفعة الانتظار لأن القناة ما عادت "
                        "موجودة أو صلاحيتك فيها تغيرت.",
                        "Cancelled the queued batch: the channel "
                        "is gone or your permission changed."))
                    continue
                start = core.parse_iso(payload.get("start")) or \
                    datetime.now(timezone.utc)
                if start < datetime.now(timezone.utc):
                    start = datetime.now(timezone.utc) + timedelta(
                        hours=1)
                batch_key = (f"queue_{doc['id']}_"
                             f"{int(payload.get('index_offset') or 0)}")
                already = [x for x in store.list("posts")
                           if x.get("batch_id") == batch_key]
                if not already:
                    if not await _reserve(
                            "posts", uid, now_count,
                            posts_capacity_left(uid)):
                        continue
                    try:
                        posts, _ = _batch_posts(
                            uid, ch, items[:now_count], start,
                            int(payload.get("interval") or 1),
                            payload.get("template", ""),
                            payload.get("template_id", ""),
                            index_offset=int(
                                payload.get("index_offset") or 0),
                            total=payload.get("total"),
                            batch_id=batch_key)
                        await store.aput_many("posts", posts)
                    finally:
                        _release("posts", uid, now_count)
                advanced += 1
                if waiting:
                    payload["items"] = items[now_count:]
                    payload["index_offset"] = int(
                        payload.get("index_offset") or 0) + now_count
                    payload["start"] = core.iso(start + timedelta(
                        days=int(payload.get("interval") or 1)
                        * now_count))
                    doc["payload"] = payload
                    store.put("limit_queue", doc["id"], doc)
                else:
                    store.delete("limit_queue", doc["id"])
                await app.bot.send_message(uid, tr(
                    user_language(uid),
                    f"من قائمة الانتظار: جدولت {now_count} منشور "
                    f"في {ch.get('title')}"
                    + (f"، وباقي {waiting} ينتظر سعة." if waiting
                       else "، وخلصت القائمة."),
                    f"From your waiting queue: scheduled "
                    f"{now_count} posts in {ch.get('title')}"
                    + (f"; {waiting} still waiting." if waiting
                       else "; queue finished.")))
            elif doc.get("kind") == "request_draft":
                remaining = ai_credits_remaining(uid)
                cost = int(payload.get("cost") or 1)
                if remaining is not None and cost > remaining:
                    continue
                if doc.get("notified_at"):
                    continue
                doc["notified_at"] = core.iso(
                    datetime.now(timezone.utc))
                store.put("limit_queue", doc["id"], doc)
                advanced += 1
                lang = payload.get("lang") or user_language(uid)
                await app.bot.send_message(uid, tr(
                    lang,
                    "رصيدك تجدد أو زاد، ومسودتك المنتظرة جاهزة "
                    "للاستئناف بدون ما تعيد كتابتها.",
                    "Your balance renewed or grew; your queued "
                    "draft is ready to resume."),
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton(
                            tr(lang, "استئناف الطلب المنتظر",
                               "Resume queued request"),
                            callback_data=(
                                "overflow_resume:" + doc["id"]))]]))
            elif doc.get("kind") == "media_caption":
                remaining = ai_credits_remaining(uid)
                cost = int(payload.get("cost") or 1)
                if remaining is not None and cost > remaining:
                    continue
                if doc.get("notified_at"):
                    continue
                doc["notified_at"] = core.iso(
                    datetime.now(timezone.utc))
                store.put("limit_queue", doc["id"], doc)
                advanced += 1
                lang = payload.get("lang") or user_language(uid)
                await app.bot.send_message(uid, tr(
                    lang,
                    "رصيدك تجدد أو زاد، وطلب وصف الوسائط المنتظر "
                    "جاهز للاستئناف بدون ما تعيد إرساله.",
                    "Your balance renewed or grew; your queued "
                    "media caption is ready to resume."),
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton(
                            tr(lang, "استئناف وصف الوسائط",
                               "Resume media caption"),
                            callback_data=(
                                "overflow_media_resume:"
                                + doc["id"]))]]))
            elif doc.get("kind") == "captions":
                remaining = ai_credits_remaining(uid)
                items = payload.get("items") or []
                if not items:
                    store.delete("limit_queue", doc["id"])
                    continue
                now_count, waiting = limit_overflow.split_amount(
                    len(items),
                    len(items) if remaining is None else remaining)
                if not payload.get("done_captions") and (
                        not now_count or not ai_assistant.api_key()):
                    continue
                lang = payload.get("lang") or user_language(uid)
                if payload.get("done_captions"):
                    # Charged and captioned in an earlier tick;
                    # only the send failed.  Never re-caption or
                    # re-charge.
                    captions = payload["done_captions"]
                    now_count = len(captions)
                    waiting = len(items) - now_count
                else:
                    if not await _reserve(
                            "ai", uid, now_count,
                            ai_credits_remaining(uid)):
                        continue
                    try:
                        images = []
                        for item in items[:now_count]:
                            tg_file = await app.bot.get_file(
                                item["file_id"])
                            data = await tg_file.download_as_bytearray()
                            images.append(("image/jpeg", bytes(data)))
                        captions = await asyncio.to_thread(
                            ai_assistant.call_gemini_captions,
                            images, lang)
                    except Exception:
                        _release("ai", uid, now_count)
                        raise
                    ai_record_request(uid, credits=now_count,
                                      feature="batch_captions")
                    _release("ai", uid, now_count)
                    payload["done_captions"] = captions
                    doc["payload"] = payload
                    store.put("limit_queue", doc["id"], doc)
                done = [dict(it, caption=cap) for it, cap in
                        zip(items[:now_count], captions)]
                lines = [tr(lang,
                            "أوصاف من قائمة الانتظار جاهزة:",
                            "Queued captions are ready:"), ""]
                lines += [f"{i}. {d.get('caption') or ''}"
                          for i, d in enumerate(done, start=1)]
                if waiting:
                    lines += ["", tr(
                        lang,
                        f"وباقي {waiting} صورة تنتظر تجدد الرصيد.",
                        f"{waiting} photos still wait for "
                        "balance renewal.")]
                # Send before advancing the queue: if the send
                # fails, done_captions stays saved and the next
                # tick re-sends without re-charging.
                await app.bot.send_message(
                    uid, "\n".join(lines)[:3500])
                advanced += 1
                if waiting:
                    payload["items"] = items[now_count:]
                    payload.pop("done_captions", None)
                    doc["payload"] = payload
                    store.put("limit_queue", doc["id"], doc)
                else:
                    store.delete("limit_queue", doc["id"])
        except Exception as exc:
            print(f"[limit-queue] {doc.get('id')}: {exc}")
    return advanced


# ---------------------------------------------------------------- templates
TEMPLATE_EXAMPLE_NAME = "مثال جاهز"
TEMPLATE_EXAMPLE_BODY = ("{title}\n\n"
                         "منشور {n} من {total} في {channel}\n"
                         "التاريخ: {date}\n"
                         "#قناتي")

# Variables are inserted with buttons, never typed: the user presses
# «العنوان» and the bot puts it in place and fills it at publish time.
TEMPLATE_VARIABLES = [
    ("العنوان", "وصف منشورك اللي ترسله"),
    ("القناة", "اسم قناتك"),
    ("التاريخ", "تاريخ النشر"),
    ("الرقم", "رقم المنشور في الدفعة"),
    ("العدد", "عدد منشورات الدفعة كلها"),
]


def display_template(body: str) -> str:
    """Show a template without braces: [العنوان] instead of {title}."""
    names = {"title": "العنوان", "channel": "القناة", "date": "التاريخ",
             "n": "الرقم", "total": "العدد"}
    def repl(m):
        key = core.TEMPLATE_ALIASES.get(m.group(1), m.group(1))
        return f"[{names[key]}]" if key in names else m.group(0)
    return re.sub(r"\{(\w+)\}", repl, body or "")


TEMPLATES_HELP_TEXT = (
    "القوالب\n\n"
    "وش فكرتها؟\n"
    "وصف جاهز تجهّزه مرة وحدة، والبوت يطبقه على منشوراتك كل مرة "
    "بدل ما تعيد كتابة نفس الكلام، مثل توقيع قناتك وهاشتاقاتها "
    "وترقيم منشوراتك.\n\n"
    "مثال: تجهّز القالب كذا، والكلمات بين المعقوفتين أزرار تضغطها "
    "والبوت يعبّيها بنفسه عند النشر:\n"
    "[العنوان]\n\n"
    "منشور [الرقم] من [العدد] في [القناة]\n"
    "التاريخ: [التاريخ]\n"
    "#قناتي\n\n"
    "فإذا كان وصف صورتك «كيف يعمل المحرك؟» وقناتك «كهربيديا» "
    "وهي الصورة الثالثة من 15، يطلع المنشور جاهزًا كذا:\n"
    "كيف يعمل المحرك؟\n\n"
    "منشور 3 من 15 في كهربيديا\n"
    "التاريخ: 2027-01-05\n"
    "#قناتي\n\n"
    "الأزرار اللي تقدر تضيفها لقالبك:\n"
    "- العنوان: وصف منشورك اللي ترسله.\n"
    "- القناة: اسم قناتك.\n"
    "- التاريخ: تاريخ النشر.\n"
    "- الرقم: رقم المنشور في الدفعة، مثل 3.\n"
    "- العدد: عدد منشورات الدفعة كلها، مثل 15.\n"
    "ما تحتاج تكتب أقواسًا ولا تحفظ أي صيغة، اضغط الزر وينضاف "
    "لمكانه.\n\n"
    "متى يفيدك؟\n"
    "- سلسلة صور يومية مرقمة تلقائيًا.\n"
    "- توقيع ثابت تحت كل منشور.\n"
    "- وصف موحد لمنتجات أو دروس أو إعلانات متكررة.\n\n"
    "كيف تنشئ قالبًا؟\n"
    "اضغط «قالب جديد» واختر الاسم، ثم اختر نصًا جاهزًا أو "
    "«أبني قالبي بالأزرار» وركّبه بنفسك.\n\n"
    "كيف تستخدمه؟\n"
    "في «الجدولة» أرسل المنشور، ثم اضغط «تطبيق قالب» واختره قبل "
    "تحديد الوقت. وفي «مجموعة صور» اختر «اختر قالبًا للدفعة» فينطبق "
    "على كل الصور ويترقم كل واحد. أو افتح أي قالب من تحت واضغط "
    "«استخدام في منشور جديد»."
)


def create_example_template(user_id: int) -> tuple[dict, bool]:
    """Create the ready example once per user. Returns (doc, created)."""
    for t in _tap_list("templates"):
        if t.get("added_by") == user_id and \
                t.get("body") == TEMPLATE_EXAMPLE_BODY:
            return t, False
    left = templates_capacity_left(user_id)
    if left is not None and left <= 0:
        return None, False  # at plan capacity; existing kept as-is
    doc = {"id": core.new_id("tpl_"), "name": TEMPLATE_EXAMPLE_NAME,
           "body": TEMPLATE_EXAMPLE_BODY, "added_by": user_id,
           "created_at": core.iso(datetime.now(timezone.utc))}
    store.put("templates", doc["id"], doc)
    return doc, True


async def show_templates(update: Update, context, notice: str = ""):
    rows = []
    for t in store.list("templates"):
        if not visible(t, update.effective_user.id, "added_by"):
            continue
        rows.append([InlineKeyboardButton(
            core.strip_emojis(t.get("name") or "قالب") or "قالب",
            callback_data=f"tpl:{t['id']}")])
    rows.append([InlineKeyboardButton("قالب جديد",
                                      callback_data="tpl_add"),
                 InlineKeyboardButton("إضافة مثال جاهز",
                                      callback_data="tpl_example")])
    rows.append([InlineKeyboardButton("الرجوع", callback_data="home")])
    text = (notice + "\n\n" if notice else "") + TEMPLATES_HELP_TEXT
    if len(rows) <= 2:
        text += "\n\nما عندك قوالب بعد. أنشئ واحدًا أو أضف المثال الجاهز."
    else:
        text += "\n\nقوالبك المحفوظة تحت، اضغط أي قالب لعرضه واستخدامه."
    await render(update, context, text,
                 reply_markup=InlineKeyboardMarkup(rows))


async def template_detail(update: Update, context, tpl_id: str):
    t = store.get("templates", tpl_id)
    if not t or not visible(t, update.effective_user.id, "added_by"):
        await render(update, context, "القالب غير موجود.",
                     reply_markup=back_markup("templates"))
        return
    sample = core.render_template(t.get("body", ""), {
        "title": "وصف المنشور اللي ترسله", "channel": "اسم قناتك",
        "date": "2027-01-05", "n": 3, "total": 15})
    rows = [[InlineKeyboardButton("استخدام في منشور جديد",
                                  callback_data=f"tpl_use:{tpl_id}")],
            [InlineKeyboardButton("حذف", callback_data=f"tpl_del:{tpl_id}")],
            [InlineKeyboardButton("الرجوع", callback_data="templates")]]
    await render(update, context,
        f"{t.get('name')}\n\nنص القالب، والكلمات بين المعقوفتين "
        f"يعبّيها البوت عند النشر:\n{display_template(t.get('body'))}\n\n"
        f"مثال على شكله بعد التطبيق:\n{sample}",
        reply_markup=InlineKeyboardMarkup(rows))


# ---------------------------------------------------------------- media lib
MEDIA_LIBRARY_CAPS = {"free": 100, "basic": 1000,
                      "pro": 5000, "teams": 20000, "agency": 50000}


def save_media_item(content: dict, caption: str, user_id: int) -> dict:
    """Hash-indexed dedup (deterministic id, no full scan) with a
    per-plan library cap, in one transaction."""
    import hashlib
    digest = core.content_hash(content.get("type", ""),
                               content.get("file_unique_id", ""), "", "")
    doc_id = "media_" + hashlib.sha256(
        f"{user_id}:{digest}".encode()).hexdigest()[:32]
    existing = store.get("media", doc_id)
    if existing:
        return existing
    cap = (None if is_unlimited(user_id)
           else MEDIA_LIBRARY_CAPS.get(user_plan(user_id), 100))
    count_id = f"media_count_{user_id}"
    legacy = None
    if store.get("settings", count_id) is None:
        legacy = sum(1 for m in store.list("media")
                     if m.get("added_by") == user_id)
    def fn(cur):
        if cur[("media", doc_id)]:
            return {}, cur[("media", doc_id)]
        count_doc = cur[("settings", count_id)] or {
            "id": count_id, "count": legacy or 0}
        if cap is not None and core.safe_int(count_doc.get("count") or 0) >= cap:
            return {}, None
        doc = {"id": doc_id, "content": content,
               "caption": caption, "content_hash": digest,
               "storage_path": "", "added_by": user_id,
               "created_at": core.iso(datetime.now(timezone.utc))}
        count_doc["count"] = core.safe_int(count_doc.get("count") or 0) + 1
        return {("media", doc_id): doc,
                ("settings", count_id): count_doc}, doc
    result = store.transact_docs(
        [("media", doc_id), ("settings", count_id)], fn)
    if result is None:
        raise ValueError("media_library_full")
    return result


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


MEDIA_PAGE_SIZE = 8
MEDIA_TYPE_LABELS = {"photo": "صورة", "video": "فيديو",
                     "animation": "متحرك", "document": "ملف"}
MEDIA_FILTER_LABELS = {"all": "الكل", "photo": "الصور", "video": "الفيديو",
                       "document": "الملفات", "animation": "المتحرك"}
MEDIA_HELP_TEXT = (
    "مكتبة الوسائط\n\n"
    "وش فكرتها؟\n"
    "مكان تحفظ فيه صورك وفيديوهاتك وملفاتك داخل البوت، عشان ترجع "
    "تجدولها في قنواتك بعدين بدون ما ترفعها من جوالك كل مرة.\n\n"
    "مثال: رفعت 50 صورة دروس اليوم وحفظتها هنا، وبعد أسبوع تقدر "
    "تبحث عن صورة «المحرك» وتجدولها مباشرة. والوسائط اللي ترسلها "
    "في «دفعة صور/وسائط» تنحفظ هنا تلقائيًا أيضًا.\n\n"
    "كيف تضيف؟\n"
    "اضغط «رفع للمكتبة» وأرسل صورة أو فيديو أو ملفًا، وبعدها اختر "
    "وصفه بزر عشان تلقاه في البحث. نفس الملف ما يتكرر في مكتبتك.\n\n"
    "كيف تستخدم عنصرًا؟\n"
    "كل عنصر مرقم مع وصفه أو موضوعه وساعة إضافته، وزر «معاينة "
    "العناصر بصورها» يرسل كل صورة نفسها وزر اختيار تحتها. تقدر "
    "تقول للبوت «رتّب صوري حسب الموضوع» فيصنفها تلقائيًا. فلتر "
    "حسب النوع أو ابحث بالوصف أو اسم الملف، ثم اضغط العنصر "
    "واختر «جدولة من المكتبة»، وبعدها القناة ووقت النشر.\n\n"
    "ملاحظة: البوت يحفظ معرف الملف في تلجرام، مو نسخة منه عندك، "
    "فاحتفظ بملفاتك الأصلية. إذا تغير البوت أو توكنه قد تحتاج "
    "ترفع الوسائط من جديد."
)


MEDIA_TYPE_LABELS_EN = {"photo": "Photo", "video": "Video",
                        "animation": "Animation", "document": "File"}


def media_label(item: dict, tz_name: str = TZ_NAME, lang: str = "ar",
                number: int | None = None) -> str:
    """One distinguishable library label (Khaled 2027-01-01: same-day
    photos without captions all read alike). Carries the item's number
    in the shown list, its caption or topic, and the day AND hour it
    was added, so no two buttons in a list look identical."""
    content = item.get("content") or {}
    english = normalize_language(lang) == "en"
    labels = MEDIA_TYPE_LABELS_EN if english else MEDIA_TYPE_LABELS
    kind = labels.get(content.get("type"),
                      content.get("type") or ("Media" if english
                                              else "وسائط"))
    if number:
        kind = f"{kind} {number}"
    title = (item.get("caption") or content.get("file_name") or "").strip()
    title = " ".join(core.strip_emojis(title).split())[:26]
    topic = " ".join(core.strip_emojis(
        str(item.get("topic") or "")).split())[:18]
    if not title:
        title = "no caption" if english else "بدون وصف"
    if topic and topic not in title:
        title = f"{title} ({topic})"
    stamp = core.format_dt(item.get("created_at"), tz_name, lang)
    if stamp != "-":
        # 2026-12-30 4:15 مساءً -> 30-12 4:15 مساءً (fits the button,
        # and the hour separates same-day items).
        day, _, rest = stamp.partition(" ")
        parts = day.split("-")
        stamp = (f"{parts[2]}-{parts[1]} {rest}"
                 if len(parts) == 3 else stamp)
    return f"{kind} | {title} | {stamp}"


def media_labels(items: list[dict], tz_name: str = TZ_NAME,
                 lang: str = "ar") -> list[str]:
    """Labels for a shown list, numbered per kind (صورة 1، صورة 2...)
    in display order, matching the preview messages' captions."""
    counters: dict[str, int] = {}
    labels = []
    for item in items:
        kind = (item.get("content") or {}).get("type") or "media"
        counters[kind] = counters.get(kind, 0) + 1
        labels.append(media_label(item, tz_name, lang,
                                  number=counters[kind]))
    return labels


def filter_media(items: list[dict], type_filter: str = "all",
                 query: str = "", page: int = 1) -> dict:
    """Filter/search/paginate media, grouped by type then newest."""
    if type_filter not in MEDIA_FILTER_LABELS:
        type_filter = "all"
    counts = {"all": len(items)}
    for key in MEDIA_TYPE_LABELS:
        counts[key] = sum(1 for m in items
                          if (m.get("content") or {}).get("type") == key)
    query = (query or "").strip().lower()
    def matches(item):
        content = item.get("content") or {}
        if type_filter != "all" and content.get("type") != type_filter:
            return False
        if not query:
            return True
        haystack = " ".join([
            str(item.get("caption") or ""),
            str(content.get("file_name") or ""),
            MEDIA_TYPE_LABELS.get(content.get("type"), ""),
            str(content.get("type") or ""),
            str(item.get("topic") or ""),
        ]).lower()
        return all(word in haystack for word in query.split())
    order = {key: i for i, key in enumerate(MEDIA_TYPE_LABELS)}
    filtered = sorted(
        [m for m in items if matches(m)],
        key=lambda m: (order.get((m.get("content") or {}).get("type"), 99),
                       # newest first inside each type group
                       tuple(-ord(c) for c in str(m.get("created_at") or ""))))
    pages = max(1, (len(filtered) + MEDIA_PAGE_SIZE - 1) // MEDIA_PAGE_SIZE)
    page = min(max(1, page), pages)
    return {"items": filtered[(page - 1) * MEDIA_PAGE_SIZE:
                              page * MEDIA_PAGE_SIZE],
            "total": len(filtered), "page": page, "pages": pages,
            "counts": counts}


async def show_media(update: Update, context, notice: str = "",
                     fresh: bool = False):
    data = context.user_data
    type_filter = data.get("media_filter", "all")
    query = data.get("media_query", "")
    page = int(data.get("media_page", 1) or 1)
    items = [m for m in _tap_list("media")
             if visible(m, update.effective_user.id, "added_by")]
    result = filter_media(items, type_filter, query, page)
    data["media_page"] = result["page"]
    counts = result["counts"]

    def mark(key, label):
        return ("الحالي: " + label) if key == type_filter else label
    rows = [[
        InlineKeyboardButton(mark("all", f"الكل ({counts['all']})"),
                             callback_data="media_filter:all"),
        InlineKeyboardButton(mark("photo", f"الصور ({counts['photo']})"),
                             callback_data="media_filter:photo"),
        InlineKeyboardButton(mark("video", f"الفيديو ({counts['video']})"),
                             callback_data="media_filter:video"),
    ], [
        InlineKeyboardButton(
            mark("document", f"الملفات ({counts['document']})"),
            callback_data="media_filter:document"),
        InlineKeyboardButton(
            mark("animation", f"المتحرك ({counts['animation']})"),
            callback_data="media_filter:animation"),
        InlineKeyboardButton("بحث", callback_data="media_search"),
    ]]
    if query:
        rows.append([InlineKeyboardButton(
            "مسح البحث", callback_data="media_clear_search")])
    uid = update.effective_user.id
    for m, label in zip(result["items"], media_labels(
            result["items"], user_timezone(uid), user_language(uid))):
        rows.append([InlineKeyboardButton(
            label, callback_data=f"media:{m['id']}")])
    if result["items"]:
        rows.append([InlineKeyboardButton(
            tr(user_language(uid), "معاينة عناصر الصفحة بصورها",
               "Preview this page with images"),
            callback_data="media_preview:library")])
    nav = []
    if result["page"] > 1:
        nav.append(InlineKeyboardButton(
            "السابق", callback_data=f"media_page:{result['page'] - 1}"))
    nav.append(InlineKeyboardButton(
        f"صفحة {result['page']} من {result['pages']}",
        callback_data="media_page:current"))
    if result["page"] < result["pages"]:
        nav.append(InlineKeyboardButton(
            "التالي", callback_data=f"media_page:{result['page'] + 1}"))
    rows.append(nav)
    rows.append([InlineKeyboardButton("رفع للمكتبة",
                                      callback_data="media_add")])
    rows.append([InlineKeyboardButton("الرجوع", callback_data="home")])
    text = (notice + "\n\n" if notice else "") + MEDIA_HELP_TEXT
    text += (
        f"\n\nمكتبتك: {counts['all']} عنصر | صور {counts['photo']} | "
        f"فيديو {counts['video']} | ملفات {counts['document']} | "
        f"متحرك {counts['animation']}\n"
        f"العرض: {MEDIA_FILTER_LABELS.get(type_filter, 'الكل')}"
        + (f" | بحث: {query}" if query else "")
        + f"\nالنتائج: {result['total']} | صفحة {result['page']} "
          f"من {result['pages']}")
    if not result["items"]:
        text += ("\n\nلا توجد عناصر مطابقة. جرّب فلترًا آخر أو امسح "
                 "البحث، أو ارفع أول عنصر من «رفع للمكتبة».")
    else:
        text += ("\n\nاضغط أي عنصر لعرضه وجدولته أو حذفه. العناصر "
                 "مرقمة (صورة 1، صورة 2) مع وقت إضافتها، وزر "
                 "المعاينة يرسل عناصر الصفحة بصورها نفسها مرقمة "
                 "بنفس الأرقام.")
    await render(update, context, text[:3500],
                 reply_markup=InlineKeyboardMarkup(rows), fresh=fresh)


async def media_detail(update: Update, context, media_id: str):
    m = store.get("media", media_id)
    if not m or not visible(m, update.effective_user.id, "added_by"):
        await render(update, context, "غير موجود.",
                     reply_markup=back_markup("media"))
        return
    content = m.get("content") or {}
    kind = MEDIA_TYPE_LABELS.get(content.get("type"), content.get("type"))
    rows = [
        [InlineKeyboardButton("جدولة من المكتبة",
                              callback_data=f"media_sched:{media_id}")],
        [InlineKeyboardButton("حذف", callback_data=f"media_del:{media_id}")],
        [InlineKeyboardButton("الرجوع للمكتبة", callback_data="media")],
    ]
    lines = [f"عنصر من المكتبة", "", f"النوع: {kind}"]
    if m.get("caption"):
        lines.append(f"الوصف: {m['caption']}")
    if m.get("topic"):
        lines.append(f"الموضوع: {m['topic']}")
    if content.get("file_name"):
        lines.append(f"اسم الملف: {content['file_name']}")
    lines += [
        f"أضيف: {core.format_dt(m.get('created_at'), user_timezone(update.effective_user.id))}",
        "التخزين: " + ("Firebase Storage" if media_storage.enabled
                       else "معرف تلجرام"),
        "",
        "لاستخدامه اضغط «جدولة من المكتبة» ثم اختر القناة ووقت النشر.",
    ]
    await render(update, context, "\n".join(lines)[:3500],
                 reply_markup=InlineKeyboardMarkup(rows))


# ---------------------------------------------------------------- lists
def pending_posts(user_id: int) -> list[dict]:
    posts = [p for p in posts_for(user_id) if p.get("status") == "pending"]
    posts.sort(key=lambda p: p.get("scheduled_at") or "")
    return posts


def _post_label(update, p: dict) -> str:
    kind = {"text": "نص", **MEDIA_TYPE_LABELS}.get(
        p["content"]["type"], p["content"]["type"])
    return core.strip_emojis(
        f"{core.format_dt(p['scheduled_at'], user_timezone(update.effective_user.id))} • "
        f"{p.get('channel_title')} • {kind}")


async def show_pending(update: Update, context, notice: str = ""):
    lang = user_language(update.effective_user.id)
    posts = pending_posts(update.effective_user.id)
    rows = []
    if posts:
        rows.append([InlineKeyboardButton(
            tr(lang, "بحث في المجدولة", "Search scheduled"),
            callback_data="pending_search")])
        rows.append([
            InlineKeyboardButton(
                tr(lang, "تحديد منشورات", "Select posts"),
                callback_data="pending_select"),
            InlineKeyboardButton(
                tr(lang, "نشر الكل الآن", "Publish all now"),
                callback_data="pending_action:publish:all")])
        rows.append([
            InlineKeyboardButton(
                tr(lang, "تغيير موعد الكل", "Reschedule all"),
                callback_data="pending_action:reschedule:all"),
            InlineKeyboardButton(
                tr(lang, "إلغاء الكل", "Cancel all"),
                callback_data="pending_action:cancel:all")])
    for p in posts[:30]:
        rows.append([InlineKeyboardButton(
            _post_label(update, p), callback_data=f"post:{p['id']}")])
    if own_trash(update.effective_user.id):
        rows.append([InlineKeyboardButton(
            tr(lang, "سلة المحذوفات", "Trash"),
            callback_data="trash")])
    rows.append([InlineKeyboardButton(
        tr(lang, "الرجوع", "Back"), callback_data="home")])
    text = tr(lang, f"المنشورات المجدولة ({len(posts)})",
              f"Scheduled posts ({len(posts)})")
    if notice:
        text = notice + "\n\n" + text
    await render(update, context, text,
                 reply_markup=InlineKeyboardMarkup(rows))


def pending_chosen(update, context, mode: str) -> list[dict]:
    posts = pending_posts(update.effective_user.id)
    if mode == "all":
        return posts
    selected = set(context.user_data.get("pending_selected", []))
    return [p for p in posts if p["id"] in selected]


async def show_pending_select(update: Update, context):
    posts = pending_posts(update.effective_user.id)
    valid = {p["id"] for p in posts}
    selected = [pid for pid in context.user_data.get("pending_selected", [])
                if pid in valid]
    context.user_data["pending_selected"] = selected
    page = max(1, int(context.user_data.get("pending_select_page", 1)))
    pages = max(1, (len(posts) + 9) // 10)
    page = min(page, pages)
    context.user_data["pending_select_page"] = page
    rows = [[
        InlineKeyboardButton("تحديد الكل",
                             callback_data="pending_select_all"),
        InlineKeyboardButton("إلغاء التحديد",
                             callback_data="pending_select_none")]]
    for p in posts[(page - 1) * 10:page * 10]:
        mark = "[x] " if p["id"] in selected else "[ ] "
        rows.append([InlineKeyboardButton(
            mark + _post_label(update, p),
            callback_data=f"pending_toggle:{p['id']}")])
    if pages > 1:
        nav = []
        if page > 1:
            nav.append(InlineKeyboardButton(
                "السابق", callback_data=f"pending_select_page:{page - 1}"))
        nav.append(InlineKeyboardButton(
            f"صفحة {page} من {pages}",
            callback_data="pending_select_page:current"))
        if page < pages:
            nav.append(InlineKeyboardButton(
                "التالي", callback_data=f"pending_select_page:{page + 1}"))
        rows.append(nav)
    n = len(selected)
    rows.append([InlineKeyboardButton(
        f"انشر المحدد الآن ({n})",
        callback_data="pending_action:publish:selected")])
    rows.append([
        InlineKeyboardButton(
            f"تغيير موعد المحدد ({n})",
            callback_data="pending_action:reschedule:selected"),
        InlineKeyboardButton(
            f"إلغاء المحدد ({n})",
            callback_data="pending_action:cancel:selected")])
    rows.append([InlineKeyboardButton("الرجوع", callback_data="pending")])
    await render(update, context,
        "تحديد منشورات\n"
        "اضغط المنشور لتحديده أو إلغاء تحديده، أو حدد الكل، "
        "ثم اختر نشرها الآن أو تغيير موعدها أو إلغاءها.\n"
        f"المحدد: {n} من {len(posts)}",
        reply_markup=InlineKeyboardMarkup(rows))


async def show_pending_bulk_when(update: Update, context, mode: str):
    chosen = pending_chosen(update, context, mode)
    if not chosen:
        await show_pending_select(update, context)
        return
    context.user_data.update({"pending_bulk_mode": mode,
                              "pending_bulk_action": "reschedule"})
    context.user_data.pop("pending_bulk_when", None)
    rows = []
    for row in WHEN_BUTTONS:
        buttons = []
        for label, data in row:
            if data == "when:now":
                continue
            key = "custom" if data == "when:custom" else data.split(":")[-1]
            buttons.append(InlineKeyboardButton(
                label, callback_data=f"pending_bulk_when:{key}"))
        if buttons:
            rows.append(buttons)
    back = "pending" if mode == "all" else "pending_select"
    rows.append([InlineKeyboardButton("الرجوع", callback_data=back)])
    scope = "كل المنشورات المجدولة" if mode == "all" else "المنشورات المحددة"
    await render(update, context,
        f"تغيير موعد {scope} ({len(chosen)})\n"
        "اختر الموعد الجديد لكلها بزر.",
        reply_markup=InlineKeyboardMarkup(rows))


async def show_pending_bulk_confirm(update: Update, context,
                                    action: str, mode: str):
    chosen = pending_chosen(update, context, mode)
    if not chosen:
        await show_pending_select(update, context)
        return
    context.user_data.update({"pending_bulk_mode": mode,
                              "pending_bulk_action": action})
    titles = {
        "publish": f"تأكيد نشر {len(chosen)} منشور الآن؟",
        "cancel": f"تأكيد إلغاء {len(chosen)} منشور مجدول؟",
        "reschedule": f"تأكيد تغيير موعد {len(chosen)} منشور؟",
    }
    notes = {
        "publish": "ستُنشر فورًا في قنواتها.",
        "cancel": "لن تُنشر هذه المنشورات بعد الإلغاء.",
        "reschedule": "",
    }
    lines = [titles[action], ""]
    if action == "reschedule":
        when = context.user_data.get("pending_bulk_when")
        if not when:
            await show_pending_bulk_when(update, context, mode)
            return
        lines.append("الموعد الجديد لكلها: " + core.format_dt(
            when, user_timezone(update.effective_user.id)))
        lines.append("")
    lines += ["- " + _post_label(update, p) for p in chosen[:10]]
    if len(chosen) > 10:
        lines.append(f"... و{len(chosen) - 10} منشورات أخرى")
    if notes[action]:
        lines += ["", notes[action]]
    confirm_labels = {"publish": "تأكيد النشر الآن",
                      "cancel": "تأكيد الإلغاء",
                      "reschedule": "تأكيد تغيير الموعد"}
    if action == "reschedule":
        back, back_label = (f"pending_action:reschedule:{mode}",
                            "الرجوع لتغيير الموعد")
    elif mode == "all":
        back, back_label = "pending", "الرجوع للمجدولة"
    else:
        back, back_label = "pending_select", "الرجوع للتحديد"
    rows = [[InlineKeyboardButton(
                confirm_labels[action],
                callback_data="pending_bulk_confirm"),
             InlineKeyboardButton(back_label, callback_data=back)]]
    await render(update, context, "\n".join(lines)[:3500],
                 reply_markup=InlineKeyboardMarkup(rows))


# Backwards-compatible name for the original cancel-only flow.
async def show_pending_cancel_confirm(update: Update, context, mode: str):
    await show_pending_bulk_confirm(update, context, "cancel", mode)


async def execute_pending_bulk(update: Update, context):
    action = context.user_data.get("pending_bulk_action")
    mode = context.user_data.get("pending_bulk_mode")
    chosen = pending_chosen(update, context, mode) if mode else []
    chosen = [p for p in chosen
              if visible(p, update.effective_user.id, "created_by")]
    notice = "ما فيه منشورات لتنفيذ الإجراء."
    if action == "cancel" and chosen:
        trash_posts(chosen, update.effective_user.id)
        notice = (f"ألغيت {len(chosen)} منشور مجدول. "
                  "تلقاها في سلة المحذوفات 7 أيام.")
    elif action == "publish" and chosen:
        now = datetime.now(timezone.utc)
        for p in chosen:
            p["scheduled_at"] = core.iso(now)
            p["next_retry_at"] = None
            p["status"] = "pending"
        await store.aput_many("posts", chosen)
        published = 0
        for p in chosen:
            if await publish_post(context.application, p):
                published += 1
        notice = (f"نشرت {published} من {len(chosen)} منشور الآن."
                  if published == len(chosen) else
                  f"نشرت {published} من {len(chosen)} منشور الآن، "
                  "والباقي لم يُنشر (قناة موقوفة أو مكرر أو فشل).")
    elif action == "reschedule" and chosen:
        when_raw = context.user_data.get("pending_bulk_when")
        if when_raw:
            when = core.parse_iso(when_raw)
            for p in chosen:
                p["scheduled_at"] = core.iso(when)
                p["next_retry_at"] = None
                p["status"] = "pending"
            await store.aput_many("posts", chosen)
            notice = (f"غيّرت موعد {len(chosen)} منشور إلى: "
                      + core.format_dt(
                          when, user_timezone(update.effective_user.id)))
            if when <= datetime.now(timezone.utc) + timedelta(seconds=30):
                for p in chosen:
                    await publish_post(context.application, p)
    for key in ("pending_selected", "pending_bulk_mode",
                "pending_bulk_action", "pending_bulk_when",
                "pending_cancel_mode", "pending_select_page", "state"):
        context.user_data.pop(key, None)
    await show_pending(update, context, notice=notice)


async def execute_pending_cancel(update: Update, context):
    context.user_data["pending_bulk_action"] = "cancel"
    context.user_data["pending_bulk_mode"] = context.user_data.get(
        "pending_cancel_mode")
    await execute_pending_bulk(update, context)



# ---------------------------------------------------------------- AI assistant
# Entry points: direct chat requests and the main-menu button
# «اوصف للبوت ما تريد». There is no /ai command (removed by owner). Gemini interprets the
# request into one allow-listed action (ai_assistant.py); nothing runs
# until the user confirms the exact summary. The assistant only ever
# sees and touches the requesting user's own pending posts, owner
# included (unlimited quota only, no owner powers via the assistant).
def ai_own_pending(user_id: int) -> list[dict]:
    # Strictly the requester's own posts, owner included: the
    # assistant has no owner powers and cannot see or touch other
    # users' data. Owner management stays in the button panel.
    posts = [p for p in _tap_list("posts")
             if p.get("status") == "pending"
             and p.get("created_by") == user_id]
    posts.sort(key=lambda p: p.get("scheduled_at") or "")
    return posts


def ai_usage_today(user_id: int) -> int:
    day = core.now_tz(user_timezone(user_id)).strftime("%Y-%m-%d")
    doc = store.get("ai_usage",
                    ai_assistant.usage_doc_id(user_id, day)) or {}
    return core.safe_int(doc.get("count") or 0)


def _strong_day_id() -> str:
    # Quota day follows the provider reset (midnight Pacific).
    try:
        from zoneinfo import ZoneInfo
        day = datetime.now(ZoneInfo("America/Los_Angeles"))
    except Exception:
        day = datetime.now(timezone.utc)
    return "strong_" + day.strftime("%Y-%m-%d")


def reserve_strong_slot() -> bool:
    """Atomically take one of today's 20 free strong slots.

    The counter is global (one project quota) and transactional,
    so parallel requests cannot bypass the cap. False means the
    free limit is reached: strong requests stop for today, with
    no billing ever (no billing account is linked)."""
    doc_id = _strong_day_id()
    def fn(cur):
        doc = cur[("ai_usage", doc_id)] or {
            "id": doc_id, "user_id": 0, "count": 0, "credits": 0}
        used = core.safe_int(doc.get("strong_count") or 0)
        if used >= ai_assistant.STRONG_DAILY_LIMIT:
            return {}, False
        doc["strong_count"] = used + 1
        doc["updated_at"] = core.iso(datetime.now(timezone.utc))
        return {("ai_usage", doc_id): doc}, True
    return bool(store.transact_docs([("ai_usage", doc_id)], fn))


def mark_strong_exhausted() -> None:
    doc_id = _strong_day_id()
    def fn(cur):
        doc = cur[("ai_usage", doc_id)] or {
            "id": doc_id, "user_id": 0, "count": 0, "credits": 0}
        doc["strong_count"] = ai_assistant.STRONG_DAILY_LIMIT
        doc["updated_at"] = core.iso(datetime.now(timezone.utc))
        return {("ai_usage", doc_id): doc}, None
    store.transact_docs([("ai_usage", doc_id)], fn)


def _ai_usage_keys(user_id):
    now = core.now_tz(user_timezone(user_id))
    return [ai_assistant.usage_doc_id(user_id, now.strftime("%Y-%m-%d")),
            ai_assistant.usage_doc_id(user_id, now.strftime("%Y-%m"))]


def ai_record_attempt(user_id: int, feature: str = "request",
                      outcome: str = "failed") -> None:
    """Record every Gemini invocation outcome (failure / paid
    gate) for cost accounting, without deducting user balance."""
    day_id, month_id = _ai_usage_keys(user_id)
    def fn(cur):
        updates = {}
        for doc_id in (day_id, month_id):
            doc = cur[("ai_usage", doc_id)] or {
                "id": doc_id, "user_id": user_id,
                "day": doc_id.rsplit("_", 1)[-1],
                "count": 0, "credits": 0}
            doc["attempts"] = core.safe_int(doc.get("attempts") or 0) + 1
            # Every Gemini call counts toward the daily cap, even
            # paid-gated / validation-failed ones: otherwise repeats
            # burn Gemini for free. Credits are not deducted.
            doc["count"] = core.safe_int(doc.get("count") or 0) + 1
            outcomes = doc.get("outcomes") or {}
            key = f"{feature}:{outcome}"
            outcomes[key] = int(outcomes.get(key) or 0) + 1
            doc["outcomes"] = outcomes
            doc["updated_at"] = core.iso(datetime.now(timezone.utc))
            updates[("ai_usage", doc_id)] = doc
        return updates, None
    store.transact_docs([("ai_usage", day_id),
                         ("ai_usage", month_id)], fn)


def ai_record_request(user_id: int, credits: int = 1,
                      feature: str = "request",
                      count_daily: bool = True) -> int:
    """Charge credits atomically after a successful Gemini result.

    Daily doc, monthly doc, and add-on overflow are written in one
    transaction, so parallel requests cannot double-spend or lose
    an update. Failed requests never reach here (they are recorded
    by ai_record_attempt), so they never deduct."""
    month_limit = ai_assistant.monthly_limit(
        user_plan(user_id), unlimited=is_unlimited(user_id))
    day_id, month_id = _ai_usage_keys(user_id)
    keys = [("ai_usage", day_id), ("ai_usage", month_id),
            ("addons", str(user_id))]
    def fn(cur):
        updates = {}
        month_doc = cur[("ai_usage", month_id)] or {
            "id": month_id, "user_id": user_id, "count": 0,
            "credits": 0}
        if month_limit is not None:
            overflow = (core.safe_int(month_doc.get("credits") or 0) + credits
                        - month_limit)
            if overflow > 0:
                doc = cur[("addons", str(user_id))] or {
                    "id": str(user_id), "user_id": user_id}
                doc["ai_balance"] = max(
                    0, core.safe_int(doc.get("ai_balance") or 0) - overflow)
                updates[("addons", str(user_id))] = doc
        for doc_id in (day_id, month_id):
            doc = cur[("ai_usage", doc_id)] or {
                "id": doc_id, "user_id": user_id, "count": 0,
                "credits": 0}
            doc["day"] = doc_id.rsplit("_", 1)[-1]
            if count_daily:
                doc["count"] = core.safe_int(doc.get("count") or 0) + 1
            doc["credits"] = core.safe_int(doc.get("credits") or 0) + credits
            doc["attempts"] = core.safe_int(doc.get("attempts") or 0) + 1
            features = doc.get("features") or {}
            features[feature] = int(features.get(feature) or 0) + 1
            doc["features"] = features
            doc["updated_at"] = core.iso(datetime.now(timezone.utc))
            updates[("ai_usage", doc_id)] = doc
        return updates, int(updates[("ai_usage", month_id)]
                            .get("credits") or 0)
    return store.transact_docs(keys, fn)


def ai_credits_used_month(user_id: int) -> int:
    month = core.now_tz(user_timezone(user_id)).strftime("%Y-%m")
    doc = store.get("ai_usage",
                    ai_assistant.usage_doc_id(user_id, month)) or {}
    return core.safe_int(doc.get("credits") or 0)


def ai_credits_remaining(user_id: int):
    limit = ai_assistant.monthly_limit(
        user_plan(user_id), unlimited=is_unlimited(user_id))
    if limit is None:
        return None
    return max(0, max(0, limit - ai_credits_used_month(user_id))
               + user_addons(user_id)["ai_balance"]
               - _reserved("ai", user_id))


async def ai_gate(update, context, feature: str) -> bool:
    """True when the user's plan includes this assistant feature."""
    uid = update.effective_user.id
    if ai_assistant.feature_allowed(user_plan(uid), feature,
                                    unlimited=is_unlimited(uid)):
        return True
    lang = ai_reply_language(uid, context)
    needed = ai_assistant.required_plan(feature)
    needed_name = (PLAN_NAMES_EN[needed] if lang == "en"
                   else core.PLANS[needed]["name"])
    await render(update, context, tr(
        lang,
        f"هذي الميزة من الخطة {needed_name} وفوق.\n\n"
        "رقّ خطتك من شاشة الاشتراك عشان تستخدمها.",
        f"This feature needs the {needed_name} plan or above.\n\n"
        "Upgrade from Subscription to use it."),
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(
                tr(lang, "الاشتراك والترقية", "Subscription"),
                callback_data="plans")],
            [InlineKeyboardButton("الرجوع", callback_data="ai")]]))
    return False


def is_paid(uid: int) -> bool:
    return user_plan(uid) != "free" or is_unlimited(uid)


def max_post_buttons(uid: int) -> int:
    return 4 if is_paid(uid) else 1


def template_limit(uid: int):
    """Caption-template capacity by plan (Khaled 2027-01-01):
    free 1, basic 20, pro 100, teams 500; owner/admin unlimited.
    Existing templates above a lowered capacity are never deleted;
    only adding new ones waits until the count drops or upgrade."""
    return plan_limit(uid, "templates")


def own_template_count(uid: int) -> int:
    # Own templates only: staff/owner visibility of other users'
    # templates must not eat this user's capacity (isolation).
    return sum(1 for t in store.list("templates")
               if str(t.get("added_by")) == str(uid))


def templates_capacity_left(uid: int):
    limit = template_limit(uid)
    if limit is None:
        return None
    return max(0, limit - own_template_count(uid)
               - _reserved("templates", uid))


async def upgrade_notice(update, context, feature_ar: str,
                         back: str = "home"):
    lang = user_language(update.effective_user.id)
    await render(update, context, tr(
        lang,
        f"{feature_ar} من الخطة الأساسية وفوق.\n\n"
        "رقّ خطتك من شاشة الاشتراك عشان تستخدمها.",
        "This needs the Basic plan or above. Upgrade from "
        "Subscription."),
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("الاشتراك والترقية",
                                  callback_data="plans")],
            [InlineKeyboardButton("الرجوع", callback_data=back)]]))


def ai_own_channels(user_id: int) -> list[dict]:
    return [c for c in _tap_list("channels")
            if c.get("added_by") == user_id and not c.get("paused")]


def bot_module():
    """This module, for word_actions helpers that need bot state."""
    import sys
    return sys.modules[__name__]


async def ai_link_summary_received(update, context, request_text):
    """«انشر ذا الرابط بملخص»: read the page, summarize it for the
    channel, preview, publish only after confirm. Unreadable page:
    say so plainly and ask for the text; nothing charged."""
    uid = update.effective_user.id
    lang = ai_reply_language(uid, context)
    if not await ai_gate(update, context, "link_summary"):
        return
    if not ai_assistant.api_key():
        await show_ai(update, context)
        return
    limit = ai_assistant.daily_limit(user_plan(uid),
                                     unlimited=is_unlimited(uid))
    if limit is not None and ai_usage_today(uid) >= limit:
        await show_exhausted(update, context, lang,
                             daily_left=False)
        return
    remaining = ai_credits_remaining(uid)
    if remaining is not None and remaining < 1:
        await show_exhausted(update, context, lang)
        return
    url = word_actions.find_link(request_text)
    try:
        page = await asyncio.to_thread(
            word_actions.fetch_link_text, url)
    except ValueError:
        await show_ai(update, context, notice=tr(
            lang,
            "ما قدرت أقرأ الرابط (يمكن الصفحة محمية أو تحتاج "
            "تسجيل دخول). ابعث لي النص نفسه وألخصه لك وأنشره.",
            "I could not read that link (protected or login-only?). "
            "Send me the text itself and I will summarize and "
            "publish it."))
        return
    channels = ai_own_channels(uid)
    if not await _reserve("ai", uid, 1, ai_credits_remaining(uid)):
        await show_exhausted(update, context, lang)
        return
    try:
        result = await asyncio.to_thread(
            word_actions.call_gemini_link_summary, page,
            request_text,
            [c.get("title") or "" for c in channels])
    except Exception:
        _release("ai", uid, 1)
        ai_record_attempt(uid, "link_summary", "failed")
        await show_ai(update, context, notice=tr(
            lang,
            "قرأت الرابط بس المساعد ما رد للتلخيص. ما خصمت "
            "شيئًا، جرّب مرة ثانية.",
            "I read the link but the assistant did not respond. "
            "Nothing was charged; try again."))
        return
    plan = {"action": "publish_channels", "text": result["text"],
            "channel_names": ([result["channel_name"]]
                              if result.get("channel_name")
                              else []),
            "all_channels": bool(result.get("all_channels")),
            "new_time": "", "immediate": True, "times": {}}
    if not word_actions.resolve_targets(bot_module(), uid, plan):
        _release("ai", uid, 1)
        ai_record_attempt(uid, "link_summary", "unresolved")
        await show_ai(update, context, notice=tr(
            lang,
            "لخصت الرابط، بس ما تعرفت على القناة المقصودة من "
            "قنواتك. أعد الطلب وسمِّ القناة بالضبط.",
            "Summarized, but I could not match the channel. "
            "Repeat the request naming your channel exactly."))
        return
    _release("ai", uid, 1)
    ai_record_request(uid, credits=1, feature="link_summary")
    context.user_data["ai_plan"] = plan
    context.user_data["ai_plan_at"] = time.monotonic()
    summary = word_actions.summarize(plan, lang, user_timezone(uid))
    body = tr(lang,
              "فهمت: " + summary.split("\n")[0][:160] +
              "\n\n" + summary +
              "\n\nما نفذت شيئًا بعد. اضغط تأكيد للتنفيذ، أو "
              "إلغاء للتراجع.",
              "Here is what I understood:\n\n" + summary +
              "\n\nNothing has run yet. Tap confirm to execute, "
              "or cancel to back out.")
    # Full plan, never a truncated tail: overflow goes in
    # preceding messages so confirm covers exactly what is shown.
    chunks = [body[i:i + 3400] for i in range(0, len(body), 3400)]
    for chunk in chunks[:-1]:
        await send_pace(update.effective_chat.id)
        await context.bot.send_message(update.effective_chat.id,
                                       chunk)
    await render(update, context,
                 styled_text(tr(lang, "تأكيد طلب المساعد",
                                "Confirm assistant request"),
                             chunks[-1], get_user_settings(uid)),
                 reply_markup=InlineKeyboardMarkup([
                     [InlineKeyboardButton(
                         tr(lang, "تأكيد", "Confirm"),
                         callback_data="ai_confirm"),
                      InlineKeyboardButton(
                          tr(lang, "إلغاء", "Cancel"),
                          callback_data="ai_cancel")],
                     [InlineKeyboardButton("الرجوع",
                                           callback_data="ai")],
                 ]))


def ai_own_published(user_id: int, limit: int = 10) -> list[dict]:
    posts = [p for p in _tap_list("posts")
             if p.get("created_by") == user_id
             and p.get("status") in ("published", "sent", "done")
             and not p.get("deleted_from_channel_at")]
    posts.sort(key=lambda p: p.get("published_at")
               or p.get("scheduled_at") or "", reverse=True)
    return posts[:limit]


def ai_own_stats_text(user_id: int) -> str:
    """Aggregate of the user's own posts only, for analysis."""
    mine = [p for p in _tap_list("posts")
            if p.get("created_by") == user_id]
    by_type, by_hour, by_status = {}, {}, {}
    for post in mine:
        kind = (post.get("content") or {}).get("type", "text")
        by_type[kind] = by_type.get(kind, 0) + 1
        by_status[post.get("status") or "?"] = \
            by_status.get(post.get("status") or "?", 0) + 1
        when = core.parse_iso(post.get("scheduled_at"))
        if when:
            hour = when.astimezone(
                core.tz(user_timezone(user_id))).hour
            by_hour[hour] = by_hour.get(hour, 0) + 1
    logs = [l for l in _tap_list("logs")
            if l.get("created_by") == user_id
            or l.get("channel_id") in {
                c.get("chat_id") for c in ai_own_channels(user_id)}]
    failures = [str(l.get("error") or l.get("status"))[:120]
                for l in logs if l.get("status") in
                ("failed", "skipped_duplicate")][-5:]
    paused = [c.get("title") for c in _tap_list("channels")
              if c.get("added_by") == user_id and c.get("paused")]
    return (f"total={len(mine)} by_status={by_status} "
            f"by_type={by_type} by_local_hour={by_hour} "
            f"channels={[c.get('title') for c in ai_own_channels(user_id)]} "
            f"paused_channels={paused} recent_failures={failures}")


def ai_menu(lang: str = "ar") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            tr(lang, "اكتب طلبك", "Write your request"),
            callback_data="ai_ask")],
        [InlineKeyboardButton(
            tr(lang, "انشر وسائط بوصف من محتواها", "Publish media captioned from its content"),
            callback_data="ai_photo"),
         InlineKeyboardButton(
             tr(lang, "أوصاف دفعة صور", "Batch photo captions"),
             callback_data="ai_captions")],
        [InlineKeyboardButton(
            tr(lang, "عرض المجدولة", "Show scheduled"),
            callback_data="pending")],
        [InlineKeyboardButton("الرجوع", callback_data="home")],
    ])


async def show_ai(update, context, notice: str = ""):
    clear_if_command(update, context)
    uid = update.effective_user.id
    settings = get_user_settings(uid)
    # A notice answering a request speaks the request language;
    # then the per-request language resets so later button flows
    # speak the saved interface language again.
    lang = ai_reply_language(uid, context)
    context.user_data.pop("ai_reply_lang", None)
    limit = ai_assistant.daily_limit(user_plan(uid),
                                     unlimited=is_unlimited(uid))
    used = ai_usage_today(uid)
    if not ai_assistant.api_key():
        body = tr(lang,
                  "الطلبات بالكلام غير مفعّلة حاليًا.\n\n"
                  "تقدر تدير منشوراتك بالأزرار كالمعتاد.",
                  "Requests in words are not enabled right now.\n\n"
                  "You can manage your posts with the buttons as usual.")
    else:
        remaining = ai_credits_remaining(uid)
        month_limit = ai_assistant.monthly_limit(
            user_plan(uid), unlimited=is_unlimited(uid))
        quota = (tr(lang, "رصيدك: غير محدود (مالك/مسؤول).",
                    "Your balance: unlimited (owner/admin).")
                 if limit is None else
                 tr(lang,
                    f"رصيد طلباتك الذكية هذا الشهر: {remaining} "
                    f"من {month_limit} (طلبات اليوم: {used} من "
                    f"{limit}). الطلب العادي والصورة = 1، وكل "
                    "صورة في الدفعة = 1، وكل منشور في خطة "
                    "المحتوى = 1، ووصف الفيديو والصوت والملف "
                    "موزون حسب المدة أو الحجم ويظهر قبل التنفيذ.",
                    f"Smart-request balance this month: {remaining} "
                    f"of {month_limit} (today: {used} of {limit}). "
                    "Plain request and photo = 1, each batch photo "
                    "= 1, each content-plan post = 1; video, audio "
                    "and file captions are weighted and shown "
                    "first."))
        body = tr(lang,
                  "اوصف للبوت ما تريد وينفذه لك مباشرة: اكتب طلبك "
                  "هنا أو في المحادثة مباشرة بدون أي أمر، أو أرسل "
                  "وسائط أو ملفًا واكتب طلبك معه. أوجهه "
                  "للميزة المناسبة، وأعرض وش بسوي قبل أي تنفيذ.\n\n"
                  "إدارة وجدولة:\n"
                  "- قدم منشور بكرة ساعتين / احذف آخر ثلاثة\n"
                  "- أرسل فيديو أو صوتًا أو ملفًا وقل: انشره في قناتي بكرة 8 مساءً واكتب وصفه\n\n"
                  "كتابة ومحتوى:\n"
                  "- اكتب منشورًا عن موضوع / خطة محتوى أسبوع\n"
                  "- راجع منشوري الأول قبل النشر\n"
                  "- ترجم مجدولاتي لقناتي الثانية بالإنجليزية\n"
                  "- اقترح أفكار مواضيع لقناتي\n"
                  "- الصق تعليقًا وأقترح لك ردًا\n\n"
                  "مساعدة وتحليل:\n"
                  "- ليش ما نُشر منشوري؟ / حلل أوقات نشري\n\n"
                  + quota,
                  "One entry: write in plain words and I route it "
                  "to the right feature, showing what will happen "
                  "before anything runs.\n\n"
                  "Manage: move/delete posts, or send a photo and "
                  "say where and when to publish it.\n\n"
                  "Write: a post, a content plan, pre-publish "
                  "review, translate to your other channel, topic "
                  "ideas, a suggested comment reply.\n\n"
                  "Help: why a post did not publish, analyse my "
                  "posting times.\n\n"
                  + quota)
    if notice:
        body = notice + "\n\n" + body
    await render(update, context,
                 styled_text(tr(lang, "الطلبات بالكلام", "Requests in words"),
                             body, settings),
                 reply_markup=ai_menu(lang),
                 fresh=update.callback_query is None)


async def ai_ask(update, context):
    uid = update.effective_user.id
    lang = user_language(uid)
    if not ai_assistant.api_key():
        await show_ai(update, context)
        return
    context.user_data["state"] = "ai_request"
    await render(update, context,
                 tr(lang,
                    "الطلبات بالكلام\n\nاكتب طلبك الآن في رسالة وحدة، "
                    "مثل: «قدم المنشور الثالث ساعتين».\n\n"
                    "ما أنفذ شيئًا إلا بعد ما أعرض لك الملخص وتضغط "
                    "تأكيد.",
                    "Requests in words\n\nWrite your request in one "
                    "message, e.g. \"move the third post two hours "
                    "earlier\".\n\nNothing runs until you see the "
                    "summary and tap confirm."),
                 reply_markup=back_markup("ai"))


_AI_ERRORS = {
    "not_enabled": ("الطلبات بالكلام غير مفعّلة حاليًا، "
                    "والأزرار تعمل كالمعتاد.",
                    "Requests in words are not enabled right now; "
                    "the buttons work as usual."),
    "gemini_unavailable": ("المساعد ما رد الحين. جرّب مرة ثانية بعد "
                           "شوي، أو استخدم الأزرار.",
                           "The assistant did not respond. Try again "
                           "shortly, or use the buttons."),
    "bad_position": ("ما لقيت المنشور اللي تقصده في مجدولاتك. "
                     "اعرض المجدولة وتأكد من الرقم، ثم جرّب ثانية.",
                     "I could not find that post in your scheduled "
                     "posts. Check the number and try again."),
    "bad_caption": ("الوصف أطول مما ينبغي (الأقصى 1024 حرف). قصّره "
                    "وجرّب ثانية.",
                    "That caption is too long (1024 characters max)."),
    "bad_time": ("ما فهمت الوقت المطلوب. اكتبه بوضوح، مثل: بكرة "
                 "8 مساءً، أو قدمه ساعتين.",
                 "I did not understand that time. Write it clearly, "
                 "e.g. tomorrow 8 pm, or two hours earlier."),
    "bad_channel": ("ما تعرفت على القناة الهدف من قنواتك. اكتب "
                    "اسمها بالضبط كما هو عندك.",
                    "I could not match that target channel among "
                    "your own channels."),
    "past_time": ("الوقت الجديد صار في الماضي، فما نفذت شيئًا. "
                  "اختر وقتًا قادمًا.",
                  "That new time is in the past, so nothing was "
                  "changed. Pick a future time."),
}



# ------------------------------------------- direct chat requests
# Khaled: «ابغاه يطلب مباشرة من الشات». Outside any waiting state,
# a free message that reads like a request goes straight to the
# assistant; an ambiguous one gets option buttons, never a guess.
_REQUEST_WORDS = (
    "انشر", "انشري", "انشى", "انشئ", "نشر", "جدول", "جدولة",
    "نزل", "نزّل", "حطها", "حط", "ارفعها", "ارفع", "جدولها",
    "ضيفها", "ابعثها", "ارسلها", "ودها", "على قناة", "في قناة",
    "قناتي", "قناة", "احذف", "حذف",
    "قدم", "أخر", "اخر المنشور", "أجل", "اجل", "عدل", "عدّل",
    "غير وصف", "غيّر", "اكتب", "صياغة", "أعد صياغة", "اعادة صياغة",
    "ترجم", "ترجمة", "اقترح", "أفكار", "افكار", "خطة محتوى",
    "راجع", "حلل", "حلّل", "ليش ما", "لماذا لم", "كيف أجدول",
    "كيف اجدول", "وش عندي", "ما عندي مجدول", "اعرض المجدولة",
    "وريني", "أرني", "ارني", "أعد نشر", "اعادة نشر", "إعادة نشر",
    "إعادة تدوير", "اعادة تدوير", "موسم", "أفضل وقت", "افضل وقت",
    "إحصائيات", "احصائيات", "هاشتاق", "رد على التعليق",
    "رد على تعليق", "انسخ جدولة", "انسخ المنشور", "كرر المنشور",
    "سلة المحذوفات", "المحذوفات", "ترند", "وصف مناسب",
    "اكتب الوصف", "وصف للصورة", "أوصاف", "اوصاف",
    "publish", "schedule", "delete", "reschedule", "move the",
    "write a post", "write me", "translate", "caption",
    "content plan", "suggest", "ideas for", "review my",
    "analyse", "analyze", "best time", "statistics",
    "what is scheduled", "show scheduled", "hashtags",
    "repost", "recycle", "seasonal", "trash",
)
# Publish/schedule verbs for fuzzy matching: a typo or colloquial
# form close to one of these («انشى» for «انشر») is still a request.
_PUBLISH_VERBS = (
    "انشر", "انشري", "جدول", "جدولة", "نزل", "حطها", "ارفعها",
    "جدولها", "ضيفها", "ابعثها", "ارسلها", "publish", "schedule",
)
_GREETINGS = {
    "الو", "ألو", "هلا", "مرحبا", "مرحبًا", "سلام", "السلام عليكم",
    "هاي", "hi", "hello", "hey", "شكرا", "شكرًا", "شكرا لك",
    "تمام", "اوكي", "ok",
}


def _normalize_ar(text: str) -> str:
    """Loose Arabic normalisation for intent matching."""
    cleaned = (text or "").strip().lower()
    for src, dst in (("أ", "ا"), ("إ", "ا"), ("آ", "ا"),
                     ("ى", "ي"), ("ة", "ه"), ("ؤ", "و"),
                     ("ئ", "ي"), ("ـ", "")):
        cleaned = cleaned.replace(src, dst)
    cleaned = re.sub(r"[ً-ٰٟ]", "", cleaned)  # diacritics
    cleaned = re.sub(r"[^\w\s:/.@-]", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _fuzzy_publish_verb(cleaned: str) -> bool:
    """True when a word is a typo/colloquial near-miss of a verb."""
    import difflib
    verbs = [_normalize_ar(v) for v in _PUBLISH_VERBS]
    for token in cleaned.split():
        if len(token) < 4:
            continue
        for verb in verbs:
            if difflib.SequenceMatcher(
                    None, token, verb).ratio() >= 0.72:
                return True
    return False


def is_greeting_only(text: str) -> bool:
    return _normalize_ar(text) in {
        _normalize_ar(g) for g in _GREETINGS}


def looks_like_request(text: str) -> bool:
    """Heuristic gate for direct chat: request-like or ambiguous.

    Wide on purpose: typos and colloquial publish verbs, and any
    mention of a channel, count as a request — the assistant
    confirms before executing, so a false positive only costs a
    preview, while a false negative tells the user «ما فهمت».
    """
    cleaned = _normalize_ar(text)
    if not cleaned or is_greeting_only(text):
        return False
    if "t.me/" in cleaned:
        return True
    if any(_normalize_ar(word) in cleaned
           for word in _REQUEST_WORDS):
        return True
    return _fuzzy_publish_verb(cleaned)


def media_caption_looks_like_request(caption: str) -> bool:
    """Media with any written caption goes to the assistant.

    Only media with no text at all is ambiguous (option buttons);
    the assistant reads the caption and confirms before acting.
    """
    return bool((caption or "").strip())


async def direct_ambiguous_options(update, context, text: str = "",
                                   content: dict | None = None,
                                   greeting: bool = False):
    """Ambiguous free message: offer buttons instead of guessing."""
    uid = update.effective_user.id
    lang = user_language(uid)
    if content:
        context.user_data["direct_media_content"] = content
        rows = [[InlineKeyboardButton(
            tr(lang, "اكتب وصفًا من محتواها وانشرها",
               "Caption it from its content and publish"),
            callback_data="direct_media_describe")],
            [InlineKeyboardButton(
                tr(lang, "انشرها بطلب أكتبه",
                   "Publish it, I will write"),
                callback_data="direct_media_request")],
            [InlineKeyboardButton(
                tr(lang, "جدولة منشور بالأزرار", "Schedule with buttons"),
                callback_data="schedule")]]
        body = tr(lang,
                  "استلمت الوسائط. وش تبغى أسوي فيها؟\n\n"
                  "تقدر بعد ترسلها مع طلب مكتوب معها، مثل: "
                  "«انشرها في قناتي بكرة 8 مساءً واكتب الوصف "
                  "المناسب»، وأنفذه بعد تأكيدك.",
                  "Got the media. What should I do with it?\n\n"
                  "You can also send it with a written request, "
                  "e.g. \"publish it in my channel tomorrow 8 pm "
                  "with a fitting caption\".")
    else:
        context.user_data["direct_text"] = text
        rows = [[InlineKeyboardButton(
            tr(lang, "نفذها كطلب", "Treat it as a request"),
            callback_data="direct_text_request")],
            [InlineKeyboardButton(
                tr(lang, "جدولة منشور بالأزرار", "Schedule with buttons"),
                callback_data="schedule")]]
        body = tr(lang,
                  ("هلا فيك. اوصف للبوت ما تريد مباشرة، مثل:\n"
                   "- انشر الصورة في قناتي بكرة 8 مساءً واكتب الوصف\n"
                   "- قدم منشور بكرة ساعتين\n"
                   "- اكتب منشورًا عن موضوع\n\n"
                   "أو اختر بزر:") if greeting else
                  "ما فهمت طلبك بالضبط، وما أبغى أخمن.\n\n"
                  "اوصف للبوت ما تريد مباشرة، مثل:\n"
                  "- انشر الصورة في قناتي بكرة 8 مساءً واكتب الوصف\n"
                  "- قدم منشور بكرة ساعتين\n"
                  "- اكتب منشورًا عن موضوع\n\n"
                  "أو اختر بزر:",
                  ("Hello. Describe what you want directly, e.g. "
                   "\"publish this in my channel tomorrow 8 pm\", "
                   "or pick:") if greeting else
                  "I did not quite get that, and I will not guess.\n\n"
                  "Describe what you want directly, e.g. \"publish "
                  "this in my channel tomorrow 8 pm\", or pick:")
    rows.append([InlineKeyboardButton(
        tr(lang, "القائمة الرئيسية", "Main menu"),
        callback_data="home")])
    await render(update, context, body,
                 reply_markup=InlineKeyboardMarkup(rows))


# ---------------------------------------------------- word navigation
# Khaled 2027-01-01: «ابغى لما اقول لبوت زر يوجهني له مثلا قلت
# المساعدة يوجهني للمساعدة او قلت الجدولة يوجهني لها أو قلت
# قنواتي يطلع لي قنواتي». Typing a screen/button name opens it
# directly: navigation only, no Gemini and no smart-request credit.
# Permissions are exactly the button's: the same action_map as
# on_callback, owner screens owner-only.
_WORD_NAV_ACTIONS = {"channels": "view", "schedule": "schedule",
                     "batch": "schedule", "media": "view",
                     "templates": "view", "pending": "view",
                     "stats": "view", "log": "view"}


async def open_screen_by_word(update, context, key: str):
    uid = update.effective_user.id
    if key in ("owner", "devtools") and user_role(uid) != "owner":
        await deny(update, context)
        return
    action = _WORD_NAV_ACTIONS.get(key)
    if action and not allowed(uid, action):
        await deny(update, context)
        return
    if key == "home":
        await show_home(update, context)
    elif key == "channels":
        await show_channels(update, context)
    elif key == "schedule":
        await start_schedule(update, context)
    elif key == "batch":
        await start_batch(update, context)
    elif key == "media":
        await show_media(update, context)
    elif key == "templates":
        await show_templates(update, context)
    elif key == "pending":
        await show_pending(update, context)
    elif key == "plans":
        await show_plans(update, context)
    elif key == "ads":
        await show_contact(update, context, ads=True)
    elif key == "ads_market":
        mine = channels_for(uid)
        lang = user_language(uid)
        if not mine:
            await render(update, context, tr(
                lang,
                "سوق الإعلانات يرتبط بقناة. ما عندك قنوات بعد؛ "
                "أضف قناة أولًا.",
                "The ad marketplace needs a channel. Add one "
                "first."),
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton(
                        tr(lang, "القنوات", "Channels"),
                        callback_data="channels")],
                    [InlineKeyboardButton(
                        tr(lang, "الرجوع", "Back"),
                        callback_data="home")]]))
        elif len(mine) == 1:
            await jabal_actions.on_callback(
                bot_module(), update, context,
                f"jb:ads_market:{mine[0]['id']}")
        else:
            rows = [[InlineKeyboardButton(
                core.strip_emojis(c.get("title") or "قناة")
                or "قناة",
                callback_data=f"jb:ads_market:{c['id']}")]
                for c in mine]
            rows.append([InlineKeyboardButton(
                tr(lang, "الرجوع", "Back"), callback_data="home")])
            await render(update, context, tr(
                lang, "سوق إعلانات أي قناة؟ اختر بزر:",
                "Ad marketplace for which channel? Pick one:"),
                reply_markup=InlineKeyboardMarkup(rows))
    elif key == "ai":
        await show_ai(update, context)
    elif key == "help":
        await show_help(update, context)
    elif key == "features":
        await show_features(update, context)
    elif key == "settings":
        await show_settings(update, context)
    elif key == "language":
        await show_language(update, context)
    elif key == "terms":
        await show_terms(update, context)
    elif key == "privacy":
        await show_privacy(update, context)
    elif key == "stats":
        await show_stats_by_words(update, context, "الإحصائيات")
    elif key == "log":
        await show_log(update, context)
    elif key == "protection":
        await jabal_actions.show_protection_home(
            bot_module(), update, context)
    elif key == "invite":
        await show_invite(update, context)
    elif key == "trash":
        await show_trash(update, context)
    elif key == "owner":
        await show_owner_dashboard(update, context)
    elif key == "devtools":
        await show_devtools(update, context)


async def try_word_navigation(update, context, text: str) -> bool:
    """Open the named screen, or offer closest options as buttons.

    Returns False when the text is not navigation, so the direct
    request continues to the assistant exactly as before."""
    key, candidates = word_nav.match(text)
    if key:
        await open_screen_by_word(update, context, key)
        return True
    if candidates:
        uid = update.effective_user.id
        lang = user_language(uid)
        # Never offer a screen the user may not open.
        visible_keys = [
            k for k in candidates
            if k not in ("owner", "devtools")
            or user_role(uid) == "owner"]
        if not visible_keys:
            return False
        if len(visible_keys) == 1:
            await open_screen_by_word(update, context,
                                      visible_keys[0])
            return True
        rows = [[InlineKeyboardButton(
            tr(lang, word_nav.SCREENS[k][0],
               word_nav.SCREENS[k][1]),
            callback_data=f"wordnav:{k}")] for k in visible_keys]
        rows.append([InlineKeyboardButton(
            tr(lang, "الرجوع", "Back"), callback_data="home")])
        await render(update, context, tr(
            lang, "تقصد أي وحدة؟ اختر بزر:",
            "Which one do you mean? Pick one:"),
            reply_markup=InlineKeyboardMarkup(rows))
        return True
    return False


# ------------------------------------------------- every button by words
# Khaled 2027-01-01: «خلي كل شيء في البوت يقدر يفهمه بالكلام».
# Typing any visible button label presses that button; typing any
# literal button name opens/executes it from anywhere. Dispatch goes
# through _on_callback_inner itself, so permissions, plan gates,
# confirmations, shown costs and anti-spam are exactly the button's.
# Navigation/pressing by words costs no smart-request credit; an
# action that itself charges shows its cost in its own confirmation
# exactly as the button does. Payment buttons open their invoice
# screen; paying stays the Telegram invoice tap. URL buttons cannot
# be opened for the user, so the link button is re-shown to tap.
class _WordQuery:
    """CallbackQuery shim for a button pressed by words."""

    def __init__(self, update, context, data):
        self.data = data
        self.from_user = update.effective_user
        panel_id = context.user_data.get("_panel_message_id")
        panel_chat = context.user_data.get("_panel_chat_id")
        msg = update.effective_message
        chat_id = panel_chat or (msg.chat_id if msg else None)
        message_id = panel_id or (msg.message_id if msg else None)
        bot = context.bot

        class _Msg:
            pass
        m = _Msg()
        m.chat_id = chat_id
        m.message_id = message_id
        m.chat = update.effective_chat
        m.text = getattr(msg, "text", None)

        async def _edit(text, reply_markup=None, **kw):
            if not panel_id:
                # No panel yet: send the screen as a new panel
                # instead of trying to edit the user's own message.
                sent = await bot.send_message(
                    chat_id, text, reply_markup=reply_markup)
                context.user_data["_panel_chat_id"] = sent.chat_id
                context.user_data["_panel_message_id"] = \
                    sent.message_id
                m.chat_id, m.message_id = sent.chat_id, sent.message_id
                return sent
            return await bot.edit_message_text(
                text, chat_id=chat_id, message_id=message_id,
                reply_markup=reply_markup)
        m.edit_text = _edit
        self.message = m
        self._update = update
        self._context = context

    async def answer(self, text=None, show_alert=False, **kw):
        # A button alert spoken instead of tapped: show it as text.
        if text:
            await render(self._update, self._context, text,
                         reply_markup=back_markup("home"))

    async def edit_message_text(self, text, reply_markup=None, **kw):
        return await self.message.edit_text(
            text, reply_markup=reply_markup)

    async def edit_message_reply_markup(self, reply_markup=None, **kw):
        return await self._context.bot.edit_message_reply_markup(
            chat_id=self.message.chat_id,
            message_id=self.message.message_id,
            reply_markup=reply_markup)


class _WordUpdate:
    """Update shim carrying the word-pressed callback query."""

    def __init__(self, update, context, data):
        self._update = update
        self.callback_query = _WordQuery(update, context, data)

    def __getattr__(self, name):
        return getattr(self._update, name)


async def dispatch_word_callback(update, context, data: str):
    await _on_callback_inner(
        _WordUpdate(update, context, data), context)


async def _word_url_button(update, context, label, url):
    lang = user_language(update.effective_user.id)
    await render(update, context, tr(
        lang,
        "ذا زر رابط، ما أقدر أفتحه عنك. اضغط الزر تحت ويفتح لك:",
        "That is a link button; I cannot open it for you. "
        "Tap the button below:"),
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(label, url=url)],
            [InlineKeyboardButton(tr(lang, "الرجوع", "Back"),
                                  callback_data="home")]]))


async def _word_command(update, context, name: str):
    if name == "myid":
        await cmd_myid(update, context)
    elif name == "backup":
        await cmd_backup(update, context)
    elif name == "restore":
        await cmd_restore(update, context)
    elif name == "control":
        await jabal_actions.cmd_control(bot_module(), update, context)
    elif name == "report":
        await jabal_actions.cmd_report(bot_module(), update, context)


async def _press_word_target(update, context, label, target):
    if target.startswith("url:"):
        await _word_url_button(update, context, label, target[4:])
    elif target.startswith("wordcmd:"):
        await _word_command(update, context, target[8:])
    else:
        await dispatch_word_callback(update, context, target)


async def try_word_all(update, context, text: str,
                       visible_only: bool = False) -> bool:
    """Press a button by its spoken name. False = not a button name,
    so the direct request continues to the assistant untouched."""
    # 1) The visible keyboard: exact label, dynamic items included.
    #    A stale keyboard (30+ min) no longer presses by words; the
    #    global static route below still opens the screen by name.
    buttons = context.user_data.get("_word_buttons") or []
    fresh = time.time() - float(
        context.user_data.get("_word_buttons_at") or 0) < 1800
    if buttons and fresh:
        hits = word_all.match_visible(text, buttons)
        if len(hits) == 1:
            btn = hits[0]
            if btn.get("callback_data"):
                await dispatch_word_callback(
                    update, context, btn["callback_data"])
            elif btn.get("url"):
                await _word_url_button(
                    update, context, btn.get("text") or text,
                    btn["url"])
            else:
                return False
            return True
        if len(hits) > 1:
            lang = user_language(update.effective_user.id)
            rows = [[InlineKeyboardButton(
                b.get("text") or text,
                callback_data=b["callback_data"])]
                for b in hits if b.get("callback_data")]
            rows.append([InlineKeyboardButton(
                tr(lang, "الرجوع", "Back"), callback_data="home")])
            await render(update, context, tr(
                lang, "تقصد أي وحدة؟ اختر بزر:",
                "Which one do you mean? Pick one:"),
                reply_markup=InlineKeyboardMarkup(rows))
            return True
    if visible_only:
        return False
    # 2) Global literal button names from anywhere.
    targets = word_all.match_global(text)
    if not targets:
        return False
    label = word_all.strip_verb(text) or text
    if len(targets) == 1:
        await _press_word_target(update, context, label, targets[0])
        return True
    # Same name, several contexts («الرجوع», «إلغاء»): never guess.
    lang = user_language(update.effective_user.id)
    rows = []
    for target in targets[:8]:
        if target.startswith(("url:", "wordcmd:")):
            continue
        rows.append([InlineKeyboardButton(
            f"{label} ({target.split(':')[0]})",
            callback_data=target)])
    if not rows:
        return False
    rows.append([InlineKeyboardButton(
        tr(lang, "الرجوع", "Back"), callback_data="home")])
    await render(update, context, tr(
        lang,
        "ذا الاسم موجود في أكثر من شاشة. اختر المقصودة بزر، "
        "أو افتح الشاشة واكتب اسم الزر وأنت فيها فينضغط مباشرة:",
        "That name exists on several screens. Pick one, or open "
        "the screen and type the button name there:"),
        reply_markup=InlineKeyboardMarkup(rows))
    return True


async def direct_chat_received(update, context):
    """Free message outside any waiting state (direct request).

    Never silent: any unexpected failure replies with a clear
    message instead of leaving the user waiting («ما استجاب»).
    """
    try:
        await _direct_chat_received(update, context)
    except Exception:
        traceback.print_exc()
        lang = user_language(update.effective_user.id)
        await show_ai(update, context, notice=tr(
            lang,
            "ما قدرت أكمل طلبك الحين. ما نفذت شيئًا؛ جرّب مرة "
            "ثانية، أو اكتبه بصياغة ثانية.",
            "I could not finish that request. Nothing ran; "
            "try again or rephrase it."))


async def _direct_chat_received(update, context):
    msg = update.message
    content = extract_content(msg)
    caption = (msg.caption or "").strip()
    if content and content["type"] != "text":
        if media_caption_looks_like_request(caption):
            await ai_photo_received(update, context, content, caption)
        else:
            await direct_ambiguous_options(update, context,
                                           content=content)
        return
    text = (msg.text or "").strip()
    pending_media = context.user_data.get("direct_media_content")
    if pending_media and text and not is_greeting_only(text):
        # Media sent first, request written right after it in a
        # separate message («انشى ذي الصورة على قناة كهربيديا»):
        # attach the pending media instead of calling it ambiguous.
        context.user_data.pop("direct_media_content", None)
        await ai_photo_received(update, context, pending_media, text)
    elif is_greeting_only(text):
        # Greeting alone: friendly options, no Gemini, no credit.
        await direct_ambiguous_options(update, context, text=text,
                                       greeting=True)
    elif text:
        # Word navigation first: a bare screen/button name opens
        # that screen directly, no Gemini and no credit. Anything
        # else is a direct request exactly as before.
        if await try_word_all(update, context, text,
                              visible_only=True):
            return
        if await try_word_navigation(update, context, text):
            return
        if await try_word_all(update, context, text):
            return
        # Khaled: «خلي التواصل مباشرة مع جيماني». No local word
        # gate rejects a message: Gemini reads it and decides.
        # Security guards, confirmation and credit limits inside
        # ai_request_received still apply.
        await ai_request_received(update, context, text)
    else:
        await direct_ambiguous_options(update, context, text=text)


_STATS_WORDS = ("إحصائيات", "احصائيات", "إحصائية", "احصائية",
                "statistics", "stats")
_ANALYZE_WORDS = ("حلل", "تحليل", "نصيحة", "انصح", "نصحني",
                  "رأيك", "analyze", "analyse", "advice", "advise")


def is_stats_request(text: str) -> bool:
    """«هات إحصائيات قناتي» asks to SEE the numbers: open the
    organized statistics screen (tables + chart), not a short
    analysis paragraph. Analysis/advice stays a Gemini request."""
    low = (text or "").lower()
    return (any(w in low for w in _STATS_WORDS)
            and not any(w in low for w in _ANALYZE_WORDS))


async def show_stats_by_words(update, context, text: str,
                              channel_name: str = ""):
    """Open channel statistics from a spoken request. One channel
    (or a named one) opens directly; several get picker buttons.
    No Gemini call and no credit: this is the bot's own screen."""
    uid = update.effective_user.id
    lang = ai_reply_language(uid, context)
    mine = channels_for(uid)
    if not mine:
        await render(update, context, tr(
            lang,
            "ما عندك قنوات بعد. أضف قناة من «القنوات» وبعدها "
            "تظهر إحصائياتها هنا.",
            "You have no channels yet. Add one from Channels and "
            "its statistics will appear here."),
            reply_markup=back_markup("home"))
        return
    wanted = (channel_name or "").strip().lower()
    matches = [c for c in mine if wanted and (
        wanted in (c.get("title") or "").lower()
        or (c.get("title") or "").lower() in wanted)]
    if not matches and not wanted:
        low = (text or "").lower()
        matches = [c for c in mine
                   if (c.get("title") or "").strip()
                   and (c.get("title") or "").strip().lower() in low]
    if len(matches) == 1:
        await show_channel_stats(update, context, matches[0]["id"])
        return
    if len(mine) == 1:
        await show_channel_stats(update, context, mine[0]["id"])
        return
    rows = [[InlineKeyboardButton(
        core.strip_emojis(c.get("title") or "قناة") or "قناة",
        callback_data=f"ch_stats:{c['id']}")] for c in mine]
    rows.append([InlineKeyboardButton(
        tr(lang, "الرجوع", "Back"), callback_data="home")])
    await render(update, context, tr(
        lang, "إحصائيات أي قناة؟ اختر بزر:",
        "Statistics for which channel? Pick one:"),
        reply_markup=InlineKeyboardMarkup(rows))


async def ai_request_received(update, context, text: str):
    if await jabal_actions.word_request(bot_module(), update,
                                        context, text):
        return
    uid = update.effective_user.id
    request_text = (text or "").strip()
    lang = detect_request_language(request_text, user_language(uid))
    context.user_data["ai_reply_lang"] = lang
    context.user_data.pop("state", None)
    if not request_text:
        await ai_ask(update, context)
        return
    _user_doc = store.get("users", str(uid)) or {}
    _learn = smart_words.shortcut_learn(request_text)
    if _learn:
        _shortcuts = dict(_user_doc.get("ai_shortcuts") or {})
        _shortcuts[_learn[0]] = _learn[1]
        _user_doc["ai_shortcuts"] = dict(
            list(_shortcuts.items())[-20:])
        _user_doc.setdefault("id", str(uid))
        store.put("users", str(uid), _user_doc)
        await render(update, context, tr(
            lang, f"حفظت الاختصار: «{_learn[0]}» يعني "
            f"«{_learn[1]}». يخصك أنت فقط.",
            f"Saved shortcut: {_learn[0]} = {_learn[1]}."),
            reply_markup=back_markup("ai"))
        return
    if smart_words.is_undo_request(request_text):
        _trash = [t for t in store.list("trash")
                  if t.get("created_by") == uid]
        _trash.sort(key=lambda t: t.get("trashed_at") or "",
                    reverse=True)
        if _trash:
            context.user_data["smart_undo"] = _trash[0]["id"]
            _t = _trash[0]
            _label = ((_t.get("content") or {}).get("text")
                      or _t.get("caption") or "منشور")[:120]
            await render(update, context, tr(
                lang,
                f"أسترجع ذا من سلة المحذوفات؟\n\n{_label}"
                "\n\nما استرجعت شيئًا بعد.",
                f"Restore this from Trash?\n\n{_label}"),
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton(
                        tr(lang, "تأكيد الاسترجاع", "Confirm restore"),
                        callback_data="smart_undo_confirm"),
                     InlineKeyboardButton(
                         tr(lang, "إلغاء", "Cancel"),
                         callback_data="ai")]]))
        else:
            await show_ai(update, context, notice=tr(
                lang, "ما فيه إجراء قابل للتراجع الحين.",
                "Nothing to undo right now."))
        return
    if smart_words.is_negated_publish(request_text):
        await show_ai(update, context, notice=tr(
            lang, "فهمت إنك ما تبغى أنفذ. ما نفذت شيئًا؛ "
            "إذا قصدك شيء ثانٍ وضحه.",
            "Understood: do not execute. Nothing ran."))
        return
    # «<نص طويل> انشر بعد دقيقتين وكرره ٣ مرات كل دقيقتين» as a
    # direct request: understood locally and exactly (seconds,
    # minutes, hours, counted repeats), no Gemini guess and no
    # smart-request charge; confirmation shows the understanding.
    try:
        _split = core.split_schedule_instruction(request_text)
    except ValueError as exc:
        await show_ai(update, context, notice=str(exc))
        return
    if _split and _split["content"]:
        _mine = [c for c in channels_for(uid)
                 if not c.get("paused") and not channel_frozen(c)
                 and jabal_actions.channel_can(
                     bot_module(), c, uid, "schedule_post")]
        if not _mine:
            await show_ai(update, context, notice=tr(
                lang,
                "فهمت وقت النشر والتكرار، بس ما عندك قناة أو "
                "مجموعة أضفتها بعد. أضف وحدة من «القنوات "
                "والمجموعات» ثم أعد الطلب.",
                "I understood the time and repeat, but you have "
                "no channel or group added yet."))
            return
        context.user_data.update({
            "content": {"type": "text", "text": _split["content"]},
            "caption": "",
            "when": datetime.now(timezone.utc) + timedelta(
                seconds=_split["delay_seconds"]),
            "recurrence": _split["recurrence"],
            "sched_adjusted": _split["adjusted"],
            "buttons": []})
        if len(_mine) == 1:
            context.user_data["channel"] = _mine[0]
            await show_schedule_understanding(update, context)
        else:
            context.user_data["pending_understood"] = True
            await render(update, context, tr(
                lang, "فهمت طلبك. أنشر في أي قناة؟ اختر بزر:",
                "Understood. Publish to which channel?"),
                reply_markup=channel_picker("sched_ch", uid))
        return
    if request_text.strip() in ("كرر آخر طلب", "كرر اخر طلب",
                                "repeat last request"):
        _last = (_user_doc.get("ai_memory") or {}).get(
            "last_request")
        if _last:
            await ai_request_received(update, context, _last)
        else:
            await show_ai(update, context, notice=tr(
                lang, "ما فيه طلب سابق أكرره.",
                "No previous request to repeat."))
        return
    if any(w in request_text for w in (
            "اقترح محتوى اليوم", "محتوى اليوم من الأرشيف",
            "suggest today's content")):
        _old = ai_own_published(uid, limit=100)
        _pick = _old[-1] if _old else None
        _txt = ((_pick.get("content") or {}).get("text")
                or _pick.get("caption") or "") if _pick else ""
        if _txt.strip():
            context.user_data["smart_suggestions"] = [
                "أعد نشر آخر منشور بصياغة جديدة"]
            await render(update, context, tr(
                lang, "اقتراح اليوم من أرشيفك، أقدم منشور "
                "عندك:\n\n", "Today's archive suggestion:\n\n")
                + _txt.strip()[:500],
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton(
                        tr(lang, "أعد نشره بصياغة جديدة",
                           "Republish reworded"),
                        callback_data="smart_suggest:0")],
                    [InlineKeyboardButton(
                        "الرجوع", callback_data="ai")]]))
        else:
            await show_ai(update, context, notice=tr(
                lang, "أرشيفك فاضي بعد، ما عندي اقتراح منه.",
                "Your archive is empty yet."))
        return
    if any(w in request_text for w in (
            "تقرير اليوم", "وش صار اليوم", "today's report")):
        _today = core.now_tz(user_timezone(uid)).date()
        _pub = [x for x in ai_own_published(uid, limit=100)
                if (core.parse_iso(x.get("published_at"))
                    and core.parse_iso(
                        x["published_at"]).astimezone(
                        core.tz(user_timezone(uid))).date()
                    == _today)]
        await render(update, context, tr(
            lang, f"تقرير اليوم:\nنشرت {len(_pub)} منشورًا، "
            f"وعندك {len(ai_own_pending(uid))} مجدولًا قادمًا، "
            f"وقنواتك {len(ai_own_channels(uid))}.",
            f"Today: {len(_pub)} published, "
            f"{len(ai_own_pending(uid))} scheduled."),
            reply_markup=back_markup("ai"))
        return
    if any(w in request_text for w in (
            "ألغ كل المجدول", "الغ كل المجدول",
            "احذف كل المجدول", "cancel all scheduled")) \
            and "اللي فيه" not in request_text \
            and "فيه كلمة" not in request_text:
        _pending = ai_own_pending(uid)
        if not _pending:
            await show_ai(update, context, notice=tr(
                lang, "ما عندك مجدول تلغيه.",
                "Nothing scheduled to cancel."))
            return
        context.user_data["smart_bulk_cancel"] = [
            x["id"] for x in _pending]
        _lines = "\n".join(
            "- " + ((x.get("content") or {}).get("text")
                    or x.get("caption") or "وسائط")[:80]
            for x in _pending[:10])
        await render(update, context, tr(
            lang, f"بتلغي {len(_pending)} منشور مجدول:\n\n"
            + _lines + "\n\nما حذفت شيئًا بعد.",
            f"Cancel {len(_pending)} scheduled posts?\n\n"
            + _lines),
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    tr(lang, "تأكيد الإلغاء الكلي",
                       "Confirm cancel all"),
                    callback_data="smart_bulk_cancel"),
                 InlineKeyboardButton(
                     tr(lang, "إلغاء", "Cancel"),
                     callback_data="ai")]]))
        return
    _archive_q = smart_words.archive_query(request_text)
    if _archive_q:
        _hits = []
        for _post in ai_own_published(uid, limit=100) + \
                ai_own_pending(uid):
            _txt = ((_post.get("content") or {}).get("text")
                    or _post.get("caption") or "")
            if _archive_q.lower() in _txt.lower():
                _hits.append(_txt.strip()[:160])
        await render(update, context, tr(
            lang,
            ("نتائج الأرشيف عن «" + _archive_q + "»:\n\n" +
             "\n\n".join("- " + h for h in _hits[:10]))
            if _hits else f"ما لقيت في أرشيفك شيئًا عن "
            f"«{_archive_q}».",
            "Archive results:\n\n" + "\n\n".join(
                "- " + h for h in _hits[:10])
            if _hits else "Nothing in your archive matches."),
            reply_markup=back_markup("ai"))
        return
    # Short memory + own shortcuts + natural time, resolved
    # locally against the requester's own data only.
    _titles = [c.get("title") or "" for c in ai_own_channels(uid)]
    request_text = smart_words.numbers_in_words(request_text)
    request_text = smart_words.apply_shortcuts(
        request_text, _user_doc.get("ai_shortcuts"))
    request_text = smart_words.resolve_references(
        request_text, _user_doc.get("ai_memory"), _titles)
    _relative = smart_words.relative_time(
        request_text, tz_name=user_timezone(uid))
    if _relative is not None:
        request_text += (" (الوقت المقصود: "
                         + _relative.strftime("%Y-%m-%d %H:%M")
                         + " بتوقيتك)")
    _natural = smart_words.natural_time(
        request_text, tz_name=user_timezone(uid))
    if _natural is not None:
        request_text += (" (الوقت المقصود: "
                         + _natural.strftime("%Y-%m-%d %H:%M")
                         + " بتوقيتك)")
    if batch_cycles.is_stop_request(request_text):
        # Direct request: one smart request total, stops only
        # the requester's own cycles.
        remaining = ai_credits_remaining(uid)
        if remaining is not None and remaining < 1:
            await show_exhausted(update, context, lang)
            return
        cycles = own_batch_cycles(uid)
        named = [d for d in cycles
                 if (store.get("channels",
                               d.get("channel_id") or "")
                     or {}).get("title")
                 and (store.get("channels",
                                d.get("channel_id") or "")
                      or {})["title"] in request_text]
        if named:
            cycles = named
        for d in cycles:
            store.delete("batch_cycles", d["id"])
        if cycles:
            ai_record_request(uid, 1, "batch_cycle_stop")
        await render(update, context, tr(
            lang,
            (f"أوقفت {len(cycles)} دورة دفعة. المنشورات "
             "المجدولة الحالية تبقى. (طلب ذكي واحد)"
             if cycles else
             "ما عندك دورات دفعات شغالة."),
            (f"Stopped {len(cycles)} batch cycle(s). Already "
             "scheduled posts stay. (One smart request)"
             if cycles else "You have no active batch cycles.")),
            reply_markup=main_menu_for(uid))
        return
    if word_actions.is_balance_request(request_text):
        await render(update, context,
                     word_actions.balance_text(bot_module(), uid,
                                               lang),
                     reply_markup=back_markup(
                         "ai", tr(lang, "الرجوع", "Back")))
        return
    if word_actions.wants_link_summary(request_text) \
            and not ai_assistant.parse_telegram_link(request_text):
        await ai_link_summary_received(update, context,
                                       request_text)
        return
    if ai_assistant.parse_telegram_link(request_text):
        link = next(w for w in request_text.split()
                    if "t.me/" in w)
        await ai_link_received(update, context, link)
        return
    if await stats_word_request(update, context, request_text):
        return
    if is_stats_request(request_text):
        await show_stats_by_words(update, context, request_text)
        return
    # Deleting the last bot-published post from channels («احذف
    # آخر منشور من كل قنواتي», «احذف الصورة من قناتين») is a
    # channel delete for Gemini, not a scheduled-post search.
    _low = request_text.lower()
    _channel_delete = (
        any(v in _low for v in ("احذف", "حذف", "امسح", "delete",
                                "remove"))
        and (ai_assistant.wants_all_channels(request_text)
             or "قناتين" in _low or "آخر منشور" in _low
             or "اخر منشور" in _low or "last post" in _low))
    # Whole-week shifts and conditional bulk deletes are growth
    # actions for Gemini, not single-post word search.
    _growth_words = any(w in _low for w in (
        "منشورات الأسبوع", "منشورات الاسبوع", "كل المجدول",
        "فيه كلمة", "فيها كلمة", "whole week"))
    # Word actions (edit/pin/poll/reminder/repeat/pause/signature/
    # publish-to-all) go to Gemini, not scheduled-post search.
    _word_action_words = any(w in _low for w in (
        "عدّل وصف آخر", "عدل وصف اخر", "ثبّت آخر", "ثبت اخر",
        "فك تثبيت", "استطلاع", "ذكّرني", "ذكرني", "كرر منشور",
        "أوقف النشر", "اوقف النشر", "استأنف النشر", "استأنف",
        "توقيع قنات", "كل قنواتي", "pin the last", "unpin",
        "create a poll", "remind me", "repeat the post",
        "pause publishing", "resume publishing",
        "channel signature", "all my channels"))
    word_request = None if (_channel_delete or _growth_words
                            or _word_action_words) else \
        parse_pending_word_request(request_text)
    if word_request:
        await handle_pending_word_request(
            update, context, word_request[0], word_request[1])
        return
    _review_words = ("راجع منشوراتي", "راجع المجدول",
                     "review my scheduled", "check my scheduled")
    if any(w in _low for w in _review_words):
        plan = ai_assistant.validate_bulk_action(
            {"action": "review_all"}, ai_own_pending(uid),
            ai_own_published(uid), user_timezone(uid))
        if not plan["issues"]:
            await show_ai(update, context, notice=tr(
                lang, "راجعت منشوراتك المجدولة وما لقيت أخطاء.",
                "Reviewed your scheduled posts; no errors."))
            return
        context.user_data["ai_plan"] = plan
        context.user_data["ai_plan_at"] = time.monotonic()
        await render(update, context,
                     ai_assistant.summarize_bulk(
                         plan, lang, user_timezone(uid))[:3500],
                     reply_markup=InlineKeyboardMarkup([
                         [InlineKeyboardButton(
                             tr(lang, "تأكيد الإصلاح", "Confirm fixes"),
                             callback_data="ai_confirm"),
                          InlineKeyboardButton(
                              tr(lang, "إلغاء", "Cancel"),
                              callback_data="ai_cancel")],
                         [InlineKeyboardButton(
                             "الرجوع", callback_data="ai")]]))
        return
    if "ستوري" in _low or "story" in _low:
        # Bots cannot post stories (no Bot API method): say the
        # limit plainly and offer the pin alternative, no credit.
        await render(update, context,
                     ai_assistant.summarize_growth(
                         {"action": "story_post"}, lang),
                     reply_markup=back_markup(
                         "ai", tr(lang, "الرجوع", "Back")))
        return
    if any(w in _low for w in ("قارن قن", "مقارنة قن",
                                "أيهم أنشط", "ايهم انشط",
                                "compare my channels")):
        await show_channel_comparison(update, context)
        return
    if ai_assistant.is_forbidden_request(request_text):
        await show_ai(update, context, notice=tr(
            lang,
            "أرفض هذا الطلب. المساعد يشتغل على منشوراتك أنت فقط، "
            "وما عنده أي أمر يوصل لبيانات مستخدمين آخرين أو "
            "صلاحيات المالك.",
            "I refuse that request. The assistant only works on "
            "your own posts and has no command that reaches other "
            "users' data or owner powers."))
        return
    if not ai_assistant.api_key():
        await show_ai(update, context)
        return
    limit = ai_assistant.daily_limit(user_plan(uid),
                                     unlimited=is_unlimited(uid))
    if limit is not None and ai_usage_today(uid) >= limit:
        await show_exhausted(update, context, lang,
                             daily_left=False)
        return
    remaining = ai_credits_remaining(uid)
    if remaining is not None and remaining < 1:
        await show_exhausted(update, context, lang)
        return
    posts = ai_own_pending(uid)
    published = ai_own_published(uid)
    _failed_before = context.user_data.get("ai_last_failed") or ""
    _retry = bool(_failed_before) and (
        ai_assistant._normalize_request(request_text)
        == _failed_before)
    # Paid plans only (Khaled 2027-01-01); free stays light
    # always, with no user-facing mention of any difference.
    _strong = bool(get_user_settings(uid).get(
        "strong_routing", True)) and (
            is_unlimited(uid) or user_plan(uid) != "free") \
        and ai_assistant.is_hard_request(
            request_text, retry=_retry)
    if _strong and not reserve_strong_slot():
        # Free daily limit reached: this kind of request stops
        # for today. Neutral wording, no charge, ordinary
        # requests and buttons keep working.
        await show_ai(update, context, notice=tr(
            lang,
            "ذا النوع من الطلبات متوقف مؤقتًا اليوم ويتجدد "
            "بكرة. ما خصمت شيئًا؛ جرّب طلبًا أبسط أو الأزرار.",
            "This kind of request is paused for today and "
            "renews tomorrow. Nothing was charged; try a "
            "simpler request or the buttons."))
        return
    if not await _reserve("ai", uid, 1, ai_credits_remaining(uid)):
        await show_exhausted(update, context, lang)
        return
    try:
        action = await asyncio.to_thread(
            lambda: ai_assistant.call_gemini(
                request_text, posts, user_timezone(uid), None,
                None, published, ai_own_stats_text(uid),
                [c.get("title") or ""
                 for c in ai_own_channels(uid)],
                strong=_strong))
        # Plan gate before validation (day simulation 2027-01-01):
        # a paid feature with a malformed payload must answer with
        # the upgrade gate, not a confusing validation error.
        _kind = (action or {}).get("action") \
            if isinstance(action, dict) else None
        if _kind and not ai_assistant.feature_allowed(
                user_plan(uid), _kind,
                unlimited=is_unlimited(uid)):
            _release("ai", uid, 1)
            ai_record_attempt(uid, _kind, "paid_gate")
            await ai_gate(update, context, _kind)
            return
        if isinstance(action, dict) and \
                action.get("action") == "compound":
            _steps_raw = action.get("steps")
            if not isinstance(_steps_raw, list) or not \
                    2 <= len(_steps_raw) <= 4:
                raise ValueError("gemini_unavailable")
            _steps = []
            for _step in _steps_raw:
                if not isinstance(_step, dict) or _step.get(
                        "action") in ("compound", "clarify") or (
                        _step.get("action") == "delete_posts"
                        and _step.get("all")):
                    raise ValueError("gemini_unavailable")
                _gated = not ai_assistant.feature_allowed(
                    user_plan(uid), _step.get("action"),
                    unlimited=is_unlimited(uid))
                _sp = ai_assistant.validate_content_action(
                    _step, posts, published, user_timezone(uid))
                if _sp is None:
                    _sp = ai_assistant.validate_extra_action(
                        _step, posts)
                if _sp is None:
                    _sp = ai_assistant.validate_more_action(_step)
                if _sp is None:
                    _sp = ai_assistant.validate_bulk_action(
                        _step, posts, published,
                        user_timezone(uid))
                if _sp is None:
                    _sp = ai_assistant.validate_growth_action(
                        _step, posts, published,
                        user_timezone(uid))
                if _sp is None:
                    _sp = ai_assistant.validate_action(
                        _step, posts, user_timezone(uid))
                if _sp.get("channel_name") and not _sp.get(
                        "channel_id"):
                    _m = _ai_match_channel(
                        uid, _sp["channel_name"])
                    if len(_m) != 1:
                        raise ValueError("bad_channel")
                    _sp["channel_id"] = _m[0]["id"]
                    _sp["channel_title"] = _m[0].get("title")
                if _sp["action"] == "delete_last_channels":
                    _sp["targets"] = resolve_delete_targets(
                        uid, _sp)
                    if _sp["targets"] is None:
                        raise ValueError("bad_channel")
                if _sp["action"] == "delete_matching":
                    _kw = str(_sp.get("keyword") or "").lower()
                    _hits = [x for x in posts if _kw and _kw in (
                        ((x.get("content") or {}).get("text")
                         or x.get("caption") or "").lower())]
                    _sp["target_ids"] = [x["id"] for x in _hits]
                    _sp["target_texts"] = [
                        ((x.get("content") or {}).get("text")
                         or x.get("caption") or "")[:120]
                        for x in _hits]
                if _gated:
                    _sp["_gated"] = True
                _steps.append(_sp)
            if all(_s.get("_gated") for _s in _steps):
                _release("ai", uid, 1)
                ai_record_attempt(uid, _steps[0]["action"],
                                  "paid_gate")
                await ai_gate(update, context,
                              _steps[0]["action"])
                return
            plan = {"action": "compound", "steps": _steps}
        else:
            plan = ai_assistant.validate_content_action(
                action, posts, published, user_timezone(uid))
        if plan is None:
            plan = ai_assistant.validate_extra_action(action, posts)
        if plan is None:
            plan = ai_assistant.validate_more_action(action)
        if plan is None:
            plan = ai_assistant.validate_bulk_action(
                action, posts, published, user_timezone(uid))
        if plan is None:
            plan = ai_assistant.validate_growth_action(
                action, posts, published, user_timezone(uid))
        if plan and plan["action"] in ("recurring_post",
                                       "translate_last",
                                       "daily_rephrase",
                                       "seasonal_pack", "month_plan",
                                       "welcome_post",
                                       "style_caption") \
                and plan.get("channel_name"):
            matches = _ai_match_channel(uid, plan["channel_name"])
            if len(matches) != 1:
                raise ValueError("bad_channel")
            plan["channel_id"] = matches[0]["id"]
            plan["channel_title"] = matches[0].get("title")
        if plan and plan["action"] == "copy_schedule":
            source = _ai_match_channel(uid, plan["source_name"])
            target = _ai_match_channel(uid, plan["target_name"])
            if len(source) != 1 or len(target) != 1 \
                    or source[0]["id"] == target[0]["id"]:
                raise ValueError("bad_channel")
            plan["source_id"] = source[0]["id"]
            plan["target_id"] = target[0]["id"]
            plan["source_title"] = source[0].get("title")
            plan["target_title"] = target[0].get("title")
            plan["count"] = sum(
                1 for p_ in posts
                if p_.get("channel_doc") == source[0]["id"])
        if plan and plan["action"] == "delete_last_channels":
            plan["targets"] = resolve_delete_targets(uid, plan)
            if plan["targets"] is None:
                raise ValueError("bad_channel")
        if plan and plan["action"] in word_actions.ACTIONS:
            if plan["action"] == "repeat_post":
                source = next(
                    (x for x in published
                     if x["id"] == plan["source_id"]), None)
                if source is None:
                    raise ValueError("bad_position")
                plan["channel_title"] = source.get("channel_title")
                plan["preview_text"] = (
                    source.get("caption")
                    or (source.get("content") or {}).get("text")
                    or "")
            elif plan["action"] != "reminder":
                if not word_actions.resolve_targets(
                        bot_module(), uid, plan):
                    raise ValueError("bad_channel")
        if plan and plan["action"] in milestone_actions.ACTIONS:
            if not milestone_actions.resolve_targets(
                    bot_module(), uid, plan):
                raise ValueError("bad_channel")
        if plan and plan["action"] in pack5_actions.ACTIONS:
            if not pack5_actions.enrich(bot_module(), uid, plan):
                raise ValueError("bad_channel")
        if plan and plan["action"] in contest_ads_actions.ACTIONS:
            plan["reply_lang"] = lang
            if not contest_ads_actions.enrich(
                    bot_module(), uid, plan):
                raise ValueError("bad_channel")
        if plan is None:
            plan = ai_assistant.validate_action(
                action, posts, user_timezone(uid))
        if plan["action"] == "translate_channel":
            matches = _ai_match_channel(uid, plan["channel_name"])
            if len(matches) != 1:
                raise ValueError("bad_channel")
            plan["channel_id"] = matches[0]["id"]
            plan["channel_title"] = matches[0].get("title")
        if plan is None:
            raise ValueError("gemini_unavailable")
        if plan["action"] == "republish_last":
            source = next((x for x in published
                           if x["id"] == plan["source_id"]), None)
            if source is None:
                raise ValueError("bad_position")
            plan["channel_title"] = source.get("channel_title")
            plan["old_caption"] = (source.get("caption") or "")
            content = source.get("content") or {}
            if content.get("type") in ("photo", "video",
                                       "animation", "audio",
                                       "voice", "document") \
                    and content.get("file_id"):
                # Caption from actually seeing/hearing/reading
                # the media, with hashtags when asked.  Caps and
                # weighted cost apply exactly as for sent media:
                # an oversized last post keeps the text caption
                # instead of burning cost unseen.
                try:
                    media_cost, _kind = \
                        media_caption.estimate_cost(content)
                    _mime, raw = await _download_photo(
                        context, content["file_id"],
                        content.get("type", "photo"))
                    raw = bytes(raw)
                    validated = media_caption.validate_bytes(
                        content, raw)
                    media_cost = media_caption.actual_cost(
                        content, validated)
                    seen = await asyncio.to_thread(
                        ai_assistant.call_gemini_photo_publish,
                        validated,
                        request_text + " — اكتب وصفًا مناسبًا "
                        "حسب ما تشوف، مع هاشتاقات مناسبة إن "
                        "طلبتها، وانشرها الحين في نفس القناة.",
                        [source.get("channel_title") or ""],
                        user_timezone(uid),
                        core.now_tz(user_timezone(uid)))
                    if seen.get("caption"):
                        plan["caption"] = seen["caption"][:1024]
                        plan["media_extra_cost"] = max(
                            0, media_cost - 1)
                except Exception:
                    pass  # keep Gemini's text caption
    except ValueError as exc:
        _release("ai", uid, 1)
        if str(exc) == "strong_quota":
            mark_strong_exhausted()
            ai_record_attempt(uid, "request", "strong_quota")
            await show_ai(update, context, notice=tr(
                lang,
                "ذا النوع من الطلبات متوقف مؤقتًا اليوم ويتجدد "
                "بكرة. ما خصمت شيئًا؛ جرّب طلبًا أبسط أو "
                "الأزرار.",
                "This kind of request is paused for today and "
                "renews tomorrow. Nothing was charged; try a "
                "simpler request or the buttons."))
            return
        context.user_data["ai_last_failed"] = \
            ai_assistant._normalize_request(request_text)
        ai_record_attempt(uid, "request", "failed")
        if str(exc) == "bad_channel" and isinstance(action, dict):
            _name = action.get("channel_name") or ""
            _matches = _ai_match_channel(uid, _name) if _name \
                else []
            if len(_matches) > 1:
                _titles = [c.get("title") or "" for c in _matches]
                context.user_data["smart_clarify"] = {
                    "request": request_text, "options": _titles}
                _rows = [[InlineKeyboardButton(
                    _t, callback_data=f"smart_clarify:{_i}")]
                    for _i, _t in enumerate(_titles)]
                _rows.append([InlineKeyboardButton(
                    "الرجوع", callback_data="ai")])
                await render(update, context, tr(
                    lang,
                    f"عندك أكثر من قناة تطابق «{_name}». "
                    "اختر القناة المقصودة بزر:",
                    f"More than one channel matches {_name}. "
                    "Choose one:"),
                    reply_markup=InlineKeyboardMarkup(_rows))
                return
        # Failed request: no credit deducted.
        ar, en = _AI_ERRORS.get(str(exc),
                                _AI_ERRORS["gemini_unavailable"])
        await show_ai(update, context, notice=tr(lang, ar, en))
        return
    except Exception:
        _release("ai", uid, 1)
        ai_record_attempt(uid, "request", "failed")
        traceback.print_exc()
        await show_ai(update, context, notice=tr(
            lang,
            "ما فهمت طلبك أو المساعد ما رد. ما نفذت شيئًا وما "
            "خصمت شيئًا؛ جرّب مرة ثانية بصياغة ثانية.",
            "I did not understand or the assistant did not "
            "respond. Nothing ran and nothing was charged."))
        return
    _release("ai", uid, 1)
    if not ai_assistant.feature_allowed(
            user_plan(uid), plan["action"],
            unlimited=is_unlimited(uid)):
        ai_record_attempt(uid, plan["action"], "paid_gate")
        await ai_gate(update, context, plan["action"])
        return
    def _step_cost(_s):
        if _s.get("_gated"):
            return 0
        return (milestone_actions.plan_cost(_s)
                if _s["action"] in milestone_actions.ACTIONS
                else pack5_actions.plan_cost(_s)
                if _s["action"] in pack5_actions.ACTIONS
                else contest_ads_actions.plan_cost(_s)
                if _s["action"] in contest_ads_actions.ACTIONS
                else ai_assistant.growth_plan_cost(_s)
                if _s["action"] in ai_assistant.GROWTH_ACTIONS
                else ai_assistant.bulk_plan_cost(_s))
    cost = (sum(_step_cost(_s) for _s in plan["steps"])
            if plan["action"] == "compound"
            else _step_cost(plan))
    cost += core.safe_int(plan.get("media_extra_cost") or 0)
    _prepaid = core.safe_int(
        context.user_data.pop("ai_credit_prepaid", 0))
    cost = max(0, cost - _prepaid)
    if remaining is not None and cost > remaining:
        # e.g. 25 smart requests, balance 20: show the split and
        # let the user choose.  Nothing charged yet.
        if remaining < 1:
            await show_exhausted(update, context, lang)
            return
        _daily, monthly = _reset_labels(uid, lang)
        context.user_data["overflow_pending"] = {
            "kind": "plan", "plan": plan, "cost": cost,
            "request_text": request_text, "lang": lang}
        await render(update, context, limit_overflow.overflow_text(
            "requests", cost, remaining, lang, monthly),
            reply_markup=overflow_markup(lang, "overflow_plan"))
        return
    if cost and not await _reserve(
            "ai", uid, cost, ai_credits_remaining(uid)):
        # A parallel request took the balance first.
        await show_exhausted(update, context, lang)
        return
    if plan.get("message"):
        plan["message"] = ai_assistant.scrub_secrets(plan["message"])
    if plan["action"] == "clarify":
        context.user_data["ai_last_failed"] = \
            ai_assistant._normalize_request(request_text)
        # Clarifying costs no credit, but counts toward the daily
        # cap so clarify spam cannot burn Gemini calls for free
        # (attack simulation 2027-01-01).
        _release("ai", uid, cost)
        ai_record_request(uid, credits=0, feature="clarify")
        _options = plan.get("options") or []
        if _options:
            context.user_data["smart_clarify"] = {
                "request": request_text, "options": _options}
            _rows = [[InlineKeyboardButton(
                _opt, callback_data=f"smart_clarify:{_i}")]
                for _i, _opt in enumerate(_options)]
            _rows.append([InlineKeyboardButton(
                "الرجوع", callback_data="ai")])
            await render(update, context, tr(
                lang, "عشان ما أغلط، اختر بزر:\n\n",
                "To avoid a mistake, tap one:\n\n")
                + plan["message"],
                reply_markup=InlineKeyboardMarkup(_rows))
        else:
            await show_ai(update, context, notice=plan["message"])
        return
    if plan["action"] == "channel_stats":
        _release("ai", uid, cost)
        ai_record_request(uid, credits=0, feature="channel_stats")
        await show_stats_by_words(update, context, request_text,
                                  plan.get("channel_name") or "")
        return
    _doc = store.get("users", str(uid)) or {"id": str(uid)}
    _doc["ai_memory"] = smart_words.remember(
        _doc.get("ai_memory"), plan,
        [c.get("title") or "" for c in ai_own_channels(uid)])
    _doc["ai_memory"]["last_request"] = request_text[:500]
    store.put("users", str(uid), _doc)
    context.user_data.pop("ai_last_failed", None)
    context.user_data["ai_last_cost"] = cost
    _immediate = plan["action"] in (
        "analyze", "support", "comment_reply", "review_post",
        "best_time", "trend_ideas", "daily_suggestion")
    if _immediate:
        ai_record_request(uid, credits=cost, feature=plan["action"])
        context.user_data["ai_plan_cost"] = 0
    else:
        # Preview first: daily Gemini count now, credits only on
        # confirm. Cancel costs nothing.
        ai_record_request(uid, credits=0, feature=plan["action"])
        context.user_data["ai_plan_cost"] = cost
        context.user_data["ai_plan_feature"] = plan["action"]
    _release("ai", uid, cost)
    if plan["action"] in ("analyze", "support", "comment_reply"):
        prefix = ""
        if plan["action"] == "comment_reply":
            prefix = tr(lang,
                        "رد مقترح (ما أرسلته، انسخه وعدّله بنفسك):\n\n",
                        "Suggested reply (not sent; copy and edit):\n\n")
        # Reply alone with a back button; appending the full
        # assistant menu buried the answer (Khaled 2027-01-01).
        await render(update, context,
                     (prefix + plan["message"])[:3500],
                     reply_markup=back_markup(
                         "ai", tr(lang, "الرجوع", "Back")))
        return
    if plan["action"] == "review_post":
        warnings = plan.get("warnings") or []
        body = tr(lang, "مراجعة قبل النشر\n\n",
                  "Pre-publish review\n\n")
        body += (plan.get("message") or "") + "\n"
        body += ("\n".join("- " + w for w in warnings)
                 if warnings else tr(
                     lang, "ما لقيت أخطاء مؤكدة في الفحص الآلي.",
                     "No confirmed errors in the automatic check."))
        body += tr(lang,
                   "\n\nالتنبيه ما يمنع النشر؛ القرار لك.",
                   "\n\nThis does not block publishing.")
        await show_ai(update, context, notice=body)
        return
    if plan["action"] == "best_time":
        published_count = len(ai_own_published(uid, limit=100))
        note = "" if published_count >= 5 else tr(
            lang, "\n\nملاحظة: بيانات نشرك قليلة، فالاقتراح عام.",
            "\n\nNote: little publishing data, so this is general.")
        await render(update, context,
                     tr(lang, "أفضل وقت للنشر\n\n",
                        "Best time to post\n\n")
                     + plan["message"] + note,
                     reply_markup=InlineKeyboardMarkup([
                         [InlineKeyboardButton(
                             tr(lang,
                                f"تطبيق {plan['hour']}:00 وقتًا افتراضيًا",
                                f"Apply {plan['hour']}:00 as default"),
                             callback_data=f"ai_best_apply:{plan['hour']}")],
                         [InlineKeyboardButton(
                             "الرجوع", callback_data="ai")]]))
        return
    if plan["action"] == "trend_ideas":
        context.user_data["ai_ideas"] = plan["ideas"]
        lines = [tr(lang, "أفكار مواضيع لقناتك", "Topic ideas"), ""]
        if plan.get("message"):
            lines += [plan["message"], ""]
        lines += [f"{i}. {idea}" for i, idea in
                  enumerate(plan["ideas"], start=1)]
        lines += ["", tr(lang,
                         "ملاحظة: ذي اقتراحات مواضيع، مو ترند حي. "
                         "اضغط رقم فكرة أكتبها لك منشورًا.",
                         "Note: topic suggestions, not live trends. "
                         "Tap a number and I will draft it.")]
        rows, row = [], []
        for i in range(1, len(plan["ideas"]) + 1):
            row.append(InlineKeyboardButton(
                str(i), callback_data=f"ai_idea:{i}"))
            if len(row) == 5:
                rows.append(row); row = []
        if row:
            rows.append(row)
        rows.append([InlineKeyboardButton("الرجوع",
                                          callback_data="ai")])
        await render(update, context, "\n".join(lines)[:3500],
                     reply_markup=InlineKeyboardMarkup(rows))
        return
    if plan["action"] == "daily_suggestion":
        context.user_data["ai_ideas"] = plan.get("ideas") or []
        lines = [tr(lang, "وش تنشر اليوم", "What to post today"),
                 "", plan["message"]]
        if plan.get("ideas"):
            lines += ["", tr(lang,
                             "عناوين جاهزة، اضغط رقم أكتبها لك:",
                             "Ready titles; tap a number:")]
            lines += [f"{i}. {idea}" for i, idea in
                      enumerate(plan["ideas"], start=1)]
        rows, row = [], []
        for i in range(1, len(plan.get("ideas") or []) + 1):
            row.append(InlineKeyboardButton(
                str(i), callback_data=f"ai_idea:{i}"))
            if len(row) == 5:
                rows.append(row); row = []
        if row:
            rows.append(row)
        rows.append([InlineKeyboardButton(
            "الرجوع", callback_data="ai")])
        await render(update, context, "\n".join(lines)[:3500],
                     reply_markup=InlineKeyboardMarkup(rows))
        return
    await ai_plan_preview(update, context, plan, lang)


async def overflow_plan_confirm(update, context):
    """Partial smart request: run what the balance allows now
    (posts-list plans truncate), queue the rest as a saved draft
    that resumes on renewal/pack/upgrade.  Charges only the part
    that runs now."""
    uid = update.effective_user.id
    pending = context.user_data.pop("overflow_pending", None)
    if not pending or pending.get("kind") != "plan":
        await show_ai(update, context)
        return
    plan, cost = pending["plan"], int(pending["cost"])
    lang = pending.get("lang") or user_language(uid)
    remaining = ai_credits_remaining(uid)
    now_count, waiting = limit_overflow.split_amount(
        cost, cost if remaining is None else remaining)
    posts_list = plan.get("posts") or plan.get("items")
    if isinstance(posts_list, list) and len(posts_list) == cost \
            and now_count:
        rest = dict(plan)
        key = "posts" if plan.get("posts") else "items"
        rest[key] = posts_list[now_count:]
        queue_limit_overflow(uid, "request_draft", {
            "plan": rest, "cost": waiting,
            "request_text": pending.get("request_text", ""),
            "lang": lang})
        plan = dict(plan)
        plan[key] = posts_list[:now_count]
        if not await _reserve("ai", uid, now_count,
                              ai_credits_remaining(uid)):
            await show_exhausted(update, context, lang)
            return
        ai_record_request(uid, credits=now_count,
                          feature=plan["action"])
        _release("ai", uid, now_count)
        await render(update, context, tr(
            lang,
            f"أنفذ {now_count} الآن وأخصم {now_count} فقط، "
            f"و{waiting} محفوظة مسودة في قائمة الانتظار تستأنف "
            "عند تجدد الرصيد أو شراء باقة أو ترقية.",
            f"Running {now_count} now, charging {now_count} "
            f"only; {waiting} saved as a queued draft that "
            "resumes on renewal, a pack, or an upgrade."))
        await ai_plan_preview(update, context, plan, lang)
        return
    # Indivisible request: queue the whole draft, charge nothing.
    queue_limit_overflow(uid, "request_draft", {
        "plan": plan, "cost": cost,
        "request_text": pending.get("request_text", ""),
        "lang": lang})
    await render(update, context, tr(
        lang,
        f"طلبك يحتاج {cost} وما يتجزأ، فحفظته مسودة في قائمة "
        "الانتظار بدون خصم، ويستأنف عند تجدد الرصيد أو شراء "
        "باقة أو ترقية.",
        f"Your request needs {cost} and cannot split, so it is "
        "saved as a queued draft with no charge, resuming on "
        "renewal, a pack, or an upgrade."),
        reply_markup=main_menu_for(uid))


async def overflow_resume(update, context, queue_id: str):
    """Resume a queued draft after renewal/pack/upgrade."""
    uid = update.effective_user.id
    doc = store.get("limit_queue", queue_id)
    if not doc or core.safe_int(doc.get("user_id") or 0) != uid:
        await show_ai(update, context)
        return
    payload = doc.get("payload") or {}
    plan, cost = payload.get("plan") or {}, int(
        payload.get("cost") or 1)
    lang = payload.get("lang") or user_language(uid)
    remaining = ai_credits_remaining(uid)
    if remaining is not None and cost > remaining:
        # Keep the draft queued (cancelling this screen must not
        # lose it) and re-arm the renewal notification.
        doc.pop("notified_at", None)
        store.put("limit_queue", queue_id, doc)
        _daily, monthly = _reset_labels(uid, lang)
        await render(update, context, limit_overflow.overflow_text(
            "requests", cost, remaining, lang, monthly),
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    tr(lang, "شراء باقة", "Buy a pack"),
                    callback_data="addons"),
                 InlineKeyboardButton(
                     tr(lang, "الاشتراك والترقية", "Upgrade plan"),
                     callback_data="plans")],
                [InlineKeyboardButton(
                    tr(lang, "رابط دعوتي", "My invite link"),
                    callback_data="invite:home")],
                [InlineKeyboardButton(
                    tr(lang, "الرجوع", "Back"),
                    callback_data="home")]]))
        return
    if not await _reserve("ai", uid, cost,
                          ai_credits_remaining(uid)):
        await show_exhausted(update, context, lang)
        return
    store.delete("limit_queue", queue_id)
    ai_record_request(uid, credits=cost, feature=plan.get(
        "action", "request"))
    _release("ai", uid, cost)
    await ai_plan_preview(update, context, plan, lang)


async def ai_plan_preview(update, context, plan, lang):
    """Confirm-preview for a validated assistant plan; shared by
    the direct flow and by limit-overflow partial/queued plans."""
    uid = update.effective_user.id
    posts = ai_own_pending(uid)
    context.user_data["ai_plan"] = plan
    context.user_data["ai_plan_at"] = time.monotonic()
    if plan["action"] == "quote_image":
        # Real preview: the designed image itself, with confirm.
        channel = next(
            (c for c in own_channels_all(uid)
             if plan.get("targets")
             and c["id"] == plan["targets"][0]["channel_id"]), None)
        try:
            png = milestone_actions.quote_image_bytes(
                plan["text"], channel)
        except Exception:
            png = None
        if png:
            summary = milestone_actions.summarize(
                plan, lang, user_timezone(uid))
            await context.bot.send_photo(
                update.effective_chat.id, photo=io.BytesIO(png),
                caption=(summary + tr(
                    lang,
                    "\n\nذي معاينة الصورة نفسها. ما نشرت "
                    "شيئًا بعد.",
                    "\n\nThis is the actual image preview. "
                    "Nothing published yet."))[:1024],
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton(
                        tr(lang, "تأكيد", "Confirm"),
                        callback_data="ai_confirm"),
                     InlineKeyboardButton(
                         tr(lang, "إلغاء", "Cancel"),
                         callback_data="ai_cancel")],
                    [InlineKeyboardButton(
                        "الرجوع", callback_data="ai")]]))
            return
    if plan["action"] == "republish_last":
        await ai_republish_preview(update, context, plan)
        return
    if plan["action"] == "delete_last_channels":
        await ai_delete_channels_preview(update, context, plan)
        return
    if plan["action"] == "compound":
        _lines = [tr(lang, f"طلب مركب من {len(plan['steps'])} "
                     "خطوات، تأكيد واحد:",
                     f"Compound request, {len(plan['steps'])} "
                     "steps, one confirmation:"), ""]
        for _i, _s in enumerate(plan["steps"], 1):
            _line = (
                ai_assistant.summarize_content(
                    _s, lang, user_timezone(uid))
                if _s["action"] in
                ai_assistant.CONTENT_ACTIONS else
                ai_assistant.summarize_growth(
                    _s, lang, user_timezone(uid))
                if _s["action"] in ai_assistant.GROWTH_ACTIONS
                else ai_assistant.summarize_bulk(
                    _s, lang, user_timezone(uid))
                if _s["action"] in ai_assistant.BULK_ACTIONS
                else ai_assistant.summarize(
                    _s, posts, user_timezone(uid), lang)
                if _s["action"] in ai_assistant.ALLOWED_ACTIONS
                else _s["action"])
            if _s["action"] == "delete_last_channels":
                for _t in _s.get("targets") or []:
                    _line += (f"\n   - {_t.get('channel_title')}: "
                              f"{_t.get('caption') or '(بدون وصف)'}"
                              if _t.get("known") else
                              f"\n   - {_t.get('channel_title')}: "
                              "ما أعرف آخر منشور، ما بحذف منها")
            if _s["action"] == "delete_matching":
                _hits = _s.get("target_texts") or []
                _line += (f"\n   حذف {len(_hits)} منشور: "
                          + "؛ ".join(_hits[:10]))
            if _s.get("_gated"):
                _line += tr(
                    lang,
                    "\n   (ذي الخطوة من خطة أعلى، ما بتنفذ "
                    "الحين؛ رقّ خطتك لتنفيذها)",
                    "\n   (needs a higher plan; skipped now)")
            _lines.append(f"{_i}. " + _line)
        summary = "\n".join(_lines)
    elif plan["action"] == "copy_schedule":
        summary = tr(
            lang,
            f"نسخ {plan['count']} منشور مجدول من "
            f"{plan['source_title']} إلى {plan['target_title']} "
            "بنفس الأوقات"
            + (f"، مع إضافة: {plan['caption_suffix']}"
               if plan.get("caption_suffix") else "")
            + (f"، مزاحة {plan['offset_days']} يوم"
               if plan.get("offset_days") else "") + ".",
            f"Copy {plan['count']} scheduled post(s) from "
            f"{plan['source_title']} to {plan['target_title']} "
            "at the same times.")
    elif plan["action"] == "translate_channel":
        lines = [tr(lang,
                    f"ترجمة {len(plan['items'])} منشور إلى قناة "
                    f"{plan.get('channel_title')} بنفس الأوقات:",
                    f"Translate {len(plan['items'])} post(s) into "
                    f"{plan.get('channel_title')} at the same times:"),
                 ""]
        lines += [f"- {it['text'][:140]}" for it in plan["items"]]
        summary = "\n".join(lines)
    elif plan["action"] in ai_assistant.GROWTH_ACTIONS:
        summary = ai_assistant.summarize_growth(
            plan, lang, user_timezone(uid))
    elif plan["action"] in ai_assistant.BULK_ACTIONS:
        summary = ai_assistant.summarize_bulk(
            plan, lang, user_timezone(uid))
    elif plan["action"] in ai_assistant.CONTENT_ACTIONS:
        summary = ai_assistant.summarize_content(
            plan, lang, user_timezone(uid))
    else:
        summary = ai_assistant.summarize(
            plan, posts, user_timezone(uid), lang)
    _cost = core.safe_int(context.user_data.get("ai_last_cost") or 0)
    _cost_line = tr(
        lang,
        f"\n\nتكلفة الطلب: {_cost} طلب ذكي.",
        f"\n\nRequest cost: {_cost} smart request(s).") \
        if _cost else ""
    body = tr(lang,
              "فهمت طلبك كذا:\n\n" + summary + _cost_line +
              "\n\nما نفذت شيئًا بعد. اضغط تأكيد للتنفيذ، أو إلغاء "
              "للتراجع.",
              "Here is what I understood:\n\n" + summary
              + _cost_line +
              "\n\nNothing has run yet. Tap confirm to execute, or "
              "cancel to back out.")
    # Full plan, never a truncated tail: overflow goes in
    # preceding messages so confirm covers exactly what is shown.
    chunks = [body[i:i + 3400] for i in range(0, len(body), 3400)]
    for chunk in chunks[:-1]:
        await send_pace(update.effective_chat.id)
        await context.bot.send_message(update.effective_chat.id,
                                       chunk)
    await render(update, context,
                 styled_text(tr(lang, "تأكيد طلب المساعد",
                                "Confirm assistant request"),
                             chunks[-1], get_user_settings(uid)),
                 reply_markup=InlineKeyboardMarkup([
                     [InlineKeyboardButton(
                         tr(lang, "تأكيد", "Confirm"),
                         callback_data="ai_confirm"),
                      InlineKeyboardButton(
                          tr(lang, "إلغاء", "Cancel"),
                          callback_data="ai_cancel")],
                     [InlineKeyboardButton("الرجوع",
                                           callback_data="ai")],
                 ]))


def own_channels_all(uid: int) -> list[dict]:
    """The user's own channels, paused included (deleting a post
    from a paused channel is still the user's own business)."""
    return [c for c in _tap_list("channels")
            if c.get("added_by") == uid]


def match_channels(channels: list[dict], name: str) -> list[dict]:
    wanted = (name or "").strip().lower()
    if not wanted:
        return channels if len(channels) == 1 else []
    exact = [c for c in channels
             if (c.get("title") or "").strip().lower() == wanted]
    if exact:
        return exact
    contains = [c for c in channels
                if wanted in (c.get("title") or "").lower()
                or (c.get("title") or "").lower() in wanted]
    if contains:
        return contains
    title = smart_words.descriptive_match(
        name, [c.get("title") or "" for c in channels])
    return [c for c in channels
            if (c.get("title") or "") == title] if title else []


def resolve_delete_targets(uid: int, plan: dict):
    """Latest bot-published post per requested own channel.

    Returns [{channel_id, channel_title, post_id, caption,
    published_at, known}], or None when a named channel is not
    exactly one of the user's own. A channel whose last
    bot-published post is unknown (never published by the bot, or
    no message id recorded) is marked known=False: stated in the
    preview and skipped, never guessed."""
    channels = own_channels_all(uid)
    if plan.get("all_channels"):
        chosen = list(channels)
    else:
        chosen, seen = [], set()
        for name in plan.get("channel_names") or []:
            matches = match_channels(channels, name)
            if len(matches) != 1:
                return None
            if matches[0]["id"] not in seen:
                seen.add(matches[0]["id"])
                chosen.append(matches[0])
    if not chosen:
        return None
    published = ai_own_published(uid, limit=200)
    targets = []
    for channel in chosen:
        post = next(
            (x for x in published
             if x.get("channel_doc") == channel["id"]
             and x.get("message_id") and x.get("channel_id")),
            None)
        targets.append({
            "channel_id": channel["id"],
            "channel_title": channel.get("title"),
            "post_id": post["id"] if post else "",
            "caption": ((post.get("caption") or
                         (post.get("content") or {}).get("text")
                         or "")[:160] if post else ""),
            "published_at": (post.get("published_at")
                             if post else ""),
            "known": post is not None,
        })
    return targets


async def ai_delete_channels_preview(update, context, plan):
    uid = update.effective_user.id
    lang = ai_reply_language(uid, context)
    targets = plan.get("targets") or []
    lines = [tr(lang, "معاينة قبل الحذف\n\nآخر منشور نشره البوت "
                      "في كل قناة:",
                "Preview before deleting\n\nThe last post the bot "
                "published in each channel:"), ""]
    for t in targets:
        if t.get("known"):
            when = core.format_dt(t.get("published_at"),
                                  user_timezone(uid)) \
                if t.get("published_at") else ""
            lines.append(
                f"- {t.get('channel_title')}: "
                f"{t.get('caption') or tr(lang, '(بدون وصف)', '(no caption)')}"
                + (f" ({when})" if when else ""))
        else:
            lines.append(tr(
                lang,
                f"- {t.get('channel_title')}: ما أعرف آخر منشور "
                "نشره البوت فيها، فما بحذف منها شيئًا.",
                f"- {t.get('channel_title')}: I do not know the "
                "last post the bot published there, so I will "
                "not delete anything from it."))
    known = [t for t in targets if t.get("known")]
    if not known:
        context.user_data.pop("ai_plan", None)
        await show_ai(update, context, notice="\n".join(lines))
        return
    lines += ["", tr(lang,
                     "ما حذفت شيئًا بعد. أكد للحذف من القنوات "
                     "المذكورة، أو ألغِ.",
                     "Nothing deleted yet. Confirm or cancel.")]
    await render(update, context, "\n".join(lines)[:3500],
                 reply_markup=InlineKeyboardMarkup([
                     [InlineKeyboardButton(
                         tr(lang, "تأكيد الحذف", "Confirm delete"),
                         callback_data="ai_confirm"),
                      InlineKeyboardButton(
                          tr(lang, "إلغاء", "Cancel"),
                          callback_data="ai_cancel")],
                     [InlineKeyboardButton("الرجوع",
                                           callback_data="ai")],
                 ]))


async def ai_delete_channels_execute(update, context, plan):
    uid = update.effective_user.id
    lang = ai_reply_language(uid, context)
    results = []
    for t in plan.get("targets") or []:
        title = t.get("channel_title")
        if not t.get("known"):
            results.append(tr(
                lang,
                f"- {title}: ما حذفت شيئًا، ما أعرف آخر منشور "
                "نشره البوت فيها.",
                f"- {title}: nothing deleted; I do not know "
                "the last post the bot published there."))
            continue
        post = next((x for x in ai_own_published(uid, limit=200)
                     if x["id"] == t.get("post_id")), None)
        channel = next((c for c in own_channels_all(uid)
                        if c["id"] == t.get("channel_id")), None)
        if post is None or channel is None \
                or not post.get("message_id"):
            results.append(tr(
                lang,
                f"- {title}: تغيرت البيانات، فما حذفت شيئًا.",
                f"- {title}: data changed; nothing deleted."))
            continue
        try:
            await context.bot.delete_message(
                post["channel_id"], post["message_id"])
        except TelegramError as exc:
            results.append(tr(
                lang, f"- {title}: ما قدرت أحذف ({exc}).",
                f"- {title}: could not delete ({exc})."))
            continue
        post["deleted_from_channel_at"] = core.iso(
            datetime.now(timezone.utc))
        store.put("posts", post["id"], post)
        results.append(tr(lang, f"- {title}: حذفت المنشور.",
                          f"- {title}: deleted."))
    await show_ai(update, context,
                  notice=tr(lang, "نتيجة الحذف:\n\n",
                            "Delete results:\n\n")
                  + "\n".join(results))


async def ai_republish_preview(update, context, plan):
    """Full preview (media + new caption + channel) before any
    delete/republish; nothing changes until confirm."""
    uid = update.effective_user.id
    lang = ai_reply_language(uid, context)
    source = next((x for x in ai_own_published(uid, limit=50)
                   if x["id"] == plan.get("source_id")), None)
    if source is None:
        await show_ai(update, context, notice=tr(
            lang, "ما لقيت آخر منشور منشور عندك.",
            "No last published post found."))
        return
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton(
            tr(lang, "تأكيد الحذف وإعادة النشر", "Confirm"),
            callback_data="ai_confirm"),
         InlineKeyboardButton(tr(lang, "إلغاء", "Cancel"),
                              callback_data="ai_cancel")],
        [InlineKeyboardButton("الرجوع", callback_data="ai")],
    ])
    body = (
        tr(lang, "معاينة قبل التنفيذ\n\n",
           "Preview before executing\n\n")
        + ai_assistant.summarize_content(plan, lang,
                                        user_timezone(uid))
        + tr(lang, "\n\nالقناة: ", "\n\nChannel: ")
        + f"{source.get('channel_title')}"
        + tr(lang,
             "\n\nما حذفت ولا نشرت شيئًا بعد. أكد أو ألغِ.",
             "\n\nNothing deleted or published yet."))
    content = source.get("content") or {}
    sender_name = {"photo": "send_photo", "video": "send_video",
                   "animation": "send_animation",
                   "audio": "send_audio", "voice": "send_voice",
                   "document": "send_document"}.get(
                       content.get("type"))
    if sender_name and content.get("file_id"):
        sender = getattr(context.bot, sender_name)
        msg = await sender(update.effective_chat.id,
                           content["file_id"],
                           caption=body[:1024],
                           reply_markup=markup)
        _remember_panel(context, msg)
    else:
        await render(update, context, body[:3500],
                     reply_markup=markup)


_ALERT_SETTING = {"published": "notify_success",
                  "failed": "notify_failure",
                  "low": "notify_low",
                  "before_publish": "notify_before_publish"}


async def ai_bulk_execute(update, context, plan):
    """Execute confirmed bulk plans; returns a notice or None
    when it already rendered its own screen."""
    uid = update.effective_user.id
    lang = ai_reply_language(uid, context)
    own = {p["id"]: p for p in ai_own_pending(uid)}
    kind = plan["action"]
    if kind == "set_alert":
        update_user_setting(uid, _ALERT_SETTING[plan["event"]],
                            bool(plan["enabled"]))
        alerts = [a for a in get_user_settings(uid).get(
            "custom_alerts") or []
            if a.get("event") != plan["event"]]
        alerts.append({"event": plan["event"],
                       "enabled": bool(plan["enabled"]),
                       "phrase": plan.get("phrase", "")})
        update_user_setting(uid, "custom_alerts", alerts)
        return ai_assistant.summarize_bulk(plan, lang) + tr(
            lang, " تم.", " Done.")
    if kind == "translate_last":
        channel = next((c for c in ai_own_channels(uid)
                        if c["id"] == plan.get("channel_id")), None)
        if channel is None:
            await show_ai(update, context, notice=tr(
                lang, "ما تعرفت على القناة الثانية من قنواتك.",
                "Could not match that channel of yours."))
            return None
        if await limit_hit(update, context, "posts", adding=1):
            return None
        post = make_post(channel,
                         {"type": "text", "text": plan["text"]},
                         datetime.now(timezone.utc), "",
                         created_by=uid)
        store.put("posts", post["id"], post)
        await publish_due(context.application)
        fresh = store.get("posts", post["id"]) or {}
        return tr(lang,
                  f"ترجمت آخر منشور ونشرته في "
                  f"{channel.get('title')}."
                  if fresh.get("status") == "published" else
                  "ترجمت آخر منشور، والنشر ما اكتمل الحين "
                  f"({fresh.get('status')}). شيّك سجل النشر.",
                  f"Translated and published in "
                  f"{channel.get('title')}."
                  if fresh.get("status") == "published" else
                  "Translated; publishing did not complete yet.")
    targets = [own[pid] for pid in plan.get("post_ids", [])
               if pid in own]
    if kind in ("bulk_reschedule_day", "hashtags_all") and \
            len(targets) != len(plan.get("post_ids", [])):
        await show_ai(update, context, notice=tr(
            lang, "تغيرت منشوراتك، فما نفذت شيئًا.",
            "Your posts changed; nothing was changed."))
        return None
    if kind == "bulk_reschedule_day":
        for post, when in zip(targets, plan["new_times"]):
            post["scheduled_at"] = when
            post["next_retry_at"] = None
        await store.aput_many("posts", targets)
        return ai_assistant.summarize_bulk(
            plan, lang, user_timezone(uid)) + tr(
            lang, " تم.", " Done.")
    if kind == "hashtags_all":
        changed = []
        for item in plan["items"]:
            post = own[item["post_id"]]
            content = post.get("content") or {}
            if content.get("type") == "text":
                text = content.get("text") or ""
                if item["hashtags"] not in text:
                    post["content"] = {
                        **content,
                        "text": (text + "\n\n"
                                 + item["hashtags"])[:3500]}
            else:
                caption = post.get("caption") or ""
                if item["hashtags"] not in caption:
                    post["caption"] = (caption + "\n\n"
                                       + item["hashtags"]
                                       ).strip()[:1024]
            c = post.get("content") or {}
            post["content_hash"] = core.content_hash(
                c.get("type", ""), c.get("file_unique_id", ""),
                c.get("text", ""), post.get("caption", ""))
            changed.append(post)
        await store.aput_many("posts", changed)
        return tr(lang,
                  f"أضفت هاشتاقات إلى {len(changed)} منشور مجدول.",
                  f"Added hashtags to {len(changed)} post(s).")
    if kind == "review_all":
        applied = 0
        touched, to_trash = {}, []
        zone = core.tz(user_timezone(uid))
        for issue in plan.get("issues") or []:
            post = own.get(issue["post_id"])
            if post is None:
                continue
            ikind = issue["kind"]
            if ikind == "duplicate":
                to_trash.append(post); applied += 1
                continue
            content = dict(post.get("content") or {})
            if ikind in ("broken_link", "suspicious_link"):
                url = issue.get("url", "")
                if content.get("text"):
                    content["text"] = content["text"].replace(
                        url, "").strip()
                    post["content"] = content
                if post.get("caption"):
                    post["caption"] = post["caption"].replace(
                        url, "").strip()
            elif ikind == "suspicious_button":
                post["buttons"] = [
                    row for row in (post.get("buttons") or [])
                    if not any(b.get("url") == issue.get("url")
                               for b in row)]
            elif ikind == "past_time":
                when = core.parse_iso(post["scheduled_at"])
                post["scheduled_at"] = core.iso(
                    when + timedelta(days=1))
                post["next_retry_at"] = None
            elif ikind == "time_conflict":
                when = core.parse_iso(post["scheduled_at"])
                post["scheduled_at"] = core.iso(
                    when + timedelta(minutes=30))
                post["next_retry_at"] = None
            elif ikind == "missing_caption":
                post["caption"] = post.get("channel_title") or ""
            else:
                continue
            c = post.get("content") or {}
            post["content_hash"] = core.content_hash(
                c.get("type", ""), c.get("file_unique_id", ""),
                c.get("text", ""), post.get("caption", ""))
            touched[post["id"]] = post
            applied += 1
        if touched:
            await store.aput_many("posts", list(touched.values()))
        if to_trash:
            trash_posts(to_trash, uid)
        return tr(lang,
                  f"طبقت {applied} إصلاح على منشوراتك المجدولة.",
                  f"Applied {applied} fix(es).")
    return tr(lang, "ما نفذت شيئًا.", "Nothing was changed.")


def compare_channels_rows(uid: int) -> list[dict]:
    """Own channels ranked by activity, real stored data only."""
    rows = []
    now = datetime.now(timezone.utc)
    for channel in own_channels_all(uid):
        mine = [x for x in _tap_list("posts")
                if x.get("created_by") == uid
                and (x.get("channel_doc") == channel["id"]
                     or x.get("channel_id")
                     == channel.get("chat_id"))]
        published = [x for x in mine
                     if x.get("status") == "published"]
        def since(days):
            return sum(
                1 for x in published
                if (core.parse_iso(x.get("published_at")
                                   or x.get("scheduled_at"))
                    or now) >= now - timedelta(days=days))
        history = [h.get("subscribers") for h in
                   (channel.get("stats_history") or [])
                   if isinstance(h.get("subscribers"), int)]
        reactions = sum(
            core.safe_int(r.get("total") or 0)
            for r in store.list("reactions")
            if r.get("chat_id") == channel.get("chat_id"))
        rows.append({
            "title": channel.get("title") or "قناة",
            "subscribers": history[-1] if history else None,
            "published_7": since(7), "published_30": since(30),
            "published_total": len(published),
            "pending": sum(1 for x in mine
                           if x.get("status") == "pending"),
            "failed": sum(1 for x in mine
                          if x.get("status") == "failed"),
            "reactions": reactions,
        })
    rows.sort(key=lambda r: (r["published_30"], r["pending"],
                             r["reactions"]), reverse=True)
    return rows


async def show_channel_comparison(update, context):
    uid = update.effective_user.id
    lang = ai_reply_language(uid, context)
    rows = compare_channels_rows(uid)
    if not rows:
        await render(update, context, tr(
            lang, "ما عندك قنوات بعد للمقارنة.",
            "You have no channels to compare yet."),
            reply_markup=back_markup("ai"))
        return
    lines = [tr(lang, "مقارنة قنواتك حسب النشاط", 
                "Your channels compared by activity"), ""]
    for i, r in enumerate(rows, start=1):
        subs = (str(r["subscribers"])
                if r["subscribers"] is not None else tr(
                    lang, "غير مقاس بعد", "not measured yet"))
        if lang == "en":
            lines += [f"{i}. {r['title']}",
                      f"Subscribers | {subs}",
                      f"Published 7d | {r['published_7']}",
                      f"Published 30d | {r['published_30']}",
                      f"Scheduled | {r['pending']}",
                      f"Failed | {r['failed']}",
                      f"Reactions tracked | {r['reactions']}", ""]
        else:
            lines += [f"{i}. {r['title']}",
                      f"المشتركون | {subs}",
                      f"نُشر آخر 7 أيام | {r['published_7']}",
                      f"نُشر آخر 30 يوم | {r['published_30']}",
                      f"المجدول | {r['pending']}",
                      f"الفاشل | {r['failed']}",
                      f"التفاعلات المرصودة | {r['reactions']}", ""]
    lines.append(tr(
        lang,
        f"الأنشط: {rows[0]['title']} (حسب منشورات آخر 30 يوم، "
        "ثم المجدول والتفاعلات). المشاهدات ما يعطيها تلجرام "
        "للبوت، فما هي في المقارنة.",
        f"Most active: {rows[0]['title']} (by last-30-day posts, "
        "then scheduled and reactions). Telegram gives bots no "
        "views, so views are not compared."))
    await render(update, context, "\n".join(lines)[:3500],
                 reply_markup=back_markup(
                     "ai", tr(lang, "الرجوع", "Back")))


async def ai_growth_execute(update, context, plan):
    """Execute a confirmed growth plan, re-verifying ownership."""
    uid = update.effective_user.id
    lang = ai_reply_language(uid, context)
    kind = plan["action"]
    if kind in ("daily_rephrase", "seasonal_pack", "month_plan",
                "welcome_post", "style_caption"):
        if plan.get("channel_id"):
            await ai_schedule_content(update, context,
                                      plan["channel_id"],
                                      plan=plan)
        else:
            await ai_pick_channel(update, context, plan)
        return
    if kind == "compare_channels":
        await show_channel_comparison(update, context)
        return
    if kind == "story_post":
        await render(update, context,
                     ai_assistant.summarize_growth(plan, lang),
                     reply_markup=back_markup(
                         "ai", tr(lang, "الرجوع", "Back")))
        return
    if kind == "low_content_alert":
        update_user_setting(uid, "notify_low",
                            bool(plan["enabled"]))
        if plan["enabled"]:
            update_user_setting(uid, "low_threshold",
                                int(plan["threshold"]))
        await show_ai(update, context, notice=(
            ai_assistant.summarize_growth(plan, lang)
            + tr(lang, " تم.", " Done.")))
        return
    own = {x["id"]: x for x in ai_own_pending(uid)}
    targets = [own[pid] for pid in plan.get("post_ids", [])
               if pid in own]
    if len(targets) != len(plan.get("post_ids", [])):
        await show_ai(update, context, notice=tr(
            lang, "تغيرت منشوراتك، فما نفذت شيئًا.",
            "Your posts changed; nothing was changed."))
        return
    if kind == "delete_matching":
        trash_posts(targets, uid)
        await show_pending(update, context, notice=tr(
            lang,
            f"حذفت {len(targets)} منشور فيه كلمة "
            f"«{plan['keyword']}» (في سلة المحذوفات 7 أيام).",
            f"Deleted {len(targets)} post(s) containing "
            f"«{plan['keyword']}» (7-day trash)."))
        return
    if kind == "shift_week":
        for post, when in zip(targets, plan["new_times"]):
            post["scheduled_at"] = when
            post["next_retry_at"] = None
        await store.aput_many("posts", targets)
        await show_pending(update, context, notice=(
            ai_assistant.summarize_growth(
                plan, lang, user_timezone(uid))
            + tr(lang, " تم.", " Done.")))
        return
    await show_ai(update, context, notice=tr(
        lang, "ما نفذت شيئًا.", "Nothing was changed."))


async def ai_execute(update, context):
    """Run the confirmed plan, re-verifying ownership and state."""
    uid = update.effective_user.id
    lang = ai_reply_language(uid, context)
    plan = context.user_data.pop("ai_plan", None)
    _plan_at = context.user_data.pop("ai_plan_at", None)
    if plan and _plan_at and time.monotonic() - _plan_at > 600:
        await show_ai(update, context, notice=tr(
            lang, "انتهت مهلة تأكيد ذا الطلب، اكتبه من جديد.",
            "That request confirmation expired; write it again."))
        return
    context.user_data.pop("state", None)
    _cost = core.safe_int(context.user_data.pop("ai_plan_cost", 0))
    if plan and _cost:
        _remaining = ai_credits_remaining(uid)
        if _remaining is not None and _cost > _remaining:
            await show_exhausted(update, context, lang)
            context.user_data["ai_execute_failed"] = True
            return
        ai_record_request(
            uid, credits=_cost,
            feature=context.user_data.pop(
                "ai_plan_feature", plan.get("action", "request")),
            count_daily=False)
    if not plan:
        await show_ai(update, context, notice=tr(
            lang, "ما فيه طلب بانتظار التأكيد.",
            "There is no request waiting for confirmation."))
        return
    if plan["action"] == "compound":
        for _step in plan["steps"]:
            if _step.get("_gated"):
                continue
            context.user_data["ai_plan"] = _step
            context.user_data["ai_plan_at"] = time.monotonic()
            context.user_data["ai_plan_cost"] = 0
            await ai_execute(update, context)
        return
    if plan["action"] == "delete_last_channels":
        await ai_delete_channels_execute(update, context, plan)
        return
    if plan["action"] in word_actions.ACTIONS:
        await word_actions.execute(bot_module(), update, context,
                                   plan)
        return
    if plan["action"] in milestone_actions.ACTIONS:
        await milestone_actions.execute(bot_module(), update,
                                        context, plan)
        return
    if plan["action"] in pack5_actions.ACTIONS:
        await pack5_actions.execute(bot_module(), update, context,
                                    plan)
        return
    if plan["action"] in contest_ads_actions.ACTIONS:
        await contest_ads_actions.execute(
            bot_module(), update, context, plan)
        return
    if plan["action"] in ai_assistant.GROWTH_ACTIONS:
        await ai_growth_execute(update, context, plan)
        return
    if plan["action"] in ("bulk_reschedule_day", "hashtags_all",
                          "set_alert", "review_all",
                          "translate_last"):
        notice = await ai_bulk_execute(update, context, plan)
        if notice is not None:
            await show_pending(update, context, notice=notice)
        return
    if plan["action"] == "republish_last":
        source = next((x for x in ai_own_published(uid, limit=50)
                       if x["id"] == plan.get("source_id")), None)
        channel = next((c for c in ai_own_channels(uid)
                        if source and c["id"]
                        == source.get("channel_doc")), None)
        if source is None or channel is None:
            await show_ai(update, context, notice=tr(
                lang, "تغيرت بياناتك، فما نفذت شيئًا.",
                "Your data changed; nothing was changed."))
            return
        if plan.get("delete_original") and source.get("message_id"):
            try:
                await context.bot.delete_message(
                    source["channel_id"], source["message_id"])
            except TelegramError as exc:
                await show_ai(update, context, notice=tr(
                    lang,
                    f"ما قدرت أحذف المنشور من القناة ({exc})، "
                    "فما أعدت نشره عشان ما يتكرر.",
                    f"Could not delete the channel post ({exc}); "
                    "not republished, to avoid a duplicate."))
                return
            source["deleted_from_channel_at"] = core.iso(
                datetime.now(timezone.utc))
            store.put("posts", source["id"], source)
        content = dict(source.get("content") or {})
        if content.get("type") == "text":
            content["text"] = plan["caption"]
            caption = ""
        else:
            caption = plan["caption"][:1024]
        post = make_post(channel, content,
                         datetime.now(timezone.utc), caption,
                         created_by=uid)
        store.put("posts", post["id"], post)
        await publish_due(context.application)
        fresh = store.get("posts", post["id"]) or {}
        if fresh.get("status") == "published":
            notice = tr(
                lang,
                f"حذفت المنشور وأعدت نشره في "
                f"{channel.get('title')} بالوصف الجديد.",
                f"Deleted and republished in "
                f"{channel.get('title')} with the new caption.")
        else:
            notice = tr(
                lang,
                "حذفت المنشور، وإعادة النشر ما اكتملت الحين "
                f"({fresh.get('status')}). شيّك سجل النشر.",
                "Deleted, but republishing did not complete "
                f"({fresh.get('status')}). Check the log.")
        await show_pending(update, context, notice=notice)
        return
    if plan["action"] == "copy_schedule":
        target = next((c for c in ai_own_channels(uid)
                       if c["id"] == plan.get("target_id")), None)
        source_posts = [p for p in ai_own_pending(uid)
                        if p.get("channel_doc") == plan.get("source_id")]
        if target is None or not source_posts:
            await show_ai(update, context, notice=tr(
                lang, "ما فيه منشورات للنسخ أو تغيرت قنواتك.",
                "Nothing to copy or channels changed."))
            return
        if await limit_hit(update, context, "posts",
                           adding=len(source_posts)):
            return
        new_posts = []
        for source in source_posts:
            caption = source.get("caption") or ""
            if plan.get("caption_suffix"):
                caption = (caption + "\n"
                           + plan["caption_suffix"]).strip()[:1024]
            new_posts.append(make_post(
                target, dict(source.get("content") or {}),
                core.parse_iso(source["scheduled_at"]) + timedelta(
                    days=plan.get("offset_days", 0)), caption,
                created_by=uid))
        aput = getattr(store, "aput_many", None)
        if aput is not None:
            await aput("posts", new_posts)
        else:
            store.put_many("posts", new_posts)
        await show_pending(update, context, notice=tr(
            lang, f"نسخت {len(new_posts)} منشور إلى "
                  f"{target.get('title')} بنفس الأوقات.",
            f"Copied {len(new_posts)} post(s) to "
            f"{target.get('title')} at the same times."))
        return
    if plan["action"] == "translate_channel":
        channel = next((c for c in ai_own_channels(uid)
                        if c["id"] == plan.get("channel_id")), None)
        own = {p["id"]: p for p in ai_own_pending(uid)}
        if channel is None or any(it["post_id"] not in own
                                  for it in plan["items"]):
            await show_ai(update, context, notice=tr(
                lang, "تغيرت بياناتك، فما نفذت شيئًا.",
                "Your data changed; nothing was changed."))
            return
        if await limit_hit(update, context, "posts",
                           adding=len(plan["items"])):
            return
        new_posts = []
        for it in plan["items"]:
            source = own[it["post_id"]]
            content = dict(source.get("content") or {})
            if content.get("type") == "text":
                content["text"] = it["text"]
                caption = ""
            else:
                caption = it["text"][:1024]
            new_posts.append(make_post(
                channel, content,
                core.parse_iso(source["scheduled_at"]), caption,
                created_by=uid))
        aput = getattr(store, "aput_many", None)
        if aput is not None:
            await aput("posts", new_posts)
        else:
            store.put_many("posts", new_posts)
        await show_pending(update, context, notice=tr(
            lang, f"ترجمت وجدولت {len(new_posts)} منشور في "
                  f"{channel.get('title')} بنفس الأوقات.",
            f"Translated and scheduled {len(new_posts)} post(s) "
            f"in {channel.get('title')} at the same times."))
        return
    if plan["action"] == "rewrite_post":
        own = {p["id"]: p for p in ai_own_pending(uid)}
        post = own.get((plan.get("post_ids") or [""])[0])
        if post is None:
            await show_ai(update, context, notice=tr(
                lang, "تغيرت منشوراتك، فما نفذت شيئًا.",
                "Your posts changed; nothing was changed."))
            return
        if (post.get("content") or {}).get("type") == "text":
            post["content"] = {**post["content"],
                               "text": plan["text"]}
            post["caption"] = ""
        else:
            post["caption"] = plan["text"][:1024]
        content = post.get("content") or {}
        post["content_hash"] = core.content_hash(
            content.get("type", ""), content.get("file_unique_id", ""),
            content.get("text", ""), post.get("caption", ""))
        store.put("posts", post["id"], post)
        await show_pending(update, context, notice=tr(
            lang, "أعدت صياغة المنشور.", "Post rewritten."))
        return
    if plan["action"] in ("create_post", "create_posts",
                          "recycle_post", "create_series",
                          "shorten_post", "recurring_post"):
        if plan.get("channel_id"):
            await ai_schedule_content(update, context,
                                      plan["channel_id"],
                                      plan=plan)
        else:
            await ai_pick_channel(update, context, plan)
        return
    own = {p["id"]: p for p in ai_own_pending(uid)}
    targets = [own[pid] for pid in plan.get("post_ids", [])
               if pid in own]
    if len(targets) != len(plan.get("post_ids", [])):
        await show_ai(update, context, notice=tr(
            lang,
            "تغيرت منشوراتك من وقت الملخص، فما نفذت شيئًا. "
            "أعد الطلب عشان أتحقق من جديد.",
            "Your posts changed since the summary, so nothing was "
            "changed. Send the request again."))
        return
    kind = plan["action"]
    if kind == "list_pending":
        await show_pending(update, context)
        return
    if kind == "set_caption":
        post = targets[0]
        post["caption"] = plan["caption"]
        content = post.get("content") or {}
        post["content_hash"] = core.content_hash(
            content.get("type", ""), content.get("file_unique_id", ""),
            content.get("text", ""), plan["caption"])
        store.put("posts", post["id"], post)
        notice = tr(lang, "غيّرت وصف المنشور.",
                    "Caption updated.")
    elif kind == "reschedule_post":
        post = targets[0]
        post["scheduled_at"] = plan["new_time"]
        post["next_retry_at"] = None
        store.put("posts", post["id"], post)
        notice = tr(lang,
                    "نقلت المنشور إلى: " + core.format_dt(
                        plan["new_time"], user_timezone(uid)),
                    "Post moved to: " + core.format_dt(
                        plan["new_time"], user_timezone(uid)))
    elif kind == "reschedule_batch":
        for post, when in zip(targets, plan["new_times"]):
            post["scheduled_at"] = when
            post["next_retry_at"] = None
        await store.aput_many("posts", targets)
        notice = tr(lang,
                    f"وزعت {len(targets)} منشور، منشور كل "
                    f"{plan['interval_days']} يوم الساعة "
                    f"{plan['time_of_day']}.",
                    f"Re-spaced {len(targets)} posts, one every "
                    f"{plan['interval_days']} day(s) at "
                    f"{plan['time_of_day']}.")
    elif kind == "delete_posts":
        trash_posts(targets, uid)
        notice = tr(lang, f"حذفت {len(targets)} منشور مجدول.",
                    f"Deleted {len(targets)} scheduled post(s).")
    else:
        notice = tr(lang, "ما نفذت شيئًا.", "Nothing was changed.")
    await show_pending(update, context, notice=notice)



async def ai_pick_channel(update, context, plan):
    """Content plans schedule into one of the user's own channels."""
    uid = update.effective_user.id
    lang = ai_reply_language(uid, context)
    channels = ai_own_channels(uid)
    if not channels:
        await show_ai(update, context, notice=tr(
            lang, "ما عندك قناة مضافة بعد. أضف قناة أولًا من "
                  "«القنوات» ثم أعد الطلب.",
            "You have no channel yet. Add one from Channels first."))
        return
    context.user_data["ai_plan"] = plan
    context.user_data["ai_plan_at"] = time.monotonic()
    rows = [[InlineKeyboardButton(
        core.strip_emojis(c.get("title") or "قناة") or "قناة",
        callback_data=f"ai_ch:{c['id']}")] for c in channels]
    rows.append([InlineKeyboardButton("الرجوع", callback_data="ai")])
    await render(update, context, tr(
        lang, "الطلبات بالكلام\n\nلأي قناة أجدول؟",
        "Requests in words\n\nSchedule into which channel?"),
        reply_markup=InlineKeyboardMarkup(rows))


def _ai_when(day_offset: int, time_of_day: str, tz_name: str):
    hour, minute = core.parse_time_of_day(time_of_day)
    zone = core.tz(tz_name)
    when = (core.now_tz(tz_name) + timedelta(days=day_offset)).replace(
        hour=hour, minute=minute, second=0, microsecond=0)
    if when <= datetime.now(zone):
        when += timedelta(days=1)
    return when


async def ai_schedule_content(update, context, channel_id: str,
                              plan=None):
    uid = update.effective_user.id
    lang = ai_reply_language(uid, context)
    plan = plan or context.user_data.pop("ai_plan", None)
    channel = next((c for c in ai_own_channels(uid)
                    if c["id"] == channel_id), None)
    if not plan or channel is None:
        context.user_data["ai_execute_failed"] = True
        await show_ai(update, context, notice=tr(
            lang, "ما لقيت القناة المقصودة، فما نفذت شيئًا.",
            "Channel not found; nothing was changed."))
        return
    if channel_frozen(channel):
        await show_ai(update, context, notice=tr(
            lang,
            "هذه القناة مجمدة لأنها فوق ما تشمله خطتك "
            "الحالية، فما جدولت فيها. بياناتها محفوظة ولا "
            "تنحذف؛ جدّد أو اشترِ باقة قناة أو اخترها قناة "
            "فعالة من شاشة القنوات الفعالة والمجمدة.",
            "This channel is frozen because it is above what "
            "your current plan includes, so nothing was "
            "scheduled. Its data is kept, never deleted; renew, "
            "buy a channel pack, or make it your active "
            "channel."))
        return
    if plan["action"] in ("create_post", "shorten_post",
                          "welcome_post", "style_caption") \
            and not plan.get("new_time"):
        context.user_data.update({
            "channel": channel,
            "content": {"type": "text", "text": plan["text"]},
            "caption": ""})
        context.user_data.pop("template_body", None)
        await show_when(update, context, back_target="ai")
        return
    if plan["action"] in ("create_post", "shorten_post",
                          "recurring_post", "welcome_post",
                          "style_caption"):
        items = [{"text": plan["text"], "when": core.parse_iso(
            plan["new_time"]),
            "recurrence": plan.get("recurrence")}]
    elif plan["action"] in ("create_posts", "create_series",
                            "daily_rephrase", "seasonal_pack",
                            "month_plan"):
        items = [{"text": it["text"],
                  "when": _ai_when(it["day_offset"], it["time"],
                                   user_timezone(uid))}
                 for it in plan["posts"]]
    elif plan["action"] == "recycle_post":
        items = [{"text": plan["text"],
                  "when": _ai_when(plan["day_offset"], plan["time"],
                                   user_timezone(uid))}]
    else:
        await show_ai(update, context)
        return
    if await limit_hit(update, context, "posts", adding=len(items)):
        return
    posts = [make_post(channel, {"type": "text", "text": it["text"]},
                       it["when"], "",
                       recurrence=it.get("recurrence"),
                       created_by=uid)
             for it in items]
    aput = getattr(store, "aput_many", None)
    if aput is not None:
        await aput("posts", posts)
    else:
        store.put_many("posts", posts)
    await show_pending(update, context, notice=tr(
        lang, f"جدولت {len(posts)} منشور في "
              f"{channel.get('title')}.",
        f"Scheduled {len(posts)} post(s) in "
        f"{channel.get('title')}."))


# ------------------------------------------------- photo publish flow
async def ai_photo_start(update, context):
    uid = update.effective_user.id
    lang = user_language(uid)
    if not await ai_gate(update, context, "photo_publish"):
        return
    if not ai_assistant.api_key():
        await show_ai(update, context)
        return
    context.user_data["state"] = "ai_photo_wait"
    await render(update, context, tr(
        lang,
        "انشر وسائط بوصف من محتواها\n\n"
        "أرسل صورة أو فيديو أو صوتًا أو ملفًا واكتب معه طلبك، "
        "مثل:\n"
        "«انشر ذا الفيديو في قناتي بكرة 8 مساءً واكتب الوصف "
        "المناسب»\n\n"
        "الصورة بطلب واحد، والفيديو والصوت والملف تكلفتها حسب "
        "المدة أو الحجم وأعرضها لك قبل التنفيذ. معاينة كاملة "
        "قبل أي نشر.",
        "Publish media captioned from its content\n\n"
        "Send a photo, video, audio or file with your request, "
        "e.g. \"publish this video in my channel tomorrow 8 pm "
        "with a fitting caption\". A photo costs 1 request; "
        "video, audio and files are weighted by duration or "
        "size and shown before anything runs. Full preview "
        "first."),
        reply_markup=back_markup("ai"))


_MEDIA_MIME = {"photo": "image/jpeg", "video": "video/mp4",
               "animation": "video/mp4",
               "document": "application/pdf"}


async def _download_photo(context, file_id: str,
                          content_type: str = "photo"):
    tg_file = await context.bot.get_file(file_id)
    # Bound memory before downloading: Telegram's own bot download
    # cap is 20 MB, and captioning refuses above 14 MB anyway.
    if int(getattr(tg_file, "file_size", 0) or 0) > \
            media_caption.MAX_INLINE_BYTES:
        raise media_caption.MediaCaptionError("too_big")
    data = await tg_file.download_as_bytearray()
    return (_MEDIA_MIME.get(content_type, "image/jpeg"), bytes(data))


def _ai_match_channel(uid: int, name: str):
    """Own channels matching a spoken name: exact, then contains."""
    channels = ai_own_channels(uid)
    wanted = (name or "").strip().lower()
    if not wanted:
        return channels if len(channels) == 1 else []
    exact = [c for c in channels
             if (c.get("title") or "").strip().lower() == wanted]
    if exact:
        return exact
    return [c for c in channels
            if wanted in (c.get("title") or "").lower()
            or (c.get("title") or "").lower() in wanted]


_MEDIA_ERRORS = {
    "unsupported": (
        "ما أقدر أوصف ذا النوع من الملفات. اللي أقدر عليه: صورة، "
        "فيديو، صوت أو رسالة صوتية، PDF، ملف نصي، أو وورد. "
        "تقدر تجدوله بالأزرار بوصف تكتبه بنفسك. ما خصمت شيئًا.",
        "I cannot caption that file type. I can do photo, video, "
        "audio or voice, PDF, text, or Word. You can still "
        "schedule it with buttons and your own caption. Nothing "
        "was charged."),
    "too_big": (
        "الملف أكبر من سعة الوصف (14 ميجا)، فما أرسلته ولا خصمت "
        "شيئًا. صغّره أو قصّه، أو جدوله بالأزرار بوصفك.",
        "The file is over the captioning cap (14 MB), so I did "
        "not send it and charged nothing. Shrink or trim it, or "
        "schedule it with buttons and your own caption."),
    "too_long_video": (
        "الفيديو أطول من سعة الوصف (10 دقائق)، فما أرسلته ولا "
        "خصمت شيئًا. قصّه أو جدوله بالأزرار بوصفك.",
        "The video is over the captioning cap (10 minutes), so "
        "I did not send it and charged nothing. Trim it, or "
        "schedule it with buttons and your own caption."),
    "too_long_audio": (
        "الصوت أطول من سعة الوصف والتفريغ (10 دقائق)، فما "
        "أرسلته ولا خصمت شيئًا.",
        "The audio is over the captioning cap (10 minutes), so "
        "I did not send it and charged nothing."),
    "too_many_pages": (
        "الملف أكثر من 100 صفحة، فما أرسلته ولا خصمت شيئًا. "
        "قسّمه أو جدوله بالأزرار بوصفك.",
        "The file has over 100 pages, so I did not send it and "
        "charged nothing. Split it, or schedule it with buttons."),
    "encrypted": (
        "الملف مشفر أو محمي بكلمة مرور، فما أقدر أقراه. ما "
        "خصمت شيئًا.",
        "The file is encrypted or password-protected, so I "
        "cannot read it. Nothing was charged."),
    "unreadable": (
        "ما قدرت أقرأ ذا الملف (يمكن تالف أو نوعه غير اللي "
        "يظهر). ما خصمت شيئًا، جرّب ملفًا ثاني أو جدوله "
        "بالأزرار بوصفك.",
        "I could not read that file (corrupt, or not the type "
        "it claims). Nothing was charged; try another file or "
        "schedule it with buttons."),
}

_MEDIA_KIND_NAMES = {
    "photo": ("صورة", "photo"), "video": ("فيديو", "video"),
    "audio": ("صوت", "audio"), "pdf": ("ملف PDF", "PDF file"),
    "text": ("ملف نصي", "text file"),
    "docx": ("ملف وورد", "Word file"),
}


async def _media_refusal(update, context, lang, code):
    ar, en = _MEDIA_ERRORS.get(code, _MEDIA_ERRORS["unreadable"])
    await render(update, context, tr(lang, ar, en),
                 reply_markup=InlineKeyboardMarkup([
                     [InlineKeyboardButton(
                         tr(lang, "جدولة منشور بالأزرار",
                            "Schedule with buttons"),
                         callback_data="schedule")],
                     [InlineKeyboardButton(
                         tr(lang, "الرجوع", "Back"),
                         callback_data="ai")]]))


async def ai_photo_received(update, context, content: dict,
                            request_text: str):
    """Media + written request: photo, video, audio/voice, PDF,
    text or Word file.  Photo keeps the one-request flow; other
    media show their weighted cost first and run only after the
    user confirms it, so nothing is charged unseen."""
    uid = update.effective_user.id
    lang = detect_request_language(request_text or "",
                                   user_language(uid))
    context.user_data["ai_reply_lang"] = lang
    if ai_assistant.is_forbidden_request(request_text):
        await show_ai(update, context, notice=tr(
            lang, "أرفض هذا الطلب. المساعد ينشر في قنواتك أنت فقط.",
            "Refused. The assistant publishes only to your own "
            "channels."))
        return
    if not await ai_gate(update, context, "photo_publish"):
        return
    if not ai_own_channels(uid):
        # No channel of his own: captioning would charge him and
        # dead-end at an empty channel picker (sim 2027-01-01).
        await show_ai(update, context, notice=tr(
            lang,
            "ما عندك قناة مضافة بعد، فما أقدر أنشر الوسائط ولا "
            "أخصم عليك وصفها. أضف قناة أولًا ثم أرسلها.",
            "You have no channel yet, so I cannot publish this "
            "media or charge you for its caption. Add a channel "
            "first, then send it again."))
        return
    try:
        cost, kind = media_caption.estimate_cost(content)
    except media_caption.MediaCaptionError as exc:
        await _media_refusal(update, context, lang, str(exc))
        return
    if kind == "photo":
        await _ai_media_execute(update, context, content,
                                request_text, cost, kind, lang)
        return
    limit = ai_assistant.daily_limit(user_plan(uid),
                                     unlimited=is_unlimited(uid))
    if limit is not None and ai_usage_today(uid) >= limit:
        await show_exhausted(update, context, lang,
                             daily_left=False)
        return
    remaining = ai_credits_remaining(uid)
    if remaining is not None and cost > remaining:
        # Indivisible media caption over balance: same overflow
        # behaviour as other requests — queue it whole, charge
        # nothing, resume on renewal/pack/upgrade.
        _daily, monthly = _reset_labels(uid, lang)
        context.user_data["overflow_pending"] = {
            "kind": "media_caption", "content": content,
            "request_text": request_text, "cost": cost,
            "media_kind": kind, "lang": lang}
        await render(update, context, limit_overflow.overflow_text(
            "requests", cost, remaining, lang, monthly),
            reply_markup=overflow_markup(lang, "overflow_media"))
        return
    context.user_data["ai_media_pending"] = {
        "content": content, "request_text": request_text,
        "cost": cost, "kind": kind, "lang": lang, "uid": uid}
    await _ai_media_cost_screen(update, context)


async def _ai_media_cost_screen(update, context):
    pending = context.user_data.get("ai_media_pending") or {}
    lang = pending.get("lang") or user_language(
        update.effective_user.id)
    kind = pending.get("kind") or "video"
    cost = int(pending.get("cost") or 1)
    content = pending.get("content") or {}
    uid = update.effective_user.id
    remaining = ai_credits_remaining(uid)
    name_ar, name_en = _MEDIA_KIND_NAMES.get(kind, ("وسائط", "media"))
    details = []
    duration = core.safe_int(content.get("duration") or 0)
    if duration:
        details.append(tr(
            lang, f"المدة: {duration // 60}:{duration % 60:02d}",
            f"Duration: {duration // 60}:{duration % 60:02d}"))
    size = core.safe_int(content.get("file_size") or 0)
    if size:
        details.append(tr(
            lang, f"الحجم: {size / 1024 / 1024:.1f} ميجا",
            f"Size: {size / 1024 / 1024:.1f} MB"))
    if content.get("file_name"):
        details.append(tr(lang, "الملف: ", "File: ")
                       + str(content["file_name"])[:80])
    body = tr(
        lang,
        f"وصف {name_ar} من محتواه\n\n"
        + ("\n".join(details) + "\n\n" if details else "")
        + media_caption.cost_explanation(kind, cost, lang) + "\n"
        + (f"رصيدك الحين: {remaining} طلب.\n"
           if remaining is not None else "رصيدك: بدون حد.\n")
        + "\nما أرسلت شيئًا بعد ولا خصمت. إذا أكدت، أقرأ "
          "المحتوى وأكتب الوصف وأعرض معاينة كاملة قبل النشر "
          "أو الجدولة، والخصم عند نجاح الوصف فقط.",
        f"Caption this {name_en} from its content\n\n"
        + ("\n".join(details) + "\n\n" if details else "")
        + media_caption.cost_explanation(kind, cost, lang) + "\n"
        + (f"Your balance now: {remaining} requests.\n"
           if remaining is not None else "Your balance: unlimited.\n")
        + "\nNothing sent or charged yet. On confirm I read the "
          "content, write the caption, and show a full preview "
          "before publishing or scheduling; charging only on a "
          "successful caption.")
    await render(update, context, body,
                 reply_markup=InlineKeyboardMarkup([
                     [InlineKeyboardButton(
                         tr(lang, "تأكيد الوصف", "Confirm caption"),
                         callback_data="ai_media_cost_confirm")],
                     [InlineKeyboardButton(
                         tr(lang, "إلغاء", "Cancel"),
                         callback_data="ai_cancel")],
                     [InlineKeyboardButton(
                         tr(lang, "الرجوع", "Back"),
                         callback_data="ai")]]))


async def ai_media_cost_confirm(update, context):
    # Pop first: a double tap or stale button cannot run or
    # charge twice.
    pending = context.user_data.pop("ai_media_pending", None)
    if not pending or pending.get("uid") != update.effective_user.id:
        await show_ai(update, context)
        return
    await _ai_media_execute(
        update, context, pending["content"],
        pending["request_text"], int(pending["cost"]),
        pending["kind"], pending["lang"])


async def overflow_media_confirm(update, context):
    """Queue an over-balance media caption whole, charge nothing;
    it resumes after renewal/pack/upgrade with the cost screen."""
    uid = update.effective_user.id
    pending = context.user_data.pop("overflow_pending", None)
    if not pending or pending.get("kind") != "media_caption":
        await show_ai(update, context)
        return
    lang = pending.get("lang") or user_language(uid)
    queue_limit_overflow(uid, "media_caption", {
        "content": pending["content"],
        "request_text": pending["request_text"],
        "cost": int(pending["cost"]),
        "media_kind": pending["media_kind"], "lang": lang})
    await render(update, context, tr(
        lang,
        f"حفظت طلب وصف الوسائط في قائمة الانتظار بدون خصم "
        f"(يحتاج {pending['cost']} طلب). عند تجدد رصيدك أو "
        "شراء باقة أو ترقية أنبهك لتستأنفه، وما تحتاج تعيد "
        "إرساله.",
        f"Queued the media caption with no charge (needs "
        f"{pending['cost']} requests). I will prompt you to "
        "resume it when your balance renews or grows; no need "
        "to resend it."),
        reply_markup=main_menu_for(uid))


async def overflow_media_resume(update, context, queue_id: str):
    uid = update.effective_user.id
    doc = store.get("limit_queue", queue_id)
    if not doc or core.safe_int(doc.get("user_id") or 0) != uid \
            or doc.get("kind") != "media_caption":
        await show_ai(update, context)
        return
    payload = doc.get("payload") or {}
    lang = payload.get("lang") or user_language(uid)
    cost = int(payload.get("cost") or 1)
    remaining = ai_credits_remaining(uid)
    if remaining is not None and cost > remaining:
        doc.pop("notified_at", None)
        store.put("limit_queue", queue_id, doc)
        _daily, monthly = _reset_labels(uid, lang)
        await render(update, context, limit_overflow.overflow_text(
            "requests", cost, remaining, lang, monthly),
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    tr(lang, "شراء باقة", "Buy a pack"),
                    callback_data="addons"),
                 InlineKeyboardButton(
                     tr(lang, "الاشتراك والترقية", "Upgrade plan"),
                     callback_data="plans")],
                [InlineKeyboardButton(
                    tr(lang, "الرجوع", "Back"),
                    callback_data="home")]]))
        return
    store.delete("limit_queue", queue_id)
    context.user_data["ai_media_pending"] = {
        "content": payload["content"],
        "request_text": payload["request_text"], "cost": cost,
        "kind": payload.get("media_kind") or "video",
        "lang": lang, "uid": uid}
    await _ai_media_cost_screen(update, context)


async def _ai_media_execute(update, context, content, request_text,
                            cost, kind, lang):
    uid = update.effective_user.id
    limit = ai_assistant.daily_limit(user_plan(uid),
                                     unlimited=is_unlimited(uid))
    if limit is not None and ai_usage_today(uid) >= limit:
        await show_exhausted(update, context, lang,
                             daily_left=False)
        return
    remaining = ai_credits_remaining(uid)
    if remaining is not None and cost > remaining:
        await show_exhausted(update, context, lang)
        return
    channels = ai_own_channels(uid)
    if not channels:
        await show_ai(update, context, notice=tr(
            lang,
            "ما عندك قناة مضافة بعد، فما خصمت شيئًا. أضف قناة "
            "أولًا ثم أرسل الوسائط من جديد.",
            "You have no channel yet, so nothing was charged. "
            "Add a channel first, then send the media again."))
        return
    # Atomic reservation of the full weighted cost: parallel
    # requests cannot both pass the same balance check.
    if not await _reserve("ai", uid, cost,
                          lambda: ai_credits_remaining(uid)):
        await show_exhausted(update, context, lang)
        return
    try:
        _mime, data = await _download_photo(
            context, content["file_id"],
            content.get("type", "photo"))
        data = bytes(data)
        # Real bytes, not declared size: caps and magic checks
        # run before any Gemini call.
        validated = media_caption.validate_bytes(content, data)
        real_cost = media_caption.actual_cost(content, validated)
        if real_cost > cost:
            # Pages/text made it pricier than approved: re-ask
            # with the true cost, charge nothing yet.
            _release("ai", uid, cost)
            context.user_data["ai_media_pending"] = {
                "content": content, "request_text": request_text,
                "cost": real_cost, "kind": kind, "lang": lang,
                "uid": uid}
            await _ai_media_cost_screen(update, context)
            return
        result = await asyncio.to_thread(
            ai_assistant.call_gemini_photo_publish, validated,
            request_text, [c.get("title") or "" for c in channels],
            user_timezone(uid), core.now_tz(user_timezone(uid)))
    except media_caption.MediaCaptionError as exc:
        _release("ai", uid, cost)
        await _media_refusal(update, context, lang, str(exc))
        return
    except Exception:
        _release("ai", uid, cost)
        ai_record_attempt(uid, "media_caption", "failed")
        await show_ai(update, context, notice=tr(
            lang, "ما قدرت أقرأ الوسائط أو المساعد ما رد. ما "
                  "خصمت شيئًا، جرّب مرة ثانية.",
            "Could not read the media or the assistant did not "
            "respond. Nothing was charged; try again."))
        return
    _release("ai", uid, cost)
    if result.get("clarify"):
        # Clarifying: no credit, but counts toward the daily cap.
        ai_record_request(uid, credits=0, feature="clarify")
        result["clarify"] = ai_assistant.scrub_secrets(
            result["clarify"])
        context.user_data.update({"state": "ai_photo_text",
                                  "ai_photo_content": content})
        await render(update, context, tr(
            lang, "الطلبات بالكلام\n\n" + result["clarify"]
            + "\n\nاكتب التوضيح في رسالة، والوسائط محفوظة عندي.",
            "Requests in words\n\n" + result["clarify"]
            + "\n\nWrite the clarification; I kept the media."),
            reply_markup=back_markup("ai"))
        return
    raw_targets = result.get("targets") or [{
        "channel_name": result.get("channel_name") or "",
        "caption": result.get("caption") or ""}]
    plan = {"content": content, "caption": result["caption"],
            "new_time": result["new_time"],
            "immediate": result["immediate"],
            "recurrence": result.get("recurrence"),
            "media_cost": cost, "media_kind": kind,
            "transcript": result.get("transcript") or ""}
    targets, unresolved, seen_ids = [], [], set()
    for item in raw_targets:
        matches = _ai_match_channel(
            uid, item.get("channel_name") or "")
        if len(matches) != 1:
            unresolved.append(item.get("channel_name") or "")
            continue
        if matches[0]["id"] in seen_ids:
            continue
        seen_ids.add(matches[0]["id"])
        targets.append({"channel_id": matches[0]["id"],
                        "caption": ai_assistant.scrub_secrets(
                            (item.get("caption") or "")
                            .strip())[:1024],
                        "delay_hours": float(
                            item.get("delay_hours") or 0)})
    if unresolved and len(raw_targets) == 1:
        # Single unnamed/unknown channel: picker buttons, as before.
        # Caption already written, so the cost is charged here.
        ai_record_request(uid, credits=cost,
                          feature=f"media_caption_{kind}")
        context.user_data["ai_photo_plan"] = plan
        rows = [[InlineKeyboardButton(
            core.strip_emojis(c.get("title") or "قناة") or "قناة",
            callback_data=f"ai_photo_ch:{c['id']}")]
            for c in channels]
        rows.append([InlineKeyboardButton("إلغاء",
                                          callback_data="ai_cancel")])
        rows.append([InlineKeyboardButton("الرجوع",
                                          callback_data="ai")])
        await render(update, context, tr(
            lang,
            "ما تعرفت على القناة بالاسم، أو الاسم يطابق أكثر من "
            "قناة من قنواتك. اختر القناة بزر:",
            "I could not match that channel name to exactly one of "
            "your channels. Pick it:"),
            reply_markup=InlineKeyboardMarkup(rows))
        return
    if unresolved or not targets:
        # Several channels but one is not exactly one of the
        # user's own: clarify by name, publish nothing, no credit.
        ai_record_request(uid, credits=0, feature="clarify")
        names = "، ".join(n for n in unresolved if n) or "؟"
        context.user_data.update({"state": "ai_photo_text",
                                  "ai_photo_content": content})
        await render(update, context, tr(
            lang,
            f"ما تعرفت على ذي القناة من قنواتك: {names}. اكتب "
            "أسماء قنواتك بالضبط، والوسائط محفوظة عندي. ما نشرت "
            "شيئًا.",
            f"I could not match this channel of yours: {names}. "
            "Write your channel names exactly; nothing was "
            "published."),
            reply_markup=back_markup("ai"))
        return
    ai_record_request(uid, credits=cost,
                      feature=f"media_caption_{kind}")
    plan["targets"] = targets
    plan["channel_id"] = targets[0]["channel_id"]
    plan["caption"] = targets[0]["caption"]
    context.user_data["ai_photo_plan"] = plan
    await ai_photo_preview(update, context)


def _ai_photo_targets(uid: int, plan: dict):
    """[(channel, caption)] re-verified against own channels."""
    own = {c["id"]: c for c in ai_own_channels(uid)}
    raw = plan.get("targets") or (
        [{"channel_id": plan.get("channel_id"),
          "caption": plan.get("caption") or ""}]
        if plan.get("channel_id") else [])
    resolved = []
    for item in raw:
        channel = own.get(item.get("channel_id"))
        if channel is None:
            return None
        resolved.append((channel, item.get("caption") or "",
                         float(item.get("delay_hours") or 0)))
    return resolved or None


async def ai_photo_preview(update, context):
    uid = update.effective_user.id
    lang = ai_reply_language(uid, context)
    plan = context.user_data.get("ai_photo_plan") or {}
    targets = _ai_photo_targets(uid, plan) if plan else None
    if not plan or not targets:
        await show_ai(update, context)
        return
    when_text = tr(lang, "فورًا بعد التأكيد", "immediately") \
        if plan.get("immediate") else core.format_dt(
            plan.get("new_time"), user_timezone(uid))
    if len(targets) == 1:
        channel, caption_text = targets[0][:2]
        body = (tr(lang, "معاينة قبل النشر\n\nالوصف:\n",
                   "Preview before publishing\n\nCaption:\n")
                + f"{caption_text}\n\n"
                + tr(lang, "القناة: ", "Channel: ")
                + f"{channel.get('title')}\n"
                + tr(lang, "الوقت: ", "Time: ") + when_text
                + tr(lang,
                     "\n\nما نُشر شيء بعد. أكد أو عدّل الوصف.",
                     "\n\nNothing published yet. Confirm or "
                     "edit."))
    else:
        lines = [tr(lang,
                    f"معاينة قبل النشر في {len(targets)} قنوات",
                    f"Preview before publishing to "
                    f"{len(targets)} channels"), ""]
        for channel, caption_text, delay in targets:
            lines.append(f"{channel.get('title')}:")
            lines.append(caption_text)
            if delay:
                lines.append(tr(lang,
                                f"(بعد {delay:g} ساعة من الأولى)",
                                f"({delay:g}h after the first)"))
            lines.append("")
        lines.append(tr(lang, "الوقت: ", "Time: ") + when_text)
        lines.append(tr(lang,
                        "\nما نُشر شيء بعد. أكد مرة وحدة للنشر "
                        "في الكل، أو عدّل وصف أي قناة.",
                        "\nNothing published yet. One confirm "
                        "publishes to all."))
        body = "\n".join(lines)
    if plan.get("recurrence"):
        body += tr(lang, "\n\nوتتكرر أسبوعيًا في نفس اليوم "
                         "والساعة.",
                   "\n\nRepeats weekly on the same day/time.")
    if plan.get("media_cost"):
        body += tr(
            lang,
            f"\n\nتكلفة الوصف: {plan['media_cost']} طلب ذكي "
            "(انخصمت عند نجاح الوصف، والنشر أو الجدولة بدون "
            "تكلفة إضافية).",
            f"\n\nCaption cost: {plan['media_cost']} smart "
            "request(s), charged when the caption succeeded; "
            "publishing or scheduling adds no cost.")
    if plan.get("transcript"):
        body += tr(lang, "\n\nتفريغ الصوت:\n",
                   "\n\nTranscript:\n") + plan["transcript"][:1500]
    rows = [[InlineKeyboardButton(
        tr(lang, "تأكيد النشر", "Confirm"),
        callback_data="ai_photo_confirm")]]
    if len(targets) == 1:
        rows[0].append(InlineKeyboardButton(
            tr(lang, "تعديل الوصف", "Edit caption"),
            callback_data="ai_photo_edit"))
    else:
        for i, (channel, _c, _d) in enumerate(targets):
            rows.append([InlineKeyboardButton(
                (tr(lang, "تعديل وصف ", "Edit caption for ")
                 + (core.strip_emojis(channel.get("title") or "")
                    or tr(lang, "قناة", "channel")))[:60],
                callback_data=f"ai_photo_edit:{i}")])
    rows.append([InlineKeyboardButton(tr(lang, "إلغاء", "Cancel"),
                                      callback_data="ai_cancel")])
    rows.append([InlineKeyboardButton("الرجوع",
                                      callback_data="ai")])
    markup = InlineKeyboardMarkup(rows)
    sender_name = {"photo": "send_photo", "video": "send_video",
                   "animation": "send_animation",
                   "audio": "send_audio", "voice": "send_voice",
                   "document": "send_document"}.get(
                       plan["content"].get("type", "photo"),
                       "send_photo")
    sender = getattr(context.bot, sender_name,
                     context.bot.send_photo)
    if len(body) <= 1024:
        msg = await sender(
            update.effective_chat.id, plan["content"]["file_id"],
            caption=body, reply_markup=markup)
        _remember_panel(context, msg)
    else:
        # Photo first, then one preview panel listing every
        # channel and caption in full (photo captions cap at
        # 1024 chars, which several channels exceed).
        await sender(update.effective_chat.id,
                     plan["content"]["file_id"])
        msg = await context.bot.send_message(
            update.effective_chat.id, body[:3500],
            reply_markup=markup)
        _remember_panel(context, msg)


async def ai_photo_confirm(update, context):
    uid = update.effective_user.id
    lang = ai_reply_language(uid, context)
    plan = context.user_data.pop("ai_photo_plan", None)
    context.user_data.pop("state", None)
    targets = _ai_photo_targets(uid, plan) if plan else None
    if not plan or not targets:
        await show_ai(update, context)
        return
    if await limit_hit(update, context, "posts",
                       adding=len(targets)):
        return
    when = datetime.now(timezone.utc) if plan.get("immediate") \
        else core.parse_iso(plan["new_time"])
    posts = []
    for channel, caption_text, delay in targets:
        post = make_post(channel, plan["content"],
                         when + timedelta(hours=delay),
                         caption_text,
                         recurrence=plan.get("recurrence"),
                         created_by=uid)
        store.put("posts", post["id"], post)
        posts.append((channel, post))
    if plan.get("immediate"):
        # One pass: a channel that fails stays pending for retry,
        # a published one is never republished by this confirm.
        await publish_due(context.application)
        lines = [tr(lang, "نتيجة النشر:", "Publish results:"), ""]
        for channel, post in posts:
            fresh = store.get("posts", post["id"]) or {}
            if fresh.get("status") == "published":
                lines.append(tr(
                    lang, f"- {channel.get('title')}: نُشرت.",
                    f"- {channel.get('title')}: published."))
            elif fresh.get("status") == "pending":
                lines.append(tr(
                    lang,
                    f"- {channel.get('title')}: ما اكتمل النشر "
                    "الحين، وبيعاد تلقائيًا. شيّك سجل النشر.",
                    f"- {channel.get('title')}: not published "
                    "yet; it will retry automatically."))
            else:
                lines.append(tr(
                    lang,
                    f"- {channel.get('title')}: ما نُشرت "
                    f"({fresh.get('status')}). شيّك سجل النشر.",
                    f"- {channel.get('title')}: not published "
                    f"({fresh.get('status')}). Check the log."))
        notice = "\n".join(lines)
    else:
        when_text = core.format_dt(when, user_timezone(uid))
        lines = [tr(lang, f"جدولت الصورة {when_text} في:",
                    f"Scheduled for {when_text} in:"), ""]
        lines += [f"- {channel.get('title')}"
                  for channel, _p in posts]
        notice = "\n".join(lines)
    await show_pending(update, context, notice=notice)

# ---------------------------------------------- batch captions flow
async def ai_captions_start(update, context):
    uid = update.effective_user.id
    lang = user_language(uid)
    if not await ai_gate(update, context, "batch_captions"):
        return
    if not ai_assistant.api_key():
        await show_ai(update, context)
        return
    channels = ai_own_channels(uid)
    if not channels:
        await show_ai(update, context, notice=tr(
            lang, "ما عندك قناة مضافة بعد. أضف قناة أولًا.",
            "You have no channel yet. Add one first."))
        return
    rows = [[InlineKeyboardButton(
        core.strip_emojis(c.get("title") or "قناة") or "قناة",
        callback_data=f"ai_cap_ch:{c['id']}")] for c in channels]
    rows.append([InlineKeyboardButton("الرجوع", callback_data="ai")])
    await render(update, context, tr(
        lang, "أوصاف دفعة صور\n\nلأي قناة الدفعة؟",
        "Batch photo captions\n\nWhich channel is the batch for?"),
        reply_markup=InlineKeyboardMarkup(rows))


async def ai_captions_collect(update, context, channel_id: str):
    uid = update.effective_user.id
    lang = user_language(uid)
    channel = next((c for c in ai_own_channels(uid)
                    if c["id"] == channel_id), None)
    if channel is None:
        await show_ai(update, context)
        return
    context.user_data.update({"state": "ai_cap_collect",
                              "ai_cap_channel": channel,
                              "ai_cap_items": []})
    await render(update, context, tr(
        lang,
        f"أوصاف دفعة صور لقناة {channel.get('title')}\n\n"
        "أرسل الصور وحدة ورا الثانية، وأكتب وصفًا مختلفًا يناسب "
        "كل صورة. كل صورة تخصم 1 من رصيدك الشهري. بعد ما تخلص "
        "اضغط «تم، اكتب الأوصاف».",
        f"Batch captions for {channel.get('title')}\n\nSend the "
        "photos one by one; each gets its own fitting caption and "
        "costs 1 monthly credit. Then tap Done."),
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("تم، اكتب الأوصاف",
                                  callback_data="ai_cap_done")],
            [InlineKeyboardButton("الرجوع", callback_data="ai")]]))


async def ai_captions_generate(update, context):
    uid = update.effective_user.id
    lang = user_language(uid)
    items = context.user_data.get("ai_cap_items") or []
    if not items:
        await show_ai(update, context, notice=tr(
            lang, "ما أرسلت صورًا بعد.", "No photos sent yet."))
        return
    remaining = ai_credits_remaining(uid)
    if remaining is not None and len(items) > remaining:
        # e.g. captions for 15 photos, balance 10: choice screen,
        # no silent partial run and no charge for the waiting part.
        if remaining < 1:
            await show_exhausted(update, context, lang)
            return
        _daily, monthly = _reset_labels(uid, lang)
        context.user_data["overflow_pending"] = {
            "kind": "captions",
            "items": [dict(i) for i in items], "lang": lang}
        await render(update, context, limit_overflow.overflow_text(
            "captions", len(items), remaining, lang, monthly),
            reply_markup=overflow_markup(lang, "overflow_captions"))
        return
    if not await _reserve("ai", uid, len(items),
                          ai_credits_remaining(uid)):
        await ai_captions_generate(update, context)
        return
    try:
        images = [await _download_photo(context, it["file_id"])
                  for it in items]
        captions = await asyncio.to_thread(
            ai_assistant.call_gemini_captions, images, lang)
    except Exception:
        _release("ai", uid, len(items))
        ai_record_attempt(uid, "batch_captions", "failed")
        await show_ai(update, context, notice=tr(
            lang, "المساعد ما رد أو ما قدرت أقرأ صورة. ما خصمت "
                  "شيئًا، جرّب مرة ثانية.",
            "The assistant did not respond. Nothing was charged."))
        return
    ai_record_request(uid, credits=len(items), feature="batch_captions")
    _release("ai", uid, len(items))
    for item, caption in zip(items, captions):
        item["caption"] = caption
    context.user_data.pop("state", None)
    await ai_captions_review(update, context)


async def overflow_captions_confirm(update, context):
    """Caption what the balance allows now; queue the rest.
    Charges only the captioned photos."""
    uid = update.effective_user.id
    lang = user_language(uid)
    pending = context.user_data.pop("overflow_pending", None)
    if not pending or pending.get("kind") != "captions":
        await show_ai(update, context)
        return
    items = pending["items"]
    remaining = ai_credits_remaining(uid)
    now_count, waiting = limit_overflow.split_amount(
        len(items), len(items) if remaining is None else remaining)
    if waiting:
        queue_limit_overflow(uid, "captions", {
            "items": items[now_count:], "lang": lang})
    if not now_count:
        await show_exhausted(update, context, lang)
        return
    if not await _reserve("ai", uid, now_count,
                          ai_credits_remaining(uid)):
        queue_limit_overflow(uid, "captions", {
            "items": items[:now_count], "lang": lang})
        await show_exhausted(update, context, lang)
        return
    try:
        images = [await _download_photo(context, it["file_id"])
                  for it in items[:now_count]]
        captions = await asyncio.to_thread(
            ai_assistant.call_gemini_captions, images, lang)
    except Exception:
        _release("ai", uid, now_count)
        ai_record_attempt(uid, "batch_captions", "failed")
        # Nothing charged; the whole batch stays queued.
        queue_limit_overflow(uid, "captions", {
            "items": items[:now_count], "lang": lang})
        await show_ai(update, context, notice=tr(
            lang,
            "المساعد ما رد، ما خصمت شيئًا وحفظت الصور في قائمة "
            "الانتظار.",
            "The assistant did not respond; nothing charged and "
            "the photos are queued."))
        return
    ai_record_request(uid, credits=now_count,
                      feature="batch_captions")
    _release("ai", uid, now_count)
    done = [dict(it, caption=cap)
            for it, cap in zip(items[:now_count], captions)]
    context.user_data["ai_cap_items"] = done
    await ai_captions_review(update, context, notice=tr(
        lang,
        f"كتبت أوصاف {now_count} صورة وخصمت {now_count} فقط، "
        f"و{waiting} صورة في قائمة الانتظار تنكتب أوصافها عند "
        "تجدد الرصيد أو شراء باقة أو ترقية.",
        f"Captioned {now_count} photos and charged {now_count} "
        f"only; {waiting} are queued for balance renewal, a "
        "pack, or an upgrade."))


async def ai_captions_review(update, context, notice: str = ""):
    uid = update.effective_user.id
    lang = user_language(uid)
    items = context.user_data.get("ai_cap_items") or []
    lines = [tr(lang, "مراجعة أوصاف الدفعة", "Review batch captions"),
             ""]
    if notice:
        lines += [notice, ""]
    for i, item in enumerate(items, start=1):
        lines.append(f"{i}. {item.get('caption') or ''}")
    lines += ["", tr(lang,
                     "اضغط رقم أي وصف لتعديله، أو أكد للانتقال "
                     "لاختيار مواعيد الجدولة.",
                     "Tap a number to edit that caption, or confirm "
                     "to choose schedule times.")]
    number_rows = []
    row = []
    for i in range(1, len(items) + 1):
        row.append(InlineKeyboardButton(
            str(i), callback_data=f"ai_cap_edit:{i}"))
        if len(row) == 5:
            number_rows.append(row)
            row = []
    if row:
        number_rows.append(row)
    rows = number_rows + [
        [InlineKeyboardButton(
            tr(lang, "تأكيد وجدولة", "Confirm and schedule"),
            callback_data="ai_cap_confirm"),
         InlineKeyboardButton(tr(lang, "إلغاء", "Cancel"),
                              callback_data="ai_cancel")],
        [InlineKeyboardButton("الرجوع", callback_data="ai")]]
    await render(update, context, "\n".join(lines)[:3500],
                 reply_markup=InlineKeyboardMarkup(rows))


async def ai_captions_confirm(update, context):
    items = context.user_data.pop("ai_cap_items", [])
    channel = context.user_data.pop("ai_cap_channel", None)
    if not items or channel is None:
        await show_ai(update, context)
        return
    context.user_data.update({"channel": channel,
                              "batch_items": items})
    context.user_data.pop("batch_template", None)
    context.user_data.pop("batch_template_id", None)
    context.user_data.pop("batch_template_name", None)
    await batch_ask_config(update, context)


# ------------------------------------------------- trash (7 days)
def trash_posts(posts: list[dict], user_id: int) -> int:
    now = datetime.now(timezone.utc)
    for post in posts:
        _ch = store.get("channels", post.get("channel_doc", ""))
        if _ch:
            jabal_actions.log_staff(
                bot_module(), _ch, user_id, "حذف مجدول",
                f"حذف منشور مجدول من {post.get('channel_title')}")
        store.put("trash", post["id"], {
            **post, "trashed_by": user_id,
            "deleted_at": core.iso(now),
            "purge_at": core.iso(now + timedelta(days=7))})
        store.delete("posts", post["id"])
    return len(posts)


def own_trash(user_id: int) -> list[dict]:
    items = [t for t in _tap_list("trash")
             if t.get("trashed_by") == user_id]
    items.sort(key=lambda t: t.get("deleted_at") or "", reverse=True)
    return items


def purge_expired_trash() -> int:
    now = datetime.now(timezone.utc)
    # No/invalid purge_at (legacy or restored item) keeps the item:
    # missing date must never delete recoverable work (sim 12:58).
    expired = [t for t in store.list("trash")
               if core.parse_iso(t.get("purge_at")) is not None
               and core.parse_iso(t.get("purge_at")) <= now]
    for item in expired:
        store.delete("trash", item["id"])
    return len(expired)


async def show_trash(update, context, notice: str = ""):
    uid = update.effective_user.id
    lang = user_language(uid)
    items = own_trash(uid)
    lines = [tr(lang, "سلة المحذوفات", "Trash"), ""]
    if notice:
        lines += [notice, ""]
    if not items:
        lines.append(tr(lang, "السلة فارغة. المنشورات المحذوفة تبقى "
                              "هنا 7 أيام للاسترجاع.",
                        "Empty. Deleted posts stay here 7 days."))
    rows = []
    for item in items[:15]:
        kind = (item.get("content") or {}).get("type", "text")
        label = core.strip_emojis(
            f"{core.format_dt(item.get('scheduled_at'), user_timezone(uid))}"
            f" • {item.get('channel_title')} • {kind}")
        lines.append(f"- {label}")
        rows.append([InlineKeyboardButton(
            tr(lang, "استرجاع: ", "Restore: ") + label[:40],
            callback_data=f"trash_restore:{item['id']}")])
    rows.append([InlineKeyboardButton(
        "الرجوع", callback_data="pending")])
    await render(update, context, "\n".join(lines)[:3500],
                 reply_markup=InlineKeyboardMarkup(rows))


async def restore_trash(update, context, post_id: str):
    uid = update.effective_user.id
    lang = user_language(uid)
    item = store.get("trash", post_id)
    if not item or item.get("trashed_by") != uid:
        await show_trash(update, context)
        return
    if await limit_hit(update, context, "posts"):
        return
    post = {k: v for k, v in item.items()
            if k not in ("trashed_by", "deleted_at", "purge_at")}
    post["status"] = "pending"
    if (core.parse_iso(post.get("scheduled_at"))
            or datetime.now(timezone.utc)) <= datetime.now(timezone.utc):
        post["scheduled_at"] = core.iso(
            default_when(uid))
    store.put("posts", post["id"], post)
    store.delete("trash", post_id)
    await show_pending(update, context, notice=tr(
        lang, "استرجعت المنشور إلى المجدولة.",
        "Post restored to scheduled."))


# ------------------------------------------- pre-publish alert
async def pre_publish_alerts(app):
    """Optional alert 1 hour before a post, with postpone/cancel."""
    now = datetime.now(timezone.utc)
    for post in store.list("posts"):
        if post.get("status") != "pending" \
                or post.get("pre_alert_sent"):
            continue
        when = core.parse_iso(post.get("scheduled_at"))
        if not when or not (timedelta(minutes=50)
                            <= when - now
                            <= timedelta(minutes=70)):
            continue
        uid = post.get("created_by")
        if not uid or not get_user_settings(int(uid)).get(
                "notify_before_publish"):
            continue
        if user_plan(int(uid)) == "free" \
                and not is_unlimited(int(uid)):
            continue  # pre-publish alert is Basic and above
        post["pre_alert_sent"] = True
        store.put("posts", post["id"], post)
        try:
            await app.bot.send_message(
                int(uid),
                f"تنبيه قبل النشر\n\nمنشورك في "
                f"{post.get('channel_title')} بينشر بعد ساعة "
                f"({core.format_dt(when, user_timezone(int(uid)))}).",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton(
                        "تأجيل ساعة",
                        callback_data=f"pre_postpone:{post['id']}"),
                    InlineKeyboardButton(
                        "إلغاء المنشور",
                        callback_data=f"pre_cancel:{post['id']}")]]))
        except TelegramError:
            pass


# --------------------------------- flexible statistics by words
# Khaled 2027-01-01 «سويها كلها»: manual views (channel / last post
# / named post), correct or delete a record with preview, compare
# two weeks, low-views alert, visible sections, brief/full/one
# section, export, other manual numbers, a goal, weekly reminder.
# Telegram never gives views to bots: manual numbers are the user's
# own records and are labelled as such everywhere they appear.
def _stats_allowed(uid: int) -> bool:
    return user_plan(uid) in ("pro", "teams", "agency") or is_unlimited(uid)


def _views_log(ch: dict) -> list:
    return [v for v in (ch.get("views_log") or [])
            if isinstance(v, dict)
            and isinstance(v.get("value"), int)]


def _manual_log(ch: dict) -> list:
    return [v for v in (ch.get("manual_metrics") or [])
            if isinstance(v, dict)
            and isinstance(v.get("value"), int) and v.get("name")]


def _record_views(ch: dict, kind: str, label: str, value: int):
    log = _views_log(ch)
    log.append({"at": core.iso(datetime.now(timezone.utc)),
                "kind": kind, "label": label or "",
                "value": int(value)})
    ch["views_log"] = log[-120:]
    store.put("channels", ch["id"], ch)
    return ch["views_log"][-1]


def _record_manual(ch: dict, name: str, value: int):
    log = _manual_log(ch)
    log.append({"at": core.iso(datetime.now(timezone.utc)),
                "name": name, "value": int(value)})
    ch["manual_metrics"] = log[-120:]
    store.put("channels", ch["id"], ch)
    return ch["manual_metrics"][-1]


async def _pick_stats_channel(update, context, text, pending, lang):
    """Channel for a spoken stats request: named one, the only one,
    or picker buttons (pending action kept in user_data)."""
    uid = update.effective_user.id
    mine = channels_for(uid)
    if not mine:
        await render(update, context, tr(
            lang,
            "ما عندك قنوات بعد. أضف قناة من «القنوات» أولًا.",
            "You have no channels yet. Add one from Channels "
            "first."),
            reply_markup=back_markup("home", tr(lang, "الرجوع",
                                                "Back")))
        return None
    low = (text or "").lower()
    named = [c for c in mine
             if (c.get("title") or "").strip()
             and (c.get("title") or "").strip().lower() in low]
    if len(named) == 1:
        return named[0]
    if len(mine) == 1:
        return mine[0]
    context.user_data["stats_pending"] = pending
    rows = [[InlineKeyboardButton(
        core.strip_emojis(c.get("title") or "قناة") or "قناة",
        callback_data=f"ch_stats_act:{c['id']}")] for c in mine]
    rows.append([InlineKeyboardButton(
        tr(lang, "الرجوع", "Back"), callback_data="home")])
    await render(update, context, tr(
        lang, "لأي قناة؟ اختر بزر:",
        "For which channel? Pick one:"),
        reply_markup=InlineKeyboardMarkup(rows))
    return None


def _stats_back_markup(lang, ch_id):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            tr(lang, "الإحصائيات", "Statistics"),
            callback_data=f"ch_stats:{ch_id}"),
         InlineKeyboardButton(
             tr(lang, "سجل المشاهدات", "Record views"),
             callback_data=f"ch_views:{ch_id}")],
        [InlineKeyboardButton(tr(lang, "الرجوع", "Back"),
                              callback_data=f"ch:{ch_id}")]])


async def _apply_stats_pending(update, context, ch, pending, lang):
    """Execute one spoken stats action on a chosen channel."""
    uid = update.effective_user.id
    kind = pending.get("type")
    title = ch.get("title") or ""
    if kind == "views":
        _record_views(ch, pending["kind"], pending.get("label", ""),
                      pending["value"])
        what = {"channel": tr(lang, "مشاهدات القناة",
                              "Channel views"),
                "post": tr(lang, "مشاهدات آخر منشور",
                           "Last post views")}.get(
                    pending["kind"],
                    tr(lang, f"مشاهدات منشور {pending.get('label')}",
                       f"Views of post {pending.get('label')}"))
        notice = tr(
            lang,
            f"سجلت {what}: {pending['value']:,} لقناة {title} "
            "بتاريخ اليوم (رقم يدوي منك).",
            f"Recorded {what}: {pending['value']:,} for {title} "
            "today (your manual number).")
        threshold = ch.get("views_alert_threshold")
        if (pending["kind"] == "channel" and threshold
                and pending["value"] < int(threshold)):
            notice += "\n" + tr(
                lang,
                f"تنبيه: المشاهدات نزلت عن حدك ({int(threshold):,}).",
                f"Alert: views dropped below your limit "
                f"({int(threshold):,}).")
        await show_channel_stats(update, context, ch["id"],
                                 notice=notice)
        return
    if kind == "metric":
        _record_manual(ch, pending["name"], pending["value"])
        await show_channel_stats(update, context, ch["id"], notice=tr(
            lang,
            f"سجلت {pending['name']}: {pending['value']:,} لقناة "
            f"{title} بتاريخ اليوم (رقم يدوي منك).",
            f"Recorded {pending['name']}: {pending['value']:,} for "
            f"{title} today (your manual number)."))
        return
    if kind in ("correct", "delete"):
        tz = core.tz(user_timezone(uid))
        today = core.now_tz(user_timezone(uid)).date()
        log = _views_log(ch)
        target = None
        for entry in reversed(log):
            when = core.parse_iso(entry.get("at"))
            if not when:
                continue
            day = when.astimezone(tz).date()
            if pending["when"] == "last" or (
                    pending["when"] == "today" and day == today) or (
                    pending["when"] == "yesterday"
                    and day == today - timedelta(days=1)):
                target = entry
                break
        if target is None:
            await render(update, context, tr(
                lang,
                "ما لقيت تسجيل مشاهدات في الوقت اللي ذكرته، فما "
                "غيرت شيئًا.",
                "No views record found for that time; nothing "
                "changed."),
                reply_markup=_stats_back_markup(lang, ch["id"]))
            return
        context.user_data["stats_confirm"] = {
            "ch_id": ch["id"], "action": kind,
            "at": target.get("at"), "old": target["value"],
            "value": pending.get("value")}
        label = {"channel": tr(lang, "القناة", "channel"),
                 "post": tr(lang, "آخر منشور", "last post")}.get(
                     target.get("kind"),
                     tr(lang, f"منشور {target.get('label')}",
                        f"post {target.get('label')}"))
        day = core.parse_iso(target.get("at")).astimezone(
            tz).strftime("%d-%m-%Y")
        if kind == "correct":
            text = tr(
                lang,
                f"معاينة التصحيح لقناة {title}:\n\n"
                f"تسجيل {label} بتاريخ {day}\n"
                f"من {target['value']:,} إلى "
                f"{pending['value']:,}\n\nأكد التصحيح؟",
                f"Correction preview for {title}:\n\n"
                f"{label} record dated {day}\n"
                f"From {target['value']:,} to "
                f"{pending['value']:,}\n\nConfirm?")
        else:
            text = tr(
                lang,
                f"معاينة الحذف لقناة {title}:\n\n"
                f"تسجيل {label} بتاريخ {day}: "
                f"{target['value']:,}\n\nأكد الحذف؟",
                f"Delete preview for {title}:\n\n"
                f"{label} record dated {day}: "
                f"{target['value']:,}\n\nConfirm deletion?")
        await render(update, context, text,
                     reply_markup=InlineKeyboardMarkup([
                         [InlineKeyboardButton(
                             tr(lang, "تأكيد", "Confirm"),
                             callback_data="ch_stats_confirm"),
                          InlineKeyboardButton(
                              tr(lang, "إلغاء", "Cancel"),
                              callback_data="ch_stats_cancel")]]))
        return
    if kind == "compare":
        result = stats_flex.compare_weeks(
            _views_log(ch), datetime.now(timezone.utc))
        lines = [tr(lang, f"مقارنة مشاهدات {title}",
                    f"Views comparison for {title}"), ""]
        for key, label in (("channel", tr(lang, "مشاهدات القناة",
                                          "Channel views")),
                           ("post", tr(lang, "مشاهدات المنشورات",
                                       "Post views"))):
            row = result[key]
            lines.append(label)
            if row["this"] is None and row["last"] is None:
                lines.append(tr(
                    lang, "ما فيه تسجيلات كافية للمقارنة بعد.",
                    "Not enough records to compare yet."))
            else:
                lines.append(tr(
                    lang,
                    "هذا الأسبوع: "
                    + (f"{row['this']:,}"
                       if row["this"] is not None else "لا تسجيل"),
                    "This week: "
                    + (f"{row['this']:,}"
                       if row["this"] is not None else "no record")))
                lines.append(tr(
                    lang,
                    "الأسبوع الماضي: "
                    + (f"{row['last']:,}"
                       if row["last"] is not None else "لا تسجيل"),
                    "Last week: "
                    + (f"{row['last']:,}"
                       if row["last"] is not None else "no record")))
                if row["delta"] is not None:
                    lines.append(tr(
                        lang, f"الفرق: {row['delta']:+,}",
                        f"Difference: {row['delta']:+,}"))
            lines.append("")
        lines.append(tr(
            lang,
            "الأرقام من تسجيلاتك اليدوية، لأن تلجرام لا يعطي "
            "المشاهدات للبوتات.",
            "Numbers come from your manual records; Telegram does "
            "not give views to bots."))
        await render(update, context, "\n".join(lines),
                     reply_markup=_stats_back_markup(lang, ch["id"]))
        return
    if kind == "threshold":
        value = pending["value"]
        ch["views_alert_threshold"] = value or None
        store.put("channels", ch["id"], ch)
        text = (tr(lang,
                   f"تمام، أنبهك إذا سجلت مشاهدات قناة {title} "
                   f"أقل من {value:,}.",
                   f"Done. I will alert you when recorded views "
                   f"for {title} fall below {value:,}.")
                if value else tr(
                    lang, f"أوقفت تنبيه نزول مشاهدات {title}.",
                    f"Low-views alert for {title} is off."))
        await render(update, context, text,
                     reply_markup=_stats_back_markup(lang, ch["id"]))
        return
    if kind == "goal":
        ch["stats_goal"] = {"metric": pending["metric"],
                            "target": pending["target"],
                            "set_at": core.iso(
                                datetime.now(timezone.utc))}
        store.put("channels", ch["id"], ch)
        await show_channel_stats(update, context, ch["id"], notice=tr(
            lang,
            f"سجلت هدفك لقناة {title}، وأتابع تقدمك في "
            "الإحصائيات.",
            f"Goal saved for {title}; progress shows in "
            "statistics."))
        return
    if kind == "reminder":
        ch["views_reminder"] = bool(pending["value"])
        ch["views_reminder_last"] = core.iso(
            datetime.now(timezone.utc))
        store.put("channels", ch["id"], ch)
        await render(update, context, tr(
            lang,
            f"تمام، أذكرك كل أسبوع تسجل مشاهدات {title}."
            if pending["value"] else
            f"أوقفت تذكير تسجيل مشاهدات {title}.",
            f"Done. Weekly reminder to record views for {title}."
            if pending["value"] else
            f"Views reminder for {title} is off."),
            reply_markup=_stats_back_markup(lang, ch["id"]))
        return
    if kind == "section":
        visible = list(ch.get("stats_sections")
                       or stats_flex.SECTIONS)
        if pending["visible"] and pending["section"] not in visible:
            visible.append(pending["section"])
        if not pending["visible"] and pending["section"] in visible:
            visible.remove(pending["section"])
        ch["stats_sections"] = visible
        store.put("channels", ch["id"], ch)
        await show_channel_stats(update, context, ch["id"])
        return
    if kind == "format":
        await show_channel_stats(
            update, context, ch["id"], mode=pending.get("mode"),
            only_section=pending.get("section"))
        return
    if kind == "export":
        await export_channel_stats(update, context, ch["id"])
        return


async def stats_word_request(update, context, text: str) -> bool:
    """Deterministic spoken statistics requests, before Gemini and
    with no credit: they operate the bot's own statistics screen."""
    uid = update.effective_user.id
    lang = ai_reply_language(uid, context)
    pending = None
    correction = stats_flex.parse_correction(text)
    threshold = stats_flex.parse_threshold(text)
    reminder = stats_flex.parse_reminder_toggle(text)
    goal = stats_flex.parse_goal(text)
    toggle = stats_flex.parse_section_toggle(text)
    fmt = stats_flex.parse_stats_format(text)
    views = stats_flex.parse_views_request(text)
    metric = stats_flex.parse_manual_metric(text)
    if correction:
        pending = {"type": correction["action"],
                   "when": correction["when"],
                   "value": correction["value"]}
    elif threshold is not None:
        pending = {"type": "threshold", "value": threshold}
    elif reminder is not None:
        pending = {"type": "reminder", "value": reminder}
    elif goal:
        pending = {"type": "goal", **goal}
    elif stats_flex.parse_compare(text):
        pending = {"type": "compare"}
    elif stats_flex.parse_export(text):
        pending = {"type": "export"}
    elif toggle:
        pending = {"type": "section", **toggle}
    elif fmt:
        pending = {"type": "format", **fmt}
    elif views:
        pending = {"type": "views", **views}
    elif metric:
        pending = {"type": "metric", **metric}
    elif (("مشاهدات" in text or "views" in text.lower())
            and ("كم" in text or "?" in text or "؟" in text
                 or "how" in text.lower())):
        await show_stats_by_words(update, context, text)
        return True
    if pending is None:
        return False
    if not _stats_allowed(uid):
        await render(update, context, tr(
            lang,
            "إحصائيات القناة وتسجيل المشاهدات من الخطة "
            "الاحترافية وفوق.\n\nرقّ خطتك من شاشة الاشتراك.",
            "Channel statistics and recording views need the "
            "Professional plan or above. Upgrade from "
            "Subscription."),
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    tr(lang, "الاشتراك والترقية",
                       "Subscription and upgrade"),
                    callback_data="plans")],
                [InlineKeyboardButton(
                    tr(lang, "الرجوع", "Back"),
                    callback_data="home")]]))
        return True
    ch = await _pick_stats_channel(update, context, text, pending,
                                   lang)
    if ch is not None:
        await _apply_stats_pending(update, context, ch, pending,
                                   lang)
    return True


async def show_views_record_prompt(update, context, ch_id: str):
    uid = update.effective_user.id
    lang = user_language(uid)
    ch = store.get("channels", ch_id)
    if not ch or ch.get("added_by") != uid:
        await render(update, context, tr(
            lang, "القناة غير موجودة.", "Channel not found."),
            reply_markup=back_markup("channels"))
        return
    await render(update, context, tr(
        lang,
        f"سجل مشاهدات {ch.get('title')}\n\n"
        "اختر نوع المشاهدات، أو اكتبها بالكلام مثل: "
        "«مشاهدات قناتي 5000» أو «مشاهدات منشور المحرك 300».\n\n"
        "المشاهدات ما يوفرها تلجرام للبوت، فتسجلها أنت يدويًا "
        "وتترتب مع إحصائياتك بتاريخها.",
        f"Record views for {ch.get('title')}\n\n"
        "Pick the kind, or write it like: “my channel views 5000” "
        "or “views of post Engine 300”.\n\n"
        "Telegram does not provide views to bots, so you record "
        "them manually and they are arranged with your statistics "
        "by date."),
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(
                tr(lang, "مشاهدات القناة", "Channel views"),
                callback_data=f"ch_views_kind:channel:{ch_id}")],
            [InlineKeyboardButton(
                tr(lang, "مشاهدات آخر منشور", "Last post views"),
                callback_data=f"ch_views_kind:post:{ch_id}")],
            [InlineKeyboardButton(
                tr(lang, "الرجوع", "Back"),
                callback_data=f"ch_stats:{ch_id}")]]))


async def show_stats_sections(update, context, ch_id: str):
    uid = update.effective_user.id
    lang = user_language(uid)
    ch = store.get("channels", ch_id)
    if not ch or ch.get("added_by") != uid:
        await render(update, context, tr(
            lang, "القناة غير موجودة.", "Channel not found."),
            reply_markup=back_markup("channels"))
        return
    visible = list(ch.get("stats_sections") or stats_flex.SECTIONS)
    names = {
        "subscribers": tr(lang, "المشتركون", "Subscribers"),
        "publishing": tr(lang, "النشر", "Publishing"),
        "activity": tr(lang, "النشاط", "Activity"),
        "engagement": tr(lang, "التفاعل", "Engagement"),
        "views": tr(lang, "المشاهدات", "Views"),
        "manual": tr(lang, "أرقامي المسجلة", "My manual numbers"),
        "goal": tr(lang, "الهدف", "Goal"),
    }
    rows = [[InlineKeyboardButton(
        f"{names[s]}: "
        + tr(lang, "ظاهر" if s in visible else "مخفي",
             "shown" if s in visible else "hidden"),
        callback_data=f"ch_stats_sec:{s}:{ch_id}")]
        for s in stats_flex.SECTIONS]
    rows.append([InlineKeyboardButton(
        tr(lang, "الرجوع", "Back"),
        callback_data=f"ch_stats:{ch_id}")])
    await render(update, context, tr(
        lang,
        "أقسام الإحصائيات\n\nاضغط القسم لإظهاره أو إخفائه من "
        "شاشة الإحصائيات.",
        "Statistics sections\n\nTap a section to show or hide it "
        "on the statistics screen."),
        reply_markup=InlineKeyboardMarkup(rows))


async def export_channel_stats(update, context, ch_id: str):
    """Export statistics as a CSV file plus the chart image, ready
    to share. Manual numbers are labelled as the user's records."""
    uid = update.effective_user.id
    lang = user_language(uid)
    ch = store.get("channels", ch_id)
    if not ch or ch.get("added_by") != uid:
        await render(update, context, tr(
            lang, "القناة غير موجودة.", "Channel not found."),
            reply_markup=back_markup("channels"))
        return
    try:
        subscribers = await context.bot.get_chat_member_count(
            ch["chat_id"])
    except Exception:
        subscribers = None
    mine = [p for p in store.list("posts")
            if p.get("channel_doc") == ch_id
            or p.get("channel_id") == ch.get("chat_id")]
    published = [p for p in mine if p.get("status") == "published"]
    pending = [p for p in mine if p.get("status") == "pending"]
    failed = [p for p in mine if p.get("status") == "failed"]
    rows = [["channel", ch.get("title") or ""],
            ["exported_at", core.iso(datetime.now(timezone.utc))],
            ["subscribers", subscribers if subscribers is not None
             else ""],
            ["published_posts", len(published)],
            ["scheduled_posts", len(pending)],
            ["failed_posts", len(failed)],
            ["publish_success_rate",
             _success_rate(len(published), len(failed))],
            [],
            ["manual_views_date", "kind", "label", "value",
             "source"]]
    for entry in _views_log(ch):
        rows.append([entry.get("at"), entry.get("kind"),
                     entry.get("label") or "", entry["value"],
                     "recorded manually by user"])
    rows += [[], ["manual_number_date", "name", "value", "source"]]
    for entry in _manual_log(ch):
        rows.append([entry.get("at"), entry.get("name"),
                     entry["value"], "recorded manually by user"])
    if ch.get("stats_goal"):
        rows += [[], ["goal_metric", ch["stats_goal"].get("metric")],
                 ["goal_target", ch["stats_goal"].get("target")]]
    import csv as _csv
    buffer = io.StringIO()
    _csv.writer(buffer).writerows(
        [[core.csv_safe_cell(v) for v in row] for row in rows])
    data = ("﻿" + buffer.getvalue()).encode("utf-8")
    await context.bot.send_document(
        update.effective_chat.id, document=io.BytesIO(data),
        filename="channel-statistics.csv",
        caption=tr(lang,
                   f"إحصائيات {ch.get('title')} — الأرقام اليدوية "
                   "مسجلة منك، لأن تلجرام لا يعطي المشاهدات "
                   "للبوتات.",
                   f"Statistics for {ch.get('title')} — manual "
                   "numbers are your records; Telegram does not "
                   "give views to bots."))
    tz = core.tz(user_timezone(uid))
    per_day, by_hour = {}, [0] * 24
    for post in published:
        when = core.parse_iso(post.get("published_at")
                              or post.get("scheduled_at"))
        if when:
            local = when.astimezone(tz)
            by_hour[local.hour] += 1
            key = local.strftime("%Y-%m-%d")
            per_day[key] = per_day.get(key, 0) + 1
    days = [(core.now_tz(user_timezone(uid))
             - timedelta(days=13 - i)) for i in range(14)]
    try:
        chart = stats_chart.channel_chart(
            [per_day.get(d.strftime("%Y-%m-%d"), 0) for d in days],
            [d.strftime("%d") for d in days], by_hour,
            [h.get("subscribers") for h in
             (ch.get("stats_history") or [])
             if isinstance(h.get("subscribers"), int)],
            lang=lang,
            title=tr(lang, f"إحصائيات {ch.get('title')}",
                     f"{ch.get('title')} statistics"))
        await context.bot.send_photo(
            update.effective_chat.id, photo=io.BytesIO(chart),
            caption=tr(lang, f"إحصائيات {ch.get('title')}",
                       f"{ch.get('title')} statistics"))
    except Exception:
        pass
    await render(update, context, tr(
        lang, "صدرت الإحصائيات ملفًا وصورة جاهزة للمشاركة.",
        "Statistics exported as a file and a shareable image."),
        reply_markup=_stats_back_markup(lang, ch_id))


async def views_reminders_check(app, now=None):
    """Weekly reminder to record views, for channels that asked.
    Marker on the channel doc prevents duplicates."""
    now = now or datetime.now(timezone.utc)
    sent = 0
    for ch in channels():
        if not ch.get("views_reminder"):
            continue
        owner = ch.get("added_by")
        if not owner or is_banned(int(owner)):
            continue
        last = core.parse_iso(ch.get("views_reminder_last"))
        if last and now - last < timedelta(days=7):
            continue
        lang = user_language(int(owner))
        try:
            await app.bot.send_message(
                int(owner), tr(
                    lang,
                    f"تذكير أسبوعي: سجل مشاهدات {ch.get('title')} "
                    "عشان تترتب مع إحصائياتك. اكتب مثلًا: "
                    "«مشاهدات قناتي 5000» أو اضغط الزر.",
                    f"Weekly reminder: record views for "
                    f"{ch.get('title')} so they stay arranged with "
                    "your statistics. Write e.g. “my channel views "
                    "5000” or tap the button."),
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton(
                        tr(lang, "سجل المشاهدات", "Record views"),
                        callback_data=f"ch_views:{ch['id']}")]]))
        except TelegramError:
            continue
        ch["views_reminder_last"] = core.iso(now)
        store.put("channels", ch["id"], ch)
        sent += 1
    return sent


# ------------------------------------------- channel stats page
async def show_channel_stats(update, context, ch_id: str,
                             details=False, notice="",
                             mode=None, only_section=None):
    """Pro/Teams: neat tables + generated chart image. Only real
    data; unavailable metrics are declared, never invented."""
    uid = update.effective_user.id
    lang = user_language(uid)
    ch = store.get("channels", ch_id)
    if not ch or ch.get("added_by") != uid:
        await render(update, context, "القناة غير موجودة.",
                     reply_markup=back_markup("channels"))
        return
    if user_plan(uid) not in ("pro", "teams", "agency") \
            and not is_unlimited(uid):
        await render(update, context, tr(
            lang,
            "إحصائيات القناة من الخطة الاحترافية وفوق.\n\n"
            "رقّ خطتك من شاشة الاشتراك عشان تشوفها.",
            "Channel statistics need the Professional plan or "
            "above. Upgrade from Subscription."),
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    tr(lang, "الاشتراك والترقية",
                       "Subscription and upgrade"),
                    callback_data="plans")],
                [InlineKeyboardButton(
                    tr(lang, "الرجوع", "Back"),
                    callback_data=f"ch:{ch_id}")]]))
        return
    try:
        subscribers = await context.bot.get_chat_member_count(
            ch["chat_id"])
    except Exception:
        subscribers = None
    # Record one subscriber snapshot per day so growth becomes real
    # data over time instead of invented numbers.
    history = list(ch.get("stats_history") or [])
    today = core.now_tz(user_timezone(uid)).strftime("%Y-%m-%d")
    if subscribers is not None and (
            not history or history[-1].get("date") != today):
        history.append({"date": today, "subscribers": subscribers})
        ch["stats_history"] = history[-60:]
        store.put("channels", ch_id, ch)
    mine = [p for p in _tap_list("posts")
            if p.get("channel_doc") == ch_id
            or p.get("channel_id") == ch.get("chat_id")]
    published = [p for p in mine if p.get("status") == "published"]
    pending = [p for p in mine if p.get("status") == "pending"]
    failed = [p for p in mine if p.get("status") == "failed"]
    tz = core.tz(user_timezone(uid))
    by_hour = [0] * 24
    per_day = {}
    for post in published:
        when = core.parse_iso(post.get("published_at")
                              or post.get("scheduled_at"))
        if when:
            local = when.astimezone(tz)
            by_hour[local.hour] += 1
            key = local.strftime("%Y-%m-%d")
            per_day[key] = per_day.get(key, 0) + 1
    best_hour = max(range(24), key=lambda h: by_hour[h]) \
        if any(by_hour) else None
    days = [(core.now_tz(user_timezone(uid))
             - timedelta(days=13 - i)) for i in range(14)]
    day_counts = [per_day.get(d.strftime("%Y-%m-%d"), 0)
                  for d in days]
    day_labels = [d.strftime("%d") for d in days]
    sub_history = [h.get("subscribers") for h in history
                   if isinstance(h.get("subscribers"), int)]
    growth = (sub_history[-1] - sub_history[0]
              if len(sub_history) >= 2 else None)

    # Reactions/comments tracked from live updates; Telegram gives
    # bots no backfill for either, and never gives views at all.
    reactions = [r for r in store.list("reactions")
                 if r.get("chat_id") == ch.get("chat_id")]
    reactions_total = sum(core.safe_int(r.get("total") or 0) for r in reactions)
    breakdown = {}
    for r in reactions:
        for emoji, count in (r.get("breakdown") or {}).items():
            breakdown[emoji] = breakdown.get(emoji, 0) + int(count)
    top_reacted = max(reactions,
                      key=lambda r: core.safe_int(r.get("total") or 0),
                      default=None)
    comments = [c for c in store.list("comments")
                if c.get("chat_id") == ch.get("chat_id")]
    comments_total = sum(core.safe_int(c.get("count") or 0) for c in comments)
    by_type = {}
    for post in published:
        kind = (post.get("content") or {}).get("type", "text")
        by_type[kind] = by_type.get(kind, 0) + 1
    type_labels = {"text": "نص", **MEDIA_TYPE_LABELS}
    last_published = max(
        (core.parse_iso(p.get("published_at")) for p in published),
        default=None)
    next_pending = min(
        (core.parse_iso(p.get("scheduled_at")) for p in pending),
        default=None)
    week_total = sum(day_counts[-7:])
    fortnight_total = sum(day_counts)
    busiest = max(range(14), key=lambda i: day_counts[i]) \
        if any(day_counts) else None

    def growth_since(days_back):
        if len(sub_history) < 2:
            return None
        cutoff = (core.now_tz(user_timezone(uid))
                  - timedelta(days=days_back)).strftime("%Y-%m-%d")
        past = [h for h in history
                if isinstance(h.get("subscribers"), int)
                and h.get("date", "") <= cutoff]
        if not past:
            return None
        return sub_history[-1] - past[-1]["subscribers"]

    growth7, growth14 = growth_since(7), growth_since(14)
    suggested_hour = best_hour if len(published) >= 5 else 20

    ar = lang != "en"
    if details:
        mode = "full"

    def L(arabic, english):
        return arabic if ar else english

    def hour_label(hour):
        if hour is None:
            return L("ما فيه بيانات بعد", "No data yet")
        if ar:
            return _hour_label(hour)
        return f"{hour % 12 or 12} {'AM' if hour < 12 else 'PM'}"

    def fmt_when(when):
        if not when:
            return L("لا يوجد", "None")
        return core.format_dt(core.iso(when), user_timezone(uid),
                              lang=lang)

    def fmt_day(iso_value):
        when = core.parse_iso(iso_value)
        if not when:
            return ""
        return when.astimezone(tz).strftime("%d-%m-%Y")

    title = ch.get("title") or L("قناتي", "My channel")
    views_log = _views_log(ch)
    channel_views = [v for v in views_log
                     if v.get("kind") == "channel"]
    post_views = [v for v in views_log
                  if v.get("kind") in ("post", "named")]
    manual_log = _manual_log(ch)
    views_note = L(
        "المشاهدات: تلجرام ما يوفرها للبوت أبدًا، فالأرقام هنا "
        "مسجلة يدويًا منك بتاريخها.",
        "Views: Telegram never provides them to bots, so the "
        "numbers here are recorded manually by you, with dates.")

    def views_lines():
        out = [L("المشاهدات (تسجلها أنت يدويًا)",
                 "Views (recorded by you)")]
        if not views_log:
            out.append(L(
                "ما سجلت مشاهدات بعد. اكتب «مشاهدات قناتي 5000» "
                "أو اضغط «سجل المشاهدات».",
                "No views recorded yet. Write “my channel views "
                "5000” or tap “Record views”."))
            return out
        if channel_views:
            last = channel_views[-1]
            out.append(L(
                f"آخر مشاهدات للقناة: {last['value']:,} "
                f"({fmt_day(last.get('at'))})",
                f"Latest channel views: {last['value']:,} "
                f"({fmt_day(last.get('at'))})"))
            if len(channel_views) >= 2:
                delta = last["value"] - channel_views[-2]["value"]
                out.append(L(
                    f"التغير عن التسجيل السابق: {delta:+,}",
                    f"Change since previous record: {delta:+,}"))
            threshold = ch.get("views_alert_threshold")
            if threshold and last["value"] < int(threshold):
                out.append(L(
                    f"تنبيه: المشاهدات أقل من حدك "
                    f"({int(threshold):,}).",
                    f"Alert: views are below your limit "
                    f"({int(threshold):,})."))
        named_latest = {}
        for entry in post_views:
            if entry.get("kind") == "named":
                named_latest[entry.get("label") or ""] = entry
        plain_post = [v for v in post_views
                      if v.get("kind") == "post"]
        if plain_post:
            last = plain_post[-1]
            out.append(L(
                f"مشاهدات آخر منشور: {last['value']:,} "
                f"({fmt_day(last.get('at'))})",
                f"Last post views: {last['value']:,} "
                f"({fmt_day(last.get('at'))})"))
        for label, entry in list(named_latest.items())[-5:]:
            out.append(L(
                f"مشاهدات منشور {label}: {entry['value']:,} "
                f"({fmt_day(entry.get('at'))})",
                f"Views of post {label}: {entry['value']:,} "
                f"({fmt_day(entry.get('at'))})"))
        if post_views:
            average = round(
                sum(v["value"] for v in post_views) / len(post_views))
            out.append(L(
                f"متوسط مشاهدات المنشور: {average:,} "
                f"(من {len(post_views)} تسجيلات)",
                f"Average post views: {average:,} "
                f"(from {len(post_views)} records)"))
        return out

    def manual_lines():
        out = [L("أرقامي المسجلة (يدويًا)",
                 "My manual numbers")]
        if not manual_log:
            out.append(L(
                "ما سجلت أرقامًا بعد. اكتب مثلًا: «سجل مبيعات 20» "
                "أو «سجل إيراد إعلانات 500».",
                "No numbers recorded yet. Write e.g. “record sales "
                "20” or “record ad revenue 500”."))
            return out
        latest = {}
        previous = {}
        for entry in manual_log:
            if entry["name"] in latest:
                previous[entry["name"]] = latest[entry["name"]]
            latest[entry["name"]] = entry
        for name, entry in list(latest.items())[-8:]:
            line = L(f"{name}: {entry['value']:,} "
                     f"({fmt_day(entry.get('at'))})",
                     f"{name}: {entry['value']:,} "
                     f"({fmt_day(entry.get('at'))})")
            if name in previous:
                delta = entry["value"] - previous[name]["value"]
                line += L(f" — التغير {delta:+,}",
                          f" — change {delta:+,}")
            out.append(line)
        return out

    def goal_lines():
        goal = ch.get("stats_goal")
        out = [L("الهدف", "Goal")]
        if not goal:
            out.append(L(
                "ما حددت هدفًا بعد. اكتب مثلًا: «هدفي 1000 مشترك».",
                "No goal yet. Write e.g. “my goal 1000 "
                "subscribers”."))
            return out
        latest_views = (channel_views[-1]["value"]
                        if channel_views else None)
        progress = stats_flex.goal_progress(
            goal, subscribers, latest_views)
        metric = L("مشترك" if goal.get("metric") == "subscribers"
                   else "مشاهدة",
                   "subscribers" if goal.get("metric")
                   == "subscribers" else "views")
        out.append(L(f"هدفك: {int(goal['target']):,} {metric}",
                     f"Your goal: {int(goal['target']):,} {metric}"))
        if progress and progress["current"] is not None:
            out.append(L(
                f"تقدمك: {progress['current']:,} من "
                f"{progress['target']:,} ({progress['percent']}%)",
                f"Progress: {progress['current']:,} of "
                f"{progress['target']:,} ({progress['percent']}%)"))
            if progress["remaining"]:
                out.append(L(f"باقي لك: {progress['remaining']:,}",
                             f"Remaining: "
                             f"{progress['remaining']:,}"))
            else:
                out.append(L("وصلت هدفك، مبروك.",
                             "Goal reached, congratulations."))
        else:
            out.append(L(
                "التقدم يظهر بعد أول قياس أو تسجيل مشاهدات.",
                "Progress shows after the first measurement or "
                "views record."))
        return out

    _grp = is_group_doc(ch)
    subscribers_lines = [
        L("الأعضاء" if _grp else "المشتركون",
          "Members" if _grp else "Subscribers"),
        L(("الأعضاء الآن: " if _grp else "المشتركون الآن: ")
          + (str(subscribers) if subscribers is not None
             else "غير متاح"),
          "Subscribers now: "
          + (str(subscribers) if subscribers is not None
             else "unavailable"))]
    if growth7 is not None:
        subscribers_lines.append(L(
            f"النمو آخر 7 أيام: {growth7:+d}",
            f"Growth, last 7 days: {growth7:+d}"))
    elif growth is not None:
        subscribers_lines.append(L(
            f"النمو منذ بدء التسجيل: {growth:+d}",
            f"Growth since recording began: {growth:+d}"))
    else:
        subscribers_lines.append(L(
            "النمو: يظهر بعد ثاني قياس",
            "Growth: shows after the second measurement"))
    sections = {
        "subscribers": subscribers_lines,
        "publishing": [
            L("النشر", "Publishing"),
            L(f"منشورات منشورة: {len(published)}",
              f"Published posts: {len(published)}"),
            L(f"منشورات مجدولة: {len(pending)}",
              f"Scheduled posts: {len(pending)}"),
            L(f"نسبة نجاح النشر: "
              f"{_success_rate(len(published), len(failed))}",
              f"Publish success rate: "
              f"{_success_rate(len(published), len(failed))}"),
            L(f"آخر نشر: {fmt_when(last_published)}",
              f"Last published: {fmt_when(last_published)}"),
            L(f"أقرب منشور قادم: {fmt_when(next_pending)}",
              f"Next scheduled post: {fmt_when(next_pending)}")],
        "activity": [
            L("النشاط", "Activity"),
            L(f"المنشورات آخر 7 أيام: {week_total}",
              f"Posts, last 7 days: {week_total}"),
            L(f"المنشورات آخر 14 يومًا: {fortnight_total}",
              f"Posts, last 14 days: {fortnight_total}"),
            L(f"أفضل وقت مقترح: {hour_label(suggested_hour)}"
              + ("" if len(published) >= 5
                 else " (اقتراح عام، بياناتك قليلة)"),
              f"Suggested best time: {hour_label(suggested_hour)}"
              + ("" if len(published) >= 5
                 else " (general suggestion, little data yet)"))],
        "engagement": [
            L("التفاعل المرصود", "Observed engagement"),
            L(f"التفاعلات المرصودة: {reactions_total}",
              f"Observed reactions: {reactions_total}"),
            L(f"التعليقات المرصودة: {comments_total}",
              f"Observed comments: {comments_total}")],
        "views": views_lines(),
        "manual": manual_lines(),
        "goal": goal_lines(),
    }
    visible = list(ch.get("stats_sections") or stats_flex.SECTIONS)
    if mode == "brief":
        wanted = [s for s in ("subscribers", "publishing", "views")
                  if s in visible] or ["subscribers"]
    elif mode == "section" and only_section in sections:
        wanted = [only_section]
    else:
        wanted = [s for s in stats_flex.SECTIONS if s in visible]
        # Manual/goal sections only clutter the main screen once
        # the user actually uses them.
        if mode != "full":
            if not manual_log and "manual" in wanted:
                wanted.remove("manual")
            if not ch.get("stats_goal") and "goal" in wanted:
                wanted.remove("goal")
    lines = []
    if notice:
        lines += [notice, ""]
    lines.append(L(f"إحصائيات قناة {title}",
                   f"{title} statistics"))
    for section in wanted:
        lines += [""] + sections[section]
    if mode == "full":
        lines += ["", L("تفاصيل أكثر", "More details"),
                  L(f"منشورات فاشلة: {len(failed)}",
                    f"Failed posts: {len(failed)}"),
                  L("حالة القناة: "
                    + ("موقوفة مؤقتًا" if ch.get("paused")
                       else "شغالة"),
                    "Channel state: "
                    + ("paused" if ch.get("paused") else "active")),
                  L(f"متوسط النشر اليومي: "
                    f"{fortnight_total / 14:.1f}",
                    f"Average posts per day: "
                    f"{fortnight_total / 14:.1f}"),
                  L("أنشط يوم: "
                    + (f"{days[busiest].strftime('%d-%m')} "
                       f"({day_counts[busiest]} منشور)"
                       if busiest is not None else "ما فيه نشر بعد"),
                    "Busiest day: "
                    + (f"{days[busiest].strftime('%d-%m')} "
                       f"({day_counts[busiest]} posts)"
                       if busiest is not None else "no posts yet")),
                  L(f"أكثر ساعة نشرًا: {hour_label(best_hour)}",
                    f"Most common posting hour: "
                    f"{hour_label(best_hour)}")]
        if growth14 is not None:
            lines.append(L(f"النمو آخر 14 يومًا: {growth14:+d}",
                           f"Growth, last 14 days: {growth14:+d}"))
        if by_type:
            lines += ["", L("المنشورات حسب النوع", "Posts by type")]
            for kind, count in sorted(by_type.items(),
                                      key=lambda kv: -kv[1]):
                label = (type_labels.get(kind, kind) if ar
                         else {"text": "Text", "photo": "Photo",
                               "video": "Video",
                               "animation": "Animation",
                               "document": "File"}.get(kind, kind))
                lines.append(f"{label}: {count}")
        lines += ["", L("التفاعل", "Engagement"),
                  L("أكثر منشور تفاعلًا: "
                    + (f"{int(top_reacted.get('total') or 0)} تفاعل"
                       if top_reacted
                       and core.safe_int(top_reacted.get("total") or 0)
                       else "ما رُصدت تفاعلات بعد"),
                    "Most reacted post: "
                    + (f"{int(top_reacted.get('total') or 0)} "
                       "reactions"
                       if top_reacted
                       and core.safe_int(top_reacted.get("total") or 0)
                       else "no reactions observed yet"))]
        for emoji, count in sorted(breakdown.items(),
                                   key=lambda kv: -kv[1])[:8]:
            lines.append(f"{emoji}: {count}")
        lines += ["", L("المنشورات آخر 14 يومًا",
                        "Posts, last 14 days")]
        active_days = [(d, c) for d, c in zip(days, day_counts) if c]
        if active_days:
            for d, c in active_days:
                lines.append(f"{d.strftime('%d-%m')}: {c}")
        else:
            lines.append(L("ما فيه نشر آخر أسبوعين.",
                           "No posts in the last two weeks."))
        if views_log:
            lines += ["", L("سجل المشاهدات", "Views history")]
            for entry in views_log[-10:][::-1]:
                kind_label = {
                    "channel": L("القناة", "Channel"),
                    "post": L("آخر منشور", "Last post")}.get(
                        entry.get("kind"),
                        L(f"منشور {entry.get('label')}",
                          f"Post {entry.get('label')}"))
                lines.append(
                    f"{fmt_day(entry.get('at'))} — {kind_label}: "
                    f"{entry['value']:,}")
        if manual_log:
            lines += ["", L("سجل الأرقام اليدوية",
                            "Manual numbers history")]
            for entry in manual_log[-10:][::-1]:
                lines.append(
                    f"{fmt_day(entry.get('at'))} — "
                    f"{entry.get('name')}: {entry['value']:,}")
        lines.append(L(
            "التفاعلات والتعليقات تُرصد من يوم تفعيلها فقط، "
            "والتعليقات تحتاج البوت مشرفًا في مجموعة النقاش.",
            "Reactions and comments are observed only from "
            "activation day; comments need the bot as admin in "
            "the discussion group."))
    lines += ["", views_note]
    if mode not in ("brief", "section"):
        try:
            chart = stats_chart.channel_chart(
                day_counts, day_labels, by_hour, sub_history,
                lang=lang,
                title=L(f"إحصائيات {title}", f"{title} statistics"))
            await context.bot.send_photo(
                update.effective_chat.id, photo=io.BytesIO(chart),
                caption=L(f"إحصائيات {title}",
                          f"{title} statistics"))
        except Exception:
            pass  # text below still carries every number
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton(
            L("سجل المشاهدات", "Record views"),
            callback_data=f"ch_views:{ch_id}"),
         InlineKeyboardButton(
             L("تفاصيل أكثر", "More details"),
             callback_data=f"ch_stats_more:{ch_id}")],
        [InlineKeyboardButton(
            L("تصدير الإحصائيات", "Export statistics"),
            callback_data=f"ch_stats_export:{ch_id}"),
         InlineKeyboardButton(
             L("أقسام الإحصائيات", "Statistics sections"),
             callback_data=f"ch_stats_sections:{ch_id}")],
        [InlineKeyboardButton(L("الرجوع", "Back"),
                              callback_data=f"ch:{ch_id}")]])
    await render(update, context, "\n".join(lines)[:3500],
                 reply_markup=markup, fresh=True)

# --------------------------------- engagement tracking (reactions)
async def on_message_reaction_count(update, context):
    """Bot API sends aggregate reaction counts per channel post to
    admin bots (message_reaction_count). Views are never sent.
    Store the latest totals so channel statistics show real
    engagement from today on; there is no backfill."""
    rc = getattr(update, "message_reaction_count", None)
    if rc is None:
        return
    breakdown, total = {}, 0
    for item in getattr(rc, "reactions", None) or []:
        count = int(getattr(item, "total_count", 0) or 0)
        total += count
        rtype = getattr(item, "type", None)
        label = (getattr(rtype, "emoji", None)
                 or ("مدفوع" if getattr(item, "is_paid", False)
                     else "مخصص"))
        breakdown[label] = breakdown.get(label, 0) + count
    chat_id = rc.chat.id
    doc_id = f"{chat_id}_{rc.message_id}"
    store.put("reactions", doc_id, {
        "id": doc_id, "chat_id": chat_id,
        "message_id": rc.message_id, "total": total,
        "breakdown": breakdown,
        "updated_at": core.iso(datetime.now(timezone.utc))})
    for post in store.list("posts"):
        if post.get("channel_id") == chat_id \
                and post.get("message_id") == rc.message_id:
            post["reactions_total"] = total
            store.put("posts", post["id"], post)
            break


def record_discussion_comment(msg) -> bool:
    """Count a discussion-group comment on a channel post. Needs
    the bot as admin in the linked discussion group; comments
    before that never reach the bot. Returns True when counted."""
    reply = getattr(msg, "reply_to_message", None)
    if reply is None or getattr(msg, "is_automatic_forward", False):
        return False
    origin = getattr(reply, "forward_origin", None)
    channel = getattr(origin, "chat", None) \
        or getattr(reply, "sender_chat", None)
    channel_msg_id = getattr(origin, "message_id", None) \
        or getattr(reply, "message_id", None)
    if channel is None or not channel_msg_id:
        return False
    if not getattr(reply, "is_automatic_forward", False) \
            and origin is None:
        return False
    doc_id = f"{channel.id}_{channel_msg_id}"
    doc = store.get("comments", doc_id) or {
        "id": doc_id, "chat_id": channel.id,
        "message_id": channel_msg_id, "count": 0}
    doc["count"] = core.safe_int(doc.get("count") or 0) + 1
    # Keep unique commenters too, so a contest can collect its
    # participants from discussion comments (Khaled 2027-01-01).
    author = getattr(msg, "from_user", None)
    if author is not None and getattr(author, "id", None):
        people = list(doc.get("participants") or [])
        if not any(x.get("user_id") == author.id for x in people):
            people.append({
                "user_id": author.id,
                "name": (getattr(author, "first_name", "") or "")[:80],
                "username": ("@" + author.username
                             if getattr(author, "username", None)
                             else "")})
            doc["participants"] = people[-1000:]
    samples = list(doc.get("samples") or [])
    sample_text = (getattr(msg, "text", None)
                   or getattr(msg, "caption", "") or "")[:300]
    if sample_text:
        samples.append(sample_text)
        doc["samples"] = samples[-50:]
    doc["updated_at"] = core.iso(datetime.now(timezone.utc))
    store.put("comments", doc_id, doc)
    return True


async def ai_link_received(update, context, url: str):
    uid = update.effective_user.id
    lang = user_language(uid)
    if not await ai_gate(update, context, "link_repost"):
        return
    try:
        fetched = await asyncio.to_thread(
            ai_assistant.fetch_telegram_post, url)
    except ValueError:
        await show_ai(update, context, notice=tr(
            lang,
            "ما قدرت أجلب محتوى هذا الرابط (يمكن المنشور خاص أو "
            "محذوف). البديل: حوّل المنشور نفسه لي هنا، وبجدوله "
            "لك من إعادة التوجيه.",
            "Could not fetch that link (private or deleted?). "
            "Forward the post to me instead and I will schedule it."))
        return
    context.user_data["ai_link_plan"] = fetched
    await ai_link_preview(update, context)


async def ai_link_preview(update, context):
    uid = update.effective_user.id
    lang = user_language(uid)
    plan = context.user_data.get("ai_link_plan") or {}
    if not plan:
        await show_ai(update, context)
        return
    channels = ai_own_channels(uid)
    rows = [[InlineKeyboardButton(
        core.strip_emojis(c.get("title") or "قناة") or "قناة",
        callback_data=f"ai_link_ch:{c['id']}")] for c in channels]
    rows.append([InlineKeyboardButton(
        tr(lang, "تعديل الوصف", "Edit caption"),
        callback_data="ai_link_edit"),
        InlineKeyboardButton(tr(lang, "إلغاء", "Cancel"),
                             callback_data="ai_cancel")])
    rows.append([InlineKeyboardButton("الرجوع", callback_data="ai")])
    body = (tr(lang, "معاينة منشور من رابط", "Link post preview")
            + f"\n\n{plan.get('text') or ''}\n\n"
            + tr(lang, f"المصدر: {plan.get('source')}\n"
                       "اختر قناتك للجدولة، أو عدّل الوصف أولًا.",
                 f"Source: {plan.get('source')}\nPick your channel "
                 "to schedule, or edit the caption first."))
    if plan.get("photo_url"):
        msg = await context.bot.send_photo(
            update.effective_chat.id, plan["photo_url"],
            caption=body[:1024],
            reply_markup=InlineKeyboardMarkup(rows))
        _remember_panel(context, msg)
    else:
        await render(update, context, body[:3500],
                     reply_markup=InlineKeyboardMarkup(rows))


async def ai_link_schedule(update, context, channel_id: str):
    uid = update.effective_user.id
    lang = user_language(uid)
    plan = context.user_data.pop("ai_link_plan", None)
    channel = next((c for c in ai_own_channels(uid)
                    if c["id"] == channel_id), None)
    if not plan or channel is None:
        await show_ai(update, context)
        return
    if plan.get("photo_url"):
        context.user_data.update({
            "channel": channel,
            "content": {"type": "photo",
                        "file_id": plan["photo_url"],
                        "file_unique_id": plan.get("source", "")},
            "caption": (plan.get("text") or "")[:1024]})
    else:
        context.user_data.update({
            "channel": channel,
            "content": {"type": "text", "text": plan.get("text")},
            "caption": ""})
    context.user_data.pop("template_body", None)
    await show_when(update, context, back_target="ai")


# ------------------------------------------- search scheduled posts
def _search_norm(text: str) -> str:
    """Arabic-insensitive matching: hamza/taa-marbuta/alef-maqsura
    and diacritics do not block finding a post."""
    text = _normalize_ar(str(text or ""))
    for a, b in (("إ", "ا"), ("أ", "ا"), ("آ", "ا"), ("ة", "ه"),
                 ("ى", "ي"), ("ؤ", "و"), ("ئ", "ي")):
        text = text.replace(a, b)
    return re.sub(r"\s+", " ", text).strip().lower()


def search_pending_posts(uid: int, query: str) -> list[dict]:
    needle = _search_norm(query)
    if not needle:
        return []
    words = [w for w in needle.split() if len(w) > 1] or [needle]
    out = []
    for post in pending_posts(uid):
        content = post.get("content") or {}
        hay = _search_norm(" ".join(str(x or "") for x in (
            post.get("caption"), content.get("text"),
            content.get("file_name"), post.get("channel_title"))))
        tokens = hay.split()
        def word_hit(w):
            return any(w in t or t.removeprefix("ال").startswith(w)
                       for t in tokens)
        if needle in hay or all(word_hit(w) for w in words):
            out.append(post)
    return out


async def show_pending_search(update, context):
    context.user_data["state"] = "pending_search"
    lang = user_language(update.effective_user.id)
    await render(update, context, tr(
        lang,
        "بحث في المنشورات المجدولة\n\n"
        "اكتب كلمة من وصف المنشور أو نصه أو اسم قناته، "
        "وأعرض لك المطابق بأزرار تعديل وحذف وتقديم وتأخير "
        "ونشر الآن.",
        "Search scheduled posts\n\nType a word from the caption, "
        "text, or channel name."),
        reply_markup=back_markup("pending"))


async def show_search_results(update, context, query: str,
                              notice: str = ""):
    uid = update.effective_user.id
    lang = user_language(uid)
    context.user_data["pending_search_query"] = query
    context.user_data["post_back"] = "pending_search_results"
    context.user_data.pop("state", None)
    results = search_pending_posts(uid, query)
    rows = [[InlineKeyboardButton(
                _post_label(update, post),
                callback_data=f"post:{post['id']}")]
            for post in results[:20]]
    rows.append([InlineKeyboardButton(
        tr(lang, "بحث ثاني", "Search again"),
        callback_data="pending_search"),
        InlineKeyboardButton(tr(lang, "الرجوع", "Back"),
                             callback_data="pending")])
    if results:
        text = tr(lang,
                  f"نتائج البحث عن «{query}»: {len(results)} منشور\n\n"
                  "اضغط المنشور لتعديله أو حذفه أو تقديمه أو "
                  "تأخيره أو نشره الآن.",
                  f"Results for '{query}': {len(results)} post(s). "
                  "Tap one to edit, delete, move, or publish it.")
    else:
        text = tr(lang,
                  f"ما لقيت منشورًا مجدولًا يطابق «{query}».\n\n"
                  "جرّب كلمة ثانية من الوصف أو اسم القناة.",
                  f"No scheduled post matches '{query}'.")
    if notice:
        text = notice + "\n\n" + text
    await render(update, context, text,
                 reply_markup=InlineKeyboardMarkup(rows))


_WORD_ACTIONS = (
    ("delete", ("احذف", "حذف", "امسح", "شيل", "delete", "remove")),
    ("edit", ("عدل", "عدّل", "غير وصف", "غيّر وصف", "edit")),
    ("earlier", ("قدم", "قدّم", "بكر", "earlier")),
    ("later", ("اخر", "أخر", "أخّر", "later")),
    ("search", ("ابحث", "دور", "دوّر", "وين", "search", "find")),
)


def parse_pending_word_request(text: str):
    """«احذف منشور المحرك» -> (delete, المحرك). Deterministic, no
    Gemini and no credit; only clear verb+منشور phrasing matches,
    so scheduling requests are never stolen."""
    raw = (text or "").strip()
    low = raw.lower()
    if "منشور" not in raw and "post" not in low:
        return None
    # «عدل وصف المنشور الأول خليه كبسة لحم» carries the new
    # caption: that is Gemini's set_caption job, not a search
    # (day simulation 2027-01-01; the query came out garbled).
    if any(w in raw for w in ("وصف", "خليه", "خليها", "خله")) \
            and any(v in low for v in ("عدل", "عدّل", "غير", "غيّر")):
        return None
    # Bulk requests («قدم كل منشوراتي يوم», «أخر كل المنشورات ساعة»)
    # are Gemini's bulk_reschedule_day job; deterministic search
    # stole them with a garbled query («كل اتي يوم»)
    # (hourly simulation 2027-01-01 05:58).
    if any(w in raw for w in ("منشوراتي", "المنشورات", "منشوراتنا")) \
            or re.search(r"(?<![\w\u0600-\u06FF])(كل|جميع|كافة)"
                         r"(?![\w\u0600-\u06FF])", raw) \
            or "all posts" in low or "all my posts" in low:
        return None
    for action, verbs in _WORD_ACTIONS:
        for verb in verbs:
            if re.search(r"(?<![\w\u0600-\u06FF])" + re.escape(verb)
                         + r"(?![\w\u0600-\u06FF])", low):
                query = raw
                for token in (verb, "منشور", "المنشور", "post",
                              "المجدول", "مجدول", "ساعة", "ساعه",
                              "عن", "لي", "the", "scheduled"):
                    query = re.sub(re.escape(token), " ", query,
                                   flags=re.IGNORECASE)
                query = re.sub(r"\s+", " ", query).strip(" ؟?.،")
                # Pronoun-only queries («عدّل ذاك المنشور») belong to
                # Gemini's clarify flow, not deterministic search.
                stop = {"ذاك", "هذا", "ذلك", "ال", "هو", "هي",
                        "that", "this", "it"}
                if query and not all(
                        w in stop for w in query.split()):
                    return action, query
    if ("انشر" in raw or "publish" in low) and \
            ("الآن" in raw or "الحين" in raw or "now" in low) \
            and "عن" not in raw.split():
        query = raw
        for token in ("انشر", "منشور", "المنشور", "الآن", "الحين",
                      "publish", "post", "now", "the"):
            query = re.sub(re.escape(token), " ", query,
                           flags=re.IGNORECASE)
        query = re.sub(r"\s+", " ", query).strip(" ؟?.،")
        if query:
            return "publish", query
    return None


async def handle_pending_word_request(update, context,
                                      action: str, query: str) -> bool:
    uid = update.effective_user.id
    lang = ai_reply_language(uid, context)
    results = search_pending_posts(uid, query)
    if not results:
        await render(update, context, tr(
            lang,
            f"ما لقيت منشورًا مجدولًا يطابق «{query}»، "
            "فما نفذت شيئًا.",
            f"No scheduled post matches '{query}'; nothing ran."),
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    tr(lang, "بحث في المجدولة", "Search scheduled"),
                    callback_data="pending_search")],
                [InlineKeyboardButton(tr(lang, "الرجوع", "Back"),
                                      callback_data="home")]]))
        return True
    if len(results) > 1 or action == "search":
        await show_search_results(update, context, query, notice=tr(
            lang, "اختر المنشور المقصود بزر:",
            "Pick the post you mean:"))
        return True
    post = results[0]
    if action == "delete":
        await show_post_delete_confirm(update, context, post["id"])
    elif action == "publish":
        await show_post_publish_confirm(update, context, post["id"])
    elif action in ("earlier", "later"):
        await shift_post(update, context, post["id"],
                         -60 if action == "earlier" else 60)
    else:  # edit
        context.user_data["post_back"] = "pending"
        await post_detail(update, context, post["id"])
    return True


async def show_post_delete_confirm(update, context, post_id: str):
    uid = update.effective_user.id
    lang = user_language(uid)
    post = store.get("posts", post_id)
    if not post or not visible(post, uid, "created_by"):
        await render(update, context, "غير موجود.", reply_markup=BACK)
        return
    body = (post.get("caption")
            or (post.get("content") or {}).get("text") or "")
    rows = [[InlineKeyboardButton(
                tr(lang, "تأكيد الحذف", "Confirm delete"),
                callback_data=f"post_del_do:{post_id}"),
             InlineKeyboardButton(tr(lang, "الرجوع", "Back"),
                                  callback_data=f"post:{post_id}")]]
    await render(update, context, tr(
        lang,
        f"تحذف هذا المنشور المجدول؟\n\n{_post_label(update, post)}\n"
        f"{body[:300]}\n\nتقدر تسترجعه من سلة المحذوفات خلال "
        "7 أيام.",
        f"Delete this scheduled post?\n\n{_post_label(update, post)}"),
        reply_markup=InlineKeyboardMarkup(rows))


async def show_post_publish_confirm(update, context, post_id: str):
    uid = update.effective_user.id
    lang = user_language(uid)
    post = store.get("posts", post_id)
    if not post or not visible(post, uid, "created_by"):
        await render(update, context, "غير موجود.", reply_markup=BACK)
        return
    rows = [[InlineKeyboardButton(
                tr(lang, "تأكيد النشر الآن", "Confirm publish now"),
                callback_data=f"post_now:{post_id}"),
             InlineKeyboardButton(tr(lang, "الرجوع", "Back"),
                                  callback_data=f"post:{post_id}")]]
    await render(update, context, tr(
        lang,
        f"تنشر هذا المنشور الآن في {post.get('channel_title')}؟\n\n"
        f"{_post_label(update, post)}",
        f"Publish this post now to {post.get('channel_title')}?"),
        reply_markup=InlineKeyboardMarkup(rows))


async def shift_post(update, context, post_id: str, minutes: int):
    uid = update.effective_user.id
    lang = user_language(uid)
    post = store.get("posts", post_id)
    if not post or not visible(post, uid, "created_by"):
        await render(update, context, "غير موجود.", reply_markup=BACK)
        return
    if post.get("status") != "pending":
        await render(update, context,
                     "هذا المنشور مو مجدول (منشور أو فاشل)، "
                     "فما يتقدّم ولا يتأخّر. انسخه لو تبغى تنشره من جديد.",
                     reply_markup=BACK)
        return
    when = core.parse_iso(post.get("scheduled_at")) \
        or datetime.now(timezone.utc)
    when = when + timedelta(minutes=minutes)
    post["scheduled_at"] = core.iso(when)
    post["next_retry_at"] = None
    post["status"] = "pending"
    store.put("posts", post_id, post)
    label = "قدّمت" if minutes < 0 else "أخّرت"
    await post_detail(update, context, post_id, notice=tr(
        lang,
        f"{label} المنشور ساعة. موعده الحين: "
        + core.format_dt(post["scheduled_at"], user_timezone(uid)),
        "Moved by one hour. New time: "
        + core.format_dt(post["scheduled_at"], user_timezone(uid))))
    if when <= datetime.now(timezone.utc) + timedelta(seconds=30):
        await publish_due(context.application)


# --------------------------------- copy a post to another channel
async def show_copy_to_channel(update, context, post_id: str):
    uid = update.effective_user.id
    lang = user_language(uid)
    post = store.get("posts", post_id)
    if not post or not visible(post, uid, "created_by"):
        await render(update, context, "غير موجود.", reply_markup=BACK)
        return
    targets = [c for c in channels_for(uid)
               if c.get("id") != post.get("channel_doc")]
    if not targets:
        await render(update, context, tr(
            lang,
            "ما عندك قناة ثانية تنسخ لها. أضف قناة ثانية من "
            "«القنوات» أولًا.",
            "You have no other channel to copy to yet."),
            reply_markup=back_markup("log"))
        return
    rows = [[InlineKeyboardButton(
                core.strip_emojis(c.get("title") or "قناة") or "قناة",
                callback_data=f"copy_ch:{post_id}:{c['id']}")]
            for c in targets]
    rows.append([InlineKeyboardButton(tr(lang, "الرجوع", "Back"),
                                      callback_data="log")])
    body = (post.get("caption")
            or (post.get("content") or {}).get("text") or "")
    await render(update, context, tr(
        lang,
        "انشره في قناة ثانية\n\n"
        f"من: {post.get('channel_title')}\n{body[:300]}\n\n"
        "اختر القناة الثانية بزر:",
        "Post it to another channel\n\nPick the target channel:"),
        reply_markup=InlineKeyboardMarkup(rows))


async def show_copy_preview(update, context, post_id: str,
                            channel_doc_id: str):
    uid = update.effective_user.id
    lang = user_language(uid)
    post = store.get("posts", post_id)
    channel = store.get("channels", channel_doc_id)
    if not post or not visible(post, uid, "created_by") \
            or not channel or not visible(channel, uid, "added_by"):
        await render(update, context, "غير موجود.", reply_markup=BACK)
        return
    context.user_data.update({"copy_post_id": post_id,
                              "copy_channel_id": channel_doc_id})
    body = (post.get("caption")
            or (post.get("content") or {}).get("text") or "")
    rows = [
        [InlineKeyboardButton(tr(lang, "انشر الآن", "Publish now"),
                              callback_data="copy_when:now"),
         InlineKeyboardButton(tr(lang, "بكرة 8 مساءً",
                                  "Tomorrow 8 PM"),
                              callback_data="copy_when:tomorrow")],
        [InlineKeyboardButton(tr(lang, "وقتي الافتراضي",
                                  "My default time"),
                              callback_data="copy_when:default")],
        [InlineKeyboardButton(tr(lang, "الرجوع", "Back"),
                              callback_data=f"copy_to:{post_id}")],
    ]
    await render(update, context, tr(
        lang,
        "معاينة النسخ\n\n"
        f"القناة الثانية: {channel.get('title')}\n"
        f"المحتوى: {body[:500] or 'وسائط بدون وصف'}\n\n"
        "متى ينشر فيها؟ اختر بزر، وبعدها يطلب تأكيدك.",
        f"Copy preview\n\nTarget: {channel.get('title')}\n"
        "When should it publish there?"),
        reply_markup=InlineKeyboardMarkup(rows))


async def show_copy_confirm(update, context, when_key: str):
    uid = update.effective_user.id
    lang = user_language(uid)
    post_id = context.user_data.get("copy_post_id", "")
    channel_doc_id = context.user_data.get("copy_channel_id", "")
    post = store.get("posts", post_id)
    channel = store.get("channels", channel_doc_id)
    if not post or not channel:
        await show_log(update, context)
        return
    if when_key == "now":
        when = datetime.now(timezone.utc)
        when_label = tr(lang, "الآن", "now")
    elif when_key == "tomorrow":
        when = preset_when("tom20", user_timezone(uid))
        when_label = core.format_dt(core.iso(when), user_timezone(uid))
    else:
        when = default_when(uid)
        when_label = core.format_dt(core.iso(when), user_timezone(uid))
    context.user_data["copy_when"] = core.iso(when)
    body = (post.get("caption")
            or (post.get("content") or {}).get("text") or "")
    rows = [[InlineKeyboardButton(
                tr(lang, "تأكيد", "Confirm"),
                callback_data="copy_confirm"),
             InlineKeyboardButton(
                tr(lang, "الرجوع", "Back"),
                callback_data=f"copy_ch:{post_id}:{channel_doc_id}")]]
    await render(update, context, tr(
        lang,
        "تأكيد النسخ لقناة ثانية\n\n"
        f"إلى: {channel.get('title')}\nمتى: {when_label}\n"
        f"المحتوى: {body[:500] or 'وسائط بدون وصف'}",
        f"Confirm copy to {channel.get('title')} at {when_label}?"),
        reply_markup=InlineKeyboardMarkup(rows))


async def execute_copy_to_channel(update, context):
    uid = update.effective_user.id
    lang = user_language(uid)
    post = store.get("posts", context.user_data.get("copy_post_id", ""))
    channel = store.get("channels",
                        context.user_data.get("copy_channel_id", ""))
    when = core.parse_iso(context.user_data.get("copy_when")) \
        or datetime.now(timezone.utc)
    for key in ("copy_post_id", "copy_channel_id", "copy_when"):
        context.user_data.pop(key, None)
    if not post or not visible(post, uid, "created_by") \
            or not channel or not visible(channel, uid, "added_by"):
        await render(update, context, "غير موجود.", reply_markup=BACK)
        return
    if await limit_hit(update, context, "posts"):
        return
    clone = make_post(channel, dict(post.get("content") or {}), when,
                      post.get("caption", ""), post.get("buttons"),
                      None, post.get("template_id", ""),
                      created_by=uid)
    store.put("posts", clone["id"], clone)
    await maybe_reward_invite(context, uid)
    if when <= datetime.now(timezone.utc) + timedelta(seconds=30):
        await publish_due(context.application)
        notice = tr(lang,
                    f"نشرت نسخة المنشور في {channel.get('title')} الآن.",
                    f"Published a copy to {channel.get('title')} now.")
    else:
        notice = tr(lang,
                    f"جدولت نسخة المنشور في {channel.get('title')} "
                    "بتاريخ " + core.format_dt(
                        clone["scheduled_at"], user_timezone(uid)) + ".",
                    f"Scheduled a copy to {channel.get('title')}.")
    await show_pending(update, context, notice=notice)


async def post_detail(update: Update, context, post_id: str,
                      notice: str = ""):
    p = store.get("posts", post_id)
    if not p or not visible(p, update.effective_user.id, "created_by"):
        await render(update, context, "غير موجود.", reply_markup=BACK)
        return
    kind = {"text": "نص", **MEDIA_TYPE_LABELS}.get(
        p["content"]["type"], p["content"]["type"])
    text = ((notice + "\n\n" if notice else "")
            + f"{core.format_dt(p['scheduled_at'], user_timezone(update.effective_user.id))}\n"
            f"القناة: {p.get('channel_title')}\n"
            f"النوع: {kind}\n"
            f"{p['content'].get('text') or p.get('caption') or ''}")
    back = context.user_data.get("post_back") or "pending"
    rows = [
        [InlineKeyboardButton("انشر الآن",
                              callback_data=f"post_now:{post_id}"),
         InlineKeyboardButton("تغيير موعد النشر",
                              callback_data=f"post_resched:{post_id}"),
         InlineKeyboardButton("حذف",
                              callback_data=f"post_del:{post_id}")],
        [InlineKeyboardButton("قدّم ساعة",
                              callback_data=f"post_shift:{post_id}:-60"),
         InlineKeyboardButton("أخّر ساعة",
                              callback_data=f"post_shift:{post_id}:60"),
         InlineKeyboardButton("تعديل الوصف",
                              callback_data=f"post_caption:{post_id}")],
        [InlineKeyboardButton("نسخ المنشور وتعديله",
                              callback_data=f"post_copy:{post_id}"),
         InlineKeyboardButton("انشره في قناة ثانية",
                              callback_data=f"copy_to:{post_id}")],
        [InlineKeyboardButton("الرجوع", callback_data=back)],
    ]
    await render(update, context,
        text[:3500], reply_markup=InlineKeyboardMarkup(rows))


async def copy_post(update, context, post_id: str):
    """Duplicate a scheduled post (Basic+) ready to edit/reschedule."""
    uid = update.effective_user.id
    if not is_paid(uid):
        await upgrade_notice(update, context, "نسخ المنشور المجدول",
                             back=f"post:{post_id}")
        return
    p = store.get("posts", post_id)
    if not p or not visible(p, uid, "created_by"):
        await render(update, context, "غير موجود.", reply_markup=BACK)
        return
    if await limit_hit(update, context, "posts"):
        return
    clone = dict(p)
    clone["id"] = core.new_id("post_")
    clone["status"] = "pending"
    clone["attempts"] = 0
    clone["next_retry_at"] = None
    clone.pop("message_id", None)
    clone.pop("published_at", None)
    clone["created_at"] = core.iso(datetime.now(timezone.utc))
    store.put("posts", clone["id"], clone)
    await post_detail(update, context, clone["id"], notice=(
        "نسخت المنشور. غيّر موعده أو عدّل وصفه من الطلبات بالكلام، "
        "والأصلي مثل ما هو."))


async def post_reschedule_screen(update: Update, context, post_id: str):
    p = store.get("posts", post_id)
    if not p or not visible(p, update.effective_user.id, "created_by"):
        await render(update, context, "غير موجود.", reply_markup=BACK)
        return
    rows = []
    for row in WHEN_BUTTONS:
        rows.append([InlineKeyboardButton(
            label,
            callback_data=(f"post_when:{post_id}:now" if data == "when:now"
                           else f"post_when:{post_id}:custom"
                           if data == "when:custom"
                           else f"post_when:{post_id}:"
                                + data.split(":")[-1]))
            for label, data in row])
    rows.append([InlineKeyboardButton("الرجوع",
                                      callback_data=f"post:{post_id}")])
    await render(update, context,
        "تغيير موعد النشر\n"
        f"الموعد الحالي: {core.format_dt(p['scheduled_at'], user_timezone(update.effective_user.id))}\n"
        "اختر الموعد الجديد بزر.",
        reply_markup=InlineKeyboardMarkup(rows))


async def post_apply_reschedule(update: Update, context, post_id: str,
                                when: datetime):
    p = store.get("posts", post_id)
    if not p or not visible(p, update.effective_user.id, "created_by"):
        await render(update, context, "غير موجود.", reply_markup=BACK)
        return
    p["scheduled_at"] = core.iso(when)
    p["next_retry_at"] = None
    p["status"] = "pending"
    store.put("posts", p["id"], p)
    context.user_data.pop("state", None)
    context.user_data.pop("resched_post_id", None)
    await post_detail(update, context, post_id,
                      notice="غيّرت موعد النشر إلى: "
                             + core.format_dt(when, user_timezone(update.effective_user.id)))
    if when <= datetime.now(timezone.utc) + timedelta(seconds=30):
        await publish_due(context.application)


def _success_rate(published: int, failed: int) -> str:
    done = published + failed
    if not done:
        return "لا يوجد نشر مكتمل بعد"
    return f"{published * 100 // done}%"


def format_stats(stats: dict, channels: list[dict],
                 subscribers: dict | None = None,
                 tz_name: str = TZ_NAME) -> str:
    """Neat statistics: totals first, then one block per channel."""
    subscribers = subscribers or {}
    buckets = [stats["channels"].get(str(ch["chat_id"]), {})
               for ch in channels]
    t = stats["totals"]
    skipped = sum(b.get("skipped", 0) for b in buckets)
    last = max((b.get("last_published") for b in buckets
                if b.get("last_published")), default=None)
    nxt = min((b.get("next_scheduled") for b in buckets
               if b.get("next_scheduled")), default=None)
    lines = [
        "الإحصائيات",
        "",
        f"الإجمالي ({len(channels)} قناة)",
        f"مجدول قادم: {t['pending']}",
        f"منشور: {t['published']}",
        f"فاشل: {t['failed']}",
        f"مكرر تم تخطيه: {skipped}",
        f"نسبة نجاح النشر: {_success_rate(t['published'], t['failed'])}",
        f"آخر نشر: {core.format_dt(last, tz_name) if last else 'لا يوجد بعد'}",
        f"أقرب منشور قادم: "
        f"{core.format_dt(nxt, tz_name) if nxt else 'لا يوجد'}",
    ]
    if not channels:
        lines += ["", "ما عندك قنوات بعد. أضف قناة من «القنوات» "
                      "وبعدها تظهر إحصائياتها هنا."]
        return "\n".join(lines)
    lines += ["", "حسب القناة"]
    for i, (ch, b) in enumerate(zip(channels, buckets), start=1):
        title = core.strip_emojis(ch.get("title") or "قناة") or "قناة"
        state = " (موقوفة مؤقتًا)" if ch.get("paused") else ""
        subs = subscribers.get(str(ch["chat_id"]))
        lines += [
            "",
            f"{i}. {title}{state}",
            f"المشتركون: {subs if subs is not None else 'غير متاح'}"
            f" | مجدول: {b.get('pending', 0)}"
            f" | منشور: {b.get('published', 0)}"
            f" | فاشل: {b.get('failed', 0)}",
            f"نجاح النشر: "
            f"{_success_rate(b.get('published', 0), b.get('failed', 0))}"
            f" | مكرر تخطي: {b.get('skipped', 0)}",
            f"آخر نشر: "
            f"{core.format_dt(b.get('last_published'), tz_name) if b.get('last_published') else 'لا يوجد بعد'}"
            f" | الأقرب: "
            f"{core.format_dt(b.get('next_scheduled'), tz_name) if b.get('next_scheduled') else 'لا يوجد'}",
        ]
    return "\n".join(lines)


def stats_menu(settings: dict | None = None) -> InlineKeyboardMarkup:
    """Statistics-only actions under /stats.

    No subscription, help, settings, log, channels, or scheduled-post
    buttons here; each of those lives in its own command/screen.
    """
    settings = settings or dict(DEFAULT_USER_SETTINGS)
    rows = [
        [InlineKeyboardButton("تحديث الإحصائيات",
                              callback_data="stats")],
        [InlineKeyboardButton("الرجوع", callback_data="home")],
    ]
    return reflow_markup(InlineKeyboardMarkup(rows),
                         settings.get("appearance_layout", "balanced"))

_SUBSCRIBER_CACHE: dict = {}


async def subscriber_counts(context, channels_list) -> dict:
    """Member counts in parallel, cached 10 minutes per channel."""
    import time as _time
    now = _time.monotonic()
    out, todo = {}, []
    for ch in channels_list:
        hit = _SUBSCRIBER_CACHE.get(ch["chat_id"])
        if hit and now - hit[0] < 600:
            out[str(ch["chat_id"])] = hit[1]
        else:
            todo.append(ch)
    if todo:
        counts = await asyncio.gather(
            *(context.bot.get_chat_member_count(ch["chat_id"])
              for ch in todo), return_exceptions=True)
        for ch, count in zip(todo, counts):
            if isinstance(count, int):
                _SUBSCRIBER_CACHE[ch["chat_id"]] = (now, count)
                out[str(ch["chat_id"])] = count
    return out


async def show_stats(update: Update, context):
    uid = update.effective_user.id
    settings = get_user_settings(uid)
    my_channels = channels_for(uid)
    stats = core.compute_stats(posts_for(uid), store.list("logs"),
                               my_channels)
    subscribers = await subscriber_counts(context, my_channels)
    await render(update, context,
                 format_stats(stats, my_channels, subscribers, user_timezone(uid))[:3500],
                 reply_markup=stats_menu(settings),
                 fresh=update.callback_query is None)


# ---------------------------------------------------------------- log
LOG_PAGE_SIZE = 10
LOG_TYPE_LABELS = {"text": "نص", "photo": "صورة", "video": "فيديو",
                   "animation": "متحرك", "document": "ملف"}
LOG_FILTER_LABELS = {"all": "الكل", "published": "الناجح فقط",
                     "failed": "الفاشل فقط"}


def format_log_page(logs: list[dict], status_filter: str = "all",
                    channel_id: str = "", page: int = 1,
                    now: datetime | None = None,
                    tz_name: str = TZ_NAME) -> dict:
    """One neat log page: summary, grouped by day then channel."""
    if status_filter not in LOG_FILTER_LABELS:
        status_filter = "all"
    ordered = sorted(logs, key=lambda l: l.get("published_at") or "",
                     reverse=True)
    counts = {"all": len(ordered),
              "published": sum(1 for l in ordered
                               if l.get("status") == "published"),
              "failed": sum(1 for l in ordered
                            if l.get("status") == "failed")}
    filtered = [l for l in ordered
                if (status_filter == "all"
                    or l.get("status") == status_filter)
                and (not channel_id
                     or str(l.get("channel_id")) == str(channel_id))]
    pages = max(1, (len(filtered) + LOG_PAGE_SIZE - 1) // LOG_PAGE_SIZE)
    page = min(max(1, page), pages)
    items = filtered[(page - 1) * LOG_PAGE_SIZE: page * LOG_PAGE_SIZE]
    channel_title = ""
    if channel_id:
        match = next((l for l in ordered
                      if str(l.get("channel_id")) == str(channel_id)), None)
        channel_title = (match or {}).get("channel_title") or str(channel_id)
    lines = [
        "سجل النشر",
        "",
        f"الإجمالي: {counts['all']} | ناجح: {counts['published']} | "
        f"فاشل: {counts['failed']}",
        f"العرض: {LOG_FILTER_LABELS[status_filter]}"
        + (f" | القناة: {channel_title}" if channel_id else
           " | كل القنوات"),
        f"النتائج: {len(filtered)} | صفحة {page} من {pages}",
    ]
    if not items:
        lines += ["", "لا توجد نتائج بهذا الفلتر."]
        return {"text": "\n".join(lines), "page": page, "pages": pages,
                "total": len(filtered), "counts": counts}
    zone = core.tz(tz_name)
    today = (now or datetime.now(timezone.utc)).astimezone(zone).date()
    current_day = current_channel = None
    for log in items:
        dt = core.parse_iso(log.get("published_at"))
        local = dt.astimezone(zone) if dt else None
        day = local.date() if local else None
        if day != current_day:
            current_day, current_channel = day, None
            if day == today:
                label = "اليوم"
            elif day is not None and (today - day).days == 1:
                label = "أمس"
            elif day is not None:
                label = f"{day:%Y-%m-%d}"
            else:
                label = "بدون تاريخ"
            lines += ["", label]
        channel = core.strip_emojis(
            log.get("channel_title") or "قناة") or "قناة"
        if channel != current_channel:
            current_channel = channel
            lines.append(channel)
        if local:
            hour = local.hour % 12 or 12
            suffix = "صباحًا" if local.hour < 12 else "مساءً"
            clock = f"{hour}:{local.minute:02d} {suffix}"
        else:
            clock = "-"
        status = "ناجح" if log.get("status") == "published" else "فاشل"
        kind = LOG_TYPE_LABELS.get(log.get("type"), log.get("type") or "-")
        lines.append(f"- {clock} | {kind} | {status}")
        if log.get("error"):
            error = core.strip_emojis(str(log["error"]))[:160]
            lines.append(f"  سبب الفشل: {error}")
    return {"text": "\n".join(lines)[:3500], "page": page, "pages": pages,
            "total": len(filtered), "counts": counts}


def log_markup(status_filter: str, page: int, pages: int) -> InlineKeyboardMarkup:
    def mark(key, label):
        return ("الحالي: " + label) if key == status_filter else label
    rows = [[
        InlineKeyboardButton(mark("all", "الكل"),
                             callback_data="log_filter:all"),
        InlineKeyboardButton(mark("published", "الناجح"),
                             callback_data="log_filter:published"),
        InlineKeyboardButton(mark("failed", "الفاشل"),
                             callback_data="log_filter:failed"),
    ], [
        InlineKeyboardButton("حسب القناة", callback_data="log_channels"),
        InlineKeyboardButton("تصفير الفلاتر", callback_data="log_reset"),
    ]]
    nav = []
    if page > 1:
        nav.append(InlineKeyboardButton(
            "السابق", callback_data=f"log_page:{page - 1}"))
    nav.append(InlineKeyboardButton(
        f"صفحة {page} من {pages}", callback_data="log_page:current"))
    if page < pages:
        nav.append(InlineKeyboardButton(
            "التالي", callback_data=f"log_page:{page + 1}"))
    rows.append(nav)
    rows.append([InlineKeyboardButton("الرجوع", callback_data="home")])
    return InlineKeyboardMarkup(rows)


def _visible_logs(uid: int) -> list[dict]:
    return [l for l in store.list("logs") if visible(l, uid, "created_by")]


async def show_log(update: Update, context):
    data = context.user_data
    status_filter = data.get("log_filter", "all")
    channel_id = str(data.get("log_channel", "") or "")
    page = int(data.get("log_page", 1) or 1)
    result = format_log_page(
        _visible_logs(update.effective_user.id), status_filter,
        channel_id, page, tz_name=user_timezone(update.effective_user.id))
    data["log_page"] = result["page"]
    markup = log_markup(status_filter, result["page"], result["pages"])
    # One-tap copy to another channel for published posts on this
    # page (old logs resolve by channel+message id).
    uid = update.effective_user.id
    logs = _visible_logs(uid)
    ordered = sorted(logs, key=lambda l: l.get("published_at") or "",
                     reverse=True)
    filtered = [l for l in ordered
                if (status_filter == "all"
                    or l.get("status") == status_filter)
                and (not channel_id
                     or str(l.get("channel_id")) == str(channel_id))]
    page_items = filtered[(result["page"] - 1) * LOG_PAGE_SIZE:
                          result["page"] * LOG_PAGE_SIZE]
    posts_by_id = {x["id"]: x for x in posts_for(uid)}
    copy_rows = []
    for log in page_items:
        if log.get("status") != "published":
            continue
        post = posts_by_id.get(log.get("post_id") or "")
        if post is None and log.get("message_id"):
            post = next((x for x in posts_by_id.values()
                         if x.get("message_id") == log.get("message_id")
                         and x.get("channel_id")
                         == log.get("channel_id")), None)
        if post is None:
            continue
        copy_rows.append([InlineKeyboardButton(
            core.strip_emojis(
                "انشره في قناة ثانية: "
                + str(log.get("channel_title") or "قناة"))[:60],
            callback_data=f"copy_to:{post['id']}")])
    if copy_rows:
        rows = copy_rows + [list(r) for r in markup.inline_keyboard]
        markup = InlineKeyboardMarkup(rows)
    await render(update, context, result["text"],
                 reply_markup=markup,
                 fresh=update.callback_query is None)


async def show_log_channels(update: Update, context):
    seen = {}
    for log in _visible_logs(update.effective_user.id):
        seen.setdefault(str(log.get("channel_id")),
                        log.get("channel_title") or str(log.get("channel_id")))
    rows = [[InlineKeyboardButton("الكل",
                                  callback_data="log_channel:all")]]
    for cid, title in sorted(seen.items(), key=lambda kv: str(kv[1])):
        rows.append([InlineKeyboardButton(
            core.strip_emojis(str(title)) or "قناة",
            callback_data=f"log_channel:{cid}")])
    rows.append([InlineKeyboardButton("الرجوع", callback_data="log")])
    await render(update, context,
                 "سجل النشر حسب القناة أو المجموعة\nاختر واحدة لعرض "
                 "سجلها فقط، أو الكل.",
                 reply_markup=InlineKeyboardMarkup(rows))


# ---------------------------------------------------------------- roles/backup
async def show_roles(update: Update, context, notice: str = ""):
    rows = []
    for r in store.list("roles"):
        rows.append([InlineKeyboardButton(
            f"{r.get('user_id')} — {r.get('role')}",
            callback_data=f"role_del:{r['user_id']}")])
    rows.append([InlineKeyboardButton("إضافة بصلاحية",
                                      callback_data="role_add")])
    rows.append([InlineKeyboardButton("الرجوع", callback_data="settings")])
    await render(update, context,
        (notice + "\n\n" if notice else "")
        + "المسؤولون والرتب\nالمالك > مسؤول البوت > نائب النشر > "
          "حارس النقاش > ناشر > مساعد > متابع\n"
        "اضغط اسم لحذفه.", reply_markup=InlineKeyboardMarkup(rows))


def backup_bytes() -> bytes:
    data = {name: store.list(name) for name in core.BACKUP_COLLECTIONS}
    payload = core.make_backup(data)
    return json.dumps(payload, ensure_ascii=False, indent=2).encode()


async def send_backup(update: Update, context,
                      back_target: str = "home"):
    raw = await asyncio.to_thread(backup_bytes)
    await context.bot.send_document(
        update.effective_chat.id,
        document=io.BytesIO(raw),
        filename=f"automation-backup-{datetime.now():%Y%m%d-%H%M}.json",
        caption="نسخة احتياطية (قنوات/قوالب/مجدولة/وسائط/صلاحيات). "
                "للاستعادة: من الإعدادات ثم نسخة احتياطية، أو /restore.")
    await render(update, context,
                 "أرسلت النسخة الاحتياطية في الملف اللي فوق.",
                 reply_markup=back_markup(back_target), fresh=True)


async def restore_backup(update: Update, context):
    # Owner-only, rechecked here (not just at the button): a restore
    # writes over every user's documents.
    if not allowed(update.effective_user.id, "restore"):
        clear_state(context)
        await deny(update, context)
        return
    doc = update.message.document
    if not doc:
        await render(update, context, "أرسل ملف النسخة الاحتياطية JSON.",
                     reply_markup=BACK)
        return
    if (doc.file_size or 0) > 20_000_000:
        await render(update, context, "ملف النسخة أكبر من 20 ميجا.",
                     reply_markup=BACK)
        return
    tg_file = await doc.get_file()
    raw = bytes(await tg_file.download_as_bytearray())[:20_000_001]
    if len(raw) > 20_000_000:
        await render(update, context, "ملف النسخة أكبر من 20 ميجا.",
                     reply_markup=BACK)
        return
    try:
        clean = core.validate_backup(json.loads(raw.decode("utf-8")))
    except (ValueError, UnicodeDecodeError) as exc:
        await render(update, context, f"{exc}", reply_markup=BACK)
        return
    counts = {}
    for name, items in clean.items():
        valid = [item for item in items
                 if item.get("id") or item.get("user_id")]
        if valid:
            await store.aput_many(name, valid)
        counts[name] = len(items)
    clear_state(context)
    await render(update, context, f"استعدت النسخة: {counts}",
                 reply_markup=main_menu_for(update.effective_user.id))


# ---------------------------------------------------------------- publisher
def buttons_markup(post: dict) -> InlineKeyboardMarkup | None:
    # Malformed stored buttons must never crash publishing.
    rows = []
    raw = post.get("buttons")
    if not isinstance(raw, list):
        return None
    for row in raw[:10]:
        if not isinstance(row, list):
            continue
        buttons = []
        for b in row[:8]:
            if not isinstance(b, dict):
                continue
            text = core.strip_emojis(str(b.get("text") or ""))[:64]
            url = str(b.get("url") or "")
            if text and url.startswith(("https://", "http://", "tg://")):
                buttons.append(InlineKeyboardButton(text, url=url))
        if buttons:
            rows.append(buttons)
    return InlineKeyboardMarkup(rows) if rows else None


_PUBLISHING = set()


async def publish_post(app: Application, post: dict) -> bool:
    pid = post.get("id")
    if pid in _PUBLISHING:
        return False  # renewal/manual race cannot double-post
    _PUBLISHING.add(pid)
    try:
        return await _publish_post_inner(app, post)
    finally:
        _PUBLISHING.discard(pid)


async def _publish_post_inner(app: Application, post: dict) -> bool:
    fresh = store.get("posts", post.get("id", ""))
    if not fresh or fresh.get("status") != "pending":
        return False  # already handled; renewal race cannot double-post
    post = fresh
    ch = store.get("channels", post.get("channel_doc", ""))
    creator0 = post.get("created_by")
    cap0 = plan_limit(int(creator0), "posts") if creator0 else None
    if channel_frozen(ch) or (cap0 is not None
                              and pending_count(int(creator0)) > cap0
                              and post["id"] in frozen_posts()):
        return False  # frozen above plan capacity; kept, not deleted
    if not ch:
        return False  # channel record gone: never publish blind
    if ch.get("paused") or ch.get("emergency_stopped"):
        return False  # stays pending until resumed
    if jabal_actions.access_blocked(ch):
        return False  # adminship revoked: stays pending, no post
    creator = post.get("created_by")
    if creator and is_banned(int(creator)):
        return False
    if creator and int(creator) != ch.get("added_by") and \
            user_role(int(creator)) not in ("owner", "admin") and \
            not jabal_actions.channel_can(
                bot_module(), ch, int(creator), "schedule_post"):
        return False  # staff removed/restricted: post waits
    content, caption = word_actions.apply_signature(
        ch, post["content"], post.get("caption") or None)
    markup = buttons_markup(post)
    creator_settings = get_user_settings(post.get("created_by") or 0)
    dedup_days = creator_settings.get("dedup_days", 30)
    # dedup gate: never re-post identical content to same channel in window
    if dedup_days and not post.get("allow_duplicate") \
            and core.is_duplicate(
            store.list("logs"), post["channel_id"],
            post["content_hash"], float(dedup_days) * 24):
        post["status"] = "skipped_duplicate"
        store.put("posts", post["id"], post)
        await alert_admins(app, f"تخطيت منشور مكرر في "
                                f"{post.get('channel_title')}.")
        await notify_creator(
            app, post,
            "تخطيت منشورك لأنه مكرر في نفس القناة "
            f"({post.get('channel_title')}).",
            kind="notify_failure")
        return False
    await send_pace(post["channel_id"])
    try:
        kind = content["type"]
        if kind == "poll":
            close_hours = post.get("poll_close_hours") or (
                ch.get("poll_close_hours") if ch else None)
            close_date = None
            if close_hours:
                try:
                    close_date = datetime.now(timezone.utc) + \
                        timedelta(hours=max(1, min(24 * 30,
                                                   int(close_hours))))
                except (TypeError, ValueError):
                    close_date = None
            poll_kwargs = {"close_date": close_date} \
                if close_date else {}
            msg = await app.bot.send_poll(
                post["channel_id"], content.get("question") or "",
                list(content.get("options") or []), **poll_kwargs)
        elif kind == "text":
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
        elif kind == "audio":
            msg = await app.bot.send_audio(
                post["channel_id"], content["file_id"], caption=caption,
                reply_markup=markup)
        elif kind == "voice":
            msg = await app.bot.send_voice(
                post["channel_id"], content["file_id"], caption=caption,
                reply_markup=markup)
        else:
            msg = await app.bot.send_document(
                post["channel_id"], content["file_id"], caption=caption,
                reply_markup=markup)
    except RetryAfter as exc:
        post["next_retry_at"] = core.iso(
            datetime.now(timezone.utc)
            + timedelta(seconds=float(exc.retry_after) + 1))
        store.put("posts", post["id"], post)
        return False
    except TelegramError as exc:
        post["attempts"] = int(post.get("attempts", 0)) + 1
        if post["attempts"] >= MAX_ATTEMPTS:
            post["status"] = "failed"
            _log_id = core.new_id("log_")
            store.put("logs", _log_id, {
                "id": _log_id, "post_id": post.get("id"),
                "channel_id": post["channel_id"],
                "channel_title": post.get("channel_title"),
                "type": content["type"], "status": "failed",
                "content_hash": post["content_hash"], "error": str(exc)[:300],
                "published_at": core.iso(datetime.now(timezone.utc)),
                "created_by": post.get("created_by")})
            await alert_admins(
                app, f"فشل نشر منشور في {post.get('channel_title')} "
                     f"بعد {MAX_ATTEMPTS} محاولات: {exc}")
            await notify_creator(
                app, post,
                f"فشل نشر منشورك في {post.get('channel_title')} بعد "
                f"{MAX_ATTEMPTS} محاولات: {exc}\n"
                "تأكد أن البوت أدمن بصلاحية نشر، ثم أعد جدولته.",
                kind="notify_failure")
        else:
            delay = core.retry_delay_seconds(post["attempts"])
            post["next_retry_at"] = core.iso(
                datetime.now(timezone.utc) + timedelta(seconds=delay))
        store.put("posts", post["id"], post)
        return False
    post["status"] = "published"
    post["published_at"] = core.iso(datetime.now(timezone.utc))
    post["message_id"] = msg.message_id
    # Scheduled pin / unpin / delete for temporary posts.
    if post.get("pin_on_publish", ch.get("pin_on_publish")
                if ch else False):
        try:
            await app.bot.pin_chat_message(post["channel_id"],
                                           msg.message_id)
            post["pinned"] = True
        except TelegramError:
            pass
    for field, hours_field in (
            ("unpin_at", "unpin_after_hours"),
            ("delete_at", "delete_after_hours")):
        hours = post.get(hours_field) or (
            ch.get(hours_field) if ch else None)
        if hours:
            try:
                post[field] = core.iso(
                    datetime.now(timezone.utc) + timedelta(
                        hours=max(1, min(24 * 365, int(hours)))))
            except (TypeError, ValueError):
                pass
    store.put("posts", post["id"], post)
    # Series links: append previous/next links by editing captions
    # is not possible for every kind; link via a follow-up reply
    # only when the owner enabled series linking on the post.
    if post.get("series_link") and post.get("series_prev_url"):
        try:
            await app.bot.send_message(
                post["channel_id"],
                "الجزء السابق: " + str(post["series_prev_url"])[:200],
                reply_to_message_id=msg.message_id)
        except TelegramError:
            pass
    # Auto-translate mirror to a second channel (owner opt-in).
    mirror_id = ch.get("auto_translate_channel") if ch else None
    if mirror_id and kind == "text" and not post.get("mirrored_from"):
        mirror = store.get("channels", mirror_id)
        _owner = core.safe_int(ch.get("added_by"), 0)
        _remaining = ai_credits_remaining(_owner) if _owner else None
        _dl = ai_assistant.daily_limit(
            user_plan(_owner), unlimited=is_unlimited(_owner)) \
            if _owner else None
        if mirror and mirror.get("added_by") == ch.get("added_by") \
                and (_remaining is None or _remaining > 0) \
                and (_dl is None or ai_usage_today(_owner) < _dl):
            try:
                translated = await asyncio.to_thread(
                    ai_assistant.call_gemini_translate,
                    content.get("text") or caption or "",
                    ch.get("auto_translate_lang") or "en")
                if _owner:
                    ai_record_request(_owner, credits=1,
                                      feature="auto_translate")
                await app.bot.send_message(
                    mirror["chat_id"], translated)
            except Exception:
                if _owner:
                    ai_record_attempt(_owner, "auto_translate")
    _log_id = core.new_id("log_")
    store.put("logs", _log_id, {
        "id": _log_id, "post_id": post.get("id"),
        "channel_id": post["channel_id"],
        "channel_title": post.get("channel_title"),
        "type": content["type"], "status": "published",
        "content_hash": post["content_hash"], "message_id": msg.message_id,
        "published_at": post["published_at"],
        "created_by": post.get("created_by")})
    await notify_creator(
        app, post,
        f"تم نشر منشورك في {post.get('channel_title')}.",
        kind="notify_success")
    if ch:
        await jabal_actions.log_staff_notify(
            bot_module(), app.bot, ch, post.get("created_by"),
            "نشر", f"نشر منشور في {post.get('channel_title')}")
        await jabal_actions.notify_control(
            bot_module(), app.bot, ch.get("added_by"),
            f"تم نشر منشور في {post.get('channel_title')}.")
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
        creator = post.get("created_by")
        limit = plan_limit(creator, "posts") if creator else None
        if creator and not core.within_limit(pending_count(creator), limit):
            try:
                await app.bot.send_message(
                    creator,
                    "بلغت سعة منشورات خطتك، فما جدولت التكرار الجاي. "
                    "رقّ أو جدّد من زر الاشتراك.")
            except TelegramError:
                pass
        else:
            _rule = post.get("recurrence")
            if isinstance(_rule, dict) and "remaining" in _rule:
                _rule = {**_rule, "remaining": max(
                    0, core.safe_int(_rule.get("remaining"), 0) - 1)}
            follow = make_post(channel_doc, content, nxt,
                               post.get("caption", ""), post.get("buttons"),
                               _rule,
                               post.get("template_id", ""),
                               created_by=creator)
            store.put("posts", follow["id"], follow)
    return True


async def publish_due(app: Application):
    if owner_controls()["pause_publishing"]:
        return
    posts = await store.alist("posts")
    frozen = frozen_posts(posts)
    now = datetime.now(timezone.utc)
    # Unfrozen posts whose moment passed while frozen shift as a
    # queue, preserving spacing, never a mass burst.
    revived = [p for p in posts if p.get("status") == "pending"
               and p.get("frozen") and p["id"] not in frozen
               and (core.parse_iso(p.get("scheduled_at") or "")
                    or now) <= now]
    by_creator = {}
    for post in revived:
        by_creator.setdefault(post.get("created_by"), []).append(post)
    shifted = {}
    for items in by_creator.values():
        shifted.update(plan_freeze.shifted_times(items, now))
    for post in posts:
        if post.get("status") != "pending":
            continue
        is_frozen = post["id"] in frozen
        changed = False
        if is_frozen and not post.get("frozen"):
            post["frozen"] = True
            changed = True
        elif not is_frozen and post.get("frozen"):
            post.pop("frozen", None)
            changed = True
            if post["id"] in shifted:
                post["scheduled_at"] = core.iso(shifted[post["id"]])
                post["next_retry_at"] = None
        if changed:
            store.put("posts", post["id"], post)
    for post in core.due_posts(posts):
        if post["id"] in frozen:
            continue
        _ch = store.get("channels", post.get("channel_doc") or "")
        if _ch and core.safe_bool(
                _ch.get("approval_before_publish")) \
                and not post.get("approved") \
                and _ch.get("approval_default") != "publish":
            continue  # held for approval; never publish blind
        creator = post.get("created_by")
        if creator and is_banned(core.safe_int(creator, 0)):
            continue  # stays pending; resumes if unbanned
        try:
            await publish_post(app, post)
        except Exception as exc:  # one malformed post never blocks rest
            print(f"[publish_due] post {post.get('id')} failed: "
                  f"{type(exc).__name__}: {exc}")


async def notify_creator(app: Application, post: dict, text: str,
                         kind: str = "notify_failure"):
    creator = post.get("created_by")
    if not creator:
        return
    # Instant failure alert with retry is Basic+; free users see the
    # failure in the publishing log only.
    if kind == "notify_failure" and not is_paid(int(creator)):
        return
    settings = get_user_settings(creator)
    if not settings.get(kind, True):
        return
    # Owner already receives admin alerts for failures; success alerts
    # still follow the owner's own notification setting.
    if creator in OWNER_IDS and kind != "notify_success":
        return
    if settings.get("language") == "en":
        title = post.get("channel_title")
        text = {
            "notify_success": f"Your post was published in {title}.",
            "notify_failure": f"Publishing update for {title}: {text}",
        }.get(kind, text)
    markup = None
    if kind == "notify_failure" and post.get("id"):
        markup = InlineKeyboardMarkup([[InlineKeyboardButton(
            "إعادة المحاولة الآن",
            callback_data=f"post_retry:{post['id']}")]])
    try:
        if markup is not None:
            await app.bot.send_message(creator, text,
                                       reply_markup=markup)
        else:
            await app.bot.send_message(creator, text)
    except TelegramError:
        pass


async def alert_admins(app: Application, text: str):
    targets = set(OWNER_IDS)
    for r in store.list("roles"):
        if r.get("role") in ("owner", "admin"):
            targets.add(int(r["user_id"]))
    for uid in targets:
        if not get_user_settings(uid).get("owner_alerts", True):
            continue
        try:
            await app.bot.send_message(uid, text)
        except TelegramError:
            pass



async def post_lifecycle_check(app: Application):
    """Scheduled unpin/delete for temporary published posts."""
    now = datetime.now(timezone.utc)
    for post in store.list("posts"):
        if post.get("status") != "published":
            continue
        unpin_at = core.parse_iso(post.get("unpin_at") or "")
        if unpin_at and unpin_at <= now and post.get("pinned"):
            try:
                await app.bot.unpin_chat_message(
                    post["channel_id"], post.get("message_id"))
            except TelegramError:
                pass
            post["pinned"] = False
            post["unpin_at"] = None
            store.put("posts", post["id"], post)
        delete_at = core.parse_iso(post.get("delete_at") or "")
        if delete_at and delete_at <= now:
            try:
                await app.bot.delete_message(
                    post["channel_id"], post.get("message_id"))
            except TelegramError:
                pass
            post["status"] = "deleted_scheduled"
            post["delete_at"] = None
            store.put("posts", post["id"], post)


async def plan_expiry_alerts(app: Application):
    """Expiry notice 3 days before and on the last day, once per
    event, plus one freeze notice per freeze episode.  Explains
    that what exceeds the plan freezes and is never deleted, and
    that monthly smart requests return to the free capacity."""
    marker = store.get("settings", "plan_alerts") or {
        "id": "plan_alerts"}
    sent = marker.get("sent", {})
    changed = False
    now = datetime.now(timezone.utc)
    _frozen_ids = frozen_posts()
    for sub in store.list("subscriptions"):
        uid = sub.get("user_id")
        plan = sub.get("plan")
        if not uid or plan not in core.PLANS:
            continue
        uid = int(uid)
        if is_unlimited(uid) or is_banned(uid):
            continue
        expiry = core.parse_iso(sub.get("expires_at") or "")
        kind = (plan_freeze.expiry_notice_kind(expiry, now)
                if plan != "free" else None)
        if kind:
            key = f"{uid}:{kind}:{sub.get('expires_at')}"
            if key not in sent:
                sent[key] = core.iso(now)
                changed = True
                lang = user_language(uid)
                when = core.format_dt(
                    expiry, user_timezone(uid), lang)
                plan_name = core.PLANS[plan]["name"]
                head = tr(
                    lang,
                    f"اشتراكك ({plan_name}) ينتهي {when}.",
                    f"Your subscription ({plan_name}) ends "
                    f"{when}.")
                body = tr(
                    lang,
                    "إذا لم تجدد، يرجع حسابك إلى الخطة "
                    "المجانية: ما فوق ما تشمله من قنوات "
                    "ومنشورات مجدولة يتجمد ولا ينحذف، ويرجع "
                    "يعمل إذا جددت أو اشتريت باقة. وطلباتك "
                    "بالكلام ترجع إلى سعة المجانية، 10 طلبات "
                    "بالشهر، وباقاتك الدائمة تبقى كما هي.",
                    "If you do not renew, your account returns "
                    "to the free plan: channels and scheduled "
                    "posts above what it includes freeze and "
                    "are never deleted, and work again when "
                    "you renew or buy a pack. Smart requests "
                    "return to the free capacity, 10 a month, "
                    "and permanent packs stay yours.")
                markup = InlineKeyboardMarkup([
                    [InlineKeyboardButton(
                        tr(lang, "تجديد الاشتراك",
                           "Renew subscription"),
                        callback_data="plans")],
                    [InlineKeyboardButton(
                        tr(lang, "القنوات الفعالة والمجمدة",
                           "Active and frozen channels"),
                        callback_data="freeze")],
                    [InlineKeyboardButton(
                        tr(lang, "لن أجدد، والسبب", "I will not renew"),
                        callback_data="churn:menu")],
                    [InlineKeyboardButton(
                        tr(lang, "الرجوع", "Back"),
                        callback_data="home")]])
                try:
                    await send_pace(uid)
                    await app.bot.send_message(
                        uid, head + "\n\n" + body,
                        reply_markup=markup)
                except TelegramError:
                    pass
        # One freeze notice per episode.
        info = freeze_summary(uid, _frozen_ids)
        frozen_now = bool(info["frozen_channels"]
                          or info["frozen_posts"])
        fkey = f"{uid}:frozen"
        if frozen_now and fkey not in sent:
            sent[fkey] = core.iso(now)
            changed = True
            lang = user_language(uid)
            text = tr(
                lang,
                "تجمّد ما فوق ما تشمله خطتك الحالية: "
                f"{len(info['frozen_channels'])} قناة و"
                f"{info['frozen_posts']} منشور مجدول. "
                "لا شيء انحذف؛ القنوات وإعداداتها وطاقمها "
                "ومنشوراتها محفوظة، ويرجع كل شيء يعمل إذا "
                "جددت أو اشتريت باقة أو نقص المعلق عن سعتك. "
                "وتقدر تختار أي قناة تبقى فعالة.",
                "What exceeds your current plan is now frozen: "
                f"{len(info['frozen_channels'])} channel(s) and "
                f"{info['frozen_posts']} scheduled post(s). "
                "Nothing was deleted; channels, settings, "
                "staff and posts are kept, and everything "
                "works again when you renew, buy a pack, or "
                "pending falls within capacity. You can choose "
                "which channel stays active.")
            markup = InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    tr(lang, "تجديد الاشتراك",
                       "Renew subscription"),
                    callback_data="plans"),
                 InlineKeyboardButton(
                     tr(lang, "شراء باقة", "Buy a pack"),
                     callback_data="addons")],
                [InlineKeyboardButton(
                    tr(lang, "اختيار القناة الفعالة",
                       "Choose active channel"),
                    callback_data="freeze")],
                [InlineKeyboardButton(
                    tr(lang, "الرجوع", "Back"),
                    callback_data="home")]])
            try:
                await send_pace(uid)
                await app.bot.send_message(
                    uid, text, reply_markup=markup)
            except TelegramError:
                pass
        elif not frozen_now and fkey in sent:
            sent.pop(fkey, None)
            changed = True
    if changed:
        # Bound marker growth: keep the newest 5000 entries.
        if len(sent) > 5000:
            sent = dict(list(sent.items())[-5000:])
        marker["sent"] = sent
        store.put("settings", "plan_alerts", marker)


async def low_stock_check(app: Application):
    """One alert per channel per depletion: pending <= 3 (or the
    user's higher threshold) or last post within 3 days. The
    marker stores the last scheduled time it alerted for, so it
    never repeats daily; a new batch (new last time) re-arms it.
    Sent only to the channel's creator, never staff/others."""
    marker = store.get("settings", "low_alerts") or {"id": "low_alerts"}
    sent = marker.get("sent", {})
    changed = False
    posts = store.list("posts")
    now = datetime.now(timezone.utc)
    for channel in channels():
        if channel.get("paused"):
            continue
        uid = channel.get("added_by")
        if not uid:
            continue
        settings = get_user_settings(uid)
        if not settings.get("notify_low", True) \
                or core.safe_int(settings.get("low_threshold") or 0) <= 0:
            continue
        threshold = max(3, core.safe_int(settings.get("low_threshold") or 0))
        pending = [x for x in posts
                   if x.get("status") == "pending"
                   and not x.get("frozen")
                   and x.get("channel_id") == channel.get("chat_id")]
        if not pending:
            continue
        times = sorted(t for t in (core.parse_iso(
            x.get("scheduled_at") or "") for x in pending) if t)
        if not times:
            continue
        last = times[-1]
        if len(pending) > threshold and last > now + timedelta(days=3):
            continue
        key = f"{uid}:{channel['chat_id']}"
        identity = core.iso(last)
        if sent.get(key) == identity:
            continue
        sent[key] = identity
        changed = True
        lang = settings["language"]
        last_label = core.format_dt(last, settings["timezone"])
        text = tr(lang,
                  f"باقي لك {len(pending)} منشور مجدول في قناة "
                  f"{channel.get('title')}، آخرها {last_label}. "
                  "هل تريد تجهيز دفعة جديدة؟",
                  f"You have {len(pending)} scheduled post(s) left "
                  f"in {channel.get('title')}, last one "
                  f"{last_label}. Prepare a new batch?")
        markup = InlineKeyboardMarkup([
            [InlineKeyboardButton(
                tr(lang, "إرسال دفعة جديدة", "Send a new batch"),
                callback_data=f"batch_ch:{channel['id']}")],
            [InlineKeyboardButton(
                tr(lang, "فتح مكتبة الوسائط", "Open media library"),
                callback_data="media"),
             InlineKeyboardButton(
                tr(lang, "تجاهل", "Ignore"), callback_data="home")]])
        try:
            await send_pace(uid)
            await app.bot.send_message(uid, text, reply_markup=markup)
        except TelegramError:
            pass
    if changed:
        marker["sent"] = sent
        store.put("settings", "low_alerts", marker)


# ------------------------------------------------ weekly Friday report
def weekly_report_text(uid: int, channels_data: list[dict],
                       lang: str = "ar") -> str:
    """channels_data: [{title, published_week, pending, subscribers,
    growth}] with growth None when snapshots are too few."""
    if lang == "en":
        lines = ["Your weekly channel report", ""]
        for ch in channels_data:
            lines.append(str(ch.get("title") or "Channel"))
            lines.append(f"Published this week: {ch['published_week']}")
            lines.append(f"Scheduled ahead: {ch['pending']}")
            subs = ch.get("subscribers")
            lines.append("Subscribers: "
                         + (str(subs) if subs is not None
                            else "unavailable"))
            growth = ch.get("growth")
            lines.append("Subscriber growth (7 days): "
                         + (f"{growth:+d}" if growth is not None
                            else "not enough data yet"))
            lines.append("")
        lines.append("Turn this off in Settings, Notifications.")
        return "\n".join(lines).strip()
    lines = ["تقرير قناتك الأسبوعي", ""]
    for ch in channels_data:
        lines.append(str(ch.get("title") or "قناة"))
        lines.append(f"نُشر هذا الأسبوع: {ch['published_week']}")
        lines.append(f"المجدول الجاي: {ch['pending']}")
        subs = ch.get("subscribers")
        lines.append("المشتركون: "
                     + (str(subs) if subs is not None else "غير متاح"))
        growth = ch.get("growth")
        lines.append("نمو المشتركين (7 أيام): "
                     + (f"{growth:+d}" if growth is not None
                        else "بيانات غير كافية بعد"))
        lines.append("")
    lines.append("تقدر توقف التقرير من الإعدادات، التنبيهات.")
    return "\n".join(lines).strip()


async def weekly_reports_check(app, now: datetime | None = None):
    """Every Friday (user timezone, from 10am) one report per user
    with channels: published, scheduled, subscriber growth.
    Marker on the user doc prevents duplicates within the week."""
    now = now or datetime.now(timezone.utc)
    users = {u.get("user_id"): u for u in store.list("users")
             if u.get("user_id")}
    by_owner: dict[int, list[dict]] = {}
    for channel in channels():
        owner = channel.get("added_by")
        if owner:
            by_owner.setdefault(int(owner), []).append(channel)
    posts = store.list("posts")
    sent = 0
    for uid, mine in by_owner.items():
        if is_banned(uid):
            continue
        settings = get_user_settings(uid)
        if not settings.get("weekly_report", True):
            continue
        local = now.astimezone(core.tz(settings["timezone"]))
        if local.weekday() != 4 or local.hour < 10:  # Friday
            continue
        week_key = local.strftime("%G-W%V")
        doc = users.get(uid) or {}
        if doc.get("weekly_report_week") == week_key:
            continue
        week_ago = now - timedelta(days=7)
        data = []
        for channel in mine:
            own = [x for x in posts
                   if x.get("channel_doc") == channel.get("id")
                   or x.get("channel_id") == channel.get("chat_id")]
            published_week = sum(
                1 for x in own if x.get("status") == "published"
                and (core.parse_iso(x.get("published_at"))
                     or now) >= week_ago)
            pending = sum(1 for x in own
                          if x.get("status") == "pending")
            subscribers = None
            try:
                subscribers = await app.bot.get_chat_member_count(
                    channel["chat_id"])
            except Exception:
                subscribers = None
            history = list(channel.get("stats_history") or [])
            today = local.strftime("%Y-%m-%d")
            if subscribers is not None and (
                    not history or history[-1].get("date") != today):
                history.append({"date": today,
                                "subscribers": subscribers})
                channel["stats_history"] = history[-60:]
                store.put("channels", channel["id"], channel)
            growth = None
            if subscribers is not None:
                cutoff = (local - timedelta(days=7)).strftime("%Y-%m-%d")
                past = [h for h in history
                        if isinstance(h.get("subscribers"), int)
                        and h.get("date", "") <= cutoff]
                if past:
                    growth = subscribers - past[-1]["subscribers"]
            data.append({"title": channel.get("title"),
                         "published_week": published_week,
                         "pending": pending,
                         "subscribers": subscribers,
                         "growth": growth})
        try:
            await app.bot.send_message(
                uid, weekly_report_text(uid, data,
                                        settings["language"]))
        except TelegramError:
            continue
        doc = store.get("users", str(uid)) or doc
        doc["weekly_report_week"] = week_key
        store.put("users", str(uid), doc)
        sent += 1
    return sent


async def auto_backup_check(app: Application):
    """Send the owner one automatic backup per day."""
    today = core.now_tz(TZ_NAME).strftime("%Y-%m-%d")
    marker = store.get("settings", "auto_backup") or {"id": "auto_backup"}
    if not core.auto_backup_due(marker.get("last_sent_date"), today):
        return
    raw = await asyncio.to_thread(backup_bytes)
    sent_any = False
    for uid in OWNER_IDS:
        if not get_user_settings(uid).get("auto_backup", True):
            continue
        try:
            await app.bot.send_document(
                uid, document=io.BytesIO(raw),
                filename=f"automation-backup-{today}.json",
                caption="نسخة احتياطية تلقائية يومية "
                        "(قنوات/قوالب/مجدولة/وسائط/صلاحيات).")
            sent_any = True
        except TelegramError as exc:
            print(f"[auto-backup] {uid}: {exc}")
    if sent_any:
        marker["last_sent_date"] = today
        store.put("settings", "auto_backup", marker)



# ------------------------------------------------- button-first flows
# Channel/user pickers use Telegram's native request_chat/request_users
# reply keyboards, so nobody has to type an @username or a numeric id.
# Ready-made choices cover templates, media search/captions, library
# content and post-button links. Typing remains only as an explicit
# "(اختياري)" option in each flow.
async def show_add_channel(update, context, kind="channel"):
    context.user_data["state"] = "add_channel"
    group = kind == "group"
    noun = "مجموعة" if group else "قناة"
    lang = user_language(update.effective_user.id)
    rows = [
        [InlineKeyboardButton(
            tr(lang,
               "اختر مجموعتي من تلجرام" if group
               else "اختر قناتي من تلجرام",
               "Pick my group from Telegram" if group
               else "Pick my channel from Telegram"),
            callback_data="grp_pick" if group else "ch_pick")],
        [InlineKeyboardButton(
            tr(lang, "أدخل المعرف بنفسي (اختياري)",
               "Type the username myself (optional)"),
            callback_data="ch_type")],
        [InlineKeyboardButton(tr(lang, "الرجوع", "Back"),
                              callback_data="channels")],
    ]
    extra = tr(lang,
               " للمجموعة: جدولة ونشر وحماية نقاش وإحصائيات نشاط، "
               "وما يناسب القنوات فقط كسوق الإعلانات ما يظهر لها."
               if group else "",
               " For a group: scheduling, publishing, discussion "
               "protection and activity statistics; channel-only "
               "features such as the ad marketplace stay hidden."
               if group else "")
    await render(update, context,
        tr(lang,
           f"إضافة {noun}\n\n"
           "اضغط زر الاختيار واختر من القائمة، "
           "وتلجرام بيطلب إضافة البوت أدمن إذا ما كان "
           f"مضافًا. ما يحتاج تكتب المعرف.{extra}",
           f"Add a {'group' if group else 'channel'}\n\n"
           "Tap the picker button and choose from the list; "
           "Telegram will ask to add the bot as an admin if it "
           f"is not one yet. No need to type a username.{extra}"),
        reply_markup=InlineKeyboardMarkup(rows))


def _channel_admin_rights(*, promote: bool) -> ChatAdministratorRights:
    """Rights for Telegram's native channel picker.

    can_manage_chat is implied by every administrator privilege, so a
    bot rights object with can_post_messages=True but
    can_manage_chat=False is inconsistent and Telegram rejects the
    picker message outright (Khaled saw «تعذر فتح منتقي القنوات» on
    his phone, 2027-01-01).  The user's required rights must also be
    a superset of the bot's and include can_promote_members, because
    picking a channel is what adds the bot as its administrator.
    """
    return ChatAdministratorRights(
        is_anonymous=False, can_manage_chat=True,
        can_delete_messages=False, can_manage_video_chats=False,
        can_restrict_members=False, can_promote_members=promote,
        can_change_info=False, can_invite_users=False,
        can_post_stories=False, can_edit_stories=False,
        can_delete_stories=False, can_post_messages=True,
        can_edit_messages=False, can_pin_messages=False)


async def send_channel_picker(update, context):
    context.user_data["state"] = "add_channel"
    markup = ReplyKeyboardMarkup(
        [[KeyboardButton(
            "اختر القناة",
            request_chat=KeyboardButtonRequestChat(
                request_id=1, chat_is_channel=True,
                user_administrator_rights=_channel_admin_rights(
                    promote=True),
                bot_administrator_rights=_channel_admin_rights(
                    promote=False),
                request_title=True, request_username=True))],
         [KeyboardButton("إلغاء")]],
        resize_keyboard=True, one_time_keyboard=True)
    try:
        await context.bot.send_message(
            update.effective_chat.id,
            "اضغط زر «اختر القناة» تحت واختر قناتك.",
            reply_markup=markup)
    except TelegramError as exc:
        print(f"[bot] channel picker failed: {exc!r}")
        # Smooth fallback, never a dead end: his registered channels
        # as buttons first, manual entry only as an option.
        rows = []
        try:
            registered = channels_for(update.effective_user.id)
        except Exception:
            registered = []
        for ch in registered[:10]:
            rows.append([InlineKeyboardButton(
                core.strip_emojis(
                    f"{ch.get('title')} "
                    f"({ch.get('username') or ch.get('chat_id')})")
                or "قناة",
                callback_data=f"ch:{ch['id']}")])
        rows.append([InlineKeyboardButton("أدخل المعرف بنفسي",
                                          callback_data="ch_type")])
        rows.append([InlineKeyboardButton("الرجوع",
                                          callback_data="channels")])
        await render(update, context,
            "تعذر فتح منتقي القنوات من تلجرام.\n\n"
            + ("قنواتك المسجلة تحت، اضغط وحدة منها. "
               "ولإضافة قناة جديدة أدخل معرفها بنفسك، مثل "
               "@YourChannel، بعد ما تضيف البوت أدمن فيها "
               "بصلاحية نشر."
               if registered else
               "تقدر تدخل معرف القناة بنفسك، مثل @YourChannel، "
               "بعد ما تضيف البوت أدمن فيها بصلاحية نشر."),
            reply_markup=InlineKeyboardMarkup(rows))


def _group_admin_rights(*, promote: bool) -> ChatAdministratorRights:
    """Group rights: delete/restrict/pin/invite for protection.

    can_post_messages/can_edit_messages are channel-only in
    Telegram, so they stay off here; a group admin posts by
    nature.  User rights are a superset plus promote, because
    picking the group is what adds the bot as administrator.
    """
    return ChatAdministratorRights(
        is_anonymous=False, can_manage_chat=True,
        can_delete_messages=True, can_manage_video_chats=False,
        can_restrict_members=True, can_promote_members=promote,
        can_change_info=False, can_invite_users=True,
        can_post_stories=False, can_edit_stories=False,
        can_delete_stories=False, can_post_messages=False,
        can_edit_messages=False, can_pin_messages=True)


async def send_group_picker(update, context):
    context.user_data["state"] = "add_channel"
    markup = ReplyKeyboardMarkup(
        [[KeyboardButton(
            "اختر المجموعة",
            request_chat=KeyboardButtonRequestChat(
                request_id=9, chat_is_channel=False,
                user_administrator_rights=_group_admin_rights(
                    promote=True),
                bot_administrator_rights=_group_admin_rights(
                    promote=False),
                request_title=True, request_username=True))],
         [KeyboardButton("إلغاء")]],
        resize_keyboard=True, one_time_keyboard=True)
    try:
        await context.bot.send_message(
            update.effective_chat.id,
            "اضغط زر «اختر المجموعة» تحت واختر مجموعتك.",
            reply_markup=markup)
    except TelegramError as exc:
        print(f"[bot] group picker failed: {exc!r}")
        rows = [[InlineKeyboardButton("أدخل المعرف بنفسي",
                                      callback_data="ch_type")],
                [InlineKeyboardButton("الرجوع",
                                      callback_data="channels")]]
        await render(update, context,
            "تعذر فتح منتقي المجموعات من تلجرام.\n\n"
            "تقدر تدخل معرف المجموعة بنفسك، مثل @YourGroup، "
            "بعد ما تضيف البوت أدمن فيها.",
            reply_markup=InlineKeyboardMarkup(rows))


# Rank names are this bot's own, not Jabal's (Khaled 2027-01-01).
ROLE_CHOICES = [("admin", "مسؤول البوت"),
                ("manager", "نائب النشر"),
                ("supervisor", "حارس النقاش"),
                ("editor", "ناشر"), ("vip", "مساعد"),
                ("viewer", "متابع")]


async def show_role_add(update, context):
    rows = [[InlineKeyboardButton(label, callback_data=f"role_pick:{key}")]
            for key, label in ROLE_CHOICES]
    rows.append([InlineKeyboardButton("الرجوع", callback_data="roles")])
    await render(update, context,
        "إضافة بصلاحية\n\nاختر الصلاحية بزر، وبعدها اختر الشخص "
        "من تلجرام. ما يحتاج تكتب رقمه.",
        reply_markup=InlineKeyboardMarkup(rows))


async def send_user_picker(update, context, role: str):
    context.user_data.update({"state": "role_pick", "role_choice": role})
    markup = ReplyKeyboardMarkup(
        [[KeyboardButton(
            "اختر الشخص",
            request_users=KeyboardButtonRequestUsers(
                request_id=2, user_is_bot=False, max_quantity=1,
                request_name=True, request_username=True))],
         [KeyboardButton("إلغاء")]],
        resize_keyboard=True, one_time_keyboard=True)
    label = dict(ROLE_CHOICES).get(role, role)
    await context.bot.send_message(
        update.effective_chat.id,
        f"اضغط زر «اختر الشخص» تحت واختر من تريد إضافته بصلاحية {label}.",
        reply_markup=markup)


TEMPLATE_NAME_CHOICES = ["توقيع القناة", "ترقيم السلسلة",
                         "وصف المنتجات", "إعلان", "درس يومي",
                         "منشور عام"]
TEMPLATE_BODY_CHOICES = [
    ("توقيع وترقيم", TEMPLATE_EXAMPLE_BODY),
    ("توقيع فقط", "{title}\n\n{channel}\n#قناتي"),
    ("ترقيم فقط", "{title}\n\nمنشور {n} من {total}"),
    ("درس يومي", "{title}\n\nدرس {n} من {total} في {channel}\nالتاريخ: {date}"),
    ("إعلان", "{title}\n\nللطلب والاستفسار تواصل معنا.\n{channel}"),
    ("منتج", "{title}\n\nمتوفر الآن في {channel}\n#منتجات"),
]


async def show_template_name_choices(update, context):
    rows = [[InlineKeyboardButton(name, callback_data=f"tpl_name:{i}")
             for i, name in enumerate(TEMPLATE_NAME_CHOICES[start:start + 2], start)]
            for start in range(0, len(TEMPLATE_NAME_CHOICES), 2)]
    rows.append([InlineKeyboardButton(
        "أكتب اسمًا بنفسي (اختياري)", callback_data="tpl_name_type")])
    rows.append([InlineKeyboardButton("الرجوع",
                                      callback_data="templates")])
    await render(update, context,
        "إنشاء قالب جديد\n\nاختر اسم القالب بزر، وبعدها اختر نصه "
        "الجاهز. ما يحتاج تكتب شيئًا.",
        reply_markup=InlineKeyboardMarkup(rows))


async def show_template_body_choices(update, context):
    name = context.user_data.get("template_name", "قالب")
    rows = [[InlineKeyboardButton("أبني قالبي بالأزرار",
                                  callback_data="tpl_build")]]
    rows += [[InlineKeyboardButton(label, callback_data=f"tpl_body:{i}")]
             for i, (label, _body) in enumerate(TEMPLATE_BODY_CHOICES)]
    rows.append([InlineKeyboardButton("الرجوع",
                                      callback_data="tpl_add")])
    await render(update, context,
        f"اسم القالب: {name}\n\nاختر نصًا جاهزًا بزر، أو ابْنِ قالبك "
        "بنفسك بالأزرار: تضغط «العنوان» أو «القناة» فينضاف لمكانه، "
        "والبوت يعبّيه تلقائيًا عند النشر. ما تحتاج تكتب أقواسًا "
        "ولا تحفظ أي صيغة.",
        reply_markup=InlineKeyboardMarkup(rows))


async def show_template_builder(update, context, notice: str = ""):
    """Build a template by pressing buttons; typing own words is
    optional and appends to the draft. No braces are ever shown."""
    context.user_data["state"] = "template_build"
    parts = context.user_data.setdefault("template_parts", [])
    draft = display_template("".join(parts)).strip()
    rows = [[InlineKeyboardButton(name, callback_data=f"tpl_var:{i}")
             for i, (name, _desc) in
             enumerate(TEMPLATE_VARIABLES[start:start + 3], start)]
            for start in range(0, len(TEMPLATE_VARIABLES), 3)]
    rows.append([InlineKeyboardButton("سطر جديد",
                                      callback_data="tpl_newline"),
                 InlineKeyboardButton("حذف آخر إضافة",
                                      callback_data="tpl_undo")])
    rows.append([InlineKeyboardButton("حفظ القالب",
                                      callback_data="tpl_build_save")])
    rows.append([InlineKeyboardButton("الرجوع", callback_data="tpl_add")])
    text = ((notice + "\n\n") if notice else "") + (
        "ابْنِ قالبك بالأزرار\n\n"
        "اضغط زرًا فينضاف لمكانه في النص، والبوت يعبّيه بنفسه عند "
        "النشر. وتقدر تكتب كلامك بنفسك في أي وقت فينضاف بعد آخر "
        "شيء.\n\n"
        "قالبك الحين:\n" + (draft if draft else "(فارغ، اضغط زرًا للبدء)"))
    await render(update, context, text,
                 reply_markup=InlineKeyboardMarkup(rows))


TEMPLATE_BODY_MAX = 4096  # Telegram text limit; captions cap lower


async def save_template(update, context, body: str):
    uid = update.effective_user.id
    if len(body or "") > TEMPLATE_BODY_MAX:
        await render(update, context,
                     f"القالب طويل بزيادة ({len(body)} حرف، الحد "
                     f"{TEMPLATE_BODY_MAX}). قصّره ثم احفظه من جديد؛ "
                     "ما انحفظ شيء.",
                     reply_markup=back_markup("templates"))
        return
    # Server-side capacity, reserved atomically so parallel saves
    # cannot both pass; own templates only (isolation). Templates
    # above a lowered plan capacity stay; only adding waits.
    if not await _reserve("templates", uid, 1,
                          lambda: templates_capacity_left(uid)):
        lang = user_language(uid)
        await render(update, context, tr(
            lang,
            f"بلغت سعة قوالب خطتك: {own_template_count(uid)} من "
            f"{template_limit(uid)} قالبًا. قوالبك الحالية محفوظة "
            "كما هي، وإضافة قالب جديد تنتظر أن تحذف قالبًا أو "
            "ترقّي خطتك: الأساسية ما يصل إلى 20 قالبًا، "
            "والاحترافية 100، والفرق 500.",
            f"You reached your plan template capacity: "
            f"{own_template_count(uid)} of {template_limit(uid)}. "
            "Your existing templates stay as they are; adding a new "
            "one waits until you delete one or upgrade: Basic up to "
            "20 templates, Professional 100, Teams 500."),
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    tr(lang, "الاشتراك والترقية", "Upgrade plan"),
                    callback_data="plans")],
                [InlineKeyboardButton(
                    tr(lang, "الرجوع", "Back"),
                    callback_data="templates")]]))
        return
    try:
        doc = {"id": core.new_id("tpl_"),
               "name": str(context.user_data.get(
                   "template_name", "قالب"))[:64] or "قالب",
               "body": body, "added_by": uid,
               "created_at": core.iso(datetime.now(timezone.utc))}
        store.put("templates", doc["id"], doc)
    finally:
        _release("templates", uid, 1)
    clear_state(context)
    await show_templates(update, context, notice=(
        f"حفظت القالب: {doc['name']}\n"
        "لاستخدامه: افتحه من تحت واضغط «استخدام في منشور جديد»، "
        "أو اختره من «تطبيق قالب» أثناء الجدولة."))


def media_search_keywords(uid: int) -> list[str]:
    from collections import Counter
    counts = Counter()
    for item in store.list("media"):
        if not visible(item, uid, "added_by"):
            continue
        text = (item.get("caption") or
                (item.get("content") or {}).get("file_name") or "")
        for word in re.split(r"[^\w\u0600-\u06FF]+", text):
            if len(word) >= 3:
                counts[word] += 1
    return [w for w, _ in counts.most_common(12)]


async def show_media_search_choices(update, context):
    keywords = media_search_keywords(update.effective_user.id)
    context.user_data["media_keywords"] = keywords
    rows = [[InlineKeyboardButton(word, callback_data=f"media_query:{i}")
             for i, word in enumerate(keywords[start:start + 2], start)]
            for start in range(0, len(keywords), 2)]
    rows.append([InlineKeyboardButton("مسح البحث",
                                      callback_data="media_clear_search")])
    rows.append([InlineKeyboardButton(
        "أكتب كلمة بنفسي (اختياري)", callback_data="media_search_type")])
    rows.append([InlineKeyboardButton("الرجوع للمكتبة",
                                      callback_data="media")])
    await render(update, context,
        "بحث في المكتبة\n\n"
        + ("اختر كلمة من أوصاف وسائطك بزر، أو امسح البحث لعرض الكل."
           if keywords else
           "ما عندك أوصاف بعد. امسح البحث لعرض الكل، أو اكتب كلمة "
           "بنفسك إذا تبغى."),
        reply_markup=InlineKeyboardMarkup(rows))


MEDIA_CAPTION_CHOICES = ["درس", "إعلان", "منتج", "صورة قناة",
                         "منشور يومي"]


async def save_uploaded_media(update, context, content, caption):
    try:
        doc = save_media_item(content, caption,
                              update.effective_user.id)
    except ValueError:
        await render(update, context,
                     "مكتبة الوسائط ممتلئة لخطتك. احذف عناصر "
                     "قديمة أو رقّ خطتك.",
                     reply_markup=back_markup("media"))
        return
    await upload_to_storage(context, doc)
    clear_state(context)
    context.user_data.update({"media_filter": "all", "media_query": "",
                              "media_page": 1})
    await show_media(update, context, notice=(
        "حفظته في مكتبة الوسائط. افتحه من القائمة تحت لجدولته "
        "متى ما احتجته."))


def library_picker_items(uid: int) -> list[dict]:
    """Newest library items first, so numbering is stable and the
    most recent uploads are صورة 1, صورة 2... in picker and preview."""
    items = [m for m in store.list("media")
             if visible(m, uid, "added_by")]
    items.sort(key=lambda m: str(m.get("created_at") or ""),
               reverse=True)
    return items[:20]


def library_picker_screen(context, uid: int, mode: str):
    """(text, markup) for the library picker; shared by the panel and
    by preview-toggle updates of that panel."""
    lang = user_language(uid)
    items = library_picker_items(uid)
    labels = media_labels(items, user_timezone(uid), lang)
    if mode == "batch":
        selected = set(context.user_data.get("batch_media_selected", []))
        rows = [[InlineKeyboardButton(
            ("[x] " if m["id"] in selected else "[ ] ") + label,
            callback_data=f"batch_media_toggle:{m['id']}")]
            for m, label in zip(items, labels)]
        if items:
            rows.append([InlineKeyboardButton(
                tr(lang, "معاينة العناصر بصورها",
                   "Preview items with images"),
                callback_data="media_preview:batch")])
        rows.append([InlineKeyboardButton(
            tr(lang, f"تم، أضف المحدد ({len(selected)})",
               f"Done, add selected ({len(selected)})"),
            callback_data="batch_media_done")])
        rows.append([InlineKeyboardButton(
            tr(lang, "الرجوع", "Back"), callback_data="back:batch")])
        text = tr(lang,
                  "اختر من مكتبة الوسائط بزر، ثم اضغط تم. العناصر "
                  "مرقمة (صورة 1، صورة 2) مع وقت إضافتها، وزر "
                  "المعاينة يرسلها بصورها نفسها بنفس الأرقام.",
                  "Pick from the media library, then tap Done. Items "
                  "are numbered (Photo 1, Photo 2) with their added "
                  "time, and Preview sends them as actual images "
                  "with the same numbers.")
    else:
        rows = [[InlineKeyboardButton(
            label, callback_data=f"sched_media_pick:{m['id']}")]
            for m, label in zip(items, labels)]
        if items:
            rows.append([InlineKeyboardButton(
                tr(lang, "معاينة العناصر بصورها",
                   "Preview items with images"),
                callback_data="media_preview:sched")])
        rows.append([InlineKeyboardButton(
            tr(lang, "الرجوع", "Back"), callback_data="schedule")])
        text = tr(lang,
                  "اختر منشورًا من مكتبة الوسائط بزر. العناصر مرقمة "
                  "(صورة 1، صورة 2) مع وقت إضافتها، وزر المعاينة "
                  "يرسلها بصورها نفسها بنفس الأرقام.",
                  "Pick a post from the media library. Items are "
                  "numbered (Photo 1, Photo 2) with their added "
                  "time, and Preview sends them as actual images "
                  "with the same numbers.")
    if not items:
        text += tr(lang,
                   "\nمكتبتك فاضية بعد، ارفع وسائط أولًا من مكتبة "
                   "الوسائط.",
                   "\nYour library is empty; upload media first.")
    return text, InlineKeyboardMarkup(rows)


async def show_library_picker(update, context, mode: str,
                              notice: str = "", fresh: bool = False):
    """Pick existing library media with buttons (schedule or batch)."""
    text, markup = library_picker_screen(
        context, update.effective_user.id, mode)
    if notice:
        text = notice + "\n\n" + text
    await render(update, context, text, reply_markup=markup,
                 fresh=fresh)


async def send_library_previews(update, context, mode: str):
    """Send each shown item itself (photo/video/file) with its
    numbered label as caption and a select/open button under it, so
    same-day items without captions are told apart by sight. The
    picker/library panel is re-sent below the previews."""
    uid = update.effective_user.id
    lang = user_language(uid)
    if mode == "library":
        data = context.user_data
        items = [m for m in store.list("media")
                 if visible(m, uid, "added_by")]
        items = filter_media(items, data.get("media_filter", "all"),
                             data.get("media_query", ""),
                             int(data.get("media_page", 1) or 1))["items"]
    else:
        items = library_picker_items(uid)
    labels = media_labels(items, user_timezone(uid), lang)
    selected = set(context.user_data.get("batch_media_selected", []))
    senders = {"photo": "send_photo", "video": "send_video",
               "animation": "send_animation",
               "audio": "send_audio", "voice": "send_voice",
               "document": "send_document"}
    sent = failed = 0
    for m, label in zip(items, labels):
        content = m.get("content") or {}
        sender = getattr(context.bot,
                         senders.get(content.get("type"), ""), None)
        if sender is None or not content.get("file_id"):
            failed += 1
            continue
        name = label.split("|")[0].strip()  # صورة 1 / Photo 1
        if mode == "batch":
            button = InlineKeyboardButton(
                ("[x] " if m["id"] in selected else "[ ] ")
                + tr(lang, f"اختيار {name}", f"Select {name}"),
                callback_data=f"batch_media_toggle_preview:{m['id']}")
        elif mode == "sched":
            button = InlineKeyboardButton(
                tr(lang, f"اختيار {name}", f"Select {name}"),
                callback_data=f"sched_media_pick:{m['id']}")
        else:
            button = InlineKeyboardButton(
                tr(lang, f"فتح {name}", f"Open {name}"),
                callback_data=f"media:{m['id']}")
        caption = label
        full_caption = " ".join(
            core.strip_emojis(str(m.get("caption") or "")).split())
        if full_caption and full_caption not in label:
            caption = f"{label}\n{full_caption[:300]}"
        try:
            await sender(update.effective_chat.id,
                         content["file_id"], caption=caption[:1024],
                         reply_markup=InlineKeyboardMarkup([[button]]))
            sent += 1
        except TelegramError:
            failed += 1
    notice = tr(lang,
                f"المعاينة فوق: {sent} عنصر بصورته وزر اختياره "
                "تحته، مرقمة بنفس أرقام الأزرار تحت.",
                f"Previews above: {sent} item(s) as actual images "
                "with a select button under each, numbered like "
                "the buttons below.")
    if failed:
        notice += tr(lang,
                     f" تعذّر إرسال {failed} عنصر (ملفه غير متاح "
                     "للبوت الآن)، وزرّه تحت باقٍ للاختيار.",
                     f" {failed} item(s) could not be sent (file "
                     "unavailable to the bot); their buttons below "
                     "still work.")
    if mode == "library":
        await show_media(update, context, notice=notice, fresh=True)
    else:
        await show_library_picker(update, context, mode,
                                  notice=notice, fresh=True)


def link_source_choices(context) -> list:
    ch = context.user_data.get("channel") or {}
    choices = []
    if ch.get("username"):
        choices.append(("channel", "رابط قناتي",
                        "https://t.me/" + ch["username"].lstrip("@")))
    choices += [
        ("kahrabidia", "قناة كهربيديا", "https://t.me/Kahrabidia"),
        ("idioms", "قناة الإيديومز", "https://t.me/EnglishIdiomDaily"),
        ("site", "موقع كهربيديا", "https://kahrabidia.com"),
    ]
    if contact_url():
        choices.append(("contact", "رابط التواصل معي", contact_url()))
    if ads_url() and ads_url() != contact_url():
        choices.append(("ads", "رابط الإعلانات", ads_url()))
    if guide_channel_url():
        choices.append(("guide", "قناة الشرح والتحديثات",
                        guide_channel_url()))
    return choices


async def show_link_choices(update, context, key: str):
    label = dict(core.PRESET_BUTTONS).get(key, "")
    context.user_data.update({"state": "sched_button_link",
                              "preset_key": key})
    rows = [[InlineKeyboardButton(text, callback_data=f"btn_link:{src}")]
            for src, text, _url in link_source_choices(context)]
    rows.append([InlineKeyboardButton(
        "أكتب رابطًا بنفسي (اختياري)", callback_data="btn_link:type")])
    rows.append([InlineKeyboardButton("الرجوع لاختيار الأزرار",
                                      callback_data="btn:edit")])
    await render(update, context,
        f"اخترت زر «{label}».\nاختر الرابط اللي يفتحه بزر، "
        "ما يحتاج تكتبه.",
        reply_markup=InlineKeyboardMarkup(rows))


async def apply_post_button(update, context, rows):
    uid = update.effective_user.id
    cap = max_post_buttons(uid)
    existing = (context.user_data.get("buttons") or []
                if context.user_data.get("buttons_building") else [])
    total = sum(len(r) for r in existing) + sum(len(r) for r in rows)
    if total > cap:
        await render(update, context,
            f"خطتك تسمح بـ {cap} زر رابط تحت المنشور"
            + ("، والأساسية فأعلى ما يصل إلى 4 أزرار. رقّ من شاشة الاشتراك."
               if cap == 1 else "."),
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("الاشتراك والترقية",
                                      callback_data="plans")],
                [InlineKeyboardButton("الرجوع",
                                      callback_data="btn:edit")]]))
        return
    context.user_data["buttons"] = existing + rows
    await preview_buttons(update, context)


# ---------------------------------------------------------------- callbacks
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Tap entry point: ack first, prefetch in parallel, then handle.

    The ack task is created before anything else and the prefetch
    await immediately yields, so Telegram stops the button spinner
    without waiting for Firestore or the next screen. join_check
    answers itself with an alert, so it is not acked here."""
    query = update.callback_query
    data = query.data or ""
    head = data.split(":")[0]
    started = time.monotonic()
    hits0 = getattr(store, "hits", 0)
    misses0 = getattr(store, "misses", 0)
    ack_task = None
    if data != "join_check":
        async def _ack():
            try:
                await query.answer()
            except TelegramError:
                pass
        app = getattr(context, "application", None)
        ack_task = (app.create_task(_ack()) if app is not None
                    else asyncio.create_task(_ack()))
    token = _TAP_CACHE.set(_new_tap_cache())
    try:
        if _record_ui_update(update, context):
            await _prefetch_tap(update.effective_user.id, head)
        elif ack_task is None and data != "join_check":
            # create_task discarded the ack (or unavailable): answer
            # the stale tap directly so its spinner still stops.
            try:
                await query.answer()
            except TelegramError:
                pass
        await _on_callback_inner(update, context)
        if ack_task is not None and not ack_task.done():
            # One loop turn so the ack actually starts sending even
            # when this tap needed no other await (stale tap).
            await asyncio.sleep(0)
    finally:
        _record_tap_stats(head, started, hits0, misses0)
        _TAP_CACHE.reset(token)


async def _on_callback_inner(update: Update,
                             context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    uid = update.effective_user.id
    data = query.data or ""
    is_current = _record_ui_update(update, context)
    if not is_current:
        # A newer command/screen already won; an old tap must never
        # reopen its screen (e.g. add-channel) over the newer one.
        # (Already acked by on_callback.)
        return
    # Ack already sent by on_callback before prefetch/handling.
    action_map = {"channels": "view", "schedule": "schedule",
                  "batch": "schedule", "media": "view",
                  "templates": "view", "pending": "view", "stats": "view",
                  "log": "view", "backup": "backup", "roles": "manage_roles",
                  "ch_add": "manage_channels", "tpl_add": "manage_templates",
                  "tpl_example": "manage_templates",
                  "media_add": "manage_media", "role_add": "manage_roles"}
    head = data.split(":")[0]
    if head in action_map and not allowed(uid, action_map[head]):
        await deny(update, context)
        return
    if data.startswith(("owner_", "ownl:", "ownc:")) \
            and user_role(uid) != "owner":
        await deny(update, context)
        return
    if uid not in OWNER_IDS:
        _gate = gate_message(uid)
        if _gate:
            await render(update, context, _gate)
            return
    await track_and_notify(update, context)
    if is_banned(uid):
        await show_banned(update, context)
        return
    if data.startswith("owner_") and data not in (
            "owner_dash", "owner_users", "owner_plans", "owner_stats",
            "owner_payments", "owner_codes", "owner_marketers",
            "owner_export_menu", "owner_alerts", "owner_broadcast") \
            and not data.startswith(("owner_users:", "owner_payments:",
                                     "owner_user:", "owner_code:")):
        invalidate_owner_snapshot()
    exempt = ("plans", "plan_detail", "plan_buy", "addon_detail",
              "addon_buy", "help", "help_guide", "features",
              "help_terms", "help_privacy", "legal", "legal_terms",
              "legal_privacy", "language", "lang", "settings", "set",
              "toggle", "appearance", "updates",
              "contact", "ads", "join_check", "dev", "discount_enter",
              "invite",
              "discount_clear", "discount_free_confirm",
              "discount_free_do")
    if head.startswith("owner_"):
        exempt = exempt + (head,)
    if head == "join_check" and not is_unlimited(uid) and \
            not RATE_LIMITER.allow(f"join:{uid}", 5):
        await query.answer(tr(user_language(uid),
                              "هدّي شوي وحاول بعد دقيقة.",
                              "Slow down and try in a minute."),
                           show_alert=True)
        return
    if head in exempt and not is_unlimited(uid) and \
            not RATE_LIMITER.allow(f"exempt:{uid}", 60):
        await query.answer(tr(user_language(uid),
                              "هدّي شوي وحاول بعد دقيقة.",
                              "Slow down and try in a minute."),
                           show_alert=True)
        return
    if head not in exempt:
        if not await anti_spam_ok(update, context):
            return
        if not await ensure_access(update, context):
            return
    if data == "join_check":
        context.user_data.pop("_forced_ok_until", None)
        doc = store.get("users", str(uid)) or {}
        doc.pop("forced_verified_at", None)
        if doc:
            store.put("users", str(uid), doc)
        missing = []
        if core.needs_forced_join(user_plan(uid)):
            missing = await missing_forced_channels(context, uid)
        if missing:
            lang = user_language(uid)
            names = "، ".join(
                f"{ch['title']} (@{ch['username']})" for ch in missing)
            await query.answer(tr(lang,
                                  f"لم تشترك في: {names}",
                                  f"You have not joined: {names}"),
                               show_alert=True)
            await show_forced_join(update, context, missing,
                                   just_checked=True)
        else:
            await query.answer(tr(user_language(uid),
                                  "تم التحقق، أهلًا بك",
                                  "Verified, welcome"))
            if not (store.get("users", str(uid)) or {}).get("welcomed"):
                await show_welcome(update, context)
            else:
                await show_home(update, context)
    elif data == "welcome_start":
        if channels_for(uid):
            await start_schedule(update, context)
        else:
            await show_add_channel(update, context)
    elif data.startswith("dtp:"):
        parts = data.split(":")
        pick = context.user_data.setdefault(
            "dtp", {"target": "sched", "day": 1, "hour": 20, "minute": 0})
        action = parts[1] if len(parts) > 1 else ""
        if action == "day":
            pick["day"] = int(parts[2])
            await show_dtp_hour(update, context)
        elif action == "hour":
            pick["hour"] = int(parts[2])
            await show_dtp_minute(update, context)
        elif action == "min":
            pick["minute"] = int(parts[2])
            await show_dtp_confirm(update, context)
        elif action == "back_day":
            await show_dtp_day(update, context)
        elif action == "back_hour":
            await show_dtp_hour(update, context)
        elif action == "back_min":
            await show_dtp_minute(update, context)
        elif action == "confirm":
            await apply_datetime_picker(update, context)
        elif action == "type":
            # Typing stays available, only when explicitly chosen.
            target = pick.get("target")
            state = {"sched": "sched_when", "batch": "batch_config",
                     "post": "resched_when",
                     "bulk": "bulk_resched_when"}.get(target, "sched_when")
            context.user_data["state"] = state
            if target == "post":
                context.user_data["resched_post_id"] = pick.get("post_id", "")
            await render(update, context,
                "اكتب الوقت بنفسك (اختياري): بكرة 8 مساءً / "
                "2027-01-05 20:00 / +2h\n"
                "أو ارجع واختر بالأزرار.",
                reply_markup=back_markup("dtp:back_day"))
        else:  # cancel: back to the screen the picker came from
            target = pick.get("target")
            context.user_data.pop("dtp", None)
            if target == "batch":
                await batch_ask_config(update, context)
            elif target == "post":
                await post_reschedule_screen(
                    update, context, pick.get("post_id", ""))
            elif target == "bulk":
                await show_pending_bulk_when(
                    update, context, pick.get("mode", "selected"))
            else:
                await show_when(update, context)
    elif data.startswith("intp:"):
        _tag, target, raw_days = data.split(":", 2)
        days = max(1, min(30, int(raw_days)))
        if target == "batch":
            context.user_data["batch_interval"] = days
            await batch_confirm_screen(update, context)
        else:
            context.user_data["recurrence"] = (
                {"kind": "daily"} if days == 1
                else {"kind": "interval", "days": days})
            await ask_buttons(update, context)
    elif data == "ch_pick":
        await send_channel_picker(update, context)
    elif data == "grp_pick":
        await send_group_picker(update, context)
    elif data == "ch_type":
        context.user_data["state"] = "add_channel"
        await render(update, context,
            "أرسل معرف القناة أو المجموعة مثل @Kahrabidia "
            "أو حوّل رسالة منها.\n"
            "لازم البوت يكون أدمن فيها.",
            reply_markup=back_markup("ch_add"))
    elif data.startswith("role_pick:"):
        role = data.split(":", 1)[1]
        if not allowed(uid, "manage_roles") or role not in STORED_ROLES:
            await deny(update, context)
            return
        await send_user_picker(update, context, role)
    elif data.startswith("role_type:"):
        role = data.split(":", 1)[1]
        if not allowed(uid, "manage_roles") or role not in STORED_ROLES:
            await deny(update, context)
            return
        context.user_data.update({"state": "role_type",
                                  "role_choice": role})
        await render(update, context,
            "اكتب رقم المستخدم بنفسك (اختياري).",
            reply_markup=back_markup("role_add"))
    elif data.startswith("tpl_name:"):
        idx = int(data.split(":", 1)[1])
        context.user_data["template_name"] = TEMPLATE_NAME_CHOICES[idx]
        await show_template_body_choices(update, context)
    elif data == "tpl_name_type":
        context.user_data["state"] = "template_name"
        await render(update, context,
            "اكتب اسم القالب بنفسك (اختياري)، مثل: توقيع القناة.",
            reply_markup=back_markup("tpl_add"))
    elif data.startswith("tpl_body:"):
        idx = int(data.split(":", 1)[1])
        await save_template(update, context,
                            TEMPLATE_BODY_CHOICES[idx][1])
    elif data == "tpl_build":
        context.user_data["template_parts"] = []
        await show_template_builder(update, context)
    elif data.startswith("tpl_var:"):
        idx = int(data.split(":", 1)[1])
        name = TEMPLATE_VARIABLES[idx][0]
        parts = context.user_data.setdefault("template_parts", [])
        if parts and not parts[-1].endswith(("\n", " ")):
            parts.append(" ")
        parts.append("{" + name + "}")
        await show_template_builder(update, context)
    elif data == "tpl_newline":
        context.user_data.setdefault("template_parts", []).append("\n")
        await show_template_builder(update, context)
    elif data == "tpl_undo":
        parts = context.user_data.setdefault("template_parts", [])
        if parts:
            parts.pop()
        await show_template_builder(update, context)
    elif data == "tpl_build_save":
        body = "".join(context.user_data.get("template_parts", [])).strip()
        if not body:
            await show_template_builder(
                update, context,
                notice="القالب فارغ. اضغط زرًا مثل «العنوان» أولًا.")
        else:
            context.user_data.pop("template_parts", None)
            await save_template(update, context, body)
    elif data.startswith("media_query:"):
        keywords = context.user_data.get("media_keywords", [])
        idx = int(data.split(":", 1)[1])
        query = keywords[idx] if 0 <= idx < len(keywords) else ""
        context.user_data.update({"media_query": query, "media_page": 1})
        await show_media(update, context,
                         notice=f"نتائج البحث عن: {query}" if query else "")
    elif data == "media_search_type":
        context.user_data["state"] = "media_search"
        await render(update, context,
            "اكتب كلمة البحث بنفسك (اختياري)، مثل: المحرك.",
            reply_markup=back_markup("media_search"))
    elif data.startswith("media_caption:"):
        choice = data.split(":", 1)[1]
        content = context.user_data.get("pending_media_content")
        if not content:
            await show_media(update, context)
        elif choice == "type":
            context.user_data["state"] = "media_caption_type"
            await render(update, context,
                "اكتب وصف العنصر بنفسك (اختياري).",
                reply_markup=back_markup("media"))
        else:
            caption = ("" if choice == "none"
                       else MEDIA_CAPTION_CHOICES[int(choice)])
            await save_uploaded_media(update, context, content, caption)
    elif data == "sched_media":
        await show_library_picker(update, context, "sched")
    elif data.startswith("sched_media_pick:"):
        m = store.get("media", data.split(":", 1)[1])
        if not m or not visible(m, uid, "added_by"):
            await show_library_picker(update, context, "sched")
        else:
            context.user_data.update({"content": m["content"],
                                      "caption": m.get("caption", "")})
            await show_when(update, context, back_target="schedule")
    elif data == "batch_media":
        await show_library_picker(update, context, "batch")
    elif data.startswith("batch_media_toggle_preview:"):
        # Toggle from a preview image: update that image's button and
        # the picker panel below it, without stripping either.
        mid = data.split(":", 1)[1]
        selected = list(context.user_data.get("batch_media_selected", []))
        if mid in selected:
            selected.remove(mid)
        else:
            selected.append(mid)
        context.user_data["batch_media_selected"] = selected
        lang = user_language(uid)
        items = library_picker_items(uid)
        labels = media_labels(items, user_timezone(uid), lang)
        name = next((label.split("|")[0].strip()
                     for m, label in zip(items, labels)
                     if m["id"] == mid), "")
        try:
            await query.edit_message_reply_markup(
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton(
                        ("[x] " if mid in selected else "[ ] ")
                        + tr(lang, f"اختيار {name}",
                             f"Select {name}"),
                        callback_data=(
                            f"batch_media_toggle_preview:{mid}"))]]))
        except TelegramError:
            pass
        panel_id = context.user_data.get("_panel_message_id")
        panel_chat = context.user_data.get("_panel_chat_id")
        text, markup = library_picker_screen(context, uid, "batch")
        if panel_id and panel_chat is not None \
                and panel_id != query.message.message_id:
            try:
                await context.bot.edit_message_text(
                    text, chat_id=panel_chat, message_id=panel_id,
                    reply_markup=markup)
            except TelegramError:
                await show_library_picker(update, context, "batch",
                                          fresh=True)
        else:
            await show_library_picker(update, context, "batch",
                                      fresh=True)
    elif data.startswith("batch_media_toggle:"):
        mid = data.split(":", 1)[1]
        selected = list(context.user_data.get("batch_media_selected", []))
        if mid in selected:
            selected.remove(mid)
        else:
            selected.append(mid)
        context.user_data["batch_media_selected"] = selected
        await show_library_picker(update, context, "batch")
    elif data == "batch_media_done":
        items = context.user_data.setdefault("batch_items", [])
        for mid in context.user_data.pop("batch_media_selected", []):
            m = store.get("media", mid)
            if m and visible(m, uid, "added_by"):
                content = dict(m["content"])
                content["caption"] = m.get("caption", "")
                items.append(content)
        context.user_data["state"] = "batch_collect"
        await render(update, context,
            f"استلمت {len(items)}. أرسل الباقي أو أضف من المكتبة، "
            "أو اضغط زر «تم» تحت آخر رسالة.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    f"تم ({len(items)}) وجدّلها",
                    callback_data="batch_done"),
                 InlineKeyboardButton("أضف من مكتبة الوسائط",
                                      callback_data="batch_media")],
                [InlineKeyboardButton("الرجوع", callback_data="home")]]))
    elif data.startswith("btn_link:"):
        src = data.split(":", 1)[1]
        if src == "type":
            context.user_data["state"] = "sched_button_link"
            await render(update, context,
                "اكتب الرابط بنفسك (اختياري)، مثل:\n"
                "https://t.me/YourChannel",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton(
                        "الرجوع لاختيار الرابط",
                        callback_data="btn:edit")]]))
        else:
            urls = {key: url for key, _text, url
                    in link_source_choices(context)}
            await apply_post_button(
                update, context,
                core.preset_button(
                    context.user_data.get("preset_key", ""),
                    urls.get(src, "")))
    elif data.startswith("dev:"):
        await on_devtools_action(update, context, data.split(":", 1)[1])
    elif data == "owner_dash":
        await show_owner_dashboard(update, context)
    elif data.startswith("owner_group:"):
        await show_owner_group(update, context, data.split(":", 1)[1])
    elif data == "ownl:weekly":
        await owner_weekly_report(update, context)
    elif data == "ownl:backup":
        await owner_backup(update, context)
    elif data == "ownl:winback_confirm":
        await owner_winback(update, context)
    elif data == "ownl:winback_do":
        await owner_winback(update, context, confirm=True)
    elif data.startswith("ownl:"):
        _p = data.split(":")
        await show_owner_list(update, context, _p[1],
                              int(_p[2]) if len(_p) > 2 and
                              _p[2].isdigit() else 0)
    elif data == "churn:menu":
        await render(update, context,
                     "اختياري: ما سبب عدم التجديد؟",
                     reply_markup=InlineKeyboardMarkup(
                         [[InlineKeyboardButton(
                             t, callback_data=f"churn:{k}")]
                          for k, t in CHURN_REASONS] +
                         [[InlineKeyboardButton(
                             "الرجوع", callback_data="home")]]))
    elif data == "ownc:menu":
        await show_owner_controls(update, context)
    elif data.startswith("ownc:suspend_do:"):
        _p = data.split(":")
        await owner_suspend(update, context, int(_p[2]), int(_p[3]))
    elif data.startswith("ownc:suspend:"):
        await owner_suspend(update, context, int(data.split(":")[2]))
    elif data.startswith("ownc:"):
        _p = data.split(":")
        await owner_control_action(update, context, _p[1],
                                   _p[2] if len(_p) > 2 else "")
    elif data.startswith("churn:"):
        await churn_reason_chosen(update, context, data.split(":", 1)[1])
    elif data == "owner_export":
        await export_owner_stats(update, context)
    elif data.startswith("owner_users:"):
        try:
            page = int(data.split(":", 1)[1])
        except ValueError:
            page = 0
        await show_owner_users(update, context, page)
    elif data == "owner_plans":
        await show_owner_plans(update, context)
    elif data.startswith("owner_user:"):
        await show_owner_user_card(update, context,
                                   int(data.split(":")[1]))
    elif data == "owner_search":
        await show_owner_search(update, context)
    elif data.startswith("owner_grant_plan:"):
        _h, _uid, _plan = data.split(":")
        await show_owner_grant_days(update, context, int(_uid), _plan)
    elif data.startswith("owner_grant_confirm:"):
        _h, _uid, _plan, _days = data.split(":")
        await confirm_owner_grant(update, context, int(_uid), _plan,
                                  int(_days))
    elif data.startswith("owner_grant_do:"):
        _h, _uid, _plan, _days = data.split(":")
        await do_owner_grant(update, context, int(_uid), _plan,
                             int(_days))
    elif data.startswith("owner_grant:"):
        await show_owner_grant(update, context, int(data.split(":")[1]))
    elif data.startswith("owner_cancel_do:"):
        await do_owner_cancel_sub(update, context,
                                  int(data.split(":")[1]))
    elif data.startswith("owner_cancel_sub:"):
        await confirm_owner_cancel_sub(update, context,
                                       int(data.split(":")[1]))
    elif data.startswith("owner_ban_do:"):
        await do_owner_ban(update, context, int(data.split(":")[1]), True)
    elif data.startswith("owner_unban_do:"):
        await do_owner_ban(update, context, int(data.split(":")[1]),
                           False)
    elif data.startswith("owner_ban:"):
        await confirm_owner_ban(update, context,
                                int(data.split(":")[1]), True)
    elif data.startswith("owner_unban:"):
        await confirm_owner_ban(update, context,
                                int(data.split(":")[1]), False)
    elif data == "owner_stats":
        await show_owner_stats(update, context)
    elif data.startswith("owner_payments:"):
        await show_owner_payments(update, context,
                                  int(data.split(":")[1]))
    elif data == "owner_plan_stats":
        await show_owner_plan_stats(update, context)
    elif data == "owner_broadcast":
        await show_owner_broadcast(update, context)
    elif data.startswith("owner_bc_aud:"):
        await owner_broadcast_audience_chosen(
            update, context, data.split(":", 1)[1])
    elif data == "owner_bc_send":
        await do_owner_broadcast(update, context)
    elif data == "owner_alerts":
        await show_owner_alerts(update, context)
    elif data.startswith("owner_alert_toggle:"):
        await toggle_owner_alert(update, context,
                                 data.split(":", 1)[1])
    elif data == "owner_export_menu":
        await show_owner_export_menu(update, context)
    elif data == "owner_export_users":
        await export_owner_users(update, context)
    elif data.startswith("discount_enter:"):
        await show_discount_enter(update, context, data.split(":", 1)[1])
    elif data.startswith("discount_clear:"):
        await clear_discount(update, context, data.split(":", 1)[1])
    elif data.startswith("discount_free_confirm:"):
        await confirm_free_discount(update, context, data.split(":")[1])
    elif data.startswith("discount_free_do:"):
        await do_free_discount(update, context, data.split(":")[1])
    elif data == "owner_codes":
        await show_owner_codes(update, context)
    elif data == "owner_ref_new":
        await show_owner_ref_new(update, context)
    elif data == "owner_marketers":
        await show_owner_marketers(update, context)
    elif data == "owner_ref_identity_skip":
        if not _is_owner(update):
            await deny(update, context)
        else:
            _draft(context)["affiliate_username"] = ""
            _draft(context)["affiliate_user_id"] = ""
            context.user_data.pop("state", None)
            await show_code_type(update, context)
    elif data.startswith("owner_ref_comm_type:"):
        await owner_referral_commission_type(
            update, context, data.split(":", 1)[1])
    elif data.startswith("owner_ref_history:"):
        await show_referral_history(update, context,
                                    data.split(":", 1)[1])
    elif data.startswith("owner_ref_payout:"):
        await show_referral_payout(update, context,
                                   data.split(":", 1)[1])
    elif data.startswith("owner_ref_pay_partial:"):
        _code = data.split(":", 1)[1]
        if not _is_owner(update):
            await deny(update, context)
        else:
            context.user_data["state"] = f"owner_ref_pay_amount:{_code}"
            await render(update, context,
                         "اكتب مبلغ دفع العمولة الجزئي بالنجوم.",
                         reply_markup=back_markup(
                             f"owner_ref_payout:{_code}"))
    elif data.startswith("owner_ref_pay_confirm:"):
        _h, _code, _amount = data.split(":")
        await confirm_referral_payout(update, context, _code,
                                      int(_amount))
    elif data.startswith("owner_ref_pay_do:"):
        _h, _code, _amount = data.split(":")
        await do_referral_payout(update, context, _code, int(_amount))
    elif data == "owner_code_new":
        await show_owner_code_new(update, context)
    elif data == "owner_code_random":
        await owner_code_random(update, context)
    elif data == "owner_code_manual":
        await owner_code_manual(update, context)
    elif data.startswith("owner_code_type:"):
        await owner_code_type_chosen(update, context,
                                     data.split(":", 1)[1])
    elif data == "owner_code_plans_all":
        _draft(context)["plans"] = []
        await show_code_plans(update, context)
    elif data.startswith("owner_code_plan_toggle:"):
        _plan = data.split(":", 1)[1]
        _plans = _draft(context).setdefault("plans", [])
        if _plan in _plans:
            _plans.remove(_plan)
        else:
            _plans.append(_plan)
        await show_code_plans(update, context)
    elif data == "owner_code_plans_done":
        await show_code_total_limit(update, context)
    elif data.startswith("owner_code_total:"):
        _v = data.split(":", 1)[1]
        if _v == "custom":
            context.user_data["state"] = "owner_code_total"
            await render(update, context, "اكتب أقصى استخدام إجمالي.",
                         reply_markup=back_markup("owner_codes"))
        else:
            _draft(context)["total_limit"] = int(_v)
            await show_code_per_user(update, context)
    elif data.startswith("owner_code_per:"):
        _v = data.split(":", 1)[1]
        if _v == "custom":
            context.user_data["state"] = "owner_code_per"
            await render(update, context,
                         "اكتب أقصى استخدام لكل مستخدم.",
                         reply_markup=back_markup("owner_codes"))
        else:
            _draft(context)["per_user_limit"] = int(_v)
            await show_code_validity(update, context)
    elif data.startswith("owner_code_validity:"):
        _v = data.split(":", 1)[1]
        if _v == "custom":
            context.user_data["state"] = "owner_code_end_date"
            await render(update, context,
                         "اكتب تاريخ النهاية بصيغة 2027-01-31.",
                         reply_markup=back_markup("owner_codes"))
        elif _v == "keep":
            _draft(context)["keep_dates"] = True
            await show_code_min_price(update, context)
        elif _v == "none":
            _draft(context).pop("validity_days", None)
            _draft(context)["ends_at"] = ""
            await show_code_start(update, context)
        else:
            _draft(context)["validity_days"] = int(_v)
            _draft(context)["ends_at"] = ""
            await show_code_start(update, context)
    elif data.startswith("owner_code_start:"):
        _v = data.split(":", 1)[1]
        if _v == "custom":
            context.user_data["state"] = "owner_code_start_date"
            await render(update, context,
                         "اكتب تاريخ البداية بصيغة 2027-01-31.",
                         reply_markup=back_markup("owner_codes"))
        else:
            _draft(context)["starts_at"] = ""
            await show_code_min_price(update, context)
    elif data.startswith("owner_code_min:"):
        _v = data.split(":", 1)[1]
        if _v == "custom":
            context.user_data["state"] = "owner_code_min"
            await render(update, context,
                         "اكتب أقل سعر بالنجوم.",
                         reply_markup=back_markup("owner_codes"))
        else:
            _draft(context)["min_price"] = int(_v)
            await show_code_audience(update, context)
    elif data.startswith("owner_code_aud:"):
        _v = data.split(":", 1)[1]
        _draft(context)["audience"] = _v
        if _v == "specific":
            context.user_data["state"] = "owner_code_specific"
            await render(update, context,
                         "اكتب رقم المستخدم أو @username.",
                         reply_markup=back_markup("owner_codes"))
        else:
            await show_code_note(update, context)
    elif data.startswith("owner_code_note:"):
        _v = data.split(":", 1)[1]
        if _v == "write":
            context.user_data["state"] = "owner_code_note"
            await render(update, context, "اكتب الملاحظة الداخلية.",
                         reply_markup=back_markup("owner_codes"))
        else:
            _draft(context)["note"] = ""
            await show_code_preview(update, context)
    elif data == "owner_code_save":
        await save_owner_code(update, context)
    elif data.startswith("owner_code_edit:"):
        await owner_code_edit(update, context, data.split(":", 1)[1])
    elif data.startswith("owner_code_toggle:"):
        await owner_code_toggle(update, context, data.split(":", 1)[1])
    elif data.startswith("owner_code_delete_do:"):
        await do_owner_code_delete(update, context,
                                   data.split(":", 1)[1])
    elif data.startswith("owner_code_delete:"):
        await confirm_owner_code_delete(update, context,
                                        data.split(":", 1)[1])
    elif data.startswith("owner_code:"):
        await show_owner_code_detail(update, context,
                                     data.split(":", 1)[1])
    elif data == "plans":
        await show_plans(update, context)
    elif data == "freeze":
        await show_freeze(update, context)
    elif data.startswith("freeze_ch:"):
        await toggle_active_channel(
            update, context, data.split(":", 1)[1])
    elif data == "addons":
        await show_addons(update, context)
    elif data.startswith("invite:"):
        await show_invite(update, context,
                          back=data.split(":", 1)[1] or "plans")
    elif data.startswith("plan_detail:"):
        await show_plan_detail(update, context, data.split(":", 1)[1])
    elif data.startswith("plan_upgrade:"):
        plan_key = data.split(":", 1)[1]
        uid = update.effective_user.id
        upgrade = core.prorated_upgrade(subscription(uid), plan_key)
        if upgrade:
            await render(update, context,
                         f"حساب الترقية الفورية بشفافية:\n"
                         f"من {core.PLANS[upgrade['from']]['name']} "
                         f"إلى {core.PLANS[plan_key]['name']}\n"
                         f"الأيام الباقية: "
                         f"{upgrade['remaining_days']}\n"
                         f"فرق السعر الشهري: "
                         f"{core.PLANS[plan_key]['stars'] - core.PLANS[upgrade['from']]['stars']} نجمة\n"
                         f"تدفع الآن فقط: {upgrade['amount']} نجمة\n"
                         "تاريخ انتهاء اشتراكك لا يتغير.",
                         reply_markup=InlineKeyboardMarkup([
                             [InlineKeyboardButton(
                                 f"تأكيد الترقية - {upgrade['amount']} نجمة",
                                 callback_data=f"plan_upgrade_pay:{plan_key}")],
                             [InlineKeyboardButton(
                                 "الرجوع", callback_data="plans")]]))
    elif data.startswith("plan_upgrade_pay:"):
        plan_key = data.split(":", 1)[1]
        uid = update.effective_user.id
        upgrade = core.prorated_upgrade(subscription(uid), plan_key)
        if upgrade:
            await context.bot.send_invoice(
                chat_id=update.effective_chat.id,
                title=f"ترقية فورية إلى {core.PLANS[plan_key]['name']}",
                description=f"فرق السعر عن "
                            f"{upgrade['remaining_days']} يومًا "
                            "باقيًا فقط، والانتهاء لا يتغير.",
                payload=core.sign_invoice_payload(
                    f"upgrade:{plan_key}:{uid}:{upgrade['amount']}:"
                    f"{upgrade['expiry']}"),
                provider_token="", currency="XTR",
                prices=[LabeledPrice("ترقية فورية",
                                     upgrade["amount"])],
                start_parameter=f"upgrade-{plan_key}")
    elif data.startswith("plan_buy_year:"):
        plan_key = data.split(":", 1)[1]
        uid = update.effective_user.id
        info = core.PLANS.get(plan_key)
        if info and plan_key != "free" and not is_unlimited(uid):
            amount = core.YEARLY_STARS[plan_key]
            await context.bot.send_invoice(
                chat_id=update.effective_chat.id,
                title=f"اشتراك سنوي {info['name']}",
                description=f"365 يوم بسعر يعادل 10 شهور "
                            f"({amount} نجمة بدل "
                            f"{info['stars'] * 12}).",
                payload=core.sign_invoice_payload(
                    f"sub:{plan_key}:{uid}:year"),
                provider_token="",
                currency="XTR",
                prices=[LabeledPrice("اشتراك سنوي", amount)],
                start_parameter=f"sub-{plan_key}-year")
    elif data == "gift_buy":
        uid = update.effective_user.id
        rows = [[InlineKeyboardButton(
            f"إهداء الأساسية - {core.PLANS['basic']['stars']} نجمة",
            callback_data="gift_buy:basic")],
            [InlineKeyboardButton(
                f"إهداء الاحترافية - {core.PLANS['pro']['stars']} نجمة",
                callback_data="gift_buy:pro")],
            [InlineKeyboardButton("الرجوع", callback_data="plans")]]
        await render(update, context,
                     "اشتر اشتراكًا لغيرك بالنجوم ويصلك كود هدية "
                     "آمن يستخدم مرة واحدة فقط. لا استرداد بعد "
                     "استبدال الكود.",
                     reply_markup=InlineKeyboardMarkup(rows))
    elif data.startswith("gift_buy:"):
        plan_key = data.split(":", 1)[1]
        uid = update.effective_user.id
        info = core.PLANS.get(plan_key)
        if info and plan_key in ("basic", "pro", "teams", "agency"):
            await context.bot.send_invoice(
                chat_id=update.effective_chat.id,
                title=f"هدية اشتراك {info['name']}",
                description="كود هدية يستخدم مرة واحدة لتفعيل "
                            "الاشتراك لمن تهديه.",
                payload=core.sign_invoice_payload(
                    f"gift:{plan_key}:{uid}:{info['stars']}"),
                provider_token="", currency="XTR",
                prices=[LabeledPrice("هدية اشتراك",
                                     info["stars"])],
                start_parameter=f"gift-{plan_key}")
    elif data == "gift_redeem":
        context.user_data["state"] = "gift_redeem"
        await render(update, context,
                     "اكتب كود الهدية الذي وصلك.",
                     reply_markup=back_markup("plans"))
    elif data == "loyalty":
        uid = update.effective_user.id
        doc = store.get("loyalty", str(uid)) or {}
        points = core.safe_int(doc.get("points") or 0)
        rows = [[InlineKeyboardButton(
            "تحويل 100 نقطة إلى 50 طلبًا ذكيًا",
            callback_data="loyalty_convert")],
            [InlineKeyboardButton("الرجوع", callback_data="plans")]]
        await render(update, context,
                     f"نقاط ولائك: {points} نقطة.\n"
                     "كل شهر اشتراك مدفوع يكسبك نقاطًا بحد أقصى "
                     "100 نقطة شهريًا، و100 نقطة تتحول إلى 50 "
                     "طلبًا ذكيًا. النقاط لا تتحول لنجوم ولا "
                     "تنتقل لحساب آخر.",
                     reply_markup=InlineKeyboardMarkup(rows))
    elif data == "loyalty_convert":
        uid = update.effective_user.id
        doc = store.get("loyalty", str(uid)) or {"id": str(uid),
                                                 "points": 0}
        def _convert(current):
            loy = current[("loyalty", str(uid))] or {
                "id": str(uid), "points": 0, "ledger": []}
            if core.safe_int(loy.get("points")) < 100:
                return {}, False
            loy["points"] = core.safe_int(loy.get("points")) - 100
            loy["ledger"] = list(loy.get("ledger") or []) + [
                {"change": -100, "reason": "convert_ai50",
                 "at": core.iso(datetime.now(timezone.utc))}]
            addons = current[("addons", str(uid))] or {
                "id": str(uid), "user_id": uid,
                "extra_channels": 0, "posts_balance": 0,
                "ai_balance": 0, "purchases": []}
            addons["ai_balance"] = core.safe_int(
                addons.get("ai_balance")) + 50
            return {("loyalty", str(uid)): loy,
                    ("addons", str(uid)): addons}, True
        if store.transact_docs(
                [("loyalty", str(uid)), ("addons", str(uid))],
                _convert):
            await render(update, context,
                         "حوّلت 100 نقطة إلى 50 طلبًا ذكيًا.",
                         reply_markup=back_markup("plans"))
        else:
            await render(update, context,
                         "نقاطك أقل من 100، أكمل اشتراكك لتجميعها.",
                         reply_markup=back_markup("plans"))
    elif data == "setup_service":
        if not core.SETUP_SERVICE_VISIBLE:
            await show_plans(update, context)
            return
        uid = update.effective_user.id
        await context.bot.send_invoice(
            chat_id=update.effective_chat.id,
            title="خدمة إعداد قناة كاملة",
            description="إعداد حماية وجدولة وقوالب لقناتك مرة "
                        "واحدة، مع متابعة حالة الطلب داخل البوت.",
            payload=core.sign_invoice_payload(
                f"setup:{uid}:{core.SETUP_SERVICE_STARS}"),
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice("إعداد قناة كاملة",
                                 core.SETUP_SERVICE_STARS)],
            start_parameter="setup-service")
    elif data.startswith("plan_buy:"):
        await buy_plan(update, context, data.split(":", 1)[1])
    elif data.startswith("addon_detail:"):
        await show_addon_detail(update, context, data.split(":", 1)[1])
    elif data.startswith("addon_buy:"):
        await buy_addon(update, context, data.split(":", 1)[1])
    elif data == "features":
        await show_features(update, context)
    elif data.startswith("features:"):
        await show_feature_category(
            update, context, data.split(":", 1)[1])

    elif data == "guide_search":
        context.user_data["state"] = "guide_search"
        await render(update, context,
                     "اكتب كلمة من الشرح الذي تبحث عنه، مثل: "
                     "جدولة أو حماية أو اشتراك.",
                     reply_markup=back_markup("help"))
    elif data == "diagnose":
        uid = update.effective_user.id
        channels = [c for c in store.list("channels")
                    if c.get("added_by") == uid]
        lines = ["تشخيص تلقائي لحسابك:", "",
                 f"الخطة: {core.PLANS[user_plan(uid)]['name']}",
                 f"قنواتك المسجلة: {len(channels)}"]
        for ch in channels[:5]:
            lines.append(
                f"- {ch.get('title')}: الحماية "
                f"{'مفعّلة' if ch.get('protection_on') else 'معطّلة'}"
                f" | الجدولة "
                f"{'موقوفة مؤقتًا' if ch.get('paused') else 'تعمل'}")
        if not channels:
            lines.append("لا قناة مسجلة بعد. أضف قناتك من زر "
                         "القنوات واجعل البوت مشرفًا فيها.")
        lines.append("")
        lines.append("إن بقيت المشكلة تواصل مع الدعم على حساب "
                     "المالك من شاشة المساعدة.")
        await render(update, context, "\n".join(lines),
                     reply_markup=back_markup("help"))
    elif data == "tour":
        await render(update, context,
                     "جولة تعريفية حتى أول منشور:\n\n"
                     "1. أضف قناتك من زر القنوات واجعل البوت "
                     "مشرفًا فيها.\n"
                     "2. اضغط جدولة منشور واختر القناة.\n"
                     "3. اكتب المحتوى واختر الوقت.\n"
                     "4. راجع المعاينة ثم أكد الجدولة.\n\n"
                     "أو اكتب طلبك مباشرة هنا وسينفذه البوت.",
                     reply_markup=InlineKeyboardMarkup([
                         [InlineKeyboardButton(
                             "ابدأ بإضافة قناة",
                             callback_data="channels")],
                         [InlineKeyboardButton(
                             "الرجوع", callback_data="help")]]))
    elif data == "service_status":
        age = None
        try:
            import time as _time
            age = _time.monotonic() - _LAST_SCHEDULER_TICK \
                if _LAST_SCHEDULER_TICK else None
        except Exception:
            age = None
        await render(update, context,
                     "حالة الخدمة:\n"
                     f"البوت: يعمل\n"
                     f"المجدول: {'يعمل' if age is not None and age < 120 else 'يتحقق'}\n"
                     f"التخزين: {store.backend}\n"
                     "ساعات الدعم: يوميًا من 9 صباحًا إلى "
                     "11 مساءً بتوقيت السعودية، وخارجها يصلك "
                     "رد تلقائي بموعد الرد.\n\nقيّم الدعم:",
                     reply_markup=InlineKeyboardMarkup([
                         [InlineKeyboardButton(
                             str(n),
                             callback_data=f"support_rate:{n}")
                          for n in range(1, 6)],
                         [InlineKeyboardButton(
                             "الرجوع", callback_data="help")]]))
    elif data.startswith("support_rate:"):
        uid = update.effective_user.id
        score = core.safe_int(data.split(":", 1)[1])
        if not 1 <= score <= 5:
            await render(update, context,
                         "التقييم من 1 إلى 5 فقط.",
                         reply_markup=back_markup("help"))
            return
        store.put("support_tickets", f"rate-{uid}",
                  {"id": f"rate-{uid}", "user_id": uid,
                   "type": "rating", "score": str(score),
                   "at": core.iso(datetime.now(timezone.utc))})
        await render(update, context,
                     "شكرًا لتقييمك الدعم.",
                     reply_markup=back_markup("help"))
    elif data == "help":
        await show_help(update, context)
    elif data == "help_guide":
        await show_help_guide(update, context)
    elif data == "legal":
        await show_legal(update, context)
    elif data in ("legal_terms", "help_terms"):
        await show_terms(update, context)
    elif data in ("legal_privacy", "help_privacy"):
        await show_privacy(update, context)
    elif data == "language":
        await show_language(update, context)
    elif data.startswith("lang:"):
        await set_language(update, context, data.split(":", 1)[1])
    elif data == "ai":
        await show_ai(update, context)
    elif data == "ai_ask":
        await ai_ask(update, context)
    elif data == "direct_text_request":
        text = context.user_data.pop("direct_text", "")
        if text:
            await ai_request_received(update, context, text)
        else:
            await ai_ask(update, context)
    elif data == "direct_media_describe":
        content = context.user_data.pop("direct_media_content", None)
        if content:
            lang = user_language(uid)
            await ai_photo_received(update, context, content, tr(
                lang,
                "انشرها في قناتي الحين واكتب وصفًا مناسبًا من "
                "محتواها مع هاشتاقات مناسبة",
                "Publish it in my channel now with a fitting "
                "caption from its content and suitable hashtags"))
        else:
            await show_ai(update, context)
    elif data == "direct_media_request":
        content = context.user_data.pop("direct_media_content", None)
        if content:
            context.user_data.update({
                "state": "ai_photo_text",
                "ai_photo_content": content})
            await render(update, context, tr(
                user_language(uid),
                "اكتب طلبك في رسالة: في أي قناة ومتى أنشرها؟ "
                "مثل: انشرها في قناتي بكرة 8 مساءً واكتب الوصف "
                "المناسب.",
                "Write your request: which channel and when?"),
                reply_markup=back_markup("ai"))
        else:
            await show_ai(update, context)
    elif data == "smart_undo_confirm":
        _tid = context.user_data.pop("smart_undo", None)
        if _tid:
            await restore_trash(update, context, _tid)
        else:
            await show_ai(update, context)
    elif data.startswith("smart_forward:"):
        _content = context.user_data.pop("smart_forward", None)
        _channels = ai_own_channels(uid)
        if _content and _channels and await limit_hit(
                update, context, "posts", adding=1):
            return
        if _content and _channels:
            _day = int(data.split(":", 1)[1])
            _when = core.now_tz(user_timezone(uid)).replace(
                hour=20, minute=0, second=0, microsecond=0) \
                + timedelta(days=_day)
            if _when <= core.now_tz(user_timezone(uid)):
                _when += timedelta(days=1)
            _post = {"id": core.new_id(), "channel_doc":
                     _channels[0]["id"], "created_by": uid,
                     "content": _content,
                     "caption": _content.get("caption") or "",
                     "scheduled_at": core.iso(_when),
                     "status": "pending"}
            store.put("posts", _post["id"], _post)
            await show_pending(update, context, notice=tr(
                user_language(uid),
                "جدولت الرسالة المحولة في «"
                + (_channels[0].get("title") or "") + "».",
                "Forwarded message scheduled."))
        else:
            await show_ai(update, context, notice=tr(
                user_language(uid),
                "ما عندك قناة مضافة أجدول فيها.",
                "No channel added yet."))
    elif data == "smart_bulk_cancel":
        _ids = context.user_data.pop("smart_bulk_cancel", [])
        _own = [x for x in ai_own_pending(uid)
                if x["id"] in _ids]
        if _own:
            trash_posts(_own, uid)
        await show_pending(update, context, notice=tr(
            user_language(uid),
            f"ألغيت {len(_own)} منشور مجدول، وهي في سلة "
            "المحذوفات 7 أيام.",
            f"Cancelled {len(_own)} scheduled posts."))
    elif data.startswith("smart_reply_act:"):
        _act = context.user_data.pop("smart_reply_act", None)
        if _act and data.split(":", 1)[1] == _act["kind"]:
            _ch = store.get("channels", _act["channel_doc"])
            if _ch and _ch.get("added_by") == uid:
                try:
                    if _act["kind"] == "delete":
                        await context.bot.delete_message(
                            _ch["chat_id"], _act["message_id"])
                    else:
                        await context.bot.pin_chat_message(
                            _ch["chat_id"], _act["message_id"])
                    await show_ai(update, context, notice=tr(
                        user_language(uid), "تم.",
                        "Done."))
                    return
                except Exception:
                    pass
        await show_ai(update, context, notice=tr(
            user_language(uid),
            "ما قدرت أنفذ على ذي الرسالة؛ تأكد إنها في قناتك "
            "والبوت أدمن فيها.",
            "Could not act on that message."))
    elif data.startswith("smart_clarify:"):
        _pending = context.user_data.pop("smart_clarify", None)
        _idx = data.split(":", 1)[1]
        if _pending and _idx.isdigit() and int(_idx) < len(
                _pending["options"]):
            await ai_request_received(
                update, context, _pending["request"] + " — "
                + _pending["options"][int(_idx)])
        else:
            await show_ai(update, context)
    elif data.startswith("smart_suggest:"):
        _reqs = context.user_data.pop("smart_suggestions", [])
        _idx = data.split(":", 1)[1]
        if _idx.isdigit() and int(_idx) < len(_reqs):
            await ai_request_received(update, context,
                                      _reqs[int(_idx)])
        else:
            await show_ai(update, context)
    elif data == "smart_voice_confirm":
        _content = context.user_data.pop("smart_voice", None)
        if not _content:
            await show_ai(update, context)
            return
        _remaining = ai_credits_remaining(uid)
        if _remaining is not None and _remaining < 2:
            await show_exhausted(
                update, context, user_language(uid))
            return
        try:
            _media = await _download_photo(
                context, _content["file_id"],
                _content.get("type", "voice"))
            _text = await asyncio.to_thread(
                ai_assistant.transcribe_voice, _media)
        except Exception:
            await show_ai(update, context, notice=tr(
                user_language(uid),
                "ما قدرت أفرّغ الصوت. ما خصمت شيئًا.",
                "Could not transcribe. Nothing charged."))
            return
        # Total voice cost is 2: 1 transcription now + 1 prepaid
        # toward the request itself, so exactly-2 balance works.
        ai_record_request(uid, credits=1, feature="voice_request")
        context.user_data["ai_credit_prepaid"] = 1
        await render(update, context, tr(
            user_language(uid), "سمعت طلبك كذا:\n\n",
            "I heard:\n\n") + _text,
            reply_markup=back_markup("ai"))
        await ai_request_received(update, context, _text)
    elif data == "ai_confirm":
        _plan = context.user_data.get("ai_plan") or {}
        context.user_data.pop("ai_execute_failed", None)
        await ai_execute(update, context)
        _sugs = [] if context.user_data.pop(
            "ai_execute_failed", None) else smart_words.suggestions(
            _plan, user_language(uid))
        if _sugs:
            context.user_data["smart_suggestions"] = [
                _r for _l, _r in _sugs]
            await context.bot.send_message(
                update.effective_chat.id, tr(
                    user_language(uid), "تبغى أكمل؟",
                    "Want me to continue?"),
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton(
                        _l, callback_data=f"smart_suggest:{_i}")]
                     for _i, (_l, _r) in enumerate(_sugs)]))
    elif data.startswith("pack5_cond:"):
        _parts = data.split(":")
        await pack5_actions.conditional_choice(
            bot_module(), update, context, _parts[1],
            int(_parts[2]) if len(_parts) > 2
            and _parts[2].isdigit() else -1)
    elif data.startswith("contest_announce:"):
        await contest_ads_actions.announce_winner(
            bot_module(), update, context,
            data.split(":", 1)[1])
    elif data.startswith("ai_idea:"):
        ideas = context.user_data.get("ai_ideas") or []
        index = int(data.split(":", 1)[1])
        if 1 <= index <= len(ideas):
            context.user_data["state"] = "ai_request"
            await ai_request_received(
                update, context,
                f"اكتب منشورًا كاملًا عن: {ideas[index - 1]}")
        else:
            await show_ai(update, context)
    elif data == "trash":
        await show_trash(update, context)
    elif data.startswith("trash_restore:"):
        await restore_trash(update, context, data.split(":", 1)[1])
    elif data.startswith("pre_postpone:"):
        post = store.get("posts", data.split(":", 1)[1])
        if post and post.get("created_by") == uid:
            when = core.parse_iso(post["scheduled_at"]) \
                + timedelta(hours=1)
            post["scheduled_at"] = core.iso(when)
            post["pre_alert_sent"] = False
            store.put("posts", post["id"], post)
        await show_pending(update, context, notice=tr(
            user_language(uid), "أجلت المنشور ساعة.",
            "Postponed by one hour."))
    elif data.startswith("pre_cancel:"):
        post = store.get("posts", data.split(":", 1)[1])
        if post and post.get("created_by") == uid:
            trash_posts([post], uid)
        await show_pending(update, context, notice=tr(
            user_language(uid),
            "ألغيت المنشور، وهو في سلة المحذوفات 7 أيام.",
            "Cancelled; it is in Trash for 7 days."))
    elif data.startswith("ch_stats_more:"):
        await show_channel_stats(update, context,
                                 data.split(":", 1)[1],
                                 details=True)
    elif data.startswith("ch_stats_export:"):
        await export_channel_stats(update, context,
                                   data.split(":", 1)[1])
    elif data.startswith("ch_stats_sections:"):
        await show_stats_sections(update, context,
                                  data.split(":", 1)[1])
    elif data.startswith("ch_stats_sec:"):
        _p = data.split(":")
        _ch = store.get("channels", _p[2])
        if _ch and _ch.get("added_by") == uid:
            _vis = list(_ch.get("stats_sections")
                        or stats_flex.SECTIONS)
            if _p[1] in _vis:
                _vis.remove(_p[1])
            else:
                _vis.append(_p[1])
            _ch["stats_sections"] = _vis
            store.put("channels", _p[2], _ch)
        await show_stats_sections(update, context, _p[2])
    elif data.startswith("ch_stats_act:"):
        _pending = context.user_data.pop("stats_pending", None)
        _ch = store.get("channels", data.split(":", 1)[1])
        if _pending and _ch and _ch.get("added_by") == uid:
            await _apply_stats_pending(
                update, context, _ch, _pending,
                user_language(uid))
        else:
            await show_channel_stats(update, context,
                                     data.split(":", 1)[1])
    elif data == "ch_stats_confirm":
        _confirm = context.user_data.pop("stats_confirm", None)
        _lang = user_language(uid)
        if _confirm:
            _ch = store.get("channels", _confirm["ch_id"])
            if _ch and _ch.get("added_by") == uid:
                _log = _views_log(_ch)
                for _entry in _log:
                    if _entry.get("at") == _confirm.get("at"):
                        if _confirm["action"] == "correct":
                            _entry["value"] = int(
                                _confirm["value"])
                        else:
                            _log.remove(_entry)
                        break
                _ch["views_log"] = _log
                store.put("channels", _ch["id"], _ch)
                await show_channel_stats(
                    update, context, _ch["id"], notice=tr(
                        _lang,
                        "صححت التسجيل." if _confirm["action"]
                        == "correct" else "حذفت التسجيل.",
                        "Record corrected."
                        if _confirm["action"] == "correct"
                        else "Record deleted."))
            else:
                await render(update, context, tr(
                    _lang, "القناة غير موجودة.",
                    "Channel not found."),
                    reply_markup=back_markup("channels"))
    elif data == "ch_stats_cancel":
        _confirm = context.user_data.pop("stats_confirm", None)
        if _confirm:
            await show_channel_stats(update, context,
                                     _confirm["ch_id"])
    elif data.startswith("ch_views_kind:"):
        _p = data.split(":")
        context.user_data["state"] = f"views_input:{_p[1]}:{_p[2]}"
        await render(update, context, tr(
            user_language(uid),
            "اكتب عدد المشاهدات رقمًا فقط، مثل: 5000",
            "Write the views count as a number only, e.g. 5000"),
            reply_markup=back_markup(f"ch_views:{_p[2]}",
                                     tr(user_language(uid),
                                        "الرجوع", "Back")))
    elif data.startswith("ch_views:"):
        await show_views_record_prompt(update, context,
                                       data.split(":", 1)[1])
    elif data.startswith("ch_stats:"):
        await show_channel_stats(update, context,
                                 data.split(":", 1)[1])
    elif data.startswith("ai_link_ch:"):
        await ai_link_schedule(update, context,
                               data.split(":", 1)[1])
    elif data == "ai_link_edit":
        context.user_data["state"] = "ai_link_caption"
        await render(update, context, tr(
            user_language(uid), "اكتب الوصف الجديد في رسالة وحدة.",
            "Write the new caption in one message."),
            reply_markup=back_markup("ai"))
    elif data.startswith("ai_best_apply:"):
        hour = int(data.split(":", 1)[1])
        update_user_setting(uid, "default_time", f"{hour:02d}:00")
        await show_ai(update, context, notice=tr(
            user_language(uid),
            f"ضبطت وقت نشرك الافتراضي على {hour}:00.",
            f"Default publish time set to {hour}:00."))
    elif data == "ai_photo":
        await ai_photo_start(update, context)
    elif data == "ai_media_cost_confirm":
        await ai_media_cost_confirm(update, context)
    elif data.startswith("ai_photo_ch:"):
        plan = context.user_data.get("ai_photo_plan") or {}
        plan["channel_id"] = data.split(":", 1)[1]
        plan["targets"] = [{"channel_id": plan["channel_id"],
                            "caption": plan.get("caption") or ""}]
        context.user_data["ai_photo_plan"] = plan
        await ai_photo_preview(update, context)
    elif data == "ai_photo_confirm":
        await ai_photo_confirm(update, context)
    elif data == "ai_photo_edit" or \
            data.startswith("ai_photo_edit:"):
        context.user_data["state"] = "ai_photo_caption"
        context.user_data["ai_photo_edit_index"] = int(
            data.split(":", 1)[1]) if ":" in data else 0
        await render(update, context, tr(
            user_language(uid),
            "اكتب الوصف الجديد للصورة في رسالة وحدة.",
            "Write the new caption in one message."),
            reply_markup=back_markup("ai"))
    elif data == "ai_captions":
        await ai_captions_start(update, context)
    elif data.startswith("ai_cap_ch:"):
        await ai_captions_collect(update, context,
                                  data.split(":", 1)[1])
    elif data == "ai_cap_done":
        await ai_captions_generate(update, context)
    elif data.startswith("ai_cap_edit:"):
        context.user_data.update({
            "state": "ai_cap_caption",
            "ai_cap_edit_index": int(data.split(":", 1)[1])})
        await render(update, context, tr(
            user_language(uid),
            "اكتب الوصف الجديد لهذي الصورة في رسالة وحدة.",
            "Write the new caption for this photo."),
            reply_markup=back_markup("ai"))
    elif data == "ai_cap_confirm":
        await ai_captions_confirm(update, context)
    elif data.startswith("ai_ch:"):
        await ai_schedule_content(update, context,
                                  data.split(":", 1)[1])
    elif data == "overflow_batch":
        await overflow_batch_confirm(update, context)
    elif data == "overflow_captions":
        await overflow_captions_confirm(update, context)
    elif data == "overflow_plan":
        await overflow_plan_confirm(update, context)
    elif data == "overflow_media":
        await overflow_media_confirm(update, context)
    elif data.startswith("overflow_media_resume:"):
        await overflow_media_resume(update, context,
                                    data.split(":", 1)[1])
    elif data.startswith("overflow_resume:"):
        await overflow_resume(update, context,
                              data.split(":", 1)[1])
    elif data == "overflow_cancel":
        context.user_data.pop("overflow_pending", None)
        await render(update, context, tr(
            user_language(uid),
            "ألغيت الطلب، ما تنفذ شيء ولا انخصم شيء، "
            "ومجدولاتك القائمة تبقى تنشر.",
            "Cancelled; nothing ran, nothing was charged, and "
            "your scheduled posts keep publishing."),
            reply_markup=main_menu_for(uid))
    elif data == "ai_cancel":
        for key in ("ai_plan", "ai_photo_plan", "ai_photo_content",
                    "ai_media_pending", "ai_cap_items",
                    "ai_cap_channel", "state", "ai_plan_cost",
                    "ai_plan_feature", "ai_last_cost"):
            context.user_data.pop(key, None)
        await show_ai(update, context, notice=tr(
            user_language(uid), "ألغيت الطلب، ما تغير شيء.",
            "Request cancelled; nothing changed."))
    elif data == "settings":
        await show_settings(update, context)
    elif data == "appearance":
        await show_appearance(update, context)
    elif data.startswith("appearance:"):
        await show_appearance_choices(update, context,
                                      data.split(":", 1)[1])
    elif data.startswith("settings:"):
        section = data.split(":", 1)[1]
        if section == "notifications":
            await show_notification_settings(update, context)
        elif section == "strong_routing":
            current = get_user_settings(uid).get(
                "strong_routing", True)
            update_user_setting(uid, "strong_routing",
                                not bool(current))
            await show_settings(update, context, notice=tr(
                user_language(uid),
                "تم حفظ الإعداد.",
                "Setting saved."))
        elif section == "export":
            await export_my_data(update, context)
        elif section == "delete":
            await show_delete_data(update, context)
        elif section == "delete_confirm":
            await delete_my_data(update, context)
        elif section == "reset":
            await show_reset_settings(update, context)
        elif section == "backup":
            await show_backup_settings(update, context)
        elif section == "backup_download":
            if not allowed(uid, "backup"):
                return await deny(update, context)
            await send_backup(update, context,
                              back_target="settings:backup")
        elif section == "backup_restore":
            if not allowed(uid, "restore"):
                return await deny(update, context)
            context.user_data["state"] = "restore"
            await render(update, context,
                         "أرسل ملف النسخة الاحتياطية JSON.",
                         reply_markup=back_markup("settings:backup"))
        elif section == "reset_confirm":
            reset_user_settings(uid)
            context.user_data["_language"] = "ar"
            await show_settings(update, context,
                                notice="تمت إعادة تعيين الإعدادات.")
        else:
            await show_setting_choices(update, context, section)
    elif data.startswith("set:"):
        key, _, raw = data[4:].partition(":")
        if key in ("dedup_days", "low_threshold"):
            value = int(raw) if raw.isdigit() else 0
        else:
            value = raw
        if key in DEFAULT_USER_SETTINGS:
            update_user_setting(uid, key, value)
        if key.startswith("appearance_") or key == "label_style":
            await show_appearance(update, context, notice=tr(
                user_language(uid), "تم حفظ المظهر.",
                "Appearance saved."))
        elif key == "low_threshold":
            await show_notification_settings(update, context)
        else:
            await show_settings(update, context, notice=tr(
                user_language(uid), "تم حفظ الإعداد.",
                "Setting saved."))
    elif data.startswith("toggle:"):
        key = data.split(":", 1)[1]
        if key in DEFAULT_USER_SETTINGS:
            current = get_user_settings(uid).get(key)
            update_user_setting(uid, key, not bool(current))
        await show_notification_settings(update, context)
    elif data == "updates":
        _upd = guide_channel_url()
        _rows = ([[InlineKeyboardButton(
            tr(user_language(uid), "قناة الشرح والتحديثات",
               "Guide and updates channel"), url=_upd)]]
            if _upd else [])
        _rows.append([InlineKeyboardButton(
            tr(user_language(uid), "الرجوع", "Back"),
            callback_data="help")])
        await render(update, context,
            tr(user_language(uid),
               "شرح البوت وتحديثاته في قناة واحدة: اضغط الزر "
               "لفتحها.",
               "Bot guide and updates are in the guide channel: "
               "tap the button to open it."),
            reply_markup=InlineKeyboardMarkup(_rows))
    elif data == "contact":
        await show_contact(update, context)
    elif data == "ads":
        await show_contact(update, context, ads=True)
    elif data == "home":
        await show_home(update, context)
    elif data.startswith("wordnav:"):
        # Ambiguous word-navigation choice; open_screen_by_word
        # re-checks the same permissions as the button itself, and
        # only known screen keys are accepted.
        _key = data.split(":", 1)[1]
        if _key in word_nav.SCREENS:
            await open_screen_by_word(update, context, _key)
        else:
            await show_home(update, context)
    elif data == "channels":
        await show_channels(update, context)
    elif data == "ch_add":
        await show_add_channel(update, context)
    elif data == "grp_add":
        await show_add_channel(update, context, kind="group")
    elif data.startswith("ch_pause:"):
        if not allowed(uid, "manage_channels"):
            return await deny(update, context)
        ch = jabal_actions.canonical_channel(
            bot_module(), data.split(":", 1)[1])
        ok, ch = await jabal_actions.ensure_channel_access(
            bot_module(), context.bot, ch, uid, "manage_channels")
        if ok and ch:
            ch["paused"] = not ch.get("paused")
            store.put("channels", ch["id"], ch)
            await channel_detail(update, context, ch["id"])
    elif data.startswith("ch_del:"):
        if not allowed(uid, "manage_channels"):
            return await deny(update, context)
        ch = jabal_actions.canonical_channel(
            bot_module(), data.split(":", 1)[1])
        ok, ch = await jabal_actions.ensure_channel_access(
            bot_module(), context.bot, ch, uid, "manage_channels")
        if ok and ch:
            store.delete("channels", ch["id"])
        await show_channels(update, context)
    elif data.startswith("ch:"):
        await channel_detail(update, context, data.split(":", 1)[1])
    elif data == "schedule":
        await start_schedule(update, context)
    elif data.startswith("sched_ch:"):
        if not allowed(uid, "schedule"):
            return await deny(update, context)
        await start_schedule(update, context, data.split(":", 1)[1])
    elif data == "batch":
        await start_batch(update, context)
    elif data.startswith("batch_ch:"):
        if not allowed(uid, "schedule"):
            return await deny(update, context)
        await start_batch(update, context, data.split(":", 1)[1])
    elif data == "batch_done":
        await batch_ask_config(update, context)
    elif data == "templates":
        await show_templates(update, context)
    elif data == "tpl_add":
        await show_template_name_choices(update, context)
    elif data == "tpl_example":
        doc, created = create_example_template(uid)
        await show_templates(update, context, notice=(
            "أضفت المثال الجاهز لقوالبك. افتحه من تحت لعرضه أو "
            "استخدامه." if created else
            "بلغت سعة قوالب خطتك، فقوالبك الحالية محفوظة كما هي، "
            "وإضافة قالب جديد تنتظر أن تحذف قالبًا أو ترقّي خطتك: "
            "الأساسية ما يصل إلى 20 قالبًا، والاحترافية 100، "
            "والفرق 500." if doc is None else
            "المثال الجاهز موجود عندك من قبل، ما كررته."))
    elif data.startswith("tpl_use:"):
        if not allowed(uid, "schedule"):
            return await deny(update, context)
        t = store.get("templates", data.split(":", 1)[1])
        if not t or not visible(t, uid, "added_by"):
            await show_templates(update, context,
                                 notice="القالب غير موجود.")
            return
        context.user_data.update({"template_body": t["body"],
                                  "template_id": t["id"]})
        await start_schedule(update, context)
    elif data == "batch_tpl":
        rows = [[InlineKeyboardButton(
            core.strip_emojis(t.get("name") or "قالب") or "قالب",
            callback_data=f"batch_usetpl:{t['id']}")]
            for t in store.list("templates") if visible(t, uid, "added_by")]
        rows.append([InlineKeyboardButton(
            "بدون قالب", callback_data="batch_usetpl:none")])
        rows.append([InlineKeyboardButton(
            "الرجوع", callback_data="batch_done")])
        await render(update, context,
            "اختر قالب وصف ينطبق على كل عناصر الدفعة، والبوت يعبّي "
            "العنوان ورقم كل صورة وعددها واسم القناة وتاريخ النشر "
            "تلقائيًا.\n"
            + ("ما عندك قوالب بعد، أنشئ واحدًا من «القوالب» أولًا."
               if len(rows) <= 2 else ""),
            reply_markup=InlineKeyboardMarkup(rows))
    elif data.startswith("batch_usetpl:"):
        tpl_id = data.split(":", 1)[1]
        if tpl_id == "none":
            context.user_data.pop("batch_template", None)
            context.user_data.pop("batch_template_id", None)
            context.user_data.pop("batch_template_name", None)
        else:
            t = store.get("templates", tpl_id)
            if t and visible(t, uid, "added_by"):
                context.user_data.update({
                    "batch_template": t["body"],
                    "batch_template_id": t["id"],
                    "batch_template_name": t.get("name", "قالب")})
        await batch_ask_config(update, context)
    elif data.startswith("tpl_del:"):
        if not allowed(uid, "manage_templates"):
            return await deny(update, context)
        t = store.get("templates", data.split(":", 1)[1])
        if t and visible(t, uid, "added_by"):
            store.delete("templates", t["id"])
        await show_templates(update, context)
    elif data.startswith("tpl:"):
        await template_detail(update, context, data.split(":", 1)[1])
    elif data == "media":
        await show_media(update, context)
    elif data == "media_add":
        context.user_data["state"] = "media_upload"
        await render(update, context,
            "رفع للمكتبة\n\n"
            "أرسل صورة أو فيديو أو ملفًا، وبعدها اختر وصفه بزر "
            "عشان تلقاه في البحث بعدين.\n"
            "بعد الحفظ تقدر تجدوله أي وقت من المكتبة بدون إعادة رفعه.",
            reply_markup=back_markup("media"))
    elif data.startswith("media_filter:"):
        context.user_data.update({
            "media_filter": data.split(":", 1)[1], "media_page": 1})
        await show_media(update, context)
    elif data.startswith("media_page:"):
        target = data.split(":", 1)[1]
        if target.isdigit():
            context.user_data["media_page"] = int(target)
        await show_media(update, context)
    elif data.startswith("media_preview:"):
        mode = data.split(":", 1)[1]
        await send_library_previews(
            update, context,
            mode if mode in ("batch", "sched") else "library")
    elif data == "media_search":
        await show_media_search_choices(update, context)
    elif data == "media_clear_search":
        context.user_data.update({"media_query": "", "media_page": 1})
        await show_media(update, context)
    elif data.startswith("media_sched:"):
        if not allowed(uid, "schedule"):
            return await deny(update, context)
        m = store.get("media", data.split(":", 1)[1])
        if not m or not visible(m, uid, "added_by"):
            await render(update, context, "غير موجود.",
                         reply_markup=back_markup("media"))
            return
        context.user_data.update({"content": m["content"],
                                  "caption": m.get("caption", "")})
        await render(update, context,
            "اختر القناة:", reply_markup=channel_picker("media_ch", update.effective_user.id, back_target="media"))
    elif data.startswith("media_ch:"):
        ch = store.get("channels", data.split(":", 1)[1])
        if not ch or not visible(ch, uid, "added_by"):
            await show_media(update, context)
            return
        context.user_data["channel"] = ch
        await show_when(update, context, back_target="media")
    elif data.startswith("media_del:"):
        if not allowed(uid, "manage_media"):
            return await deny(update, context)
        m = store.get("media", data.split(":", 1)[1])
        if m and visible(m, uid, "added_by"):
            media_storage.delete(m.get("storage_path", ""))
            store.delete("media", m["id"])
            _mc = store.get("settings", f"media_count_{uid}")
            if _mc:
                _mc["count"] = max(
                    0, core.safe_int(_mc.get("count")) - 1)
                store.put("settings", _mc["id"], _mc)
        await show_media(update, context)
    elif data.startswith("media:"):
        await media_detail(update, context, data.split(":", 1)[1])
    elif data == "pending":
        context.user_data.pop("post_back", None)
        await show_pending(update, context)
    elif data == "pending_search":
        await show_pending_search(update, context)
    elif data == "pending_search_results":
        await show_search_results(
            update, context,
            context.user_data.get("pending_search_query", ""))
    elif data in ("pending_select", "pending_select_all",
                  "pending_select_none", "pending_cancel_selected",
                  "pending_cancel_all", "pending_cancel_confirm",
                  "pending_bulk_confirm") or \
            data.startswith(("pending_toggle:", "pending_select_page:",
                             "pending_action:", "pending_bulk_when:")):
        # Permission follows the bulk action; selecting itself is harmless.
        action = context.user_data.get("pending_bulk_action")
        if data.startswith("pending_action:"):
            action = data.split(":")[1]
        elif data in ("pending_cancel_selected", "pending_cancel_all",
                      "pending_cancel_confirm"):
            action = "cancel"
        elif data.startswith("pending_bulk_when:"):
            action = "reschedule"
        needed = {"publish": "publish_now", "reschedule": "schedule",
                  "cancel": "delete_post"}.get(action)
        if needed and not allowed(uid, needed):
            return await deny(update, context)
        if data == "pending_select":
            await show_pending_select(update, context)
        elif data == "pending_select_all":
            context.user_data["pending_selected"] = [
                p["id"] for p in pending_posts(uid)]
            await show_pending_select(update, context)
        elif data == "pending_select_none":
            context.user_data["pending_selected"] = []
            await show_pending_select(update, context)
        elif data.startswith("pending_toggle:"):
            pid = data.split(":", 1)[1]
            selected = list(context.user_data.get("pending_selected", []))
            if pid in selected:
                selected.remove(pid)
            elif any(p["id"] == pid for p in pending_posts(uid)):
                selected.append(pid)
            context.user_data["pending_selected"] = selected
            await show_pending_select(update, context)
        elif data.startswith("pending_select_page:"):
            target = data.split(":", 1)[1]
            if target != "current":
                context.user_data["pending_select_page"] = int(target)
            await show_pending_select(update, context)
        elif data.startswith("pending_action:"):
            _tag, bulk_action, mode = data.split(":", 2)
            if bulk_action == "reschedule":
                await show_pending_bulk_when(update, context, mode)
            else:
                await show_pending_bulk_confirm(
                    update, context, bulk_action, mode)
        elif data.startswith("pending_bulk_when:"):
            key = data.split(":", 1)[1]
            mode = context.user_data.get("pending_bulk_mode", "selected")
            if key == "custom":
                await start_datetime_picker(update, context, "bulk",
                                            mode=mode)
            else:
                context.user_data["pending_bulk_when"] = core.iso(
                    preset_when(key, user_timezone(uid)))
                await show_pending_bulk_confirm(
                    update, context, "reschedule", mode)
        elif data == "pending_cancel_selected":
            await show_pending_bulk_confirm(update, context, "cancel",
                                            "selected")
        elif data == "pending_cancel_all":
            await show_pending_bulk_confirm(update, context, "cancel", "all")
        else:  # pending_bulk_confirm / legacy pending_cancel_confirm
            if data == "pending_cancel_confirm":
                context.user_data["pending_bulk_action"] = "cancel"
                context.user_data["pending_bulk_mode"] = \
                    context.user_data.get("pending_cancel_mode")
            await execute_pending_bulk(update, context)
    elif data.startswith("post_now:"):
        if not allowed(uid, "publish_now"):
            return await deny(update, context)
        p = store.get("posts", data.split(":", 1)[1])
        if p and visible(p, uid, "created_by"):
            p["scheduled_at"] = core.iso(datetime.now(timezone.utc))
            p["next_retry_at"] = None
            store.put("posts", p["id"], p)
            await publish_due(context.application)
        await show_pending(update, context)
    elif data.startswith("post_del_do:"):
        if not allowed(uid, "delete_post"):
            return await deny(update, context)
        p = store.get("posts", data.split(":", 1)[1])
        if p and visible(p, uid, "created_by"):
            trash_posts([p], uid)
        query = context.user_data.get("pending_search_query")
        if query and context.user_data.get("post_back") == \
                "pending_search_results":
            await show_search_results(update, context, query, notice=tr(
                user_language(uid),
                "حذفت المنشور. تقدر تسترجعه من سلة المحذوفات "
                "خلال 7 أيام.",
                "Deleted. Restore it from Trash within 7 days."))
        else:
            await show_pending(update, context, notice=tr(
                user_language(uid),
                "حذفت المنشور. تقدر تسترجعه من سلة المحذوفات "
                "خلال 7 أيام.",
                "Deleted. Restore it from Trash within 7 days."))
    elif data.startswith("post_del:"):
        if not allowed(uid, "delete_post"):
            return await deny(update, context)
        await show_post_delete_confirm(
            update, context, data.split(":", 1)[1])
    elif data.startswith("post_shift:"):
        if not allowed(uid, "schedule"):
            return await deny(update, context)
        _tag, post_id, minutes = data.split(":", 2)
        await shift_post(update, context, post_id, int(minutes))
    elif data.startswith("post_caption:"):
        if not allowed(uid, "schedule"):
            return await deny(update, context)
        post_id = data.split(":", 1)[1]
        context.user_data.update(
            {"state": "post_caption_edit",
             "caption_edit_post_id": post_id})
        await render(update, context, tr(
            user_language(uid),
            "اكتب الوصف الجديد للمنشور في رسالة، أو اكتب «بدون» "
            "لحذف الوصف.",
            "Type the new caption, or 'none' to clear it."),
            reply_markup=back_markup(f"post:{post_id}"))
    elif data.startswith("copy_to:"):
        await show_copy_to_channel(update, context,
                                   data.split(":", 1)[1])
    elif data.startswith("copy_ch:"):
        _tag, post_id, channel_doc_id = data.split(":", 2)
        await show_copy_preview(update, context, post_id,
                                channel_doc_id)
    elif data.startswith("copy_when:"):
        await show_copy_confirm(update, context,
                                data.split(":", 1)[1])
    elif data == "copy_confirm":
        await execute_copy_to_channel(update, context)
    elif data.startswith("post_resched:"):
        if not allowed(uid, "schedule"):
            return await deny(update, context)
        await post_reschedule_screen(update, context,
                                     data.split(":", 1)[1])
    elif data.startswith("post_when:"):
        if not allowed(uid, "schedule"):
            return await deny(update, context)
        _tag, post_id, key = data.split(":", 2)
        if key == "custom":
            await start_datetime_picker(update, context, "post",
                                        post_id=post_id)
        elif key == "now":
            await post_apply_reschedule(
                update, context, post_id, datetime.now(timezone.utc))
        else:
            await post_apply_reschedule(update, context, post_id,
                                        preset_when(key, user_timezone(uid)))
    elif data.startswith("post:"):
        await post_detail(update, context, data.split(":", 1)[1])
    elif data.startswith("post_copy:"):
        await copy_post(update, context, data.split(":", 1)[1])
    elif data.startswith("post_retry:"):
        post_id = data.split(":", 1)[1]
        p = store.get("posts", post_id)
        if p and visible(p, update.effective_user.id, "created_by"):
            p["status"] = "pending"
            p["attempts"] = 0
            p["next_retry_at"] = None
            p["scheduled_at"] = core.iso(datetime.now(timezone.utc))
            store.put("posts", post_id, p)
            await publish_due(context.application)
        await show_pending(update, context)
    elif data == "stats":
        await show_stats(update, context)
    elif data == "log":
        await show_log(update, context)
    elif data.startswith("log_filter:"):
        context.user_data.update({
            "log_filter": data.split(":", 1)[1], "log_page": 1})
        await show_log(update, context)
    elif data.startswith("log_page:"):
        target = data.split(":", 1)[1]
        if target.isdigit():
            context.user_data["log_page"] = int(target)
        await show_log(update, context)
    elif data == "log_channels":
        await show_log_channels(update, context)
    elif data.startswith("log_channel:"):
        target = data.split(":", 1)[1]
        context.user_data.update({
            "log_channel": "" if target == "all" else target,
            "log_page": 1})
        await show_log(update, context)
    elif data == "log_reset":
        context.user_data.update({"log_filter": "all", "log_channel": "",
                                  "log_page": 1})
        await show_log(update, context)
    elif data == "backup":
        await send_backup(update, context)
    elif data == "roles":
        await show_roles(update, context)
    elif data == "role_add":
        await show_role_add(update, context)
    elif data.startswith("role_del:"):
        if not allowed(uid, "manage_roles"):
            return await deny(update, context)
        store.delete("roles", data.split(":", 1)[1])
        await show_roles(update, context)
    elif data == "back:when":
        await show_when(update, context)
    elif data == "back:recurrence":
        await ask_recurrence(update, context)
    elif data == "back:batch":
        context.user_data["state"] = "batch_collect"
        count = len(context.user_data.get("batch_items", []))
        await render(update, context,
                     f"استلمت {count}. أرسل الباقي، أو اضغط زر «تم» تحت آخر رسالة.",
                     reply_markup=InlineKeyboardMarkup([
                         [InlineKeyboardButton(
                             f"تم ({count}) وجدّلها",
                             callback_data="batch_done")],
                         [InlineKeyboardButton(
                             "الرجوع", callback_data="home")]]))
    elif data.startswith("when:preset:"):
        context.user_data["when"] = preset_when(data.split(":", 2)[2], user_timezone(uid))
        await ask_recurrence(update, context)
    elif data.startswith("batch_start:"):
        key = data.split(":", 1)[1]
        if key == "custom":
            await start_datetime_picker(update, context, "batch")
        else:
            context.user_data["batch_start"] = (default_when(uid) if key == "default" else preset_when(key, user_timezone(uid)))
            await batch_ask_interval(update, context)
    elif data == "batch_interval_ask":
        await batch_ask_interval(update, context)
    elif data.startswith("batch_interval:"):
        raw_interval = data.split(":", 1)[1]
        if raw_interval == "custom":
            await show_interval_picker(update, context, "batch")
            return
        context.user_data["batch_interval"] = (
            default_batch_interval(uid) if raw_interval == "default"
            else max(1, min(365, core.safe_int(raw_interval, 1)
                            or 1)))
        await batch_confirm_screen(update, context)
    elif data.startswith("batch_order:"):
        context.user_data["batch_order"] = (
            "random" if data.endswith("random") else "ordered")
        await batch_confirm_screen(update, context)
    elif data.startswith("batch_cycles:"):
        context.user_data["batch_cycles"] = \
            batch_cycles.valid_cycles(data.split(":", 1)[1])
        await batch_confirm_screen(update, context)
    elif data == "batch_cycles_list":
        await show_batch_cycles(update, context)
    elif data.startswith("batch_cycle_stop:"):
        await stop_batch_cycle(update, context,
                               data.split(":", 1)[1])
    elif data == "batch_confirm":
        await batch_create(update, context)
    elif data == "when:default":
        context.user_data["when"] = default_when(uid)
        await ask_recurrence(update, context)
    elif data == "when:now":
        context.user_data["when"] = datetime.now(timezone.utc)
        await ask_recurrence(update, context)
    elif data == "when:custom":
        await start_datetime_picker(update, context, "sched")
    elif data == "when:template":
        rows = [[InlineKeyboardButton(
            core.strip_emojis(t.get("name") or "قالب") or "قالب",
            callback_data=f"usetpl:{t['id']}")]
                for t in store.list("templates")
                if visible(t, uid, "added_by")]
        rows.append([InlineKeyboardButton("بدون قالب",
                                          callback_data="usetpl:none")])
        rows.append([InlineKeyboardButton("الرجوع",
                                          callback_data="back:when")])
        await render(update, context,
            "اختر قالب الوصف:\n"
            "القالب نص جاهز ينضاف لوصف منشورك، ويعبّي البوت "
            "{title} بوصفك و{channel} باسم القناة و{date} بتاريخ "
            "النشر تلقائيًا.\n"
            + ("ما عندك قوالب بعد، أنشئ واحدًا من «القوالب» في "
               "القائمة الرئيسية أولًا." if len(rows) <= 2 else
               "أو اختر «بدون قالب» إذا تبغى وصفك كما هو."),
            reply_markup=InlineKeyboardMarkup(rows))
    elif data.startswith("usetpl:"):
        tpl_id = data.split(":", 1)[1]
        if tpl_id == "none":
            context.user_data.pop("template_body", None)
            context.user_data.pop("template_id", None)
        else:
            t = store.get("templates", tpl_id)
            if t and visible(t, uid, "added_by"):
                context.user_data.update({"template_body": t["body"],
                                          "template_id": tpl_id})
        await show_when(update, context)
    elif data.startswith("rec:"):
        kind = data.split(":", 1)[1]
        if kind == "custom":
            await show_interval_picker(update, context, "rec")
            return
        if kind == "default":
            context.user_data["recurrence"] = recurrence_from_setting(
                get_user_settings(uid).get("default_recurrence", "none"))
        elif kind.startswith("interval_s:"):
            secs = max(core.MIN_INTERVAL_SECONDS,
                       min(core.safe_int(kind.split(":")[1], 300),
                           365 * 86400))
            context.user_data["recurrence"] = {
                "kind": "interval", "seconds": secs,
                "remaining": core.MAX_REPEATS}
        elif kind.startswith("interval:"):
            context.user_data["recurrence"] = {
                "kind": "interval", "days": int(kind.split(":")[1])}
        else:
            context.user_data["recurrence"] = (
                None if kind == "none" else {"kind": kind})
        await ask_buttons(update, context)
    elif data == "btn:none":
        context.user_data["buttons"] = []
        context.user_data.pop("buttons_building", None)
        await confirm_schedule(update, context)
    elif data == "btn:confirm":
        await confirm_schedule(update, context)
    elif data == "btn:edit":
        context.user_data.pop("buttons_building", None)
        context.user_data["buttons"] = []
        await ask_buttons(update, context)
    elif data == "btn:auto":
        ch = context.user_data.get("channel") or {}
        username = (ch.get("username") or "").lstrip("@")
        if not username:
            await ask_buttons(update, context)
            return
        await apply_post_button(update, context, core.preset_button(
            "subscribe", f"https://t.me/{username}"))
    elif data.startswith("btn:preset:"):
        await show_link_choices(update, context, data.split(":", 2)[2])
    elif data == "btn:add":
        context.user_data["buttons_building"] = True
        await ask_buttons(update, context)
    elif data == "btn:custom":
        context.user_data["buttons_building"] = True
        context.user_data["buttons"] = []
        await ask_buttons(update, context)
    elif data == "btn:type":
        context.user_data["state"] = "sched_buttons_custom"
        await render(update, context,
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
    elif data.startswith("jb:"):
        await jabal_actions.on_callback(bot_module(), update,
                                        context, data)
    else:
        # Old button from a previous version: land on the main menu.
        await show_home(update, context)


# ---------------------------------------------------------------- messages
async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    token = _TAP_CACHE.set(_new_tap_cache())
    try:
        await _on_message_inner(update, context)
    finally:
        _TAP_CACHE.reset(token)


async def _on_message_inner(update: Update,
                            context: ContextTypes.DEFAULT_TYPE):
    msg = update.message or getattr(update, "edited_message", None)
    if msg is None or update.effective_user is None:
        return
    uid = update.effective_user.id
    chat_type = getattr(getattr(msg, "chat", None), "type", "private")
    if chat_type in ("group", "supergroup"):
        _text = (msg.text or "").strip()
        if _text.startswith(("يا بوت", "يابوت")):
            if is_banned(uid):
                return
            _owned = [c for c in store.list("channels")
                      if (c.get("discussion_group_id") == msg.chat.id
                          or (c.get("chat_id") == msg.chat.id
                              and c.get("chat_type") in (
                                  "group", "supergroup")))
                      and c.get("added_by") == uid]
            if _owned:
                _request = re.sub(r"^يا\s*بوت\s*", "", _text)
                if _request:
                    await ai_request_received(
                        update, context, _request)
                return
            return  # not the owner: never act from a group
        record_discussion_comment(msg)
        await jabal_actions.on_group_message(bot_module(), update,
                                             context)
        return
    if chat_type != "private":
        return
    if getattr(update, "edited_message", None) is not None \
            and update.message is None:
        return  # edited private messages never re-run flows
    # Record (never reject) content updates: a newer message makes an
    # older queued Contact/Ads navigation tap stale, while album items
    # arriving out of order are still all processed.
    _record_ui_update(update, context)
    await track_and_notify(update, context)
    if is_banned(uid):
        await show_banned(update, context)
        return
    _gate = gate_message(uid)
    if _gate:
        await render(update, context, _gate, fresh=True)
        return
    if (msg.text or "").strip().split("@")[0].lower() == "/ai":
        # /ai was removed: guide to direct chat instead of silence.
        lang = user_language(uid)
        await render(update, context,
            "اكتب طلبك هنا مباشرة، أو اضغط زر «اوصف للبوت ما تريد» "
            "في القائمة الرئيسية." if lang == "ar" else
            "Just write your request here directly, or tap the "
            "describe-it button in the main menu.",
            reply_markup=back_markup("home",
                "الرجوع" if lang == "ar" else "Back"))
        return
    if context.user_data.get("state") == "guide_search":
        context.user_data.pop("state", None)
        query = (msg.text or "").strip()
        def _fold(value):
            folded = str(value or "").lower()
            for a, b in (("إ", "ا"), ("أ", "ا"), ("آ", "ا"),
                         ("ة", "ه"), ("ى", "ي"), ("؟", " "),
                         ("?", " ")):
                folded = folded.replace(a, b)
            return folded
        _syn = {"schedule": "جدوله", "scheduling": "جدوله",
                "اجدو": "جدوله", "اجدول": "جدوله", "اجدل": "جدوله", "جدول": "جدوله",
                "الاشتراك": "اشتراك", "قوالب": "قالب"}
        q_tokens = [_syn.get(t, t) for t in _fold(query).split()
                    if t not in ("كيف", "وش", "ما", "هي", "هو",
                                 "ابغى", "اريد")]
        matches = [body for title, body in GUIDE_TOPICS
                   if q_tokens and any(
                       t in _fold(title) or t in _fold(body)
                       for t in q_tokens)]
        if matches:
            await render(update, context, "\n\n".join(matches[:3]),
                         reply_markup=back_markup("help"))
        else:
            contact = contact_url()
            rows = [[InlineKeyboardButton(
                "الدعم على حساب المالك", url=contact)]] \
                if contact else []
            rows.append([InlineKeyboardButton(
                "الرجوع", callback_data="help")])
            await render(update, context,
                         "ما وجدت شرحًا مطابقًا. حوّلتك للدعم "
                         "على حساب المالك.",
                         reply_markup=InlineKeyboardMarkup(rows))
        return
    if context.user_data.get("state") == "gift_redeem":
        context.user_data.pop("state", None)
        code = (msg.text or "").strip().upper()
        doc = store.get("gift_codes", code)
        if not doc or doc.get("redeemed_by") \
                or doc.get("plan") not in core.PLANS \
                or doc.get("plan") == "free":
            await render(update, context,
                         "كود الهدية غير صالح أو مستخدم من قبل.",
                         reply_markup=back_markup("plans"))
            return
        doc["redeemed_by"] = uid
        doc["redeemed_at"] = core.iso(datetime.now(timezone.utc))
        store.put("gift_codes", code, doc)
        previous = subscription(uid)
        sub = core.apply_payment(previous, doc["plan"],
                                 f"gift:{code}")
        sub["user_id"] = uid
        store.put("subscriptions", str(uid), sub)
        await render(update, context,
                     f"تم تفعيل هدية اشتراك "
                     f"{core.PLANS[doc['plan']]['name']}.",
                     reply_markup=back_markup("plans"))
        return
    if context.user_data.get("state") == "discount_code":
        await discount_code_received(update, context, msg.text or "")
        return
    if str(context.user_data.get("state") or "").startswith(
            ("owner_code_", "owner_ref_")):
        if user_role(uid) != "owner":
            context.user_data.pop("state", None)
            await deny(update, context)
            return
        await owner_code_text_received(
            update, context, context.user_data["state"],
            msg.text or "")
        return
    if context.user_data.get("state") in (
            "owner_search", "owner_broadcast_text",
            "owner_broadcast_user"):
        if user_role(uid) != "owner":
            context.user_data.pop("state", None)
            await deny(update, context)
            return
        if context.user_data["state"] == "owner_search":
            await owner_search_received(update, context, msg.text or "")
        elif context.user_data["state"] == "owner_broadcast_user":
            await owner_broadcast_user_received(
                update, context, msg.text or "")
        else:
            await owner_broadcast_text_received(
                update, context, msg.text or "")
        return
    if not await anti_spam_ok(update, context, limit_multiplier=2):
        return
    if not await ensure_access(update, context):
        return
    state = context.user_data.get("state")
    chat_shared = getattr(msg, "chat_shared", None)
    if chat_shared is not None and state == "jb_control_pick":
        context.user_data.pop("state", None)
        # Only this picker's request, and only a group the user
        # actually administers: control alerts carry private logs.
        _ok = getattr(chat_shared, "request_id", None) == 8
        if _ok:
            try:
                _m = await context.bot.get_chat_member(
                    chat_shared.chat_id, uid)
                _ok = getattr(_m, "status", "") in (
                    "creator", "administrator")
            except Exception:
                _ok = False
        if not _ok:
            await context.bot.send_message(
                update.effective_chat.id,
                "ما ربطت المجموعة: لازم تكون مشرفًا فيها. "
                "ابدأ من شاشة مجموعة التحكم من جديد.",
                reply_markup=ReplyKeyboardRemove())
            return
        jabal_actions.link_control_group(bot_module(), uid,
                                         chat_shared.chat_id)
        await context.bot.send_message(
            update.effective_chat.id, "تم اختيار المجموعة.",
            reply_markup=ReplyKeyboardRemove())
        await jabal_actions.show_control(
            bot_module(), update, context,
            notice="ربطت مجموعة التحكم.")
        return
    if chat_shared is not None:
        # Only the channel picker's own request (id 1) may add a
        # channel; a stale button from another picker must not.
        # add_channel itself re-verifies with Telegram that the user
        # administers the channel and the bot can post there.
        if getattr(chat_shared, "request_id", 1) not in (1, 9):
            clear_state(context)
            await context.bot.send_message(
                update.effective_chat.id,
                "انتهت خطوة الاختيار. ابدأ من شاشة القنوات والمجموعات.",
                reply_markup=ReplyKeyboardRemove())
            return
        await context.bot.send_message(
            update.effective_chat.id, "تم الاختيار.",
            reply_markup=ReplyKeyboardRemove())
        await add_channel(update, context, chat_shared.chat_id)
        return
    users_shared = getattr(msg, "users_shared", None)
    if users_shared is not None and getattr(users_shared, "users", None):
        shared = users_shared.users[0]
        if state == "jb_staff_pick":
            await jabal_actions.staff_person_shared(
                bot_module(), update, context, shared)
            return
        # A stale "choose person" button must never grant a global
        # role: only the owner's live role_pick state may, with a
        # whitelisted stored role (security audit 2027-01-01).
        role = context.user_data.get("role_choice")
        if state != "role_pick" or not allowed(uid, "manage_roles") \
                or role not in STORED_ROLES:
            clear_state(context)
            await context.bot.send_message(
                update.effective_chat.id,
                "انتهت خطوة اختيار الشخص. ابدأ من شاشة الرتب.",
                reply_markup=ReplyKeyboardRemove())
            return
        store.put("roles", str(shared.user_id),
                  {"user_id": shared.user_id, "role": role})
        clear_state(context)
        await context.bot.send_message(
            update.effective_chat.id, "تم اختيار الشخص.",
            reply_markup=ReplyKeyboardRemove())
        label = dict(ROLE_CHOICES).get(role, role)
        await show_roles(update, context,
                         notice=f"أضفت {shared.user_id} بصلاحية {label}")
        return
    if (msg.text or "").strip() == "إلغاء" and state in (
            "add_channel", "role_pick"):
        clear_state(context)
        await context.bot.send_message(
            update.effective_chat.id, "ألغيت الاختيار.",
            reply_markup=ReplyKeyboardRemove())
        if state == "role_pick":
            await show_roles(update, context)
        else:
            await show_channels(update, context)
        return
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
            await render(update, context, str(exc),
                         reply_markup=back_markup("channels"))
            return
        await add_channel(update, context, ref)
        return
    if getattr(msg, "forward_origin", None) is not None \
            and state is None:
        _content = extract_content(msg)
        if _content:
            context.user_data["smart_forward"] = _content
            await render(update, context, tr(
                user_language(uid),
                "استلمت الرسالة المحولة. أجدولها في قناتك؟",
                "Forwarded message received. Schedule it?"),
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton(
                        tr(user_language(uid),
                           "بكرة 8 مساءً", "Tomorrow 8pm"),
                        callback_data="smart_forward:1"),
                     InlineKeyboardButton(
                         tr(user_language(uid),
                            "اليوم 8 مساءً", "Today 8pm"),
                         callback_data="smart_forward:0")],
                    [InlineKeyboardButton(
                        tr(user_language(uid), "لا، تجاهلها",
                           "Ignore"), callback_data="ai")]]))
            return
    _reply = getattr(msg, "reply_to_message", None)
    if _reply is not None and (msg.text or "").strip() in (
            "احذف ذا", "احذف هذا", "ثبت ذا", "ثبّت ذا",
            "delete this", "pin this"):
        _origin = getattr(_reply, "forward_origin", None)
        _chat = getattr(_origin, "chat", None)
        _mid = getattr(_origin, "message_id", None)
        _ch = next((c for c in ai_own_channels(uid)
                    if _chat is not None
                    and c.get("chat_id") == _chat.id), None)
        if _ch and _mid:
            _kind = ("delete" if "احذف" in msg.text
                     or "delete" in msg.text else "pin")
            context.user_data["smart_reply_act"] = {
                "kind": _kind, "channel_doc": _ch["id"],
                "message_id": _mid}
            await render(update, context, tr(
                user_language(uid),
                ("أحذف ذي الرسالة من قناتك «" if _kind == "delete"
                 else "أثبت ذي الرسالة في قناتك «")
                + (_ch.get("title") or "") + "»؟",
                "Confirm this action on your channel?"),
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton(
                        tr(user_language(uid), "تأكيد", "Confirm"),
                        callback_data=f"smart_reply_act:{_kind}"),
                     InlineKeyboardButton(
                         tr(user_language(uid), "إلغاء", "Cancel"),
                         callback_data="ai")]]))
        else:
            await show_ai(update, context, notice=tr(
                user_language(uid),
                "ذي الرسالة مو من قناة مضافة عندك، فما أقدر "
                "أتصرف فيها.",
                "That message is not from your added channel."))
        return
    try:
        if str(state or "").startswith("jb_"):
            await jabal_actions.on_state(bot_module(), update,
                                         context, state,
                                         msg.text or "")
        elif state == "ai_request":
            content = extract_content(msg)
            if content and content["type"] != "text" \
                    and (msg.caption or "").strip():
                context.user_data.pop("state", None)
                await ai_photo_received(update, context, content,
                                        msg.caption)
            elif content and content["type"] in (
                    "voice", "audio"):
                context.user_data.pop("state", None)
                context.user_data["smart_voice"] = content
                await render(update, context, tr(
                    user_language(uid),
                    "استلمت رسالتك الصوتية. أفرّغها وأعتبرها "
                    "طلبك مقابل طلبين ذكيين، وبعدها أعرض فهمي "
                    "للتأكيد قبل أي تنفيذ. ما خصمت شيئًا بعد.",
                    "Voice note received. Transcribing it as "
                    "your request costs 2 smart requests; "
                    "nothing charged yet."),
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton(
                            tr(user_language(uid), "فرّغ ونفّذ طلبي",
                               "Transcribe my request"),
                            callback_data="smart_voice_confirm"),
                         InlineKeyboardButton(
                             tr(user_language(uid), "إلغاء",
                                "Cancel"), callback_data="ai")]]))
            elif content and content["type"] != "text":
                context.user_data.update({
                    "state": "ai_photo_text",
                    "ai_photo_content": content})
                await render(update, context, tr(
                    user_language(uid),
                    "استلمت الوسائط. اكتب طلبك: في أي قناة ومتى "
                    "أنشرها؟",
                    "Got the media. Which channel and when?"),
                    reply_markup=back_markup("ai"))
            else:
                await ai_request_received(update, context,
                                          msg.text or "")
        elif state == "ai_photo_wait":
            content = extract_content(msg)
            if not content or content["type"] == "text":
                await render(update, context, tr(
                    user_language(uid),
                    "أرسل صورة أو فيديو أو صوتًا أو ملفًا مع طلبك "
                    "مكتوبًا معه.",
                    "Send a photo, video, audio or file with "
                    "your request as its caption."),
                    reply_markup=back_markup("ai"))
            elif (msg.caption or "").strip():
                context.user_data.pop("state", None)
                await ai_photo_received(update, context, content,
                                        msg.caption)
            else:
                context.user_data.update({
                    "state": "ai_photo_text",
                    "ai_photo_content": content})
                await render(update, context, tr(
                    user_language(uid),
                    "استلمت الوسائط. اكتب طلبك: في أي قناة ومتى "
                    "أنشرها؟ مثل: انشرها في قناتي بكرة 8 مساءً "
                    "واكتب الوصف المناسب.",
                    "Got the media. Which channel and when?"),
                    reply_markup=back_markup("ai"))
        elif state == "ai_link_caption":
            plan = context.user_data.get("ai_link_plan") or {}
            plan["text"] = (msg.text or "").strip()[:3500]
            context.user_data["ai_link_plan"] = plan
            context.user_data.pop("state", None)
            await ai_link_preview(update, context)
        elif state == "ai_photo_text":
            content = context.user_data.pop("ai_photo_content", None)
            context.user_data.pop("state", None)
            if content:
                await ai_photo_received(update, context, content,
                                        msg.text or "")
            else:
                await ai_photo_start(update, context)
        elif state == "ai_photo_caption":
            plan = context.user_data.get("ai_photo_plan") or {}
            new_caption = (msg.text or "").strip()[:1024]
            index = int(context.user_data.pop(
                "ai_photo_edit_index", 0))
            targets = plan.get("targets") or []
            if 0 <= index < len(targets):
                targets[index]["caption"] = new_caption
                plan["targets"] = targets
            if index == 0:
                plan["caption"] = new_caption
            context.user_data["ai_photo_plan"] = plan
            context.user_data.pop("state", None)
            await ai_photo_preview(update, context)
        elif state == "ai_cap_collect":
            content = extract_content(msg)
            if (msg.text or "").strip() in ("تم", "done"):
                await ai_captions_generate(update, context)
            elif content and content["type"] == "photo":
                items = context.user_data.setdefault(
                    "ai_cap_items", [])
                items.append(content)
                await render(update, context, tr(
                    user_language(uid),
                    f"استلمت {len(items)} صورة. أرسل الباقي أو "
                    "اضغط «تم، اكتب الأوصاف».",
                    f"Got {len(items)} photo(s). Send more or tap "
                    "Done."),
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton(
                            "تم، اكتب الأوصاف",
                            callback_data="ai_cap_done")],
                        [InlineKeyboardButton(
                            "الرجوع", callback_data="ai")]]))
            else:
                await render(update, context, tr(
                    user_language(uid),
                    "الدفعة صور فقط. أرسل صورة أو اضغط تم.",
                    "Photos only. Send a photo or tap Done."),
                    reply_markup=back_markup("ai"))
        elif state == "ai_cap_caption":
            items = context.user_data.get("ai_cap_items") or []
            index = int(context.user_data.pop(
                "ai_cap_edit_index", 0))
            if 1 <= index <= len(items):
                items[index - 1]["caption"] = \
                    (msg.text or "").strip()[:1024]
            context.user_data.pop("state", None)
            await ai_captions_review(update, context, notice=tr(
                user_language(uid), "عدّلت الوصف.",
                "Caption updated."))
        elif state == "sched_content":
            await schedule_content_received(update, context)
        elif state == "resched_when":
            await post_apply_reschedule(
                update, context,
                context.user_data.get("resched_post_id", ""),
                core.parse_when(msg.text or "", user_timezone(uid)))
        elif state == "bulk_resched_when":
            context.user_data.pop("state", None)
            context.user_data["pending_bulk_when"] = core.iso(
                core.parse_when(msg.text or "", user_timezone(uid)))
            await show_pending_bulk_confirm(
                update, context, "reschedule",
                context.user_data.get("pending_bulk_mode", "selected"))
        elif state == "sched_when":
            _typed = msg.text or ""
            context.user_data["when"] = core.parse_when(
                _typed, user_timezone(uid))
            if "كرر" in _typed or "كل " in _typed:
                # «بعد دقيقتين وكرره ٣ مرات كل دقيقتين» typed at
                # the when step: both halves understood, no daily
                # recurrence buttons forced on the user.
                _tail = _typed[_typed.find("كرر"):] \
                    if "كرر" in _typed else _typed
                context.user_data["recurrence"] = \
                    core.parse_recurrence(_tail)
                await ask_buttons(update, context)
            else:
                await ask_recurrence(update, context)
        elif state == "sched_recurrence":
            rule = core.parse_recurrence(msg.text or "")
            if rule and rule.get("kind") in ("weekdays", "times") \
                    and not is_paid(uid):
                await upgrade_notice(
                    update, context,
                    "التكرار المتقدم بأيام محددة وأوقات متعددة",
                    back="home")
                return
            context.user_data["recurrence"] = rule
            await ask_buttons(update, context)
        elif state == "sched_button_link":
            await apply_post_button(update, context, core.preset_button(
                context.user_data.get("preset_key", ""), msg.text or ""))
        elif state in ("sched_buttons", "sched_buttons_custom"):
            # typed buttons directly (custom screen or shortcut)
            typed_rows = core.parse_inline_buttons(msg.text or "")
            if typed_rows:
                await apply_post_button(update, context, typed_rows)
            else:
                await confirm_schedule(update, context)
        elif state == "batch_collect":
            if (msg.text or "").strip() in ("تم", "done", "/done"):
                await batch_ask_config(update, context)
            else:
                await batch_item_received(update, context)
        elif state == "batch_config":
            await batch_create(update, context, msg.text or "")
        elif state == "template_name":
            context.user_data["template_name"] = (msg.text or "").strip() or "قالب"
            await show_template_body_choices(update, context)
        elif state == "template_build":
            typed = (msg.text or "").strip()
            if typed:
                parts = context.user_data.setdefault("template_parts", [])
                if parts and not parts[-1].endswith(("\n", " ")):
                    parts.append(" ")
                parts.append(typed)
            await show_template_builder(update, context)
        elif state and state.startswith("views_input:"):
            _p = state.split(":")
            context.user_data.pop("state", None)
            _value = stats_flex.parse_number(msg.text or "")
            _ch = store.get("channels", _p[2])
            _lang = user_language(uid)
            if _value is None or not _ch \
                    or _ch.get("added_by") != uid:
                await render(update, context, tr(
                    _lang,
                    "ما فهمت الرقم. اكتب عدد المشاهدات رقمًا فقط، "
                    "مثل: 5000",
                    "I did not understand the number. Write the "
                    "views count only, e.g. 5000"),
                    reply_markup=back_markup(f"ch_views:{_p[2]}"))
            else:
                await _apply_stats_pending(
                    update, context, _ch,
                    {"type": "views", "kind": _p[1], "label": "",
                     "value": _value}, _lang)
        elif state == "pending_search":
            await show_search_results(update, context,
                                      (msg.text or "").strip())
        elif state == "post_caption_edit":
            post_id = context.user_data.pop("caption_edit_post_id", "")
            context.user_data.pop("state", None)
            post = store.get("posts", post_id)
            if post and visible(post, uid, "created_by"):
                new_caption = (msg.text or "").strip()
                if new_caption in ("بدون", "none"):
                    new_caption = ""
                if (post.get("content") or {}).get("type") == "text":
                    post["content"] = {**post["content"],
                                       "text": new_caption}
                    post["caption"] = ""
                else:
                    post["caption"] = new_caption[:1024]
                store.put("posts", post_id, post)
                await post_detail(update, context, post_id, notice=tr(
                    user_language(uid), "عدّلت وصف المنشور.",
                    "Caption updated."))
            else:
                await show_pending(update, context)
        elif state == "media_search":
            query = (msg.text or "").strip()
            context.user_data.update({"media_query": query,
                                      "media_page": 1})
            context.user_data.pop("state", None)
            await show_media(update, context, notice=(
                f"نتائج البحث عن: {query}" if query else ""))
        elif state == "media_upload":
            content = extract_content(msg)
            if not content or content["type"] == "text":
                await render(update, context,
                             "أرسل صورة أو فيديو أو ملفًا. الوصف تقدر "
                             "تختاره بزر بعد الإرسال.",
                             reply_markup=back_markup("media"))
                return
            if msg.caption:
                await save_uploaded_media(update, context, content,
                                          msg.caption)
                return
            context.user_data.update(
                {"pending_media_content": content,
                 "state": "media_caption"})
            rows = [[InlineKeyboardButton(
                        label, callback_data=f"media_caption:{i}")
                     for i, label in enumerate(
                         MEDIA_CAPTION_CHOICES[start:start + 2], start)]
                    for start in range(0, len(MEDIA_CAPTION_CHOICES), 2)]
            rows.append([InlineKeyboardButton(
                "بدون وصف", callback_data="media_caption:none"),
                InlineKeyboardButton(
                    "أكتب وصفًا بنفسي (اختياري)",
                    callback_data="media_caption:type")])
            rows.append([InlineKeyboardButton("الرجوع للمكتبة",
                                              callback_data="media")])
            await render(update, context,
                "استلمت العنصر. اختر وصفه بزر عشان تلقاه في البحث، "
                "أو بدون وصف.",
                reply_markup=InlineKeyboardMarkup(rows))
        elif state == "media_caption_type":
            content = context.user_data.get("pending_media_content")
            if content:
                await save_uploaded_media(update, context, content,
                                          (msg.text or "").strip())
            else:
                await show_media(update, context)
        elif state == "role_type":
            raw = (msg.text or "").strip()
            if not raw.isdigit():
                await render(update, context,
                             "اكتب رقم المستخدم بس، أو ارجع واختر الشخص بزر.",
                             reply_markup=back_markup("role_add"))
                return
            role = context.user_data.get("role_choice")
            if not allowed(uid, "manage_roles") \
                    or role not in STORED_ROLES:
                clear_state(context)
                await deny(update, context)
                return
            store.put("roles", raw, {"user_id": int(raw), "role": role})
            clear_state(context)
            label = dict(ROLE_CHOICES).get(role, role)
            await show_roles(update, context,
                             notice=f"أضفت {raw} بصلاحية {label}")
        elif state == "role_add":
            parts = (msg.text or "").split()
            if not allowed(uid, "manage_roles"):
                clear_state(context)
                await deny(update, context)
                return
            if len(parts) != 2 or not parts[0].isdigit() \
                    or parts[1] not in ("admin", "editor", "viewer"):
                await render(update, context, "الصيغة: 123456789 editor",
                             reply_markup=back_markup("roles"))
                return
            store.put("roles", parts[0],
                      {"user_id": int(parts[0]), "role": parts[1]})
            clear_state(context)
            await render(update, context, f"أضفت {parts[0]} بصلاحية {parts[1]}",
                                 reply_markup=main_menu_for(uid))
        elif state == "restore":
            await restore_backup(update, context)
        else:
            # No waiting state: a direct request in chat, or option
            # buttons when ambiguous. Waiting states above are never
            # stolen by this route.
            await direct_chat_received(update, context)
    except ValueError as exc:
        # A mistyped time/ref must not strand a new user on a lone
        # Back button that abandons the flow: return to the same
        # step's buttons with the error as a notice.
        state = context.user_data.get("state")
        if state == "sched_when" and context.user_data.get("content"):
            await show_when(update, context, back_target="schedule",
                            notice=f"خطأ: {exc}")
            return
        if state == "add_channel":
            await render(update, context,
                         f"خطأ: {exc}\nحاول مرة ثانية أو اختر بالأزرار.",
                         reply_markup=back_markup("ch_add"))
            return
        markup = (back_markup("dtp:back_day")
                  if context.user_data.get("dtp") else BACK)
        await render(update, context,
                     f"خطأ: {exc}\nحاول مرة ثانية أو اختر بالأزرار.",
                     reply_markup=markup)


async def cmd_backup(update: Update, context):
    if await _maintenance_block(update, context):
        return
    if not allowed(update.effective_user.id, "backup"):
        return await deny(update, context)
    await send_backup(update, context)


async def cmd_restore(update: Update, context):
    if await _maintenance_block(update, context):
        return
    if not allowed(update.effective_user.id, "restore"):
        return await deny(update, context)
    context.user_data["state"] = "restore"
    await render(update, context, "أرسل ملف النسخة الاحتياطية JSON.",
                 reply_markup=BACK)


async def cmd_stats(update: Update, context):
    """ /stats: statistics screen with statistics-only actions."""
    if await _maintenance_block(update, context):
        return
    track_user(update)
    if not allowed(update.effective_user.id, "view"):
        return await deny(update, context)
    if not await ensure_access(update, context):
        return
    await show_stats(update, context)


async def cmd_log(update: Update, context):
    """ /log: publishing log with filters/channel/pagination branches."""
    if await _maintenance_block(update, context):
        return
    track_user(update)
    if not allowed(update.effective_user.id, "view"):
        return await deny(update, context)
    if not await ensure_access(update, context):
        return
    await show_log(update, context)


# ------------------------------------------------------- command menu
# Telegram's "/" menu (the button beside the message box, like /start
# and /help in BotFather). Each entry is its own command and opens a
# own screen: /help, /terms, /privacy, /settings, /language, /log
# and /stats contain only their own branches, with no cross-buttons
# into one another.
BOT_COMMANDS = {
    "ar": [
        ("start", "القائمة الرئيسية"),
        ("features", "خصائص البوت مرتبة من الأقوى"),
        ("language", "تغيير اللغة"),
        ("plans", "الاشتراك والخطط"),
        ("help", "المساعدة وشرح الاستخدام"),
        ("settings", "الإعدادات"),
        ("protection", "حماية القناة والنقاش"),
        ("stats", "الإحصائيات"),
        ("log", "سجل النشر"),
        ("terms", "الشروط والأحكام"),
        ("privacy", "سياسة الخصوصية"),
        ("myid", "رقم حسابي"),
    ],
    "en": [
        ("start", "Main menu"),
        ("features", "Bot features, strongest first"),
        ("language", "Change language"),
        ("plans", "Subscription and plans"),
        ("help", "Help and how to use"),
        ("settings", "Settings"),
        ("protection", "Channel and discussion protection"),
        ("stats", "Statistics"),
        ("log", "Publishing log"),
        ("terms", "Terms and Conditions"),
        ("privacy", "Privacy Policy"),
        ("myid", "My account ID"),
    ],
}


def bot_commands(lang: str = "ar") -> list[BotCommand]:
    return [BotCommand(command, description)
            for command, description in
            BOT_COMMANDS[normalize_language(lang)]]


async def setup_bot_commands(bot) -> None:
    """Publish the "/" command menu via setMyCommands.

    Arabic is the default menu; Arabic and English menus are also set
    per language_code so Telegram shows each user their language.
    No manual BotFather /setcommands step is needed.
    """
    await bot.set_my_commands(bot_commands("ar"))
    await bot.set_my_commands(bot_commands("ar"), language_code="ar")
    await bot.set_my_commands(bot_commands("en"), language_code="en")


# ---------------------------------------------------------------- runtime
def health_payload() -> dict:
    """Small, secret-free payload for Render/GitHub keep-awake checks."""
    age = (None if _LAST_SCHEDULER_TICK is None else
           round(time.monotonic() - _LAST_SCHEDULER_TICK, 1))
    return {"ok": True, "service": "telegram-automation-bot",
            "store": store.backend, "build": BUILD_ID,
            "uptime_seconds": round(
                (datetime.now(timezone.utc) - STARTED_AT).total_seconds()),
            "scheduler_age_seconds": age}


class HealthHandler(BaseHTTPRequestHandler):
    """Health endpoint used to keep a free Render service awake.

    GET /health (and / for convenience) returns 200 JSON. HEAD is also
    supported for monitors that do not need a body. Other paths return
    404 so a wrong URL is obvious in the GitHub Actions log.
    """

    def _respond(self, include_body: bool = True):
        if urlparse(self.path).path not in ("/", "/health"):
            body = json.dumps({"ok": False, "error": "not found"}).encode()
            status = 404
        else:
            body = json.dumps(health_payload()).encode()
            status = 200
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if include_body:
            self.wfile.write(body)

    def do_GET(self):
        self._respond(include_body=True)

    def do_HEAD(self):
        self._respond(include_body=False)

    def log_message(self, *args):
        pass


def start_health_server(port: int | None = None):
    """Start /health on Render's PORT; returns (server, thread)."""
    if port is None:
        port = int(os.environ.get("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    print(f"[bot] health endpoint listening on port {port}: /health")
    return server, thread



async def _credit_ad_balance(uid, amount):
    amount = core.safe_int(amount)
    if not uid or amount <= 0:
        return
    def _fn(current):
        doc = dict(current.get(("ad_balances", str(uid))) or
                   {"id": str(uid), "balance": 0})
        doc["balance"] = core.safe_int(doc.get("balance")) + amount
        return {("ad_balances", str(uid)): doc}, True
    store.transact_docs([("ad_balances", str(uid))], _fn)


def _settle_ad_deal(deal, credits) -> bool:
    """Atomically move a live deal to its settled state and credit
    in-bot balances, so a crash/retry can neither lose the owner's
    share nor credit it twice. credits: {uid: amount}."""
    keys = [("ad_deals", deal["id"])] + [
        ("ad_balances", str(uid)) for uid, amt in credits.items()
        if uid and core.safe_int(amt) > 0]
    def _fn(current):
        fresh = current.get(("ad_deals", deal["id"])) or {}
        if fresh.get("status") != "live":
            return {}, False
        updates = {("ad_deals", deal["id"]): deal}
        for uid, amt in credits.items():
            amt = core.safe_int(amt)
            if not uid or amt <= 0:
                continue
            doc = dict(current.get(("ad_balances", str(uid))) or
                       {"id": str(uid), "balance": 0})
            doc["balance"] = core.safe_int(doc.get("balance")) + amt
            updates[("ad_balances", str(uid))] = doc
        return updates, True
    return bool(store.transact_docs(keys, _fn))


_AD_PUBLISH_LOCK = asyncio.Lock()


async def _publish_ad_deal(bot, deal):
    async with _AD_PUBLISH_LOCK:
        fresh = store.get("ad_deals", deal.get("id") or "") or deal
        if fresh.get("status") == "live":
            return fresh
        if fresh.get("status") != "paid_escrow":
            return None
        return await _publish_ad_deal_locked(bot, fresh)


async def _publish_ad_deal_locked(bot, deal):
    """Publish a paid escrow deal; refund in full if impossible.

    Returns the published deal, or None while a retry is pending
    (or after a full refund for a missing channel)."""
    import ads_market
    ch = store.get("channels", deal.get("channel_doc") or "")
    if not ch or not ch.get("chat_id"):
        refunded = False
        if deal.get("charge_id"):
            try:
                await bot.refund_star_payment(
                    deal["advertiser"], deal["charge_id"])
                refunded = True
            except Exception:
                pass
        deal["status"] = ("refunded_unpublished" if refunded
                          else "refund_failed")
        store.put("ad_deals", deal["id"], deal)
        try:
            await bot.send_message(
                deal["advertiser"],
                "تعذر نشر إعلانك لأن القناة غير متاحة، و"
                + ("تم استرداد مبلغك كاملًا." if refunded
                   else "سجلنا الاسترداد للمراجعة."))
        except Exception:
            pass
        return None
    try:
        sent = await bot.send_message(ch.get("chat_id"),
                                      deal["ad_text"])
    except Exception:
        deal["publish_attempts"] = core.safe_int(
            deal.get("publish_attempts")) + 1
        deal["last_publish_attempt_at"] = core.iso(
            datetime.now(timezone.utc))
        paid_at = core.parse_iso(deal.get("paid_at") or "")
        stale = paid_at and datetime.now(timezone.utc) - paid_at \
            > timedelta(days=1)
        if deal["publish_attempts"] >= 20 or stale:
            refunded = False
            if deal.get("charge_id"):
                try:
                    await bot.refund_star_payment(
                        deal["advertiser"], deal["charge_id"])
                    refunded = True
                except Exception:
                    pass
            deal["status"] = ("refunded_unpublished" if refunded
                              else "refund_failed")
            try:
                await bot.send_message(
                    deal["advertiser"],
                    "تعذر نشر إعلانك رغم إعادة المحاولة، و"
                    + ("تم استرداد مبلغك كاملًا." if refunded
                       else "سجلنا الاسترداد للمراجعة."))
            except Exception:
                pass
        store.put("ad_deals", deal["id"], deal)
        return None
    deal = ads_market.mark_published(deal, sent.message_id)
    store.put("ad_deals", deal["id"], deal)
    for target, text in (
            (deal["advertiser"],
             "نشر إعلانك والمبلغ محجوز حتى إتمام المدة "
             "والتحقق من بقائه ظاهرًا."),
            (deal["channel_owner"],
             "نشر الإعلان في قناتك. حصتك 90% تضاف "
             "لرصيدك بعد إتمام المدة والتحقق.\n"
             + ads_market.payout_notice(deal.get("amount")))):
        try:
            await bot.send_message(target, text)
        except Exception:
            pass
    return deal


async def verify_ad_deals(bot):
    """Verify live ads still visible; refund/credit automatically.

    Each deal is isolated: one corrupt deal never blocks the rest.
    Visibility is probed at most every 6 hours (forwarding the ad
    to the owner every 30s tick spammed their private chat), a
    probe failure that is not clearly "message gone" (owner
    blocked the bot, kicked, network) is unknown, never a
    deletion, and a proportional early-delete refund is credited
    internally because Telegram only refunds a whole charge."""
    import ads_market
    now = datetime.now(timezone.utc)
    for deal in store.list("ad_deals"):
        try:
            if not isinstance(deal, dict):
                continue
            if deal.get("status") in ("pending_owner",
                                      "awaiting_payment"):
                created = core.parse_iso(
                    deal.get("created_at") or "")
                if created and now - created > timedelta(days=7):
                    deal["status"] = "expired"
                    store.put("ad_deals", deal["id"], deal)
                    try:
                        await bot.send_message(
                            deal["advertiser"],
                            "انتهت مهلة طلب إعلانك المعلّق "
                            "وألغي بلا أي خصم.")
                    except Exception:
                        pass
                continue
            if deal.get("status") == "paid_escrow":
                last = core.parse_iso(
                    deal.get("last_publish_attempt_at") or "")
                if not last or now - last > timedelta(minutes=5):
                    await _publish_ad_deal(bot, deal)
                continue
            if deal.get("status") != "live":
                continue
            ends = core.parse_iso(deal.get("ends_at") or "")
            if True:
                # Probe visibility also at/after the end: never
                # credit the full share without a final check.
                last = core.parse_iso(
                    deal.get("last_verified_at") or "")
                if last and now - last < timedelta(hours=6) \
                        and not (ends and now >= ends):
                    continue
                ch = store.get("channels",
                               deal.get("channel_doc") or "")
                if not ch or not deal.get("message_id"):
                    continue  # unknown, never punish on missing data
                try:
                    forwarded = await bot.forward_message(
                        deal["channel_owner"], ch.get("chat_id"),
                        deal["message_id"])
                    visible = True
                    try:
                        await bot.delete_message(
                            deal["channel_owner"],
                            forwarded.message_id)
                    except Exception:
                        pass
                except Exception as exc:
                    msg = str(exc).lower()
                    gone = ("message to forward not found" in msg
                            or "message not found" in msg) and not any(
                                k in msg for k in (
                                    "blocked", "kicked",
                                    "chat not found", "forbidden"))
                    if not gone:
                        continue  # unknown: no refund, no penalty
                    visible = False
                if visible:
                    deal["last_verified_at"] = core.iso(now)
                deal, action = ads_market.verify_outcome(
                    deal, visible, at=now)
            if action not in ("refund", "credit_owner"):
                store.put("ad_deals", deal["id"], deal)
            if action == "refund":
                refund_amount = core.safe_int(
                    deal.get("refund_amount"))
                amount = core.safe_int(deal.get("amount"))
                owner_share = core.safe_int(
                    deal.get("owner_credited"))
                if refund_amount >= amount and amount > 0 \
                        and deal.get("charge_id"):
                    refunded = False
                    try:
                        await bot.refund_star_payment(
                            deal["advertiser"], deal["charge_id"])
                        refunded = True
                    except Exception:
                        pass
                    if refunded:
                        if not _settle_ad_deal(
                                deal, {deal["channel_owner"]:
                                       owner_share}):
                            continue
                        note = (f"ورد مبلغك كاملًا {amount} نجمة "
                                "عبر تلجرام.")
                    else:
                        if not _settle_ad_deal(deal, {
                                deal["advertiser"]: refund_amount,
                                deal["channel_owner"]: owner_share}):
                            continue
                        note = (f"تعذر رد النجوم عبر تلجرام، "
                                f"فأضيف {refund_amount} نجمة "
                                "لرصيدك داخل البوت بدلًا من ذلك.")
                else:
                    if not _settle_ad_deal(deal, {
                            deal["advertiser"]: refund_amount,
                            deal["channel_owner"]: owner_share}):
                        continue
                    note = (f"أضيف {refund_amount} نجمة لرصيدك "
                            "داخل البوت مقابل الجزء غير المنفذ، "
                            f"و{owner_share} نجمة لصاحب القناة "
                            "مقابل الجزء المنفذ.")
                for target in (deal["advertiser"],
                               deal["channel_owner"]):
                    try:
                        await bot.send_message(
                            target,
                            "حذف الإعلان قبل إتمام مدته. "
                            + (note if target == deal["advertiser"]
                               else "أضيفت حصتك التناسبية "
                                    f"{owner_share} نجمة لرصيدك "
                                    "داخل البوت.\n"
                                    + ads_market.payout_notice(
                                        deal.get("amount"),
                                        share=owner_share)))
                    except Exception:
                        pass
            elif action == "credit_owner":
                if not _settle_ad_deal(deal, {
                        deal["channel_owner"]:
                        deal.get("owner_credited")}):
                    continue
                for target, text in (
                        (deal["channel_owner"],
                         f"اكتمل الإعلان وأضيفت حصتك "
                         f"{deal.get('owner_credited')} نجمة "
                         "لرصيدك داخل البوت.\n"
                         + ads_market.payout_notice(
                             deal.get("amount"),
                             share=deal.get("owner_credited"))),
                        (deal["advertiser"],
                         "اكتملت مدة إعلانك وتم التحقق من بقائه.")):
                    try:
                        await bot.send_message(target, text)
                    except Exception:
                        pass
        except Exception as exc:
            print(f"[ad-deals] {deal.get('id') if isinstance(deal, dict) else '?'}: {exc}")
            continue


_APPROVAL_LOCK = asyncio.Lock()


async def approval_reminder_check(app):
    """Approval-before-publish and custom reminder minutes."""
    async with _APPROVAL_LOCK:
        await _approval_reminder_check_inner(app)


async def _approval_reminder_check_inner(app):
    now = datetime.now(timezone.utc)
    for post in store.list("posts"):
        if post.get("status") != "pending":
            continue
        ch = store.get("channels", post.get("channel_doc"))
        if not ch:
            continue
        when = core.parse_iso(post.get("scheduled_at"))
        if not when:
            continue
        owner = ch.get("added_by")
        if core.safe_bool(ch.get("approval_before_publish")) \
                and not post.get("approved") \
                and not post.get("approval_sent"):
            lead = core.safe_int(ch.get("approval_minutes"), 60)
            lead = min(10080, max(0, lead if lead else 60))
            if now >= when - timedelta(minutes=lead):
                post["approval_sent"] = True
                store.put("posts", post["id"], post)
                try:
                    await app.bot.send_message(
                        owner,
                        f"منشور بانتظار موافقتك قبل النشر في "
                        f"{ch.get('title')}. إن لم ترد يتصرف "
                        "البوت حسب اختيارك المسبق.",
                        reply_markup=InlineKeyboardMarkup([[
                            InlineKeyboardButton(
                                "موافقة على النشر",
                                callback_data=f"jb:approve_post:{post['id']}"),
                            InlineKeyboardButton(
                                "إيقاف المنشور",
                                callback_data=f"jb:hold_post:{post['id']}")]]))
                except Exception:
                    pass
        if core.safe_bool(ch.get("approval_before_publish")) \
                and not post.get("approved") and now >= when \
                and ch.get("approval_default") != "publish":
            post["status"] = "held"
            store.put("posts", post["id"], post)
            continue
        if core.safe_bool(ch.get("approval_before_publish")) \
                and not post.get("approved"):
            continue  # the approval request is the notice
        reminder = (60 if ch.get("reminder_minutes") is None
                    else core.safe_int(ch.get("reminder_minutes")))
        reminder = min(10080, max(0, reminder))
        if reminder and not post.get("reminder_sent") \
                and when - timedelta(minutes=reminder) <= now < when:
            post["reminder_sent"] = True
            store.put("posts", post["id"], post)
            try:
                await app.bot.send_message(
                    owner,
                    f"تذكير: منشورك في {ch.get('title')} ينشر "
                    f"بعد {reminder} دقيقة تقريبًا.")
            except Exception:
                pass


_SCHEDULER_INSTANCE = None


def _scheduler_lease() -> bool:
    """One scheduler leader across overlapping deploys: an atomic
    90s lease in settings, renewed every 30s tick. A second
    instance waits instead of double-publishing/crediting."""
    global _SCHEDULER_INSTANCE
    if _SCHEDULER_INSTANCE is None:
        import uuid as _uuid
        _SCHEDULER_INSTANCE = _uuid.uuid4().hex
    now = datetime.now(timezone.utc)
    def _fn(current):
        doc = dict(current.get(("settings", "scheduler_lease")) or
                   {"id": "scheduler_lease"})
        expires = core.parse_iso(doc.get("expires_at") or "")
        if doc.get("holder") not in (None, _SCHEDULER_INSTANCE) \
                and expires and expires > now:
            return {}, False
        doc["holder"] = _SCHEDULER_INSTANCE
        doc["expires_at"] = core.iso(now + timedelta(seconds=90))
        return {("settings", "scheduler_lease"): doc}, True
    try:
        return bool(store.transact_docs(
            [("settings", "scheduler_lease")], _fn))
    except Exception:
        return True  # storage hiccup: keep publishing, as before


async def scheduler_loop(app: Application):
    global _LAST_SCHEDULER_TICK
    tick = 0
    while True:
        _LAST_SCHEDULER_TICK = time.monotonic()
        tick += 1
        if not await asyncio.to_thread(_scheduler_lease):
            await asyncio.sleep(30)
            continue
        steps = [
            ("resume_pauses", lambda: word_actions.resume_expired_pauses(
                bot_module(), app)),
            ("approval", lambda: approval_reminder_check(app)),
            ("publish_due", lambda: publish_due(app)),
            ("ad_deals", lambda: verify_ad_deals(app.bot)),
            ("welcomes", lambda: jabal_actions.process_pending_welcomes(
                bot_module(), app.bot)),
            ("limit_queue", lambda: promote_limit_queue(app)),
            ("batch_cycles", lambda: advance_batch_cycles(app)),
            ("reminders", lambda: word_actions.reminders_check(
                bot_module(), app)),
            ("conditional", lambda: milestone_actions.conditional_check(
                bot_module(), app)),
            ("milestones", lambda: milestone_actions.milestones_check(
                bot_module(), app)),
            ("pre_publish_alerts", lambda: pre_publish_alerts(app)),
        ]
        if tick % 120 == 0:  # hourly checks
            steps += [
                ("expiry_alerts", lambda: plan_expiry_alerts(app)),
                ("growth_alert", lambda: growth_alert_check(app)),
                ("low_stock", lambda: low_stock_check(app)),
                ("silence", lambda: pack5_actions.silence_check(
                    bot_module(), app)),
                ("weekly_reports", lambda: weekly_reports_check(app)),
                ("views_reminders", lambda: views_reminders_check(app)),
                ("auto_backup", lambda: auto_backup_check(app)),
                ("periodic", lambda: jabal_actions.periodic_checks(
                    bot_module(), app)),
                ("lifecycle", lambda: post_lifecycle_check(app)),
            ]
        for name, step in steps:
            try:
                await step()
            except Exception as exc:
                # One failing step never starves the others.
                print(f"[scheduler:{name}] {exc}")
                try:
                    _m = store.get("settings", "outage_alert") or {
                        "id": "outage_alert", "at": ""}
                    _last = core.parse_iso(_m.get("at") or "")
                    if not _last or datetime.now(timezone.utc) \
                            - _last > timedelta(hours=1):
                        _m["at"] = core.iso(
                            datetime.now(timezone.utc))
                        store.put("settings", "outage_alert", _m)
                        await notify_owners(
                            app.bot,
                            "تنبيه عطل: المجدول أو التخزين واجه "
                            f"خطأ في {name}: {str(exc)[:200]}",
                            "owner_alerts")
                except Exception:
                    pass
        if tick % 120 == 0:
            try:
                purge_expired_trash()
            except Exception as exc:
                print(f"[scheduler:purge_trash] {exc}")
        await asyncio.sleep(30)


async def post_init(app: Application):
    try:
        await setup_bot_commands(app.bot)
        print("[bot] command menu set: " +
              " ".join("/" + c.command for c in bot_commands("ar")))
    except TelegramError as exc:
        # A menu failure must never stop scheduling/publishing.
        print(f"[bot] setMyCommands failed: {exc}")
    asyncio.create_task(store.awarm())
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
    request = HTTPXRequest(connection_pool_size=32, connect_timeout=5.0,
                           read_timeout=20.0, write_timeout=20.0,
                           pool_timeout=5.0)
    app = (Application.builder().token(TOKEN).post_init(post_init)
           .request(request)
           .get_updates_request(HTTPXRequest(
               connection_pool_size=8, connect_timeout=5.0,
               read_timeout=30.0, write_timeout=20.0, pool_timeout=5.0))
           # One slow screen must not queue every other tap behind it.
           .concurrent_updates(True)
           .build())
    register_handlers(app)
    # Never drop pending updates: a Stars payment made while the
    # bot was restarting must still be delivered and granted
    # (payment handlers are idempotent by charge id).
    app.run_polling(drop_pending_updates=False,
                    allowed_updates=Update.ALL_TYPES)


async def on_error(update, context):
    """Never fail silently: log the traceback for Render Logs and tell
    the user something went wrong instead of leaving them waiting.
    Polling errors (e.g. Conflict from a second instance using the
    same token) have no chat to reply to, so they are only logged."""
    err = context.error
    print(f"[error] {type(err).__name__}: {err}")
    traceback.print_exception(type(err), err, err.__traceback__)
    if "conflict" in str(err).lower():
        print("[error] Conflict: another instance is polling with the "
              "same bot token. Suspend the old quiz-yourself-bot "
              "Render service so only this service runs.")
    chat = getattr(update, "effective_chat", None)
    if chat is not None and not getattr(update, "effective_user", None):
        try:
            await context.bot.send_message(
                chat.id, "صار خطأ داخلي وما اكتمل طلبك. جرّب مرة ثانية.")
        except Exception:
            pass
    elif chat is not None:
        try:
            clear_state(context)
            rows = [[InlineKeyboardButton(
                "القائمة الرئيسية", callback_data="home")]]
            if update.effective_user.id in OWNER_IDS:
                rows.insert(0, [InlineKeyboardButton(
                    "لوحة المالك", callback_data="owner_dash")])
            await render(
                update, context,
                "صار خطأ داخلي وما اكتمل طلبك.\n\n"
                "ألغيت الخطوة الحالية عشان ما تلخبط التنقل. "
                "جرّب مرة ثانية من الأزرار تحت.",
                reply_markup=InlineKeyboardMarkup(rows),
                fresh=getattr(update, "callback_query", None) is None)
        except Exception:
            pass


def _current_command(handler):
    """Drop a command that lost the concurrent-update race.

    Recording the command also makes any older Contact/Ads navigation
    tap stale, so it cannot overwrite this command's screen afterwards.
    """
    async def wrapped(update, context):
        token = _TAP_CACHE.set(_new_tap_cache())
        started = time.monotonic()
        hits0 = getattr(store, "hits", 0)
        misses0 = getattr(store, "misses", 0)
        head = "command"
        try:
            await _wrapped_inner(update, context)
        finally:
            _record_tap_stats(head, started, hits0, misses0)
            _TAP_CACHE.reset(token)

    async def _wrapped_inner(update, context):
        if _record_ui_update(update, context):
            # Any command abandons a half-finished button flow (e.g.
            # add-channel) instead of being read as its text input.
            clear_state(context)
            user = getattr(update, "effective_user", None)
            if user is not None:
                text0 = ((getattr(update, "message", None).text or "")
                         if getattr(update, "message", None) else "")
                cmd0 = text0.split()[0].split("@")[0].lstrip("/").lower() \
                    if text0.startswith("/") else ""
                await _prefetch_tap(user.id, {
                    "settings": "settings", "plans": "plans",
                    "stats": "stats", "log": "log",
                    "devtools": "dev", "backup": "backup",
                }.get(cmd0, ""))
                await track_and_notify(update, context)
                text = ((getattr(update, "message", None).text or "")
                        if getattr(update, "message", None) else "")
                command = text.split()[0].split("@")[0].lower() \
                    if text.startswith("/") else ""
                if is_banned(user.id) and command not in (
                        "/help", "/terms", "/privacy"):
                    await show_banned(update, context)
                    return
                if not is_unlimited(user.id) and \
                        not RATE_LIMITER.allow(
                            f"cmd:{user.id}", 20):
                    await render(update, context, tr(
                        user_language(user.id),
                        "هدّي شوي: سعة الأوامر 20 بالدقيقة. "
                        "حاول بعد دقيقة.",
                        "Slow down: command limit is 20/minute. "
                        "Try again in a minute."),
                        reply_markup=back_markup())
                    return
            await handler(update, context)
    return wrapped


def register_handlers(app):
    """All handlers; every BOT_COMMANDS entry has its own handler."""
    app.add_handler(CommandHandler("start", _current_command(cmd_start)))
    app.add_handler(CommandHandler("myid", _current_command(cmd_myid)))
    app.add_handler(CommandHandler(
        "protection", _current_command(
            lambda u, c: jabal_actions.show_protection_home(
                bot_module(), u, c))))
    app.add_handler(CommandHandler(
        "control", _current_command(
            lambda u, c: jabal_actions.cmd_control(
                bot_module(), u, c))))
    app.add_handler(CommandHandler(
        "report", _current_command(
            lambda u, c: jabal_actions.cmd_report(
                bot_module(), u, c))))
    # In-group staff moderation commands by reply (group_commands).
    app.add_handler(CommandHandler(
        ["ban", "kick", "restrict", "mute", "warn", "delete",
         "del", "unban", "unmute", "unrestrict", "pin", "unpin",
         "lock", "unlock", "slow", "slowmode", "info", "rules",
         "welcome", "clean", "purge"],
        lambda u, c: jabal_actions.on_group_message(
            bot_module(), u, c)))
    app.add_handler(CommandHandler(
        "features", _current_command(show_features)))
    app.add_handler(CommandHandler("help", _current_command(show_help)))
    app.add_handler(CommandHandler(
        "settings", _current_command(show_settings)))
    app.add_handler(CommandHandler(
        "language", _current_command(show_language)))
    app.add_handler(CommandHandler("terms", _current_command(show_terms)))
    app.add_handler(CommandHandler(
        "privacy", _current_command(show_privacy)))
    app.add_handler(CommandHandler("backup", _current_command(cmd_backup)))
    app.add_handler(CommandHandler(
        "restore", _current_command(cmd_restore)))
    app.add_handler(CommandHandler("log", _current_command(cmd_log)))
    app.add_handler(CommandHandler("stats", _current_command(cmd_stats)))
    app.add_handler(CommandHandler("plans", _current_command(show_plans)))
    app.add_handler(CommandHandler(
        "devtools", _current_command(cmd_devtools)))
    app.add_handler(CommandHandler(
        "owner", _current_command(cmd_owner)))
    app.add_handler(PreCheckoutQueryHandler(on_pre_checkout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT,
                                   on_successful_payment))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageReactionHandler(
        on_message_reaction_count,
        message_reaction_types=(
            MessageReactionHandler.MESSAGE_REACTION_COUNT_UPDATED)))
    app.add_handler(MessageHandler(
        filters.UpdateType.EDITED_MESSAGE, on_message))
    app.add_handler(MessageHandler(
        filters.ALL & (~filters.COMMAND | filters.Command("ai")),
        on_message))
    app.add_error_handler(on_error)


if __name__ == "__main__":
    main()
