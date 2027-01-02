"""Integration stage 2: expires_at (conditional / two-outcome /
celebration), vacation start_at, channel resolution by document
id / @username / chat_id, per-channel media caption+time, and
bounded compound depth. Fakes only; nothing real is published."""
import asyncio
import copy
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ai_assistant
import core
import milestone_actions as ms
import pack5_actions as p5

UID = 4242
NOW = datetime.now(timezone.utc)


def iso(dt):
    return core.iso(dt)


class FakeStore:
    def __init__(self):
        self.data = {}

    def put(self, collection, doc_id, doc):
        self.data.setdefault(collection, {})[str(doc_id)] = \
            copy.deepcopy(doc)

    def get(self, collection, doc_id):
        doc = self.data.get(collection, {}).get(str(doc_id))
        return copy.deepcopy(doc) if doc is not None else None

    def list(self, collection):
        return [copy.deepcopy(d)
                for d in self.data.get(collection, {}).values()]

    async def aput_many(self, collection, docs):
        for doc in docs:
            self.put(collection, doc["id"], doc)

    def transact_docs(self, keys, fn):
        current = {(c, str(i)): self.get(c, i) for c, i in keys}
        updates, result = fn(current)
        for (collection, doc_id), doc in (updates or {}).items():
            if doc is None:
                self.data.get(collection, {}).pop(str(doc_id), None)
            else:
                self.put(collection, doc_id, doc)
        return result


class FakeTelegramError(Exception):
    pass


def channel(cid, title, chat_id, **extra):
    return {"id": cid, "title": title, "chat_id": chat_id,
            "added_by": UID, "paused": False, **extra}


class FakeBot:
    TelegramError = FakeTelegramError

    def __init__(self, channels=(), pending=()):
        self.store = FakeStore()
        self.channels = list(channels)
        self.pending = list(pending)
        self.notices = []
        self.published = []
        for ch in self.channels:
            self.store.put("channels", ch["id"], ch)
        for post in self.pending:
            self.store.put("posts", post["id"], post)
        self._n = 0

    def own_channels_all(self, uid):
        return [c for c in self.channels if c["added_by"] == uid]

    def match_channels(self, channels, name):
        wanted = (name or "").strip().lower()
        if not wanted:
            return channels if len(channels) == 1 else []
        exact = [c for c in channels
                 if (c.get("title") or "").lower() == wanted]
        if exact:
            return exact
        return [c for c in channels
                if wanted in (c.get("title") or "").lower()
                or (c.get("title") or "").lower() in wanted]

    def ai_own_pending(self, uid):
        return [p for p in self.store.list("posts")
                if p.get("status") == "pending"
                and p.get("created_by") == uid]

    def ai_reply_language(self, uid, context):
        return "ar"

    def user_language(self, uid):
        return "ar"

    def user_timezone(self, uid):
        return "Asia/Riyadh"

    def get_user_settings(self, uid):
        return {"default_time": "20:00"}

    def tr(self, lang, ar, en):
        return ar

    def is_banned(self, uid):
        return False

    async def show_ai(self, update, context, notice=""):
        self.notices.append(notice)

    async def show_pending(self, update, context, notice=""):
        self.notices.append(notice)

    async def limit_hit(self, update, context, kind, adding=1):
        return False

    def make_post(self, channel, content, when, caption,
                  created_by=None):
        self._n += 1
        return {"id": f"post_{self._n}",
                "channel_doc": channel["id"],
                "channel_id": channel["chat_id"],
                "channel_title": channel.get("title"),
                "content": content, "caption": caption,
                "status": "pending",
                "scheduled_at": core.iso(when),
                "created_by": created_by}

    async def publish_due(self, app):
        for post in self.store.list("posts"):
            if post["status"] == "pending" and \
                    core.parse_iso(post["scheduled_at"]) <= \
                    datetime.now(timezone.utc):
                post["status"] = "published"
                self.store.put("posts", post["id"], post)
                self.published.append(post["id"])


def update():
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=UID))


