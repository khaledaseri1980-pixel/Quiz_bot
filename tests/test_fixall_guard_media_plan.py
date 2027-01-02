"""Fix-all (full-audit-1) guard/media/plan regressions.

A discussion guardian (or deputy/owner) whose Telegram
adminship was removed must not delete/ban/restrict/publish
rules/announce until the hourly recheck; media success must
not count the daily slot twice; a stale plan cost must not
charge the next confirmation; revived deferred posts must not
overlap; a follower is view-only; duplicated staff records
resolve most-restrictively, not first-wins.
"""
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import group_commands as gc
import jabal_actions as jb
import media_caption
import pending_state
import plan_freeze

OWNER, MANAGER, GUARD, EDITOR, VIEWER = 10, 20, 30, 40, 50
CHAT, GROUP = -1001, -2002


class FakeStore:
    def __init__(self):
        self.data = {}

    def list(self, name):
        return list(self.data.get(name, {}).values())

    def get(self, name, doc_id):
        return self.data.get(name, {}).get(str(doc_id))

    def put(self, name, doc_id, doc):
        self.data.setdefault(name, {})[str(doc_id)] = doc

    def delete(self, name, doc_id):
        self.data.get(name, {}).pop(str(doc_id), None)


class FakeBot:
    """members: {(chat_id, user_id): (status, can_post)}."""

    def __init__(self, members=None, explode=False):
        self.members = members or {}
        self.explode = explode
        self.member_calls = []
        self.sent, self.deleted, self.banned = [], [], []
        self.restricted, self.pinned = [], []

    async def get_chat_member(self, chat_id, user_id):
        self.member_calls.append((chat_id, user_id))
        if self.explode:
            raise RuntimeError("telegram down")
        status, can_post = self.members.get(
            (chat_id, user_id), ("member", None))
        return SimpleNamespace(status=status,
                               can_post_messages=can_post)

    async def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text))
        return SimpleNamespace(message_id=99)

    async def pin_chat_message(self, chat_id, message_id):
        self.pinned.append((chat_id, message_id))

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))

    async def ban_chat_member(self, chat_id, user_id,
                              until_date=None):
        self.banned.append((chat_id, user_id))

    async def unban_chat_member(self, chat_id, user_id,
                                only_if_banned=False):
        pass

    async def restrict_chat_member(self, chat_id, user_id,
                                   permissions=None, until_date=None):
        self.restricted.append((chat_id, user_id))


def admin(*uids, chat=CHAT):
    return {(chat, uid): ("administrator", True) for uid in uids}


def make_env(bot=None, staff=None, **ch_kw):
    jb._ADMIN_PROOF.clear()
    jb._ADMIN_LOCKS.clear()
    store = FakeStore()
    ch = {"id": "ch1", "chat_id": CHAT, "title": "قناة",
          "added_by": OWNER, "discussion_group_id": GROUP,
          "group_cmd_mode": "both", "protection_on": True,
          "staff": staff if staff is not None else [
              {"user_id": MANAGER, "rank": "manager",
               "access_ok": True},
              {"user_id": GUARD, "rank": "supervisor",
               "access_ok": True},
              {"user_id": EDITOR, "rank": "editor",
               "access_ok": True},
              {"user_id": VIEWER, "rank": "viewer",
               "access_ok": True}]}
    ch.update(ch_kw)
    store.put("channels", "ch1", ch)
    rendered = []

    async def render(update, context, text, reply_markup=None):
        rendered.append((text, reply_markup))

    async def deny(update, context):
        rendered.append(("DENY", None))

    B = SimpleNamespace(
        store=store, render=render, deny=deny,
        user_role=lambda uid: "owner" if uid == 1 else "viewer",
        user_plan=lambda uid: "pro",
        user_language=lambda uid: "ar",
        get_user_settings=lambda uid: {},
        styled_text=lambda title, body, settings=None: title + body,
        channels=lambda: store.list("channels"),
        is_banned=lambda uid: False, OWNER_IDS={1},
        owner_users_data=lambda: [])
    bot = bot or FakeBot()
    return B, store, bot, rendered


def update(uid):
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=uid, username="u"),
        effective_chat=SimpleNamespace(id=uid), message=None)


def ctx(bot, user_data=None):
    return SimpleNamespace(bot=bot, user_data=user_data or {})


def run(coro):
    return asyncio.run(coro)


def callbacks(rendered):
    out = []
    for _text, markup in rendered:
        if markup is not None:
            out += [b.callback_data for row in markup.inline_keyboard
                    for b in row if b.callback_data]
    return out


