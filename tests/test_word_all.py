"""Every button by words (Khaled 2027-01-01: «خلي كل شيء في البوت
يقدر يفهمه بالكلام»).

Coverage: re-extract every button construction in *.py and prove
each has a word route -- a literal label in word_all.STATIC, or a
dynamic item button pressed by its visible label in context
(word_all.DYNAMIC_TEMPLATES + render capture).
"""
import ast
import asyncio
import os
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

import word_all  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _const(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant)
                       else "{}" for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        a, b = _const(node.left), _const(node.right)
        if a is not None and b is not None:
            return a + b
    return None


def _labels(node):
    if isinstance(node, ast.Call):
        fname = (node.func.id if isinstance(node.func, ast.Name)
                 else getattr(node.func, "attr", ""))
        if fname in ("tr", "_t") and len(node.args) >= 3:
            return [v for v in (_const(a) for a in node.args[-2:])
                    if v]
        if fname == "strip_emojis" and node.args:
            return _labels(node.args[0])
    text = _const(node)
    if text:
        return [text]
    if isinstance(node, ast.IfExp):
        return _labels(node.body) + _labels(node.orelse)
    if isinstance(node, ast.BinOp):
        return _labels(node.left) + _labels(node.right)
    return []


def _constructions():
    for fn in sorted(os.listdir(ROOT)):
        if not fn.endswith(".py") or fn == "word_all.py":
            continue
        tree = ast.parse(open(os.path.join(ROOT, fn),
                              encoding="utf-8").read())
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            fname = (node.func.id if isinstance(node.func, ast.Name)
                     else getattr(node.func, "attr", ""))
            if fname not in ("InlineKeyboardButton",
                             "KeyboardButton", "_btn"):
                continue
            if fn == "jabal_actions.py" and node.lineno == 82:
                continue  # the _btn helper itself
            cb = url = None
            if fname == "_btn" and len(node.args) > 1:
                cb = _const(node.args[1])
            for kw in node.keywords:
                if kw.arg == "callback_data":
                    cb = _const(kw.value)
                if kw.arg == "url":
                    url = _const(kw.value)
            yield fn, node.lineno, _labels(node.args[0]), cb, url


def test_every_button_has_a_word_route():
    missing = []
    count = 0
    for fn, line, labels, cb, url in _constructions():
        count += 1
        if not labels:
            # Dynamic item label: pressed by its visible label.
            if ("", cb or "") not in word_all.DYNAMIC_TEMPLATES:
                missing.append((fn, line, labels, cb))
            continue
        for label in labels:
            label = label.strip()
            if cb and "{}" not in cb and "{}" not in label:
                if cb not in word_all.STATIC.get(label, ()):
                    missing.append((fn, line, label, cb))
            elif cb:
                if (label, cb) not in word_all.DYNAMIC_TEMPLATES:
                    missing.append((fn, line, label, cb))
            elif url and "{}" not in url and "{}" not in label:
                if ("url:" + url) not in word_all.STATIC.get(
                        label, ()):
                    missing.append((fn, line, label, url))
            elif (label, cb or "") not in \
                    word_all.DYNAMIC_TEMPLATES:
                missing.append((fn, line, label, cb))
    assert count >= 900, count
    assert not missing, missing[:20]


def test_global_names_arabic_english_dialect():
    assert word_all.match_global("لوحة اليوم") == \
        ("owner_group:today",)
    assert word_all.match_global("اضغط لوحة اليوم") == \
        ("owner_group:today",)
    assert word_all.match_global("الإعلانات") == ("features:ads",)
    assert word_all.match_global("backup") == ("wordcmd:backup",)
    assert word_all.match_global("رقم حسابي") == ("wordcmd:myid",)
    assert "addons" in word_all.match_global("شراء باقة")
    # Ambiguous context names never guess.
    assert len(word_all.match_global("الرجوع")) > 1
    assert len(word_all.match_global("إلغاء")) > 1


def test_requests_and_jokes_are_never_stolen():
    for text in (
            "انشر في قنواتي ذي الرسالة قال رسول الله",
            "يا جماعة اضغط الحماية هههه",
            "ودي أضغط زر الحظر على فلان",
            "اكتب منشور عن لوحة اليوم",
            "السلام عليكم ورحمة الله",
            ""):
        assert word_all.match_global(text) == (), text
        assert word_all.match_visible(text, [
            {"text": "الحماية", "callback_data": "jb:hub"}]) == []


