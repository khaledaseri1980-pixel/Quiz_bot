"""Approved item 7: never publish twice by itself."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from telegram.error import BadRequest, RetryAfter, TimedOut

import bot
import store as store_module

OWNER, CHAT = 1, -1001


class Bot:
    def __init__(self, error=None):
        self.error, self.channel, self.private = error, [], []

    async def send_message(self, chat_id, text, reply_markup=None, **kw):
        if chat_id == CHAT:
            self.channel.append(text)
            if self.error:
                raise self.error
            return SimpleNamespace(message_id=len(self.channel))
        self.private.append((chat_id, text, reply_markup))


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = store_module.CachedStore(
        store_module.JsonStore(str(tmp_path / "d.json")))
    monkeypatch.setattr(bot, "store", db)
    monkeypatch.setattr(bot, "OWNER_IDS", {OWNER})
    monkeypatch.setattr(bot, "_UNCONFIRMED_ALERTED", set())
    monkeypatch.setattr(bot, "_CLAIM_ALERT_AT", 0.0)

    async def no_pace(*a):
        pass

    monkeypatch.setattr(bot, "send_pace", no_pace)
    channel = {"id": "c", "chat_id": CHAT, "title": "قناتي",
               "added_by": OWNER}
    db.put("channels", "c", channel)
    post = bot.make_post(
        channel, {"type": "text", "text": "hi"},
        datetime.now(timezone.utc) - timedelta(minutes=1), "", [], None, "",
        created_by=OWNER)
    db.put("posts", post["id"], post)
    return db, post["id"]


def tick(app, n=1):
    for _ in range(n):
        asyncio.run(bot.recover_publishing(app))
        asyncio.run(bot.publish_due(app))


def break_writes(db, monkeypatch, allow=0):
    """Let `allow` post writes through, then refuse the rest."""
    left = [allow]
    put, transact = db.put, db.transact_docs

    def spend():
        if left[0] <= 0:
            raise RuntimeError("quota exceeded")
        left[0] -= 1

    def bad_put(c, i, d):
        if c in ("posts", "logs"):
            spend()
        return put(c, i, d)

    def bad_transact(keys, fn):
        if keys[0][0] == "posts":
            spend()
        return transact(keys, fn)

    monkeypatch.setattr(db, "put", bad_put)
    monkeypatch.setattr(db, "transact_docs", bad_transact)


def test_cannot_save_then_nothing_is_sent(env, monkeypatch):
    db, pid = env
    app = SimpleNamespace(bot=Bot())
    break_writes(db, monkeypatch)
    tick(app, 3)
    assert app.bot.channel == []
    assert len(app.bot.private) == 1  # one outage alert, no spam
    assert db.get("posts", pid)["status"] == "pending"


def test_save_fails_after_sending_is_never_resent(env, monkeypatch):
    db, pid = env
    app = SimpleNamespace(bot=Bot())
    break_writes(db, monkeypatch, allow=1)  # only the "publishing" mark
    tick(app, 4)
    assert len(app.bot.channel) == 1
    assert len(app.bot.private) == 1
    assert db.get("posts", pid)["status"] == "publishing"


@pytest.mark.parametrize("error", [TimedOut(), RuntimeError("boom")])
def test_unknown_result_asks_instead_of_resending(env, error):
    db, pid = env
    app = SimpleNamespace(bot=Bot(error))
    tick(app, 4)
    assert len(app.bot.channel) == 1
    assert db.get("posts", pid)["status"] == "unconfirmed"
    assert len(app.bot.private) == 1
    buttons = app.bot.private[0][2].inline_keyboard
    assert buttons[0][0].callback_data == f"pubfix_sent:{pid}"


@pytest.mark.parametrize("error", [BadRequest("no rights"), RetryAfter(30)])
def test_definite_refusal_still_retries(env, error):
    db, pid = env
    tick(SimpleNamespace(bot=Bot(error)))
    assert db.get("posts", pid)["status"] == "pending"
    assert db.get("posts", pid)["next_retry_at"]


def test_restart_in_the_middle_asks(env):
    db, pid = env
    doc = db.get("posts", pid)
    doc.update(status="publishing", publishing_at="2000-01-01T00:00:00+00:00")
    db.put("posts", pid, doc)
    app = SimpleNamespace(bot=Bot())
    tick(app, 3)
    assert app.bot.channel == []
    assert db.get("posts", pid)["status"] == "unconfirmed"


def answer(monkeypatch, app, uid, data):
    seen = []

    async def render(update, context, text, **kw):
        seen.append(text)

    async def deny(update, context):
        seen.append("denied")

    monkeypatch.setattr(bot, "render", render)
    monkeypatch.setattr(bot, "deny", deny)
    update = SimpleNamespace(effective_user=SimpleNamespace(id=uid))
    context = SimpleNamespace(application=app, user_data={})
    asyncio.run(bot.resolve_unconfirmed(update, context, data))
    return seen[-1]


def test_decision_buttons_act_once_and_only_for_owners(env, monkeypatch):
    db, pid = env
    app = SimpleNamespace(bot=Bot(TimedOut()))
    tick(app)
    assert answer(monkeypatch, app, 999, f"pubfix_retry:{pid}") == "denied"
    app.bot.error = None
    answer(monkeypatch, app, OWNER, f"pubfix_retry:{pid}")
    answer(monkeypatch, app, OWNER, f"pubfix_retry:{pid}")
    answer(monkeypatch, app, OWNER, f"pubfix_sent:{pid}")
    assert len(app.bot.channel) == 2  # the first try and one chosen resend
    assert db.get("posts", pid)["status"] == "published"


def test_mark_as_arrived_keeps_the_repeat(env, monkeypatch):
    db, pid = env
    doc = db.get("posts", pid)
    doc["recurrence"] = {"kind": "daily"}
    db.put("posts", pid, doc)
    app = SimpleNamespace(bot=Bot(TimedOut()))
    tick(app)
    answer(monkeypatch, app, OWNER, f"pubfix_sent:{pid}")
    statuses = sorted(p["status"] for p in db.list("posts"))
    assert statuses == ["pending", "published"]
    assert len(app.bot.channel) == 1
