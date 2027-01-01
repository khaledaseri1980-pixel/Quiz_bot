"""Global error handler + health diagnostics (2026-12-30 evening).

The bot must never fail silently: a handler exception replies to the
user, and /health shows build/uptime/scheduler age so a screenshot of
it proves which version is live and whether the scheduler is ticking.
"""
import asyncio
import os
from types import SimpleNamespace

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
import bot  # noqa: E402


def test_health_payload_has_build_and_scheduler_age():
    payload = bot.health_payload()
    assert payload["build"] == bot.BUILD_ID
    assert payload["uptime_seconds"] >= 0
    assert "scheduler_age_seconds" in payload


def test_on_error_replies_to_user_instead_of_silence():
    sent = []

    class FakeBot:
        async def send_message(self, chat_id, text):
            sent.append((chat_id, text))

    update = SimpleNamespace(effective_chat=SimpleNamespace(id=99))
    ctx = SimpleNamespace(error=RuntimeError("boom"), bot=FakeBot())
    asyncio.run(bot.on_error(update, ctx))
    assert sent and sent[0][0] == 99
    assert "خطأ" in sent[0][1]


def test_on_error_without_chat_only_logs():
    ctx = SimpleNamespace(
        error=RuntimeError("Conflict: terminated by other getUpdates"),
        bot=SimpleNamespace())
    # Polling errors have no update/chat; must not raise.
    asyncio.run(bot.on_error(None, ctx))
