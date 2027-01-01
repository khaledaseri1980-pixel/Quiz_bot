"""50 new-user simulations from a search ad (2027-01-01).

Defects found: pasting the channel link https://t.me/Name was
rejected, the add-channel screen stayed Arabic for English users,
and a mistyped schedule time stranded the user on a lone Back
button that abandoned the flow.
"""
import asyncio
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core
import store as store_module


def test_channel_link_forms_accepted_invite_rejected():
    assert core.validate_channel_ref("https://t.me/Kahrabidia") == \
        "@Kahrabidia"
    assert core.validate_channel_ref("t.me/Kahrabidia/") == "@Kahrabidia"
    assert core.validate_channel_ref(
        "https://telegram.me/Kahrabidia") == "@Kahrabidia"
    assert core.validate_channel_ref("@Kahrabidia") == "@Kahrabidia"
    for bad in ("https://t.me/+AbCdEfGh", "https://t.me/joinchat/xyz",
                "https://evil.example/Kahrabidia",
                "https://t.me/Kahrabidia/123", "t.me/ab"):
        with pytest.raises(ValueError):
            core.validate_channel_ref(bad)


def _capture(monkeypatch):
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append((text, reply_markup))

    monkeypatch.setattr(bot, "render", fake_render)
    return seen


def _update(uid):
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=uid),
        effective_chat=SimpleNamespace(id=uid), callback_query=None)


def test_add_channel_screen_english(tmp_path, monkeypatch):
    fresh = store_module.JsonStore(str(tmp_path / "d.json"))
    monkeypatch.setattr(bot, "store", fresh)
    uid = 880001
    fresh.put("users", str(uid), {
        "id": str(uid), "user_id": uid, "welcomed": True,
        "settings": {"language": "en"}})
    seen = _capture(monkeypatch)
    ctx = SimpleNamespace(user_data={})
    asyncio.run(bot.show_add_channel(_update(uid), ctx))
    text, markup = seen[-1]
    assert text.startswith("Add a channel")
    labels = [b.text for row in markup.inline_keyboard for b in row]
    assert labels[0] == "Pick my channel from Telegram"
    assert labels[-1] == "Back"


def test_mistyped_time_returns_to_when_buttons(tmp_path, monkeypatch):
    fresh = store_module.JsonStore(str(tmp_path / "d.json"))
    monkeypatch.setattr(bot, "store", fresh)
    monkeypatch.setattr(bot, "OWNER_IDS", set())
    uid = 880002
    fresh.put("users", str(uid), {
        "id": str(uid), "user_id": uid, "welcomed": True,
        "settings": {"language": "ar"},
        "forced_verified_at": core.iso(
            bot.datetime.now(bot.timezone.utc))})
    seen = _capture(monkeypatch)
    ctx = SimpleNamespace(
        user_data={"state": "sched_when",
                   "content": {"type": "text", "text": "منشور"},
                   "channel": {"id": "ch1", "chat_id": -1,
                               "title": "قناة"}},
        bot=None, application=None)
    msg = SimpleNamespace(
        message_id=1, chat_id=uid, text="بعدين ان شاء الله",
        caption=None, chat=SimpleNamespace(id=uid, type="private"),
        photo=None, video=None, document=None, animation=None,
        audio=None, voice=None, chat_shared=None)
    update = SimpleNamespace(
        update_id=1, callback_query=None, message=msg,
        effective_message=msg,
        effective_chat=SimpleNamespace(id=uid, type="private"),
        effective_user=SimpleNamespace(
            id=uid, username="u", first_name="U", language_code="ar"),
        edited_message=None)
    asyncio.run(bot.on_message(update, ctx))
    text, markup = seen[-1]
    assert "خطأ" in text and "متى ينشر" in text
    callbacks = [b.callback_data for row in markup.inline_keyboard
                 for b in row]
    assert "when:preset:tom20" in callbacks
    assert ctx.user_data["state"] == "sched_when"
