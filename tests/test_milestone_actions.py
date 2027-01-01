"""Fourth ten word features (Khaled «سويها»): conditional post,
milestone celebration, reorder by importance, merge, quote image,
stronger title, vacation mode, announce all, copy channel settings,
daily suggestion. Gemini mocked; nothing real is published."""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ai_assistant
import bot
import core
import milestone_actions
import store as store_module

UID = 970001


def setup_bot(tmp_path, monkeypatch):
    fresh = store_module.JsonStore(str(tmp_path / "data.json"))
    monkeypatch.setattr(bot, "store", fresh)
    monkeypatch.setattr(bot, "OWNER_IDS", set())
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    fresh.put("subscriptions", str(UID), {
        "id": str(UID), "user_id": UID, "plan": "pro",
        "expires_at": core.iso(datetime.now(timezone.utc)
                               + timedelta(days=20))})
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append((text, reply_markup))

    monkeypatch.setattr(bot, "render", fake_render)
    return fresh, seen


def add_channel(fresh, cid, title, chat_id, **extra):
    fresh.put("channels", cid, {
        "id": cid, "chat_id": chat_id, "title": title,
        "added_by": UID, "paused": False, **extra})


def add_pending(fresh, pid, channel_doc, chat_id, title, text, when):
    fresh.put("posts", pid, {
        "id": pid, "channel_doc": channel_doc,
        "channel_id": chat_id, "channel_title": title,
        "content": {"type": "text", "text": text},
        "caption": "", "buttons": [], "status": "pending",
        "scheduled_at": core.iso(when), "created_by": UID,
        "content_hash": "h-" + pid, "attempts": 0})


def add_published(fresh, pid, channel_doc, chat_id, title, text):
    when = datetime.now(timezone.utc) - timedelta(days=1)
    fresh.put("posts", pid, {
        "id": pid, "channel_doc": channel_doc,
        "channel_id": chat_id, "channel_title": title,
        "content": {"type": "text", "text": text},
        "caption": "", "buttons": [], "status": "published",
        "scheduled_at": core.iso(when),
        "published_at": core.iso(when), "message_id": 500,
        "created_by": UID, "content_hash": "h-" + pid})


def make_update(text=None):
    return SimpleNamespace(
        update_id=1, callback_query=None,
        effective_user=SimpleNamespace(
            id=UID, username="u", first_name="U",
            language_code="ar"),
        effective_chat=SimpleNamespace(id=99),
        effective_message=SimpleNamespace(message_id=50, chat_id=99),
        message=SimpleNamespace(text=text))


class FakeBot:
    def __init__(self, members=0):
        self.messages = []
        self.photos = []
        self.edited_texts = []
        self.deleted = []
        self.members = members
        self._mid = 100

    def _next(self):
        self._mid += 1
        return SimpleNamespace(
            message_id=self._mid, chat_id=99,
            photo=[SimpleNamespace(file_id="ph-new",
                                   file_unique_id="u-new")])

    async def send_message(self, chat_id, text, reply_markup=None):
        self.messages.append((chat_id, text))
        return self._next()

    async def send_photo(self, chat_id, photo, caption=None,
                         reply_markup=None):
        data = photo.read() if hasattr(photo, "read") else photo
        self.photos.append((chat_id, data, caption, reply_markup))
        return self._next()

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))

    async def edit_message_text(self, text, chat_id=None,
                                message_id=None):
        self.edited_texts.append((chat_id, message_id, text))

    async def edit_message_caption(self, chat_id=None,
                                   message_id=None, caption=None):
        self.edited_texts.append((chat_id, message_id, caption))

    async def get_chat_member_count(self, chat_id):
        return self.members


def make_context(members=0):
    ctx = SimpleNamespace(user_data={}, bot=FakeBot(members),
                          application=SimpleNamespace(bot=None))
    ctx.application.bot = ctx.bot
    return ctx


def ask(monkeypatch, action, text, members=0):
    monkeypatch.setattr(ai_assistant, "call_gemini",
                        lambda *a, **k: dict(action))
    ctx = make_context(members)
    asyncio.run(bot.ai_request_received(make_update(text), ctx, text))
    return ctx


def confirm(ctx):
    asyncio.run(bot.ai_execute(make_update(), ctx))


