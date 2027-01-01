"""Third ten growth features (Khaled 2027-01-01 «سوّها كلها»):
daily rephrase, seasonal pack, low-content threshold, welcome
post, channel comparison, conditional bulk delete, whole-week
shift, caption in the user's style, story limit, month plan.
Gemini mocked; literal Arabic requests; preview before confirm."""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ai_assistant
import bot
import core
import store as store_module

UID = 960001


def setup_bot(tmp_path, monkeypatch):
    fresh = store_module.JsonStore(str(tmp_path / "data.json"))
    monkeypatch.setattr(bot, "store", fresh)
    monkeypatch.setattr(bot, "OWNER_IDS", set())
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    fresh.put("subscriptions", str(UID), {
        "id": str(UID), "user_id": UID, "plan": "pro",
        "expires_at": core.iso(datetime.now(timezone.utc)
                               + timedelta(days=20))})
    fresh.put("channels", "ch1", {
        "id": "ch1", "chat_id": -1001, "title": "كهربيديا",
        "added_by": UID, "paused": False,
        "stats_history": [{"date": "2026-12-31",
                           "subscribers": 120}]})
    fresh.put("channels", "ch2", {
        "id": "ch2", "chat_id": -1002, "title": "Lafzo",
        "added_by": UID, "paused": False,
        "stats_history": [{"date": "2026-12-31",
                           "subscribers": 40}]})
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append((text, reply_markup))

    monkeypatch.setattr(bot, "render", fake_render)
    return fresh, seen


def make_update():
    return SimpleNamespace(
        update_id=1, callback_query=None,
        effective_user=SimpleNamespace(
            id=UID, username="u", first_name="U",
            language_code="ar"),
        effective_chat=SimpleNamespace(id=99),
        effective_message=SimpleNamespace(message_id=50, chat_id=99),
        message=SimpleNamespace(text=None))


def make_context():
    return SimpleNamespace(user_data={}, bot=SimpleNamespace(),
                           application=SimpleNamespace(bot=None))


def add_post(fresh, pid, text, days=1, status="pending",
             channel="ch1", chat=-1001):
    when = datetime.now(timezone.utc) + timedelta(days=days)
    fresh.put("posts", pid, {
        "id": pid, "channel_id": chat, "channel_doc": channel,
        "channel_title": "كهربيديا",
        "content": {"type": "text", "text": text}, "caption": "",
        "buttons": [], "recurrence": None, "status": status,
        "attempts": 0, "scheduled_at": core.iso(when),
        "published_at": core.iso(when - timedelta(days=2)),
        "created_by": UID, "content_hash": pid})


def ask(monkeypatch, action, text):
    monkeypatch.setattr(ai_assistant, "call_gemini",
                        lambda *a, **k: dict(action))
    update, context = make_update(), make_context()
    asyncio.run(bot.ai_request_received(update, context, text))
    return update, context


def confirm(update, context):
    asyncio.run(bot.ai_execute(update, context))


def pending(fresh):
    return [p for p in fresh.list("posts")
            if p.get("status") == "pending"]


