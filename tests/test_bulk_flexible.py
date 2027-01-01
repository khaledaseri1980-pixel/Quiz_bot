"""Second ten flexible features, literal requests, Gemini mocked."""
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
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append((text, reply_markup))

    monkeypatch.setattr(bot, "render", fake_render)

    async def fake_publish_due(app):
        for post in fresh.list("posts"):
            if post["status"] == "pending" and core.parse_iso(
                    post["scheduled_at"]) <= datetime.now(timezone.utc):
                post["status"] = "published"
                fresh.put("posts", post["id"], post)

    monkeypatch.setattr(bot, "publish_due", fake_publish_due)
    return fresh, seen


def add_channel(fresh, cid, title, chat_id):
    fresh.put("channels", cid, {
        "id": cid, "chat_id": chat_id, "title": title,
        "added_by": UID, "paused": False})
    return fresh.get("channels", cid)


def make_update():
    return SimpleNamespace(
        update_id=1, callback_query=None,
        effective_user=SimpleNamespace(
            id=UID, username="u", first_name="U", language_code="ar"),
        effective_chat=SimpleNamespace(id=99),
        effective_message=SimpleNamespace(message_id=50, chat_id=99),
        message=SimpleNamespace(text=None))


async def _bytes():
    return bytearray(b"fake-jpeg")


class FakeBot:
    def __init__(self):
        self.sent_photos = []
        self.sent_messages = []

    async def get_file(self, file_id):
        return SimpleNamespace(
            download_as_bytearray=lambda: _bytes())

    async def send_photo(self, chat_id, photo, caption=None,
                         reply_markup=None):
        self.sent_photos.append((chat_id, photo, caption,
                                 reply_markup))
        return SimpleNamespace(message_id=77, chat_id=chat_id)

    async def send_message(self, chat_id, text, reply_markup=None):
        self.sent_messages.append((chat_id, text, reply_markup))
        return SimpleNamespace(message_id=78, chat_id=chat_id)


def make_context():
    ctx = SimpleNamespace(user_data={}, bot=FakeBot(),
                          application=SimpleNamespace(bot=None))
    ctx.application.bot = ctx.bot
    return ctx


def seed_post(fresh, channel, text, when, caption=""):
    post = bot.make_post(channel, {"type": "text", "text": text}
                         if text else {"type": "photo",
                                       "file_id": "ph",
                                       "file_unique_id": "u"},
                         when, caption, created_by=UID)
    fresh.put("posts", post["id"], post)
    return post


def ask(monkeypatch, ctx, request, action):
    monkeypatch.setattr(ai_assistant, "call_gemini",
                        lambda *a, **k: dict(action))
    asyncio.run(bot.ai_request_received(make_update(), ctx, request))
    assert ctx.user_data.get("ai_plan"), request
    asyncio.run(bot.ai_execute(make_update(), ctx))


def test_photo_weekly_and_staggered_channels(tmp_path, monkeypatch):
    fresh, _ = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    add_channel(fresh, "ch2", "Lafzo", -1002)
    when = datetime.now(timezone.utc) + timedelta(days=2)
    monkeypatch.setattr(
        ai_assistant, "call_gemini_photo_publish",
        lambda *a, **k: {
            "targets": [
                {"channel_name": "كهربيديا", "caption": "وصف",
                 "delay_hours": 0},
                {"channel_name": "Lafzo", "caption": "Caption",
                 "delay_hours": 1}],
            "caption": "وصف", "channel_name": "كهربيديا",
            "new_time": core.iso(when), "immediate": False,
            "recurrence": {"kind": "weekdays", "weekdays": [4]}})
    ctx = make_context()
    asyncio.run(bot.ai_photo_received(
        make_update(), ctx,
        {"type": "photo", "file_id": "ph1", "file_unique_id": "u1"},
        "انشر ذي الصورة كل جمعة، وانشرها بعد ساعة في القناة الثانية"))
    assert fresh.list("posts") == []
    assert "تتكرر أسبوعيًا" in ctx.bot.sent_photos[-1][2]
    asyncio.run(bot.ai_photo_confirm(make_update(), ctx))
    posts = sorted(fresh.list("posts"),
                   key=lambda p: p["scheduled_at"])
    assert len(posts) == 2
    assert all(p["recurrence"] == {"kind": "weekdays",
                                   "weekdays": [4]} for p in posts)
    diff = core.parse_iso(posts[1]["scheduled_at"]) - core.parse_iso(
        posts[0]["scheduled_at"])
    assert diff == timedelta(hours=1)


