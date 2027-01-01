"""Invite link, Friday report, copy to another channel, search."""
import asyncio
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot


def setup(monkeypatch, data):
    def lst(name):
        return list(data.get(name, {}).values())
    monkeypatch.setattr(bot.store, "list", lst)
    monkeypatch.setattr(bot.store, "get",
                        lambda name, key: data.get(name, {}).get(str(key)))
    monkeypatch.setattr(
        bot.store, "put",
        lambda name, key, doc: data.setdefault(name, {}).__setitem__(
            str(key), doc))
    monkeypatch.setattr(
        bot.store, "delete",
        lambda name, key: data.get(name, {}).pop(str(key), None))
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append((text, reply_markup))
    monkeypatch.setattr(bot, "render", fake_render)
    return seen


def upd(uid=1):
    return SimpleNamespace(effective_user=SimpleNamespace(id=uid))


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard
            for b in row if b.callback_data]


def test_invite_link_and_parse():
    link = bot.invite_link(42, "MyBot")
    assert link.startswith("https://t.me/MyBot?start=inv_42_")
    assert bot.parse_invite_arg([link.split("start=")[1]]) == 42
    assert bot.parse_invite_arg(["inv_42"]) is None  # unsigned = forged
    assert bot.parse_invite_arg(["other"]) is None
    assert bot.parse_invite_arg(None) is None


def test_invite_reward_only_after_real_use_once(monkeypatch):
    data = {"users": {
                "1": {"id": "1", "user_id": 1},
                "2": {"id": "2", "user_id": 2, "invited_by": 1}},
            "channels": {}, "posts": {}, "addons": {},
            "invite_claims": {}}
    setup(monkeypatch, data)
    sent = []

    class FakeBot:
        username = "MyBot"

        async def send_message(self, uid, text):
            sent.append((uid, text))
    ctx = SimpleNamespace(user_data={}, bot=FakeBot())
    # No channel/post yet: no reward (fake-account guard).
    assert asyncio.run(bot.maybe_reward_invite(ctx, 2)) is False
    assert data["addons"] == {}
    data["channels"]["ch1"] = {"id": "ch1", "added_by": 2}
    assert asyncio.run(bot.maybe_reward_invite(ctx, 2)) is True
    assert data["addons"]["1"]["ai_balance"] == bot.INVITE_REWARD
    assert data["addons"]["2"]["ai_balance"] == bot.INVITE_REWARD
    assert data["addons"]["1"]["posts_balance"] == bot.INVITE_POSTS_REWARD
    assert data["addons"]["2"]["posts_balance"] == bot.INVITE_POSTS_REWARD
    # Once only.
    assert asyncio.run(bot.maybe_reward_invite(ctx, 2)) is False
    assert data["addons"]["1"]["ai_balance"] == bot.INVITE_REWARD
    assert data["addons"]["1"]["posts_balance"] == bot.INVITE_POSTS_REWARD
    assert bot.invite_stats(1) == {
        "invited": 1, "activated": 1, "earned": bot.INVITE_REWARD,
        "earned_posts": bot.INVITE_POSTS_REWARD}
    assert len(sent) == 2


def test_invite_screen_shows_link_and_counts(monkeypatch):
    data = {"users": {"2": {"id": "2", "user_id": 2, "invited_by": 1,
                            "invite_rewarded": True}}}
    seen = setup(monkeypatch, data)
    monkeypatch.setattr(bot, "user_language", lambda uid: "ar")
    ctx = SimpleNamespace(user_data={},
                          bot=SimpleNamespace(username="MyBot"))
    asyncio.run(bot.show_invite(upd(1), ctx, back="plans"))
    text, markup = seen[-1]
    assert bot.invite_link(1, "MyBot") in text
    assert "عدد المدعوين: 1" in text
    assert "مشاركة رابط الدعوة" in labels(markup)
    assert "plans" in callbacks(markup)
    assert all(bot.core.strip_emojis(x) == x for x in labels(markup))


