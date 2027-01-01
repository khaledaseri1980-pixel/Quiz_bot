"""Devtools shows today's additions (Khaled 2027-01-01).

Simulations: owner sees strong-flash counter, join-our-channels
gate after first use, hidden setup service and new plan request
capacities; malformed counter data; limit reached; non-owner
denied; no secrets in the text.
"""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ai_assistant
import bot
import store as store_module

OWNER = 950001
STRANGER = 950002


def setup_bot(tmp_path, monkeypatch):
    fresh = store_module.JsonStore(str(tmp_path / "data.json"))
    monkeypatch.setattr(bot, "store", fresh)
    monkeypatch.setattr(bot, "OWNER_IDS", {OWNER})
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append(text)

    monkeypatch.setattr(bot, "render", fake_render)
    return fresh, seen


def make_update(uid):
    return SimpleNamespace(
        update_id=1, callback_query=None,
        effective_user=SimpleNamespace(
            id=uid, username="user", first_name="User",
            language_code="ar"),
        effective_chat=SimpleNamespace(id=99),
        effective_message=SimpleNamespace(message_id=50, chat_id=99))


def make_context():
    return SimpleNamespace(user_data={}, bot=None,
                           application=SimpleNamespace(
                               create_task=lambda coro: coro.close()))


def test_devtools_today_section(tmp_path, monkeypatch):
    fresh, _seen = setup_bot(tmp_path, monkeypatch)
    fresh.put("ai_usage", bot._strong_day_id(),
              {"id": bot._strong_day_id(), "strong_count": 7})
    fresh.put("users", "1", {"id": "1", "first_use_at": "2027-01-01"})
    fresh.put("users", "2", {"id": "2"})
    text = bot.dev_status_text()
    assert "إضافات اليوم" in text
    assert "المستعمل اليوم 7/20" in text
    assert "المتبقي 13" in text
    assert "للمشتركين فقط" in text
    assert "بوابة قنواتنا: بعد أول استخدام حقيقي" in text
    assert "@EnglishIdiomDaily" in text and "@Kahrabidia" in text
    assert "أكملوا أول استخدام: 1" in text
    assert "خدمة إعداد قناة كاملة: مخفية مؤقتًا" in text
    caps = ai_assistant.MONTHLY_CREDIT_LIMITS
    assert f"مجاني {caps['free']}" in text
    assert f"أساسية {caps['basic']}" in text
    assert f"وكالات {caps['agency']}" in text
    # No secret values, only whether the key is set.
    assert "GEMINI_API_KEY مضبوط" in text or \
        "GEMINI_API_KEY غير مضبوط" in text


def test_devtools_strong_limit_and_malformed(tmp_path, monkeypatch):
    fresh, _seen = setup_bot(tmp_path, monkeypatch)
    fresh.put("ai_usage", bot._strong_day_id(),
              {"id": bot._strong_day_id(), "strong_count": 20})
    text = bot.dev_status_text()
    assert "المستعمل اليوم 20/20" in text
    assert "متوقف اليوم لبلوغ الحد" in text
    fresh.put("ai_usage", bot._strong_day_id(),
              {"id": bot._strong_day_id(), "strong_count": "عبث"})
    assert bot._strong_used_today() == 0
    assert "المستعمل اليوم 0/20" in bot.dev_status_text()
    fresh.put("ai_usage", bot._strong_day_id(),
              {"id": bot._strong_day_id(), "strong_count": -5})
    assert bot._strong_used_today() == 0


def test_devtools_health_comprehensive(tmp_path, monkeypatch):
    fresh, _seen = setup_bot(tmp_path, monkeypatch)
    fresh.put("ai_usage", bot._strong_day_id(),
              {"id": bot._strong_day_id(), "strong_count": 3})
    text = bot.dev_health_text()
    assert "فحص الصحة الشامل" in text
    assert "المجدول:" in text
    assert "التخزين:" in text
    assert "جيماني:" in text
    assert "الفلاش القوي اليوم: 3/20" in text
    assert bot.BUILD_ID in text


def test_devtools_owner_only(tmp_path, monkeypatch):
    _fresh, seen = setup_bot(tmp_path, monkeypatch)
    asyncio.run(bot.show_devtools(make_update(OWNER), make_context()))
    assert any("إضافات اليوم" in t for t in seen)
    seen.clear()
    asyncio.run(bot.show_devtools(make_update(STRANGER),
                                  make_context()))
    assert not any("إضافات اليوم" in t for t in seen)
    # Buttons unchanged: no crowding added.
    callbacks = [b.callback_data
                 for row in bot.devtools_menu().inline_keyboard
                 for b in row]
    assert callbacks == ["dev:status", "dev:failures", "dev:commands",
                         "dev:health", "dev:publish_due",
                         "dev:test_alert", "owner_broadcast",
                         "ownl:broadcasts:0", "home"]


