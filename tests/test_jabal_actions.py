import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core
import jabal_actions as jb


class FakeStore:
    def __init__(self):
        self.data = {}

    def list(self, name):
        return list(self.data.get(name, {}).values())

    def get(self, name, doc_id):
        return self.data.get(name, {}).get(str(doc_id))

    def put(self, name, doc_id, doc):
        self.data.setdefault(name, {})[str(doc_id)] = doc

    def delete(self, name, doc_id):
        self.data.get(name, {}).pop(str(doc_id), None)


class FakeBot:
    def __init__(self, members=None):
        self.members = members or {}
        self.sent = []
        self.banned = []
        self.deleted = []
        self.pinned = []

    async def get_chat_member(self, chat_id, user_id):
        status, can_post = self.members.get(
            (chat_id, user_id), ("member", None))
        return SimpleNamespace(status=status,
                               can_post_messages=can_post)

    async def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text))
        return SimpleNamespace(message_id=99)

    async def pin_chat_message(self, chat_id, message_id):
        self.pinned.append((chat_id, message_id))

    async def ban_chat_member(self, chat_id, user_id):
        self.banned.append((chat_id, user_id))

    async def unban_chat_member(self, chat_id, user_id,
                                only_if_banned=False):
        pass

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))


def make_B(store=None, plan="pro", role="viewer"):
    store = store or FakeStore()
    return SimpleNamespace(
        store=store,
        user_role=lambda uid: "owner" if uid == 1 else role,
        user_plan=lambda uid: plan,
        user_language=lambda uid: "ar",
        get_user_settings=lambda uid: {},
        styled_text=lambda title, body, settings=None: title + body,
        render=None, deny=None, trash_posts=bot.trash_posts,
        FEATURE_CATEGORIES=bot.FEATURE_CATEGORIES,
        BOT_COMMANDS=bot.BOT_COMMANDS,
        notify_owners=None, owner_users_data=lambda: [],
        OWNER_IDS={1}, channel_detail=None,
        channels=lambda: store.list("channels"),
        show_owner_dashboard=None)


def channel(store, doc_id="ch1", chat_id=-1001, owner=10, **kw):
    doc = {"id": doc_id, "chat_id": chat_id, "title": "كهربيديا",
           "username": "@Kahrabidia", "added_by": owner,
           "created_at": "2027-01-01T00:00:00+00:00"}
    doc.update(kw)
    store.put("channels", doc_id, doc)
    return doc


def test_rank_names_are_own_not_jabal():
    assert jb.rank_label("owner") == "المالك"
    assert jb.rank_label("owner", "en") == "Owner"
    labels = [jb.rank_label(r) for r in
              ("owner", "admin") + jb.RANKS]
    assert labels == ["المالك", "مسؤول البوت", "نائب النشر",
                      "حارس النقاش", "ناشر", "مساعد", "متابع"]
    for jabal_name in ("مدير", "مشرف", "مميز", "مالك القناة"):
        assert jabal_name not in labels
    assert jb.rank_can("vip", "schedule")
    assert not jb.rank_can("viewer", "schedule")
    assert jb.rank_can("supervisor", "moderate")
    assert not jb.rank_can("editor", "moderate")


def test_verify_member_rejects_non_admin_and_no_post():
    fake = FakeBot({(-1001, 10): ("administrator", True),
                    (-1001, 11): ("administrator", False),
                    (-1001, 12): ("creator", None)})
    ok, _ = asyncio.run(jb.verify_member(fake, -1001, 10))
    assert ok
    ok, reason = asyncio.run(jb.verify_member(fake, -1001, 11))
    assert not ok and "نشر" in reason
    ok, reason = asyncio.run(jb.verify_member(fake, -1001, 99))
    assert not ok and "مشرف" in reason
    ok, _ = asyncio.run(jb.verify_member(fake, -1001, 12))
    assert ok


def test_one_channel_one_record_second_admin_join_request():
    store = FakeStore()
    ch = channel(store)
    dup = channel(store, "ch2", owner=20,
                  created_at="2027-01-02T00:00:00+00:00")
    B = make_B(store)
    canonical = jb.canonical_channels(B)
    assert [c["id"] for c in canonical] == ["ch1"]
    assert jb.channel_rank(B, ch, 20) is None
    ch["staff"] = [{"user_id": 20, "rank": "supervisor",
                    "access_ok": True}]
    assert jb.channel_rank(B, ch, 20) == "supervisor"
    assert jb.channel_can(B, ch, 20, "moderate")
    assert not jb.channel_can(B, ch, 20, "manage_roles")
    text = jb.ranks_explanation("ar")
    assert "سجل واحد" in text and "طلب انضمام" in text


def test_revoked_adminship_blocks_access():
    store = FakeStore()
    ch = channel(store, staff=[{"user_id": 20,
                                "rank": "supervisor",
                                "access_ok": True}])
    B = make_B(store)
    fake = FakeBot({(-1001, 999): ("administrator", True)})
    fake.id = 999
    # Owner 10 and staff 20 are plain members now.
    asyncio.run(jb.recheck_channel_access(B, fake, ch))
    assert ch["owner_access_ok"] is False
    assert jb.access_blocked(ch)
    assert ch["staff"][0]["access_ok"] is False
    assert jb.channel_rank(B, ch, 20) is None
    assert any("فقدت التحكم" in text for _, text in fake.sent)


