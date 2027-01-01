"""Back returns to the previous branch actually visited.

Khaled 2027-01-01: «لما ادخل على فرع لفرع ما يكون فيه زر رجوع
للسابق يكون موجود العودة للرئيسية فقط».
"""
import asyncio
import os
import sys
import time
from datetime import datetime, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot  # noqa: E402
import core  # noqa: E402
import store as store_module  # noqa: E402
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

OWNER = 424243
FREE = 8
NOW = datetime.now(timezone.utc)


def setup(tmp_path, monkeypatch):
    inner = store_module.JsonStore(str(tmp_path / "d.json"))
    monkeypatch.setattr(bot, "store", inner)
    monkeypatch.setattr(bot, "OWNER_IDS", {OWNER})
    bot.invalidate_owner_snapshot()
    for uid in (OWNER, FREE):
        inner.put("users", str(uid), {
            "id": str(uid), "user_id": uid, "username": "u",
            "first_name": "U", "first_seen": core.iso(NOW),
            "last_seen": core.iso(NOW), "welcomed": True,
            "forced_verified_at": core.iso(NOW),
            "settings": dict(bot.DEFAULT_USER_SETTINGS)})
    inner.put("channels", "c0", {
        "id": "c0", "chat_id": -1000, "title": "قناة",
        "username": "ch0", "added_by": OWNER, "paused": False})
    return inner


def make_cb(uid, data, context=None):
    edits = []

    class Query:
        message = SimpleNamespace(message_id=7, chat_id=uid)

        async def answer(self, *a, **kw):
            pass

        async def edit_message_text(self, text, reply_markup=None):
            edits.append((text, reply_markup))
            return SimpleNamespace(message_id=7, chat_id=uid)

    q = Query()
    q.data = data
    update = SimpleNamespace(
        effective_user=SimpleNamespace(
            id=uid, username="u", first_name="U", language_code="ar"),
        effective_chat=SimpleNamespace(id=uid),
        callback_query=q, message=None, update_id=None,
        effective_message=None)
    if context is None:
        context = SimpleNamespace(
            user_data={"_language": "ar", "_panel_message_id": 7,
                       "_panel_chat_id": uid},
            bot=SimpleNamespace(), application=None)
    return update, context, edits


def tap(uid, data, context):
    update, context, edits = make_cb(uid, data, context)
    asyncio.run(bot.on_callback(update, context))
    assert edits, data
    return edits[-1]


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard
            for b in row if b.callback_data]


def test_branch_to_branch_back_is_previous_not_home(
        tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    _u, ctx, _e = make_cb(OWNER, "settings")
    _text, markup = tap(OWNER, "settings", ctx)
    assert callbacks(markup)[-1] == "home"  # top level: home only
    _text, markup = tap(OWNER, "settings:sec:general", ctx)
    assert callbacks(markup)[-1] == "settings"
    # Language is a sub-branch whose coded back was home only.
    _text, markup = tap(OWNER, "language", ctx)
    assert "nav:back" in callbacks(markup)
    assert "القائمة الرئيسية" in labels(markup)
    assert "home" in callbacks(markup)
    # Back lands on the general settings branch, not the main menu.
    text, markup = tap(OWNER, "nav:back", ctx)
    assert "settings:sec:general" not in callbacks(markup)
    assert "language" in callbacks(markup)
    assert ctx.user_data["_nav_stack"] == [
        "settings", "settings:sec:general"]
    _text, markup = tap(OWNER, "settings", ctx)
    assert "settings:sec:general" in callbacks(markup)


def test_protection_tasks_back_to_protection(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    _u, ctx, _e = make_cb(OWNER, "jb:protection")
    tap(OWNER, "jb:protection", ctx)
    text, markup = tap(OWNER, "jb:tasks", ctx)
    assert "مهام الطاقم" in text
    assert callbacks(markup)[-1] == "jb:protection"
    text, markup = tap(OWNER, "jb:protection", ctx)
    assert "قسم الحماية" in text
    assert callbacks(markup)[-1] == "home"


def test_cross_door_entry_back_to_actual_previous(
        tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    _u, ctx, _e = make_cb(OWNER, "jb:tasks")
    ctx.user_data["_nav_stack"] = ["jb:dashboard:c0",
                                   "jb:door_manage:c0"]
    ctx.user_data["_nav_at"] = time.time()
    _text, markup = tap(OWNER, "jb:tasks", ctx)
    # Coded back was the protection home; the user came from the
    # channel management door, so back must return there.
    assert callbacks(markup)[-1] == "nav:back"
    _text, markup = tap(OWNER, "nav:back", ctx)
    assert ctx.user_data["_nav_stack"] == [
        "jb:dashboard:c0", "jb:door_manage:c0"]


def test_forged_and_malformed_back_lands_home(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    _u, ctx, _e = make_cb(OWNER, "nav:back")
    text, markup = tap(OWNER, "nav:back", ctx)
    assert "channels" in callbacks(markup)  # main menu
    ctx.user_data["_nav_stack"] = ["toggle:x", 123, "x" * 200,
                                   "post_del_do:p1"]
    ctx.user_data["_nav_at"] = time.time()
    text, markup = tap(OWNER, "nav:back", ctx)
    assert "channels" in callbacks(markup)


def test_back_to_owner_screen_still_checks_permission(
        tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    _u, ctx, _e = make_cb(FREE, "nav:back")
    ctx.user_data["_nav_stack"] = ["owner_dash", "settings"]
    ctx.user_data["_nav_at"] = time.time()
    text, _markup = tap(FREE, "nav:back", ctx)
    assert "صلاحية" in text


def test_actions_never_enter_stack():
    for data in ("toggle:x", "post_del_do:p1", "plan_buy:basic",
                 "jb:protect_toggle:c0:lock_links", "jb:task_done:t1",
                 "owner_code_delete_do:x", "join_check", "nav:back"):
        assert not bot._is_nav_screen(data), data
    for data in ("settings", "jb:tasks", "jb:door_manage:c0",
                 "ch:c0", "post:p1", "owner_dash"):
        assert bot._is_nav_screen(data), data


def test_expired_stack_starts_over():
    ctx = SimpleNamespace(user_data={
        "_nav_stack": ["settings", "language"],
        "_nav_at": time.time() - bot._NAV_TTL - 1})
    assert bot._nav_back_target(ctx) == "home"


def test_english_back_and_main_menu_labels():
    ctx = SimpleNamespace(user_data={
        "_nav_stack": ["settings", "language"],
        "_nav_at": time.time()})
    markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Back", callback_data="home")]])
    out = bot._nav_rewrite_markup(ctx, markup, "en")
    assert labels(out) == ["Back", "Main menu"]
    assert callbacks(out) == ["nav:back", "home"]


def test_no_duplicate_when_previous_button_already_named():
    ctx = SimpleNamespace(user_data={
        "_nav_stack": ["features", "features:ads"],
        "_nav_at": time.time()})
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("الرجوع للفئات",
                              callback_data="features")],
        [InlineKeyboardButton("الرجوع", callback_data="home")]])
    out = bot._nav_rewrite_markup(ctx, markup, "ar")
    assert callbacks(out) == ["features", "home"]


def test_child_prompt_back_to_stack_top_not_rewritten():
    ctx = SimpleNamespace(user_data={
        "_nav_stack": ["jb:dashboard:c0", "jb:archive:c0"],
        "_nav_at": time.time()})
    markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("الرجوع",
                               callback_data="jb:archive:c0")]])
    out = bot._nav_rewrite_markup(ctx, markup, "ar")
    assert callbacks(out) == ["jb:archive:c0"]
