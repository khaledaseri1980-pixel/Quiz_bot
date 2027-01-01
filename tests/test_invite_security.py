"""Invite-link tampering: forgery, self-invite, reuse, farming."""
import asyncio
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot


def setup(monkeypatch, data):
    monkeypatch.setattr(bot.store, "list",
                        lambda name: list(data.get(name, {}).values()))
    monkeypatch.setattr(bot.store, "get",
                        lambda name, key: data.get(name, {}).get(str(key)))
    monkeypatch.setattr(
        bot.store, "put",
        lambda name, key, doc: data.setdefault(name, {}).__setitem__(
            str(key), doc))
    monkeypatch.setattr(
        bot.store, "delete",
        lambda name, key: data.get(name, {}).pop(str(key), None))


def ctx():
    return SimpleNamespace(user_data={}, bot=SimpleNamespace(
        username="MyBot", send_message=lambda *a: asyncio.sleep(0)))


def base_data():
    return {"users": {"1": {"id": "1", "user_id": 1},
                      "2": {"id": "2", "user_id": 2, "invited_by": 1}},
            "channels": {"ch1": {"id": "ch1", "added_by": 2}},
            "posts": {}, "addons": {}, "invite_claims": {}}


def test_each_user_gets_a_distinct_signed_link():
    links = {bot.invite_link(uid, "MyBot") for uid in (1, 2, 3, 999)}
    assert len(links) == 4
    for uid in (1, 2, 3, 999):
        token = bot.invite_link(uid, "MyBot").split("start=")[1]
        assert bot.parse_invite_arg([token]) == uid
        assert len(token) <= 64  # Telegram start-parameter limit


def test_forged_and_tampered_links_are_rejected():
    real = bot.invite_token(1)
    sig = real.rsplit("_", 1)[1]
    # Old unsigned format: anyone could mint this for any id.
    assert bot.parse_invite_arg(["inv_1"]) is None
    # Swapping in another user's id under a real signature.
    assert bot.parse_invite_arg([f"inv_2_{sig}"]) is None
    # Tampered / invented signature.
    assert bot.parse_invite_arg(["inv_1_" + "0" * 16]) is None
    flipped = ("0" if sig[0] != "0" else "1") + sig[1:]
    assert bot.parse_invite_arg([f"inv_1_{flipped}"]) is None
    # Trailing junk / empty / garbage.
    assert bot.parse_invite_arg([real + "x"]) is None
    assert bot.parse_invite_arg([""]) is None
    assert bot.parse_invite_arg(None) is None


def test_self_invite_and_unknown_or_banned_inviter_never_pay(monkeypatch):
    for invited_by, extra in ((2, {}), (777, {}),
                              (1, {"banned": True})):
        data = base_data()
        data["users"]["2"]["invited_by"] = invited_by
        data["users"]["1"].update(extra)
        setup(monkeypatch, data)
        assert asyncio.run(bot.maybe_reward_invite(ctx(), 2)) is False
        assert data["addons"] == {}


def test_no_reward_without_real_use(monkeypatch):
    data = base_data()
    data["channels"] = {}
    setup(monkeypatch, data)
    assert asyncio.run(bot.maybe_reward_invite(ctx(), 2)) is False
    assert data["addons"] == {} and data["invite_claims"] == {}


def test_same_invitee_cannot_earn_twice_even_after_reset(monkeypatch):
    data = base_data()
    setup(monkeypatch, data)
    assert asyncio.run(bot.maybe_reward_invite(ctx(), 2)) is True
    assert data["addons"]["1"]["ai_balance"] == bot.INVITE_REWARD
    assert data["addons"]["1"]["posts_balance"] == bot.INVITE_POSTS_REWARD
    assert data["addons"]["2"]["posts_balance"] == bot.INVITE_POSTS_REWARD
    # Account deleted and rejoined through a different inviter's link.
    data["users"]["3"] = {"id": "3", "user_id": 3}
    data["users"]["2"] = {"id": "2", "user_id": 2, "invited_by": 3}
    assert asyncio.run(bot.maybe_reward_invite(ctx(), 2)) is False
    assert "3" not in data["addons"]
    assert data["addons"]["2"]["ai_balance"] == bot.INVITE_REWARD


def test_daily_and_lifetime_caps_bound_farming(monkeypatch):
    today = datetime.now(timezone.utc).date().isoformat()
    data = base_data()
    data["invite_claims"] = {
        str(100 + i): {"id": str(100 + i), "invitee": 100 + i,
                       "inviter": 1, "at": today + "T00:00:00+00:00"}
        for i in range(bot.INVITE_DAILY_CAP)}
    setup(monkeypatch, data)
    # Daily cap reached: no payout today, stays pending (not burned).
    assert asyncio.run(bot.maybe_reward_invite(ctx(), 2)) is False
    assert data["addons"] == {}
    assert not data["users"]["2"].get("invite_rewarded")
    # Lifetime cap reached (claims on earlier days): never pays.
    data["invite_claims"] = {
        str(100 + i): {"id": str(100 + i), "invitee": 100 + i,
                       "inviter": 1, "at": "2026-01-01T00:00:00+00:00"}
        for i in range(bot.INVITE_REWARD_CAP)}
    assert asyncio.run(bot.maybe_reward_invite(ctx(), 2)) is False
    assert data["addons"] == {}
