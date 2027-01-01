"""Multi-channel photo publish + delete-last: any number of the
user's own channels or all of them, one preview, one confirm,
per-channel results. Gemini mocked; nothing real is published."""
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

UID = 950001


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


def add_channel(fresh, cid, title, chat_id, owner=UID):
    fresh.put("channels", cid, {
        "id": cid, "chat_id": chat_id, "title": title,
        "added_by": owner, "paused": False})


def make_update(text=None):
    return SimpleNamespace(
        update_id=1, callback_query=None,
        effective_user=SimpleNamespace(
            id=UID, username="u", first_name="U",
            language_code="ar"),
        effective_chat=SimpleNamespace(id=99),
        effective_message=SimpleNamespace(message_id=50, chat_id=99),
        message=SimpleNamespace(text=text))


async def _bytes():
    return bytearray(b"fake-jpeg")


class FakeBot:
    def __init__(self):
        self.sent_photos = []
        self.sent_messages = []
        self.deleted = []
        self.fail_delete_chats = set()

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

    async def delete_message(self, chat_id, message_id):
        if chat_id in self.fail_delete_chats:
            raise bot.TelegramError("cannot delete")
        self.deleted.append((chat_id, message_id))


def make_context():
    ctx = SimpleNamespace(user_data={}, bot=FakeBot(),
                          application=SimpleNamespace(bot=None))
    ctx.application.bot = ctx.bot
    return ctx


CONTENT = {"type": "photo", "file_id": "ph1",
           "file_unique_id": "u1"}


def mock_photo_gemini(monkeypatch, targets, immediate=True):
    monkeypatch.setattr(
        ai_assistant, "call_gemini_photo_publish",
        lambda *a, **k: {
            "targets": targets,
            "caption": targets[0]["caption"],
            "channel_name": targets[0]["channel_name"],
            "new_time": "" if immediate else core.iso(
                datetime.now(timezone.utc) + timedelta(days=1)),
            "immediate": immediate})


