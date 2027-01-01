"""Dialect/English user simulation regressions (2027-01-01).

Ten Arabic-dialect users and six English users were simulated
against the real routing/validation/confirmation/execution code
with Gemini mocked. These tests pin the bugs that simulation found:
free-plan photo publish bypassing the Basic gate, credit charged
for a clarifying question, JsonStore missing aput_many, and Arabic
time suffixes leaking into English summaries.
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

UID = 960001


def setup_bot(tmp_path, monkeypatch, plan="free", lang="ar"):
    fresh = store_module.JsonStore(str(tmp_path / "data.json"))
    monkeypatch.setattr(bot, "store", fresh)
    monkeypatch.setattr(bot, "OWNER_IDS", set())
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    if plan != "free":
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


def make_update(text=None):
    return SimpleNamespace(
        update_id=1, callback_query=None,
        effective_user=SimpleNamespace(
            id=UID, username="u", first_name="U", language_code="ar"),
        effective_chat=SimpleNamespace(id=99),
        effective_message=SimpleNamespace(message_id=50, chat_id=99),
        message=SimpleNamespace(text=text))


def make_context():
    return SimpleNamespace(user_data={}, bot=None, application=None)


def test_free_photo_publish_is_gated_like_the_button(tmp_path,
                                                      monkeypatch):
    """Egyptian free user: direct photo request must hit the same
    Basic gate as the button flow, before any Gemini spend."""
    fresh, seen = setup_bot(tmp_path, monkeypatch, plan="free")
    calls = []
    monkeypatch.setattr(
        ai_assistant, "call_gemini_photo_publish",
        lambda *a, **k: calls.append(a) or {"caption": "x"})
    ctx = make_context()
    asyncio.run(bot.ai_photo_received(
        make_update(), ctx,
        {"type": "photo", "file_id": "ph1", "file_unique_id": "u1"},
        "نزّل الصورة دي على قناتي بكرة واكتب لها كابشن حلو"))
    assert calls == []  # gated before Gemini
    assert "الأساسية" in seen[-1][0]
    assert fresh.list("posts") == []


def test_clarify_charges_no_credit(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch, plan="basic")
    monkeypatch.setattr(
        ai_assistant, "call_gemini",
        lambda *a, **k: {"action": "clarify",
                         "message": "تقصد أي منشور؟"})
    ctx = make_context()
    asyncio.run(bot.ai_request_received(
        make_update(), ctx, "عدّل ذاك المنشور"))
    assert "تقصد أي منشور؟" in seen[-1][0]
    assert bot.ai_credits_used_month(UID) == 0
    assert bot.ai_usage_today(UID) == 1  # clarify counts daily, no credit


def test_photo_clarify_charges_no_credit(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch, plan="basic")

    async def fake_download(context, file_id, content_type="photo"):
        return ("image/jpeg", b"fake")

    monkeypatch.setattr(bot, "_download_photo", fake_download)
    monkeypatch.setattr(
        ai_assistant, "call_gemini_photo_publish",
        lambda *a, **k: {"clarify": "متى أنشرها بالضبط؟"})
    ctx = make_context()
    asyncio.run(bot.ai_photo_received(
        make_update(), ctx,
        {"type": "photo", "file_id": "ph1", "file_unique_id": "u1"},
        "انشرها في قناتي"))
    assert "متى أنشرها" in seen[-1][0]
    assert bot.ai_credits_used_month(UID) == 0


def test_json_store_has_async_many(tmp_path):
    """reschedule_batch execution awaits store.aput_many; the local
    JsonStore must offer it like CachedStore does."""
    fresh = store_module.JsonStore(str(tmp_path / "data.json"))
    asyncio.run(fresh.aput_many("posts", [{"id": "p1"}]))
    assert fresh.get("posts", "p1") == {"id": "p1"}
    asyncio.run(fresh.adelete_many("posts", ["p1"]))
    assert fresh.get("posts", "p1") is None


def test_english_summaries_have_no_arabic_time_suffix():
    plan = {"action": "create_posts", "posts": [
        {"text": "Day one", "day_offset": 0, "time": "18:00"},
        {"text": "Day two", "day_offset": 1, "time": "18:00"}]}
    text = ai_assistant.summarize_content(plan, "en", "Asia/Riyadh")
    assert "today 6:00 pm" in text
    assert "tomorrow 6:00 pm" in text
    assert "مساءً" not in text and "+0d" not in text
    ar = ai_assistant.summarize_content(plan, "ar", "Asia/Riyadh")
    assert "اليوم 6:00 مساءً" in ar and "بكرة" in ar


def test_prompt_tells_gemini_dialects_and_typos():
    prompt = ai_assistant.build_prompt(
        "حيّد آخر منشور وعاود نشرو", [], "Asia/Riyadh",
        core.now_tz("Asia/Riyadh"))
    assert "dialect" in prompt
    assert "spelling mistakes" in prompt


def test_pending_screen_english(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch, lang="en")
    ctx = make_context()
    asyncio.run(bot.show_pending(make_update(), ctx,
                                 notice="Scheduled."))
    text, markup = seen[-1]
    assert "Scheduled posts (0)" in text
    labels = [b.text for row in markup.inline_keyboard for b in row]
    assert labels == ["Back"]
