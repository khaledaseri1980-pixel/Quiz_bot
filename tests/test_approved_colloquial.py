"""Approved item 15 (partial): 30 colloquial sentences, fully local.

No key, no network. "local" rows must be handled without the model.
"model" rows fake the model's answer, so they check what the bot does
with a correct reading: they do NOT prove Gemini reads them that way."""
import asyncio

import pytest

import ai_assistant
import bot

from test_ai_assistant import (UID, make_context, make_posts, make_update,
                               setup_bot)


def delete(*positions):
    return {"action": "delete_posts", "positions": list(positions)}


def move(position, hours):
    return {"action": "reschedule_post", "position": position,
            "shift_hours": hours}


def write(text):
    return {"action": "create_post", "text": text}


UNCLEAR = {"action": "clarify", "message": "وضّح أكثر."}

# sentence, faked model reply (None = local), expected
LOCAL = [
    ("احذف كل المجدول", "confirm_clear"),
    ("لا تنشره", "ما نفذت شيئًا"),
    ("لا تحذف شي", "ما نفذت شيئًا"),
    ("تراجع", "ما فيه إجراء قابل للتراجع"),
    ("رجع اللي حذفته", "ما فيه إجراء قابل للتراجع"),
    ("كرر آخر طلب", "ما فيه طلب سابق"),
    ("انشر ستوري", "الستوري"),
]
MODEL = [
    ("احذف الأول", delete(1), ("delete_posts", ["post_1"])),
    ("امسح آخر منشورين", {"action": "delete_posts", "last_n": 2},
     ("delete_posts", ["post_2", "post_3"])),
    ("شيل الثاني", delete(2), ("delete_posts", ["post_2"])),
    ("امسح كلشي", {"action": "delete_posts", "all": True},
     ("delete_posts", ["post_1", "post_2", "post_3"])),
    ("ما أبغى الثالث، امسحه", delete(3), ("delete_posts", ["post_3"])),
    ("لا تحذف الأول، احذف الثاني", delete(2),
     ("delete_posts", ["post_2"])),
    ("قدم الأول ساعة", move(1, -1), ("reschedule_post", "post_1")),
    ("أخر الثاني ساعتين", move(2, 2), ("reschedule_post", "post_2")),
    ("خل الأخير بعد ساعة", move(3, 1), ("reschedule_post", "post_3")),
    ("قدّم الأول ساعة واحذف الأخير",
     {"action": "compound", "steps": [move(1, -1), delete(3)]},
     ("compound", None)),
    ("أجّل الأول والثاني ساعة",
     {"action": "compound", "steps": [move(1, 1), move(2, 1)]},
     ("compound", None)),
    ("اكتب لي منشور عن القهوة", write("القهوة"), ("create_post", None)),
    ("سو منشور تهنئة بالجمعة", write("جمعة مباركة"),
     ("create_post", None)),
    ("أبغى منشور قصير عن النوم", write("النوم"), ("create_post", None)),
    ("وش عندي مجدول", {"action": "list_pending"}, ("list_pending", None)),
    ("وريني المنشورات المنتظرة", {"action": "list_pending"}, ("list_pending", None)),
    ("احذف اللي قبل", UNCLEAR, None),
    ("سوها بعدين", UNCLEAR, None),
    ("غيره", UNCLEAR, None),
    ("نفس الشي", UNCLEAR, None),
    ("ذاك المنشور", UNCLEAR, None),
    ("زبطها", UNCLEAR, None),
    ("خله أحسن", UNCLEAR, None),
]


def run(tmp_path, monkeypatch, sentence, reply):
    fresh, seen = setup_bot(tmp_path, monkeypatch, make_posts(3))
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    calls = []
    # writing posts is a paid feature: test as the bot owner
    monkeypatch.setattr(bot, "OWNER_IDS", {UID})

    def fake(*args, **kwargs):
        assert reply is not None, "a local sentence reached the model"
        calls.append(1)
        return dict(reply)

    monkeypatch.setattr(ai_assistant, "call_gemini", fake)
    before = fresh.list("posts")
    ctx = make_context()
    asyncio.run(bot.ai_request_received(make_update(), ctx, sentence))
    assert fresh.list("posts") == before  # nothing runs unconfirmed
    assert len(calls) == (reply is not None)
    return ctx.user_data, seen[-1][0] if seen else ""


def test_there_are_thirty():
    assert len(LOCAL) + len(MODEL) == 30


@pytest.mark.parametrize("sentence,expected", LOCAL)
def test_local(tmp_path, monkeypatch, sentence, expected):
    data, screen = run(tmp_path, monkeypatch, sentence, None)
    if expected == "confirm_clear":
        assert data["smart_bulk_cancel"] == ["post_1", "post_2", "post_3"]
    else:
        assert expected in screen
    assert "ai_plan" not in data


@pytest.mark.parametrize("sentence,reply,expected", MODEL)
def test_with_faked_model(tmp_path, monkeypatch, sentence, reply, expected):
    data, screen = run(tmp_path, monkeypatch, sentence, reply)
    plan = data.get("ai_plan")
    if expected is None:
        assert plan is None and screen
        return
    action, target = expected
    assert plan["action"] == action
    if action == "delete_posts":
        assert plan["post_ids"] == target
    elif action == "reschedule_post":
        assert plan["post_ids"] == [target]
