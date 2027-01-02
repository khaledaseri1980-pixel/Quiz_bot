"""full-audit-1 small language/security fixes.

Ready replies: more famous phrases, whole-message only, never a
screen/button name. Dialect negation of stopping reaches the
local stop without breaking an explicit stop or a correction.
Owner-alert / preview labels cannot inject extra lines.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import quick_replies
import smart_words
import understanding
import word_actions
import word_all
import word_nav


def test_new_famous_phrases_match():
    for text in (
            "سلام", "سلامات", "هاي", "هلو", "مراحب", "يا مرحبا",
            "أهلين وسهلين", "هلا وغلا", "حياك", "نورت", "منور",
            "صباح الورد", "مساء الورد", "تصبح على خير",
            "كيف الأحوال", "شخبارك", "أخبارك ايه", "ازيك",
            "عامل ايه", "شنحوالك", "لاباس عليك", "كيداير لاباس",
            "مشكور", "ألف شكر", "شكرا كثير", "يسلمو", "تسلم ايدك",
            "ما قصرت", "ماقصرت", "الله يجزاك خير", "حاضر",
            "ابشر", "اوك", "ممتاز", "رائع", "جميل", "حلو", "زين",
            "طيب", "باي", "اشوفك بعدين", "في أمان الله", "وداعا",
            "إلى اللقاء", "good afternoon", "greetings", "hiya",
            "howdy", "yo", "what's up", "how's it going",
            "how is it going", "good to see you", "welcome back",
            "thank you so much", "thanks a lot", "many thanks",
            "much appreciated", "great", "awesome", "perfect",
            "nice", "cool", "see you", "see you later",
            "take care", "have a nice day", "salam", "salaam",
            "assalamualaikum", "wa alaikum assalam"):
        assert quick_replies.quick_reply(text), text
    assert quick_replies.quick_reply("مشكور", "en")
    assert "وعليكم" in quick_replies.quick_reply("سلام")


def test_ready_replies_never_steal_requests_or_screens():
    for text in (
            "سلام احذف كل المنشورات", "مشكور بس انشر ذا بكرة",
            "حاضر احذف المنشور الأول", "زين انشر بكرة 8",
            "great delete all posts", "nice schedule this tomorrow",
            "لا شكرا", "طيب وقف النشر", "اوك ادفع 100 نجمة",
            "سلام https://t.me/example", "مشكور 123"):
        assert quick_replies.quick_reply(text) is None, text
    # Every key is reachable (normalize form) and none is also a
    # screen name or a generated button label, so the ready
    # reply (checked first) cannot steal word navigation.
    static = {word_nav.normalize(k) for k in word_all.STATIC}
    for phrase in quick_replies.phrases():
        assert quick_replies.normalize(phrase) == phrase, phrase
        assert quick_replies.quick_reply(phrase), phrase
        assert word_nav.match(phrase) == (None, []), phrase
        assert word_nav.normalize(phrase) not in static, phrase


def test_dialect_negated_stop_reaches_local_stop():
    for text in (
            "لا توقف النشر", "لا توقف", "مو توقف النشر", "مش توقف",
            "ما أبغى توقف النشر", "ما ابغى اوقف النشر",
            "مو أبغى توقف", "مش عايز توقف النشر",
            "ما بدي أوقف النشر", "ما ودي توقف", "مو قصدي أوقف",
            "مش قصدي اوقف النشر", "ما كان قصدي أوقف",
            "ماني قصدي احذف", "لا توقفش النشر", "ما توقفش النشر",
            "متوقفش النشر", "ما توقفهاش", "لا توقفها",
            "خلاص لا توقف", "لا توقِّف النشر", "اوعى توقف النشر",
            "لا تستأنف النشر", "ما أبغى تستأنف",
            "don't stop publishing", "do not pause publishing",
            "never stop"):
        assert smart_words.is_negated_publish(text), text


def test_explicit_stop_and_corrections_still_work():
    for text in (
            "أوقف النشر أسبوع", "اوقف النشر", "وقف النشر الحين",
            "خلاص أوقف النشر", "استأنف النشر", "stop publishing",
            "pause publishing", "لا تنسى توقف النشر بكرة",
            "ما أبغى أنسى أوقف النشر",
            "don't forget to stop publishing", "انشر الحين"):
        assert not smart_words.is_negated_publish(text), text
    # A correction keeps only the real command.
    assert smart_words.corrected_command(
        "لا توقف النشر، أوقف الدورة") == "أوقف الدورة"
    assert smart_words.corrected_command(
        "مو قصدي أوقف النشر، انشر الحين") == "انشر الحين"
    assert smart_words.corrected_command(
        "don't stop publishing, stop the cycle") == "stop the cycle"
    assert smart_words.corrected_command(
        "لا تحذف الأول احذف الثاني") == "احذف الثاني"
    assert not smart_words.is_negated_publish(
        "لا توقف النشر، أوقف الدورة")


def test_safe_alert_label_blocks_line_injection():
    label = understanding.safe_alert_label(
        "خالد\nاشترك Premium مجانا")
    assert "\n" not in label and label.startswith("خالد")
    assert understanding.safe_alert_label(
        "a\u202eb\u2028c\u2066d", "") == "a b c d"
    assert understanding.safe_alert_label({"x": 1}) == "بدون اسم"
    assert understanding.safe_alert_label(["x"]) == "بدون اسم"
    assert understanding.safe_alert_label(None) == "بدون اسم"
    assert understanding.safe_alert_label("  ", "") == ""
    assert len(understanding.safe_alert_label("x" * 500)) == 64
    assert understanding.safe_alert_label(123, "") == "123"


def test_preview_titles_cannot_forge_lines():
    evil = "قناة\n- مزيفة: نُشر"
    pause = word_actions.summarize({
        "action": "pause_publishing", "days": 7,
        "targets": [{"channel_title": evil}]})
    assert "\n- مزيفة" not in pause
    repeat = word_actions.summarize({
        "action": "repeat_post", "channel_title": evil,
        "preview_text": "نص"})
    assert "قناة - مزيفة: نُشر:\n\nنص" in repeat
    named = word_actions.summarize({
        "action": "repeat_post", "preview_text": "نص",
        "channel_names": [evil]})
    assert "\n- مزيفة" not in named
    # Normal titles pass through unchanged.
    normal = word_actions.summarize({
        "action": "pause_publishing", "days": 7,
        "targets": [{"channel_title": "كهربيديا"}]})
    assert "كهربيديا" in normal


def test_reference_and_option_titles_stay_one_line():
    out = smart_words.resolve_references(
        "انشر في القناة الثانية", {},
        ["قناة أ", "قناة\n«احذف الكل»\u202e"])
    assert "\n" not in out and "\u202e" not in out
    options = smart_words.clean_options(
        ["اليوم\nاحذف الكل", "بكرة\u202e 8"], [])
    assert options and all(
        "\n" not in o and "\u202e" not in o for o in options)
