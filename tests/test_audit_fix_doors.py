"""Audit fixes: conditional bulk writes, stale input, flow
parents, compound guards, group panel record/rate limit, and
safe unban permissions."""
import asyncio
import copy
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
import button_doors as bd
import core
import group_commands as gc
import test_button_doors as tb
from telegram import ChatPermissions


class TransactStore(tb.FakeStore):
    """Store with atomic transact_docs; ``flip`` simulates the
    scheduler publishing a post while the write is in flight."""

    def __init__(self):
        super().__init__()
        self.flip = None

    def transact_docs(self, keys, fn):
        if self.flip:
            doc = self.data["posts"][self.flip]
            doc["status"] = "published"
            self.flip = None
        current = {}
        for collection, doc_id in keys:
            doc = self.data.get(collection, {}).get(str(doc_id))
            current[(collection, str(doc_id))] = copy.deepcopy(doc)
        updates, result = fn(current)
        for (collection, doc_id), doc in (updates or {}).items():
            if doc is None:
                self.data.get(collection, {}).pop(str(doc_id), None)
            else:
                self.data.setdefault(collection, {})[str(doc_id)] = doc
        return result


class RaceStore(tb.FakeStore):
    """No transactions: flips a post to published on the second
    armed re-read, i.e. between verify and write."""

    def __init__(self):
        super().__init__()
        self.armed = False
        self.reads = 0

    def get(self, name, doc_id):
        doc = super().get(name, doc_id)
        if self.armed and name == "posts" and doc is not None:
            self.reads += 1
            if self.reads == 2:
                doc = dict(doc, status="published")
                self.data[name][str(doc_id)] = doc
        return copy.deepcopy(doc) if doc else None


def _sel_ctx(action, ids, **kw):
    c = tb.ctx()
    c.user_data["bd_sel"] = {"token": "tok", "action": action,
                             "ids": ids, **kw}
    return c


def test_sel_shift_does_not_revive_published_during_write():
    store = TransactStore()
    tb.channel(store)
    tb.post(store, "p1", hours=24)
    tb.post(store, "p2", hours=48)
    before = store.get("posts", "p2")["scheduled_at"]
    B = tb.make_B(store)
    store.flip = "p2"  # scheduler publishes p2 mid-write
    asyncio.run(bd.sel_execute(
        B, tb.upd(), _sel_ctx("shift", ["p1", "p2"], hours=2), "tok"))
    p2 = store.get("posts", "p2")
    assert p2["status"] == "published"
    assert p2["scheduled_at"] == before
    assert store.get("posts", "p1")["status"] == "pending"
    assert "تخطيت 1" in B.rendered[-1][0]


def test_sel_delete_and_publish_skip_raced_posts():
    store = TransactStore()
    tb.channel(store)
    tb.post(store, "p1", hours=24)
    tb.post(store, "p2", hours=48)
    B = tb.make_B(store)
    store.flip = "p2"
    asyncio.run(bd.sel_execute(
        B, tb.upd(), _sel_ctx("delete", ["p1", "p2"]), "tok"))
    assert B.trashed == ["p1"]
    assert store.get("posts", "p2")["status"] == "published"

    store = TransactStore()
    tb.channel(store)
    tb.post(store, "p1", hours=24)
    tb.post(store, "p2", hours=48)
    B = tb.make_B(store)
    store.flip = "p2"
    asyncio.run(bd.sel_execute(
        B, tb.upd(), _sel_ctx("publish", ["p1", "p2"]), "tok"))
    assert B.published == ["p1"]
    assert store.get("posts", "p2")["status"] == "published"


def test_conditional_fallback_rereads_before_each_write():
    store = RaceStore()
    tb.channel(store)
    tb.post(store, "p1", hours=24)
    B = tb.make_B(store)
    posts = [copy.deepcopy(store.get("posts", "p1"))]
    store.armed = True
    written, skipped = asyncio.run(bd._conditional_posts(
        B, posts, lambda d: {**d, "caption": "جديد"}))
    assert written == [] and skipped == 1
    assert store.get("posts", "p1")["status"] == "published"
    assert store.get("posts", "p1").get("caption") != "جديد"


