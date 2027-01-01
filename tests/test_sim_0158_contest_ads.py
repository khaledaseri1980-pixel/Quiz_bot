"""Sim 2027-01-02 01:58 regression: contest/ad-price/profile.
Currency negation, string duration, malformed restored data,
absurd numbers, double-tap winner announcement."""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import contest_ads_actions as ca
import core


class Store:
    def __init__(self):
        self.data = {}

    def put(self, coll, key, doc):
        self.data.setdefault(coll, {})[key] = doc

    def get(self, coll, key):
        return self.data.get(coll, {}).get(key)

    def list(self, coll):
        return list(self.data.get(coll, {}).values())


def fake_bot(store=None, channels=None):
    bot = SimpleNamespace(store=store or Store())
    bot.own_channels_all = lambda uid: channels or []
    bot.match_channels = lambda chs, name: chs[:1] if chs else []
    return bot


def test_currency_negation_and_symbol():
    assert ca.normalize_currency("مو بالدولار، باليورو") == "EUR"
    assert ca.normalize_currency("not in dollars, in euros") == "EUR"
    assert ca.normalize_currency("100$") == "USD"
    assert ca.normalize_currency("بالدرهم المغربي") == "MAD"


def test_string_duration_and_clean_names():
    plan = ca.validate({"action": "create_contest", "text": "م",
                        "duration_days": "٣"}, [], [], "Asia/Riyadh")
    assert plan["duration_days"] == 3
    plan = ca.validate({"action": "pick_contest_winner",
                        "names": [{"x": 1}, True, None, "سارة"]},
                       [], [], "Asia/Riyadh")
    assert plan["names"] == ["سارة"]
    plan = {"action": "pick_contest_winner", "names": "أحمد",
            "channel_name": ""}
    assert ca.enrich(fake_bot(), 7, plan)
    assert plan["participants"] == ["أحمد"]


def test_malformed_restored_stats_and_participants():
    store = Store()
    store.put("reactions", "r1", {"chat_id": -1, "total": "abc"})
    store.put("comments", "c1", {"chat_id": -1, "count": "30"})
    store.put("comments", "-1_5", {"participants": [
        "junk", {"username": 9}, {"username": "@sara",
                                  "user_id": 2}]})
    channel = {"id": "ch1", "chat_id": -1, "title": "ق",
               "stats_history": [
                   {"date": "2027-01-01", "subscribers": 10000},
                   {"date": "2026-12-20", "subscribers": 9000},
                   "junk", {"date": "2027-01-02",
                            "subscribers": True}]}
    stats = ca.channel_stats(fake_bot(store), channel)
    assert stats["subscribers"] == 10000
    assert stats["growth"] == 1000
    assert stats["comments_total"] == 30
    assert ca.contest_participants(
        fake_bot(store), {"message_id": 5, "chat_id": -1}) == ["@sara"]
    assert ca.ad_price({"subscribers": 10 ** 400})[0] is None
    assert ca.ad_price({"subscribers": float("inf")})[0] is None


def test_double_tap_announce_publishes_once():
    store = Store()
    store.put("contests", "ct1", {
        "id": "ct1", "user_id": 7, "status": "winner_picked",
        "channel_doc": "ch1", "announcement": "الفائز سارة",
        "winner": "سارة"})
    channel = {"id": "ch1", "chat_id": -1, "title": "ق"}
    bot = fake_bot(store, [channel])
    bot.ai_reply_language = lambda uid, ctx: "ar"
    bot.tr = lambda lang, ar, en=None: ar
    published, counter = [], [0]

    async def noop(*a, **k):
        return False
    bot.limit_hit = noop
    bot.show_ai = noop
    bot.show_pending = noop

    def make_post(ch, content, when, cap, created_by=None):
        counter[0] += 1
        return {"id": f"p{counter[0]}",
                "scheduled_at": core.iso(when),
                "status": "pending", "message_id": None}
    bot.make_post = make_post

    async def publish_due(app):
        await asyncio.sleep(0.02)
        for post in store.list("posts"):
            if post["status"] == "pending":
                post["status"] = "published"
                published.append(post["id"])
    bot.publish_due = publish_due
    update = SimpleNamespace(effective_user=SimpleNamespace(id=7))
    ctx = SimpleNamespace(application=SimpleNamespace())

    async def both():
        await asyncio.gather(
            ca.announce_winner(bot, update, ctx, "ct1"),
            ca.announce_winner(bot, update, ctx, "ct1"))
    asyncio.run(both())
    assert len(published) == 1
