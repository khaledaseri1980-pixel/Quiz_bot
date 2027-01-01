"""Remaining security-audit + spam fixes (2027-01-01).

Each test simulates the attack/abuse and asserts it is blocked,
and that the fix itself does not open a new hole (e.g. a revoked
owner can still view/recheck, a creator can recover but an admin
cannot seize, a failed Gemini call records an attempt without
deducting balance)."""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ai_assistant
import bot
import core
import jabal_actions
import store as store_module

OWNER, UID, OTHER = 999, 1001, 2002


def setup_bot(tmp_path, monkeypatch):
    fresh = store_module.JsonStore(str(tmp_path / "data.json"))
    monkeypatch.setattr(bot, "store", fresh)
    monkeypatch.setattr(bot, "OWNER_IDS", {OWNER})
    monkeypatch.setattr(bot, "RATE_LIMITER", core.RateLimiter())
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append((text, reply_markup))

    monkeypatch.setattr(bot, "render", fake_render)
    return fresh, seen


def channel(owner=UID, **kw):
    doc = {"id": "ch_-100", "chat_id": -100, "title": "قناة",
           "added_by": owner, "staff": []}
    doc.update(kw)
    return doc


def test_revoked_owner_view_recheck_only(tmp_path, monkeypatch):
    setup_bot(tmp_path, monkeypatch)
    ch = channel(owner_access_ok=False)
    for action in ("schedule_post", "manage_channels",
                   "manage_roles", "moderate", "delete_post"):
        assert not jabal_actions.channel_can(
            bot, ch, UID, action), action
    assert jabal_actions.channel_can(bot, ch, UID, "view")
    assert jabal_actions.channel_can(bot, ch, UID, "recheck")
    # Bot owner can still intervene for safety.
    assert jabal_actions.channel_can(bot, ch, OWNER,
                                     "manage_channels")


def test_viewer_cannot_protection_write(tmp_path, monkeypatch):
    setup_bot(tmp_path, monkeypatch)
    ch = channel(staff=[{"user_id": OTHER, "rank": "viewer"}])
    assert not jabal_actions._moderate_ok(bot, ch, OTHER)
    ch["staff"] = [{"user_id": OTHER, "rank": "supervisor"}]
    assert jabal_actions._moderate_ok(bot, ch, OTHER)


def test_publish_stops_without_channel_and_removed_staff(
        tmp_path, monkeypatch):
    fresh, _ = setup_bot(tmp_path, monkeypatch)
    sent = []

    class FakeBot:
        async def send_message(self, *a, **k):
            sent.append(a)
            return SimpleNamespace(message_id=1)

    app = SimpleNamespace(bot=FakeBot())
    post = {"id": "p1", "channel_doc": "missing",
            "channel_id": -100, "channel_title": "قناة",
            "content": {"type": "text", "text": "x"},
            "caption": "", "content_hash": "h",
            "created_by": UID, "status": "pending",
            "scheduled_at": core.iso(core.datetime.now(
                core.timezone.utc))}
    assert not asyncio.run(bot.publish_post(app, dict(post)))
    assert not sent
    # Staff removed after scheduling: post waits, never publishes.
    fresh.put("channels", "ch_-100", channel(staff=[]))
    post["channel_doc"] = "ch_-100"
    post["created_by"] = OTHER
    assert not asyncio.run(bot.publish_post(app, dict(post)))
    assert not sent


def test_discount_code_consumed_once_transaction(
        tmp_path, monkeypatch):
    fresh, _ = setup_bot(tmp_path, monkeypatch)
    fresh.put("discount_codes", "ONEUSE", {
        "code": "ONEUSE", "active": True, "type": "percent",
        "value": 50, "plans": [], "total_limit": 1,
        "redemptions": []})
    r1 = bot._process_payment(UID, "", "charge1", 75, "ONEUSE",
                              "basic", 150, "plan", "basic")
    r2 = bot._process_payment(OTHER, "", "charge2", 75, "ONEUSE",
                              "basic", 150, "plan", "basic")
    assert r1["status"] == "granted"
    assert r2["status"] == "refund_pending"
    assert fresh.get("subscriptions", str(OTHER)) is None
    # Replay of the granted charge never double-grants.
    r3 = bot._process_payment(UID, "", "charge1", 75, "ONEUSE",
                              "basic", 150, "plan", "basic")
    assert r3["status"] == "duplicate"


