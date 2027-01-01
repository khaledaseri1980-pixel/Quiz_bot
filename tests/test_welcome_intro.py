"""First-entry welcome intro: before forced join, once only."""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core
import store as store_module

UID = 930001


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row
            if b.callback_data]


def make_update(update_id, query=None, language_code="ar"):
    return SimpleNamespace(
        update_id=update_id,
        callback_query=query,
        effective_user=SimpleNamespace(
            id=UID, username="newuser", first_name="New",
            language_code=language_code),
        effective_chat=SimpleNamespace(id=99),
        effective_message=SimpleNamespace(message_id=50, chat_id=99))


def make_context():
    return SimpleNamespace(user_data={}, bot=None,
                           application=SimpleNamespace(
                               create_task=lambda coro: coro.close()))


def setup_bot(tmp_path, monkeypatch):
    fresh = store_module.JsonStore(str(tmp_path / "data.json"))
    monkeypatch.setattr(bot, "store", fresh)
    monkeypatch.setattr(bot, "OWNER_IDS", set())
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append((text, reply_markup))

    monkeypatch.setattr(bot, "render", fake_render)
    return fresh, seen


def test_new_user_sees_simple_intro_before_forced_join_and_once(
        tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    gate_calls = []

    async def fake_ensure_access(update, context):
        gate_calls.append(update.update_id)
        return False  # would show forced join if it were reached

    monkeypatch.setattr(bot, "ensure_access", fake_ensure_access)
    ctx = make_context()

    asyncio.run(bot.cmd_start(make_update(100), ctx))

    assert gate_calls == []
    text, markup = seen[-1]
    assert "أهلًا بك في بوت أتمتة القنوات" in text
    assert "جهّز منشوراتك مرة وحدة" in text
    assert "1. أضف البوت أدمن" in text
    assert "2. ارفع نصًا أو صورة أو مقطعًا" in text
    assert "3. اختر وقت النشر" in text
    assert "\n\n" in text
    assert labels(markup) == ["ابدأ الآن", "شرح الاستخدام", "قناة الشرح والتحديثات"]
    assert callbacks(markup) == ["welcome_start", "help_guide"]
    assert all(core.strip_emojis(x) == x for x in labels(markup))
    assert fresh.get("users", str(UID))["welcomed"] is True

    # A later /start in the same session does not repeat the intro;
    # it goes to the forced-join gate instead.
    asyncio.run(bot.cmd_start(make_update(101), ctx))
    assert gate_calls == [101]
    assert len(seen) == 1


def test_start_now_button_passes_through_forced_join_gate(
        tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    fresh.put("users", str(UID), {
        "id": str(UID), "user_id": UID, "welcomed": True,
        "language": "ar", "settings": dict(bot.DEFAULT_USER_SETTINGS)})
    gate_calls = []

    async def fake_ensure_access(update, context):
        gate_calls.append(update.callback_query.data)
        return False

    async def fake_anti_spam(update, context):
        return True

    async def forbidden_screen(update, context):
        raise AssertionError("publishing screen reached before gate")

    monkeypatch.setattr(bot, "ensure_access", fake_ensure_access)
    monkeypatch.setattr(bot, "anti_spam_ok", fake_anti_spam)
    monkeypatch.setattr(bot, "show_add_channel", forbidden_screen)
    monkeypatch.setattr(bot, "start_schedule", forbidden_screen)

    query = SimpleNamespace(
        data="welcome_start",
        message=SimpleNamespace(message_id=50, chat_id=99))
    asyncio.run(bot._on_callback_inner(make_update(200, query),
                                       make_context()))
    assert gate_calls == ["welcome_start"]


def test_banned_user_does_not_see_intro(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    fresh.put("users", str(UID), {
        "id": str(UID), "user_id": UID, "welcomed": False,
        "banned": True, "language": "ar",
        "settings": dict(bot.DEFAULT_USER_SETTINGS)})

    asyncio.run(bot.cmd_start(make_update(300), make_context()))

    assert "حسابك موقوف" in seen[-1][0]
    assert "أهلًا بك في بوت أتمتة القنوات" not in seen[-1][0]


def test_welcome_intro_english_text_and_buttons(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    settings = dict(bot.DEFAULT_USER_SETTINGS, language="en")
    fresh.put("users", str(UID), {
        "id": str(UID), "user_id": UID, "welcomed": False,
        "language": "en", "settings": settings})

    asyncio.run(bot.show_welcome(make_update(400, language_code="en"),
                                 make_context()))

    text, markup = seen[-1]
    assert "Welcome to the Channel Automation Bot" in text
    assert "1. Add the bot as a channel admin" in text
    assert "2. Upload text, a photo, or a video" in text
    assert "3. Choose a publish time" in text
    assert labels(bot.localize_markup(markup, "en")) == [
        "Start now", "How to use", "Guide and updates channel"]
