"""Approved item 14: big deletions need a second confirmation."""
import ai_assistant
import bot
import pending_state

from test_ai_assistant import (make_context, make_posts, make_update,
                               setup_bot)
from test_approved_pending_restart import tap


def setup(tmp_path, monkeypatch, count):
    fresh, seen = setup_bot(tmp_path, monkeypatch, make_posts(count))
    pending_state._seen.clear()

    async def allow(*a, **k):
        return True

    monkeypatch.setattr(bot, "ensure_access", allow)
    monkeypatch.setattr(bot, "anti_spam_ok", allow)

    async def no_screen(*a, **k):
        pass

    monkeypatch.setattr(bot, "show_pending", no_screen)
    return fresh, seen, make_context()


def test_big_ai_delete_asks_twice_with_count_and_place(tmp_path,
                                                       monkeypatch):
    fresh, seen, ctx = setup(tmp_path, monkeypatch, 8)
    ctx.user_data["smart_bulk_cancel"] = [f"post_{i}" for i in range(1, 7)]
    tap(make_update(), ctx, "smart_bulk_cancel")
    assert len(fresh.list("posts")) == 8
    assert "6 منشور" in seen[-1][0] and "قناتي: 6" in seen[-1][0]
    tap(make_update(), ctx, "smart_bulk_cancel")  # old button again
    assert len(fresh.list("posts")) == 8
    tap(make_update(), ctx, "bulkyes:smart_bulk_cancel")
    assert len(fresh.list("posts")) == 2


def test_everything_asks_twice_even_when_small(tmp_path, monkeypatch):
    fresh, seen, ctx = setup(tmp_path, monkeypatch, 3)
    ctx.user_data["smart_bulk_cancel"] = ["post_1", "post_2", "post_3"]
    tap(make_update(), ctx, "smart_bulk_cancel")
    assert "كل المجدول" in seen[-1][0] and len(fresh.list("posts")) == 3


def test_small_delete_keeps_one_confirmation(tmp_path, monkeypatch):
    fresh, _, ctx = setup(tmp_path, monkeypatch, 8)
    ctx.user_data["smart_bulk_cancel"] = ["post_1", "post_2"]
    tap(make_update(), ctx, "smart_bulk_cancel")
    assert len(fresh.list("posts")) == 6


def test_compound_and_plain_ai_plans_are_counted(tmp_path, monkeypatch):
    _, _, ctx = setup(tmp_path, monkeypatch, 8)
    ids = [f"post_{i}" for i in range(1, 7)]
    for plan in ({"action": "delete_posts", "post_ids": ids},
                 {"action": "compound", "steps": [
                     {"action": "delete_posts", "post_ids": ids[:3]},
                     {"action": "delete_posts", "post_ids": ids[3:]}]}):
        ctx.user_data["ai_plan"] = plan
        assert len(bot.posts_about_to_be_deleted(
            make_update(), ctx, "ai_confirm")) == 6


def test_ai_delete_all_needs_both_taps(tmp_path, monkeypatch):
    fresh, seen, ctx = setup(tmp_path, monkeypatch, 3)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    ctx.user_data["ai_plan"] = ai_assistant.validate_action(
        {"action": "delete_posts", "all": True}, bot.ai_own_pending(
            make_update().effective_user.id), "Asia/Riyadh")
    tap(make_update(), ctx, "ai_confirm")
    assert len(fresh.list("posts")) == 3 and "3 منشور" in seen[-1][0]
    tap(make_update(), ctx, "bulkyes:ai_confirm")
    assert fresh.list("posts") == []
