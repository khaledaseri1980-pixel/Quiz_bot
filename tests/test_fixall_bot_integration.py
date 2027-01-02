import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ads_market
import bot
import core
import media_caption
import store as store_module

NOW = datetime.now(timezone.utc)
OWNER = 424242
UID = 777001


class FakeBot:
    id = 999000

    def __init__(self):
        self.sent = []
        self.deleted = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))
        return SimpleNamespace(message_id=len(self.sent),
                               chat_id=chat_id)

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))

    async def get_chat_member_count(self, chat_id):
        return 12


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

    async def no_pace(*args):
        pass

    monkeypatch.setattr(bot, "send_pace", no_pace)
    add_user(OWNER, "owner")
    return captured


def add_user(uid, username="user"):
    bot.store.put("users", str(uid), {
        "id": str(uid), "user_id": uid, "username": username,
        "first_name": "User", "first_seen": core.iso(NOW),
        "last_seen": core.iso(NOW),
        "settings": dict(bot.DEFAULT_USER_SETTINGS)})


def make_update(uid=UID, username="ali", chat_id=None,
                chat_type="private", text="", message=None,
                edited=None):
    msg = message
    if msg is None and text:
        msg = SimpleNamespace(
            text=text, caption="", message_id=10,
            chat=SimpleNamespace(id=chat_id or uid, type=chat_type),
            from_user=SimpleNamespace(id=uid, username=username,
                                      first_name="Ali"),
            reply_to_message=None, is_automatic_forward=False)
    return SimpleNamespace(
        effective_user=SimpleNamespace(
            id=uid, username=username, first_name="Ali",
            language_code="ar"),
        effective_chat=SimpleNamespace(id=chat_id or uid,
                                       type=chat_type),
        callback_query=object(), message=msg,
        edited_message=edited, update_id=None)


def ctx(fake=None):
    return SimpleNamespace(user_data={}, bot=fake or FakeBot())


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


def callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard
            for b in row if b.callback_data]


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


def seed_channel(cid="ch_1", chat_id=-1001, added_by=OWNER, **over):
    doc = {"id": cid, "chat_id": chat_id, "title": "قناة الاختبار",
           "username": "@TestChan", "added_by": added_by,
           "created_at": core.iso(NOW), "staff": []}
    doc.update(over)
    bot.store.put("channels", cid, doc)
    return doc


