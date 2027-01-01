"""Sixth list, items 8/9/10 only (Khaled «سوي ٨ و ٩ و١٠»):
follower contest with tracked participants and previewed winner
announcement, ad-price review from tracked numbers, advertiser
channel profile. Gemini mocked; nothing real is published."""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ai_assistant
import bot
import contest_ads_actions
import core
import store as store_module

UID = 980001


def setup_bot(tmp_path, monkeypatch):
    fresh = store_module.JsonStore(str(tmp_path / "data.json"))
    monkeypatch.setattr(bot, "store", fresh)
    monkeypatch.setattr(bot, "OWNER_IDS", set())
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    fresh.put("subscriptions", str(UID), {
        "id": str(UID), "user_id": UID, "plan": "pro",
        "expires_at": core.iso(datetime.now(timezone.utc)
                               + timedelta(days=20))})
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append((text, reply_markup))

    monkeypatch.setattr(bot, "render", fake_render)
    return fresh, seen


def add_channel(fresh, cid="ch1", title="كهربيديا", chat_id=-1001,
                **extra):
    fresh.put("channels", cid, {
        "id": cid, "chat_id": chat_id, "title": title,
        "username": "@Kahrabidia", "added_by": UID,
        "paused": False, **extra})


def add_published(fresh, pid, days_ago=1, message_id=500):
    when = datetime.now(timezone.utc) - timedelta(days=days_ago)
    fresh.put("posts", pid, {
        "id": pid, "channel_doc": "ch1", "channel_id": -1001,
        "channel_title": "كهربيديا",
        "content": {"type": "text", "text": "منشور " + pid},
        "caption": "", "buttons": [], "status": "published",
        "scheduled_at": core.iso(when),
        "published_at": core.iso(when),
        "message_id": message_id, "created_by": UID,
        "content_hash": "h-" + pid})


def make_update(text=None):
    return SimpleNamespace(
        update_id=1, callback_query=None,
        effective_user=SimpleNamespace(
            id=UID, username="u", first_name="U",
            language_code="ar"),
        effective_chat=SimpleNamespace(id=99),
        effective_message=SimpleNamespace(message_id=50, chat_id=99),
        message=SimpleNamespace(text=text))


class FakeBot:
    def __init__(self, subscribers=10000):
        self.messages = []
        self._mid = 700
        self.subscribers = subscribers

    async def send_message(self, chat_id, text, reply_markup=None):
        self._mid += 1
        self.messages.append((chat_id, text, reply_markup))
        return SimpleNamespace(message_id=self._mid, chat_id=chat_id)

    async def get_chat_member_count(self, chat_id):
        return self.subscribers


def make_context(subscribers=10000):
    ctx = SimpleNamespace(user_data={}, bot=FakeBot(subscribers),
                          application=SimpleNamespace(bot=None))
    ctx.application.bot = ctx.bot
    return ctx


def ask(monkeypatch, action, text, subscribers=10000):
    monkeypatch.setattr(ai_assistant, "call_gemini",
                        lambda *a, **k: dict(action))
    ctx = make_context(subscribers)
    asyncio.run(bot.ai_request_received(make_update(text), ctx, text))
    return ctx


def confirm(ctx):
    asyncio.run(bot.ai_execute(make_update(), ctx))


def seed_stats(fresh):
    add_channel(fresh, stats_history=[
        {"date": "2026-12-20", "subscribers": 9000},
        {"date": "2027-01-01", "subscribers": 10000}])
    for i in range(10):
        add_published(fresh, f"p{i}", days_ago=i + 1,
                      message_id=500 + i)
    fresh.put("reactions", "-1001_500", {
        "id": "-1001_500", "chat_id": -1001, "message_id": 500,
        "total": 200, "breakdown": {}})
    fresh.put("comments", "-1001_500", {
        "id": "-1001_500", "chat_id": -1001, "message_id": 500,
        "count": 50, "participants": []})