def test_conditional_post_waits_then_publishes(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001, stats_history=[
        {"date": "2027-01-01", "subscribers": 900}])
    ctx = ask(monkeypatch, {
        "action": "conditional_post", "text": "وصلنا ألف مشترك",
        "channel_names": ["كهربيديا"], "threshold": 1000},
        "انشرها إذا وصل المشتركون 1000")
    assert "1000" in seen[-1][0] and "900" in seen[-1][0]
    assert fresh.list("conditional_posts") == []
    confirm(ctx)
    docs = fresh.list("conditional_posts")
    assert len(docs) == 1 and docs[0]["status"] == "waiting"
    app = SimpleNamespace(bot=FakeBot(members=950))
    sent = asyncio.run(milestone_actions.conditional_check(
        bot, app, force=True))
    assert sent == 0 and fresh.list("posts") == []
    app = SimpleNamespace(bot=FakeBot(members=1005))
    sent = asyncio.run(milestone_actions.conditional_check(
        bot, app, force=True))
    assert sent == 1
    posts = fresh.list("posts")
    assert posts[0]["status"] == "published"
    assert app.bot.messages[0][1] == "وصلنا ألف مشترك"
    assert fresh.list("conditional_posts")[0]["status"] == "published"


def test_milestone_celebration_every_100(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001, stats_history=[
        {"date": "2027-01-01", "subscribers": 250}])
    ctx = ask(monkeypatch, {
        "action": "milestone_celebration",
        "channel_names": ["كهربيديا"], "step": 100,
        "text": "وصلنا {count} مشترك، شكرًا لكم"},
        "سوّ منشور احتفال كل 100 مشترك")
    assert "{count}" in seen[-1][0]
    confirm(ctx)
    doc = fresh.list("milestones")[0]
    assert doc["next_at"] == 300
    app = SimpleNamespace(bot=FakeBot(members=320))
    sent = asyncio.run(milestone_actions.milestones_check(
        bot, app, force=True))
    assert sent == 1
    assert app.bot.messages[0][1] == "وصلنا 300 مشترك، شكرًا لكم"
    assert fresh.list("milestones")[0]["next_at"] == 400
    # Same count again: no second celebration.
    sent = asyncio.run(milestone_actions.milestones_check(
        bot, app, force=True))
    assert sent == 0