def test_banned_payment_no_grant(tmp_path, monkeypatch):
    fresh, _ = setup_bot(tmp_path, monkeypatch)
    fresh.put("users", str(UID), {"id": str(UID), "user_id": UID,
                                  "banned": True})
    result = bot._process_payment(UID, "", "charge9", 150, "",
                                  "basic", 150, "plan", "basic")
    assert result["status"] == "refund_pending"
    assert fresh.get("subscriptions", str(UID)) is None


def test_commission_capped_and_marketer_required():
    code = {"code": "REF1", "referral": True,
            "commission_type": "fixed", "commission_value": 500,
            "affiliate_name": "مسوّق", "affiliate_user_id": 777,
            "redemptions": []}
    _doc, sale = core.record_referral_sale(
        dict(code), UID, "", "basic", 150, "c1")
    assert sale["commission"] == 150
    anonymous = dict(code, affiliate_user_id=None,
                     affiliate_username="")
    _doc, sale = core.record_referral_sale(
        anonymous, UID, "", "basic", 150, "c2")
    assert sale is None


def test_firestore_rules_deny_clients():
    path = os.path.join(os.path.dirname(__file__), "..",
                        "firestore.rules")
    text = open(path, encoding="utf-8").read()
    assert "allow read, write: if false" in text


def test_lower_plan_queues_not_downgrades():
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    active = {"plan": "pro",
              "expires_at": core.iso(now + timedelta(days=10))}
    sub = core.apply_payment(active, "basic", "c1", now)
    assert core.effective_plan(sub, now) == "pro"
    assert sub["queued_plan"] == "basic"
    later = now + timedelta(days=11)
    assert core.effective_plan(sub, later) == "basic"


def test_discount_errors_generic_and_min_length():
    assert bot.DISCOUNT_ERRORS["not_found"] == \
        bot.DISCOUNT_ERRORS["inactive"]
    assert not core.valid_discount_code("AB")
    assert core.valid_discount_code("ABCD")


def test_rate_limiter_bounded():
    limiter = core.RateLimiter()
    for i in range(10050):
        limiter.allow(f"k{i}", 5)
    assert len(limiter._events) <= 10001


def test_csv_formula_defused():
    assert core.csv_safe_cell("=SUM(A1)") == "'=SUM(A1)"
    assert core.csv_safe_cell("@cmd") == "'@cmd"
    assert core.csv_safe_cell("normal") == "normal"
    assert core.csv_safe_cell(5) == 5


