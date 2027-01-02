"""In-group staff commands by reply (Khaled 2027-01-01)."""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import group_commands as gc
import jabal_actions as jb
from test_jabal_actions import FakeBot, FakeStore, channel, make_B


class Bot(FakeBot):
    def __init__(self, members=None):
        # Guard fixture, explicit: the staff actors (20 manager,
        # 30 supervisor, 40 editor) are real Telegram admins
        # with posting permission in the channel (-1001), which
        # verify_actor_fresh now demands for sensitive actions;
        # the reply target (99) is a plain member of the
        # discussion group (-2002). Callers may override any
        # entry (e.g. an administrator target for shield tests).
        explicit = {
            (-1001, 20): ("administrator", True),
            (-1001, 30): ("administrator", True),
            (-1001, 40): ("administrator", True),
            (-2002, 99): ("member", None),
        }
        explicit.update(members or {})
        super().__init__(explicit)
        self.restricted = []
        self.unbanned = []
        self.unpinned = []
        self.perms = []
        self.slow = []

    async def restrict_chat_member(self, chat_id, user_id,
                                   permissions=None, until_date=None):
        self.restricted.append((chat_id, user_id, permissions,
                                until_date))

    async def ban_chat_member(self, chat_id, user_id, until_date=None):
        self.banned.append((chat_id, user_id, until_date))

    async def unban_chat_member(self, chat_id, user_id,
                                only_if_banned=False):
        self.unbanned.append((chat_id, user_id))

    async def unpin_chat_message(self, chat_id, message_id=None):
        self.unpinned.append((chat_id, message_id))

    async def set_chat_permissions(self, chat_id, permissions):
        self.perms.append((chat_id, permissions))

    async def set_chat_slow_mode_delay(self, chat_id, delay):
        self.slow.append((chat_id, delay))


def setup(staff=None, **kw):
    store = FakeStore()
    kw.setdefault("group_cmd_mode", "both")
    ch = channel(store, discussion_group_id=-2002,
                 protection_on=True,
                 staff=staff if staff is not None else [
                     {"user_id": 20, "rank": "manager"},
                     {"user_id": 30, "rank": "supervisor"},
                     {"user_id": 40, "rank": "editor"}],
                 **kw)
    return store, ch, make_B(store)


def update(text, actor=20, target=99, reply=True, msg_id=50):
    target_msg = SimpleNamespace(
        message_id=49, text="سبام",
        from_user=SimpleNamespace(id=target, first_name="مخالف",
                                  last_name="", is_bot=False)) \
        if reply else None
    msg = SimpleNamespace(
        text=text, caption="", message_id=msg_id,
        chat=SimpleNamespace(id=-2002, type="supergroup"),
        from_user=SimpleNamespace(id=actor, first_name="مشرف",
                                  is_bot=False),
        reply_to_message=target_msg, new_chat_members=[],
        is_automatic_forward=False, photo=None, entities=[],
        caption_entities=[])
    return SimpleNamespace(
        message=msg,
        effective_user=SimpleNamespace(id=actor, first_name="مشرف"))


def run(B, ch, upd, bot=None):
    bot = bot or Bot()
    ctx = SimpleNamespace(bot=bot, user_data={})
    handled = asyncio.run(gc.handle(B, upd, ctx, ch))
    return handled, bot


def test_parse_arabic_english_bare_and_slashed():
    assert gc.parse_group_command("/حظر يوم سبام")[0] == "ban"
    assert gc.parse_group_command("احظر ذا")[0] == "ban"
    assert gc.parse_group_command("/ban@Quizyourself_bot 2d spam") \
        == ("ban", "2d spam", True)
    assert gc.parse_group_command("فك التثبيت")[0] == "unpin"
    assert gc.parse_group_command("/فك")[0] == "unban"
    assert gc.parse_group_command("كلام عادي") is None
    assert gc.parse_duration("يومين سبام", 0)[0] == 172800
    assert gc.parse_duration("دائم احتيال", 0) == (None, "احتيال")
    assert gc.parse_duration("3 ساعات إزعاج", 0)[0] == 10800


