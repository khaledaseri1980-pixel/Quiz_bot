"""Button-speed fix: ack first, parallel prefetch, per-tap memo."""
import asyncio
import collections
import os
import sys
import time
from datetime import datetime, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot  # noqa: E402
import core  # noqa: E402
import store as store_module  # noqa: E402

OWNER = 424242
FREE = 7
NOW = datetime.now(timezone.utc)


class Counting:
    backend = "counting"

    def __init__(self, inner, delay=0.0):
        self.inner = inner
        self.delay = delay
        self.reads = collections.Counter()
        self.versions = inner.versions

    def get(self, c, i):
        self.reads[f"get:{c}"] += 1
        if self.delay:
            time.sleep(self.delay)
        return self.inner.get(c, i)

    def list(self, c):
        self.reads[f"list:{c}"] += 1
        if self.delay:
            time.sleep(self.delay)
        return self.inner.list(c)

    def put(self, c, i, d):
        return self.inner.put(c, i, d)

    def delete(self, c, i):
        return self.inner.delete(c, i)

    def put_many(self, c, d):
        return self.inner.put_many(c, d)

    def delete_many(self, c, i):
        return self.inner.delete_many(c, i)


def setup(tmp_path, monkeypatch, delay=0.0):
    inner = store_module.JsonStore(str(tmp_path / "d.json"))
    counting = Counting(inner, delay=delay)
    monkeypatch.setattr(bot, "store", counting)
    monkeypatch.setattr(bot, "OWNER_IDS", {OWNER})
    bot.invalidate_owner_snapshot()
    for uid in (OWNER, FREE):
        inner.put("users", str(uid), {
            "id": str(uid), "user_id": uid, "username": "u",
            "first_name": "U", "first_seen": core.iso(NOW),
            "last_seen": core.iso(NOW), "welcomed": True,
            "forced_verified_at": core.iso(NOW),
            "settings": dict(bot.DEFAULT_USER_SETTINGS)})
    for i in range(5):
        inner.put("channels", f"c{i}", {
            "id": f"c{i}", "chat_id": -1000 - i, "title": f"قناة{i}",
            "username": f"ch{i}", "added_by": FREE, "paused": False})
        inner.put("media", f"m{i}", {
            "id": f"m{i}", "added_by": FREE, "caption": f"وسيط{i}",
            "content": {"type": "photo"}})
        inner.put("posts", f"p{i}", {
            "id": f"p{i}", "channel_id": "c0", "created_by": FREE,
            "status": "pending", "scheduled_at": core.iso(NOW),
            "content": {"type": "text", "text": "x"}})
    captured = {}

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        captured["text"] = text
        captured["markup"] = reply_markup

    monkeypatch.setattr(bot, "render", fake_render)
    return counting, captured


def make_cb(uid, data):
    events = []

    class Query:
        message = SimpleNamespace(message_id=7, chat_id=uid)

        async def answer(self, *a, **kw):
            events.append("ack")

        async def edit_message_text(self, text, reply_markup=None):
            events.append("edit")
            return SimpleNamespace(message_id=7, chat_id=uid)

    q = Query()
    q.data = data
    update = SimpleNamespace(
        effective_user=SimpleNamespace(
            id=uid, username="u", first_name="U", language_code="ar"),
        effective_chat=SimpleNamespace(id=uid),
        callback_query=q, message=None, update_id=None,
        effective_message=None)
    context = SimpleNamespace(
        user_data={"_language": "ar", "_panel_message_id": 7,
                   "_panel_chat_id": uid},
        bot=SimpleNamespace(), application=None)
    return update, context, events


def test_ack_before_slow_reads_and_prefetch_parallel(tmp_path, monkeypatch):
    counting, _ = setup(tmp_path, monkeypatch, delay=0.15)
    update, context, events = make_cb(FREE, "channels")
    start = time.perf_counter()
    asyncio.run(bot.on_callback(update, context))
    elapsed = time.perf_counter() - start
    # users+roles+subscriptions+channels prefetched in parallel:
    # ~one 150ms read, not four serial ones.
    assert elapsed < 0.45, elapsed
    assert events and events[0] == "ack"


def test_free_tap_reads_each_doc_once(tmp_path, monkeypatch):
    counting, _ = setup(tmp_path, monkeypatch)
    for data in ("home", "channels", "media", "pending", "plans"):
        counting.reads.clear()
        update, context, _ = make_cb(FREE, data)
        asyncio.run(bot.on_callback(update, context))
        # No collection/doc is read twice in one tap (was 12-13 reads
        # with roles read 5-7 times for a free user).
        assert counting.reads, data
        assert max(counting.reads.values()) == 1, (data, counting.reads)
        # plans also reads the add-on balance doc once.
        assert sum(counting.reads.values()) <= 6, (data, counting.reads)


def test_second_tap_skips_forced_join_checks(tmp_path, monkeypatch):
    counting, _ = setup(tmp_path, monkeypatch)
    member_calls = []

    async def get_chat_member(chat, uid):
        member_calls.append(chat)
        return SimpleNamespace(status="member", is_member=True)

    update, context, _ = make_cb(FREE, "home")
    context.bot = SimpleNamespace(get_chat_member=get_chat_member)
    asyncio.run(bot.on_callback(update, context))
    # Stored verification is fresh: no Telegram member check at all,
    # and the session cache now guards later taps.
    assert member_calls == []
    assert context.user_data.get("_forced_ok_until", 0) > time.monotonic()
    update2, _, _ = make_cb(FREE, "channels")
    asyncio.run(bot.on_callback(update2, context))
    assert member_calls == []


def test_tap_memo_invalidates_on_write(tmp_path, monkeypatch):
    counting, _ = setup(tmp_path, monkeypatch)
    token = bot._TAP_CACHE.set(bot._new_tap_cache())
    try:
        assert len(bot._tap_list("posts")) == 5
        bot.store.delete("posts", "p0")
        # Same tap, after a write: list is re-read, never stale.
        assert len(bot._tap_list("posts")) == 4
        assert counting.reads["list:posts"] == 2
    finally:
        bot._TAP_CACHE.reset(token)


def test_navigation_edits_same_message_never_deletes(tmp_path, monkeypatch):
    real_render = bot.render
    setup(tmp_path, monkeypatch)
    monkeypatch.setattr(bot, "render", real_render)
    update, context, events = make_cb(OWNER, "channels")

    class FakeBot:
        async def delete_message(self, **kw):
            events.append("delete")

        async def send_message(self, *a, **kw):
            events.append("send")
            return SimpleNamespace(message_id=8, chat_id=OWNER)

    context.bot = FakeBot()
    asyncio.run(bot.on_callback(update, context))
    assert events[0] == "ack"
    assert "edit" in events
    assert "delete" not in events and "send" not in events


def test_devtools_shows_build_and_tap_timing(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    update, context, _ = make_cb(OWNER, "home")
    asyncio.run(bot.on_callback(update, context))
    text = bot.dev_status_text()
    assert bot.BUILD_ID in text
    assert "آخر ضغطة زر" in text
    assert "من Firestore" in text
    assert bot._TAP_STATS["count"] >= 1
    assert bot._TAP_STATS["last_head"] == "home"
