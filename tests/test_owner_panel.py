import asyncio
import csv
import io
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core
import store as store_module
from telegram.error import TelegramError

NOW = datetime.now(timezone.utc)
OWNER = 424242


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row
            if b.callback_data]


class FakeBot:
    def __init__(self, fail_ids=()):
        self.sent = []
        self.documents = []
        self.invoices = []
        self.fail_ids = set(fail_ids)

    async def send_message(self, chat_id, text, **kw):
        if chat_id in self.fail_ids:
            raise TelegramError("blocked")
        self.sent.append((chat_id, text))
        return SimpleNamespace(message_id=1, chat_id=chat_id)

    async def send_document(self, chat_id, document=None, **kw):
        self.documents.append((chat_id, document.read(), kw))

    async def send_invoice(self, **kw):
        self.invoices.append(kw)


def make_update(uid, username="", first_name="User"):
    return SimpleNamespace(
        effective_user=SimpleNamespace(
            id=uid, username=username, first_name=first_name,
            language_code="ar"),
        effective_chat=SimpleNamespace(id=uid),
        callback_query=object(), message=None, update_id=None)


def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(
        bot, "store", store_module.JsonStore(str(tmp_path / "d.json")))
    monkeypatch.setattr(bot, "OWNER_IDS", {OWNER})
    captured = {}

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        captured["text"] = text
        captured["markup"] = reply_markup

    monkeypatch.setattr(bot, "render", fake_render)
    bot.store.put("users", str(OWNER), {
        "id": str(OWNER), "user_id": OWNER, "username": "owner",
        "first_name": "Owner", "first_seen": core.iso(NOW),
        "last_seen": core.iso(NOW),
        "settings": dict(bot.DEFAULT_USER_SETTINGS)})
    return captured


def add_user(uid, name="Ali", username="ali", days_ago=0, **extra):
    doc = {"id": str(uid), "user_id": uid, "username": username,
           "first_name": name,
           "first_seen": core.iso(NOW - timedelta(days=days_ago)),
           "last_seen": core.iso(NOW - timedelta(hours=days_ago)),
           "settings": dict(bot.DEFAULT_USER_SETTINGS)}
    doc.update(extra)
    bot.store.put("users", str(uid), doc)
    return doc


def ctx(fake_bot=None):
    return SimpleNamespace(user_data={}, bot=fake_bot or FakeBot())


# ------------------------------------------------------------ core stats
def test_owner_dashboard_new_metrics():
    users = [
        {"user_id": 1, "first_seen": core.iso(NOW),
         "last_seen": core.iso(NOW)},
        {"user_id": 2, "first_seen": core.iso(NOW - timedelta(days=20)),
         "last_seen": core.iso(NOW - timedelta(days=3))},
        {"user_id": 3, "first_seen": core.iso(NOW - timedelta(days=60)),
         "last_seen": core.iso(NOW - timedelta(days=40))},
    ]
    subs = [{"user_id": 1, "plan": "pro",
             "expires_at": core.iso(NOW + timedelta(days=3))}]
    d = core.owner_dashboard(users, subs, [], [{"added_by": 1}],
                             [], [], base=NOW)
    assert d["active_today"] == 1 and d["active_7d"] == 2
    assert d["active_30d"] == 2 and d["new_users_30d"] == 2
    assert d["conversion_rate"] == 33.3 and d["expiring_7d"] == 1
    assert d["plan_percentages"]["pro"] == 33.3
    assert d["avg_channels_per_user"] == 0.33


def test_owner_users_rows_search_broadcast_audience():
    users = [{"user_id": 1, "username": "ali", "first_name": "Ali",
              "first_seen": core.iso(NOW - timedelta(days=2)),
              "last_seen": core.iso(NOW - timedelta(days=1))},
             {"user_id": 2, "username": "sara", "first_name": "Sara",
              "first_seen": core.iso(NOW), "last_seen": core.iso(NOW),
              "banned": True}]
    subs = [{"user_id": 1, "plan": "basic",
             "expires_at": core.iso(NOW + timedelta(days=5))}]
    rows = core.owner_users(users, subs, [{"added_by": 1}],
                            [{"created_by": 1, "status": "pending"},
                             {"created_by": 1, "status": "published"}],
                            base=NOW)
    assert rows[0]["id"] == 2  # most recently active first
    ali = [r for r in rows if r["id"] == 1][0]
    assert ali["plan"] == "basic" and ali["channels_count"] == 1
    assert ali["posts_pending"] == 1 and ali["posts_published"] == 1
    assert core.search_owner_users(rows, "@ALI")[0]["id"] == 1
    assert core.search_owner_users(rows, "2")[0]["id"] == 2
    assert core.broadcast_audience(rows, "all", owner_ids={1}) == []
    assert core.broadcast_audience(rows, "paid") == [1]


