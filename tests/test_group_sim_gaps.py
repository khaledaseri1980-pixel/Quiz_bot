"""Group-discussion simulation gaps (29/40): shortener subdomains,
bare domains, spaced schemes, tg/telegram.dog invites, inline
button links, tg://user mass mentions, homoglyph/Persian banned
words, impersonation, repost fingerprint, distributed flood."""
import asyncio
import hashlib
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import jabal_actions as jb
from test_jabal_actions import FakeBot, FakeStore, channel, make_B


def msg(text="", uid=99, username="spammer", **kw):
    doc = SimpleNamespace(
        text=text, caption=kw.pop("caption", ""),
        from_user=SimpleNamespace(
            id=uid, username=username,
            first_name=kw.pop("first_name", "عضو"),
            last_name=kw.pop("last_name", "")),
        entities=[], caption_entities=[],
        forward_origin=None, forward_from_chat=None,
        forward_from=None, photo=None, video=None, animation=None,
        document=None, sticker=None, voice=None, video_note=None,
        chat=SimpleNamespace(id=-2002), message_id=7,
        new_chat_members=[], reply_to_message=None,
        is_automatic_forward=False, sender_chat=None)
    for key, value in kw.items():
        setattr(doc, key, value)
    return doc


def base_ch(store=None, **kw):
    store = store or FakeStore()
    return channel(store, discussion_group_id=-2002,
                   protection_on=True, **kw), store


def verdict(ch, message):
    return jb.moderation_verdict(make_B(), ch, message)


def run_group(B, bot, message):
    update = SimpleNamespace(
        message=message, edited_message=None,
        effective_user=message.from_user,
        effective_chat=SimpleNamespace(id=-2002))
    context = SimpleNamespace(bot=bot, user_data={})
    return asyncio.run(jb.on_group_message(B, update, context))


# 1) www.bit.ly: shortener check via registrable domain
def test_shortener_subdomain_caught():
    ch, _ = base_ch(disguised_links=True)
    for text in ("https://www.bit.ly/abc",
                 "https://sub.tinyurl.com/abc",
                 "www.bit.ly/abc"):
        delete, reason = verdict(ch, msg(text))
        assert delete and reason == "disguised_link", text
    assert not verdict(ch, msg("https://example.com/page"))[0]


# 2) bare domain with no path, known TLD only
def test_bare_domain_no_path_lock_links():
    ch, _ = base_ch(lock_links=True)
    for text in ("زوروا evil-shop.com اليوم",
                 "evil.xyz", "sub.evil-shop.co"):
        delete, reason = verdict(ch, msg(text))
        assert delete and reason == "lock_links", text
    # Ordinary text stays ordinary: file names, versions, decimals.
    for text in ("الملف example.txt جاهز", "السعر 3.5 ريال",
                 "النسخة v1.2.3 نزلت", "شغل main.py",
                 "التقرير report.com.pdf",
                 "راسلني user@evil.com"):
        assert not verdict(ch, msg(text))[0], text
    # A plain bare domain is a link, not a disguise.
    ch2, _ = base_ch(disguised_links=True)
    assert not verdict(ch2, msg("evil-shop.com"))[0]
    # Allow-list still wins, including a path entry.
    ch3, _ = base_ch(lock_links=True,
                     link_allow=["evil-shop.com",
                                 "example.com/allowed"])
    assert not verdict(ch3, msg("evil-shop.com"))[0]
    assert not verdict(ch3, msg("example.com/allowed"))[0]
    assert verdict(ch3, msg("example.com/other"))[0]


# 3) spaced-out scheme
def test_spaced_scheme_disguised():
    ch, _ = base_ch(disguised_links=True)
    for text in ("h t t p s://evil.example/x",
                 "h t t p://evil.example",
                 "h t t p s : / / evil . example / x"):
        assert verdict(ch, msg(text))[0], text
    ch2, _ = base_ch(lock_links=True)
    assert verdict(ch2, msg("h t t p s://evil.example"))[0]
    assert not verdict(ch, msg("كلام عادي h t t p بلا رابط"))[0]


