"""Strong Flash routing simulations (Khaled 2027-01-01).

Ordinary requests stay light; compound/analysis/retry requests
use the strong model under a global free cap of 20/day. At the
cap they stop with neutral wording and no charge, while ordinary
requests keep working. Gemini is mocked; no real key is used.
User-facing text must never name a model or an intelligence gap.
"""
import asyncio
from datetime import datetime, timedelta, timezone
import io
import json
import os
import sys
import urllib.error
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ai_assistant
import bot
import core
import store as store_module

UID = 960001
BANNED_WORDS = ("gemini", "flash", "نموذج", "أذكى", "اذكى",
                "طلبات قوية", "طلب قوي", "خفيف")


def setup_bot(tmp_path, monkeypatch):
    fresh = store_module.JsonStore(str(tmp_path / "data.json"))
    monkeypatch.setattr(bot, "store", fresh)
    monkeypatch.setattr(bot, "OWNER_IDS", set())
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append(text)

    monkeypatch.setattr(bot, "render", fake_render)
    # Paid plan by default: strong routing is subscribers-only.
    fresh.put("subscriptions", str(UID), {
        "id": str(UID), "user_id": UID, "plan": "basic",
        "expires_at": core.iso(datetime.now(timezone.utc)
                               + timedelta(days=20))})
    return fresh, seen


def make_update():
    return SimpleNamespace(
        update_id=1, callback_query=None,
        effective_user=SimpleNamespace(
            id=UID, username="u", first_name="U",
            language_code="ar"),
        effective_chat=SimpleNamespace(id=99),
        effective_message=SimpleNamespace(message_id=50, chat_id=99),
        message=SimpleNamespace(text=""))


def make_context():
    return SimpleNamespace(user_data={}, bot=None, application=None)


def run_request(monkeypatch, text, ctx=None):
    calls = []

    def fake_call(request_text, posts, tz, *a, **k):
        calls.append(k.get("strong"))
        return {"action": "list_pending"}

    monkeypatch.setattr(ai_assistant, "call_gemini", fake_call)
    ctx = ctx or make_context()
    asyncio.run(bot.ai_request_received(make_update(), ctx, text))
    return calls, ctx


def test_hard_classification():
    assert not ai_assistant.is_hard_request("جدول ذي الصورة بكرة 8")
    assert not ai_assistant.is_hard_request("انشر منشور عن الكهرباء")
    assert ai_assistant.is_hard_request(
        "جدول الصورة بكرة وانشرها في قناتين وترجمها")
    assert ai_assistant.is_hard_request("حلل تعليقات قناتي")
    assert ai_assistant.is_hard_request("ليش ما نُشر منشوري؟")
    assert ai_assistant.is_hard_request("analyze my channel")
    assert ai_assistant.is_hard_request("جدولها بكرة", retry=True)


def test_ordinary_stays_light_compound_goes_strong(
        tmp_path, monkeypatch):
    setup_bot(tmp_path, monkeypatch)
    calls, _ = run_request(monkeypatch, "وش عندي مجدول؟")
    assert calls == [False]
    calls, _ = run_request(
        monkeypatch, "جدول الصورة بكرة وانشرها وترجمها للإنجليزية")
    assert calls == [True]


def test_analysis_goes_strong(tmp_path, monkeypatch):
    setup_bot(tmp_path, monkeypatch)
    calls, _ = run_request(monkeypatch, "حلل أداء قناتي")
    assert calls == [True]


def test_retry_after_failure_goes_strong(tmp_path, monkeypatch):
    setup_bot(tmp_path, monkeypatch)
    ctx = make_context()
    ctx.user_data["ai_last_failed"] = \
        ai_assistant._normalize_request("جدولها بكرة 8")
    calls, _ = run_request(monkeypatch, "جدولها بكرة 8", ctx)
    assert calls == [True]


def test_cap_stops_hard_but_ordinary_works(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    for _ in range(ai_assistant.STRONG_DAILY_LIMIT):
        assert bot.reserve_strong_slot()
    assert not bot.reserve_strong_slot()
    calls, _ = run_request(monkeypatch, "حلل أداء قناتي")
    assert calls == []  # stopped before any Gemini call
    assert any("متوقف مؤقتًا اليوم ويتجدد بكرة" in t for t in seen)
    assert any("ما خصمت شيئًا" in t for t in seen)
    for text in seen:
        assert not any(w in text.lower() for w in BANNED_WORDS)
    calls, _ = run_request(monkeypatch, "وش عندي مجدول؟")
    assert calls == [False]  # ordinary still works


def test_parallel_reserve_never_exceeds_cap(tmp_path, monkeypatch):
    setup_bot(tmp_path, monkeypatch)
    results = [bot.reserve_strong_slot() for _ in range(40)]
    assert results.count(True) == ai_assistant.STRONG_DAILY_LIMIT


def test_strong_quota_429_stops_without_fallback(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    urls = []

    def opener(req, timeout=30):
        urls.append(req.full_url)
        raise urllib.error.HTTPError(
            req.full_url, 429, "quota", {},
            io.BytesIO(json.dumps(
                {"error": {"message": "quota"}}).encode()))

    try:
        ai_assistant._request_gemini(
            {"contents": []}, opener=opener, strong=True)
        raise AssertionError("should stop")
    except ValueError as exc:
        assert str(exc) == "strong_quota"
    assert len(urls) == 1  # no light fallback for a hard request
    assert ai_assistant.GEMINI_STRONG_MODEL in urls[0]


def test_setting_off_disables_strong(tmp_path, monkeypatch):
    fresh, _seen = setup_bot(tmp_path, monkeypatch)
    bot.update_user_setting(UID, "strong_routing", False)
    calls, _ = run_request(monkeypatch, "حلل أداء قناتي")
    assert calls == [False]


def test_same_key_for_both_models(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    keys = []

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"candidates": [{"content": {
                "parts": [{"text": "{}"}]}}]}).encode()

    def opener(req, timeout=30):
        keys.append(req.headers.get("X-goog-api-key"))
        return Resp()

    ai_assistant._request_gemini({"contents": []}, opener=opener)
    ai_assistant._request_gemini(
        {"contents": []}, opener=opener, strong=True)
    assert keys == ["test-key-not-real", "test-key-not-real"]


def test_free_plan_never_strong(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    fresh.delete("subscriptions", str(UID))
    calls, _ = run_request(monkeypatch, "حلل أداء قناتي")
    assert calls == [False]
    for text in seen:
        assert not any(w in text.lower() for w in BANNED_WORDS)