def test_two_channels_arabic_and_english_captions(
        tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    add_channel(fresh, "ch2", "Lafzo", -1002)
    mock_photo_gemini(monkeypatch, [
        {"channel_name": "كهربيديا",
         "caption": "لوحة كهرباء مرتبة وآمنة"},
        {"channel_name": "Lafzo",
         "caption": "A tidy, safe electrical panel"}])
    published = []

    async def fake_publish_due(app):
        for post in fresh.list("posts"):
            if post["status"] == "pending":
                post["status"] = "published"
                fresh.put("posts", post["id"], post)
                published.append(post["channel_title"])

    monkeypatch.setattr(bot, "publish_due", fake_publish_due)
    ctx = make_context()
    asyncio.run(bot.ai_photo_received(
        make_update(), ctx, dict(CONTENT),
        "انشرها في قناتين وحط لكل وحدة وصف، واحد بالعربي "
        "وواحد بالإنجليزي"))
    # One preview with both channels/captions; nothing published.
    assert fresh.list("posts") == []
    caption = ctx.bot.sent_photos[-1][2]
    assert "كهربيديا" in caption and "لوحة كهرباء" in caption
    assert "Lafzo" in caption and "tidy, safe" in caption
    asyncio.run(bot.ai_photo_confirm(make_update(), ctx))
    posts = fresh.list("posts")
    assert len(posts) == 2
    by_channel = {p["channel_title"]: p["caption"] for p in posts}
    assert by_channel["كهربيديا"] == "لوحة كهرباء مرتبة وآمنة"
    assert by_channel["Lafzo"] == "A tidy, safe electrical panel"
    assert sorted(published) == ["Lafzo", "كهربيديا"]
    notice = seen[-1][0]
    assert "كهربيديا" in notice and "Lafzo" in notice


def test_three_channels_and_all_channels(tmp_path, monkeypatch):
    fresh, _seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    add_channel(fresh, "ch2", "لافزو", -1002)
    add_channel(fresh, "ch3", "تقنية", -1003)
    add_channel(fresh, "chX", "قناة غيري", -1009, owner=12345)
    mock_photo_gemini(monkeypatch, [
        {"channel_name": t, "caption": f"وصف يناسب {t}"}
        for t in ("كهربيديا", "لافزو", "تقنية")],
        immediate=False)
    ctx = make_context()
    asyncio.run(bot.ai_photo_received(
        make_update(), ctx, dict(CONTENT),
        "انشرها في كل قنواتي وحط لكل وحدة وصف مناسب حسب القناة "
        "بكرة الساعة 8 مساءً"))
    assert fresh.list("posts") == []
    preview = (ctx.bot.sent_photos[-1][2] or "") + "".join(
        m[1] for m in ctx.bot.sent_messages)
    for title in ("كهربيديا", "لافزو", "تقنية"):
        assert title in preview and f"وصف يناسب {title}" in preview
    assert "قناة غيري" not in preview
    asyncio.run(bot.ai_photo_confirm(make_update(), ctx))
    posts = fresh.list("posts")
    assert len(posts) == 3
    assert {p["channel_title"] for p in posts} == {
        "كهربيديا", "لافزو", "تقنية"}
    assert all(p["status"] == "pending" for p in posts)


def test_one_channel_failure_does_not_republish_success(
        tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    add_channel(fresh, "ch2", "لافزو", -1002)
    mock_photo_gemini(monkeypatch, [
        {"channel_name": "كهربيديا", "caption": "وصف أول"},
        {"channel_name": "لافزو", "caption": "وصف ثانٍ"}])
    calls = []

    async def fake_publish_due(app):
        for post in fresh.list("posts"):
            if post["status"] != "pending":
                continue
            calls.append(post["channel_title"])
            if post["channel_title"] == "كهربيديا":
                post["status"] = "published"
            else:
                post["attempts"] = 1  # stays pending for retry
            fresh.put("posts", post["id"], post)

    monkeypatch.setattr(bot, "publish_due", fake_publish_due)
    ctx = make_context()
    asyncio.run(bot.ai_photo_received(
        make_update(), ctx, dict(CONTENT),
        "انشرها في قناتين بوصف مناسب لكل وحدة"))
    asyncio.run(bot.ai_photo_confirm(make_update(), ctx))
    assert sorted(calls) == ["كهربيديا", "لافزو"]
    notice = seen[-1][0]
    assert "كهربيديا" in notice and "لافزو" in notice
    statuses = {p["channel_title"]: p["status"]
                for p in fresh.list("posts")}
    assert statuses == {"كهربيديا": "published",
                        "لافزو": "pending"}


def add_published(fresh, pid, cid, title, chat_id, message_id,
                  caption, minutes_ago=5):
    fresh.put("posts", pid, {
        "id": pid, "channel_id": chat_id, "channel_doc": cid,
        "channel_title": title,
        "content": {"type": "photo", "file_id": "ph",
                    "file_unique_id": "u"},
        "caption": caption, "status": "published",
        "message_id": message_id,
        "scheduled_at": core.iso(datetime.now(timezone.utc)
                                 - timedelta(minutes=minutes_ago)),
        "published_at": core.iso(datetime.now(timezone.utc)
                                 - timedelta(minutes=minutes_ago)),
        "created_by": UID})


def mock_delete_gemini(monkeypatch, action):
    monkeypatch.setattr(ai_assistant, "call_gemini",
                        lambda *a, **k: action)


def test_delete_last_from_two_channels(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    add_channel(fresh, "ch2", "لافزو", -1002)
    add_published(fresh, "p1", "ch1", "كهربيديا", -1001, 501,
                  "صورة المحرك")
    add_published(fresh, "p2", "ch2", "لافزو", -1002, 502,
                  "صورة الدرس")
    mock_delete_gemini(monkeypatch, {
        "action": "delete_last_channels",
        "channel_names": ["كهربيديا", "لافزو"],
        "all_channels": False})
    ctx = make_context()
    asyncio.run(bot.ai_request_received(
        make_update(), ctx, "احذف الصورة من قناتين"))
    # Preview lists both, nothing deleted yet.
    assert ctx.bot.deleted == []
    preview = seen[-1][0]
    assert "كهربيديا" in preview and "صورة المحرك" in preview
    assert "لافزو" in preview and "صورة الدرس" in preview
    asyncio.run(bot.ai_execute(make_update(), ctx))
    assert sorted(ctx.bot.deleted) == [(-1002, 502), (-1001, 501)]
    assert fresh.get("posts", "p1")["deleted_from_channel_at"]
    assert fresh.get("posts", "p2")["deleted_from_channel_at"]
    notice = seen[-1][0]
    assert "كهربيديا" in notice and "لافزو" in notice


def test_delete_last_from_all_channels_unknown_stated(
        tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    add_channel(fresh, "ch2", "لافزو", -1002)
    add_channel(fresh, "ch3", "تقنية", -1003)
    add_published(fresh, "p1", "ch1", "كهربيديا", -1001, 501,
                  "صورة المحرك")
    add_published(fresh, "p2", "ch2", "لافزو", -1002, 502,
                  "صورة الدرس")
    # ch3 has no bot-published post the bot knows: stated, skipped.
    mock_delete_gemini(monkeypatch, {
        "action": "delete_last_channels", "channel_names": [],
        "all_channels": True})
    ctx = make_context()
    ctx.bot.fail_delete_chats = {-1002}
    asyncio.run(bot.ai_request_received(
        make_update(), ctx, "احذف آخر منشور من كل قنواتي"))
    preview = seen[-1][0]
    assert "تقنية" in preview and "ما أعرف" in preview
    assert ctx.bot.deleted == []
    asyncio.run(bot.ai_execute(make_update(), ctx))
    # ch1 deleted, ch2 failed (reported), ch3 untouched/no guess.
    assert ctx.bot.deleted == [(-1001, 501)]
    notice = seen[-1][0]
    assert "كهربيديا" in notice and "لافزو" in notice
    assert "تقنية" in notice


def test_gemini_photo_publish_targets_and_all_guard(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    seen_prompts = []

    def fake_json(parts, opener=None):
        seen_prompts.append(parts[0]["text"])
        return {"targets": [
                    {"channel_name": "كهربيديا",
                     "caption": "وصف عربي"},
                    {"channel_name": "Lafzo",
                     "caption": "English caption"}],
                "immediate": True}

    monkeypatch.setattr(ai_assistant, "_gemini_json", fake_json)
    result = ai_assistant.call_gemini_photo_publish(
        ("image/jpeg", b"x"),
        "انشرها في قناتين وحط لكل وحدة وصف، واحد بالعربي "
        "وواحد بالإنجليزي",
        ["كهربيديا", "Lafzo"], "Asia/Riyadh",
        core.now_tz("Asia/Riyadh"))
    assert [t["channel_name"] for t in result["targets"]] == [
        "كهربيديا", "Lafzo"]
    assert result["immediate"] is True
    assert "كل قنواتي" in seen_prompts[-1]

    # Asking for all channels but Gemini returning only some is a
    # clarification, never a partial publish.
    result = ai_assistant.call_gemini_photo_publish(
        ("image/jpeg", b"x"), "انشرها في كل قنواتي",
        ["كهربيديا", "Lafzo", "تقنية"], "Asia/Riyadh",
        core.now_tz("Asia/Riyadh"))
    assert result.get("clarify")