def context(members=0):
    async def send_message(chat_id, text, reply_markup=None):
        return SimpleNamespace(message_id=1)

    async def get_chat_member_count(chat_id):
        return members

    bot = SimpleNamespace(send_message=send_message,
                          get_chat_member_count=get_chat_member_count)
    return SimpleNamespace(bot=bot, application=SimpleNamespace(
        bot=bot))


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------ expiry
def test_validate_accepts_expiry_and_rejects_past_or_malformed():
    future = (NOW + timedelta(days=3)).strftime("%Y-%m-%d %H:%M")
    plan = ms.validate(
        {"action": "conditional_post", "text": "وصلنا",
         "channel_names": ["قناتي"], "threshold": 100,
         "expires_at": future}, [], [], "Asia/Riyadh")
    assert core.parse_iso(plan["expires_at"]) > NOW
    plan = ms.validate(
        {"action": "milestone_celebration", "step": 100,
         "channel_names": [], "expiry": 7}, [], [], "Asia/Riyadh")
    assert core.parse_iso(plan["expires_at"]) > NOW + timedelta(
        days=6)
    plan = p5.validate(
        {"action": "conditional_posts", "channel_name": "قناتي",
         "expires_at": future,
         "options": [{"label": "فوز", "text": "فزنا"},
                     {"label": "خسارة", "text": "خسرنا"}]},
        [], [], "Asia/Riyadh")
    assert plan["expires_at"]
    assert "ينتهي" in p5.summarize(
        {**plan, "channel_title": "قناتي"})
    past = (NOW - timedelta(days=1)).strftime("%Y-%m-%d %H:%M")
    for bad in (past, "مو وقت", {"x": 1}, True, -5):
        with pytest.raises(ValueError):
            ms.validate(
                {"action": "conditional_post", "text": "x",
                 "channel_names": [], "threshold": 1,
                 "expires_at": bad}, [], [], "Asia/Riyadh")
        with pytest.raises(ValueError):
            p5.validate(
                {"action": "conditional_posts",
                 "expires_at": bad,
                 "options": [{"label": "أ", "text": "1"},
                             {"label": "ب", "text": "2"}]},
                [], [], "Asia/Riyadh")


def test_conditional_check_expires_before_publish():
    ch = channel("ch1", "قناتي", -1001)
    bot = FakeBot([ch])
    bot.store.put("conditional_posts", "cond_old", {
        "id": "cond_old", "user_id": UID, "channel_doc": "ch1",
        "channel_title": "قناتي", "text": "وصلنا", "threshold": 10,
        "status": "waiting",
        "expires_at": iso(NOW - timedelta(hours=1))})
    bot.store.put("conditional_posts", "cond_two", {
        "id": "cond_two", "user_id": UID, "channel_doc": "ch1",
        "options": [{"label": "فوز", "text": "فزنا"},
                    {"label": "خسارة", "text": "خسرنا"}],
        "status": "waiting",
        "expires_at": iso(NOW - timedelta(minutes=1))})
    bot.store.put("conditional_posts", "cond_bad", {
        "id": "cond_bad", "user_id": UID, "channel_doc": "ch1",
        "text": "وصلنا", "threshold": 10, "status": "waiting",
        "expires_at": "junk"})
    bot.store.put("conditional_posts", "cond_live", {
        "id": "cond_live", "user_id": UID, "channel_doc": "ch1",
        "channel_title": "قناتي", "text": "حي", "threshold": 10,
        "status": "waiting",
        "expires_at": iso(NOW + timedelta(days=1))})
    app = context(members=999).application
    sent = run(ms.conditional_check(bot, app, now=NOW, force=True))
    assert sent == 1
    for doc_id in ("cond_old", "cond_two", "cond_bad"):
        assert bot.store.get(
            "conditional_posts", doc_id)["status"] == "expired"
    assert bot.store.get(
        "conditional_posts", "cond_live")["status"] == "published"
    texts = [p["content"]["text"]
             for p in bot.store.list("posts")]
    assert texts == ["حي"]


def test_milestones_check_expires_active_and_paused():
    ch = channel("ch1", "قناتي", -1001)
    bot = FakeBot([ch])
    for doc_id, status, expires in (
            ("mile_a", "active", NOW - timedelta(hours=1)),
            ("mile_p", "paused", NOW - timedelta(hours=1)),
            ("mile_live", "active", NOW + timedelta(days=1))):
        bot.store.put("milestones", doc_id, {
            "id": doc_id, "user_id": UID, "channel_doc": "ch1",
            "channel_title": "قناتي", "step": 100,
            "text": "وصلنا {count}", "next_at": 100,
            "status": status, "expires_at": iso(expires)})
    app = context(members=150).application
    sent = run(ms.milestones_check(bot, app, now=NOW, force=True))
    assert sent == 1
    assert bot.store.get("milestones", "mile_a")["status"] == \
        "expired"
    assert bot.store.get("milestones", "mile_p")["status"] == \
        "expired"
    assert bot.store.get("milestones", "mile_live")["next_at"] == 200


