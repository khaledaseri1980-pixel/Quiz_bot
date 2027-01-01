"""Last-post context + no silence (Khaled live case 2027-01-01).

1. Immediate photo publish shows a full preview (photo, written
   caption, channel) and publishes only after confirm.
2. «احذفها وارجع انشرها بهاشتاقات» deletes the last published
   channel message and republishes it with hashtags, after preview
   and confirm.
3. A request the bot cannot handle replies clearly, never silence.
Gemini is mocked; no real key is used.
"""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ai_assistant
import bot
import store as store_module

UID = 950002


def callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard
            for b in row if b.callback_data]


def setup_bot(tmp_path, monkeypatch):
    fresh = store_module.CachedStore(
        store_module.JsonStore(str(tmp_path / "data.json")))
    monkeypatch.setattr(bot, "store", fresh)
    monkeypatch.setattr(bot, "OWNER_IDS", {UID})
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append((text, reply_markup))

    monkeypatch.setattr(bot, "render", fake_render)

    async def ok(*a, **k):
        return True

    async def track(update, context):
        return {}, False

    monkeypatch.setattr(bot, "ensure_access", ok)
    monkeypatch.setattr(bot, "anti_spam_ok", ok)
    monkeypatch.setattr(bot, "track_and_notify", track)
    fresh.put("channels", "ch1", {
        "id": "ch1", "title": "كهربيديا", "added_by": UID,
        "chat_id": -1001})
    return fresh, seen


def make_update(text=None, caption=None, photo=False):
    msg = SimpleNamespace(
        text=text, caption=caption,
        photo=[SimpleNamespace(file_id="ph1",
                               file_unique_id="u1")] if photo else None,
        video=None, document=None, animation=None,
        chat_shared=None, users_shared=None, forward_origin=None)
    return SimpleNamespace(
        update_id=1, callback_query=None,
        effective_user=SimpleNamespace(
            id=UID, username="u", first_name="U", language_code="ar"),
        effective_chat=SimpleNamespace(id=99),
        effective_message=SimpleNamespace(message_id=50, chat_id=99),
        message=msg)


class FakeBot:
    def __init__(self, seen):
        self.seen = seen
        self.deleted = []
        self.sent_to_channel = []

    async def send_photo(self, chat_id, file_id, caption=None,
                         reply_markup=None):
        self.seen.append((caption, reply_markup))
        if chat_id == -1001:
            self.sent_to_channel.append((file_id, caption))
        return SimpleNamespace(message_id=777, chat_id=chat_id)

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))
        return True

    async def send_message(self, chat_id, text, reply_markup=None):
        self.seen.append((text, reply_markup))
        return SimpleNamespace(message_id=778, chat_id=chat_id)


def make_context(seen):
    ctx = SimpleNamespace(user_data={}, bot=FakeBot(seen),
                          application=None)
    ctx.application = SimpleNamespace(bot=ctx.bot)
    return ctx


def test_immediate_publish_preview_then_confirm(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)

    async def fake_download(context, file_id, content_type="photo"):
        return ("image/jpeg", b"fake")

    monkeypatch.setattr(bot, "_download_photo", fake_download)
    monkeypatch.setattr(
        ai_assistant, "call_gemini_photo_publish",
        lambda image, text, titles, tz, now: {
            "caption": "وصف مكتوب من رؤية الصورة #كهرباء",
            "channel_name": "كهربيديا", "new_time": "",
            "immediate": True})
    ctx = make_context(seen)
    asyncio.run(bot._on_message_inner(
        make_update(caption="ان ذي الصورة على قناة كهربيديا بوصف "
                            "تشوفه مناسب", photo=True), ctx))
    # Preview first: caption + channel + confirm, nothing published.
    preview, markup = seen[-1]
    assert "معاينة قبل النشر" in preview
    assert "وصف مكتوب من رؤية الصورة #كهرباء" in preview
    assert "كهربيديا" in preview
    assert "ai_photo_confirm" in callbacks(markup)
    assert fresh.list("posts") == []
    assert ctx.bot.sent_to_channel == []
    # Confirm publishes with that caption.
    asyncio.run(bot.ai_photo_confirm(make_update(), ctx))
    assert ctx.bot.sent_to_channel == [
        ("ph1", "وصف مكتوب من رؤية الصورة #كهرباء")]


def test_delete_last_and_republish_with_hashtags(
        tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    fresh.put("posts", "p1", {
        "id": "p1", "channel_doc": "ch1", "channel_id": -1001,
        "channel_title": "كهربيديا", "created_by": UID,
        "status": "published", "message_id": 555,
        "published_at": "2027-01-01T01:14:00+00:00",
        "scheduled_at": "2027-01-01T01:14:00+00:00",
        "content": {"type": "photo", "file_id": "ph1",
                    "file_unique_id": "u1"},
        "caption": "وصف قديم", "content_hash": "h1"})

    async def fake_download(context, file_id, content_type="photo"):
        return ("image/jpeg", b"fake")

    monkeypatch.setattr(bot, "_download_photo", fake_download)
    monkeypatch.setattr(
        ai_assistant, "call_gemini",
        lambda text, posts, tz, *a, **k: {
            "action": "republish_last",
            "caption": "وصف قديم #كهرباء",
            "delete_original": True})
    monkeypatch.setattr(
        ai_assistant, "call_gemini_photo_publish",
        lambda image, text, titles, tz, now: {
            "caption": "وصف من رؤية الصورة #كهرباء #كهربيديا",
            "channel_name": "كهربيديا", "new_time": "",
            "immediate": True})
    ctx = make_context(seen)
    asyncio.run(bot._on_message_inner(
        make_update(text="احذفها وارجع انشرها بهاشتاقات"), ctx))
    # Preview with hashtags + confirm; nothing deleted/published yet.
    preview, markup = seen[-1]
    assert "#كهربيديا" in preview
    assert "ai_confirm" in callbacks(markup)
    assert ctx.bot.deleted == []
    assert ctx.bot.sent_to_channel == []
    # Confirm: channel message deleted, republished with hashtags.
    asyncio.run(bot.ai_execute(make_update(), ctx))
    assert ctx.bot.deleted == [(-1001, 555)]
    assert ctx.bot.sent_to_channel == [
        ("ph1", "وصف من رؤية الصورة #كهرباء #كهربيديا")]
    assert fresh.get("posts", "p1")["deleted_from_channel_at"]


def test_unhandled_request_replies_not_silence(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("gemini exploded")

    monkeypatch.setattr(ai_assistant, "call_gemini", boom)
    ctx = make_context(seen)
    asyncio.run(bot._on_message_inner(
        make_update(text="احذفها وارجع انشرها بهاشتاقات"), ctx))
    assert seen  # a clear reply, never silence
    assert any("ما فهمت" in (text or "") or "ما قدرت" in (text or "")
               for text, _ in seen)
