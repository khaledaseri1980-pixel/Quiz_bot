"""Template capacity by plan (Khaled 2027-01-01): free 1, basic 20,
pro 100, teams 500. Existing templates above a lowered capacity are
never deleted; only adding waits. Server-side, own templates only."""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core
import store as store_module

UID = 950101


def setup(tmp_path, monkeypatch):
    fresh = store_module.CachedStore(
        store_module.JsonStore(str(tmp_path / "data.json")))
    monkeypatch.setattr(bot, "store", fresh)
    monkeypatch.setattr(bot, "OWNER_IDS", set())
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append(text)

    monkeypatch.setattr(bot, "render", fake_render)
    return fresh, seen


def grant(fresh, plan):
    fresh.put("subscriptions", str(UID), {
        "user_id": UID, "plan": plan,
        "expires_at": core.iso(datetime.now(timezone.utc)
                               + timedelta(days=30))})


def update():
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=UID),
        effective_chat=SimpleNamespace(id=UID))


def test_capacity_by_plan(tmp_path, monkeypatch):
    fresh, _seen = setup(tmp_path, monkeypatch)
    assert bot.template_limit(UID) == 1
    for plan, cap in (("basic", 20), ("pro", 100), ("teams", 500)):
        grant(fresh, plan)
        assert bot.template_limit(UID) == cap
    # Copy says it gently, in both languages, no "الحدود"/"Limits".
    ar = str(bot.PLAN_COPY)
    en = str(bot.PLAN_COPY_EN)
    for text in ("ما يصل إلى 20 قالب وصف", "ما يصل إلى 100 قالب وصف",
                 "ما يصل إلى 500 قالب وصف", "ما تشمله خطتك"):
        assert text in ar
    for text in ("Up to 20 caption templates",
                 "Up to 100 caption templates",
                 "Up to 500 caption templates",
                 "What your plan includes"):
        assert text in en
    assert "الحدود" not in ar and "Limits" not in en


def test_over_capacity_keeps_existing_and_blocks_adding(
        tmp_path, monkeypatch):
    fresh, seen = setup(tmp_path, monkeypatch)
    # 25 templates earned on pro, then downgraded to basic (20).
    for i in range(25):
        fresh.put("templates", f"tpl_{i}", {
            "id": f"tpl_{i}", "name": f"قالب {i}", "body": "x",
            "added_by": UID})
    grant(fresh, "basic")
    ctx = SimpleNamespace(user_data={"template_name": "جديد"})
    asyncio.run(bot.save_template(update(), ctx, "نص"))
    assert len(fresh.list("templates")) == 25  # nothing deleted
    assert "محفوظة كما هي" in seen[-1]
    assert "الأساسية" in seen[-1] and "100" in seen[-1]
    # Example template cannot bypass capacity either.
    doc, created = bot.create_example_template(UID)
    assert doc is None and created is False
    assert len(fresh.list("templates")) == 25
    # Upgrade to pro: adding works again.
    grant(fresh, "pro")
    ctx = SimpleNamespace(user_data={"template_name": "جديد"})
    asyncio.run(bot.save_template(update(), ctx, "نص"))
    assert len(fresh.list("templates")) == 26


def test_other_users_templates_do_not_eat_capacity(
        tmp_path, monkeypatch):
    fresh, _seen = setup(tmp_path, monkeypatch)
    for i in range(5):
        fresh.put("templates", f"other_{i}", {
            "id": f"other_{i}", "name": "غيري", "body": "x",
            "added_by": UID + 1})
    assert bot.own_template_count(UID) == 0
    assert bot.templates_capacity_left(UID) == 1
    doc, created = bot.create_example_template(UID)
    assert created and doc["added_by"] == UID
