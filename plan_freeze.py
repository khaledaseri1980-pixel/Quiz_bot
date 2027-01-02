"""Freeze what exceeds plan capacity; never delete it.

Khaled 2027-01-01: «جمّد ما فوق السعة ولا تحذفه».  When a
subscription ends or a plan is lowered, channels and scheduled
posts above what the current plan includes stop publishing until
the user renews, buys a pack, or pending posts fall back within
capacity.  Data, settings, staff and templates are kept untouched.
Pure logic only; bot.py owns storage and Telegram.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

# Protection features that keep running on the free plan.  Every
# other protection setting is preserved but not enforced until the
# channel owner is paid again (simulation fix, Khaled 2027-01-01).
FREE_PROTECTION_FIELDS = (
    "lock_links", "moderation_links", "banned_words",
    "welcome_enabled")
ADVANCED_PROTECTION_FIELDS = (
    "ad_detection", "profile_watch", "new_account_watch",
    "lock_media", "lock_comments", "lock_forwards",
    "competitor_usernames", "forward_block", "forward_allow",
    "forward_strict", "link_strict", "auto_replies",
    "rate_limit_per_minute", "penalty_mode", "periodic_welcome",
    "penalty_restrict", "penalty_ban", "raid_mode",
    "disguised_links", "daily_summary", "quarantine_mode",
    "image_ad_mode", "sticker_lock", "lock_animated",
    "mass_mention_lock", "long_repeat_lock", "fake_watch",
    "verify_on_join", "impersonation_watch", "media_lock_until",
    "invite_lock", "hidden_link_lock", "new_hourly_limit",
    "mass_join_alert", "repost_lock", "suspicious_warn",
    "readonly_window")


def _safe_int(value, default=0):
    # Restored/corrupt values: bool is not a capacity/rank, inf is
    # a large finite bound, giant ints are capped.
    if isinstance(value, bool):
        return default
    if isinstance(value, float):
        if value != value:
            return default
        if value == float("inf"):
            return 1_000_000_000
        if value == float("-inf"):
            return default
    try:
        return max(-1_000_000_000,
                   min(1_000_000_000, int(value)))
    except (TypeError, ValueError, OverflowError):
        return default


def _channel_key(ch):
    if not isinstance(ch, dict):
        return ("", "")
    return (str(ch.get("created_at") or ""), str(ch.get("id") or ""))


def _doc_id(doc):
    """Usable id of a stored doc, or None for a malformed one.

    A doc without an id (junk/partial write) must never crash the
    freeze math or occupy a capacity place it cannot be named by."""
    if not isinstance(doc, dict):
        return None
    doc_id = doc.get("id")
    if doc_id is None or doc_id == "" \
            or isinstance(doc_id, (bool, list, dict)):
        return None
    return doc_id


def active_channel_ids(channels, capacity, selected=None):
    """Ids of the owner's channels that stay active.

    The user's own selection wins; remaining places fill with the
    oldest channels.  capacity None means unlimited."""
    own = sorted((c for c in (channels or [])
                  if _doc_id(c) is not None), key=_channel_key)
    if capacity is None:
        return [c["id"] for c in own]
    capacity = max(0, _safe_int(capacity))
    own_ids = [c["id"] for c in own]
    if not isinstance(selected, (list, tuple, set, frozenset)):
        selected = []  # a restored string must not pick by chars
    chosen = []
    for cid in selected:
        if cid in own_ids and cid not in chosen:
            chosen.append(cid)
    for cid in own_ids:
        if len(chosen) >= capacity:
            break
        if cid not in chosen:
            chosen.append(cid)
    return chosen[:capacity]


def _post_key(post):
    if not isinstance(post, dict):
        return ("", "", "")
    return (str(post.get("scheduled_at") or ""),
            str(post.get("created_at") or ""),
            str(post.get("id") or ""))


def frozen_post_ids(posts, capacity_by_creator, frozen_channels):
    """Pending posts that must not publish right now.

    A post in a frozen channel is frozen.  Otherwise the nearest
    posts up to the creator's capacity stay eligible and the rest
    freeze, in scheduled order."""
    frozen = set()
    by_creator = {}
    if not isinstance(capacity_by_creator, dict):
        capacity_by_creator = {}
    frozen_channels = frozen_channels or set()
    for post in posts or []:
        if not isinstance(post, dict) \
                or post.get("status") != "pending" \
                or _doc_id(post) is None:
            continue
        try:
            in_frozen = post.get("channel_doc") in frozen_channels
        except TypeError:
            in_frozen = True  # unverifiable channel: freeze, safe
        if in_frozen:
            frozen.add(post["id"])
        else:
            creator = post.get("created_by")
            try:
                hash(creator)
            except TypeError:
                creator = str(creator)
            by_creator.setdefault(creator, []).append(post)
    for creator, items in by_creator.items():
        capacity = capacity_by_creator.get(creator)
        if capacity is None:
            continue
        items.sort(key=_post_key)
        for post in items[max(0, _safe_int(capacity)):]:
            frozen.add(post["id"])
    return frozen


def shifted_times(posts, now, min_gap_minutes=5):
    """New times for unfrozen posts whose moment passed frozen.

    The whole queue shifts by one delta so original spacing (a
    post a day stays a post a day) survives, with a minimum gap so
    nothing publishes in a mass burst."""
    items = sorted((p for p in (posts or [])
                    if _doc_id(p) is not None), key=_post_key)
    if not items or not isinstance(now, datetime):
        return {}
    min_gap_minutes = min(10080, max(0, _safe_int(min_gap_minutes, 5)))
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    def parse(value):
        try:
            return datetime.fromisoformat(
                str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    items = [p for p in items if parse(p.get("scheduled_at")) is not None]
    if not items:
        return {}
    first = parse(items[0].get("scheduled_at"))
    if first.tzinfo is None:
        first = first.replace(tzinfo=timezone.utc)
    delta = (now + timedelta(minutes=min_gap_minutes)) - first
    if delta.total_seconds() <= 0:
        delta = timedelta(0)
    out = {}
    previous = None
    for post in items:
        if post["id"] in out:
            continue  # duplicate doc id: keep the earliest shift
        when = parse(post.get("scheduled_at"))
        if when is None:
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        new = when + delta
        if previous is not None and new < previous + timedelta(
                minutes=min_gap_minutes):
            new = previous + timedelta(minutes=min_gap_minutes)
        out[post["id"]] = new
        previous = new
    return out


def _parse_dt(value):
    try:
        when = datetime.fromisoformat(
            str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return when.replace(tzinfo=timezone.utc) \
        if when.tzinfo is None else when


def _post_channel(post):
    if not isinstance(post, dict):
        return ""
    return str(post.get("channel_doc") or post.get("chat_id")
               or post.get("channel_id") or "")


def revived_times(posts, now, busy_posts=(), min_gap_minutes=5):
    """Safe new times for a batch of unfrozen overdue posts.

    Grouping is by channel, not by creator: two staff creators'
    frozen posts in the SAME channel used to revive onto the
    same minute, and a revived post could land on top of an
    already-scheduled one.  Each channel queue keeps its
    original spacing (shifted_times), then every post is only
    ever delayed -- never moved earlier, dropped, or reordered
    -- until it sits at least min_gap from its queue neighbours
    and from busy_posts (pending posts that were never frozen)
    in the same channel.  Posts with unparseable times are left
    out rather than guessed; overlap_report names them for the
    owner.  Duplicate doc ids keep the earliest shift."""
    gap_minutes = min(10080, max(0, _safe_int(min_gap_minutes, 5)))
    gap = timedelta(minutes=gap_minutes)
    groups = {}
    revived_ids = set()
    for post in posts or []:
        if _doc_id(post) is None:
            continue
        groups.setdefault(_post_channel(post), []).append(post)
        revived_ids.add(post["id"])
    busy = {}
    for post in busy_posts or []:
        if _doc_id(post) is None or post["id"] in revived_ids:
            continue
        when = _parse_dt(post.get("scheduled_at"))
        if when is not None:
            busy.setdefault(_post_channel(post), []).append(when)
    out = {}
    for channel, items in groups.items():
        shifted = shifted_times(items, now, gap_minutes)
        ordered = sorted(
            ((when, pid) for pid, when in shifted.items()
             if pid not in out),
            key=lambda pair: (pair[0], str(pair[1])))
        taken = sorted(busy.get(channel) or [])
        previous = None
        extra = timedelta(0)
        for when, pid in ordered:
            # A delay forced on one post shifts the rest of its
            # queue by the same amount, preserving spacing.
            candidate = when + extra
            for _ in range(len(taken) + 2):
                if previous is not None \
                        and candidate < previous + gap:
                    candidate = previous + gap
                if gap_minutes == 0:
                    break
                clash = [b for b in taken
                         if abs(candidate - b) < gap]
                if not clash:
                    break
                candidate = max(b + gap for b in clash)
            out[pid] = candidate
            previous = candidate
            extra = candidate - when
    return out


def overlap_report(posts, busy_posts=(), min_gap_minutes=5):
    """Conflicts in a deferred queue, for the owner to see.

    Pure reporting, no mutation and no guessing: duplicate doc
    ids, unparseable times, posts closer than min_gap in one
    channel, and posts landing on busy (never-frozen) posts.
    revived_times resolves the timing conflicts by delaying;
    duplicates and unparseable times need a human decision."""
    gap = timedelta(
        minutes=min(10080, max(0, _safe_int(min_gap_minutes, 5))))
    report = []
    seen_ids = set()
    by_channel = {}
    for post in posts or []:
        pid = _doc_id(post)
        if pid is None:
            continue
        channel = _post_channel(post)
        if pid in seen_ids:
            report.append({"kind": "duplicate_id", "post_id": pid,
                           "channel": channel})
            continue
        seen_ids.add(pid)
        when = _parse_dt(post.get("scheduled_at"))
        if when is None:
            report.append({"kind": "unparseable", "post_id": pid,
                           "channel": channel,
                           "at": post.get("scheduled_at")})
            continue
        by_channel.setdefault(channel, []).append((when, pid))
    busy = {}
    for post in busy_posts or []:
        pid = _doc_id(post)
        if pid is None or pid in seen_ids:
            continue
        when = _parse_dt(post.get("scheduled_at"))
        if when is not None:
            busy.setdefault(_post_channel(post), []).append(
                (when, pid))
    for channel, items in by_channel.items():
        items.sort(key=lambda pair: (pair[0], str(pair[1])))
        for (when_a, pid_a), (when_b, pid_b) in zip(
                items, items[1:]):
            if when_b - when_a < gap:
                report.append({
                    "kind": "overlap", "post_id": pid_b,
                    "other_id": pid_a, "channel": channel,
                    "at": when_b.isoformat(),
                    "other_at": when_a.isoformat()})
        for when, pid in items:
            for busy_when, busy_id in busy.get(channel) or []:
                if abs(when - busy_when) < gap:
                    report.append({
                        "kind": "busy_overlap", "post_id": pid,
                        "other_id": busy_id, "channel": channel,
                        "at": when.isoformat(),
                        "other_at": busy_when.isoformat()})
    report.sort(key=lambda r: (str(r.get("channel")),
                               str(r.get("at") or ""),
                               str(r.get("post_id")),
                               str(r.get("kind"))))
    return report


def expiry_notice_kind(expires_at, now):
    """'pre3' three days before, 'expiry' on the last day (with a
    one-day catch-up if the bot was down), else None."""
    if not isinstance(expires_at, datetime) \
            or not isinstance(now, datetime):
        return None
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    left = expires_at - now
    if timedelta(days=2) < left <= timedelta(days=3):
        return "pre3"
    if timedelta(days=-1) <= left <= timedelta(days=1):
        return "expiry"
    return None


def effective_protection(channel, owner_rank, first_protected=True):
    """Channel copy with only the protection the owner's current
    plan includes.  Stored settings are never modified."""
    ch = dict(channel) if isinstance(channel, dict) else {}
    owner_rank = _safe_int(owner_rank)
    ch["_protection_rank"] = owner_rank
    if owner_rank >= 1:
        if owner_rank < 2:
            # Profile / new-account watch are Professional+.
            ch["profile_watch"] = False
            ch["new_account_watch"] = False
        return ch
    for field in ADVANCED_PROTECTION_FIELDS:
        ch[field] = False if field != "penalty_mode" else "warn"
    # Staff group commands are a paid protection feature; the free
    # plan keeps link lock, banned words, welcome and reports.
    ch["group_cmd_mode"] = "off"
    ch["group_commands_on"] = False
    ch["image_ad_mode"] = "off"  # default-alert must not run free
    ch["quarantine_mode"] = "off"
    ch["sticker_lock"] = "off"
    ch["media_lock_until"] = None
    ch["readonly_window"] = None
    if not first_protected:
        # Free covers one discussion group; other groups keep
        # welcome and reports only.
        for field in FREE_PROTECTION_FIELDS:
            if field != "welcome_enabled":
                ch[field] = False
        ch["banned_words"] = []
    return ch
