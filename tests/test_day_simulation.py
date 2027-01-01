"""Full-day free vs pro simulation regressions (2027-01-01).

A free and a pro user were simulated through a whole day on the
real code with Gemini mocked. Two bugs surfaced: a paid feature
with a malformed payload answered with a confusing validation
error instead of the plan gate, and «عدل وصف المنشور الأول خليه
كبسة لحم» was stolen by deterministic search with a garbled query.
"""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ai_assistant
import bot
import store as store_module

UID = 970001


def setup_bot(tmp_path, monkeypatch):
    fresh = store_module.JsonStore(str(tmp_path / "data.json"))
    monkeypatch.setattr(bot, "store", fresh)
    monkeypatch.setattr(bot, "OWNER_IDS", set())
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    fresh.put("users", str(UID), {
        "id": str(UID), "user_id": UID, "welcomed": True,
        "settings": {"language": "ar"}})
    fresh.put("channels", "ch1", {
        "id": "ch1", "title": "قناة الطبخ", "added_by": UID,
        "chat_id": -2001})
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append(text)

    monkeypatch.setattr(bot, "render", fake_render)
    return fresh, seen


def make_update(text=None):
    return SimpleNamespace(
        update_id=1, callback_query=None,
        effective_user=SimpleNamespace(
            id=UID, username="u", first_name="U",
            language_code="ar"),
        effective_chat=SimpleNamespace(id=99),
        effective_message=SimpleNamespace(message_id=50, chat_id=99),
        message=SimpleNamespace(text=text))


def test_paid_feature_malformed_payload_hits_gate_first(
        tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    monkeypatch.setattr(
        ai_assistant, "call_gemini",
        lambda *a, **k: {"action": "month_plan"})  # malformed
    ctx = SimpleNamespace(user_data={}, bot=None,
                          application=None)
    asyncio.run(bot.ai_request_received(
        make_update(), ctx, "خطه شهر كامل وجدولها"))
    assert "الاحترافية" in seen[-1]
    assert fresh.list("posts") == []


def test_edit_caption_with_new_text_not_stolen_by_search():
    assert bot.parse_pending_word_request(
        "عدل وصف المنشور الاول خليه كبسة لحم") is None
    # Plain edit/search phrasing still routes deterministically.
    assert bot.parse_pending_word_request(
        "احذف منشور المحرك") == ("delete", "المحرك")
    assert bot.parse_pending_word_request(
        "ابحث عن منشور المحرك") == ("search", "المحرك")
