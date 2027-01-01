import asyncio
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core
import jabal_actions
import store as store_module
import word_nav

OWNER = 424242
NOW = datetime.now(timezone.utc)


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def datas(markup):
    return [b.callback_data for row in markup.inline_keyboard
            for b in row]


def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(
        bot, "store", store_module.JsonStore(str(tmp_path / "d.json")))
    monkeypatch.setattr(bot, "OWNER_IDS", {OWNER})
    bot.invalidate_owner_snapshot()
    captured = {}

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        captured["text"] = text
        captured["markup"] = reply_markup

    monkeypatch.setattr(bot, "render", fake_render)
    bot.store.put("users", str(OWNER), {
        "id": str(OWNER), "user_id": OWNER, "username": "owner",
        "first_name": "Owner", "first_seen": core.iso(NOW),
        "last_seen": core.iso(NOW),
        "settings": dict(bot.DEFAULT_USER_SETTINGS)})
    return captured


def upd(uid=OWNER):
    return SimpleNamespace(
        effective_user=SimpleNamespace(
            id=uid, username="u", first_name="U", language_code="ar"),
        effective_chat=SimpleNamespace(id=uid),
        callback_query=None, message=None, update_id=None)


class FakeBot:
    id = 777

    def __init__(self, chat_type="supergroup", user_admin=True):
        self.chat_type = chat_type
        self.user_admin = user_admin
        self.sent = []

    async def get_chat(self, ref):
        return SimpleNamespace(id=-100555, title="مجموعة النقاش",
                               username="mygroup", type=self.chat_type)

    async def get_chat_member(self, chat_id, user_id):
        if user_id == self.id:
            return SimpleNamespace(status="administrator",
                                   can_post_messages=None)
        if not self.user_admin:
            return SimpleNamespace(status="member",
                                   can_post_messages=None)
        return SimpleNamespace(status="administrator",
                               can_post_messages=False)

    async def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text, reply_markup))
        return SimpleNamespace(message_id=1)


def ctx(fake=None):
    return SimpleNamespace(user_data={}, bot=fake or FakeBot())


def test_add_group_saves_type_and_own_discussion(tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    asyncio.run(bot.add_channel(upd(), ctx(), "@mygroup"))
    doc = bot.store.get("channels", "ch_-100555")
    assert doc and doc["chat_type"] == "supergroup"
    assert doc["discussion_group_id"] == -100555
    assert "أضفت المجموعة" in captured["text"]


def test_add_group_refuses_non_admin(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    asyncio.run(bot.add_channel(
        upd(), ctx(FakeBot(user_admin=False)), "@mygroup"))
    assert bot.store.get("channels", "ch_-100555") is None


def test_add_private_chat_refused(tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    asyncio.run(bot.add_channel(
        upd(), ctx(FakeBot(chat_type="private")), "123"))
    assert bot.store.list("channels") == []
    assert "محادثة خاصة" in captured["text"]


def test_group_picker_rights_are_group_shaped():
    bot_rights = bot._group_admin_rights(promote=False)
    user_rights = bot._group_admin_rights(promote=True)
    assert bot_rights.can_delete_messages
    assert bot_rights.can_restrict_members
    assert bot_rights.can_pin_messages
    assert not bot_rights.can_post_messages  # channel-only right
    assert user_rights.can_promote_members
    assert not bot_rights.can_promote_members


def test_unified_list_and_dashboard_hide_channel_only(
        tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    bot.store.put("channels", "ch_-100555", {
        "id": "ch_-100555", "chat_id": -100555, "title": "مجموعتي",
        "username": "@mygroup", "chat_type": "supergroup",
        "discussion_group_id": -100555, "added_by": OWNER,
        "created_at": core.iso(NOW)})
    asyncio.run(bot.show_channels(upd(), ctx()))
    assert captured["text"] == "قنواتك ومجموعاتك:"
    labs = labels(captured["markup"])
    assert any("[مجموعة]" in x for x in labs)
    assert "إضافة مجموعة" in labs and "إضافة قناة" in labs
    # Scheduling picker includes the group.
    picker = bot.channel_picker("sched", OWNER)
    assert "sched:ch_-100555" in datas(picker)
    # Dashboard: publish/protect/manage yes, audience/market no.
    asyncio.run(jabal_actions.show_dashboard(
        bot.bot_module(), upd(), ctx(), "ch_-100555"))
    labs = labels(captured["markup"])
    assert "النشر" in labs and "الحماية" in labs
    assert "الإدارة" in labs
    assert "جمهور وإعلانات" not in labs
    assert "سوق الإعلانات المضمون" not in labs
    assert "لوحة مجموعة" in captured["text"]
    assert "الأعضاء" in captured["text"]


def test_channel_dashboard_keeps_audience_and_market(
        tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    bot.store.put("channels", "ch_-100111", {
        "id": "ch_-100111", "chat_id": -100111, "title": "قناتي",
        "username": "@mych", "added_by": OWNER,
        "created_at": core.iso(NOW)})
    asyncio.run(jabal_actions.show_dashboard(
        bot.bot_module(), upd(), ctx(), "ch_-100111"))
    labs = labels(captured["markup"])
    assert "جمهور وإعلانات" in labs
    assert "سوق الإعلانات المضمون" in labs


def test_stale_channel_only_button_blocked_for_group(
        tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    bot.store.put("channels", "ch_-100555", {
        "id": "ch_-100555", "chat_id": -100555, "title": "مجموعتي",
        "chat_type": "group", "added_by": OWNER,
        "created_at": core.iso(NOW)})
    handled = asyncio.run(jabal_actions.on_callback_extra(
        bot.bot_module(), upd(), ctx(), "jb:ads_market:ch_-100555"))
    assert handled is True
    assert "ما تناسب المجموعة" in captured["text"]


def test_protection_lookup_prefers_standalone_group(
        tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    bot.store.put("channels", "ch_-100111", {
        "id": "ch_-100111", "chat_id": -100111, "title": "قناة",
        "discussion_group_id": -100555, "added_by": OWNER,
        "created_at": core.iso(NOW)})
    bot.store.put("channels", "ch_-100555", {
        "id": "ch_-100555", "chat_id": -100555, "title": "مجموعة",
        "chat_type": "supergroup", "discussion_group_id": -100555,
        "added_by": OWNER, "created_at": core.iso(NOW)})
    found = jabal_actions._channel_by_discussion(
        bot.bot_module(), -100555)
    assert found["id"] == "ch_-100555"


def test_word_nav_groups_alias():
    assert word_nav.match("مجموعاتي")[0] == "channels"
    assert word_nav.match("قنواتي ومجموعاتي")[0] == "channels"
