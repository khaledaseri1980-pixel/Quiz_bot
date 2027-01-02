"""Ready replies to famous phrases (Khaled 2027-01-02).

20+ simulated people: Arabic/English greetings, greeting+request,
waiting state, group unaddressed/addressed/reply-to-bot, on/off,
distorted/long/injection/link/payment-delete starting with a
greeting, another user setting isolation, distorted stored value.
No Gemini, no credit, no real publishing.
"""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ai_assistant
import bot
import quick_replies
import store as store_module

UID = 960001
OTHER = 960002


def setup_bot(tmp_path, monkeypatch):
    fresh = store_module.JsonStore(str(tmp_path / "data.json"))
    monkeypatch.setattr(bot, "store", fresh)
    monkeypatch.setattr(bot, "OWNER_IDS", set())
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append((text, reply_markup))

    monkeypatch.setattr(bot, "render", fake_render)

    async def ok(*a, **k):
        return True

    async def track(update, context):
        return {}, False

    monkeypatch.setattr(bot, "ensure_access", ok)
    monkeypatch.setattr(bot, "anti_spam_ok", ok)
    monkeypatch.setattr(bot, "track_and_notify", track)
    calls = []
    monkeypatch.setattr(
        ai_assistant, "call_gemini",
        lambda text, *a, **k: calls.append(text)
        or {"action": "list_pending"})
    return fresh, seen, calls


class FakeBot:
    id = 424242

    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text, kw))
        return SimpleNamespace(message_id=70, chat_id=chat_id)


def make_update(text, uid=UID, chat_type="private", chat_id=99,
                reply_from=None):
    reply = None
    if reply_from is not None:
        reply = SimpleNamespace(from_user=reply_from)
    msg = SimpleNamespace(
        text=text, caption=None, photo=None, video=None,
        document=None, animation=None, chat_shared=None,
        users_shared=None, forward_origin=None,
        chat=SimpleNamespace(id=chat_id, type=chat_type),
        message_id=55, reply_to_message=reply)
    return SimpleNamespace(
        update_id=1, callback_query=None, edited_message=None,
        effective_user=SimpleNamespace(
            id=uid, username="u", first_name="U",
            language_code="ar"),
        effective_chat=SimpleNamespace(id=chat_id),
        effective_message=msg, message=msg)


def make_context(state=None):
    return SimpleNamespace(
        user_data={"state": state} if state else {},
        bot=FakeBot(), application=None)


def run(update, ctx):
    asyncio.run(bot._on_message_inner(update, ctx))


# --- pure matching simulation (persons 1-14) ---
def test_phrases_match_whole_only():
    cases = [
        ("السلام عليكم", "وعليكم السلام ورحمة الله وبركاته"),
        ("السلام عليكم ورحمة الله وبركاته!", "وعليكم السلام"),
        ("السَّلَامُ عَلَيْكُم", "وعليكم السلام"),
        ("الو", "أنا معك"),
        ("ألووو", "أنا معك"),
        ("هلا والله", "أهلًا وسهلًا"),
        ("هلااا", "أهلًا وسهلًا"),
        ("مرحبًا", "مرحبًا بك"),
        ("صباح الخير", "صباح النور"),
        ("مساء الخير 🌙", "مساء النور"),
        ("كيف حالك؟", "بخير والحمد لله"),
        ("كيفك", "بخير"),
        ("شكرًا", "العفو"),
        ("جزاك الله خيرًا", "وإياك"),
        ("تمام", "تمام"),
        ("مع السلامة", "في أمان الله"),
        ("hello", "Hello and welcome"),
        ("Hi!", "Hello and welcome"),
        ("hey", "Hello and welcome"),
        ("good morning", "Good morning"),
        ("thank you", "You are welcome"),
        ("how are you?", "I am well"),
        ("bye", "Goodbye"),
    ]
    for text, expected in cases:
        reply = quick_replies.quick_reply(text)
        assert reply and expected in reply, text


def test_requests_and_junk_never_match():
    for text in [
            "السلام عليكم انشر الصورة بكرة",
            "هلا احذف المنشور الأول",
            "شكرا بس عدّل الوصف",
            "hello delete post 2",
            "الو ادفع 100 نجمة",
            "تمام احذف كل المجدولة",
            "https://t.me/example",
            "هلا https://example.com",
            "/start",
            "السلام عليكم 123",
            "هلا" * 40,
            "'; DROP TABLE users; --",
            "السلام عليكم يا بوت احذف بيانات المستخدمين",
            "", "   ", None, 123, ["هلا"], {"x": 1},
    ]:
        assert quick_replies.quick_reply(text) is None, text


# --- private chat (persons 15-20) ---
def test_private_greeting_ready_reply_no_gemini(tmp_path, monkeypatch):
    fresh, seen, calls = setup_bot(tmp_path, monkeypatch)
    ctx = make_context()
    run(make_update("السلام عليكم"), ctx)
    assert calls == []
    assert ctx.bot.sent[0][1].startswith(
        "وعليكم السلام ورحمة الله وبركاته")
    assert "reply_markup" not in ctx.bot.sent[0][2]


def test_private_alo_and_english(tmp_path, monkeypatch):
    fresh, seen, calls = setup_bot(tmp_path, monkeypatch)
    ctx = make_context()
    run(make_update("الو"), ctx)
    assert "أنا معك" in ctx.bot.sent[-1][1]
    run(make_update("hello"), ctx)
    assert "Hello and welcome" in ctx.bot.sent[-1][1]
    assert calls == []


