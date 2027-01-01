"""All flows by buttons (typing optional) + response-speed guards."""
import asyncio
import os
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot  # noqa: E402


def capture(monkeypatch):
    seen = []

    async def fake(update, context, text, reply_markup=None, fresh=False):
        seen.append((text, reply_markup))
    monkeypatch.setattr(bot, "render", fake)
    return seen


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def cbs(markup):
    return [b.callback_data for row in markup.inline_keyboard
            for b in row if b.callback_data]


def no_emoji(markup):
    return all(not any(ord(c) > 0x2500 for c in x)
               for x in labels(markup))


def upd(uid=1):
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=uid, username="u",
                                       first_name="U"),
        effective_chat=SimpleNamespace(id=99), callback_query=None)


def test_datetime_picker_day_hour_minute_confirm(monkeypatch):
    seen = capture(monkeypatch)
    ctx = SimpleNamespace(user_data={})
    asyncio.run(bot.start_datetime_picker(upd(), ctx, "sched"))
    assert "dtp:day:1" in cbs(seen[-1][1])
    assert "dtp:type" in cbs(seen[-1][1])  # typing only if chosen
    assert "اكتب" not in seen[-1][0].split("اختياري")[0]
    ctx.user_data["dtp"].update(day=2, hour=20, minute=30)
    asyncio.run(bot.show_dtp_hour(upd(), ctx))
    assert "dtp:hour:20" in cbs(seen[-1][1])
    asyncio.run(bot.show_dtp_minute(upd(), ctx))
    assert "dtp:min:30" in cbs(seen[-1][1])
    asyncio.run(bot.show_dtp_confirm(upd(), ctx))
    assert "dtp:confirm" in cbs(seen[-1][1])
    assert no_emoji(seen[-1][1])
    when = bot.picker_datetime(ctx, 1)
    assert (when.hour, when.minute) == (20, 30)


def test_datetime_picker_applies_to_bulk(monkeypatch):
    seen = capture(monkeypatch)
    called = {}

    async def fake_confirm(update, context, action, mode):
        called.update(action=action, mode=mode)
    monkeypatch.setattr(bot, "show_pending_bulk_confirm", fake_confirm)
    ctx = SimpleNamespace(user_data={"dtp": {
        "target": "bulk", "mode": "all", "day": 1, "hour": 9,
        "minute": 0}})
    asyncio.run(bot.apply_datetime_picker(upd(), ctx))
    assert called == {"action": "reschedule", "mode": "all"}
    assert ctx.user_data["pending_bulk_when"]
    assert seen == []


def test_interval_picker_buttons(monkeypatch):
    seen = capture(monkeypatch)
    ctx = SimpleNamespace(user_data={})
    asyncio.run(bot.show_interval_picker(upd(), ctx, "rec"))
    assert {"intp:rec:1", "intp:rec:7", "intp:rec:30"} <= set(
        cbs(seen[-1][1]))
    assert no_emoji(seen[-1][1])


def test_channel_and_user_pickers_are_native_buttons():
    sent = []

    class FakeBot:
        async def send_message(self, chat_id, text, reply_markup=None):
            sent.append((text, reply_markup))
    ctx = SimpleNamespace(user_data={}, bot=FakeBot())
    asyncio.run(bot.send_channel_picker(upd(), ctx))
    button = sent[-1][1].keyboard[0][0]
    assert button.request_chat is not None
    assert button.request_chat.chat_is_channel is True
    assert button.request_chat.bot_administrator_rights.can_post_messages
    # Regression (Khaled's phone, 2027-01-01): can_manage_chat is
    # implied by any admin privilege; False beside can_post_messages
    # made Telegram reject the picker.  User rights must be a
    # superset of the bot's and include promoting the bot to admin.
    bot_rights = button.request_chat.bot_administrator_rights
    user_rights = button.request_chat.user_administrator_rights
    assert bot_rights.can_manage_chat is True
    assert user_rights is not None
    assert user_rights.can_manage_chat is True
    assert user_rights.can_post_messages is True
    assert user_rights.can_promote_members is True
    assert bot_rights.can_promote_members is False
    asyncio.run(bot.send_user_picker(upd(), ctx, "editor"))
    button = sent[-1][1].keyboard[0][0]
    assert button.request_users is not None
    assert button.request_users.max_quantity == 1
    assert ctx.user_data["role_choice"] == "editor"


def test_template_ready_choices(monkeypatch):
    seen = capture(monkeypatch)
    ctx = SimpleNamespace(user_data={})
    asyncio.run(bot.show_template_name_choices(upd(), ctx))
    assert "tpl_name:0" in cbs(seen[-1][1])
    assert "tpl_name_type" in cbs(seen[-1][1])
    ctx.user_data["template_name"] = "توقيع القناة"
    asyncio.run(bot.show_template_body_choices(upd(), ctx))
    assert "tpl_body:0" in cbs(seen[-1][1])
    assert "tpl_build" in cbs(seen[-1][1])


