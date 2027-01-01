import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ai_assistant
import jabal_actions as jb
import plan_freeze
from test_jabal_actions import FakeBot, FakeStore, channel, make_B


def msg(text="", uid=99, username="spammer", **kw):
    doc = SimpleNamespace(
        text=text, caption=kw.pop("caption", ""),
        from_user=SimpleNamespace(id=uid, username=username),
        entities=[], caption_entities=[],
        forward_origin=None, forward_from_chat=None,
        forward_from=None, photo=None, video=None, animation=None,
        document=None, sticker=None, voice=None, video_note=None,
        chat=SimpleNamespace(id=-2002), message_id=7)
    for key, value in kw.items():
        setattr(doc, key, value)
    return doc


def base_ch(store=None, **kw):
    store = store or FakeStore()
    return channel(store, discussion_group_id=-2002,
                   protection_on=True, **kw), store


def test_raid_mode_blocks_links_media_new_but_not_trusted():
    ch, _ = base_ch(raid_mode=True, trusted_members=["55"])
    assert jb.moderation_verdict(make_B(), ch,
                                 msg("https://x.com/a"))[0]
    assert jb.moderation_verdict(
        make_B(), ch, msg("", photo=[SimpleNamespace()]))[0]
    assert not jb.moderation_verdict(
        make_B(), ch, msg("https://x.com/a", uid=55))[0]
    old = dict(ch, _member_first_seen="2026-01-01T00:00:00+00:00",
               _member_messages=50)
    assert not jb.moderation_verdict(make_B(), old,
                                     msg("سلام عليكم"))[0]


def test_quarantine_hours_and_messages():
    ch, _ = base_ch(quarantine_mode="both",
                    _member_first_seen="2026-01-01T00:00:00+00:00",
                    _member_messages=2)
    assert jb.moderation_verdict(make_B(), ch,
                                 msg("https://x.com"))[1] == "quarantine"
    ch["_member_messages"] = 9
    assert not jb.moderation_verdict(make_B(), ch,
                                     msg("https://x.com"))[0]
    ch["quarantine_mode"] = "garbage"
    assert jb.quarantine_mode(ch) == "off"


def test_disguised_and_shortened_links():
    ch, _ = base_ch(disguised_links=True)
    for text in ("bit . ly/abc", "hxxp://t[.]me/spam",
                 "زوروا example dot com/offer",
                 "https://bit.ly/abc",
                 "b\u200bit.ly/abc"):
        delete, reason = jb.moderation_verdict(make_B(), ch, msg(text))
        assert delete, text
    assert not jb.moderation_verdict(
        make_B(), ch, msg("كلام عادي بلا روابط"))[0]


def test_allow_list_and_trusted_exempt_from_lock_links():
    ch, _ = base_ch(lock_links=True, link_allow=["example.com"],
                    trusted_members=["@friend"])
    assert not jb.moderation_verdict(
        make_B(), ch, msg("https://example.com/page"))[0]
    assert not jb.moderation_verdict(
        make_B(), ch, msg("https://sub.example.com/page"))[0]
    assert jb.moderation_verdict(
        make_B(), ch, msg("https://example.com.evil.com"))[0]
    assert not jb.moderation_verdict(
        make_B(), ch, msg("https://other.com", username="friend"))[0]
    # banned words still apply to trusted
    ch["banned_words"] = ["ممنوع"]
    assert jb.moderation_verdict(
        make_B(), ch, msg("ممنوع", username="friend"))[0]


def test_forward_lock_covers_user_forwards():
    ch, _ = base_ch(lock_forwards=True)
    forwarded = msg("hi", forward_from=SimpleNamespace(id=5))
    assert jb.moderation_verdict(make_B(), ch, forwarded)[1] \
        == "lock_forwards"


def test_free_plan_disables_advanced_protection_plus():
    ch = {"raid_mode": True, "disguised_links": True,
          "daily_summary": True, "quarantine_mode": "both",
          "image_ad_mode": "auto", "lock_links": True}
    eff = plan_freeze.effective_protection(ch, 0, True)
    assert not eff["raid_mode"] and not eff["disguised_links"]
    assert eff["image_ad_mode"] == "off"
    assert eff["quarantine_mode"] == "off"
    assert eff["lock_links"]