def test_create_contest_then_pick_from_tracked_comments(
        tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh)
    ctx = ask(monkeypatch, {
        "action": "create_contest",
        "text": "مسابقة! علّق على ذا المنشور وادخل السحب على "
                "اشتراك شهر. تنتهي بعد 3 أيام.",
        "channel_name": "كهربيديا", "prize": "اشتراك شهر",
        "conditions": "التعليق على المنشور",
        "duration_days": 3, "immediate": True},
        "سوّ مسابقة لمتابعيني جائزتها اشتراك شهر ومدتها 3 أيام")
    # Preview before anything is published.
    assert "مسابقة" in seen[-1][0]
    assert not fresh.list("contests")
    confirm(ctx)
    contests = fresh.list("contests")
    assert len(contests) == 1
    contest = contests[0]
    assert contest["status"] == "open"
    assert contest["message_id"]  # published via fake bot
    # Discussion comments arrive with unique participants.
    fresh.put("comments", f"-1001_{contest['message_id']}", {
        "id": f"-1001_{contest['message_id']}", "chat_id": -1001,
        "message_id": contest["message_id"], "count": 3,
        "participants": [
            {"user_id": 11, "name": "سالم", "username": "@salem"},
            {"user_id": 12, "name": "نورة", "username": ""},
            {"user_id": 11, "name": "سالم", "username": "@salem"}]})
    ctx = ask(monkeypatch, {
        "action": "pick_contest_winner",
        "channel_name": "كهربيديا", "names": []},
        "اختر فائز المسابقة")
    assert "2 مشارك" in seen[-1][0]
    assert "@salem" in seen[-1][0]
    confirm(ctx)
    contest = fresh.get("contests", contest["id"])
    assert contest["status"] == "winner_picked"
    assert contest["winner"] in ("@salem", "نورة")
    # Announcement preview sent, not yet published to channel.
    previews = [m for m in ctx.bot.messages
                if "معاينة الإعلان" in m[1]]
    assert previews and contest["winner"] in previews[0][1]
    assert not any(m[0] == -1001 and "نتيجة المسابقة" in m[1]
                   for m in ctx.bot.messages)
    # One tap publishes the announcement.
    asyncio.run(contest_ads_actions.announce_winner(
        bot, make_update(), ctx, contest["id"]))
    assert fresh.get("contests", contest["id"])["status"] == \
        "announced"
    assert any(m[0] == -1001 and "نتيجة المسابقة" in m[1]
               for m in ctx.bot.messages)


def test_pick_without_participants_declares_limit(
        tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh)
    fresh.put("contests", "contest_1", {
        "id": "contest_1", "user_id": UID, "channel_doc": "ch1",
        "channel_title": "كهربيديا", "chat_id": -1001,
        "post_id": "p1", "message_id": 500, "prize": "",
        "status": "open",
        "created_at": core.iso(datetime.now(timezone.utc))})
    ctx = ask(monkeypatch, {
        "action": "pick_contest_winner", "names": []},
        "اختر فائز المسابقة")
    assert "ما رُصد مشاركون" in seen[-1][0]
    assert "مشرفًا في مجموعة النقاش" in seen[-1][0]
    confirm(ctx)
    assert fresh.get("contests", "contest_1")["status"] == "open"
    assert "ما فيه مشاركون مرصودون" in seen[-1][0]
    # Manual names work as the declared fallback.
    ctx = ask(monkeypatch, {
        "action": "pick_contest_winner",
        "names": ["أحمد", "سارة"]},
        "اختر فائز المسابقة من: أحمد، سارة")
    confirm(ctx)
    contest = fresh.get("contests", "contest_1")
    assert contest["winner"] in ("أحمد", "سارة")


def test_discussion_comment_records_participants(
        tmp_path, monkeypatch):
    fresh, _seen = setup_bot(tmp_path, monkeypatch)
    reply = SimpleNamespace(
        is_automatic_forward=True, message_id=500,
        sender_chat=SimpleNamespace(id=-1001),
        forward_origin=SimpleNamespace(
            chat=SimpleNamespace(id=-1001), message_id=500))
    msg = SimpleNamespace(
        reply_to_message=reply, is_automatic_forward=False,
        from_user=SimpleNamespace(id=11, first_name="سالم",
                                  username="salem"))
    assert bot.record_discussion_comment(msg)
    assert bot.record_discussion_comment(msg)  # same person again
    doc = fresh.get("comments", "-1001_500")
    assert doc["count"] == 2
    assert doc["participants"] == [
        {"user_id": 11, "name": "سالم", "username": "@salem"}]


