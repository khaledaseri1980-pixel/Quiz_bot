"""Bulk scheduled posts: select specific/all, publish/reschedule/cancel."""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core


def make_posts(n=3):
    return [{
        "id": f"p{i}", "status": "pending", "created_by": 1,
        "channel_title": "كهربيديا", "channel_id": -1001,
        "scheduled_at": f"2027-01-0{i + 1}T17:00:00+00:00",
        "content": {"type": "photo", "file_id": f"f{i}"},
        "caption": f"منشور {i}", "content_hash": f"h{i}",
    } for i in range(n)]


def setup(monkeypatch, posts):
    data = {p["id"]: dict(p) for p in posts}
    monkeypatch.setattr(bot.store, "list",
                        lambda name: list(data.values()) if name == "posts"
                        else [])
    monkeypatch.setattr(bot.store, "get",
                        lambda name, key: data.get(key))
    monkeypatch.setattr(bot.store, "put",
                        lambda name, key, doc: data.__setitem__(key, doc))
    monkeypatch.setattr(bot.store, "delete",
                        lambda name, key: data.pop(key, None))

    async def aput_many(name, docs):
        for doc in docs:
            data[doc["id"]] = doc
        return len(docs)

    async def adelete_many(name, ids):
        for key in ids:
            data.pop(key, None)
        return len(ids)
    def put_many(name, docs):
        if name == "posts":
            for doc in docs:
                data[doc["id"]] = doc
        return len(docs)

    def delete_many(name, ids):
        if name == "posts":
            for key in ids:
                data.pop(key, None)
        return len(ids)

    monkeypatch.setattr(bot.store, "put_many", put_many)
    monkeypatch.setattr(bot.store, "delete_many", delete_many)
    monkeypatch.setattr(bot.store, "aput_many", aput_many)
    monkeypatch.setattr(bot.store, "adelete_many", adelete_many)
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append((text, reply_markup))
    monkeypatch.setattr(bot, "render", fake_render)
    update = SimpleNamespace(effective_user=SimpleNamespace(id=1))
    context = SimpleNamespace(user_data={}, application=object())
    return data, seen, update, context


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def assert_no_emoji(markup):
    assert all(not any(ord(c) > 0x2500 for c in x)
               for x in labels(markup))


def test_pending_and_select_screens_offer_bulk_actions(monkeypatch):
    _data, seen, update, context = setup(monkeypatch, make_posts())
    asyncio.run(bot.show_pending(update, context))
    text, markup = seen[-1]
    assert "المنشورات المجدولة (3)" in text
    for label in ("تحديد منشورات", "نشر الكل الآن",
                  "تغيير موعد الكل", "إلغاء الكل"):
        assert label in labels(markup)
    assert "pending_action:publish:all" in callbacks(markup)
    assert "pending_action:reschedule:all" in callbacks(markup)
    assert "pending_action:cancel:all" in callbacks(markup)
    assert_no_emoji(markup)

    context.user_data["pending_selected"] = ["p0", "p2"]
    asyncio.run(bot.show_pending_select(update, context))
    text, markup = seen[-1]
    assert "المحدد: 2 من 3" in text
    assert any(x.startswith("[x] ") for x in labels(markup))
    assert any(x.startswith("[ ] ") for x in labels(markup))
    for label in ("انشر المحدد الآن (2)", "تغيير موعد المحدد (2)",
                  "إلغاء المحدد (2)", "تحديد الكل", "إلغاء التحديد"):
        assert label in labels(markup)
    assert_no_emoji(markup)


def test_publish_selected_only_after_confirmation(monkeypatch):
    data, seen, update, context = setup(monkeypatch, make_posts())
    context.user_data["pending_selected"] = ["p0", "p2"]
    asyncio.run(bot.show_pending_bulk_confirm(
        update, context, "publish", "selected"))
    text, markup = seen[-1]
    assert "تأكيد نشر 2 منشور الآن؟" in text
    assert "تأكيد النشر الآن" in labels(markup)
    assert "pending_bulk_confirm" in callbacks(markup)
    assert_no_emoji(markup)

    published = []

    async def fake_publish(app, post):
        published.append(post["id"])
        post["status"] = "published"
        return True
    monkeypatch.setattr(bot, "publish_post", fake_publish)
    asyncio.run(bot.execute_pending_bulk(update, context))
    assert published == ["p0", "p2"]
    assert data["p1"]["status"] == "pending"
    assert "نشرت 2 من 2" in seen[-1][0]
    assert "pending_selected" not in context.user_data


def test_reschedule_all_to_same_time_after_confirmation(monkeypatch):
    data, seen, update, context = setup(monkeypatch, make_posts())
    asyncio.run(bot.show_pending_bulk_when(update, context, "all"))
    text, markup = seen[-1]
    assert "تغيير موعد كل المنشورات المجدولة (3)" in text
    assert "pending_bulk_when:tom20" in callbacks(markup)
    assert "pending_bulk_when:custom" in callbacks(markup)
    assert_no_emoji(markup)

    when = bot.preset_when("tom20", "Asia/Riyadh")
    context.user_data["pending_bulk_when"] = core.iso(when)
    asyncio.run(bot.show_pending_bulk_confirm(
        update, context, "reschedule", "all"))
    assert "تأكيد تغيير موعد 3 منشور؟" in seen[-1][0]
    assert "تأكيد تغيير الموعد" in labels(seen[-1][1])
    asyncio.run(bot.execute_pending_bulk(update, context))
    assert {p["scheduled_at"] for p in data.values()} == {core.iso(when)}
    assert all(p["status"] == "pending" for p in data.values())
    assert "غيّرت موعد 3 منشور" in seen[-1][0]


def test_cancel_selected_only_after_confirmation(monkeypatch):
    data, seen, update, context = setup(monkeypatch, make_posts())
    context.user_data["pending_selected"] = ["p1"]
    asyncio.run(bot.show_pending_bulk_confirm(
        update, context, "cancel", "selected"))
    assert "تأكيد إلغاء 1 منشور مجدول؟" in seen[-1][0]
    assert "تأكيد الإلغاء" in labels(seen[-1][1])
    asyncio.run(bot.execute_pending_bulk(update, context))
    assert set(data) == {"p0", "p2"}
    assert "ألغيت 1 منشور" in seen[-1][0]


def test_empty_selection_returns_to_selection(monkeypatch):
    _data, seen, update, context = setup(monkeypatch, make_posts())
    context.user_data["pending_selected"] = []
    asyncio.run(bot.show_pending_bulk_confirm(
        update, context, "publish", "selected"))
    assert "تحديد منشورات" in seen[-1][0]
    assert "تأكيد النشر الآن" not in labels(seen[-1][1])