def test_bare_word_without_reply_not_hijacked():
    store, ch, B = setup()
    handled, bot = run(B, ch, update("حظر", reply=False))
    assert not handled and not bot.banned


def test_temp_ban_mute_warn_delete_by_rank():
    store, ch, B = setup()
    handled, bot = run(B, ch, update("/حظر يوم سبام", actor=20))
    assert handled and bot.banned and bot.banned[0][2] is not None
    assert store.list("staff_log")
    handled, bot = run(B, ch, update("اكتم ذا ساعة", actor=30))
    assert handled and bot.restricted
    assert bot.restricted[0][2].can_send_messages is False
    handled, bot = run(B, ch, update("/تحذير إزعاج", actor=30))
    assert handled
    assert store.get("group_warnings", "ch1_99")["count"] == 1
    handled, bot = run(B, ch, update("/حذف", actor=30))
    assert handled and bot.deleted == [(-2002, 49)]


def test_permanent_ban_needs_same_actor_confirmation():
    store, ch, B = setup()
    handled, bot = run(B, ch, update("/حظر احتيال", actor=20))
    assert handled and not bot.banned
    pending = store.list("group_cmd_pending")[0]
    # Another staff member cannot confirm someone else's ban.
    ctx = SimpleNamespace(bot=bot, user_data={})
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=30))
    asyncio.run(gc.on_callback(
        B, upd, ctx, f"jb:gcmd_do:{pending['id']}"))
    assert not bot.banned
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=20))
    asyncio.run(gc.on_callback(
        B, upd, ctx, f"jb:gcmd_do:{pending['id']}"))
    assert bot.banned and [d for d in store.list(
        "group_cmd_pending") if d.get("kind") == "ban"] == []


def test_rank_shield_owner_higher_and_telegram_admin():
    store, ch, B = setup()
    # Editor below supervisor default for mute.
    handled, bot = run(B, ch, update("/كتم", actor=40))
    assert handled and not bot.restricted
    # Supervisor cannot ban (manager default).
    handled, bot = run(B, ch, update("/حظر يوم", actor=30))
    assert handled and not bot.banned
    # Nobody acts on the owner.
    handled, bot = run(B, ch, update("/حظر يوم", actor=20,
                                     target=10))
    assert handled and not bot.banned
    # Equal/higher bot rank shielded.
    handled, bot = run(B, ch, update("/كتم", actor=30, target=20))
    assert handled and not bot.restricted
    # Telegram administrator shielded from non-owner staff.
    bot = Bot({(-2002, 99): ("administrator", None)})
    handled, bot = run(B, ch, update("/حظر يوم", actor=20), bot)
    assert handled and not bot.banned
    # Non-staff member: silent refusal, nothing runs.
    handled, bot = run(B, ch, update("/حظر يوم", actor=77))
    assert handled and not bot.banned and not bot.sent


def test_owner_tunes_ranks_and_toggle():
    store, ch, B = setup(group_cmd_ranks={"mute": "editor"})
    handled, bot = run(B, ch, update("/كتم ساعة", actor=40))
    assert handled and bot.restricted
    store, ch, B = setup(group_commands_on=False)
    handled, bot = run(B, ch, update("/كتم ساعة", actor=20))
    assert not handled and not bot.restricted


