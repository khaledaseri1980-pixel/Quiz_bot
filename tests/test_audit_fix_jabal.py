"""Audit fixes in jabal_actions: ban shield, publish stops,
control-group promotion, forged callback ints, image-ad credit
reservation, ad-market pagination/price rejection."""
import asyncio
import os
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import jabal_actions as jb
from test_jabal_actions import FakeBot, FakeStore, channel, make_B


def run(coro):
    return asyncio.run(coro)


def make_env(store=None, bot=None, uid=10, username="actor"):
    store = store or FakeStore()
    B = make_B(store)
    rendered = []

    async def render(update, context, text, reply_markup=None):
        rendered.append((text, reply_markup))

    async def deny(update, context):
        rendered.append(("DENY", None))

    B.render = render
    B.deny = deny
    B.is_banned = lambda _uid: False
    bot = bot or FakeBot()
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=uid, username=username),
        effective_chat=SimpleNamespace(id=uid), message=None)
    context = SimpleNamespace(bot=bot, user_data={})
    return B, store, bot, update, context, rendered


def staff(*entries):
    return [{"user_id": uid, "rank": rank, "access_ok": True,
             "username": uname}
            for uid, rank, uname in entries]


def admin_in(*chat_ids, uid=10):
    """Guard fixture, explicit: the actor is a real Telegram
    admin with posting permission in each named chat, as
    verify_actor_fresh demands for sensitive actions. Targets
    not listed stay plain members (FakeBot default), and are
    named explicitly where the test is about a plain member."""
    return {(chat_id, uid): ("administrator", True)
            for chat_id in chat_ids}


# ------------------------------------------------------------- (1) ban
def test_global_ban_shield_blocks_owner_botowner_self_staff_admin():
    for target in (10, 1, 20, 21, 30):
        store = FakeStore()
        channel(store, discussion_group_id=-2002, staff=staff(
            (20, "manager", "mgr"), (21, "supervisor", "sup"),
            (22, "editor", "ed")))
        bot = FakeBot({**admin_in(-1001),
                       (-1001, 30): ("administrator", True)})
        B, store, bot, update, context, _ = make_env(store, bot)
        run(jb.do_global_ban(B, update, context, target_id=target))
        assert bot.banned == [], target
        assert store.list("blacklist") == [], target


def test_global_ban_shield_username_and_plain_member_allowed():
    store = FakeStore()
    channel(store, discussion_group_id=-2002, staff=staff(
        (20, "manager", "mgr")))
    bot = FakeBot({**admin_in(-1001),
                   (-1001, 99): ("member", None),
                   (-2002, 99): ("member", None)})
    B, store, bot, update, context, _ = make_env(store, bot)
    run(jb.do_global_ban(B, update, context, username="@mgr"))
    assert store.list("blacklist") == []
    # Plain member: banned from channel + discussion, entry stored.
    run(jb.do_global_ban(B, update, context, target_id=99))
    assert bot.banned == [(-1001, 99), (-2002, 99)]
    assert store.list("blacklist")[0]["target_id"] == 99
    # Editor (lower rank, not a Telegram admin) is bannable.
    store2 = FakeStore()
    channel(store2, staff=staff((22, "editor", "ed")))
    bot2 = FakeBot({**admin_in(-1001),
                    (-1001, 22): ("member", None)})
    B2, store2, bot2, update2, context2, _ = make_env(
        store2, bot2)
    run(jb.do_global_ban(B2, update2, context2, target_id=22))
    assert bot2.banned == [(-1001, 22)]


