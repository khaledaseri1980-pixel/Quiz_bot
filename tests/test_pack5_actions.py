"""Fifth pack (Khaled «سويها كلها الا ١ و ١٠»): weekly digest,
translate all scheduled in place, two-outcome posts, library
classification, comment reply publish, event scheduling, short/
long article versions, silence alarm. Voice (1) and photos-to-
video (10) excluded. Gemini mocked; nothing real is published."""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ai_assistant
import bot
import core
import pack5_actions
import store as store_module

UID = 970001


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
    return fresh, seen


def add_channel(fresh, cid, title, chat_id, **extra):
    fresh.put("channels", cid, {
        "id": cid, "chat_id": chat_id, "title": title,
        "added_by": UID, "paused": False, **extra})


def add_post(fresh, pid, channel_doc="ch1", chat_id=-1001,
             title="كهربيديا", text="منشور", status="pending",
             when=None, content=None, caption=""):
    when = when or datetime.now(timezone.utc) + timedelta(days=1)
    fresh.put("posts", pid, {
        "id": pid, "channel_doc": channel_doc,
        "channel_id": chat_id, "channel_title": title,
        "content": content or {"type": "text", "text": text},
        "caption": caption, "buttons": [], "status": status,
        "scheduled_at": core.iso(when),
        "published_at": core.iso(when) if status == "published"
        else None,
        "message_id": 500 if status == "published" else None,
        "created_by": UID, "content_hash": "h-" + pid})


def make_update(text=None):
    return SimpleNamespace(
        update_id=1, callback_query=None,
        effective_user=SimpleNamespace(
            id=UID, username="u", first_name="U",
            language_code="ar"),
        effective_chat=SimpleNamespace(id=99),
        effective_message=SimpleNamespace(message_id=50, chat_id=99),
        message=SimpleNamespace(text=text))


class FakeBot:
    def __init__(self):
        self.messages = []
        self._mid = 100

    async def send_message(self, chat_id, text, reply_markup=None):
        self._mid += 1
        self.messages.append((chat_id, text, reply_markup))
        return SimpleNamespace(message_id=self._mid, chat_id=chat_id)


def make_context():
    ctx = SimpleNamespace(user_data={}, bot=FakeBot(),
                          application=SimpleNamespace(bot=None))
    ctx.application.bot = ctx.bot
    return ctx


def ask(monkeypatch, action, text):
    monkeypatch.setattr(ai_assistant, "call_gemini",
                        lambda *a, **k: dict(action))
    ctx = make_context()
    asyncio.run(bot.ai_request_received(make_update(text), ctx, text))
    return ctx


def confirm(ctx):
    asyncio.run(bot.ai_execute(make_update(), ctx))


def tomorrow(hour):
    zone = core.tz("Asia/Riyadh")
    when = (datetime.now(zone) + timedelta(days=1)).replace(
        hour=hour, minute=0, second=0, microsecond=0)
    return when.strftime("%Y-%m-%d %H:%M")


