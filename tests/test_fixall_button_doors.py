"""Fix-all button-door limits (full-audit-1): duplicate channel
names, filtered redistribution, compound/wizard paging+search,
multi-channel media/free times, conditional cancel/expiry,
deferred vacation, group member by name/username+reason,
owner missed-sentence search/teach, honest story."""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
import button_doors as bd
import core
import test_button_doors as tb

FakeStore, make_B, channel, post = (
    tb.FakeStore, tb.make_B, tb.channel, tb.post)
upd, ctx, buttons, wiz = tb.upd, tb.ctx, tb.buttons, tb.wiz


def run(coro):
    return asyncio.run(coro)


def last_buttons(B):
    markup = B.rendered[-1][1]
    return [(b.text, b.callback_data)
            for row in markup.inline_keyboard for b in row] \
        if markup else []


def test_duplicate_channel_names_disambiguated_by_username():
    store = FakeStore()
    channel(store, "ch1", title="أخبار", username="@news_one")
    channel(store, "ch2", chat_id=-1002, title="أخبار",
            username="@news_two")
    channel(store, "ch3", chat_id=-1003, title="رياضة",
            username="@sport")
    B = make_B(store)
    c = ctx()
    run(bd.on_callback(B, upd(), c, "bd:flow:write_post"))
    run(bd.on_state(B, upd(), c, "موضوع"))
    labels = [t for t, _d in last_buttons(B)]
    assert "أخبار (@news_one)" in labels
    assert "أخبار (@news_two)" in labels
    assert "رياضة" in labels  # unique title stays clean
    run(bd.on_callback(B, upd(), c, wiz(c, "chan", "ch2")))
    assert c.user_data["bd"]["vals"]["channel_id"] == "ch2"
    assert c.user_data["bd"]["vals"]["channel"] == \
        "أخبار (@news_two)"
    run(bd.on_callback(B, upd(), c, wiz(c, "val", "بكرة 8 مساءً")))
    run(bd.on_callback(B, upd(), c, wiz(c, "val", "")))
    assert "@news_two" in B.requests[0]
    # A forged channel id (another user's) never advances.
    channel(store, "other", owner=99, title="غيري")
    c2 = ctx()
    run(bd.on_callback(B, upd(), c2, "bd:flow:write_post"))
    run(bd.on_state(B, upd(), c2, "موضوع"))
    step = c2.user_data["bd"]["step"]
    run(bd.on_callback(B, upd(), c2, wiz(c2, "chan", "other")))
    assert c2.user_data["bd"]["step"] == step
    assert not B.requests[1:]


def test_redistribute_filtered_by_channel_only():
    store = FakeStore()
    channel(store)
    channel(store, "ch2", chat_id=-1002, title="ثانية")
    for i in range(3):
        post(store, f"a{i}", hours=24 + i, channel_doc="ch1")
    post(store, "b0", hours=30, channel_doc="ch2")
    before_b = store.get("posts", "b0")["scheduled_at"]
    B = make_B(store)
    c = ctx()
    c.user_data["bd_filter"] = {"channel": "ch1"}
    run(bd.on_callback(B, upd(), c, "bd:redist"))
    assert any(d == "bd:redistscope:filter"
               for _t, d in last_buttons(B))
    run(bd.on_callback(B, upd(), c, "bd:redistscope:filter"))
    run(bd.on_callback(B, upd(), c, "bd:redist:2"))
    run(bd.on_callback(B, upd(), c, "bd:redisthour:2:20"))
    assert "غير المطابق لا يتحرك" in B.rendered[-1][0]
    token = c.user_data["bd_sel"]["token"]
    assert set(c.user_data["bd_sel"]["ids"]) == {"a0", "a1", "a2"}
    run(bd.on_callback(B, upd(), c, f"bd:seldo:{token}"))
    assert store.get("posts", "b0")["scheduled_at"] == before_b
    times = sorted(store.get("posts", f"a{i}")["scheduled_at"]
                   for i in range(3))
    assert len(set(times)) == 3
    # Old confirm cannot rerun.
    run(bd.on_callback(B, upd(), c, f"bd:seldo:{token}"))
    assert sorted(store.get("posts", f"a{i}")["scheduled_at"]
                  for i in range(3)) == times