def test_compound_steps_skip_raced_post():
    for kind, extra in (("shift", {"hours": 2}),
                        ("delete", {}), ("publish", {}),
                        ("caption", {"caption": "وصف"})):
        store = TransactStore()
        tb.channel(store)
        tb.post(store, "p1", hours=24)
        B = tb.make_B(store)
        c = tb.ctx()
        c.user_data["bd_comp"] = {
            "token": "tok", "draft": {},
            "steps": [{"kind": kind, "post_id": "p1",
                       "label": "منشور", **extra}]}
        store.flip = "p1"
        asyncio.run(bd.compound_execute(B, tb.upd(), c, "tok"))
        assert store.get("posts", "p1")["status"] == "published", kind
        assert not B.trashed and not B.published, kind
        assert "لم يتم" in B.rendered[-1][0], kind


def test_menu_open_clears_stale_input_state():
    store = tb.FakeStore()
    tb.channel(store)
    B = tb.make_B(store)
    for menu in ("bd:home", "bd:content", "bd:publish",
                 "bd:audience", "bd:sched", "bd:compound",
                 "bd:numbers", "bd:shortcuts", "bd:group",
                 "bd:filter", "bd:media", "bd:lastpost"):
        c = tb.ctx()
        asyncio.run(bd.on_callback(B, tb.upd(), c,
                                   "bd:flow:write_post"))
        assert c.user_data.get("state") == "bd_input"
        asyncio.run(bd.on_callback(B, tb.upd(), c, menu))
        assert "state" not in c.user_data, menu
        assert "bd" not in c.user_data, menu
        # A following plain message is not eaten by the old form.
        assert not asyncio.run(
            bd.on_state(B, tb.upd(), c, "نص عادي")), menu
    assert not B.requests


def test_flow_back_parent_menus():
    expected = {}
    for key in ("write_post", "many_posts", "month_plan",
                "seasonal", "series", "daily_rephrase",
                "two_versions", "weekly_digest", "welcome",
                "stronger_title", "shorten", "rewrite_pending",
                "merge", "reorder", "quote_image", "style_caption",
                "analyze", "ideas", "daily_suggestion",
                "comment_reply", "translate_text",
                "classify_library", "review_post", "recycle",
                "repeat_published", "set_caption",
                "reschedule_one", "stronger_last"):
        expected[key] = "bd:content"
    for key in ("conditional", "two_options", "celebration",
                "vacation", "event", "poll", "reminder",
                "signature", "pause", "resume", "announce_all",
                "copy_settings", "alerts", "low_alert",
                "silence_alert", "story"):
        expected[key] = "bd:publish"
    for key in ("contest", "contest_winner", "ad_price",
                "ad_profile", "compare", "best_time",
                "stats_export", "stats_format", "stats_section"):
        expected[key] = "bd:audience"
    for key in ("review_all", "hashtags_all", "copy_schedule",
                "translate_scheduled"):
        expected[key] = "bd:sched"
    for key, parent in expected.items():
        assert bd._flow_back(key) == parent, key
        assert key in bd.FLOWS, key


