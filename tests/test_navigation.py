"""Smooth same-message navigation: panel edits, back everywhere, no emoji."""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
from telegram.error import TelegramError


class FakeMessage:
    def __init__(self, message_id=10, chat_id=99):
        self.message_id = message_id
        self.chat_id = chat_id
        self.deleted = False
        self.replies = []

    async def reply_text(self, text, reply_markup=None):
        self.replies.append((text, reply_markup))
        return FakeMessage(self.message_id + 100, self.chat_id)

    async def delete(self):
        self.deleted = True


class FakeQuery:
    def __init__(self, fail=None):
        self.message = FakeMessage()
        self.fail = fail
        self.edits = []
        self.answers = 0

    async def answer(self, *a, **k):
        self.answers += 1

    async def edit_message_text(self, text, reply_markup=None):
        if self.fail:
            raise TelegramError(self.fail)
        self.edits.append((text, reply_markup))
        return self.message


class FakeBot:
    def __init__(self, fail=None):
        self.fail = fail
        self.edits = []
        self.sent = []
        self.deleted = []

    async def edit_message_text(self, text, chat_id=None, message_id=None,
                                reply_markup=None):
        if self.fail:
            raise TelegramError(self.fail)
        self.edits.append((text, chat_id, message_id, reply_markup))
        return FakeMessage(message_id, chat_id)

    async def delete_message(self, chat_id=None, message_id=None):
        self.deleted.append((chat_id, message_id))

    async def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text, reply_markup))
        return FakeMessage(77, chat_id)


def make_update(query=None, message=None):
    msg = message or FakeMessage(50)
    return SimpleNamespace(
        callback_query=query, message=msg, effective_message=msg,
        effective_chat=SimpleNamespace(id=99),
        effective_user=SimpleNamespace(id=1))


def make_context(bot_obj=None, user_data=None):
    return SimpleNamespace(bot=bot_obj or FakeBot(),
                           user_data=user_data if user_data is not None else {})


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row
            if b.callback_data]


def no_emoji(markup):
    return all(not any(ord(c) > 0x2500 for c in x) for x in labels(markup))


def capture_render(monkeypatch):
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append((text, reply_markup))
    monkeypatch.setattr(bot, "render", fake_render)
    return seen


def test_callback_screen_edits_same_message():
    query = FakeQuery()
    ctx = make_context()
    asyncio.run(bot.render(make_update(query), ctx, "شاشة",
                           reply_markup=bot.BACK))
    assert len(query.edits) == 1 and not query.message.replies
    assert ctx.user_data["_panel_message_id"] == 10


def test_user_message_moves_panel_under_latest():
    fake_bot = FakeBot()
    ctx = make_context(fake_bot, {"_panel_chat_id": 99,
                                  "_panel_message_id": 10})
    update = make_update()
    asyncio.run(bot.render(update, ctx, "الخطوة التالية",
                           reply_markup=bot.BACK))
    # fresh panel sent under user's latest message, old panel removed
    assert fake_bot.deleted == [(99, 10)] and not fake_bot.edits
    assert len(fake_bot.sent) == 1
    assert ctx.user_data["_panel_message_id"] == 77


def test_not_modified_is_swallowed():
    query = FakeQuery(fail="Bad Request: message is not modified")
    asyncio.run(bot.render(make_update(query), make_context(), "نفسها",
                           reply_markup=bot.BACK))


def test_photo_panel_is_replaced_once():
    query = FakeQuery(
        fail="Bad Request: there is no text in the message to edit")
    fake_bot = FakeBot()
    ctx = make_context(fake_bot)
    asyncio.run(bot.render(make_update(query), ctx, "مساعدة",
                           reply_markup=bot.BACK))
    assert len(fake_bot.sent) == 1 and fake_bot.deleted == [(99, 10)]
    assert ctx.user_data["_panel_message_id"] == 77


def test_clear_state_keeps_panel():
    ctx = make_context(user_data={"state": "x", "_panel_chat_id": 99,
                                  "_panel_message_id": 10})
    bot.clear_state(ctx)
    assert ctx.user_data == {"_panel_chat_id": 99, "_panel_message_id": 10}


def test_back_markup_no_emoji():
    markup = bot.back_markup("channels")
    assert labels(markup) == ["الرجوع"]
    assert callbacks(markup) == ["channels"] and no_emoji(markup)