def test_link_choices_and_builder_append(monkeypatch):
    monkeypatch.setattr(bot, "is_paid", lambda uid: True)
    seen = capture(monkeypatch)
    ctx = SimpleNamespace(user_data={
        "channel": {"username": "@Kahrabidia"},
        "buttons_building": True,
        "buttons": [[{"text": "اشترك", "url": "https://t.me/Kahrabidia"}]]})
    asyncio.run(bot.show_link_choices(upd(), ctx, "website"))
    assert "btn_link:channel" in cbs(seen[-1][1])
    assert "btn_link:site" in cbs(seen[-1][1])
    assert "btn_link:type" in cbs(seen[-1][1])
    asyncio.run(bot.apply_post_button(
        upd(), ctx, [[{"text": "الموقع",
                       "url": "https://kahrabidia.com"}]]))
    assert len(ctx.user_data["buttons"]) == 2
    assert "btn:add" in cbs(seen[-1][1])


def test_media_search_keywords(monkeypatch):
    monkeypatch.setattr(bot.store, "list", lambda c: [
        {"id": "m1", "added_by": 1, "caption": "درس المحرك الكهربائي",
         "content": {"type": "photo"}},
        {"id": "m2", "added_by": 1, "caption": "درس المولد",
         "content": {"type": "photo"}}])
    monkeypatch.setattr(bot, "visible", lambda *a, **k: True)
    words = bot.media_search_keywords(1)
    assert "درس" in words and "المحرك" in words


def test_callback_ack_does_not_block_render(monkeypatch):
    order = []

    class Msg:
        message_id = 10
        chat_id = 99

    class Query:
        data = "home"
        message = Msg()

        async def answer(self, *a, **k):
            await asyncio.sleep(0.2)
            order.append("ack")

        async def edit_message_text(self, text, reply_markup=None):
            order.append("render")
            return self.message
    monkeypatch.setattr(bot, "track_user", lambda *a, **k: ({}, False))
    monkeypatch.setattr(bot, "ensure_access",
                        lambda *a, **k: asyncio.sleep(0, result=True))
    monkeypatch.setattr(bot, "anti_spam_ok",
                        lambda *a, **k: asyncio.sleep(0, result=True))

    async def fake_home(update, context):
        order.append("home")
    monkeypatch.setattr(bot, "show_home", fake_home)
    update = SimpleNamespace(
        callback_query=Query(),
        effective_user=SimpleNamespace(id=1),
        effective_chat=SimpleNamespace(id=99))
    ctx = SimpleNamespace(
        user_data={}, application=SimpleNamespace(
            create_task=asyncio.create_task))
    start = time.perf_counter()
    asyncio.run(bot.on_callback(update, ctx))
    assert time.perf_counter() - start < 0.15
    assert order[0] == "home"


def test_subscriber_counts_parallel_and_cached():
    calls = []

    class FakeBot:
        async def get_chat_member_count(self, chat_id):
            calls.append(chat_id)
            await asyncio.sleep(0.05)
            return 100
    bot._SUBSCRIBER_CACHE.clear()
    ctx = SimpleNamespace(bot=FakeBot())
    channels = [{"chat_id": -1000 - i} for i in range(4)]
    start = time.perf_counter()
    out = asyncio.run(bot.subscriber_counts(ctx, channels))
    assert time.perf_counter() - start < 0.15  # not 4 x 50ms serial
    assert len(out) == 4 and len(calls) == 4
    asyncio.run(bot.subscriber_counts(ctx, channels))
    assert len(calls) == 4  # cached


def test_stale_cache_serves_immediately_and_refreshes():
    from store import CachedStore

    class Slow:
        backend = "slow"

        def __init__(self):
            self.calls = 0
            self.value = {"id": "1", "v": 1}

        def get(self, collection, doc_id):
            self.calls += 1
            time.sleep(0.2)
            return dict(self.value)

        def list(self, collection):
            return [dict(self.value)]
    inner = Slow()
    now = [1000.0]
    cached = CachedStore(inner, ttls={"users": 10},
                         clock=lambda: now[0])
    assert cached.get("users", "1")["v"] == 1
    inner.value = {"id": "1", "v": 2}
    now[0] += 11  # expired
    start = time.perf_counter()
    assert cached.get("users", "1")["v"] == 1  # stale, instant
    assert time.perf_counter() - start < 0.1
    deadline = time.time() + 2
    while time.time() < deadline and cached.get("users", "1")["v"] != 2:
        time.sleep(0.02)
    assert cached.get("users", "1")["v"] == 2
