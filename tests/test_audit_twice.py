"""Regression tests for Khaled's double full audit 2027-01-01:
information/text/order + vulnerabilities/errors."""
import pathlib
from datetime import datetime, timedelta, timezone

import pytest

import ads_market
import bot
import core
import word_actions
from store import CachedStore, JsonStore

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_invoice_titles_within_telegram_limit():
    for key, info in core.PLANS.items():
        if key == "free":
            continue
        assert len(f"اشتراك {info['name']}"[:32]) <= 32
        assert len(f"{bot.PLAN_NAMES_EN[key]} plan"[:32]) <= 32
    for info in core.ADDONS.values():
        assert len(info["name"][:32]) <= 32
        assert len(info["name_en"][:32]) <= 32
    src = (ROOT / "bot.py").read_text()
    assert "بوت أتمتة القنوات\"," not in src.split("send_invoice")[1][:400]


def test_pending_payment_updates_never_dropped():
    src = (ROOT / "bot.py").read_text()
    assert "drop_pending_updates=False" in src
    assert "drop_pending_updates=True" not in src


def test_transact_retry_does_not_poison_cache(tmp_path):
    inner = JsonStore(str(tmp_path / "d.json"))
    inner.put("users", "1", {"id": "1", "plan": "free"})
    cached = CachedStore(inner)
    calls = {"n": 0}

    class Retrying:
        def __getattr__(self, name):
            return getattr(inner, name)

        def transact_docs(self, keys, fn):
            current = {k: inner.get(k[0], k[1]) for k in keys}
            fn(current)  # first attempt, not committed
            return inner.transact_docs(keys, fn)

    cached.inner = Retrying()

    def grant(current):
        calls["n"] += 1
        if calls["n"] == 1:
            doc = dict(current[("users", "1")])
            doc["plan"] = "pro"
            return {("users", "1"): doc}, "first"
        return {}, "duplicate"

    assert cached.transact_docs([("users", "1")], grant) == "duplicate"
    assert cached.get("users", "1")["plan"] == "free"


def test_malformed_buttons_never_crash_publishing():
    assert bot.buttons_markup({"buttons": "junk"}) is None
    assert bot.buttons_markup({"buttons": [[{"text": "x"}],
                                            "junk", [42]]}) is None
    markup = bot.buttons_markup({"buttons": [[
        {"text": "افتح", "url": "https://t.me/x"},
        {"text": "شر", "url": "javascript:alert(1)"}]]})
    assert markup is not None
    assert len(markup.inline_keyboard[0]) == 1


def test_ad_deleted_before_end_not_full_credit():
    d = ads_market.new_deal("ch1", "قناة", 10, 20,
                            "إعلان تقني مفيد للجمهور", 100, 3)
    d = ads_market.owner_decide(d, 10, True)
    d, _ = ads_market.mark_paid(d, 20, 100, "c1")
    d = ads_market.mark_published(d, 5)
    published = datetime.fromisoformat(d["published_at"])
    d["last_verified_at"] = (published + timedelta(days=1)).isoformat()
    ends = datetime.fromisoformat(d["ends_at"])
    d, action = ads_market.verify_outcome(
        d, False, at=ends + timedelta(hours=1))
    assert action == "refund"
    assert d["refund_amount"] >= 60
    assert d["owner_credited"] < 90


def test_rate_limiter_flood_does_not_reset_active_user():
    limiter = core.RateLimiter()
    base = datetime.now(timezone.utc)
    for _ in range(40):
        assert limiter.allow("victim", 40, 60, base)
    assert not limiter.allow("victim", 40, 60, base)
    for i in range(10050):
        limiter.allow(f"flood{i}", 40, 60, base)
    assert not limiter.allow("victim", 40, 60, base)


def test_backup_deep_nesting_rejected_not_crash():
    deep = cur = {}
    for _ in range(200):
        cur["a"] = {}
        cur = cur["a"]
    payload = {"app": "telegram-automation-bot",
               "data": {"channels": [deep]}}
    with pytest.raises(ValueError):
        core.validate_backup(payload)


def test_discount_active_false_string_is_inactive():
    ok, err, _ = core.validate_discount(
        {"active": "false", "percent": 10}, "basic", 1)
    assert not ok and err == "inactive"


def test_link_fetch_rejects_nonstandard_port():
    assert word_actions._url_blocked("https://example.com:8443/x")
    assert word_actions._url_blocked("https://example.com:bad/x")


def test_plan_disclosure_daily_and_library():
    src = (ROOT / "bot.py").read_text()
    assert "AI_DAILY_LIMITS[key]" in src
    assert "MEDIA_LIBRARY_CAPS[key]" in src
    assert "بدون استثناء" not in src
    assert "التخزين: {store.backend}" not in src.split(
        "async def show_home")[1].split("async def cmd_start")[0]