def test_schedule_steps_all_have_back(monkeypatch):
    seen = capture_render(monkeypatch)
    ctx = make_context(user_data={"channel": {"title": "قناة",
                                              "username": "@chan"},
                                  "buttons": [[{"text": "اشترك",
                                                "url": "https://t.me/x"}]]})
    update = make_update()
    asyncio.run(bot.show_when(update, ctx))
    asyncio.run(bot.ask_recurrence(update, ctx))
    asyncio.run(bot.ask_buttons(update, ctx))
    asyncio.run(bot.preview_buttons(update, ctx))
    assert len(seen) == 4
    for _text, markup in seen:
        assert "الرجوع" in labels(markup), labels(markup)
        assert no_emoji(markup)
    # back targets walk the flow backwards step by step
    assert "back:when" in callbacks(seen[1][1])
    assert "back:recurrence" in callbacks(seen[2][1])
    assert "btn:edit" in callbacks(seen[3][1])


def test_batch_screens_have_back_and_edit_panel(monkeypatch):
    seen = capture_render(monkeypatch)
    ctx = make_context(user_data={"batch_items": [{}, {}],
                                  "channel": {"title": "قناة"}})
    asyncio.run(bot.batch_ask_config(make_update(FakeQuery()), ctx))
    assert "back:batch" in callbacks(seen[-1][1])
    assert "الرجوع" in labels(seen[-1][1])


def test_dynamic_labels_strip_emojis(monkeypatch):
    seen = capture_render(monkeypatch)
    monkeypatch.setattr(bot, "channels", lambda: [
        {"id": "ch_1", "title": "قناة 🔥", "username": "@chan",
         "chat_id": -100, "paused": False}])
    asyncio.run(bot.show_channels(make_update(FakeQuery()), make_context()))
    markup = seen[-1][1]
    assert no_emoji(markup) and "الرجوع" in labels(markup)
    monkeypatch.setattr(bot, "channels_for", lambda user_id: [
        {"id": "ch_1", "title": "قناة 🔥", "paused": False}])
    picker = bot.channel_picker("sched_ch", 1)
    assert no_emoji(picker) and "الرجوع" in labels(picker)


def test_transient_edit_failure_keeps_panel():
    query = FakeQuery(fail="Flood control exceeded: retry after 3")
    fake_bot = FakeBot()
    ctx = make_context(fake_bot, {"_panel_chat_id": 99,
                                  "_panel_message_id": 10})
    asyncio.run(bot.render(make_update(query), ctx, "شاشة",
                           reply_markup=bot.BACK))
    assert not fake_bot.sent and not fake_bot.deleted
    assert not query.message.deleted
    assert ctx.user_data["_panel_message_id"] == 10


def test_old_panel_tap_updates_current_panel():
    query = FakeQuery()  # pressed message id 10
    query.edit_message_reply_markup = _strip_markup(query)
    fake_bot = FakeBot()
    ctx = make_context(fake_bot, {"_panel_chat_id": 99,
                                  "_panel_message_id": 42})
    asyncio.run(bot.render(make_update(query), ctx, "شاشة جديدة",
                           reply_markup=bot.BACK))
    assert fake_bot.edits and fake_bot.edits[0][2] == 42
    assert not query.edits and not fake_bot.sent
    assert ctx.user_data["_panel_message_id"] == 42


def _strip_markup(query):
    async def strip(reply_markup=None):
        query.stripped = reply_markup
    return strip


def test_long_text_is_trimmed_for_edit():
    query = FakeQuery()
    asyncio.run(bot.render(make_update(query), make_context(),
                           "س" * 5000, reply_markup=bot.BACK))
    assert len(query.edits[0][0]) <= 4096


def test_album_items_coalesce_into_one_panel():
    fake_bot = FakeBot()
    ctx = make_context(fake_bot, {"_panel_chat_id": 99,
                                  "_panel_message_id": 10})

    async def run():
        for i in range(5):
            msg = FakeMessage(50 + i)
            msg.media_group_id = "album1"
            await bot.render(make_update(message=msg), ctx,
                             f"استلمت {i + 1}", reply_markup=bot.BACK)
        assert not fake_bot.sent  # nothing sent mid-album
        await asyncio.sleep(1.4)
    asyncio.run(run())
    assert len(fake_bot.sent) == 1
    assert "استلمت 5" in fake_bot.sent[0][1]
    assert fake_bot.deleted == [(99, 10)]


def test_fresh_panel_lands_under_latest_message():
    query = FakeQuery()
    fake_bot = FakeBot()
    ctx = make_context(fake_bot, {"_panel_chat_id": 99,
                                  "_panel_message_id": 10})
    asyncio.run(bot.render(make_update(query), ctx, "الملف فوق",
                           reply_markup=bot.BACK, fresh=True))
    assert len(fake_bot.sent) == 1 and not query.edits
    assert fake_bot.deleted == [(99, 10)]
    assert ctx.user_data["_panel_message_id"] == 77