def test_conditional_choice_expired_never_publishes():
    ch = channel("ch1", "قناتي", -1001)
    bot = FakeBot([ch])
    bot.store.put("conditional_posts", "cond_1", {
        "id": "cond_1", "user_id": UID, "channel_doc": "ch1",
        "options": [{"label": "فوز", "text": "فزنا"},
                    {"label": "خسارة", "text": "خسرنا"}],
        "status": "waiting",
        "expires_at": iso(NOW - timedelta(minutes=5))})
    run(p5.conditional_choice(bot, update(), context(), "cond_1", 0))
    assert bot.store.get(
        "conditional_posts", "cond_1")["status"] == "expired"
    assert bot.store.list("posts") == []
    assert "انتهى" in bot.notices[-1]
    # A live choice still publishes exactly the chosen outcome.
    bot.store.put("conditional_posts", "cond_2", {
        "id": "cond_2", "user_id": UID, "channel_doc": "ch1",
        "options": [{"label": "فوز", "text": "فزنا"},
                    {"label": "خسارة", "text": "خسرنا"}],
        "status": "waiting",
        "expires_at": iso(NOW + timedelta(days=1))})
    run(p5.conditional_choice(bot, update(), context(), "cond_2", 1))
    assert bot.store.get(
        "conditional_posts", "cond_2")["status"] == "used"
    assert [p["content"]["text"]
            for p in bot.store.list("posts")] == ["خسرنا"]


def test_creation_stores_expiry_and_past_plan_creates_nothing():
    ch = channel("ch1", "قناتي", -1001, username="@MyChan")
    bot = FakeBot([ch])
    expires = iso(NOW + timedelta(days=2))
    plan = {"action": "conditional_post", "text": "وصلنا",
            "channel_names": ["@mychan"], "threshold": 100,
            "expires_at": expires}
    assert run(ms.execute(bot, update(), context(), plan))
    doc = bot.store.list("conditional_posts")[0]
    assert doc["expires_at"] == expires
    plan = {"action": "conditional_posts",
            "channel_name": "ch1", "expires_at": expires,
            "options": [{"label": "فوز", "text": "فزنا"},
                        {"label": "خسارة", "text": "خسرنا"}]}
    assert run(p5.execute(bot, update(), context(), plan))
    docs = bot.store.list("conditional_posts")
    assert len(docs) == 2
    assert all(d["expires_at"] == expires for d in docs)
    # Confirmed after the deadline: nothing new is created.
    stale = {"action": "milestone_celebration", "step": 100,
             "text": "احتفال", "channel_names": ["قناتي"],
             "expires_at": iso(NOW - timedelta(hours=1))}
    assert run(ms.execute(bot, update(), context(), stale))
    assert bot.store.list("milestones") == []


# ------------------------------------------------------------ vacation
def test_vacation_start_at_validate_and_window_execution():
    start = NOW + timedelta(days=7)
    start = start.replace(hour=17, minute=0, second=0,
                          microsecond=0)  # 20:00 Riyadh
    plan = ms.validate(
        {"action": "vacation_mode", "days": 14, "interval_days": 2,
         "start_at": start.astimezone(
             core.tz("Asia/Riyadh")).strftime("%Y-%m-%d %H:%M"),
         "posts": [{"text": f"خفيف {i}"} for i in range(3)],
         "channel_names": ["قناتي"]}, [], [], "Asia/Riyadh")
    assert core.parse_iso(plan["start_at"]) == start
    for bad in ((NOW - timedelta(days=1)).strftime(
            "%Y-%m-%d %H:%M"), "مو وقت", 14, {"x": 1}):
        with pytest.raises(ValueError):
            ms.validate(
                {"action": "vacation_mode", "days": 7,
                 "interval_days": 2, "start_at": bad,
                 "posts": [{"text": "خفيف"}],
                 "channel_names": []}, [], [], "Asia/Riyadh")

    def pending(pid, when):
        return {"id": pid, "channel_doc": "ch1",
                "channel_id": -1001, "channel_title": "قناتي",
                "content": {"type": "text", "text": pid},
                "caption": "", "status": "pending",
                "scheduled_at": iso(when), "created_by": UID}

    ch = channel("ch1", "قناتي", -1001)
    bot = FakeBot([ch], pending=[
        pending("before", start - timedelta(days=1)),
        pending("inside", start + timedelta(days=3)),
        pending("after", start + timedelta(days=20))])
    assert ms.resolve_targets(bot, UID, plan)
    assert plan["postponed"] == 1
    assert "من" in ms.summarize(plan)
    assert run(ms.execute(bot, update(), context(), plan))
    posts = {p["id"]: p for p in bot.store.list("posts")}
    assert core.parse_iso(posts["before"]["scheduled_at"]) == \
        start - timedelta(days=1)
    assert core.parse_iso(posts["inside"]["scheduled_at"]) == \
        start + timedelta(days=17)
    assert core.parse_iso(posts["after"]["scheduled_at"]) == \
        start + timedelta(days=20)
    light = sorted(
        core.parse_iso(p["scheduled_at"])
        for p in posts.values()
        if "خفيف" in p["content"]["text"])
    assert light == [start, start + timedelta(days=2),
                     start + timedelta(days=4)]
    # A start already past at confirm time refuses safely.
    stale = dict(plan, start_at=iso(NOW - timedelta(days=2)))
    bot2 = FakeBot([ch])
    assert run(ms.execute(bot2, update(), context(), stale))
    assert bot2.store.list("posts") == []