# 4) tg://join and telegram.dog invites
def test_tg_and_telegram_dog_invites():
    ch, _ = base_ch(invite_lock=True)
    for text in ("انضم tg://join?invite=AbCdEf",
                 "https://telegram.dog/+AbCdEf",
                 "telegram.dog/joinchat/xyz",
                 "https://t.me/+AbCdEf"):
        delete, reason = verdict(ch, msg(text))
        assert delete and reason == "invite_link", text
    # A plain channel link is not an invite.
    assert not verdict(ch, msg("https://telegram.dog/OtherChan"))[0]
    assert not verdict(ch, msg("tg://resolve?domain=Kahrabidia"))[0]


# 5) inline-button link under link lock
def test_inline_button_link_lock():
    btn = SimpleNamespace(url="https://evil.example/offer")
    with_btn = msg("عرض خاص", reply_markup=SimpleNamespace(
        inline_keyboard=[[btn]]))
    ch, _ = base_ch(lock_links=True)  # hidden_link_lock stays off
    delete, reason = verdict(ch, with_btn)
    assert delete and reason == "lock_links"
    # Allow-list and trusted members still exempt the button.
    ch2, _ = base_ch(lock_links=True,
                     link_allow=["evil.example"])
    assert not verdict(ch2, with_btn)[0]
    ch3, _ = base_ch(lock_links=True, trusted_members=["99"])
    assert not verdict(ch3, with_btn)[0]
    # A shortener button counts as disguised too.
    short_btn = msg("اضغط", reply_markup=SimpleNamespace(
        inline_keyboard=[[SimpleNamespace(
            url="https://www.bit.ly/abc")]]))
    ch4, _ = base_ch(disguised_links=True)
    assert verdict(ch4, short_btn)[1] == "disguised_link"


# 6) mass mention via text_link -> tg://user?id=
def test_mass_mention_tg_user_text_link():
    def links(n, url="tg://user?id={}"):
        return [SimpleNamespace(type="text_link",
                                url=url.format(1000 + i))
                for i in range(n)]
    ch, _ = base_ch(mass_mention_lock=True)
    delete, reason = verdict(ch, msg("انتبهوا", entities=links(6)))
    assert delete and reason == "mass_mention"
    assert not verdict(ch, msg("انتبهوا", entities=links(5)))[0]
    # Mixed @mentions and tg://user links add up.
    mixed = msg("@aaaa1 @bbbb2 @cccc3", entities=links(3))
    assert verdict(ch, mixed)[0]
    # Ordinary text_links are not mentions.
    web = msg("روابط", entities=links(
        6, url="https://example.com/{}"))
    assert not verdict(ch, web)[0]


# 7) banned words: Cyrillic lookalike + Persian letters
def test_banned_word_homoglyph_and_persian():
    ch, _ = base_ch(banned_words=["stupid", "كلب", "بيت", "كتاب"])
    for text in ("stup\u0456d",      # Cyrillic і
                 "\u0455tupid",       # Cyrillic ѕ
                 "STUP\u0406D",       # uppercase Cyrillic І
                 "\u06afلب",          # گ for ك
                 "\u067e\u06ccت",     # پ ی for ب ي
                 "\u06a9تاب"):        # ک for ك
        assert verdict(ch, msg(text))[0], text
    assert not verdict(ch, msg("stupidity is a word"))[0]
    assert not verdict(ch, msg("سلام عليكم"))[0]