def test_filter_screen_redistribute_matching():
    store = FakeStore()
    channel(store)
    post(store, "p1", text="فيه كلمة هدف", hours=24)
    post(store, "p2", text="ثاني", hours=48)
    B = make_B(store)
    c = ctx()
    c.user_data["bd_filter"] = {"word": "هدف"}
    run(bd.on_callback(B, upd(), c, "bd:filter"))
    assert any(d == "bd:selact:redist" for _t, d in last_buttons(B))
    run(bd.on_callback(B, upd(), c, "bd:selact:redist"))
    run(bd.on_callback(B, upd(), c, "bd:selredist:custom"))
    run(bd.on_state(B, upd(), c, "3"))
    run(bd.on_callback(B, upd(), c, "bd:selredisthour:3:20"))
    assert c.user_data["bd_sel"]["ids"] == ["p1"]
    assert c.user_data["bd_sel"]["days"] == 3


def test_compound_paging_and_search_past_20_posts_30_channels():
    store = FakeStore()
    channel(store)
    for i in range(1, 26):
        post(store, f"p{i}", text=f"منشور {i}" + (
            " هدف" if i == 25 else ""), hours=24 + i)
    B = make_B(store)
    c = ctx()
    run(bd.on_callback(B, upd(), c, "bd:compound"))
    run(bd.on_callback(B, upd(), c, "bd:cmpadd"))
    run(bd.on_callback(B, upd(), c, "bd:cmptype:delete"))
    datas = [d for _t, d in last_buttons(B)]
    assert "bd:cmppost:p25" not in datas
    assert "bd:cmppage:delete:2" not in datas  # next is page 1
    run(bd.on_callback(B, upd(), c, "bd:cmppage:delete:2"))
    assert "bd:cmppost:p25" in [d for _t, d in last_buttons(B)]
    run(bd.on_callback(B, upd(), c, "bd:cmpsearch"))
    run(bd.on_state(B, upd(), c, "هدف"))
    datas = [d for _t, d in last_buttons(B)]
    assert datas.count("bd:cmppost:p25") == 1
    assert "bd:cmppost:p1" not in datas
    # Channels past 30.
    for i in range(2, 36):
        channel(store, f"ch{i}", chat_id=-1000 - i,
                title=f"قناة {i}", username=f"@chan{i}")
    c2 = ctx()
    run(bd.on_callback(B, upd(), c2, "bd:compound"))
    run(bd.on_callback(B, upd(), c2, "bd:cmpadd"))
    run(bd.on_callback(B, upd(), c2, "bd:cmptype:pause"))
    run(bd.on_callback(B, upd(), c2, "bd:cmpsearch"))
    run(bd.on_state(B, upd(), c2, "@chan35"))
    assert "bd:cmpchan:ch35" in [d for _t, d in last_buttons(B)]


def test_wizard_post_and_channel_paging_search():
    store = FakeStore()
    channel(store)
    for i in range(1, 24):
        post(store, f"p{i}", text=f"نص {i}", hours=24 + i)
    B = make_B(store)
    c = ctx()
    run(bd.on_callback(B, upd(), c, "bd:flow:review_post"))
    run(bd.on_callback(B, upd(), c, wiz(c, "wpage", "2")))
    assert any(d.endswith(":23") for _t, d in last_buttons(B))
    run(bd.on_callback(B, upd(), c, wiz(c, "wsearch")))
    run(bd.on_state(B, upd(), c, "نص 23"))
    run(bd.on_callback(B, upd(), c, wiz(c, "val", "23")))
    assert "رقم 23" in B.requests[0]
    # Forged position past the list does not advance.
    c2 = ctx()
    run(bd.on_callback(B, upd(), c2, "bd:flow:review_post"))
    run(bd.on_callback(B, upd(), c2, wiz(c2, "val", "999")))
    assert c2.user_data.get("bd")


