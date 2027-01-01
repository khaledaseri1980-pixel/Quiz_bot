"""Statistics redesign + manual views flexibility (all ten):
named-post views, correct/delete with preview, week comparison,
low alert, visible sections, brief/full/one section, export,
other manual numbers, goal, weekly reminder."""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core
import stats_chart
import stats_flex
import store as store_module

UID = 950001


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def setup_bot(tmp_path, monkeypatch):
    fresh = store_module.JsonStore(str(tmp_path / "data.json"))
    monkeypatch.setattr(bot, "store", fresh)
    monkeypatch.setattr(bot, "OWNER_IDS", set())
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append((text, reply_markup))

    monkeypatch.setattr(bot, "render", fake_render)
    fresh.put("subscriptions", str(UID), {
        "user_id": UID, "plan": "pro",
        "expires_at": core.iso(
            datetime.now(timezone.utc) + timedelta(days=30))})
    fresh.put("channels", "ch1", {
        "id": "ch1", "chat_id": -1001, "title": "كهربيديا",
        "added_by": UID})
    return fresh, seen


def make_update():
    return SimpleNamespace(
        update_id=1, callback_query=None,
        effective_user=SimpleNamespace(
            id=UID, username="u", first_name="U",
            language_code="ar"),
        effective_chat=SimpleNamespace(id=99),
        effective_message=SimpleNamespace(message_id=50, chat_id=99),
        message=SimpleNamespace(text=None))


class FakeBot:
    def __init__(self):
        self.photos = []
        self.documents = []
        self.messages = []

    async def get_chat_member_count(self, chat_id):
        return 3

    async def send_photo(self, chat_id, photo=None, caption=None):
        self.photos.append(photo.read())

    async def send_document(self, chat_id, document=None,
                            filename=None, caption=None):
        self.documents.append((filename, document.read(), caption))

    async def send_message(self, chat_id, text, reply_markup=None):
        self.messages.append((chat_id, text, reply_markup))


def make_context():
    ctx = SimpleNamespace(user_data={}, bot=FakeBot(),
                          application=None)
    return ctx


def say(ctx, text):
    return asyncio.run(bot.stats_word_request(make_update(), ctx,
                                              text))


def test_parsers():
    assert stats_flex.parse_views_request(
        "مشاهدات قناتي 5000")["kind"] == "channel"
    assert stats_flex.parse_views_request(
        "مشاهدات آخر منشور 300")["kind"] == "post"
    named = stats_flex.parse_views_request("مشاهدات منشور المحرك 300")
    assert named == {"kind": "named", "label": "المحرك",
                     "value": 300}
    assert stats_flex.parse_views_request(
        "my channel views 5k")["value"] == 5000
    assert stats_flex.parse_correction(
        "صحح مشاهدات أمس إلى 450") == {
            "action": "correct", "when": "yesterday", "value": 450}
    assert stats_flex.parse_correction(
        "احذف آخر تسجيل مشاهدات")["action"] == "delete"
    assert stats_flex.parse_compare(
        "قارن مشاهدات ذا الأسبوع بالأسبوع اللي فات")
    assert stats_flex.parse_threshold(
        "نبهني إذا نزلت المشاهدات عن 1000") == 1000
    assert stats_flex.parse_goal("هدفي 1000 مشترك") == {
        "metric": "subscribers", "target": 1000}
    assert stats_flex.parse_manual_metric("سجل مبيعات 20") == {
        "name": "مبيعات", "value": 20}
    assert stats_flex.parse_manual_metric(
        "سجل إيراد إعلانات 500")["value"] == 500
    assert stats_flex.parse_stats_format("هاتها مختصرة") == {
        "mode": "brief"}
    assert stats_flex.parse_stats_format("هات المشتركين بس") == {
        "mode": "section", "section": "subscribers"}
    assert stats_flex.parse_section_toggle("اخف التفاعل") == {
        "section": "engagement", "visible": False}
    assert stats_flex.parse_export("صدر الإحصائيات")
    assert stats_flex.parse_reminder_toggle(
        "ذكرني كل أسبوع أسجل المشاهدات") is True
    # Questions are not records.
    assert stats_flex.parse_views_request("كم مشاهدات قناتي؟") is None


