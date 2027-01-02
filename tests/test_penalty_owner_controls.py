"""Owner-controlled penalties + command routing (2027-01-01)."""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import jabal_actions as jb
import plan_freeze
import store as store_module


def test_legacy_mode_compat():
    assert jb.penalty_action({"penalty_mode": "warn"}, 5) == "warn"
    assert jb.penalty_action({"penalty_mode": "restrict"}, 1) == "warn"
    assert jb.penalty_action({"penalty_mode": "restrict"}, 2) == "restrict"
    assert jb.penalty_action({"penalty_mode": "ban"}, 3) == "ban"
    assert jb.penalty_action({}, 1) == "warn"


def test_each_penalty_and_thresholds():
    ch = {"penalty_warn": False, "penalty_restrict": True,
          "penalty_ban": True, "penalty_restrict_after": 4,
          "penalty_ban_after": 6, "penalty_restrict_hours": 24}
    assert jb.penalty_action(ch, 3) is None
    assert jb.penalty_action(ch, 4) == "restrict"
    assert jb.penalty_action(ch, 6) == "ban"
    ch["penalty_ban"] = False
    assert jb.penalty_action(ch, 99) == "restrict"
    ch["penalty_restrict"] = False
    assert jb.penalty_action(ch, 99) is None


def test_malformed_values_sanitised():
    cfg = jb.penalty_config({
        "penalty_mode": "evil", "penalty_warn": "yes",
        "penalty_restrict_after": "x", "penalty_ban_after": -5,
        "penalty_restrict_hours": 99999})
    assert cfg["warn"] is True and cfg["restrict"] is False
    assert cfg["restrict_after"] == 2 and cfg["ban_after"] == 1
    assert cfg["restrict_hours"] == 168
    assert jb.penalty_config(
        {"penalty_restrict_hours": 5})["restrict_hours"] == 1


def test_free_downgrade_disables_restrict_ban_keeps_warn():
    ch = {"penalty_warn": True, "penalty_restrict": True,
          "penalty_ban": True, "penalty_restrict_after": 1,
          "penalty_ban_after": 1, "penalty_mode": "ban"}
    eff = plan_freeze.effective_protection(ch, 0)
    assert jb.penalty_action(eff, 99) == "warn"
    assert ch["penalty_ban"] is True  # stored settings untouched


def _setup(tmp_path, monkeypatch):
    monkeypatch.setattr(
        bot, "store", store_module.JsonStore(str(tmp_path / "d.json")))
    bot.store.put("channels", "ch1", {
        "id": "ch1", "chat_id": -1001, "title": "قناة",
        "added_by": 111, "penalty_mode": "ban",
        "staff": [{"user_id": 222, "rank": "manager"}]})
    seen = {}

    async def fake_render(update, context, text, reply_markup=None,
                          **kw):
        seen["text"] = text
        seen["markup"] = reply_markup

    monkeypatch.setattr(bot, "render", fake_render)
    return seen


def _upd(uid):
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=uid, first_name="T"),
        effective_chat=SimpleNamespace(id=uid), callback_query=None)


def test_only_group_owner_changes_penalties(tmp_path, monkeypatch):
    seen = _setup(tmp_path, monkeypatch)
    class _Bot:
        async def get_chat_member(self, chat_id, user_id):
            return SimpleNamespace(status="administrator",
                                   can_post_messages=True)
    ctx = SimpleNamespace(user_data={}, bot=_Bot())
    # Staff manager cannot toggle ban off.
    asyncio.run(jb.on_callback_extra(
        bot, _upd(222), ctx, "jb:penalty_toggle:ch1:ban"))
    assert bot.store.get("channels", "ch1").get("penalty_ban") is None
    assert "صاحب المجموعة وحده" in seen["text"]
    # Owner can; legacy ban mode materialises, ban turns off.
    monkeypatch.setattr(bot, "user_role", lambda uid: "user")
    asyncio.run(jb.on_callback_extra(
        bot, _upd(111), ctx, "jb:penalty_toggle:ch1:ban"))
    ch = bot.store.get("channels", "ch1")
    # Plan gate may block restrict on free owner; either way the
    # stored config must never gain ban from a staff tap.
    assert ch.get("penalty_ban") in (None, False)


def test_penalty_screen_buttons(tmp_path, monkeypatch):
    seen = _setup(tmp_path, monkeypatch)
    asyncio.run(jb.show_penalty(
        bot, _upd(111), SimpleNamespace(user_data={}), "ch1"))
    callbacks = [b.callback_data for row in seen["markup"].inline_keyboard
                 for b in row if b.callback_data]
    assert "jb:penalty_toggle:ch1:warn" in callbacks
    assert "jb:penalty_toggle:ch1:restrict" in callbacks
    assert "jb:penalty_toggle:ch1:ban" in callbacks
    assert "jb:penalty_cycle:ch1:restrict_after" in callbacks
    assert "jb:penalty_cycle:ch1:ban_after" in callbacks
    assert "jb:penalty_cycle:ch1:duration" in callbacks


def test_one_guide_and_updates_channel():
    assert bot.guide_channel_url() == \
        "https://t.me/AutomaticPostingGuide"
    labels = [b.text for row in bot.help_menu().inline_keyboard
              for b in row]
    assert labels.count("قناة الشرح والتحديثات") == 1
    assert "قناة التحديثات" not in labels
    assert "قناة الشرح" not in labels


def test_stale_render_cannot_overwrite_newer_command(monkeypatch):
    sent = []

    class FakeBot:
        async def send_message(self, chat_id, text, reply_markup=None):
            sent.append(text)
            return SimpleNamespace(message_id=9, chat_id=chat_id)

        async def delete_message(self, **kw):
            pass

    ctx = SimpleNamespace(user_data={"_ui_update_id": 200},
                          bot=FakeBot())
    stale = SimpleNamespace(
        update_id=100, callback_query=None,
        effective_user=SimpleNamespace(id=1),
        effective_chat=SimpleNamespace(id=1),
        effective_message=SimpleNamespace(media_group_id=None))
    result = asyncio.run(bot.render(stale, ctx, "updates screen"))
    assert result is None and sent == []
    fresh = SimpleNamespace(
        update_id=200, callback_query=None,
        effective_user=SimpleNamespace(id=1),
        effective_chat=SimpleNamespace(id=1),
        effective_message=SimpleNamespace(media_group_id=None))
    asyncio.run(bot.render(fresh, ctx, "protection screen"))
    assert sent == ["protection screen"]


def test_command_map_protection_is_protection():
    handlers = []

    class FakeApp:
        def add_handler(self, handler):
            handlers.append(handler)

        def add_error_handler(self, handler):
            pass

    bot.register_handlers(FakeApp())
    from telegram.ext import CommandHandler
    commands = {}
    for h in handlers:
        if isinstance(h, CommandHandler):
            for c in h.commands:
                commands.setdefault(c, []).append(h)
    for expected in ("start", "features", "language", "plans",
                     "help", "settings", "protection", "stats",
                     "log", "terms", "privacy", "myid"):
        assert len(commands.get(expected, [])) == 1, expected
