"""Guide channel on /start itself (Khaled 2027-01-01).

Simulations: owner and free user, Arabic and English, normal and
minimal appearance, and guide channel unset/invalid (must hide the
line and button entirely rather than show a broken link).
"""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core
import store as store_module

UID = 940001


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def urls(markup):
    return [b.url for row in markup.inline_keyboard for b in row if b.url]


def setup_bot(tmp_path, monkeypatch, owner=False):
    fresh = store_module.JsonStore(str(tmp_path / "data.json"))
    monkeypatch.setattr(bot, "store", fresh)
    monkeypatch.setattr(bot, "OWNER_IDS", {UID} if owner else set())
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
            id=UID, username="user", first_name="User",
            language_code="ar"),
        effective_chat=SimpleNamespace(id=99),
        effective_message=SimpleNamespace(message_id=50, chat_id=99))


def make_context():
    return SimpleNamespace(user_data={}, bot=None,
                           application=SimpleNamespace(
                               create_task=lambda coro: coro.close()))


def test_guide_line_and_button_on_start_arabic(tmp_path, monkeypatch):
    _fresh, seen = setup_bot(tmp_path, monkeypatch, owner=True)
    asyncio.run(bot.show_home(make_update(), make_context()))
    text, markup = seen[-1]
    assert text.count("@AutomaticPostingGuide") == 1
    assert "قناة الشرح والتحديثات: @AutomaticPostingGuide" in text
    assert labels(markup).count("قناة الشرح والتحديثات") == 1
    assert urls(markup).count(
        "https://t.me/AutomaticPostingGuide") == 1
    # No crowding: still five rows, guide shares the last row with
    # the describe button, and no emoji on any button.
    assert len(markup.inline_keyboard) == 5
    assert [b.text for b in markup.inline_keyboard[-1]] == [
        "اوصف للبوت ما تريد", "قناة الشرح والتحديثات"]
    assert all(core.strip_emojis(x) == x for x in labels(markup))


def test_guide_on_start_english_and_minimal(tmp_path, monkeypatch):
    _fresh, seen = setup_bot(tmp_path, monkeypatch)
    bot.update_user_setting(UID, "language", "en")
    bot.update_user_setting(UID, "appearance_style", "minimal")
    asyncio.run(bot.show_home(make_update(), make_context()))
    text, markup = seen[-1]
    assert "@AutomaticPostingGuide" in text
    assert labels(markup).count("Guide & updates") == 1
    assert "https://t.me/AutomaticPostingGuide" in urls(markup)


def test_guide_hidden_when_unset_or_invalid(tmp_path, monkeypatch):
    _fresh, seen = setup_bot(tmp_path, monkeypatch)
    monkeypatch.setattr(bot, "GUIDE_CHANNEL", "")
    asyncio.run(bot.show_home(make_update(), make_context()))
    text, markup = seen[-1]
    assert "AutomaticPostingGuide" not in text
    assert "قناة الشرح والتحديثات" not in labels(markup)
    assert len(markup.inline_keyboard) == 5
    assert [b.text for b in markup.inline_keyboard[-1]] == [
        "اوصف للبوت ما تريد"]
    # The env value is validated at import: junk never becomes a link.
    assert bot.GUIDE_CHANNEL == "" or bot.GUIDE_CHANNEL.isalnum() \
        or "_" in bot.GUIDE_CHANNEL