def test_multi_ban_shield_manager_actor():
    # Actor 20 is manager on owner 10's channel.
    for target in (10, 20, 21, 23, 1):
        store = FakeStore()
        channel(store, discussion_group_id=-2002, staff=staff(
            (20, "manager", "mgr"), (21, "supervisor", "sup"),
            (23, "manager", "mgr2")))
        bot = FakeBot({**admin_in(-1001, uid=20),
                       (-2002, 21): ("administrator", None)})
        B, store, bot, update, context, _ = make_env(
            store, bot, uid=20)
        context.user_data["jb_multi_pending"] = {
            "action": "ban", "target_id": target,
            "channels": ["ch1"]}
        run(jb.multi_execute(B, update, context))
        assert bot.banned == [], target
        assert store.list("blacklist") == [], target
    # Plain member goes through on channel + discussion.
    store = FakeStore()
    channel(store, discussion_group_id=-2002, staff=staff(
        (20, "manager", "mgr")))
    bot = FakeBot({**admin_in(-1001, uid=20),
                   (-1001, 99): ("member", None),
                   (-2002, 99): ("member", None)})
    B, store, bot, update, context, _ = make_env(
        store, bot, uid=20)
    context.user_data["jb_multi_pending"] = {
        "action": "ban", "target_id": 99, "channels": ["ch1"]}
    run(jb.multi_execute(B, update, context))
    assert bot.banned == [(-1001, 99), (-2002, 99)]
    assert store.list("blacklist")


def test_ban_preview_shield_sets_no_pending():
    store = FakeStore()
    channel(store, staff=staff((20, "manager", "mgr")))
    B, store, bot, update, context, rendered = make_env(
        store, FakeBot(admin_in(-1001)))
    run(jb.ban_preview(B, update, context, 20))
    assert "jb_ban_target" not in context.user_data
    assert rendered and "مشرف" in rendered[-1][0]


# ------------------------------------------------- (2) publish stops
def test_publish_rules_respects_all_stops():
    for kw in ({"paused": True}, {"emergency_stopped": True},
               {"owner_access_ok": False},
               {"bot_access_ok": False}):
        store = FakeStore()
        channel(store, **kw)
        B, store, bot, update, context, _ = make_env(
            store, FakeBot(admin_in(-1001)))
        run(jb.publish_rules(B, update, context, "ch1"))
        assert bot.sent == [], kw
    # Owner emergency-stopped as a user stops his channel too.
    store = FakeStore()
    channel(store)
    store.put("users", "10", {"id": "10", "user_id": 10,
                              "emergency_stopped_user": True})
    B, store, bot, update, context, _ = make_env(
        store, FakeBot(admin_in(-1001)))
    run(jb.publish_rules(B, update, context, "ch1"))
    assert bot.sent == []
    # Unstopped channel publishes.
    store = FakeStore()
    channel(store)
    B, store, bot, update, context, _ = make_env(
        store, FakeBot(admin_in(-1001)))
    run(jb.publish_rules(B, update, context, "ch1"))
    assert bot.sent and bot.sent[0][0] == -1001


def test_multi_announce_skips_stopped_and_resume_keeps_emergency():
    store = FakeStore()
    channel(store, "ch1", -1001, title="شغالة")
    channel(store, "ch2", -1002, title="موقوفة", paused=True)
    channel(store, "ch3", -1003, title="طارئة",
            emergency_stopped=True, paused=True)
    B, store, bot, update, context, rendered = make_env(
        store, FakeBot(admin_in(-1001, -1002, -1003)))
    context.user_data["jb_multi_pending"] = {
        "action": "announce", "text": "إعلان",
        "channels": ["ch1", "ch2", "ch3"]}
    run(jb.multi_execute(B, update, context))
    assert [chat for chat, _ in bot.sent] == [-1001]
    assert "موقوفة" in rendered[-1][0]
    # Resume clears the ordinary pause but not the emergency stop.
    context.user_data["jb_multi_pending"] = {
        "action": "resume", "channels": ["ch2", "ch3"]}
    run(jb.multi_execute(B, update, context))
    assert store.get("channels", "ch2")["paused"] is False
    assert store.get("channels", "ch3")["paused"] is True
    assert store.get("channels", "ch3")["emergency_stopped"]


# ------------------------------------------- (3) control-group ranks
def control_env(store, bot, text, uid=10):
    B, store, bot, update, context, rendered = make_env(
        store, bot, uid=uid)
    store.put("users", str(uid), {
        "id": str(uid), "user_id": uid,
        "control_group_id": -3000})
    msg = SimpleNamespace(
        text=text, caption="", entities=[], caption_entities=[],
        chat=SimpleNamespace(id=-3000), message_id=5,
        from_user=update.effective_user, new_chat_members=[],
        is_automatic_forward=False, photo=None)
    update.message = msg
    return B, update, context