def test_period_stats_top_and_expiry_lists():
    users = [{"user_id": 1, "first_seen": core.iso(NOW)}]
    payments = [{"user_id": 1, "stars": 400, "paid_at": core.iso(NOW)},
                {"user_id": 1, "stars": 0, "manual": True,
                 "paid_at": core.iso(NOW)}]
    posts = [{"created_by": 1, "channel_id": -1, "status": "published",
              "created_at": core.iso(NOW)}]
    logs = [{"status": "published", "published_at": core.iso(NOW)}]
    periods = core.period_stats(users, payments, posts, logs, base=NOW)
    assert periods[1]["new_users"] == 1
    assert periods[1]["revenue_stars"] == 400
    assert periods[30]["posts_published"] == 1
    tops = core.top_channels(
        [{"chat_id": -1, "title": "Chan", "added_by": 1}], posts)
    assert tops[0]["published"] == 1
    subs = [{"user_id": 1, "plan": "pro",
             "expires_at": core.iso(NOW + timedelta(days=2))},
            {"user_id": 2, "plan": "basic",
             "expires_at": core.iso(NOW - timedelta(days=2))}]
    lists = core.subscription_expiry_lists(
        subs, [{"id": 1}, {"id": 2}], base=NOW)
    assert len(lists["expiring"]) == 1 and len(lists["expired"]) == 1
    assert core.is_refund_payment({"stars": -10})
    assert not core.is_refund_payment({"stars": 10})


def test_csv_quoting_and_users_export():
    rows = [{"id": 1, "username": "a,b", "first_name": "A\nB",
             "plan": "free", "expires_at": "", "first_seen": "",
             "last_seen": "", "channels_count": 0, "posts_pending": 0,
             "posts_published": 0, "banned": False}]
    parsed = list(csv.reader(io.StringIO(core.users_export_csv(rows))))
    assert parsed[1][1] == "a,b" and parsed[1][2] == "A\nB"
    dash = core.owner_dashboard([], [], [], [], [], [], base=NOW)
    text = core.stats_export_csv(dash, [], rows)
    assert "summary,active_today,0" in text
    assert "id,username,first_name,plan" in text


def test_grant_and_cancel_core():
    active = {"plan": "pro",
              "expires_at": core.iso(NOW + timedelta(days=10))}
    sub = core.grant_subscription(active, "pro", 30, NOW)
    assert core.parse_iso(sub["expires_at"]) == NOW + timedelta(days=40)
    sub = core.grant_subscription(active, "basic", 7, NOW)
    # Lower grant queues after the higher plan, never downgrades.
    assert core.parse_iso(sub["expires_at"]) == NOW + timedelta(days=10)
    assert sub["queued_plan"] == "basic"
    assert core.effective_plan(core.cancel_subscription(NOW), NOW) == "free"


# ------------------------------------------------------------ discount core
def test_discount_price_calculations():
    assert core.compute_discount_price(
        {"type": "percent", "value": 25}, 400) == 300
    assert core.compute_discount_price(
        {"type": "fixed", "value": 50}, 150) == 100
    assert core.compute_discount_price(
        {"type": "final", "value": 99}, 400) == 99
    assert core.compute_discount_price(
        {"type": "free", "value": 0}, 400) == 0
    # floor of 1 unless explicitly free; min_price respected
    assert core.compute_discount_price(
        {"type": "percent", "value": 100}, 400) == 1
    assert core.compute_discount_price(
        {"type": "fixed", "value": 1000, "min_price": 20}, 400) == 20
    assert core.normalize_discount_code(" ab c ") == "ABC"


