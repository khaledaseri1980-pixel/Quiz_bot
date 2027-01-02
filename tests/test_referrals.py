import asyncio
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core
import store as store_module

NOW = datetime.now(timezone.utc)
OWNER = 424242


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row
            if b.callback_data]


class FakeBot:
    def __init__(self):
        self.sent = []
        self.invoices = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))
        return SimpleNamespace(message_id=1, chat_id=chat_id)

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


def ctx(fake=None):
    return SimpleNamespace(user_data={}, bot=fake or FakeBot())


def referral_code(**over):
    doc = {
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
    doc.update(over)
    return doc


def test_referral_core_commission_idempotency_and_self_exclusion():
    code = referral_code()
    assert core.compute_discount_price(
        {"type": "none", "value": 0}, 400) == 400
    assert core.compute_commission(code, 320) == 96
    assert core.compute_commission(
        {**code, "commission_type": "fixed",
         "commission_value": 50}, 320) == 50
    updated, sale = core.record_referral_sale(
        code, 777, "ali", "pro", 320, "charge1", base=NOW)
    assert sale["commission"] == 96
    again, duplicate = core.record_referral_sale(
        updated, 777, "ali", "pro", 320, "charge1", base=NOW)
    assert duplicate is None and len(again["referral_sales"]) == 1
    for uid, username, amount in ((999, "other", 320),
                                  (888, "AHMED", 320),
                                  (777, "ali", 0)):
        _same, excluded = core.record_referral_sale(
            code, uid, username, "pro", amount, f"c{uid}", base=NOW)
        assert excluded is None
    stats = core.referral_stats(updated)
    assert stats == {"paying_users": 1, "sales_count": 1,
                     "gross_stars": 320, "commission_total": 96,
                     "commission_paid": 0,
                     "commission_remaining": 96}
    paid, payout = core.record_commission_payout(
        updated, 40, "pay1", base=NOW)
    assert payout["amount"] == 40
    assert core.referral_stats(paid)["commission_remaining"] == 56
    _same, too_much = core.record_commission_payout(
        paid, 57, "pay2", base=NOW)
    assert too_much is None
    _same, duplicate_payout = core.record_commission_payout(
        paid, 10, "pay1", base=NOW)
    assert duplicate_payout is None


def test_referral_wizard_save_detail_marketers_and_payout(
        tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    context = ctx()
    context.user_data["code_draft"] = {
        "code": "AHMED20", "referral": True,
        "affiliate_name": "Ahmed", "affiliate_username": "ahmed",
        "affiliate_user_id": "", "type": "percent", "value": 20,
        "commission_type": "percent", "commission_value": 30,
        "plans": ["pro"], "total_limit": 100, "per_user_limit": 1,
        "validity_days": 30, "min_price": 1, "audience": "all",
        "note": "launch"}
    asyncio.run(bot.save_owner_code(make_update(OWNER), context))
    code = bot.get_discount_code("AHMED20")
    assert code["referral"] is True
    assert code["commission_value"] == 30
    assert "صاحب الكود: Ahmed" in captured["text"]
    assert "owner_ref_payout:AHMED20" in callbacks(captured["markup"])
    assert all(core.strip_emojis(x) == x
               for x in labels(captured["markup"]))

    updated, _sale = core.record_referral_sale(
        code, 777, "ali", "pro", 320, "charge1", base=NOW)
    bot.store.put("discount_codes", "AHMED20", updated)
    asyncio.run(bot.show_owner_marketers(make_update(OWNER), ctx()))
    assert "Ahmed" in captured["text"]
    assert "متبقٍ: 96" in captured["text"]
    asyncio.run(bot.do_referral_payout(
        make_update(OWNER), ctx(), "AHMED20", 96))
    stats = core.referral_stats(bot.get_discount_code("AHMED20"))
    assert stats["commission_paid"] == 96
    assert stats["commission_remaining"] == 0
    asyncio.run(bot.show_referral_history(make_update(OWNER), ctx(),
                                          "AHMED20"))
    assert "مستخدم 777" in captured["text"]
    assert "96 نجمة" in captured["text"]

    # Non-owner cannot open marketers or record a payout.
    asyncio.run(bot.show_owner_marketers(make_update(777), ctx()))
    assert "ما عندك صلاحية" in captured["text"]
    asyncio.run(bot.do_referral_payout(
        make_update(777), ctx(), "AHMED20", 1))
    assert "ما عندك صلاحية" in captured["text"]


def test_referral_paid_payment_records_commission_once_and_alerts(
        tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    bot.store.put("users", "777", {
        "id": "777", "user_id": 777, "username": "ali",
        "first_name": "Ali", "first_seen": core.iso(NOW),
        "last_seen": core.iso(NOW),
        "settings": dict(bot.DEFAULT_USER_SETTINGS)})
    bot.store.put("discount_codes", "AHMED20", referral_code())
    fake = FakeBot()
    context = ctx(fake)
    context.user_data["discount"] = {"code": "AHMED20", "plan": "pro"}
    asyncio.run(bot.buy_plan(make_update(777, "ali"), context, "pro"))
    invoice = fake.invoices[0]
    assert core.parse_invoice_payload_full(invoice["payload"])["code"] == "AHMED20"
    assert bot.get_discount_code("AHMED20")["referral_sales"] == []

    for _ in range(2):
        payment = SimpleNamespace(
            invoice_payload=invoice["payload"], currency="XTR",
            total_amount=320, telegram_payment_charge_id="chargeRef")
        update = make_update(777, "ali")
        update.message = SimpleNamespace(successful_payment=payment)
        asyncio.run(bot.on_successful_payment(update, ctx(fake)))
    code = bot.get_discount_code("AHMED20")
    sales = core.list_code_entries(bot.store, code["code"], "sales", 15)
    assert len(sales) == 1
    assert sales[0]["commission"] == 96
    payment_doc = bot.store.get("payments", "chargeRef")
    assert payment_doc["referral_code"] == "AHMED20"
    assert payment_doc["commission_stars"] == 96
    assert any("عملية إحالة جديدة" in text for _uid, text in fake.sent)


def test_referral_export_csv():
    code, _sale = core.record_referral_sale(
        referral_code(), 777, "ali", "pro", 320, "charge1", base=NOW)
    code, _payout = core.record_commission_payout(
        code, 40, "pay1", base=NOW)
    dash = core.owner_dashboard([], [], [], [], [], [], base=NOW)
    text = core.stats_export_csv(dash, [], [], [code])
    assert "referral_code,affiliate_name" in text
    assert "AHMED20,Ahmed,ahmed,999" in text
    assert "referral_sale_charge_id" in text
    assert "charge1,AHMED20,Ahmed,777,ali,pro,320,96" in text
    assert "commission_payout_id" in text
    assert "pay1,AHMED20,Ahmed,40" in text


def test_referral_creation_flow_steps(tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    context = ctx()
    asyncio.run(bot.show_owner_ref_new(make_update(OWNER), context))
    assert "owner_code_random" in callbacks(captured["markup"])
    context.user_data["code_draft"] = {"plans": [], "referral": True}
    asyncio.run(bot.owner_code_text_received(
        make_update(OWNER), context, "owner_code_text", "sara10"))
    assert context.user_data["state"] == "owner_ref_name"
    asyncio.run(bot.owner_code_text_received(
        make_update(OWNER), context, "owner_ref_name", "Sara"))
    assert context.user_data["state"] == "owner_ref_identity"
    asyncio.run(bot.owner_code_text_received(
        make_update(OWNER), context, "owner_ref_identity", "@sara"))
    assert "owner_code_type:none" in callbacks(captured["markup"])
    asyncio.run(bot.owner_code_type_chosen(
        make_update(OWNER), context, "none"))
    assert "owner_ref_comm_type:percent" in callbacks(
        captured["markup"])
    asyncio.run(bot.owner_referral_commission_type(
        make_update(OWNER), context, "fixed"))
    asyncio.run(bot.owner_code_text_received(
        make_update(OWNER), context, "owner_ref_comm_value", "50"))
    draft = context.user_data["code_draft"]
    assert draft["code"] == "SARA10"
    assert draft["affiliate_username"] == "sara"
    assert draft["commission_type"] == "fixed"
    assert draft["commission_value"] == 50