def test_image_classifier_parsing_and_malformed():
    def opener_factory(payload):
        import json as _json
        body = _json.dumps({"candidates": [{"content": {"parts": [
            {"text": _json.dumps(payload)}]}}]}).encode()
        class Resp:
            def read(self):
                return body
            def __enter__(self):
                return self
            def __exit__(self, *a):
                pass
        return lambda req, timeout=None: Resp()
    os.environ["GEMINI_API_KEY"] = "test-key"
    try:
        out = ai_assistant.call_gemini_image_ad(
            ("image/jpeg", b"x"), opener=opener_factory(
                {"verdict": "ad", "confidence": 95,
                 "reason": "سعر ورقم تواصل", "text": "خصم 50%"}))
        assert out["verdict"] == "ad" and out["confidence"] == 95
        out = ai_assistant.call_gemini_image_ad(
            ("image/jpeg", b"x"), opener=opener_factory(
                {"verdict": "innocent", "confidence": 90,
                 "reason": "صورة طبيعة", "text": ""}))
        assert out["verdict"] == "innocent"
        try:
            ai_assistant.call_gemini_image_ad(
                ("image/jpeg", b"x"), opener=opener_factory(
                    {"verdict": "delete", "confidence": 999}))
            raise AssertionError("malformed accepted")
        except ValueError:
            pass
    finally:
        os.environ.pop("GEMINI_API_KEY", None)


class PhotoBot(FakeBot):
    async def get_file(self, file_id):
        async def download():
            return bytearray(b"jpeg-bytes")
        return SimpleNamespace(download_as_bytearray=download)


def photo_msg(uid=99):
    return msg("", uid=uid, photo=[SimpleNamespace(
        file_id="f1", file_size=1000)])


def scan(B, ch, message, bot):
    update = SimpleNamespace(
        effective_user=message.from_user,
        effective_chat=SimpleNamespace(id=-2002), message=message)
    context = SimpleNamespace(bot=bot, user_data={})
    return asyncio.run(jb.scan_suspected_ad_photo(
        B, update, context, ch, message))


def test_image_alert_default_never_deletes_even_high_confidence():
    ch, store = base_ch()  # no mode set: default alert
    B = make_B(store)
    B.image_ad_classifier = lambda image, caption="": {
        "verdict": "ad", "confidence": 99, "reason": "إعلان واضح"}
    bot = PhotoBot()
    assert scan(B, ch, photo_msg(), bot) is False
    assert bot.deleted == []
    assert bot.sent and "ما حذفتها" in bot.sent[0][1]
    doc = store.list("image_decisions")[0]
    assert doc["decision"] == "alerted"
    # duplicate scan: no second alert
    assert scan(B, ch, photo_msg(), bot) is False
    assert len(bot.sent) == 1


def test_image_innocent_and_weak_suspicion_left_alone():
    for result in ({"verdict": "innocent", "confidence": 95},
                   {"verdict": "ad", "confidence": 40},
                   {"verdict": "unsure", "confidence": 60}):
        ch, store = base_ch()
        B = make_B(store)
        B.image_ad_classifier = lambda image, caption="", r=result: r
        bot = PhotoBot()
        assert scan(B, ch, photo_msg(), bot) is False
        assert bot.deleted == [] and bot.sent == []


def test_image_auto_only_high_confidence_and_trusted_exempt():
    ch, store = base_ch(image_ad_mode="auto",
                        trusted_members=["55"])
    B = make_B(store)
    B.image_ad_classifier = lambda image, caption="": {
        "verdict": "ad", "confidence": 70, "reason": "شك متوسط"}
    bot = PhotoBot()
    assert scan(B, ch, photo_msg(), bot) is False  # alert instead
    assert bot.deleted == [] and bot.sent
    ch2, store2 = base_ch(image_ad_mode="auto",
                          trusted_members=["55"])
    B2 = make_B(store2)
    B2.image_ad_classifier = lambda image, caption="": {
        "verdict": "ad", "confidence": 95, "reason": "إعلان صريح"}
    bot2 = PhotoBot()
    assert scan(B2, ch2, photo_msg(uid=55), bot2) is False
    assert bot2.deleted == []
    assert scan(B2, ch2, photo_msg(uid=99), bot2) is True
    assert bot2.deleted == [(-2002, 7)]


def test_image_scan_cap_and_failure_leave_photo():
    ch, store = base_ch(prot_day=jb._today_key(),
                        image_scans_today=jb.IMAGE_AD_DAILY_CAP)
    B = make_B(store)
    called = []
    B.image_ad_classifier = lambda image, caption="": called.append(1)
    bot = PhotoBot()
    assert scan(B, ch, photo_msg(), bot) is False
    assert called == [] and bot.deleted == []
    ch2, store2 = base_ch()
    B2 = make_B(store2)
    def boom(image, caption=""):
        raise ValueError("gemini_unavailable")
    B2.image_ad_classifier = boom
    assert scan(B2, ch2, photo_msg(), PhotoBot()) is False


