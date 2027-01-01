"""Khaled-approved simulation notes (2027-01-01):

1. Analysis/support/comment-reply answers stand alone with a back
   button; the full assistant menu is not appended after them.
2. Whoever writes in English gets an English reply even when the
   saved interface language is Arabic (and vice versa); detection
   steers the reply only, never the saved interface language.
"""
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

UID = 960002


def setup_bot(tmp_path, monkeypatch, plan="basic", lang="ar"):
    fresh = store_module.JsonStore(str(tmp_path / "data.json"))
    monkeypatch.setattr(bot, "store", fresh)
    monkeypatch.setattr(bot, "OWNER_IDS", set())
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    fresh.put("subscriptions", str(UID), {
        "id": str(UID), "user_id": UID, "plan": plan,
        "expires_at": core.iso(datetime.now(timezone.utc)
                               + timedelta(days=20))})
    fresh.put("users", str(UID), {
        "id": str(UID), "user_id": UID, "welcomed": True,
        "settings": {"language": lang}})
    fresh.put("channels", "ch1", {
        "id": "ch1", "title": "قناتي", "added_by": UID,
        "chat_id": -1001})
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
            id=UID, username="u", first_name="U", language_code="ar"),
        effective_chat=SimpleNamespace(id=99),
        effective_message=SimpleNamespace(message_id=50, chat_id=99),
        message=SimpleNamespace(text=None))


def make_context():
    return SimpleNamespace(user_data={}, bot=None, application=None)


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def test_detect_request_language():
    assert bot.detect_request_language(
        "pls shedule teh third post two hours erlier", "ar") == "en"
    assert bot.detect_request_language(
        "قدّم المنشور الثالث ساعتين", "en") == "ar"
    # Mixed: majority script wins; a channel name does not flip it.
    assert bot.detect_request_language(
        "انشرها في قناة Travel بكرة", "ar") == "ar"
    assert bot.detect_request_language(
        "Post it to my قناتي channel tomorrow", "ar") == "en"
    # No letters at all: keep the interface language.
    assert bot.detect_request_language("8:00 ؟؟", "ar") == "ar"


def test_analysis_reply_stands_alone(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    monkeypatch.setattr(
        ai_assistant, "call_gemini",
        lambda *a, **k: {"action": "analyze",
                         "message": "أداء قناتك مستقر، وأفضل وقت "
                                    "عندك 8 مساءً."})
    ctx = make_context()
    asyncio.run(bot.ai_request_received(
        make_update(), ctx, "شلون أداء قناتي؟ حلل إحصائياتي وانصحني"))
    text, markup = seen[-1]
    assert "أداء قناتك مستقر" in text
    # No assistant menu text or buttons appended after the answer.
    assert "اوصف للبوت" not in text
    assert "إدارة وجدولة" not in text
    assert labels(markup) == ["الرجوع"]


def test_support_and_comment_reply_stand_alone(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch, plan="pro")
    monkeypatch.setattr(
        ai_assistant, "call_gemini",
        lambda *a, **k: {"action": "support",
                         "message": "قناتك موقوفة مؤقتًا."})
    asyncio.run(bot.ai_request_received(
        make_update(), make_context(),
        "يا زول منشوري ما نزل لحدي هسي، الحاصل شنو؟"))
    text, markup = seen[-1]
    assert "قناتك موقوفة" in text
    assert "اوصف للبوت" not in text
    assert labels(markup) == ["الرجوع"]

    monkeypatch.setattr(
        ai_assistant, "call_gemini",
        lambda *a, **k: {"action": "comment_reply",
                         "message": "شكرًا لصراحتك، بنطوّر المحتوى."})
    asyncio.run(bot.ai_request_received(
        make_update(), make_context(),
        "واحد علّق: المحتوى صار ممل، شو أرد عليه؟"))
    text, markup = seen[-1]
    assert "رد مقترح" in text
    assert "شكرًا لصراحتك" in text
    assert "اوصف للبوت" not in text
    assert labels(markup) == ["الرجوع"]


def test_english_request_english_reply_arabic_interface(
        tmp_path, monkeypatch):
    """E6 from the simulation: English request, Arabic interface.
    The whole reply is English; the saved language stays Arabic."""
    fresh, seen = setup_bot(tmp_path, monkeypatch, lang="ar")
    monkeypatch.setattr(
        ai_assistant, "call_gemini",
        lambda *a, **k: {"action": "analyze",
                         "message": "Your channel is steady; "
                                    "8 pm works best."})
    ctx = make_context()
    asyncio.run(bot.ai_request_received(
        make_update(), ctx,
        "How is my channel doing? Give me stats and advice"))
    text, markup = seen[-1]
    assert "Your channel is steady" in text
    assert labels(markup) == ["Back"]
    assert bot.user_language(UID) == "ar"  # saved language untouched


def test_english_confirmation_screen(tmp_path, monkeypatch):
    """The confirm screen after an English request is English too,
    including its buttons."""
    fresh, seen = setup_bot(tmp_path, monkeypatch, lang="ar")
    fresh.put("posts", "p1", {
        "id": "p1", "created_by": UID, "status": "pending",
        "channel_doc": "ch1", "channel_id": -1001,
        "scheduled_at": core.iso(datetime.now(timezone.utc)
                                 + timedelta(days=2)),
        "content": {"type": "text", "text": "hello"}})
    monkeypatch.setattr(
        ai_assistant, "call_gemini",
        lambda *a, **k: {"action": "reschedule_post", "position": 1,
                         "shift_hours": -2})
    ctx = make_context()
    asyncio.run(bot.ai_request_received(
        make_update(), ctx,
        "pls shedule teh first post two hours erlier"))
    text, markup = seen[-1]
    assert "Here is what I understood" in text
    assert "Confirm" in labels(markup)
    assert "Cancel" in labels(markup)
    assert bot.user_language(UID) == "ar"