# ------------------------------------------------------ channel refs
def test_channel_resolution_by_id_username_chat_id():
    a = channel("ch_-1001", "كهرباء", -1001, username="@Alpha")
    b = channel("ch_-1002", "كهرباء", -1002, username="@Beta")
    c = channel("ch_-1003", "كهرباء اليوم", -1003)
    other = channel("ch_-9999", "غيري", -9999, username="@Other")
    other["added_by"] = 99
    bot = FakeBot([a, b, c, other])
    own = bot.own_channels_all(UID)
    resolve = lambda name: ms.resolve_channel_ref(  # noqa: E731
        own, name, match_fn=bot.match_channels)
    assert resolve("ch_-1002")["id"] == "ch_-1002"
    assert resolve("@alpha")["id"] == "ch_-1001"
    assert resolve("https://t.me/Beta")["id"] == "ch_-1002"
    assert resolve("-1003")["id"] == "ch_-1003"
    assert resolve(-1001)["id"] == "ch_-1001"
    assert resolve("كهرباء (@Beta)")["id"] == "ch_-1002"
    assert resolve("كهرباء (-1001)")["id"] == "ch_-1001"
    assert resolve("كهرباء اليوم")["id"] == "ch_-1003"
    # Ambiguity / contradiction / not-owned: never guessed.
    assert resolve("كهرباء") is None       # two exact titles
    assert resolve("كهربا") is None        # similar names
    assert resolve("كهرباء اليو") is None  # fuzzy among similars
    assert resolve("كهرباء اليوم (@Alpha)") is None
    assert resolve("@Other") is None
    assert resolve("-9999") is None
    # Both execution paths share the resolver.
    assert ms._choose(bot, UID, ["@Beta"])[0]["id"] == "ch_-1002"
    assert ms._choose(bot, UID, ["كهرباء"]) is None
    plan = {"action": "conditional_posts", "channel_name": -1002,
            "options": [{"label": "أ", "text": "1"},
                        {"label": "ب", "text": "2"}]}
    assert p5.enrich(bot, UID, plan)
    assert plan["channel_id"] == "ch_-1002"
    plan = {"action": "silence_alert", "days": 1, "enabled": True,
            "channel_names": ["كهرباء"], "all_channels": False}
    assert not p5.enrich(bot, UID, plan)


def test_ai_channel_refs_and_prompt():
    entries = [{"title": "كهرباء", "username": "@Alpha"},
               {"title": "كهرباء", "chat_id": -1002},
               {"title": "لافزو"}]
    assert ai_assistant.channel_refs(entries) == [
        "كهرباء (@Alpha)", "كهرباء (-1002)", "لافزو"]
    mapping = ai_assistant._channel_ref_map(entries)
    assert mapping["كهرباء"] is None
    assert mapping["@alpha"] == "كهرباء (@Alpha)"
    assert mapping["-1002"] == "كهرباء (-1002)"
    prompt = ai_assistant.build_prompt(
        "انشر في قناتي", [], "Asia/Riyadh",
        core.now_tz("Asia/Riyadh"), channel_titles=entries)
    assert "كهرباء (@Alpha)" in prompt
    assert "parenthetical" in prompt
    assert "start_at" in prompt and "expires_at" in prompt


# --------------------------------------------------- media per channel
def _media(monkeypatch, result, request, channels):
    monkeypatch.setattr(
        ai_assistant, "_gemini_json",
        lambda parts, opener=None: result)
    return ai_assistant.call_gemini_media_publish(
        ("image/jpeg", b"x"), request, channels, "Asia/Riyadh",
        core.now_tz("Asia/Riyadh"))