def test_signed_invoice_tamper_rejected(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    signed = core.sign_invoice_payload("sub:pro:123")
    assert core.parse_invoice_payload(signed) == ("pro", 123)
    assert core.parse_invoice_payload("sub:pro:123") is None
    assert core.parse_invoice_payload(
        signed.replace("pro", "teams")) is None


def test_store_rejects_slash_ids(tmp_path):
    fresh = store_module.JsonStore(str(tmp_path / "d.json"))
    assert fresh.get("users", "a/b") is None
    try:
        fresh.put("users", "a/b", {"id": "a/b"})
        raise AssertionError("slash id accepted")
    except ValueError:
        pass


def test_production_without_firebase_is_explicit(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.delenv("FIREBASE_CREDENTIALS_JSON", raising=False)
    try:
        store_module.make_store()
        raise AssertionError("silent local fallback in production")
    except RuntimeError:
        pass


def test_ai_attempt_recorded_without_deduction(
        tmp_path, monkeypatch):
    fresh, _ = setup_bot(tmp_path, monkeypatch)
    bot.ai_record_attempt(UID, "request", "failed")
    assert bot.ai_credits_used_month(UID) == 0
    docs = fresh.list("ai_usage")
    assert sum(d.get("attempts") or 0 for d in docs) == 2


def test_media_library_cap_and_dedup(tmp_path, monkeypatch):
    setup_bot(tmp_path, monkeypatch)
    monkeypatch.setattr(bot, "MEDIA_LIBRARY_CAPS", {"free": 1})
    content = {"type": "photo", "file_id": "f1",
               "file_unique_id": "u1"}
    first = bot.save_media_item(content, "", UID)
    again = bot.save_media_item(content, "", UID)
    assert first["id"] == again["id"]
    try:
        bot.save_media_item(
            {"type": "photo", "file_id": "f2",
             "file_unique_id": "u2"}, "", UID)
        raise AssertionError("library cap not enforced")
    except ValueError:
        pass


def test_extract_content_size_cap():
    big = SimpleNamespace(
        photo=[SimpleNamespace(file_id="f", file_unique_id="u",
                               file_size=99 * 1024 * 1024)],
        video=None, document=None, animation=None, text=None)
    assert bot.extract_content(big) is None


def test_photo_url_host_validated():
    html = ('<div class="tgme_widget_message_text">مرحبا</div>'
            '<a class="tgme_widget_message_photo_wrap" '
            'style="background-image:url('
            "'https://evil.example/p.jpg')\">")
    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=-1):
            return html.encode()
    result = ai_assistant.fetch_telegram_post(
        "https://t.me/Kahrabidia/1",
        opener=lambda req, timeout=None: Resp())
    assert result["photo_url"] == ""


def test_delete_my_data_comprehensive(tmp_path, monkeypatch):
    fresh, _ = setup_bot(tmp_path, monkeypatch)
    fresh.put("roles", str(UID), {"user_id": UID, "role": "editor"})
    fresh.put("addons", str(UID), {"user_id": UID,
                                   "ai_balance": 5})
    fresh.put("users", str(UID), {"id": str(UID), "user_id": UID})
    fresh.put("channels", "ch_other", channel(
        owner=OTHER, id="ch_other",
        staff=[{"user_id": UID, "rank": "editor"}]))
    fresh.put("payments", "charge1", {"id": "charge1",
                                      "user_id": UID})
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=UID),
        effective_chat=SimpleNamespace(id=UID),
        callback_query=None)
    context = SimpleNamespace(user_data={})
    asyncio.run(bot.delete_my_data(update, context))
    assert fresh.get("roles", str(UID)) is None
    assert fresh.get("addons", str(UID)) is None
    assert fresh.get("users", str(UID)) is None
    assert fresh.get("channels", "ch_other")["staff"] == []
    # Payment records remain for accounting, stated to the user.
    assert fresh.get("payments", "charge1") is not None


def test_join_rejection_cooldown(tmp_path, monkeypatch):
    fresh, seen = setup_bot(tmp_path, monkeypatch)
    ch = channel()
    fresh.put("channels", ch["id"], ch)
    fresh.put("channel_join_requests", f"{ch['id']}_{OTHER}", {
        "id": f"{ch['id']}_{OTHER}", "channel_doc": ch["id"],
        "user_id": OTHER, "status": "rejected",
        "rejected_at": core.iso(core.datetime.now(
            core.timezone.utc))})
    update = SimpleNamespace(
        effective_user=SimpleNamespace(
            id=OTHER, username="o", first_name="O"),
        effective_chat=SimpleNamespace(id=OTHER),
        callback_query=None)
    context = SimpleNamespace(user_data={}, bot=SimpleNamespace())
    asyncio.run(jabal_actions.request_join(
        bot, update, context, ch))
    assert any("انرفض" in text or "rejected" in text
               for text, _m in seen)


def test_report_ban_scoped_and_protected(tmp_path, monkeypatch):
    setup_bot(tmp_path, monkeypatch)
    ch = channel()
    assert not jabal_actions.is_blacklisted(
        bot, UID, OTHER, channel_doc="other_channel")
    entry = {"id": "x", "owner_id": UID, "target_id": OTHER,
             "channel_doc": ch["id"]}
    bot.store.put("blacklist", "x", entry)
    assert jabal_actions.is_blacklisted(
        bot, UID, OTHER, channel_doc=ch["id"])
    assert not jabal_actions.is_blacklisted(
        bot, UID, OTHER, channel_doc="another")
