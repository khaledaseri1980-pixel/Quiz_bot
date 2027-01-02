"""Sim 2027-01-02 10:58 regression: ready replies gaps.

Missing famous phrases, doubled-letter greeting, group cooldown
shared across members (not per user), junk cooldown state, group
send failure, edited group message, forwarded greeting, greeting
during gift-code entry. No Gemini, no real publishing.
"""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import quick_replies
from test_quick_replies import make_context, make_update, run, setup_bot


def test_more_famous_phrases_and_doubled_letter():
    for text in ("وعليكم السلام ورحمة الله وبركاته", "صباح النور",
                 "مساء النور", "حياك الله", "أهلا بك",
                 "يعطيك العافية", "الله يعطيك العافية", "تسلم",
                 "ممنون", "بارك الله فيك", "كيداير", "لاباس",
                 "good night", "thx", "welcome",
                 "assalamu alaikum", "هلاا", "شكراا"):
        assert quick_replies.quick_reply(text), text
    # Whole-message rule and negation still hold.
    assert quick_replies.quick_reply("هلاا احذف المنشور") is None
    assert quick_replies.quick_reply("لا شكرا") is None


def test_group_cooldown_shared_across_members(tmp_path, monkeypatch):
    setup_bot(tmp_path, monkeypatch)
    monkeypatch.setattr(bot, "record_discussion_comment",
                        lambda msg: None)
    sent = 0
    for i in range(5):
        ctx = make_context()
        run(make_update("يا بوت السلام عليكم", uid=961000 + i,
                        chat_type="supergroup", chat_id=-21058), ctx)
        sent += len(ctx.bot.sent)
    assert sent == 1


def test_group_junk_state_and_send_failure(tmp_path, monkeypatch):
    setup_bot(tmp_path, monkeypatch)
    monkeypatch.setattr(bot, "record_discussion_comment",
                        lambda msg: None)
    ctx = make_context()
    ctx.user_data["_quick_reply_at"] = {-21059: ["junk"]}
    run(make_update("يا بوت هلا", chat_type="supergroup",
                    chat_id=-21059), ctx)
    assert len(ctx.bot.sent) == 1
    ctx2 = make_context()

    async def boom(chat_id, text, **kw):
        raise RuntimeError("bot was kicked")

    ctx2.bot.send_message = boom
    run(make_update("يا بوت السلام عليكم", chat_type="supergroup",
                    chat_id=-21060), ctx2)  # no crash


def test_edited_group_message_no_ready_reply(tmp_path, monkeypatch):
    setup_bot(tmp_path, monkeypatch)
    monkeypatch.setattr(bot, "record_discussion_comment",
                        lambda msg: None)
    greeted = []

    async def fake_group(bot_module, update, context):
        greeted.append(update.edited_message.text)

    monkeypatch.setattr(bot.jabal_actions, "on_group_message",
                        fake_group)
    ctx = make_context()
    upd = make_update("السلام عليكم", chat_type="supergroup",
                      chat_id=-21061)
    upd.edited_message = upd.message
    upd.message = None
    run(upd, ctx)
    assert ctx.bot.sent == []
    assert greeted == ["السلام عليكم"]  # protection scans


def test_forwarded_greeting_not_schedule_offer(tmp_path, monkeypatch):
    fresh, seen, calls = setup_bot(tmp_path, monkeypatch)
    ctx = make_context()
    upd = make_update("السلام عليكم")
    upd.message.forward_origin = SimpleNamespace(chat=None)
    run(upd, ctx)
    assert "وعليكم السلام" in ctx.bot.sent[-1][1]
    assert not any("أجدولها" in text for text in seen)


def test_greeting_during_gift_code_keeps_state(tmp_path, monkeypatch):
    setup_bot(tmp_path, monkeypatch)
    ctx = make_context(state="gift_redeem")
    run(make_update("هلا"), ctx)
    assert ctx.user_data.get("state") == "gift_redeem"
    assert "أهلًا وسهلًا" in ctx.bot.sent[-1][1]