# ------------------------------------------------------- fresh guard
def test_removed_guardian_cannot_publish_rules_and_is_suspended():
    B, store, bot, _ = make_env(FakeBot(admin(OWNER, MANAGER)))
    run(jb.publish_rules(B, update(GUARD), ctx(bot), "ch1"))
    assert [c for c, _t in bot.sent if c == CHAT] == []
    entry = next(e for e in store.get("channels", "ch1")["staff"]
                 if e["user_id"] == GUARD)
    assert entry["access_ok"] is False  # persisted at once


def test_guardian_admin_publishes_rules_live_checked_each_time():
    B, store, bot, _ = make_env(
        FakeBot(admin(OWNER, MANAGER, GUARD)))
    run(jb.publish_rules(B, update(GUARD), ctx(bot), "ch1"))
    assert [c for c, _t in bot.sent if c == CHAT] == [CHAT]
    # Removed a second later: final publish bypasses the cache.
    bot.members[(CHAT, GUARD)] = ("member", None)
    run(jb.publish_rules(B, update(GUARD), ctx(bot), "ch1"))
    assert [c for c, _t in bot.sent if c == CHAT] == [CHAT]


def test_fresh_proof_cache_short_and_fail_closed_on_error():
    B, store, bot, _ = make_env(FakeBot(admin(GUARD)))
    ch = store.get("channels", "ch1")
    for _ in range(3):
        ok, _ = run(jb.verify_actor_fresh(B, bot, ch, GUARD))
        assert ok
    assert bot.member_calls == [(CHAT, GUARD)]  # one live call
    # Proof expiry is short; after it, removal is seen.
    for key in list(jb._ADMIN_PROOF):
        jb._ADMIN_PROOF[key] = (0, True)
    bot.members[(CHAT, GUARD)] = ("member", None)
    ok, _ = run(jb.verify_actor_fresh(B, bot, ch, GUARD))
    assert not ok
    # Telegram unreachable: doubt refuses, never assumes.
    B2, store2, bot2, _ = make_env(FakeBot(explode=True))
    ok, _ = run(jb.verify_actor_fresh(
        B2, bot2, store2.get("channels", "ch1"), GUARD))
    assert not ok
    # Editor is a bot-internal grant: no Telegram proof needed.
    ok, _ = run(jb.verify_actor_fresh(B2, bot2, ch, EDITOR))
    assert ok and bot2.member_calls == [(CHAT, GUARD)]


def test_ensure_channel_access_checks_actor_only():
    B, store, bot, _ = make_env(FakeBot(admin(MANAGER)))
    ch = store.get("channels", "ch1")
    ok, _ = run(jb.ensure_channel_access(
        B, bot, ch, MANAGER, "manage_channels"))
    assert ok
    assert bot.member_calls == [(CHAT, MANAGER)]


def group_update(text, actor, target=99):
    reply = SimpleNamespace(
        message_id=49, text="سبام",
        from_user=SimpleNamespace(id=target, first_name="مخالف",
                                  last_name="", is_bot=False))
    msg = SimpleNamespace(
        text=text, caption="", message_id=50,
        chat=SimpleNamespace(id=GROUP, type="supergroup"),
        from_user=SimpleNamespace(id=actor, first_name="مشرف",
                                  is_bot=False),
        reply_to_message=reply, new_chat_members=[],
        is_automatic_forward=False, photo=None, entities=[],
        caption_entities=[])
    return SimpleNamespace(
        message=msg,
        effective_user=SimpleNamespace(id=actor, username="g"))


def test_removed_guardian_group_delete_refused_admin_allowed():
    B, store, bot, _ = make_env(FakeBot(admin(OWNER, MANAGER)))
    ch = store.get("channels", "ch1")
    assert run(gc.handle(B, group_update("/حذف", GUARD),
                         ctx(bot), ch))
    assert bot.deleted == []
    B, store, bot, _ = make_env(FakeBot(admin(OWNER, GUARD)))
    ch = store.get("channels", "ch1")
    assert run(gc.handle(B, group_update("/حذف", GUARD),
                         ctx(bot), ch))
    assert bot.deleted == [(GROUP, 49)]


def test_ban_confirmation_rechecks_adminship_live():
    B, store, bot, _ = make_env(FakeBot(admin(OWNER, MANAGER)))
    ch = store.get("channels", "ch1")
    assert run(gc.handle(B, group_update("/حظر احتيال", MANAGER),
                         ctx(bot), ch))
    pending = store.list("group_cmd_pending")[0]
    assert bot.banned == []
    # Removed between preview and confirmation tap.
    bot.members[(CHAT, MANAGER)] = ("member", None)
    run(gc.on_callback(B, update(MANAGER), ctx(bot),
                       f"jb:gcmd_do:{pending['id']}"))
    assert bot.banned == []


