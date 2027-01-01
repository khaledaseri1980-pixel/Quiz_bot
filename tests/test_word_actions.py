"""Ten word features (Khaled «سويها كلها»): publish to all channels
same/different times, edit published caption, pin/unpin, poll,
reminder, link summary, repeat published, pause/resume, signature,
balance answer. Gemini mocked; nothing real is published."""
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
import word_actions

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
    return fresh, seen


def add_channel(fresh, cid, title, chat_id, owner=UID, **extra):
    fresh.put("channels", cid, {
        "id": cid, "chat_id": chat_id, "title": title,
        "added_by": owner, "paused": False, **extra})


def add_published(fresh, pid, channel_doc, chat_id, title,
                  caption="وصف قديم", when=None, content=None):
    when = when or datetime.now(timezone.utc) - timedelta(days=1)
    fresh.put("posts", pid, {
        "id": pid, "channel_doc": channel_doc,
        "channel_id": chat_id, "channel_title": title,
        "content": content or {"type": "photo", "file_id": "ph1",
                               "file_unique_id": "u1"},
        "caption": caption, "buttons": [], "status": "published",
        "scheduled_at": core.iso(when),
        "published_at": core.iso(when), "message_id": 500,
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
        self.photos = []
        self.polls = []
        self.pinned = []
        self.unpinned = []
        self.edited_captions = []
        self.edited_texts = []
        self._mid = 100

    def _next(self):
        self._mid += 1
        return SimpleNamespace(message_id=self._mid, chat_id=99)

    async def send_message(self, chat_id, text, reply_markup=None):
        self.messages.append((chat_id, text))
        return self._next()

    async def send_photo(self, chat_id, photo, caption=None,
                         reply_markup=None):
        self.photos.append((chat_id, photo, caption))
        return self._next()

    async def send_poll(self, chat_id, question, options,
                        reply_markup=None):
        self.polls.append((chat_id, question, list(options)))
        return self._next()

    async def pin_chat_message(self, chat_id, message_id):
        self.pinned.append((chat_id, message_id))

    async def unpin_chat_message(self, chat_id, message_id):
        self.unpinned.append((chat_id, message_id))

    async def edit_message_caption(self, chat_id=None,
                                   message_id=None, caption=None):
        self.edited_captions.append((chat_id, message_id, caption))

    async def edit_message_text(self, text, chat_id=None,
                                message_id=None):
        self.edited_texts.append((chat_id, message_id, text))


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


def test_publish_all_channels_different_times(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    add_channel(fresh, "ch2", "لافزو", -1002)
    ctx = ask(monkeypatch, {
        "action": "publish_channels", "text": "منشور للكل",
        "channel_names": [], "all_channels": True,
        "times": [{"channel_name": "كهربيديا",
                   "new_time": tomorrow(8)},
                  {"channel_name": "لافزو",
                   "new_time": tomorrow(9)}]},
        "انشرها في كل قنواتي بكرة، كهربيديا 8 ولافزو 9")
    assert fresh.list("posts") == []  # preview only
    assert "كهربيديا" in seen[-1][0] and "لافزو" in seen[-1][0]
    confirm(ctx)
    posts = {p["channel_title"]: p for p in fresh.list("posts")}
    assert set(posts) == {"كهربيديا", "لافزو"}
    assert posts["كهربيديا"]["scheduled_at"] \
        < posts["لافزو"]["scheduled_at"]


def test_edit_published_caption_two_channels(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    add_channel(fresh, "ch2", "لافزو", -1002)
    add_published(fresh, "p1", "ch1", -1001, "كهربيديا")
    add_published(fresh, "p2", "ch2", -1002, "لافزو")
    ctx = ask(monkeypatch, {
        "action": "edit_published_caption",
        "channel_names": ["كهربيديا", "لافزو"],
        "all_channels": False, "caption": "وصف جديد موحد"},
        "عدّل وصف آخر منشور في القناتين إلى وصف جديد موحد")
    assert ctx.bot.edited_captions == []
    confirm(ctx)
    assert sorted(ctx.bot.edited_captions) == [
        (-1002, 500, "وصف جديد موحد"),
        (-1001, 500, "وصف جديد موحد")]


def test_pin_and_unpin_last(tmp_path, monkeypatch):
    fresh, _seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    add_published(fresh, "p1", "ch1", -1001, "كهربيديا")
    ctx = ask(monkeypatch, {
        "action": "pin_last", "channel_names": ["كهربيديا"],
        "pin": True}, "ثبّت آخر منشور")
    confirm(ctx)
    assert ctx.bot.pinned == [(-1001, 500)]
    ctx = ask(monkeypatch, {
        "action": "pin_last", "channel_names": ["كهربيديا"],
        "pin": False}, "فك تثبيت آخر منشور")
    confirm(ctx)
    assert ctx.bot.unpinned == [(-1001, 500)]


def test_create_poll_scheduled(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    ctx = ask(monkeypatch, {
        "action": "create_poll", "question": "أي موضوع تبغون؟",
        "options": ["المحركات", "الإنارة", "السلامة"],
        "channel_names": ["كهربيديا"],
        "new_time": tomorrow(20)},
        "سوّ استطلاع رأي عن الموضوع الجاي وانشره بكرة 8")
    assert "أي موضوع تبغون؟" in seen[-1][0]
    confirm(ctx)
    posts = fresh.list("posts")
    assert len(posts) == 1
    assert posts[0]["content"]["type"] == "poll"
    assert posts[0]["content"]["options"] == [
        "المحركات", "الإنارة", "السلامة"]
    # Publishing sends a real poll.
    posts[0]["scheduled_at"] = core.iso(
        datetime.now(timezone.utc) - timedelta(minutes=1))
    fresh.put("posts", posts[0]["id"], posts[0])
    app = SimpleNamespace(bot=ctx.bot)
    asyncio.run(bot.publish_due(app))
    assert ctx.bot.polls == [(-1001, "أي موضوع تبغون؟",
                              ["المحركات", "الإنارة", "السلامة"])]


def test_reminder_saved_and_sent_in_time(tmp_path, monkeypatch):
    fresh, _seen = setup_bot(tmp_path, monkeypatch)
    ctx = ask(monkeypatch, {
        "action": "reminder", "text": "أراجع منشورات بكرة",
        "minutes": 120}, "ذكّرني بعد ساعتين أراجع منشورات بكرة")
    assert fresh.list("reminders") == []
    confirm(ctx)
    docs = fresh.list("reminders")
    assert len(docs) == 1 and docs[0]["status"] == "pending"
    app = SimpleNamespace(bot=ctx.bot)
    sent = asyncio.run(word_actions.reminders_check(
        bot, app, now=datetime.now(timezone.utc)
        + timedelta(hours=2, minutes=1)))
    assert sent == 1
    assert any("أراجع منشورات بكرة" in text
               for _chat, text in ctx.bot.messages)
    assert fresh.list("reminders")[0]["status"] == "sent"


def test_link_summary_preview_and_unreadable(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    monkeypatch.setattr(
        word_actions, "fetch_link_text",
        lambda url: {"title": "خبر", "text": "نص الصفحة " * 30,
                     "url": url})
    monkeypatch.setattr(
        word_actions, "call_gemini_link_summary",
        lambda page, req, titles: {
            "text": "ملخص الخبر للقناة\n\n" + page["url"],
            "channel_name": "كهربيديا", "all_channels": False})
    ctx = make_context()
    asyncio.run(bot.ai_request_received(
        make_update(), ctx,
        "انشر ذا الرابط بملخص https://example.com/news"))
    assert "ملخص الخبر" in seen[-1][0]
    assert fresh.list("posts") == []
    confirm(ctx)
    posts = fresh.list("posts")
    assert len(posts) == 1
    assert "ملخص الخبر" in posts[0]["content"]["text"]

    def unreadable(url):
        raise ValueError("link_unavailable")

    monkeypatch.setattr(word_actions, "fetch_link_text", unreadable)
    ctx = make_context()
    asyncio.run(bot.ai_request_received(
        make_update(), ctx,
        "انشر ذا الرابط بملخص https://example.com/secret"))
    assert ("ما قدرت أقرأ الرابط" in seen[-1][0]
            or "could not read that link" in seen[-1][0])
    assert len(fresh.list("posts")) == 1  # nothing new


def test_repeat_yesterday_post_as_is(tmp_path, monkeypatch):
    fresh, _seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    add_published(fresh, "p1", "ch1", -1001, "كهربيديا",
                  caption="منشور أمس")
    ctx = ask(monkeypatch, {
        "action": "repeat_post", "position": 1,
        "new_time": tomorrow(20)}, "كرر منشور أمس اليوم 8 مساءً")
    confirm(ctx)
    posts = [p for p in fresh.list("posts") if p["id"] != "p1"]
    assert len(posts) == 1
    assert posts[0]["content"]["file_id"] == "ph1"
    assert posts[0]["caption"] == "منشور أمس"
    assert posts[0]["status"] == "pending"


def test_pause_week_and_resume_by_words(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    ctx = ask(monkeypatch, {
        "action": "pause_publishing", "channel_names": [],
        "all_channels": True, "days": 7}, "أوقف النشر أسبوع")
    assert "يتأجل" in seen[-1][0]
    confirm(ctx)
    channel = fresh.get("channels", "ch1")
    assert channel["paused"] is True and channel["paused_until"]
    ctx = ask(monkeypatch, {
        "action": "resume_publishing", "channel_names": [],
        "all_channels": True}, "استأنف النشر")
    confirm(ctx)
    channel = fresh.get("channels", "ch1")
    assert channel["paused"] is False
    assert "paused_until" not in channel


def test_pause_auto_resumes_after_duration(tmp_path, monkeypatch):
    fresh, _seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001, paused=True,
                paused_until=core.iso(
                    datetime.now(timezone.utc)
                    - timedelta(hours=1)))
    ctx = make_context()
    app = SimpleNamespace(bot=ctx.bot)
    resumed = asyncio.run(
        word_actions.resume_expired_pauses(bot, app))
    assert len(resumed) == 1
    assert fresh.get("channels", "ch1")["paused"] is False


def test_set_signature_applies_to_future_posts(tmp_path, monkeypatch):
    fresh, _seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    ctx = ask(monkeypatch, {
        "action": "set_signature", "channel_names": ["كهربيديا"],
        "signature": "كهربيديا | موسوعة الكهرباء"},
        "غيّر توقيع قناتي إلى كهربيديا | موسوعة الكهرباء")
    confirm(ctx)
    assert fresh.get("channels", "ch1")["signature"] == \
        "كهربيديا | موسوعة الكهرباء"
    channel = fresh.get("channels", "ch1")
    post = bot.make_post(channel, {"type": "text",
                                   "text": "منشور جديد"},
                         datetime.now(timezone.utc)
                         - timedelta(minutes=1), created_by=UID)
    fresh.put("posts", post["id"], post)
    app = SimpleNamespace(bot=ctx.bot)
    asyncio.run(bot.publish_due(app))
    assert ctx.bot.messages[-1][1].endswith(
        "كهربيديا | موسوعة الكهرباء")


def test_balance_and_plan_instant_answer(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    ctx = make_context()
    asyncio.run(bot.ai_request_received(
        make_update(), ctx, "كم باقي من رصيدي وخطتي؟"))
    text = seen[-1][0]
    assert "الاحترافية" in text or "pro" in text.lower()
    assert "رصيد أوامرك الكتابية" in text
    assert "تنتهي" in text


def test_photo_all_channels_different_times(tmp_path, monkeypatch):
    fresh, _seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    add_channel(fresh, "ch2", "لافزو", -1002)

    async def fake_download(context, file_id, kind="photo"):
        return ("image/jpeg", b"fake")

    monkeypatch.setattr(bot, "_download_photo", fake_download)
    monkeypatch.setattr(
        ai_assistant, "call_gemini_photo_publish",
        lambda *a, **k: {
            "targets": [
                {"channel_name": "كهربيديا", "caption": "وصف عربي",
                 "delay_hours": 0},
                {"channel_name": "لافزو", "caption": "وصف ثاني",
                 "delay_hours": 24}],
            "caption": "وصف عربي", "channel_name": "كهربيديا",
            "new_time": core.iso(datetime.now(timezone.utc)
                                 + timedelta(days=1)),
            "immediate": False})
    ctx = make_context()
    content = {"type": "photo", "file_id": "ph9",
               "file_unique_id": "u9"}
    asyncio.run(bot.ai_photo_received(
        make_update(), ctx, content,
        "انشرها في كل قنواتي بكرة 8، ولافزو بعد بكرة"))
    asyncio.run(bot.ai_photo_confirm(make_update(), ctx))
    posts = {p["channel_title"]: p for p in fresh.list("posts")}
    assert posts["كهربيديا"]["scheduled_at"] \
        < posts["لافزو"]["scheduled_at"]


def test_fetch_link_text_strips_html_and_blocks_private():
    page = ("<html><head><title>عنوان</title>"
            "<script>evil()</script></head><body><p>"
            + "نص مفيد عن الكهرباء والسلامة. " * 10
            + "</p></body></html>")

    class Resp:
        headers = None

        def read(self, _n=-1):
            return page.encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    result = word_actions.fetch_link_text(
        "https://example.com/a", opener=lambda req, timeout=0: Resp())
    assert result["title"] == "عنوان"
    assert "evil" not in result["text"]
    for bad in ("http://127.0.0.1/admin", "http://localhost/x",
                "file:///etc/passwd"):
        try:
            word_actions.fetch_link_text(bad)
            raise AssertionError(bad)
        except ValueError:
            pass