def test_daily_summary_sent_once_and_resets():
    store = FakeStore()
    ch = channel(store, protection_on=True, daily_summary=True,
                 prot_day="2026-12-31", prot_deleted_today=12,
                 prot_penalized_today=3)
    B = make_B(store)
    bot = PhotoBot()
    app = SimpleNamespace(bot=bot)
    asyncio.run(jb.periodic_checks(B, app))
    summaries = [t for _, t in bot.sent if "ملخص حماية" in t]
    assert len(summaries) == 1 and "12" in summaries[0]
    stored = store.get("channels", "ch1")
    assert stored["prot_deleted_today"] == 0
    asyncio.run(jb.periodic_checks(B, app))
    assert len([t for _, t in bot.sent if "ملخص حماية" in t]) == 1


# ---------------- protection list 2 ----------------
def test_sticker_and_animated_locks():
    ch, _ = base_ch(sticker_lock="all")
    sticker = SimpleNamespace(set_name="FunPack")
    assert jb.moderation_verdict(make_B(), ch,
                                 msg("", sticker=sticker))[0]
    ch["sticker_lock"] = "packs"
    ch["banned_sticker_packs"] = ["funpack"]
    assert jb.moderation_verdict(make_B(), ch,
                                 msg("", sticker=sticker))[0]
    ch["banned_sticker_packs"] = ["other"]
    assert not jb.moderation_verdict(make_B(), ch,
                                     msg("", sticker=sticker))[0]
    ch2, _ = base_ch(lock_animated=True)
    assert jb.moderation_verdict(
        make_B(), ch2, msg("", animation=SimpleNamespace()))[0]


def test_banned_word_variants():
    ch, _ = base_ch(banned_words=["احتيال"])
    for text in ("احتيال", "احــتيال", "ا ح ت ي ا ل", "إحتيال",
                 "احتيييال"):
        assert jb.moderation_verdict(make_B(), ch, msg(text))[0], text
    assert not jb.moderation_verdict(make_B(), ch, msg("سلام"))[0]


def test_mass_mention_and_long_repeat_and_media_timed():
    ch, _ = base_ch(mass_mention_lock=True)
    assert jb.moderation_verdict(
        make_B(), ch,
        msg("@aaaa1 @bbbb2 @cccc3 @dddd4 @eeee5 @ffff6"))[0]
    assert not jb.moderation_verdict(
        make_B(), ch, msg("@friend مرحبا"))[0]
    ch2, _ = base_ch(long_repeat_lock=True)
    repeated = "\n".join(["سطر مكرر طويل " * 10] * 10)
    assert jb.moderation_verdict(make_B(), ch2, msg(repeated))[0]
    from datetime import datetime, timedelta, timezone
    import core as _core
    ch3, _ = base_ch(media_lock_until=_core.iso(
        datetime.now(timezone.utc) + timedelta(hours=2)))
    assert jb.moderation_verdict(
        make_B(), ch3, msg("", photo=[SimpleNamespace()]))[0]
    ch3["media_lock_until"] = _core.iso(
        datetime.now(timezone.utc) - timedelta(hours=2))
    assert not jb.moderation_verdict(
        make_B(), ch3, msg("", photo=[SimpleNamespace()]))[0]


def test_temp_exemption_expires():
    from datetime import datetime, timedelta, timezone
    import core as _core
    ch, _ = base_ch(lock_links=True, temp_exemptions={
        "99": _core.iso(datetime.now(timezone.utc)
                        + timedelta(hours=5))})
    assert not jb.moderation_verdict(
        make_B(), ch, msg("https://x.com"))[0]
    ch["temp_exemptions"]["99"] = _core.iso(
        datetime.now(timezone.utc) - timedelta(hours=1))
    assert jb.moderation_verdict(
        make_B(), ch, msg("https://x.com"))[0]
    ch["temp_exemptions"] = "garbage"
    assert jb.moderation_verdict(
        make_B(), ch, msg("https://x.com"))[0]


def test_fake_signals():
    member = SimpleNamespace(first_name="ab12345", last_name="",
                             username=None)
    signals = jb.fake_account_signals(member, has_photo=False)
    assert len(signals) >= 3
    real = SimpleNamespace(first_name="خالد", last_name="",
                           username="khaled")
    assert jb.fake_account_signals(real, has_photo=True) == []


def test_protection_log_export_data():
    store = FakeStore()
    ch = channel(store)
    B = make_B(store)
    jb.log_protection(B, ch, 99, "delete", "lock_links")
    jb.log_protection(B, ch, 99, "ban", "lock_links")
    logs = store.list("protection_log")
    assert len(logs) == 2
    assert {d["action"] for d in logs} == {"delete", "ban"}


