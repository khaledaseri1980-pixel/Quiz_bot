"""Word navigation: type a screen name, open that screen.

Khaled 2027-01-01: «ابغى لما اقول لبوت زر يوجهني له مثلا قلت
المساعدة يوجهني للمساعدة او قلت الجدولة يوجهني لها أو قلت
قنواتي يطلع لي قنواتي».
"""
import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

import word_nav  # noqa: E402


def test_khaled_examples():
    assert word_nav.match("المساعدة") == ("help", [])
    assert word_nav.match("الجدولة") == ("schedule", [])
    assert word_nav.match("قنواتي") == ("channels", [])


def test_main_screens_arabic():
    cases = {
        "الحماية": "protection", "الإحصائيات": "stats",
        "الخطط": "plans", "الإعدادات": "settings",
        "السجل": "log", "القوالب": "templates",
        "المكتبة": "media", "مكتبة الوسائط": "media",
        "سوق الإعلانات": "ads_market",
        "لوحة المالك": "owner", "المجدولة": "pending",
        "دفعة وسائط": "batch", "الخصائص": "features",
        "اللغة": "language", "الشروط": "terms",
        "الخصوصية": "privacy", "رابط دعوتي": "invite",
        "سلة المحذوفات": "trash", "أدوات المطور": "devtools",
        "القائمة الرئيسية": "home", "الاشتراك": "plans",
    }
    for text, key in cases.items():
        assert word_nav.match(text)[0] == key, text


def test_dialect_and_directing_verbs():
    assert word_nav.match("افتح الحماية")[0] == "protection"
    assert word_nav.match("ودني للمساعدة")[0] == "help"
    assert word_nav.match("روح إلى الإحصائيات")[0] == "stats"
    assert word_nav.match("ابغى قنواتي")[0] == "channels"
    assert word_nav.match("ورني الخطط")[0] == "plans"
    assert word_nav.match("الاحصائيات")[0] == "stats"
    assert word_nav.match("المساعده")[0] == "help"


def test_english():
    assert word_nav.match("help")[0] == "help"
    assert word_nav.match("my channels")[0] == "channels"
    assert word_nav.match("open settings")[0] == "settings"
    assert word_nav.match("schedule")[0] == "schedule"
    assert word_nav.match("ad marketplace")[0] == "ads_market"


def test_ambiguous_offers_candidates():
    key, candidates = word_nav.match("الإعلانات")
    assert key is None
    assert candidates == ["ads", "ads_market"]


def test_requests_are_never_stolen():
    for text in (
            "انشر في قنواتي ذي الرسالة قال رسول الله",
            "جدول منشور بكرة 8 مساء",
            "اكتب منشور عن الحماية",
            "احذف آخر منشور من قناتي",
            "السلام عليكم",
            "سوّ مسابقة لمتابعيني",
            ""):
        assert word_nav.match(text) == (None, []), text


def _update(uid=7):
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=uid),
        callback_query=None, message=None)


def test_open_screen_permissions():
    import bot
    update, context = _update(), SimpleNamespace(user_data={})
    # Owner screen for a non-owner: denied, dashboard never opens.
    with patch.object(bot, "user_role", return_value=None), \
            patch.object(bot, "deny", new=AsyncMock()) as deny, \
            patch.object(bot, "show_owner_dashboard",
                         new=AsyncMock()) as dash:
        asyncio.run(bot.open_screen_by_word(update, context, "owner"))
    deny.assert_awaited_once()
    dash.assert_not_awaited()
    # Schedule without the schedule action: denied like the button.
    with patch.object(bot, "allowed", return_value=False), \
            patch.object(bot, "deny", new=AsyncMock()) as deny, \
            patch.object(bot, "start_schedule",
                         new=AsyncMock()) as sched:
        asyncio.run(bot.open_screen_by_word(
            update, context, "schedule"))
    deny.assert_awaited_once()
    sched.assert_not_awaited()
    # Help opens directly.
    with patch.object(bot, "show_help", new=AsyncMock()) as help_:
        asyncio.run(bot.open_screen_by_word(update, context, "help"))
    help_.assert_awaited_once()


def test_try_word_navigation_no_credit_path():
    import bot
    update, context = _update(), SimpleNamespace(user_data={})
    with patch.object(bot, "show_channels",
                      new=AsyncMock()) as channels, \
            patch.object(bot, "allowed", return_value=True):
        assert asyncio.run(bot.try_word_navigation(
            update, context, "قنواتي")) is True
    channels.assert_awaited_once()
    # A real request is not navigation.
    assert asyncio.run(bot.try_word_navigation(
        update, context, "انشر ذي الصورة بكرة")) is False