def test_multi_media_and_free_time_per_channel():
    store = FakeStore()
    channel(store, "ch1", title="أخبار", username="@n1")
    channel(store, "ch2", chat_id=-1002, title="أخبار",
            username="@n2")
    B = make_B(store)
    c = ctx()
    run(bd.on_callback(B, upd(), c, "bd:multi"))
    run(bd.on_callback(B, upd(), c, "bd:multimedia"))
    run(bd.on_callback(B, upd(), c, "bd:multitext"))
    run(bd.on_state(B, upd(), c, "وصف أساسي"))
    run(bd.on_callback(B, upd(), c, "bd:multichan:ch1"))
    run(bd.on_callback(B, upd(), c, "bd:multichan:ch2"))
    run(bd.on_callback(B, upd(), c, "bd:multinext"))
    run(bd.on_callback(B, upd(), c, "bd:multisame"))
    run(bd.on_callback(B, upd(), c, "bd:multitimecustom"))
    run(bd.on_state(B, upd(), c, "بكرة 8:30 مساءً"))
    run(bd.on_callback(B, upd(), c, "bd:multidiff"))
    run(bd.on_state(B, upd(), c, "وصف ثانٍ"))
    run(bd.on_callback(B, upd(), c, "bd:multitime:بعد ساعة"))
    assert "وسائط واحدة" in B.rendered[-1][0]
    token = c.user_data["bd_multi"]["token"]
    run(bd.on_callback(B, upd(), c, f"bd:multido:{token}"))
    assert c.user_data["state"] == "ai_photo_wait"
    request = c.user_data["bd_media_request"]
    assert "@n1" in request and "@n2" in request
    assert "وصف أساسي" in request and "وصف ثانٍ" in request
    assert "8:30" in request
    # Old confirm cannot re-arm the media wait.
    c.user_data.pop("bd_media_request")
    c.user_data.pop("state")
    run(bd.on_callback(B, upd(), c, f"bd:multido:{token}"))
    assert "bd_media_request" not in c.user_data


def test_multi_text_free_time_exact():
    store = FakeStore()
    channel(store)
    B = make_B(store)
    c = ctx()
    run(bd.on_callback(B, upd(), c, "bd:multi"))
    run(bd.on_callback(B, upd(), c, "bd:multitext"))
    run(bd.on_state(B, upd(), c, "نص"))
    run(bd.on_callback(B, upd(), c, "bd:multichan:ch1"))
    run(bd.on_callback(B, upd(), c, "bd:multinext"))
    run(bd.on_callback(B, upd(), c, "bd:multisame"))
    run(bd.on_callback(B, upd(), c, "bd:multitimecustom"))
    run(bd.on_state(B, upd(), c, "وقت غلط"))
    assert c.user_data.get("state") == "bd_input"  # re-asked
    run(bd.on_state(B, upd(), c, "بكرة 8:30 مساءً"))
    token = c.user_data["bd_multi"]["token"]
    run(bd.on_callback(B, upd(), c, f"bd:multido:{token}"))
    posts = store.list("posts")
    assert len(posts) == 1
    when = core.parse_iso(posts[0]["scheduled_at"]).astimezone(
        core.tz("Asia/Riyadh"))
    assert (when.hour, when.minute) == (20, 30)


def _waiting_store():
    store = FakeStore()
    channel(store)
    store.put("conditional_posts", "cond_1", {
        "id": "cond_1", "user_id": 10, "channel_doc": "ch1",
        "channel_title": "قناتي", "text": "وصلنا", "threshold": 1000,
        "status": "waiting", "created_at": "2027-01-01"})
    store.put("conditional_posts", "cond_2", {
        "id": "cond_2", "user_id": 10, "channel_doc": "ch1",
        "channel_title": "قناتي", "status": "waiting",
        "options": [{"label": "فوز", "text": "فزنا"},
                    {"label": "خسارة", "text": "خسرنا"}],
        "created_at": "2027-01-01"})
    store.put("conditional_posts", "cond_other", {
        "id": "cond_other", "user_id": 99, "channel_doc": "ch1",
        "channel_title": "قناتي", "text": "غيري", "threshold": 5,
        "status": "waiting", "created_at": "2027-01-01"})
    store.put("milestones", "mile_ch1", {
        "id": "mile_ch1", "user_id": 10, "channel_doc": "ch1",
        "channel_title": "قناتي", "step": 100, "text": "احتفال",
        "next_at": 100, "status": "active",
        "created_at": "2027-01-01"})
    return store


