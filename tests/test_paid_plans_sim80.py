"""80 paid users (20 per plan) + 50 add-on pack users, 2027-01-01.

Defect found: the Agency plan was missing from plan copy (its detail
screen crashed with KeyError, so it could not be bought), statistics
gates, protection rank (agency ranked as free), media-library cap
(free-level 100), plan comparison/renew, owner grant, discount entry
and code-plan picker, and gift purchase.
"""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core
import jabal_actions
import store as store_module

NOW = datetime.now(timezone.utc)
PLANS = ("basic", "pro", "teams", "agency")


def _setup(tmp_path, monkeypatch):
    fresh = store_module.JsonStore(str(tmp_path / "d.json"))
    monkeypatch.setattr(bot, "store", fresh)
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append(text)

    monkeypatch.setattr(bot, "render", fake_render)
    return fresh, seen


def _paid(fresh, uid, plan, days=30):
    fresh.put("subscriptions", str(uid), {
        "id": str(uid), "user_id": uid, "plan": plan,
        "expires_at": core.iso(NOW + timedelta(days=days))})
    fresh.put("users", str(uid), {"id": str(uid), "user_id": uid,
                                  "welcomed": True, "settings": {}})


def test_every_plan_gets_exactly_its_capacity(tmp_path, monkeypatch):
    fresh, _ = _setup(tmp_path, monkeypatch)
    uid = 910000
    for plan in PLANS:
        for _i in range(20):
            uid += 1
            _paid(fresh, uid, plan)
            info = core.PLANS[plan]
            assert bot.user_plan(uid) == plan
            assert bot.plan_limit(uid, "channels") == info["channels"]
            assert bot.plan_limit(uid, "posts") == info["posts"]
            assert bot.template_limit(uid) == info["templates"]
            assert bot._stats_allowed(uid) == (plan != "basic")
            allowed, _m = jabal_actions.protection_gate(
                bot, uid, "lock_media")
            assert allowed
            allowed, _m = jabal_actions.protection_gate(
                bot, uid, "profile_watch")
            assert allowed == (plan != "basic")
            assert bot.MEDIA_LIBRARY_CAPS[plan] >= 1000


def test_every_plan_detail_renders(tmp_path, monkeypatch):
    fresh, seen = _setup(tmp_path, monkeypatch)
    for n, plan in enumerate(PLANS):
        uid = 920000 + n
        _paid(fresh, uid, plan)
        upd = SimpleNamespace(
            effective_user=SimpleNamespace(id=uid),
            effective_chat=SimpleNamespace(id=uid), callback_query=None)
        asyncio.run(bot.show_plan_detail(
            upd, SimpleNamespace(user_data={}), plan))
        assert core.PLANS[plan]["name"] in seen[-1]


def test_packs_duplicate_repeat_and_survive_expiry(tmp_path,
                                                    monkeypatch):
    fresh, _ = _setup(tmp_path, monkeypatch)
    uid = 930000
    for key, info in core.ADDONS.items():
        uid += 1
        _paid(fresh, uid, "basic", days=20)
        assert bot.grant_addon(uid, key, f"c{uid}a")
        assert not bot.grant_addon(uid, key, f"c{uid}a")
        assert bot.grant_addon(uid, key, f"c{uid}b")
        field = {"channels": "extra_channels",
                 "posts": "posts_balance",
                 "ai": "ai_balance"}[info["kind"]]
        assert bot.user_addons(uid)[field] == info["amount"] * 2
        fresh.put("subscriptions", str(uid), {
            "id": str(uid), "user_id": uid, "plan": "basic",
            "expires_at": core.iso(NOW - timedelta(hours=1))})
        assert bot.user_plan(uid) == "free"
        assert bot.user_addons(uid)[field] == info["amount"] * 2