def test_media_per_channel_caption_and_time(monkeypatch):
    tomorrow = (NOW + timedelta(days=1)).astimezone(
        core.tz("Asia/Riyadh"))
    day = tomorrow.strftime("%Y-%m-%d")
    result = _media(monkeypatch, {
        "targets": [
            {"channel_name": "كهرباء (@Alpha)",
             "caption": "وصف عربي",
             "new_time": f"{day} 20:00"},
            {"channel_name": "@Beta",
             "caption": "English caption",
             "new_time": f"{day} 09:00"}],
        "immediate": True},
        "انشرها في القناتين بوصف مختلف ووقت مختلف لكل قناة",
        [{"title": "كهرباء", "username": "@Alpha"},
         {"title": "كهرباء", "username": "@Beta"}])
    assert "clarify" not in result
    by_name = {t["channel_name"]: t for t in result["targets"]}
    assert by_name["كهرباء (@Alpha)"]["caption"] == "وصف عربي"
    assert by_name["كهرباء (@Beta)"]["caption"] == \
        "English caption"
    # Earliest is the base; the later keeps its own moment.
    assert by_name["كهرباء (@Beta)"]["delay_hours"] == 0
    assert by_name["كهرباء (@Alpha)"]["delay_hours"] == 11
    assert result["immediate"] is False
    assert result["new_time"] == \
        by_name["كهرباء (@Beta)"]["new_time"]


def test_media_ambiguous_and_collapsed_guards(monkeypatch):
    channels = [{"title": "كهرباء", "username": "@Alpha"},
                {"title": "كهرباء", "username": "@Beta"}]
    result = _media(monkeypatch, {
        "targets": [{"channel_name": "كهرباء", "caption": "وصف"}],
        "immediate": True}, "انشرها في كهرباء الحين", channels)
    assert "clarify" in result
    result = _media(monkeypatch, {
        "targets": [
            {"channel_name": "@Alpha", "caption": "نفس الوصف"},
            {"channel_name": "@Beta", "caption": "نفس الوصف"}],
        "immediate": True},
        "انشرها في القناتين بوصف مختلف لكل قناة", channels)
    assert "clarify" in result
    result = _media(monkeypatch, {
        "targets": [
            {"channel_name": "@Alpha", "caption": "أ"},
            {"channel_name": "@Beta", "caption": "ب"}],
        "immediate": True},
        "انشرها في القناتين بوقت مختلف لكل قناة", channels)
    assert "clarify" in result
    # All-channels with distinct refs resolves every channel.
    result = _media(monkeypatch, {
        "targets": [
            {"channel_name": "كهرباء (@Alpha)", "caption": "أ"},
            {"channel_name": "كهرباء (@Beta)", "caption": "ب"}],
        "immediate": True}, "انشرها في كل قنواتي الحين", channels)
    assert len(result["targets"]) == 2


# ------------------------------------------------------ compound depth
def test_compound_depth_bounded_and_cost_fails_closed():
    normal = {"action": "compound", "steps": [
        {"action": "create_posts", "posts": [1, 2, 3]},
        {"action": "delete_posts"}]}
    assert ai_assistant.plan_cost(normal) == 4
    assert ai_assistant.growth_plan_cost(normal) == 4
    deep = {"action": "compound", "steps": []}
    cursor = deep
    for _ in range(5000):
        nxt = {"action": "compound", "steps": []}
        cursor["steps"] = [nxt]
        cursor = nxt
    cursor["steps"] = [{"action": "create_post"}]
    assert ai_assistant.plan_cost(deep) == \
        ai_assistant._PLAN_COST_CAP
    cyclic = {"action": "compound", "steps": []}
    cyclic["steps"] = [cyclic]
    assert ai_assistant.plan_cost(cyclic) == \
        ai_assistant._PLAN_COST_CAP
    wide = {"action": "compound",
            "steps": [{"action": "create_post"}] * 5000}
    assert ai_assistant.plan_cost(wide) == \
        ai_assistant._PLAN_COST_CAP
    # Coercion/normalization survive the same shapes.
    ai_assistant._normalize_action_name(deep)
    ai_assistant._coerce_numbers(deep)
    action = {"action": "compound", "steps": [
        {"action": "delete-post", "positions": "1,2",
         "threshold": "٥"}]}
    ai_assistant._normalize_action_name(action)
    ai_assistant._coerce_numbers(action)
    assert action["steps"][0]["action"] == "delete_posts"
    assert action["steps"][0]["positions"] == [1, 2]
    assert action["steps"][0]["threshold"] == 5
