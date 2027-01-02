import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core
from telegram.ext import CommandHandler


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row
            if b.callback_data]


EXPECTED = ["start", "features", "language", "plans", "help",
            "settings", "protection", "stats", "log", "terms",
            "privacy", "myid"]


def test_command_menu_entries_ar_en_no_emoji():
    for lang in ("ar", "en"):
        commands = bot.bot_commands(lang)
        assert [c.command for c in commands] == EXPECTED
        assert all(c.description for c in commands)
        assert all(core.strip_emojis(c.description) == c.description
                   for c in commands)
    ar = {c.command: c.description for c in bot.bot_commands("ar")}
    assert ar["terms"] == "الشروط والأحكام"
    assert ar["privacy"] == "سياسة الخصوصية"
    assert ar["settings"] == "الإعدادات"
    assert ar["help"] == "المساعدة وشرح الاستخدام"
    assert ar["language"] == "تغيير اللغة"
    assert ar["log"] == "سجل النشر"
    assert ar["stats"] == "الإحصائيات"
    en = {c.command: c.description for c in bot.bot_commands("en")}
    assert en["terms"] == "Terms and Conditions"
    assert en["privacy"] == "Privacy Policy"
    assert en["log"] == "Publishing log"
    assert en["stats"] == "Statistics"


def test_setup_bot_commands_calls_set_my_commands():
    calls = []

    class FakeBot:
        async def set_my_commands(self, commands, language_code=None):
            calls.append((language_code,
                          [c.command for c in commands],
                          [c.description for c in commands]))

    asyncio.run(bot.setup_bot_commands(FakeBot()))
    # Default (Arabic) + per-language Arabic and English menus.
    assert [c[0] for c in calls] == [None, "ar", "en"]
    assert all(c[1] == EXPECTED for c in calls)
    assert calls[0][2] == calls[1][2]
    assert calls[2][2][2] == "Change language"
    assert calls[2][2][3] == "Subscription and plans"


def test_every_menu_command_has_own_handler():
    handlers = []

    class FakeApp:
        def add_handler(self, handler):
            handlers.append(handler)

        def add_error_handler(self, handler):
            handlers.append(handler)

    bot.register_handlers(FakeApp())
    registered = set()
    for handler in handlers:
        if isinstance(handler, CommandHandler):
            registered.update(handler.commands)
    for command in EXPECTED:
        assert command in registered
    # Older commands keep working too (regression).
    assert {"backup", "restore"} <= registered


def test_terms_privacy_have_no_cross_buttons():
    for current in ("terms", "privacy"):
        menu = bot.legal_detail_menu(current)
        assert labels(menu) == ["الرجوع"]
        assert callbacks(menu) == ["home"]
    assert callbacks(bot.legal_menu()) == [
        "legal_terms", "legal_privacy", "home"]


def test_help_settings_language_have_only_own_branches():
    help_callbacks = callbacks(bot.help_menu())
    assert "help_guide" in help_callbacks
    assert not {"settings", "language", "legal", "plans", "log",
                "stats"} & set(help_callbacks)
    settings = bot.settings_menu(1, dict(bot.DEFAULT_USER_SETTINGS))
    assert callbacks(settings) == [
        "settings:sec:general", "settings:sec:publishing",
        "settings:sec:data", "home"]
    general = bot.settings_menu(
        1, dict(bot.DEFAULT_USER_SETTINGS), "general")
    publishing = bot.settings_menu(
        1, dict(bot.DEFAULT_USER_SETTINGS), "publishing")
    assert "language" in callbacks(general)
    assert "settings:timezone" in callbacks(general)
    assert "settings:notifications" in callbacks(publishing)
    assert not {"legal", "help", "log", "stats", "plans"} & \
        set(callbacks(settings))
    language = bot.language_menu("ar")
    assert callbacks(language) == ["lang:ar", "lang:en", "home"]


def test_log_stats_have_only_own_branches():
    stats = bot.stats_menu()
    assert labels(stats) == ["تحديث الإحصائيات", "أرقامي", "الرجوع"]
    assert callbacks(stats) == ["stats", "bd:numbers", "home"]
    assert not {"log", "pending", "channels", "plans", "settings",
                "help"} & set(callbacks(stats))
    log = bot.log_markup("all", 1, 3)
    for target in ("log_filter:all", "log_filter:published",
                   "log_filter:failed", "log_channels", "log_reset",
                   "log_page:2", "home"):
        assert target in callbacks(log)
    assert not {"stats", "pending", "plans", "settings", "help"} & \
        set(callbacks(log))
    assert all(core.strip_emojis(x) == x
               for x in labels(stats) + labels(log))