def test_compound_shift_to_past_and_empty_schedule_blocked():
    store = tb.FakeStore()
    tb.channel(store)
    tb.post(store, "p1", hours=2)
    B = tb.make_B(store)
    c = tb.ctx()
    asyncio.run(bd.on_callback(B, tb.upd(), c, "bd:compound"))
    asyncio.run(bd.on_callback(B, tb.upd(), c, "bd:cmpadd"))
    asyncio.run(bd.on_callback(B, tb.upd(), c, "bd:cmptype:shift"))
    asyncio.run(bd.on_callback(B, tb.upd(), c, "bd:cmppost:p1"))
    asyncio.run(bd.on_callback(B, tb.upd(), c, "bd:cmphours:-24"))
    assert c.user_data["bd_comp"]["steps"] == []
    assert "للماضي" in B.rendered[-1][0]

    # Restored step shifting into the past fails at execution too.
    c.user_data["bd_comp"] = {
        "token": "tok", "draft": {},
        "steps": [{"kind": "shift", "post_id": "p1", "hours": -24,
                   "label": "منشور"}]}
    before = store.get("posts", "p1")["scheduled_at"]
    asyncio.run(bd.compound_execute(B, tb.upd(), c, "tok"))
    assert store.get("posts", "p1")["scheduled_at"] == before
    assert "لم يتم" in B.rendered[-1][0]

    # Empty schedule text: re-prompt while typing, no step made.
    c = tb.ctx()
    c.user_data["bd_comp"] = {"steps": [], "draft": {
        "kind": "schedule", "channel_doc": "ch1",
        "purpose": "schedule_text"}}
    c.user_data["bd"] = {"flow": "__compound_text"}
    c.user_data["state"] = "bd_input"
    asyncio.run(bd.on_state(B, tb.upd(), c, "   "))
    assert c.user_data.get("state") == "bd_input"
    assert c.user_data["bd_comp"]["steps"] == []
    assert "فارغ" in B.rendered[-1][0]

    # Restored empty schedule step creates nothing.
    c.user_data["bd_comp"] = {
        "token": "tok", "draft": {},
        "steps": [{"kind": "schedule", "channel_doc": "ch1",
                   "text": "  ", "when": "بكرة 8 مساءً",
                   "label": "قناتي"}]}
    asyncio.run(bd.compound_execute(B, tb.upd(), c, "tok"))
    assert store.list("posts") and \
        all(p["id"] == "p1" for p in store.list("posts"))
    assert "لم يتم" in B.rendered[-1][0]


def test_compound_preview_shows_appointment():
    store = tb.FakeStore()
    tb.channel(store)
    tb.post(store, "p1", hours=24)
    B = tb.make_B(store)
    c = tb.ctx()
    c.user_data["bd_comp"] = {"steps": [
        {"kind": "schedule", "channel_doc": "ch1",
         "channel_title": "قناتي", "label": "قناتي",
         "text": "منشور جديد", "when": "بكرة 8 مساءً"},
        {"kind": "shift", "post_id": "p1", "hours": 2,
         "label": "منشور"}], "draft": {}}
    asyncio.run(bd.compound_preview(B, tb.upd(), c))
    text = B.rendered[-1][0]
    assert "الموعد: بكرة 8 مساءً" in text
    assert "منشور جديد" in text
    assert "الموعد الجديد:" in text


def _panel_update(uid, chat_id):
    reply = SimpleNamespace(
        message_id=49, text="سبام",
        from_user=SimpleNamespace(id=99, first_name="مخالف",
                                  is_bot=False))
    msg = SimpleNamespace(
        message_id=50, text="إجراءات",
        chat=SimpleNamespace(id=chat_id, type="supergroup"),
        from_user=SimpleNamespace(id=uid, is_bot=False),
        reply_to_message=reply)
    return SimpleNamespace(
        message=msg, edited_message=None,
        effective_user=SimpleNamespace(id=uid),
        effective_chat=SimpleNamespace(id=chat_id))


def test_group_panel_prefers_standalone_group_record():
    store = tb.FakeStore()
    # Channel linking the group as discussion comes first and has
    # commands off; the standalone group record governs.
    tb.channel(store, "ch1", discussion_group_id=-2002,
               group_cmd_mode="off",
               staff=[{"user_id": 20, "rank": "manager"}])
    tb.channel(store, "grp1", chat_id=-2002, chat_type="supergroup",
               title="المجموعة", discussion_group_id=-2002,
               group_cmd_mode="both",
               staff=[{"user_id": 20, "rank": "viewer"}])
    B = tb.make_B(store)
    bot = AsyncMock()
    bot.send_message = AsyncMock(
        return_value=SimpleNamespace(message_id=1))
    c = tb.ctx(bot=bot)
    assert asyncio.run(bd.group_reply_panel(
        B, _panel_update(20, -2002), c))
    pending = [d for d in store.list("group_cmd_pending")
               if d.get("kind") == "bd_panel"]
    assert pending and pending[0]["channel_doc"] == "grp1"
    bot.send_message.assert_awaited()