def test_waiting_cancel_expiry_pause_and_isolation():
    store = _waiting_store()
    B = make_B(store)
    c = ctx()
    run(bd.on_callback(B, upd(), c, "bd:waiting"))
    datas = [d for _t, d in last_buttons(B)]
    assert "bd:waititem:cond:cond_1" in datas
    assert "bd:waititem:two:cond_2" in datas
    assert "bd:waititem:mile:mile_ch1" in datas
    assert not any("cond_other" in d for d in datas)
    # Expiry on the two-outcome post.
    run(bd.on_callback(B, upd(), c, "bd:waititem:two:cond_2"))
    run(bd.on_callback(B, upd(), c, "bd:waitexp:two:cond_2"))
    run(bd.on_callback(B, upd(), c, "bd:waitexpdo:two:cond_2:7"))
    assert store.get("conditional_posts", "cond_2")["expires_at"]
    # Cancel the conditional: two taps, token-bound.
    run(bd.on_callback(B, upd(), c, "bd:waititem:cond:cond_1"))
    token = c.user_data["bd_wait"]["token"]
    run(bd.on_callback(B, upd(), c, "bd:waitcancel:forged"))
    assert store.get("conditional_posts", "cond_1")["status"] == \
        "waiting"
    run(bd.on_callback(B, upd(), c, "bd:waititem:cond:cond_1"))
    token = c.user_data["bd_wait"]["token"]
    run(bd.on_callback(B, upd(), c, f"bd:waitcancel:{token}"))
    assert store.get("conditional_posts", "cond_1")["status"] == \
        "waiting"  # first tap only asks
    run(bd.on_callback(B, upd(), c, f"bd:waitcancel:{token}"))
    assert store.get("conditional_posts", "cond_1")["status"] == \
        "cancelled"
    # Celebration pause/resume; another user cannot touch it.
    run(bd.on_callback(B, upd(99), ctx(), "bd:waitpause:mile_ch1"))
    assert store.get("milestones", "mile_ch1")["status"] == "active"
    run(bd.on_callback(B, upd(), c, "bd:waitpause:mile_ch1"))
    assert store.get("milestones", "mile_ch1")["status"] == "paused"
    run(bd.on_callback(B, upd(), c, "bd:waitresume:mile_ch1"))
    assert store.get("milestones", "mile_ch1")["status"] == "active"
    # Expired conditional closes on sight.
    doc = store.get("conditional_posts", "cond_2")
    doc["expires_at"] = core.iso(
        datetime.now(timezone.utc) - timedelta(hours=1))
    store.put("conditional_posts", "cond_2", doc)
    run(bd.on_callback(B, upd(), c, "bd:waiting"))
    assert store.get("conditional_posts", "cond_2")["status"] == \
        "expired"


def test_vacation_deferred_start_in_request():
    store = FakeStore()
    channel(store)
    B = make_B(store)
    c = ctx()
    run(bd.on_callback(B, upd(), c, "bd:flow:vacation"))
    run(bd.on_callback(B, upd(), c, wiz(c, "chan", "ch1")))
    run(bd.on_callback(B, upd(), c,
                       wiz(c, "val", "الأسبوع القادم 8 مساءً")))
    run(bd.on_callback(B, upd(), c, wiz(c, "val", "14")))
    run(bd.on_callback(B, upd(), c, wiz(c, "val", "2")))
    assert "تبدأ الأسبوع القادم 8 مساءً" in B.requests[0]
    assert "14 أيام" in B.requests[0]


def test_group_member_username_reason_custom_duration():
    store = FakeStore()
    channel(store, "grp", chat_id=-2002, chat_type="supergroup",
            title="المجموعة", group_cmd_mode="both")
    store.put("users", "55", {"id": "55", "user_id": 55,
                              "username": "baduser",
                              "first_name": "مخالف"})
    B = make_B(store)
    bot = AsyncMock()
    bot.send_message = AsyncMock(
        return_value=SimpleNamespace(message_id=1))
    async def _member(chat_id, user_id):
        if user_id == 10:  # actor is a real Telegram admin
            return SimpleNamespace(
                status="administrator", can_post_messages=True,
                can_restrict_members=True)
        return SimpleNamespace(status="member",
                               can_post_messages=None)
    bot.get_chat_member = AsyncMock(side_effect=_member)
    bot.ban_chat_member = AsyncMock()
    c = ctx(bot=bot)
    run(bd.on_callback(B, upd(), c, "bd:group"))
    run(bd.on_callback(B, upd(), c, "bd:groupch:grp"))
    token = c.user_data["bd_group"]["token"]
    run(bd.on_callback(B, upd(), c, f"bd:groupact:{token}:ban"))
    run(bd.on_state(B, upd(), c, "@baduser"))
    assert c.user_data["bd_group"]["target_id"] == 55
    run(bd.on_callback(B, upd(), c, f"bd:groupdurcustom:{token}"))
    run(bd.on_state(B, upd(), c, "45 دقيقة"))
    assert c.user_data["bd_group"]["seconds"] == 2700
    run(bd.on_callback(B, upd(), c, f"bd:groupreason:{token}:type"))
    run(bd.on_state(B, upd(), c, "سبام 3 أيام"))
    # Reason cannot smuggle a second duration.
    assert "3" not in c.user_data["bd_group"]["reason"]
    assert "سبام" in B.rendered[-1][0]
    run(bd.on_callback(B, upd(), c, f"bd:groupdo:{token}"))
    bot.ban_chat_member.assert_awaited_once()
    # One-shot: old confirm runs nothing.
    run(bd.on_callback(B, upd(), c, f"bd:groupdo:{token}"))
    bot.ban_chat_member.assert_awaited_once()