def test_stale_protect_toggle_button_refused_for_removed_guardian():
    B, store, bot, _ = make_env(FakeBot(admin(OWNER)))
    run(jb.on_callback(B, update(GUARD), ctx(bot),
                       "jb:protect_toggle:ch1:lock_links"))
    assert not store.get("channels", "ch1").get("lock_links")


def test_multi_announce_only_where_adminship_proven():
    B, store, bot, rendered = make_env(FakeBot(admin(OWNER)))
    store.put("channels", "ch2", {
        "id": "ch2", "chat_id": -1002, "title": "ثانية",
        "added_by": OWNER, "staff": [
            {"user_id": MANAGER, "rank": "manager",
             "access_ok": True}]})
    bot.members[(-1002, MANAGER)] = ("administrator", True)
    context = ctx(bot, {"jb_multi_pending": {
        "action": "announce", "text": "إعلان",
        "channels": ["ch1", "ch2"]}})
    run(jb.multi_execute(B, update(MANAGER), context))
    assert [c for c, _t in bot.sent if c in (CHAT, -1002)] == [-1002]
    assert "تخطيتها" in rendered[-1][0]


def test_global_ban_removed_owner_blacklists_nothing():
    B, store, bot, _ = make_env(FakeBot())
    run(jb.do_global_ban(B, update(OWNER), ctx(bot), target_id=99))
    assert bot.banned == [] and store.list("blacklist") == []


# ------------------------------------------------------------- viewer
def test_viewer_is_view_only():
    B, store, bot, rendered = make_env(FakeBot(admin(OWNER)))
    store.put("staff_log", "s1", {
        "id": "s1", "channel_doc": "ch1", "actor_id": MANAGER,
        "action": "حظر", "detail": "سر", "at": "2027-01-01"})
    store.put("posts", "p1", {
        "id": "p1", "channel_doc": "ch1", "status": "pending",
        "text": "منشور غير منشور", "caption": "سر مجدول",
        "scheduled_at": "2027-01-03T20:00:00+00:00"})
    store.put("shared_drafts", "d1", {
        "id": "d1", "channel_doc": "ch1", "status": "pending",
        "text": "مسودة سرية"})
    for coro in (
            jb.show_staff_log(B, update(VIEWER), ctx(bot), "ch1"),
            jb.show_inspect(B, update(VIEWER), ctx(bot), "ch1"),
            jb.show_archive(B, update(VIEWER), ctx(bot), "ch1"),
            jb.show_door(B, update(VIEWER), ctx(bot),
                         "publish", "ch1"),
            jb.show_drafts(B, update(VIEWER), ctx(bot)),
            jb.show_unified(B, update(VIEWER), ctx(bot)),
            jb.show_ranks(B, update(VIEWER), ctx(bot), "ch1")):
        run(coro)
    text = "\n".join(t for t, _m in rendered)
    for secret in ("سر", "منشور غير منشور", "مسودة سرية",
                   str(OWNER), str(MANAGER), str(GROUP)):
        assert secret not in text, secret
    # Dashboard: counts only, no doors into action screens.
    rendered.clear()
    run(jb.show_dashboard(B, update(VIEWER), ctx(bot), "ch1"))
    assert "عرض فقط" in rendered[-1][0]
    assert not any(c.startswith("jb:door")
                   for c in callbacks(rendered))
    # Draft proposal is beyond view-only.
    context = ctx(bot)
    run(jb.on_callback_extra(B, update(VIEWER), context,
                             "jb:draft_add"))
    assert "state" not in context.user_data


def test_duplicate_staff_most_restrictive_wins_not_first():
    def ch(staff):
        return {"id": "ch1", "added_by": OWNER, "staff": staff}
    both = [{"user_id": 60, "rank": "manager", "access_ok": True},
            {"user_id": 60, "rank": "viewer", "access_ok": True}]
    assert jb.staff_rank(ch(both), 60) == "viewer"
    assert jb.staff_rank(ch(both[::-1]), 60) == "viewer"
    suspended = [{"user_id": 60, "rank": "manager",
                  "access_ok": True},
                 {"user_id": 60, "rank": "manager",
                  "access_ok": False}]
    assert jb.staff_rank(ch(suspended), 60) is None
    assert len(jb.staff_of(ch(both))) == 1
    invalid = [{"user_id": 60, "rank": "manager"},
               {"user_id": 60, "rank": "bogus"}]
    assert jb.staff_rank(ch(invalid), 60) is None