# 8) impersonation: emoji-suffix name, channel username + _support
def test_impersonation_hit_and_false_positives():
    ch, _ = base_ch(staff=[{"user_id": 20, "name": "خالد عيسى",
                            "username": "@khaled",
                            "rank": "supervisor"}])

    def author(name, username):
        return SimpleNamespace(first_name=name, last_name="",
                               username=username)
    assert jb.impersonation_hit(
        ch, author("كهربيديا 🔥", "someone")) == "name"
    assert jb.impersonation_hit(
        ch, author("كهربيديا الرسمية ✅", "someone")) == "name"
    assert jb.impersonation_hit(
        ch, author("دعم كهربيديا", "someone")) == "name"
    assert jb.impersonation_hit(
        ch, author("خالد عيسى", "other")) == "name"
    assert jb.impersonation_hit(
        ch, author("شخص عادي", "Kahrabidia_support")) == "username"
    assert jb.impersonation_hit(
        ch, author("شخص عادي", "support_kahrabidia")) == "username"
    # Fans and ordinary members stay unflagged.
    assert jb.impersonation_hit(
        ch, author("كهربيديا فان", "fan1")) == ""
    assert jb.impersonation_hit(
        ch, author("شخص عادي", "kahrabidia_fan")) == ""
    assert jb.impersonation_hit(
        ch, author("محمد", "mohammed")) == ""


def test_impersonation_alert_sent_once():
    jb._RATE.clear()
    ch, store = base_ch(impersonation_watch=True)
    B = make_B(store)
    bot = FakeBot()
    fake = msg("سلام", uid=99, username="Kahrabidia_support",
               first_name="كهربيديا 🔥")
    run_group(B, bot, fake)
    assert bot.sent and bot.sent[0][0] == 10  # channel owner
    assert "تنبيه تقليد" in bot.sent[0][1]
    assert len(store.list("impersonation_alerts")) == 1
    run_group(B, bot, msg("سلام ثانية", uid=99,
                          username="Kahrabidia_support",
                          first_name="كهربيديا 🔥", message_id=8))
    assert len(bot.sent) == 1  # daily dedupe


# 9) reposting a deleted message with extra emoji
def test_repost_fingerprint_ignores_emoji_punct_space():
    assert jb._repost_fingerprint("اشترك الآن 🔥!!") == \
        jb._repost_fingerprint("اشترك   الآن")
    assert jb._repost_fingerprint("عرض خاص") != \
        jb._repost_fingerprint("عرض عام")


def test_repost_deleted_with_extra_emoji():
    jb._RATE.clear()
    ch, store = base_ch(repost_lock=True, banned_words=["اشترك"])
    B = make_B(store)
    bot = FakeBot()
    run_group(B, bot, msg("عرض خاص اشترك الآن", uid=99))
    assert bot.deleted == [(-2002, 7)]
    ch["banned_words"] = []  # isolate the repost lock
    run_group(B, bot, msg("عرض خاص اشترك الآن 🔥🔥 !!",
                          uid=100, message_id=8))
    assert bot.deleted[-1] == (-2002, 8)
    run_group(B, bot, msg("كلام مختلف تمامًا", uid=101,
                          message_id=9))
    assert (-2002, 9) not in bot.deleted


def test_repost_legacy_hash_still_matches_exact():
    jb._RATE.clear()
    ch, store = base_ch(repost_lock=True)
    legacy = hashlib.sha256(jb._norm_word_text(
        "رسالة محذوفة قديمة").encode()).hexdigest()
    store.put("deleted_hashes", f"ch1_{legacy}",
              {"id": f"ch1_{legacy}", "channel_doc": "ch1"})
    B = make_B(store)
    bot = FakeBot()
    run_group(B, bot, msg("رسالة محذوفة قديمة", uid=99))
    assert bot.deleted == [(-2002, 7)]