# ---------------- protection list 3 ----------------
def test_invite_and_hidden_links():
    ch, _ = base_ch(invite_lock=True)
    assert jb.moderation_verdict(
        make_B(), ch, msg("انضم https://t.me/+AbCdEf"))[0]
    assert jb.moderation_verdict(
        make_B(), ch, msg("https://t.me/joinchat/xyz"))[0]
    assert not jb.moderation_verdict(
        make_B(), ch, msg("https://example.com/page"))[0]
    ch2, _ = base_ch(hidden_link_lock=True)
    hidden = msg("اضغط هنا", entities=[SimpleNamespace(
        url="https://evil.example", type="text_link")])
    assert jb.moderation_verdict(make_B(), ch2, hidden)[0]
    btn = SimpleNamespace(url="https://evil.example")
    with_btn = msg("عرض", reply_markup=SimpleNamespace(
        inline_keyboard=[[btn]]))
    assert jb.moderation_verdict(make_B(), ch2, with_btn)[0]


def test_readonly_window_saudi_time():
    from datetime import datetime, timezone
    ch, _ = base_ch(readonly_window=[23, 7])
    # 21:00 UTC = 00:00 Saudi: inside window
    assert jb.readonly_now(ch, datetime(2027, 1, 1, 21,
                                        tzinfo=timezone.utc))
    # 09:00 UTC = 12:00 Saudi: outside
    assert not jb.readonly_now(ch, datetime(2027, 1, 1, 9,
                                            tzinfo=timezone.utc))
    ch["readonly_window"] = "garbage"
    assert not jb.readonly_now(ch)


def test_word_packs_content():
    assert "رمز التحقق" in jb.WORD_PACKS["scam"][2]
    ch, _ = base_ch(banned_words=list(jb.WORD_PACKS["spam"][2]))
    assert jb.moderation_verdict(
        make_B(), ch, msg("اربح دخل يومي الآن"))[0]


# ---------------- management list ----------------
def test_calendar_counts():
    posts = [{"scheduled_at": "2027-01-05T10:00:00+00:00"},
             {"scheduled_at": "2027-01-05T12:00:00+00:00"},
             {"scheduled_at": "2027-02-01T10:00:00+00:00"}]
    assert jb.calendar_counts(posts, 2027, 1) == {5: 2}


def test_copyable_settings_exclude_identity_and_secrets():
    for key in ("chat_id", "added_by", "id", "username"):
        assert key not in jb.COPYABLE_SETTINGS
    assert "lock_links" in jb.COPYABLE_SETTINGS


def test_best_time_and_compare():
    posts = [{"views": 100, "published_at": "2027-01-01T17:00:00+00:00"},
             {"views": 300, "published_at": "2027-01-02T17:00:00+00:00"},
             {"views": 50, "published_at": "2027-01-01T09:00:00+00:00"}]
    ranked = jb.best_posting_hours(posts)
    assert ranked[0][0] == 20 and ranked[0][1] == 200
    assert jb.best_posting_hours([{"views": None}]) == []


def test_sim_1658_protection_robustness():
    # Innocent words must not fuse across a space into a banned word,
    # while spaced letters still hit.
    ch, _ = base_ch(banned_words=["كلب"])
    assert not jb.moderation_verdict(
        make_B(), ch, msg("أكل بالشوكة أطيب"))[0]
    assert jb.moderation_verdict(make_B(), ch, msg("ك ل ب"))[0]
    # Own-channel exemption only on a real t.me host.
    ch, _ = base_ch(lock_links=True, username="@mychan")
    assert jb.moderation_verdict(
        make_B(), ch, msg("https://evil.com/t.me/mychan"))[0]
    assert not jb.moderation_verdict(
        make_B(), ch, msg("https://t.me/mychan/42"))[0]
    # Forward allow-list: title is spoofable, @username/ID only.
    ch, _ = base_ch(forward_strict=True,
                    forward_allow=["قناة النادي الرسمية"])
    fwd = msg("خبر", forward_from_chat=SimpleNamespace(
        id=-9999, username="fakeclub", title="قناة النادي الرسمية"))
    assert jb.moderation_verdict(make_B(), ch, fwd)[0]
    # Owner with string added_by (restored) is still owner.
    ch, _ = base_ch(lock_links=True, added_by="10")
    assert jb.channel_rank(make_B(), ch, 10) == "owner"
    assert not jb.moderation_verdict(
        make_B(), ch, msg("https://x.com", uid=10))[0]
    # Malformed restored fields never crash or delete innocents.
    ch, _ = base_ch(lock_links=True, _protection_rank="x",
                    competitor_usernames="@rival",
                    forward_block=[123, None], link_block=[456],
                    link_allow=[None])
    assert not jb.moderation_verdict(
        make_B(), ch, msg("hello everyone"))[0]
    assert jb.moderation_verdict(
        make_B(), ch, msg("check @rival out"))[0]
    assert jb.moderation_verdict(
        make_B(), ch, msg("https://example.com/page"))[0]