def test_discount_validation_rules():
    base_code = {"code": "X1", "type": "percent", "value": 10,
                 "active": True, "plans": ["pro"], "used_count": 0}
    ok, err, final = core.validate_discount(base_code, "pro", 1, base=NOW)
    assert ok and final == 360
    assert core.validate_discount(None, "pro", 1)[1] == "not_found"
    assert core.validate_discount(
        {**base_code, "active": False}, "pro", 1)[1] == "inactive"
    assert core.validate_discount(base_code, "basic", 1)[1] == \
        "plan_not_included"
    assert core.validate_discount(
        {**base_code, "ends_at": core.iso(NOW - timedelta(days=1))},
        "pro", 1, base=NOW)[1] == "expired"
    assert core.validate_discount(
        {**base_code, "total_limit": 2, "used_count": 2},
        "pro", 1, base=NOW)[1] == "exhausted"
    assert core.validate_discount(
        {**base_code, "per_user_limit": 1}, "pro", 1,
        used_by_user=1, base=NOW)[1] == "already_used"
    assert core.validate_discount(
        {**base_code, "audience": "new"}, "pro", 1,
        is_new=False, base=NOW)[1] == "new_only"
    assert core.validate_discount(
        {**base_code, "audience": "first_paid"}, "pro", 1,
        is_first_paid=False, base=NOW)[1] == "first_only"
    assert core.validate_discount(
        {**base_code, "audience": "specific",
         "specific_user": "sara"}, "pro", 1,
        username="ali", base=NOW)[1] == "specific_only"
    assert core.validate_discount(
        {**base_code, "audience": "specific",
         "specific_user": "sara"}, "pro", 1,
        username="Sara", base=NOW)[0]


def test_discount_redeem_once_per_charge():
    code = {"code": "X1", "used_count": 0, "redemptions": []}
    updated, consumed = core.redeem_discount(
        code, 1, "pro", 400, 360, "charge1", NOW)
    assert consumed and updated["used_count"] == 1
    again, consumed2 = core.redeem_discount(
        updated, 1, "pro", 400, 360, "charge1", NOW)
    assert not consumed2 and again["used_count"] == 1