def test_daily_rephrase_distinct_wordings(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    update, context = ask(monkeypatch, {
        "action": "daily_rephrase", "idea": "نصيحة كهرباء",
        "channel_name": "كهربيديا", "time": "20:00",
        "posts": [{"text": f"صياغة مختلفة رقم {i} عن السلامة"}
                  for i in range(1, 8)]},
        "انشر ذا كل يوم بصياغة مختلفة")
    assert "صياغة مختلفة" in seen[-1][0]
    assert pending(fresh) == []  # preview only, nothing yet
    confirm(update, context)
    posts = pending(fresh)
    assert len(posts) == 7
    assert len({p["content"]["text"] for p in posts}) == 7


def test_seasonal_pack_and_month_plan(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    update, context = ask(monkeypatch, {
        "action": "seasonal_pack", "season": "رمضان",
        "channel_name": "كهربيديا", "time": "21:00",
        "posts": [{"text": f"محتوى رمضاني {i}", "day_offset": i}
                  for i in range(10)]},
        "جدول محتوى رمضان كامل")
    assert "رمضان" in seen[-1][0]
    confirm(update, context)
    assert len(pending(fresh)) == 10
    update, context = ask(monkeypatch, {
        "action": "month_plan", "topic": "كهرباء",
        "channel_name": "كهربيديا", "time": "20:00",
        "posts": [{"text": f"منشور شهر {i}", "day_offset": i}
                  for i in range(30)]},
        "سوّ خطة شهر وجدولها")
    assert "شهر كامل" in seen[-1][0]
    confirm(update, context)
    assert len(pending(fresh)) == 40


def test_low_content_threshold(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    update, context = ask(monkeypatch, {
        "action": "low_content_alert", "threshold": 5,
        "enabled": True},
        "إذا نقص المجدول عن 5 نبهني")
    assert "5" in seen[-1][0]
    confirm(update, context)
    settings = bot.get_user_settings(UID)
    assert settings["notify_low"] is True
    assert settings["low_threshold"] == 5


def test_welcome_and_style_caption(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_post(fresh, "old1", "أهلًا بكم في كهربيديا، معلومة كل يوم",
             status="published")
    update, context = ask(monkeypatch, {
        "action": "welcome_post", "channel_name": "كهربيديا",
        "text": "أهلًا بالمشتركين الجدد في كهربيديا، معلومة كل يوم"},
        "سوّ منشور ترحيب للمشتركين الجدد")
    assert "ترحيب" in seen[-1][0]
    confirm(update, context)
    # no time given: channel known, asks when via buttons state
    assert context.user_data.get("content", {}).get("text") or \
        pending(fresh)
    update, context = ask(monkeypatch, {
        "action": "style_caption", "channel_name": "كهربيديا",
        "text": "معلومة اليوم بأسلوبي: افحص القاطع قبل الصيانة"},
        "اكتب وصفًا بصوتي")
    assert "بأسلوبك" in seen[-1][0]
    confirm(update, context)


def test_compare_channels_table(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    for i in range(3):
        add_post(fresh, f"pub{i}", f"منشور {i}", status="published")
    add_post(fresh, "pubx", "منشور لافزو", status="published",
             channel="ch2", chat=-1002)
    update, context = make_update(), make_context()
    asyncio.run(bot.ai_request_received(
        update, context, "قارن قناتيّ أيهم أنشط"))
    body = seen[-1][0]
    assert "مقارنة قنواتك" in body
    assert "كهربيديا" in body and "Lafzo" in body
    assert "الأنشط: كهربيديا" in body
    assert "المشاهدات" in body  # declared unavailable


def test_delete_matching_and_shift_week(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_post(fresh, "m1", "درس المحرك الكهربائي", days=1)
    add_post(fresh, "m2", "صيانة المحرك", days=2)
    add_post(fresh, "keep", "درس الإضاءة", days=3)
    before = {p["id"]: p["scheduled_at"] for p in pending(fresh)}
    update, context = ask(monkeypatch, {
        "action": "shift_week", "shift_hours": -1, "week_offset": 0},
        "قدّم كل منشورات الأسبوع ساعة")
    assert "تقديم" in seen[-1][0]
    confirm(update, context)
    for post in pending(fresh):
        delta = (core.parse_iso(before[post["id"]])
                 - core.parse_iso(post["scheduled_at"]))
        assert delta == timedelta(hours=1)
    update, context = ask(monkeypatch, {
        "action": "delete_matching", "keyword": "المحرك"},
        "احذف كل المجدول اللي فيه كلمة المحرك")
    assert "2 منشور" in seen[-1][0]
    assert len(pending(fresh)) == 3  # preview only
    confirm(update, context)
    assert [p["id"] for p in pending(fresh)] == ["keep"]
    assert len(fresh.list("trash")) == 2


def test_story_honest_limit(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    update, context = make_update(), make_context()
    asyncio.run(bot.ai_request_received(
        update, context, "انشرها ستوري"))
    body = seen[-1][0]
    assert "ما يقدر البوت ينشره" in body
    assert "البديل" in body and "أثبّته" in body
    assert pending(fresh) == []


def test_growth_prompt_and_gates():
    prompt = ai_assistant.build_prompt(
        "سوّ خطة شهر", [], "Asia/Riyadh",
        core.now_tz("Asia/Riyadh"))
    for action in ai_assistant.GROWTH_ACTIONS:
        assert action in prompt
    assert ai_assistant.feature_allowed("free", "delete_matching")
    assert ai_assistant.feature_allowed("basic", "welcome_post")
    assert not ai_assistant.feature_allowed("basic", "month_plan")
    assert ai_assistant.feature_allowed("pro", "month_plan")


def test_seasonal_pack_any_season_not_only_ramadan(tmp_path,
                                                    monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    update, context = ask(monkeypatch, {
        "action": "seasonal_pack", "season": "الموسم الرياضي",
        "channel_name": "كهربيديا", "time": "20:00",
        "posts": [{"text": f"محتوى رياضي {i}", "day_offset": i}
                  for i in range(5)]},
        "جدول محتوى موسمي كامل للموسم الرياضي")
    assert "الموسم الرياضي" in seen[-1][0]
    assert pending(fresh) == []  # preview only, nothing yet
    confirm(update, context)
    assert len(pending(fresh)) == 5
    # prompt and features must not tie seasonal content to Ramadan
    prompt = ai_assistant.build_prompt(
        "جدول محتوى موسمي", [], "Asia/Riyadh",
        datetime.now(timezone.utc))
    assert "ANY season the user" in prompt
    assert "Never" in prompt and "assume Ramadan" in prompt
    bodies = " ".join(ar + en for _k, _a, _e, ar, en
                      in bot.FEATURE_CATEGORIES)
    assert "لأي موسم تسميه" in bodies
    assert "any season you name" in bodies
