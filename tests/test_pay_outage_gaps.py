"""Payment/outage simulation gaps: atomic grants, refund claims,
ad-deal publish/refund states, scheduler lease, RetryAfter cap."""
import asyncio
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ads_market as am
import bot
import core
import store as store_module
from telegram.error import BadRequest, RetryAfter

NOW = datetime.now(timezone.utc)
OWNER = 424242


class FakeBot:
    def __init__(self):
        self.sent = []
        self.invoices = []
        self.refunds = []
        self.refund_error = None
        self.channel_error = None
        self.forward_error = None
        self.on_refund = None

    async def send_message(self, chat_id, text, **kw):
        if chat_id == -1001 and self.channel_error:
            self.sent.append((chat_id, text))
            raise self.channel_error
        self.sent.append((chat_id, text))
        return SimpleNamespace(message_id=len(self.sent),
                               chat_id=chat_id)

    async def send_invoice(self, **kw):
        self.invoices.append(kw)

    async def refund_star_payment(self, uid, charge):
        self.refunds.append((uid, charge))
        if self.on_refund:
            self.on_refund()
        if self.refund_error:
            raise self.refund_error

    async def forward_message(self, *a, **kw):
        if self.forward_error:
            raise self.forward_error
        return SimpleNamespace(message_id=99)

    async def delete_message(self, *a, **kw):
        pass


def make_update(uid, text=None, payment=None, username=""):
    return SimpleNamespace(
        effective_user=SimpleNamespace(
            id=uid, username=username, first_name="User",
            language_code="ar"),
        effective_chat=SimpleNamespace(id=uid),
        callback_query=None,
        message=SimpleNamespace(text=text,
                                successful_payment=payment),
        update_id=None)


def payment(payload, amount, charge):
    return SimpleNamespace(
        invoice_payload=core.sign_invoice_payload(payload),
        total_amount=amount, currency="XTR",
        telegram_payment_charge_id=charge)


def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(
        bot, "store", store_module.JsonStore(str(tmp_path / "d.json")))
    monkeypatch.setattr(bot, "OWNER_IDS", {OWNER})
    bot.invalidate_owner_snapshot()
    captured = {}

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        captured["text"] = text
        captured["markup"] = reply_markup

    async def noop(*a, **kw):
        pass

    monkeypatch.setattr(bot, "render", fake_render)
    monkeypatch.setattr(bot, "notify_owners", noop)
    monkeypatch.setattr(bot, "show_plans", noop)
    return captured


def ctx(fake=None):
    return SimpleNamespace(user_data={}, bot=fake or FakeBot())


def add_user(uid, banned=False):
    bot.store.put("users", str(uid), {
        "id": str(uid), "user_id": uid, "username": "",
        "first_name": "User", "banned": banned,
        "settings": dict(bot.DEFAULT_USER_SETTINGS)})


def basic_sub(uid):
    sub = core.apply_payment(None, "basic", "c0")
    sub["user_id"] = uid
    bot.store.put("subscriptions", str(uid), sub)
    return core.prorated_upgrade(bot.subscription(uid), "pro")


