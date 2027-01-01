"""Limit-overflow simulations, Khaled's four literal cases
(2027-01-01), Arabic and English, plus the security audit of the
feature itself: parallel overflow, queued drafts consuming no
limit and never executing twice, buying a pack while waiting,
and renewal during execution.
"""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ai_assistant
import bot
import limit_overflow
import store as store_module

UID = 970101


def setup_bot(tmp_path, monkeypatch, lang="ar"):
    fresh = store_module.JsonStore(str(tmp_path / "data.json"))
    monkeypatch.setattr(bot, "store", fresh)
    monkeypatch.setattr(bot, "OWNER_IDS", set())
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    bot._RESERVED["ai"].clear()
    bot._RESERVED["posts"].clear()
    fresh.put("users", str(UID), {
        "id": str(UID), "user_id": UID, "welcomed": True,
        "settings": {"language": lang,
                     "timezone": "Asia/Riyadh"}})
    fresh.put("channels", "ch1", {
        "id": "ch1", "title": "قناة الاختبار", "added_by": UID,
        "chat_id": -2001})
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append((text, reply_markup))

    monkeypatch.setattr(bot, "render", fake_render)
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


def ctx(data=None):
    return SimpleNamespace(user_data=data or {}, bot=None,
                           application=None)


def photos(n, start=0):
    return [{"type": "photo", "file_id": f"f{i}",
             "file_unique_id": f"u{i}", "caption": ""}
            for i in range(start, start + n)]


def batch_ctx(items):
    return ctx({"batch_items": items,
                "channel": {"id": "ch1", "title": "قناة الاختبار",
                            "added_by": UID, "chat_id": -2001},
                "batch_interval": 1,
                "batch_start": datetime.now(timezone.utc)
                + timedelta(days=1)})


class FakeApp:
    def __init__(self):
        self.sent = []
        outer = self

        class FakeBot:
            async def send_message(self, uid, text,
                                   reply_markup=None):
                outer.sent.append((uid, text, reply_markup))

            async def get_file(self, file_id):
                return SimpleNamespace(
                    download_as_bytearray=lambda: _bytes())

        self.bot = FakeBot()


async def _bytes():
    return bytearray(b"img")


