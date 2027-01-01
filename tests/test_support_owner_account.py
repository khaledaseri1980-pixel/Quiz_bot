"""Support on the owner's personal account (Khaled 2027-01-01).

/protection opens protection; support must not sit inside the
protection section. Support/suggestions go to the owner's personal
Telegram account via AUTOMATION_CONTACT_USERNAME; only an abuse
report stays an internal ticket.
"""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import jabal_actions
import store as store_module


def _capture(monkeypatch):
    seen = {}

    async def fake_render(update, context, text, reply_markup=None,
                          **kw):
        seen["text"] = text
        seen["markup"] = reply_markup

    monkeypatch.setattr(bot, "render", fake_render)
    return seen


def _update(uid=424242):
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=uid, first_name="T",
                                       username="tester"),
        effective_chat=SimpleNamespace(id=uid), callback_query=None)


def _buttons(seen):
    return [b for row in seen["markup"].inline_keyboard for b in row]


def test_support_contact_url_strict_username(monkeypatch):
    cases = {
        "@ownername": "https://t.me/ownername",
        "ownername": "https://t.me/ownername",
        "https://t.me/ownername": "https://t.me/ownername",
        "t.me/ownername": "https://t.me/ownername",
        "": "", "   ": "", "0572358251": "", "123456": "",
        "https://evil.example/ownername": "",
        "owner name": "", "@owner/name": "",
        "ownername?x=1": "", "ownername#frag": "",
        "tg://user?id=123": "", "@ab": "",
        "owner-name": "", "owner.name": "",
    }
    for value, expected in cases.items():
        monkeypatch.setenv("AUTOMATION_CONTACT_USERNAME", value)
        assert bot.support_contact_url() == expected, value
    monkeypatch.delenv("AUTOMATION_CONTACT_USERNAME", raising=False)
    assert bot.support_contact_url() == ""


def test_support_screen_links_owner_and_keeps_abuse_ticket(
        tmp_path, monkeypatch):
    monkeypatch.setattr(
        bot, "store", store_module.JsonStore(str(tmp_path / "d.json")))
    monkeypatch.setenv("AUTOMATION_CONTACT_USERNAME", "@ownername")
    seen = _capture(monkeypatch)
    asyncio.run(jabal_actions.show_support(
        bot, _update(), SimpleNamespace(user_data={})))
    buttons = _buttons(seen)
    urls = [b.url for b in buttons if b.url]
    assert urls == ["https://t.me/ownername"]
    callbacks = [b.callback_data for b in buttons if b.callback_data]
    assert "jb:support_type:report" in callbacks
    assert "jb:support_type:problem" not in callbacks
    assert "jb:support_type:idea" not in callbacks
    assert "حساب مالك البوت الشخصي" in seen["text"]


def test_support_screen_unconfigured_no_broken_link(
        tmp_path, monkeypatch):
    monkeypatch.setattr(
        bot, "store", store_module.JsonStore(str(tmp_path / "d.json")))
    monkeypatch.setenv("AUTOMATION_CONTACT_USERNAME",
                       "https://evil.example/x")
    seen = _capture(monkeypatch)
    asyncio.run(jabal_actions.show_support(
        bot, _update(), SimpleNamespace(user_data={})))
    assert [b.url for b in _buttons(seen) if b.url] == []
    assert "غير مضبوط" in seen["text"]


def test_protection_section_has_no_support_button(
        tmp_path, monkeypatch):
    monkeypatch.setattr(
        bot, "store", store_module.JsonStore(str(tmp_path / "d.json")))
    seen = _capture(monkeypatch)
    asyncio.run(jabal_actions.show_protection_home(
        bot, _update(), SimpleNamespace(user_data={})))
    callbacks = [b.callback_data for b in _buttons(seen)
                 if b.callback_data]
    assert "jb:support" not in callbacks
    assert "jb:protect_pick" in callbacks
    asyncio.run(jabal_actions.show_hub(
        bot, _update(), SimpleNamespace(user_data={})))
    callbacks = [b.callback_data for b in _buttons(seen)
                 if b.callback_data]
    assert "jb:support" not in callbacks
