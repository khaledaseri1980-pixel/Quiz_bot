"""Approved batch: dictionary, richer context, retry, new buttons."""
import asyncio
import json

import ai_assistant
import bot
import core
import glossary
import pending_state
import understanding

from test_ai_assistant import (UID, callbacks, make_context, make_posts,
                               make_update, setup_bot)
from test_approved_pending_restart import tap

TZ = "Asia/Riyadh"


def reply(*objects):
    queue, sent = list(objects), []

    def opener(req, timeout=0):
        sent.append(json.loads(req.data))

        class R:
            def __enter__(s):
                return s

            def __exit__(s, *a):
                return False

            def read(s):
                item = queue.pop(0)
                return json.dumps({"candidates": [{"content": {"parts": [
                    {"text": json.dumps(item)}]}}]}).encode()
        return R()
    return opener, sent


def posts3():
    posts = make_posts(3)
    posts[0]["content"] = {"type": "text", "text": "فوائد القهوة"}
    posts[0]["caption"] = ""
    return posts


def ask(monkeypatch, text, *objects):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    opener, sent = reply(*objects)
    out = ai_assistant.call_gemini(text, posts3(), TZ, opener=opener)
    return out, sent


def test_prompt_has_post_text_weekday_and_hints(monkeypatch):
    prompt = ai_assistant.build_prompt(
        "شيل منشور القهوة بكرة العصر", posts3(), TZ, core.now_tz(TZ))
    assert "فوائد القهوة" in prompt and "/ال" in prompt
    assert "= delete" in prompt and "العصر = 16:00" in prompt


def test_dictionary_covers_dialects_and_english():
    for sentence, meaning in [
            ("امسحلي هذا", "delete"), ("عايز انشر دلوقتي", "now"),
            ("شو عندي", "what"), ("دز المنشور هسه", "publish now"),
            ("صيفط دابا", "publish now"), ("أشتي أشوف", "want"),
            ("push it back tomorrow", "move later"),
            ("ولا أقول لك خله", "correction")]:
        assert meaning in glossary.hints(sentence), sentence
    assert glossary.hints("xyz") == ""


def test_reply_shape_on_by_default_opt_out(monkeypatch):
    # Khaled 2027-01-02 «سويهم كلهم»: template on, =0 switches off
    monkeypatch.setenv("GEMINI_REPLY_SCHEMA", "0")
    _, sent = ask(monkeypatch, "وش عندي", {"action": "list_pending"})
    assert "responseJsonSchema" not in sent[0]["generationConfig"]
    monkeypatch.delenv("GEMINI_REPLY_SCHEMA", raising=False)
    out, sent = ask(monkeypatch, "وش عندي", {"action": "list_pending"})
    schema = sent[0]["generationConfig"]["responseJsonSchema"]
    assert "select_posts" in schema["properties"]["action"]["enum"]
    assert out["action"] == "list_pending"


def test_impossible_position_gets_one_second_look(monkeypatch):
    out, sent = ask(monkeypatch, "احذف العاشر",
                    {"action": "delete_posts", "positions": [10]},
                    {"action": "clarify", "message": "ما عندك عاشر"})
    assert len(sent) == 2 and out["action"] == "clarify"
    out, sent = ask(monkeypatch, "احذف الأول",
                    {"action": "delete_posts", "positions": [1]})
    assert len(sent) == 1


def test_selection_by_condition(monkeypatch):
    out, _ = ask(monkeypatch, "احذف النصوص", {
        "action": "select_posts", "operation": "delete",
        "filter": {"type": "text"}})
    assert out == {"action": "delete_posts", "positions": [1]}
    for bad in ({}, {"colour": "red"}, {"keyword": ""},
                {"keyword": "غير موجود"}):
        out = understanding.expand_selection(
            {"action": "select_posts", "operation": "delete",
             "filter": bad}, posts3(), TZ)
        assert out["action"] == "clarify", bad


def test_shift_many_moves_only_the_chosen():
    posts = posts3()
    plan = ai_assistant.validate_action(
        {"action": "reschedule_batch", "positions": [2, 3],
         "shift_hours": 1}, posts, TZ)
    assert plan["post_ids"] == ["post_2", "post_3"]
    assert plan["new_times"][0] > posts[1]["scheduled_at"]
    assert "post_2" not in ai_assistant.summarize(plan, posts, TZ, "ar")[:5]


def test_nickname_only_replaces_after_the_word_channel():
    aliases, titles = {"العروض": "c1"}, {"c1": "متجر سعد"}
    assert understanding.apply_aliases(
        "انشر العروض بقناة العروض", aliases, titles) \
        == "انشر العروض بقناة متجر سعد"
    assert understanding.parse_alias("سم قناة متجر سعد باختصار العروض") \
        == ("متجر سعد", "العروض")


def start(tmp_path, monkeypatch, *replies):
    fresh, seen = setup_bot(tmp_path, monkeypatch, make_posts(3))
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    queue = list(replies)
    monkeypatch.setattr(ai_assistant, "call_gemini",
                        lambda *a, **k: queue.pop(0))
    pending_state._seen.clear()

    async def allow(*a, **k):
        return True

    async def nothing(*a, **k):
        pass

    monkeypatch.setattr(bot, "ensure_access", allow)
    monkeypatch.setattr(bot, "anti_spam_ok", allow)
    monkeypatch.setattr(bot, "show_pending", nothing)
    return fresh, seen, make_context()


def say(ctx, text):
    asyncio.run(bot.ai_request_received(make_update(), ctx, text))


def test_wrong_button_then_learning_with_permission(tmp_path, monkeypatch):
    delete = {"action": "delete_posts", "positions": [2]}
    fresh, seen, ctx = start(tmp_path, monkeypatch, dict(delete),
                             dict(delete))
    say(ctx, "طيّر الثاني")
    assert "ai_misread" in callbacks(seen[-1][1])
    assert "باختصار: تحذف" in seen[-1][0]
    tap(make_update(), ctx, "ai_misread")
    assert "ai_plan" not in ctx.user_data
    assert fresh.list("ai_misses")[0]["text"] == "طيّر الثاني"
    say(ctx, "احذف الثاني")

    async def send(*a, **k):
        seen.append((a[1], k.get("reply_markup")))

    ctx.bot = type("B", (), {"send_message": staticmethod(send)})()
    tap(make_update(), ctx, "ai_confirm")
    assert not (fresh.get("users", str(UID)) or {}).get("ai_shortcuts")
    tap(make_update(), ctx, "ai_learn_yes")
    assert fresh.get("users", str(UID))["ai_shortcuts"] \
        == {"طيّر الثاني": "احذف الثاني"}


def test_missed_sentences_are_owner_only(tmp_path, monkeypatch):
    _, seen, ctx = start(tmp_path, monkeypatch,
                         {"action": "clarify", "message": "?"})
    bot.ai_record_miss(5, "جملة سرية")
    say(ctx, "جمل ما فهمتها")
    assert "جملة سرية" not in seen[-1][0]
    monkeypatch.setattr(bot, "OWNER_IDS", {UID})
    say(ctx, "جمل ما فهمتها")
    assert "جملة سرية" in seen[-1][0]