# ---------------------------------------------------------- payments
def test_payment_discount_referral_separate_ledger_and_duplicate(
        tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    add_user(UID, "ali")
    bot.store.put("discount_codes", "AHMED20", referral_code())
    result = bot._process_payment(
        UID, "ali", "charge1", 320, "AHMED20", "pro", 400,
        "plan", "pro")
    assert result["status"] == "granted"
    code = bot.store.get("discount_codes", "AHMED20")
    assert code["redemptions"] == [] and code["referral_sales"] == []
    assert code["used_count"] == 1
    assert core.referral_stats(code)["commission_total"] == 96
    sales = bot._code_entries("AHMED20", "sales")
    assert len(sales) == 1 and sales[0]["commission"] == 96
    assert bot._discount_used_count(code, UID) == 1
    again = bot._process_payment(
        UID, "ali", "charge1", 320, "AHMED20", "pro", 400,
        "plan", "pro")
    assert again["status"] == "duplicate"
    assert len(bot._code_entries("AHMED20", "sales")) == 1
    # Per-user limit reads the separate counter.
    limited = bot._process_payment(
        UID, "ali", "charge2", 320, "AHMED20", "pro", 400,
        "plan", "pro")
    assert limited["status"] == "refund_pending"


def test_payment_discount_plan_mismatch_and_current_username(
        tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    add_user(UID, "oldname")
    bot.store.put("discount_codes", "VIP10", referral_code(
        id="VIP10", code="VIP10", referral=False,
        audience="specific", specific_user="newname",
        per_user_limit=0))
    # Stored username is stale; the current one rules.
    assert bot.check_discount(
        "VIP10", "pro", UID, username="newname")[0] is True
    assert bot.check_discount(
        "VIP10", "pro", UID, username="oldname")[0] is False
    mismatch = bot._process_payment(
        UID, "newname", "chargeX", 360, "VIP10", "basic", 400,
        "plan", "pro")
    assert mismatch == {"status": "refund_pending",
                        "reason": "discount_plan_mismatch"}
    assert bot.store.get("subscriptions", str(UID)) is None


def test_first_only_rechecked_against_existing_grant(
        tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    add_user(UID, "ali")
    bot.store.put("discount_codes", "FIRST", referral_code(
        id="FIRST", code="FIRST", referral=False,
        audience="first_paid", per_user_limit=0))
    bot.store.put("subscriptions", str(UID), {
        "id": str(UID), "user_id": UID, "plan": "basic",
        "expires_at": core.iso(NOW + timedelta(days=5)),
        "last_charge_id": "old"})
    result = bot._process_payment(
        UID, "ali", "chargeF", 320, "FIRST", "pro", 400,
        "plan", "pro")
    assert result["status"] == "refund_pending"


def test_code_save_delete_payout_and_refund_reversal(
        tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    add_user(UID, "ali")
    bot.store.put("discount_codes", "AHMED20", referral_code())
    bot._process_payment(UID, "ali", "charge1", 320, "AHMED20",
                         "pro", 400, "plan", "pro")
    # Editing a code preserves the separate-ledger aggregates.
    context = ctx()
    context.user_data["code_draft"] = {
        **referral_code(), "value": 25, "editing": True,
        "keep_dates": True}
    asyncio.run(bot.save_owner_code(
        make_update(OWNER, "owner"), context))
    saved = bot.store.get("discount_codes", "AHMED20")
    assert saved["value"] == 25
    assert core.referral_stats(saved)["sales_count"] == 1
    # Payout through the transactional recorder, once only.
    asyncio.run(bot.do_referral_payout(
        make_update(OWNER, "owner"), ctx(), "AHMED20", 50))
    payouts = bot._code_entries("AHMED20", "payouts")
    assert len(payouts) == 1 and payouts[0]["amount"] == 50
    # Refund finalisation reverses the commission exactly once and
    # records what is recoverable from the affiliate.
    payment = bot.store.get("payments", "charge1")
    payment["status"] = "refund_pending"
    bot.store.put("payments", "charge1", payment)
    assert bot._finalize_payment_refund("charge1", None, True)
    assert bot._finalize_payment_refund("charge1", None, True)
    code = bot.store.get("discount_codes", "AHMED20")
    assert core.referral_stats(code)["commission_total"] == 0
    assert code["commission_reversal_due"] == 50
    # Deleting removes the separate ledger; recreating the name
    # does not resurrect it.
    asyncio.run(bot.do_owner_code_delete(
        make_update(OWNER, "owner"), ctx(), "AHMED20"))
    assert bot.store.get("discount_codes", "AHMED20") is None
    assert bot._code_entries("AHMED20", "sales") == []
    context = ctx()
    context.user_data["code_draft"] = referral_code()
    asyncio.run(bot.save_owner_code(
        make_update(OWNER, "owner"), context))
    fresh = bot.store.get("discount_codes", "AHMED20")
    assert core.referral_stats(fresh)["sales_count"] == 0
    assert captured["text"]


def test_referral_history_and_partners_use_separate_entries(
        tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    add_user(UID, "ali")
    bot.store.put("discount_codes", "AHMED20", referral_code())
    bot._process_payment(UID, "ali", "charge1", 320, "AHMED20",
                         "pro", 400, "plan", "pro")
    asyncio.run(bot.show_referral_history(
        make_update(OWNER, "owner"), ctx(), "AHMED20"))
    assert "320" in captured["text"] and "96" in captured["text"]
    asyncio.run(bot.show_owner_list(
        make_update(OWNER, "owner"), ctx(), "partners"))
    assert "Ahmed" in captured["text"]


# ------------------------------------------------------ ad withdrawal
def seed_balance(uid, amount):
    bot.store.put("ad_balances", str(uid), {
        "id": str(uid), "user_id": uid, "balance": amount,
        "held": 0})


def test_ad_withdrawal_flow_confirm_owner_settle_reject(
        tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    add_user(UID, "ali")
    seed_balance(UID, 2500)
    context = ctx()
    asyncio.run(bot.show_ad_withdrawal(make_update(), context))
    assert "2500" in captured["text"]
    assert "ليس دفعًا تلقائيًا" in captured["text"]
    assert "adwd:ask" in callbacks(captured["markup"])
    assert all(not any(ord(c) > 0x2500 for c in label)
               for label in labels(captured["markup"]))
    asyncio.run(bot.ask_ad_withdrawal(make_update(), context))
    asyncio.run(bot.ad_withdrawal_amount_received(
        make_update(), context, "١٥٠٠"))
    assert "تأكيد طلب سحب" in captured["text"]
    key = context.user_data["adwd_pending"]["key"]
    asyncio.run(bot.do_ad_withdrawal(make_update(), context))
    balance = bot.store.get("ad_balances", str(UID))
    assert (balance["balance"], balance["held"]) == (1000, 1500)
    withdrawals = ads_market.list_ad_withdrawals(bot.store, UID)
    assert len(withdrawals) == 1
    # Replaying the same confirmation key never holds twice.
    replay = ads_market.request_ad_withdrawal(
        bot.store, UID, 1500, key)
    assert replay["reason"] == "duplicate"
    assert bot.store.get("ad_balances", str(UID))["held"] == 1500
    # A non-owner cannot settle; the owner settles after confirm.
    prefix = withdrawals[0]["id"][3:23]
    asyncio.run(bot.do_owner_ad_withdrawal(
        make_update(), ctx(), "settle", prefix))
    assert ads_market.list_ad_withdrawals(
        bot.store, UID)[0]["status"] == "held"
    asyncio.run(bot.confirm_owner_ad_withdrawal(
        make_update(OWNER, "owner"), ctx(), "settle", prefix))
    assert "ولا" in captured["text"]
    asyncio.run(bot.do_owner_ad_withdrawal(
        make_update(OWNER, "owner"), ctx(), "settle", prefix))
    assert ads_market.list_ad_withdrawals(
        bot.store, UID)[0]["status"] == "settled"
    # Reject returns the hold to available.
    seed_balance(UID, 2000)
    made = ads_market.request_ad_withdrawal(
        bot.store, UID, 1200, "key-reject")
    prefix = made["withdrawal"]["id"][3:23]
    asyncio.run(bot.do_owner_ad_withdrawal(
        make_update(OWNER, "owner"), ctx(), "reject", prefix))
    balance = bot.store.get("ad_balances", str(UID))
    assert (balance["balance"], balance["held"]) == (2000, 0)


def test_ad_withdrawal_expired_release_and_delete_blocked(
        tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    add_user(UID, "ali")
    seed_balance(UID, 3000)
    made = ads_market.request_ad_withdrawal(
        bot.store, UID, 2000, "key-expire",
        now=NOW - timedelta(days=30), hold_hours=1)
    assert made["ok"]
    # Available balance alone blocks data deletion.
    asyncio.run(bot.delete_my_data(make_update(), ctx()))
    assert "ما حذفت بياناتك" in captured["text"]
    assert bot.store.get("users", str(UID)) is not None
    # Lazy release returns the expired hold, then still blocked
    # by the available balance.
    asyncio.run(bot.show_ad_withdrawal(make_update(), ctx()))
    balance = bot.store.get("ad_balances", str(UID))
    assert (balance["balance"], balance["held"]) == (3000, 0)
    assert ads_market.list_ad_withdrawals(
        bot.store, UID)[0]["status"] == "returned"


# ------------------------------------------------------------- media
def test_media_delete_owner_only_atomic_counter_and_dedup(
        tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    add_user(UID, "ali")
    content = {"type": "photo", "file_id": "f1",
               "file_unique_id": "u1"}
    item = bot.save_media_item(content, "", UID)
    again = bot.save_media_item(content, "", UID)
    assert again["id"] == item["id"]
    assert len(bot.store.list("media")) == 1
    # Another user (even the bot owner) cannot delete it here.
    assert bot._delete_media_item(OWNER, item["id"]) is False
    assert bot.store.get("media", item["id"]) is not None
    assert bot._delete_media_item(UID, item["id"]) is True
    counter = bot.store.get("settings", f"media_count_{UID}")
    assert not counter or counter.get("count") == 0
    # Restore reconciliation dedups by owner+hash and rebuilds.
    for mid in ("m1", "m2"):
        bot.store.put("media", mid, {
            "id": mid, "added_by": UID, "content_hash": "same",
            "content": {"type": "photo", "file_id": "x"}})
    bot.store.put("settings", f"media_count_{UID}", {
        "id": f"media_count_{UID}", "count": 99})
    bot._reconcile_media_counters()
    assert len(bot.store.list("media")) == 1
    assert bot.store.get(
        "settings", f"media_count_{UID}")["count"] == 1
    kwargs = media_caption.success_record_kwargs(3, "photo")
    assert kwargs["count_daily"] is False
    assert kwargs["feature"] == "media_caption_photo"


# -------------------------------------------------------- plan costs
def test_plan_preview_cost_not_inherited_and_orphan_refund(
        tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    add_user(UID, "ali")
    context = ctx()
    context.user_data.update({"ai_plan_cost": 9,
                              "ai_last_cost": 9})
    plan = {"action": "schedule", "channel_id": "ch_1",
            "content": {"type": "text", "text": "hi"}}
    monkeypatch.setattr(bot, "ai_reply_language",
                        lambda uid, c: "ar")
    asyncio.run(bot.ai_plan_preview(
        make_update(), context, plan, "ar", cost=0))
    assert context.user_data["ai_plan_cost"] == 0
    # Orphan receipt after clear_state refunds on the next request.
    context.user_data["ai_charge_receipt"] = {
        "credits": 2, "feature": "x"}
    bot.clear_state(context)
    assert "ai_charge_receipt" in context.user_data
    refunds = []
    monkeypatch.setattr(
        bot, "ai_refund_request",
        lambda uid, receipt, amount=None: refunds.append(
            amount or receipt["credits"]) or 2)
    assert bot._refund_orphan_receipt(context, UID) == 2
    assert refunds == [2]
    assert "ai_charge_receipt" not in context.user_data


def test_sched_when_is_deferred_not_settled(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    context = ctx()
    context.user_data.update({
        "state": "sched_when",
        "ai_charge_receipt": {"credits": 3, "feature": "x"}})
    assert bot._ai_deferred(context) is True
    refunds = []
    monkeypatch.setattr(
        bot, "ai_refund_request",
        lambda *a, **k: refunds.append(a) or 3)
    assert bot._refund_orphan_receipt(context, UID) == 0
    assert refunds == []


def test_compound_deferred_step_resumes_rest(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    add_user(UID, "ali")
    seed_channel(added_by=UID)
    executed = []

    async def fake_dispatch(update, context):
        plan = context.user_data.get("ai_plan") or {}
        if plan.get("action") == "compound":
            # Run the real compound loop for the resumed plan.
            return await real_dispatch(update, context)
        executed.append(plan.get("action"))
        if plan.get("action") == "defer_step":
            context.user_data["ai_plan"] = plan
            context.user_data["state"] = "ai_when"
        else:
            context.user_data.pop("ai_plan", None)
            context.user_data.pop("state", None)
        context.user_data["ai_execute_failed"] = False

    real_dispatch = bot._ai_execute_dispatch
    monkeypatch.setattr(bot, "_ai_execute_dispatch", fake_dispatch)
    context = ctx()
    context.user_data["ai_charge_receipt"] = {
        "credits": 2, "feature": "compound"}
    steps = [{"action": "defer_step"}, {"action": "second"}]
    bot._arm_ai_plan(context, {"action": "compound",
                               "steps": steps}, cost=0)
    # First pass: step 1 defers, step 2 must not run yet.
    asyncio.run(real_dispatch(make_update(), context))
    assert executed == ["defer_step"]
    assert context.user_data["ai_compound_remaining"] == [
        {"action": "second"}]
    assert "ai_charge_receipt" in context.user_data
    # Deferred step finishes: the rest resumes, receipt settles.
    context.user_data.pop("ai_plan", None)
    context.user_data.pop("state", None)
    asyncio.run(bot._after_deferred_ai(
        make_update(), context, failed=False))
    assert executed == ["defer_step", "second"]
    assert "ai_charge_receipt" not in context.user_data


# ------------------------------------------------------------- revive
def test_revive_bad_time_stays_frozen_and_spacing(
        tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    channel = seed_channel()
    bad = bot.make_post(channel, {"type": "text", "text": "bad"},
                        NOW - timedelta(hours=1), "", [], None, "",
                        created_by=OWNER)
    bad["scheduled_at"] = "not-a-time"
    bad["frozen"] = True
    bot.store.put("posts", bad["id"], bad)
    posts = []
    for i in range(2):
        post = bot.make_post(
            channel, {"type": "text", "text": f"p{i}"},
            NOW - timedelta(hours=2), "", [], None, "",
            created_by=OWNER)
        post["frozen"] = True
        bot.store.put("posts", post["id"], post)
        posts.append(post)
    asyncio.run(bot.publish_due(SimpleNamespace(bot=FakeBot())))
    assert bot.store.get("posts", bad["id"]).get("frozen") is True
    saved = [bot.store.get("posts", p["id"]) for p in posts]
    pending = [p for p in saved if p["status"] == "pending"]
    assert pending, "revived posts must not burst-publish together"
    for post in pending:
        assert not post.get("frozen")
        assert core.parse_iso(post["scheduled_at"]) > NOW


# ------------------------------------------------------------- alerts
def test_alert_label_handle_and_notify_cap(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    assert bot._alert_label({"x": 1}) == "بدون اسم"
    cleaned = bot._alert_label("a\nb\u202eevil")
    assert "\n" not in cleaned and "\u202e" not in cleaned
    assert bot._alert_handle("good_name") == " @good_name"
    assert bot._alert_handle("bad name\n@x") == ""
    fake = FakeBot()
    context = SimpleNamespace(bot=fake)
    asyncio.run(bot.notify_owners(
        fake, "تنبيه " + "x" * 9000, "test"))
    assert fake.sent and len(fake.sent[0][1]) <= 3500


# ------------------------------------------------- follower and staff
def test_viewer_channel_detail_view_only(tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    add_user(UID, "ali")
    seed_channel(staff=[{"user_id": UID, "rank": "viewer",
                         "name": "Ali"}])
    asyncio.run(bot.channel_detail(make_update(), ctx(), "ch_1"))
    data = callbacks(captured["markup"])
    assert not any(d.startswith(("ch_stats:", "jb:recheck:",
                                 "sched_ch:", "ch_pause:"))
                   for d in data)
    assert "مجدول" not in captured["text"]


def test_staff_canonical_channels_and_copy_targets(
        tmp_path, monkeypatch):
    captured = setup(tmp_path, monkeypatch)
    add_user(UID, "ali")
    seed_channel(staff=[{"user_id": UID, "rank": "editor",
                         "name": "Ali"}])
    seed_channel(cid="ch_dup", staff=[])
    seed_channel(cid="ch_2", chat_id=-1002, added_by=UID,
                 title="قناتي", username="@Mine")
    own = bot.ai_own_channels(UID)
    ids = [c["id"] for c in own]
    assert ids.count("ch_1") == 1 and "ch_dup" not in ids
    assert "ch_2" in ids
    # Viewer channel is never a copy target.
    seed_channel(cid="ch_3", chat_id=-1003, added_by=OWNER,
                 title="أخرى", username="@Other",
                 staff=[{"user_id": UID, "rank": "viewer"}])
    assert bot._copy_target_channel(UID, "ch_3") is None
    assert bot._copy_target_channel(UID, "ch_1") is not None
    post = {"id": "p1", "created_by": UID, "channel_doc": "ch_2",
            "content": {"type": "text", "text": "hi"},
            "status": "pending"}
    bot.store.put("posts", "p1", post)
    asyncio.run(bot.show_copy_to_channel(make_update(), ctx(), "p1"))
    data = callbacks(captured["markup"])
    assert not any("ch_3" in d for d in data)


def test_match_channel_by_id_and_username(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    channels = [seed_channel(),
                seed_channel(cid="ch_2", chat_id=-1002,
                             title="", username="")]
    assert bot.match_channels(channels, "ch_1")[0]["id"] == "ch_1"
    assert bot.match_channels(channels, "-1001")[0]["id"] == "ch_1"
    assert bot.match_channels(
        channels, "@testchan")[0]["id"] == "ch_1"
    assert bot.match_channels(
        channels, "https://t.me/TestChan")[0]["id"] == "ch_1"
    assert bot.match_channels(channels, "غير موجود") == []


# ---------------------------------------------------------- discussion
def test_protection_before_quick_reply_and_comment_count(
        tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    add_user(UID, "ali")
    seed_channel(chat_id=-2001, discussion_group_id=-3001)
    order = []

    async def fake_protection(B, update, context):
        order.append("protection")
        return True  # handled/deleted: nothing else may run

    monkeypatch.setattr(bot.jabal_actions, "on_group_message",
                        fake_protection)
    monkeypatch.setattr(
        bot, "record_discussion_comment",
        lambda msg: order.append("count"))
    fake = FakeBot()
    update = make_update(chat_id=-3001, chat_type="supergroup",
                         text="يا بوت السلام عليكم")
    asyncio.run(bot._on_message_inner(update, ctx(fake)))
    assert order == ["protection"]
    assert fake.sent == []


def test_discussion_comment_idempotent_and_linked(
        tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    seed_channel(discussion_group_id=-3001)
    reply = SimpleNamespace(
        is_automatic_forward=True, message_id=500,
        sender_chat=SimpleNamespace(id=-1001),
        forward_origin=SimpleNamespace(
            chat=SimpleNamespace(id=-1001), message_id=500))
    msg = SimpleNamespace(
        reply_to_message=reply, is_automatic_forward=False,
        message_id=42, text="تعليق",
        chat=SimpleNamespace(id=-3001, type="supergroup"),
        from_user=SimpleNamespace(id=11, first_name="سالم",
                                  username="salem"))
    assert bot.record_discussion_comment(msg) is True
    assert bot.record_discussion_comment(msg) is False
    assert bot.store.get("comments", "-1001_500")["count"] == 1
    msg.chat = SimpleNamespace(id=-9999, type="supergroup")
    msg.message_id = 43
    assert bot.record_discussion_comment(msg) is False
    assert bot.store.get("comments", "-1001_500")["count"] == 1


# --------------------------------------------------------------- cache
def test_cache_copy_boundaries_and_snapshot_ttl(
        tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    add_user(UID, "ali")
    doc = bot._tap_get("users", UID)
    doc["first_name"] = "MUTATED"
    assert bot._tap_get("users", UID)["first_name"] != "MUTATED"
    controls = bot.owner_controls()
    controls["maintenance"] = True
    assert bot.owner_controls()["maintenance"] is False
    context = ctx()
    tracked, _ = bot.track_user(make_update(), context)
    tracked["first_name"] = "MUTATED"
    tracked["settings"]["language"] = "xx"
    again, _ = bot.track_user(make_update(), context)
    assert again["first_name"] != "MUTATED"
    assert again["settings"].get("language") != "xx"
    # Stale owner snapshot is not served past its TTL.
    bot._OWNER_SNAPSHOT.update({
        "at": 0.0, "store": bot.store,
        "data": {"dashboard": {"stale": True}, "users": ["stale"]}})
    assert bot.owner_dashboard_data() != {"stale": True}
    assert bot.owner_users_data() != ["stale"]
    bot._OWNER_SNAPSHOT.update({"at": 0.0, "data": None,
                                "store": None})