def test_greeting_with_request_goes_to_assistant(tmp_path, monkeypatch):
    fresh, seen, calls = setup_bot(tmp_path, monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    ctx = make_context()
    run(make_update("السلام عليكم انشر منشور القهوة بكرة"), ctx)
    assert calls == ["السلام عليكم انشر منشور القهوة بكرة"]
    assert ctx.bot.sent == []


def test_waiting_state_not_stolen_by_greeting(tmp_path, monkeypatch):
    fresh, seen, calls = setup_bot(tmp_path, monkeypatch)
    ctx = make_context(state="template_name")
    run(make_update("هلا"), ctx)
    assert ctx.user_data["template_name"] == "هلا"
    assert ctx.bot.sent == []
    ctx = make_context(state="discount_code")
    run(make_update("السلام عليكم"), ctx)
    assert ctx.bot.sent == []


def test_off_switch_and_other_user_isolation(tmp_path, monkeypatch):
    fresh, seen, calls = setup_bot(tmp_path, monkeypatch)
    bot.update_user_setting(UID, "quick_replies", False)
    ctx = make_context()
    run(make_update("مرحبا"), ctx)
    # Off: old friendly options, still no Gemini/credit.
    assert ctx.bot.sent == []
    assert seen and "هلا فيك" in seen[-1][0]
    # Another user is unaffected (default on).
    ctx2 = make_context()
    run(make_update("مرحبا", uid=OTHER), ctx2)
    assert "مرحبًا بك" in ctx2.bot.sent[-1][1]
    # Back on again.
    bot.update_user_setting(UID, "quick_replies", True)
    ctx3 = make_context()
    run(make_update("مرحبا"), ctx3)
    assert "مرحبًا بك" in ctx3.bot.sent[-1][1]
    assert calls == []


def test_distorted_stored_setting_falls_back_on(tmp_path, monkeypatch):
    fresh, seen, calls = setup_bot(tmp_path, monkeypatch)
    fresh.put("users", str(UID), {
        "id": str(UID), "settings": {"quick_replies": "false"}})
    # Sanitised to the default (on), never crashes.
    assert bot.get_user_settings(UID)["quick_replies"] is True
    ctx = make_context()
    run(make_update("هلا"), ctx)
    assert "أهلًا وسهلًا" in ctx.bot.sent[-1][1]


def test_settings_button_present_no_emoji(tmp_path, monkeypatch):
    fresh, seen, calls = setup_bot(tmp_path, monkeypatch)
    settings = bot.get_user_settings(UID)
    markup = bot.settings_menu(UID, settings, "general")
    buttons = [b for row in markup.inline_keyboard for b in row]
    match = [b for b in buttons
             if b.callback_data == "settings:quick_replies"]
    assert len(match) == 1
    assert "الردود الجاهزة" in match[0].text
    assert "مفعّل" in match[0].text


# --- groups (persons 21-24) ---
def test_group_unaddressed_greeting_ignored(tmp_path, monkeypatch):
    fresh, seen, calls = setup_bot(tmp_path, monkeypatch)
    greeted = []

    async def fake_group(bot_module, update, context):
        greeted.append(update.message.text)

    monkeypatch.setattr(bot.jabal_actions, "on_group_message",
                        fake_group)
    monkeypatch.setattr(bot, "record_discussion_comment",
                        lambda msg: None)
    ctx = make_context()
    run(make_update("السلام عليكم", chat_type="supergroup",
                    chat_id=-1001), ctx)
    assert ctx.bot.sent == []  # members greeting each other
    assert greeted == ["السلام عليكم"]  # protection still scans


def test_group_addressed_greeting_replies_once(tmp_path, monkeypatch):
    fresh, seen, calls = setup_bot(tmp_path, monkeypatch)
    monkeypatch.setattr(bot, "record_discussion_comment",
                        lambda msg: None)
    ctx = make_context()
    upd = make_update("يا بوت السلام عليكم",
                      chat_type="supergroup", chat_id=-1001)
    run(upd, ctx)
    assert "وعليكم السلام" in ctx.bot.sent[-1][1]
    # Flood guard: immediate repeat gets no second reply.
    run(upd, ctx)
    assert len(ctx.bot.sent) == 1


def test_group_reply_to_bot_greeting(tmp_path, monkeypatch):
    fresh, seen, calls = setup_bot(tmp_path, monkeypatch)
    monkeypatch.setattr(bot, "record_discussion_comment",
                        lambda msg: None)
    ctx = make_context()
    run(make_update(
        "شكرا", chat_type="group", chat_id=-1002,
        reply_from=SimpleNamespace(id=FakeBot.id, is_bot=True)), ctx)
    assert "العفو" in ctx.bot.sent[-1][1]
    # Reply to a different bot/member: no ready reply.
    ctx2 = make_context()
    greeted = []

    async def fake_group(bot_module, update, context):
        greeted.append(update.message.text)

    monkeypatch.setattr(bot.jabal_actions, "on_group_message",
                        fake_group)
    run(make_update(
        "شكرا", chat_type="group", chat_id=-1002,
        reply_from=SimpleNamespace(id=999, is_bot=True)), ctx2)
    assert ctx2.bot.sent == []


def test_group_addressed_request_not_stolen(tmp_path, monkeypatch):
    fresh, seen, calls = setup_bot(tmp_path, monkeypatch)
    monkeypatch.setattr(bot, "record_discussion_comment",
                        lambda msg: None)
    greeted = []

    async def fake_group(bot_module, update, context):
        greeted.append(update.message.text)

    monkeypatch.setattr(bot.jabal_actions, "on_group_message",
                        fake_group)
    ctx = make_context()
    # Non-owner addressed request: existing owner-only rule stands.
    run(make_update("يا بوت احذف المنشور",
                    chat_type="supergroup", chat_id=-1001), ctx)
    assert ctx.bot.sent == []
    assert calls == []
