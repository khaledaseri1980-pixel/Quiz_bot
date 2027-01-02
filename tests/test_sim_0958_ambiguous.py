"""Sim 2027-01-02 09:58: ambiguous-pronoun guard holes.

A polite long request, a duration digit, a common word, English
«delete it», a repeated pronoun after a clarify question, and a
weekday matching two posts all let the model guess a post.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ai_assistant  # noqa: E402
import understanding  # noqa: E402

TZ = "Asia/Riyadh"


def post(i, text, channel, when="2027-01-08T09:00:00+03:00"):
    return {"id": str(i), "channel_title": channel,
            "scheduled_at": when,
            "content": {"type": "text", "text": text}}


POSTS = [post(1, "وصفة كبسة اليوم", "مطبخ البيت"),
         post(2, "مباراة اليوم", "رياضة اليوم"),
         post(3, "خبر الهاتف الجديد", "تقنية"),
         post(4, "طقس اليوم", "الأخبار")]
DEL = {"action": "delete_posts", "positions": [1]}


def test_padded_and_english_pronouns_ask():
    for text in ("احذفه لو سمحت بسرعة قبل ما يشوفه أحد من المتابعين",
                 "أخّره ٣ ساعات", "(احذفه)", "احذفه اليوم",
                 "delete it please", "move it to tomorrow",
                 "post it now", "احذفهن"):
        assert understanding.ambiguous_target(text, POSTS), text


def test_identifying_words_still_pass():
    for text in ("احذف الأول", "أخر منشور القهوة ساعة",
                 "احذف الكل", "ودّ منشور رقم ٢ بعدين",
                 "اكتب منشورًا جديدًا عن الشاي وودّه بكرة",
                 "لا تحذفه"):
        posts = POSTS + [post(5, "فوائد القهوة", "صحة")]
        assert not understanding.ambiguous_target(text, posts), text


def test_weekday_matching_two_posts_asks():
    posts = [post(1, "خطبة الجمعة", "دين"),
             post(2, "مباراة الجمعة", "رياضة",
                  "2027-01-08T20:00:00+03:00"),
             post(3, "وصفة السبت", "مطبخ",
                  "2027-01-09T09:00:00+03:00")]
    assert understanding.ambiguous_target(
        "أجّل حق الجمعة ساعتين", posts)
    assert not understanding.ambiguous_target(
        "أجّل حق السبت ساعتين", posts)


def test_previous_must_name_a_post():
    out = ai_assistant._guarded_action(
        DEL, "احذفه", POSTS, TZ,
        previous={"request": "احذفه",
                  "question": "أي منشور تقصد؟"})
    assert out["action"] == "clarify"
    out = ai_assistant._guarded_action(
        DEL, "غيّره", POSTS, TZ,
        previous={"request": "وش عندي مجدول؟"})
    assert out["action"] == "clarify"
    out = ai_assistant._guarded_action(
        {"action": "reschedule_post", "position": 1,
         "shift_hours": 3}, "ودّه بعدين", POSTS, TZ,
        previous={"request": "أخر الأول"})
    assert out["action"] == "reschedule_post"


def test_select_posts_guess_and_many_options():
    out = ai_assistant._guarded_action(
        {"action": "select_posts", "operation": "delete",
         "filter": {"keyword": "كبسة"}}, "احذفه", POSTS, TZ)
    assert out["action"] == "clarify"
    posts = [post(i, f"منشور مختلف {i}", f"قناة {i}")
             for i in range(1, 10)]
    out = ai_assistant._guarded_action(DEL, "احذفه", posts, TZ)
    assert len(out["options"]) == 8
    assert "رقم" in out["message"]


def test_reply_schema_off_spellings(monkeypatch):
    for value in ("0", "false", "off", "no", "disabled"):
        monkeypatch.setenv("GEMINI_REPLY_SCHEMA", value)
        assert not ai_assistant.reply_schema_enabled()
    monkeypatch.delenv("GEMINI_REPLY_SCHEMA")
    assert ai_assistant.reply_schema_enabled()