def test_weekly_report_text_and_friday_gate(monkeypatch):
    text = bot.weekly_report_text(1, [{
        "title": "كهربيديا", "published_week": 5, "pending": 9,
        "subscribers": 120, "growth": 7}])
    assert "تقرير قناتك الأسبوعي" in text
    assert "نُشر هذا الأسبوع: 5" in text
    assert "المجدول الجاي: 9" in text
    assert "نمو المشتركين (7 أيام): +7" in text

    data = {
        "users": {"1": {"id": "1", "user_id": 1, "settings": {
            **bot.DEFAULT_USER_SETTINGS, "weekly_report": True}}},
        "channels": {"ch1": {"id": "ch1", "chat_id": -1001,
                             "title": "كهربيديا", "added_by": 1,
                             "stats_history": [
                                 {"date": "2026-12-25",
                                  "subscribers": 100}]}},
        "posts": {"p1": {"id": "p1", "channel_doc": "ch1",
                         "channel_id": -1001, "status": "pending",
                         "created_by": 1}},
    }
    setup(monkeypatch, data)
    monkeypatch.setattr(bot, "is_banned", lambda uid: False)
    sent = []

    class FakeBot:
        async def get_chat_member_count(self, chat_id):
            return 120

        async def send_message(self, uid, text):
            sent.append((uid, text))
    app = SimpleNamespace(bot=FakeBot())
    friday = datetime(2027, 1, 1, 8, 0, tzinfo=timezone.utc)  # 11 Riyadh
    assert friday.weekday() == 4
    assert asyncio.run(bot.weekly_reports_check(app, friday)) == 1
    assert "نمو المشتركين (7 أيام): +20" in sent[0][1]
    # Same week again: no duplicate.
    assert asyncio.run(bot.weekly_reports_check(app, friday)) == 0
    # Thursday: nothing.
    thursday = datetime(2026, 12, 31, 8, 0, tzinfo=timezone.utc)
    data["users"]["1"].pop("weekly_report_week", None)
    assert asyncio.run(bot.weekly_reports_check(app, thursday)) == 0
    # Setting off: nothing even on Friday.
    data["users"]["1"]["settings"]["weekly_report"] = False
    assert asyncio.run(bot.weekly_reports_check(app, friday)) == 0


def _posts():
    return {
        "p1": {"id": "p1", "status": "pending", "created_by": 1,
               "channel_title": "كهربيديا", "channel_id": -1001,
               "channel_doc": "ch1",
               "scheduled_at": "2027-01-05T17:00:00+00:00",
               "content": {"type": "photo", "file_id": "f1"},
               "caption": "كيف يعمل المحرك الكهربائي؟",
               "buttons": [], "content_hash": "h1"},
        "p2": {"id": "p2", "status": "pending", "created_by": 1,
               "channel_title": "كهربيديا", "channel_id": -1001,
               "channel_doc": "ch1",
               "scheduled_at": "2027-01-06T17:00:00+00:00",
               "content": {"type": "text", "text": "وصفة طبخ"},
               "caption": "", "buttons": [], "content_hash": "h2"},
    }


def test_search_pending_arabic_insensitive(monkeypatch):
    data = {"posts": _posts()}
    setup(monkeypatch, data)
    monkeypatch.setattr(bot, "visible", lambda doc, uid, f: True)
    assert [p["id"] for p in bot.search_pending_posts(1, "المحرك")] == ["p1"]
    assert [p["id"] for p in bot.search_pending_posts(1, "محرك")] == ["p1"]
    assert [p["id"] for p in bot.search_pending_posts(1, "كهربيديا")] == \
        ["p1", "p2"]
    assert bot.search_pending_posts(1, "غيرموجود") == []