def test_reorder_pending_by_importance(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    now = datetime.now(timezone.utc)
    add_pending(fresh, "p1", "ch1", -1001, "كهربيديا",
                "منشور عادي", now + timedelta(days=1))
    add_pending(fresh, "p2", "ch1", -1001, "كهربيديا",
                "منشور مهم جدًا", now + timedelta(days=2))
    add_pending(fresh, "p3", "ch1", -1001, "كهربيديا",
                "منشور متوسط", now + timedelta(days=3))
    ctx = ask(monkeypatch, {
        "action": "reorder_pending", "order": [2, 3, 1]},
        "رتب منشوراتي المجدولة حسب الأهمية")
    assert seen[-1][0].index("مهم") < seen[-1][0].index("عادي")
    confirm(ctx)
    posts = {p["id"]: p for p in fresh.list("posts")}
    assert posts["p2"]["scheduled_at"] < posts["p3"]["scheduled_at"] \
        < posts["p1"]["scheduled_at"]


def test_merge_two_posts(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    now = datetime.now(timezone.utc)
    add_pending(fresh, "p1", "ch1", -1001, "كهربيديا",
                "الجزء الأول عن المحرك", now + timedelta(days=1))
    add_pending(fresh, "p2", "ch1", -1001, "كهربيديا",
                "الجزء الثاني عن المحرك", now + timedelta(days=2))
    ctx = ask(monkeypatch, {
        "action": "merge_posts", "positions": [1, 2],
        "text": "المحرك كاملًا في منشور واحد"},
        "امزج منشورين في منشور واحد")
    assert "المحرك كاملًا" in seen[-1][0]
    confirm(ctx)
    posts = {p["id"]: p for p in fresh.list("posts")}
    merged = [p for p in posts.values()
              if p["content"].get("text")
              == "المحرك كاملًا في منشور واحد"]
    assert len(merged) == 1
    assert merged[0]["status"] == "pending"
    assert "p1" not in posts
    assert any(t.get("id") == "p1" or t.get("post_id") == "p1"
               for t in fresh.list("trash"))


def test_quote_image_preview_then_publish(tmp_path, monkeypatch):
    fresh, _seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001,
                signature="تابعنا للمزيد")
    ctx = ask(monkeypatch, {
        "action": "quote_image",
        "text": "الكهرباء لا ترى لكن أثرها يضيء كل بيت",
        "channel_names": ["كهربيديا"]},
        "انشر ذا النص كصورة")
    # Preview is the actual designed image, sent to the user only.
    assert len(ctx.bot.photos) == 1
    chat_id, png, caption, markup = ctx.bot.photos[0]
    assert chat_id == 99 and png[:8] == b"\x89PNG\r\n\x1a\n"
    assert markup is not None
    assert fresh.list("posts") == []
    confirm(ctx)
    assert ctx.bot.photos[-1][0] == -1001
    posts = fresh.list("posts")
    assert posts[0]["status"] == "published"
    assert posts[0]["content"]["type"] == "photo"


def test_quote_image_bytes_arabic_png():
    png = milestone_actions.quote_image_bytes(
        "اقتباس عربي قصير", {"title": "قناتي"})
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and len(png) > 5000


def test_stronger_title_edits_last_post(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    add_published(fresh, "p1", "ch1", -1001, "كهربيديا",
                  "منشور عن المحرك\n\nتفاصيل المحرك كاملة هنا")
    ctx = ask(monkeypatch, {
        "action": "stronger_title",
        "new_title": "المحرك الذي لا يعرفه أحد",
        "channel_names": ["كهربيديا"]},
        "اقترح عنوانًا أقوى لآخر منشور وعدّله")
    assert "المحرك الذي لا يعرفه أحد" in seen[-1][0]
    assert ctx.bot.edited_texts == []
    confirm(ctx)
    assert ctx.bot.edited_texts[0][2].startswith(
        "المحرك الذي لا يعرفه أحد")
    assert "تفاصيل المحرك" in ctx.bot.edited_texts[0][2]


def test_vacation_mode_light_and_postpones(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    now = datetime.now(timezone.utc)
    add_pending(fresh, "p1", "ch1", -1001, "كهربيديا",
                "منشور عادي أثناء الإجازة", now + timedelta(days=3))
    ctx = ask(monkeypatch, {
        "action": "vacation_mode", "days": 14, "interval_days": 2,
        "posts": [{"text": f"محتوى خفيف {i}"} for i in range(1, 8)],
        "channel_names": ["كهربيديا"]},
        "جدول إجازتي أسبوعين محتوى خفيف")
    assert "14" in seen[-1][0]
    confirm(ctx)
    posts = fresh.list("posts")
    light = [p for p in posts
             if "محتوى خفيف" in (p["content"].get("text") or "")]
    assert len(light) == 7
    regular = next(p for p in posts if p["id"] == "p1")
    assert core.parse_iso(regular["scheduled_at"]) \
        > now + timedelta(days=14)


def test_announce_all_channels(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    add_channel(fresh, "ch2", "لافزو", -1002)
    ctx = ask(monkeypatch, {
        "action": "announce_all",
        "text": "تنبيه صيانة: النشر يتوقف ساعة"},
        "انشر تنبيه صيانة في كل قنواتي")
    assert "كهربيديا" in seen[-1][0] and "لافزو" in seen[-1][0]
    assert fresh.list("posts") == []
    confirm(ctx)
    assert sorted(c for c, _t in ctx.bot.messages) == [-1002, -1001]
    assert all(p["status"] == "published"
               for p in fresh.list("posts"))


def test_copy_channel_settings(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001,
                signature="توقيع كهربيديا", default_time="21:00",
                default_template_id="tpl1", quote_color="#2563eb")
    add_channel(fresh, "ch2", "لافزو", -1002)
    ctx = ask(monkeypatch, {
        "action": "copy_channel_settings",
        "source_name": "كهربيديا", "target_name": "لافزو"},
        "انسخ إعدادات قناة لقناة ثانية")
    assert "توقيع كهربيديا" in seen[-1][0]
    confirm(ctx)
    target = fresh.get("channels", "ch2")
    assert target["signature"] == "توقيع كهربيديا"
    assert target["default_time"] == "21:00"
    assert target["default_template_id"] == "tpl1"
    assert target["quote_color"] == "#2563eb"


def test_daily_suggestion_with_ready_titles(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    add_channel(fresh, "ch1", "كهربيديا", -1001)
    ask(monkeypatch, {
        "action": "daily_suggestion",
        "message": "اليوم انشر عن سلامة المقابس، جدولك فاضي "
                   "وآخر منشوراتك عن المحركات",
        "ideas": ["لماذا يسخن المقبس", "فحص المقبس في دقيقة"]},
        "قول لي وش أنشر اليوم")
    assert "سلامة المقابس" in seen[-1][0]
    assert "لماذا يسخن المقبس" in seen[-1][0]
    assert fresh.list("posts") == []
