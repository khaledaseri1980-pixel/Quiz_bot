"""Jabal-inspired channel management pack (Khaled 2027-01-01,
«سويها كلها» عن أفكار بوت جبل العشر، مع توضيحين: القناة سجل
واحد لا يتكرر وأول من يضيفها مالكها في البوت ومن بعده عضو طاقم
برتبة يوافق عليها المالك؛ ولا أحد يضيف قناة ليست له: لازم يكون
مشرفًا فعليًا فيها بصلاحية نشر والبوت مشرفًا فيها، ومن أُزيلت
إشرافيته يفقد التحكم عند الفحص التالي).

Ten features: channel staff ranks, ready channel rules published
and pinned after preview, a private control group, a global
blacklist across all the user's channels, suspicious-link comment
moderation in the discussion group, automatic welcome, owner
update announcements, in-bot support tickets to the owner, an
indexed feature guide, and security warnings with a link checker.
Everything by buttons and by words, Arabic and English, no emojis
on buttons, preview and confirmation before publishing, banning,
or deleting. Honest limits are stated on each screen.
"""
from __future__ import annotations

import asyncio
import hashlib
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from telegram import (ChatPermissions, InlineKeyboardButton,
                      InlineKeyboardMarkup,
                      KeyboardButton, KeyboardButtonRequestChat,
                      KeyboardButtonRequestUsers, ReplyKeyboardMarkup,
                      ReplyKeyboardRemove)
from telegram.error import TelegramError

import core
import group_commands
import plan_freeze

RANKS = ("manager", "supervisor", "editor", "vip", "viewer")

# Per-(group, user) message timestamps for the discussion flood
# limit in on_group_message. In-memory only; buckets are pruned
# to the last minute on every message from that user.
_RATE = {}
# Rank names are this publishing bot's own, not Jabal's
# (Khaled 2027-01-01: «الرتب غير اساميهم مو تخليها نفس جبل»).
RANK_LABELS = {
    "owner": ("المالك", "Owner"),
    "admin": ("مسؤول البوت", "Bot operator"),
    "manager": ("نائب النشر", "Publishing deputy"),
    "supervisor": ("حارس النقاش", "Discussion guardian"),
    "editor": ("ناشر", "Publisher"), "vip": ("مساعد", "Assistant"),
    "viewer": ("متابع", "Follower"),
}
# Ranks that must be real Telegram admins with posting permission in
# the channel itself. VIP/viewer are bot-internal ranks the channel
# owner grants for scheduling/viewing only; they never manage the
# channel, its staff, or its protection settings.
TELEGRAM_ADMIN_RANKS = ("owner", "admin", "manager", "supervisor")


def rank_label(rank, lang="ar"):
    ar, en = RANK_LABELS.get(rank, (str(rank), str(rank)))
    return en if lang == "en" else ar


def rank_can(rank, action):
    return core.role_can(rank, action)


def _now():
    return core.iso(datetime.now(timezone.utc))


def _lang(B, uid):
    return B.user_language(uid)


def _t(B, lang, ar, en):
    return en if lang == "en" else ar


def _btn(text, data):
    return InlineKeyboardButton(core.strip_emojis(text) or text,
                                callback_data=data)


def _back(B, lang, target="jb:hub"):
    return [_btn(_t(B, lang, "الرجوع", "Back"), target)]


# ------------------------------------------------------------ channels
def is_group_doc(ch):
    """Standalone group record (Khaled 2027-01-01: include groups
    only where group nature fits).  Legacy docs are channels."""
    return (ch or {}).get("chat_type") in ("group", "supergroup")


def canonical_channels(B):
    """One record per Telegram channel, earliest adder wins.

    Legacy duplicate records (same chat_id added by two people
    before this rule) collapse to the first record so a channel is
    never listed, scheduled, or published from two records."""
    seen, out = set(), []
    for ch in B.channels():
        key = ch.get("chat_id")
        if key in seen:
            continue
        seen.add(key)
        out.append(ch)
    return out


def canonical_channel(B, ch_id):
    ch = B.store.get("channels", ch_id)
    if not ch:
        return None
    for cand in canonical_channels(B):
        if cand.get("chat_id") == ch.get("chat_id"):
            return cand
    return ch


def staff_of(ch):
    """Staff entries, one per user, duplicates resolved safely.

    Malformed entries (old/restored data) must not crash every
    channel access check (sim 2027-01-01 12:58).  A duplicated
    user (legacy data, a settings copy, a concurrent write) used
    to resolve as "first record wins", so a stale first entry
    could keep a demoted/revoked person at the old rank.  Now the
    most restrictive reading wins deterministically: lowest rank
    (an invalid rank anywhere voids the entry), suspended if any
    copy is suspended, earliest expiry, latest restriction.  The
    owner repairs a duplicate by re-adding the person, which
    writes one fresh entry.  Entries without a usable user id
    are kept as-is; they grant nothing."""
    raw = (ch or {}).get("staff") or []
    if not isinstance(raw, list):
        return []
    out, by_user = [], {}
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        uid = core.safe_int(entry.get("user_id"))
        if not uid:
            out.append(entry)
            continue
        if uid not in by_user:
            merged = dict(entry)
            by_user[uid] = merged
            out.append(merged)
            continue
        merged = by_user[uid]
        ranks = [merged.get("rank") or "viewer",
                 entry.get("rank") or "viewer"]
        if any(r not in RANKS for r in ranks):
            merged["rank"] = ""  # ambiguous copy: grants nothing
        else:
            merged["rank"] = max(ranks, key=RANKS.index)
        if not core.safe_bool(entry.get("access_ok", True), True):
            merged["access_ok"] = False
        for field, pick in (("expires_at", min),
                            ("restricted_until", max)):
            stamps = [core.parse_iso(merged.get(field)),
                      core.parse_iso(entry.get(field))]
            stamps = [s for s in stamps if s is not None]
            if stamps:
                merged[field] = core.iso(pick(stamps))
        for field in ("name", "username", "added_at"):
            if not merged.get(field) and entry.get(field):
                merged[field] = entry[field]
    return out


def staff_rank(ch, uid):
    for entry in staff_of(ch):
        if core.safe_int(entry.get("user_id")) == core.safe_int(uid) \
                and core.safe_int(uid):
            if not core.safe_bool(entry.get("access_ok", True), True):
                return None
            expires = core.parse_iso(entry.get("expires_at"))
            if expires and expires <= datetime.now(timezone.utc):
                return None  # temporary permission ended
            # Missing rank is a legacy viewer; an explicitly
            # empty/invalid rank (ambiguous duplicate) grants
            # nothing.
            rank = entry.get("rank", "viewer")
            return rank if rank in RANKS else None
    return None


def channel_rank(B, ch, uid):
    """The user's rank on this one channel record, or None."""
    if not ch:
        return None
    if core.safe_int(ch.get("added_by")) == core.safe_int(uid) \
            and core.safe_int(uid):
        return "owner"
    global_role = B.user_role(uid)
    if global_role in ("owner", "admin"):
        return global_role
    return staff_rank(ch, uid)


def channel_can(B, ch, uid, action):
    if not ch:
        return False
    if ch.get("owner_access_ok") is False \
            and action not in ("view", "recheck") \
            and B.user_role(uid) not in ("owner", "admin"):
        return False  # revoked: view/recheck only
    entry = next((e for e in staff_of(ch)
                  if core.safe_int(e.get("user_id"))
                  == core.safe_int(uid) and core.safe_int(uid)), None)
    if entry is not None and staff_restricted(entry) \
            and action != "view":
        return False
    rank = channel_rank(B, ch, uid)
    if rank is None:
        return False
    if rank == "owner":
        return True
    return core.role_can(rank, action)


async def ensure_channel_access(B, bot, ch, uid, action):
    """Sensitive actions re-verify Telegram adminship live.

    Targeted at the actor only (short cache, fail closed), not a
    full channel recheck of owner, bot and every staff member:
    that stays hourly / on the recheck button."""
    if not ch or not channel_can(B, ch, uid, action):
        return False, ch
    ok, fresh = await verify_actor_fresh(B, bot, ch, uid)
    return ok and channel_can(B, fresh, uid, action), fresh


def accessible_channels(B, uid):
    return [c for c in canonical_channels(B)
            if channel_rank(B, c, uid) is not None]


def own_channels(B, uid):
    return [c for c in canonical_channels(B)
            if c.get("added_by") == uid]


async def verify_member(bot, chat_id, user_id, chat_type=None):
    """(ok, reason): real Telegram admin with posting permission.

    Creator counts. A plain member, an admin without posting
    permission, or someone Telegram cannot confirm is refused.
    Groups: can_post_messages is channel-only, an admin posts by
    nature, so that check applies to channels only."""
    group = chat_type in ("group", "supergroup")
    noun = "المجموعة" if group else "القناة"
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except TelegramError as exc:
        return False, f"تعذر التحقق من إشرافيتك في {noun}: {exc}"
    status = getattr(member, "status", "")
    if status == "creator":
        return True, ""
    if status != "administrator":
        return False, f"أنت مو مشرف في هذي {noun}."
    if not group and getattr(member, "can_post_messages", None) is False:
        return False, "أنت مشرف لكن بدون صلاحية نشر الرسائل."
    return True, ""


async def is_creator(bot, chat_id, user_id):
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except TelegramError:
        return False
    return getattr(member, "status", "") == "creator"


async def verify_bot_member(bot, chat_id, chat_type=None):
    try:
        bot_id = getattr(bot, "id", None) or (await bot.get_me()).id
    except TelegramError as exc:
        return False, f"تعذر التحقق من البوت: {exc}"
    return await verify_member(bot, chat_id, bot_id,
                               chat_type=chat_type)


# Short-lived proof that a Telegram-admin-rank actor (owner,
# publishing deputy, discussion guardian) still is one.  The
# hourly recheck alone left a removed guardian able to delete,
# ban, restrict, publish rules or announce for up to an hour;
# sensitive actions now verify at the moment they run.  Only the
# actor is checked (never every message, never view screens),
# a positive proof is reused for a minute so a burst of actions
# costs one Telegram call, and doubt fails closed.
_ADMIN_PROOF = {}   # (channel_doc, chat_id, uid) -> (expiry, ok)
_ADMIN_LOCKS = {}   # same key -> asyncio.Lock (one live check)
ADMIN_PROOF_TTL = 60.0        # seconds a positive proof is reused
ADMIN_PROOF_NEG_TTL = 15.0    # shorter: recovery is not delayed


def _proof_key(ch, uid, bot=None):
    # Bot identity included: a proof is only reused through the
    # same bot connection that earned it.
    return (id(bot), str((ch or {}).get("id") or ""),
            (ch or {}).get("chat_id"),
            core.safe_int(uid))


def _proof_store(ch, uid, ok, bot=None):
    ttl = ADMIN_PROOF_TTL if ok else ADMIN_PROOF_NEG_TTL
    if len(_ADMIN_PROOF) > 4096:
        now = time.monotonic()
        for key in [k for k, (exp, _ok) in _ADMIN_PROOF.items()
                    if exp <= now]:
            _ADMIN_PROOF.pop(key, None)
    _ADMIN_PROOF[_proof_key(ch, uid, bot)] = (time.monotonic() + ttl, ok)


def _proof_clear_channel(ch):
    doc = str((ch or {}).get("id") or "")
    for key in [k for k in _ADMIN_PROOF if k[1] == doc]:
        _ADMIN_PROOF.pop(key, None)


def _mark_actor_revoked(B, ch, uid):
    """Persist a fresh "no longer admin" for this actor only.

    Reloads the stored doc first so a stale in-memory copy cannot
    overwrite concurrent changes; returns the freshest doc."""
    doc = None
    try:
        doc = B.store.get("channels", ch.get("id"))
    except Exception:
        doc = None
    if not isinstance(doc, dict) or not doc:
        return ch
    changed = False
    if core.safe_int(doc.get("added_by")) == core.safe_int(uid) \
            and core.safe_int(uid):
        if doc.get("owner_access_ok", True):
            doc["owner_access_ok"] = False
            changed = True
    else:
        staff = staff_of(doc)
        for entry in staff:
            if core.safe_int(entry.get("user_id")) \
                    == core.safe_int(uid) \
                    and entry.get("access_ok", True):
                entry["access_ok"] = False
                changed = True
        if changed:
            doc["staff"] = staff
    if changed:
        try:
            B.store.put("channels", doc["id"], doc)
        except Exception:
            pass
        try:
            log_staff(B, doc, uid, "تعليق صلاحية",
                      "ما عاد مشرفًا فعليًا عند فحص فعل حساس")
        except Exception:
            pass
    return doc


async def verify_actor_fresh(B, bot, ch, uid, force=False):
    """(ok, ch): may this actor run a sensitive action right now?

    Bot owner/operator and bot-internal ranks (editor and below,
    whose grant the channel owner revokes inside the bot) need
    no Telegram proof.  Owner/deputy/guardian must still be real
    Telegram admins with posting permission in the channel (or
    admins of the standalone group), proven live or by a proof
    under a minute old.  Any doubt -- not an admin, no posting
    permission, Telegram unreachable, malformed record -- is a
    refusal, and a proven loss is persisted at once instead of
    waiting for the hourly recheck."""
    if not ch or not core.safe_int(uid):
        return False, ch
    try:
        if B.user_role(uid) in ("owner", "admin"):
            return True, ch
    except Exception:
        pass
    rank = channel_rank(B, ch, uid)
    if rank is None:
        return False, ch
    if rank not in TELEGRAM_ADMIN_RANKS:
        return True, ch
    if not ch.get("chat_id"):
        return False, ch
    key = _proof_key(ch, uid, bot)
    if not force:
        proof = _ADMIN_PROOF.get(key)
        if proof and proof[0] > time.monotonic():
            return proof[1], ch
    lock = _ADMIN_LOCKS.get(key)
    if lock is None:
        if len(_ADMIN_LOCKS) > 4096:
            for k in [k for k, v in _ADMIN_LOCKS.items()
                      if not v.locked()]:
                _ADMIN_LOCKS.pop(k, None)
        lock = _ADMIN_LOCKS[key] = asyncio.Lock()
    async with lock:
        if not force:
            proof = _ADMIN_PROOF.get(key)
            if proof and proof[0] > time.monotonic():
                return proof[1], ch
        try:
            ok, _reason = await verify_member(
                bot, ch["chat_id"], core.safe_int(uid),
                chat_type=ch.get("chat_type"))
        except Exception:
            ok = False  # unverifiable is refused, never assumed
        _proof_store(ch, uid, ok, bot)
        if not ok:
            return False, _mark_actor_revoked(B, ch, uid)
        return True, ch


async def _fresh_channels(B, bot, channels, uid, force=False):
    """(verified, skipped): channels where the actor's adminship
    is proven right now, and the rest.  Multi-channel sensitive
    actions run only on the verified set."""
    verified, skipped = [], []
    for ch in channels or []:
        ok, fresh = await verify_actor_fresh(
            B, bot, ch, uid, force=force)
        (verified if ok else skipped).append(fresh if ok else ch)
    return verified, skipped


async def recheck_channel_access(B, bot, ch, notify=True):
    """Re-verify owner (and manager/supervisor staff) still admins.

    Losing Telegram adminship loses bot control at this check: the
    channel is marked revoked, publishing pauses, and staff who
    lost adminship are suspended until the owner re-approves them.
    Returns the updated channel doc."""
    changed = []
    ok, _reason = await verify_member(
        bot, ch["chat_id"], ch.get("added_by"),
        chat_type=ch.get("chat_type"))
    bot_ok, _breason = await verify_bot_member(
        bot, ch["chat_id"], chat_type=ch.get("chat_type"))
    was_ok = ch.get("owner_access_ok", True)
    was_bot_ok = ch.get("bot_access_ok", True)
    ch["owner_access_ok"] = ok
    ch["bot_access_ok"] = bot_ok
    ch["access_checked_at"] = _now()
    staff = staff_of(ch)
    for entry in staff:
        if entry.get("rank") in TELEGRAM_ADMIN_RANKS:
            sok, _ = await verify_member(
                bot, ch["chat_id"], int(entry.get("user_id") or 0),
                chat_type=ch.get("chat_type"))
            if entry.get("access_ok", True) and not sok:
                changed.append(entry)
            entry["access_ok"] = sok
    if staff:
        ch["staff"] = staff
    B.store.put("channels", ch["id"], ch)
    # This full check supersedes any short proof for the channel.
    _proof_clear_channel(ch)
    _proof_store(ch, ch.get("added_by"), ok, bot)
    for entry in staff:
        if entry.get("rank") in TELEGRAM_ADMIN_RANKS:
            _proof_store(ch, entry.get("user_id"),
                         bool(entry.get("access_ok")), bot)
    if notify and was_ok and not ok:
        await _send(B, bot, ch.get("added_by"),
                    f"فقدت التحكم في قناة {ch.get('title')} في البوت: "
                    "ما عادك مشرفًا فيها بصلاحية نشر، فأوقفت النشر "
                    "فيها. إذا رجعت مشرفًا افتح القناة في البوت "
                    "لإعادة الفحص.")
    if notify and was_bot_ok and not bot_ok:
        await _send(B, bot, ch.get("added_by"),
                    f"البوت ما عاد مشرفًا بصلاحية نشر في قناة "
                    f"{ch.get('title')}، فتوقف النشر فيها حتى ترجعه "
                    "أدمن بصلاحية نشر.")
    for entry in changed:
        await _send(B, bot, ch.get("added_by"),
                    f"عضو الطاقم {entry.get('user_id')} "
                    f"({rank_label(entry.get('rank'))}) ما عاد مشرفًا "
                    f"في قناة {ch.get('title')}، فعُلّقت صلاحيته "
                    "حتى تعيد اعتماده.")
    return ch


async def recheck_all_access(B, app):
    for ch in canonical_channels(B):
        try:
            await recheck_channel_access(B, app.bot, ch)
        except Exception as exc:  # never break the scheduler
            print(f"[jabal] access recheck failed: {exc!r}")


async def _send(B, bot, chat_id, text, reply_markup=None):
    if not chat_id:
        return None
    pace = getattr(B, "send_pace", None)
    if pace is not None:
        await pace(chat_id)
    try:
        if reply_markup is not None:
            return await bot.send_message(chat_id, text,
                                          reply_markup=reply_markup)
        return await bot.send_message(chat_id, text)
    except Exception as exc:
        retry = getattr(exc, "retry_after", None)
        if retry is None:
            return None
        import asyncio as _a
        await _a.sleep(float(retry) + 1)
        try:
            if reply_markup is not None:
                return await bot.send_message(
                    chat_id, text, reply_markup=reply_markup)
            return await bot.send_message(chat_id, text)
        except TelegramError:
            return None


def access_blocked(ch):
    return ch.get("owner_access_ok") is False \
        or ch.get("bot_access_ok") is False


# ------------------------------------------------------- audit helpers
ADS_PRICE_MIN = 10
ADS_PRICE_MAX = 100000
ADS_DAYS_MIN = 1
ADS_DAYS_MAX = 30
ADS_BROWSE_PAGE_SIZE = 10


def _valid_ad_offer(offer):
    """(price, days) for a stored ad offer, or None.  Giant or
    malformed stored prices are rejected, never clamped/displayed
    as if the owner had agreed to them."""
    if not isinstance(offer, dict) \
            or not core.safe_bool(offer.get("enabled")):
        return None
    price = _cb_int(offer.get("price"))
    days = _cb_int(offer.get("days"))
    if price is None or days is None \
            or not ADS_PRICE_MIN <= price <= ADS_PRICE_MAX \
            or not ADS_DAYS_MIN <= days <= ADS_DAYS_MAX:
        return None
    return price, days


_RANK_STRENGTH = {"owner": 6, "admin": 5, "manager": 4,
                  "supervisor": 3, "editor": 2, "vip": 1,
                  "viewer": 0}


def _cb_int(value, default=None):
    """Strict int for callback/button data: forged values (text,
    superscript digits that pass isdigit(), thousand-digit strings
    that trip int()'s conversion limit) return default quietly
    instead of raising in a handler."""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value if abs(value) < 10 ** 19 else default
    if isinstance(value, str) and re.fullmatch(
            r"-?(?:0|[1-9][0-9]{0,18})", value):
        return int(value)
    return default


def publish_block_reason(B, ch, lang="ar"):
    """Why nothing may publish to this channel right now, or "".

    Announcements, rules and the index must all respect the same
    stops as scheduled publishing: an owner emergency stop, a
    paused channel, and unconfirmed adminship.  A channel whose
    owner was emergency-stopped as a user is stopped too."""
    if not ch:
        return _t(B, lang, "القناة غير موجودة.",
                  "Channel not found.")
    owner_doc = {}
    if B is not None and getattr(B, "store", None) is not None \
            and ch.get("added_by"):
        owner_doc = B.store.get(
            "users", str(ch.get("added_by"))) or {}
    if ch.get("emergency_stopped") \
            or owner_doc.get("emergency_stopped_user"):
        return _t(B, lang,
                  "النشر موقوف طارئًا في هذه القناة.",
                  "Publishing is emergency-stopped on this "
                  "channel.")
    if access_blocked(ch):
        return _t(B, lang,
                  "النشر موقوف: الإشرافية غير مؤكدة. تأكد أنك "
                  "والبوت مشرفان بصلاحية نشر ثم أعد الفحص من "
                  "صفحة القناة.",
                  "Publishing is paused: adminship is not "
                  "confirmed.")
    if ch.get("paused"):
        return _t(B, lang, "النشر موقوف مؤقتًا في هذه القناة.",
                  "Publishing is paused on this channel.")
    return ""


async def ban_shield_reason(B, bot, actor_id, target_id,
                            username="", channels=(),
                            lang="ar", actor_username=""):
    """Shield for multi/global/report bans, or "" when bannable.

    Never ban: yourself, the bot owner/operator, a channel owner,
    staff of equal or higher rank than the actor on any channel in
    scope, or a real Telegram admin (creator/administrator) of a
    channel/discussion in scope.  One shielded channel blocks the
    whole ban, so no blacklist entry can leak onto it."""
    target = _cb_int(target_id)
    actor = _cb_int(actor_id)
    uname = (username or "").strip().lstrip("@").lower()
    actor_uname = (actor_username or "").strip().lstrip(
        "@").lower()
    if target and actor and target == actor:
        return _t(B, lang, "ما تقدر تحظر نفسك.",
                  "You cannot ban yourself.")
    if uname and actor_uname and uname == actor_uname:
        return _t(B, lang, "ما تقدر تحظر نفسك.",
                  "You cannot ban yourself.")
    if target:
        role = None
        try:
            role = B.user_role(target)
        except Exception:
            role = None
        owner_ids = getattr(B, "OWNER_IDS", None) or ()
        if role in ("owner", "admin") or target in owner_ids:
            return _t(B, lang,
                      "ما ينحظر مالك البوت أو مسؤول البوت.",
                      "The bot owner/operator cannot be banned.")
    channels = [c for c in (channels or ()) if c]
    for ch in channels:
        if target and core.safe_int(ch.get("added_by")) == target:
            return _t(B, lang,
                      "ما ينحظر مالك القناة.",
                      "The channel owner cannot be banned.")
        actor_rank = channel_rank(B, ch, actor) if actor else None
        actor_strength = _RANK_STRENGTH.get(actor_rank, -1)
        if target:
            target_rank = channel_rank(B, ch, target)
            if target_rank in ("manager", "supervisor"):
                # Supervising staff are shielded whoever asks;
                # remove the rank first, then ban as a member.
                return _t(
                    B, lang,
                    "ما ينحظر طاقم مشرف (نائب نشر أو حارس "
                    "نقاش). أزل رتبته أولًا إن لزم.",
                    "Supervising staff cannot be banned; "
                    "remove the rank first if needed.")
            if target_rank is not None and _RANK_STRENGTH.get(
                    target_rank, -1) >= actor_strength:
                return _t(
                    B, lang,
                    "ما ينحظر من رتبته مساوية لرتبتك أو أعلى "
                    f"في قناة {ch.get('title')}.",
                    "Cannot ban equal or higher rank on "
                    f"{ch.get('title')}.")
        if uname:
            for entry in staff_of(ch):
                entry_uname = str(entry.get("username") or "") \
                    .strip().lstrip("@").lower()
                if entry_uname and entry_uname == uname:
                    rank = entry.get("rank")
                    if rank in ("manager", "supervisor") or \
                            _RANK_STRENGTH.get(rank, -1) \
                            >= actor_strength:
                        return _t(
                            B, lang,
                            "ما ينحظر طاقم مشرف أو من رتبته "
                            "مساوية لرتبتك أو أعلى.",
                            "Cannot ban supervising staff or "
                            "equal/higher rank.")
    if target and bot is not None and hasattr(
            bot, "get_chat_member"):
        seen = set()
        for ch in channels:
            for chat_id in (ch.get("chat_id"),
                            ch.get("discussion_group_id")):
                if not chat_id or chat_id in seen:
                    continue
                seen.add(chat_id)
                try:
                    member = await bot.get_chat_member(
                        chat_id, target)
                except Exception:
                    # Stored-rank shield above already applied;
                    # Telegram itself refuses to ban its admins,
                    # and a non-member lookup may legitimately
                    # fail, so an unverifiable lookup alone does
                    # not block banning a plain member.
                    continue
                if getattr(member, "status", "") in (
                        "creator", "administrator"):
                    return _t(
                        B, lang,
                        "ما ينحظر مشرف فعلي في القناة أو "
                        "مجموعة نقاشها.",
                        "A real Telegram admin cannot be "
                        "banned.")
    return ""


# ------------------------------------------------------------- texts
def ranks_explanation(lang="ar"):
    if lang == "en":
        return (
            "How channel ranks work\n\n"
            "One Telegram channel is ONE record in the bot, never "
            "duplicated. The first person who adds it is its owner "
            "in the bot. If a second channel admin adds the same "
            "channel, they do not become a second owner: they send "
            "a join request, and the owner approves them with a "
            "rank. Everyone then works on the same channel and the "
            "same scheduled posts, each with their rank's powers, "
            "so nothing is scheduled twice.\n\n"
            "Security: nobody can add a channel that is not "
            "theirs. The adder must be a real Telegram admin of "
            "the channel with posting permission, and the bot must "
            "be an admin too. If adminship is removed later, "
            "control is lost at the next check and publishing "
            "pauses.\n\n"
            "Ranks, strongest first:\n"
            "- Owner: everything, approves staff and "
            "ranks.\n"
            "- Publishing deputy: channels, blacklist, control "
            "group, backup. Must be a real channel admin.\n"
            "- Discussion guardian: moderation, rules, welcome. "
            "Must be a real channel admin.\n"
            "- Publisher: schedule, media, templates, delete "
            "posts.\n"
            "- Assistant: schedule and publish own posts only.\n"
            "- Follower: view only.")
    return (
        "كيف تشتغل رتب القناة\n\n"
        "القناة الوحدة سجل واحد في البوت، ما تتكرر أبدًا. أول من "
        "يضيفها هو مالكها في البوت. إذا أضافها مشرف ثانٍ في نفس "
        "القناة ما يصير مالكًا ثانيًا: يرسل طلب انضمام، والمالك "
        "يوافق عليه برتبة يحددها. بعدها الكل يشتغل على نفس "
        "القناة ونفس المنشورات المجدولة، كل واحد بصلاحيات رتبته، "
        "فما تنجدول الأشياء مرتين.\n\n"
        "الأمان: ما أحد يقدر يضيف قناة ماهي له. لازم يكون مشرفًا "
        "فعليًا في القناة بصلاحية نشر، والبوت نفسه مشرف فيها. "
        "وإذا أُزيلت إشرافيته بعدين يفقد التحكم عند الفحص التالي "
        "ويتوقف النشر.\n\n"
        "الرتب من الأقوى:\n"
        "- المالك: كل شيء، ويوافق على الطاقم والرتب.\n"
        "- نائب النشر: القنوات والقائمة السوداء ومجموعة التحكم "
        "والنسخة الاحتياطية. لازم مشرف فعلي في القناة.\n"
        "- حارس النقاش: الحماية والقوانين والترحيب. لازم مشرف "
        "فعلي في القناة.\n"
        "- ناشر: جدولة ووسائط وقوالب وحذف منشورات.\n"
        "- مساعد: يجدول وينشر منشوراته فقط.\n"
        "- متابع: عرض فقط.")


# ------------------------------------------- custom bot display name
# Khaled 2027-01-01: owner-chosen name shown at the top of the
# bot's own group messages (welcome, rules, warnings, protection
# actions). Telegram's real bot name never changes; the screen
# says so plainly.
BOT_NAME_MAX = 32
_BOT_NAME_FORBIDDEN = (
    "telegram", "تلجرام", "تليجرام", "تلغرام", "تيليغرام",
    "تيليجرام", "botfather", "support",
    "دعم", "admin", "administrator", "مشرف", "owner", "مالك",
    "official", "رسمي", "verified", "موثق", "موثّق",
    "إدارة", "ادارة", "إداره", "اداره", "management", "security",
    "أمني", "امني")


def clean_bot_display_name(raw):
    """(name, error_ar) — strict: no links, usernames, markup,
    control/format characters, or impersonation words."""
    raw = str(raw or "")
    if any(unicodedata.category(c).startswith("C")
           and c not in "\t" for c in raw):
        return "", "الاسم فيه رموز مخفية غير مسموحة."
    name = " ".join(raw.split())
    if not name:
        return "", "اكتب اسمًا أولًا."
    if len(name) > BOT_NAME_MAX:
        return "", f"الاسم أطول من {BOT_NAME_MAX} حرفًا."
    if any(unicodedata.category(c).startswith("C") for c in name):
        return "", "الاسم فيه رموز مخفية غير مسموحة."
    if any(c in name for c in "@\\/._*`[]()~>#+=|{}!?:;\"'<>"):
        return "", "الاسم بلا روابط أو يوزرات أو رموز تنسيق."
    if extract_urls(name) or "http" in name.lower() \
            or "www" in name.lower():
        return "", "الاسم بلا روابط."
    # Tatweel/diacritics must not disguise a forbidden word
    # («مشــرف», «دعْم»).
    low = re.sub(r"[\u0640\u064b-\u0652]", "", name.lower())
    if any(w in low for w in _BOT_NAME_FORBIDDEN):
        return "", ("الاسم يوحي بانتحال جهة رسمية أو مشرف، "
                    "اختر اسمًا آخر.")
    if not any(c.isalpha() for c in name):
        return "", "الاسم يحتاج حروفًا."
    return name, ""


def bot_display_name(ch):
    """Stored name re-cleaned on every read, so malformed or
    restored data can never inject links or markup."""
    name, _err = clean_bot_display_name(
        (ch or {}).get("bot_display_name"))
    return name


def signed_text(ch, text):
    """Prefix the owner's chosen name to a bot group message."""
    name = bot_display_name(ch)
    text = str(text or "")
    if not name or text.startswith(name + "\n"):
        return text
    return f"{name}\n{text}"


def _bot_name_owner_ok(ch, uid):
    return bool(ch) and core.safe_int(ch.get("added_by")) == \
        core.safe_int(uid) and bool(core.safe_int(uid))


async def show_bot_name(B, update, context, ch_id, notice=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    ch = canonical_channel(B, ch_id)
    if not _bot_name_owner_ok(ch, uid):
        await show_hub(B, update, context)
        return
    name = bot_display_name(ch)
    current = name or _t(B, lang, "الافتراضي (بلا اسم مخصص)",
                         "Default (no custom name)")
    lines = [
        _t(B, lang, f"اسم البوت في {ch.get('title')}",
           f"Bot name in {ch.get('title')}"),
        _t(B, lang,
           "الاسم اللي تختاره يظهر أول رسائل البوت داخل "
           "مجموعتك أو قناتك: الترحيب والقوانين والتحذيرات "
           "وإجراءات الحماية. اسم البوت الأصلي في تلجرام "
           "ما يتغير، ولا يتغير في قائمة الأعضاء.",
           "Your chosen name appears at the top of the bot's "
           "messages in your group or channel: welcome, rules, "
           "warnings and protection actions. The bot's real "
           "Telegram name does not change, nor in the member "
           "list."),
        _t(B, lang,
           "تقدر تغيره بأمر كتابي أيضًا: «غير اسمك في مجموعتي "
           "إلى حارس المجموعة» أو «ارجع لاسمك الافتراضي في "
           "المجموعة»، وتظهر لك معاينة قبل الحفظ.",
           "You can also say: \"call yourself Group Guard in "
           "my group\" or \"reset your name in my group\"; "
           "you preview before saving."),
        _t(B, lang, f"الحالي: {current}", f"Current: {current}"),
    ]
    if name:
        lines += ["", _t(B, lang, "معاينة:", "Preview:"),
                  signed_text(ch, welcome_text(
                      ch, _t(B, lang, "عضو جديد", "new member"),
                      lang))]
    rows = [[_btn(_t(B, lang, "تغيير الاسم", "Change name"),
                  f"jb:botname_edit:{ch['id']}")]]
    if name:
        rows.append([_btn(
            _t(B, lang, "الرجوع للافتراضي", "Back to default"),
            f"jb:botname_clear:{ch['id']}")])
    rows.append(_back(B, lang, f"jb:protect:{ch['id']}"))
    await B.render(update, context,
                   (notice + "\n\n" if notice else "")
                   + "\n\n".join(lines),
                   reply_markup=InlineKeyboardMarkup(rows))


# Changing that name by words (Khaled 2027-01-01: «واقدر اخليه
# يغير اسمه في المجموعة بالكلام؟»). Anchored imperative only, so
# a joke or a negated sentence mid-chat never runs; the target is
# resolved among the requester's OWN channels/groups only, and
# the same preview + confirmation + cleaning as the button flow
# applies before anything is saved.
_BOT_NAME_VERB = (r"(?:غيّ?ر|بدّ?ل|خلّ?ي?|سمّ?ي?|اجعل)")
_BOT_NAME_OBJ = r"(?:اسمك|اسم البوت|نفسك)"
_BOT_NAME_TARGET = (
    r"في\s+(?P<kind>مجموعتي|قناتي|المجموعة|القناة|"
    r"مجموعة|مجموعه|قناة|قناه)"
    r"(?:\s+(?P<target>.+?))?")
_BOT_NAME_PATTERNS = (
    # غير اسمك في مجموعة كذا إلى حارس المجموعة
    re.compile(r"^" + _BOT_NAME_VERB + r"\s+" + _BOT_NAME_OBJ
               + r"\s+" + _BOT_NAME_TARGET
               + r"\s+(?:إلى|الى)\s+(?P<name>.+)$"),
    # غير اسمك إلى حارس المجموعة في قناتي
    re.compile(r"^" + _BOT_NAME_VERB + r"\s+" + _BOT_NAME_OBJ
               + r"\s+(?:إلى|الى)\s+(?P<name>.+?)\s+"
               + _BOT_NAME_TARGET + r"$"),
    # سم نفسك حارس المجموعة في قناتي
    re.compile(r"^سمّ?ي?\s+نفسك\s+(?P<name>.+?)\s+"
               + _BOT_NAME_TARGET + r"$"),
    # غير اسمك إلى حارس المجموعة (no target named)
    re.compile(r"^" + _BOT_NAME_VERB + r"\s+" + _BOT_NAME_OBJ
               + r"\s+(?:إلى|الى)\s+(?P<name>.+)$"),
    re.compile(r"^سمّ?ي?\s+نفسك\s+(?P<name>.+)$"),
    # English: rename yourself in my channel to X /
    # call yourself X in group Y / change your name to X
    re.compile(r"^(?:rename|change)\s+(?:yourself|your name|"
               r"the bot name)\s+in\s+(?:my\s+)?"
               r"(?P<kind>group|channel)"
               r"(?:\s+(?P<target>.+?))?\s+to\s+(?P<name>.+)$",
               re.I),
    re.compile(r"^call\s+yourself\s+(?P<name>.+?)\s+in\s+"
               r"(?:my\s+)?(?P<kind>group|channel)"
               r"(?:\s+(?P<target>.+))?$", re.I),
    re.compile(r"^(?:rename|change)\s+(?:yourself|your name|"
               r"the bot name)\s+to\s+(?P<name>.+)$", re.I),
    re.compile(r"^call\s+yourself\s+(?P<name>.+)$", re.I),
)
_BOT_NAME_RESET_PATTERNS = (
    re.compile(r"^(?:ارجع|رجّ?ع)\s+(?:ل)?(?:اسمك|الاسم)\s+"
               r"الافتراضي(?:\s+" + _BOT_NAME_TARGET + r")?$"),
    re.compile(r"^(?:ارجع|رجّ?ع)\s+" + _BOT_NAME_TARGET
               + r"\s+(?:ل)?(?:اسمك|الاسم)\s+الافتراضي$"),
    re.compile(r"^reset\s+(?:your name|the bot name)"
               r"(?:\s+in\s+(?:my\s+)?"
               r"(?P<kind>group|channel)"
               r"(?:\s+(?P<target>.+))?)?$", re.I),
)


def _bot_name_kind(word):
    word = (word or "").strip().lower()
    if word in ("مجموعتي", "المجموعة", "مجموعة", "مجموعه",
                "group"):
        return "group"
    if word in ("قناتي", "القناة", "قناة", "قناه", "channel"):
        return "channel"
    return None


def parse_bot_name_word_request(text):
    """{action, name, kind, target} or None. Pure and anchored:
    «لا تغير اسمك…» and «ودي أغير اسمك هههه» never match."""
    raw = " ".join(str(text or "").split()).strip()
    raw = re.sub(r"^(?:يا\s*بوت|يابوت)[،,]?\s+", "", raw)
    raw = raw.rstrip(".").strip()
    if not raw or len(raw) > 300:
        return None
    for pattern in _BOT_NAME_RESET_PATTERNS:
        match = pattern.match(raw)
        if match:
            groups = match.groupdict()
            return {"action": "reset", "name": "",
                    "kind": _bot_name_kind(groups.get("kind")),
                    "target": (groups.get("target") or "").strip()}
    for pattern in _BOT_NAME_PATTERNS:
        match = pattern.match(raw)
        if match:
            groups = match.groupdict()
            name = (groups.get("name") or "").strip()
            name = name.strip("«»\"'").strip()
            target = (groups.get("target") or "").strip()
            # «في قناتي» generic: a captured target that is only
            # the possessive tail is not a channel name.
            if target in ("ي", "تي"):
                target = ""
            if not name:
                return None
            return {"action": "set", "name": name,
                    "kind": _bot_name_kind(groups.get("kind")),
                    "target": target}
    return None


def _bot_name_norm(value):
    value = str(value or "").strip().lstrip("@").lower()
    value = re.sub(r"[إأآ]", "ا", value)
    value = value.replace("ة", "ه").replace("ى", "ي")
    return " ".join(value.split())


def _bot_name_targets(B, uid, kind, target):
    """Owned records only — staff and strangers resolve to none,
    and other people's channels are never named or leaked."""
    mine = [c for c in canonical_channels(B)
            if _bot_name_owner_ok(c, uid)]
    if kind == "group":
        mine = [c for c in mine if is_group_doc(c)]
    elif kind == "channel":
        mine = [c for c in mine if not is_group_doc(c)]
    wanted = _bot_name_norm(target)
    if not wanted:
        return mine
    exact = [c for c in mine if wanted in (
        _bot_name_norm(c.get("title")),
        _bot_name_norm(c.get("username")))]
    if exact:
        return exact
    return [c for c in mine
            if wanted in _bot_name_norm(c.get("title"))
            or _bot_name_norm(c.get("title")) in wanted
            or wanted in _bot_name_norm(c.get("username"))]


async def show_bot_name_preview(B, update, context, ch, name):
    """Same preview the button flow shows; nothing saved yet."""
    uid = update.effective_user.id
    lang = _lang(B, uid)
    context.user_data["jb_bot_name_pending"] = name
    preview_ch = dict(ch, bot_display_name=name)
    rows = [[_btn(_t(B, lang, "اعتماد الاسم", "Use this name"),
                  f"jb:botname_do:{ch['id']}"),
             _btn(_t(B, lang, "إلغاء", "Cancel"),
                  f"jb:botname_cancel:{ch['id']}")]]
    await B.render(update, context, _t(
        B, lang,
        f"معاينة قبل الحفظ في {ch.get('title')}:\n\n"
        + signed_text(preview_ch, welcome_text(
            preview_ch, "عضو جديد", lang))
        + "\n\n" + signed_text(
            preview_ch, "حذفت رسالتك لمخالفة حماية النقاش.")
        + "\n\nاسم البوت الأصلي في تلجرام ما يتغير، "
        "وما انحفظ شيء بعد.",
        f"Preview before saving in {ch.get('title')}:\n\n"
        + signed_text(preview_ch, welcome_text(
            preview_ch, "new member", lang))
        + "\n\n" + signed_text(
            preview_ch,
            "Your message was deleted for breaking "
            "discussion protection.")
        + "\n\nThe bot's real Telegram name does not "
          "change, and nothing is saved yet."),
        reply_markup=InlineKeyboardMarkup(rows))


async def show_bot_name_reset_preview(B, update, context, ch):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    current = bot_display_name(ch) or _t(
        B, lang, "الافتراضي أصلًا", "already the default")
    rows = [[_btn(_t(B, lang, "تأكيد الرجوع للافتراضي",
                     "Confirm back to default"),
                  f"jb:botname_clear:{ch['id']}"),
             _btn(_t(B, lang, "إلغاء", "Cancel"),
                  f"jb:botname_cancel:{ch['id']}")]]
    await B.render(update, context, _t(
        B, lang,
        f"في {ch.get('title')} الاسم الحالي: {current}.\n"
        "أرجعه للافتراضي؟ ما تغير شيء بعد.",
        f"In {ch.get('title')} the current name is: "
        f"{current}.\nBack to default? Nothing changed yet."),
        reply_markup=InlineKeyboardMarkup(rows))


async def bot_name_word_request(B, update, context, text):
    """True when the words were a bot-name request (handled)."""
    parsed = parse_bot_name_word_request(text)
    if not parsed:
        return False
    uid = update.effective_user.id
    lang = _lang(B, uid)
    name = ""
    if parsed["action"] == "set":
        name, err = clean_bot_display_name(parsed["name"])
        if err:
            await B.render(update, context, err + _t(
                B, lang,
                "\nجرّب: «غير اسمك في مجموعتي إلى حارس "
                "المجموعة».",
                "\nTry: \"call yourself Group Guard in my "
                "group\"."),
                reply_markup=InlineKeyboardMarkup(
                    [_back(B, lang)]))
            return True
    targets = _bot_name_targets(B, uid, parsed["kind"],
                                 parsed["target"])
    noun = {"group": _t(B, lang, "مجموعة", "group"),
            "channel": _t(B, lang, "قناة", "channel")}.get(
                parsed["kind"],
                _t(B, lang, "قناة أو مجموعة", "channel or group"))
    if not targets:
        await B.render(update, context, _t(
            B, lang,
            f"ما لقيت {noun} باسم «{parsed['target']}» من "
            "اللي أنت صاحبها في البوت. تغيير اسم البوت "
            "لصاحب القناة أو المجموعة فقط، لا الطاقم."
            if parsed["target"] else
            f"ما عندك {noun} أنت صاحبها في البوت بعد. "
            "تغيير اسم البوت لصاحب القناة أو المجموعة فقط.",
            "No matching owned channel or group. Only its "
            "owner can change the bot name, not staff."),
            reply_markup=InlineKeyboardMarkup([_back(B, lang)]))
        return True
    pending = {"action": parsed["action"], "name": name}
    if len(targets) > 1:
        context.user_data["jb_bot_name_word"] = pending
        rows = [[_btn(
            (core.strip_emojis(c.get("title") or noun) or noun)
            + (" [مجموعة]" if is_group_doc(c) else ""),
            f"jb:botname_pick:{c['id']}")] for c in targets]
        rows.append(_back(B, lang))
        await B.render(update, context, _t(
            B, lang, "في أي وحدة؟ اختر بزر:",
            "In which one? Pick one:"),
            reply_markup=InlineKeyboardMarkup(rows))
        return True
    context.user_data["jb_bot_name_word"] = pending
    if parsed["action"] == "reset":
        await show_bot_name_reset_preview(
            B, update, context, targets[0])
    else:
        await show_bot_name_preview(
            B, update, context, targets[0], name)
    return True


def rules_text(ch, lang="ar"):
    title = (ch or {}).get("title") or "القناة"
    custom = (ch or {}).get("rules_text") or ""
    if custom:
        return signed_text(ch, custom)
    if lang == "en":
        text_en = (f"Rules of {title}\n\n"
                "1. Respect everyone; no insults or harassment.\n"
                "2. No spam, ads, or suspicious links.\n"
                "3. Never share verification codes or passwords; "
                "admins never ask for them.\n"
                "4. Stay on the channel topic.\n"
                "5. Repeated violations may lead to a ban.")
        return signed_text(ch, text_en)
    text_ar = (f"قوانين {title}\n\n"
            "1. الاحترام للجميع، بدون إساءة أو مضايقة.\n"
            "2. ممنوع السبام والإعلانات والروابط المشبوهة.\n"
            "3. لا تشارك رمز التحقق أو كلمة المرور أبدًا، "
            "والمشرفون ما يطلبونها.\n"
            "4. خلك في موضوع القناة.\n"
            "5. تكرار المخالفة قد يؤدي للحظر.")
    return signed_text(ch, text_ar)


def security_text(lang="ar"):
    if lang == "en":
        return (
            "Security warnings\n\n"
            "- Links imitating TikTok, Snapchat, Instagram, banks, "
            "or Telegram that ask for camera access or a code are "
            "scams. Do not open them and never grant camera access.\n"
            "- Real support never asks for your verification code, "
            "password, or bot token. Anyone who asks is a scammer.\n"
            "- Check the username letter by letter; fake support "
            "accounts copy names and photos.\n"
            "- Shortened or lookalike links hide their real "
            "destination. Use the link checker below before "
            "opening a link you do not trust.\n"
            "- If you shared a code, end other sessions from "
            "Telegram Settings, Devices, immediately.")
    return (
        "تحذيرات أمنية\n\n"
        "- روابط تشبه تيك توك وسناب شات وإنستقرام والبنوك "
        "وتلجرام وتطلب وصولًا للكاميرا أو رمز تحقق هي احتيال. "
        "لا تفتحها ولا تمنح وصول الكاميرا أبدًا.\n"
        "- الدعم الحقيقي ما يطلب رمز التحقق ولا كلمة المرور ولا "
        "توكن البوت. أي أحد يطلبها محتال.\n"
        "- تأكد من اسم المستخدم حرفًا حرفًا؛ حسابات الدعم "
        "المزيفة تنسخ الأسماء والصور.\n"
        "- الروابط المختصرة أو المشابهة تخفي وجهتها الحقيقية. "
        "افحص أي رابط ما تثق فيه بزر فحص الرابط تحت قبل فتحه.\n"
        "- إذا شاركت رمزًا، أنهِ الجلسات الأخرى فورًا من إعدادات "
        "تلجرام، الأجهزة.")


_URL_RE = re.compile(
    r"(https?://[^\s<>\"']+|www\.[^\s<>\"']+|"
    r"(?:t\.me|telegram\.(?:me|dog))/[A-Za-z0-9_+/]+|"
    r"tg://[^\s<>\"']+)", re.I)


def extract_urls(text, entities=None):
    urls = []
    for ent in entities or []:
        url = getattr(ent, "url", None)
        if url:
            urls.append(url)
    for match in _URL_RE.findall(text or ""):
        urls.append(match if "://" in match else "https://" + match)
    seen, out = set(), []
    for url in urls:
        url = url.rstrip(").,،؛")
        if url.lower() not in seen:
            seen.add(url.lower())
            out.append(url)
    return out


def link_verdict(url, lang="ar"):
    reasons = core.suspicious_link_reasons(url)
    if not reasons:
        return _t(None, lang,
                  "ما لقيت علامات تصيد واضحة في ذا الرابط، لكن ذا "
                  "مو ضمان أمان كامل. تأكد من النطاق بنفسك قبل "
                  "إدخال أي بيانات.",
                  "No clear phishing signs in this link, but that "
                  "is not a full safety guarantee. Check the domain "
                  "yourself before entering any data.")
    head = _t(None, lang, "تحذير: الرابط يبدو مريبًا:",
              "Warning: this link looks suspicious:")
    return head + "\n" + "\n".join("- " + r for r in reasons)


def parse_ban_target(text):
    raw = (text or "").strip()
    # ASCII digits only, bounded length: isdigit() also accepts
    # superscripts int() rejects, and giant digit strings trip
    # int()'s conversion limit.
    if re.fullmatch(r"[0-9]{1,19}", raw):
        return int(raw), ""
    if raw.startswith("@") and re.fullmatch(r"@[A-Za-z0-9_]{4,}", raw):
        return None, raw
    return None, ""


def index_text(B, lang="ar"):
    lines = [_t(B, lang, "فهرس شرح البوت", "Bot feature index"), ""]
    for _key, ar, en, ar_body, en_body in B.FEATURE_CATEGORIES:
        lines.append(en if lang == "en" else ar)
        body = en_body if lang == "en" else ar_body
        for line in body.splitlines():
            if re.match(r"^\d+\. ", line):
                lines.append("- " + line.split(". ", 1)[1])
        lines.append("")
    lines.append(_t(B, lang, "الأوامر:", "Commands:"))
    for command, desc in B.BOT_COMMANDS[lang if lang in ("ar", "en")
                                        else "ar"]:
        lines.append(f"/{command} - {desc}")
    return "\n".join(lines).strip()


# ---------------------------------------------------------- staff log
def log_staff(B, ch, actor_id, action, detail=""):
    """Record a staff action; mirrored to the control group."""
    if not ch:
        return None
    doc_id = core.new_id("slog_")
    doc = {"id": doc_id, "channel_doc": ch.get("id"),
           "chat_id": ch.get("chat_id"),
           "channel_title": ch.get("title") or "",
           "actor_id": actor_id, "action": action,
           "detail": str(detail or "")[:300], "at": _now()}
    B.store.put("staff_log", doc_id, doc)
    return doc


async def log_staff_notify(B, bot, ch, actor_id, action, detail=""):
    doc = log_staff(B, ch, actor_id, action, detail)
    group = control_group_of(B, (ch or {}).get("added_by"))
    limiter = getattr(B, "RATE_LIMITER", None)
    if group and doc and (limiter is None or limiter.allow(
            f"slog:{doc['channel_doc']}", 10)):
        await _send(B, bot, group,
                    f"سجل الطاقم | {doc['channel_title']}\n"
                    f"{action} | بواسطة {actor_id}"
                    + (f"\n{doc['detail']}" if doc["detail"] else ""))
    return doc


def control_group_of(B, uid):
    if not uid:
        return None
    doc = B.store.get("users", str(uid)) or {}
    return doc.get("control_group_id")


async def notify_control(B, bot, uid, text, reply_markup=None):
    group = control_group_of(B, uid)
    if group:
        return await _send(B, bot, group, text, reply_markup)
    return None


# --------------------------------------------------------------- hub
async def show_hub(B, update, context, notice=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    rows = [
        [_btn(_t(B, lang, "رتب الطاقم", "Staff ranks"), "jb:ranks"),
         _btn(_t(B, lang, "إدارة رئيسية", "Main management"),
              "jb:multi")],
        [_btn(_t(B, lang, "قوانين القناة", "Channel rules"),
              "jb:rules_pick"),
         _btn(_t(B, lang, "مجموعة التحكم", "Control group"),
              "jb:control")],
        [_btn(_t(B, lang, "القائمة السوداء", "Blacklist"),
              "jb:blacklist"),
         _btn(_t(B, lang, "حماية النقاش", "Discussion protection"),
              "jb:protect_pick")],
        [_btn(_t(B, lang, "سجل إجراءات الطاقم", "Staff action log"),
              "jb:stafflog_pick"),
         _btn(_t(B, lang, "فهرس الشرح", "Feature index"), "jb:index")],
        [_btn(_t(B, lang, "تحذيرات أمنية", "Security warnings"),
              "jb:security")],
        [_btn(_t(B, lang, "قسم الحماية", "Protection section"),
              "jb:protection"),
         _btn(_t(B, lang, "كشف القناة", "Inspect channel"),
              "jb:inspect_pick")],
        [_btn(_t(B, lang, "لوحة القناة", "Channel dashboard"),
              "jb:dashboard_pick"),
         _btn(_t(B, lang, "مسودات الطاقم", "Staff drafts"),
              "jb:drafts")],
        [_btn(_t(B, lang, "لوحة الطاقم", "Staff board"),
              "jb:staff_board"),
         _btn(_t(B, lang, "الجدول الموحد", "Unified schedule"),
              "jb:unified")],
        _back(B, lang, "settings"),
    ]
    body = _t(B, lang,
              "إدارة قناتك وحمايتها: رتب الطاقم، القوانين، مجموعة "
              "التحكم، القائمة السوداء، حماية مجموعة النقاش، "
              "سجل الطاقم، والإدارة الرئيسية لعدة قنوات مرة وحدة.",
              "Manage and protect your channel: staff ranks, "
              "rules, control group, blacklist, discussion "
              "protection, staff log, and main management across "
              "channels at once.")
    if notice:
        body = notice + "\n\n" + body
    await B.render(update, context,
                   B.styled_text(_t(B, lang, "إدارة القناة والحماية",
                                    "Channel management and "
                                    "protection"),
                                 body, B.get_user_settings(uid)),
                   reply_markup=InlineKeyboardMarkup(rows))


async def _channel_picker(B, update, context, purpose, notice=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    mine = accessible_channels(B, uid)
    if not mine:
        await B.render(update, context, _t(
            B, lang,
            "ما عندك قنوات بعد. أضف قناة من «القنوات» أولًا، ولازم "
            "تكون مشرفًا فعليًا فيها بصلاحية نشر والبوت مشرفًا فيها.",
            "No channels yet. Add one from Channels first; you "
            "must be a real admin with posting permission and the "
            "bot must be an admin too."),
            reply_markup=InlineKeyboardMarkup([_back(B, lang)]))
        return None
    if len(mine) == 1:
        return mine[0]
    rows = [[_btn(core.strip_emojis(c.get("title") or "قناة")
                  or "قناة", f"jb:{purpose}:{c['id']}")]
            for c in mine]
    rows.append(_back(B, lang))
    await B.render(update, context,
                   (notice + "\n\n" if notice else "")
                   + _t(B, lang, "اختر القناة:", "Pick a channel:"),
                   reply_markup=InlineKeyboardMarkup(rows))
    return None


async def show_ranks(B, update, context, ch_id=None, notice=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    if ch_id is None:
        ch = await _channel_picker(B, update, context, "ranks")
        if ch is None:
            return
        ch_id = ch["id"]
    ch = canonical_channel(B, ch_id)
    if not ch or channel_rank(B, ch, uid) is None:
        await show_hub(B, update, context)
        return
    # A follower is view-only: their own rank and the channel
    # name, not the owner's ID, the staff roster, or pending
    # join requests.
    viewer_only = channel_rank(B, ch, uid) == "viewer"
    lines = [ranks_explanation(lang), "",
             _t(B, lang, f"قناة: {ch.get('title')}",
                f"Channel: {ch.get('title')}")]
    if not viewer_only:
        lines.append(_t(
            B, lang, f"المالك في البوت: {ch.get('added_by')}",
            f"Owner in the bot: {ch.get('added_by')}"))
    lines.append(_t(
        B, lang,
        f"رتبتك: {rank_label(channel_rank(B, ch, uid), lang)}",
        f"Your rank: "
        f"{rank_label(channel_rank(B, ch, uid), lang)}"))
    rows = []
    for entry in ([] if viewer_only else staff_of(ch)):
        state = "" if entry.get("access_ok", True) else _t(
            B, lang, " (معلّقة: ما عاد مشرفًا)",
            " (suspended: no longer an admin)")
        lines.append(
            f"- {entry.get('name') or entry.get('user_id')} "
            f"{entry.get('username') or ''} | "
            f"{rank_label(entry.get('rank'), lang)}{state}")
        if channel_can(B, ch, uid, "manage_roles") or \
                ch.get("added_by") == uid:
            rows.append([_btn(
                _t(B, lang,
                   f"حذف {entry.get('user_id')} من الطاقم",
                   f"Remove {entry.get('user_id')} from staff"),
                f"jb:staff_del:{ch['id']}:{entry.get('user_id')}")])
    # Pending join requests for the owner to approve with a rank.
    for req in ([] if viewer_only
                else B.store.list("channel_join_requests")):
        if req.get("channel_doc") == ch["id"] \
                and req.get("status") == "pending":
            lines.append(_t(
                B, lang,
                f"طلب انضمام معلق: {req.get('name') or ''} "
                f"({req.get('user_id')})",
                f"Pending join request: {req.get('name') or ''} "
                f"({req.get('user_id')})"))
            if ch.get("added_by") == uid:
                rows.append([
                    _btn(_t(B, lang, "موافقة برتبة",
                            "Approve with rank"),
                         f"jb:join_rank:{req['id']}"),
                    _btn(_t(B, lang, "رفض", "Reject"),
                         f"jb:join_no:{req['id']}")])
    if ch.get("added_by") == uid:
        rows.append([_btn(_t(B, lang, "إضافة عضو طاقم",
                             "Add staff member"),
                          f"jb:staff_add:{ch['id']}")])
    rows.append(_back(B, lang))
    await B.render(update, context,
                   (notice + "\n\n" if notice else "")
                   + "\n".join(lines),
                   reply_markup=InlineKeyboardMarkup(rows))


async def show_staff_add(B, update, context, ch_id):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    ch = canonical_channel(B, ch_id)
    if not ch or ch.get("added_by") != uid:
        await show_hub(B, update, context)
        return
    rows = [[_btn(rank_label(rank, lang),
                  f"jb:staff_rank:{ch_id}:{rank}")]
            for rank in RANKS]
    rows.append(_back(B, lang, f"jb:ranks:{ch_id}"))
    await B.render(update, context, _t(
        B, lang,
        "اختر رتبة عضو الطاقم، وبعدها اختر الشخص من تلجرام. "
        "نائب النشر وحارس النقاش لازم يكونان مشرفين فعليين في "
        "القناة بصلاحية نشر، وإلا يُرفضان.",
        "Pick the staff rank, then pick the person from Telegram. "
        "Publishing deputy and discussion guardian must be real "
        "channel admins with posting permission, or they are "
        "refused."),
        reply_markup=InlineKeyboardMarkup(rows))


async def send_staff_picker(B, update, context, ch_id, rank):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    ch = canonical_channel(B, ch_id)
    if not ch or ch.get("added_by") != uid or rank not in RANKS \
            or not channel_can(B, ch, uid, "manage_roles"):
        await show_hub(B, update, context)
        return
    context.user_data.update({"state": "jb_staff_pick",
                              "jb_channel": ch_id, "jb_rank": rank})
    markup = ReplyKeyboardMarkup(
        [[KeyboardButton(
            _t(B, lang, "اختر الشخص", "Pick the person"),
            request_users=KeyboardButtonRequestUsers(
                request_id=7, user_is_bot=False, max_quantity=1,
                request_name=True, request_username=True))],
         [KeyboardButton(_t(B, lang, "إلغاء", "Cancel"))]],
        resize_keyboard=True, one_time_keyboard=True)
    await context.bot.send_message(
        update.effective_chat.id,
        _t(B, lang,
           f"اضغط زر «اختر الشخص» واختر من تريد إضافته برتبة "
           f"{rank_label(rank, lang)}.",
           f"Tap Pick the person and choose who gets the "
           f"{rank_label(rank, lang)} rank."),
        reply_markup=markup)


async def staff_person_shared(B, update, context, shared):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    ch_id = context.user_data.pop("jb_channel", "")
    rank = context.user_data.pop("jb_rank", "viewer")
    context.user_data.pop("state", None)
    ch = canonical_channel(B, ch_id)
    await context.bot.send_message(
        update.effective_chat.id,
        _t(B, lang, "تم اختيار الشخص.", "Person picked."),
        reply_markup=ReplyKeyboardRemove())
    if not ch or ch.get("added_by") != uid or rank not in RANKS \
            or not channel_can(B, ch, uid, "manage_roles"):
        await show_hub(B, update, context)
        return
    target = int(shared.user_id)
    if target == uid:
        await show_ranks(B, update, context, ch["id"], notice=_t(
            B, lang, "أنت المالك أصلًا.", "You are already the owner."))
        return
    fresh, ch = await verify_actor_fresh(B, context.bot, ch, uid)
    if not fresh:
        await show_hub(B, update, context)
        return
    if rank in TELEGRAM_ADMIN_RANKS:
        ok, reason = await verify_member(context.bot, ch["chat_id"],
                                         target)
        if not ok:
            await show_ranks(B, update, context, ch["id"], notice=_t(
                B, lang,
                f"رفضت الإضافة: {reason} رتبة "
                f"{rank_label(rank, lang)} تحتاج مشرفًا فعليًا "
                "بصلاحية نشر.",
                "Refused: this rank needs a real channel admin "
                "with posting permission."))
            return
    staff = [e for e in staff_of(ch)
             if int(e.get("user_id") or 0) != target]
    staff.append({
        "user_id": target, "rank": rank,
        "name": (getattr(shared, "first_name", "") or "")[:80],
        "username": ("@" + shared.username
                     if getattr(shared, "username", None) else ""),
        "access_ok": True, "added_at": _now()})
    ch["staff"] = staff
    B.store.put("channels", ch["id"], ch)
    await log_staff_notify(B, context.bot, ch, uid, "تغيير رتبة",
                           f"{target} صار {rank_label(rank)}")
    await _send(B, context.bot, target, _t(
        B, lang,
        f"صرت {rank_label(rank)} في قناة {ch.get('title')} في "
        "البوت. افتح البوت واشتغل على نفس القناة ونفس مجدولاتها "
        "حسب رتبتك.",
        f"You are now {rank_label(rank, 'en')} on "
        f"{ch.get('title')} in the bot."))
    await show_ranks(B, update, context, ch["id"], notice=_t(
        B, lang,
        f"أضفت {target} برتبة {rank_label(rank, lang)}.",
        f"Added {target} as {rank_label(rank, lang)}."))


async def request_join(B, update, context, ch):
    """Second admin adds an already-owned channel: join request."""
    uid = update.effective_user.id
    lang = _lang(B, uid)
    if staff_rank(ch, uid):
        await B.render(update, context, _t(
            B, lang,
            f"أنت أصلًا عضو طاقم في {ch.get('title')} برتبة "
            f"{rank_label(staff_rank(ch, uid), lang)}، وتشتغل على "
            "نفس سجل القناة ومجدولاتها.",
            f"You are already staff on {ch.get('title')} as "
            f"{rank_label(staff_rank(ch, uid), lang)}, on the same "
            "channel record and schedule."),
            reply_markup=InlineKeyboardMarkup([_back(B, lang, "home")]))
        return
    req_id = f"{ch['id']}_{uid}"
    existing = B.store.get("channel_join_requests", req_id)
    if existing and existing.get("status") == "rejected":
        rejected_at = core.parse_iso(existing.get("rejected_at") or existing.get("at"))
        if rejected_at and rejected_at > datetime.now(timezone.utc) - timedelta(days=7):
            await B.render(update, context, _t(
                B, lang,
                "طلب انضمامك انرفض قريبًا. تقدر تعيد الطلب بعد أسبوع.",
                "Rejected recently; ask again a week after rejection."),
                reply_markup=InlineKeyboardMarkup([_back(B, lang, "home")]))
            return
    if not existing or existing.get("status") != "pending":
        user = update.effective_user
        B.store.put("channel_join_requests", req_id, {
            "id": req_id, "channel_doc": ch["id"],
            "chat_id": ch.get("chat_id"), "user_id": uid,
            "name": (getattr(user, "first_name", "") or "")[:80],
            "username": ("@" + user.username
                         if getattr(user, "username", None) else ""),
            "status": "pending", "at": _now()})
        rows = [[_btn("موافقة برتبة", f"jb:join_rank:{req_id}"),
                 _btn("رفض", f"jb:join_no:{req_id}")]]
        await _send(
            B, context.bot, ch.get("added_by"),
            f"طلب انضمام لطاقم قناة {ch.get('title')}: "
            f"{getattr(user, 'first_name', '')} ({uid}) أضاف القناة "
            "وهو مشرف فيها، لكنها مسجلة عندك أنت المالك في البوت، "
            "فما صار مالكًا ثانيًا. وافق عليه برتبة تحددها أو "
            "ارفصه.",
            InlineKeyboardMarkup(rows))
    await B.render(update, context, _t(
        B, lang,
        f"قناة {ch.get('title')} مسجلة في البوت عند مالكها، فما "
        "أنشأت لك سجلًا ثانيًا ولا مجدولات منفصلة. أرسلت طلب "
        "انضمام للمالك، وإذا وافق عليك برتبة تشتغل على نفس "
        "القناة ونفس مجدولاتها حسب رتبتك.",
        f"{ch.get('title')} is already registered to its owner "
        "in the bot, so no second record or separate schedule "
        "was created. A join request was sent to the owner; if "
        "approved with a rank, you work on the same channel and "
        "schedule."),
        reply_markup=InlineKeyboardMarkup([_back(B, lang, "home")]))


async def approve_join(B, update, context, req_id, rank):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    req = B.store.get("channel_join_requests", req_id)
    if not req or req.get("status") != "pending":
        await show_hub(B, update, context)
        return
    ch = canonical_channel(B, req.get("channel_doc"))
    if not ch or ch.get("added_by") != uid or rank not in RANKS \
            or not channel_can(B, ch, uid, "manage_roles"):
        await B.deny(update, context)
        return
    target = _cb_int(req.get("user_id"))
    if not target:
        await show_hub(B, update, context)
        return
    fresh, ch = await verify_actor_fresh(B, context.bot, ch, uid)
    if not fresh:
        await B.deny(update, context)
        return
    if rank in TELEGRAM_ADMIN_RANKS:
        ok, reason = await verify_member(context.bot, ch["chat_id"],
                                         target)
        if not ok:
            await show_ranks(B, update, context, ch["id"], notice=_t(
                B, lang, f"ما وافقت: {reason}",
                "Not approved: not a real channel admin with "
                "posting permission."))
            return
    staff = [e for e in staff_of(ch)
             if core.safe_int(e.get("user_id")) != target]
    staff.append({"user_id": target, "rank": rank,
                  "name": req.get("name") or "",
                  "username": req.get("username") or "",
                  "access_ok": True, "added_at": _now()})
    ch["staff"] = staff
    B.store.put("channels", ch["id"], ch)
    req["status"] = "approved"
    req["rank"] = rank
    B.store.put("channel_join_requests", req_id, req)
    await log_staff_notify(B, context.bot, ch, uid, "تغيير رتبة",
                           f"{target} صار {rank_label(rank)}")
    await _send(B, context.bot, target, _t(
        B, lang,
        f"وافق مالك قناة {ch.get('title')} على انضمامك برتبة "
        f"{rank_label(rank, lang)}. تشتغل على نفس القناة ونفس "
        "مجدولاتها حسب رتبتك.",
        f"Approved as {rank_label(rank, 'en')} on "
        f"{ch.get('title')}."))
    await show_ranks(B, update, context, ch["id"], notice=_t(
        B, lang, f"وافقت على {target} برتبة {rank_label(rank, lang)}.",
        f"Approved {target} as {rank_label(rank, lang)}."))


# -------------------------------------------------------------- rules
async def show_rules(B, update, context, ch_id=None, notice=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    if ch_id is None:
        ch = await _channel_picker(B, update, context, "rules")
        if ch is None:
            return
        ch_id = ch["id"]
    ch = canonical_channel(B, ch_id)
    if not ch or not channel_can(B, ch, uid, "manage_rules"):
        await show_hub(B, update, context, notice=_t(
            B, lang,
            "نشر القوانين يحتاج رتبة حارس نقاش وفوق على القناة.",
            "Publishing rules needs discussion guardian rank or "
            "above on the channel."))
        return
    text = rules_text(ch, lang)
    rows = [[_btn(_t(B, lang, "انشر وثبّت القوانين",
                     "Publish and pin rules"),
                  f"jb:rules_do:{ch['id']}")],
            [_btn(_t(B, lang, "تعديل نص القوانين",
                     "Edit rules text"),
                  f"jb:rules_edit:{ch['id']}")],
            _back(B, lang)]
    await B.render(update, context,
                   (notice + "\n\n" if notice else "")
                   + _t(B, lang, "معاينة قوانين القناة قبل النشر:",
                        "Preview channel rules before publishing:")
                   + "\n\n" + text,
                   reply_markup=InlineKeyboardMarkup(rows))


async def publish_rules(B, update, context, ch_id):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    ch = canonical_channel(B, ch_id)
    if not ch or not channel_can(B, ch, uid, "manage_rules"):
        await show_hub(B, update, context)
        return
    ok, ch = await verify_actor_fresh(
        B, context.bot, ch, uid, force=True)
    if not ok:
        await show_hub(B, update, context)
        return
    blocked = publish_block_reason(B, ch, lang)
    if blocked:
        await show_rules(B, update, context, ch_id,
                         notice=blocked)
        return
    try:
        msg = await context.bot.send_message(
            ch["chat_id"], rules_text(ch, lang))
        pinned = True
        try:
            await context.bot.pin_chat_message(
                ch["chat_id"], msg.message_id)
        except TelegramError:
            pinned = False
    except TelegramError as exc:
        await show_rules(B, update, context, ch_id, notice=_t(
            B, lang, f"ما قدرت أنشر القوانين: {exc}",
            f"Could not publish rules: {exc}"))
        return
    ch["rules_message_id"] = msg.message_id
    B.store.put("channels", ch["id"], ch)
    await log_staff_notify(B, context.bot, ch, uid, "نشر قوانين",
                           "نشر وثبّت قوانين القناة" if pinned
                           else "نشر القوانين بدون تثبيت")
    await show_rules(B, update, context, ch_id, notice=_t(
        B, lang,
        "نشرت القوانين وثبّتها في القناة." if pinned else
        "نشرت القوانين، لكن التثبيت فشل: البوت يحتاج صلاحية "
        "تثبيت الرسائل في القناة.",
        "Rules published and pinned." if pinned else
        "Rules published, but pinning failed: the bot needs pin "
        "permission in the channel."))


# ------------------------------------------------------- control group
async def show_control(B, update, context, notice=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    group = control_group_of(B, uid)
    rows = [[_btn(_t(B, lang, "اختر مجموعة التحكم",
                     "Pick control group"), "jb:control_pick")]]
    if group:
        rows.append([_btn(_t(B, lang, "إلغاء ربط المجموعة",
                             "Unlink group"), "jb:control_unlink")])
    rows.append(_back(B, lang))
    body = _t(
        B, lang,
        "مجموعة التحكم مجموعة خاصة تصلها تنبيهات البوت وسجل "
        "إجراءات الطاقم وبلاغات النقاش، وتتحكم منها بأوامر مثل: "
        "إحصائيات، المجدولة، أوقف النشر تأكيد، استأنف النشر.\n\n"
        "الربط: أضف البوت في مجموعة خاصة، ثم اخترها بالزر تحت، "
        "أو أرسل /control داخل المجموعة نفسها.\n"
        "حدّها: من في المجموعة يشوف التنبيهات، فخلّها خاصة "
        "بالطاقم فقط.",
        "The control group is a private group that receives bot "
        "alerts, the staff action log, and discussion reports; "
        "control from it with commands like: stats, scheduled, "
        "pause publishing confirm, resume publishing.\n\n"
        "Link it: add the bot to a private group, pick it below, "
        "or send /control inside the group. Keep it staff-only: "
        "members see the alerts.")
    if group:
        body += "\n\n" + _t(B, lang, f"المجموعة المرتبطة: {group}",
                           f"Linked group: {group}")
    await B.render(update, context,
                   (notice + "\n\n" if notice else "") + body,
                   reply_markup=InlineKeyboardMarkup(rows))


async def send_control_picker(B, update, context):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    context.user_data["state"] = "jb_control_pick"
    markup = ReplyKeyboardMarkup(
        [[KeyboardButton(
            _t(B, lang, "اختر مجموعة التحكم", "Pick control group"),
            request_chat=KeyboardButtonRequestChat(
                request_id=8, chat_is_channel=False,
                chat_is_forum=False, bot_is_member=True))],
         [KeyboardButton(_t(B, lang, "إلغاء", "Cancel"))]],
        resize_keyboard=True, one_time_keyboard=True)
    await context.bot.send_message(
        update.effective_chat.id,
        _t(B, lang,
           "اضغط الزر واختر مجموعة خاصة البوت عضو فيها.",
           "Tap the button and pick a private group the bot is in."),
        reply_markup=markup)


def link_control_group(B, uid, group_id):
    doc = B.store.get("users", str(uid)) or {
        "id": str(uid), "user_id": uid}
    doc["control_group_id"] = group_id
    B.store.put("users", str(uid), doc)
    return doc


# ---------------------------------------------------------- blacklist
def blacklist_entries(B, uid):
    return [d for d in B.store.list("blacklist")
            if d.get("owner_id") == uid]


def is_blacklisted(B, owner_id, target_id, username="",
                   channel_doc=None):
    for entry in blacklist_entries(B, owner_id):
        if entry.get("channel_doc") and \
                entry["channel_doc"] != channel_doc:
            continue  # report-scoped ban: this channel only
        if target_id and core.safe_int(entry.get("target_id")) \
                and core.safe_int(entry.get("target_id")) \
                == core.safe_int(target_id):
            return True
        if username and (entry.get("username") or "").lower() == \
                username.lower():
            return True
    return False


async def show_blacklist(B, update, context, notice=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    entries = blacklist_entries(B, uid)
    lines = [_t(B, lang,
                "القائمة السوداء: حساب تحظره مرة وحدة فيُحظر من كل "
                "قنواتك ومجموعات نقاشها، وتُحذف تعليقاته إذا وصلت "
                "البوت. الحظر يحتاج البوت مشرفًا بصلاحية حظر في كل "
                "قناة ومجموعة، والنتيجة تظهر لكل قناة على حدة.",
                "Blacklist: ban an account once and it is banned "
                "from all your channels and discussion groups; its "
                "comments are deleted when they reach the bot. The "
                "bot needs ban permission in each channel/group, "
                "and results are shown per channel.")]
    rows = []
    for entry in entries:
        label = entry.get("username") or entry.get("target_id")
        lines.append(f"- {label}")
        rows.append([_btn(_t(B, lang, f"رفع الحظر عن {label}",
                             f"Unban {label}"),
                          f"jb:unban:{entry['id']}")])
    rows.append([_btn(_t(B, lang, "حظر حساب من كل قنواتي",
                         "Ban an account from all my channels"),
                      "jb:ban_add")])
    rows.append(_back(B, lang))
    await B.render(update, context,
                   (notice + "\n\n" if notice else "")
                   + "\n".join(lines),
                   reply_markup=InlineKeyboardMarkup(rows))


async def ban_preview(B, update, context, target_id, username=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    target_id = _cb_int(target_id)
    mine = own_channels(B, uid)
    shield = await ban_shield_reason(
        B, context.bot, uid, target_id, username, mine, lang,
        actor_username=getattr(update.effective_user,
                               "username", "") or "")
    if shield:
        context.user_data.pop("jb_ban_target", None)
        await show_blacklist(B, update, context, notice=shield)
        return
    context.user_data["jb_ban_target"] = {
        "target_id": target_id, "username": username}
    names = "، ".join(c.get("title") or "" for c in mine) or _t(
        B, lang, "لا قنوات", "no channels")
    label = username or target_id
    rows = [[_btn(_t(B, lang, "تأكيد الحظر العام",
                     "Confirm global ban"), "jb:ban_do")],
            _back(B, lang, "jb:blacklist")]
    await B.render(update, context, _t(
        B, lang,
        f"معاينة حظر عام: {label}\nسيُحظر من قنواتك: {names}\n"
        "ومن مجموعات نقاشها المرتبطة إن عرفها البوت. إذا كان "
        "الحساب باليوزر فقط بدون رقم، ينحفظ في القائمة وتُحذف "
        "تعليقاته، والحظر الفعلي يحتاج رقمه.",
        f"Global ban preview: {label}\nBanned from your "
        f"channels: {names} and their linked discussion groups. "
        "Username-only entries are stored and their comments "
        "deleted; an actual ban needs the numeric ID."),
        reply_markup=InlineKeyboardMarkup(rows))


async def do_global_ban(B, update, context, target_id=None,
                        username=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    if target_id is None and not username:
        pending = context.user_data.pop("jb_ban_target", {}) or {}
        target_id = pending.get("target_id")
        username = pending.get("username") or ""
    target_id = _cb_int(target_id)
    if not target_id and not username:
        await show_blacklist(B, update, context)
        return []
    # Re-check the shield at execution: ranks/adminship may have
    # changed since the preview, and pending data may be forged.
    shield = await ban_shield_reason(
        B, context.bot, uid, target_id, username,
        own_channels(B, uid), lang,
        actor_username=getattr(update.effective_user,
                               "username", "") or "")
    if shield:
        await show_blacklist(B, update, context, notice=shield)
        return []
    # Only channels where the owner is still a real admin: a
    # removed owner must not ban (or blacklist, which deletes
    # comments) through a channel that is no longer theirs.
    mine, skipped = await _fresh_channels(
        B, context.bot, own_channels(B, uid), uid, force=True)
    if not mine:
        await show_blacklist(B, update, context, notice=_t(
            B, lang,
            "ما قدرت أؤكد إشرافيتك الفعلية في أي قناة من قنواتك، "
            "فما حظرت ولا أضفت للقائمة السوداء.",
            "Your real adminship could not be confirmed on any "
            "of your channels, so nothing was banned or "
            "blacklisted."))
        return []
    entry_id = f"{uid}_{target_id or username.lstrip('@').lower()}"
    B.store.put("blacklist", entry_id, {
        "id": entry_id, "owner_id": uid, "target_id": target_id,
        "username": username, "at": _now()})
    results = []
    if target_id:
        for ch in mine:
            chats = [ch["chat_id"]]
            if ch.get("discussion_group_id"):
                chats.append(ch["discussion_group_id"])
            for chat_id in chats:
                try:
                    await context.bot.ban_chat_member(
                        chat_id, target_id)
                    results.append((ch.get("title"), chat_id, True, ""))
                except TelegramError as exc:
                    results.append((ch.get("title"), chat_id, False,
                                    str(exc)[:120]))
            await log_staff_notify(
                B, context.bot, ch, uid, "حظر عام",
                f"حظر {username or target_id} من كل القنوات")
    lines = [_t(B, lang, f"أضفت {username or target_id} للقائمة "
                "السوداء.", f"Added {username or target_id} to the "
                "blacklist.")]
    for ch in skipped:
        lines.append(_t(
            B, lang,
            f"- {ch.get('title')}: تخطيتها، إشرافيتك فيها غير "
            "مؤكدة حاليًا.",
            f"- {ch.get('title')}: skipped, your adminship "
            "there is not confirmed right now."))
    for title, chat_id, ok, err in results:
        lines.append(f"- {title} ({chat_id}): "
                     + (_t(B, lang, "انحظر", "banned") if ok
                        else _t(B, lang, f"فشل: {err}",
                                f"failed: {err}")))
    if not target_id:
        lines.append(_t(
            B, lang,
            "بدون رقم حساب ما يقدر البوت يحظر فعليًا؛ تعليقاته "
            "تُحذف إذا وصلت مجموعة النقاش.",
            "Without a numeric ID the bot cannot actually ban; "
            "comments are deleted when they reach the discussion."))
    await show_blacklist(B, update, context, notice="\n".join(lines))
    return results


async def do_unban(B, update, context, entry_id):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    entry = B.store.get("blacklist", entry_id)
    if not entry or entry.get("owner_id") != uid:
        await show_blacklist(B, update, context)
        return
    mine, skipped = await _fresh_channels(
        B, context.bot, own_channels(B, uid), uid, force=True)
    if skipped and not mine:
        # Keep the entry: unbanning nowhere while deleting it
        # would silently lose the record.
        await show_blacklist(B, update, context, notice=_t(
            B, lang,
            "ما قدرت أؤكد إشرافيتك الفعلية في قنواتك، فما رفعت "
            "الحظر وبقي في القائمة.",
            "Your real adminship could not be confirmed, so "
            "the ban stays listed."))
        return
    if not skipped:
        B.store.delete("blacklist", entry_id)
    if _cb_int(entry.get("target_id")):
        for ch in mine:
            chats = [ch["chat_id"]]
            if ch.get("discussion_group_id"):
                chats.append(ch["discussion_group_id"])
            for chat_id in chats:
                try:
                    await context.bot.unban_chat_member(
                        chat_id, _cb_int(entry["target_id"]),
                        only_if_banned=True)
                except TelegramError:
                    pass
    await show_blacklist(B, update, context, notice=_t(
        B, lang,
        "رفعت الحظر وحذفته من القائمة السوداء." if not skipped
        else "رفعت الحظر من القنوات المؤكدة إشرافيتك فيها، "
             "وبقي في القائمة لبقية قنواتك حتى تؤكد إشرافيتك "
             "فيها ثم ترفعه.",
        "Unbanned and removed from the blacklist."
        if not skipped else
        "Unbanned where your adminship is confirmed; the entry "
        "stays for your other channels until you confirm "
        "adminship there and lift it again."))


# ------------------------------------------------- discussion protect
LIST_FIELDS = {
    "link_allow": ("روابط مسموحة", "Allowed links"),
    "link_block": ("روابط ممنوعة", "Blocked links"),
    "forward_allow": ("قنوات إعادة توجيه مسموحة",
                      "Allowed forward sources"),
    "forward_block": ("قنوات إعادة توجيه ممنوعة",
                      "Blocked forward sources"),
}


def _entries(value):
    """Stored list field as a list: a lone string is one entry,
    anything else malformed is empty (sim 2027-01-01 16:58)."""
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip():
        return [value]
    return []


def _norm_entry(value):
    if not isinstance(value, str):
        return ""
    raw = value.strip().lower()
    raw = re.sub(r"^https?://", "", raw)
    return raw.rstrip("/")


def _entry_matches(entry, url):
    """Allow/block-list entry vs URL: host equality or a real
    subdomain only. A substring test let evil-example.com and
    example.com.evil.com pass an example.com allow entry."""
    entry = _norm_entry(entry)
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if not entry or not host:
        return False
    if entry.startswith("@"):
        return host in ("t.me", "telegram.me") and \
            parsed.path.lower().strip("/") == entry[1:]
    if "/" in entry:  # host/path entry: exact path or below it,
        # never a prefix sibling (example.com/allowed-evil)
        full = host + parsed.path.lower().rstrip("/")
        return full == entry or full.startswith(entry + "/")
    return entry == host or host.endswith("." + entry)


# ------------------------------------------- protection plus (2027-01-01)
# Khaled approved: raid mode, new-member quarantine, disguised-link
# detection, link allow-list, forward lock, daily summary, trusted
# members, and suspected-ad photo ALERTS.  Photo rule corrected by
# Khaled: never auto-delete a photo at any confidence -- alert the
# group owner (or their control/support group) with delete/keep
# buttons and let the owner decide.
IMAGE_AD_DAILY_CAP = 20       # scans per channel per day
IMAGE_AD_ALERT_CAP = 10       # alerts per channel per day
IMAGE_AD_MIN_CONFIDENCE = 55  # below this: leave the photo alone
IMAGE_AD_AUTO_CONFIDENCE = 85  # auto-delete only at/above this
QUARANTINE_MODES = ("off", "hours", "messages", "both")


def _safe_list(value, cap=100):
    if not isinstance(value, list):
        return []
    return [str(v)[:100] for v in value[:cap]
            if isinstance(v, (str, int)) and str(v).strip()]


def trusted_members(ch):
    return [v.lower().lstrip("@")
            for v in _safe_list((ch or {}).get("trusted_members"))]


def is_trusted(ch, author):
    if author is None:
        return False
    trusted = trusted_members(ch)
    uid = str(getattr(author, "id", "") or "")
    username = (getattr(author, "username", "") or "").lower()
    return bool((uid and uid in trusted)
                or (username and username in trusted))


# Distributed flood: a whole-group bucket on top of the per-user
# limit, so many accounts each staying under their own limit still
# cannot flood the group together.  The default is deliberately
# light (60 non-staff/trusted messages a minute) and only runs
# once protection is on; an explicit 0 in the settings turns it
# off, and old records without the field keep working.
GROUP_FLOOD_DEFAULT = 60
GROUP_FLOOD_CYCLE = (0, 30, 60, 120, 240)


def group_flood_limit(ch):
    """Configured group messages/minute; 0 = owner turned it off."""
    raw = (ch or {}).get("group_rate_limit_per_minute")
    if raw is None or isinstance(raw, bool):
        return GROUP_FLOOD_DEFAULT
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return GROUP_FLOOD_DEFAULT
    if value <= 0:
        return 0
    return max(10, min(1000, value))


def _group_flood_active(ch):
    ch = ch or {}
    if ch.get("group_rate_limit_per_minute") is not None:
        return group_flood_limit(ch) > 0
    return bool(ch.get("protection_on") or any(ch.get(k) for k in (
        "lock_links", "moderation_links", "banned_words",
        "welcome_enabled", "auto_replies", "raid_mode",
        "disguised_links", "invite_lock", "hidden_link_lock",
        "lock_media", "lock_forwards", "lock_comments")))


def _is_shortener_host(host):
    host = (host or "").lower()
    return bool(host) and (host in core._SHORTENER_HOSTS
                           or core._registrable(host)
                           in core._SHORTENER_HOSTS)


_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff\u00ad"), None)
_HOMOGLYPHS = {"а": "a", "е": "e", "о": "o", "р": "p", "с": "c",
               "у": "y", "х": "x", "і": "i", "ј": "j", "ѕ": "s",
               "һ": "h", "ԁ": "d", "ɡ": "g", "ⅼ": "l", "ο": "o"}


def _desquash(text):
    """Undo common link disguises for detection only."""
    out = unicodedata.normalize("NFKC", text or "")
    out = out.translate(_ZERO_WIDTH)
    out = "".join(_HOMOGLYPHS.get(c, c) for c in out)
    out = re.sub(r"h\s*x\s*x\s*p", "http", out, flags=re.I)
    # Spaced-out scheme: "h t t p s://evil.example" (only when a
    # real :// follows, so ordinary spaced letters stay untouched).
    out = re.sub(
        r"(?<![A-Za-z])h(?:\s*t){2}\s*p(\s*s)?(?=\s*:\s*/\s*/)",
        lambda m: "https" if m.group(1) else "http",
        out, flags=re.I)
    out = re.sub(r"\[\s*\.\s*\]|\(\s*\.\s*\)|\{\s*\.\s*\}",
                 ".", out)
    out = re.sub(r"\s+dot\s+", ".", out, flags=re.I)
    out = re.sub(r"\s*\.\s*", ".", out)
    out = re.sub(r"\s*/\s*", "/", out)
    out = re.sub(r"(https?)\s*:\s*/\s*/", r"\1://", out, flags=re.I)
    return out


_BARE_URL_RE = re.compile(
    r"(?<![\w@./-])(?:[a-z0-9-]+\.)+[a-z]{2,24}/[^\s<>\"']*",
    re.I)
# A bare domain with NO path (evil-shop.com) is still a link, but
# only for well-known TLDs: file names (example.txt, main.py),
# versions (v1.2.3) and decimals (3.5) must stay ordinary text.
_KNOWN_TLDS = (
    "com|net|org|io|co|me|info|biz|xyz|top|site|online|shop|"
    "store|app|dev|ai|tv|cc|ly|gd|at|gl|gg|fm|to|id|gy|ink|"
    "club|live|news|pro|vip|win|bid|loan|click|link|one|world|"
    "today|agency|company|group|life|fun|best|sbs|cfd|quest|"
    "buzz|rest|work|icu|monster|cyou|sa|ae|eg|kw|qa|bh|om|"
    "uk|us|de|fr")
_BARE_DOMAIN_RE = re.compile(
    r"(?<![\w@./-])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+"
    r"(?:" + _KNOWN_TLDS + r")(?![\w-])"
    # report.com.pdf is a file name, not a domain.
    r"(?!\.(?:txt|pdf|docx?|xlsx?|pptx?|zip|rar|exe|apk|mp[34]|"
    r"jpe?g|png|gif|webp|json|csv|md|py|js|html?)\b)",
    re.I)


def bare_urls(text):
    """Plain bare domains (example.com/page, and a bare
    evil-shop.com with no path on a known TLD): real links for
    link-lock/raid/invite checks, but not disguised."""
    out = []
    matches = _BARE_URL_RE.findall(text or "")
    for match in _BARE_DOMAIN_RE.findall(text or ""):
        # The label before the TLD needs a letter: 3.5.com and
        # other number-dot-number text is not a domain.
        label = match.rsplit(".", 2)[-2] if match.count(".") >= 1 \
            else ""
        if any(c.isalpha() for c in label):
            matches.append(match)
    # www.bit.ly/abc also matches as bare www.bit.ly; keep only
    # the fuller form so allow/block path entries still decide.
    matches = [m for m in matches if not any(
        other != m and other.lower().startswith(m.lower() + "/")
        for other in matches)]
    for match in matches:
        url = "https://" + match.rstrip(").,،؛")
        if url.lower() not in [u.lower() for u in out]:
            out.append(url)
    return out


def disguised_urls(text):
    """URLs hidden by spacing, [.] , hxxp, zero-width or homoglyphs,
    plus bare shortener domains with a path (bit.ly/abc).

    A plain bare domain (example.com/page) is a link, not a
    disguise (sim1000): it stays in bare_urls for the link
    checks and never counts as disguised here."""
    original = (text or "").lower()
    cleaned = _desquash(text)
    candidates = extract_urls(cleaned) + bare_urls(cleaned)
    # A disguised scheme (hxxp, h t t p s, https : / /) hides the
    # link even when host/path themselves are written plainly.
    scheme_disguised = bool(re.search(
        r"h\s*x\s*x\s*p|(?<![a-z])h(?:\s+t){2}\s+p"
        r"|https?\s+:|https?:\s+/|https?:/\s+/", original))
    seen, out = set(), []
    for url in candidates:
        host = (urlparse(url).hostname or "").lower()
        shortener = _is_shortener_host(host)
        bare_form = re.sub(r"^https?://", "", url, flags=re.I)
        hidden = bare_form.lower() not in original or \
            (scheme_disguised and url.lower() not in original)
        if (shortener or hidden) and url.lower() not in seen:
            seen.add(url.lower()); out.append(url)
    return out


def quarantine_mode(ch):
    mode = (ch or {}).get("quarantine_mode")
    return mode if mode in QUARANTINE_MODES else "off"


def member_is_new(ch, now=None):
    """Injected member state: _member_first_seen / _member_messages."""
    now = now or datetime.now(timezone.utc)
    first = core.parse_iso((ch or {}).get("_member_first_seen"))
    if first is None:
        return True
    if first.tzinfo is None:
        first = first.replace(tzinfo=timezone.utc)
    return now - first < timedelta(hours=24)


def quarantine_blocks(ch, now=None):
    mode = quarantine_mode(ch)
    if mode == "off":
        return False
    try:
        messages = int((ch or {}).get("_member_messages") or 0)
    except (TypeError, ValueError):
        messages = 0
    if mode in ("hours", "both") and member_is_new(ch, now):
        return True
    if mode in ("messages", "both") and messages < 5:
        return True
    return False


def image_ad_mode(ch):
    """'off' / 'alert' (default) / 'auto'.  Auto-delete is opt-in
    by the group owner after an explicit warning and confirmation
    (Khaled 2027-01-01); it only fires at high confidence."""
    mode = (ch or {}).get("image_ad_mode")
    return mode if mode in ("off", "alert", "auto") else "alert"


def _today_key(now=None):
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d")


def _bump_day_counter(stored, field, now=None):
    today = _today_key(now)
    if stored.get("prot_day") != today:
        stored["prot_day"] = today
        for key in ("prot_deleted_today", "prot_penalized_today",
                    "image_scans_today", "image_alerts_today"):
            stored[key] = 0
    try:
        stored[field] = int(stored.get(field) or 0) + 1
    except (TypeError, ValueError):
        stored[field] = 1
    return stored[field]


# --------------------------------- protection list 2 (Khaled: all)
_RECENT_LONG = {}  # (chat_id, hash) -> timestamp, bounded below


def _norm_word_text(text):
    """Banned-word matching across disguises: diacritics, tatweel,
    stretched letters, spaced letters, common leet swaps."""
    if not isinstance(text, str):
        text = ""
    out = unicodedata.normalize("NFKC", text).lower()
    out = re.sub(r"[\u064b-\u0652\u0640\u200b-\u200f]", "", out)
    # Cyrillic/Greek lookalikes (stupіd with a Cyrillic і) and
    # Persian letters standing in for Arabic ones (ک ی گ پ).
    out = "".join(_HOMOGLYPHS.get(c, c) for c in out)
    out = out.translate(str.maketrans(
        {"أ": "ا", "إ": "ا", "آ": "ا", "ة": "ه", "ى": "ي",
         "ک": "ك", "ی": "ي", "گ": "ك", "پ": "ب",
         "0": "o", "1": "i", "3": "e", "4": "a", "5": "s",
         "7": "t", "@": "a", "$": "s"}))
    out = re.sub(r"(.)\1{2,}", r"\1\1", out)
    return out


def banned_word_hit(words, text):
    norm = _norm_word_text(text)
    tokens = re.findall(r"\w+", norm, flags=re.UNICODE)
    squashed_tokens = [re.sub(r"(.)\1+", r"\1", t) for t in tokens]
    # Spaced-out letters ("ك ل ب") join only across short tokens, so
    # innocent neighbours ("أكل بالشوكة") never fuse into a banned word.
    joined, run = [], ""
    for token, squashed in zip(tokens, squashed_tokens):
        if len(token) <= 2:
            run += squashed
        else:
            if run:
                joined.append(run)
            run = ""
    if run:
        joined.append(run)
    # Spaced Latin letters ("s t u p i d") join across single-letter
    # tokens only, so innocent neighbours ("is a stupid...") never
    # fuse; the joined run must equal the banned word exactly.
    single_joined, single_run = [], ""
    for token in tokens:
        if len(token) == 1 and token.isalpha():
            single_run += token
        else:
            if single_run:
                single_joined.append(single_run)
                single_joined.append(
                    re.sub(r"(.)\1+", r"\1", single_run))
            single_run = ""
    if single_run:
        single_joined.append(single_run)
        single_joined.append(re.sub(r"(.)\1+", r"\1", single_run))
    # Separator disguises: ك_ل_ب / ك1ل1ب collapse to كلب.
    stripped = [re.sub(r"[^\u0600-\u06ff]", "", t)
                if re.search(r"[\u0600-\u06ff]", t)
                else re.sub(r"[^a-z]", "", t) for t in tokens]
    stripped = [re.sub(r"(.)\1+", r"\1", t) for t in stripped]
    for word in _entries(words):
        if not isinstance(word, str) or not word.strip():
            continue
        w = _norm_word_text(word).strip()
        w_squashed = re.sub(r"(.)\1+", r"\1", re.sub(
            r"[^\w]", "", w, flags=re.UNICODE))
        if len(w_squashed) < 3:
            continue
        if " " in w:
            if w in norm:
                return True
        elif w.isascii():
            # Latin single word: exact token (or exact spaced-letter
            # run) only, so "stupidity" does not trip a "stupid" ban
            # but "s t u p i d" does.
            if w_squashed in squashed_tokens + stripped + \
                    single_joined:
                return True
            continue
        if any(w_squashed in t
               for t in squashed_tokens + joined + stripped):
            return True
        # A banned phrase may be split across words; a single banned
        # word may not fuse across a space (checked above per token).
        if " " in w and w_squashed in "".join(squashed_tokens):
            return True
    return False


def _repost_fingerprint(text):
    """Deleted-message fingerprint: normalised letters/digits
    only, so adding emoji, punctuation or spacing to a deleted
    message does not change its fingerprint."""
    return "".join(c for c in _norm_word_text(text or "")
                   if c.isalnum())


def _repost_digests(text):
    """Hashes to look up for a repost: the emoji/punctuation-free
    fingerprint, plus the legacy whole-text hash so messages
    deleted before this fingerprint existed still match."""
    digests = []
    fingerprint = _repost_fingerprint(text)
    if len(fingerprint) >= 3:
        digests.append(hashlib.sha256(
            fingerprint.encode()).hexdigest())
    legacy = hashlib.sha256(
        _norm_word_text(text or "").encode()).hexdigest()
    if legacy not in digests:
        digests.append(legacy)
    return digests


def _repost_store_digest(text):
    fingerprint = _repost_fingerprint(text)
    if len(fingerprint) >= 3:
        return hashlib.sha256(fingerprint.encode()).hexdigest()
    return hashlib.sha256(
        _norm_word_text(text or "").encode()).hexdigest()


def temp_exempt(ch, author, now=None):
    if author is None:
        return False
    until_map = (ch or {}).get("temp_exemptions")
    if not isinstance(until_map, dict):
        return False
    until = core.parse_iso(until_map.get(
        str(getattr(author, "id", "") or "")))
    if until is None:
        return False
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    return until > (now or datetime.now(timezone.utc))


def fake_account_signals(member, bio="", has_photo=True):
    signals = []
    name = " ".join(filter(None, [
        getattr(member, "first_name", ""),
        getattr(member, "last_name", "")])).strip()
    if not has_photo:
        signals.append("بلا صورة")
    if not getattr(member, "username", None):
        signals.append("بلا يوزر")
    if re.fullmatch(r"[A-Za-z]{1,3}\d{4,}|\d{5,}|[a-z]{8,}",
                    name.replace(" ", "")):
        signals.append("اسم عشوائي")
    if extract_urls(name) or "@" in name:
        signals.append("اسمه فيه رابط أو يوزر")
    if bio and (extract_urls(bio) or "@" in bio):
        signals.append("بايوه فيه رابط أو يوزر")
    return signals


def log_protection(B, ch, user_id, action, reason=""):
    import uuid
    doc = {"id": uuid.uuid4().hex, "channel_doc": ch["id"],
           "user_id": user_id, "action": action,
           "reason": str(reason)[:200], "at": _now()}
    B.store.put("protection_log", doc["id"], doc)
    return doc


WORD_PACKS = {
    "spam": ("سبام", "Spam", ["اشترك الآن", "رابط التسجيل",
             "اربح", "دخل يومي", "بدون رأس مال", "subscribe now",
             "free money", "earn daily"]),
    "scam": ("احتيال", "Scam", ["رمز التحقق", "كلمة المرور",
             "حسابك سيُغلق", "تحقق من حسابك", "verification code",
             "your account will be closed", "send your password"]),
    "profanity": ("ألفاظ", "Profanity", ["غبي", "حمار", "كلب",
                  "idiot", "stupid", "shut up"]),
}
_JOIN_BURST = {}  # channel id -> [timestamps]


def is_invite_link(url):
    return bool(re.search(
        r"(?:t\.me|telegram\.(?:me|dog))/(\+|joinchat/)"
        r"|tg://join(?:chat)?\?invite=", url or "", re.I))


# Extra words that turn a copied channel/staff name into an
# impersonation signal (folded form: ة -> ه, إ -> ا).  A fan name
# like «كهربيديا فان» has none of these and stays unflagged.
_IMPERSONATION_EXTRA = {
    "official", "support", "admin", "administrator", "owner",
    "team", "help", "service", "services", "verified", "real",
    "original", "الرسمي", "الرسميه", "رسمي", "دعم", "الدعم",
    "مشرف", "المشرف", "اداره", "الاداره", "فريق", "حساب",
    "القناه", "قناه"}
_USERNAME_SUFFIXES = {
    "support", "official", "admin", "administrator", "help",
    "team", "service", "services", "care", "verified", "verify",
    "real", "original"}


def _fold_name(value):
    """Name fold for impersonation checks: homoglyphs/Persian
    letters normalised, emoji and punctuation dropped."""
    folded = _norm_word_text(str(value or ""))
    folded = "".join(c if c.isalnum() else " " for c in folded)
    return " ".join(folded.split())


def impersonation_hit(ch, author):
    """'name' / 'username' / '' — a non-staff member copying the
    channel/staff name (emoji or an official-sounding extra word
    does not hide it) or a username built on the channel/staff
    username plus a support-style suffix/prefix.  Alert only;
    the owner reviews before any action."""
    if author is None:
        return ""
    name = _fold_name(" ".join(filter(None, [
        getattr(author, "first_name", ""),
        getattr(author, "last_name", "")])))
    protected = [_fold_name(e.get("name")) for e in staff_of(ch)]
    protected.append(_fold_name((ch or {}).get("title")))
    own_user = str((ch or {}).get("username") or "") \
        .lstrip("@").lower()
    if own_user:
        protected.append(_fold_name(own_user))
    name_tokens = name.split()
    name_compact = name.replace(" ", "")
    for prot in protected:
        if not prot or not name:
            continue
        if name == prot:
            return "name"
        prot_tokens = prot.split()
        prot_compact = prot.replace(" ", "")
        if len(prot_compact) < 5:
            continue  # short/common names: exact match only
        # Protected name as a whole token run, with only
        # official-sounding extra words around it.
        for start in range(len(name_tokens) - len(prot_tokens) + 1):
            if name_tokens[start:start + len(prot_tokens)] \
                    == prot_tokens:
                extra = name_tokens[:start] + \
                    name_tokens[start + len(prot_tokens):]
                if extra and all(t in _IMPERSONATION_EXTRA
                                 for t in extra):
                    return "name"
        # Glued form: كهربيدياالرسميه / KahrabidiaOfficial.
        if name_compact.startswith(prot_compact) and \
                name_compact[len(prot_compact):] \
                in _IMPERSONATION_EXTRA:
            return "name"
    username = (getattr(author, "username", "") or "").lower()
    if username:
        bases = [own_user] if own_user else []
        bases += [str(e.get("username") or "").lstrip("@").lower()
                  for e in staff_of(ch)]
        for base in bases:
            if len(base) < 4 or username == base:
                continue
            def _affix_hit(affix):
                # support / support2 / support_team / 123support,
                # but not supporters or fan.
                tokens = [t for t in affix.strip("_").split("_")
                          if t]
                if not tokens:
                    return False
                first = tokens[0].strip("0123456789")
                return first in _USERNAME_SUFFIXES and all(
                    t.isdigit() or t in _USERNAME_SUFFIXES
                    for t in tokens[1:])
            if username.startswith(base) and _affix_hit(
                    username[len(base):]):
                return "username"
            if username.endswith(base) and _affix_hit(
                    username[:-len(base)]):
                return "username"
    return ""


def hidden_urls(msg):
    urls = []
    for ent in list(getattr(msg, "entities", None) or []) + list(
            getattr(msg, "caption_entities", None) or []):
        if getattr(ent, "url", None):
            urls.append(ent.url)
    markup = getattr(msg, "reply_markup", None)
    for row in getattr(markup, "inline_keyboard", None) or []:
        for btn in row:
            if getattr(btn, "url", None):
                urls.append(btn.url)
    return urls


def readonly_now(ch, now=None):
    window = (ch or {}).get("readonly_window")
    if not isinstance(window, (list, tuple)) or len(window) != 2:
        return False
    try:
        start, end = int(window[0]) % 24, int(window[1]) % 24
    except (TypeError, ValueError):
        return False
    if start == end:
        return False
    now = now or datetime.now(timezone.utc)
    hour = (now.hour + 3) % 24  # Saudi time
    return start <= hour < end if start < end else \
        hour >= start or hour < end


def moderation_verdict(B, ch, msg):
    """(delete, reason) for a discussion-group message."""
    if not ch:
        return False, ""
    author = getattr(msg, "from_user", None)
    _rank = channel_rank(B, ch, getattr(author, "id", 0)) \
        if author is not None else None
    if _rank in ("owner", "admin"):
        return False, ""  # never moderate owner/global admin
    username = ("@" + author.username
                if author is not None
                and getattr(author, "username", None) else "")
    if core.safe_int(ch.get("_protection_rank"), 1) >= 1 \
            and author is not None and is_blacklisted(
            B, ch.get("added_by"), getattr(author, "id", None),
            username, channel_doc=ch.get("id")):
        # A blacklisted supervisor is still blacklisted: the
        # owner put them there explicitly.
        return True, "blacklist"
    if _rank in ("manager", "supervisor"):
        return False, ""
    origin = getattr(msg, "forward_origin", None)
    origin_chat = getattr(origin, "chat", None) \
        or getattr(msg, "forward_from_chat", None)
    if origin_chat is not None:
        source_id = str(getattr(origin_chat, "id", "") or "")
        source_user = ("@" + origin_chat.username
                       if getattr(origin_chat, "username", None)
                       else "")
        source_title = (getattr(origin_chat, "title", "") or "")
        def _hit(entries, by_title=False):
            targets = [source_id.lower(), source_user.lower()]
            if by_title:
                targets.append(source_title.lower())
            return any(isinstance(e, (str, int))
                       and not isinstance(e, bool)
                       and str(e).strip().lower() in targets
                       for e in _entries(entries))
        if _hit(ch.get("forward_block"), by_title=True):
            return True, "forward_block"
        if ch.get("forward_strict") and not _hit(
                ch.get("forward_allow")):
            return True, "forward_not_allowed"
    text = getattr(msg, "text", None) or getattr(msg, "caption", "") \
        or ""
    author_rank = channel_rank(B, ch, getattr(author, "id", 0)) \
        if author is not None else None
    # Only supervisor-and-above are exempt; viewer/vip/editor staff
    # are moderated like anyone else. Owner is never moderated.
    is_staff = author_rank in ("owner", "admin", "manager",
                               "supervisor")
    trusted = is_trusted(ch, author) or temp_exempt(ch, author)
    has_media = any(getattr(msg, kind, None) for kind in (
        "photo", "video", "animation", "document", "sticker",
        "voice", "video_note"))
    if not is_staff:
        if readonly_now(ch) and not trusted:
            return True, "readonly_window"
        if ch.get("invite_lock") and not trusted and any(
                is_invite_link(u) for u in
                extract_urls(text) + bare_urls(text)
                + disguised_urls(text) + hidden_urls(msg)):
            return True, "invite_link"
        if ch.get("hidden_link_lock") and not trusted and \
                hidden_urls(msg):
            return True, "hidden_link"
        if ch.get("raid_mode") and not trusted and (
                has_media or member_is_new(ch)
                or extract_urls(text) or bare_urls(text)
                or disguised_urls(text) or hidden_urls(msg)):
            return True, "raid_mode"
        if ch.get("lock_comments") and not trusted:
            return True, "lock_comments"
        if quarantine_blocks(ch) and has_media and not trusted:
            return True, "quarantine"
        if ch.get("lock_media") and not trusted and any(
                getattr(msg, kind, None) for kind in (
                    "photo", "video", "animation", "document",
                    "sticker", "voice", "video_note")):
            return True, "lock_media"
        if ch.get("lock_forwards") and not trusted and (
                getattr(msg, "forward_origin", None) is not None
                or getattr(msg, "forward_from_chat", None)
                is not None
                or getattr(msg, "forward_from", None) is not None):
            return True, "lock_forwards"
        low_text = text.lower()
        if banned_word_hit(
                ch.get("banned_words"), text):
            return True, "banned_word"
        if ch.get("sticker_lock") and not trusted and getattr(
                msg, "sticker", None):
            packs = [str(x).lower() for x in _safe_list(
                ch.get("banned_sticker_packs"))]
            pack = (getattr(msg.sticker, "set_name", "") or "").lower()
            if ch.get("sticker_lock") == "all" or pack in packs:
                return True, "sticker_lock"
        if ch.get("lock_animated") and not trusted and getattr(
                msg, "animation", None):
            return True, "lock_animated"
        media_until = core.parse_iso(ch.get("media_lock_until"))
        if media_until is not None:
            if media_until.tzinfo is None:
                media_until = media_until.replace(
                    tzinfo=timezone.utc)
            if media_until > datetime.now(timezone.utc) \
                    and has_media and not trusted:
                return True, "media_lock_timed"
        if ch.get("mass_mention_lock") and not trusted:
            mentions = len(re.findall(r"@[A-Za-z0-9_]{4,}", text))
            entities = list(getattr(msg, "entities", None) or []) \
                + list(getattr(msg, "caption_entities", None)
                       or [])
            mentions = max(mentions, sum(
                1 for e in entities
                if getattr(e, "type", "") in
                ("mention", "text_mention")))
            # Mentions hidden as text_link -> tg://user?id=...
            # count too; they carry no @name in the text.
            mentions += sum(
                1 for e in entities
                if getattr(e, "type", "") == "text_link"
                and re.match(r"tg://user\?id=\d+",
                             getattr(e, "url", "") or "", re.I))
            threshold = _penalty_int(
                ch.get("mass_mention_threshold"), 5, 2, 50)
            if mentions > threshold:
                return True, "mass_mention"
        if ch.get("long_repeat_lock") and len(text) > 500 \
                and not trusted:
            lines = [ln.strip() for ln in text.splitlines()
                     if ln.strip()]
            if lines and len(set(lines)) <= max(1, len(lines) // 3):
                return True, "long_repeat"
        for competitor in _entries(ch.get("competitor_usernames")):
            if isinstance(competitor, str) and competitor.strip() \
                    and re.search(
                        r"(?<![\w@])" + re.escape(
                            competitor.strip().lower())
                        + r"(?![\w])", low_text):
                return True, "competitor"
        if ch.get("ad_detection") and re.search(
                r"(اشترك|خصم|عرض خاص|رابط التسجيل|subscribe|"
                r"discount|promo)", low_text) and (
                extract_urls(text) or bare_urls(text)
                or "@" in text):
            return True, "advertisement"
    entities = list(getattr(msg, "entities", None) or []) + list(
        getattr(msg, "caption_entities", None) or [])
    urls = extract_urls(text, entities)
    # Inline-button links are links too: they go through the
    # same block/allow/lock/suspicious checks as typed ones.
    urls += [u for u in bare_urls(text) + hidden_urls(msg)
             if u.lower() not in [x.lower() for x in urls]]
    disguised = []
    disguised_set = set()
    if ch.get("disguised_links") or ch.get("lock_links") \
            or ch.get("raid_mode"):
        disguised_all = disguised_urls(text)
        disguised_set = {u.lower() for u in disguised_all}
        disguised = [u for u in disguised_all
                     if u.lower() not in [x.lower() for x in urls]]
    for url in urls + disguised:
        if any(_entry_matches(e, url)
               for e in _entries(ch.get("link_block"))):
            return True, "link_block"
        if any(_entry_matches(e, url)
               for e in _entries(ch.get("link_allow"))):
            continue
        own = (ch.get("username") or "").lstrip("@").lower() \
            if isinstance(ch.get("username"), str) else ""
        parsed = urlparse(url)
        own_path = parsed.path.lower().strip("/")
        if own and (parsed.hostname or "").lower() in (
                "t.me", "telegram.me", "telegram.dog") and (
                own_path == own
                or own_path.startswith(own + "/")):
            continue
        if own and re.match(
                r"tg://resolve\?domain=" + re.escape(own)
                + r"(?:&|$)", url, re.I):
            continue
        if ch.get("disguised_links") and not trusted and (
                url.lower() in disguised_set
                or _is_shortener_host(
                    (urlparse(url).hostname or "").lower())):
            return True, "disguised_link"
        if quarantine_blocks(ch) and not trusted and not is_staff:
            return True, "quarantine"
        if ch.get("lock_links") and not trusted:
            return True, "lock_links"
        if ch.get("moderation_links") and \
                core.suspicious_link_reasons(url):
            return True, "suspicious_link"
        if ch.get("link_strict"):
            return True, "link_not_allowed"
    return False, ""


def _moderate_ok(B, ch, uid):
    return bool(ch) and channel_can(B, ch, uid, "moderate")


async def show_protect(B, update, context, ch_id=None, notice="", section=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    if ch_id is None:
        ch = await _channel_picker(B, update, context, "protect")
        if ch is None:
            return
        ch_id = ch["id"]
    ch = canonical_channel(B, ch_id)
    if not ch or not channel_can(B, ch, uid, "moderate"):
        await show_hub(B, update, context, notice=_t(
            B, lang,
            "حماية النقاش تحتاج رتبة حارس نقاش وفوق.",
            "Discussion protection needs discussion guardian "
            "rank or above."))
        return
    def state(key):
        return _t(B, lang, "مفعّل", "On") if ch.get(key) else _t(
            B, lang, "معطّل", "Off")
    lines = [
        _t(B, lang, f"حماية نقاش {ch.get('title')}",
           f"Discussion protection: {ch.get('title')}"),
        _t(B, lang,
           "لازم البوت يكون مشرفًا في مجموعة النقاش المرتبطة "
           "بالقناة عشان تصله التعليقات ويقدر يحذف. التعليقات "
           "قبل تفعيل الحماية ما تنحذف، والرابط النظيف الشكل "
           "قد يمر، والرابط السليم المريب الشكل قد ينحذف إذا "
           "فعّلت حذف المشبوه. القائمة المسموحة تستثني روابطها، "
           "والممنوعة تنحذف دائمًا.",
           "The bot must be an admin in the linked discussion "
           "group to receive and delete comments. Older comments "
           "are not deleted, clean-looking scams may pass, and a "
           "legitimate odd-looking link may be deleted if "
           "suspicious deletion is on. Allowed entries are "
           "exempt; blocked entries are always deleted."),
        _t(B, lang,
           f"مجموعة النقاش المعروفة: "
           f"{ch.get('discussion_group_id') or 'ما عرفها البوت بعد'}",
           f"Known discussion group: "
           f"{ch.get('discussion_group_id') or 'not seen yet'}"),
        _t(B, lang,
           f"حذف الروابط المشبوهة: {state('moderation_links')}",
           f"Delete suspicious links: {state('moderation_links')}"),
        _t(B, lang,
           f"الترحيب التلقائي: {state('welcome_enabled')}",
           f"Automatic welcome: {state('welcome_enabled')}"),
        _t(B, lang,
           "وضع الهجوم يقفل الروابط والوسائط والحسابات الجديدة "
           "مؤقتًا. الصور المشتبهة افتراضيًا تنبيه لك بلا حذف، "
           "والحذف التلقائي خيارك وحدك بعد تحذير. فحص الصور "
           f"اليوم: {core.safe_int(ch.get('image_scans_today'))} من "
           f"{IMAGE_AD_DAILY_CAP}، وكل فحص أمر كتابي واحد.",
           "Raid mode temporarily blocks links, media and new "
           "accounts. Suspected photos alert you without deletion "
           "by default; auto-delete is your opt-in after a "
           "warning. Photo scans today: "
           f"{core.safe_int(ch.get('image_scans_today'))} of "
           f"{IMAGE_AD_DAILY_CAP}, one written command each."),
        _t(B, lang,
           f"تعليقات انحذفت بالحماية: "
           f"{core.safe_int(ch.get('moderated_count'))}",
           f"Comments deleted by protection: "
           f"{core.safe_int(ch.get('moderated_count'))}"),
    ]
    for field, (ar, en) in LIST_FIELDS.items():
        entries = ch.get(field) or []
        lines.append(f"{en if lang == 'en' else ar}: "
                     + (", ".join(entries) if entries
                        else _t(B, lang, "فاضية", "empty")))
    q_labels = {"off": ("معطّل", "Off"),
                "hours": ("أول 24 ساعة", "First 24 hours"),
                "messages": ("أول 5 رسائل", "First 5 messages"),
                "both": ("24 ساعة و5 رسائل", "24h and 5 messages")}
    img_labels = {"off": ("معطّل", "Off"),
                  "alert": ("تنبيه فقط", "Alert only"),
                  "auto": ("حذف تلقائي", "Auto-delete")}
    rows = [
        [_btn(_t(B, lang, "وضع الهجوم: ", "Raid mode: ")
              + state("raid_mode"),
              f"jb:protect_toggle:{ch['id']}:raid_mode")],
        [_btn(_t(B, lang, "حجر الجدد: ", "New-member quarantine: ")
              + _t(B, lang, *q_labels[quarantine_mode(ch)]),
              f"jb:quarantine_cycle:{ch['id']}"),
         _btn(_t(B, lang, "روابط مموّهة: ", "Disguised links: ")
              + state("disguised_links"),
              f"jb:protect_toggle:{ch['id']}:disguised_links")],
        [_btn(_t(B, lang, "صور إعلانية مشتبهة: ",
                 "Suspected ad photos: ")
              + _t(B, lang, *img_labels[image_ad_mode(ch)]),
              f"jb:image_ad:{ch['id']}"),
         _btn(_t(B, lang, "ملخص يومي: ", "Daily summary: ")
              + state("daily_summary"),
              f"jb:protect_toggle:{ch['id']}:daily_summary")],
        [_btn(_t(B, lang, "حماية متقدمة", "Advanced protection"),
              f"jb:protect_adv:{ch['id']}"),
         _btn(_t(B, lang, "أوامر المجموعة", "Group commands"),
              f"jb:gcmd:{ch['id']}")],
        [_btn(_t(B, lang, "اسم البوت هنا: ", "Bot name here: ")
              + (bot_display_name(ch)
                 or _t(B, lang, "الافتراضي", "default")),
              f"jb:botname:{ch['id']}")],
        [_btn(_t(B, lang, "أعضاء موثوقون", "Trusted members"),
              f"jb:trusted:{ch['id']}"),
         _btn(_t(B, lang, "سجل قرارات الصور",
                 "Photo decision log"),
              f"jb:image_log:{ch['id']}")],
        [_btn(_t(B, lang, "حذف المشبوه: ", "Suspicious deletion: ")
              + state("moderation_links"),
              f"jb:protect_toggle:{ch['id']}:moderation_links"),
         _btn(_t(B, lang, "الترحيب: ", "Welcome: ")
              + state("welcome_enabled"),
              f"jb:protect_toggle:{ch['id']}:welcome_enabled")],
        [_btn(_t(B, lang, "روابط مسموحة", "Allowed links"),
              f"jb:list:{ch['id']}:link_allow"),
         _btn(_t(B, lang, "روابط ممنوعة", "Blocked links"),
              f"jb:list:{ch['id']}:link_block")],
        [_btn(_t(B, lang, "إعادة توجيه مسموحة",
                 "Allowed forwards"),
              f"jb:list:{ch['id']}:forward_allow"),
         _btn(_t(B, lang, "إعادة توجيه ممنوعة",
                 "Blocked forwards"),
              f"jb:list:{ch['id']}:forward_block")],
        [_btn(_t(B, lang, "نص الترحيب", "Welcome text"),
              f"jb:welcome_edit:{ch['id']}"),
         _btn(_t(B, lang, "معاينة الترحيب", "Preview welcome"),
              f"jb:welcome_preview:{ch['id']}")],
        [_btn(_t(B, lang, "قفل الروابط: ", "Lock links: ")
              + state("lock_links"),
              f"jb:protect_toggle:{ch['id']}:lock_links"),
         _btn(_t(B, lang, "قفل التوجيه: ", "Lock forwards: ")
              + state("lock_forwards"),
              f"jb:protect_toggle:{ch['id']}:lock_forwards")],
        [_btn(_t(B, lang, "قفل الوسائط: ", "Lock media: ")
              + state("lock_media"),
              f"jb:protect_toggle:{ch['id']}:lock_media"),
         _btn(_t(B, lang, "قفل التعليقات: ", "Lock comments: ")
              + state("lock_comments"),
              f"jb:protect_toggle:{ch['id']}:lock_comments")],
        [_btn(_t(B, lang, "كلمات ممنوعة", "Banned words"),
              f"jb:words:{ch['id']}:banned_words"),
         _btn(_t(B, lang, "يوزرات منافسين", "Competitor usernames"),
              f"jb:words:{ch['id']}:competitor_usernames")],
        [_btn(_t(B, lang, "كشف الإعلانات: ", "Ad detection: ")
              + state("ad_detection"),
              f"jb:protect_toggle:{ch['id']}:ad_detection"),
         _btn(_t(B, lang, "العقوبة المتدرجة", "Graduated penalty"),
              f"jb:penalty:{ch['id']}")],
        [_btn(_t(B, lang, "مراقبة البروفايل: ",
                 "Profile watch: ") + state("profile_watch"),
              f"jb:protect_toggle:{ch['id']}:profile_watch"),
         _btn(_t(B, lang, "حسابات جديدة مشبوهة: ",
                 "Suspicious new accounts: ")
              + state("new_account_watch"),
              f"jb:protect_toggle:{ch['id']}:new_account_watch")],
        [_btn(_t(B, lang, "حد الإغراق بالدقيقة",
                 "Flood limit per minute"),
              f"jb:rate_limit:{ch['id']}"),
         _btn(_t(B, lang, "ردود تلقائية", "Auto replies"),
              f"jb:auto_replies:{ch['id']}")],
        [_btn(_t(B, lang, "ترحيب دوري", "Periodic welcome"),
              f"jb:periodic_welcome:{ch['id']}"),
         _btn(_t(B, lang, "كشف القناة", "Inspect channel"),
              f"jb:inspect:{ch['id']}")],
        _back(B, lang, "jb:protection"),
    ]
    # Split the 18-row screen into four doors; old
    # jb:protect:<id> opens the doors, every toggle/list
    # callback below is unchanged.
    sections = {
        "basics": (("الأساسيات", "Basics"), rows[0:6]),
        "links": (("الروابط والترحيب", "Links and welcome"),
                  rows[6:11]),
        "members": (("الأعضاء والمحتوى", "Members and content"),
                    rows[11:15]),
        "more": (("المزيد", "More"), rows[15:17]),
    }
    if section in sections:
        (ar, en), sec_rows = sections[section]
        await B.render(
            update, context,
            (notice + "\n\n" if notice else "")
            + lines[0] + "\n\n" + _t(B, lang, ar, en),
            reply_markup=InlineKeyboardMarkup(
                list(sec_rows) + [_back(B, lang,
                                        f"jb:protect:{ch['id']}")]))
        return
    door_rows = [
        [_btn(_t(B, lang, "الأساسيات", "Basics"),
              f"jb:protect_sec:{ch['id']}:basics"),
         _btn(_t(B, lang, "الروابط والترحيب",
                 "Links and welcome"),
              f"jb:protect_sec:{ch['id']}:links")],
        [_btn(_t(B, lang, "الأعضاء والمحتوى",
                 "Members and content"),
              f"jb:protect_sec:{ch['id']}:members"),
         _btn(_t(B, lang, "المزيد", "More"),
              f"jb:protect_sec:{ch['id']}:more")],
        _back(B, lang, "jb:protection"),
    ]
    await B.render(update, context,
                   (notice + "\n\n" if notice else "")
                   + "\n\n".join(lines),
                   reply_markup=InlineKeyboardMarkup(door_rows))


async def show_list(B, update, context, ch_id, field, notice=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    ch = canonical_channel(B, ch_id)
    if not ch or field not in LIST_FIELDS or not channel_can(
            B, ch, uid, "moderate"):
        await show_hub(B, update, context)
        return
    ar, en = LIST_FIELDS[field]
    entries = ch.get(field) or []
    lines = [en if lang == "en" else ar, ""]
    lines += [f"- {e}" for e in entries] or [
        _t(B, lang, "القائمة فاضية.", "The list is empty.")]
    if field.endswith("_allow"):
        strict_key = ("link_strict" if field == "link_allow"
                      else "forward_strict")
        lines.append(_t(
            B, lang,
            "الوضع الصارم: " + ("مفعّل، غير المسموح ينحذف"
                                 if ch.get(strict_key)
                                 else "معطّل، المسموح مستثنى فقط"),
            "Strict mode: " + ("on, anything not allowed is "
                               "deleted" if ch.get(strict_key)
                               else "off, allowed entries are "
                               "only exempt")))
    rows = [[_btn(_t(B, lang, f"حذف {e}", f"Remove {e}"),
                  f"jb:list_del:{ch['id']}:{field}:{i}")]
            for i, e in enumerate(entries)]
    rows.append([_btn(_t(B, lang, "إضافة", "Add"),
                      f"jb:list_add:{ch['id']}:{field}")])
    if field.endswith("_allow"):
        strict_key = ("link_strict" if field == "link_allow"
                      else "forward_strict")
        rows.append([_btn(
            _t(B, lang, "الوضع الصارم: ", "Strict mode: ")
            + (_t(B, lang, "مفعّل", "On") if ch.get(strict_key)
               else _t(B, lang, "معطّل", "Off")),
            f"jb:protect_toggle:{ch['id']}:{strict_key}")])
    rows.append(_back(B, lang, f"jb:protect:{ch['id']}"))
    await B.render(update, context,
                   (notice + "\n\n" if notice else "")
                   + "\n".join(lines),
                   reply_markup=InlineKeyboardMarkup(rows))


def welcome_text(ch, name, lang="ar"):
    custom = (ch or {}).get("welcome_text") or ""
    if custom:
        return signed_text(ch, custom.replace(
            "{name}", name or "").replace(
            "{channel}", (ch or {}).get("title") or ""))
    if lang == "en":
        return signed_text(ch, f"Welcome {name} to the "
                           f"discussion of {(ch or {}).get('title')}. "
                           "Please read the pinned rules and "
                           "keep links clean.")
    return signed_text(
        ch, f"أهلًا بك {name} في نقاش {(ch or {}).get('title')}. "
        "اقرأ القوانين المثبتة وخلك من الروابط المشبوهة.")


# ------------------------------------------------------- staff log UI
async def show_staff_log(B, update, context, ch_id=None):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    if ch_id is None:
        ch = await _channel_picker(B, update, context, "stafflog")
        if ch is None:
            return
        ch_id = ch["id"]
    ch = canonical_channel(B, ch_id)
    # Staff log carries actor IDs and action details: guardian
    # rank and above, not view-only followers (or editors).
    if not ch or not channel_can(B, ch, uid, "moderate"):
        await show_hub(B, update, context)
        return
    logs = [d for d in B.store.list("staff_log")
            if d.get("channel_doc") == ch["id"]]
    logs.sort(key=lambda d: d.get("at") or "", reverse=True)
    lines = [_t(B, lang, f"سجل إجراءات طاقم {ch.get('title')}",
                f"Staff action log: {ch.get('title')}"), ""]
    for doc in logs[:20]:
        lines.append(
            f"- {str(doc.get('at') or '')[:16].replace('T', ' ')} | "
            f"{doc.get('action')} | {doc.get('actor_id')}"
            + (f" | {doc['detail']}" if doc.get("detail") else ""))
    if not logs:
        lines.append(_t(B, lang,
                        "ما فيه إجراءات مسجلة بعد. الجدولة والنشر "
                        "والحذف وتغيير الرتب والحظر تنسجل هنا "
                        "وتصل مجموعة التحكم إن ربطتها.",
                        "No actions logged yet. Scheduling, "
                        "publishing, deletion, rank changes, and "
                        "bans are logged here and sent to the "
                        "control group when linked."))
    await B.render(update, context, "\n".join(lines),
                   reply_markup=InlineKeyboardMarkup(
                       [_back(B, lang)]))


# ------------------------------------------------------------- support
SUPPORT_TYPES = (("problem", "مشكلة", "Problem"),
                 ("report", "بلاغ", "Report"),
                 ("idea", "اقتراح", "Suggestion"))


async def show_support(B, update, context, notice=""):
    """Support lives on the owner's personal account (Khaled
    2027-01-01: «خلي الدعم على حسابي»), not as in-bot tickets and
    not inside the protection section. Only an abuse report stays
    an internal ticket, because it needs its context attached."""
    uid = update.effective_user.id
    lang = _lang(B, uid)
    url = ""
    getter = getattr(B, "support_contact_url", None)
    if callable(getter):
        try:
            url = getter() or ""
        except Exception:
            url = ""
    rows = []
    if url:
        rows.append([InlineKeyboardButton(
            _t(B, lang, "الدعم على حساب المالك",
               "Support on the owner's account"), url=url)])
        body = _t(
            B, lang,
            "الدعم والاقتراحات على حساب مالك البوت الشخصي في "
            "تلجرام: اضغط الزر واكتب له مباشرة.\n\n"
            "بلاغ الإساءة وحده يبقى تذكرة داخل البوت، لأنه يحتاج "
            "سياقه مرفقًا به. لا ترسل رمز تحقق أو كلمة مرور أبدًا.",
            "Support and suggestions go to the bot owner's "
            "personal Telegram account: tap the button and write "
            "to him directly.\n\n"
            "Only an abuse report stays as a ticket inside the "
            "bot, because it needs its context attached. Never "
            "send a verification code or password.")
    else:
        body = _t(
            B, lang,
            "حساب الدعم غير مضبوط بعد: يضبطه مالك البوت في "
            "إعدادات الاستضافة بمعرفه في تلجرام الذي يبدأ بـ@، "
            "لا برقم جوال أو رقم حساب.\n\n"
            "بلاغ الإساءة وحده يبقى تذكرة داخل البوت، لأنه يحتاج "
            "سياقه مرفقًا به. لا ترسل رمز تحقق أو كلمة مرور أبدًا.",
            "The support account is not configured yet: the bot "
            "owner sets it in hosting settings using a Telegram "
            "username starting with @, not a phone number or "
            "numeric account ID.\n\n"
            "Only an abuse report stays as a ticket inside the "
            "bot, because it needs its context attached. Never "
            "send a verification code or password.")
    rows.append([_btn(_t(B, lang, "بلاغ إساءة", "Abuse report"),
                      "jb:support_type:report")])
    rows.append(_back(B, lang, "help"))
    await B.render(update, context,
                   (notice + "\n\n" if notice else "") + body,
                   reply_markup=InlineKeyboardMarkup(rows))


async def support_preview(B, update, context, kind, text):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    context.user_data["jb_support"] = {"kind": kind, "text": text}
    rows = [[_btn(_t(B, lang, "إرسال للمالك", "Send to owner"),
                  "jb:support_do")],
            _back(B, lang, "jb:support")]
    await B.render(update, context, _t(
        B, lang, f"معاينة بلاغ الإساءة:\n\n{text}",
        f"Abuse report preview:\n\n{text}"),
        reply_markup=InlineKeyboardMarkup(rows))


async def support_send(B, update, context):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    pending = context.user_data.pop("jb_support", {}) or {}
    text = (pending.get("text") or "").strip()
    if not text:
        await show_support(B, update, context)
        return
    open_tickets = [t for t in B.store.list("support_tickets")
                    if t.get("user_id") == uid
                    and t.get("status") == "open"]
    if len(open_tickets) >= 3:
        await show_support(B, update, context, notice=_t(
            B, lang,
            "عندك 3 بلاغات مفتوحة، انتظر رد المالك قبل فتح بلاغ جديد.",
            "You have 3 open reports; wait for the owner's reply "
            "before opening another."))
        return
    ticket_id = core.new_id("sup_")
    user = update.effective_user
    B.store.put("support_tickets", ticket_id, {
        "id": ticket_id, "user_id": uid,
        "name": (getattr(user, "first_name", "") or "")[:80],
        "username": ("@" + user.username
                     if getattr(user, "username", None) else ""),
        "kind": pending.get("kind") or "problem", "text": text,
        "status": "open", "at": _now()})
    await B.notify_owners(
        context.bot,
        f"بلاغ إساءة جديد {ticket_id}\nمن {uid}: {text}",
        "owner_alerts")
    _hour = core.now_tz(getattr(B, "TZ_NAME", "Asia/Riyadh")).hour
    _hours = "" if 9 <= _hour < 23 else _t(
        B, lang,
        "\nساعات الدعم من 9 صباحًا إلى 11 مساءً بتوقيت السعودية، "
        "وبيوصلك الرد في أول وقت دعم.",
        "\nSupport hours are 9am-11pm Saudi time; you will get a "
        "reply in the next support window.")
    await show_support(B, update, context, notice=_t(
        B, lang,
        f"وصل بلاغك إلى المالك. رقم التذكرة: {ticket_id}",
        f"Report sent to the owner. Ticket: {ticket_id}") + _hours)


async def show_owner_tickets(B, update, context):
    if B.user_role(update.effective_user.id) != "owner":
        await B.deny(update, context)
        return
    tickets = [t for t in B.store.list("support_tickets")
               if t.get("status") == "open"]
    tickets.sort(key=lambda t: t.get("at") or "", reverse=True)
    rows = [[_btn(f"{t['id']} | {t.get('user_id')}",
                  f"jb:ticket:{t['id']}")] for t in tickets[:20]]
    rows.append(_back(B, "ar", "owner_dash"))
    await B.render(update, context,
                   "بلاغات الدعم المفتوحة: "
                   + (str(len(tickets)) if tickets else
                      "ما فيه تذاكر مفتوحة."),
                   reply_markup=InlineKeyboardMarkup(rows))


async def show_ticket(B, update, context, ticket_id):
    if B.user_role(update.effective_user.id) != "owner":
        await B.deny(update, context)
        return
    ticket = B.store.get("support_tickets", ticket_id)
    if not ticket:
        await show_owner_tickets(B, update, context)
        return
    rows = [[_btn("رد على المستخدم", f"jb:ticket_reply:{ticket_id}"),
             _btn("إغلاق التذكرة", f"jb:ticket_close:{ticket_id}")],
            _back(B, "ar", "jb:owner_tickets")]
    await B.render(
        update, context,
        f"تذكرة {ticket_id}\nمن {ticket.get('name')} "
        f"{ticket.get('username')} ({ticket.get('user_id')})\n"
        f"النوع: {ticket.get('kind')} | الحالة: "
        f"{ticket.get('status')}\n\n{ticket.get('text')}",
        reply_markup=InlineKeyboardMarkup(rows))


# -------------------------------------------------- updates/security
async def owner_announce_preview(B, update, context, kind, text):
    if B.user_role(update.effective_user.id) != "owner":
        await B.deny(update, context)
        return
    context.user_data["jb_announce"] = {"kind": kind, "text": text}
    title = ("تحذير أمني" if kind == "security"
             else "تحديث جديد في البوت")
    rows = [[_btn("إرسال لكل المستخدمين", "jb:announce_do")],
            _back(B, "ar", "owner_dash")]
    await B.render(update, context,
                   f"معاينة {title}:\n\n{title}\n\n{text}",
                   reply_markup=InlineKeyboardMarkup(rows))


async def owner_announce_send(B, update, context):
    if B.user_role(update.effective_user.id) != "owner":
        await B.deny(update, context)
        return
    pending = context.user_data.pop("jb_announce", {}) or {}
    text = (pending.get("text") or "").strip()
    if not text:
        await B.show_owner_dashboard(update, context)
        return
    kind = pending.get("kind") or "update"
    title = ("تحذير أمني" if kind == "security"
             else "تحديث جديد في البوت")
    recipients = core.broadcast_audience(
        B.owner_users_data(), "all", B.OWNER_IDS)
    sent = failed = 0
    for target in recipients:
        pace = getattr(B, "send_pace", None)
        if pace is not None:
            await pace(target)
        if await _send(B, context.bot, target,
                       f"{title}\n\n{text}"):
            sent += 1
        else:
            failed += 1
    doc_id = core.new_id("upd_")
    B.store.put("bot_updates", doc_id, {
        "id": doc_id, "kind": kind, "text": text, "at": _now(),
        "sent": sent, "failed": failed})
    await B.render(update, context,
                   f"أرسلت {title}. نجح: {sent} | فشل: {failed}",
                   reply_markup=InlineKeyboardMarkup(
                       [_back(B, "ar", "owner_dash")]))


async def show_security(B, update, context, notice=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    rows = [[_btn(_t(B, lang, "افحص رابطًا", "Check a link"),
                  "jb:link_check")],
            _back(B, lang, "help")]
    await B.render(update, context,
                   (notice + "\n\n" if notice else "")
                   + security_text(lang),
                   reply_markup=InlineKeyboardMarkup(rows))


async def show_index(B, update, context):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    rows = [[_btn(_t(B, lang, "مزايا البوت بفئاتها",
                     "Features by category"), "features")],
            [_btn(_t(B, lang, "انشر الفهرس في قناتي",
                     "Publish index to my channel"),
                  "jb:index_publish_pick")],
            _back(B, lang, "help")]
    await B.render(update, context, index_text(B, lang),
                   reply_markup=InlineKeyboardMarkup(rows))


async def show_last_update(B, update, context):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    updates = sorted(B.store.list("bot_updates"),
                     key=lambda d: d.get("at") or "", reverse=True)
    if not updates:
        text = _t(B, lang, "ما فيه إعلان تحديث منشور بعد.",
                  "No update announcement published yet.")
    else:
        latest = updates[0]
        title = _t(B, lang,
                   "تحذير أمني" if latest.get("kind") == "security"
                   else "آخر تحديث",
                   "Security warning"
                   if latest.get("kind") == "security"
                   else "Latest update")
        text = f"{title}\n\n{latest.get('text')}"
    await B.render(update, context, text,
                   reply_markup=InlineKeyboardMarkup(
                       [_back(B, lang, "help")]))


# --------------------------------------------------- main management
async def show_multi(B, update, context, notice=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    mine = [c for c in accessible_channels(B, uid)
            if channel_can(B, c, uid, "manage_channels")]
    if not mine:
        await show_hub(B, update, context, notice=_t(
            B, lang,
            "الإدارة الرئيسية تحتاج قناة أنت مالكها أو نائب نشر "
            "فيها.",
            "Main management needs a channel you own or are "
            "publishing deputy on."))
        return
    selected = set(context.user_data.get("jb_multi_selected") or [])
    rows = []
    for ch in mine:
        mark = "[x] " if ch["id"] in selected else "[ ] "
        rows.append([_btn(mark + (ch.get("title") or "قناة"),
                          f"jb:multi_toggle:{ch['id']}")])
    rows.append([_btn(_t(B, lang, "اختيار الكل", "Select all"),
                      "jb:multi_all")])
    rows.append([
        _btn(_t(B, lang, "إعلان واحد", "One announcement"),
             "jb:multi_action:announce"),
        _btn(_t(B, lang, "إيقاف النشر", "Pause publishing"),
             "jb:multi_action:pause")])
    rows.append([
        _btn(_t(B, lang, "استئناف النشر", "Resume publishing"),
             "jb:multi_action:resume"),
        _btn(_t(B, lang, "حظر عام", "Global ban"),
             "jb:multi_action:ban")])
    rows.append(_back(B, lang))
    await B.render(update, context,
                   (notice + "\n\n" if notice else "") + _t(
                       B, lang,
                       "إدارة رئيسية: اختر قنواتك، ثم إجراء واحد "
                       "ينطبق عليها كلها بنفس الوقت بعد معاينة "
                       "وتأكيد، والنتيجة لكل قناة على حدة.",
                       "Main management: pick your channels, then "
                       "one action applies to all of them at once "
                       "after preview and confirmation, with a "
                       "result per channel."),
                   reply_markup=InlineKeyboardMarkup(rows))


def _multi_channels(B, uid, context):
    selected = set(context.user_data.get("jb_multi_selected") or [])
    return [c for c in accessible_channels(B, uid)
            if c["id"] in selected
            and channel_can(B, c, uid, "manage_channels")]


async def multi_preview(B, update, context, action, text="",
                        target_id=None, username=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    channels = _multi_channels(B, uid, context)
    if action not in ("announce", "pause", "resume", "ban"):
        await show_multi(B, update, context)
        return
    if not channels:
        await show_multi(B, update, context, notice=_t(
            B, lang, "اختر قناة وحدة على الأقل أولًا.",
            "Pick at least one channel first."))
        return
    target_id = _cb_int(target_id)
    if action == "ban":
        shield = await ban_shield_reason(
            B, context.bot, uid, target_id, username, channels,
            lang, actor_username=getattr(
                update.effective_user, "username", "") or "")
        if shield:
            context.user_data.pop("jb_multi_pending", None)
            await show_multi(B, update, context, notice=shield)
            return
    context.user_data["jb_multi_pending"] = {
        "action": action, "text": text, "target_id": target_id,
        "username": username,
        "channels": [c["id"] for c in channels]}
    names = "، ".join(c.get("title") or "" for c in channels)
    label = {"announce": _t(B, lang, "إعلان", "Announcement"),
             "pause": _t(B, lang, "إيقاف نشر", "Pause"),
             "resume": _t(B, lang, "استئناف نشر", "Resume"),
             "ban": _t(B, lang, "حظر عام", "Global ban")}[action]
    detail = text or username or (
        str(target_id) if target_id else "")
    if action == "announce":
        stopped = [c.get("title") or "" for c in channels
                   if publish_block_reason(B, c, lang)]
        if stopped:
            detail += _t(
                B, lang,
                "\nقنوات موقوفة لن يصلها الإعلان: "
                + "، ".join(stopped),
                "\nStopped channels will be skipped: "
                + ", ".join(stopped))
    rows = [[_btn(_t(B, lang, "تأكيد التنفيذ على الكل",
                     "Confirm for all"), "jb:multi_do")],
            _back(B, lang, "jb:multi")]
    await B.render(update, context, _t(
        B, lang,
        f"معاينة إدارة رئيسية: {label}\nالقنوات: {names}\n"
        + (f"النص/الهدف: {detail}\n" if detail else "")
        + "ما ينفذ شيء إلا بعد تأكيدك.",
        f"Main management preview: {label}\nChannels: {names}\n"
        + (f"Text/target: {detail}\n" if detail else "")
        + "Nothing runs until you confirm."),
        reply_markup=InlineKeyboardMarkup(rows))


async def multi_execute(B, update, context):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    pending = context.user_data.pop("jb_multi_pending", {}) or {}
    action = pending.get("action")
    channels = [canonical_channel(B, cid)
                for cid in pending.get("channels") or []]
    channels = [c for c in channels if c
                and channel_can(B, c, uid, "manage_channels")]
    if action not in ("announce", "pause", "resume", "ban") \
            or not channels:
        await show_multi(B, update, context)
        return
    # Announce/ban/pause/resume only where adminship is proven
    # at execution time, not when the preview was shown.
    channels, skipped = await _fresh_channels(
        B, context.bot, channels, uid, force=True)
    if not channels:
        await show_multi(B, update, context, notice=_t(
            B, lang,
            "ما قدرت أؤكد إشرافيتك الفعلية في القنوات المختارة، "
            "فما نفذت شيئًا.",
            "Your real adminship could not be confirmed on the "
            "selected channels, so nothing ran."))
        return
    ban_target = _cb_int(pending.get("target_id"))
    if action == "ban":
        # Re-check at execution; one shielded channel blocks the
        # whole ban and no blacklist entry is written.
        shield = await ban_shield_reason(
            B, context.bot, uid, ban_target,
            pending.get("username") or "", channels, lang,
            actor_username=getattr(update.effective_user,
                                   "username", "") or "")
        if shield or not ban_target:
            await show_multi(
                B, update, context,
                notice=shield or _t(
                    B, lang, "الحظر يحتاج رقم حساب.",
                    "Ban needs a numeric ID."))
            return
    results = []
    for ch in channels:
        try:
            if action == "announce":
                blocked = publish_block_reason(B, ch, lang)
                if blocked:
                    raise ValueError(blocked)
                await context.bot.send_message(
                    ch["chat_id"], pending.get("text") or "")
            elif action == "pause":
                ch["paused"] = True
                B.store.put("channels", ch["id"], ch)
            elif action == "resume":
                # Resume clears an ordinary pause only; it must
                # not undo an emergency stop or unconfirmed
                # adminship.
                still_blocked = publish_block_reason(
                    B, {**ch, "paused": False}, lang)
                if still_blocked:
                    raise ValueError(still_blocked)
                ch["paused"] = False
                B.store.put("channels", ch["id"], ch)
            elif action == "ban":
                await context.bot.ban_chat_member(
                    ch["chat_id"], ban_target)
                if ch.get("discussion_group_id"):
                    await context.bot.ban_chat_member(
                        ch["discussion_group_id"], ban_target)
            results.append((ch.get("title"), True, ""))
            await log_staff_notify(
                B, context.bot, ch, uid, "إدارة رئيسية",
                f"{action} على {len(channels)} قناة")
        except Exception as exc:
            results.append((ch.get("title"), False, str(exc)[:120]))
    if action == "ban" and ban_target:
        entry_id = f"{uid}_{ban_target}"
        B.store.put("blacklist", entry_id, {
            "id": entry_id, "owner_id": uid,
            "target_id": ban_target,
            "username": pending.get("username") or "", "at": _now()})
    lines = [_t(B, lang, "نتيجة الإدارة الرئيسية:",
                "Main management result:")]
    for title, ok, err in results:
        lines.append(f"- {title}: "
                     + (_t(B, lang, "تم", "done") if ok
                        else _t(B, lang, f"فشل: {err}",
                                f"failed: {err}")))
    for ch in skipped:
        lines.append(_t(
            B, lang,
            f"- {ch.get('title')}: تخطيتها، إشرافيتك فيها غير "
            "مؤكدة حاليًا.",
            f"- {ch.get('title')}: skipped, your adminship "
            "there is not confirmed right now."))
    await show_multi(B, update, context, notice="\n".join(lines))


# ------------------------------------------------------------ callback
# Buttons that change protection, publish, delete, ban, restrict
# or export: a stale button in an old message must not let a
# guardian/deputy/owner whose Telegram adminship was removed act
# until the hourly recheck.  These heads verify the actor live
# (short proof cache) before their handler runs; view heads and
# ordinary messages never pay for a Telegram call.
_SENSITIVE_HEADS = frozenset({
    "rules_do", "index_publish_do", "protect_toggle", "list_del",
    "words_del", "word_pack_toggle", "raid_on", "quarantine_cycle",
    "media_lock_cycle", "sticker_cycle", "trusted_del",
    "penalty_toggle", "penalty_cycle", "penalty_set",
    "adjust_cycle", "image_ad_set", "prot_export", "copy_do",
    "export_channel", "smart_alerts_toggle", "weekly_backup_toggle",
    "silence_toggle", "pub_toggle", "pub_cycle", "approval_default",
    "stagger_copy", "auto_translate_set", "seasonal_add",
    "staff_del", "botname_do", "botname_clear", "restrict",
    "competitor_set", "satisfaction_toggle", "satisfaction_send",
    "public_page", "giveaway_draw"})


async def _sensitive_callback_ok(B, bot, uid, head, arg):
    """Fresh-adminship gate for sensitive buttons.  True also
    when the target record is gone: the handler then refuses on
    its own and nothing runs."""
    ch = None
    if head in ("rep_del", "rep_ban_do"):
        chat_id = _cb_int(arg)
        ch = _channel_by_discussion(B, chat_id) if chat_id else None
    elif head in ("img_del", "img_exempt"):
        doc = B.store.get("image_decisions", arg) or {}
        ch = canonical_channel(B, doc.get("channel_doc"))
    elif head in ("draft_approve", "draft_reject"):
        doc = B.store.get("shared_drafts", arg) or {}
        ch = canonical_channel(B, doc.get("channel_doc"))
    elif head in ("approve_post", "hold_post"):
        doc = B.store.get("posts", arg) or {}
        ch = canonical_channel(B, doc.get("channel_doc"))
    elif head == "join_ok":
        doc = B.store.get("channel_join_requests", arg) or {}
        ch = canonical_channel(B, doc.get("channel_doc"))
    elif head in _SENSITIVE_HEADS:
        ch = canonical_channel(B, arg)
    else:
        return True
    if not ch:
        return True
    # Final publish/delete/ban buttons bypass the proof cache;
    # configuration toggles may reuse a proof under a minute old.
    force = head in ("rules_do", "index_publish_do", "rep_del",
                     "rep_ban_do", "img_del", "export_channel",
                     "copy_do", "draft_approve")
    ok, _fresh = await verify_actor_fresh(
        B, bot, ch, uid, force=force)
    return ok


async def on_callback(B, update, context, data):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    parts = data.split(":")
    head = parts[1] if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""
    arg2 = parts[3] if len(parts) > 3 else ""
    if not await _sensitive_callback_ok(
            B, getattr(context, "bot", None), uid, head, arg):
        await show_hub(B, update, context, notice=_t(
            B, lang,
            "ما قدرت أؤكد إشرافيتك الفعلية في القناة، فما نفذت "
            "الإجراء. إذا رجعت مشرفًا بصلاحية نشر أعد المحاولة.",
            "Your real adminship could not be confirmed, so "
            "nothing ran. Retry once you are an admin with "
            "posting permission again."))
        return
    if head == "hub":
        await show_hub(B, update, context)
    elif head == "ranks":
        await show_ranks(B, update, context, arg or None)
    elif head == "staff_add":
        await show_staff_add(B, update, context, arg)
    elif head == "staff_rank":
        await send_staff_picker(B, update, context, arg, arg2)
    elif head == "staff_del":
        ch = canonical_channel(B, arg)
        target = _cb_int(arg2)
        if ch and ch.get("added_by") == uid and target:
            ch["staff"] = [e for e in staff_of(ch)
                           if core.safe_int(e.get("user_id"))
                           != target]
            B.store.put("channels", ch["id"], ch)
            await log_staff_notify(B, context.bot, ch, uid,
                                   "تغيير رتبة",
                                   f"حذف {target} من الطاقم")
            await show_ranks(B, update, context, ch["id"], notice=_t(
                B, lang, "حذفته من الطاقم.",
                "Removed from staff."))
        else:
            await show_hub(B, update, context)
    elif head == "join_rank":
        rows = [[_btn(rank_label(rank, lang),
                      f"jb:join_ok:{arg}:{rank}")]
                for rank in RANKS]
        rows.append(_back(B, lang))
        await B.render(update, context, _t(
            B, lang, "اختر رتبة طالب الانضمام:",
            "Pick the join requester's rank:"),
            reply_markup=InlineKeyboardMarkup(rows))
    elif head == "join_ok":
        await approve_join(B, update, context, arg, arg2)
    elif head == "join_no":
        req = B.store.get("channel_join_requests", arg)
        if req:
            ch = canonical_channel(B, req.get("channel_doc"))
            if ch and ch.get("added_by") == uid:
                req["status"] = "rejected"
                req["rejected_at"] = _now()
                B.store.put("channel_join_requests", arg, req)
                await _send(B, context.bot, req.get("user_id"), _t(
                    B, lang,
                    f"رفض مالك قناة {ch.get('title')} طلب انضمامك "
                    "للطاقم.",
                    f"The owner of {ch.get('title')} rejected "
                    "your staff join request."))
                await show_ranks(B, update, context, ch["id"],
                                 notice=_t(B, lang, "رفضت الطلب.",
                                           "Request rejected."))
                return
        await show_hub(B, update, context)
    elif head == "rules_pick":
        await show_rules(B, update, context)
    elif head == "rules":
        await show_rules(B, update, context, arg)
    elif head == "rules_do":
        await publish_rules(B, update, context, arg)
    elif head == "rules_edit":
        if not _moderate_ok(B, canonical_channel(B, arg), uid):
            await show_hub(B, update, context)
            return
        context.user_data.update({"state": "jb_rules_text",
                                  "jb_channel": arg})
        await B.render(update, context, _t(
            B, lang,
            "اكتب نص قوانين قناتك بنفسك، وبعدها تظهر لك معاينة "
            "قبل النشر.",
            "Write your channel rules; you will preview before "
            "publishing."),
            reply_markup=InlineKeyboardMarkup(
                [_back(B, lang, f"jb:rules:{arg}")]))
    elif head == "control":
        await show_control(B, update, context)
    elif head == "control_pick":
        await send_control_picker(B, update, context)
    elif head == "control_unlink":
        doc = B.store.get("users", str(uid)) or {}
        doc.pop("control_group_id", None)
        if doc:
            B.store.put("users", str(uid), doc)
        await show_control(B, update, context, notice=_t(
            B, lang, "ألغيت ربط مجموعة التحكم.",
            "Control group unlinked."))
    elif head == "blacklist":
        await show_blacklist(B, update, context)
    elif head == "ban_add":
        context.user_data["state"] = "jb_ban_target"
        await B.render(update, context, _t(
            B, lang,
            "اكتب رقم حساب من تريد حظره من كل قنواتك، أو يوزره "
            "مثل @name. تظهر لك معاينة قبل الحظر.",
            "Write the numeric ID or @username to ban from all "
            "your channels. You preview before banning."),
            reply_markup=InlineKeyboardMarkup(
                [_back(B, lang, "jb:blacklist")]))
    elif head == "ban_do":
        await do_global_ban(B, update, context)
    elif head == "unban":
        await do_unban(B, update, context, arg)
    elif head == "protect_pick":
        await show_protect(B, update, context)
    elif head == "protect":
        await show_protect(B, update, context, arg)
    elif head == "protect_sec":
        await show_protect(B, update, context, arg,
                           section=arg2)
    elif head == "protect_toggle":
        ch = canonical_channel(B, arg)
        if ch and channel_can(B, ch, uid, "moderate") \
                and arg2 in ("moderation_links", "welcome_enabled",
                             "link_strict", "forward_strict",
                             "lock_links", "lock_forwards",
                             "lock_media", "lock_comments",
                             "ad_detection", "profile_watch",
                             "new_account_watch", "raid_mode",
                             "disguised_links", "daily_summary",
                             "lock_animated", "mass_mention_lock",
                             "long_repeat_lock", "fake_watch",
                             "verify_on_join",
                             "impersonation_watch", "invite_lock",
                             "hidden_link_lock",
                             "new_hourly_limit", "mass_join_alert",
                             "repost_lock", "suspicious_warn"):
            if not ch.get(arg2):
                ok, gate_msg = protection_gate(
                    B, ch.get("added_by"), arg2, ch)
                if not ok:
                    await show_protect(B, update, context,
                                       ch["id"], notice=gate_msg)
                    return
                ch["protection_on"] = True
            ch[arg2] = not ch.get(arg2)
            B.store.put("channels", ch["id"], ch)
            await log_staff_notify(
                B, context.bot, ch, uid, "حماية النقاش",
                f"{arg2}: {'مفعّل' if ch[arg2] else 'معطّل'}")
            if arg2 in ("lock_animated", "mass_mention_lock",
                        "long_repeat_lock", "fake_watch",
                        "verify_on_join", "impersonation_watch",
                        "invite_lock", "hidden_link_lock",
                        "new_hourly_limit", "mass_join_alert",
                        "repost_lock", "suspicious_warn"):
                await show_protect_adv(B, update, context, ch["id"])
            elif arg2 in ("link_strict", "forward_strict"):
                field = ("link_allow" if arg2 == "link_strict"
                         else "forward_allow")
                await show_list(B, update, context, ch["id"], field)
            else:
                await show_protect(B, update, context, ch["id"])
        else:
            await show_hub(B, update, context)
    elif head == "list":
        await show_list(B, update, context, arg, arg2)
    elif head == "list_add":
        if not _moderate_ok(B, canonical_channel(B, arg), uid):
            await show_hub(B, update, context)
            return
        context.user_data.update({"state": "jb_list_add",
                                  "jb_channel": arg,
                                  "jb_field": arg2})
        hint = _t(B, lang,
                  "اكتب الرابط أو النطاق، مثل example.com"
                  if arg2.startswith("link") else
                  "اكتب يوزر القناة مثل @channel أو رقمها",
                  "Write the link or domain, e.g. example.com"
                  if arg2.startswith("link") else
                  "Write the channel @username or numeric ID")
        await B.render(update, context, hint,
                       reply_markup=InlineKeyboardMarkup(
                           [_back(B, lang,
                                  f"jb:list:{arg}:{arg2}")]))
    elif head == "list_del":
        ch = canonical_channel(B, arg)
        field = arg2
        index = _cb_int(parts[4], -1) if len(parts) > 4 else -1
        if ch and field in LIST_FIELDS and channel_can(
                B, ch, uid, "moderate"):
            entries = list(_entries(ch.get(field)))
            if 0 <= index < len(entries):
                removed = entries.pop(index)
                ch[field] = entries
                B.store.put("channels", ch["id"], ch)
                await log_staff_notify(
                    B, context.bot, ch, uid, "حماية النقاش",
                    f"حذف {removed} من {LIST_FIELDS[field][0]}")
            await show_list(B, update, context, ch["id"], field)
        else:
            await show_hub(B, update, context)
    elif head == "botname":
        await show_bot_name(B, update, context, arg)
    elif head == "botname_edit":
        if not _bot_name_owner_ok(canonical_channel(B, arg), uid):
            await show_hub(B, update, context)
            return
        context.user_data.update({"state": "jb_bot_name",
                                  "jb_channel": arg})
        await B.render(update, context, _t(
            B, lang,
            f"اكتب الاسم اللي يظهر أول رسائل البوت هنا، "
            f"بحد {BOT_NAME_MAX} حرفًا، بلا روابط أو يوزرات "
            "أو كلمات توحي بجهة رسمية. تظهر لك معاينة قبل "
            "الحفظ، واسم البوت الأصلي في تلجرام ما يتغير.",
            f"Write the name shown atop the bot's messages "
            f"here, up to {BOT_NAME_MAX} characters, no links, "
            "usernames or official-sounding words. You preview "
            "before saving; the real Telegram name never "
            "changes."),
            reply_markup=InlineKeyboardMarkup(
                [_back(B, lang, f"jb:botname:{arg}")]))
    elif head == "botname_pick":
        # Word request with several owned targets: the picker
        # only continues the pending preview, owner re-checked.
        ch = canonical_channel(B, arg)
        pending = context.user_data.get("jb_bot_name_word")
        if not _bot_name_owner_ok(ch, uid) \
                or not isinstance(pending, dict):
            context.user_data.pop("jb_bot_name_word", None)
            await show_hub(B, update, context)
            return
        if pending.get("action") == "reset":
            await show_bot_name_reset_preview(
                B, update, context, ch)
        else:
            name, err = clean_bot_display_name(
                pending.get("name"))
            if err:
                await show_bot_name(B, update, context, arg,
                                    notice=err)
            else:
                await show_bot_name_preview(
                    B, update, context, ch, name)
    elif head == "botname_do":
        ch = canonical_channel(B, arg)
        context.user_data.pop("jb_bot_name_word", None)
        pending = context.user_data.pop("jb_bot_name_pending", "")
        name, err = clean_bot_display_name(pending)
        if _bot_name_owner_ok(ch, uid) and name and not err:
            ch["bot_display_name"] = name
            B.store.put("channels", ch["id"], ch)
            await log_staff_notify(
                B, context.bot, ch, uid, "اسم البوت",
                f"صار الاسم الظاهر: {name}")
            await show_bot_name(B, update, context, arg, notice=_t(
                B, lang, "حفظت الاسم.", "Name saved."))
        else:
            await show_bot_name(B, update, context, arg,
                                notice=err or _t(
                                    B, lang, "ما انحفظ الاسم.",
                                    "Name was not saved."))
    elif head == "botname_cancel":
        context.user_data.pop("jb_bot_name_word", None)
        context.user_data.pop("jb_bot_name_pending", None)
        await show_bot_name(B, update, context, arg, notice=_t(
            B, lang, "ألغيت التغيير.", "Change cancelled."))
    elif head == "botname_clear":
        context.user_data.pop("jb_bot_name_word", None)
        context.user_data.pop("jb_bot_name_pending", None)
        ch = canonical_channel(B, arg)
        if _bot_name_owner_ok(ch, uid):
            ch.pop("bot_display_name", None)
            B.store.put("channels", ch["id"], ch)
            await log_staff_notify(
                B, context.bot, ch, uid, "اسم البوت",
                "رجع الاسم للافتراضي")
        await show_bot_name(B, update, context, arg, notice=_t(
            B, lang, "رجع الاسم للافتراضي.",
            "Back to the default name."))
    elif head == "welcome_edit":
        if not _moderate_ok(B, canonical_channel(B, arg), uid):
            await show_hub(B, update, context)
            return
        context.user_data.update({"state": "jb_welcome_text",
                                  "jb_channel": arg})
        await B.render(update, context, _t(
            B, lang,
            "اكتب نص الترحيب. تقدر تستخدم {name} لاسم العضو و"
            "{channel} لاسم القناة.",
            "Write the welcome text. Use {name} for the member "
            "and {channel} for the channel."),
            reply_markup=InlineKeyboardMarkup(
                [_back(B, lang, f"jb:protect:{arg}")]))
    elif head == "welcome_preview":
        ch = canonical_channel(B, arg)
        await show_protect(B, update, context, arg, notice=_t(
            B, lang, "معاينة الترحيب:\n",
            "Welcome preview:\n")
            + welcome_text(ch, _t(B, lang, "عضو جديد", "new member"),
                           lang))
    elif head == "stafflog_pick":
        await show_staff_log(B, update, context)
    elif head == "stafflog":
        await show_staff_log(B, update, context, arg)
    elif head == "support":
        await show_support(B, update, context)
    elif head == "support_type":
        if arg != "report":
            # Stale problem/suggestion buttons: support moved to
            # the owner's personal account, no ticket is opened.
            await show_support(B, update, context)
            return
        context.user_data.update({"state": "jb_support_text",
                                  "jb_support_kind": "report"})
        await B.render(update, context, _t(
            B, lang, "اكتب بلاغ الإساءة في رسالة واحدة، مع سياقه.",
            "Write the abuse report in one message, with its "
            "context."),
            reply_markup=InlineKeyboardMarkup(
                [_back(B, lang, "jb:support")]))
    elif head == "support_do":
        await support_send(B, update, context)
    elif head == "owner_tickets":
        await show_owner_tickets(B, update, context)
    elif head == "ticket":
        await show_ticket(B, update, context, arg)
    elif head == "ticket_close":
        if B.user_role(uid) != "owner":
            await B.deny(update, context)
            return
        ticket = B.store.get("support_tickets", arg)
        if ticket:
            ticket["status"] = "closed"
            B.store.put("support_tickets", arg, ticket)
        await show_owner_tickets(B, update, context)
    elif head == "ticket_reply":
        if B.user_role(uid) != "owner":
            await B.deny(update, context)
            return
        context.user_data.update({"state": "jb_ticket_reply",
                                  "jb_ticket": arg})
        await B.render(update, context,
                       "اكتب ردك على المستخدم.",
                       reply_markup=InlineKeyboardMarkup(
                           [_back(B, "ar", f"jb:ticket:{arg}")]))
    elif head == "owner_update":
        if B.user_role(uid) != "owner":
            await B.deny(update, context)
            return
        context.user_data.update({"state": "jb_announce_text",
                                  "jb_announce_kind": "update"})
        await B.render(update, context,
                       "اكتب إعلان التحديث: وش الجديد ومثال عليه. "
                       "تظهر معاينة قبل الإرسال لكل المستخدمين.",
                       reply_markup=InlineKeyboardMarkup(
                           [_back(B, "ar", "owner_dash")]))
    elif head == "owner_security":
        if B.user_role(uid) != "owner":
            await B.deny(update, context)
            return
        await owner_announce_preview(
            B, update, context, "security", security_text("ar"))
    elif head == "announce_do":
        await owner_announce_send(B, update, context)
    elif head == "security":
        await show_security(B, update, context)
    elif head == "link_check":
        context.user_data["state"] = "jb_link_check"
        await B.render(update, context, _t(
            B, lang, "الصق الرابط اللي تبغى تفحصه.",
            "Paste the link to check."),
            reply_markup=InlineKeyboardMarkup(
                [_back(B, lang, "jb:security")]))
    elif head == "index":
        await show_index(B, update, context)
    elif head == "last_update":
        await show_last_update(B, update, context)
    elif head == "index_publish_pick":
        ch = await _channel_picker(B, update, context,
                                   "index_publish")
        if ch is not None:
            await index_publish_preview(B, update, context, ch["id"])
    elif head == "index_publish":
        await index_publish_preview(B, update, context, arg)
    elif head == "index_publish_do":
        ch = canonical_channel(B, arg)
        if ch and channel_can(B, ch, uid, "manage_rules") \
                and not publish_block_reason(B, ch, lang):
            try:
                msg = await context.bot.send_message(
                    ch["chat_id"], index_text(B, lang)[:4096])
                try:
                    await context.bot.pin_chat_message(
                        ch["chat_id"], msg.message_id)
                except TelegramError:
                    pass
                await log_staff_notify(B, context.bot, ch, uid,
                                       "نشر فهرس",
                                       "نشر فهرس الشرح في القناة")
                await show_index(B, update, context)
                return
            except TelegramError as exc:
                await show_hub(B, update, context, notice=str(exc))
                return
        await show_hub(B, update, context)
    elif head == "multi":
        await show_multi(B, update, context)
    elif head == "multi_toggle":
        selected = set(context.user_data.get(
            "jb_multi_selected") or [])
        selected.symmetric_difference_update({arg})
        context.user_data["jb_multi_selected"] = list(selected)
        await show_multi(B, update, context)
    elif head == "multi_all":
        context.user_data["jb_multi_selected"] = [
            c["id"] for c in accessible_channels(B, uid)
            if channel_can(B, c, uid, "manage_channels")]
        await show_multi(B, update, context)
    elif head == "multi_action":
        if arg in ("pause", "resume"):
            await multi_preview(B, update, context, arg)
        elif arg == "announce":
            context.user_data["state"] = "jb_multi_announce"
            await B.render(update, context, _t(
                B, lang,
                "اكتب نص الإعلان الواحد للقنوات المختارة.",
                "Write the one announcement for the selected "
                "channels."),
                reply_markup=InlineKeyboardMarkup(
                    [_back(B, lang, "jb:multi")]))
        elif arg == "ban":
            context.user_data["state"] = "jb_multi_ban"
            await B.render(update, context, _t(
                B, lang,
                "اكتب رقم حساب من تريد حظره من القنوات المختارة.",
                "Write the numeric ID to ban from the selected "
                "channels."),
                reply_markup=InlineKeyboardMarkup(
                    [_back(B, lang, "jb:multi")]))
    elif head == "multi_do":
        await multi_execute(B, update, context)
    elif head == "rep_del":
        # Report action from control group / owner: delete reported.
        chat_id, msg_id = _cb_int(arg), _cb_int(arg2)
        ch = _channel_by_discussion(B, chat_id) if chat_id else None
        if ch and msg_id and channel_can(B, ch, uid, "moderate"):
            try:
                await context.bot.delete_message(chat_id, msg_id)
                await log_staff_notify(
                    B, context.bot, ch, uid, "بلاغ نقاش",
                    f"حذف رسالة مبلغ عنها {msg_id}")
            except TelegramError:
                pass
    elif head == "rep_ban":
        chat_id, target = _cb_int(arg), _cb_int(arg2)
        ch = _channel_by_discussion(B, chat_id) if chat_id else None
        if ch and target and channel_can(B, ch, uid, "moderate"):
            shield = await ban_shield_reason(
                B, context.bot, uid, target, "", [ch], lang,
                actor_username=getattr(update.effective_user,
                                       "username", "") or "")
            if shield:
                await show_hub(B, update, context, notice=shield)
                return
            rows = [[_btn(_t(B, lang, "تأكيد حظر صاحب الرسالة",
                             "Confirm ban"),
                          f"jb:rep_ban_do:{chat_id}:{target}")],
                    _back(B, lang, "jb:hub")]
            await B.render(update, context, _t(
                B, lang,
                f"معاينة حظر {target} من مجموعة نقاش "
                f"{ch.get('title')} وقناتها فقط؟",
                f"Ban preview for {target} from the discussion "
                f"of {ch.get('title')} and all your channels?"),
                reply_markup=InlineKeyboardMarkup(rows))
    elif head == "rep_ban_do":
        chat_id, target = _cb_int(arg), _cb_int(arg2)
        ch = _channel_by_discussion(B, chat_id) if chat_id else None
        if ch and target and channel_can(B, ch, uid, "moderate"):
            shield = await ban_shield_reason(
                B, context.bot, uid, target, "", [ch], lang,
                actor_username=getattr(update.effective_user,
                                       "username", "") or "")
            if shield:
                await show_hub(B, update, context, notice=shield)
                return
            # Report ban is scoped to THIS channel only, not all
            # of the owner's channels.
            owner = ch.get("added_by")
            entry_id = f"{owner}_{ch['id']}_{target}"
            B.store.put("blacklist", entry_id, {
                "id": entry_id, "owner_id": owner,
                "channel_doc": ch["id"],
                "target_id": target, "username": "", "at": _now()})
            for own in [ch]:
                for chat in [own["chat_id"],
                             own.get("discussion_group_id")]:
                    if chat:
                        try:
                            await context.bot.ban_chat_member(
                                chat, target)
                        except TelegramError:
                            pass
            await log_staff_notify(B, context.bot, ch, uid,
                                   "بلاغ نقاش",
                                   f"حظر {target} بعد بلاغ")
            await show_hub(B, update, context, notice=_t(
                B, lang, "انحظر صاحب الرسالة.",
                "The reported user was banned."))
    elif head.startswith("gcmd"):
        await group_commands.on_callback(B, update, context, data)
    elif await on_callback_extra(B, update, context, data):
        return
    else:
        await show_hub(B, update, context)


async def index_publish_preview(B, update, context, ch_id):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    ch = canonical_channel(B, ch_id)
    if not ch or not channel_can(B, ch, uid, "manage_rules"):
        await show_hub(B, update, context)
        return
    rows = [[_btn(_t(B, lang, "انشر وثبّت الفهرس",
                     "Publish and pin index"),
                  f"jb:index_publish_do:{ch['id']}")],
            _back(B, lang, "jb:index")]
    await B.render(update, context, _t(
        B, lang,
        f"معاينة نشر فهرس الشرح في {ch.get('title')}:\n\n",
        f"Index publish preview for {ch.get('title')}:\n\n")
        + index_text(B, lang)[:3000],
        reply_markup=InlineKeyboardMarkup(rows))


def _channel_by_discussion(B, group_id):
    # A standalone group record wins over a channel that merely
    # links the same group as its discussion, so the group's own
    # protection settings govern it.
    fallback = None
    for ch in canonical_channels(B):
        if is_group_doc(ch) and ch.get("chat_id") == group_id:
            return ch
        if fallback is None and \
                ch.get("discussion_group_id") == group_id:
            fallback = ch
    return fallback


# --------------------------------------------------------------- state
# Typed-input states that change protection/rules/channel
# settings: the prompt may sit open while adminship is removed,
# so the answer is gated on a fresh proof like a sensitive
# button.  The channel id rides in user_data["jb_channel"].
_SENSITIVE_STATES = frozenset({
    "jb_rules_text", "jb_bot_name", "jb_welcome_text",
    "jb_list_add", "jb_trusted_add", "jb_sticker_packs",
    "jb_temp_exempt", "jb_readonly", "jb_monthly_goal",
    "jb_event_trigger", "jb_ads_offer", "jb_words_add",
    "jb_rate_limit", "jb_auto_reply", "jb_periodic_welcome"})


async def _sensitive_state_ok(B, update, context, state):
    if state not in _SENSITIVE_STATES:
        return True
    ch = canonical_channel(
        B, context.user_data.get("jb_channel") or "")
    if not ch:
        return True  # handler refuses on the missing record
    ok, _fresh = await verify_actor_fresh(
        B, context.bot, ch, update.effective_user.id)
    return ok


async def on_state(B, update, context, state, text):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    text = (text or "").strip()
    if not await _sensitive_state_ok(B, update, context, state):
        context.user_data.pop("state", None)
        context.user_data.pop("jb_channel", None)
        await show_hub(B, update, context, notice=_t(
            B, lang,
            "ما قدرت أؤكد إشرافيتك الفعلية في القناة، فما حفظت "
            "التغيير.",
            "Your real adminship could not be confirmed, so "
            "the change was not saved."))
        return
    if state == "jb_rules_text":
        ch_id = context.user_data.pop("jb_channel", "")
        context.user_data.pop("state", None)
        ch = canonical_channel(B, ch_id)
        if _moderate_ok(B, ch, uid) and text:
            ch["rules_text"] = text[:3500]
            B.store.put("channels", ch["id"], ch)
        await show_rules(B, update, context, ch_id)
    elif state == "jb_bot_name":
        ch_id = context.user_data.pop("jb_channel", "")
        context.user_data.pop("state", None)
        ch = canonical_channel(B, ch_id)
        if not _bot_name_owner_ok(ch, uid):
            await show_hub(B, update, context)
            return
        name, err = clean_bot_display_name(text)
        if err:
            await show_bot_name(B, update, context, ch_id,
                                notice=err)
            return
        await show_bot_name_preview(B, update, context, ch, name)
    elif state == "jb_welcome_text":
        ch_id = context.user_data.pop("jb_channel", "")
        context.user_data.pop("state", None)
        ch = canonical_channel(B, ch_id)
        if _moderate_ok(B, ch, uid) and text:
            ch["welcome_text"] = text[:1000]
            ch["welcome_enabled"] = True
            B.store.put("channels", ch["id"], ch)
        await show_protect(B, update, context, ch_id)
    elif state == "jb_ban_target":
        context.user_data.pop("state", None)
        target_id, username = parse_ban_target(text)
        if not target_id and not username:
            await show_blacklist(B, update, context, notice=_t(
                B, lang,
                "ما فهمت الحساب. اكتب رقمه أو يوزره مثل @name.",
                "Write the numeric ID or @username."))
            return
        await ban_preview(B, update, context, target_id, username)
    elif state == "jb_list_add":
        ch_id = context.user_data.pop("jb_channel", "")
        field = context.user_data.pop("jb_field", "")
        context.user_data.pop("state", None)
        ch = canonical_channel(B, ch_id)
        if ch and field in LIST_FIELDS and text and channel_can(
                B, ch, uid, "moderate"):
            entry = _norm_entry(text) if field.startswith("link") \
                else text.strip()
            entries = list(_entries(ch.get(field)))
            if entry and entry not in entries:
                entries.append(entry[:200])
                ch[field] = entries[-100:]
                B.store.put("channels", ch["id"], ch)
                await log_staff_notify(
                    B, context.bot, ch, uid, "حماية النقاش",
                    f"إضافة {entry} إلى {LIST_FIELDS[field][0]}")
        await show_list(B, update, context, ch_id, field)
    elif state == "jb_trusted_add":
        ch_id = context.user_data.pop("jb_channel", "")
        context.user_data.pop("state", None)
        ch = canonical_channel(B, ch_id)
        target_id, username = parse_ban_target(text)
        entry = str(target_id) if target_id else \
            (username or "").lstrip("@").lower()
        if ch and entry and _moderate_ok(B, ch, uid):
            entries = trusted_members(ch)
            if entry not in entries:
                entries.append(entry)
                ch["trusted_members"] = entries[-100:]
                B.store.put("channels", ch["id"], ch)
        await show_trusted(B, update, context, ch_id)
    elif state == "jb_sticker_packs":
        ch_id = context.user_data.pop("jb_channel", "")
        context.user_data.pop("state", None)
        ch = canonical_channel(B, ch_id)
        if ch and _moderate_ok(B, ch, uid):
            packs = [re.sub(r"[^A-Za-z0-9_]", "", p)[:64]
                     for p in text.split(",")]
            ch["banned_sticker_packs"] = [
                p for p in packs if p][:50]
            B.store.put("channels", ch["id"], ch)
        await show_protect_adv(B, update, context, ch_id)
    elif state == "jb_temp_exempt":
        ch_id = context.user_data.pop("jb_channel", "")
        context.user_data.pop("state", None)
        ch = canonical_channel(B, ch_id)
        parts = text.split()
        if ch and _moderate_ok(B, ch, uid) and len(parts) == 2 \
                and parts[0].isdigit() and parts[1].isdigit():
            hours = max(1, min(24 * 30, int(parts[1])))
            exemptions = ch.get("temp_exemptions")
            if not isinstance(exemptions, dict):
                exemptions = {}
            exemptions = {k: v for k, v in exemptions.items()
                          if core.parse_iso(v) and core.parse_iso(v)
                          > datetime.now(timezone.utc)}
            exemptions[parts[0]] = core.iso(
                datetime.now(timezone.utc) + timedelta(hours=hours))
            ch["temp_exemptions"] = dict(
                list(exemptions.items())[-100:])
            B.store.put("channels", ch["id"], ch)
        await show_protect_adv(B, update, context, ch_id)
    elif state == "jb_readonly":
        ch_id = context.user_data.pop("jb_channel", "")
        context.user_data.pop("state", None)
        ch = canonical_channel(B, ch_id)
        parts = text.split()
        if ch and _moderate_ok(B, ch, uid) and len(parts) == 2 \
                and all(x.isdigit() and 0 <= int(x) <= 23
                        for x in parts):
            if parts == ["0", "0"]:
                ch["readonly_window"] = None
            else:
                ok, _msg = protection_gate(
                    B, ch.get("added_by"), "readonly_window", ch)
                if ok:
                    ch["readonly_window"] = [int(parts[0]),
                                             int(parts[1])]
                    ch["protection_on"] = True
            B.store.put("channels", ch["id"], ch)
        await show_protect_adv(B, update, context, ch_id)

    elif state == "jb_archive_search":
        ch_id = context.user_data.pop("jb_channel", "")
        context.user_data.pop("state", None)
        await show_archive(B, update, context, ch_id, query=text[:100])
    elif state == "jb_archive_edit":
        post_id = context.user_data.pop("jb_post", "")
        context.user_data.pop("state", None)
        post = B.store.get("posts", post_id)
        ch = canonical_channel(B, post.get("channel_doc")) if post \
            else None
        if post and ch and text and channel_can(B, ch, uid,
                                                "schedule"):
            import uuid as _uuid
            new_post = dict(post)
            new_post.update({
                "id": _uuid.uuid4().hex, "status": "pending",
                "text": text[:4000],
                "scheduled_at": core.iso(
                    datetime.now(timezone.utc) + timedelta(days=1)),
                "created_by": uid, "attempts": 0})
            B.store.put("posts", new_post["id"], new_post)
        await show_archive(B, update, context,
                           ch["id"] if ch else "")
    elif state == "jb_draft_add":
        context.user_data.pop("state", None)
        mine = [c for c in accessible_channels(B, uid)
                if channel_can(B, c, uid, "schedule")]
        if mine and text:
            import uuid as _uuid
            ch = mine[0]
            draft = {"id": _uuid.uuid4().hex,
                     "channel_doc": ch["id"], "text": text[:4000],
                     "created_by": uid, "status": "pending",
                     "at": _now()}
            B.store.put("shared_drafts", draft["id"], draft)
            await _send(B, context.bot, ch.get("added_by"),
                        f"مسودة طاقم جديدة لقناة {ch.get('title')} "
                        "بانتظار اعتمادك من مسودات الطاقم.")
        await show_drafts(B, update, context)

    elif state == "jb_monthly_goal":
        ch_id = context.user_data.pop("jb_channel", "")
        context.user_data.pop("state", None)
        ch = canonical_channel(B, ch_id)
        parts = text.split()
        if ch and len(parts) == 2 and all(x.isdigit() for x in parts) \
                and channel_can(B, ch, uid, "manage_channels"):
            ch["goal_posts"] = int(parts[0]) or None
            ch["goal_subscribers"] = int(parts[1]) or None
            B.store.put("channels", ch["id"], ch)
        await show_dashboard(B, update, context, ch_id)
    elif state == "jb_smart_repost":
        post_id = context.user_data.pop("jb_post", "")
        context.user_data.pop("state", None)
        post = B.store.get("posts", post_id)
        ch = canonical_channel(B, post.get("channel_doc")) if post \
            else None
        if post and ch and channel_can(B, ch, uid, "schedule"):
            import uuid as _uuid
            new_post = dict(post)
            if text.strip().lower() not in ("نفسه", "same"):
                new_post["text"] = text[:4000]
            new_post.update({
                "id": _uuid.uuid4().hex, "status": "pending",
                "scheduled_at": core.iso(
                    datetime.now(timezone.utc) + timedelta(days=7)),
                "created_by": uid, "attempts": 0})
            B.store.put("posts", new_post["id"], new_post)
        await show_dashboard(B, update, context,
                             ch["id"] if ch else "")



    elif state == "jb_event_trigger":
        ch_id = context.user_data.pop("jb_channel", "")
        context.user_data.pop("state", None)
        ch = canonical_channel(B, ch_id)
        if ch and ch.get("added_by") == uid:
            if text.strip().lower() in ("إيقاف", "off"):
                ch["event_trigger"] = {}
            elif "|" in text:
                keyword, post_text = [x.strip()
                                      for x in text.split("|", 1)]
                if keyword and post_text:
                    ch["event_trigger"] = {
                        "keyword": keyword[:100],
                        "text": post_text[:2000]}
            B.store.put("channels", ch["id"], ch)
        await show_publish_plus(B, update, context, ch_id)
    elif state == "jb_ads_offer":
        ch_id = context.user_data.pop("jb_channel", "")
        context.user_data.pop("state", None)
        ch = canonical_channel(B, ch_id)
        if ch and ch.get("added_by") == uid:
            if text.strip().lower() in ("إيقاف", "off"):
                ch["ad_offer"] = {"enabled": False}
                B.store.put("channels", ch["id"], ch)
            else:
                parts = text.split(None, 2)
                # Bounded ASCII digits, then a hard range check:
                # a giant price is REJECTED (existing offer left
                # untouched), never silently clamped to the cap.
                price = _cb_int(parts[0]) if len(parts) >= 2 \
                    and re.fullmatch(r"[0-9]{1,9}", parts[0]) \
                    else None
                days = _cb_int(parts[1]) if len(parts) >= 2 \
                    and re.fullmatch(r"[0-9]{1,9}", parts[1]) \
                    else None
                if price is not None and days is not None \
                        and ADS_PRICE_MIN <= price <= ADS_PRICE_MAX \
                        and ADS_DAYS_MIN <= days <= ADS_DAYS_MAX:
                    ch["ad_offer"] = {
                        "enabled": True, "price": price,
                        "days": days,
                        "types": parts[2][:200]
                        if len(parts) > 2 else ""}
                    B.store.put("channels", ch["id"], ch)
                else:
                    await _send(
                        B, context.bot,
                        update.effective_chat.id, _t(
                            B, lang,
                            f"رفضت العرض: السعر لازم بين "
                            f"{ADS_PRICE_MIN} و{ADS_PRICE_MAX} "
                            f"نجمة والمدة بين {ADS_DAYS_MIN} و"
                            f"{ADS_DAYS_MAX} يومًا، مثل: 100 3 "
                            "تقنية. عرضك الحالي ما تغير.",
                            f"Offer rejected: price must be "
                            f"{ADS_PRICE_MIN}-{ADS_PRICE_MAX} "
                            f"Stars and days {ADS_DAYS_MIN}-"
                            f"{ADS_DAYS_MAX}, e.g. 100 3 tech. "
                            "Your current offer is unchanged."))
        await on_callback(B, update, context,
                          f"jb:ads_market:{ch_id}")
    elif state == "jb_ads_buy":
        ch_id = context.user_data.pop("jb_channel", "")
        context.user_data.pop("state", None)
        ch = canonical_channel(B, ch_id)
        offer = (ch or {}).get("ad_offer") or {}
        if not ch or not core.safe_bool(offer.get("enabled")):
            await _send(B, context.bot, update.effective_chat.id,
                        "عرض الإعلانات في هذه القناة متوقف حاليًا.")
            return
        pending_mine = [d for d in B.store.list("ad_deals")
                        if d.get("advertiser") == uid
                        and d.get("channel_doc") == ch_id
                        and d.get("status") in (
                            "pending_owner", "awaiting_payment")]
        if len(pending_mine) >= 3:
            await _send(B, context.bot, update.effective_chat.id,
                        "عندك 3 طلبات إعلان معلقة في هذه القناة. "
                        "انتظر رد صاحبها قبل طلب جديد.")
            return
        import ads_market
        try:
            deal = ads_market.new_deal(
                ch_id, ch.get("title"), ch.get("added_by"), uid,
                text, offer.get("price"), offer.get("days"))
        except Exception as exc:
            await _send(B, context.bot, update.effective_chat.id,
                        f"رفض الإعلان: {exc}")
            return
        B.store.put("ad_deals", deal["id"], deal)
        rows = [[_btn("موافقة على الإعلان",
                      f"jb:ads_approve:{deal['id']}"),
                 _btn("رفض بلا سبب",
                      f"jb:ads_reject:{deal['id']}")]]
        await _send(B, context.bot, ch.get("added_by"),
                    f"طلب إعلان مضمون في {ch.get('title')}\n"
                    f"السعر {deal['amount']} نجمة لمدة "
                    f"{deal['days']} أيام، حصتك "
                    f"{deal['owner_share']} ونسبة البوت "
                    f"{deal['fee']}.\n"
                    + ads_market.payout_notice(deal['amount'])
                    + f"\nنص الإعلان:\n{deal['ad_text']}",
                    InlineKeyboardMarkup(rows))
        await _send(B, context.bot, update.effective_chat.id,
                    "أرسلت إعلانك لموافقة صاحب القناة. لا تدفع "
                    "شيئًا حتى يوافق.")
    elif state == "jb_ad_exchange":
        ch_id = context.user_data.pop("jb_channel", "")
        context.user_data.pop("state", None)
        ch = canonical_channel(B, ch_id)
        parts = text.split()
        partner = None
        if len(parts) == 2 and parts[1].isdigit():
            wanted = parts[0].lstrip("@").lower()
            partner = next((c for c in canonical_channels(B)
                            if (c.get("username") or "")
                            .lstrip("@").lower() == wanted), None)
        if ch and partner and partner["id"] != ch["id"]:
            import uuid as _uuid
            doc = {"id": _uuid.uuid4().hex,
                   "channel_doc": ch["id"],
                   "partner_doc": partner["id"],
                   "partner_owner": partner.get("added_by"),
                   "days": max(1, min(30, int(parts[1]))),
                   "status": "pending", "at": _now()}
            B.store.put("ad_exchanges", doc["id"], doc)
            rows = [[_btn("موافقة على التبادل الإعلاني",
                          f"jb:ad_exchange_approve:{doc['id']}")]]
            await _send(B, context.bot, partner.get("added_by"),
                        f"طلب تبادل إعلاني من {ch.get('title')} "
                        f"لمدة {doc['days']} أيام. لا ينشر شيء "
                        "إلا بموافقتك.",
                        InlineKeyboardMarkup(rows))
            await show_audience(B, update, context, ch_id, notice=_t(
                B, lang, "أرسلت طلب الموافقة لصاحب القناة الشريكة.",
                "Approval request sent to the partner owner."))
        else:
            await show_audience(B, update, context, ch_id, notice=_t(
                B, lang,
                "ما لقيت القناة الشريكة في البوت أو الصيغة غلط.",
                "Partner channel not found in the bot or bad format."))
    elif state == "jb_giveaway":
        ch_id = context.user_data.pop("jb_channel", "")
        context.user_data.pop("state", None)
        ch = canonical_channel(B, ch_id)
        parts = text.rsplit(" ", 1)
        if ch and len(parts) == 2 and parts[1].isdigit():
            import uuid as _uuid
            doc = {"id": _uuid.uuid4().hex, "channel_doc": ch_id,
                   "prize": parts[0][:200],
                   "days": max(1, min(30, int(parts[1]))),
                   "participants": [], "status": "open",
                   "at": _now()}
            B.store.put("giveaways", doc["id"], doc)
            rows = [[_btn("شارك في الهدية",
                          f"jb:giveaway_join:{doc['id']}")]]
            await _send(B, context.bot, ch.get("chat_id"),
                        f"هدية لجمهور {ch.get('title')}\n"
                        f"الجائزة: {doc['prize']}\n"
                        f"المشاركة مفتوحة {doc['days']} أيام. "
                        "اضغط زر المشاركة.",
                        InlineKeyboardMarkup(rows))
            await show_audience(B, update, context, ch_id, notice=_t(
                B, lang,
                "نشرت الهدية. السحب من زر الهدية بعد انتهاء المدة "
                f"برقمها {doc['id'][:8]}.",
                "Giveaway published. Draw after the period."))
        else:
            await show_audience(B, update, context, ch_id)
    elif state == "jb_competitor":
        ch_id = context.user_data.pop("jb_channel", "")
        context.user_data.pop("state", None)
        ch = canonical_channel(B, ch_id)
        if ch and ch.get("added_by") == uid:
            if text.strip().lower() in ("إيقاف", "off"):
                ch["competitor_alert"] = False
                ch["competitor_username"] = None
            elif re.fullmatch(r"@?[A-Za-z0-9_]{4,}", text.strip()):
                ch["competitor_alert"] = True
                ch["competitor_username"] = text.strip().lstrip("@")
            B.store.put("channels", ch["id"], ch)
        await show_audience(B, update, context, ch_id)
    elif state == "jb_support_text":
        kind = "report"  # only abuse reports stay tickets
        context.user_data.pop("jb_support_kind", None)
        context.user_data.pop("state", None)
        if text:
            await support_preview(B, update, context, kind, text[:2000])
        else:
            await show_support(B, update, context)
    elif state == "jb_ticket_reply":
        ticket_id = context.user_data.pop("jb_ticket", "")
        context.user_data.pop("state", None)
        ticket = B.store.get("support_tickets", ticket_id)
        if ticket and text and B.user_role(uid) == "owner":
            await _send(B, context.bot, ticket.get("user_id"),
                        f"رد الدعم على تذكرتك {ticket_id}:\n\n{text}")
            ticket["status"] = "answered"
            ticket["reply"] = text[:2000]
            B.store.put("support_tickets", ticket_id, ticket)
        await show_owner_tickets(B, update, context)
    elif state == "jb_announce_text":
        kind = context.user_data.pop("jb_announce_kind", "update")
        context.user_data.pop("state", None)
        if text:
            await owner_announce_preview(B, update, context, kind,
                                         text[:3000])
        else:
            await B.show_owner_dashboard(update, context)
    elif state == "jb_link_check":
        context.user_data.pop("state", None)
        urls = extract_urls(text)
        verdict = link_verdict(urls[0], lang) if urls else _t(
            B, lang, "ما لقيت رابطًا في رسالتك.",
            "No link found in your message.")
        await show_security(B, update, context, notice=verdict)
    elif state == "jb_multi_announce":
        context.user_data.pop("state", None)
        await multi_preview(B, update, context, "announce",
                            text=text[:3500])
    elif state == "jb_multi_ban":
        context.user_data.pop("state", None)
        target_id, username = parse_ban_target(text)
        if not target_id:
            await show_multi(B, update, context, notice=_t(
                B, lang, "الحظر بالإدارة الرئيسية يحتاج رقم حساب.",
                "Main-management ban needs a numeric ID."))
            return
        await multi_preview(B, update, context, "ban",
                            target_id=target_id, username=username)
    elif await on_state_extra(B, update, context, state, text):
        return
    else:
        context.user_data.pop("state", None)
        await show_hub(B, update, context)


# ---------------------------------------------------------------- words
async def word_request(B, update, context, text):
    """Clear Jabal-pack phrases handled without Gemini/credit."""
    uid = update.effective_user.id
    lang = _lang(B, uid)
    raw = (text or "").strip()
    low = raw.lower()
    if not raw:
        return False
    # Bot display name by words, before any looser phrase match
    # can steal it («غير اسمك في مجموعتي إلى…»).
    if await bot_name_word_request(B, update, context, raw):
        return True
    def has(*words):
        return any(w in low for w in words)
    # Link check with a pasted link.
    urls = extract_urls(raw)
    if urls and has("افحص", "فحص الرابط", "ذا الرابط آمن",
                    "check this link", "is this link"):
        await show_security(B, update, context,
                            notice=link_verdict(urls[0], lang))
        return True
    if has("تحذير أمني", "تحذيرات أمنية", "احتيال", "روابط مشبوهة",
           "security warning", "scam links"):
        await show_security(B, update, context)
        return True
    if has("فهرس الشرح", "فهرس المزايا", "feature index"):
        await show_index(B, update, context)
        return True
    if has("رتب الطاقم", "رتب القناة", "صلاحيات الطاقم",
           "staff ranks", "channel ranks"):
        await show_ranks(B, update, context)
        return True
    if has("قوانين قناتي", "انشر القوانين", "قوانين القناة",
           "channel rules", "publish rules"):
        await show_rules(B, update, context)
        return True
    if has("مجموعة التحكم", "control group"):
        await show_control(B, update, context)
        return True
    if has("القائمة السوداء", "blacklist"):
        await show_blacklist(B, update, context)
        return True
    if has("حماية النقاش", "روابط ممنوعة", "روابط مسموحة",
           "discussion protection", "blocked links",
           "allowed links"):
        await show_protect(B, update, context)
        return True
    if has("سجل الطاقم", "سجل إجراءات", "staff log",
           "staff action log"):
        await show_staff_log(B, update, context)
        return True
    if has("إدارة رئيسية", "ادارة رئيسية", "main management"):
        await show_multi(B, update, context)
        return True
    if has("عندي مشكلة", "أبغى أبلغ", "ابغى ابلغ", "بلاغ للمالك",
           "support ticket", "report to owner"):
        await show_support(B, update, context)
        return True
    # Allow/block a specific link or forward source.
    list_match = re.search(
        r"(اسمح|امنع|احظر)\s+(?:ب)?(رابط|إعادة توجيه|اعادة توجيه|"
        r"توجيه)\s+(?:من\s+)?(\S+)", raw)
    if list_match:
        verb, kind, entry = list_match.groups()
        field = ("link_allow" if verb == "اسمح" else "link_block") \
            if kind == "رابط" else (
                "forward_allow" if verb == "اسمح"
                else "forward_block")
        ch = await _channel_picker(B, update, context, "protect")
        if ch is None:
            context.user_data["jb_pending_list"] = (field, entry)
            return True
        await _apply_list_entry(B, update, context, ch, field, entry)
        return True
    en_match = re.search(
        r"(allow|block)\s+(link|forward(?:s)?(?:\s+from)?)\s+(\S+)",
        low)
    if en_match:
        verb, kind, entry = en_match.groups()
        field = ("link_allow" if verb == "allow" else "link_block") \
            if kind == "link" else (
                "forward_allow" if verb == "allow"
                else "forward_block")
        ch = await _channel_picker(B, update, context, "protect")
        if ch is None:
            context.user_data["jb_pending_list"] = (field, entry)
            return True
        await _apply_list_entry(B, update, context, ch, field, entry)
        return True
    ban_match = re.search(
        r"(?:احظر|حظر)\s+(@[A-Za-z0-9_]+|\d+)\s+من كل قنواتي", raw) \
        or re.search(r"ban\s+(@[A-Za-z0-9_]+|\d+)\s+from all my "
                     r"channels", low)
    if ban_match:
        target_id, username = parse_ban_target(ban_match.group(1))
        await ban_preview(B, update, context, target_id, username)
        return True
    if await word_request_extra(B, update, context, raw):
        return True
    if B.user_role(uid) == "owner" and has(
            "أعلن تحديث", "اعلن تحديث", "announce update"):
        body = re.sub(r"^.*?(أعلن تحديث|اعلن تحديث|"
                      r"announce update)[:：]?\s*", "", raw,
                      flags=re.I)
        if body:
            await owner_announce_preview(B, update, context,
                                         "update", body[:3000])
        else:
            context.user_data.update(
                {"state": "jb_announce_text",
                 "jb_announce_kind": "update"})
            await B.render(update, context,
                           "اكتب إعلان التحديث.",
                           reply_markup=InlineKeyboardMarkup(
                               [_back(B, "ar", "owner_dash")]))
        return True
    return False


async def _apply_list_entry(B, update, context, ch, field, entry):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    if not channel_can(B, ch, uid, "moderate"):
        await show_hub(B, update, context, notice=_t(
            B, lang, "تحتاج رتبة حارس نقاش وفوق.",
            "Discussion guardian rank or above is needed."))
        return
    ok, ch = await verify_actor_fresh(B, context.bot, ch, uid)
    if not ok:
        await show_hub(B, update, context)
        return
    value = _norm_entry(entry) if field.startswith("link") \
        else entry.strip()
    entries = list(_entries(ch.get(field)))
    if value and value not in entries:
        entries.append(value[:200])
        ch[field] = entries[-100:]
        B.store.put("channels", ch["id"], ch)
        await log_staff_notify(
            B, context.bot, ch, uid, "حماية النقاش",
            f"إضافة {value} إلى {LIST_FIELDS[field][0]}")
    await show_list(B, update, context, ch["id"], field, notice=_t(
        B, lang, f"أضفت {value} إلى {LIST_FIELDS[field][0]}.",
        f"Added {value} to {LIST_FIELDS[field][1]}."))


# --------------------------------------------------------- group side
async def process_pending_welcomes(B, bot):
    """Send due scheduled welcomes; drop each after one attempt."""
    now = datetime.now(timezone.utc)
    for doc in B.store.list("pending_welcomes"):
        if not isinstance(doc, dict):
            continue
        due = core.parse_iso(doc.get("due_at"))
        if due is None or due > now:
            continue
        B.store.delete("pending_welcomes", doc.get("id"))
        ch = canonical_channel(B, doc.get("channel_doc")) or {}
        await _send(B, bot, doc.get("chat_id"),
                    signed_text(ch, str(doc.get("text") or ""))
                    if ch else str(doc.get("text") or ""))


async def on_group_message(B, update, context):
    """Discussion moderation, welcome, report, control commands.

    Returns True when handled. Discussion comments are still
    counted by bot.record_discussion_comment in the caller."""
    msg = update.message or getattr(update, "edited_message", None)
    if msg is None:
        return False
    chat_id = msg.chat.id
    uid = update.effective_user.id if update.effective_user else None
    text = (getattr(msg, "text", None) or "").strip()
    # Learn the discussion group of a channel from its auto-forward.
    if getattr(msg, "is_automatic_forward", False):
        origin = getattr(msg, "forward_origin", None)
        origin_chat = getattr(origin, "chat", None) \
            or getattr(msg, "sender_chat", None)
        if origin_chat is not None:
            for ch in canonical_channels(B):
                if ch.get("chat_id") == origin_chat.id and \
                        ch.get("discussion_group_id") != chat_id:
                    ch["discussion_group_id"] = chat_id
                    B.store.put("channels", ch["id"], ch)
        return False
    ch = _channel_by_discussion(B, chat_id)
    # Control group commands (owner of the linked group only).
    control_owner = None
    for user in B.store.list("users"):
        if user.get("control_group_id") == chat_id:
            control_owner = user.get("user_id")
            break
    if control_owner is not None and uid == control_owner and text \
            and not B.is_banned(uid):
        low = text.lower()
        if low in ("إحصائيات", "احصائيات", "stats", "/stats"):
            mine = own_channels(B, uid)
            lines = ["إحصائيات قنواتك:"]
            for c in mine:
                pending = sum(
                    1 for p in B.store.list("posts")
                    if p.get("channel_doc") == c["id"]
                    and p.get("status") == "pending")
                lines.append(
                    f"- {c.get('title')}: مجدول {pending} | "
                    f"{'موقوفة' if c.get('paused') else 'شغالة'}")
            await _send(B, context.bot, chat_id, "\n".join(lines))
            return True
        if low in ("المجدولة", "scheduled", "/scheduled"):
            pending = [p for p in B.store.list("posts")
                       if p.get("created_by") == uid
                       and p.get("status") == "pending"]
            pending.sort(key=lambda p: p.get("scheduled_at") or "")
            lines = [f"المجدولة: {len(pending)}"]
            for p in pending[:10]:
                lines.append(
                    f"- {p.get('channel_title')} | "
                    f"{str(p.get('scheduled_at') or '')[:16]}")
            await _send(B, context.bot, chat_id, "\n".join(lines))
            return True
        if low in ("أوقف النشر تأكيد", "اوقف النشر تاكيد",
                   "pause publishing confirm"):
            for c in own_channels(B, uid):
                c["paused"] = True
                B.store.put("channels", c["id"], c)
                await log_staff_notify(B, context.bot, c, uid,
                                       "إدارة رئيسية",
                                       "إيقاف نشر من مجموعة التحكم")
            await _send(B, context.bot, chat_id,
                        "أوقفت النشر في كل قنواتك.")
            return True
        rank_match = re.match(
            r"(رقّي|رقي|نزّل|نزل|قيّد|قيد)\s+([0-9]{1,19})\s*(.*)",
            text)
        if rank_match:
            # Applies to EVERY channel of the owner where the
            # target is staff, not just the first one found.
            # Promotion ladder: manager stays manager (highest
            # staff rank, never demoted by a promote), supervisor
            # -> manager, editor -> supervisor only after live
            # verification as a real Telegram admin of that
            # channel, then vip -> editor, viewer -> vip.
            verb, target, rest = rank_match.groups()
            target = int(target)
            changed, already, skipped = [], [], []
            for c in own_channels(B, uid):
                title = c.get("title") or c["id"]
                # Rank changes only on channels where the owner
                # is still a real admin right now.
                fresh, c = await verify_actor_fresh(
                    B, context.bot, c, uid, force=True)
                if not fresh:
                    skipped.append(
                        f"{title}: إشرافيتك فيها غير مؤكدة "
                        "حاليًا، ما غيرت رتبة فيها")
                    continue
                touched = False
                staff = staff_of(c)
                for entry in staff:
                    if core.safe_int(entry.get("user_id")) \
                            != target:
                        continue
                    if verb.startswith(("قي", "قيد")):
                        found = re.search(r"[0-9]{1,6}", rest)
                        hours = max(1, min(
                            int(found.group()) if found else 24,
                            24 * 30))
                        entry["restricted_until"] = core.iso(
                            datetime.now(timezone.utc)
                            + timedelta(hours=hours))
                        changed.append(
                            f"{title}: قيّدت {target} "
                            f"{hours} ساعة")
                        touched = True
                        continue
                    current = entry.get("rank")
                    if current not in RANKS:
                        skipped.append(
                            f"{title}: رتبة مخزنة غير صالحة")
                        continue
                    idx = RANKS.index(current)
                    if verb.startswith("رق"):
                        if current == "manager":
                            already.append(
                                f"{title}: {target} نائب نشر "
                                "وهي أعلى رتبة طاقم، تبقى كما هي")
                            continue
                        new_rank = RANKS[idx - 1]
                        if current == "editor":
                            # Crossing into supervising staff
                            # needs real Telegram adminship in
                            # THIS channel, verified live.
                            ok, reason = await verify_member(
                                context.bot, c["chat_id"], target,
                                chat_type=c.get("chat_type"))
                            if not ok:
                                skipped.append(
                                    f"{title}: ما رقّيته لحارس "
                                    f"نقاش: {reason}")
                                continue
                            entry["access_ok"] = True
                    else:
                        if current == RANKS[-1]:
                            already.append(
                                f"{title}: {target} "
                                f"{rank_label(current)} وهي أدنى "
                                "رتبة، تبقى كما هي")
                            continue
                        new_rank = RANKS[idx + 1]
                    entry["rank"] = new_rank
                    changed.append(
                        f"{title}: صارت رتبة {target}: "
                        f"{rank_label(new_rank)}")
                    touched = True
                if touched:
                    c["staff"] = staff
                    B.store.put("channels", c["id"], c)
                    await log_staff_notify(
                        B, context.bot, c, uid, "تغيير رتبة",
                        "؛ ".join(
                            line for line in changed
                            if line.startswith(title + ":")))
            lines = changed + already + skipped
            await _send(
                B, context.bot, chat_id,
                "\n".join(lines) if lines
                else "ما لقيته في طاقم قنواتك.")
            return True
        if low in ("استأنف النشر", "resume publishing"):
            for c in own_channels(B, uid):
                # Ordinary pause only: never undo an emergency
                # stop or unconfirmed adminship from here.
                if not publish_block_reason(
                        B, {**c, "paused": False}):
                    c["paused"] = False
                    B.store.put("channels", c["id"], c)
            await _send(B, context.bot, chat_id,
                        "استأنفت النشر في قنواتك المؤكدة الإشرافية "
                        "غير الموقوفة طارئًا.")
            return True
    if ch is None:
        return False
    # Enforcement follows the channel owner's CURRENT plan: a
    # downgrade to free keeps only lock-links, banned words,
    # welcome and reports running.  Advanced settings stay stored
    # untouched and resume on renewal (Khaled 2027-01-01).
    _owner = ch.get("added_by")
    _rank = plan_rank(B, core.safe_int(_owner)) \
        if core.safe_int(_owner) else 0
    _protected = [c for c in own_channels(B, _owner)
                  if c.get("protection_on")]
    _first = not _protected or _protected[0].get("id") == ch.get("id")
    ch = plan_freeze.effective_protection(ch, _rank, _first)
    # Staff moderation commands by reply (/حظر، احظر ذا، /قفل…).
    # Runs before auto-moderation so a staff command is never
    # itself deleted as a violation; rank checks live inside.
    if text and await group_commands.handle(B, update, context, ch):
        return True
    # Event keyword: publish the configured text in the group.
    trigger = ch.get("event_trigger")
    if text and isinstance(trigger, dict) \
            and trigger.get("keyword") and trigger.get("text") \
            and str(trigger["keyword"]).lower() in text.lower() \
            and not getattr(update.effective_user, "is_bot", False):
        limiter = getattr(B, "RATE_LIMITER", None)
        if limiter is None or limiter.allow(
                f"event:{chat_id}:{ch['id']}", 1,
                window_seconds=60):
            await _send(B, context.bot, chat_id,
                        signed_text(ch, str(trigger["text"])[:3500]))
            log_protection(B, ch, uid, "event_trigger",
                           str(trigger["keyword"])[:80])
        return True
    # Welcome new discussion members.
    new_members = getattr(msg, "new_chat_members", None) or []
    if new_members and (ch.get("profile_watch")
                        or ch.get("new_account_watch")):
        for member in new_members:
            if getattr(member, "is_bot", False):
                continue
            signals = []
            name = " ".join(filter(None, [
                getattr(member, "first_name", ""),
                getattr(member, "last_name", "")]))
            if extract_urls(name) or "@" in name:
                signals.append("اسمه فيه رابط أو يوزر")
            for word in _entries(ch.get("banned_words")):
                if isinstance(word, str) and word \
                        and word.lower() in name.lower():
                    signals.append(f"اسمه فيه كلمة ممنوعة: {word}")
            if not getattr(member, "username", None):
                signals.append("بدون يوزر")
            bio = ""
            try:
                chat_info = await context.bot.get_chat(member.id)
                bio = getattr(chat_info, "bio", "") or ""
            except Exception:
                bio = ""
            if bio and (extract_urls(bio) or "@" in bio):
                signals.append("بايوه فيه رابط أو يوزر")
            for word in _entries(ch.get("banned_words")):
                if isinstance(word, str) and word \
                        and word.lower() in bio.lower():
                    signals.append(f"بايوه فيه كلمة ممنوعة: {word}")
            if ch.get("new_account_watch"):
                try:
                    photos = await context.bot.get_user_profile_photos(
                        member.id, limit=1)
                    if not getattr(photos, "total_count", 0):
                        signals.append("بدون صورة بروفايل")
                except Exception:
                    pass
            # Bot API gives no account age or join history; these
            # are signals for staff, never an automatic ban.
            if signals:
                note = (f"تنبيه عضو جديد في نقاش {ch.get('title')}: "
                        f"{name} ({member.id})\n"
                        + "، ".join(signals)
                        + "\nتلجرام ما يعطي البوت عمر الحساب، فذي "
                          "إشارات للمراجعة مو حكم.")
                sent = await notify_control(
                    B, context.bot, ch.get("added_by"), note)
                if not sent:
                    await _send(B, context.bot,
                                ch.get("added_by"), note)
    if new_members and ch.get("mass_join_alert"):
        now_ts = datetime.now(timezone.utc).timestamp()
        bucket = _JOIN_BURST.setdefault(ch["id"], [])
        bucket[:] = [t for t in bucket if now_ts - t < 3600]
        before = len(bucket)
        bucket.extend([now_ts] * len(new_members))
        if before < 10 <= len(bucket):
            rows = [[_btn("تفعيل وضع الهجوم",
                          f"jb:raid_on:{ch['id']}")]]
            note = (f"تنبيه انضمام جماعي مفاجئ في نقاش "
                    f"{ch.get('title')}: {len(bucket)} عضوًا في "
                    "الساعة الأخيرة. أقترح تفعيل وضع الهجوم "
                    "مؤقتًا؛ القرار لك.")
            sent = await notify_control(
                B, context.bot, ch.get("added_by"), note,
                InlineKeyboardMarkup(rows))
            if not sent:
                await _send(B, context.bot, ch.get("added_by"),
                            note, InlineKeyboardMarkup(rows))
            log_protection(B, ch, None, "mass_join_alert",
                           str(len(bucket)))
    if new_members and (ch.get("verify_on_join")
                        or ch.get("fake_watch")):
        for member in new_members:
            if getattr(member, "is_bot", False):
                continue
            if ch.get("fake_watch"):
                has_photo = True
                try:
                    photos = await context.bot.get_user_profile_photos(
                        member.id, limit=1)
                    has_photo = bool(getattr(photos, "total_count", 0))
                except Exception:
                    pass
                signals = fake_account_signals(member, has_photo=has_photo)
                if len(signals) >= 2:
                    note = (f"تنبيه حساب مشتبه في نقاش "
                            f"{ch.get('title')}: {member.id}\n"
                            + "، ".join(signals)
                            + "\nإشارات للمراجعة لا حكم؛ تلجرام ما "
                              "يعطي عمر الحساب.")
                    sent = await notify_control(
                        B, context.bot, ch.get("added_by"), note)
                    if not sent:
                        await _send(B, context.bot,
                                    ch.get("added_by"), note)
                    log_protection(B, ch, member.id,
                                   "fake_account_alert",
                                   "، ".join(signals))
            if ch.get("verify_on_join"):
                try:
                    await context.bot.restrict_chat_member(
                        chat_id, member.id,
                        permissions=ChatPermissions(
                            can_send_messages=False))
                    _mid = f"{ch['id']}_{member.id}"
                    _doc = B.store.get("protection_members", _mid) or {
                        "id": _mid, "channel_doc": ch["id"],
                        "user_id": member.id, "messages": 0}
                    _doc["verify_pending_until"] = core.iso(
                        datetime.now(timezone.utc)
                        + timedelta(hours=24))
                    B.store.put("protection_members", _mid, _doc)
                except TelegramError:
                    pass
                rows = [[_btn("أنا لست روبوتًا، تحقق",
                              f"jb:verify_join:{ch['id']}:{member.id}")]]
                await _send(
                    B, context.bot, chat_id,
                    signed_text(
                        ch, f"أهلًا "
                        f"{getattr(member, 'first_name', '')}، "
                        "اضغط زر التحقق عشان تقدر تتكلم في "
                        "المجموعة."),
                    InlineKeyboardMarkup(rows))
    if new_members and ch.get("welcome_enabled"):
        names = [getattr(m, "first_name", "") or ""
                 for m in new_members
                 if not getattr(m, "is_bot", False)]
        delay = core.safe_int(ch.get("welcome_delay_hours"))
        if names and delay > 0:
            # Scheduled welcome: queue it; the scheduler sends it
            # when due (process_pending_welcomes).
            import uuid as _uuid
            doc_id = _uuid.uuid4().hex
            B.store.put("pending_welcomes", doc_id, {
                "id": doc_id, "channel_doc": ch["id"],
                "chat_id": chat_id,
                "text": welcome_text(
                    ch, "، ".join(names[:10]),
                    B.user_language(ch.get("added_by"))),
                "due_at": core.iso(
                    datetime.now(timezone.utc)
                    + timedelta(hours=min(delay, 24 * 30))),
                "at": _now()})
            return True
        limiter = getattr(B, "RATE_LIMITER", None)
        if names and (limiter is None or limiter.allow(
                f"welcome:{chat_id}", 5)):
            await _send(B, context.bot, chat_id, welcome_text(
                ch, "، ".join(names[:10]),
                B.user_language(ch.get("added_by"))))
        return True
    # Report by replying to the violating message.
    reply = getattr(msg, "reply_to_message", None)
    if reply is not None and text.lower() in (
            "بلاغ", "!بلاغ", "/report", "report"):
        limiter = getattr(B, "RATE_LIMITER", None)
        if limiter is not None and (
                not limiter.allow(f"report:{uid}", 10,
                                  window_seconds=3600)
                or not limiter.allow(
                    f"reportmsg:{chat_id}:{reply.message_id}", 1,
                    window_seconds=3600)):
            await _send(B, context.bot, chat_id,
                        "بلاغك وصل من قبل أو وصلت حد البلاغات.")
            return True
        author = getattr(reply, "from_user", None)
        excerpt = (getattr(reply, "text", None)
                   or getattr(reply, "caption", "") or "")[:300]
        rows = [[_btn("حذف الرسالة المبلغ عنها",
                      f"jb:rep_del:{chat_id}:{reply.message_id}")]]
        if author is not None and getattr(author, "id", None):
            rows.append([_btn(
                "حظر صاحب الرسالة",
                f"jb:rep_ban:{chat_id}:{author.id}")])
        note = (f"بلاغ نقاش في {ch.get('title')}\n"
                f"المبلّغ: {uid}\n"
                f"صاحب الرسالة: "
                f"{getattr(author, 'id', 'غير معروف')}\n"
                f"الرسالة: {excerpt}")
        markup = InlineKeyboardMarkup(rows)
        sent = await notify_control(B, context.bot,
                                    ch.get("added_by"), note, markup)
        if not sent:
            await _send(B, context.bot, ch.get("added_by"), note,
                        markup)
        await log_staff_notify(B, context.bot, ch, uid, "بلاغ نقاش",
                               f"بلاغ على رسالة {reply.message_id}")
        await _send(B, context.bot, chat_id,
                    signed_text(ch, "وصل بلاغك لطاقم القناة."))
        return True
    # Rate limit against flooding (per user, per group, minute).
    limit = core.safe_int(ch.get("rate_limit_per_minute")) \
        if core.safe_int(ch.get("_protection_rank"), 1) >= 1 else 0
    if not limit and core.safe_int(ch.get("_protection_rank"), 1) >= 1 \
            and any(ch.get(k) for k in (
            "lock_links", "moderation_links", "banned_words",
            "welcome_enabled", "auto_replies")):
        limit = 20  # reasonable default once protection is on
    if limit and uid and channel_rank(B, ch, uid) not in (
            "owner", "admin", "manager", "supervisor"):
        now_ts = datetime.now(timezone.utc).timestamp()
        if len(_RATE) > 10000:  # drop stale buckets, bound memory
            for key in [k for k, v in _RATE.items()
                        if not v or now_ts - v[-1] >= 60]:
                _RATE.pop(key, None)
        bucket = _RATE.setdefault((chat_id, uid), [])
        bucket[:] = [t for t in bucket if now_ts - t < 60]
        bucket.append(now_ts)
        if len(bucket) > limit:
            try:
                await context.bot.delete_message(chat_id,
                                                 msg.message_id)
            except TelegramError:
                pass
            return True
    # Distributed flood: one bucket for the whole group, so many
    # accounts each under the per-user limit cannot flood together.
    # Staff and trusted members are exempt and do not count.
    if uid and core.safe_int(ch.get("_protection_rank"), 1) >= 1 \
            and _group_flood_active(ch) \
            and channel_rank(B, ch, uid) not in (
                "owner", "admin", "manager", "supervisor") \
            and not is_trusted(ch, update.effective_user) \
            and not temp_exempt(ch, update.effective_user):
        now_ts = datetime.now(timezone.utc).timestamp()
        if len(_RATE) > 10000:  # drop stale buckets, bound memory
            for key in [k for k, v in _RATE.items()
                        if not v or now_ts - v[-1] >= 60]:
                _RATE.pop(key, None)
        bucket = _RATE.setdefault((chat_id, "group_flood"), [])
        bucket[:] = [t for t in bucket if now_ts - t < 60]
        bucket.append(now_ts)
        if len(bucket) > group_flood_limit(ch):
            try:
                await context.bot.delete_message(chat_id,
                                                 msg.message_id)
            except TelegramError:
                pass
            return True
    # Member age/message count for quarantine and raid mode.
    if uid:
        member_id = f"{ch['id']}_{uid}"
        member = B.store.get("protection_members", member_id) or {
            "id": member_id, "channel_doc": ch["id"], "user_id": uid,
            "first_seen": _now(), "messages": 0}
        ch["_member_first_seen"] = member.get("first_seen")
        try:
            ch["_member_messages"] = int(member.get("messages") or 0)
        except (TypeError, ValueError):
            ch["_member_messages"] = 0
        member["messages"] = ch["_member_messages"] + 1
        member["last_seen"] = _now()
        B.store.put("protection_members", member_id, member)
    # Admin impersonation: name/username copies staff/channel
    # (emoji suffix or a _support username does not hide it).
    if ch.get("impersonation_watch") and uid and update.effective_user:
        author = update.effective_user
        if channel_rank(B, ch, uid) not in (
                "owner", "admin", "manager", "supervisor"):
            hit = impersonation_hit(ch, author)
            if hit:
                name = _fold_name(" ".join(filter(None, [
                    getattr(author, "first_name", ""),
                    getattr(author, "last_name", "")])))
                alert_id = f"{ch['id']}_{uid}_{_today_key()}"
                if not B.store.get("impersonation_alerts", alert_id):
                    B.store.put("impersonation_alerts", alert_id,
                                {"id": alert_id, "at": _now()})
                    note = (f"تنبيه تقليد محتمل في نقاش "
                            f"{ch.get('title')}: العضو {uid} "
                            f"({'يوزره' if hit == 'username' else 'اسمه'}"
                            f" يشبه مشرفًا أو القناة: {name}"
                            + (f" @{author.username}"
                               if getattr(author, "username", None)
                               else "")
                            + "). راجع بنفسك قبل أي إجراء.")
                    sent = await notify_control(
                        B, context.bot, ch.get("added_by"), note)
                    if not sent:
                        await _send(B, context.bot,
                                    ch.get("added_by"), note)
                    log_protection(B, ch, uid,
                                   "impersonation_alert", name)
    # Long repeated message across the group (same long text again).
    if ch.get("long_repeat_lock") and len(text) > 500 and uid:
        import hashlib
        digest = hashlib.sha256(text.encode()).hexdigest()
        key = (chat_id, digest)
        now_ts = datetime.now(timezone.utc).timestamp()
        if len(_RECENT_LONG) > 5000:
            for k in [k for k, v in _RECENT_LONG.items()
                      if now_ts - v > 3600]:
                _RECENT_LONG.pop(k, None)
        if key in _RECENT_LONG and now_ts - _RECENT_LONG[key] < 3600:
            try:
                await context.bot.delete_message(chat_id,
                                                 msg.message_id)
            except TelegramError:
                pass
            log_protection(B, ch, uid, "delete", "long_repeat")
            return True
        _RECENT_LONG[key] = now_ts
    # Suspected ad photo: alert by default, never silent-delete
    # unless the owner opted into auto-delete (high confidence).
    if getattr(msg, "photo", None):
        if await scan_suspected_ad_photo(B, update, context, ch, msg):
            return True
    # New-member hourly message limit (5/hour in first 24h).
    if ch.get("new_hourly_limit") and uid \
            and member_is_new(ch) \
            and not is_trusted(ch, update.effective_user):
        now_ts = datetime.now(timezone.utc).timestamp()
        bucket = _RATE.setdefault((chat_id, uid, "hour"), [])
        bucket[:] = [t for t in bucket if now_ts - t < 3600]
        bucket.append(now_ts)
        hourly = _penalty_int(ch.get("new_hourly_value"), 5, 1, 100)
        if len(bucket) > hourly:
            try:
                await context.bot.delete_message(chat_id,
                                                 msg.message_id)
            except TelegramError:
                pass
            log_protection(B, ch, uid, "delete", "new_hourly_limit")
            return True
    # Reposting a previously deleted message (extra emoji,
    # punctuation or spacing does not change the fingerprint).
    if ch.get("repost_lock") and text and uid:
        if any(B.store.get("deleted_hashes",
                           f"{ch['id']}_{digest}")
               for digest in _repost_digests(text)):
            try:
                await context.bot.delete_message(chat_id,
                                                 msg.message_id)
            except TelegramError:
                pass
            log_protection(B, ch, uid, "delete", "repost_deleted")
            return True
    # Moderation: blacklist, blocked links/forwards, suspicious.
    delete, reason = moderation_verdict(B, ch, msg)
    if delete and reason == "suspicious_link" \
            and ch.get("suspicious_warn"):
        limiter = getattr(B, "RATE_LIMITER", None)
        if limiter is None or limiter.allow(
                f"suswarn:{chat_id}:{uid}", 1, window_seconds=600):
            await _send(B, context.bot, chat_id, signed_text(
                ch, "تحذير: الرابط في الرسالة السابقة مشبوه، "
                "لا تفتحه ولا تدخل بياناتك فيه."))
        log_protection(B, ch, uid, "warn_suspicious_link", reason)
        return True
    if delete:
        try:
            await context.bot.delete_message(chat_id, msg.message_id)
        except TelegramError:
            return False
        ch["moderated_count"] = core.safe_int(
            ch.get("moderated_count")) + 1
        _stored = B.store.get("channels", ch["id"]) or dict(ch)
        _stored["moderated_count"] = ch["moderated_count"]
        _bump_day_counter(_stored, "prot_deleted_today")
        B.store.put("channels", ch["id"], _stored)
        # Penalties configured by the group owner: each of
        # warn/restrict/ban on or off, with own thresholds and
        # restrict duration (legacy penalty_mode still honoured).
        if uid and reason != "blacklist":
            strike_id = f"{ch['id']}_{uid}"
            strike = B.store.get("protection_strikes", strike_id) \
                or {"id": strike_id, "count": 0}
            last = core.parse_iso(strike.get("at"))
            if last and last < datetime.now(timezone.utc) - timedelta(days=30):
                strike["count"] = 0  # strikes expire after 30 days
            strike["count"] = _penalty_int(
                strike.get("count"), 0, 0, 1000000) + 1
            strike["at"] = _now()
            B.store.put("protection_strikes", strike_id, strike)
            count = strike["count"]
            action = penalty_action(ch, count)
            if action in ("restrict", "ban"):
                _bump_day_counter(_stored, "prot_penalized_today")
                B.store.put("channels", ch["id"], _stored)
            if action == "warn":
                limiter = getattr(B, "RATE_LIMITER", None)
                if limiter is None or limiter.allow(
                        f"warn:{chat_id}:{uid}", 1,
                        window_seconds=600):
                    await _send(B, context.bot, chat_id,
                                signed_text(
                                    ch, "حذفت رسالتك لمخالفة "
                                    "حماية النقاش."))
            elif action == "restrict":
                hours = penalty_config(ch)["restrict_hours"]
                try:
                    await context.bot.restrict_chat_member(
                        chat_id, uid,
                        permissions=ChatPermissions(
                            can_send_messages=False),
                        until_date=datetime.now(timezone.utc)
                        + timedelta(hours=hours))
                    await _send(
                        B, context.bot, chat_id, signed_text(
                            ch, "قيّدتك "
                            + _duration_label("ar", hours)
                            + " لتكرار المخالفة."))
                except TelegramError:
                    pass
            elif action == "ban":
                try:
                    await context.bot.ban_chat_member(chat_id, uid)
                except TelegramError:
                    pass
        if text:
            digest = _repost_store_digest(text)
            B.store.put("deleted_hashes", f"{ch['id']}_{digest}",
                        {"id": f"{ch['id']}_{digest}",
                         "channel_doc": ch["id"], "at": _now()})
        log_protection(B, ch, uid, "delete", reason)
        if uid and reason != "blacklist" \
                and action in ("restrict", "ban"):
            log_protection(B, ch, uid, action, reason)
        await log_staff_notify(
            B, context.bot, ch, uid, "حماية النقاش",
            f"حذف تعليق ({reason}) من {uid}")
        return True
    # Keyword auto-replies only after protection passes, with a
    # per-group/per-keyword cooldown so a repeated word cannot
    # make the bot spam the group.
    if text:
        limiter = getattr(B, "RATE_LIMITER", None)
        for rule in _entries(ch.get("auto_replies")):
            if not isinstance(rule, dict):
                continue
            keyword = str(rule.get("keyword") or "").lower()
            if keyword and keyword in text.lower():
                if limiter is None or limiter.allow(
                        f"autoreply:{chat_id}:{keyword}", 1):
                    await _send(B, context.bot, chat_id,
                                signed_text(
                                    ch, rule.get("reply") or ""))
                break
    return False


async def cmd_control(B, update, context):
    """Send /control inside a private group to link it."""
    msg = update.message
    uid = update.effective_user.id
    chat_type = getattr(getattr(msg, "chat", None), "type", "")
    if chat_type not in ("group", "supergroup"):
        await show_control(B, update, context)
        return
    if B.is_banned(uid):
        return
    ok, _reason = await verify_member(context.bot, msg.chat.id, uid)
    # verify_member requires posting permission semantics for
    # channels; in a group administrator/creator is enough, which
    # verify_member already accepts (can_post may be None).
    if not ok:
        await _send(B, context.bot, msg.chat.id,
                    "ربط مجموعة التحكم يحتاج تكون مشرفًا فيها.")
        return
    link_control_group(B, uid, msg.chat.id)
    await _send(B, context.bot, msg.chat.id,
                "ربطت هذي المجموعة كمجموعة تحكم لك. بتصلها "
                "تنبيهات البوت وسجل الطاقم وبلاغات النقاش. "
                "أوامر التحكم: إحصائيات، المجدولة، أوقف النشر "
                "تأكيد، استأنف النشر.")


async def cmd_report(B, update, context):
    """Reply /report to a violating discussion message."""
    await on_group_message(B, update, context)


# ------------------------------------------- protection plan gates
# Khaled approved 2027-01-01: Free = lock links + banned words in
# one group, welcome, rules, reports. Basic = all protection for
# one group, ad detection with graduated penalties, staff log,
# global ban. Pro = several groups, per-group settings, main
# management. Teams = everything with bigger limits.
PLAN_RANK = {"free": 0, "basic": 1, "pro": 2, "teams": 3, "agency": 4}
FREE_PROTECTION = ("lock_links", "moderation_links", "banned_words",
                   "welcome_enabled", "rules", "reports")
PROTECTION_GROUPS = {"free": 1, "basic": 1, "pro": 10, "teams": 25,
                     "agency": 60}
PRO_ONLY = ("profile_watch", "new_account_watch", "shared_ban_log",
            "staff_board", "temp_permissions", "protection_backup",
            "weekly_meeting", "best_repost", "engagement_alert",
            "multi")


def plan_rank(B, uid):
    if B.user_role(uid) in ("owner", "admin"):
        return 4
    return PLAN_RANK.get(B.user_plan(uid), 0)


def protection_gate(B, uid, feature, ch=None):
    """(allowed, message) for a protection feature."""
    rank = plan_rank(B, uid)
    if feature in PRO_ONLY and rank < 2:
        return False, ("هذي الميزة في الاحترافية وفوق. خطتك "
                       "الحالية ما تشملها.")
    if rank == 0 and feature not in FREE_PROTECTION:
        return False, ("المجانية تشمل قفل الروابط والكلمات "
                       "الممنوعة في مجموعة وحدة والترحيب والقوانين "
                       "والبلاغات. باقي الحماية من الأساسية وفوق.")
    if ch is not None:
        limit = PROTECTION_GROUPS[
            "agency" if rank >= 4 else
            ("teams" if rank == 3 else
             ("pro" if rank == 2 else
              "basic" if rank == 1 else "free"))]
        protected = [c for c in own_channels(B, uid)
                     if c.get("protection_on")]
        if ch.get("id") not in [c["id"] for c in protected] \
                and len(protected) >= limit:
            return False, (f"خطتك تحمي {limit} مجموعة. حماية عدة "
                           "مجموعات في الاحترافية وفوق.")
    return True, ""


async def show_protection_home(B, update, context, notice=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    rows = [
        [_btn(_t(B, lang, "حماية مجموعة النقاش",
                 "Discussion protection"), "jb:protect_pick"),
         _btn(_t(B, lang, "قوانين القناة", "Channel rules"),
              "jb:rules_pick")],
        [_btn(_t(B, lang, "القائمة السوداء المشتركة",
                 "Shared blacklist"), "jb:blacklist"),
         _btn(_t(B, lang, "سجل الطاقم", "Staff log"),
              "jb:stafflog_pick")],
        [_btn(_t(B, lang, "لوحة القناة", "Channel dashboard"),
              "jb:dashboard_pick"),
         _btn(_t(B, lang, "مسودات الطاقم", "Staff drafts"),
              "jb:drafts")],
        [_btn(_t(B, lang, "لوحة الطاقم", "Staff board"),
              "jb:staff_board"),
         _btn(_t(B, lang, "مهام الطاقم", "Staff tasks"),
              "jb:tasks")],
        [_btn(_t(B, lang, "الجدول الموحد", "Unified schedule"),
              "jb:unified"),
         _btn(_t(B, lang, "إدارة رئيسية", "Main management"),
              "jb:multi")],
        [_btn(_t(B, lang, "نسخة إعدادات الحماية",
                 "Protection settings backup"), "jb:prot_backup"),
         _btn(_t(B, lang, "تحذيرات أمنية", "Security warnings"),
              "jb:security")],
        _back(B, lang, "home"),
    ]
    body = _t(
        B, lang,
        "قسم الحماية: نشر وحماية معًا. كل حماية اختيارية ومطفأة "
        "حتى تفعّلها بنفسك، والبوت لازم يكون مشرفًا في مجموعة "
        "النقاش بصلاحيات الحذف والتقييد والحظر عشان يقدر يتصرف، "
        "وما يتصرف إلا على رسائل توصله.\n\n"
        "المجانية: قفل الروابط والكلمات الممنوعة في مجموعة وحدة، "
        "ترحيب، قوانين، بلاغات.\n"
        "الأساسية: كل الحماية لمجموعة وحدة، كشف إعلانات بعقوبات "
        "متدرجة، سجل إجراءات، حظر عام.\n"
        "الاحترافية: حماية عدة مجموعات وإعدادات لكل مجموعة "
        "وإدارة رئيسية.\n"
        "الفرق: كل شيء بحدود أكبر.",
        "Protection section: publishing and protection together. "
        "Every protection is optional and off until you enable "
        "it; the bot must be an admin in the discussion group "
        "with delete/restrict/ban permissions, and it only acts "
        "on messages Telegram delivers to it.\n\n"
        "Free: lock links and banned words in one group, welcome, "
        "rules, reports.\n"
        "Basic: all protection for one group, ad detection with "
        "graduated penalties, action log, global ban.\n"
        "Professional: several groups, per-group settings, main "
        "management.\nTeams: everything with bigger limits.")
    await B.render(update, context,
                   (notice + "\n\n" if notice else "") + body,
                   reply_markup=InlineKeyboardMarkup(rows))



# ------------------------------------------------- penalty controls
# Khaled 2027-01-01: «خلي التحذير والتقييد والحظر بيد المستخدم
# صاحب المجموعة» -- the group/channel owner controls each penalty
# separately: on/off, violations before restrict/ban, restrict
# duration. Legacy penalty_mode (warn/restrict/ban as a maximum)
# still reads correctly and is kept in sync as the maximum.
PENALTY_THRESHOLDS = (1, 2, 3, 4, 5, 7, 10)
PENALTY_DURATIONS = (1, 24, 168)  # hours: hour / day / week


def _penalty_int(value, default, lo, hi):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, number))


def penalty_config(ch):
    """Sanitised penalty settings; malformed values fall back."""
    ch = ch or {}
    mode = ch.get("penalty_mode")
    if mode not in ("warn", "restrict", "ban"):
        mode = "warn"
    legacy = {"warn": (True, False, False),
              "restrict": (True, True, False),
              "ban": (True, True, True)}[mode]
    def flag(key, fallback):
        value = ch.get(key)
        return value if isinstance(value, bool) else fallback
    hours = _penalty_int(ch.get("penalty_restrict_hours"), 1, 1, 168)
    if hours not in PENALTY_DURATIONS:
        hours = min(PENALTY_DURATIONS, key=lambda h: abs(h - hours))
    return {
        "warn": flag("penalty_warn", legacy[0]),
        "restrict": flag("penalty_restrict", legacy[1]),
        "ban": flag("penalty_ban", legacy[2]),
        "restrict_after": _penalty_int(
            ch.get("penalty_restrict_after"), 2, 1, 20),
        "ban_after": _penalty_int(ch.get("penalty_ban_after"), 3, 1, 20),
        "restrict_hours": hours,
    }


def penalty_action(ch, count):
    """'ban' / 'restrict' / 'warn' / None for this strike count."""
    cfg = penalty_config(ch)
    count = _penalty_int(count, 0, 0, 1000000)
    if cfg["ban"] and count >= cfg["ban_after"]:
        return "ban"
    if cfg["restrict"] and count >= cfg["restrict_after"]:
        return "restrict"
    if cfg["warn"]:
        return "warn"
    return None


def _store_penalty_config(ch, cfg):
    ch["penalty_warn"] = bool(cfg["warn"])
    ch["penalty_restrict"] = bool(cfg["restrict"])
    ch["penalty_ban"] = bool(cfg["ban"])
    ch["penalty_restrict_after"] = _penalty_int(
        cfg["restrict_after"], 2, 1, 20)
    ch["penalty_ban_after"] = _penalty_int(cfg["ban_after"], 3, 1, 20)
    hours = _penalty_int(cfg["restrict_hours"], 1, 1, 168)
    ch["penalty_restrict_hours"] = hours if hours in PENALTY_DURATIONS \
        else 1
    ch["penalty_mode"] = ("ban" if cfg["ban"] else
                          "restrict" if cfg["restrict"] else "warn")


def _penalty_owner_ok(B, ch, uid):
    """Only the group/channel owner (or the bot owner) sets penalties."""
    if not ch:
        return False
    if B.user_role(uid) == "owner":
        return True
    owner = core.safe_int(ch.get("added_by"))
    return bool(owner) and owner == core.safe_int(uid)


def _duration_label(lang, hours):
    return {1: ("ساعة", "1 hour"), 24: ("يوم", "1 day"),
            168: ("أسبوع", "1 week")}.get(
                hours, (f"{hours} ساعة", f"{hours} hours"))[
                    1 if lang == "en" else 0]


async def show_penalty(B, update, context, ch_id, notice=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    ch = canonical_channel(B, ch_id)
    if not _penalty_owner_ok(B, ch, uid):
        await show_hub(B, update, context, notice=_t(
            B, lang,
            "إعدادات العقوبة بيد صاحب المجموعة وحده.",
            "Penalty settings belong to the group owner only."))
        return
    cfg = penalty_config(ch)
    def state(on):
        return _t(B, lang, "مفعّل", "On") if on else _t(
            B, lang, "معطّل", "Off")
    rows = [
        [_btn(_t(B, lang, "التحذير: ", "Warning: ") + state(cfg["warn"]),
              f"jb:penalty_toggle:{ch['id']}:warn"),
         _btn(_t(B, lang, "التقييد: ", "Restrict: ")
              + state(cfg["restrict"]),
              f"jb:penalty_toggle:{ch['id']}:restrict")],
        [_btn(_t(B, lang, "الحظر: ", "Ban: ") + state(cfg["ban"]),
              f"jb:penalty_toggle:{ch['id']}:ban"),
         _btn(_t(B, lang, "مدة التقييد: ", "Restrict duration: ")
              + _duration_label(lang, cfg["restrict_hours"]),
              f"jb:penalty_cycle:{ch['id']}:duration")],
        [_btn(_t(B, lang, "التقييد بعد مخالفات: ",
                 "Restrict after violations: ")
              + str(cfg["restrict_after"]),
              f"jb:penalty_cycle:{ch['id']}:restrict_after"),
         _btn(_t(B, lang, "الحظر بعد مخالفات: ",
                 "Ban after violations: ") + str(cfg["ban_after"]),
              f"jb:penalty_cycle:{ch['id']}:ban_after")],
        _back(B, lang, f"jb:protect:{ch['id']}"),
    ]
    body = _t(
        B, lang,
        "عقوبات مخالفات الحماية بيدك أنت صاحب المجموعة: فعّل أو "
        "عطّل كل عقوبة وحدها، وحدّد عدد المخالفات قبل التقييد "
        "وقبل الحظر ومدة التقييد. اضغط زر العدد أو المدة لتبديله.\n\n"
        "الرسالة المخالفة تُحذف دائمًا. التقييد والحظر يحتاجان "
        "صلاحيات البوت في المجموعة، والمخالفات تُنسى بعد 30 يومًا "
        "بلا مخالفة جديدة.",
        "Protection penalties are yours as group owner: switch "
        "each penalty on or off, set how many violations come "
        "before restrict and before ban, and the restrict "
        "duration. Tap a number or duration button to change it.\n\n"
        "The violating message is always deleted. Restrict and ban "
        "need bot permissions in the group, and violations are "
        "forgotten after 30 days with no new violation.")
    await B.render(update, context,
                   (notice + "\n\n" if notice else "") + body,
                   reply_markup=InlineKeyboardMarkup(rows))


async def _apply_penalty_change(B, update, context, ch, cfg):
    """Gate + store a penalty config; False when plan-gated."""
    uid = update.effective_user.id
    if cfg["restrict"] or cfg["ban"]:
        ok, gate_msg = protection_gate(
            B, ch.get("added_by"), "ad_detection", ch)
        if not ok:
            await show_penalty(B, update, context, ch["id"],
                               notice=gate_msg)
            return False
    _store_penalty_config(ch, cfg)
    ch["protection_on"] = True
    B.store.put("channels", ch["id"], ch)
    await show_penalty(B, update, context, ch["id"])
    return True


def _image_decision_id(ch_id, chat_id, message_id):
    return f"{ch_id}_{chat_id}_{message_id}"


async def handle_image_decision(B, update, context, head, arg):
    """Owner/support-group taps delete / keep / exempt on an alert.
    Only the channel owner or moderate-rank staff may decide; the
    decision is logged and the alert buttons are retired."""
    uid = update.effective_user.id
    lang = _lang(B, uid)
    doc = B.store.get("image_decisions", arg)
    if not doc or doc.get("decision") != "alerted":
        await show_hub(B, update, context)
        return
    ch = canonical_channel(B, doc.get("channel_doc"))
    if not _moderate_ok(B, ch, uid):
        await show_hub(B, update, context)
        return
    if head in ("img_del", "img_exempt"):
        # Deleting/exempting is sensitive; merely keeping the
        # photo needs no fresh proof.
        ok, ch = await verify_actor_fresh(
            B, context.bot, ch, uid, force=head == "img_del")
        if not ok:
            await show_hub(B, update, context)
            return
    chat_id, message_id = doc.get("chat_id"), doc.get("message_id")
    if head == "img_del":
        try:
            await context.bot.delete_message(chat_id, message_id)
            doc["decision"] = "deleted_by_owner"
        except TelegramError:
            doc["decision"] = "delete_failed"
    elif head == "img_exempt":
        entries = trusted_members(ch)
        sender = str(doc.get("sender_id") or "")
        if sender and sender not in entries:
            entries.append(sender)
            ch["trusted_members"] = entries[-100:]
            B.store.put("channels", ch["id"], ch)
        doc["decision"] = "kept_sender_exempted"
    else:
        doc["decision"] = "kept_by_owner"
    doc["decided_by"] = uid
    doc["decided_at"] = _now()
    B.store.put("image_decisions", doc["id"], doc)
    await _send(B, context.bot, update.effective_chat.id, _t(
        B, lang,
        {"deleted_by_owner": "حذفت الصورة المشتبهة.",
         "delete_failed": "ما قدرت أحذفها، ربما حُذفت قبل.",
         "kept_by_owner": "أبقيت الصورة.",
         "kept_sender_exempted":
         "أبقيت الصورة وأعفيت مرسلها من تنبيهات الصور وقفل "
         "الروابط مستقبلًا."}[doc["decision"]],
        {"deleted_by_owner": "Suspected photo deleted.",
         "delete_failed": "Could not delete it; it may be gone.",
         "kept_by_owner": "Photo kept.",
         "kept_sender_exempted":
         "Photo kept; sender exempted from photo alerts and "
         "link lock."}[doc["decision"]]))


# Fallback per-owner locks for image-ad scans when B exposes no
# atomic credit/daily reservation (see scan_suspected_ad_photo).
_IMAGE_SCAN_LOCKS = {}


async def scan_suspected_ad_photo(B, update, context, ch, msg):
    """Reserve the owner's credit + daily Gemini slot atomically
    before the classifier runs, so parallel photos (even across
    the owner's channels) cannot race past balance/daily limits.

    With the real bot module this uses its _reserve/_release
    credit reservation (ai_credits_remaining already subtracts
    reservations) plus the transactional ai_reserve_daily.
    Without those, a per-owner lock serializes check -> Gemini ->
    record, which is the same guarantee at lower parallelism."""
    owner = core.safe_int((ch or {}).get("added_by"), 0)
    atomic = bool(owner and all(hasattr(B, name) for name in (
        "_reserve", "_release", "ai_reserve_daily",
        "ai_credits_remaining")))
    if atomic or not owner:
        return await _scan_suspected_ad_photo(
            B, update, context, ch, msg)
    loop = asyncio.get_running_loop()
    held_loop, lock = _IMAGE_SCAN_LOCKS.get(owner, (None, None))
    if lock is None or held_loop is not loop:
        lock = asyncio.Lock()
        _IMAGE_SCAN_LOCKS[owner] = (loop, lock)
    async with lock:
        return await _scan_suspected_ad_photo(
            B, update, context, ch, msg)


async def _scan_suspected_ad_photo(B, update, context, ch, msg):
    """Alert (default) or auto-delete (owner opt-in, high confidence
    only) a suspected advertising photo.  Returns True if deleted.
    Innocent/weak suspicion and every failure leave the photo."""
    mode = image_ad_mode(ch)
    if mode == "off" or not getattr(msg, "photo", None):
        return False
    author = getattr(msg, "from_user", None)
    if author is None or is_trusted(ch, author) or channel_rank(
            B, ch, getattr(author, "id", 0)) in (
            "owner", "admin", "manager", "supervisor"):
        return False
    # Already-decided photo (e.g. caption edit): never re-scan.
    if B.store.get("image_decisions",
                   _image_decision_id(ch["id"], msg.chat.id,
                                      msg.message_id)):
        return False
    # Each scan costs the channel owner one written command, as the
    # screen states; no balance / daily cap reached = no scan.
    owner = core.safe_int(ch.get("added_by"), 0)
    atomic = bool(owner and all(hasattr(B, name) for name in (
        "_reserve", "_release", "ai_reserve_daily",
        "ai_credits_remaining")))
    reserved_credit = False

    def _release_credit():
        nonlocal reserved_credit
        if reserved_credit:
            reserved_credit = False
            try:
                B._release("ai", owner, 1)
            except Exception:
                pass

    photo = msg.photo[-1]
    if core.safe_int(getattr(photo, "file_size", 0)) > 5_000_000:
        return False
    if atomic:
        # Reserve one credit before any download/Gemini work.
        # Passing a callable lets _reserve read the remaining
        # balance inside its lock, reservations included.
        try:
            reserved = B._reserve(
                "ai", owner, 1,
                lambda: B.ai_credits_remaining(owner))
            if asyncio.iscoroutine(reserved) or hasattr(
                    reserved, "__await__"):
                reserved = await reserved
        except Exception:
            return False
        if not reserved:
            return False
        reserved_credit = True
    elif owner and hasattr(B, "ai_credits_remaining"):
        # Legacy path: the wrapper's per-owner lock makes this
        # check -> record sequence race-free.
        remaining = B.ai_credits_remaining(owner)
        if remaining is not None and remaining <= 0:
            return False
        if hasattr(B, "ai_usage_today") and hasattr(B, "user_plan"):
            import ai_assistant as _ai
            _dl = _ai.daily_limit(
                B.user_plan(owner),
                unlimited=bool(getattr(B, "is_unlimited",
                                       lambda _u: False)(owner)))
            if _dl is not None and B.ai_usage_today(owner) >= _dl:
                return False
    # Reserve today's scan slot atomically before any download, so
    # parallel photos cannot race past the cap.
    cap = _penalty_int(ch.get("image_scan_cap"),
                       IMAGE_AD_DAILY_CAP, 1, 200)
    def _reserve(current):
        doc = dict(current.get(("channels", ch["id"])) or dict(ch))
        if doc.get("prot_day") == _today_key() and core.safe_int(
                doc.get("image_scans_today")) >= cap:
            return {}, False
        _bump_day_counter(doc, "image_scans_today")
        return {("channels", ch["id"]): doc}, True
    _transact = getattr(B.store, "transact_docs", None)
    if _transact is not None:
        if not _transact([("channels", ch["id"])], _reserve):
            _release_credit()
            return False
    else:
        _updates, _ok = _reserve(
            {("channels", ch["id"]): B.store.get("channels", ch["id"])})
        if not _ok:
            _release_credit()
            return False
        for (_coll, _id), _doc in _updates.items():
            B.store.put(_coll, _id, _doc)
    try:
        tg_file = await context.bot.get_file(photo.file_id)
        data = bytes(await tg_file.download_as_bytearray())
    except Exception:
        _release_credit()
        return False
    if not data or len(data) > 5_000_000:
        _release_credit()
        return False
    if atomic:
        # Daily Gemini slot, transactionally, immediately before
        # the classifier: a failed download above never burns it,
        # and parallel scans cannot both take the last slot.
        try:
            daily_ok = B.ai_reserve_daily(owner)
        except Exception:
            daily_ok = False
        if not daily_ok:
            _release_credit()
            return False
    classifier = getattr(B, "image_ad_classifier", None)
    if classifier is None:
        import ai_assistant
        classifier = ai_assistant.call_gemini_image_ad
    try:
        result = await asyncio.to_thread(
            classifier, ("image/jpeg", data),
            getattr(msg, "caption", "") or "")
    except Exception:
        if owner and hasattr(B, "ai_record_attempt"):
            if atomic:
                # Daily slot already reserved above; do not
                # count it twice.  Credit is not deducted.
                B.ai_record_attempt(owner, "image_ad_scan",
                                    count_daily=False)
            else:
                B.ai_record_attempt(owner, "image_ad_scan")
        _release_credit()
        return False
    if owner and hasattr(B, "ai_record_request"):
        try:
            if atomic:
                B.ai_record_request(owner, credits=1,
                                    feature="image_ad_scan",
                                    count_daily=False)
            else:
                B.ai_record_request(owner, credits=1,
                                    feature="image_ad_scan")
        finally:
            # The recorded charge replaces the reservation;
            # releasing avoids double-counting the credit.
            _release_credit()
    else:
        _release_credit()
    if not isinstance(result, dict):
        return False
    verdict = result.get("verdict")
    try:
        confidence = int(result.get("confidence"))
    except (TypeError, ValueError):
        return False
    if verdict != "ad" or not (
            IMAGE_AD_MIN_CONFIDENCE <= confidence <= 100):
        return False  # >100 is a broken classifier, never auto
    reason = str(result.get("reason") or "")[:300]
    doc_id = _image_decision_id(ch["id"], msg.chat.id, msg.message_id)
    if B.store.get("image_decisions", doc_id):
        return False  # already decided/alerted; no duplicate alerts
    stored = dict(B.store.get("channels", ch["id"]) or ch)
    doc = {"id": doc_id, "channel_doc": ch["id"],
           "chat_id": msg.chat.id, "message_id": msg.message_id,
           "sender_id": getattr(author, "id", None),
           "confidence": confidence, "reason": reason,
           "mode": mode, "at": _now(), "decision": "alerted"}
    if mode == "auto" and confidence >= IMAGE_AD_AUTO_CONFIDENCE:
        try:
            await context.bot.delete_message(msg.chat.id,
                                             msg.message_id)
            doc["decision"] = "auto_deleted"
        except TelegramError:
            doc["decision"] = "delete_failed"
        B.store.put("image_decisions", doc_id, doc)
        _bump_day_counter(stored, "prot_deleted_today")
        B.store.put("channels", ch["id"], stored)
        return doc["decision"] == "auto_deleted"
    # Alert mode (and auto below high confidence): owner decides.
    if stored.get("prot_day") == _today_key() and core.safe_int(
            stored.get("image_alerts_today")) \
            >= IMAGE_AD_ALERT_CAP:
        doc["decision"] = "alert_capped"
        B.store.put("image_decisions", doc_id, doc)
        return False
    B.store.put("image_decisions", doc_id, doc)
    _bump_day_counter(stored, "image_alerts_today")
    B.store.put("channels", ch["id"], stored)
    owner_lang = B.user_language(ch.get("added_by"))
    rows = [[_btn(_t(B, owner_lang, "حذف الصورة", "Delete photo"),
                  f"jb:img_del:{doc_id}"),
             _btn(_t(B, owner_lang, "إبقاء الصورة", "Keep photo"),
                  f"jb:img_keep:{doc_id}")],
            [_btn(_t(B, owner_lang,
                     "إبقاء وإعفاء المرسل مستقبلًا",
                     "Keep and exempt sender"),
                  f"jb:img_exempt:{doc_id}")]]
    note = _t(
        B, owner_lang,
        f"شك أن صورة في نقاش {ch.get('title')} إعلانية "
        f"(ثقة {confidence}%). السبب: "
        + (reason or "إعلان أو رابط داخل الصورة")
        + ". ما حذفتها؛ القرار لك.",
        f"A photo in {ch.get('title')} discussion may be an "
        f"advertisement (confidence {confidence}%). Reason: "
        f"{reason or 'ad or link inside the photo'}. I did not "
        "delete it; you decide.")
    markup = InlineKeyboardMarkup(rows)
    sent = await notify_control(B, context.bot, ch.get("added_by"),
                                note, markup)
    if not sent:
        await _send(B, context.bot, ch.get("added_by"), note, markup)
    return False


# ------------------------------------- protection-plus screens
async def show_image_ad(B, update, context, ch_id, notice=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    ch = canonical_channel(B, ch_id)
    if not _moderate_ok(B, ch, uid):
        await show_hub(B, update, context)
        return
    mode = image_ad_mode(ch)
    labels = {"off": ("إيقاف", "Off"),
              "alert": ("تنبيه فقط (الافتراضي)", "Alert only (default)"),
              "auto": ("حذف تلقائي عند الاشتباه القوي",
                       "Auto-delete on strong suspicion")}
    rows = [[_btn(_t(B, lang, *labels[m])
                  + (" - الحالي" if lang != "en" and m == mode
                     else " - current" if m == mode else ""),
                  f"jb:image_ad_set:{ch['id']}:{m}")]
            for m in ("alert", "auto", "off")]
    rows.append(_back(B, lang, f"jb:protect:{ch['id']}"))
    body = _t(
        B, lang,
        "صور إعلانية مشتبهة في مجموعة النقاش:\n\n"
        "الافتراضي تنبيه فقط: عند الشك أن الصورة إعلانية يصلك "
        "تنبيه أنت صاحب المجموعة، أو قروب الدعم المرتبط إن "
        "ضبطته، مع سبب الشك وزرَي حذف وإبقاء، وأنت تقرر. "
        "لا حذف تلقائي في هذا الوضع مهما كانت الثقة.\n\n"
        "خيار الحذف التلقائي تفعّله بنفسك: يحذف عند الاشتباه "
        "القوي فقط، وقد يحذف صورًا غير إعلانية للاشتباه بها. "
        "يطلب تأكيدًا قبل التفعيل.\n\n"
        f"حد الفحص {IMAGE_AD_DAILY_CAP} صورة يوميًا للقناة، وكل "
        f"فحص أمر كتابي واحد، والتنبيهات بحد "
        f"{IMAGE_AD_ALERT_CAP} يوميًا حتى لا تغرق. المشرفون "
        "والموثوقون مستثنون في الوضعين. الصور البريئة والشك "
        "الضعيف تُترك بلا تنبيه.",
        "Suspected ad photos in the discussion group:\n\n"
        "Default is alert only: on suspicion you, the group "
        "owner, or your linked support group get an alert with "
        "the reason and delete/keep buttons, and you decide. "
        "No auto-deletion in this mode at any confidence.\n\n"
        "Auto-delete is your own opt-in: it deletes only on "
        "strong suspicion, and it may delete non-advertising "
        "photos it suspects. It asks for confirmation first.\n\n"
        f"Scan cap {IMAGE_AD_DAILY_CAP} photos a day per channel, "
        f"one written command each, alerts capped at "
        f"{IMAGE_AD_ALERT_CAP} a day. Admins and trusted members "
        "are exempt in both modes. Innocent photos and weak "
        "suspicion are left alone.")
    await B.render(update, context,
                   (notice + "\n\n" if notice else "") + body,
                   reply_markup=InlineKeyboardMarkup(rows))


async def show_image_ad_confirm(B, update, context, ch_id):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    ch = canonical_channel(B, ch_id)
    if not _penalty_owner_ok(B, ch, uid):
        await show_hub(B, update, context, notice=_t(
            B, lang, "الحذف التلقائي يفعّله صاحب المجموعة وحده.",
            "Only the group owner enables auto-delete."))
        return
    rows = [[_btn(_t(B, lang, "أؤكد تفعيل الحذف التلقائي",
                     "Confirm auto-delete"),
                  f"jb:image_ad_set:{ch['id']}:auto_confirmed")],
            [_btn(_t(B, lang, "إلغاء والإبقاء على التنبيه فقط",
                     "Cancel, keep alert only"),
                  f"jb:image_ad:{ch['id']}")],
            _back(B, lang, f"jb:protect:{ch['id']}")]
    await B.render(update, context, _t(
        B, lang,
        "تحذير قبل التفعيل: الحذف التلقائي عند الاشتباه القوي "
        "قد يحذف صورًا غير إعلانية للاشتباه بها، ولا يمكن "
        "استرجاع الصورة المحذوفة من تلجرام. التنبيه فقط هو "
        "الافتراضي الآمن وأنت تقرر فيه كل مرة.\n\n"
        "متأكد أنك تريد الحذف التلقائي؟",
        "Warning before enabling: auto-delete on strong "
        "suspicion may delete non-advertising photos it "
        "suspects, and a deleted photo cannot be restored from "
        "Telegram. Alert only is the safe default where you "
        "decide each time.\n\nEnable auto-delete?"),
        reply_markup=InlineKeyboardMarkup(rows))


async def show_trusted(B, update, context, ch_id, notice=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    ch = canonical_channel(B, ch_id)
    if not _moderate_ok(B, ch, uid):
        await show_hub(B, update, context)
        return
    entries = trusted_members(ch)
    lines = [_t(B, lang, "أعضاء موثوقون مستثنون من قفل الروابط "
                "وحجر الجدد ووضع الهجوم وتنبيهات الصور. الكلمات "
                "الممنوعة والقائمة السوداء تسري عليهم.",
                "Trusted members are exempt from link lock, "
                "quarantine, raid mode and photo alerts. Banned "
                "words and the blacklist still apply."), ""]
    lines += [f"- {e}" for e in entries] or [
        _t(B, lang, "القائمة فاضية.", "The list is empty.")]
    rows = [[_btn(_t(B, lang, f"حذف {e}", f"Remove {e}"),
                  f"jb:trusted_del:{ch['id']}:{i}")]
            for i, e in enumerate(entries)]
    rows.append([_btn(_t(B, lang, "إضافة عضو موثوق",
                         "Add trusted member"),
                      f"jb:trusted_add:{ch['id']}")])
    rows.append(_back(B, lang, f"jb:protect:{ch['id']}"))
    await B.render(update, context,
                   (notice + "\n\n" if notice else "")
                   + "\n".join(lines),
                   reply_markup=InlineKeyboardMarkup(rows))


async def show_image_log(B, update, context, ch_id):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    ch = canonical_channel(B, ch_id)
    if not _moderate_ok(B, ch, uid):
        await show_hub(B, update, context)
        return
    logs = [d for d in B.store.list("image_decisions")
            if d.get("channel_doc") == ch["id"]]
    logs.sort(key=lambda d: d.get("at") or "", reverse=True)
    lines = [_t(B, lang, "سجل قرارات الصور المشتبهة",
                "Suspected photo decision log"), ""]
    for d in logs[:20]:
        lines.append(
            f"- {str(d.get('at') or '')[:16].replace('T', ' ')} | "
            f"{d.get('decision')} | {d.get('confidence')}% | "
            f"{d.get('sender_id')} | {str(d.get('reason') or '')[:80]}")
    if not logs:
        lines.append(_t(B, lang, "لا قرارات مسجلة بعد.",
                        "No decisions logged yet."))
    await B.render(update, context, "\n".join(lines),
                   reply_markup=InlineKeyboardMarkup(
                       [_back(B, lang, f"jb:protect:{ch['id']}")]))


async def show_protect_adv(B, update, context, ch_id, notice=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    ch = canonical_channel(B, ch_id)
    if not _moderate_ok(B, ch, uid):
        await show_hub(B, update, context)
        return
    def state(key):
        return _t(B, lang, "مفعّل", "On") if ch.get(key) else _t(
            B, lang, "معطّل", "Off")
    sticker = {"off": ("معطّل", "Off"), "all": ("كل الملصقات", "All"),
               "packs": ("حزم محددة", "Named packs")}.get(
                   ch.get("sticker_lock") or "off", ("معطّل", "Off"))
    rows = [
        [_btn(_t(B, lang, "منع الملصقات: ", "Sticker lock: ")
              + _t(B, lang, *sticker),
              f"jb:sticker_cycle:{ch['id']}"),
         _btn(_t(B, lang, "حزم ملصقات ممنوعة", "Banned sticker packs"),
              f"jb:sticker_packs:{ch['id']}")],
        [_btn(_t(B, lang, "منع المتحركة: ", "Lock animations: ")
              + state("lock_animated"),
              f"jb:protect_toggle:{ch['id']}:lock_animated"),
         _btn(_t(B, lang, "منع المنشن الجماعي: ",
                 "Mass-mention lock: ") + state("mass_mention_lock"),
              f"jb:protect_toggle:{ch['id']}:mass_mention_lock")],
        [_btn(_t(B, lang, "منع الطويل المكرر: ",
                 "Long-repeat lock: ") + state("long_repeat_lock"),
              f"jb:protect_toggle:{ch['id']}:long_repeat_lock"),
         _btn(_t(B, lang, "قفل وسائط مؤقت", "Timed media lock"),
              f"jb:media_lock_cycle:{ch['id']}")],
        [_btn(_t(B, lang, "كشف حسابات وهمية: ",
                 "Fake-account watch: ") + state("fake_watch"),
              f"jb:protect_toggle:{ch['id']}:fake_watch"),
         _btn(_t(B, lang, "تحقق عند الانضمام: ",
                 "Verify on join: ") + state("verify_on_join"),
              f"jb:protect_toggle:{ch['id']}:verify_on_join")],
        [_btn(_t(B, lang, "تنبيه تقليد المشرف: ",
                 "Admin-impersonation alert: ")
              + state("impersonation_watch"),
              f"jb:protect_toggle:{ch['id']}:impersonation_watch"),
         _btn(_t(B, lang, "إعفاء مؤقت لعضو", "Temporary exemption"),
              f"jb:temp_exempt:{ch['id']}")],
        [_btn(_t(B, lang, "منع روابط الدعوة: ",
                 "Invite-link lock: ") + state("invite_lock"),
              f"jb:protect_toggle:{ch['id']}:invite_lock"),
         _btn(_t(B, lang, "روابط مخفية: ", "Hidden links: ")
              + state("hidden_link_lock"),
              f"jb:protect_toggle:{ch['id']}:hidden_link_lock")],
        [_btn(_t(B, lang, "حد رسائل الجديد بالساعة: ",
                 "New-member hourly limit: ")
              + state("new_hourly_limit"),
              f"jb:protect_toggle:{ch['id']}:new_hourly_limit"),
         _btn(_t(B, lang, "تنبيه انضمام جماعي: ",
                 "Mass-join alert: ") + state("mass_join_alert"),
              f"jb:protect_toggle:{ch['id']}:mass_join_alert")],
        [_btn(_t(B, lang, "حظر إعادة نشر المحذوف: ",
                 "Block reposting deleted: ")
              + state("repost_lock"),
              f"jb:protect_toggle:{ch['id']}:repost_lock"),
         _btn(_t(B, lang, "حزم كلمات جاهزة", "Ready word packs"),
              f"jb:word_packs:{ch['id']}")],
        [_btn(_t(B, lang, "قراءة فقط مجدولة", "Scheduled read-only"),
              f"jb:readonly_set:{ch['id']}"),
         _btn(_t(B, lang, "المشبوه: ",
                 "Suspicious link: ")
              + _t(B, lang,
                   "تحذير بلا حذف" if ch.get("suspicious_warn")
                   else "حذف",
                   "warn, keep" if ch.get("suspicious_warn")
                   else "delete"),
              f"jb:protect_toggle:{ch['id']}:suspicious_warn")],
        [_btn(_t(B, lang, "حد المنشن الجماعي: ",
                 "Mass-mention limit: ")
              + str(_penalty_int(ch.get("mass_mention_threshold"),
                                 5, 2, 50)),
              f"jb:adjust_cycle:{ch['id']}:mass_mention_threshold"),
         _btn(_t(B, lang, "رسائل الجديد بالساعة: ",
                 "New-member hourly messages: ")
              + str(_penalty_int(ch.get("new_hourly_value"),
                                 5, 1, 100)),
              f"jb:adjust_cycle:{ch['id']}:new_hourly_value")],
        [_btn(_t(B, lang, "فحص صور يوميًا: ",
                 "Photo scans per day: ")
              + str(_penalty_int(ch.get("image_scan_cap"),
                                 IMAGE_AD_DAILY_CAP, 1, 200)),
              f"jb:adjust_cycle:{ch['id']}:image_scan_cap")],
        [_btn(_t(B, lang, "سجل الحماية وتصديره",
                 "Protection log and export"),
              f"jb:prot_log:{ch['id']}")],
        _back(B, lang, f"jb:protect:{ch['id']}"),
    ]
    until = ch.get("media_lock_until") or ""
    body = _t(
        B, lang,
        "حماية متقدمة بيدك صاحب المجموعة. الكلمات الممنوعة "
        "تُكشف بكل صورها: مفصولة وممدودة وبأخطاء مقصودة. "
        "التحقق عند الانضمام يقيّد العضو الجديد حتى يضغط زر "
        "التحقق بنفسه. كشف الوهمية إشارات للمراجعة لا حكم، "
        "وتلجرام لا يعطي عمر الحساب."
        + (f"\nقفل الوسائط المؤقت حتى {str(until)[:16]}."
           if until else ""),
        "Advanced protection under your control. Banned words "
        "are caught spaced, stretched and misspelled. Verify on "
        "join restricts a new member until they tap verify. "
        "Fake-account signals are for review, not a verdict; "
        "Telegram gives no account age."
        + (f"\nTimed media lock until {str(until)[:16]}."
           if until else ""))
    await B.render(update, context,
                   (notice + "\n\n" if notice else "") + body,
                   reply_markup=InlineKeyboardMarkup(rows))


async def show_prot_log(B, update, context, ch_id):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    ch = canonical_channel(B, ch_id)
    if not _moderate_ok(B, ch, uid):
        await show_hub(B, update, context)
        return
    logs = [d for d in B.store.list("protection_log")
            if d.get("channel_doc") == ch["id"]]
    logs.sort(key=lambda d: d.get("at") or "", reverse=True)
    lines = [_t(B, lang, "سجل الحماية: حذف وعقوبة بوقتها وسببها",
                "Protection log: deletions and penalties with "
                "time and reason"), ""]
    for d in logs[:20]:
        lines.append(
            f"- {str(d.get('at') or '')[:16].replace('T', ' ')} | "
            f"{d.get('action')} | {d.get('user_id')} | "
            f"{d.get('reason')}")
    if not logs:
        lines.append(_t(B, lang, "لا إجراءات مسجلة بعد.",
                        "Nothing logged yet."))
    rows = [[_btn(_t(B, lang, "تصدير السجل ملفًا",
                     "Export log as file"),
                  f"jb:prot_export:{ch['id']}")],
            _back(B, lang, f"jb:protect_adv:{ch['id']}")]
    await B.render(update, context, "\n".join(lines),
                   reply_markup=InlineKeyboardMarkup(rows))


# ------------------------------------------------ channel management
COPYABLE_SETTINGS = (
    "lock_links", "lock_forwards", "lock_media", "lock_comments",
    "moderation_links", "banned_words", "link_allow", "link_block",
    "forward_allow", "forward_block", "welcome_enabled",
    "welcome_text", "bot_display_name", "raid_mode",
    "disguised_links",
    "quarantine_mode", "image_ad_mode", "daily_summary",
    "trusted_members", "penalty_warn", "penalty_restrict",
    "penalty_ban", "penalty_restrict_after", "penalty_ban_after",
    "penalty_restrict_hours", "signature", "default_time",
    "group_rate_limit_per_minute")


def channel_posts(B, ch):
    return [p for p in B.store.list("posts")
            if p.get("channel_doc") == ch["id"]]


def calendar_counts(posts, year, month):
    counts = {}
    for post in posts:
        when = core.parse_iso(post.get("scheduled_at")
                              or post.get("published_at"))
        if when and when.year == year and when.month == month:
            counts[when.day] = counts.get(when.day, 0) + 1
    return counts


async def show_dashboard(B, update, context, ch_id=None, notice=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    if ch_id is None:
        ch = await _channel_picker(B, update, context, "dashboard")
        if ch is None:
            return
        ch_id = ch["id"]
    ch = canonical_channel(B, ch_id)
    if not ch or channel_rank(B, ch, uid) is None:
        await show_hub(B, update, context)
        return
    posts = channel_posts(B, ch)
    pending = sum(1 for p in posts if p.get("status") == "pending")
    published = sum(1 for p in posts
                    if p.get("status") == "published")
    drafts = [d for d in B.store.list("shared_drafts")
              if d.get("channel_doc") == ch["id"]
              and d.get("status") == "pending"]
    _grp = is_group_doc(ch)
    if channel_rank(B, ch, uid) == "viewer":
        # View-only means view-only: headline counts, no
        # protection state, staff size, goals, draft queue, or
        # doors into publishing/protection/management.
        await B.render(update, context,
                       (notice + "\n\n" if notice else "")
                       + "\n".join([
                           _t(B, lang,
                              f"لوحة {'مجموعة' if _grp else 'قناة'} "
                              f"{ch.get('title')}",
                              f"{'Group' if _grp else 'Channel'} "
                              f"dashboard: {ch.get('title')}"),
                           _t(B, lang,
                              f"منشورات مجدولة: {pending} | "
                              f"منشورة: {published}",
                              f"Scheduled: {pending} | "
                              f"Published: {published}"),
                           _t(B, lang, "رتبتك: متابع (عرض فقط).",
                              "Your rank: follower (view only).")]),
                       reply_markup=InlineKeyboardMarkup(
                           [_back(B, lang, "jb:hub")]))
        return
    lines = [
        _t(B, lang,
           f"لوحة {'مجموعة' if _grp else 'قناة'} {ch.get('title')}",
           f"{'Group' if _grp else 'Channel'} dashboard: "
           f"{ch.get('title')}"),
        _t(B, lang,
           f"{'الأعضاء' if _grp else 'المشتركون'}: "
           f"{ch.get('subscribers') or 'غير معروف بعد'}",
           f"{'Members' if _grp else 'Subscribers'}: "
           f"{ch.get('subscribers') or 'unknown yet'}"),
        _t(B, lang,
           f"منشورات مجدولة: {pending} | منشورة: {published}",
           f"Scheduled: {pending} | Published: {published}"),
        _t(B, lang,
           f"الحماية: {'مفعّلة' if ch.get('protection_on') else 'معطّلة'}"
           f" | محذوف بالحماية: {core.safe_int(ch.get('moderated_count'))}",
           f"Protection: {'on' if ch.get('protection_on') else 'off'}"
           f" | deleted by protection: "
           f"{core.safe_int(ch.get('moderated_count'))}"),
        _t(B, lang, f"الطاقم: {len(staff_of(ch))} عضوًا",
           f"Staff: {len(staff_of(ch))} members"),
        _t(B, lang,
           f"الهدف الشهري: منشورات {published}/"
           f"{ch.get('goal_posts') or '-'} | "
           f"{'أعضاء' if _grp else 'مشتركون'} "
           f"{ch.get('subscribers') or '-'}/"
           f"{ch.get('goal_subscribers') or '-'}",
           f"Monthly goal: posts {published}/"
           f"{ch.get('goal_posts') or '-'} | "
           f"{'members' if _grp else 'subscribers'} "
           f"{ch.get('subscribers') or '-'}/"
           f"{ch.get('goal_subscribers') or '-'}"),
        _t(B, lang, f"مسودات بانتظار الاعتماد: {len(drafts)}",
           f"Drafts awaiting approval: {len(drafts)}"),
    ]
    rows = [
        [_btn(_t(B, lang, "النشر", "Publishing"),
              f"jb:door_publish:{ch['id']}"),
         _btn(_t(B, lang, "الحماية", "Protection"),
              f"jb:door_protect:{ch['id']}")],
        [_btn(_t(B, lang, "الإدارة", "Management"),
              f"jb:door_manage:{ch['id']}")],
    ]
    if not _grp:
        # Channel-only: audience/ads and the ad marketplace do
        # not fit a group's nature, so they never show for one.
        rows[1].append(_btn(
            _t(B, lang, "جمهور وإعلانات", "Audience and ads"),
            f"jb:audience:{ch['id']}"))
        rows.append([_btn(
            _t(B, lang, "سوق الإعلانات المضمون",
               "Guaranteed ad marketplace"),
            f"jb:ads_market:{ch['id']}")])
    rows.append(_back(B, lang, "jb:hub"))
    await B.render(update, context,
                   (notice + "\n\n" if notice else "")
                   + "\n".join(lines),
                   reply_markup=InlineKeyboardMarkup(rows))


async def show_door(B, update, context, door, ch_id):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    ch = canonical_channel(B, ch_id)
    if not ch or not channel_can(B, ch, uid, "schedule"):
        await show_hub(B, update, context)
        return
    cid = ch["id"]
    groups = {
        "publish": ("النشر", "Publishing", [
            ("تقويم النشر", "Publishing calendar", f"jb:calendar:{cid}"),
            ("أرشيف المنشورات والوسوم", "Post archive and tags",
             f"jb:archive:{cid}"),
            ("نشر متقدم ومعاينة", "Advanced publishing and preview",
             f"jb:publish_plus:{cid}"),
            ("أفضل وقت للنشر", "Best time to post",
             f"jb:best_time:{cid}"),
            ("إعادة نشر ذكية", "Smart repost",
             f"jb:smart_repost:{cid}"),
        ]),
        "protect": ("الحماية", "Protection", [
            ("حماية النقاش", "Discussion protection",
             f"jb:protect:{cid}"),
        ]),
        "manage": ("الإدارة", "Management", [
            ("نسخ الإعدادات لقناة أخرى",
             "Copy settings to another channel",
             f"jb:copy_settings:{cid}"),
            ("تصدير بيانات القناة", "Export channel data",
             f"jb:export_channel:{cid}"),
            ("مهام الطاقم", "Staff tasks", "jb:tasks"),
            ("مقارنة قنواتي", "Compare my channels",
             "jb:compare_channels"),
            ("هدف شهري", "Monthly goal", f"jb:monthly_goal:{cid}"),
            ("سجل نشاط الطاقم", "Staff activity log",
             f"jb:stafflog:{cid}"),
            ("رتب الطاقم", "Staff ranks", "jb:ranks"),
        ]),
    }
    title_ar, title_en, items = groups[door]
    rows = []
    for i in range(0, len(items), 2):
        rows.append([_btn(_t(B, lang, ar, en), cb)
                     for ar, en, cb in items[i:i + 2]])
    if door == "manage":
        rows.append([
            _btn(_t(B, lang, "تنبيهات ذكية: ", "Smart alerts: ")
                 + _t(B, lang, "مفعّلة" if ch.get("smart_alerts")
                      else "معطّلة",
                      "On" if ch.get("smart_alerts") else "Off"),
                 f"jb:smart_alerts_toggle:{cid}"),
            _btn(_t(B, lang, "نسخة أسبوعية: ", "Weekly backup: ")
                 + _t(B, lang, "مفعّلة" if ch.get("weekly_backup")
                      else "معطّلة",
                      "On" if ch.get("weekly_backup") else "Off"),
                 f"jb:weekly_backup_toggle:{cid}")])
        rows.append([
            _btn(_t(B, lang, "تنبيه غياب النشر: ",
                    "Silence alert: ")
                 + _t(B, lang, "مفعّل" if ch.get("silence_alert")
                      else "معطّل",
                      "On" if ch.get("silence_alert") else "Off"),
                 f"jb:silence_toggle:{cid}")])
    rows.append(_back(B, lang, f"jb:dashboard:{cid}"))
    await B.render(update, context,
                   _t(B, lang, f"{title_ar} - {ch.get('title')}",
                      f"{title_en} - {ch.get('title')}"),
                   reply_markup=InlineKeyboardMarkup(rows))


async def show_calendar(B, update, context, ch_id):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    ch = canonical_channel(B, ch_id)
    if not ch or channel_rank(B, ch, uid) is None:
        await show_hub(B, update, context)
        return
    import calendar as _cal
    now = datetime.now(timezone.utc) + timedelta(hours=3)
    counts = calendar_counts(channel_posts(B, ch), now.year, now.month)
    days = _cal.monthrange(now.year, now.month)[1]
    lines = [_t(B, lang,
                f"تقويم نشر {ch.get('title')} لشهر "
                f"{now.year}-{now.month:02d} بتوقيت السعودية. "
                "الرقم منشورات اليوم، و. يوم فارغ.",
                f"Publishing calendar for {ch.get('title')}, "
                f"{now.year}-{now.month:02d} Saudi time. Number "
                "is posts that day, . is an empty day."), ""]
    row = []
    for day in range(1, days + 1):
        row.append(f"{day}:{counts.get(day, '.')}")
        if len(row) == 7:
            lines.append("  ".join(row)); row = []
    if row:
        lines.append("  ".join(row))
    empty = [d for d in range(1, days + 1) if d >= now.day
             and not counts.get(d)]
    busy = [d for d, c in counts.items() if c >= 5]
    lines += ["", _t(B, lang,
                     f"أيام فارغة قادمة: {empty[:10] or 'لا شيء'}",
                     f"Upcoming empty days: {empty[:10] or 'none'}"),
              _t(B, lang,
                 f"أيام مزدحمة (5 فأكثر): {sorted(busy) or 'لا شيء'}",
                 f"Busy days (5+): {sorted(busy) or 'none'}")]
    await B.render(update, context, "\n".join(lines),
                   reply_markup=InlineKeyboardMarkup(
                       [_back(B, lang, f"jb:dashboard:{ch['id']}")]))


async def show_archive(B, update, context, ch_id, query=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    ch = canonical_channel(B, ch_id)
    # Archive shows pending post texts: scheduling ranks only,
    # a view-only follower does not read unpublished content.
    if not ch or not channel_can(B, ch, uid, "schedule"):
        await show_hub(B, update, context)
        return
    posts = [p for p in channel_posts(B, ch)
             if p.get("status") in ("published", "pending")]
    if query:
        posts = [p for p in posts if query.lower() in
                 (str(p.get("text") or p.get("caption") or "")
                  + " " + " ".join(_safe_list(p.get("tags")))).lower()]
    posts.sort(key=lambda p: p.get("scheduled_at") or "",
               reverse=True)
    lines = [_t(B, lang, f"أرشيف منشورات {ch.get('title')}"
                + (f" بحث: {query}" if query else ""),
                f"Post archive: {ch.get('title')}"
                + (f" search: {query}" if query else "")), ""]
    rows = []
    for post in posts[:10]:
        text = str(post.get("text") or post.get("caption") or "")[:60]
        lines.append(f"- {str(post.get('scheduled_at') or '')[:10]} "
                     f"| {post.get('status')} | {text}")
        rows.append([
            _btn(_t(B, lang, "إعادة نشر", "Repost"),
                 f"jb:archive_repost:{post['id']}"),
            _btn(_t(B, lang, "تعديل النص", "Edit text"),
                 f"jb:archive_edit:{post['id']}")])
    if not posts:
        lines.append(_t(B, lang, "لا منشورات مطابقة.",
                        "No matching posts."))
    rows.append([_btn(_t(B, lang, "بحث في الأرشيف", "Search archive"),
                      f"jb:archive_search:{ch['id']}")])
    rows.append(_back(B, lang, f"jb:dashboard:{ch['id']}"))
    await B.render(update, context, "\n".join(lines),
                   reply_markup=InlineKeyboardMarkup(rows))


async def show_drafts(B, update, context, notice=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    # Drafts are unpublished content and proposing one is beyond
    # view-only: scheduling ranks only.
    mine = {c["id"] for c in accessible_channels(B, uid)
            if channel_can(B, c, uid, "schedule")}
    drafts = [d for d in B.store.list("shared_drafts")
              if d.get("channel_doc") in mine
              and d.get("status") == "pending"]
    lines = [_t(B, lang,
                "مسودات مشتركة للطاقم: أي عضو طاقم يقترح "
                "مسودة، ولا تنشر إلا باعتماد المسؤول.",
                "Shared staff drafts: any staff member proposes, "
                "nothing publishes without manager approval."), ""]
    rows = []
    for draft in drafts[:10]:
        ch = canonical_channel(B, draft.get("channel_doc"))
        lines.append(f"- {ch.get('title') if ch else ''} | "
                     f"{str(draft.get('text') or '')[:80]}")
        if ch and channel_can(B, ch, uid, "manage_channels"):
            rows.append([
                _btn(_t(B, lang, "اعتماد ونشر", "Approve and publish"),
                     f"jb:draft_approve:{draft['id']}"),
                _btn(_t(B, lang, "رفض", "Reject"),
                     f"jb:draft_reject:{draft['id']}")])
    if not drafts:
        lines.append(_t(B, lang, "لا مسودات بانتظار الاعتماد.",
                        "No drafts awaiting approval."))
    rows.append([_btn(_t(B, lang, "مسودة جديدة", "New draft"),
                      "jb:draft_add")])
    rows.append(_back(B, lang, "jb:hub"))
    await B.render(update, context,
                   (notice + "\n\n" if notice else "")
                   + "\n".join(lines),
                   reply_markup=InlineKeyboardMarkup(rows))


def best_posting_hours(posts):
    """Average recorded views by Saudi hour; [] without real data."""
    buckets = {}
    for post in posts or []:
        views = post.get("views")
        when = core.parse_iso(post.get("published_at")
                              or post.get("scheduled_at"))
        if when is None or not str(views or "").isdigit():
            continue
        hour = (when.hour + 3) % 24
        buckets.setdefault(hour, []).append(int(views))
    ranked = sorted(
        ((hour, sum(v) / len(v), len(v))
         for hour, v in buckets.items()),
        key=lambda x: x[1], reverse=True)
    return ranked


def compare_channels_rows(B, uid):
    rows = []
    for ch in own_channels(B, uid):
        posts = channel_posts(B, ch)
        rows.append({
            "title": ch.get("title"),
            "subscribers": ch.get("subscribers"),
            "pending": sum(1 for p in posts
                           if p.get("status") == "pending"),
            "published": sum(1 for p in posts
                             if p.get("status") == "published"),
            "deleted": int(ch.get("moderated_count") or 0)
            if str(ch.get("moderated_count") or "").isdigit() else 0})
    return rows


SEASONAL_TEMPLATES = {
    "ramadan": ("رمضان", "Ramadan",
                "رمضان مبارك. منشور اليوم: {text}"),
    "eid": ("عيد", "Eid", "عيدكم مبارك. {text}"),
    "back_school": ("عودة المدارس", "Back to school",
                    "عودة موفقة للمدارس. {text}"),
    "summer": ("صيف", "Summer", "أجواء الصيف عندنا: {text}"),
    "winter": ("شتاء", "Winter", "ليالي الشتاء: {text}"),
    "national": ("يوم وطني", "National day",
                 "يوم وطني سعيد. {text}"),
}


async def show_publish_plus(B, update, context, ch_id, notice=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    ch = canonical_channel(B, ch_id)
    if not ch or not channel_can(B, ch, uid, "manage_channels"):
        await show_hub(B, update, context)
        return
    def state(key):
        return _t(B, lang, "مفعّل", "On") if ch.get(key) else _t(
            B, lang, "معطّل", "Off")
    rows = [
        [_btn(_t(B, lang, "معاينة أحدث مجدول كما سيظهر",
                 "Preview latest scheduled as it will appear"),
              f"jb:preview_post:{ch['id']}")],
        [_btn(_t(B, lang, "تثبيت عند النشر: ", "Pin on publish: ")
              + state("pin_on_publish"),
              f"jb:pub_toggle:{ch['id']}:pin_on_publish"),
         _btn(_t(B, lang, "فك تثبيت بعد: ", "Unpin after: ")
              + str(ch.get("unpin_after_hours") or "-"),
              f"jb:pub_cycle:{ch['id']}:unpin_after_hours")],
        [_btn(_t(B, lang, "حذف مؤقت بعد: ", "Temp delete after: ")
              + str(ch.get("delete_after_hours") or "-"),
              f"jb:pub_cycle:{ch['id']}:delete_after_hours"),
         _btn(_t(B, lang, "إغلاق استطلاع بعد: ",
                 "Poll closes after: ")
              + str(ch.get("poll_close_hours") or "-"),
              f"jb:pub_cycle:{ch['id']}:poll_close_hours")],
        [_btn(_t(B, lang, "ترجمة تلقائية لقناة ثانية",
                 "Auto-translate to another channel"),
              f"jb:auto_translate:{ch['id']}"),
         _btn(_t(B, lang, "قوالب موسمية جاهزة",
                 "Ready seasonal templates"),
              f"jb:seasonal_templates:{ch['id']}")],
        [_btn(_t(B, lang, "إيقاف جدولة القناة مؤقتًا: ",
                 "Pause channel scheduling: ")
              + state("paused"),
              f"jb:pub_toggle:{ch['id']}:paused"),
         _btn(_t(B, lang, "موافقة قبل النشر: ",
                 "Approval before publishing: ")
              + state("approval_before_publish"),
              f"jb:pub_toggle:{ch['id']}:approval_before_publish")],
        [_btn(_t(B, lang, "مهلة الموافقة بالدقائق: ",
                 "Approval lead minutes: ")
              + str(ch.get("approval_minutes") or 60),
              f"jb:pub_cycle:{ch['id']}:approval_minutes"),
         _btn(_t(B, lang, "عند عدم الرد: ", "If no reply: ")
              + _t(B, lang,
                   "ينشر" if ch.get("approval_default") == "publish"
                   else "يوقف",
                   "publish" if ch.get("approval_default")
                   == "publish" else "hold"),
              f"jb:approval_default:{ch['id']}")],
        [_btn(_t(B, lang, "تذكير قبل النشر بالدقائق: ",
                 "Reminder before publishing minutes: ")
              + str(ch.get("reminder_minutes") or 60),
              f"jb:pub_cycle:{ch['id']}:reminder_minutes"),
         _btn(_t(B, lang, "ترحيب مجدول بعد ساعات: ",
                 "Scheduled welcome after hours: ")
              + str(ch.get("welcome_delay_hours") or "-"),
              f"jb:pub_cycle:{ch['id']}:welcome_delay_hours")],
        [_btn(_t(B, lang, "نشر عند حدث بكلمة",
                 "Publish on event keyword"),
              f"jb:event_trigger:{ch['id']}"),
         _btn(_t(B, lang, "نسخ أحدث مجدول لقنواتي بفارق",
                 "Copy latest scheduled to my channels staggered"),
              f"jb:stagger_copy:{ch['id']}")],
        _back(B, lang, f"jb:door_publish:{ch['id']}"),
    ]
    body = _t(
        B, lang,
        "نشر متقدم بمرونة كاملة: كل خيار تشغيل وإيقاف وقيمته "
        "قابلة للضبط، والافتراضي الأخف. المعاينة ترسل لك "
        "المنشور كما سيظهر في القناة بالضبط قبل موعده. "
        "السلسلة المرقمة والنشر المشروط والمحتوى الموسمي "
        "وترجمة القناة موجودة بأمر كتابي من قبل، فلم نكررها.",
        "Advanced publishing with full flexibility: every "
        "option toggles with adjustable values, lightest "
        "defaults. Preview sends the post exactly as it will "
        "appear. Numbered series, conditional posts, seasonal "
        "packs and channel translation already exist by written command, "
        "so they are not duplicated here.")
    await B.render(update, context,
                   (notice + "\n\n" if notice else "") + body,
                   reply_markup=InlineKeyboardMarkup(rows))


async def show_audience(B, update, context, ch_id, notice=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    ch = canonical_channel(B, ch_id)
    if not ch or not channel_can(B, ch, uid, "manage_channels"):
        await show_hub(B, update, context)
        return
    def state(key):
        return _t(B, lang, "مفعّل", "On") if ch.get(key) else _t(
            B, lang, "معطّل", "Off")
    rows = [
        [_btn(_t(B, lang, "تبادل إعلاني مع قناة",
                 "Ad exchange with a channel"),
              f"jb:ad_exchange:{ch['id']}"),
         _btn(_t(B, lang, "هدية للجمهور", "Audience giveaway"),
              f"jb:giveaway:{ch['id']}")],
        [_btn(_t(B, lang, "تحليل تعليقات الجمهور",
                 "Audience comment analysis"),
              f"jb:comment_analysis:{ch['id']}"),
         _btn(_t(B, lang, "استبيان رضا الجمهور",
                 "Audience satisfaction survey"),
              f"jb:satisfaction:{ch['id']}")],
        [_btn(_t(B, lang, "صفحة قناة عامة", "Public channel page"),
              f"jb:public_page:{ch['id']}"),
         _btn(_t(B, lang, "تنبيه منافس: ", "Competitor alert: ")
              + state("competitor_alert"),
              f"jb:competitor_set:{ch['id']}")],
        _back(B, lang, f"jb:dashboard:{ch['id']}"),
    ]
    for doc in B.store.list("giveaways"):
        if doc.get("channel_doc") == ch["id"] \
                and doc.get("status") == "open":
            rows.insert(-1, [_btn(
                _t(B, lang, "سحب هدية: ", "Draw giveaway: ")
                + str(doc.get("prize"))[:30]
                + f" ({len(doc.get('participants') or [])})",
                f"jb:giveaway_draw:{doc['id']}")])
    body = _t(
        B, lang,
        "جمهور وإعلانات بمرونة كاملة وافتراضي أخف. المسابقات "
        "موجودة بأمر كتابي من قبل بسحب عشوائي موثق، فلم نكررها. "
        "الهدايا بلا دفع تلقائي من البوت؛ الجائزة يحددها "
        "صاحب القناة ويسلمها بنفسه.",
        "Audience and ads with full flexibility and lightest "
        "defaults. Contests already exist by written command with a "
        "documented random draw, so they are not duplicated. "
        "Giveaways have no automatic bot payout; the owner "
        "sets and delivers the prize.")
    await B.render(update, context,
                   (notice + "\n\n" if notice else "") + body,
                   reply_markup=InlineKeyboardMarkup(rows))


def comment_topics(samples):
    """Cheap local topic/tone summary; no written-command cost."""
    import collections
    stop = {"في", "من", "إلى", "على", "أن", "ما", "لا", "هو",
            "هي", "the", "and", "for", "with", "this", "that"}
    words = collections.Counter()
    positive = negative = 0
    for sample in samples or []:
        for word in re.findall(r"[\w\u0621-\u064a]{3,}",
                               str(sample).lower()):
            if word not in stop:
                words[word] += 1
        if re.search(r"ممتاز|رائع|شكرا|جميل|great|thanks|love",
                     str(sample), re.I):
            positive += 1
        if re.search(r"سيئ|مشكلة|خطأ|bad|problem|error",
                     str(sample), re.I):
            negative += 1
    return {"topics": words.most_common(10),
            "positive": positive, "negative": negative,
            "total": len(samples or [])}


# ------------------------------------------------ inspect/restrict
async def show_inspect(B, update, context, ch_id=None):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    if ch_id is None:
        ch = await _channel_picker(B, update, context, "inspect")
        if ch is None:
            return
        ch_id = ch["id"]
    ch = canonical_channel(B, ch_id)
    # Inspection exposes owner/staff/discussion IDs: guardian+.
    if not ch or not channel_can(B, ch, uid, "moderate"):
        await show_hub(B, update, context)
        return
    pending = sum(1 for p in B.store.list("posts")
                  if p.get("channel_doc") == ch["id"]
                  and p.get("status") == "pending")
    lines = [_t(B, lang, f"كشف قناة {ch.get('title')}",
                f"Channel inspection: {ch.get('title')}"),
             _t(B, lang,
                f"المعرف: {ch.get('username') or ch['chat_id']}",
                f"ID: {ch.get('username') or ch['chat_id']}"),
             _t(B, lang,
                "الحالة: " + ("موقوفة" if ch.get("paused")
                              else "شغالة")
                + (" | الإشرافية غير مؤكدة والنشر موقوف"
                   if access_blocked(ch) else " | الإشرافية مؤكدة"),
                "State: " + ("paused" if ch.get("paused")
                             else "running")),
             _t(B, lang, f"مجدول معلق: {pending}",
                f"Pending scheduled: {pending}"),
             _t(B, lang,
                f"مجموعة النقاش: "
                f"{ch.get('discussion_group_id') or 'غير معروفة'}",
                f"Discussion group: "
                f"{ch.get('discussion_group_id') or 'unknown'}"),
             _t(B, lang,
                f"المالك في البوت: {ch.get('added_by')} "
                f"({rank_label('owner', lang)})",
                f"Owner in bot: {ch.get('added_by')}")]
    for entry in staff_of(ch):
        lines.append(
            f"- {entry.get('name') or ''} {entry.get('user_id')} | "
            f"{rank_label(entry.get('rank'), lang)} | "
            + _t(B, lang, "صلاحياته: ", "can: ")
            + ", ".join(a for a in ACTION_MIN
                        if rank_can(entry.get("rank"), a))
            + (f" | مقيد حتى {entry['restricted_until']}"
               if entry.get("restricted_until") else "")
            + (f" | تنتهي رتبته {entry['expires_at']}"
               if entry.get("expires_at") else ""))
    await B.render(update, context, "\n".join(lines),
                   reply_markup=InlineKeyboardMarkup(
                       [_back(B, lang)]))


def staff_restricted(entry):
    until = core.parse_iso((entry or {}).get("restricted_until"))
    return bool(until and until > datetime.now(timezone.utc))


async def restrict_staff(B, update, context, ch_id, target, hours):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    ch = canonical_channel(B, ch_id)
    if not ch or ch.get("added_by") != uid \
            or not channel_can(B, ch, uid, "manage_roles"):
        await show_hub(B, update, context)
        return
    ok, ch = await verify_actor_fresh(B, context.bot, ch, uid)
    if not ok:
        await show_hub(B, update, context)
        return
    hours = max(1, min(core.safe_int(hours, 24) or 24, 24 * 30))
    until = datetime.now(timezone.utc) + timedelta(hours=hours)
    staff = staff_of(ch)
    for entry in staff:
        if core.safe_int(entry.get("user_id")) \
                and core.safe_int(entry.get("user_id")) \
                == core.safe_int(target):
            entry["restricted_until"] = core.iso(until)
    ch["staff"] = staff
    B.store.put("channels", ch["id"], ch)
    await log_staff_notify(B, context.bot, ch, uid, "تقييد طاقم",
                           f"{target} مقيد {hours} ساعة")
    await show_ranks(B, update, context, ch_id, notice=_t(
        B, lang,
        f"قيّدت {target} لمدة {hours} ساعة، وينفك تلقائيًا بعدها "
        "ويرجع يشتغل برتبته.",
        f"Restricted {target} for {hours} hours; it lifts "
        "automatically."))


async def bulk_delete_person_preview(B, update, context, target,
                                     days=7):
    uid = update.effective_user.id
    if B.user_role(uid) != "owner":
        await B.deny(update, context); return
    lang = _lang(B, uid)
    cutoff = datetime.now(timezone.utc) + timedelta(days=days)
    mine = {c["id"] for c in own_channels(B, uid)}
    posts = [p for p in B.store.list("posts")
             if p.get("created_by") == int(target)
             and p.get("channel_doc") in mine
             and p.get("status") == "pending"
             and (core.parse_iso(p.get("scheduled_at"))
                  or cutoff) <= cutoff]
    import secrets as _secrets
    _tok=_secrets.token_hex(4)
    context.user_data["jb_bulk_delete"] = {"token":_tok,"ids":[p["id"] for p in posts],"target":int(target),"days":days,"expires":core.iso(datetime.now(timezone.utc)+timedelta(minutes=10))}
    lines = [_t(B, lang,
                f"معاينة حذف مجدولات {target} خلال {days} أيام: "
                f"{len(posts)} منشور. تروح سلة المحذوفات وترجع "
                "خلال 7 أيام.",
                f"Bulk-delete preview for {target} within {days} "
                f"days: {len(posts)} posts, to trash for 7 days.")]
    lines += [f"- {p.get('channel_title')} | "
              f"{str(p.get('scheduled_at'))[:16]}"
              for p in posts[:15]]
    rows = [[_btn(_t(B, lang, "تأكيد الحذف الجماعي",
                     "Confirm bulk delete"), f"jb:bulk_delete_do:{_tok}")],
            _back(B, lang)]
    await B.render(update, context, "\n".join(lines),
                   reply_markup=InlineKeyboardMarkup(rows))


async def bulk_delete_person_do(B, update, context, token=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    if B.user_role(uid) != "owner":
        await B.deny(update, context); return
    pending = context.user_data.pop("jb_bulk_delete", {}) or {}
    if not isinstance(pending, dict) or not pending.get("token") or token != pending.get("token") or (core.parse_iso(pending.get("expires")) or datetime.now(timezone.utc)) < datetime.now(timezone.utc):
        await show_hub(B, update, context, notice=_t(B,lang,"هذا التأكيد قديم، ما حذفت شيئًا.","Old confirmation; nothing deleted.")); return
    ids = pending.get("ids") or []
    cutoff = datetime.now(timezone.utc) + timedelta(days=pending.get("days") or 7)
    mine = {c["id"] for c in own_channels(B, uid)}
    posts = [p for p in B.store.list("posts") if p["id"] in ids
             and p.get("channel_doc") in mine
             and p.get("status") == "pending"
             and p.get("created_by") == pending.get("target")
             and (core.parse_iso(p.get("scheduled_at")) or cutoff) <= cutoff]
    count = B.trash_posts(posts, uid)
    for ch in own_channels(B, uid):
        await log_staff_notify(B, context.bot, ch, uid,
                               "حذف جماعي",
                               f"حذف {count} مجدول لسلة المحذوفات")
    await show_hub(B, update, context, notice=_t(
        B, lang,
        f"حذفت {count} منشور مجدول لسلة المحذوفات، تقدر ترجعها "
        "خلال 7 أيام.",
        f"Moved {count} scheduled posts to trash; restore "
        "within 7 days."))


# ---------------------------------------------- staff board and tasks
async def show_staff_board(B, update, context):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    ok, msg = protection_gate(B, uid, "staff_board")
    if not ok:
        await show_protection_home(B, update, context, notice=msg)
        return
    lines = [_t(B, lang, "لوحة الطاقم لكل قنواتك ومجموعاتك:",
                "Staff board for all your channels and groups:")]
    for ch in own_channels(B, uid):
        lines.append(f"\n{ch.get('title')} | "
                     f"{_t(B, lang, 'نقاش', 'discussion')} "
                     f"{ch.get('discussion_group_id') or '-'}")
        lines.append(f"- {ch.get('added_by')} | "
                     f"{rank_label('owner', lang)}")
        for entry in staff_of(ch):
            lines.append(
                f"- {entry.get('name') or ''} "
                f"{entry.get('user_id')} | "
                f"{rank_label(entry.get('rank'), lang)}")
    await B.render(update, context, "\n".join(lines),
                   reply_markup=InlineKeyboardMarkup(
                       [_back(B, lang, "jb:protection")]))


async def show_tasks(B, update, context, notice=""):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    tasks = [t for t in B.store.list("staff_tasks")
             if t.get("owner_id") == uid]
    tasks.sort(key=lambda t: t.get("due_at") or "")
    lines = [_t(B, lang, "مهام الطاقم ومواعيدها ومتابعة إنجازها:",
                "Staff tasks, due dates and completion:")]
    rows = []
    for task in tasks[:20]:
        lines.append(
            f"- {task.get('title')} | لـ{task.get('assignee')} | "
            f"موعد {str(task.get('due_at'))[:16]} | "
            f"{task.get('status')}")
        if task.get("status") == "open":
            rows.append([_btn(
                _t(B, lang, f"أنجزت: {task.get('title')}",
                   f"Done: {task.get('title')}"),
                f"jb:task_done:{task['id']}")])
    rows.append([_btn(_t(B, lang, "مهمة جديدة", "New task"),
                      "jb:task_add")])
    rows.append(_back(B, lang, "jb:protection"))
    await B.render(update, context,
                   (notice + "\n\n" if notice else "")
                   + "\n".join(lines),
                   reply_markup=InlineKeyboardMarkup(rows))


async def weekly_meeting_report(B, app, uid):
    lines = ["اجتماع الطاقم الأسبوعي: تقرير الأسبوع"]
    week_ago = datetime.now(timezone.utc) - timedelta(days=7)
    for ch in own_channels(B, uid):
        published = sum(
            1 for log in B.store.list("logs")
            if log.get("channel_id") == ch["chat_id"]
            and log.get("status") == "published"
            and (core.parse_iso(log.get("published_at"))
                 or week_ago) >= week_ago)
        pending = sum(1 for p in B.store.list("posts")
                      if p.get("channel_doc") == ch["id"]
                      and p.get("status") == "pending")
        lines.append(f"- {ch.get('title')}: منشور {published} | "
                     f"مجدول {pending} | محذوف بالحماية "
                     f"{core.safe_int(ch.get('moderated_count'))}")
    open_tasks = [t for t in B.store.list("staff_tasks")
                  if t.get("owner_id") == uid
                  and t.get("status") == "open"]
    lines.append(f"مهام مفتوحة: {len(open_tasks)}")
    lines.append("وش خطة الأسبوع الجاي؟ رد بخطتك أو وزع مهام من "
                 "قسم الحماية.")
    text = "\n".join(lines)
    sent = await notify_control(B, app.bot, uid, text)
    if not sent:
        await _send(B, app.bot, uid, text)
    return text


# --------------------------------------- protection backup/restore
PROTECTION_FIELDS = (
    "moderation_links", "welcome_enabled", "welcome_text",
    "rules_text", "link_allow", "link_block", "forward_allow",
    "forward_block", "link_strict", "forward_strict",
    "lock_comments", "lock_media", "lock_links", "lock_forwards",
    "banned_words", "competitor_usernames", "ad_detection",
    "penalty_mode", "penalty_warn", "penalty_restrict",
    "penalty_ban", "penalty_restrict_after", "penalty_ban_after",
    "penalty_restrict_hours", "profile_watch", "new_account_watch",
    "rate_limit_per_minute", "group_rate_limit_per_minute",
    "auto_replies",
    "periodic_welcome_days", "protection_on",
    "bot_display_name")


async def protection_backup(B, update, context):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    ok, msg = protection_gate(B, uid, "protection_backup")
    if not ok:
        await show_protection_home(B, update, context, notice=msg)
        return
    snapshot = {str(c["chat_id"]): {
        field: c.get(field) for field in PROTECTION_FIELDS}
        for c in own_channels(B, uid)}
    doc_id = f"prot_{uid}"
    B.store.put("protection_backups", doc_id, {
        "id": doc_id, "owner_id": uid, "snapshot": snapshot,
        "at": _now()})
    rows = [[_btn(_t(B, lang, "استعادة النسخة",
                     "Restore backup"), "jb:prot_restore")],
            _back(B, lang, "jb:protection")]
    await B.render(update, context, _t(
        B, lang,
        f"حفظت نسخة إعدادات حماية {len(snapshot)} قناة. "
        "الاستعادة ترجع الإعدادات كما كانت وقت النسخة.",
        f"Saved protection settings for {len(snapshot)} "
        "channels. Restore brings them back as saved."),
        reply_markup=InlineKeyboardMarkup(rows))


async def protection_restore(B, update, context):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    doc = B.store.get("protection_backups", f"prot_{uid}") or {}
    snapshot = doc.get("snapshot") or {}
    restored = 0
    mine, _skipped = await _fresh_channels(
        B, context.bot, own_channels(B, uid), uid, force=True)
    for ch in mine:
        saved = snapshot.get(str(ch["chat_id"]))
        if saved:
            for field in PROTECTION_FIELDS:
                if field in saved:
                    ch[field] = saved[field]
            B.store.put("channels", ch["id"], ch)
            restored += 1
    await show_protection_home(B, update, context, notice=_t(
        B, lang, f"استعدت إعدادات حماية {restored} قناة.",
        f"Restored protection settings for {restored} channels."))


# ------------------------------------------------ unified schedule
async def show_unified(B, update, context):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    docs = {c["id"] for c in accessible_channels(B, uid)
            if channel_can(B, c, uid, "schedule")}
    posts = [p for p in B.store.list("posts")
             if p.get("channel_doc") in docs
             and p.get("status") == "pending"]
    posts.sort(key=lambda p: p.get("scheduled_at") or "")
    lines = [_t(B, lang,
                f"الجدول الموحد لكل قنواتك: {len(posts)} مجدول",
                f"Unified schedule: {len(posts)} pending")]
    for post in posts[:30]:
        lines.append(
            f"- {str(post.get('scheduled_at'))[:16].replace('T', ' ')}"
            f" | {post.get('channel_title')} | "
            f"{(post.get('caption') or '')[:40]}")
    await B.render(update, context, "\n".join(lines),
                   reply_markup=InlineKeyboardMarkup(
                       [_back(B, lang, "jb:protection")]))


# ------------------------------------------- owner emergency stop
async def owner_emergency_preview(B, update, context, kind, target):
    if B.user_role(update.effective_user.id) != "owner":
        await B.deny(update, context)
        return
    import secrets as _secrets
    _tok=_secrets.token_hex(4)
    context.user_data["jb_emergency"] = {"kind": kind,
                                        "target": target, "token": _tok,
                                        "expires": core.iso(datetime.now(timezone.utc)+timedelta(minutes=10))}
    rows = [[_btn("تأكيد الإيقاف الطارئ", f"jb:emergency_do:{_tok}")],
            _back(B, "ar", "owner_dash")]
    label = "قناة" if kind == "channel" else "مستخدم"
    await B.render(update, context,
                   f"معاينة تدخل طارئ: إيقاف {label} {target} عن "
                   "النشر في البوت. ما ينحذف شيء، وينسجل الإجراء.",
                   reply_markup=InlineKeyboardMarkup(rows))


async def owner_emergency_do(B, update, context, token=""):
    uid = update.effective_user.id
    if B.user_role(uid) != "owner":
        await B.deny(update, context)
        return
    pending = context.user_data.pop("jb_emergency", {}) or {}
    if not pending.get("token") or token != pending.get("token") or (core.parse_iso(pending.get("expires")) or datetime.now(timezone.utc)) < datetime.now(timezone.utc):
        await B.render(update, context, "هذا التأكيد قديم، ما نفذت شيئًا.", reply_markup=InlineKeyboardMarkup([_back(B, "ar", "owner_dash")])); return
    kind, target = pending.get("kind"), pending.get("target")
    if kind == "channel":
        for ch in canonical_channels(B):
            if str(ch["chat_id"]) == str(target) \
                    or ch["id"] == target:
                ch["paused"] = True
                ch["emergency_stopped"] = True
                B.store.put("channels", ch["id"], ch)
                await log_staff_notify(
                    B, context.bot, ch, uid, "تدخل طارئ",
                    "أوقف مالك البوت القناة")
    elif kind == "user":
        doc = B.store.get("users", str(target)) or {
            "id": str(target), "user_id": int(target)}
        doc["banned"] = True
        doc["emergency_stopped_user"] = True
        B.store.put("users", str(target), doc)
        B.store.put("owner_log", core.new_id("olog_"), {
            "id": core.new_id("olog_"), "action": "emergency_ban",
            "target": target, "by": uid, "at": _now()})
    await B.render(update, context,
                   "نفذت الإيقاف الطارئ وسجلته.",
                   reply_markup=InlineKeyboardMarkup(
                       [_back(B, "ar", "owner_dash")]))


# ------------------------------------------------ extra callbacks
CHANNEL_ONLY_HEADS = frozenset({
    "ads_market", "ads_offer", "ads_browse", "ads_buy",
    "ads_approve", "ads_reject", "audience", "ad_exchange",
    "ad_exchange_approve", "giveaway", "giveaway_draw",
    "public_page", "competitor_set"})


async def on_callback_extra(B, update, context, data):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    parts = data.split(":")
    head = parts[1] if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""
    arg2 = parts[3] if len(parts) > 3 else ""
    if not await _sensitive_callback_ok(
            B, getattr(context, "bot", None), uid, head, arg):
        await show_hub(B, update, context, notice=_t(
            B, lang,
            "ما قدرت أؤكد إشرافيتك الفعلية في القناة، فما نفذت "
            "الإجراء. إذا رجعت مشرفًا بصلاحية نشر أعد المحاولة.",
            "Your real adminship could not be confirmed, so "
            "nothing ran. Retry once you are an admin with "
            "posting permission again."))
        return True
    if head in CHANNEL_ONLY_HEADS:
        _target = canonical_channel(B, arg)
        if _target is not None and is_group_doc(_target):
            await show_dashboard(B, update, context, _target["id"],
                                 notice=_t(
                B, lang,
                "ذي ميزة قنوات، ما تناسب المجموعة.",
                "That is a channel feature; it does not fit "
                "a group."))
            return True
    if head == "protection":
        await show_protection_home(B, update, context)
    elif head == "inspect_pick":
        await show_inspect(B, update, context)
    elif head == "inspect":
        await show_inspect(B, update, context, arg)
    elif head == "recheck":
        ch = canonical_channel(B, arg)
        if ch and channel_rank(B, ch, uid) is not None:
            await recheck_channel_access(B, context.bot, ch)
            await B.channel_detail(update, context, ch["id"])
        else:
            await show_hub(B, update, context)
    elif head == "staff_board":
        await show_staff_board(B, update, context)
    elif head == "tasks":
        await show_tasks(B, update, context)
    elif head == "task_add":
        context.user_data["state"] = "jb_task_add"
        await B.render(update, context, _t(
            B, lang,
            "اكتب المهمة بصيغة: العنوان | رقم العضو | عدد الأيام. "
            "مثال: مراجعة المجدولة | 123456 | 2",
            "Write: title | member ID | days. Example: review "
            "schedule | 123456 | 2"),
            reply_markup=InlineKeyboardMarkup(
                [_back(B, lang, "jb:tasks")]))
    elif head == "task_done":
        task = B.store.get("staff_tasks", arg)
        if task and (task.get("owner_id") == uid
                     or task.get("assignee") == uid):
            task["status"] = "done"
            task["done_at"] = _now()
            B.store.put("staff_tasks", arg, task)
        await show_tasks(B, update, context)
    elif head == "unified":
        await show_unified(B, update, context)
    elif head == "prot_backup":
        await protection_backup(B, update, context)
    elif head == "prot_restore":
        await protection_restore(B, update, context)
    elif head == "bulk_delete_do":
        await bulk_delete_person_do(B, update, context, arg)
    elif head == "words":
        ch = canonical_channel(B, arg)
        if not _moderate_ok(B, ch, uid) or arg2 not in ("banned_words",
                                  "competitor_usernames"):
            await show_hub(B, update, context)
            return True
        entries = ch.get(arg2) or []
        title = _t(B, lang,
                   "كلمات ممنوعة" if arg2 == "banned_words"
                   else "يوزرات منافسين",
                   "Banned words" if arg2 == "banned_words"
                   else "Competitor usernames")
        rows = [[_btn(_t(B, lang, f"حذف {e}", f"Remove {e}"),
                      f"jb:words_del:{arg}:{arg2}:{i}")]
                for i, e in enumerate(entries)]
        rows.append([_btn(_t(B, lang, "إضافة", "Add"),
                          f"jb:words_add:{arg}:{arg2}")])
        rows.append(_back(B, lang, f"jb:protect:{arg}"))
        await B.render(update, context,
                       title + "\n\n" + ("\n".join(
                           f"- {e}" for e in entries) or _t(
                               B, lang, "فاضية.", "Empty."))
                       + _t(B, lang,
                            "\n\nأي تعليق في مجموعة النقاش فيه "
                            "وحدة منها ينحذف تلقائيًا إذا البوت "
                            "مشرف في المجموعة.",
                            "\n\nAny discussion comment containing "
                            "one is deleted automatically when "
                            "the bot is a group admin."),
                       reply_markup=InlineKeyboardMarkup(rows))
    elif head == "words_add":
        if not _moderate_ok(B, canonical_channel(B, arg), uid):
            await show_hub(B, update, context)
            return True
        context.user_data.update({"state": "jb_words_add",
                                  "jb_channel": arg,
                                  "jb_field": arg2})
        await B.render(update, context, _t(
            B, lang, "اكتب الكلمة أو اليوزر، كل واحد في سطر.",
            "Write the word or username, one per line."),
            reply_markup=InlineKeyboardMarkup(
                [_back(B, lang, f"jb:words:{arg}:{arg2}")]))
    elif head == "words_del":
        ch = canonical_channel(B, arg)
        index = _cb_int(parts[4], -1) if len(parts) > 4 else -1
        if _moderate_ok(B, ch, uid) and arg2 in ("banned_words", "competitor_usernames"):
            entries = list(ch.get(arg2) or [])
            if 0 <= index < len(entries):
                entries.pop(index)
                ch[arg2] = entries
                B.store.put("channels", ch["id"], ch)
        await on_callback_extra(B, update, context,
                                f"jb:words:{arg}:{arg2}")


    elif head == "word_packs":
        ch = canonical_channel(B, arg)
        if not _moderate_ok(B, ch, uid):
            await show_hub(B, update, context)
            return
        active = set(_safe_list(ch.get("word_packs")))
        rows = [[_btn(_t(B, lang, ar, en) + ": "
                      + _t(B, lang, "مفعّلة" if key in active
                           else "معطّلة",
                           "On" if key in active else "Off"),
                      f"jb:word_pack_toggle:{arg}:{key}")]
                for key, (ar, en, _w) in WORD_PACKS.items()]
        rows.append(_back(B, lang, f"jb:protect_adv:{arg}"))
        await B.render(update, context, _t(
            B, lang,
            "حزم كلمات ممنوعة جاهزة يختارها صاحب المجموعة: سبام، "
            "احتيال، ألفاظ. تفعيل الحزمة يضيف كلماتها لقائمتك، "
            "وإيقافها يحذف كلماتها فقط.",
            "Ready banned-word packs the group owner picks: spam, "
            "scam, profanity. Enabling adds its words to your "
            "list; disabling removes only its words."),
            reply_markup=InlineKeyboardMarkup(rows))
    elif head == "word_pack_toggle":
        ch = canonical_channel(B, arg)
        if _moderate_ok(B, ch, uid) and arg2 in WORD_PACKS:
            ok, gate_msg = protection_gate(
                B, ch.get("added_by"), "word_packs", ch)
            if not ok:
                await show_protect_adv(B, update, context, arg,
                                       notice=gate_msg)
                return
            active = set(_safe_list(ch.get("word_packs")))
            words = list(ch.get("banned_words") or [])
            pack_words = WORD_PACKS[arg2][2]
            if arg2 in active:
                active.discard(arg2)
                words = [w for w in words if w not in pack_words]
            else:
                active.add(arg2)
                words += [w for w in pack_words if w not in words]
                ch["protection_on"] = True
            ch["word_packs"] = sorted(active)
            ch["banned_words"] = words[-200:]
            B.store.put("channels", ch["id"], ch)
            await on_callback(B, update, context,
                              f"jb:word_packs:{arg}")
        else:
            await show_hub(B, update, context)
    elif head == "readonly_set":
        ch = canonical_channel(B, arg)
        if not _moderate_ok(B, ch, uid):
            await show_hub(B, update, context)
            return
        context.user_data.update({"state": "jb_readonly",
                                  "jb_channel": arg})
        await B.render(update, context, _t(
            B, lang,
            "اكتب ساعة البدء والانتهاء بتوقيت السعودية، مثل: "
            "23 7 لقفل الكلام من 11 مساءً إلى 7 صباحًا يوميًا. "
            "اكتب 0 0 للإلغاء.",
            "Write start and end hour Saudi time, e.g. 23 7 to "
            "lock speaking 11pm-7am daily. Write 0 0 to cancel."),
            reply_markup=InlineKeyboardMarkup(
                [_back(B, lang, f"jb:protect_adv:{arg}")]))
    elif head == "raid_on":
        ch = canonical_channel(B, arg)
        if _moderate_ok(B, ch, uid):
            ch["raid_mode"] = True
            ch["protection_on"] = True
            B.store.put("channels", ch["id"], ch)
            await _send(B, context.bot, update.effective_chat.id,
                        _t(B, lang,
                           "فعّلت وضع الهجوم. فكّه من /protection "
                           "متى هدأت المجموعة.",
                           "Raid mode on. Lift it from /protection "
                           "when the group calms down."))
        else:
            await show_hub(B, update, context)

    elif head == "dashboard_pick":
        await show_dashboard(B, update, context)
    elif head == "dashboard":
        await show_dashboard(B, update, context, arg)
    elif head == "calendar":
        await show_calendar(B, update, context, arg)
    elif head == "archive":
        await show_archive(B, update, context, arg)
    elif head == "archive_search":
        context.user_data.update({"state": "jb_archive_search",
                                  "jb_channel": arg})
        await B.render(update, context, _t(
            B, lang, "اكتب كلمة البحث في أرشيف المنشورات.",
            "Write a search word for the post archive."),
            reply_markup=InlineKeyboardMarkup(
                [_back(B, lang, f"jb:archive:{arg}")]))
    elif head in ("archive_repost", "archive_edit"):
        post = B.store.get("posts", arg)
        ch = canonical_channel(B, post.get("channel_doc")) if post \
            else None
        if not post or not ch or not channel_can(
                B, ch, uid, "schedule"):
            await show_hub(B, update, context)
            return
        if head == "archive_edit":
            context.user_data.update({"state": "jb_archive_edit",
                                      "jb_post": arg})
            await B.render(update, context, _t(
                B, lang,
                "اكتب النص الجديد للمنشور. ينشأ منشور مجدول "
                "جديد غدًا بنفس الوقت، والأصلي يبقى.",
                "Write the new text. A new post is scheduled "
                "tomorrow at the same time; the original stays."),
                reply_markup=InlineKeyboardMarkup(
                    [_back(B, lang, f"jb:archive:{ch['id']}")]))
            return
        import uuid as _uuid
        when = datetime.now(timezone.utc) + timedelta(days=1)
        new_post = dict(post)
        new_post.update({
            "id": _uuid.uuid4().hex, "status": "pending",
            "scheduled_at": core.iso(when), "created_by": uid,
            "attempts": 0, "next_retry_at": None})
        B.store.put("posts", new_post["id"], new_post)
        await show_archive(B, update, context, ch["id"])
    elif head == "copy_settings":
        ch = canonical_channel(B, arg)
        if not ch or not channel_can(B, ch, uid, "manage_channels"):
            await show_hub(B, update, context)
            return
        targets = [c for c in own_channels(B, uid)
                   if c["id"] != arg]
        rows = [[_btn(c.get("title") or "قناة",
                      f"jb:copy_preview:{arg}:{c['id']}")]
                for c in targets]
        rows.append(_back(B, lang, f"jb:dashboard:{arg}"))
        await B.render(update, context, _t(
            B, lang,
            "اختر القناة الهدف لنسخ إعدادات الحماية والقوالب "
            "والطاقم إليها. تظهر معاينة وتأكيد قبل أي تغيير، "
            "وإعدادات الهدف الحالية تُستبدل.",
            "Pick the target channel to copy protection, "
            "template and staff settings to. Preview and "
            "confirmation come first; target settings are "
            "replaced."),
            reply_markup=InlineKeyboardMarkup(rows))
    elif head == "copy_preview":
        src = canonical_channel(B, arg)
        dst = canonical_channel(B, arg2)
        if not src or not dst or src.get("added_by") != uid \
                or dst.get("added_by") != uid:
            await show_hub(B, update, context)
            return
        rows = [[_btn(_t(B, lang, "تأكيد النسخ", "Confirm copy"),
                      f"jb:copy_do:{arg}:{arg2}")],
                [_btn(_t(B, lang, "إلغاء", "Cancel"),
                      f"jb:dashboard:{arg}")]]
        await B.render(update, context, _t(
            B, lang,
            f"معاينة: نسخ إعدادات {src.get('title')} إلى "
            f"{dst.get('title')}: حماية وقوالب وطاقم "
            f"({len(staff_of(src))} عضوًا). منشورات الهدف "
            "ومشتركوه لا يتأثرون.",
            f"Preview: copy {src.get('title')} settings to "
            f"{dst.get('title')}: protection, templates and "
            f"staff ({len(staff_of(src))} members). Target "
            "posts and subscribers are untouched."),
            reply_markup=InlineKeyboardMarkup(rows))
    elif head == "copy_do":
        src = canonical_channel(B, arg)
        dst = canonical_channel(B, arg2)
        if not src or not dst or src.get("added_by") != uid \
                or dst.get("added_by") != uid:
            await show_hub(B, update, context)
            return
        for key in COPYABLE_SETTINGS:
            if key in src:
                dst[key] = src[key]
        dst["staff"] = [dict(e) for e in staff_of(src)
                        if core.safe_int(e.get("user_id"))
                        != core.safe_int(dst.get("added_by"))]
        dst["protection_on"] = bool(src.get("protection_on"))
        B.store.put("channels", dst["id"], dst)
        await log_staff_notify(B, context.bot, dst, uid,
                               "نسخ إعدادات",
                               f"من {src.get('title')}")
        await show_dashboard(B, update, context, dst["id"],
                             notice=_t(B, lang, "نُسخت الإعدادات.",
                                       "Settings copied."))
    elif head == "export_channel":
        ch = canonical_channel(B, arg)
        if not ch or ch.get("added_by") != uid:
            await show_hub(B, update, context)
            return
        import io, json as _json
        safe = {k: v for k, v in ch.items()
                if not any(x in k.lower() for x in
                           ("token", "secret", "key", "password"))}
        payload = {"channel": safe,
                   "posts": channel_posts(B, ch),
                   "protection_log": [
                       d for d in B.store.list("protection_log")
                       if d.get("channel_doc") == ch["id"]],
                   "exported_at": _now()}
        try:
            await context.bot.send_document(
                update.effective_chat.id,
                io.BytesIO(_json.dumps(
                    payload, ensure_ascii=False, indent=1,
                    default=str).encode()),
                filename="channel-export.json")
        except TelegramError:
            pass
        await show_dashboard(B, update, context, arg)
    elif head == "smart_alerts_toggle":
        ch = canonical_channel(B, arg)
        if ch and channel_can(B, ch, uid, "manage_channels"):
            ch["smart_alerts"] = not ch.get("smart_alerts")
            B.store.put("channels", ch["id"], ch)
            await show_dashboard(B, update, context, arg)
        else:
            await show_hub(B, update, context)
    elif head == "drafts":
        await show_drafts(B, update, context)
    elif head == "draft_add":
        if not any(channel_can(B, c, uid, "schedule")
                   for c in accessible_channels(B, uid)):
            await show_hub(B, update, context)
            return True
        context.user_data["state"] = "jb_draft_add"
        await B.render(update, context, _t(
            B, lang,
            "اكتب نص المسودة المشتركة. تصل مسؤول قناتك "
            "للاعتماد قبل النشر.",
            "Write the shared draft text. It goes to your "
            "channel manager for approval before publishing."),
            reply_markup=InlineKeyboardMarkup(
                [_back(B, lang, "jb:drafts")]))
    elif head in ("draft_approve", "draft_reject"):
        draft = B.store.get("shared_drafts", arg)
        ch = canonical_channel(B, draft.get("channel_doc")) \
            if draft else None
        if not draft or not ch or not channel_can(
                B, ch, uid, "manage_channels") \
                or draft.get("status") not in (None, "pending"):
            await show_hub(B, update, context)
            return
        if head == "draft_approve":
            _left = B.posts_capacity_left(uid) \
                if hasattr(B, "posts_capacity_left") else None
            if _left is not None and _left < 1:
                await show_drafts(B, update, context)
                return
            post = {"id": f"draft_{draft['id']}",
                    "channel_doc": ch["id"],
                    "chat_id": ch.get("chat_id"),
                    "text": draft.get("text") or "",
                    "status": "pending",
                    "scheduled_at": core.iso(
                        datetime.now(timezone.utc)
                        + timedelta(minutes=5)),
                    "created_by": draft.get("created_by"),
                    "attempts": 0}
            B.store.put("posts", post["id"], post)
            draft["status"] = "approved"
        else:
            draft["status"] = "rejected"
        draft["decided_by"] = uid
        B.store.put("shared_drafts", draft["id"], draft)
        await show_drafts(B, update, context)

    elif head == "compare_channels":
        rows_data = compare_channels_rows(B, uid)
        lines = [_t(B, lang, "مقارنة قنواتك في جدول واحد",
                    "Your channels compared in one table"), "",
                 _t(B, lang,
                    "القناة | مشتركون | مجدول | منشور | محذوف حماية",
                    "Channel | subscribers | scheduled | "
                    "published | protection deletions")]
        for r in rows_data:
            lines.append(f"{r['title']} | {r['subscribers'] or '-'} "
                         f"| {r['pending']} | {r['published']} "
                         f"| {r['deleted']}")
        if not rows_data:
            lines.append(_t(B, lang, "لا قنوات بعد.",
                            "No channels yet."))
        await B.render(update, context, "\n".join(lines),
                       reply_markup=InlineKeyboardMarkup(
                           [_back(B, lang, "jb:hub")]))
    elif head == "best_time":
        ch = canonical_channel(B, arg)
        if not ch or channel_rank(B, ch, uid) is None:
            await show_hub(B, update, context)
            return
        ranked = best_posting_hours(channel_posts(B, ch))
        if ranked:
            lines = [_t(B, lang,
                        "أفضل أوقات النشر من مشاهداتك الفعلية "
                        "المسجلة بتوقيت السعودية:",
                        "Best posting times from your recorded "
                        "views, Saudi time:"), ""]
            lines += [f"- {hour}:00 | متوسط {avg:.0f} مشاهدة "
                      f"({count} منشورًا)"
                      for hour, avg, count in ranked[:5]]
        else:
            lines = [_t(B, lang,
                        "لا بيانات مشاهدات مسجلة بعد لهذه القناة، "
                        "فلا أخترع وقتًا. سجّل مشاهدات منشوراتك "
                        "من الإحصائيات ويرجع الحساب من بياناتك.",
                        "No recorded views yet for this channel, "
                        "so no invented time. Record post views "
                        "in statistics and this uses your data.")]
        await B.render(update, context, "\n".join(lines),
                       reply_markup=InlineKeyboardMarkup(
                           [_back(B, lang, f"jb:dashboard:{arg}")]))
    elif head == "smart_repost":
        ch = canonical_channel(B, arg)
        if not ch or not channel_can(B, ch, uid, "schedule"):
            await show_hub(B, update, context)
            return
        published = [p for p in channel_posts(B, ch)
                     if p.get("status") == "published"
                     and str(p.get("reactions") or "").isdigit()]
        published.sort(key=lambda p: int(p["reactions"]),
                       reverse=True)
        if not published:
            await show_dashboard(B, update, context, arg, notice=_t(
                B, lang,
                "لا منشور ناجح مسجل التفاعل بعد لإعادة نشره.",
                "No successful post with recorded reactions yet."))
            return
        best = published[0]
        context.user_data.update({"state": "jb_smart_repost",
                                  "jb_post": best["id"]})
        await B.render(update, context, _t(
            B, lang,
            "أنجح منشور مسجل:\n"
            + str(best.get("text") or best.get("caption") or "")[:500]
            + "\n\nاكتب صياغة جديدة له، أو اكتب «نفسه» "
              "لإعادة نشره كما هو بعد أسبوع. القرار لك.",
            "Your most successful recorded post:\n"
            + str(best.get("text") or best.get("caption") or "")[:500]
            + "\n\nWrite a fresh wording, or write \"same\" to "
              "repost as-is in a week. Your call."),
            reply_markup=InlineKeyboardMarkup(
                [_back(B, lang, f"jb:dashboard:{arg}")]))
    elif head == "monthly_goal":
        ch = canonical_channel(B, arg)
        if not ch or not channel_can(B, ch, uid, "manage_channels"):
            await show_hub(B, update, context)
            return
        context.user_data.update({"state": "jb_monthly_goal",
                                  "jb_channel": arg})
        await B.render(update, context, _t(
            B, lang,
            "اكتب هدف المنشورات ثم المشتركين شهريًا، مثل: "
            "30 1000. اكتب 0 0 للإلغاء. التقدم يظهر في لوحة "
            "القناة.",
            "Write monthly post then subscriber goal, e.g. "
            "30 1000. Write 0 0 to cancel. Progress shows on "
            "the dashboard."),
            reply_markup=InlineKeyboardMarkup(
                [_back(B, lang, f"jb:dashboard:{arg}")]))
    elif head in ("weekly_backup_toggle", "silence_toggle"):
        ch = canonical_channel(B, arg)
        if ch and channel_can(B, ch, uid, "manage_channels"):
            key = ("weekly_backup" if head == "weekly_backup_toggle"
                   else "silence_alert")
            ch[key] = not ch.get(key)
            B.store.put("channels", ch["id"], ch)
            await show_dashboard(B, update, context, arg)
        else:
            await show_hub(B, update, context)

    elif head == "adjust_cycle":
        ch = canonical_channel(B, arg)
        cycles = {"mass_mention_threshold": [3, 5, 10, 20],
                  "new_hourly_value": [3, 5, 10, 20],
                  "image_scan_cap": [5, 10, 20, 50],
                  "group_rate_limit_per_minute":
                      list(GROUP_FLOOD_CYCLE)}
        if _moderate_ok(B, ch, uid) and arg2 in cycles:
            values = cycles[arg2]
            current = group_flood_limit(ch) \
                if arg2 == "group_rate_limit_per_minute" \
                else _penalty_int(ch.get(arg2), values[1], 1, 200)
            nxt = values[(values.index(current) + 1) % len(values)] \
                if current in values else values[1]
            ch[arg2] = nxt
            B.store.put("channels", ch["id"], ch)
            await show_protect_adv(B, update, context, arg)
        else:
            await show_hub(B, update, context)

    elif head == "publish_plus":
        await show_publish_plus(B, update, context, arg)
    elif head == "pub_toggle":
        ch = canonical_channel(B, arg)
        if ch and channel_can(B, ch, uid, "manage_channels") \
                and arg2 in ("pin_on_publish", "paused",
                             "approval_before_publish"):
            ch[arg2] = not core.safe_bool(ch.get(arg2))
            B.store.put("channels", ch["id"], ch)
            await show_publish_plus(B, update, context, arg)
        else:
            await show_hub(B, update, context)
    elif head == "pub_cycle":
        ch = canonical_channel(B, arg)
        cycles = {"unpin_after_hours": [None, 6, 24, 72, 168],
                  "delete_after_hours": [None, 6, 24, 72, 168],
                  "poll_close_hours": [None, 6, 24, 72, 168],
                  "approval_minutes": [15, 30, 60, 180, 720],
                  "reminder_minutes": [15, 30, 60, 180, 720],
                  "welcome_delay_hours": [None, 1, 6, 24, 72],
                  "stagger_minutes": [5, 15, 30, 60, 180]}
        if ch and channel_can(B, ch, uid, "manage_channels") \
                and arg2 in cycles:
            values = cycles[arg2]
            current = ch.get(arg2)
            if current not in values:
                # Unset approval/reminder displays as 60: cycle
                # from there instead of staying unset forever.
                current = 60 if arg2 in (
                    "approval_minutes", "reminder_minutes") \
                    else values[0]
            nxt = values[(values.index(current) + 1) % len(values)]
            ch[arg2] = nxt
            B.store.put("channels", ch["id"], ch)
            await show_publish_plus(B, update, context, arg)
        else:
            await show_hub(B, update, context)
    elif head == "approval_default":
        ch = canonical_channel(B, arg)
        if ch and channel_can(B, ch, uid, "manage_channels"):
            ch["approval_default"] = (
                "hold" if ch.get("approval_default") == "publish"
                else "publish")
            B.store.put("channels", ch["id"], ch)
            await show_publish_plus(B, update, context, arg)
        else:
            await show_hub(B, update, context)
    elif head == "event_trigger":
        ch = canonical_channel(B, arg)
        if ch and channel_can(B, ch, uid, "manage_channels"):
            context.user_data.update(
                {"state": "jb_event_trigger", "jb_channel": arg})
            current = ch.get("event_trigger") or {}
            await B.render(update, context, _t(
                B, lang,
                "اكتب كلمة الحدث ونص النشر بصيغة: الكلمة | النص. "
                "إذا قالها عضو في مجموعة النقاش ينشر النص هناك. "
                "اكتب إيقاف للإلغاء."
                + (f"\nالحالي: {current.get('keyword')}"
                   if isinstance(current, dict)
                   and current.get("keyword") else ""),
                "Send: keyword | text to publish in the "
                "discussion group when a member says the keyword. "
                "Send off to cancel."),
                reply_markup=InlineKeyboardMarkup(
                    [_back(B, lang, f"jb:publish_plus:{arg}")]))
        else:
            await show_hub(B, update, context)
    elif head == "stagger_copy":
        ch = canonical_channel(B, arg)
        if not ch or not channel_can(
                B, ch, uid, "manage_channels"):
            await show_hub(B, update, context)
            return
        pending = [p for p in channel_posts(B, ch)
                   if p.get("status") == "pending"]
        pending.sort(key=lambda p: p.get("scheduled_at") or "")
        targets = [c for c in own_channels(
            B, ch.get("added_by")) if c["id"] != arg
            and channel_can(B, c, uid, "manage_channels")]
        if not pending or not targets:
            await show_publish_plus(
                B, update, context, arg, notice=_t(
                    B, lang,
                    "لا منشور مجدول أو لا قناة ثانية للنسخ إليها.",
                    "No scheduled post or no other channel."))
            return
        _left = B.posts_capacity_left(uid) \
            if hasattr(B, "posts_capacity_left") else None
        if _left is not None:
            targets = targets[:max(0, _left)]
            if not targets:
                await show_publish_plus(
                    B, update, context, arg, notice=_t(
                        B, lang,
                        "بلغت سعة منشورات خطتك، فما نسخت شيئًا.",
                        "Your plan post capacity is full; "
                        "nothing copied."))
                return
        import copy as _copy
        import uuid as _uuid
        source = pending[-1]
        base_when = core.parse_iso(source.get("scheduled_at")) \
            or datetime.now(timezone.utc)
        stagger = core.safe_int(ch.get("stagger_minutes"), 30) or 30
        made = 0
        for i, target in enumerate(targets, start=1):
            doc = _copy.deepcopy(source)
            doc.update({
                "id": _uuid.uuid4().hex,
                "channel_doc": target["id"],
                "channel_id": target.get("chat_id"),
                "channel_title": target.get("title") or "",
                "status": "pending", "approved": False,
                "approval_sent": False,
                "scheduled_at": core.iso(
                    base_when + timedelta(minutes=stagger * i)),
                "created_by": uid, "created_at": _now(),
                "attempts": 0})
            doc.pop("message_id", None)
            doc.pop("published_at", None)
            B.store.put("posts", doc["id"], doc)
            made += 1
        await show_publish_plus(
            B, update, context, arg, notice=_t(
                B, lang,
                f"نسخت أحدث مجدول إلى {made} قناة بفارق "
                f"{stagger} دقيقة بين كل قناة.",
                f"Copied the latest scheduled post to {made} "
                f"channels, {stagger} minutes apart."))
    elif head in ("approve_post", "hold_post"):
        post = B.store.get("posts", arg)
        ch = canonical_channel(
            B, (post or {}).get("channel_doc")) if post else None
        if not post or not ch or channel_rank(B, ch, uid) not in (
                "owner", "admin", "manager"):
            await show_hub(B, update, context)
            return
        if head == "approve_post":
            post["approved"] = True
            if post.get("status") == "held":
                post["status"] = "pending"
            note = _t(B, lang, "اعتمدت المنشور، بينشر في موعده.",
                      "Post approved; it will publish on time.")
        else:
            post["approved"] = False
            post["status"] = "held"
            note = _t(B, lang,
                      "أوقفت المنشور، ما بينشر حتى تعتمده.",
                      "Post held; it will not publish until "
                      "approved.")
        B.store.put("posts", post["id"], post)
        await B.render(update, context, note,
                       reply_markup=InlineKeyboardMarkup(
                           [_back(B, lang)]))
    elif head == "preview_post":
        ch = canonical_channel(B, arg)
        if not ch or not channel_can(B, ch, uid, "schedule"):
            await show_hub(B, update, context)
            return
        pending = [p for p in channel_posts(B, ch)
                   if p.get("status") == "pending"]
        pending.sort(key=lambda p: p.get("scheduled_at") or "")
        if not pending:
            await show_publish_plus(B, update, context, arg,
                                    notice=_t(
                B, lang, "لا منشور مجدول لمعاينته.",
                "No scheduled post to preview."))
            return
        post = pending[0]
        content = post.get("content") or {}
        text = content.get("text") or post.get("caption") or ""
        await _send(B, context.bot, update.effective_chat.id, _t(
            B, lang,
            f"معاينة كما سيظهر في {ch.get('title')} "
            f"({str(post.get('scheduled_at'))[:16]}):\n\n{text}",
            f"Preview as it will appear in {ch.get('title')} "
            f"({str(post.get('scheduled_at'))[:16]}):\n\n{text}"))
        await show_publish_plus(B, update, context, arg)
    elif head == "auto_translate":
        ch = canonical_channel(B, arg)
        if not ch or ch.get("added_by") != uid:
            await show_hub(B, update, context)
            return
        targets = [c for c in own_channels(B, uid)
                   if c["id"] != arg]
        rows = [[_btn(c.get("title") or "قناة",
                      f"jb:auto_translate_set:{arg}:{c['id']}")]
                for c in targets]
        rows.append([_btn(_t(B, lang, "إيقاف الترجمة التلقائية",
                             "Turn auto-translate off"),
                          f"jb:auto_translate_set:{arg}:off")])
        rows.append(_back(B, lang, f"jb:publish_plus:{arg}"))
        await B.render(update, context, _t(
            B, lang,
            "اختر قناة ثانية تُترجم لها منشورات هذه القناة "
            "النصية تلقائيًا عند النشر. كل فحص ترجمة أمر كتابي "
            "واحد، وتقدر توقفها متى شئت.",
            "Pick a second channel your text posts auto-translate "
            "to on publish. One written command per translation; "
            "turn it off any time."),
            reply_markup=InlineKeyboardMarkup(rows))
    elif head == "auto_translate_set":
        ch = canonical_channel(B, arg)
        if ch and ch.get("added_by") == uid:
            if arg2 == "off":
                ch["auto_translate_channel"] = None
            else:
                target = canonical_channel(B, arg2)
                if target and target.get("added_by") == uid:
                    ch["auto_translate_channel"] = arg2
                    ch["auto_translate_lang"] = "en"
            B.store.put("channels", ch["id"], ch)
            await show_publish_plus(B, update, context, arg)
        else:
            await show_hub(B, update, context)
    elif head == "seasonal_templates":
        ch = canonical_channel(B, arg)
        if not ch or not channel_can(B, ch, uid, "manage_channels"):
            await show_hub(B, update, context)
            return
        rows = [[_btn(_t(B, lang, ar, en),
                      f"jb:seasonal_add:{arg}:{key}")]
                for key, (ar, en, _t2) in SEASONAL_TEMPLATES.items()]
        rows.append(_back(B, lang, f"jb:publish_plus:{arg}"))
        await B.render(update, context, _t(
            B, lang,
            "قوالب موسمية جاهزة تنضاف لقوالب قناتك وتعدّلها "
            "متى شئت. المحتوى الموسمي الكامل بأمر كتابي موجود "
            "من قبل.",
            "Ready seasonal templates added to your channel "
            "templates, editable any time. Full seasonal packs "
            "by written command already exist."),
            reply_markup=InlineKeyboardMarkup(rows))
    elif head == "seasonal_add":
        ch = canonical_channel(B, arg)
        if ch and arg2 in SEASONAL_TEMPLATES and channel_can(
                B, ch, uid, "manage_channels"):
            import uuid as _uuid
            ar, en, template = SEASONAL_TEMPLATES[arg2]
            doc = {"id": _uuid.uuid4().hex, "channel_doc": arg,
                   "name": ar, "text": template,
                   "created_by": uid, "at": _now()}
            B.store.put("templates", doc["id"], doc)
            await show_publish_plus(B, update, context, arg,
                                    notice=_t(
                B, lang, f"أضفت قالب {ar}.",
                f"Added {en} template."))
        else:
            await show_hub(B, update, context)


    elif head in ("door_publish", "door_protect", "door_manage"):
        await show_door(B, update, context,
                        head.split("_", 1)[1], arg)
    elif head == "ads_market":
        import ads_market
        ch = canonical_channel(B, arg)
        if not ch or channel_rank(B, ch, uid) is None:
            await show_hub(B, update, context)
            return
        offer = ch.get("ad_offer") or {}
        balance = (B.store.get("ad_balances", str(uid)) or {}).get(
            "balance", 0)
        rows = [
            [_btn(_t(B, lang, "عرض قناتي للإعلانات: ",
                     "Offer my channel for ads: ")
                  + _t(B, lang, "مفعّل" if offer.get("enabled")
                       else "معطّل",
                       "On" if offer.get("enabled") else "Off"),
                  f"jb:ads_offer:{arg}"),
             _btn(_t(B, lang, "تصفح قنوات للإعلان",
                     "Browse channels to advertise"),
                  f"jb:ads_browse:{arg}")],
            _back(B, lang, f"jb:dashboard:{arg}"),
        ]
        await B.render(update, context, _t(
            B, lang,
            f"سوق إعلانات مضمون: الدفع بالنجوم محجوز عند البوت "
            f"ولا يصل صاحب القناة إلا بعد إتمام المدة والتحقق "
            f"من بقاء الإعلان ظاهرًا. نسبة البوت 10% بشفافية، "
            f"وحصة صاحب القناة 90%. رفض صاحب القناة قبل الدفع "
            f"بلا أي خصم. حذف مبكر يعني ردًا نسبيًا تلقائيًا. "
            f"لا دفع خارج النجوم. رصيدك داخل البوت: {balance} "
            "نجمة، ويطلب سحبه من الدعم.\n"
            + ads_market.payout_notice(),
            f"Guaranteed ad marketplace: Stars are held by the "
            f"bot and reach the channel owner only after the "
            f"full period with visibility verified. Bot fee "
            f"10% transparently, owner share 90%. Owner "
            f"rejection before payment costs nothing. Early "
            f"deletion refunds proportionally. Stars only. "
            f"Your in-bot balance: {balance} Stars.\n"
            + ads_market.payout_notice(lang="en")),
            reply_markup=InlineKeyboardMarkup(rows))
    elif head == "ads_offer":
        import ads_market
        ch = canonical_channel(B, arg)
        if not ch or ch.get("added_by") != uid:
            await show_hub(B, update, context)
            return
        context.user_data.update({"state": "jb_ads_offer",
                                  "jb_channel": arg})
        await B.render(update, context, _t(
            B, lang,
            "اكتب السعر بالنجوم والمدة بالأيام وأنواع الإعلانات "
            "المقبولة، مثل: 100 3 تقنية وتعليم. أو اكتب إيقاف "
            "لإيقاف العرض متى شئت. حصتك 90% بعد إتمام المدة "
            "والتحقق، ونسبة البوت 10%.\n"
            + ads_market.payout_notice(),
            "Write price in Stars, days, and accepted ad types, "
            "e.g. 100 3 tech and education. Or write off to "
            "stop anytime. Your share is 90% after the full "
            "verified period; bot fee 10%.\n"
            + ads_market.payout_notice(lang="en")),
            reply_markup=InlineKeyboardMarkup(
                [_back(B, lang, f"jb:ads_market:{arg}")]))
    elif head == "ads_browse":
        # Paginated: at most ADS_BROWSE_PAGE_SIZE offer buttons
        # per screen however many channels list offers, so the
        # keyboard can never blow past Telegram's limits.
        offers = []
        for other in canonical_channels(B):
            valid = _valid_ad_offer(other.get("ad_offer"))
            if valid and other.get("added_by") != uid:
                offers.append((other, valid[0], valid[1]))
        offers.sort(key=lambda item: (
            str(item[0].get("title") or "").lower(),
            str(item[0].get("id") or "")))
        pages = max(1, (len(offers) + ADS_BROWSE_PAGE_SIZE - 1)
                    // ADS_BROWSE_PAGE_SIZE)
        page = _cb_int(arg2, 0)
        page = min(max(page, 0), pages - 1)
        start = page * ADS_BROWSE_PAGE_SIZE
        rows = [[_btn(
            f"{other.get('title')} - {price} نجمة / {days} أيام",
            f"jb:ads_buy:{other['id']}")]
            for other, price, days in offers[
                start:start + ADS_BROWSE_PAGE_SIZE]]
        nav = []
        if page > 0:
            nav.append(_btn(_t(B, lang, "السابق", "Previous"),
                            f"jb:ads_browse:{arg}:{page - 1}"))
        if page < pages - 1:
            nav.append(_btn(_t(B, lang, "التالي", "Next"),
                            f"jb:ads_browse:{arg}:{page + 1}"))
        if nav:
            rows.append(nav)
        rows.append(_back(B, lang, f"jb:ads_market:{arg}"))
        await B.render(update, context, _t(
            B, lang,
            "قنوات تعرض إعلانات مضمونة. السعر والمدة ونسبة "
            "البوت 10% واضحة قبل الدفع، وصاحب القناة يوافق "
            f"على إعلانك قبل أي دفع.\nالصفحة {page + 1} من "
            f"{pages} | العروض: {len(offers)}",
            "Channels offering guaranteed ads. Price, period "
            "and the 10% bot fee are clear before payment, and "
            "the owner approves your ad before any payment.\n"
            f"Page {page + 1} of {pages} | offers: "
            f"{len(offers)}"),
            reply_markup=InlineKeyboardMarkup(rows))
    elif head == "ads_buy":
        ch = canonical_channel(B, arg)
        offer = (ch or {}).get("ad_offer") or {}
        if not ch or not _valid_ad_offer(offer):
            await show_hub(B, update, context)
            return
        context.user_data.update({"state": "jb_ads_buy",
                                  "jb_channel": arg})
        await B.render(update, context, _t(
            B, lang,
            f"اكتب نص إعلانك لقناة {ch.get('title')}. السعر "
            f"{offer.get('price')} نجمة لمدة {offer.get('days')} "
            "أيام، نسبة البوت 10% وحصة صاحب القناة 90%. لا "
            "تدفع إلا بعد موافقة صاحب القناة، والمبلغ محجوز "
            "حتى إتمام المدة والتحقق. إعلانات الاحتيال "
            "والروابط المختصرة مرفوضة.",
            f"Write your ad text for {ch.get('title')}. Price "
            f"{offer.get('price')} Stars for "
            f"{offer.get('days')} days, bot fee 10%, owner "
            "90%. Pay only after owner approval; funds are "
            "held until the verified full period. Scam ads "
            "and short links are rejected."),
            reply_markup=InlineKeyboardMarkup([_back(B, lang,
                                                     "jb:hub")]))
    elif head in ("ads_approve", "ads_reject"):
        import ads_market
        deal = B.store.get("ad_deals", arg)
        if not deal:
            await show_hub(B, update, context)
            return
        try:
            deal = ads_market.owner_decide(
                deal, uid, head == "ads_approve")
        except ValueError:
            await show_hub(B, update, context)
            return
        B.store.put("ad_deals", deal["id"], deal)
        if head == "ads_approve":
            from telegram import LabeledPrice
            await context.bot.send_invoice(
                chat_id=deal["advertiser"],
                title="إعلان مضمون",
                description=f"{deal['channel_title']} لمدة "
                            f"{deal['days']} أيام. نسبة البوت "
                            "10% والمبلغ محجوز حتى إتمام المدة "
                            "والتحقق.",
                payload=core.sign_invoice_payload(
                    f"admarket:{deal['id']}:"
                    f"{deal['advertiser']}:{deal['amount']}"),
                currency="XTR",
                prices=[LabeledPrice("إعلان مضمون",
                                     int(deal["amount"]))])
            await _send(B, context.bot, update.effective_chat.id,
                        "وافقت، وأرسلت فاتورة النجوم للمعلن.")
        else:
            await _send(B, context.bot, deal["advertiser"],
                        "رفض صاحب القناة إعلانك قبل الدفع، ولا "
                        "خصم عليك.")
            await _send(B, context.bot, update.effective_chat.id,
                        "رفضت الإعلان بلا أي خصم على المعلن.")
    elif head == "audience":
        await show_audience(B, update, context, arg)
    elif head == "ad_exchange":
        ch = canonical_channel(B, arg)
        if not ch or ch.get("added_by") != uid:
            await show_hub(B, update, context)
            return
        context.user_data.update({"state": "jb_ad_exchange",
                                  "jb_channel": arg})
        await B.render(update, context, _t(
            B, lang,
            "اكتب يوزر القناة الشريكة ومدة الإعلان بالأيام، مثل: "
            "@partner 3. يصل صاحبها طلب موافقة إن كان يستخدم "
            "البوت، ولا ينشر شيء إلا بموافقة الطرفين، ويحذف "
            "الإعلان بعد المدة المتفق عليها.",
            "Write partner channel username and ad days, e.g. "
            "@partner 3. Its owner gets an approval request if "
            "they use the bot; nothing publishes without both "
            "sides agreeing, and the ad deletes after the "
            "agreed period."),
            reply_markup=InlineKeyboardMarkup(
                [_back(B, lang, f"jb:audience:{arg}")]))
    elif head == "ad_exchange_approve":
        doc = B.store.get("ad_exchanges", arg)
        if not doc or doc.get("partner_owner") != uid \
                or doc.get("status") != "pending":
            await show_hub(B, update, context)
            return
        doc["status"] = "approved"
        B.store.put("ad_exchanges", arg, doc)
        for src_id, dst_id in ((doc["channel_doc"],
                                doc["partner_doc"]),
                               (doc["partner_doc"],
                                doc["channel_doc"])):
            src = canonical_channel(B, src_id)
            dst = canonical_channel(B, dst_id)
            if src and dst:
                import uuid as _uuid
                post = {"id": _uuid.uuid4().hex,
                        "channel_doc": dst["id"],
                        "chat_id": dst.get("chat_id"),
                        "content": {"type": "text", "text":
                            f"قناة تستحق المتابعة: "
                            f"{src.get('title')} "
                            f"{src.get('username') or ''}"},
                        "status": "pending",
                        "scheduled_at": core.iso(
                            datetime.now(timezone.utc)
                            + timedelta(minutes=5)),
                        "delete_after_hours":
                            int(doc.get("days") or 3) * 24,
                        "created_by": dst.get("added_by"),
                        "attempts": 0}
                B.store.put("posts", post["id"], post)
        await _send(B, context.bot, update.effective_chat.id, _t(
            B, lang, "وافقت على التبادل الإعلاني وجدولته للطرفين.",
            "Ad exchange approved and scheduled for both sides."))
    elif head == "giveaway":
        ch = canonical_channel(B, arg)
        if not ch or not channel_can(B, ch, uid, "manage_channels"):
            await show_hub(B, update, context)
            return
        context.user_data.update({"state": "jb_giveaway",
                                  "jb_channel": arg})
        await B.render(update, context, _t(
            B, lang,
            "اكتب الجائزة ومدة المشاركة بالأيام، مثل: اشتراك "
            "شهر 3. ينشر منشور هدية بزر مشاركة، والسحب موثق "
            "من المشاركين، والجائزة تسلمها بنفسك؛ البوت لا "
            "يدفع تلقائيًا.",
            "Write prize and entry days, e.g. one month sub 3. "
            "A giveaway post with a join button publishes, the "
            "draw is documented, and you deliver the prize; "
            "the bot never pays automatically."),
            reply_markup=InlineKeyboardMarkup(
                [_back(B, lang, f"jb:audience:{arg}")]))
    elif head == "giveaway_join":
        doc = B.store.get("giveaways", arg)
        started = core.parse_iso((doc or {}).get("at"))
        expired = bool(started and datetime.now(timezone.utc)
                       > started + timedelta(
                           days=core.safe_int(
                               (doc or {}).get("days"), 1) or 1))
        if doc and doc.get("status") == "open" and expired:
            doc["status"] = "closed"
            B.store.put("giveaways", arg, doc)
            await _send(B, context.bot, update.effective_chat.id,
                        _t(B, lang, "انتهت مدة المشاركة في الهدية.",
                           "Giveaway entry has ended."))
        elif doc and doc.get("status") == "open":
            people = list(doc.get("participants") or [])
            if uid not in people:
                people.append(uid)
                doc["participants"] = people[-5000:]
                B.store.put("giveaways", arg, doc)
            await _send(B, context.bot, update.effective_chat.id,
                        _t(B, lang, "تم تسجيل مشاركتك في الهدية.",
                           "You are entered in the giveaway."))
    elif head == "giveaway_draw":
        doc = B.store.get("giveaways", arg)
        ch = canonical_channel(B, doc.get("channel_doc")) if doc \
            else None
        if not doc or not ch or ch.get("added_by") != uid:
            await show_hub(B, update, context)
            return
        if doc.get("status") != "open":
            await show_audience(B, update, context, ch["id"],
                                notice=_t(
                B, lang, "سُحبت هذه الهدية من قبل، ولا إعادة سحب.",
                "This giveaway was already drawn."))
            return
        people = list(doc.get("participants") or [])
        if not people:
            await show_audience(B, update, context, ch["id"],
                                notice=_t(
                B, lang, "لا مشاركين بعد.",
                "No participants yet."))
            return
        import hashlib, json as _json, secrets as _secrets
        winner = _secrets.choice(people)
        doc.update({"status": "drawn", "winner": winner,
                    "draw_record": {
                        "participants_hash": hashlib.sha256(
                            _json.dumps(sorted(map(str, people)))
                            .encode()).hexdigest(),
                        "participants_count": len(people),
                        "method": "secrets.choice"}})
        B.store.put("giveaways", arg, doc)
        await _send(B, context.bot, ch.get("chat_id"),
                    f"فائز الهدية في {ch.get('title')}: {winner}\n"
                    f"الجائزة: {doc.get('prize')}\n"
                    f"عدد المشاركين: {len(people)}")
        await show_audience(B, update, context, ch["id"])
    elif head == "comment_analysis":
        ch = canonical_channel(B, arg)
        if not ch or channel_rank(B, ch, uid) is None:
            await show_hub(B, update, context)
            return
        samples = []
        for doc in B.store.list("comments"):
            if doc.get("chat_id") == ch.get("chat_id"):
                samples += list(doc.get("samples") or [])
        result = comment_topics(samples[-200:])
        lines = [_t(B, lang,
                    f"تحليل تعليقات {ch.get('title')} من "
                    f"{result['total']} تعليقًا مرصودًا، بلا "
                    "تكلفة أوامر كتابية:",
                    f"Comment analysis for {ch.get('title')} "
                    f"from {result['total']} tracked comments, "
                    "no written-command cost:"), "",
                 _t(B, lang, "أكثر المواضيع طلبًا:",
                    "Most requested topics:")]
        lines += [f"- {w}: {c}" for w, c in result["topics"]] or [
            _t(B, lang, "لا تعليقات مرصودة بعد؛ لازم البوت "
               "مشرف في مجموعة النقاش.",
               "No tracked comments yet; the bot must be admin "
               "in the discussion group.")]
        lines.append(_t(
            B, lang,
            f"النبرة: إيجابية {result['positive']} | سلبية "
            f"{result['negative']}",
            f"Tone: positive {result['positive']} | negative "
            f"{result['negative']}"))
        await B.render(update, context, "\n".join(lines),
                       reply_markup=InlineKeyboardMarkup(
                           [_back(B, lang, f"jb:audience:{arg}")]))
    elif head == "satisfaction":
        ch = canonical_channel(B, arg)
        if not ch or not channel_can(B, ch, uid, "manage_channels"):
            await show_hub(B, update, context)
            return
        rows = [[_btn(_t(B, lang, "نشر استبيان رضا الآن",
                         "Publish satisfaction survey now"),
                      f"jb:satisfaction_send:{arg}")],
                [_btn(_t(B, lang, "استبيان دوري شهري: ",
                         "Monthly survey: ")
                      + _t(B, lang,
                           "مفعّل" if ch.get("satisfaction_monthly")
                           else "معطّل",
                           "On" if ch.get("satisfaction_monthly")
                           else "Off"),
                      f"jb:satisfaction_toggle:{arg}")],
                _back(B, lang, f"jb:audience:{arg}")]
        await B.render(update, context, _t(
            B, lang,
            "استبيان رضا الجمهور: سؤال دوري باستطلاع تلجرام، "
            "ونتائجه من استطلاع القناة نفسه. تقدر تنشره الآن "
            "أو تفعّله شهريًا أو توقفه.",
            "Audience satisfaction survey: a periodic Telegram "
            "poll; results live on the channel poll itself. "
            "Send now, enable monthly, or turn it off."),
            reply_markup=InlineKeyboardMarkup(rows))
    elif head == "satisfaction_toggle":
        ch = canonical_channel(B, arg)
        if ch and channel_can(B, ch, uid, "manage_channels"):
            ch["satisfaction_monthly"] = not ch.get(
                "satisfaction_monthly")
            B.store.put("channels", ch["id"], ch)
            await on_callback(B, update, context,
                              f"jb:satisfaction:{arg}")
    elif head == "satisfaction_send":
        ch = canonical_channel(B, arg)
        if ch and channel_can(B, ch, uid, "manage_channels"):
            import uuid as _uuid
            post = {"id": _uuid.uuid4().hex,
                    "channel_doc": ch["id"],
                    "chat_id": ch.get("chat_id"),
                    "content": {"type": "poll",
                                "question":
                                "ما مدى رضاك عن محتوى القناة؟",
                                "options": ["راضٍ جدًا", "راضٍ",
                                            "متوسط", "غير راضٍ"]},
                    "status": "pending",
                    "scheduled_at": core.iso(
                        datetime.now(timezone.utc)
                        + timedelta(minutes=5)),
                    "poll_close_hours": 72,
                    "created_by": uid, "attempts": 0}
            B.store.put("posts", post["id"], post)
            ch["satisfaction_last"] = _now()
            B.store.put("channels", ch["id"], ch)
            await show_audience(B, update, context, arg, notice=_t(
                B, lang, "جدولت استبيان الرضا ويغلق بعد 3 أيام.",
                "Satisfaction survey scheduled, closes in 3 days."))
    elif head == "public_page":
        ch = canonical_channel(B, arg)
        if not ch or channel_rank(B, ch, uid) is None:
            await show_hub(B, update, context)
            return
        posts = [p for p in channel_posts(B, ch)
                 if p.get("status") == "published"]
        posts.sort(key=lambda p: int(p["reactions"])
                   if str(p.get("reactions") or "").isdigit() else 0,
                   reverse=True)
        username = (ch.get("username") or "").lstrip("@")
        lines = [str(ch.get("title") or ""),
                 str(ch.get("description") or ""), "",
                 _t(B, lang, "أفضل المنشورات:",
                    "Best posts:")]
        lines += ["- " + str(p.get("text") or
                             (p.get("content") or {}).get("text")
                             or "")[:100] for p in posts[:5]]
        if username:
            lines += ["", f"https://t.me/{username}"]
        await B.render(update, context, "\n".join(lines),
                       reply_markup=InlineKeyboardMarkup(
                           [_back(B, lang, f"jb:audience:{arg}")]))
    elif head == "competitor_set":
        ch = canonical_channel(B, arg)
        if not ch or ch.get("added_by") != uid:
            await show_hub(B, update, context)
            return
        context.user_data.update({"state": "jb_competitor",
                                  "jb_channel": arg})
        await B.render(update, context, _t(
            B, lang,
            "اكتب يوزر قناة منافسة مشابهة، مثل @competitor. "
            "إذا نشرت موضوعًا رائجًا يصلك اقتراح زاوية، بحد "
            "تنبيه واحد يوميًا، وتقدر توقفه بكتابة إيقاف. "
            "البوت يقرأ القنوات العامة فقط.",
            "Write a similar competitor channel username, e.g. "
            "@competitor. When it posts a trending topic you "
            "get an angle suggestion, max one alert a day; "
            "write off to stop. Public channels only."),
            reply_markup=InlineKeyboardMarkup(
                [_back(B, lang, f"jb:audience:{arg}")]))
    elif head == "protect_adv":
        await show_protect_adv(B, update, context, arg)
    elif head == "sticker_cycle":
        ch = canonical_channel(B, arg)
        if _moderate_ok(B, ch, uid):
            order = ["off", "all", "packs"]
            cur = ch.get("sticker_lock") or "off"
            nxt = order[(order.index(cur) + 1) % 3] \
                if cur in order else "off"
            if nxt != "off":
                ok, gate_msg = protection_gate(
                    B, ch.get("added_by"), "sticker_lock", ch)
                if not ok:
                    await show_protect_adv(B, update, context, arg,
                                           notice=gate_msg)
                    return
                ch["protection_on"] = True
            ch["sticker_lock"] = nxt
            B.store.put("channels", ch["id"], ch)
            await show_protect_adv(B, update, context, arg)
        else:
            await show_hub(B, update, context)
    elif head == "sticker_packs":
        ch = canonical_channel(B, arg)
        if not _moderate_ok(B, ch, uid):
            await show_hub(B, update, context)
            return
        context.user_data.update({"state": "jb_sticker_packs",
                                  "jb_channel": arg})
        packs = ", ".join(_safe_list(ch.get("banned_sticker_packs")))
        await B.render(update, context, _t(
            B, lang,
            "اكتب أسماء حزم الملصقات الممنوعة مفصولة بفواصل. "
            f"الحالية: {packs or 'لا شيء'}",
            "Write banned sticker pack names separated by commas. "
            f"Current: {packs or 'none'}"),
            reply_markup=InlineKeyboardMarkup(
                [_back(B, lang, f"jb:protect_adv:{arg}")]))
    elif head == "media_lock_cycle":
        ch = canonical_channel(B, arg)
        if _moderate_ok(B, ch, uid):
            ok, gate_msg = protection_gate(
                B, ch.get("added_by"), "media_lock_timed", ch)
            if not ok:
                await show_protect_adv(B, update, context, arg,
                                       notice=gate_msg)
                return
            until = core.parse_iso(ch.get("media_lock_until"))
            now = datetime.now(timezone.utc)
            if until and until > now + timedelta(hours=12):
                ch["media_lock_until"] = None
                note = _t(B, lang, "فككت قفل الوسائط المؤقت.",
                          "Timed media lock lifted.")
            else:
                hours = 24 if until and until > now + timedelta(
                    hours=3) else 6 if until and until > now else 1
                ch["media_lock_until"] = core.iso(
                    now + timedelta(hours=hours))
                ch["protection_on"] = True
                note = _t(B, lang,
                          f"قفلت الوسائط {hours} ساعة. اضغط مرة "
                          "أخرى لتمديده، ومرة بعد 24 لفكه.",
                          f"Media locked for {hours}h. Tap again "
                          "to extend, again after 24h to lift.")
            B.store.put("channels", ch["id"], ch)
            await show_protect_adv(B, update, context, arg,
                                   notice=note)
        else:
            await show_hub(B, update, context)
    elif head == "temp_exempt":
        ch = canonical_channel(B, arg)
        if not _moderate_ok(B, ch, uid):
            await show_hub(B, update, context)
            return
        context.user_data.update({"state": "jb_temp_exempt",
                                  "jb_channel": arg})
        await B.render(update, context, _t(
            B, lang,
            "اكتب رقم حساب العضو ثم عدد ساعات الإعفاء، مثل: "
            "123456 24. الإعفاء من الحماية والعقوبة مدة محددة، "
            "والقائمة السوداء تسري.",
            "Write member ID then exemption hours, e.g. 123456 "
            "24. Exempt from protection and penalties for that "
            "period; blacklist still applies."),
            reply_markup=InlineKeyboardMarkup(
                [_back(B, lang, f"jb:protect_adv:{arg}")]))
    elif head == "prot_log":
        await show_prot_log(B, update, context, arg)
    elif head == "prot_export":
        ch = canonical_channel(B, arg)
        if not _moderate_ok(B, ch, uid):
            await show_hub(B, update, context)
            return
        logs = [d for d in B.store.list("protection_log")
                if d.get("channel_doc") == ch["id"]]
        logs.sort(key=lambda d: d.get("at") or "")
        text = "\n".join(
            f"{d.get('at')} | {d.get('action')} | "
            f"{d.get('user_id')} | {d.get('reason')}"
            for d in logs[-1000:]) or "empty"
        import io
        try:
            await context.bot.send_document(
                update.effective_chat.id,
                io.BytesIO(text.encode()),
                filename="protection-log.txt")
        except TelegramError:
            await _send(B, context.bot, update.effective_chat.id,
                        text[:3500])
        await show_prot_log(B, update, context, arg)
    elif head == "verify_join":
        # arg = channel id, arg2 = user id who must tap themselves
        ch = canonical_channel(B, arg)
        _mid = f"{arg}_{uid}" if ch else ""
        _doc = B.store.get("protection_members", _mid) or {}
        _until = core.parse_iso(_doc.get("verify_pending_until")
                                or "")
        if ch and str(uid) == str(arg2) and _until \
                and _until > datetime.now(timezone.utc):
            target_chat = ch.get("discussion_group_id") or (
                ch.get("chat_id") if ch.get("chat_type") in (
                    "group", "supergroup") else None)
            try:
                await context.bot.restrict_chat_member(
                    target_chat, uid,
                    permissions=ChatPermissions(
                        can_send_messages=True,
                        can_send_audios=True,
                        can_send_documents=True,
                        can_send_photos=True,
                        can_send_videos=True,
                        can_send_video_notes=True,
                        can_send_voice_notes=True,
                        can_send_polls=True,
                        can_send_other_messages=True,
                        can_add_web_page_previews=True,
                        can_invite_users=True))
            except TelegramError:
                pass
            _doc["verify_pending_until"] = None
            B.store.put("protection_members", _mid, _doc)
            await _send(B, context.bot, update.effective_chat.id,
                        _t(B, lang, "تم التحقق، تقدر تتكلم الآن.",
                           "Verified, you can speak now."))
        else:
            await _send(B, context.bot, update.effective_chat.id,
                        _t(B, lang,
                           "زر التحقق يضغطه العضو الجديد بنفسه.",
                           "The new member taps verify themselves."))
    elif head == "quarantine_cycle":
        ch = canonical_channel(B, arg)
        if _moderate_ok(B, ch, uid):
            order = list(QUARANTINE_MODES)
            nxt = order[(order.index(quarantine_mode(ch)) + 1)
                        % len(order)]
            if nxt != "off":
                ok, gate_msg = protection_gate(
                    B, ch.get("added_by"), "quarantine_mode", ch)
                if not ok:
                    await show_protect(B, update, context, ch["id"],
                                       notice=gate_msg)
                    return
                ch["protection_on"] = True
            ch["quarantine_mode"] = nxt
            B.store.put("channels", ch["id"], ch)
            await show_protect(B, update, context, ch["id"])
        else:
            await show_hub(B, update, context)
    elif head == "image_ad":
        await show_image_ad(B, update, context, arg)
    elif head == "image_ad_set":
        ch = canonical_channel(B, arg)
        if not _moderate_ok(B, ch, uid):
            await show_hub(B, update, context)
            return
        if arg2 == "auto":
            await show_image_ad_confirm(B, update, context, arg)
            return
        mode = {"off": "off", "alert": "alert",
                "auto_confirmed": "auto"}.get(arg2)
        if mode is None:
            await show_image_ad(B, update, context, arg)
            return
        if mode == "auto" and not _penalty_owner_ok(B, ch, uid):
            await show_image_ad(B, update, context, arg, notice=_t(
                B, lang, "الحذف التلقائي يفعّله صاحب المجموعة وحده.",
                "Only the group owner enables auto-delete."))
            return
        if mode != "off":
            ok, gate_msg = protection_gate(
                B, ch.get("added_by"), "image_ad_mode", ch)
            if not ok:
                await show_image_ad(B, update, context, arg,
                                    notice=gate_msg)
                return
            ch["protection_on"] = True
        ch["image_ad_mode"] = mode
        B.store.put("channels", ch["id"], ch)
        await log_staff_notify(B, context.bot, ch, uid,
                               "حماية النقاش",
                               f"صور إعلانية: {mode}")
        await show_image_ad(B, update, context, arg)
    elif head == "trusted":
        await show_trusted(B, update, context, arg)
    elif head == "trusted_add":
        if not _moderate_ok(B, canonical_channel(B, arg), uid):
            await show_hub(B, update, context)
            return
        context.user_data.update({"state": "jb_trusted_add",
                                  "jb_channel": arg})
        await B.render(update, context, _t(
            B, lang,
            "اكتب رقم حساب العضو الموثوق أو يوزره مثل @name.",
            "Write the trusted member numeric ID or @username."),
            reply_markup=InlineKeyboardMarkup(
                [_back(B, lang, f"jb:trusted:{arg}")]))
    elif head == "trusted_del":
        ch = canonical_channel(B, arg)
        index = _cb_int(arg2, -1)
        if _moderate_ok(B, ch, uid):
            entries = trusted_members(ch)
            if 0 <= index < len(entries):
                entries.pop(index)
                ch["trusted_members"] = entries
                B.store.put("channels", ch["id"], ch)
            await show_trusted(B, update, context, arg)
        else:
            await show_hub(B, update, context)
    elif head == "image_log":
        await show_image_log(B, update, context, arg)
    elif head in ("img_del", "img_keep", "img_exempt"):
        await handle_image_decision(B, update, context, head, arg)
    elif head == "penalty":
        await show_penalty(B, update, context, arg)
    elif head in ("penalty_toggle", "penalty_cycle", "penalty_set"):
        ch = canonical_channel(B, arg)
        if not _penalty_owner_ok(B, ch, uid):
            await show_hub(B, update, context, notice=_t(
                B, lang,
                "إعدادات العقوبة بيد صاحب المجموعة وحده.",
                "Penalty settings belong to the group owner only."))
            return True
        cfg = penalty_config(ch)
        if head == "penalty_toggle" and arg2 in (
                "warn", "restrict", "ban"):
            cfg[arg2] = not cfg[arg2]
        elif head == "penalty_cycle" and arg2 in (
                "restrict_after", "ban_after"):
            current = cfg[arg2]
            nxt = [v for v in PENALTY_THRESHOLDS if v > current]
            cfg[arg2] = nxt[0] if nxt else PENALTY_THRESHOLDS[0]
        elif head == "penalty_cycle" and arg2 == "duration":
            idx = PENALTY_DURATIONS.index(cfg["restrict_hours"])
            cfg["restrict_hours"] = PENALTY_DURATIONS[
                (idx + 1) % len(PENALTY_DURATIONS)]
        elif head == "penalty_set" and arg2 in (
                "warn", "restrict", "ban"):
            # Stale maximum-mode buttons from older panels.
            cfg["warn"] = True
            cfg["restrict"] = arg2 in ("restrict", "ban")
            cfg["ban"] = arg2 == "ban"
        else:
            await show_penalty(B, update, context, arg)
            return True
        await _apply_penalty_change(B, update, context, ch, cfg)
    elif head == "rate_limit":
        ch = canonical_channel(B, arg)
        if not _moderate_ok(B, ch, uid):
            await show_hub(B, update, context)
            return True
        context.user_data.update({"state": "jb_rate_limit",
                                  "jb_channel": arg})
        group_now = group_flood_limit(ch)
        await B.render(update, context, _t(
            B, lang,
            "اكتب حد رسائل العضو بالدقيقة ضد الإغراق، مثل 5. "
            "اكتب 0 للإلغاء.\n"
            "ولضبط حد المجموعة كلها بالدقيقة ضد الإغراق الموزع "
            "اكتب الرقمين معًا: حد العضو ثم حد المجموعة، "
            f"مثل 5 60. حد المجموعة الحالي: "
            f"{group_now if group_now else 'معطّل'}، "
            "و0 في الرقم الثاني يعطّله.",
            "Write the per-member messages-per-minute flood "
            "limit, e.g. 5. Write 0 to disable.\n"
            "To also set the whole-group per-minute limit "
            "against distributed flooding, write both numbers: "
            "member limit then group limit, e.g. 5 60. Current "
            f"group limit: {group_now if group_now else 'off'}; "
            "0 as the second number turns it off."),
            reply_markup=InlineKeyboardMarkup(
                [_back(B, lang, f"jb:protect:{arg}")]))
    elif head == "auto_replies":
        ch = canonical_channel(B, arg)
        if not _moderate_ok(B, ch, uid):
            await show_hub(B, update, context)
            return True
        rules = (ch or {}).get("auto_replies") or []
        rows = [[_btn(_t(B, lang, "إضافة رد تلقائي",
                         "Add auto reply"),
                      f"jb:auto_reply_add:{arg}")],
                _back(B, lang, f"jb:protect:{arg}")]
        await B.render(update, context, _t(
            B, lang, "الردود التلقائية على كلمات مفتاحية في "
            "النقاش:\n", "Keyword auto-replies:\n")
            + ("\n".join(f"- {r.get('keyword')} ← "
                         f"{r.get('reply')}" for r in rules)
               or _t(B, lang, "ما فيه ردود.", "None yet.")),
            reply_markup=InlineKeyboardMarkup(rows))
    elif head == "auto_reply_add":
        if not _moderate_ok(B, canonical_channel(B, arg), uid):
            await show_hub(B, update, context)
            return True
        context.user_data.update({"state": "jb_auto_reply",
                                  "jb_channel": arg})
        await B.render(update, context, _t(
            B, lang,
            "اكتب بصيغة: الكلمة | الرد. مثال: السعر | الأسعار في "
            "المنشور المثبت",
            "Write: keyword | reply."),
            reply_markup=InlineKeyboardMarkup(
                [_back(B, lang, f"jb:auto_replies:{arg}")]))
    elif head == "periodic_welcome":
        if not _moderate_ok(B, canonical_channel(B, arg), uid):
            await show_hub(B, update, context)
            return True
        context.user_data.update({"state": "jb_periodic_welcome",
                                  "jb_channel": arg})
        await B.render(update, context, _t(
            B, lang,
            "اكتب كل كم يوم ينشر البوت منشور ترحيبي للأعضاء "
            "الجدد في القناة، مثل 7. اكتب 0 للإلغاء.",
            "Every how many days should the welcome post "
            "publish? e.g. 7. Write 0 to disable."),
            reply_markup=InlineKeyboardMarkup(
                [_back(B, lang, f"jb:protect:{arg}")]))
    elif head == "restrict":
        # jb:restrict:<ch>:<target>:<hours>
        target = _cb_int(arg2)
        hours = _cb_int(parts[4], 24) if len(parts) > 4 else 24
        if target:
            await restrict_staff(B, update, context, arg, target,
                                 hours)
        else:
            await show_hub(B, update, context)
    elif head == "emergency_channel":
        await owner_emergency_preview(B, update, context,
                                      "channel", arg)
    elif head == "emergency_user":
        await owner_emergency_preview(B, update, context,
                                      "user", arg)
    elif head == "emergency_do":
        await owner_emergency_do(B, update, context, arg)
    else:
        return False
    return True


async def on_state_extra(B, update, context, state, text):
    uid = update.effective_user.id
    lang = _lang(B, uid)
    text = (text or "").strip()
    if not await _sensitive_state_ok(B, update, context, state):
        context.user_data.pop("state", None)
        context.user_data.pop("jb_channel", None)
        await show_hub(B, update, context, notice=_t(
            B, lang,
            "ما قدرت أؤكد إشرافيتك الفعلية في القناة، فما حفظت "
            "التغيير.",
            "Your real adminship could not be confirmed, so "
            "the change was not saved."))
        return True
    if state == "jb_words_add":
        ch_id = context.user_data.pop("jb_channel", "")
        field = context.user_data.pop("jb_field", "")
        context.user_data.pop("state", None)
        ch = canonical_channel(B, ch_id)
        if _moderate_ok(B, ch, uid) and field in ("banned_words",
                            "competitor_usernames"):
            ok, gate_msg = protection_gate(
                B, ch.get("added_by"),
                "banned_words" if field == "banned_words"
                else "competitor", ch)
            if not ok:
                await show_protect(B, update, context, ch_id,
                                   notice=gate_msg)
                return True
            entries = list(_entries(ch.get(field)))
            for line in text.splitlines():
                value = line.strip()
                if value and value not in entries:
                    entries.append(value[:100])
            ch[field] = entries[-100:]
            ch["protection_on"] = True
            B.store.put("channels", ch["id"], ch)
            await log_staff_notify(B, context.bot, ch, uid,
                                   "حماية النقاش",
                                   f"تحديث {field}")
        await on_callback_extra(B, update, context,
                                f"jb:words:{ch_id}:{field}")
        return True
    if state == "jb_rate_limit":
        ch_id = context.user_data.pop("jb_channel", "")
        context.user_data.pop("state", None)
        ch = canonical_channel(B, ch_id)
        # One number: per-member limit (old behaviour).  Two
        # numbers: per-member then whole-group limit.
        numbers = text.split()
        if _moderate_ok(B, ch, uid) and 1 <= len(numbers) <= 2 \
                and all(n.isdigit() for n in numbers):
            ok, gate_msg = protection_gate(
                B, ch.get("added_by"), "rate_limit", ch)
            if not ok and any(int(n) for n in numbers):
                await show_protect(B, update, context, ch_id,
                                   notice=gate_msg)
                return True
            ch["rate_limit_per_minute"] = int(numbers[0])
            if len(numbers) == 2:
                ch["group_rate_limit_per_minute"] = int(numbers[1])
            ch["protection_on"] = True
            B.store.put("channels", ch["id"], ch)
        await show_protect(B, update, context, ch_id)
        return True
    if state == "jb_auto_reply":
        ch_id = context.user_data.pop("jb_channel", "")
        context.user_data.pop("state", None)
        ch = canonical_channel(B, ch_id)
        if _moderate_ok(B, ch, uid) and "|" in text:
            keyword, reply = [x.strip() for x in text.split("|", 1)]
            rules = list(ch.get("auto_replies") or [])
            rules.append({"keyword": keyword[:80],
                          "reply": reply[:500]})
            ch["auto_replies"] = rules[-50:]
            B.store.put("channels", ch["id"], ch)
        await on_callback_extra(B, update, context,
                                f"jb:auto_replies:{ch_id}")
        return True
    if state == "jb_periodic_welcome":
        ch_id = context.user_data.pop("jb_channel", "")
        context.user_data.pop("state", None)
        ch = canonical_channel(B, ch_id)
        if _moderate_ok(B, ch, uid) and text.isdigit():
            ch["periodic_welcome_days"] = int(text)
            B.store.put("channels", ch["id"], ch)
        await show_protect(B, update, context, ch_id)
        return True
    if state == "jb_task_add":
        context.user_data.pop("state", None)
        parts = [x.strip() for x in text.split("|")]
        staff_ids = {uid} | {int(e.get("user_id") or 0)
                             for c in own_channels(B, uid)
                             for e in staff_of(c)}
        open_tasks = [t for t in B.store.list("staff_tasks")
                      if t.get("status") == "open"]
        sender_open = sum(1 for t in open_tasks
                          if t.get("owner_id") == uid)
        assignee_open = sum(
            1 for t in open_tasks
            if len(parts) > 1 and parts[1].isdigit()
            and t.get("assignee") == int(parts[1]))
        if len(parts) == 3 and parts[1].isdigit() \
                and parts[2].isdigit() \
                and int(parts[1]) in staff_ids \
                and sender_open < 20 and assignee_open < 20:
            task_id = core.new_id("task_")
            due = datetime.now(timezone.utc) + timedelta(
                days=int(parts[2]))
            B.store.put("staff_tasks", task_id, {
                "id": task_id, "owner_id": uid,
                "title": parts[0][:120],
                "assignee": int(parts[1]), "due_at": core.iso(due),
                "status": "open", "at": _now()})
            limiter = getattr(B, "RATE_LIMITER", None)
            if limiter is None or limiter.allow(
                    f"tasknotify:{parts[1]}", 5,
                    window_seconds=3600):
                await _send(B, context.bot, int(parts[1]),
                            f"مهمة جديدة من طاقم قناتك: {parts[0]} "
                            f"| موعدها {core.iso(due)[:16]}")
        await show_tasks(B, update, context)
        return True
    return False


async def word_request_extra(B, update, context, text):
    uid = update.effective_user.id
    raw = (text or "").strip()
    low = raw.lower()
    def has(*words):
        return any(w in low for w in words)
    if has("قسم الحماية", "حماية قناتي", "protection section",
           "/protection"):
        await show_protection_home(B, update, context)
        return True
    if has("كشف القناة", "inspect channel"):
        await show_inspect(B, update, context)
        return True
    if has("لوحة الطاقم", "staff board"):
        await show_staff_board(B, update, context)
        return True
    if has("مهام الطاقم", "staff tasks"):
        await show_tasks(B, update, context)
        return True
    if has("الجدول الموحد", "unified schedule"):
        await show_unified(B, update, context)
        return True
    match = re.search(
        r"احذف مجدولات\s+(\d+)(?:\s+خلال\s+(\d+)\s*يوم)?", raw) \
        or re.search(r"delete scheduled of\s+(\d+)", low)
    if match:
        days = int(match.group(2)) if match.lastindex \
            and match.group(2) else 7
        await bulk_delete_person_preview(
            B, update, context, int(match.group(1)), days)
        return True
    match = re.search(
        r"(امنع|احظر)\s+كلمة\s+(\S+)", raw)
    if match:
        ch = await _channel_picker(B, update, context, "protect")
        if ch is not None and not channel_can(B, ch, uid, "moderate"):
            await show_hub(B, update, context, notice=_t(
                B, _lang(B, uid),
                "تحتاج رتبة حارس نقاش وفوق لمنع كلمة.",
                "Discussion guardian rank or above is needed."))
            return True
        if ch is not None:
            ok, ch = await verify_actor_fresh(
                B, context.bot, ch, uid)
            if not ok:
                await show_hub(B, update, context)
                return True
            words = list(ch.get("banned_words") or [])
            if match.group(2) not in words:
                words.append(match.group(2))
                ch["banned_words"] = words
                ch["protection_on"] = True
                B.store.put("channels", ch["id"], ch)
            await on_callback_extra(
                B, update, context,
                f"jb:words:{ch['id']}:banned_words")
        return True
    if B.user_role(uid) == "owner":
        match = re.search(r"أوقف قناة\s+(-?\d+)\s+طارئ", raw)
        if match:
            await owner_emergency_preview(B, update, context,
                                          "channel", match.group(1))
            return True
        match = re.search(r"أوقف مستخدم\s+(\d+)\s+طارئ", raw)
        if match:
            await owner_emergency_preview(B, update, context,
                                          "user", match.group(1))
            return True
    return False


# ------------------------------------------------ periodic checks
async def periodic_checks(B, app):
    """Hourly: access recheck, periodic welcome, weekly meeting,
    best-post repost preview, engagement-drop alert, task due."""
    await recheck_all_access(B, app)
    now = datetime.now(timezone.utc)
    for ch in canonical_channels(B):
        days = int(ch.get("periodic_welcome_days") or 0)
        if days and not access_blocked(ch) and not ch.get("paused"):
            last = core.parse_iso(ch.get("periodic_welcome_at"))
            if not last or now - last >= timedelta(days=days):
                try:
                    await app.bot.send_message(
                        ch["chat_id"],
                        welcome_text(ch, "أعضاءنا الجدد",
                                     B.user_language(
                                         ch.get("added_by"))))
                    ch["periodic_welcome_at"] = core.iso(now)
                    B.store.put("channels", ch["id"], ch)
                except TelegramError:
                    pass
    # Weekly (Friday) meeting + best repost + engagement check,
    # once per owner per week.
    if now.weekday() == 4:
        week_key = now.strftime("%Y-%W")
        owners = {c.get("added_by") for c in canonical_channels(B)}
        for uid in owners:
            if not uid or plan_rank(B, uid) < 2:
                continue
            marker = B.store.get("weekly_checks", str(uid)) or {}
            if marker.get("week") == week_key:
                continue
            B.store.put("weekly_checks", str(uid), {
                "id": str(uid), "week": week_key, "at": _now()})
            await weekly_meeting_report(B, app, uid)
            await best_repost_preview(B, app, uid)
            await engagement_drop_check(B, app, uid)
    # Daily protection summary to the group owner (opt-in).
    for ch in canonical_channels(B):
        if not ch.get("daily_summary"):
            continue
        day = ch.get("prot_day")
        if not day or day == _today_key(now):
            continue
        deleted = int(ch.get("prot_deleted_today") or 0) \
            if str(ch.get("prot_deleted_today") or "").isdigit() else 0
        penalized = int(ch.get("prot_penalized_today") or 0) \
            if str(ch.get("prot_penalized_today") or "").isdigit() else 0
        if ch.get("prot_summary_sent_day") != day \
                and (deleted or penalized):
            lang = B.user_language(ch.get("added_by"))
            await _send(B, app.bot, ch.get("added_by"), _t(
                B, lang,
                f"ملخص حماية {ch.get('title')} ليوم {day}: "
                f"حُذفت {deleted} رسالة مخالفة، وعوقب "
                f"{penalized} عضوًا بالتقييد أو الحظر.",
                f"Protection summary for {ch.get('title')} on "
                f"{day}: {deleted} violating messages deleted, "
                f"{penalized} members restricted or banned."))
            ch["prot_summary_sent_day"] = day
        ch["prot_day"] = _today_key(now)
        for key in ("prot_deleted_today", "prot_penalized_today",
                    "image_scans_today", "image_alerts_today"):
            ch[key] = 0
        B.store.put("channels", ch["id"], ch)
    # Smart alerts: low content, engagement drop, outlier post.
    for ch in canonical_channels(B):
        if not ch.get("smart_alerts"):
            continue
        marker = f"smart_{ch['id']}_{_today_key(now)}"
        if B.store.get("smart_alert_marks", marker):
            continue
        posts = channel_posts(B, ch)
        pending = [p for p in posts if p.get("status") == "pending"]
        published = [p for p in posts
                     if p.get("status") == "published"]
        reactions = [int(p.get("reactions") or 0) for p in published
                     if str(p.get("reactions") or "").isdigit()]
        notes = []
        if len(pending) <= 2:
            notes.append(f"المحتوى المجدول قرب ينفد: باقي "
                         f"{len(pending)} منشورًا")
        if len(reactions) >= 6:
            recent = reactions[-3:]
            older = reactions[:-3]
            if older and sum(recent) / len(recent) < \
                    0.5 * (sum(older) / len(older)):
                notes.append("انخفاض تفاعل ملحوظ في آخر المنشورات")
            avg = sum(reactions) / len(reactions)
            if avg and max(reactions) > 3 * avg:
                notes.append("منشور تجاوز المعتاد بثلاثة أضعاف")
        if notes:
            B.store.put("smart_alert_marks", marker,
                        {"id": marker, "at": _now()})
            await _send(B, app.bot, ch.get("added_by"),
                        f"تنبيه ذكي لقناة {ch.get('title')}: "
                        + "؛ ".join(notes) + ".")
    # Weekly backup file + silence alert with archive suggestion.
    for ch in canonical_channels(B):
        if ch.get("weekly_backup"):
            last = core.parse_iso(ch.get("weekly_backup_at"))
            if not last or now - last >= timedelta(days=7):
                import io, json as _json
                safe = {k: v for k, v in ch.items()
                        if not any(x in k.lower() for x in
                                   ("token", "secret", "key",
                                    "password"))}
                payload = {"channel": safe,
                           "posts": channel_posts(B, ch),
                           "exported_at": _now()}
                try:
                    await app.bot.send_document(
                        ch.get("added_by"),
                        io.BytesIO(_json.dumps(
                            payload, ensure_ascii=False,
                            default=str).encode()),
                        filename="channel-weekly-backup.json",
                        caption=f"نسخة احتياطية أسبوعية لقناة "
                                f"{ch.get('title')}")
                    ch["weekly_backup_at"] = _now()
                    B.store.put("channels", ch["id"], ch)
                except Exception:
                    pass
        if ch.get("silence_alert"):
            posts = channel_posts(B, ch)
            published = [core.parse_iso(
                p.get("published_at") or p.get("scheduled_at"))
                for p in posts if p.get("status") == "published"]
            published = [d for d in published if d]
            pending = [p for p in posts
                       if p.get("status") == "pending"]
            marker = f"silence_{ch['id']}_{_today_key(now)}"
            if published and not pending and \
                    now - max(published) >= timedelta(days=3) \
                    and not B.store.get("smart_alert_marks", marker):
                B.store.put("smart_alert_marks", marker,
                            {"id": marker, "at": _now()})
                best = max(
                    (p for p in posts
                     if p.get("status") == "published"),
                    key=lambda p: int(p["reactions"])
                    if str(p.get("reactions") or "").isdigit() else 0,
                    default=None)
                suggestion = (
                    f" اقتراح من أرشيفك: أعد نشر «"
                    f"{str(best.get('text') or '')[:60]}» بصياغة "
                    "جديدة من إعادة النشر الذكية."
                    if best else "")
                await _send(B, app.bot, ch.get("added_by"),
                            f"تنبيه غياب نشر في {ch.get('title')}: "
                            "لا منشورات مجدولة وآخر نشر قبل 3 أيام "
                            "أو أكثر." + suggestion)
    # Task due reminders.
    for task in B.store.list("staff_tasks"):
        if task.get("status") == "open" \
                and not task.get("reminded"):
            due = core.parse_iso(task.get("due_at"))
            if due and due <= now + timedelta(hours=24):
                task["reminded"] = True
                B.store.put("staff_tasks", task["id"], task)
                await _send(B, app.bot, task.get("assignee"),
                            f"تذكير مهمة: {task.get('title')} "
                            f"موعدها {str(task.get('due_at'))[:16]}")


async def best_repost_preview(B, app, uid):
    """Preview the best observed post of the week for reposting."""
    week_ago = datetime.now(timezone.utc) - timedelta(days=7)
    logs = [log for log in B.store.list("logs")
            if log.get("created_by") == uid
            and log.get("status") == "published"
            and (core.parse_iso(log.get("published_at"))
                 or week_ago) >= week_ago]
    if not logs:
        return None
    # Observed reactions only; no invented views.
    def score(log):
        return int(log.get("reactions") or 0)
    best = max(logs, key=score)
    await _send(B, app.bot, uid,
                "إعادة نشر أفضل منشور أسبوعيًا (معاينة): أفضل "
                f"منشور مرصود في {best.get('channel_title')} "
                f"بتفاعل مرصود {score(best)}. رد «أعد نشر الأفضل» "
                "لإعادة جدولته بعد معاينة، أو تجاهل. التفاعل "
                "المرصود فقط، تلجرام ما يعطي البوت المشاهدات.")
    return best


async def engagement_drop_check(B, app, uid):
    """Alert on a sudden drop in observed publishing/reactions."""
    now = datetime.now(timezone.utc)
    def observed(days_from, days_to):
        start = now - timedelta(days=days_from)
        end = now - timedelta(days=days_to)
        return sum(int(log.get("reactions") or 0)
                   for log in B.store.list("logs")
                   if log.get("created_by") == uid
                   and start <= (core.parse_iso(
                       log.get("published_at")) or start) < end)
    this_week = observed(7, 0)
    last_week = observed(14, 7)
    if last_week >= 20 and this_week < last_week * 0.5:
        await _send(B, app.bot, uid,
                    f"تنبيه توقف تفاعل مفاجئ: التفاعل المرصود "
                    f"نزل من {last_week} الأسبوع الماضي إلى "
                    f"{this_week} هذا الأسبوع. ذي بيانات مرصودة "
                    "فقط، مو مشاهدات.")
        return True
    return False