# -------------------------------------------------------------- media
def test_media_success_record_counts_daily_once():
    # Daily slot was reserved before the model call; the success
    # record must not count it a second time.
    kwargs = media_caption.success_record_kwargs(3, "video")
    assert kwargs == {"credits": 3,
                      "feature": "media_caption_video",
                      "count_daily": False}
    # Restored/forged kinds cannot inject a feature key.
    assert media_caption.success_record_kwargs(
        -5, "x;drop")["feature"] == "media_caption_media"
    assert media_caption.success_record_kwargs(-5, "pdf")[
        "credits"] == 0


# -------------------------------------------------------- stale plan
def test_stale_plan_cost_never_rides_to_next_plan():
    data = {"ai_plan_cost": 7, "ai_plan_feature": "publish",
            "ai_last_cost": 7}
    assert pending_state.sanitize_plan_cost(data)
    assert data == {}
    # Side path arms an already-charged/free plan: cost is 0.
    pending_state.arm_plan(data, {"action": "publish"}, cost=0)
    assert data["ai_plan_cost"] == 0
    assert "ai_plan_feature" not in data
    # Corrupt costs are bounded, never negative (balance minting).
    data = {"ai_plan": {"action": "x"}, "ai_plan_cost": -50,
            "ai_plan_feature": "bad feature!"}
    pending_state.sanitize_plan_cost(data)
    assert data["ai_plan_cost"] == 0
    assert "ai_plan_feature" not in data


def test_pending_restore_drops_orphan_and_expired_cost():
    pending_state._seen.clear()
    store = FakeStore()
    payload = {"ai_media_pending": {"content": {}},
               "ai_plan_cost": 9, "ai_last_cost": 9}
    store.put(pending_state.COLLECTION, "77", {
        "id": "77", "data": json.dumps(payload),
        "saved_at": time.time()})
    data = {}
    assert pending_state.begin(store, 77, data)
    assert "ai_plan_cost" not in data
    # Expired plan restores without its cost.
    pending_state._seen.clear()
    payload = {"ai_plan": {"action": "publish"},
               "ai_plan_cost": 9, "_plan_age": 10_000}
    store.put(pending_state.COLLECTION, "78", {
        "id": "78", "data": json.dumps(payload),
        "saved_at": time.time()})
    data = {}
    assert pending_state.begin(store, 78, data)
    assert data["ai_plan"] and "ai_plan_cost" not in data


def test_orphan_receipt_returned_for_caller_refund():
    data = {"ai_charge_receipt": {"credits": 2}}
    assert pending_state.orphan_receipt(data) == {"credits": 2}
    assert data == {}
    waiting = {"ai_plan": {"action": "x"},
               "ai_charge_receipt": {"credits": 2}}
    assert pending_state.orphan_receipt(waiting) is None
    assert "ai_charge_receipt" in waiting


# ------------------------------------------------- deferred overlaps
NOW = datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc)


def post(pid, when, channel="c1", creator=7):
    return {"id": pid, "status": "pending",
            "channel_doc": channel, "created_by": creator,
            "scheduled_at": when, "created_at": when}


def test_revived_posts_do_not_overlap_channel_or_busy():
    overdue = "2027-01-01T20:00:00+00:00"
    # Two creators, same channel, same frozen moment.
    posts = [post("a", overdue, creator=7),
             post("b", overdue, creator=8),
             post("c", "2027-01-02T20:00:00+00:00", creator=7)]
    busy = [post("busy", "2027-01-10T12:05:00+00:00")]
    out = plan_freeze.revived_times(posts, NOW, busy)
    times = sorted(out.values())
    assert all(b - a >= timedelta(minutes=5)
               for a, b in zip(times, times[1:]))
    assert all(abs(t - datetime(2027, 1, 10, 12, 5,
                                 tzinfo=timezone.utc))
               >= timedelta(minutes=5) for t in times)
    assert out["c"] - out["a"] >= timedelta(days=1)
    # Different channels may share a minute.
    posts = [post("a", overdue, channel="c1"),
             post("b", overdue, channel="c2")]
    out = plan_freeze.revived_times(posts, NOW)
    assert out["a"] == out["b"]


def test_overlap_report_names_conflicts_without_guessing():
    posts = [post("a", "2027-01-10T12:05:00+00:00"),
             post("b", "2027-01-10T12:06:00+00:00"),
             post("a", "2027-01-11T12:05:00+00:00"),
             post("bad", "not-a-date")]
    busy = [post("busy", "2027-01-10T12:05:00+00:00")]
    report = plan_freeze.overlap_report(posts, busy)
    kinds = {(r["kind"], r["post_id"]) for r in report}
    assert ("overlap", "b") in kinds
    assert ("duplicate_id", "a") in kinds
    assert ("unparseable", "bad") in kinds
    assert ("busy_overlap", "a") in kinds
    # Unparseable posts are reported, never assigned a time.
    out = plan_freeze.revived_times(posts, NOW, busy)
    assert "bad" not in out