def test_weekly_digest_post(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    add_post(fresh, "p1", text="منشور المحرك", status="published",
             when=datetime.now(timezone.utc) - timedelta(days=2))
    ctx = ask(monkeypatch, {
        "action": "weekly_digest_post",
        "text": "ملخص أسبوعنا: تكلمنا عن المحرك",
        "channel_name": "كهربيديا", "immediate": True},
        "سوّ ملخص أسبوعي لمنشوراتي وانشره")
    assert len(fresh.list("posts")) == 1  # preview only
    assert "ملخص أسبوعنا" in seen[-1][0]
    confirm(ctx)
    digest = [p for p in fresh.list("posts")
              if "ملخص أسبوعنا" in
              (p["content"].get("text") or "")]
    assert digest and digest[0]["status"] == "published"
    assert ctx.bot.messages[-1][0] == -1001


def test_translate_all_scheduled_in_place(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    add_post(fresh, "p1", text="منشور أول")
    add_post(fresh, "p2", text="",
             content={"type": "photo", "file_id": "ph",
                      "file_unique_id": "u"}, caption="صورة محرك")
    ctx = ask(monkeypatch, {
        "action": "translate_all_scheduled", "language": "en",
        "items": [{"position": 1, "text": "First post"},
                  {"position": 2, "text": "Motor photo"}]},
        "غيّر لغة كل المجدول للإنجليزي")
    assert fresh.get("posts", "p1")["content"]["text"] == "منشور أول"
    confirm(ctx)
    assert fresh.get("posts", "p1")["content"]["text"] == "First post"
    assert fresh.get("posts", "p2")["caption"] == "Motor photo"
    assert len(fresh.list("posts")) == 2  # in place, no copies


def test_conditional_posts_one_tap(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "رياضة", -1001)
    ctx = ask(monkeypatch, {
        "action": "conditional_posts", "channel_name": "رياضة",
        "options": [{"label": "فوز", "text": "فزنا!"},
                    {"label": "خسارة", "text": "خسرنا، الجاي أفضل"}]},
        "انشر ذا إذا فاز فريقي وجهز منشور الخسارة بعد")
    assert fresh.list("posts") == []
    confirm(ctx)
    docs = fresh.list("conditional_posts")
    assert len(docs) == 1 and docs[0]["status"] == "waiting"
    assert fresh.list("posts") == []  # nothing published yet
    buttons = ctx.bot.messages[-1][2].inline_keyboard
    labels = [row[0].text for row in buttons[:2]]
    assert labels == ["فوز", "خسارة"]
    asyncio.run(pack5_actions.conditional_choice(
        bot.bot_module(), make_update(), ctx, docs[0]["id"], 0))
    posts = fresh.list("posts")
    assert len(posts) == 1
    assert posts[0]["content"]["text"] == "فزنا!"
    assert posts[0]["status"] == "published"
    assert fresh.get("conditional_posts",
                     docs[0]["id"])["status"] == "used"


def test_classify_library(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    for mid, caption in (("m1", "محرك كهربائي"), ("m2", "وصفة طبخ"),
                         ("m3", "")):
        fresh.put("media", mid, {
            "id": mid, "added_by": UID, "caption": caption,
            "content": {"type": "photo", "file_id": "f" + mid,
                        "file_unique_id": "u" + mid},
            "created_at": core.iso(datetime.now(timezone.utc))})
    ctx = ask(monkeypatch, {"action": "classify_library"},
              "رتّب صوري حسب الموضوع")
    assert "كهرباء" in seen[-1][0]
    assert fresh.get("media", "m1").get("topic") is None
    confirm(ctx)
    assert fresh.get("media", "m1")["topic"] == "كهرباء"
    assert fresh.get("media", "m2")["topic"] == "طبخ"
    assert fresh.get("media", "m3")["topic"] == "أخرى"
    found = bot.filter_media(fresh.list("media"), "all", "كهرباء")
    assert [m["id"] for m in found["items"]] == ["m1"]


def test_comment_reply_publish(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    ctx = ask(monkeypatch, {
        "action": "comment_reply_publish",
        "comment": "المحتوى صار ممل",
        "text": "شكرًا لصراحتك، بننوّع المحتوى من بكرة",
        "channel_name": "كهربيديا"},
        "اكتب ردًا على ذا التعليق وانشره: المحتوى صار ممل")
    assert fresh.list("posts") == []
    assert "المحتوى صار ممل" in seen[-1][0]
    confirm(ctx)
    posts = fresh.list("posts")
    assert len(posts) == 1 and posts[0]["status"] == "published"
    assert "بننوّع" in posts[0]["content"]["text"]


def test_event_schedule(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "رياضة", -1001)
    ctx = ask(monkeypatch, {
        "action": "event_schedule", "event_name": "مباراة فريقي",
        "channel_name": "رياضة",
        "items": [{"text": "قبل المباراة: التشكيلة",
                   "new_time": tomorrow(19)},
                  {"text": "بعد المباراة: الملخص",
                   "new_time": tomorrow(23)}]},
        "جدول منشوراتي حول مباريات فريقي بكرة 9 مساءً")
    assert fresh.list("posts") == []
    confirm(ctx)
    posts = sorted(fresh.list("posts"),
                   key=lambda p: p["scheduled_at"])
    assert len(posts) == 2
    assert all(p["status"] == "pending" for p in posts)
    assert "قبل المباراة" in posts[0]["content"]["text"]


def test_article_two_versions(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    add_channel(fresh, "ch2", "مختصر", -1002)
    ctx = ask(monkeypatch, {
        "action": "article_two_versions",
        "short_text": "نسخة مختصرة", "long_text": "نسخة طويلة كاملة",
        "short_channel": "مختصر", "long_channel": "كهربيديا",
        "immediate": True},
        "سوّ نسخة مختصرة من ذا المقال لقناة مختصر والطويلة لكهربيديا")
    assert fresh.list("posts") == []
    confirm(ctx)
    by_channel = {p["channel_title"]: p
                  for p in fresh.list("posts")}
    assert by_channel["مختصر"]["content"]["text"] == "نسخة مختصرة"
    assert by_channel["كهربيديا"]["content"]["text"] \
        == "نسخة طويلة كاملة"
    assert all(p["status"] == "published"
               for p in by_channel.values())


def test_silence_alert_and_check(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    add_post(fresh, "p1", text="آخر منشور", status="published",
             when=datetime.now(timezone.utc) - timedelta(days=3))
    ctx = ask(monkeypatch, {
        "action": "silence_alert", "days": 1, "enabled": True,
        "channel_names": ["كهربيديا"], "all_channels": False},
        "نبهني إذا وقف النشر يوم")
    assert fresh.get("channels", "ch1").get(
        "silence_alert_days") is None
    confirm(ctx)
    assert fresh.get("channels", "ch1")["silence_alert_days"] == 1
    app = SimpleNamespace(bot=FakeBot())
    sent = asyncio.run(pack5_actions.silence_check(
        bot.bot_module(), app))
    assert sent == 1
    assert app.bot.messages[0][0] == UID
    assert "صمت" in app.bot.messages[0][1]
    # Once per silence period only.
    sent = asyncio.run(pack5_actions.silence_check(
        bot.bot_module(), app))
    assert sent == 0


def test_excluded_voice_and_video_not_actions():
    assert "voice" not in " ".join(pack5_actions.ACTIONS)
    assert pack5_actions.validate(
        {"action": "publish_voice"}, [], [], "Asia/Riyadh") is None
    assert pack5_actions.validate(
        {"action": "photos_to_video"}, [], [],
        "Asia/Riyadh") is None