def test_group_panel_rate_limited_for_viewer():
    store = tb.FakeStore()
    tb.channel(store, "grp9", chat_id=-9009,
               chat_type="supergroup", title="مجموعة",
               discussion_group_id=-9009, group_cmd_mode="both",
               staff=[{"user_id": 33, "rank": "viewer"}])
    B = tb.make_B(store)
    B.RATE_LIMITER = core.RateLimiter()
    bot = AsyncMock()
    bot.send_message = AsyncMock(
        return_value=SimpleNamespace(message_id=1))
    c = tb.ctx(bot=bot)
    for _ in range(9):
        assert asyncio.run(bd.group_reply_panel(
            B, _panel_update(33, -9009), c))
    assert bot.send_message.await_count == 5
    pending = [d for d in store.list("group_cmd_pending")
               if d.get("kind") == "bd_panel"]
    assert len(pending) == 5


def test_unban_permissions_are_safe_defaults():
    full = ChatPermissions(
        can_send_messages=True, can_send_audios=True,
        can_send_documents=True, can_send_photos=True,
        can_send_videos=True, can_send_video_notes=True,
        can_send_voice_notes=True, can_send_polls=True,
        can_send_other_messages=True,
        can_add_web_page_previews=True, can_invite_users=True,
        can_change_info=True, can_pin_messages=True,
        can_manage_topics=True)
    bot = SimpleNamespace(get_chat=AsyncMock(return_value=
                         SimpleNamespace(permissions=full)))
    perms = asyncio.run(gc._member_permissions(bot, -1))
    assert perms.can_send_messages is True
    assert perms.can_invite_users is False
    assert perms.can_change_info is False
    assert perms.can_pin_messages is False
    assert perms.can_manage_topics is False

    # A locked / media-off group stays that way for the member.
    locked = ChatPermissions(can_send_messages=False,
                             can_send_photos=False)
    bot = SimpleNamespace(get_chat=AsyncMock(return_value=
                         SimpleNamespace(permissions=locked)))
    perms = asyncio.run(gc._member_permissions(bot, -1))
    assert perms.can_send_messages is False
    assert perms.can_send_photos is False
    assert perms.can_send_polls is False

    # Unreadable defaults: plain member rights, no full bundle.
    async def boom(chat_id):
        raise RuntimeError("nope")
    perms = asyncio.run(gc._member_permissions(
        SimpleNamespace(get_chat=boom), -1))
    assert perms.can_send_messages is True
    assert perms.can_send_polls is False
    assert perms.can_invite_users is False
    assert perms.can_add_web_page_previews is False

    src = open(os.path.join(os.path.dirname(__file__), "..",
                            "group_commands.py"),
               encoding="utf-8").read()
    assert "can_invite_users=True" not in src


def test_flow_cancel_returns_to_parent_menu():
    store = tb.FakeStore()
    tb.channel(store)
    B = tb.make_B(store)
    c = tb.ctx()
    asyncio.run(bd.on_callback(B, tb.upd(), c,
                               "bd:flow:many_posts"))
    cancels = [d for _t, d in tb.buttons(B)
               if d.startswith("bd:cancel:")]
    assert cancels == ["bd:cancel:bd:content"]
    asyncio.run(bd.on_callback(B, tb.upd(), c, cancels[0]))
    assert "أدوات المحتوى" in B.rendered[-1][0]
    assert "state" not in c.user_data and "bd" not in c.user_data
