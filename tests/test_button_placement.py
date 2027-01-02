"""Full button-placement audit.

Rule: every "/" command/screen contains only its own branches.
Cross-section buttons (for example subscription/help/settings inside
statistics) must not come back. Contextual plan-upgrade calls to
action on limit/forced-join screens are the only exception.
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("AUTOMATION_CONTACT_USERNAME", "@ownername")
import bot
import core
import store as store_module


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row
            if b.callback_data]


def assert_no_emoji(markup):
    assert all(core.strip_emojis(x) == x for x in labels(markup))


def test_stats_screen_has_no_other_section_buttons():
    menu = bot.stats_menu()
    assert labels(menu) == ["تحديث الإحصائيات", "أرقامي", "الرجوع"]
    assert callbacks(menu) == ["stats", "bd:numbers", "home"]
    for forbidden in ("الاشتراك", "المساعدة", "الإعدادات",
                      "سجل النشر", "القنوات", "المنشورات المجدولة"):
        assert forbidden not in labels(menu)
    assert labels(bot.localize_markup(menu, "en")) == [
        "Refresh statistics", "My numbers", "Back"]
    assert_no_emoji(menu)


def test_each_command_screen_only_own_branches(tmp_path, monkeypatch):
    monkeypatch.setattr(
        bot, "store", store_module.JsonStore(str(tmp_path / "d.json")))

    help_menu = bot.help_menu()
    assert callbacks(help_menu) == [
        "help_guide", "jb:index", "jb:support", "jb:security",
        "guide_search", "diagnose", "tour", "service_status",
        "bd:support", "home"]
    assert not {"settings", "language", "legal", "plans", "log",
                "stats"} & set(callbacks(help_menu))

    assert callbacks(bot.legal_menu()) == [
        "legal_terms", "legal_privacy", "home"]
    for current in ("terms", "privacy"):
        assert callbacks(bot.legal_detail_menu(current)) == ["home"]

    assert callbacks(bot.language_menu("ar")) == [
        "lang:ar", "lang:en", "home"]

    settings = bot.settings_menu(987654, bot.get_user_settings(987654))
    assert not {"help", "legal", "legal_terms", "legal_privacy",
                "log", "stats", "plans"} & set(callbacks(settings))
    # Settings split into doors; duplicates (help/invite) removed.
    assert callbacks(settings) == [
        "settings:sec:general", "settings:sec:publishing",
        "settings:sec:data", "home"]
    general = bot.settings_menu(
        987654, bot.get_user_settings(987654), "general")
    assert "language" in callbacks(general)
    assert "appearance" in callbacks(general)

    log = bot.log_markup("all", 2, 3)
    assert all(c.startswith("log") or c == "home"
               for c in callbacks(log))

    assert callbacks(bot.devtools_menu()) == [
        "dev:status", "dev:failures", "dev:commands", "dev:health",
        "dev:publish_due", "dev:test_alert",
        "owner_broadcast", "ownl:broadcasts:0", "home"]

    for menu in (help_menu, bot.legal_menu(), bot.language_menu("ar"),
                 settings, log, bot.devtools_menu()):
        assert_no_emoji(menu)


def test_forced_join_and_welcome_have_no_cross_buttons(
        tmp_path, monkeypatch):
    forced = bot.forced_join_markup(list(core.FORCED_JOIN_CHANNELS))
    # Join links + check + the paid-exemption call to action only.
    assert callbacks(forced) == ["join_check", "plans"]
    for forbidden in ("المساعدة", "الشروط والخصوصية", "تغيير اللغة",
                      "الإعدادات"):
        assert forbidden not in labels(forced)

    monkeypatch.setattr(
        bot, "store", store_module.JsonStore(str(tmp_path / "d.json")))
    captured = {}

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        captured["markup"] = reply_markup

    monkeypatch.setattr(bot, "render", fake_render)

    class User:
        id = 987655

    class Update:
        effective_user = User()
        callback_query = None

    class Context:
        user_data = {}

    asyncio.run(bot.show_welcome(Update(), Context()))
    assert callbacks(captured["markup"]) == ["welcome_start", "help_guide"]
    assert_no_emoji(captured["markup"])


def test_owner_dashboard_only_owner_export(tmp_path, monkeypatch):
    monkeypatch.setattr(
        bot, "store", store_module.JsonStore(str(tmp_path / "d.json")))
    owner_id = 424243
    monkeypatch.setattr(bot, "OWNER_IDS", {owner_id})
    captured = {}

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        captured["markup"] = reply_markup

    monkeypatch.setattr(bot, "render", fake_render)

    class User:
        id = owner_id

    class Update:
        effective_user = User()
        callback_query = object()

    class Context:
        user_data = {}

    asyncio.run(bot.show_owner_dashboard(Update(), Context()))
    assert callbacks(captured["markup"]) == [
        "owner_group:today", "owner_group:users",
        "owner_group:channels", "owner_group:money",
        "owner_group:system", "owner_adwd", "bd:owner",
        "owner_dash", "settings"]
    for forbidden in ("نسخة احتياطية الآن", "المسؤولون والرتب"):
        assert forbidden not in labels(captured["markup"])
    assert_no_emoji(captured["markup"])


def test_start_menu_stays_publishing_core_only():
    assert labels(bot.main_menu("owner")) == [
        "القنوات والمجموعات", "جدولة منشور", "دفعة صور/وسائط", "مكتبة الوسائط",
        "القوالب", "المجدولة", "الاشتراك", "للإعلانات",
        "اوصف للبوت ما تريد", "قناة الشرح والتحديثات"]