def test_bulk_day_series_shorten_hashtags_alert_copy(
        tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    ch1 = add_channel(fresh, "ch1", "كهربيديا", -1001)
    add_channel(fresh, "ch2", "Lafzo", -1002)
    zone = core.tz("Asia/Riyadh")
    tomorrow = (datetime.now(zone) + timedelta(days=1)).replace(
        hour=18, minute=0, second=0, microsecond=0)
    seed_post(fresh, ch1, "منشور المحرك", tomorrow)
    seed_post(fresh, ch1, "منشور اللوحة",
              tomorrow + timedelta(hours=1))
    ctx = make_context()
    ask(monkeypatch, ctx, "غيّر وقت كل منشورات بكرة إلى 9",
        {"action": "bulk_reschedule_day", "day_offset": 1,
         "time_of_day": "21:00"})
    hours = {core.parse_iso(p["scheduled_at"]).astimezone(zone).hour
             for p in fresh.list("posts")}
    assert hours == {21}

    ask(monkeypatch, ctx, "حط هاشتاقات مناسبة لكل المجدول",
        {"action": "hashtags_all", "items": [
            {"position": 1, "hashtags": "#كهرباء #محركات"},
            {"position": 2, "hashtags": "#كهرباء #لوحات"}]})
    texts = [p["content"]["text"] for p in fresh.list("posts")]
    assert any("#محركات" in t for t in texts)
    assert any("#لوحات" in t for t in texts)

    ask(monkeypatch, ctx, "إذا نزل منشور جديد نبهني",
        {"action": "set_alert", "event": "published",
         "enabled": True, "phrase": "إذا نزل منشور جديد نبهني"})
    assert bot.get_user_settings(UID)["notify_success"] is True
    ask(monkeypatch, ctx, "أوقف تنبيه النشر",
        {"action": "set_alert", "event": "published",
         "enabled": False, "phrase": "أوقف تنبيه النشر"})
    assert bot.get_user_settings(UID)["notify_success"] is False

    ask(monkeypatch, ctx,
        "انسخ جدول قناة كهربيديا لقناة Lafzo الأسبوع الجاي",
        {"action": "copy_schedule", "source_name": "كهربيديا",
         "target_name": "Lafzo", "offset_days": 7})
    copied = [p for p in fresh.list("posts")
              if p["channel_title"] == "Lafzo"]
    assert len(copied) == 2
    assert all(core.parse_iso(p["scheduled_at"]).astimezone(zone).date()
               == (tomorrow + timedelta(days=7)).date()
               for p in copied)

    # Series: confirm -> channel picker -> schedule numbered posts.
    monkeypatch.setattr(ai_assistant, "call_gemini", lambda *a, **k: {
        "action": "create_series", "topic": "السلامة",
        "posts": [{"text": "افصل القاطع"}, {"text": "اختبر الجهد"},
                  {"text": "البس قفازًا"}],
        "interval_days": 1, "time": "20:00", "start_offset": 1})
    asyncio.run(bot.ai_request_received(
        make_update(), ctx, "سوّ سلسلة 3 منشورات عن السلامة"))
    asyncio.run(bot.ai_execute(make_update(), ctx))
    asyncio.run(bot.ai_schedule_content(make_update(), ctx, "ch1"))
    series = [p["content"]["text"] for p in fresh.list("posts")
              if p["content"].get("text", "").startswith("(")]
    assert sorted(series) == ["(1/3) افصل القاطع",
                              "(2/3) اختبر الجهد",
                              "(3/3) البس قفازًا"]

    # Shorten: confirm -> picker -> timed schedule.
    monkeypatch.setattr(ai_assistant, "call_gemini", lambda *a, **k: {
        "action": "shorten_post", "text": "نص مختصر جاهز",
        "new_time": core.iso(datetime.now(timezone.utc)
                             + timedelta(days=3))})
    asyncio.run(bot.ai_request_received(
        make_update(), ctx, "اختصر ذا النص وانشره: نص طويل جدًا"))
    asyncio.run(bot.ai_execute(make_update(), ctx))
    asyncio.run(bot.ai_schedule_content(make_update(), ctx, "ch1"))
    assert any(p["content"].get("text") == "نص مختصر جاهز"
               for p in fresh.list("posts"))


def test_translate_last_and_review_all_fixes(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    ch1 = add_channel(fresh, "ch1", "كهربيديا", -1001)
    add_channel(fresh, "ch2", "Lafzo", -1002)
    published = seed_post(fresh, ch1, "نصيحة كهربائية",
                          datetime.now(timezone.utc)
                          - timedelta(hours=2))
    published["status"] = "published"
    published["published_at"] = core.iso(
        datetime.now(timezone.utc) - timedelta(hours=2))
    published["message_id"] = 5
    fresh.put("posts", published["id"], published)
    ctx = make_context()
    ask(monkeypatch, ctx,
        "ترجم آخر منشور وانشره في قناة Lafzo",
        {"action": "translate_last", "channel_name": "Lafzo",
         "language": "en", "text": "An electrical tip"})
    translated = [p for p in fresh.list("posts")
                  if p["channel_title"] == "Lafzo"]
    assert translated and translated[0]["status"] == "published"
    assert translated[0]["content"]["text"] == "An electrical tip"

    zone = core.tz("Asia/Riyadh")
    when = (datetime.now(zone) + timedelta(days=1)).replace(
        hour=20, minute=0, second=0, microsecond=0)
    seed_post(fresh, ch1, "رابط http://bad ووصف مكرر", when)
    seed_post(fresh, ch1, "رابط http://bad ووصف مكرر", when)
    seed_post(fresh, ch1, "", when + timedelta(hours=2))
    # Deterministic literal request, no Gemini needed.
    asyncio.run(bot.ai_request_received(
        make_update(), ctx,
        "راجع منشوراتي المجدولة وقول لي الأخطاء"))
    plan = ctx.user_data.get("ai_plan")
    assert plan and plan["action"] == "review_all"
    kinds = {i["kind"] for i in plan["issues"]}
    assert {"broken_link", "duplicate", "time_conflict",
            "missing_caption"} <= kinds
    asyncio.run(bot.ai_execute(make_update(), ctx))
    pending = [p for p in fresh.list("posts")
               if p["status"] == "pending"]
    assert not any("http://bad" in (p["content"].get("text") or "")
                   for p in pending)
    assert any(p.get("caption") == "كهربيديا" for p in pending)
    # Duplicate went to trash, so one copy remains pending.
    copies = [p for p in pending
              if "ووصف مكرر" in (p["content"].get("text") or "")]
    assert len(copies) == 1


def test_recurring_text_post(tmp_path, monkeypatch):
    fresh, _ = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    ctx = make_context()
    ask(monkeypatch, ctx, "انشر ذا كل جمعة في قناة كهربيديا",
        {"action": "recurring_post", "text": "تذكير الجمعة",
         "weekday": 4, "time": "20:00",
         "channel_name": "كهربيديا"})
    posts = fresh.list("posts")
    assert len(posts) == 1
    assert posts[0]["recurrence"] == {"kind": "weekdays",
                                      "weekdays": [4]}
    zone = core.tz("Asia/Riyadh")
    assert core.parse_iso(posts[0]["scheduled_at"]).astimezone(
        zone).weekday() == 4