def test_backup_moved_into_settings(tmp_path, monkeypatch):
    import store as store_module
    fresh = store_module.JsonStore(str(tmp_path / "data.json"))
    monkeypatch.setattr(bot, "store", fresh)
    # Not on the /start main menu anymore, even for the owner.
    assert "نسخة احتياطية" not in labels(bot.main_menu("owner"))
    assert "backup" not in callbacks(bot.main_menu("owner"))
    # Inside Settings for owner/admin, hidden for regular users.
    owner_id = next(iter(bot.OWNER_IDS), 424242)
    monkeypatch.setattr(bot, "OWNER_IDS", {owner_id})
    owner_settings = bot.settings_menu(
        owner_id, bot.get_user_settings(owner_id), "data")
    assert "نسخة احتياطية" in labels(owner_settings)
    assert "settings:backup" in callbacks(owner_settings)
    regular = bot.settings_menu(
        987654, bot.get_user_settings(987654), "data")
    assert "settings:backup" not in callbacks(regular)
    menu = bot.backup_settings_menu()
    assert callbacks(menu) == ["settings:backup_download",
                               "settings:backup_restore", "settings"]
    assert all(core.strip_emojis(x) == x for x in labels(menu))


def test_devtools_hidden_owner_only_command():
    # Separate hidden command: not in Telegram command menu,
    # not a button in the /start main menu.
    assert "devtools" not in [c.command for c in bot.bot_commands("ar")]
    assert "devtools" not in [c.command for c in bot.bot_commands("en")]
    assert "أدوات المطور" not in labels(bot.main_menu("owner"))
    handlers = []

    class FakeApp:
        def add_handler(self, handler):
            handlers.append(handler)

        def add_error_handler(self, handler):
            handlers.append(handler)

    bot.register_handlers(FakeApp())
    registered = set()
    for handler in handlers:
        if isinstance(handler, CommandHandler):
            registered.update(handler.commands)
    assert "devtools" in registered
    menu = bot.devtools_menu()
    assert callbacks(menu) == [
        "dev:status", "dev:failures", "dev:commands", "dev:health",
        "dev:publish_due", "dev:test_alert",
        "owner_broadcast", "ownl:broadcasts:0", "home"]
    assert all(core.strip_emojis(x) == x for x in labels(menu))
    assert "أدوات المطور" in bot.dev_status_text()
    assert "/devtools" in bot.dev_status_text()


def test_start_menu_core_only_moved_sections(tmp_path, monkeypatch):
    import store as store_module
    monkeypatch.setattr(bot, "store",
                        store_module.JsonStore(str(tmp_path / "d.json")))
    core_labels = ["القنوات والمجموعات", "جدولة منشور", "دفعة صور/وسائط",
                   "مكتبة الوسائط", "القوالب", "المجدولة",
                   "الاشتراك", "للإعلانات",
        "اوصف للبوت ما تريد", "قناة الشرح والتحديثات"]
    for role in (None, "owner", "admin", "editor", "viewer"):
        assert labels(bot.main_menu(role)) == core_labels
    moved = {"المساعدة", "الشروط والخصوصية", "الإعدادات",
             "تغيير اللغة", "سجل النشر", "الإحصائيات",
             "لوحة المالك", "المسؤولون والرتب", "نسخة احتياطية"}
    assert not moved & set(labels(bot.main_menu("owner")))
    # Moved sections remain reachable from their own commands.
    commands = [c.command for c in bot.bot_commands("ar")]
    for command in ("help", "terms", "privacy", "settings",
                    "language", "log", "stats"):
        assert command in commands
    owner_id = next(iter(bot.OWNER_IDS), 424242)
    monkeypatch.setattr(bot, "OWNER_IDS", {owner_id})
    settings = labels(bot.settings_menu(
        owner_id, bot.get_user_settings(owner_id), "general")) + \
        labels(bot.settings_menu(
            owner_id, bot.get_user_settings(owner_id), "admin"))
    for label in ("اللغة", "لوحة المالك", "المسؤولون والرتب"):
        assert label in settings
    for label in ("المساعدة", "الشروط والخصوصية", "سجل النشر",
                  "الإحصائيات"):
        assert label not in settings
    assert all(core.strip_emojis(x) == x for x in core_labels)