def test_record_views_named_and_screen(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    ctx = make_context()
    assert say(ctx, "مشاهدات قناتي 5000")
    assert say(ctx, "مشاهدات منشور المحرك 300")
    assert say(ctx, "مشاهدات آخر منشور 250")
    ch = fresh.get("channels", "ch1")
    assert [v["value"] for v in ch["views_log"]] == [5000, 300, 250]
    text = seen[-1][0]
    assert "آخر مشاهدات للقناة: 5,000" in text
    assert "مشاهدات منشور المحرك: 300" in text
    assert "متوسط مشاهدات المنشور: 275" in text
    assert "مسجلة يدويًا منك" in text
    assert " | " not in text
    assert "سجل المشاهدات" in labels(seen[-1][1])
    assert ctx.bot.photos and ctx.bot.photos[0].startswith(
        b"\x89PNG")


def test_correct_and_delete_with_preview(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    ctx = make_context()
    yesterday = datetime.now(timezone.utc) - timedelta(days=1)
    ch = fresh.get("channels", "ch1")
    ch["views_log"] = [{"at": core.iso(yesterday),
                        "kind": "channel", "label": "",
                        "value": 400}]
    fresh.put("channels", "ch1", ch)
    assert say(ctx, "صحح مشاهدات أمس إلى 450")
    assert "معاينة التصحيح" in seen[-1][0]
    assert "من 400 إلى 450" in seen[-1][0]
    # Nothing changed before confirmation.
    assert fresh.get("channels", "ch1")["views_log"][0][
        "value"] == 400
    confirm = ctx.user_data.pop("stats_confirm")
    ch = fresh.get("channels", "ch1")
    for entry in ch["views_log"]:
        if entry["at"] == confirm["at"]:
            entry["value"] = confirm["value"]
    fresh.put("channels", "ch1", ch)
    assert fresh.get("channels", "ch1")["views_log"][0][
        "value"] == 450
    assert say(ctx, "احذف آخر تسجيل مشاهدات")
    assert "معاينة الحذف" in seen[-1][0]


def test_compare_threshold_goal_metric_reminder(tmp_path,
                                                monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    ctx = make_context()
    now = datetime.now(timezone.utc)
    ch = fresh.get("channels", "ch1")
    ch["views_log"] = [
        {"at": core.iso(now - timedelta(days=10)),
         "kind": "channel", "label": "", "value": 4000},
        {"at": core.iso(now - timedelta(days=1)),
         "kind": "channel", "label": "", "value": 5000}]
    fresh.put("channels", "ch1", ch)
    assert say(ctx, "قارن مشاهدات ذا الأسبوع بالأسبوع اللي فات")
    assert "هذا الأسبوع: 5,000" in seen[-1][0]
    assert "الأسبوع الماضي: 4,000" in seen[-1][0]
    assert "الفرق: +1,000" in seen[-1][0]
    assert say(ctx, "نبهني إذا نزلت المشاهدات عن 6000")
    assert fresh.get("channels", "ch1")[
        "views_alert_threshold"] == 6000
    assert say(ctx, "مشاهدات قناتي 5500")
    assert "نزلت عن حدك" in seen[-1][0]
    assert say(ctx, "هدفي 1000 مشترك")
    assert "هدفك: 1,000 مشترك" in seen[-1][0]
    assert "تقدمك: 3 من 1,000" in seen[-1][0]
    assert say(ctx, "سجل مبيعات 20")
    assert "مبيعات: 20" in seen[-1][0]
    assert say(ctx, "ذكرني كل أسبوع أسجل المشاهدات")
    assert fresh.get("channels", "ch1")["views_reminder"] is True
    # Reminder fires after a week, once.
    ch = fresh.get("channels", "ch1")
    ch["views_reminder_last"] = core.iso(now - timedelta(days=8))
    fresh.put("channels", "ch1", ch)
    app = SimpleNamespace(bot=ctx.bot)
    sent = asyncio.run(bot.views_reminders_check(app, now=now))
    assert sent == 1 and "تذكير أسبوعي" in ctx.bot.messages[-1][1]
    assert asyncio.run(bot.views_reminders_check(app, now=now)) == 0


def test_sections_formats_export(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    ctx = make_context()
    assert say(ctx, "اخف التفاعل")
    assert "التفاعلات المرصودة" not in seen[-1][0]
    assert say(ctx, "هاتها مختصرة")
    assert "المشتركون الآن: 3" in seen[-1][0]
    assert "النشاط" not in seen[-1][0]
    assert say(ctx, "هات المشتركين بس")
    assert "المشتركون الآن: 3" in seen[-1][0]
    assert "منشورات منشورة" not in seen[-1][0]
    assert say(ctx, "هاتها كاملة")
    assert "تفاصيل أكثر" in seen[-1][0]
    assert say(ctx, "صدر الإحصائيات")
    assert ctx.bot.documents
    name, data, caption = ctx.bot.documents[-1]
    assert name.endswith(".csv")
    assert "recorded manually by user" in data.decode("utf-8-sig") \
        or "subscribers" in data.decode("utf-8-sig")
    assert ctx.bot.photos


def test_chart_image_clean():
    png = stats_chart.channel_chart(
        [0] * 11 + [2, 1, 1],
        [str(d) for d in list(range(19, 32)) + [1]],
        [0, 0, 0, 0, 2] + [0] * 10 + [2] + [0] * 8,
        [3], lang="ar", title="إحصائيات كهربيديا")
    assert png.startswith(b"\x89PNG") and len(png) > 10000
    png_en = stats_chart.channel_chart(
        [1, 2], ["1", "2"], [0] * 24, [100, 130], lang="en",
        title="Stats")
    assert png_en.startswith(b"\x89PNG")
