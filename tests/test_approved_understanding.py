"""Approved items 10-13: follow-ups, corrections, compound, unclear."""
import asyncio

import ai_assistant
import bot
import core
import smart_words

from test_ai_assistant import (UID, callbacks, make_context, make_posts,
                               make_update, setup_bot)


def gemini(tmp_path, monkeypatch, *replies):
    fresh, seen = setup_bot(tmp_path, monkeypatch, make_posts(3))
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    calls, queue = [], list(replies)

    def fake(text, *args, **kwargs):
        calls.append((text, kwargs.get("previous")))
        return queue.pop(0)

    monkeypatch.setattr(ai_assistant, "call_gemini", fake)
    return fresh, seen, calls


def say(ctx, text):
    asyncio.run(bot.ai_request_received(make_update(), ctx, text))


DELETE_2 = {"action": "delete_posts", "positions": [2]}


def test_negation_followed_by_a_command_is_understood(tmp_path,
                                                      monkeypatch):
    fresh, _, calls = gemini(tmp_path, monkeypatch, DELETE_2)
    ctx = make_context()
    say(ctx, "لا تحذف الأول، احذف الثاني")
    assert calls[0][0] == "لا تحذف الأول، احذف الثاني"
    assert ctx.user_data["ai_plan"]["post_ids"] == ["post_2"]
    assert len(fresh.list("posts")) == 3  # waits for confirmation


def test_plain_negation_still_runs_nothing_and_drops_the_plan(
        tmp_path, monkeypatch):
    _, _, calls = gemini(tmp_path, monkeypatch, DELETE_2)
    ctx = make_context()
    say(ctx, "احذف الثاني")
    say(ctx, "لا تحذف")
    assert len(calls) == 1 and "ai_plan" not in ctx.user_data


def test_corrections_examples():
    assert smart_words.corrected_command(
        "لا تنشر اليوم، انشره بكرة 8") == "انشره بكرة 8"
    assert smart_words.corrected_command("لا تنشر ولا تحذف") is None
    assert smart_words.is_negated_publish("لا تنشره")
    assert not smart_words.is_negated_publish("لا تنسى تنشر")


def test_answer_to_a_question_carries_the_earlier_turn(tmp_path,
                                                      monkeypatch):
    _, seen, calls = gemini(
        tmp_path, monkeypatch,
        {"action": "clarify", "message": "أي منشور؟",
         "options": ["الأول", "الثاني"]}, DELETE_2)
    ctx = make_context()
    say(ctx, "احذف المنشور")
    assert callbacks(seen[-1][1])[:2] == ["smart_clarify:0",
                                          "smart_clarify:1"]
    say(ctx, "الثاني")
    assert calls[1][1]["question"] == "أي منشور؟"


def test_correction_replaces_the_waiting_plan(tmp_path, monkeypatch):
    _, _, calls = gemini(
        tmp_path, monkeypatch, DELETE_2,
        {"action": "clarify", "message": "أي ساعة؟"})
    ctx = make_context()
    say(ctx, "احذف الثاني")
    say(ctx, "لا خليه بعد ساعة")
    assert calls[1][1]["request"] == "احذف الثاني"
    assert "ai_plan" not in ctx.user_data  # the old button is dead


def test_unrelated_request_gets_no_history(tmp_path, monkeypatch):
    _, _, calls = gemini(tmp_path, monkeypatch, DELETE_2, DELETE_2)
    ctx = make_context()
    say(ctx, "احذف الثاني")
    say(ctx, "احذف الثاني")
    assert calls[1][1] is None


def test_unclear_without_choices_still_offers_a_button(tmp_path,
                                                       monkeypatch):
    _, seen, _ = gemini(tmp_path, monkeypatch,
                        {"action": "clarify", "message": "وضّح أكثر."})
    say(make_context(), "شيل اللي قبل")
    assert "pending" in callbacks(seen[-1][1])


def test_compound_shows_numbered_steps_and_waits(tmp_path, monkeypatch):
    fresh, seen, _ = gemini(tmp_path, monkeypatch, {
        "action": "compound", "steps": [
            {"action": "reschedule_post", "position": 1,
             "shift_hours": -1},
            {"action": "delete_posts", "positions": [3]}]})
    ctx = make_context()
    say(ctx, "قدّم الأول ساعة واحذف الأخير")
    assert "1. " in seen[-1][0] and "2. " in seen[-1][0]
    assert ctx.user_data["ai_plan"]["action"] == "compound"
    assert len(fresh.list("posts")) == 3


def test_prompt_carries_the_earlier_turn():
    prompt = ai_assistant.build_prompt(
        "الثاني", [], "Asia/Riyadh", core.now_tz("Asia/Riyadh"),
        previous={"request": "احذف", "question": "أي منشور؟"})
    assert "<<<احذف>>>" in prompt and "<<<أي منشور؟>>>" in prompt
