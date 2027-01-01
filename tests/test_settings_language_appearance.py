import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core
import store as store_module


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def fresh_store(tmp_path, monkeypatch):
    fresh = store_module.JsonStore(str(tmp_path / "data.json"))
    monkeypatch.setattr(bot, "store", fresh)
    return fresh


def test_terms_privacy_separate_from_help():
    main = labels(bot.main_menu(None))
    for moved in ("الشروط والخصوصية", "الإعدادات", "تغيير اللغة",
                  "المساعدة", "سجل النشر", "الإحصائيات"):
        assert moved not in main
    help_labels = labels(bot.help_menu())
    assert "الشروط والأحكام" not in help_labels
    assert "الخصوصية" not in help_labels
    legal = labels(bot.legal_menu())
    assert "الشروط والأحكام" in legal and "الخصوصية" in legal
    assert "Terms and Conditions" in bot.TERMS_TEXT_EN
    assert "Privacy" in bot.PRIVACY_TEXT_EN


def test_language_persists_and_translates_ui(tmp_path, monkeypatch):
    fresh_store(tmp_path, monkeypatch)
    uid = 910001
    assert bot.user_language(uid) == "ar"
    bot.update_user_setting(uid, "language", "en")
    assert bot.user_language(uid) == "en"
    settings = bot.get_user_settings(uid)
    main = labels(bot.main_menu(None, "en", settings))
    for label in ("Channels & groups", "Schedule a post"):
        assert label in main
    for moved in ("Settings", "Terms and Privacy",
                  "Change language", "Help", "Statistics",
                  "Publishing log"):
        assert moved not in main
    help_en = labels(bot.localize_markup(bot.help_menu("en", settings), "en"))
    assert "How to use" in help_en and "Contact us" in help_en
    legal_en = labels(bot.localize_markup(bot.legal_menu("en", settings), "en"))
    assert "Terms and Conditions" in legal_en and "Privacy" in legal_en
    assert bot.localize_button_label("الرجوع", "en") == "Back"
    assert bot.localize_button_label("تم (15) وجدّلها", "en") == \
        "Done (15), schedule them"


def test_settings_defaults_update_and_reset(tmp_path, monkeypatch):
    fresh_store(tmp_path, monkeypatch)
    uid = 910002
    settings = bot.get_user_settings(uid)
    assert settings["timezone"] == bot.TZ_NAME
    assert settings["default_time"] == "20:00"
    assert settings["dedup_days"] == 30
    bot.update_user_setting(uid, "timezone", "Asia/Dubai")
    bot.update_user_setting(uid, "default_time", "09:00")
    bot.update_user_setting(uid, "default_recurrence", "interval:3")
    assert bot.user_timezone(uid) == "Asia/Dubai"
    when = bot.default_when(uid)
    assert when.tzinfo is not None and when.hour == 9
    assert bot.recurrence_from_setting("interval:3") == \
        {"kind": "interval", "days": 3}
    assert bot.default_batch_interval(uid) == 3
    reset = bot.reset_user_settings(uid)
    assert reset == bot.DEFAULT_USER_SETTINGS


def test_settings_menu_has_all_suggested_sections(tmp_path, monkeypatch):
    fresh_store(tmp_path, monkeypatch)
    uid = 910003
    labs = []
    for _sec in ("general", "publishing", "data"):
        labs += labels(bot.settings_menu(
            uid, bot.get_user_settings(uid), _sec))
    labs += labels(bot.settings_menu(uid, bot.get_user_settings(uid)))
    for label in ("اللغة", "المنطقة الزمنية", "وقت النشر الافتراضي",
                  "التكرار الافتراضي", "التنبيهات", "منع التكرار",
                  "القالب الافتراضي", "المظهر", "تصدير بياناتي",
                  "حذف بياناتي", "إعادة تعيين الإعدادات", "الرجوع"):
        assert label in labs
    for label in ("الشروط والخصوصية", "المساعدة", "سجل النشر",
                  "الإحصائيات", "الاشتراك"):
        assert label not in labs
    assert all(core.strip_emojis(x) == x for x in labs)


def test_appearance_layouts_styles_and_labels():
    settings = dict(bot.DEFAULT_USER_SETTINGS)
    balanced = bot.main_menu(None, "ar", settings)
    assert max(len(row) for row in balanced.inline_keyboard) == 2
    settings["appearance_layout"] = "list"
    listed = bot.main_menu(None, "ar", settings)
    assert all(len(row) == 1 for row in listed.inline_keyboard)
    settings["appearance_layout"] = "compact"
    compact = bot.main_menu(None, "en", settings)
    assert max(len(row) for row in compact.inline_keyboard) == 3
    settings["label_style"] = "clear"
    clear = labels(bot.main_menu(None, "ar", settings))
    assert "إدارة القنوات والمجموعات" in clear
    assert "المنشورات المجدولة" in clear
    settings["appearance_style"] = "organized"
    assert "────────────" in bot.styled_text("عنوان", "نص", settings)
    settings["appearance_style"] = "minimal"
    assert bot.styled_text("عنوان", "نص", settings) == "عنوان\nنص"
    appearance = labels(bot.appearance_menu(settings))
    for label in ("تخطيط الأزرار", "أسلوب الشاشات", "أسماء الأزرار",
                  "معاينة المظهر", "الرجوع"):
        assert label in appearance
    assert all(core.strip_emojis(x) == x for x in appearance + clear)