# ------------------------------------------------------------ bot owner UI
def test_owner_dashboard_buttons_and_users_pagination(tmp_path,
                                                      monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    for i in range(25):
        add_user(1000 + i, name=f"U{i}", username=f"u{i}")
    asyncio.run(bot.show_owner_dashboard(make_update(OWNER), ctx()))
    assert callbacks(captured["markup"]) == [
        "owner_group:today", "owner_group:users",
        "owner_group:channels", "owner_group:money",
        "owner_group:system", "owner_adwd", "bd:owner",
        "owner_dash", "settings"]
    assert all(core.strip_emojis(x) == x
               for x in labels(captured["markup"]))
    asyncio.run(bot.show_owner_users(make_update(OWNER), ctx(), page=2))
    assert "صفحة 3 من 3" in captured["text"]
    assert "owner_users:1" in callbacks(captured["markup"])
    assert "owner_search" in callbacks(captured["markup"])


def test_owner_only_screens_and_callbacks(tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    add_user(777)
    asyncio.run(bot.show_owner_codes(make_update(777), ctx()))
    assert "ما عندك صلاحية" in captured["text"]
    # callback gate
    query = SimpleNamespace(data="owner_codes",
                            answer=lambda: asyncio.sleep(0),
                            message=SimpleNamespace(message_id=1))
    update = make_update(777)
    update.callback_query = query
    asyncio.run(bot.on_callback(update, ctx()))
    assert "ما عندك صلاحية" in captured["text"]


def test_search_card_grant_cancel_ban(tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    add_user(777, name="Sara", username="sara")
    context = ctx()
    asyncio.run(bot.owner_search_received(
        make_update(OWNER), context, "@sara"))
    assert "owner_user:777" in callbacks(captured["markup"])
    asyncio.run(bot.show_owner_user_card(make_update(OWNER), ctx(), 777))
    assert "Sara" in captured["text"]
    assert "owner_grant:777" in callbacks(captured["markup"])
    _gctx = ctx()
    asyncio.run(bot.confirm_owner_grant(make_update(OWNER), _gctx, 777,
                                        "pro", 30))
    _tok = _gctx.user_data["owner_grant_token"][0]
    asyncio.run(bot.do_owner_grant(make_update(OWNER), _gctx, 777,
                                   "pro", 30, _tok))
    # replaying the same confirm must not extend again
    asyncio.run(bot.do_owner_grant(make_update(OWNER), _gctx, 777,
                                   "pro", 30, _tok))
    assert core.effective_plan(bot.subscription(777)) == "pro"
    manual = [p for p in bot.store.list("payments") if p.get("manual")]
    assert manual and manual[0]["type"] == "manual_grant"
    # manual grant does not pollute Stars revenue
    assert bot.owner_dashboard_data()["revenue_stars_total"] == 0
    asyncio.run(bot.do_owner_cancel_sub(make_update(OWNER), ctx(), 777))
    assert core.effective_plan(bot.subscription(777)) == "free"
    asyncio.run(bot.do_owner_ban(make_update(OWNER), ctx(), 777, True))
    assert bot.is_banned(777)
    assert bot.store.get("users", "777") is not None  # data kept
    asyncio.run(bot.do_owner_ban(make_update(OWNER), ctx(), 777, False))
    assert not bot.is_banned(777)
    # owner cannot be banned
    asyncio.run(bot.do_owner_ban(make_update(OWNER), ctx(), OWNER, True))
    assert not bot.is_banned(OWNER)


def test_banned_user_blocked_in_callback(tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    add_user(777, banned=True)
    query = SimpleNamespace(data="home",
                            answer=lambda: asyncio.sleep(0),
                            message=SimpleNamespace(message_id=1))
    update = make_update(777)
    update.callback_query = query
    asyncio.run(bot.on_callback(update, ctx()))
    assert "موقوف" in captured["text"]


def test_broadcast_preview_send_report(tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    add_user(777)
    add_user(778, banned=True)
    add_user(779)
    fake = FakeBot(fail_ids={779})
    context = ctx(fake)
    asyncio.run(bot.owner_broadcast_audience_chosen(
        make_update(OWNER), context, "all"))
    assert context.user_data["state"] == "owner_broadcast_text"
    asyncio.run(bot.owner_broadcast_text_received(
        make_update(OWNER), context, "Hello all"))
    assert "المستلمون: 2" in captured["text"]  # owner+banned excluded
    asyncio.run(bot.do_owner_broadcast(make_update(OWNER), context))
    assert "نجح: 1" in captured["text"] and "فشل: 1" in captured["text"]
    assert fake.sent == [(777, "Hello all")]


def test_alerts_toggle_and_new_user_once(tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    asyncio.run(bot.toggle_owner_alert(
        make_update(OWNER), ctx(), "owner_notify_new_user"))
    assert bot.get_user_settings(OWNER)["owner_notify_new_user"] is False
    asyncio.run(bot.toggle_owner_alert(
        make_update(OWNER), ctx(), "owner_notify_new_user"))
    fake = FakeBot()
    context = ctx(fake)
    update = make_update(888, username="newbie", first_name="New")
    asyncio.run(bot.track_and_notify(update, context))
    assert len(fake.sent) == 1 and fake.sent[0][0] == OWNER
    context2 = ctx(fake)
    asyncio.run(bot.track_and_notify(update, context2))
    assert len(fake.sent) == 1  # no repeat
    # old user without flag: no alert on restart
    add_user(889)
    asyncio.run(bot.track_and_notify(make_update(889), ctx(fake)))
    assert len(fake.sent) == 1


def test_owner_stats_payments_export_screens(tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    add_user(777)
    bot.store.put("payments", "c1", {
        "id": "c1", "user_id": 777, "plan": "pro", "stars": 400,
        "paid_at": core.iso(NOW)})
    asyncio.run(bot.show_owner_stats(make_update(OWNER), ctx()))
    assert "آخر 30 يوم" in captured["text"]
    asyncio.run(bot.show_owner_payments(make_update(OWNER), ctx()))
    assert "لا توجد استردادات مسجلة" in captured["text"]
    assert "400 نجمة" in captured["text"]
    fake = FakeBot()
    asyncio.run(bot.export_owner_users(make_update(OWNER), ctx(fake)))
    assert fake.documents and b"username" in fake.documents[0][1]


# ------------------------------------------------------------ discount bot
def save_code(code="SAVE10", **over):
    doc = {"id": code, "code": code, "type": "percent", "value": 10,
           "plans": [], "total_limit": 0, "per_user_limit": 1,
           "starts_at": "", "ends_at": "", "min_price": 1,
           "audience": "all", "specific_user": "", "note": "",
           "active": True, "used_count": 0, "redemptions": [],
           "created_at": core.iso(NOW)}
    doc.update(over)
    bot.store.put("discount_codes", code, doc)
    return doc


def test_code_wizard_save_and_detail(tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    context = ctx()
    context.user_data["code_draft"] = {
        "code": "WELCOME", "type": "percent", "value": 20,
        "plans": ["pro"], "total_limit": 50, "per_user_limit": 1,
        "validity_days": 30, "min_price": 10, "audience": "all",
        "note": "launch"}
    asyncio.run(bot.save_owner_code(make_update(OWNER), context))
    code = bot.get_discount_code("welcome")
    assert code and code["value"] == 20 and code["ends_at"]
    assert "WELCOME" in captured["text"]
    assert "owner_code_toggle:WELCOME" in callbacks(captured["markup"])
    asyncio.run(bot.owner_code_toggle(make_update(OWNER), ctx(),
                                      "WELCOME"))
    assert bot.get_discount_code("WELCOME")["active"] is False
    asyncio.run(bot.do_owner_code_delete(make_update(OWNER), ctx(),
                                         "WELCOME"))
    assert bot.get_discount_code("WELCOME") is None


def test_user_applies_code_and_free_activation(tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    add_user(777)
    save_code("FREE100", type="free", value=0, min_price=0)
    context = ctx()
    context.user_data["discount_plan"] = "pro"
    asyncio.run(bot.discount_code_received(
        make_update(777), context, " free100 "))
    assert "بعد الخصم: 0" in captured["text"]
    # not consumed before confirmation/payment
    assert bot.get_discount_code("FREE100")["used_count"] == 0
    asyncio.run(bot.do_free_discount(make_update(777), context, "pro"))
    assert core.effective_plan(bot.subscription(777)) == "pro"
    assert bot.get_discount_code("FREE100")["used_count"] == 1
    rec = [p for p in bot.store.list("payments")
           if p.get("type") == "discount_free"]
    assert rec and rec[0]["discount_code"] == "FREE100"
    assert bot.owner_dashboard_data()["revenue_stars_total"] == 0
    # per-user limit blocks second use
    ok, err, _f, _c = bot.check_discount("FREE100", "pro", 777)
    assert not ok and err == "already_used"


def test_paid_discount_invoice_precheckout_and_consumption(
        tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    add_user(777)
    save_code("SAVE10")
    fake = FakeBot()
    context = ctx(fake)
    context.user_data["discount"] = {"code": "SAVE10", "plan": "pro"}
    asyncio.run(bot.buy_plan(make_update(777), context, "pro"))
    invoice = fake.invoices[0]
    assert core.parse_invoice_payload_full(invoice["payload"])["code"] == "SAVE10"
    assert invoice["prices"][0].amount == 360
    # not consumed at invoice time
    assert bot.get_discount_code("SAVE10")["used_count"] == 0
    # pre-checkout accepts discounted amount, rejects wrong amount
    answers = []

    async def answer(ok, error_message=None):
        answers.append(ok)

    for amount in (360, 400):
        query = SimpleNamespace(
            invoice_payload=invoice["payload"],
            from_user=SimpleNamespace(id=777, username="ali"),
            currency="XTR", total_amount=amount, answer=answer)
        asyncio.run(bot.on_pre_checkout(
            SimpleNamespace(pre_checkout_query=query), ctx()))
    assert answers == [True, False]
    # successful payment consumes once; duplicate charge is idempotent
    for _ in range(2):
        payment = SimpleNamespace(
            invoice_payload=invoice["payload"], currency="XTR",
            total_amount=360, telegram_payment_charge_id="chargeX")
        update = make_update(777)
        update.message = SimpleNamespace(successful_payment=payment)
        asyncio.run(bot.on_successful_payment(update, ctx(FakeBot())))
    assert bot.get_discount_code("SAVE10")["used_count"] == 1
    doc = bot.store.get("payments", "chargeX")
    assert doc["discount_code"] == "SAVE10" and doc["stars"] == 360
    assert core.effective_plan(bot.subscription(777)) == "pro"
