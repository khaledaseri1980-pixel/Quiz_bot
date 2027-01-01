"""«أمر كتابي» replaces «طلب بالكلام»/«طلب ذكي» (Khaled
2027-01-01: «أمر كتابي», «وفي القناة»).

Simulation: plans/features/terms and the guide source carry the new
name (singular and plural), the old name survives only as a spoken
alias so old buttons/words keep working, and callbacks are unchanged.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import word_all
import word_nav

OLD = ("طلب بالكلام", "طلبات بالكلام", "النشر بالكلام",
       "طلب ذكي", "طلبات ذكية", "Requests in words",
       "Publishing by words", "smart request", "word request")


def test_plans_features_terms_use_written_command_name():
    texts = [str(bot.PLAN_COPY), str(bot.PLAN_COPY_EN),
             str(bot.FEATURE_CATEGORIES), bot.TERMS_TEXT,
             bot.TERMS_TEXT_EN]
    for text in texts:
        for old in OLD:
            assert old not in text, old
    assert "10 أوامر كتابية بالشهر" in str(bot.PLAN_COPY)
    assert "200 أمر كتابي بالشهر" in str(bot.PLAN_COPY)
    assert "written commands/month" in str(bot.PLAN_COPY_EN)
    assert "النشر بأمر كتابي" in str(bot.FEATURE_CATEGORIES)
    assert "الأوامر الكتابية" in bot.TERMS_TEXT
    assert "Written commands" in bot.TERMS_TEXT_EN


def test_guide_source_uses_written_command_name():
    path = os.path.join(os.path.dirname(__file__), "..", "docs",
                        "guide-channel-posts.md")
    text = open(path, encoding="utf-8").read()
    for old in OLD:
        assert old not in text, old
    assert "النشر بأمر كتابي" in text
    assert "الأوامر الكتابية شهريًا" in text


def test_old_and_new_names_still_navigate():
    for name in ("أمر كتابي", "الأوامر الكتابية", "طلب بالكلام",
                 "الطلبات بالكلام", "طلب ذكي", "written commands",
                 "requests in words", "smart requests"):
        assert word_nav.match(name)[0] == "ai", name
    for name in ("النشر بأمر كتابي", "النشر بالكلام",
                 "Publishing by written command",
                 "Publishing by words"):
        assert word_all.match_global(name) == ("features:word",), name
