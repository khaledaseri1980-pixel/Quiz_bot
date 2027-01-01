"""«كم عدد المشتركين الجدد من قناة كهربيديا» (Khaled 2027-01-02):
the bot answers its own member count locally instead of Gemini
saying it has no permission.  Own channels only, asker still an
admin live, simple reason when it cannot, «الجدد» as the net
change since the last recorded snapshot."""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core
import store as store_module
from telegram.error import TelegramError

UID = 960001
OTHER = 960002


def setup_bot(tmp_path, monkeypatch):
    fresh = store_module.JsonStore(str(tmp_path / "data.json"))
    monkeypatch.setattr(bot, "store", fresh)
    monkeypatch.setattr(bot, "OWNER_IDS", set())
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append((text, reply_markup))

    monkeypatch.setattr(bot, "render", fake_render)
    yesterday = (datetime.now(timezone.utc)
                 - timedelta(days=1)).strftime("%Y-%m-%d")
    fresh.put("channels", "ch1", {
        "id": "ch1", "chat_id": -1001,
        "title": "كهربيديا | موسوعة الكهرباء التفاعلية",
        "username": "@Kahrabidia", "chat_type": "channel",
        "added_by": UID,
        "stats_history": [{"date": yesterday, "subscribers": 3}]})
    return fresh, seen


def make_update(uid=UID):
    return SimpleNamespace(
        update_id=1, callback_query=None,
        effective_user=SimpleNamespace(
            id=uid, username="u", first_name="U",
            language_code="ar"),
        effective_chat=SimpleNamespace(id=99),
        effective_message=SimpleNamespace(message_id=50, chat_id=99),
        message=SimpleNamespace(text=None))


class FakeBot:
    def __init__(self, count=5, status="creator",
                 member_error=None, count_error=None):
        self.count = count
        self.status = status
        self.member_error = member_error
        self.count_error = count_error
        self.member_calls = []
        self.count_calls = []

    async def get_chat_member(self, chat_id, user_id):
        self.member_calls.append((chat_id, user_id))
        if self.member_error:
            raise TelegramError(self.member_error)
        return SimpleNamespace(status=self.status)

    async def get_chat_member_count(self, chat_id):
        self.count_calls.append(chat_id)
        if self.count_error:
            raise TelegramError(self.count_error)
        return self.count


def make_context(fake=None):
    return SimpleNamespace(user_data={}, bot=fake or FakeBot(),
                           application=None)


def say(ctx, text, uid=UID):
    return asyncio.run(bot.subscriber_count_word_request(
        make_update(uid), ctx, text))


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def test_khaled_question_answers_total_and_new(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    ctx = make_context()
    assert say(ctx, "كم عدد المشتركين الجدد من قناة كهربيديا")
    text = seen[-1][0]
    assert "عدد المشتركين" in text and "5" in text
    assert "التغير من آخر تسجيل" in text and "+2" in text
    assert "ما يعطي البوت قائمة بالمنضمين الجدد" in text
    assert ctx.bot.member_calls == [(-1001, UID)]
    assert ctx.bot.count_calls == [-1001]
    history = fresh.get("channels", "ch1")["stats_history"]
    assert history[-1]["subscribers"] == 5


def test_variants_and_no_history_yet(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    ch = fresh.get("channels", "ch1")
    ch["stats_history"] = []
    fresh.put("channels", "ch1", ch)
    ctx = make_context(FakeBot(count=3))
    assert say(ctx, "كم مشترك عندي في @Kahrabidia؟")
    assert "3" in seen[-1][0]
    assert say(ctx, "how many new subscribers in Kahrabidia?")
    # Title is Arabic, so the English name does not match; with one
    # own channel and no Arabic channel name given it still answers.
    assert "3" in seen[-1][0]
    assert "سجلت عدد اليوم" in seen[-1][0]


def test_content_and_goal_requests_are_not_stolen():
    for text in ("سو منشور ترحيب بالمشتركين الجدد",
                 "انشر عدد المشتركين في قناتي",
                 "هدفي 1000 مشترك",
                 "نبهني إذا وصل المشتركون 1000",
                 "احتفل كل 100 مشترك",
                 "المشتركين"):
        assert bot.subscriber_count_request(text) is None, text
    assert bot.subscriber_count_request(
        "كم عدد أعضاء مجموعتي") == {"new": False}
    assert bot.subscriber_count_request(
        "كم انضم مشترك جديد اليوم") == {"new": True}


def test_named_channel_not_added_reaches_nothing(tmp_path,
                                                 monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    ctx = make_context()
    assert say(ctx, "كم عدد مشتركي قناة أخبار العالم")
    assert "مو مضافة عندك" in seen[-1][0]
    assert ctx.bot.member_calls == [] and ctx.bot.count_calls == []
    assert any("كهربيديا" in label for label in labels(seen[-1][1]))


def test_other_users_channel_and_forged_callback(tmp_path,
                                                 monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    ctx = make_context()
    # Another user naming Khaled's channel: not in their list.
    assert say(ctx, "كم عدد المشتركين من قناة كهربيديا", uid=OTHER)
    assert "ما عندك قناة" in seen[-1][0]
    assert ctx.bot.count_calls == []
    # Forged picker callback for someone else's channel id.
    asyncio.run(bot.show_subscriber_count(
        make_update(OTHER), ctx, "ch1", wants_new=True))
    assert "مو مضافة عندك" in seen[-1][0]
    assert ctx.bot.member_calls == [] and ctx.bot.count_calls == []


def test_not_admin_and_bot_not_admin_simple_reasons(tmp_path,
                                                    monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    ctx = make_context(FakeBot(status="member"))
    assert say(ctx, "كم عدد المشتركين في قناتي")
    assert "مو مشرف فيها الحين" in seen[-1][0]
    assert ctx.bot.count_calls == []

    ctx = make_context(FakeBot(
        member_error="Forbidden: bot was kicked from the channel"))
    assert say(ctx, "كم عدد المشتركين في قناتي")
    assert "البوت مو عضو أو مشرف" in seen[-1][0]
    assert "Forbidden" not in seen[-1][0]

    ctx = make_context(FakeBot(count_error="Chat not found"))
    assert say(ctx, "كم عدد المشتركين في قناتي")
    assert "ما لقيت ذي القناة" in seen[-1][0]


def test_several_channels_picker(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    fresh.put("channels", "ch2", {
        "id": "ch2", "chat_id": -1002, "title": "لافزو",
        "username": "@LearnWithLafzo", "chat_type": "channel",
        "added_by": UID})
    ctx = make_context()
    assert say(ctx, "كم عدد المشتركين الجدد؟")
    assert "أي قناة" in seen[-1][0]
    callbacks = [b.callback_data
                 for row in seen[-1][1].inline_keyboard for b in row]
    assert "subs_count:ch1:1" in callbacks
    assert "subs_count:ch2:1" in callbacks
    assert ctx.bot.count_calls == []
    # Naming one of them answers directly, no picker.
    assert say(ctx, "كم عدد مشتركي قناة لافزو")
    assert "لافزو" in seen[-1][0] and "5" in seen[-1][0]
