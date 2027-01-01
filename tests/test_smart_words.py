"""Smart-words: dialects, compound, memory, clarify, voice, undo."""
from datetime import datetime
from zoneinfo import ZoneInfo
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import ai_assistant
import smart_words

TZ = ZoneInfo("Asia/Riyadh")
NOW = datetime(2027, 1, 1, 10, 0, tzinfo=TZ)  # Friday


def test_natural_times():
    assert smart_words.natural_time(
        "جدولها بكرة بعد المغرب", NOW).strftime(
        "%Y-%m-%d %H:%M") == "2027-01-02 19:00"
    assert smart_words.natural_time(
        "آخر الأسبوع", NOW).weekday() == 3  # Thursday
    assert smart_words.natural_time(
        "قبل الجمعة", NOW).strftime("%H:%M") == "20:00"
    assert smart_words.natural_time("بعد العشاء", NOW).hour == 21
    assert smart_words.natural_time("انشر الحين", NOW) is None


def test_memory_references_own_only():
    titles = ["كهربيديا", "شرح البوت"]
    out = smart_words.resolve_references(
        "انشر في القناة الثانية نفس الوقت حق أمس",
        {"last_time": "20:00"}, titles)
    assert "شرح البوت" in out and "20:00" in out
    out = smart_words.resolve_references(
        "انشر في القناة الثالثة", {}, titles)
    assert "الثالثة" in out  # unresolvable: left for clarify


def test_shortcut_learn_and_apply():
    assert smart_words.shortcut_learn(
        "احفظ اختصار كهرب = كهربيديا") == ("كهرب", "كهربيديا")
    assert smart_words.shortcut_learn("انشر في كهرب") is None
    assert smart_words.apply_shortcuts(
        "انشر في كهرب بكرة", {"كهرب": "كهربيديا"}
    ) == "انشر في كهربيديا بكرة"


def test_undo_and_archive():
    assert smart_words.is_undo_request("تراجع")
    assert not smart_words.is_undo_request("تراجع عن الحذف بكرة")
    assert smart_words.archive_query(
        "ابحث في الأرشيف عن المكيف") == "المكيف"


def test_clarify_options_capped():
    assert smart_words.clean_options(["أ", "ب", "ج", "د", "ه"], []) \
        == ["أ", "ب", "ج", "د"]
    assert smart_words.clean_options(["واحد"], []) == []
    assert smart_words.clean_options("نص", []) == []


def test_prompt_has_dialects_compound_clarify():
    prompt = ai_assistant.build_prompt(
        "عايز أنشر دلوقتي", [], "Asia/Riyadh", NOW,
        channel_titles=["قناتي"])
    for word in ("عايز", "بدي", "بغيت", "ابغى", "compound",
                 '"options"', "بعد المغرب"):
        assert word in prompt


def test_clarify_plan_carries_options():
    plan = ai_assistant.validate_action(
        {"action": "clarify", "message": "أي قناة؟",
         "options": ["كهربيديا", "شرح البوت"]}, [], "Asia/Riyadh")
    assert plan["options"] == ["كهربيديا", "شرح البوت"]


def test_transcribe_voice_mocked(monkeypatch):
    monkeypatch.setattr(
        ai_assistant, "_gemini_json",
        lambda parts, opener=None: {"text": "جدولها بكرة 8 مساءً"})
    assert ai_assistant.transcribe_voice(
        ("audio/ogg", b"x")) == "جدولها بكرة 8 مساءً"


def test_suggestions_tied_to_plan():
    sugs = smart_words.suggestions({"action": "create_post"})
    assert sugs and all(label and req for label, req in sugs)
    assert smart_words.suggestions({"action": "clarify"}) == []


def test_numbers_negation_descriptive():
    assert smart_words.numbers_in_words(
        "جدولها الساعة ثمانية مساءً") == "جدولها الساعة 8 مساءً"
    assert smart_words.is_negated_publish("لا تنشر ذا الحين")
    assert not smart_words.is_negated_publish("انشر ذا الحين")
    titles = ["كهربيديا | موسوعة الكهرباء التفاعلية",
              "النشر التلقائي | شرح البوت"]
    assert smart_words.descriptive_match(
        "قناة الكهرباء", titles) == titles[0]
    assert smart_words.descriptive_match(
        "قناة الطبخ", titles) is None


def test_relative_time():
    when = smart_words.relative_time("جدولها بعد ساعتين", NOW)
    assert when.strftime("%H:%M") == "12:00"
    assert smart_words.relative_time(
        "بعد نص ساعة", NOW).strftime("%H:%M") == "10:30"
    assert smart_words.relative_time("انشر الحين", NOW) is None
