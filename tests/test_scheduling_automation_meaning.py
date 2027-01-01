"""Scheduling/automation meaning for new users: welcome, help, search."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot


def test_help_guide_explains_both_terms_with_examples():
    ar = bot.HELP_GUIDE_TEXT
    assert "الجدولة: تجهّز المنشور الآن" in ar
    assert "دون حضورك" in ar and "غدًا 8 مساءً" in ar
    assert "الأتمتة: أعمال متكررة تتم وحدها" in ar
    assert "صورة كل يوم" in ar
    en = bot.HELP_GUIDE_TEXT_EN
    assert "Scheduling: prepare a post now" in en
    assert "Automation: repeated work" in en
    # Photo caption limit in Telegram.
    assert len(ar) <= 1024 and len(en) <= 1024


def test_guide_search_topic_explains_both_terms():
    title, body = bot.GUIDE_TOPICS[0]
    assert title == "معنى الجدولة والأتمتة"
    assert "الجدولة:" in body and "الأتمتة:" in body
    assert "مثال:" in body


def test_welcome_source_carries_short_definitions():
    src = open(os.path.join(os.path.dirname(__file__), "..", "bot.py"),
               encoding="utf-8").read()
    assert "الجدولة: تجهّز المنشور الآن، ويُنشر في الوقت الذي" in src
    assert "Scheduling: prepare a post now" in src
