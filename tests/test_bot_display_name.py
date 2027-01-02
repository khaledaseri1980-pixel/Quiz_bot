"""Custom bot display name per group/channel (Khaled 2027-01-01).

Scenarios: normal owner, impersonator, link/markup injection,
staff/stranger trying to set it, malformed stored data, preview
then cancel, save then back to default.
"""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import jabal_actions as jb
from test_jabal_actions import FakeBot, FakeStore, channel, make_B


def _ctx():
    return SimpleNamespace(
        bot=FakeBot({(-1001, 10): ("administrator", True)}),
        user_data={})


def _upd(uid):
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=uid),
        callback_query=None, message=None)


def _render_capture(B):
    seen = {}

    async def render(update, context, text, reply_markup=None,
                     **kw):
        seen["text"] = text
        seen["markup"] = reply_markup
    B.render = render
    return seen


def test_clean_name_accepts_plain_arabic_and_english():
    assert jb.clean_bot_display_name("حارس المجموعة") == (
        "حارس المجموعة", "")
    assert jb.clean_bot_display_name("  Group   Guard ") == (
        "Group Guard", "")


def test_clean_name_rejects_impersonation_links_and_injection():
    for raw in ("دعم تلجرام", "Telegram Support", "المشرف الرسمي",
                "@evilbot", "t.me/evil", "https://evil.example",
                "www.evil.example", "*حارس*", "[حارس](x)",
                "حارس\u202eمخفي", "حارس\nسطر", "x" * 33, "12345",
                "", "   "):
        name, err = jb.clean_bot_display_name(raw)
        assert name == "" and err, raw


def test_signed_welcome_rules_and_idempotent():
    ch = {"title": "قناتي", "bot_display_name": "حارس المجموعة"}
    assert jb.welcome_text(ch, "سارة").startswith(
        "حارس المجموعة\nأهلًا بك سارة")
    assert jb.rules_text(ch).startswith("حارس المجموعة\nقوانين")
    once = jb.signed_text(ch, "تحذير")
    assert jb.signed_text(ch, once) == once
    plain = {"title": "قناتي"}
    assert jb.signed_text(plain, "تحذير") == "تحذير"


def test_malformed_stored_name_never_signs():
    for bad in ("@evil", "https://evil.example", 123, None,
                ["حارس"], {"x": 1}):
        ch = {"title": "ق", "bot_display_name": bad}
        assert jb.bot_display_name(ch) == ""
        assert jb.signed_text(ch, "نص") == "نص"


def test_owner_preview_save_and_clear():
    store = FakeStore()
    ch = channel(store, owner=10)
    B = make_B(store)
    seen = _render_capture(B)
    ctx = _ctx()
    ctx.user_data.update({"state": "jb_bot_name",
                          "jb_channel": "ch1"})
    asyncio.run(jb.on_state(B, _upd(10), ctx, "jb_bot_name",
                            "حارس المجموعة"))
    assert "معاينة قبل الحفظ" in seen["text"]
    assert "حارس المجموعة\nأهلًا بك" in seen["text"]
    assert "ما يتغير" in seen["text"]
    assert not ch.get("bot_display_name")  # preview only
    asyncio.run(jb.on_callback(B, _upd(10), ctx,
                               "jb:botname_do:ch1"))
    assert ch["bot_display_name"] == "حارس المجموعة"
    asyncio.run(jb.on_callback(B, _upd(10), ctx,
                               "jb:botname_clear:ch1"))
    assert not ch.get("bot_display_name")


def test_preview_cancel_saves_nothing():
    store = FakeStore()
    ch = channel(store, owner=10)
    B = make_B(store)
    _render_capture(B)
    ctx = _ctx()
    asyncio.run(jb.on_state(B, _upd(10), ctx, "jb_bot_name",
                            "حارس المجموعة"))
    asyncio.run(jb.on_callback(B, _upd(10), ctx,
                               "jb:botname_cancel:ch1"))
    assert not ch.get("bot_display_name")


def test_staff_and_stranger_cannot_set_name():
    store = FakeStore()
    ch = channel(store, owner=10,
                 staff=[{"user_id": 20, "rank": "manager"}])
    B = make_B(store)
    seen = _render_capture(B)
    for uid in (20, 99):
        ctx = _ctx()
        ctx.user_data["jb_bot_name_pending"] = "حارس المجموعة"
        asyncio.run(jb.on_callback(B, _upd(uid), ctx,
                                   "jb:botname_do:ch1"))
        assert not ch.get("bot_display_name")
        asyncio.run(jb.on_state(B, _upd(uid), _ctx(),
                                "jb_bot_name", "حارس المجموعة"))
        assert not ch.get("bot_display_name")
    assert seen  # hub rendered instead


def test_name_screen_states_telegram_name_unchanged():
    store = FakeStore()
    channel(store, owner=10, bot_display_name="حارس المجموعة")
    B = make_B(store)
    seen = _render_capture(B)
    asyncio.run(jb.show_bot_name(B, _upd(10), _ctx(), "ch1"))
    assert "اسم البوت الأصلي في تلجرام" in seen["text"]
    assert "حارس المجموعة" in seen["text"]
    labels = [b.text for row in seen["markup"].inline_keyboard
              for b in row]
    assert "الرجوع للافتراضي" in labels
    assert "الرجوع" in labels