def test_moderation_lists_locks_words_competitor_ad():
    store = FakeStore()
    ch = channel(store, discussion_group_id=-2001,
                 moderation_links=True,
                 link_allow=["example.com"],
                 link_block=["bad.example"],
                 banned_words=["سبام"],
                 competitor_usernames=["@rival"])
    B = make_B(store)
    def msg(text):
        return SimpleNamespace(
            text=text, caption="", entities=[],
            caption_entities=[],
            from_user=SimpleNamespace(id=50, username="u50"),
            forward_origin=None, forward_from_chat=None)
    assert jb.moderation_verdict(
        B, ch, msg("شوف https://bad.example/x"))[0]
    assert not jb.moderation_verdict(
        B, ch, msg("شوف https://example.com/x"))[0]
    assert jb.moderation_verdict(B, ch, msg("ذا سبام"))[0]
    assert jb.moderation_verdict(B, ch, msg("تابع @rival"))[0]
    ch["lock_links"] = True
    assert jb.moderation_verdict(
        B, ch, msg("https://example.com"))[0] is False  # allow wins
    assert jb.moderation_verdict(
        B, ch, msg("https://other.example.org"))[0]
    ch["ad_detection"] = True
    assert jb.moderation_verdict(
        B, ch, msg("اشترك الآن @promo"))[0]


def test_protection_plan_gates_approved_split():
    store = FakeStore()
    ch = channel(store)
    free = make_B(store, plan="free")
    assert jb.protection_gate(free, 10, "lock_links", ch)[0]
    assert jb.protection_gate(free, 10, "banned_words", ch)[0]
    assert not jb.protection_gate(free, 10, "ad_detection", ch)[0]
    basic = make_B(store, plan="basic")
    assert jb.protection_gate(basic, 10, "ad_detection", ch)[0]
    assert not jb.protection_gate(basic, 10, "staff_board")[0]
    pro = make_B(store, plan="pro")
    assert jb.protection_gate(pro, 10, "staff_board")[0]
    # Free/basic protect one group only.
    ch["protection_on"] = True
    other = channel(store, "ch9", -1009)
    assert not jb.protection_gate(basic, 10, "lock_links",
                                  other)[0]
    assert jb.protection_gate(pro, 10, "lock_links", other)[0]


def test_temp_permission_and_restriction_expire():
    store = FakeStore()
    ch = channel(store, staff=[
        {"user_id": 20, "rank": "editor", "access_ok": True,
         "expires_at": "2020-01-01T00:00:00+00:00"},
        {"user_id": 21, "rank": "editor", "access_ok": True,
         "restricted_until": "2999-01-01T00:00:00+00:00"}])
    B = make_B(store)
    assert jb.channel_rank(B, ch, 20) is None
    assert jb.channel_rank(B, ch, 21) == "editor"
    assert not jb.channel_can(B, ch, 21, "schedule")
    assert jb.channel_can(B, ch, 21, "view")


def test_blacklist_and_staff_log_and_link_verdict():
    store = FakeStore()
    ch = channel(store, discussion_group_id=-2001)
    B = make_B(store)
    store.put("blacklist", "10_50", {
        "id": "10_50", "owner_id": 10, "target_id": 50,
        "username": "@bad"})
    assert jb.is_blacklisted(B, 10, 50)
    assert jb.is_blacklisted(B, 10, None, "@bad")
    doc = jb.log_staff(B, ch, 10, "جدولة", "منشور")
    assert store.get("staff_log", doc["id"])["action"] == "جدولة"
    verdict = jb.link_verdict("https://bit.ly/abc", "ar")
    assert "مشبوه" in verdict or "تحذير" in verdict
    clean = jb.link_verdict("https://example.com", "ar")
    assert "مو ضمان" in clean or "ما ظهرت" in clean


def test_guide_content_recommended_and_no_user_stories():
    path = os.path.join(os.path.dirname(__file__), "..", "docs",
                        "guide-channel-posts.md")
    text = open(path, encoding="utf-8").read()
    assert text.count("## موصى به") == 10
    assert "قصص مستخدمين" not in text
    assert "ذكاء اصطناعي" not in text
    assert "alnashr-altilqai-ad-final.mp4" in text
    assert bot.GUIDE_CHANNEL == "" or isinstance(
        bot.GUIDE_CHANNEL, str)


def test_features_protect_category_and_privacy():
    keys = [c[0] for c in bot.FEATURE_CATEGORIES]
    assert "protect" in keys
    assert "الحماية" in bot.PRIVACY_TEXT
    assert "الدعم والبلاغات" in bot.PRIVACY_TEXT
    assert "protection" in [c.command
                             for c in bot.bot_commands("en")]