def test_word_requests_parse_and_delete_confirm(monkeypatch):
    assert bot.parse_pending_word_request("احذف منشور المحرك") == \
        ("delete", "المحرك")
    assert bot.parse_pending_word_request("عدّل ذاك المنشور") is None
    assert bot.parse_pending_word_request(
        "جدول منشور عن المحرك بكرة") is None
    data = {"posts": _posts()}
    seen = setup(monkeypatch, data)
    monkeypatch.setattr(bot, "visible", lambda doc, uid, f: True)
    monkeypatch.setattr(bot, "user_language", lambda uid: "ar")
    monkeypatch.setattr(bot, "ai_reply_language",
                        lambda uid, ctx: "ar")
    ctx = SimpleNamespace(user_data={})
    asyncio.run(bot.handle_pending_word_request(
        upd(), ctx, "delete", "المحرك"))
    text, markup = seen[-1]
    assert "تحذف هذا المنشور" in text
    assert "post_del_do:p1" in callbacks(markup)
    # Nothing deleted before confirmation.
    assert data["posts"]["p1"]["status"] == "pending"


def test_search_results_and_post_actions(monkeypatch):
    data = {"posts": _posts()}
    seen = setup(monkeypatch, data)
    monkeypatch.setattr(bot, "visible", lambda doc, uid, f: True)
    monkeypatch.setattr(bot, "user_language", lambda uid: "ar")
    ctx = SimpleNamespace(user_data={})
    asyncio.run(bot.show_search_results(upd(), ctx, "المحرك"))
    text, markup = seen[-1]
    assert "نتائج البحث" in text and "post:p1" in callbacks(markup)
    asyncio.run(bot.post_detail(upd(), ctx, "p1"))
    text, markup = seen[-1]
    for label in ("انشر الآن", "حذف", "قدّم ساعة", "أخّر ساعة",
                  "تعديل الوصف", "انشره في قناة ثانية", "الرجوع"):
        assert label in labels(markup)
    assert "pending_search_results" in callbacks(markup)
    assert all(bot.core.strip_emojis(x) == x for x in labels(markup))


def test_shift_post_one_hour(monkeypatch):
    data = {"posts": _posts()}
    seen = setup(monkeypatch, data)
    monkeypatch.setattr(bot, "visible", lambda doc, uid, f: True)
    monkeypatch.setattr(bot, "user_language", lambda uid: "ar")
    ctx = SimpleNamespace(user_data={}, application=object())
    asyncio.run(bot.shift_post(upd(), ctx, "p1", -60))
    assert data["posts"]["p1"]["scheduled_at"] == \
        "2027-01-05T16:00:00+00:00"
    assert "قدّمت المنشور ساعة" in seen[-1][0]


def test_copy_to_another_channel_preview_confirm(monkeypatch):
    posts = _posts()
    posts["p1"]["status"] = "published"
    data = {"posts": posts,
            "channels": {
                "ch1": {"id": "ch1", "chat_id": -1001,
                        "title": "كهربيديا", "added_by": 1},
                "ch2": {"id": "ch2", "chat_id": -1002,
                        "title": "قناة ثانية", "added_by": 1}}}
    seen = setup(monkeypatch, data)
    monkeypatch.setattr(bot, "visible", lambda doc, uid, f: True)
    monkeypatch.setattr(bot, "user_language", lambda uid: "ar")
    monkeypatch.setattr(bot, "channels_for",
                        lambda uid: list(data["channels"].values()))

    async def no_limit(update, context, kind):
        return False
    monkeypatch.setattr(bot, "limit_hit", no_limit)
    ctx = SimpleNamespace(user_data={}, application=object())
    asyncio.run(bot.show_copy_to_channel(upd(), ctx, "p1"))
    text, markup = seen[-1]
    assert "copy_ch:p1:ch2" in callbacks(markup)
    assert "copy_ch:p1:ch1" not in callbacks(markup)
    asyncio.run(bot.show_copy_preview(upd(), ctx, "p1", "ch2"))
    text, markup = seen[-1]
    assert "معاينة النسخ" in text and "قناة ثانية" in text
    asyncio.run(bot.show_copy_confirm(upd(), ctx, "tomorrow"))
    text, markup = seen[-1]
    assert "تأكيد النسخ" in text and "copy_confirm" in callbacks(markup)
    asyncio.run(bot.execute_copy_to_channel(upd(), ctx))
    clones = [p for p in data["posts"].values()
              if p["channel_doc"] == "ch2"]
    assert len(clones) == 1
    assert clones[0]["caption"] == "كيف يعمل المحرك الكهربائي؟"
    assert clones[0]["status"] == "pending"