def test_control_promote_all_channels_and_manager_stays():
    store = FakeStore()
    channel(store, "ch1", -1001, staff=staff(
        (20, "supervisor", "sup"), (21, "manager", "mgr")))
    channel(store, "ch2", -1002, staff=staff(
        (20, "supervisor", "sup"), (21, "manager", "mgr")))
    bot = FakeBot({**admin_in(-1001, -1002),
                   **admin_in(-1001, -1002, uid=20),
                   **admin_in(-1001, -1002, uid=21)})
    B, update, context = control_env(store, bot, "رقي 20")
    assert run(jb.on_group_message(B, update, context)) is True
    for doc_id in ("ch1", "ch2"):
        ranks = {e["user_id"]: e["rank"]
                 for e in store.get("channels", doc_id)["staff"]}
        assert ranks[20] == "manager", doc_id  # supervisor -> mgr
    # Promoting a manager keeps manager (never demotes to sup.).
    B, update, context = control_env(store, bot, "رقي 21")
    assert run(jb.on_group_message(B, update, context)) is True
    for doc_id in ("ch1", "ch2"):
        ranks = {e["user_id"]: e["rank"]
                 for e in store.get("channels", doc_id)["staff"]}
        assert ranks[21] == "manager", doc_id


def test_control_promote_editor_needs_verified_admin_per_channel():
    store = FakeStore()
    channel(store, "ch1", -1001, staff=staff((22, "editor", "ed")))
    channel(store, "ch2", -1002, staff=staff((22, "editor", "ed")))
    # Actor verified in both; target admin in ch1 only and a
    # plain member in ch2.
    bot = FakeBot({**admin_in(-1001, -1002),
                   (-1001, 22): ("administrator", True),
                   (-1002, 22): ("member", None)})
    B, update, context = control_env(store, bot, "رقي 22")
    assert run(jb.on_group_message(B, update, context)) is True
    rank1 = store.get("channels", "ch1")["staff"][0]["rank"]
    rank2 = store.get("channels", "ch2")["staff"][0]["rank"]
    assert rank1 == "supervisor"
    assert rank2 == "editor"  # unverified there: untouched
    assert any("ما رقّيته" in text for _, text in bot.sent)


# ------------------------------------------------ (4) forged buttons
def test_forged_callback_ints_rejected_quietly():
    store = FakeStore()
    channel(store, discussion_group_id=-2002,
            banned_words=["spam"], trusted_members=["55"],
            link_block=["evil.example"],
            staff=staff((20, "manager", "mgr")))
    B, store, bot, update, context, _ = make_env(
        store, FakeBot(admin_in(-1001)))
    forged = [
        "jb:staff_del:ch1:abc",
        "jb:staff_del:ch1:" + "9" * 5000,
        "jb:staff_del:ch1:²",
        "jb:list_del:ch1:link_block:²",
        "jb:list_del:ch1:link_block:" + "9" * 5000,
        "jb:rep_del:abc:xyz",
        "jb:rep_ban:abc:xyz",
        "jb:rep_ban_do:-2002:²",
        "jb:words_del:ch1:banned_words:²",
        "jb:trusted_del:ch1:²",
        "jb:restrict:ch1:abc:xyz",
        "jb:ads_browse:ch1:²",
    ]
    for data in forged:
        run(jb.on_callback(B, update, context, data))  # no raise
    ch = store.get("channels", "ch1")
    assert [e["user_id"] for e in ch["staff"]] == [20]
    assert ch["banned_words"] == ["spam"]
    assert ch["trusted_members"] == ["55"]
    assert ch["link_block"] == ["evil.example"]
    assert bot.banned == [] and bot.deleted == []
    assert jb._cb_int("²") is None
    assert jb._cb_int("9" * 5000) is None
    assert jb._cb_int("-100123") == -100123
    assert jb.parse_ban_target("²" * 3) == (None, "")
    assert jb.parse_ban_target("9" * 5000) == (None, "")


