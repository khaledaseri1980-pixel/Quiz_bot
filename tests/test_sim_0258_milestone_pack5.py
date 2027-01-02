"""Sim 2027-01-02 02:58: milestone/pack5 fixes.

Win/lose conditional docs share the conditional_posts collection
with subscriber-threshold docs; the scheduler must skip them, and
must re-verify channel ownership before publishing."""
import asyncio
from types import SimpleNamespace

import milestone_actions as ms
import pack5_actions as p5

POSTS = [
    {"id": "p1", "channel_doc": "ch1", "channel_title": "مخبز",
     "content": {"type": "text", "text": "خبز"}},
    {"id": "p2", "channel_doc": "ch2", "channel_title": "بودكاست",
     "content": "مشوه"},
]
PUB = [{"id": "pub1", "channel_title": "مخبز",
        "content": {"type": "text", "text": "قديم\nنص"}}]


class Store:
    def __init__(self):
        self.data = {}

    def put(self, coll, key, doc):
        self.data.setdefault(coll, {})[key] = doc

    def get(self, coll, key):
        return self.data.get(coll, {}).get(key)

    def list(self, coll):
        return list(self.data.get(coll, {}).values())


def fake_bot(store, channels=None, pending=None):
    bot = SimpleNamespace(store=store)
    bot.own_channels_all = lambda uid: list(channels or [])
    bot.match_channels = lambda chs, name: [
        c for c in chs if c.get("title") == name]
    bot.ai_own_pending = lambda uid: list(pending or [])
    bot.is_banned = lambda uid: False
    bot.user_language = lambda uid: "ar"
    bot.tr = lambda lang, ar, en: ar
    bot.TelegramError = Exception
    bot.make_post = lambda ch, content, when, cap, created_by=None: {
        "id": "post_x", "channel_doc": ch["id"], "content": content,
        "status": "scheduled", "created_by": created_by}

    async def publish_due(app):
        return 0
    bot.publish_due = publish_due
    return bot


def test_merge_duplicate_and_cross_channel_rejected():
    for positions in ([1, 1], [1, 2]):
        try:
            ms.validate({"action": "merge_posts", "positions": positions,
                         "text": "مدمج"}, POSTS, PUB, "Asia/Riyadh")
            raise AssertionError(positions)
        except ValueError:
            pass


def test_numeric_strings_and_vacation_cap():
    plan = ms.validate({"action": "conditional_post", "text": "شكرًا",
                        "channel_names": ["مخبز"], "threshold": "١٠٠٠"},
                       POSTS, PUB, "Asia/Riyadh")
    assert plan["threshold"] == 1000
    plan = ms.validate({"action": "vacation_mode", "days": 7,
                        "interval_days": 1,
                        "posts": [{"text": str(i)} for i in range(45)]},
                       POSTS, PUB, "Asia/Riyadh")
    assert len(plan["posts"]) == 8


def test_stronger_title_named_other_channel_refused():
    plan = ms.validate({"action": "stronger_title",
                        "new_title": "أقوى",
                        "channel_names": ["بودكاست"]},
                       POSTS, PUB, "Asia/Riyadh")
    bot = fake_bot(Store(), channels=[
        {"id": "ch1", "title": "مخبز"}, {"id": "ch2", "title": "بودكاست"}])
    assert ms.resolve_targets(bot, 7, plan) is False


def test_conditional_check_skips_win_lose_and_foreign_channel():
    store = Store()
    store.put("channels", "ch1", {"id": "ch1", "chat_id": -1,
                                  "title": "مخبز", "added_by": 7})
    # win/lose doc: options, no threshold/text
    store.put("conditional_posts", "w1",
              {"id": "w1", "user_id": 7, "channel_doc": "ch1",
               "options": [{"label": "فوز", "text": "فزنا"}],
               "status": "waiting"})
    # threshold doc for a channel the user no longer owns
    store.put("channels", "ch9", {"id": "ch9", "chat_id": -9,
                                  "title": "غيره", "added_by": 999})
    store.put("conditional_posts", "c9",
              {"id": "c9", "user_id": 7, "channel_doc": "ch9",
               "text": "شرطي", "threshold": 1, "status": "waiting"})
    bot = fake_bot(store)

    async def count(chat_id):
        return 5000
    app = SimpleNamespace(bot=SimpleNamespace(
        get_chat_member_count=count,
        send_message=lambda *a, **k: asyncio.sleep(0)))
    assert asyncio.run(ms.conditional_check(bot, app, force=True)) == 0
    assert store.list("posts") == []


def test_milestone_step_zero_skipped():
    store = Store()
    store.put("channels", "ch1", {"id": "ch1", "chat_id": -1,
                                  "title": "مخبز", "added_by": 7})
    store.put("milestones", "m1",
              {"id": "m1", "user_id": 7, "channel_doc": "ch1",
               "step": 0, "next_at": 0, "text": "وصلنا {count}",
               "status": "active"})
    bot = fake_bot(store)

    async def count(chat_id):
        return 5000
    app = SimpleNamespace(bot=SimpleNamespace(
        get_chat_member_count=count))
    assert asyncio.run(ms.milestones_check(bot, app, force=True)) == 0


def test_classify_word_boundaries_and_car_engine():
    assert p5.classify_item(
        {"caption": "happy birthday card"}) == "أخرى"
    assert p5.classify_item({"caption": "محرك سيارة"}) == "سيارات"
    assert p5.classify_item({"caption": "best recipes"}) == "طبخ"


def test_silence_check_malformed_days():
    store = Store()
    store.put("channels", "ch1", {"id": "ch1", "title": "x",
                                  "added_by": 7,
                                  "silence_alert_days": "abc",
                                  "created_at": "2027-01-01T00:00:00+00:00"})
    bot = fake_bot(store)
    app = SimpleNamespace(bot=SimpleNamespace(
        send_message=lambda *a, **k: asyncio.sleep(0)))
    assert asyncio.run(p5.silence_check(bot, app)) == 0