def test_notification_settings_gate_creator_alerts(tmp_path, monkeypatch):
    fresh_store(tmp_path, monkeypatch)
    uid = 910004
    sent = []

    class FakeBot:
        async def send_message(self, chat_id, text):
            sent.append((chat_id, text))

    class FakeApp:
        bot = FakeBot()

    post = {"created_by": uid, "channel_title": "قناة"}
    asyncio.run(bot.notify_creator(FakeApp(), post, "نجح",
                                   kind="notify_success"))
    assert sent == []  # success alerts are off by default
    bot.update_user_setting(uid, "notify_success", True)
    asyncio.run(bot.notify_creator(FakeApp(), post, "نجح",
                                   kind="notify_success"))
    assert len(sent) == 1
    bot.update_user_setting(uid, "notify_failure", False)
    asyncio.run(bot.notify_creator(FakeApp(), post, "فشل",
                                   kind="notify_failure"))
    assert len(sent) == 1


def test_dedup_setting_can_disable_duplicate_gate(tmp_path, monkeypatch):
    fresh = fresh_store(tmp_path, monkeypatch)
    uid = 910005
    channel = {"id": "ch1", "chat_id": -1001, "title": "قناة",
               "username": "@channel", "added_by": uid, "paused": False}
    fresh.put("channels", "ch1", channel)
    content = {"type": "text", "text": "نفس المحتوى"}
    post = bot.make_post(channel, content,
                         datetime.now(timezone.utc), created_by=uid)
    fresh.put("logs", "log1", {
        "id": "log1", "channel_id": -1001, "status": "published",
        "content_hash": post["content_hash"],
        "published_at": core.iso(datetime.now(timezone.utc)),
        "created_by": uid})
    sent = []

    class FakeBot:
        async def send_message(self, chat_id, text, reply_markup=None):
            sent.append((chat_id, text))

            class Msg:
                message_id = 55
            return Msg()

    class FakeApp:
        bot = FakeBot()

    assert asyncio.run(bot.publish_post(FakeApp(), dict(post))) is False
    assert all(chat_id != -1001 for chat_id, _ in sent)
    sent.clear()
    fresh.put("posts", post["id"], post)
    bot.update_user_setting(uid, "dedup_days", 0)
    assert asyncio.run(bot.publish_post(FakeApp(), dict(post))) is True
    assert sent and sent[0][0] == -1001


def test_low_stock_uses_user_threshold_and_toggle(tmp_path, monkeypatch):
    fresh = fresh_store(tmp_path, monkeypatch)
    uid = 910006
    fresh.put("channels", "ch1", {
        "id": "ch1", "chat_id": -1002, "title": "قناة",
        "added_by": uid, "paused": False})
    sent = []

    class FakeBot:
        async def send_message(self, chat_id, text, reply_markup=None):
            sent.append((chat_id, text))

    class FakeApp:
        bot = FakeBot()

    from datetime import datetime, timedelta, timezone
    for i in range(2):
        fresh.put("posts", f"p{i}", {
            "id": f"p{i}", "channel_id": -1002, "status": "pending",
            "scheduled_at": (datetime.now(timezone.utc)
                             + timedelta(days=i + 1)).isoformat()})
    bot.update_user_setting(uid, "low_threshold", 0)
    asyncio.run(bot.low_stock_check(FakeApp()))
    assert sent == []
    bot.update_user_setting(uid, "low_threshold", 3)
    asyncio.run(bot.low_stock_check(FakeApp()))
    assert len(sent) == 1 and sent[0][0] == uid
    asyncio.run(bot.low_stock_check(FakeApp()))
    assert len(sent) == 1  # once per depletion, not daily


def test_default_template_applies_to_schedule_and_batch(tmp_path, monkeypatch):
    fresh = fresh_store(tmp_path, monkeypatch)
    uid = 910007
    channel = {"id": "ch1", "chat_id": -1003, "title": "قناة",
               "username": "@channel", "added_by": uid, "paused": False}
    fresh.put("channels", "ch1", channel)
    fresh.put("templates", "tpl1", {
        "id": "tpl1", "name": "توقيع", "body": "{title}\n#قناتي",
        "added_by": uid})
    bot.update_user_setting(uid, "default_template_id", "tpl1")

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        return None
    monkeypatch.setattr(bot, "render", fake_render)

    class User:
        id = uid

    class Update:
        effective_user = User()
        callback_query = None

    class Context:
        def __init__(self):
            self.user_data = {}

    context = Context()
    asyncio.run(bot.start_schedule(Update(), context, "ch1"))
    assert context.user_data["template_id"] == "tpl1"
    context = Context()
    asyncio.run(bot.start_batch(Update(), context, "ch1"))
    assert context.user_data["batch_template_id"] == "tpl1"