# --------------------------------------------- (5) image-ad reserve
class PhotoBot(FakeBot):
    async def get_file(self, file_id):
        async def download():
            return bytearray(b"jpeg-bytes")
        return SimpleNamespace(download_as_bytearray=download)


def photo_update(uid=99, chat_id=-2002, message_id=7):
    msg = SimpleNamespace(
        text="", caption="",
        from_user=SimpleNamespace(id=uid, username="spammer"),
        chat=SimpleNamespace(id=chat_id), message_id=message_id,
        photo=[SimpleNamespace(file_id="f1", file_size=1000)])
    update = SimpleNamespace(
        effective_user=msg.from_user,
        effective_chat=SimpleNamespace(id=chat_id), message=msg)
    return update, msg


def test_image_scan_atomic_reserve_parallel_one_credit():
    store = FakeStore()
    ch1 = channel(store, "ch1", -1001, discussion_group_id=-2002)
    ch2 = channel(store, "ch2", -1002, discussion_group_id=-2003)
    B, store, bot, _, _, _ = make_env(store, PhotoBot())
    state = {"balance": 1, "reserved": 0, "daily": 0,
             "calls": 0, "recorded": 0}
    import asyncio as _a
    lock = _a.Lock()

    async def reserve(kind, uid, amount, available):
        async with lock:
            avail = available() if callable(available) else available
            if avail is not None and amount > avail:
                return False
            state["reserved"] += amount
            return True

    B._reserve = reserve
    B._release = lambda kind, uid, amount: state.update(
        reserved=max(0, state["reserved"] - amount))
    B.ai_credits_remaining = lambda uid: (
        state["balance"] - state["reserved"])
    def reserve_daily(uid):
        if state["daily"] >= 1:
            return False
        state["daily"] += 1
        return True
    B.ai_reserve_daily = reserve_daily
    def record(uid, credits=1, feature="", count_daily=True):
        state["recorded"] += credits
        state["balance"] -= credits
    B.ai_record_request = record
    B.ai_record_attempt = lambda *a, **k: None

    def classifier(image, caption=""):
        state["calls"] += 1
        time.sleep(0.05)
        return {"verdict": "innocent", "confidence": 90}
    B.image_ad_classifier = classifier

    async def both():
        u1, m1 = photo_update(message_id=7)
        u2, m2 = photo_update(chat_id=-2003, message_id=8)
        ctx = SimpleNamespace(bot=bot, user_data={})
        await _a.gather(
            jb.scan_suspected_ad_photo(B, u1, ctx, ch1, m1),
            jb.scan_suspected_ad_photo(B, u2, ctx, ch2, m2))
    run(both())
    assert state["calls"] == 1          # only one reached Gemini
    assert state["recorded"] == 1
    assert state["reserved"] == 0       # reservation released
    assert state["daily"] == 1


def test_image_scan_daily_reserve_failure_releases_credit():
    store = FakeStore()
    ch = channel(store, discussion_group_id=-2002)
    B, store, bot, _, _, _ = make_env(store, PhotoBot())
    state = {"reserved": 0, "calls": 0}

    async def reserve(kind, uid, amount, available):
        state["reserved"] += amount
        return True
    B._reserve = reserve
    B._release = lambda kind, uid, amount: state.update(
        reserved=max(0, state["reserved"] - amount))
    B.ai_credits_remaining = lambda uid: 5
    B.ai_reserve_daily = lambda uid: False  # daily cap reached
    B.image_ad_classifier = lambda image, caption="": (
        state.update(calls=state["calls"] + 1))
    update, msg = photo_update()
    ctx = SimpleNamespace(bot=bot, user_data={})
    assert run(jb.scan_suspected_ad_photo(
        B, update, ctx, ch, msg)) is False
    assert state["calls"] == 0
    assert state["reserved"] == 0