def test_ad_price_review_from_tracked_numbers(
        tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    seed_stats(fresh)
    ctx = ask(monkeypatch, {
        "action": "ad_price_review", "channel_name": "كهربيديا"},
        "راجع أسعار إعلاناتي")
    assert "مراجعة سعر إعلان" in seen[-1][0]
    confirm(ctx)
    body = seen[-1][0]
    assert "ريال سعودي للمنشور الإعلاني" in body
    assert "المشتركون المرصودون: 10000" in body
    assert "المشاهدات غير متاحة" in body
    # Buttons carry no emojis and include back.
    markup = seen[-1][1]
    labels = [b.text for row in markup.inline_keyboard for b in row]
    assert labels == ["الرجوع"]


def test_ad_price_no_data_no_invented_price(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh)
    ctx = ask(monkeypatch, {
        "action": "ad_price_review", "channel_name": "كهربيديا"},
        "كم أبيع إعلان في قناتي؟", subscribers=10)
    confirm(ctx)
    assert "ما أقدر أقترح سعرًا صادقًا" in seen[-1][0]


def test_channel_profile_real_numbers_only(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    seed_stats(fresh)
    ctx = ask(monkeypatch, {
        "action": "channel_profile", "channel_name": "كهربيديا"},
        "جهز ملف تعريف قناتي للمعلنين")
    assert "ملف تعريف قناة: كهربيديا" in seen[-1][0]
    assert "المشتركون: 10000" in seen[-1][0]
    confirm(ctx)
    sent = [m[1] for m in ctx.bot.messages
            if m[1].startswith("ملف تعريف قناة")]
    assert sent
    profile = sent[0]
    assert "@Kahrabidia" in profile
    assert "النمو: +1000" in profile
    assert "التفاعلات المرصودة: 200" in profile
    assert "التعليقات المرصودة: 50" in profile
    assert "المشاهدات غير متاحة" in profile


def test_plan_tiers():
    assert ai_assistant.feature_allowed("basic", "create_contest")
    assert ai_assistant.feature_allowed(
        "basic", "pick_contest_winner")
    assert not ai_assistant.feature_allowed(
        "basic", "ad_price_review")
    assert ai_assistant.feature_allowed("pro", "ad_price_review")
    assert ai_assistant.feature_allowed("pro", "channel_profile")


def test_ad_price_currency_from_request_and_setting(
        tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    seed_stats(fresh)
    # Currency named in the request itself.
    ctx = ask(monkeypatch, {
        "action": "ad_price_review", "channel_name": "كهربيديا",
        "currency": "USD"},
        "راجع أسعار إعلاناتي بالدولار")
    assert "دولار أمريكي" in seen[-1][0]
    confirm(ctx)
    body = seen[-1][0]
    assert "دولار أمريكي للمنشور الإعلاني" in body
    assert "ريال للمنشور" not in body
    assert "التحويل من الريال تقريبي" in body
    # Saved setting applies when the request names none.
    bot.update_user_setting(UID, "ad_currency", "EGP")
    ctx = ask(monkeypatch, {
        "action": "ad_price_review", "channel_name": "كهربيديا"},
        "راجع أسعار إعلاناتي")
    confirm(ctx)
    assert "جنيه مصري للمنشور الإعلاني" in seen[-1][0]
    # Advertiser profile shows the chosen currency price.
    ctx = ask(monkeypatch, {
        "action": "channel_profile", "channel_name": "كهربيديا",
        "currency": "KWD"},
        "جهز ملف تعريف قناتي للمعلنين بالدينار الكويتي")
    assert "دينار كويتي" in seen[-1][0]
    confirm(ctx)
    profile = [m[1] for m in ctx.bot.messages
               if "ملف تعريف قناة" in m[1]][-1]
    assert "سعر إعلان مقترح" in profile
    assert "دينار كويتي" in profile
    # Normalisation and defaults.
    assert contest_ads_actions.normalize_currency(
        "بالدولار") == "USD"
    assert contest_ads_actions.normalize_currency("EUR") == "EUR"
    assert contest_ads_actions.normalize_currency("xyz") == ""
    bot.update_user_setting(UID, "ad_currency", "")
    assert contest_ads_actions.resolve_currency(
        bot, UID, {}, "ar") == "SAR"
    assert contest_ads_actions.resolve_currency(
        bot, UID, {}, "en") == "USD"
    # Settings screen offers the currency choice, no emojis.
    markup = bot.settings_menu(
        UID, bot.get_user_settings(UID), "general")
    labels = [b.text for row in markup.inline_keyboard
              for b in row]
    assert "عملة أسعار الإعلانات" in labels
