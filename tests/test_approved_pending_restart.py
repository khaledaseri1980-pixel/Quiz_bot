"""Approved item 9: a waiting confirmation survives a restart."""
import asyncio
import time

import ai_assistant
import bot
import pending_state

from test_ai_assistant import (UID, make_context, make_posts, make_update,
                               setup_bot)


def tap(update, ctx, data):
    class Query:
        message = None

        async def answer(self, *a, **k):
            pass

    Query.data = data
    update.callback_query = Query()
    update.update_id = None
    asyncio.run(bot.on_callback(update, ctx))


def preview(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch, make_posts(3))
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    monkeypatch.setattr(ai_assistant, "call_gemini",
                        lambda *a, **k: {"action": "delete_posts",
                                         "positions": [1]})
    pending_state._seen.clear()

    async def allow(*a, **k):
        return True

    monkeypatch.setattr(bot, "ensure_access", allow)
    monkeypatch.setattr(bot, "anti_spam_ok", allow)
    ctx = make_context()

    async def say(update, context):
        await bot.ai_request_received(update, context, "احذف الأول")

    asyncio.run(bot._with_pending(make_update(), ctx, say))
    assert ctx.user_data["ai_plan"]
    return fresh, seen


def restart():
    pending_state._seen.clear()
    return make_context()


def test_confirm_after_restart_runs_once_and_charges_once(
        tmp_path, monkeypatch):
    fresh, _ = preview(tmp_path, monkeypatch)
    assert bot.ai_credits_used_month(UID) == 0  # preview is free
    ctx = restart()
    tap(make_update(), ctx, "ai_confirm")
    assert len(fresh.list("posts")) == 2
    assert bot.ai_credits_used_month(UID) == 1
    ctx = restart()
    tap(make_update(), ctx, "ai_confirm")
    assert len(fresh.list("posts")) == 2
    assert bot.ai_credits_used_month(UID) == 1


def test_cancel_after_restart_charges_nothing(tmp_path, monkeypatch):
    fresh, _ = preview(tmp_path, monkeypatch)
    tap(make_update(), restart(), "ai_cancel")
    tap(make_update(), restart(), "ai_confirm")
    assert len(fresh.list("posts")) == 3
    assert bot.ai_credits_used_month(UID) == 0


def test_expired_after_restart_does_not_run(tmp_path, monkeypatch):
    fresh, _ = preview(tmp_path, monkeypatch)
    later = time.time() + 3600
    monkeypatch.setattr(pending_state.time, "time", lambda: later)
    tap(make_update(), restart(), "ai_confirm")
    assert len(fresh.list("posts")) == 3
    assert bot.ai_credits_used_month(UID) == 0


def test_paid_receipt_survives_restart_and_refunds_once(
        tmp_path, monkeypatch):
    preview(tmp_path, monkeypatch)
    ctx = restart()
    ctx.user_data["ai_charge_receipt"] = bot.ai_charge_request(UID, 2)
    pending_state.end(bot.store, UID, ctx.user_data)
    assert bot.ai_credits_used_month(UID) == 2
    tap(make_update(), restart(), "ai_cancel")
    tap(make_update(), restart(), "ai_cancel")
    assert bot.ai_credits_used_month(UID) == 0


def test_storage_refusing_the_claim_runs_nothing(tmp_path, monkeypatch):
    fresh, seen = preview(tmp_path, monkeypatch)
    ctx = restart()
    put = bot.store.put

    def refuse(collection, doc_id, doc):
        if collection == "ai_pending":
            raise RuntimeError("quota")
        return put(collection, doc_id, doc)

    monkeypatch.setattr(bot.store, "put", refuse)
    tap(make_update(), ctx, "ai_confirm")
    assert len(fresh.list("posts")) == 3
    assert "ما نفذت شيئًا" in seen[-1][0]