def test_image_scan_fallback_owner_lock_serializes():
    store = FakeStore()
    ch1 = channel(store, "ch1", -1001, discussion_group_id=-2002)
    ch2 = channel(store, "ch2", -1002, discussion_group_id=-2003)
    B, store, bot, _, _, _ = make_env(store, PhotoBot())
    state = {"balance": 1, "calls": 0}
    B.ai_credits_remaining = lambda uid: state["balance"]
    B.ai_record_request = lambda uid, credits=1, feature="": (
        state.update(balance=state["balance"] - credits))
    def classifier(image, caption=""):
        state["calls"] += 1
        time.sleep(0.05)
        return {"verdict": "innocent", "confidence": 90}
    B.image_ad_classifier = classifier

    async def both():
        u1, m1 = photo_update(message_id=7)
        u2, m2 = photo_update(chat_id=-2003, message_id=8)
        ctx = SimpleNamespace(bot=bot, user_data={})
        await asyncio.gather(
            jb.scan_suspected_ad_photo(B, u1, ctx, ch1, m1),
            jb.scan_suspected_ad_photo(B, u2, ctx, ch2, m2))
    run(both())
    assert state["calls"] == 1
    assert state["balance"] == 0


# ---------------------------------------------------- (6) ad market
def test_ads_browse_pagination_and_button_cap():
    store = FakeStore()
    channel(store, "mine", -1000, owner=10)
    for i in range(25):
        channel(store, f"ch{i}", -2000 - i, owner=100 + i,
                title=f"قناة {i:02d}",
                ad_offer={"enabled": True, "price": 100,
                          "days": 3, "types": ""})
    # Giant stored price never listed.
    channel(store, "giant", -3000, owner=999, title="عملاقة",
            ad_offer={"enabled": True, "price": 10 ** 12,
                      "days": 3, "types": ""})
    B, store, bot, update, context, rendered = make_env(store)
    run(jb.on_callback(B, update, context, "jb:ads_browse:mine:0"))
    text, markup = rendered[-1]
    rows = markup.inline_keyboard
    offer_rows = [r for r in rows
                  if r[0].callback_data.startswith("jb:ads_buy:")]
    assert len(offer_rows) == jb.ADS_BROWSE_PAGE_SIZE
    assert len(rows) <= jb.ADS_BROWSE_PAGE_SIZE + 2  # nav + back
    assert "الصفحة 1 من 3" in text and "العروض: 25" in text
    assert any(r[0].callback_data == "jb:ads_browse:mine:1"
               for r in rows)
    run(jb.on_callback(B, update, context, "jb:ads_browse:mine:2"))
    text, markup = rendered[-1]
    offer_rows = [r for r in markup.inline_keyboard
                  if r[0].callback_data.startswith("jb:ads_buy:")]
    assert len(offer_rows) == 5
    assert "الصفحة 3 من 3" in text
    # Forged page clamps quietly to a real page.
    run(jb.on_callback(B, update, context,
                       "jb:ads_browse:mine:999999"))
    assert "الصفحة 3 من 3" in rendered[-1][0]


def test_ads_offer_giant_price_rejected_not_clamped():
    store = FakeStore()
    channel(store, ad_offer={"enabled": True, "price": 100,
                             "days": 3, "types": "تقنية"})
    B, store, bot, update, context, rendered = make_env(
        store, FakeBot(admin_in(-1001)))
    for bad in ("999999999999 3 تقنية", "100001 3", "5 3",
                "100 31", "9" * 5000 + " 3"):
        context.user_data.update(
            {"state": "jb_ads_offer", "jb_channel": "ch1"})
        run(jb.on_state(B, update, context, "jb_ads_offer", bad))
        offer = store.get("channels", "ch1")["ad_offer"]
        assert offer["price"] == 100 and offer["days"] == 3, bad
    assert any("رفضت العرض" in text for _, text in bot.sent)
    # Valid offer still accepted at the cap.
    context.user_data.update(
        {"state": "jb_ads_offer", "jb_channel": "ch1"})
    run(jb.on_state(B, update, context, "jb_ads_offer",
                    "100000 30 تقنية"))
    offer = store.get("channels", "ch1")["ad_offer"]
    assert offer == {"enabled": True, "price": 100000,
                     "days": 30, "types": "تقنية"}