# --- targeted broadcast + per-category statistics (same day) ---
import core
from datetime import datetime, timedelta, timezone


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))
        return SimpleNamespace(message_id=1, chat_id=chat_id)


def add_user(fresh, uid, plan="free", username="", banned=False,
             expires_days=None):
    fresh.put("users", str(uid),
              {"id": str(uid), "username": username,
               "first_name": f"U{uid}", "banned": banned,
               "first_seen": core.iso(datetime.now(timezone.utc)),
               "last_seen": core.iso(datetime.now(timezone.utc))})
    if plan != "free":
        fresh.put("subscriptions", str(uid),
                  {"id": str(uid), "user_id": uid, "plan": plan,
                   "expires_at": core.iso(
                       datetime.now(timezone.utc)
                       + timedelta(days=expires_days or 30))})


def test_broadcast_categories_sorted_and_specific_user(
        tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_user(fresh, 11)
    add_user(fresh, 12, plan="pro", username="pro12")
    add_user(fresh, 13, plan="basic")
    add_user(fresh, 14, banned=True)
    bot.invalidate_owner_snapshot()
    ctx = make_context()
    ctx.bot = FakeBot()
    # Paid category sorted strongest plan first, banned excluded.
    asyncio.run(bot.owner_broadcast_audience_chosen(
        make_update(OWNER), ctx, "paid"))
    assert "الفئة: المدفوعون (2 مستلم)" in seen[-1]
    assert seen[-1].index("U12") < seen[-1].index("U13")
    # Specific user by username, preview, confirm, send, log.
    asyncio.run(bot.owner_broadcast_audience_chosen(
        make_update(OWNER), ctx, "user"))
    assert ctx.user_data["state"] == "owner_broadcast_user"
    asyncio.run(bot.owner_broadcast_user_received(
        make_update(OWNER), ctx, "@pro12"))
    assert "المستلم: U12" in seen[-1]
    asyncio.run(bot.owner_broadcast_text_received(
        make_update(OWNER), ctx, "إعلان خاص"))
    assert "الفئة: مستخدم معين | المستلمون: 1" in seen[-1]
    asyncio.run(bot.do_owner_broadcast(make_update(OWNER), ctx))
    assert ctx.bot.sent == [(12, "إعلان خاص")]
    arc = fresh.get("settings", "broadcast_archive")
    assert arc["entries"][-1]["audience"] == "user"
    assert arc["entries"][-1]["recipients"] == [12]
    # Unknown / banned specific user sends nothing.
    asyncio.run(bot.owner_broadcast_user_received(
        make_update(OWNER), ctx, "999999"))
    assert "ما لقيت مستخدمًا" in seen[-1]
    asyncio.run(bot.owner_broadcast_user_received(
        make_update(OWNER), ctx, "14"))
    assert "محظور" in seen[-1]
    assert ctx.bot.sent == [(12, "إعلان خاص")]


def test_broadcast_parallel_second_blocked(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_user(fresh, 21)
    bot.invalidate_owner_snapshot()
    ctx = make_context()
    ctx.bot = FakeBot()
    ctx.user_data.update({"owner_bc_text": "أول",
                          "owner_bc_audience": "all"})

    async def scenario():
        await bot._BROADCAST_LOCK.acquire()
        try:
            await bot.do_owner_broadcast(make_update(OWNER), ctx)
        finally:
            bot._BROADCAST_LOCK.release()

    asyncio.run(scenario())
    assert "في إعلان يُرسل الحين" in seen[-1]
    assert ctx.bot.sent == []
    assert ctx.user_data["owner_bc_text"] == "أول"  # kept, not lost


def test_plan_category_stats_all_data(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_user(fresh, 31)
    add_user(fresh, 32, plan="pro", expires_days=3)
    add_user(fresh, 33, plan="agency")
    fresh.put("channels", "c1", {"id": "c1", "added_by": 31,
                                 "chat_type": "channel"})
    fresh.put("channels", "c2", {"id": "c2", "added_by": 32,
                                 "chat_type": "supergroup"})
    fresh.put("posts", "p1", {"id": "p1", "created_by": 32,
                              "status": "pending"})
    fresh.put("posts", "p2", {"id": "p2", "created_by": 32,
                              "status": "published"})
    fresh.put("templates", "t1", {"id": "t1", "added_by": 32})
    fresh.put("media", "m1", {"id": "m1", "added_by": 33})
    month = core.now_tz(bot.TZ_NAME).strftime("%Y-%m")
    fresh.put("ai_usage", "a1", {"id": "a1", "user_id": 32,
                                 "day": month, "credits": 100})
    fresh.put("payments", "pay1", {"id": "pay1", "user_id": 32,
                                  "plan": "pro", "stars": 400})
    fresh.put("payments", "pay2", {"id": "pay2", "user_id": 33,
                                  "plan": "agency", "stars": 2500})
    bot.invalidate_owner_snapshot()
    asyncio.run(bot.show_owner_plan_stats(
        make_update(OWNER), make_context()))
    text = seen[-1]
    for title in ("المجانية", "الأساسية", "الاحترافية", "الفرق",
                  "الوكالات", "الكل"):
        assert title in text
    assert "الاحترافية: 1 مستخدم" in text
    assert "مجموعات 1" in text
    assert "مجدول قادم 1 | منشور 1" in text
    assert "مستعمل 100" in text
    assert f"باقي {ai_assistant.MONTHLY_CREDIT_LIMITS['pro'] - 100}" \
        in text
    assert "قوالب 1" in text and "وسائط 1" in text
    assert "إيراد 400 نجمة" in text
    assert "قرب انتهاء 1" in text
    assert "الكل: 3 مستخدم" in text
    assert "إيراد 2900 نجمة" in text
    # Non-owner denied.
    seen.clear()
    asyncio.run(bot.show_owner_plan_stats(
        make_update(STRANGER), make_context()))
    assert not any("إحصائيات كل فئة" in t for t in seen)


def test_owner_user_card_complete_and_audit(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_user(fresh, 41, plan="pro", username="card41", expires_days=20)
    fresh.put("channels", "cc1", {"id": "cc1", "added_by": 41,
                                  "chat_type": "channel",
                                  "title": "قناة البطاقة",
                                  "username": "cardchan"})
    fresh.put("channels", "cc2", {"id": "cc2", "added_by": 41,
                                  "chat_type": "supergroup",
                                  "title": "مجموعة البطاقة"})
    fresh.put("templates", "tt1", {"id": "tt1", "added_by": 41})
    fresh.put("media", "mm1", {"id": "mm1", "added_by": 41})
    fresh.put("addons", "41", {"id": "41", "user_id": 41,
                               "extra_channels": 1,
                               "posts_balance": 100,
                               "ai_balance": 50})
    fresh.put("payments", "pp1", {"id": "pp1", "user_id": 41,
                                  "plan": "pro", "stars": 400,
                                  "paid_at": core.iso(
                                      datetime.now(timezone.utc))})
    month = core.now_tz(bot.TZ_NAME).strftime("%Y-%m")
    doc_id = bot.ai_assistant.usage_doc_id(41, month)
    fresh.put("ai_usage", doc_id, {"id": doc_id, "user_id": 41,
                                   "day": month, "credits": 30})
    bot.invalidate_owner_snapshot()
    asyncio.run(bot.owner_search_received(
        make_update(OWNER), make_context(), "card41"))
    asyncio.run(bot.show_owner_user_card(
        make_update(OWNER), make_context(), 41))
    text = seen[-1]
    for needle in ("بطاقة مستخدم", "الاحترافية", "قناة البطاقة",
                   "@cardchan", "مجموعة البطاقة", "قوالب: 1",
                   "وسائط: 1", "مستعمل 30", "متوفر",
                   "قنوات إضافية دائمة: 1",
                   "رصيد أوامر كتابية إضافي: 50",
                   "مدفوعاته: 1 عملية", "400 نجمة",
                   "يستخدم البوت منذ", "آخر نشاط"):
        assert needle in text, needle
    # Audit: every owner group renders its buttons.
    labels_all = []
    orig_render = bot.render

    async def capture(update, context, text, reply_markup=None,
                      fresh=False):
        if reply_markup:
            labels_all.extend(
                b.text for row in reply_markup.inline_keyboard
                for b in row)

    monkeypatch.setattr(bot, "render", capture)
    for group in ("users", "channels", "money", "system"):
        asyncio.run(bot.show_owner_group(
            make_update(OWNER), make_context(), group))
    for needle in ("المشتركون المدفوعون", "كافة المستخدمين",
                   "غير المشتركين", "قريب انتهاء اشتراكهم",
                   "أعلى استخدامًا للأوامر الكتابية", "المحظورون",
                   "التحويل وأسباب عدم التجديد", "بحث عن مستخدم",
                   "إعلان موجه", "إحصائيات كل فئة",
                   "قنوات البوت كلها", "صفقات سوق الإعلانات",
                   "أكواد الخصم المستخدمة وباقيها",
                   "تقييمات الدعم", "استهلاك Gemini اليوم",
                   "تحكم المالك"):
        assert needle in labels_all, needle
