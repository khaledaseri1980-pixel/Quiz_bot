"""Sim 2027-01-01 18:58 regressions: ad-market shorteners,
concurrent publish double-post, malformed restored deals."""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ads_market as am
import bot
from test_jabal_actions import FakeStore


def _paid():
    d = am.new_deal("ch1", "قناة", 10, 20,
                    "إعلان تقني مفيد للجمهور المهتم", 100, 3)
    d = am.owner_decide(d, 10, True)
    d, _ = am.mark_paid(d, 20, 100, "charge-1")
    return d


def test_lesser_known_shorteners_blocked():
    for text in ("كود SAVE99 ادخل rb.gy/abc123 الآن بسرعة",
                 "عرض اليوم is.gd/xyz789 لا يفوتك العرض",
                 "رابط العرض tiny.cc/deal99 سارع بالحجز",
                 "Double your star now friend, join today"):
        ok, _why = am.ad_text_safe(text)
        assert not ok, text
    ok, _ = am.ad_text_safe(
        "مرحبا بكم في قناة المطبخ المغربي t.me/moroccankitchen")
    assert ok


def test_malformed_restored_deal_never_crashes():
    d = am.mark_published(_paid(), 5)
    d["ends_at"] = "not-a-date"
    d["owner_share"] = "x"
    d["history"] = "junk"
    _d, action = am.verify_outcome(d, True)
    assert action == "noop"
    d2 = _paid()
    d2["days"] = "x"
    d2["history"] = "junk"
    d2 = am.mark_published(d2, 6)  # must not crash after ad was sent
    assert d2["status"] == "live" and isinstance(d2["history"], list)


def test_concurrent_publish_posts_once():
    store = FakeStore()
    bot.store = store
    store.put("channels", "ch1", {"id": "ch1", "chat_id": -1001,
                                  "added_by": 10, "title": "قناة"})
    d = _paid()
    store.put("ad_deals", d["id"], d)

    class SlowBot:
        def __init__(self):
            self.posts = []

        async def send_message(self, chat, text, reply_markup=None):
            await asyncio.sleep(0.02)
            if chat == -1001:
                self.posts.append(text)
                return SimpleNamespace(message_id=len(self.posts))
            return SimpleNamespace(message_id=99)

    b = SlowBot()

    async def both():
        await asyncio.gather(bot._publish_ad_deal(b, d),
                             bot._publish_ad_deal(b, d))

    asyncio.run(both())
    assert len(b.posts) == 1
    assert d["status"] == "live"