# 1 + 8: upgrade atomicity, legacy grant, ban
def test_upgrade_atomic_legacy_and_banned(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    fake = FakeBot()
    add_user(4001)
    up = basic_sub(4001)
    payload = f"upgrade:pro:4001:{up['amount']}:{up['expiry']}"
    for _ in range(2):
        asyncio.run(bot.on_successful_payment(
            make_update(4001, payment=payment(
                payload, up["amount"], "chg-up")), ctx(fake)))
    assert bot.subscription(4001)["plan"] == "pro"
    assert bot.store.get("payments", "chg-up")["type"] == "upgrade"
    assert fake.refunds == []

    # Legacy crash state: pro granted, no payment record.  The
    # redelivery must backfill, never refund-and-keep-pro.
    add_user(4002)
    sub = core.apply_payment(None, "pro", "chg-legacy")
    sub["user_id"] = 4002
    bot.store.put("subscriptions", "4002", sub)
    asyncio.run(bot.on_successful_payment(
        make_update(4002, payment=payment(
            "upgrade:pro:4002:10:2999-01-01", 10, "chg-legacy")),
        ctx(fake)))
    assert fake.refunds == []
    assert bot.subscription(4002)["plan"] == "pro"
    assert bot.store.get("payments", "chg-legacy")

    # Banned after pre-checkout: refund, no upgrade.
    add_user(4003, banned=True)
    up = basic_sub(4003)
    asyncio.run(bot.on_successful_payment(
        make_update(4003, payment=payment(
            f"upgrade:pro:4003:{up['amount']}:{up['expiry']}",
            up["amount"], "chg-banned")), ctx(fake)))
    assert fake.refunds == [(4003, "chg-banned")]
    assert bot.subscription(4003)["plan"] == "basic"
    assert bot.store.get("payments", "chg-banned")["status"] == \
        "refunded"


# 8: gift ban, setup hidden, gift duplicate mints once
def test_gift_banned_setup_hidden_gift_duplicate(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    fake = FakeBot()
    stars = core.PLANS["basic"]["stars"]
    add_user(4101, banned=True)
    asyncio.run(bot.on_successful_payment(
        make_update(4101, payment=payment(
            f"gift:basic:4101:{stars}", stars, "chg-gb")), ctx(fake)))
    assert fake.refunds == [(4101, "chg-gb")]
    assert bot.store.list("gift_codes") == []

    monkeypatch.setattr(core, "SETUP_SERVICE_VISIBLE", False)
    add_user(4102)
    asyncio.run(bot.on_successful_payment(
        make_update(4102, payment=payment(
            f"setup:4102:{core.SETUP_SERVICE_STARS}",
            core.SETUP_SERVICE_STARS, "chg-setup")), ctx(fake)))
    assert (4102, "chg-setup") in fake.refunds
    assert bot.store.list("setup_requests") == []

    add_user(4103)
    for _ in range(2):
        asyncio.run(bot.on_successful_payment(
            make_update(4103, payment=payment(
                f"gift:basic:4103:{stars}", stars, "chg-gift")),
            ctx(fake)))
    assert len(bot.store.list("gift_codes")) == 1


# 3: duplicate redelivery retries refund_pending; sweep retries too
def test_duplicate_and_sweep_retry_pending_refund(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    fake = FakeBot()
    add_user(4201)
    bot.store.put("payments", "chg-pend", {
        "id": "chg-pend", "user_id": 4201, "plan": "pro",
        "stars": 400, "status": "refund_pending", "reason": "banned"})
    asyncio.run(bot.on_successful_payment(
        make_update(4201, payment=payment(
            "sub:pro:4201", 400, "chg-pend")), ctx(fake)))
    assert fake.refunds == [(4201, "chg-pend")]
    assert bot.store.get("payments", "chg-pend")["status"] == \
        "refunded"
    assert bot.subscription(4201) is None

    bot.store.put("payments", "chg-sweep", {
        "id": "chg-sweep", "user_id": 4202, "stars": 150,
        "status": "refund_failed", "reason": "mismatch",
        "last_refund_attempt_at": core.iso(NOW - timedelta(hours=2))})
    asyncio.run(bot.verify_ad_deals(fake))
    assert (4202, "chg-sweep") in fake.refunds
    assert bot.store.get("payments", "chg-sweep")["status"] == \
        "refunded"


# 4: concurrent _auto_refund claims once; already-refunded is success
def test_auto_refund_concurrent_and_already(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    fake = FakeBot()
    orig = fake.refund_star_payment

    async def slow_refund(uid, charge):
        await asyncio.sleep(0.05)
        await orig(uid, charge)

    fake.refund_star_payment = slow_refund
    context = ctx(fake)

    async def both():
        return await asyncio.gather(
            bot._auto_refund(context, 4301, "chg-c", 100, "x"),
            bot._auto_refund(context, 4301, "chg-c", 100, "x"))

    results = asyncio.run(both())
    assert fake.refunds == [(4301, "chg-c")]
    assert sorted(results) == [False, True]
    assert bot.store.get("payments", "chg-c")["status"] == "refunded"
    # A later call sees refunded and never overwrites it.
    assert asyncio.run(bot._auto_refund(
        context, 4301, "chg-c", 100, "x")) is True
    assert bot.store.get("payments", "chg-c")["status"] == "refunded"

    fake2 = FakeBot()
    fake2.refund_error = Exception("charge already refunded")
    assert asyncio.run(bot._auto_refund(
        ctx(fake2), 4302, "chg-a", 100, "x")) is True
    assert bot.store.get("payments", "chg-a")["status"] == "refunded"


# 5: gift redeem consumes + grants atomically, once
def test_gift_redeem_atomic_once(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    fake = FakeBot()
    bot.store.put("gift_codes", "GIFT-TEST1", {
        "id": "GIFT-TEST1", "plan": "pro", "buyer": 1,
        "charge_id": "c", "redeemed_by": None})
    for uid in (4401, 4402):
        add_user(uid)
        context = ctx(fake)
        context.user_data["state"] = "gift_redeem"
        asyncio.run(bot._on_message_inner(
            make_update(uid, text="GIFT-TEST1"), context))
    gift = bot.store.get("gift_codes", "GIFT-TEST1")
    assert gift["redeemed_by"] == 4401
    assert core.effective_plan(bot.subscription(4401)) == "pro"
    assert bot.subscription(4402) is None


# 6: free add-on via _process_payment; banned gets nothing
def test_buy_addon_free_atomic_and_banned(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    fake = FakeBot()
    bot.store.put("discount_codes", "FREEADD", {
        "id": "FREEADD", "code": "FREEADD", "type": "free",
        "value": 0, "plans": [], "total_limit": 0,
        "per_user_limit": 1, "starts_at": "", "ends_at": "",
        "min_price": 0, "audience": "all", "specific_user": "",
        "note": "", "active": True, "used_count": 0,
        "redemptions": [], "created_at": core.iso(NOW)})
    add_user(4501, banned=True)
    context = ctx(fake)
    context.user_data["discount"] = {"code": "FREEADD",
                                     "plan": "addon:ai100"}
    asyncio.run(bot.buy_addon(make_update(4501), context, "ai100"))
    assert bot.get_discount_code("FREEADD")["used_count"] == 0
    assert bot.user_addons(4501)["ai_balance"] == 0
    assert fake.invoices == []

    add_user(4502)
    context = ctx(fake)
    context.user_data["discount"] = {"code": "FREEADD",
                                     "plan": "addon:ai100"}
    asyncio.run(bot.buy_addon(make_update(4502), context, "ai100"))
    assert bot.get_discount_code("FREEADD")["used_count"] == 1
    assert bot.user_addons(4502)["ai_balance"] == 100
    rec = [p for p in bot.store.list("payments")
           if p.get("type") == "discount_free"]
    assert rec and rec[0]["addon"] == "ai100"


# 7: referral payout id fixed at confirmation; re-tap records once
def test_referral_payout_retap_once(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    add_user(OWNER)
    code = {
        "id": "AHMED20", "code": "AHMED20", "type": "percent",
        "value": 20, "plans": [], "total_limit": 0,
        "per_user_limit": 1, "starts_at": "", "ends_at": "",
        "min_price": 1, "audience": "all", "specific_user": "",
        "note": "", "active": True, "used_count": 0,
        "redemptions": [], "created_at": core.iso(NOW),
        "referral": True, "affiliate_name": "Ahmed",
        "affiliate_username": "ahmed", "affiliate_user_id": 999,
        "commission_type": "percent", "commission_value": 30,
        "referral_sales": [], "commission_payouts": []}
    code, _sale = core.record_referral_sale(
        code, 777, "ali", "pro", 320, "charge1", base=NOW)
    bot.store.put("discount_codes", "AHMED20", code)
    context = ctx()
    asyncio.run(bot.confirm_referral_payout(
        make_update(OWNER), context, "AHMED20", 40))
    for _ in range(2):  # re-tap the same confirmation
        asyncio.run(bot.do_referral_payout(
            make_update(OWNER), context, "AHMED20", 40))
    stats = core.referral_stats(bot.get_discount_code("AHMED20"))
    assert stats["commission_paid"] == 40
    # A genuinely new confirmation for the same amount pays again.
    asyncio.run(bot.confirm_referral_payout(
        make_update(OWNER), context, "AHMED20", 40))
    asyncio.run(bot.do_referral_payout(
        make_update(OWNER), context, "AHMED20", 40))
    stats = core.referral_stats(bot.get_discount_code("AHMED20"))
    assert stats["commission_paid"] == 80


def _paid_deal():
    d = am.new_deal("ch1", "قناة", 10, 20,
                    "إعلان تقني مفيد للجمهور المهتم", 100, 3)
    d = am.owner_decide(d, 10, True)
    d, _ = am.mark_paid(d, 20, 100, "charge-1")
    return d


def _channel():
    bot.store.put("channels", "ch1", {
        "id": "ch1", "chat_id": -1001, "added_by": 10,
        "title": "قناة"})


# 2a: save fails after send -> unconfirmed, never republished
def test_ad_publish_save_failure_unconfirmed(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    _channel()
    deal = _paid_deal()
    bot.store.put("ad_deals", deal["id"], deal)
    fake = FakeBot()
    real_transact = bot.store.transact_docs
    calls = {"n": 0}

    def flaky(keys, fn):
        if keys and keys[0][0] == "ad_deals":
            calls["n"] += 1
            if calls["n"] == 2:  # the live save after sending
                raise RuntimeError("quota")
        return real_transact(keys, fn)

    monkeypatch.setattr(bot.store, "transact_docs", flaky)
    assert asyncio.run(bot._publish_ad_deal(fake, deal)) is None
    saved = bot.store.get("ad_deals", deal["id"])
    assert saved["status"] == "publish_unconfirmed"
    channel_posts = [c for c, _ in fake.sent if c == -1001]
    assert len(channel_posts) == 1
    monkeypatch.setattr(bot.store, "transact_docs", real_transact)
    asyncio.run(bot.verify_ad_deals(fake))
    asyncio.run(bot._publish_ad_deal(fake, saved))
    assert len([c for c, _ in fake.sent if c == -1001]) == 1


# 2b: ambiguous send parks unconfirmed; definite refusal retries
def test_ad_publish_ambiguous_vs_definite(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    _channel()
    deal = _paid_deal()
    bot.store.put("ad_deals", deal["id"], deal)
    fake = FakeBot()
    fake.channel_error = RuntimeError("network died mid-send")
    assert asyncio.run(bot._publish_ad_deal(fake, deal)) is None
    assert bot.store.get("ad_deals", deal["id"])["status"] == \
        "publish_unconfirmed"
    fake.channel_error = None
    asyncio.run(bot.verify_ad_deals(fake))
    assert len([c for c, _ in fake.sent if c == -1001]) == 1

    deal2 = _paid_deal()
    deal2["id"] = "deal-2"
    bot.store.put("ad_deals", "deal-2", deal2)
    fake.channel_error = BadRequest("no rights")
    assert asyncio.run(bot._publish_ad_deal(fake, deal2)) is None
    saved = bot.store.get("ad_deals", "deal-2")
    assert saved["status"] == "paid_escrow"
    assert saved["publish_attempts"] == 1


# 2c: refund state is never published, even on payment redelivery
def test_ad_refund_state_never_publishes(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    _channel()
    deal = _paid_deal()
    deal["status"] = "refunded_unpublished"
    bot.store.put("ad_deals", deal["id"], deal)
    fake = FakeBot()
    assert asyncio.run(bot._publish_ad_deal(fake, deal)) is None
    add_user(20)
    asyncio.run(bot.on_successful_payment(
        make_update(20, payment=payment(
            f"admarket:{deal['id']}:20:100", 100, "charge-1")),
        ctx(fake)))
    assert [c for c, _ in fake.sent if c == -1001] == []
    assert bot.store.get("ad_deals", deal["id"])["status"] == \
        "refunded_unpublished"


# 2d: already-refunded full refund gets no internal credit on top;
# intent is recorded before the API call
def test_ad_already_refunded_no_double_credit(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    _channel()
    deal = am.mark_published(_paid_deal(), 5)
    published = NOW - timedelta(days=3)
    deal["published_at"] = core.iso(published)
    deal["ends_at"] = core.iso(NOW - timedelta(seconds=1))
    deal["last_verified_at"] = core.iso(published)
    bot.store.put("ad_deals", deal["id"], deal)
    fake = FakeBot()
    fake.forward_error = Exception("message to forward not found")
    fake.refund_error = Exception("charge already refunded")
    seen_status = []
    fake.on_refund = lambda: seen_status.append(
        bot.store.get("ad_deals", deal["id"])["status"])
    asyncio.run(bot.verify_ad_deals(fake))
    assert seen_status == ["refund_settling"]
    saved = bot.store.get("ad_deals", deal["id"])
    assert saved["status"] == "refunded_early_delete"
    balance = bot.store.get("ad_balances", "20") or {}
    assert core.safe_int(balance.get("balance")) == 0


# 9: one frozen post's failed save does not stop publish_due
def test_publish_due_frozen_save_isolated(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    channel = {"id": "c", "chat_id": -1001, "title": "قناتي",
               "added_by": OWNER}
    bot.store.put("channels", "c", channel)
    frozen = bot.make_post(
        channel, {"type": "text", "text": "future"}, NOW +
        timedelta(hours=1), "", [], None, "", created_by=OWNER)
    frozen["frozen"] = True
    bot.store.put("posts", frozen["id"], frozen)
    due = bot.make_post(
        channel, {"type": "text", "text": "due"}, NOW -
        timedelta(minutes=1), "", [], None, "", created_by=OWNER)
    bot.store.put("posts", due["id"], due)
    real_put = bot.store.put

    def bad_put(collection, doc_id, doc):
        if collection == "posts" and doc_id == frozen["id"]:
            raise RuntimeError("quota")
        return real_put(collection, doc_id, doc)

    monkeypatch.setattr(bot.store, "put", bad_put)

    async def no_pace(*a):
        pass

    monkeypatch.setattr(bot, "send_pace", no_pace)
    fake = FakeBot()
    asyncio.run(bot.publish_due(SimpleNamespace(bot=fake)))
    assert bot.store.get("posts", due["id"])["status"] == "published"


# 10: scheduler lease fails closed
def test_scheduler_lease_fail_closed(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    monkeypatch.setattr(bot, "_SCHEDULER_INSTANCE", None)
    assert bot._scheduler_lease() is True

    def boom(keys, fn):
        raise RuntimeError("storage down")

    monkeypatch.setattr(bot.store, "transact_docs", boom)
    assert bot._scheduler_lease() is False


# 11: huge RetryAfter is capped everywhere it is honoured
def test_retry_after_capped(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    assert bot._retry_after_seconds(
        RetryAfter(999999), bot.MAX_POST_RETRY_AFTER) == 3600
    channel = {"id": "c", "chat_id": -1001, "title": "قناتي",
               "added_by": OWNER}
    bot.store.put("channels", "c", channel)
    post = bot.make_post(
        channel, {"type": "text", "text": "hi"}, NOW -
        timedelta(minutes=1), "", [], None, "", created_by=OWNER)
    bot.store.put("posts", post["id"], post)

    async def no_pace(*a):
        pass

    monkeypatch.setattr(bot, "send_pace", no_pace)
    fake = FakeBot()
    fake.channel_error = RetryAfter(999999)
    before = datetime.now(timezone.utc)
    asyncio.run(bot.publish_due(SimpleNamespace(bot=fake)))
    saved = bot.store.get("posts", post["id"])
    assert saved["status"] == "pending"
    assert saved["attempts"] == 1
    retry_at = core.parse_iso(saved["next_retry_at"])
    assert retry_at - before <= timedelta(seconds=3605)

    # Inline alert path: skipped, not parked for hours.
    add_user(OWNER)

    class FloodBot:
        async def send_message(self, *a, **kw):
            raise RetryAfter(999999)

    started = time.monotonic()
    asyncio.run(bot.notify_owners(
        FloodBot(), "تنبيه", "owner_alerts", exclude_uid=999))
    assert time.monotonic() - started < 5