def test_group_member_name_picker_and_unknown_honest():
    store = FakeStore()
    ch = channel(store, "grp", chat_id=-2002,
                 chat_type="supergroup", title="المجموعة",
                 group_cmd_mode="both")
    for uid_ in (61, 62):
        store.put("group_warnings", f"grp_{uid_}", {
            "id": f"grp_{uid_}", "channel_doc": "grp",
            "user_id": uid_, "count": 1})
        store.put("users", str(uid_), {
            "id": str(uid_), "user_id": uid_,
            "first_name": "محمد", "username": f"moh{uid_}"})
    B = make_B(store)
    hits, _kind = bd._resolve_group_member(B, ch, "محمد")
    assert {h["id"] for h in hits} == {61, 62}
    hits, _kind = bd._resolve_group_member(B, ch, "@moh61")
    assert [h["id"] for h in hits] == [61]
    c = ctx()
    run(bd.on_callback(B, upd(), c, "bd:groupch:grp"))
    token = c.user_data["bd_group"]["token"]
    run(bd.on_callback(B, upd(), c, f"bd:groupact:{token}:warn"))
    run(bd.on_state(B, upd(), c, "اسم مجهول تمامًا"))
    assert "ما يقدر يجيب قائمة أعضاء" in B.rendered[-1][0]
    assert bd._clean_group_reason("/حظر سبام دائم") == "حظر سبام"


def test_owner_misses_search_and_teach():
    store = FakeStore()
    store.put("ai_misses", "m1", {
        "id": "m1", "user_id": 42, "at": "2027-01-01",
        "text": "ودّه بعدين"})
    store.put("ai_misses", "m2", {
        "id": "m2", "user_id": 43, "at": "2027-01-02",
        "text": "شيء ثانٍ"})
    B = make_B(store)
    c = ctx()
    # Non-owner refused.
    run(bd.on_callback(B, upd(10), c, "bd:owner_miss_search"))
    assert B.rendered[-1][0] == "denied"
    run(bd.on_callback(B, upd(1), c, "bd:owner_misses"))
    run(bd.on_callback(B, upd(1), c, "bd:owner_miss_search"))
    run(bd.on_state(B, upd(1), c, "ودّه"))
    assert "ودّه بعدين" in B.rendered[-1][0]
    assert "شيء ثانٍ" not in B.rendered[-1][0]
    run(bd.on_callback(B, upd(1), c, "bd:owner_miss_teach:m1"))
    run(bd.on_state(B, upd(1), c, "أجل المنشور لبكرة"))
    doc = store.get("users", "42")
    assert doc["ai_shortcuts"]["ودّه بعدين"] == "أجل المنشور لبكرة"
    assert store.get("ai_misses", "m1")["taught_meaning"] == \
        "أجل المنشور لبكرة"
    assert store.get("users", "43") is None


def test_story_honest_explanation_and_pinned_alternative():
    store = FakeStore()
    channel(store)
    B = make_B(store)
    c = ctx()
    run(bd.on_callback(B, upd(), c, "bd:flow:story"))
    assert "ما يقدر البوت ينشره" in B.rendered[-1][0]
    assert "بلا خصم" in B.rendered[-1][0]
    assert not B.requests
    run(bd.on_callback(B, upd(), c, "bd:story_alt"))
    run(bd.on_state(B, upd(), c, "نص القصة"))
    run(bd.on_callback(B, upd(), c, "bd:storychan:ch1"))
    assert "وثبته فوق" in B.requests[0]
    assert "نص القصة" in B.requests[0]


def test_new_screens_back_and_no_emoji_buttons():
    store = _waiting_store()
    B = make_B(store)
    c = ctx()
    for data in ("bd:publish", "bd:waiting", "bd:flow:story",
                 "bd:redist", "bd:multi"):
        run(bd.on_callback(B, upd(), c, data))
        btns = last_buttons(B)
        assert any(t == "الرجوع" for t, _d in btns), data
        for text, _d in btns:
            assert text == core.strip_emojis(text), (data, text)