# ---------------------------------------------------------- case 1
def test_case1_15_photos_limit_10_ar(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    c = batch_ctx(photos(15))
    asyncio.run(bot.batch_create(make_update(), c))
    # Choice screen, nothing scheduled silently.
    assert fresh.list("posts") == []
    assert "15" in seen[-1][0] and "10" in seen[-1][0]
    assert "يقدر يتنفذ الآن: 10" in seen[-1][0]
    assert "بينتظر: 5" in seen[-1][0]
    asyncio.run(bot.overflow_batch_confirm(make_update(), c))
    assert bot.pending_count(UID) == 10
    queue = fresh.list("limit_queue")
    assert len(queue) == 1 and len(queue[0]["payload"]["items"]) == 5
    # Queued draft consumes no scheduled-post limit.
    assert bot.posts_capacity_left(UID) == 0
    # Promotion with no capacity: nothing moves, nothing doubles.
    app = FakeApp()
    asyncio.run(bot.promote_limit_queue(app))
    assert bot.pending_count(UID) == 10
    # Five publish -> capacity frees -> queue schedules the rest.
    for post in fresh.list("posts")[:5]:
        post["status"] = "published"
        fresh.put("posts", post["id"], post)
    asyncio.run(bot.promote_limit_queue(app))
    assert bot.pending_count(UID) == 10
    assert len(fresh.list("posts")) == 15
    assert fresh.list("limit_queue") == []
    # Second promotion never re-executes.
    asyncio.run(bot.promote_limit_queue(app))
    assert len(fresh.list("posts")) == 15


def test_case1_15_photos_limit_10_en(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch, lang="en")
    c = batch_ctx(photos(15))
    asyncio.run(bot.batch_create(make_update(), c))
    assert "Can run now: 10" in seen[-1][0]
    assert "Would wait: 5" in seen[-1][0]
    assert "Nothing has run yet" in seen[-1][0]


# ---------------------------------------------------------- case 2
def test_case2_captions_15_balance_10_pack_while_waiting(
        tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    # Free monthly balance is 10: captions for 15 photos.
    c = ctx({"ai_cap_items": photos(15),
             "ai_cap_channel": {"id": "ch1"}})
    asyncio.run(bot.ai_captions_generate(make_update(), c))
    assert "يقدر يتنفذ الآن: 10" in seen[-1][0]
    assert bot.ai_credits_used_month(UID) == 0  # nothing charged

    async def fake_download(context, file_id, kind="photo"):
        return ("image/jpeg", b"img")
    monkeypatch.setattr(bot, "_download_photo", fake_download)
    monkeypatch.setattr(
        ai_assistant, "call_gemini_captions",
        lambda images, lang: [f"وصف {i}" for i in range(len(images))])
    asyncio.run(bot.overflow_captions_confirm(make_update(), c))
    assert bot.ai_credits_used_month(UID) == 10  # only what ran
    queue = fresh.list("limit_queue")
    assert len(queue) == 1
    assert len(queue[0]["payload"]["items"]) == 5
    # Buy a pack while waiting -> promotion captions the rest.
    assert bot.grant_addon(UID, "ai100", "charge_test_1")
    app = FakeApp()
    asyncio.run(bot.promote_limit_queue(app))
    assert fresh.list("limit_queue") == []
    assert app.sent and "وصف" in app.sent[-1][1]
    # Total charged across both runs: exactly 15, never twice.
    assert bot.ai_credits_used_month(UID) == 15
    asyncio.run(bot.promote_limit_queue(app))
    assert bot.ai_credits_used_month(UID) == 15


# ---------------------------------------------------------- case 3
def test_case3_25_requests_balance_20(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch, lang="en")
    # Balance 20 = free monthly 10 + bought/invite balance 10.
    fresh.put("addons", str(UID), {
        "id": str(UID), "user_id": UID, "ai_balance": 10,
        "posts_balance": 0, "extra_channels": 0, "purchases": []})
    assert bot.ai_credits_remaining(UID) == 20
    plan = {"action": "create_posts",
            "posts": [{"text": f"post {i}", "day_offset": i, "time": "20:00"} for i in range(25)]}
    c = ctx({"overflow_pending": {
        "kind": "plan", "plan": plan, "cost": 25,
        "request_text": "25 posts", "lang": "en"}})
    asyncio.run(bot.overflow_plan_confirm(make_update(), c))
    assert bot.ai_credits_used_month(UID) == 20  # only what ran
    queue = fresh.list("limit_queue")
    assert len(queue) == 1
    assert queue[0]["payload"]["cost"] == 5
    assert len(queue[0]["payload"]["plan"]["posts"]) == 5
    # Draft consumes no balance while waiting.
    assert bot.ai_credits_remaining(UID) == 0
    # Resume while still short: draft is kept, not lost.
    asyncio.run(bot.overflow_resume(
        make_update(), ctx(), queue[0]["id"]))
    assert len(fresh.list("limit_queue")) == 1
    assert bot.ai_credits_used_month(UID) == 20
    # Pack bought -> promotion notifies, resume runs the rest.
    assert bot.grant_addon(UID, "ai100", "charge_test_2")
    app = FakeApp()
    asyncio.run(bot.promote_limit_queue(app))
    assert app.sent
    asyncio.run(bot.overflow_resume(
        make_update(), ctx(), queue[0]["id"]))
    assert fresh.list("limit_queue") == []
    assert bot.ai_credits_used_month(UID) == 25
    # Resuming again does nothing (no double execution/charge).
    asyncio.run(bot.overflow_resume(
        make_update(), ctx(), queue[0]["id"]))
    assert bot.ai_credits_used_month(UID) == 25


# ---------------------------------------------------------- case 4
def test_case4_balance_finished_midweek_ar_en(tmp_path,
                                              monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    now_local = bot.core.now_tz("Asia/Riyadh")
    monthly = limit_overflow.next_monthly_reset(now_local)
    daily = limit_overflow.next_daily_reset(now_local)
    for lang in ("ar", "en"):
        text = limit_overflow.exhausted_text(
            lang,
            bot.core.format_dt(daily, "Asia/Riyadh", lang),
            bot.core.format_dt(monthly, "Asia/Riyadh", lang),
            daily_left=False)
        assert f"{monthly:%Y-%m-%d}" in text
        assert f"{daily:%Y-%m-%d}" in text
    ar = limit_overflow.exhausted_text("ar", "x", "y")
    assert "الأزرار" in ar and "الجدولة اليدوية" in ar
    assert "تبقى تنشر" in ar
    en = limit_overflow.exhausted_text("en", "x", "y")
    assert "buttons" in en and "manual" in en
    # Screen carries pack + upgrade buttons.
    asyncio.run(bot.show_exhausted(make_update(), ctx(), "ar",
                                   daily_left=False))
    markup = seen[-1][1]
    callbacks = [b.callback_data for row in markup.inline_keyboard
                 for b in row]
    assert "addons" in callbacks and "plans" in callbacks
    assert f"{monthly:%Y-%m-%d}" in seen[-1][0]


# ------------------------------------------------------- security
def test_parallel_batches_never_exceed_limit(tmp_path,
                                             monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    c1, c2 = batch_ctx(photos(10)), batch_ctx(photos(10, 100))

    async def both():
        await asyncio.gather(
            bot.batch_create(make_update(), c1),
            bot.batch_create(make_update(), c2))
    asyncio.run(both())
    # One batch of 10 scheduled; the other got the choice screen.
    assert bot.pending_count(UID) == 10
    assert len(fresh.list("posts")) == 10


def test_parallel_reserve_is_atomic(tmp_path, monkeypatch):
    setup_bot(tmp_path, monkeypatch)

    async def race():
        results = await asyncio.gather(*[
            bot._reserve("ai", UID, 10,
                         lambda: bot.ai_credits_remaining(UID))
            for _ in range(5)])
        return results
    results = asyncio.run(race())
    assert results.count(True) == 1
    bot._release("ai", UID, 10)


def test_resume_other_users_draft_refused(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    doc = bot.queue_limit_overflow(999999, "request_draft", {
        "plan": {"action": "create_posts",
                 "posts": [{"text": "x", "day_offset": 0, "time": "20:00"}]},
        "cost": 1, "lang": "ar"})
    asyncio.run(bot.overflow_resume(make_update(), ctx(), doc["id"]))
    assert len(fresh.list("limit_queue")) == 1
    assert bot.ai_credits_used_month(UID) == 0


def test_queued_batch_channel_deleted_never_schedules(
        tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    bot.queue_limit_overflow(UID, "batch", {
        "items": photos(3),
        "channel": {"id": "gone", "title": "x", "chat_id": -1},
        "interval": 1, "start": bot.core.iso(
            datetime.now(timezone.utc) + timedelta(days=1))})
    app = FakeApp()
    asyncio.run(bot.promote_limit_queue(app))
    assert fresh.list("posts") == []
    assert fresh.list("limit_queue") == []
    assert app.sent  # user told why


def test_renewal_during_execution_charges_once(tmp_path,
                                               monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    # Balance 10 this month; captions for 10 run while the month
    # rolls over mid-execution.  Charge lands once, in the new
    # month, and never exceeds what ran.
    real_now = bot.core.now_tz
    calls = {"n": 0}

    def rolling_now(tz_name="Asia/Riyadh"):
        calls["n"] += 1
        base = real_now(tz_name)
        if calls["n"] > 3:  # execution crosses into next month
            return limit_overflow.next_monthly_reset(base) \
                + timedelta(hours=1)
        return base
    monkeypatch.setattr(bot.core, "now_tz", rolling_now)

    async def fake_download(context, file_id, kind="photo"):
        return ("image/jpeg", b"img")
    monkeypatch.setattr(bot, "_download_photo", fake_download)
    monkeypatch.setattr(
        ai_assistant, "call_gemini_captions",
        lambda images, lang: ["وصف"] * len(images))
    c = ctx({"ai_cap_items": photos(10),
             "ai_cap_channel": {"id": "ch1"}})
    asyncio.run(bot.ai_captions_generate(make_update(), c))
    total = sum(int(d.get("credits") or 0)
                for d in fresh.list("ai_usage")
                if len(str(d.get("day") or "")) == 7)
    assert total == 10
    assert bot._reserved("ai", UID) == 0
