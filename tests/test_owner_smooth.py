import asyncio
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core
import store as store_module

OWNER = 424242
NOW = datetime.now(timezone.utc)


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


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


def make_update(uid):
    return SimpleNamespace(
        effective_user=SimpleNamespace(
            id=uid, username="u", first_name="U", language_code="ar"),
        effective_chat=SimpleNamespace(id=uid),
        callback_query=None, message=None, update_id=None)


def ctx():
    return SimpleNamespace(user_data={}, bot=SimpleNamespace())


def test_owner_command_owner_only_and_buttons(tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    asyncio.run(bot.cmd_owner(make_update(OWNER), ctx()))
    labs = labels(captured["markup"])
    assert "المستخدمون والمشتركون" in labs
    assert "المال والشركاء" in labs
    # Non-owner is denied and never sees the owner buttons.
    asyncio.run(bot.cmd_owner(make_update(999), ctx()))
    assert "المستخدمون والمشتركون" not in labels(captured["markup"])
    # /owner is hidden from the public command menu.
    assert "owner" not in [c for c, _ in bot.BOT_COMMANDS["ar"]]
    # Settings administration door shows owner dashboard for owner.
    owner_settings = labels(bot.settings_menu(
        OWNER, dict(bot.DEFAULT_USER_SETTINGS), "admin"))
    assert owner_settings[0] == "لوحة المالك"
    assert "لوحة المالك" not in labels(bot.settings_menu(
        999, dict(bot.DEFAULT_USER_SETTINGS), "admin"))


def test_owner_snapshot_reads_each_collection_once(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    counts = {}
    real_list = bot.store.list

    def counting_list(name):
        counts[name] = counts.get(name, 0) + 1
        return real_list(name)

    monkeypatch.setattr(bot.store, "list", counting_list)
    asyncio.run(bot.show_owner_dashboard(make_update(OWNER), ctx()))
    asyncio.run(bot.show_owner_users(make_update(OWNER), ctx()))
    asyncio.run(bot.show_owner_codes(make_update(OWNER), ctx()))
    # Three owner screens, one parallel read set, then cache reuse.
    assert counts and max(counts.values()) == 1


def test_callback_ack_immediate_and_panel_edited_not_deleted(
        tmp_path, monkeypatch):
    real_render = bot.render
    setup(tmp_path, monkeypatch)
    monkeypatch.setattr(bot, "render", real_render)
    events = []

    class Query:
        data = "owner_dash"
        message = SimpleNamespace(message_id=7, chat_id=OWNER)

        async def answer(self, *a, **kw):
            events.append("ack")

        async def edit_message_text(self, text, reply_markup=None):
            events.append("edit")
            return SimpleNamespace(message_id=7, chat_id=OWNER)

        async def edit_message_reply_markup(self, reply_markup=None):
            events.append("strip")

    class FakeBot:
        async def delete_message(self, **kw):
            events.append("delete")

        async def send_message(self, *a, **kw):
            events.append("send")
            return SimpleNamespace(message_id=8, chat_id=OWNER)

    update = make_update(OWNER)
    update.callback_query = Query()
    context = SimpleNamespace(
        user_data={"_language": "ar", "_panel_message_id": 7,
                   "_panel_chat_id": OWNER},
        bot=FakeBot(), application=None)
    asyncio.run(bot.on_callback(update, context))
    assert events[0] == "ack"
    assert "edit" in events
    assert "delete" not in events and "send" not in events


def test_plans_screen_section_spacing(tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    asyncio.run(bot.show_plans(make_update(OWNER), ctx()))
    text = captured["text"]
    for heading in ("خطتك الحالية", "مقارنة الخطط (30 يوم)",
                    "لماذا الترقية؟", "قنواتنا والإعلانات",
                    "الدفع والتجديد"):
        assert f"\n\n{heading}\n\n" in f"\n{text}\n" or \
            text.startswith(heading) or f"\n{heading}\n\n" in text
    # Join-our-channels explained once, not repeated in a block.
    assert text.count("قنواتنا والإعلانات") == 1
    # Each plan is its own spaced paragraph.
    assert "مجانية" in text and "\n\n" in text


def test_commands_cancel_pending_add_channel_state(tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    for command, handler in (("/devtools", bot.cmd_devtools),
                             ("/owner", bot.cmd_owner),
                             ("/start", bot.cmd_start)):
        context = ctx()
        context.user_data["state"] = "ch_add"
        update = make_update(OWNER)
        update.message = SimpleNamespace(text=command)
        update.update_id = 100
        asyncio.run(bot._current_command(handler)(update, context))
        assert "state" not in context.user_data, command
    assert captured["text"]  # a real screen was rendered


def test_stale_callback_after_command_is_dropped(tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    context = ctx()
    context.user_data["_ui_update_id"] = 200  # newer command already seen
    answered = []

    class Query:
        data = "ch_add"
        message = SimpleNamespace(message_id=7, chat_id=OWNER)

        async def answer(self, *a, **kw):
            answered.append(True)

    update = make_update(OWNER)
    update.callback_query = Query()
    update.update_id = 199  # older tap arriving late
    asyncio.run(bot.on_callback(update, context))
    assert answered == [True]
    assert "text" not in captured  # add-channel screen never reopened


def _channel_ctx(fail_save=False):
    class FakeBot:
        id = 555

        async def get_chat(self, ref):
            return SimpleNamespace(id=-1001, title="قناتي",
                                   username="mychan")

        async def get_chat_member(self, chat_id, user_id):
            return SimpleNamespace(status="administrator",
                                   can_post_messages=True)

    context = ctx()
    context.bot = FakeBot()
    context.user_data["state"] = "add_channel"
    return context


def test_add_channel_success_and_save_failure(tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    context = _channel_ctx()
    asyncio.run(bot.add_channel(make_update(OWNER), context, "@mychan"))
    assert "أضفت القناة" in captured["text"]
    assert bot.store.list("channels")

    captured2 = setup(tmp_path, monkeypatch)
    for ch in bot.store.list("channels"):
        bot.store.delete("channels", ch["id"])

    def boom(*a, **kw):
        raise RuntimeError("firestore down")

    monkeypatch.setattr(bot.store, "put", boom)
    monkeypatch.setattr(bot.store, "transact_docs", boom)
    context2 = _channel_ctx()
    # Must not raise into the global error handler.
    asyncio.run(bot.add_channel(make_update(OWNER), context2, "@mychan"))
    assert "تعذر حفظها" in captured2["text"]
    assert "حاول مرة ثانية" in labels(captured2["markup"])


def test_channel_picker_failure_falls_back_to_manual(tmp_path, monkeypatch):
    from telegram.error import TelegramError
    captured = setup(tmp_path, monkeypatch)
    context = ctx()

    class BadBot:
        async def send_message(self, *a, **kw):
            raise TelegramError("picker unsupported")

    context.bot = BadBot()
    asyncio.run(bot.send_channel_picker(make_update(OWNER), context))
    assert "تعذر فتح منتقي القنوات" in captured["text"]
    assert "أدخل المعرف بنفسي" in labels(captured["markup"])
    # With a registered channel, the fallback offers it as a button
    # first instead of only asking for a typed identifier.
    bot.store.put("channels", "ch_-1001", {
        "id": "ch_-1001", "chat_id": -1001, "title": "قناتي",
        "username": "@mychan", "added_by": OWNER, "paused": False})
    asyncio.run(bot.send_channel_picker(make_update(OWNER), context))
    assert "قنواتك المسجلة" in captured["text"]
    assert any("قناتي" in label for label in labels(captured["markup"]))