def test_parse_bot_name_word_request_scenarios():
    parse = jb.parse_bot_name_word_request
    assert parse("غير اسمك في مجموعة النقاش إلى حارس المجموعة") == {
        "action": "set", "name": "حارس المجموعة",
        "kind": "group", "target": "النقاش"}
    assert parse("سم نفسك حارس في قناتي")["kind"] == "channel"
    assert parse("ارجع لاسمك الافتراضي في المجموعة") == {
        "action": "reset", "name": "", "kind": "group",
        "target": ""}
    assert parse("call yourself Guard in my channel")["name"] \
        == "Guard"
    # Joke, negation, question and publish requests never run.
    for raw in ("لا تغير اسمك في مجموعتي إلى حارس",
                "ودي أغير اسمك هههه", "تقدر تغير اسمك؟",
                "انشر في قناتي غير اسمك",
                "يا جماعة غير اسمك في المجموعة إلى حارس هههه"):
        assert parse(raw) is None, raw


def test_word_request_owner_group_preview_then_save():
    store = FakeStore()
    ch = channel(store, owner=10, title="مجموعة النقاش",
                 chat_type="supergroup")
    B = make_B(store)
    seen = _render_capture(B)
    ctx = _ctx()
    handled = asyncio.run(jb.word_request(
        B, _upd(10), ctx,
        "غير اسمك في مجموعة النقاش إلى حارس المجموعة"))
    assert handled
    assert "معاينة قبل الحفظ" in seen["text"]
    assert not ch.get("bot_display_name")  # preview only
    asyncio.run(jb.on_callback(B, _upd(10), ctx,
                               "jb:botname_do:ch1"))
    assert ch["bot_display_name"] == "حارس المجموعة"
    # Reset by words also previews before clearing.
    handled = asyncio.run(jb.word_request(
        B, _upd(10), ctx, "ارجع لاسمك الافتراضي في المجموعة"))
    assert handled and "ما تغير شيء بعد" in seen["text"]
    assert ch["bot_display_name"] == "حارس المجموعة"
    asyncio.run(jb.on_callback(B, _upd(10), ctx,
                               "jb:botname_clear:ch1"))
    assert not ch.get("bot_display_name")


def test_word_request_staff_stranger_and_impersonation():
    store = FakeStore()
    ch = channel(store, owner=10, title="مجموعة النقاش",
                 chat_type="supergroup",
                 staff=[{"user_id": 20, "rank": "manager"}])
    B = make_B(store)
    seen = _render_capture(B)
    for uid in (20, 99):
        handled = asyncio.run(jb.word_request(
            B, _upd(uid), _ctx(),
            "غير اسمك في مجموعة النقاش إلى حارس المجموعة"))
        assert handled
        assert "لصاحب القناة أو المجموعة فقط" in seen["text"]
        assert not ch.get("bot_display_name")
    handled = asyncio.run(jb.word_request(
        B, _upd(10), _ctx(),
        "غير اسمك في مجموعتي إلى دعم تلجرام"))
    assert handled and "انتحال" in seen["text"]
    assert not ch.get("bot_display_name")
    handled = asyncio.run(jb.word_request(
        B, _upd(10), _ctx(),
        "غير اسمك في مجموعتي إلى @evilbot"))
    assert handled and not ch.get("bot_display_name")


def test_word_request_multiple_targets_picker_owner_only():
    store = FakeStore()
    first = channel(store, doc_id="ch1", chat_id=-1001, owner=10,
                    title="مجموعة أولى", chat_type="supergroup")
    second = channel(store, doc_id="ch2", chat_id=-1002, owner=10,
                     title="مجموعة ثانية", chat_type="supergroup")
    B = make_B(store)
    seen = _render_capture(B)
    ctx = _ctx()
    handled = asyncio.run(jb.word_request(
        B, _upd(10), ctx, "غير اسمك في مجموعتي إلى حارس"))
    assert handled and "في أي وحدة؟" in seen["text"]
    # A stranger pressing the picker button gets nowhere.
    asyncio.run(jb.on_callback(B, _upd(99), ctx,
                               "jb:botname_pick:ch2"))
    assert not second.get("bot_display_name")
    # Pending was dropped by the stranger attempt; ask again.
    ctx = _ctx()
    asyncio.run(jb.word_request(
        B, _upd(10), ctx, "غير اسمك في مجموعتي إلى حارس"))
    asyncio.run(jb.on_callback(B, _upd(10), ctx,
                               "jb:botname_pick:ch2"))
    assert "معاينة قبل الحفظ" in seen["text"]
    asyncio.run(jb.on_callback(B, _upd(10), ctx,
                               "jb:botname_cancel:ch2"))
    assert not first.get("bot_display_name")
    assert not second.get("bot_display_name")