def test_second_list_kick_pin_lock_slow_info_rules_clean():
    store, ch, B = setup()
    handled, bot = run(B, ch, update("/طرد سبام", actor=20))
    assert handled and bot.banned and bot.unbanned
    handled, bot = run(B, ch, update("/تثبيت", actor=30))
    assert handled and bot.pinned == [(-2002, 49)]
    handled, bot = run(B, ch, update("فك التثبيت", actor=30))
    assert handled and bot.unpinned == [(-2002, 49)]
    handled, bot = run(B, ch, update("/قفل", actor=20,
                                     reply=False))
    assert handled and bot.perms[-1][1].can_send_messages is False
    handled, bot = run(B, ch, update("/فتح", actor=20,
                                     reply=False))
    assert handled and bot.perms[-1][1].can_send_messages is True
    handled, bot = run(B, ch, update("/بطيء دقيقة", actor=30,
                                     reply=False))
    assert handled and bot.slow == [(-2002, 60)]
    handled, bot = run(B, ch, update("/معلومات", actor=30))
    assert handled and "معلومات مخالف" in bot.sent[-1][1]
    handled, bot = run(B, ch, update("/قوانين", actor=77,
                                     reply=False))
    assert handled and "قوانين" in bot.sent[-1][1]
    # Clean needs confirmation, capped at 100.
    handled, bot = run(B, ch, update("/تنظيف 500", actor=20,
                                     reply=False))
    assert handled and not bot.deleted
    pending = [d for d in store.list("group_cmd_pending")
               if d.get("kind") == "clean"][0]
    assert pending["count"] == 100
    ctx = SimpleNamespace(bot=bot, user_data={})
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=20))
    asyncio.run(gc.on_callback(
        B, upd, ctx, f"jb:gcmd_do:{pending['id']}"))
    assert len(bot.deleted) == 49  # ids 49..1 before message 50


def test_unban_and_welcome():
    store, ch, B = setup(welcome_enabled=True,
                         welcome_text="أهلًا {name}")
    handled, bot = run(B, ch, update("/فك", actor=20))
    assert handled and bot.unbanned and bot.restricted
    handled, bot = run(B, ch, update("/ترحيب", actor=30))
    assert handled and "أهلًا مخالف" in bot.sent[-1][1]


def test_group_message_path_runs_command():
    store, ch, B = setup()
    bot = Bot()
    ctx = SimpleNamespace(bot=bot, user_data={})
    upd = update("/كتم ساعة", actor=30)
    upd.message.new_chat_members = []
    assert asyncio.run(jb.on_group_message(B, upd, ctx))
    assert bot.restricted


def test_default_mode_slash_only_and_joke_never_runs():
    store, ch, B = setup()
    ch.pop("group_cmd_mode")  # lightest default: slash only
    handled, bot = run(B, ch, update("احظر ذا يوم", actor=20))
    assert not handled and not bot.banned
    handled, bot = run(B, ch, update("/حظر يوم", actor=20))
    assert handled and bot.banned
    # Joke inside ordinary text: command not first word.
    store, ch, B = setup()
    handled, bot = run(B, ch, update("يا جماعة احظر ذا هههه",
                                     actor=20))
    assert not handled and not bot.banned
    # Bare command without replying to the person: nothing.
    handled, bot = run(B, ch, update("احظر ذا يوم", actor=20,
                                     reply=False))
    assert not handled and not bot.banned
    # Off mode kills slash commands too.
    store, ch, B = setup(group_cmd_mode="off")
    handled, bot = run(B, ch, update("/حظر يوم", actor=20))
    assert not handled and not bot.banned


def test_instant_undo_after_mute_and_warn():
    store, ch, B = setup()
    handled, bot = run(B, ch, update("/كتم ساعة", actor=30))
    assert handled and bot.restricted
    pending = [d for d in store.list("group_cmd_pending")
               if d.get("kind") == "undo"][0]
    ctx = SimpleNamespace(bot=bot, user_data={})
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=30))
    asyncio.run(gc.on_callback(
        B, upd, ctx, f"jb:gcmd_undo:{pending['id']}"))
    assert bot.unbanned  # undo lifted the mute
    handled, bot = run(B, ch, update("/تحذير إزعاج", actor=30))
    assert store.get("group_warnings", "ch1_99")["count"] == 1
    pending = [d for d in store.list("group_cmd_pending")
               if d.get("kind") == "undo"][0]
    asyncio.run(gc.on_callback(
        B, upd, ctx, f"jb:gcmd_undo:{pending['id']}"))
    assert store.get("group_warnings", "ch1_99")["count"] == 0