def test_visible_dynamic_item_button():
    buttons = [
        {"text": "كهربيديا | موسوعة الكهرباء (@Kahrabidia)",
         "callback_data": "ch:42"},
        {"text": "✅ قفل الروابط", "callback_data": "jb:lock:1"},
        {"text": "قناة الشرح والتحديثات",
         "url": "https://t.me/AutomaticPostingGuide"},
    ]
    hit = word_all.match_visible(
        "كهربيديا موسوعة الكهرباء Kahrabidia", buttons)
    assert hit and hit[0]["callback_data"] == "ch:42"
    hit = word_all.match_visible("فعّل قفل الروابط", buttons)
    assert hit and hit[0]["callback_data"] == "jb:lock:1"
    hit = word_all.match_visible("قناة الشرح والتحديثات", buttons)
    assert hit and hit[0]["url"].endswith("AutomaticPostingGuide")


def _update(uid=7):
    return SimpleNamespace(
        update_id=1,
        effective_user=SimpleNamespace(id=uid),
        effective_chat=SimpleNamespace(id=uid),
        effective_message=SimpleNamespace(
            chat_id=uid, message_id=99, text="x"),
        callback_query=None, message=None)


def _context(buttons=None, age=0):
    data = {}
    if buttons is not None:
        data["_word_buttons"] = buttons
        data["_word_buttons_at"] = time.time() - age
    return SimpleNamespace(user_data=data, bot=AsyncMock())


def test_visible_press_dispatches_exact_callback():
    import bot
    update = _update()
    context = _context([{"text": "حذف المنشور",
                         "callback_data": "post_del:5"}])
    with patch.object(bot, "dispatch_word_callback",
                      new=AsyncMock()) as dispatch:
        assert asyncio.run(bot.try_word_all(
            update, context, "حذف المنشور", visible_only=True))
    dispatch.assert_awaited_once_with(update, context, "post_del:5")


def test_stale_keyboard_does_not_press():
    import bot
    update = _update()
    context = _context([{"text": "حذف المنشور",
                         "callback_data": "post_del:5"}], age=3600)
    with patch.object(bot, "dispatch_word_callback",
                      new=AsyncMock()) as dispatch:
        assert asyncio.run(bot.try_word_all(
            update, context, "حذف المنشور",
            visible_only=True)) is False
    dispatch.assert_not_awaited()


def test_global_press_and_payment_screen():
    import bot
    update, context = _update(), _context()
    with patch.object(bot, "dispatch_word_callback",
                      new=AsyncMock()) as dispatch:
        assert asyncio.run(bot.try_word_all(
            update, context, "شراء باقة"))
    # Opens the packs/invoice screen exactly like the button;
    # paying itself stays the Telegram invoice tap.
    dispatch.assert_awaited_once_with(update, context, "addons")


def test_owner_button_denied_for_non_owner():
    import bot
    update, context = _update(uid=7), _context()
    with patch.object(bot, "user_role", return_value=None), \
            patch.object(bot, "deny", new=AsyncMock()) as deny, \
            patch.object(bot, "track_and_notify",
                         new=AsyncMock()):
        assert asyncio.run(bot.try_word_all(
            update, context, "لوحة اليوم"))
    deny.assert_awaited_once()


def test_render_captures_visible_keyboard():
    import bot
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    update, context = _update(), _context()
    context.bot.send_message = AsyncMock(return_value=SimpleNamespace(
        chat_id=7, message_id=100))
    context.bot.delete_message = AsyncMock()
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("قناتي الخاصة",
                             callback_data="ch:9"),
        InlineKeyboardButton("رابط", url="https://example.com"),
    ]])
    with patch.object(bot, "user_language", return_value="ar"):
        asyncio.run(bot.render(update, context, "شاشة",
                               reply_markup=markup))
    assert context.user_data["_word_buttons"] == [
        {"text": "قناتي الخاصة", "callback_data": "ch:9",
         "url": None},
        {"text": "رابط", "callback_data": None,
         "url": "https://example.com"},
    ]
