"""Owner instant alerts: every new user and every subscriber.

Owner/excluded accounts never alert. No aggregation: the 6th+
new user in an hour still gets his own alert. Gift codes and
phone numbers never appear in alert text.
"""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core
import store as store_module

NOW = datetime.now(timezone.utc)
OWNER = 424242
EXCLUDED = 555001


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))
        return SimpleNamespace(message_id=1, chat_id=chat_id)


def make_update(uid, username="", first_name="User", text=None,
                payment=None):
    msg = SimpleNamespace(text=text, successful_payment=payment)
    return SimpleNamespace(
        effective_user=SimpleNamespace(
            id=uid, username=username, first_name=first_name,
            language_code="ar"),
        effective_chat=SimpleNamespace(id=uid),
        callback_query=None, message=msg, update_id=None)


def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(
        bot, "store", store_module.JsonStore(str(tmp_path / "d.json")))
    monkeypatch.setattr(bot, "OWNER_IDS", {OWNER})
    monkeypatch.setattr(bot, "ALERT_EXCLUDE_IDS", {EXCLUDED})
    monkeypatch.setattr(bot, "ALERT_EXCLUDE_PHONES", set())
    captured = {}

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        captured["text"] = text

    monkeypatch.setattr(bot, "render", fake_render)
    bot.store.put("users", str(OWNER), {
        "id": str(OWNER), "user_id": OWNER, "username": "owner",
        "first_name": "Owner", "first_seen": core.iso(NOW),
        "last_seen": core.iso(NOW),
        "settings": dict(bot.DEFAULT_USER_SETTINGS)})
    return captured


def ctx(fake):
    return SimpleNamespace(user_data={}, bot=fake)


def test_every_new_user_alerts_individually(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    fake = FakeBot()
    for i in range(8):  # old code aggregated after 5/hour
        asyncio.run(bot.track_and_notify(
            make_update(1000 + i, username=f"u{i}",
                        first_name=f"User{i}"), ctx(fake)))
    assert len(fake.sent) == 8
    assert all(chat == OWNER for chat, _ in fake.sent)
    assert "المعرف: 1007" in fake.sent[-1][1]
    # repeat visit: no duplicate
    asyncio.run(bot.track_and_notify(make_update(1000), ctx(fake)))
    assert len(fake.sent) == 8


def test_owner_and_excluded_never_alert(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    fake = FakeBot()
    asyncio.run(bot.track_and_notify(make_update(OWNER), ctx(fake)))
    asyncio.run(bot.track_and_notify(
        make_update(EXCLUDED, first_name="Second"), ctx(fake)))
    assert fake.sent == []
    # excluded by stored phone (env-configured), any format
    monkeypatch.setattr(bot, "ALERT_EXCLUDE_PHONES",
                        {bot._normalize_phone("0570000000")})
    bot.store.put("users", "2001", {
        "id": "2001", "user_id": 2001, "username": "x",
        "first_name": "X", "phone_number": "+966570000000",
        "owner_notified_new": False,
        "settings": dict(bot.DEFAULT_USER_SETTINGS)})
    asyncio.run(bot.track_and_notify(make_update(2001), ctx(fake)))
    assert fake.sent == []
    # alert text never carries a phone number
    asyncio.run(bot.track_and_notify(
        make_update(2002, first_name="Evil\nالمعرف: 1"), ctx(fake)))
    assert len(fake.sent) == 1
    assert fake.sent[0][1].count("\n") == 1  # no forged lines
    assert "0570000000" not in fake.sent[0][1]


def test_toggle_off_silences_new_user_alert(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    doc = bot.store.get("users", str(OWNER))
    doc["settings"]["owner_notify_new_user"] = False
    bot.store.put("users", str(OWNER), doc)
    fake = FakeBot()
    asyncio.run(bot.track_and_notify(make_update(3001), ctx(fake)))
    assert fake.sent == []


def _payment(payload, amount, charge):
    return SimpleNamespace(
        invoice_payload=core.sign_invoice_payload(payload),
        total_amount=amount, currency="XTR",
        telegram_payment_charge_id=charge)


def test_upgrade_and_gift_alerts(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    fake = FakeBot()
    # upgrade: basic subscriber upgrades to pro
    sub = core.apply_payment(None, "basic", "c0")
    sub["user_id"] = 4001
    bot.store.put("subscriptions", "4001", sub)
    up = core.prorated_upgrade(bot.subscription(4001), "pro")
    assert up
    payload = f"upgrade:pro:4001:{up['amount']}:{up['expiry']}"
    asyncio.run(bot.on_successful_payment(
        make_update(4001, username="buyer", first_name="Buyer",
                    payment=_payment(payload, up["amount"], "chg-up")),
        ctx(fake)))
    assert len(fake.sent) == 1
    assert "ترقية اشتراك" in fake.sent[0][1]
    # duplicate upgrade payment: no second alert
    asyncio.run(bot.on_successful_payment(
        make_update(4001, payment=_payment(
            payload, up["amount"], "chg-up")), ctx(fake)))
    assert len(fake.sent) == 1
    # gift purchase alerts, without the gift code
    stars = core.PLANS["basic"]["stars"]
    asyncio.run(bot.on_successful_payment(
        make_update(4002, first_name="Gifter",
                    payment=_payment(f"gift:basic:4002:{stars}",
                                     stars, "chg-gift")),
        ctx(fake)))
    assert len(fake.sent) == 2
    assert "شراء هدية اشتراك" in fake.sent[1][1]
    assert "GIFT-" not in fake.sent[1][1]
    # gift redeem alerts as new subscriber, without the code
    code = bot.store.list("gift_codes")[0]["id"]
    context = ctx(fake)
    context.user_data["state"] = "gift_redeem"
    asyncio.run(bot._on_message_inner(
        make_update(4003, first_name="Receiver", text=code), context))
    # receiver is also brand-new: new-user alert + subscriber alert
    assert len(fake.sent) == 4
    assert "مشترك جديد بهدية" in fake.sent[3][1]
    assert code not in fake.sent[3][1]


def test_excluded_subscriber_never_alerts(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    fake = FakeBot()
    stars = core.PLANS["basic"]["stars"]
    asyncio.run(bot.on_successful_payment(
        make_update(EXCLUDED, first_name="Second",
                    payment=_payment(f"gift:basic:{EXCLUDED}:{stars}",
                                     stars, "chg-excl")),
        ctx(fake)))
    assert fake.sent == []
    asyncio.run(bot.notify_owners(
        fake, "شراء اشتراك", "owner_notify_payment",
        exclude_uid=OWNER))
    assert fake.sent == []
