"""Bad/missing contact config must never block /start or other screens.

Regression for the screenshot where the contact-configuration message
appeared instead of the main menu: the message belongs only to the
explicit Contact (Help) and Ads screens, and an older queued Contact/Ads
tap must not overwrite a newer /start when updates run concurrently.
"""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import store as store_module

CONTACT_ENV = ("AUTOMATION_CONTACT_URL", "AUTOMATION_CONTACT_USERNAME",
               "AUTOMATION_ADS_URL", "AUTOMATION_ADS_USERNAME")
ERROR_TEXT = "رابط التواصل غير مضبوط"
UID = 920001


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row
            if b.callback_data]


def set_contact_env(monkeypatch, value):
    for name in CONTACT_ENV:
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


def make_update(update_id, query=None):
    return SimpleNamespace(
        update_id=update_id,
        callback_query=query,
        effective_user=SimpleNamespace(
            id=UID, username="owner", first_name="Owner",
            language_code="ar"),
        effective_chat=SimpleNamespace(id=99),
        effective_message=SimpleNamespace(message_id=50, chat_id=99))


def make_context():
    def discard_task(coro):
        coro.close()
    return SimpleNamespace(
        user_data={},
        application=SimpleNamespace(create_task=discard_task))


def capture_render(monkeypatch):
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append((text, reply_markup))
    monkeypatch.setattr(bot, "render", fake_render)
    return seen


def fresh_owner_store(tmp_path, monkeypatch):
    fresh = store_module.JsonStore(str(tmp_path / "data.json"))
    monkeypatch.setattr(bot, "store", fresh)
    monkeypatch.setattr(bot, "OWNER_IDS", {UID})
    fresh.put("users", str(UID), {
        "id": str(UID), "user_id": UID, "welcomed": True,
        "language": "ar",
        "settings": dict(bot.DEFAULT_USER_SETTINGS)})
    return fresh


def test_invalid_or_missing_contact_never_blocks_menus(monkeypatch):
    for value in (None, "", "123456789", "+966500000000", "@ab",
                  "owner name", "https://t.me/123456789"):
        set_contact_env(monkeypatch, value)
        assert bot.contact_url() == ""
        assert bot.ads_url() == ""
        main = bot.main_menu("owner")
        assert labels(main) == [
            "القنوات والمجموعات", "جدولة منشور", "دفعة صور/وسائط",
            "مكتبة الوسائط", "القوالب", "المجدولة",
            "الاشتراك", "للإعلانات",
        "اوصف للبوت ما تريد", "قناة الشرح والتحديثات"]
        # Ads stays a normal button; only tapping it explains the link.
        assert "ads" in callbacks(main)
        help_menu = bot.help_menu()
        assert "شرح الاستخدام" in labels(help_menu)
        assert "تواصل معنا" in labels(help_menu)
        assert "contact" in callbacks(help_menu)


def test_start_and_other_screens_ignore_bad_contact(
        tmp_path, monkeypatch):
    fresh_owner_store(tmp_path, monkeypatch)
    set_contact_env(monkeypatch, "123456789")
    seen = capture_render(monkeypatch)
    ctx = make_context()

    asyncio.run(bot.cmd_start(make_update(100), ctx))
    assert "بوت أتمتة القنوات" in seen[-1][0]
    assert ERROR_TEXT not in seen[-1][0]
    assert "للإعلانات" in labels(seen[-1][1])

    screens = (bot.show_help, bot.show_settings, bot.show_language,
               bot.show_terms, bot.show_privacy, bot.show_plans)
    for index, screen in enumerate(screens, start=101):
        asyncio.run(screen(make_update(index), ctx))
        assert ERROR_TEXT not in seen[-1][0], screen.__name__
        assert seen[-1][1] is not None


def test_only_contact_and_ads_screens_show_configuration_message(
        tmp_path, monkeypatch):
    fresh_owner_store(tmp_path, monkeypatch)
    set_contact_env(monkeypatch, None)
    seen = capture_render(monkeypatch)
    ctx = make_context()

    asyncio.run(bot.show_contact(make_update(200), ctx, ads=False))
    assert ERROR_TEXT in seen[-1][0]
    assert callbacks(seen[-1][1]) == ["help"]

    asyncio.run(bot.show_contact(make_update(201), ctx, ads=True))
    assert ERROR_TEXT in seen[-1][0]
    assert callbacks(seen[-1][1]) == ["home"]


def test_stale_ads_tap_cannot_overwrite_newer_start(
        tmp_path, monkeypatch):
    fresh_owner_store(tmp_path, monkeypatch)
    set_contact_env(monkeypatch, "123456789")
    seen = capture_render(monkeypatch)
    ctx = make_context()

    # /start (update 300) is handled first after the service wakes.
    asyncio.run(bot.cmd_start(make_update(300), ctx))
    assert "بوت أتمتة القنوات" in seen[-1][0]
    renders_after_start = len(seen)

    class Query:
        data = "ads"
        message = SimpleNamespace(message_id=10, chat_id=99)
        answers = 0

        async def answer(self, *args, **kwargs):
            self.answers += 1

    # The Ads tap was made before /start (update 299) but processed
    # after it because updates are concurrent. It must be dropped.
    query = Query()
    asyncio.run(bot.on_callback(make_update(299, query), ctx))
    assert query.answers == 1
    assert len(seen) == renders_after_start
    assert ERROR_TEXT not in seen[-1][0]

    # A genuinely newer Ads tap still opens the Ads explanation.
    query = Query()
    asyncio.run(bot.on_callback(make_update(301, query), ctx))
    assert ERROR_TEXT in seen[-1][0]
    assert callbacks(seen[-1][1]) == ["home"]


def test_invalid_contact_warning_printed_once(monkeypatch, capsys):
    set_contact_env(monkeypatch, None)
    monkeypatch.setenv("AUTOMATION_CONTACT_USERNAME", "987654321")
    bot._CONTACT_WARNING_SEEN.clear()
    assert bot.contact_url() == ""
    assert bot.contact_url() == ""
    assert bot.ads_url() == ""
    assert capsys.readouterr().out.count("WARNING:") == 1
