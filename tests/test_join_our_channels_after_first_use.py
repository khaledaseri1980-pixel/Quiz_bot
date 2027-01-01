"""Join-our-channels gate deferred until after first real use
(Khaled 2027-01-01), and renamed gently: no «إجباري» in the UI."""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core
import store as store_module


def _setup(tmp_path, monkeypatch, uid=990001):
    fresh = store_module.JsonStore(str(tmp_path / "d.json"))
    monkeypatch.setattr(bot, "store", fresh)
    monkeypatch.setattr(bot, "OWNER_IDS", set())
    fresh.put("users", str(uid), {
        "id": str(uid), "user_id": uid, "welcomed": True,
        "settings": {"language": "ar"}})
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append((text, reply_markup))

    monkeypatch.setattr(bot, "render", fake_render)

    async def missing(context, user_id):
        return list(core.FORCED_JOIN_CHANNELS)

    monkeypatch.setattr(bot, "missing_forced_channels", missing)
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=uid),
        effective_chat=SimpleNamespace(id=uid), callback_query=None)
    return fresh, seen, update, SimpleNamespace(user_data={})


def test_new_free_user_browses_without_gate(tmp_path, monkeypatch):
    fresh, seen, update, ctx = _setup(tmp_path, monkeypatch)
    assert asyncio.run(bot.ensure_access(update, ctx)) is True
    assert seen == []
    assert not fresh.get("users", "990001").get("first_use_at")


def test_gate_after_adding_channel_and_marker_persists(
        tmp_path, monkeypatch):
    fresh, seen, update, ctx = _setup(tmp_path, monkeypatch)
    fresh.put("channels", "ch_-1", {
        "id": "ch_-1", "chat_id": -1, "title": "قناتي",
        "added_by": 990001})
    assert asyncio.run(bot.ensure_access(update, ctx)) is False
    text, markup = seen[-1]
    assert "انضم إلى قنواتنا لمواصلة الاستخدام المجاني" in text
    assert "إجباري" not in text
    labels = [b.text for row in markup.inline_keyboard for b in row]
    assert "تحققت من الاشتراك" in labels
    assert fresh.get("users", "990001").get("first_use_at")
    # Bypass attempt: delete the channel and posts afterwards; the
    # persisted marker keeps the gate.
    fresh.delete("channels", "ch_-1")
    ctx2 = SimpleNamespace(user_data={})
    assert asyncio.run(bot.ensure_access(update, ctx2)) is False


def test_gate_after_scheduling_first_post(tmp_path, monkeypatch):
    fresh, seen, update, ctx = _setup(tmp_path, monkeypatch)
    fresh.put("posts", "post_1", {
        "id": "post_1", "status": "pending", "created_by": 990001})
    assert asyncio.run(bot.ensure_access(update, ctx)) is False
    assert "قنواتنا" in seen[-1][0]


def test_staff_on_someone_elses_channel_is_not_first_use(
        tmp_path, monkeypatch):
    fresh, seen, update, ctx = _setup(tmp_path, monkeypatch)
    fresh.put("channels", "ch_-2", {
        "id": "ch_-2", "chat_id": -2, "title": "قناة غيري",
        "added_by": 555,
        "staff": [{"user_id": 990001, "rank": "publisher"}]})
    assert asyncio.run(bot.ensure_access(update, ctx)) is True
    assert seen == []


def test_paid_user_exempt_after_first_use(tmp_path, monkeypatch):
    fresh, seen, update, ctx = _setup(tmp_path, monkeypatch)
    fresh.put("channels", "ch_-1", {
        "id": "ch_-1", "chat_id": -1, "title": "قناتي",
        "added_by": 990001})
    fresh.put("subscriptions", "990001", {
        "id": "990001", "user_id": 990001, "plan": "basic",
        "expires_at": core.iso(
            datetime.now(timezone.utc) + timedelta(days=30))})
    assert asyncio.run(bot.ensure_access(update, ctx)) is True
    assert seen == []


def test_gentle_wording_everywhere_in_ui_copy():
    missing = list(core.FORCED_JOIN_CHANNELS)
    ar = bot.forced_join_text(missing, "ar")
    en = bot.forced_join_text(missing, "en")
    assert "قنواتنا" in ar and "إجباري" not in ar
    assert "our channels" in en and "forced" not in en.lower()
    assert "إجباري" not in core.PAID_EXEMPTION_NOTE
    assert "إجباري" not in bot.TERMS_TEXT
    assert "forced" not in bot.TERMS_TEXT_EN.lower()
    for copy in (bot.PLAN_COPY,):
        for plan in copy.values():
            for _head, items in plan["sections"]:
                assert all("إجباري" not in item for item in items)
    for plan in bot.PLAN_COPY_EN.values():
        for _head, items in plan["sections"]:
            assert all("forced" not in item.lower() for item in items)
    here = os.path.dirname(__file__)
    for name in ("bot.py", "core.py"):
        src = open(os.path.join(here, "..", name),
                   encoding="utf-8").read()
        assert "إجباري" not in src, name
