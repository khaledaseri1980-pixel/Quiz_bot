import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core


def test_features_in_command_menu_ar_en():
    ar = {c.command: c.description for c in bot.bot_commands("ar")}
    en = {c.command: c.description for c in bot.bot_commands("en")}
    assert ar["features"] == "خصائص البوت مرتبة من الأقوى"
    assert en["features"] == "Bot features, strongest first"
    assert core.strip_emojis(ar["features"]) == ar["features"]


def test_features_ranked_numbered_with_examples():
    for text, example_word in ((bot.FEATURES_TEXT, "مثال:"),
                               (bot.FEATURES_TEXT_EN, "Example:")):
        numbers = [int(n) for n in
                   re.findall(r"(?m)^(\d+)\. ", text)]
        assert numbers == list(range(1, len(numbers) + 1))
        assert len(numbers) >= 12
        assert text.count(example_word) == len(numbers)
        # Telegram single-message limit.
        assert len(text) < 4096
        assert not any(ord(c) > 0x2500 for c in text)


def test_features_strongest_first_and_no_unbuilt_promises():
    ar = bot.FEATURES_TEXT
    assert ar.index("اطلب بالكلام") < ar.index("نشر واحد لعدة قنوات")
    assert ar.index("نشر واحد لعدة قنوات") < ar.index("إحصائيات")
    assert ar.index("إحصائيات") < ar.index("خطط وباقات")
    # Features still being built in parallel batches are not promised.
    for unbuilt in ("استطلاع رأي", "ثبّت آخر منشور",
                    "أوقف النشر أسبوع", "ملخص الرابط"):
        assert unbuilt not in ar
