import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard
            for b in row if b.callback_data]


def test_features_in_command_menu_ar_en():
    ar = {c.command: c.description for c in bot.bot_commands("ar")}
    en = {c.command: c.description for c in bot.bot_commands("en")}
    assert ar["features"] == "خصائص البوت مرتبة من الأقوى"
    assert en["features"] == "Bot features, strongest first"
    assert core.strip_emojis(ar["features"]) == ar["features"]


def test_features_categories_menu_ar_en():
    keys = [c[0] for c in bot.FEATURE_CATEGORIES]
    assert keys == ["word", "multi", "schedule", "content",
                    "stats", "ads", "plans", "safety", "protect"]
    ar_menu = bot.features_menu("ar")
    assert labels(ar_menu) == [
        "النشر بأمر كتابي", "الإدارة", "الأتمتة",
        "الكتابة والمحتوى", "الإحصائيات والتقارير", "الإعلانات",
        "الخطط والمكافآت", "الأمان والتحكم", "الحماية والإدارة",
        "قناة الشرح والتحديثات", "الرجوع"]
    assert callbacks(ar_menu) == \
        [f"features:{k}" for k in keys] + ["home"]
    en_menu = bot.features_menu("en")
    assert labels(en_menu)[0] == "Publishing by written command"
    assert labels(en_menu)[-1] == "Back"
    assert all(core.strip_emojis(x) == x
               for x in labels(ar_menu) + labels(en_menu))


def test_each_category_ranked_numbered_with_examples():
    for _key, _ar, _en, ar_body, en_body in bot.FEATURE_CATEGORIES:
        for body, example_word in ((ar_body, "مثال:"),
                                   (en_body, "Example:")):
            numbers = [int(n) for n in
                       re.findall(r"(?m)^(\d+)\. ", body)]
            assert numbers == list(range(1, len(numbers) + 1))
            assert len(numbers) >= 3
            assert body.count(example_word) == len(numbers)
            assert len(body) < 4096
            assert not any(ord(c) > 0x2500 for c in body)


def test_ads_category_strongest_first_no_duplicates():
    ads = next(c for c in bot.FEATURE_CATEGORIES if c[0] == "ads")
    assert ads[1] == "الإعلانات" and ads[2] == "Advertising"
    for phrase in ("سوق إعلانات مضمون", "تبادل إعلاني",
                   "سعر إعلان مقترح", "ملف تعريف للمعلنين",
                   "مسابقات وهدايا الجمهور"):
        assert phrase in ads[3]
        # moved, not copied: no other category repeats it
        assert sum(phrase in c[3] for c in bot.FEATURE_CATEGORIES) == 1
    assert "Guaranteed ad marketplace" in ads[4]
    # menu stays one button per row with back last
    menu = bot.features_menu("ar")
    assert all(len(row) == 1 for row in menu.inline_keyboard)
    assert labels(menu)[-1] == "الرجوع"
