"""Direct chat requests: «ابغاه يطلب مباشرة من الشات».

Outside any waiting state, a request-like free message or a photo
with a request caption goes straight to the assistant (confirmation
still required before execution). Waiting states are never stolen,
and ambiguous messages get option buttons instead of a guess.
Gemini is mocked; no real key is used.
"""
import asyncio
from datetime import datetime, timedelta, timezone
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ai_assistant
import bot
import core
import store as store_module

UID = 950001


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard
            for b in row if b.callback_data]


def setup_bot(tmp_path, monkeypatch):
    fresh = store_module.JsonStore(str(tmp_path / "data.json"))
    monkeypatch.setattr(bot, "store", fresh)
    monkeypatch.setattr(bot, "OWNER_IDS", set())
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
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


def make_context(state=None):
    user_data = {"state": state} if state else {}
    return SimpleNamespace(user_data=user_data, bot=None,
                           application=None)


def test_direct_text_request_goes_to_assistant(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    calls = []
    monkeypatch.setattr(
        ai_assistant, "call_gemini",
        lambda text, posts, tz, *a, **k: calls.append(text)
        or {"action": "list_pending"})
    ctx = make_context()
    asyncio.run(bot._on_message_inner(
        make_update(text="وش عندي مجدول؟"), ctx))
    assert calls == ["وش عندي مجدول؟"]
    assert seen  # assistant answered, no /ai or button needed first


def test_direct_photo_with_publish_request(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    fresh.put("subscriptions", str(UID), {
        "id": str(UID), "user_id": UID, "plan": "basic",
        "expires_at": core.iso(datetime.now(timezone.utc)
                               + timedelta(days=20))})
    fresh.put("channels", "ch1", {
        "id": "ch1", "title": "كهربيديا", "added_by": UID,
        "chat_id": -1001})
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    received = {}

    async def fake_download(context, file_id, content_type="photo"):
        return ("image/jpeg", b"fake")

    monkeypatch.setattr(bot, "_download_photo", fake_download)
    monkeypatch.setattr(
        ai_assistant, "call_gemini_photo_publish",
        lambda image, text, titles, tz, now: received.update(
            text=text, titles=titles) or {
            "caption": "وصف مناسب", "channel_name": "كهربيديا",
            "new_time": "", "immediate": True})

    class FakeBot:
        async def send_photo(self, chat_id, file_id, caption=None,
                             reply_markup=None):
            seen.append((caption, reply_markup))
            return SimpleNamespace(message_id=60, chat_id=99)

    ctx = make_context()
    ctx.bot = FakeBot()
    asyncio.run(bot._on_message_inner(
        make_update(caption="انشرها في قناة كهربيديا الحين واكتب "
                            "الوصف المناسب", photo=True), ctx))
    assert received["titles"] == ["كهربيديا"]
    # Preview with confirmation, nothing published yet.
    assert "وصف مناسب" in seen[-1][0]
    assert "ai_photo_confirm" in callbacks(seen[-1][1])
    assert fresh.list("posts") == []


def test_waiting_state_is_not_stolen(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    calls = []
    monkeypatch.setattr(
        ai_assistant, "call_gemini",
        lambda *a, **k: calls.append(a) or {"action": "list_pending"})
    # Discount-code waiting state keeps its message, even when the
    # text reads like a request.
    ctx = make_context(state="discount_code")
    asyncio.run(bot._on_message_inner(
        make_update(text="انشر لي خصم"), ctx))
    assert calls == []
    # Template-name waiting state likewise.
    ctx = make_context(state="template_name")
    asyncio.run(bot._on_message_inner(
        make_update(text="جدول الصور"), ctx))
    assert calls == []
    assert ctx.user_data["template_name"] == "جدول الصور"


def test_ambiguous_message_gets_option_buttons(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    calls = []
    monkeypatch.setattr(
        ai_assistant, "call_gemini",
        lambda *a, **k: calls.append(a) or {"action": "list_pending"})
    # Greeting alone now gets a ready reply (Khaled 2027-01-02):
    # still no Gemini spend, no credit, no extra buttons.
    class _Bot:
        sent = []

        async def send_message(self, chat_id, text, **kw):
            _Bot.sent.append(text)

    ctx = make_context()
    ctx.bot = _Bot()
    asyncio.run(bot._on_message_inner(
        make_update(text="مرحبا"), ctx))
    assert calls == []
    assert "مرحبًا بك" in _Bot.sent[-1]
    # Photo without a request caption also gets options.
    ctx = make_context()
    asyncio.run(bot._on_message_inner(
        make_update(photo=True), ctx))
    text, markup = seen[-1]
    assert "direct_media_request" in callbacks(markup)
    assert ctx.user_data["direct_media_content"]["type"] == "photo"


def test_request_heuristics():
    assert bot.looks_like_request("قدم منشور بكرة ساعتين")
    assert bot.looks_like_request("اكتب منشورًا عن الكهرباء")
    assert bot.looks_like_request("https://t.me/somechannel/12")
    assert not bot.looks_like_request("مرحبا")
    assert not bot.looks_like_request("شكرًا لك")
    assert bot.media_caption_looks_like_request(
        "انشرها بكرة 8 مساءً واكتب الوصف المناسب")
    # Media with any caption goes to the assistant; only media
    # with no text at all is ambiguous.
    assert bot.media_caption_looks_like_request("صورة جميلة")
    assert not bot.media_caption_looks_like_request("")
    # Khaled live case 2027-01-01: typo + colloquial.
    assert bot.looks_like_request("انشى ذي الصورة على قناة كهربيديا")
    assert bot.looks_like_request("نزّلها على قناتي")
    assert bot.looks_like_request("حطها في القناة بكرة")
    assert bot.looks_like_request("ارفعها الحين")
    assert bot.looks_like_request("انشرها على قناة كهربيديا")
    assert not bot.looks_like_request("الو")
    assert bot.is_greeting_only("الو")


def test_khaled_typo_photo_caption_goes_to_assistant(
        tmp_path, monkeypatch):
    """«انشى ذي الصورة على قناة كهربيديا» with a photo (live case)."""
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    fresh.put("subscriptions", str(UID), {
        "id": str(UID), "user_id": UID, "plan": "basic",
        "expires_at": core.iso(datetime.now(timezone.utc)
                               + timedelta(days=20))})
    fresh.put("channels", "ch1", {
        "id": "ch1", "title": "كهربيديا", "added_by": UID,
        "chat_id": -1001})
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    received = {}

    async def fake_download(context, file_id, content_type="photo"):
        return ("image/jpeg", b"fake")

    monkeypatch.setattr(bot, "_download_photo", fake_download)
    monkeypatch.setattr(
        ai_assistant, "call_gemini_photo_publish",
        lambda image, text, titles, tz, now: received.update(
            text=text, titles=titles) or {
            "caption": "وصف مناسب", "channel_name": "كهربيديا",
            "new_time": "", "immediate": True})

    class FakeBot:
        async def send_photo(self, chat_id, file_id, caption=None,
                             reply_markup=None):
            seen.append((caption, reply_markup))
            return SimpleNamespace(message_id=60, chat_id=99)

    ctx = make_context()
    ctx.bot = FakeBot()
    asyncio.run(bot._on_message_inner(
        make_update(caption="انشى ذي الصورة على قناة كهربيديا",
                    photo=True), ctx))
    assert received["text"] == "انشى ذي الصورة على قناة كهربيديا"
    assert "وصف مناسب" in seen[-1][0]
    assert "ai_photo_confirm" in callbacks(seen[-1][1])
    assert fresh.list("posts") == []  # confirmation still required


def test_photo_then_separate_text_request_attaches(
        tmp_path, monkeypatch):
    """Photo first, request as the next message (Khaled's screenshot:
    the image and «انشى ذي الصورة...» were separate bubbles)."""
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    fresh.put("subscriptions", str(UID), {
        "id": str(UID), "user_id": UID, "plan": "basic",
        "expires_at": core.iso(datetime.now(timezone.utc)
                               + timedelta(days=20))})
    fresh.put("channels", "ch1", {
        "id": "ch1", "title": "كهربيديا", "added_by": UID,
        "chat_id": -1001})
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    received = {}

    async def fake_download(context, file_id, content_type="photo"):
        return ("image/jpeg", b"fake")

    monkeypatch.setattr(bot, "_download_photo", fake_download)
    monkeypatch.setattr(
        ai_assistant, "call_gemini_photo_publish",
        lambda image, text, titles, tz, now: received.update(
            text=text) or {
            "caption": "وصف مناسب", "channel_name": "كهربيديا",
            "new_time": "", "immediate": True})

    class FakeBot:
        async def send_photo(self, chat_id, file_id, caption=None,
                             reply_markup=None):
            seen.append((caption, reply_markup))
            return SimpleNamespace(message_id=60, chat_id=99)

    ctx = make_context()
    ctx.bot = FakeBot()
    # Photo with no caption: option buttons, media kept pending.
    asyncio.run(bot._on_message_inner(make_update(photo=True), ctx))
    assert "direct_media_request" in callbacks(seen[-1][1])
    # The request arrives as its own message: attach the photo.
    asyncio.run(bot._on_message_inner(
        make_update(text="انشى ذي الصورة على قناة كهربيديا"), ctx))
    assert received["text"] == "انشى ذي الصورة على قناة كهربيديا"
    assert "ai_photo_confirm" in callbacks(seen[-1][1])
    assert "direct_media_content" not in ctx.user_data


def test_alo_alone_gets_ready_reply(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    calls = []
    monkeypatch.setattr(
        ai_assistant, "call_gemini",
        lambda *a, **k: calls.append(a) or {"action": "list_pending"})
    class _Bot:
        sent = []

        async def send_message(self, chat_id, text, **kw):
            _Bot.sent.append(text)

    ctx = make_context()
    ctx.bot = _Bot()
    asyncio.run(bot._on_message_inner(make_update(text="الو"), ctx))
    assert calls == []
    assert "أنا معك" in _Bot.sent[-1]


def test_any_text_goes_straight_to_gemini(tmp_path, monkeypatch):
    """Khaled: «خلي التواصل مباشرة مع جيماني» — no local word gate,
    even wording the old heuristic would have rejected."""
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    calls = []
    monkeypatch.setattr(
        ai_assistant, "call_gemini",
        lambda text, posts, tz, *a, **k: calls.append(text)
        or {"action": "list_pending"})
    ctx = make_context()
    asyncio.run(bot._on_message_inner(
        make_update(text="ذي الصورة ودي تطلع عند الناس بكرة"), ctx))
    assert calls == ["ذي الصورة ودي تطلع عند الناس بكرة"]