# Distributed flood: whole-group bucket
def test_group_flood_limit_setting_and_defaults():
    assert jb.group_flood_limit({}) == jb.GROUP_FLOOD_DEFAULT == 60
    assert jb.group_flood_limit(
        {"group_rate_limit_per_minute": 0}) == 0
    assert jb.group_flood_limit(
        {"group_rate_limit_per_minute": "garbage"}) == 60
    assert jb.group_flood_limit(
        {"group_rate_limit_per_minute": 5}) == 10  # clamped
    # Old records: inactive until protection is on.
    assert not jb._group_flood_active({})
    assert jb._group_flood_active({"lock_links": True})
    assert not jb._group_flood_active(
        {"lock_links": True, "group_rate_limit_per_minute": 0})
    assert "group_rate_limit_per_minute" in jb.COPYABLE_SETTINGS
    assert "group_rate_limit_per_minute" in jb.PROTECTION_FIELDS


def test_distributed_flood_group_bucket():
    jb._RATE.clear()
    ch, store = base_ch(group_rate_limit_per_minute=10)
    B = make_B(store)
    bot = FakeBot()
    # 15 different accounts, one message each: nobody breaks the
    # per-user limit, the group bucket stops the excess.
    for i in range(15):
        run_group(B, bot, msg("سلام", uid=1000 + i,
                              message_id=100 + i))
    assert len(bot.deleted) == 5
    assert bot.deleted[0] == (-2002, 110)


def test_group_flood_exempts_staff_and_trusted():
    jb._RATE.clear()
    ch, store = base_ch(
        group_rate_limit_per_minute=10, trusted_members=["55"],
        staff=[{"user_id": 20, "name": "حارس",
                "rank": "supervisor", "access_ok": True}])
    B = make_B(store)
    bot = FakeBot()
    for i in range(10):
        run_group(B, bot, msg("سلام", uid=1000 + i,
                              message_id=100 + i))
    run_group(B, bot, msg("سلام", uid=55, message_id=200))
    run_group(B, bot, msg("سلام", uid=20, message_id=201))
    assert bot.deleted == []  # exempt, and they did not count
    run_group(B, bot, msg("سلام", uid=2000, message_id=202))
    assert bot.deleted == [(-2002, 202)]


def test_group_flood_set_from_existing_rate_limit_screen():
    ch, store = base_ch()
    B = make_B(store)

    async def render(update, context, text, reply_markup=None):
        pass
    B.render = render
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=10))
    context = SimpleNamespace(
        # Guard fixture, explicit: actor 10 is a Telegram admin
        # with posting permission in the channel (-1001).
        bot=FakeBot({(-1001, 10): ("administrator", True)}),
        user_data={"state": "jb_rate_limit", "jb_channel": "ch1"})
    asyncio.run(jb.on_state_extra(
        B, update, context, "jb_rate_limit", "5 30"))
    assert ch["rate_limit_per_minute"] == 5
    assert ch["group_rate_limit_per_minute"] == 30
    # One number keeps the old behaviour and the group setting.
    context.user_data = {"state": "jb_rate_limit",
                         "jb_channel": "ch1"}
    asyncio.run(jb.on_state_extra(
        B, update, context, "jb_rate_limit", "7"))
    assert ch["rate_limit_per_minute"] == 7
    assert ch["group_rate_limit_per_minute"] == 30


def test_group_flood_off_and_unprotected_old_settings():
    jb._RATE.clear()
    # Explicit 0: owner turned the group bucket off.
    ch, store = base_ch(lock_links=True,
                        group_rate_limit_per_minute=0)
    B = make_B(store)
    bot = FakeBot()
    for i in range(15):
        run_group(B, bot, msg("سلام", uid=1000 + i,
                              message_id=100 + i))
    assert bot.deleted == []
    # No protection at all (old record): no group bucket either.
    jb._RATE.clear()
    store2 = FakeStore()
    channel(store2, discussion_group_id=-2002)
    B2 = make_B(store2)
    bot2 = FakeBot()
    for i in range(15):
        run_group(B2, bot2, msg("سلام", uid=1000 + i,
                                message_id=100 + i))
    assert bot2.deleted == []
