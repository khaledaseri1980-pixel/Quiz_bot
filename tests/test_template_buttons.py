"""Template variables by buttons, no braces for the user.

Khaled: «الكلام اللي بين قوسين غير مفهوم» then «لازم قوسين؟» — no.
Variables are inserted with buttons, shown as [العنوان], stored in
Arabic form, and old English spellings keep working.
"""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core
import store as store_module

UID = 950003
VARS = {"title": "كيف يعمل المحرك؟", "channel": "كهربيديا",
        "date": "2027-01-05", "n": 3, "total": 15}


def test_arabic_and_english_variables_both_render():
    arabic = "{العنوان}\nمنشور {الرقم} من {العدد} في {القناة}\nالتاريخ: {التاريخ}"
    english = "{title}\nمنشور {n} من {total} في {channel}\nالتاريخ: {date}"
    expected = "كيف يعمل المحرك؟\nمنشور 3 من 15 في كهربيديا\nالتاريخ: 2027-01-05"
    assert core.render_template(arabic, VARS) == expected
    assert core.render_template(english, VARS) == expected


def test_display_hides_braces():
    shown = bot.display_template(bot.TEMPLATE_EXAMPLE_BODY)
    assert "{" not in shown and "}" not in shown
    assert "[العنوان]" in shown and "[القناة]" in shown
    assert "[الرقم]" in shown and "[العدد]" in shown
    assert "[التاريخ]" in shown


def fake_update():
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=UID),
        effective_chat=SimpleNamespace(id=UID))


def test_builder_buttons_insert_and_save(tmp_path, monkeypatch):
    fresh = store_module.CachedStore(
        store_module.JsonStore(str(tmp_path / "data.json")))
    monkeypatch.setattr(bot, "store", fresh)
    monkeypatch.setattr(bot, "OWNER_IDS", {UID})
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append((text, reply_markup))

    monkeypatch.setattr(bot, "render", fake_render)
    context = SimpleNamespace(user_data={"template_name": "قالب اختبار"})
    update = fake_update()

    # Drive the builder through its screen function and part inserts
    # exactly as the callback handler does.
    asyncio.run(bot.show_template_builder(update, context))
    text, markup = seen[-1]
    labels = [b.text for row in markup.inline_keyboard for b in row]
    for name in ("العنوان", "القناة", "التاريخ", "الرقم", "العدد",
                 "حفظ القالب", "الرجوع"):
        assert name in labels, name
    assert "{" not in text

    parts = context.user_data["template_parts"]
    parts.append("{العنوان}")
    parts.append("\n")
    parts.append("منشور ")
    parts.append("{الرقم}")
    parts.append(" من ")
    parts.append("{العدد}")
    parts.append(" في ")
    parts.append("{القناة}")
    asyncio.run(bot.show_template_builder(update, context))
    text, _markup = seen[-1]
    assert "[العنوان]" in text and "{" not in text

    body = "".join(parts).strip()
    asyncio.run(bot.save_template(update, context, body))
    saved = [t for t in fresh.list("templates")
             if t.get("added_by") == UID]
    assert len(saved) == 1
    rendered = core.render_template(saved[0]["body"], VARS)
    assert rendered == "كيف يعمل المحرك؟\nمنشور 3 من 15 في كهربيديا"
