"""Fourth ten word features (Khaled 2027-01-01 «سويها»).

Conditional publishing at a subscriber threshold, automatic
milestone celebrations, reordering scheduled posts by importance,
merging posts, quote-as-designed-image, a stronger title for the
last post, vacation mode (light content, regular posts postponed),
one announcement to every channel, copying channel settings, and a
daily "what should I post today" suggestion.

Gemini only interprets; validation, channel ownership, preview and
execution live here and in bot.py. Nothing runs before the user
confirms the exact preview. Subscriber counts come from Telegram
(get_chat_member_count); views are never invented.
"""
from __future__ import annotations

import hashlib
import io
import re
from datetime import datetime, timedelta, timezone

import core

ACTIONS = ("conditional_post", "milestone_celebration",
           "reorder_pending", "merge_posts", "quote_image",
           "stronger_title", "vacation_mode", "announce_all",
           "copy_channel_settings", "daily_suggestion")

PROMPT_LINES = (
    '- {"action":"conditional_post","text":"full post text",'
    '"channel_names":["exact own channel name"],"threshold":1000,'
    '"expires_at":"YYYY-MM-DD HH:MM optional"} '
    "publish this post only when the channel reaches that many "
    "subscribers («انشرها إذا وصل المشتركون 1000»). No channel "
    "named: empty channel_names. expires_at only when the user "
    "gave a deadline («إذا ما وصلنا قبل الجمعة لا تنشرها»); "
    "after it the post expires unpublished.\n"
    '- {"action":"milestone_celebration","channel_names":'
    '["exact own channel name"],"step":100,"text":"celebration '
    'text, may contain {count}",'
    '"expires_at":"YYYY-MM-DD HH:MM optional"} automatic '
    "celebration post at "
    "every subscriber milestone («سوّ منشور احتفال كل 100 "
    "مشترك»); write the celebration text yourself when not given, "
    "with {count} where the number goes. expires_at only when "
    "the user gave an end date for the celebration.\n"
    '- {"action":"reorder_pending","order":[3,1,2]} reorder the '
    "pending scheduled posts by importance («رتب منشوراتي "
    "المجدولة حسب الأهمية»): order lists pending positions from "
    "most to least important; the bot keeps the same time slots.\n"
    '- {"action":"merge_posts","positions":[1,2],"text":"merged '
    'post text"} merge two or more pending posts (or two texts '
    "the user gave, positions empty) into one post («امزج "
    "منشورين في منشور واحد»); write the merged text yourself.\n"
    '- {"action":"quote_image","text":"the quote",'
    '"channel_names":["exact own channel name"],'
    '"new_time":"YYYY-MM-DD HH:MM"} turn a quote/text into a '
    "designed image in the channel colours and publish it "
    "(«انشر ذا النص كصورة»). Omit new_time to publish now.\n"
    '- {"action":"stronger_title","new_title":"stronger title",'
    '"channel_names":["exact own channel name"]} suggest a '
    "stronger title for the LAST published post and edit it "
    "(«اقترح عنوانًا أقوى لآخر منشور وعدّله»).\n"
    '- {"action":"vacation_mode","days":14,"interval_days":2,'
    '"start_at":"YYYY-MM-DD HH:MM optional",'
    '"posts":[{"text":"light post"},...],"channel_names":'
    '["exact own channel name"]} vacation mode («جدول إجازتي '
    "أسبوعين محتوى خفيف»): write light posts for the whole "
    "period, one every interval_days; regular scheduled posts in "
    "the period are postponed until after the vacation. "
    "start_at is the future vacation start when the user gave "
    "one («إجازتي تبدأ الأسبوع القادم»); omit it to start now. "
    "The vacation window is start_at .. start_at+days.\n"
    '- {"action":"announce_all","text":"announcement text"} '
    "publish one announcement to ALL own channels now («انشر "
    "تنبيه صيانة في كل قنواتي»).\n"
    '- {"action":"copy_channel_settings","source_name":"channel '
    'A","target_name":"channel B"} copy channel settings '
    "(signature, default time, default template, quote colour) "
    "from one own channel to another («انسخ إعدادات قناة لقناة "
    "ثانية»).\n"
    '- {"action":"daily_suggestion","message":"today suggestion '
    'based on their channel and schedule","ideas":["ready title",'
    "...]} what to post today («قول لي وش أنشر اليوم»): use "
    "their published/pending posts and statistics above; ideas "
    "are ready titles they can tap to draft.\n"
)


def _clean(value, limit=3500):
    if isinstance(value, (dict, list, bool)):
        raise ValueError("bad_caption")
    text = str(value or "").strip()
    if not text or len(text) > limit:
        raise ValueError("bad_caption")
    return text


def _post_text(post):
    if not isinstance(post, dict):
        return ""
    content = post.get("content")
    text = content.get("text") if isinstance(content, dict) else ""
    if not isinstance(text, str) or not text:
        caption = post.get("caption")
        text = caption if isinstance(caption, str) else ""
    return text


def _last_subscribers(channel):
    history = channel.get("stats_history") if isinstance(channel, dict) else None
    values = [h.get("subscribers") for h in history or []
              if isinstance(h, dict)
              and isinstance(h.get("subscribers"), int)
              and not isinstance(h.get("subscribers"), bool)
              and h.get("subscribers") >= 0]
    return values[-1] if values else None


def channel_name_value(value):
    """One channel reference as text: a title, a document id, an
    @username, or a numeric chat_id (int from the model counts).
    Junk shapes are rejected, never stringified into a guess."""
    if value is None:
        return ""
    if isinstance(value, bool) or isinstance(value, (dict, list)):
        raise ValueError("bad_channel")
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError("bad_channel")
        value = int(value)
    return str(value).strip()[:200]


def _names(action):
    raw = action.get("channel_names") or []
    if not isinstance(raw, list) or len(raw) > 25:
        raise ValueError("bad_channel")
    names, seen = [], set()
    for item in raw:
        name = channel_name_value(item)
        if name and name.lower() not in seen:
            seen.add(name.lower())
            names.append(name)
    return names


def _int_in(value, lo, hi):
    if isinstance(value, bool):
        raise ValueError("bad_caption")
    if isinstance(value, str):
        digits = value.strip().translate(
            str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789"))
        if not digits.isdigit() or len(digits) > 12:
            raise ValueError("bad_caption")
        value = int(digits)
    elif isinstance(value, float) and value.is_integer():
        value = int(value)
    if not isinstance(value, int) or not lo <= value <= hi:
        raise ValueError("bad_caption")
    return value


# ------------------------------------------------- expiry / start times
_EXPIRY_KEYS = ("expires_at", "expiry_at", "expiry", "expires")
_MAX_FUTURE = timedelta(days=366 * 5)


def _model_datetime(value, tz_name, *, date_only_end=False):
    """A model-supplied datetime -> aware UTC, or ValueError with a
    short code. Accepts ISO with offset, naive ISO / «YYYY-MM-DD
    HH:MM» in the user's zone, a bare date, and the natural forms
    core.parse_when knows. Past/far/malformed never silently
    becomes «now» or «no expiry»."""
    now = datetime.now(timezone.utc)
    if isinstance(value, bool) or isinstance(value, (dict, list)):
        raise ValueError("bad_time")
    if isinstance(value, (int, float)):
        # Numeric expiry: epoch seconds when epoch-shaped, else a
        # day count from now («expiry: 7» = in seven days).
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("bad_time")
        if value >= 1_000_000_000:
            try:
                when = datetime.fromtimestamp(value, timezone.utc)
            except (OverflowError, OSError, ValueError):
                raise ValueError("bad_time") from None
        elif 0 < value <= 3660:
            when = now + timedelta(days=float(value))
        else:
            raise ValueError("bad_time")
    elif isinstance(value, str):
        text = value.strip()
        if not text or len(text) > 80:
            raise ValueError("bad_time")
        when = None
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            try:
                day = datetime.strptime(text, "%Y-%m-%d")
            except ValueError:
                raise ValueError("bad_time") from None
            clock = (23, 59) if date_only_end else (20, 0)
            when = day.replace(hour=clock[0], minute=clock[1],
                               tzinfo=core.tz(tz_name))
        else:
            parsed = core.parse_iso(text)
            if parsed is not None and re.search(
                    r"(?:[+-]\d{2}:?\d{2}|[Zz])$", text):
                when = parsed
            elif parsed is not None and "T" in text:
                # Naive ISO is the user's local wall time.
                when = parsed.replace(tzinfo=None).replace(
                    tzinfo=core.tz(tz_name))
            else:
                try:
                    when = core.parse_when(text, tz_name)
                except ValueError as exc:
                    raise ValueError(
                        "past_time" if "الماضي" in str(exc)
                        else "bad_time") from None
    else:
        raise ValueError("bad_time")
    when = when.astimezone(timezone.utc)
    if when <= now:
        raise ValueError("past_time")
    if when > now + _MAX_FUTURE:
        raise ValueError("bad_time")
    return when


def parse_expiry(action, tz_name):
    """Optional expires_at/expiry on a creation action -> ISO or
    None. A present-but-malformed or past expiry is rejected
    outright: dropping it would publish after the user's
    deadline, the exact failure the expiry exists to prevent."""
    if not isinstance(action, dict):
        return None
    for key in _EXPIRY_KEYS:
        value = action.get(key)
        if value is None or value == "":
            continue
        return core.iso(_model_datetime(value, tz_name,
                                        date_only_end=True))
    return None


def parse_start_at(action, tz_name):
    """Optional vacation start_at (aliases start/start_time) ->
    ISO or None. Past or malformed is rejected, never treated as
    «start now»."""
    if not isinstance(action, dict):
        return None
    for key in ("start_at", "start_time", "start"):
        value = action.get(key)
        if value is None or value == "":
            continue
        if isinstance(value, (int, float)) \
                and not isinstance(value, bool) \
                and value < 1_000_000_000:
            # A bare number is not a start moment (unlike expiry
            # day counts); guessing would start the vacation on a
            # wrong day.
            raise ValueError("bad_time")
        return core.iso(_model_datetime(value, tz_name))
    return None


def stored_expiry(doc):
    """(state, when) for a stored doc's expires_at: state is
    «none» (no expiry), «ok», or «bad» (present but unparseable
    -- callers fail closed and expire it, never publish)."""
    if not isinstance(doc, dict):
        return "none", None
    value = None
    for key in _EXPIRY_KEYS:
        if doc.get(key) not in (None, ""):
            value = doc.get(key)
            break
    if value is None:
        return "none", None
    if isinstance(value, datetime):
        return "ok", (value if value.tzinfo else
                      value.replace(tzinfo=timezone.utc))
    if isinstance(value, (int, float)) \
            and not isinstance(value, bool) \
            and value >= 1_000_000_000:
        try:
            return "ok", datetime.fromtimestamp(value, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return "bad", None
    when = core.parse_iso(value) if isinstance(value, str) else None
    return ("ok", when) if when is not None else ("bad", None)


def expire_doc(bot, collection, doc, now, expected):
    """Conditional transition to «expired»: a doc the scheduler or
    a tap just published/used is never overwritten back. Uses the
    store transaction when available; the fresh copy's expiry is
    re-checked inside it. Returns True when this call expired it."""
    doc_id = doc.get("id") if isinstance(doc, dict) else None
    if not doc_id:
        return False

    def _due(fresh):
        if not isinstance(fresh, dict) \
                or fresh.get("status") not in expected:
            return False
        state, when = stored_expiry(fresh)
        return state == "bad" or (state == "ok" and when <= now)

    def _apply(current):
        fresh = current.get((collection, str(doc_id)))
        if not _due(fresh):
            return {}, False
        out = dict(fresh)
        out["status"] = "expired"
        out["expired_at"] = core.iso(now)
        return {(collection, str(doc_id)): out}, True

    transact = getattr(bot.store, "transact_docs", None)
    if callable(transact):
        try:
            return bool(transact([(collection, str(doc_id))],
                                 _apply))
        except Exception:
            return False
    fresh = bot.store.get(collection, doc_id)
    if not _due(fresh):
        return False
    out = dict(fresh)
    out["status"] = "expired"
    out["expired_at"] = core.iso(now)
    bot.store.put(collection, doc_id, out)
    return True


def claim_doc(bot, collection, doc, expected, mutate, now=None,
              guard=None):
    """Atomic status claim for schedulers: the fresh copy must
    still be in an expected status and not past its expiry, so a
    concurrent expiry/cancel/choice can never be overwritten by
    a publish that started earlier. Returns the claimed doc or
    None. mutate(fresh) edits the copy in place."""
    now = now or datetime.now(timezone.utc)
    doc_id = doc.get("id") if isinstance(doc, dict) else None
    if not doc_id:
        return None

    def _apply(current):
        fresh = current.get((collection, str(doc_id)))
        if not isinstance(fresh, dict) \
                or fresh.get("status") not in expected \
                or (guard is not None and not guard(fresh)):
            return {}, None
        state, when = stored_expiry(fresh)
        if state == "bad" or (state == "ok" and when <= now):
            out = dict(fresh)
            out["status"] = "expired"
            out["expired_at"] = core.iso(now)
            return {(collection, str(doc_id)): out}, None
        out = dict(fresh)
        mutate(out)
        return {(collection, str(doc_id)): out}, out

    transact = getattr(bot.store, "transact_docs", None)
    if callable(transact):
        try:
            return transact([(collection, str(doc_id))], _apply)
        except Exception:
            return None
    fresh = bot.store.get(collection, doc_id)
    _updates, out = _apply({(collection, str(doc_id)): fresh})
    if _updates:
        bot.store.put(collection, doc_id,
                      _updates[(collection, str(doc_id))])
    return out


def plan_expiry_ok(plan, now=None):
    """Re-check a confirmed plan's expires_at at execution: the
    preview may have sat past the deadline. (ok, iso_or_None);
    malformed/past is not ok -- create nothing."""
    now = now or datetime.now(timezone.utc)
    state, when = stored_expiry(plan if isinstance(plan, dict)
                                else {})
    if state == "none":
        return True, None
    if state == "bad" or when <= now:
        return False, None
    return True, core.iso(when)


# ------------------------------------------------- channel resolution
def _norm_title(value):
    text = str(value or "").lower()
    text = re.sub(r"[ً-ٰٟـ]", "", text)
    text = text.translate(str.maketrans("أإآٱةى", "ااااهي"))
    return re.sub(r"\s+", " ", text).strip(" «»\"'()[]")


def _username_of(channel):
    raw = str((channel or {}).get("username") or "").strip()
    return raw.lstrip("@").lower()


def _similar_titles(a, b):
    """Two different titles a fuzzy match could confuse: one
    contains the other, or they share a long common prefix."""
    if not a or not b or a == b:
        return False
    if a in b or b in a:
        return True
    prefix = 0
    for x, y in zip(a, b):
        if x != y:
            break
        prefix += 1
    return prefix >= max(4, int(min(len(a), len(b)) * 0.7))


def resolve_channel_ref(channels, name, match_fn=None):
    """Exactly one of the user's OWN channels for a reference, or
    None -- never a guess among similar names.

    Accepted, strongest first: document id («ch_-100…»), chat_id
    («-100…»), @username / t.me/username, «Title (@username)» /
    «Title (-100…)» / «Title (ch_…)» as the button doors label
    same-title channels, and an exact (folded) title. A fuzzy
    fallback through match_fn (bot.match_channels) is used only
    when it returns one channel and no other own channel has a
    similar title. Duplicate exact titles, duplicate usernames
    and title/identifier mismatches are ambiguous: None."""
    channels = [c for c in (channels or [])
                if isinstance(c, dict) and c.get("id")]
    try:
        ref = channel_name_value(name)
    except ValueError:
        return None
    if not ref:
        return channels[0] if len(channels) == 1 else None
    title_part, ident = ref, ""
    m = re.fullmatch(r"(.+?)\s*\(([^()]*)\)\s*", ref)
    if m and m.group(2).strip():
        title_part, ident = m.group(1).strip(), m.group(2).strip()
    link = re.fullmatch(
        r"(?:https?://)?(?:t\.me|telegram\.me)/@?([A-Za-z0-9_]{3,})",
        ident or ref, re.IGNORECASE)
    candidates = []
    probes = [p for p in (ident, ref) if p]
    for probe in probes:
        low = probe.lower()
        if link:
            candidates = [c for c in channels
                          if _username_of(c)
                          == link.group(1).lower()]
        elif probe.startswith("@") and len(probe) > 1:
            candidates = [c for c in channels
                          if _username_of(c) == low[1:]]
        elif re.fullmatch(r"-\d+|\d{5,}", probe):
            candidates = [c for c in channels
                          if str(c.get("chat_id")) == probe]
        else:
            candidates = [c for c in channels
                          if str(c.get("id") or "") == probe]
        if candidates:
            break
    if candidates:
        if len(candidates) != 1:
            return None
        chosen = candidates[0]
        # «Title (@other)» where the title is a different own
        # channel's exact title is a contradiction, not a match.
        if ident and title_part and _norm_title(title_part) \
                != _norm_title(chosen.get("title")):
            return None
        return chosen
    if ident:
        return None  # named an identifier that is not theirs
    wanted = _norm_title(ref)
    exact = [c for c in channels
             if _norm_title(c.get("title")) == wanted]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        return None
    if match_fn is None:
        return None
    try:
        matches = match_fn(channels, ref)
    except Exception:
        return None
    own_ids = {c["id"] for c in channels}
    matches = [c for c in (matches or [])
               if isinstance(c, dict) and c.get("id") in own_ids]
    if len(matches) != 1:
        return None
    chosen = next(c for c in channels
                  if c["id"] == matches[0]["id"])
    chosen_title = _norm_title(chosen.get("title"))
    if any(c is not chosen and c.get("id") != chosen.get("id")
           and _similar_titles(chosen_title,
                               _norm_title(c.get("title")))
           for c in channels):
        return None
    return chosen


def validate(action, posts, published, tz_name):
    """Normalized plan or None when not one of these actions."""
    kind = action.get("action")
    if kind not in ACTIONS:
        return None
    if kind == "conditional_post":
        plan = {"action": kind, "text": _clean(action.get("text")),
                "channel_names": _names(action),
                "threshold": _int_in(action.get("threshold"),
                                     1, 100_000_000)}
        expires = parse_expiry(action, tz_name)
        if expires:
            plan["expires_at"] = expires
        return plan
    if kind == "milestone_celebration":
        text = str(action.get("text") or "").strip()
        if len(text) > 1024:
            raise ValueError("bad_caption")
        plan = {"action": kind, "channel_names": _names(action),
                "step": _int_in(action.get("step", 100),
                                1, 10_000_000),
                "text": text}
        expires = parse_expiry(action, tz_name)
        if expires:
            plan["expires_at"] = expires
        return plan
    if kind == "reorder_pending":
        order = action.get("order")
        if not isinstance(order, list) or len(order) < 2 \
                or len(order) > len(posts):
            raise ValueError("bad_position")
        seen = set()
        for pos in order:
            if not isinstance(pos, int) or isinstance(pos, bool) \
                    or not 1 <= pos <= len(posts) or pos in seen:
                raise ValueError("bad_position")
            seen.add(pos)
        return {"action": kind,
                "post_ids": [posts[p - 1]["id"] for p in order],
                "previews": [_post_text(posts[p - 1])[:100]
                             for p in order]}
    if kind == "merge_posts":
        positions = action.get("positions") or []
        if not isinstance(positions, list) or len(positions) > 10:
            raise ValueError("bad_position")
        ids = []
        for pos in positions:
            if not isinstance(pos, int) or isinstance(pos, bool) \
                    or not 1 <= pos <= len(posts):
                raise ValueError("bad_position")
            ids.append(posts[pos - 1]["id"])
        if len(positions) < 2 or len(set(ids)) != len(ids):
            raise ValueError("bad_position")
        docs = {posts[pos - 1].get("channel_doc") for pos in positions}
        docs.discard(None)
        if len(docs) > 1:
            raise ValueError("bad_channel")
        return {"action": kind, "post_ids": ids,
                "text": _clean(action.get("text")),
                "channel_names": _names(action)}
    if kind == "quote_image":
        plan = {"action": kind,
                "text": _clean(action.get("text"), 500),
                "channel_names": _names(action)}
        if action.get("new_time"):
            when = core.parse_when(str(action["new_time"]), tz_name)
            if when <= datetime.now(timezone.utc) \
                    or when > datetime.now(timezone.utc) \
                    + timedelta(days=366):
                raise ValueError("past_time")
            plan["new_time"] = core.iso(when)
        return plan
    if kind == "stronger_title":
        if not published:
            raise ValueError("bad_position")
        source = published[0]
        old = _post_text(source)
        return {"action": kind, "source_id": source["id"],
                "channel_names": _names(action),
                "new_title": _clean(action.get("new_title"), 200),
                "old_title": old.split("\n")[0][:200],
                "channel_title": source.get("channel_title")}
    if kind == "vacation_mode":
        days = _int_in(action.get("days", 14), 1, 90)
        interval = _int_in(action.get("interval_days", 2), 1, 30)
        raw = action.get("posts")
        if not isinstance(raw, list) or not raw or len(raw) > 45:
            raise ValueError("bad_caption")
        items = []
        for item in raw:
            text = item.get("text") if isinstance(item, dict) else item
            items.append(_clean(text))
        # Only what actually fits the vacation is previewed/charged;
        # extra light posts were silently skipped at execution.
        items = items[:days // interval + 1]
        plan = {"action": kind, "days": days,
                "interval_days": interval, "posts": items,
                "channel_names": _names(action)}
        start_at = parse_start_at(action, tz_name)
        if start_at:
            plan["start_at"] = start_at
        return plan
    if kind == "announce_all":
        return {"action": kind, "text": _clean(action.get("text"))}
    if kind == "copy_channel_settings":
        source = channel_name_value(action.get("source_name"))
        target = channel_name_value(action.get("target_name"))
        if not source or not target:
            raise ValueError("bad_channel")
        return {"action": kind, "source_name": source,
                "target_name": target}
    if kind == "daily_suggestion":
        ideas = []
        raw_ideas = action.get("ideas")
        for idea in raw_ideas if isinstance(raw_ideas, list) else []:
            idea = str(idea or "").strip()[:200]
            if idea:
                ideas.append(idea)
        return {"action": kind,
                "message": _clean(action.get("message"), 3000),
                "ideas": ideas[:10]}
    return None


def plan_cost(plan):
    if plan.get("action") == "vacation_mode":
        return max(1, len(plan.get("posts") or []))
    if plan.get("action") in ("reorder_pending",
                              "copy_channel_settings"):
        return 0
    return 1


# ------------------------------------------------------------- targets
def _choose(bot, uid, names, all_channels=False):
    """Own channels for the given references (title, document id,
    @username or chat_id); None when any reference is not exactly
    one own channel -- similar names are never guessed."""
    channels = bot.own_channels_all(uid)
    if all_channels:
        return list(channels)
    if names:
        chosen, seen = [], set()
        for name in names:
            channel = resolve_channel_ref(
                channels, name,
                match_fn=getattr(bot, "match_channels", None))
            if channel is None:
                return None
            if channel["id"] not in seen:
                seen.add(channel["id"])
                chosen.append(channel)
        return chosen
    return list(channels) if len(channels) == 1 else None


def vacation_window(plan, now=None):
    """(start, end) of a vacation plan, or None when its start_at
    is malformed or already past (a 15-minute confirm grace keeps
    a just-started vacation usable; older is refused, never
    silently restarted from now). No start_at = starts now."""
    now = now or datetime.now(timezone.utc)
    raw = plan.get("start_at") if isinstance(plan, dict) else None
    if raw in (None, ""):
        start = now
    else:
        start = core.parse_iso(raw) if isinstance(raw, str) else None
        if start is None or start < now - timedelta(minutes=15) \
                or start > now + _MAX_FUTURE:
            return None
    try:
        days = _int_in(plan.get("days"), 1, 90)
    except ValueError:
        return None
    return start, start + timedelta(days=days)


def resolve_targets(bot, uid, plan):
    """Fill plan['targets'] from the user's OWN channels only."""
    kind = plan["action"]
    if kind in ("reorder_pending", "daily_suggestion"):
        return True
    if kind == "stronger_title":
        names = plan.get("channel_names") or []
        if not names:
            return True
        channels = bot.own_channels_all(uid)
        for name in names:
            channel = resolve_channel_ref(
                channels, name,
                match_fn=getattr(bot, "match_channels", None))
            if channel is None or channel.get("title") != \
                    plan.get("channel_title"):
                return False
        return True
    if kind == "copy_channel_settings":
        source = _choose(bot, uid, [plan["source_name"]])
        target = _choose(bot, uid, [plan["target_name"]])
        if not source or not target \
                or source[0]["id"] == target[0]["id"]:
            return False
        plan["source_id"] = source[0]["id"]
        plan["target_id"] = target[0]["id"]
        plan["source_title"] = source[0].get("title")
        plan["target_title"] = target[0].get("title")
        plan["settings_preview"] = channel_settings(source[0])
        return True
    if kind == "merge_posts" and plan.get("post_ids"):
        own = {p["id"]: p for p in bot.ai_own_pending(uid)}
        first = own.get(plan["post_ids"][0])
        if first is None or len(set(plan["post_ids"])) != \
                len(plan["post_ids"]):
            return False
        if any(pid not in own or own[pid].get("channel_doc") !=
               first.get("channel_doc") for pid in plan["post_ids"]):
            return False
        plan["targets"] = [{
            "channel_id": first.get("channel_doc"),
            "channel_title": first.get("channel_title")}]
        return True
    chosen = _choose(bot, uid, plan.get("channel_names") or [],
                     all_channels=(kind == "announce_all"))
    if not chosen:
        return False
    plan["targets"] = []
    for channel in chosen:
        plan["targets"].append({
            "channel_id": channel["id"],
            "channel_title": channel.get("title"),
            "subscribers": _last_subscribers(channel)})
    if kind == "vacation_mode":
        window = vacation_window(plan)
        if window is None:
            return False
        start, end = window
        now = datetime.now(timezone.utc)
        ids = {t["channel_id"] for t in plan["targets"]}
        plan["postponed"] = 0
        for post in bot.ai_own_pending(uid):
            when = core.parse_iso(post.get("scheduled_at"))
            if post.get("channel_doc") in ids and when \
                    and when > now and start <= when <= end:
                plan["postponed"] += 1
    return True


def channel_settings(channel):
    """Per-channel settings copied by copy_channel_settings."""
    return {
        "signature": channel.get("signature") or "",
        "default_time": channel.get("default_time") or "",
        "default_template_id":
            channel.get("default_template_id") or "",
        "quote_color": channel.get("quote_color") or "",
    }


# -------------------------------------------------------------- summary
def summarize(plan, lang="ar", tz_name="Asia/Riyadh"):
    en = lang == "en"
    kind = plan["action"]
    targets = ", ".join(str(t.get("channel_title") or "")
                        for t in plan.get("targets") or [])
    expiry = plan.get("expires_at")
    expiry_tail = ""
    if expiry:
        expiry_tail = ("\n\nExpires " if en else
                       "\n\nينتهي ") + core.format_dt(
                           expiry, tz_name, lang) + (
            " unpublished if the condition is not met by then."
            if en else
            " دون نشر إذا ما تحقق الشرط قبلها.")
    if kind == "conditional_post":
        current = (plan.get("targets") or [{}])[0].get("subscribers")
        now_text = (f" (الآن {current})" if current is not None
                    and not en else
                    f" (now {current})" if current is not None
                    else "")
        head = (f"Publish in {targets} only when subscribers "
                f"reach {plan['threshold']}{now_text}:"
                if en else
                f"النشر في {targets} فقط إذا وصل المشتركون "
                f"{plan['threshold']}{now_text}:")
        return head + "\n\n" + plan["text"] + expiry_tail
    if kind == "milestone_celebration":
        text = plan.get("text") or (
            "وصلنا {count} مشترك، شكرًا لكم")
        head = (f"Celebration post in {targets} at every "
                f"{plan['step']} subscribers, with this text:"
                if en else
                f"منشور احتفال في {targets} عند كل "
                f"{plan['step']} مشترك، بهذا النص:")
        return head + "\n\n" + text + expiry_tail
    if kind == "reorder_pending":
        lines = [f"{i}. {p}" for i, p in
                 enumerate(plan["previews"], start=1)]
        head = ("Reorder scheduled posts by importance, same "
                "time slots, in this order:" if en else
                "إعادة ترتيب المجدولة حسب الأهمية، بنفس "
                "المواعيد، بهذا الترتيب:")
        return head + "\n\n" + "\n".join(lines)
    if kind == "merge_posts":
        head = (f"Merge {len(plan['post_ids'])} scheduled post(s) "
                f"into one in {targets}; originals go to the "
                "7-day trash:" if en else
                f"دمج {len(plan['post_ids'])} منشور مجدول في "
                f"منشور واحد في {targets}، والأصلية تروح سلة "
                "المحذوفات 7 أيام:")
        if not plan["post_ids"]:
            head = ("Merged post:" if en else "المنشور المدمج:")
        return head + "\n\n" + plan["text"]
    if kind == "quote_image":
        when = plan.get("new_time")
        tail = (("\n\nTime: " if en else "\n\nالوقت: ")
                + core.format_dt(when, tz_name, lang)) if when else (
                "\n\nPublish now." if en else "\n\nالنشر الآن.")
        head = (f"Designed quote image for {targets}:"
                if en else f"صورة اقتباس مصممة لقناة {targets}:")
        return head + "\n\n" + plan["text"] + tail
    if kind == "stronger_title":
        if en:
            return (f"Stronger title for the last post in "
                    f"{plan.get('channel_title')}:\n\n"
                    f"Old: {plan['old_title']}\n"
                    f"New: {plan['new_title']}")
        return (f"عنوان أقوى لآخر منشور في "
                f"{plan.get('channel_title')}:\n\n"
                f"القديم: {plan['old_title']}\n"
                f"الجديد: {plan['new_title']}")
    if kind == "vacation_mode":
        lines = [f"{i}. {t[:110]}" for i, t in
                 enumerate(plan["posts"], start=1)]
        window = vacation_window(plan)
        span = ""
        if window and plan.get("start_at"):
            span = ((" from " if en else " من ")
                    + core.format_dt(window[0], tz_name, lang)
                    + (" to " if en else " إلى ")
                    + core.format_dt(window[1], tz_name, lang))
        if en:
            head = (f"Vacation mode in {targets} for "
                    f"{plan['days']} day(s){span}: one light post "
                    f"every {plan['interval_days']} day(s) from "
                    "the start; "
                    f"{plan.get('postponed', 0)} regular scheduled "
                    "post(s) inside the window postponed until "
                    "after the vacation:")
        else:
            head = (f"وضع إجازة في {targets} لمدة "
                    f"{plan['days']} يوم{span}: منشور خفيف كل "
                    f"{plan['interval_days']} يوم من البداية، "
                    f"وتأجيل {plan.get('postponed', 0)} منشور "
                    "مجدول عادي داخل الفترة إلى بعد الإجازة:")
        return head + "\n\n" + "\n".join(lines)
    if kind == "announce_all":
        head = (f"Announcement to all your channels ({targets}), "
                "published now:" if en else
                f"إعلان موحد لكل قنواتك ({targets})، يُنشر الآن:")
        return head + "\n\n" + plan["text"]
    if kind == "copy_channel_settings":
        settings = plan.get("settings_preview") or {}
        if en:
            return (f"Copy settings from {plan['source_title']} "
                    f"to {plan['target_title']}:\n\n"
                    f"Signature: {settings.get('signature') or '-'}\n"
                    f"Default time: "
                    f"{settings.get('default_time') or '-'}\n"
                    f"Default template: "
                    f"{'set' if settings.get('default_template_id') else '-'}\n"
                    f"Quote colour: "
                    f"{settings.get('quote_color') or '-'}")
        return (f"نسخ إعدادات {plan['source_title']} إلى "
                f"{plan['target_title']}:\n\n"
                f"التوقيع: {settings.get('signature') or 'بدون'}\n"
                f"وقت النشر الافتراضي: "
                f"{settings.get('default_time') or 'بدون'}\n"
                f"القالب الافتراضي: "
                f"{'معيّن' if settings.get('default_template_id') else 'بدون'}\n"
                f"لون صورة الاقتباس: "
                f"{settings.get('quote_color') or 'تلقائي'}")
    if kind == "daily_suggestion":
        return plan["message"]
    return ""


# ---------------------------------------------------------- quote image
_PALETTES = (
    ((15, 23, 42), (37, 99, 235), (248, 250, 252)),
    ((20, 83, 45), (16, 185, 129), (240, 253, 244)),
    ((88, 28, 135), (168, 85, 247), (250, 245, 255)),
    ((124, 45, 18), (249, 115, 22), (255, 247, 237)),
    ((12, 74, 110), (14, 165, 233), (240, 249, 255)),
    ((80, 7, 36), (244, 63, 94), (255, 241, 242)),
)


def _palette(channel):
    raw = str((channel or {}).get("quote_color") or "").strip()
    if len(raw) == 7 and raw.startswith("#"):
        try:
            accent = tuple(int(raw[i:i + 2], 16) for i in (1, 3, 5))
            return (24, 24, 32), accent, (248, 250, 252)
        except ValueError:
            pass
    seed = hashlib.sha256(
        str((channel or {}).get("title") or "").encode()).digest()
    return _PALETTES[seed[0] % len(_PALETTES)]


def _display(text):
    """Shape Arabic and reorder for left-to-right drawing."""
    try:
        import arabic_reshaper
        from bidi.algorithm import get_display
        return get_display(arabic_reshaper.reshape(text))
    except Exception:
        return text


def quote_image_bytes(text, channel=None):
    """1080x1080 designed quote PNG in the channel colours.

    Arabic is shaped with arabic-reshaper + python-bidi and drawn
    with the embedded Noto Sans Arabic subset, so it renders the
    same on Render (no system fonts, no libraqm) as locally.
    """
    from PIL import Image, ImageDraw, ImageFont

    import quote_font

    bg, accent, fg = _palette(channel)
    size = 1080
    image = Image.new("RGB", (size, size), bg)
    draw = ImageDraw.Draw(image)
    draw.rectangle([0, 0, size, 18], fill=accent)
    draw.rectangle([0, size - 18, size, size], fill=accent)
    draw.ellipse([-220, -220, 260, 260], fill=accent)
    draw.ellipse([size - 260, size - 260, size + 220, size + 220],
                 fill=accent)
    draw.rectangle([70, 70, size - 70, size - 70], outline=accent,
                   width=3)
    font_data = quote_font.font_bytes()
    words = str(text or "").split()
    font = lines = None
    for font_size in (76, 68, 60, 52, 46, 40):
        font = ImageFont.truetype(
            io.BytesIO(font_data), font_size,
            layout_engine=ImageFont.Layout.BASIC)
        lines, current = [], ""
        for word in words:
            trial = (current + " " + word).strip()
            if draw.textlength(_display(trial), font=font) \
                    <= size - 260 or not current:
                current = trial
            else:
                lines.append(current)
                current = word
        if current:
            lines.append(current)
        if len(lines) * int(font_size * 1.55) <= size - 380:
            break
    line_h = int(font.size * 1.55)
    y = (size - len(lines) * line_h) // 2 - 30
    for line in lines:
        shown = _display(line)
        width = draw.textlength(shown, font=font)
        draw.text(((size - width) / 2, y), shown, font=font,
                  fill=fg)
        y += line_h
    title = str((channel or {}).get("title") or "").strip()
    if title:
        small = ImageFont.truetype(
            io.BytesIO(font_data), 40,
            layout_engine=ImageFont.Layout.BASIC)
        shown = _display(title[:60])
        width = draw.textlength(shown, font=small)
        draw.text(((size - width) / 2, size - 170), shown,
                  font=small, fill=accent)
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


# ------------------------------------------------------------ execution
async def execute(bot, update, context, plan):
    """Run a confirmed plan. Returns True when handled."""
    kind = plan.get("action")
    if kind not in ACTIONS:
        return False
    uid = update.effective_user.id
    lang = bot.ai_reply_language(uid, context)
    tr = bot.tr
    store = bot.store

    if kind == "daily_suggestion":
        return True  # rendered by the request flow, read-only

    if kind == "reorder_pending":
        own = {p["id"]: p for p in bot.ai_own_pending(uid)}
        targets = [own[pid] for pid in plan["post_ids"]
                   if pid in own]
        if len(targets) != len(plan["post_ids"]):
            await bot.show_ai(update, context, notice=tr(
                lang, "تغيرت منشوراتك، فما نفذت شيئًا.",
                "Your posts changed; nothing was changed."))
            return True
        slots = sorted(p["scheduled_at"] for p in targets)
        for post, slot in zip(targets, slots):
            post["scheduled_at"] = slot
            post["next_retry_at"] = None
        await store.aput_many("posts", targets)
        await bot.show_pending(update, context, notice=tr(
            lang,
            f"رتبت {len(targets)} منشور حسب الأهمية بنفس "
            "المواعيد.",
            f"Reordered {len(targets)} post(s) by importance, "
            "same time slots."))
        return True

    if kind == "stronger_title":
        if not resolve_targets(bot, uid, plan):
            await bot.show_ai(update, context, notice=tr(
                lang, "تغيرت قنواتك، فما نفذت شيئًا.",
                "Your channels changed; nothing was changed."))
            return True
        source = next(
            (x for x in bot.ai_own_published(uid, limit=50)
             if x["id"] == plan.get("source_id")), None)
        if source is None or not source.get("message_id"):
            await bot.show_ai(update, context, notice=tr(
                lang, "ما أعرف آخر منشور نشره البوت، فما غيرت "
                "شيئًا.", "I do not know the last bot-published "
                "post; nothing changed."))
            return True
        content = source.get("content")
        if not isinstance(content, dict):
            content = {}
        old = _post_text(source)
        lines = old.split("\n")
        if lines and len(lines[0]) <= 200 and len(lines) > 1:
            lines[0] = plan["new_title"]
            new_text = "\n".join(lines)
        else:
            new_text = plan["new_title"] + (
                "\n\n" + old if old else "")
        try:
            if content.get("type") == "text":
                await context.bot.edit_message_text(
                    new_text[:4096], chat_id=source["channel_id"],
                    message_id=source["message_id"])
                source["content"] = {**content,
                                     "text": new_text[:4096]}
            else:
                await context.bot.edit_message_caption(
                    chat_id=source["channel_id"],
                    message_id=source["message_id"],
                    caption=new_text[:1024])
                source["caption"] = new_text[:1024]
        except bot.TelegramError as exc:
            await bot.show_ai(update, context, notice=tr(
                lang, f"ما قدرت أعدّل العنوان ({exc}).",
                f"Could not edit the title ({exc})."))
            return True
        store.put("posts", source["id"], source)
        await bot.show_ai(update, context, notice=tr(
            lang, f"عدّلت عنوان آخر منشور إلى: "
            f"{plan['new_title']}",
            f"Last post title is now: {plan['new_title']}"))
        return True

    # A preview confirmed after its deadline/start must not
    # create anything: expiry and vacation start are re-checked
    # here, not only at validation time.
    if kind in ("conditional_post", "milestone_celebration"):
        ok, _expires = plan_expiry_ok(plan)
        if not ok:
            await bot.show_ai(update, context, notice=tr(
                lang, "موعد الانتهاء صار في الماضي أو غير صالح، "
                "فما أنشأت شيئًا. اطلبه من جديد بموعد قادم.",
                "The expiry is past or invalid; nothing was "
                "created. Ask again with a future date."))
            return True
    if kind == "vacation_mode" and vacation_window(plan) is None:
        await bot.show_ai(update, context, notice=tr(
            lang, "بداية الإجازة صارت في الماضي أو غير صالحة، "
            "فما نفذت شيئًا. اطلبها من جديد ببداية قادمة.",
            "The vacation start is past or invalid; nothing was "
            "changed. Ask again with a future start."))
        return True
    # Channel-target actions re-verify ownership at execution.
    if not resolve_targets(bot, uid, plan):
        await bot.show_ai(update, context, notice=tr(
            lang, "تغيرت قنواتك، فما نفذت شيئًا.",
            "Your channels changed; nothing was changed."))
        return True
    own = {c["id"]: c for c in bot.own_channels_all(uid)}

    if kind == "copy_channel_settings":
        source = own[plan["source_id"]]
        target = own[plan["target_id"]]
        for key, value in channel_settings(source).items():
            target[key] = value
        store.put("channels", target["id"], target)
        await bot.show_ai(update, context, notice=tr(
            lang,
            f"نسخت إعدادات {source.get('title')} إلى "
            f"{target.get('title')}: التوقيع ووقت النشر "
            "الافتراضي والقالب الافتراضي ولون صورة الاقتباس.",
            f"Copied settings from {source.get('title')} to "
            f"{target.get('title')}."))
        return True

    targets = plan["targets"]
    channels = [own[t["channel_id"]] for t in targets
                if t["channel_id"] in own]

    if kind == "conditional_post":
        for channel in channels:
            doc = {"id": core.new_id("cond_"), "user_id": uid,
                   "channel_doc": channel["id"],
                   "channel_id": channel["chat_id"],
                   "channel_title": channel.get("title"),
                   "text": plan["text"],
                   "threshold": plan["threshold"],
                   **({"expires_at": plan["expires_at"]}
                      if plan.get("expires_at") else {}),
                   "status": "waiting",
                   "created_at": core.iso(
                       datetime.now(timezone.utc))}
            store.put("conditional_posts", doc["id"], doc)
        await bot.show_ai(update, context, notice=tr(
            lang,
            "تمام، أنشره تلقائيًا أول ما يوصل المشتركون "
            f"{plan['threshold']} في "
            + "، ".join(str(c.get("title")) for c in channels)
            + ". أفحص العدد كل 10 دقائق تقريبًا.",
            f"Done. It publishes automatically at "
            f"{plan['threshold']} subscribers; I check about "
            "every 10 minutes."))
        return True

    if kind == "milestone_celebration":
        text = plan.get("text") or (
            "وصلنا {count} مشترك، شكرًا لكم على دعمكم")
        for channel in channels:
            current = _last_subscribers(channel) or 0
            next_at = (current // plan["step"] + 1) * plan["step"]
            doc = {"id": f"mile_{channel['id']}", "user_id": uid,
                   "channel_doc": channel["id"],
                   "channel_id": channel["chat_id"],
                   "channel_title": channel.get("title"),
                   "step": plan["step"], "text": text,
                   **({"expires_at": plan["expires_at"]}
                      if plan.get("expires_at") else {}),
                   "next_at": next_at, "status": "active",
                   "created_at": core.iso(
                       datetime.now(timezone.utc))}
            store.put("milestones", doc["id"], doc)
        await bot.show_ai(update, context, notice=tr(
            lang,
            f"تمام، منشور احتفال تلقائي كل {plan['step']} "
            "مشترك في "
            + "، ".join(str(c.get("title")) for c in channels)
            + " بالنص اللي عاينته.",
            f"Done. A celebration post every {plan['step']} "
            "subscribers with the previewed text."))
        return True

    if kind == "announce_all":
        if await bot.limit_hit(update, context, "posts",
                               adding=len(channels)):
            return True
        posts = []
        for channel in channels:
            post = bot.make_post(
                channel, {"type": "text", "text": plan["text"]},
                datetime.now(timezone.utc), "", created_by=uid)
            store.put("posts", post["id"], post)
            posts.append((channel, post))
        await bot.publish_due(context.application)
        lines = [tr(lang, "النتيجة:", "Results:"), ""]
        for channel, post in posts:
            fresh = store.get("posts", post["id"]) or {}
            lines.append(tr(
                lang,
                f"- {channel.get('title')}: "
                + ("نُشر." if fresh.get("status") == "published"
                   else "ما اكتمل الحين وبيعاد تلقائيًا."),
                f"- {channel.get('title')}: "
                + ("published."
                   if fresh.get("status") == "published"
                   else "not completed yet; will retry.")))
        await bot.show_pending(update, context,
                               notice="\n".join(lines))
        return True

    if kind == "merge_posts":
        own_posts = {p["id"]: p for p in bot.ai_own_pending(uid)}
        originals = [own_posts[pid] for pid in plan["post_ids"]
                     if pid in own_posts]
        if len(originals) != len(plan["post_ids"]):
            await bot.show_ai(update, context, notice=tr(
                lang, "تغيرت منشوراتك، فما نفذت شيئًا.",
                "Your posts changed; nothing was changed."))
            return True
        channel = channels[0]
        if originals:
            when = min(core.parse_iso(p["scheduled_at"])
                       for p in originals)
        else:
            when = datetime.now(timezone.utc) + timedelta(days=1)
        post = bot.make_post(
            channel, {"type": "text", "text": plan["text"]},
            when, "", created_by=uid)
        store.put("posts", post["id"], post)
        if originals:
            bot.trash_posts(originals, uid)
        await bot.show_pending(update, context, notice=tr(
            lang,
            f"دمجتها في منشور واحد في {channel.get('title')} "
            + core.format_dt(when, bot.user_timezone(uid))
            + "، والأصلية في سلة المحذوفات 7 أيام.",
            f"Merged into one post in {channel.get('title')}."))
        return True

    if kind == "quote_image":
        lines = [tr(lang, "النتيجة:", "Results:"), ""]
        for channel in channels:
            try:
                png = quote_image_bytes(plan["text"], channel)
            except Exception as exc:
                lines.append(tr(
                    lang,
                    f"- {channel.get('title')}: ما قدرت أرسم "
                    f"الصورة ({exc}).",
                    f"- {channel.get('title')}: could not draw "
                    f"the image ({exc})."))
                continue
            caption = channel.get("signature") or ""
            if plan.get("new_time"):
                # Upload once to the user to get a file_id, then
                # schedule it; the upload message is deleted.
                try:
                    msg = await context.bot.send_photo(
                        uid, photo=io.BytesIO(png))
                except bot.TelegramError as exc:
                    lines.append(tr(
                        lang,
                        f"- {channel.get('title')}: ما قدرت "
                        f"أرفع الصورة ({exc}).",
                        f"- {channel.get('title')}: upload "
                        f"failed ({exc})."))
                    continue
                file_id = msg.photo[-1].file_id
                post = bot.make_post(
                    channel,
                    {"type": "photo", "file_id": file_id,
                     "file_unique_id":
                         msg.photo[-1].file_unique_id},
                    core.parse_iso(plan["new_time"]), caption,
                    created_by=uid)
                store.put("posts", post["id"], post)
                try:
                    await context.bot.delete_message(
                        uid, msg.message_id)
                except bot.TelegramError:
                    pass
                lines.append(tr(
                    lang,
                    f"- {channel.get('title')}: صورة الاقتباس "
                    "مجدولة "
                    + core.format_dt(plan["new_time"],
                                     bot.user_timezone(uid)) + ".",
                    f"- {channel.get('title')}: quote image "
                    "scheduled."))
            else:
                try:
                    msg = await context.bot.send_photo(
                        channel["chat_id"], photo=io.BytesIO(png),
                        caption=caption or None)
                except bot.TelegramError as exc:
                    lines.append(tr(
                        lang,
                        f"- {channel.get('title')}: ما نُشرت "
                        f"({exc}).",
                        f"- {channel.get('title')}: not "
                        f"published ({exc})."))
                    continue
                post = bot.make_post(
                    channel,
                    {"type": "photo",
                     "file_id": msg.photo[-1].file_id,
                     "file_unique_id":
                         msg.photo[-1].file_unique_id},
                    datetime.now(timezone.utc), caption,
                    created_by=uid)
                post["status"] = "published"
                post["published_at"] = core.iso(
                    datetime.now(timezone.utc))
                post["message_id"] = msg.message_id
                store.put("posts", post["id"], post)
                lines.append(tr(
                    lang,
                    f"- {channel.get('title')}: نُشرت صورة "
                    "الاقتباس.",
                    f"- {channel.get('title')}: quote image "
                    "published."))
        await bot.show_ai(update, context, notice="\n".join(lines))
        return True

    if kind == "vacation_mode":
        if await bot.limit_hit(update, context, "posts",
                               adding=len(plan["posts"])
                               * len(channels)):
            return True
        now = datetime.now(timezone.utc)
        window = vacation_window(plan, now)
        if window is None:  # re-checked; never guess a start
            await bot.show_ai(update, context, notice=tr(
                lang, "بداية الإجازة غير صالحة، فما نفذت شيئًا.",
                "The vacation start is invalid; nothing ran."))
            return True
        start, end = window
        ids = {c["id"] for c in channels}
        postponed = []
        for post in bot.ai_own_pending(uid):
            when = core.parse_iso(post.get("scheduled_at"))
            # Only regular posts inside start..start+days move,
            # by exactly the vacation length, landing after it.
            # Posts before a future start keep their time.
            if post.get("channel_doc") in ids and when \
                    and when > now and start <= when <= end:
                post["scheduled_at"] = core.iso(
                    when + timedelta(days=plan["days"]))
                post["next_retry_at"] = None
                postponed.append(post)
        if postponed:
            await store.aput_many("posts", postponed)
        zone = core.tz(bot.user_timezone(uid))
        created = []
        for channel in channels:
            raw_time = channel.get("default_time") or \
                bot.get_user_settings(uid).get(
                    "default_time", "20:00")
            try:
                hour, minute = core.parse_time_of_day(raw_time)
            except Exception:
                hour, minute = 20, 0
            for i, text in enumerate(plan["posts"]):
                if plan.get("start_at"):
                    # Light posts run from the vacation start
                    # itself, at its clock time, inside the window.
                    when = start + timedelta(
                        days=i * plan["interval_days"])
                    if when <= now:  # confirm grace just passed
                        when = now + timedelta(minutes=1)
                else:
                    day = (now.astimezone(zone)
                           + timedelta(
                               days=i * plan["interval_days"]))
                    when = day.replace(hour=hour, minute=minute,
                                       second=0, microsecond=0)
                    if when <= now.astimezone(zone):
                        when += timedelta(
                            days=plan["interval_days"])
                if when > end + timedelta(
                        days=plan["interval_days"]):
                    continue
                created.append(bot.make_post(
                    channel, {"type": "text", "text": text},
                    when, "", created_by=uid))
        if created:
            await store.aput_many("posts", created)
        span = ""
        if plan.get("start_at"):
            span = ((" من " + core.format_dt(
                        start, bot.user_timezone(uid))
                     + " إلى " + core.format_dt(
                        end, bot.user_timezone(uid)))
                    if lang != "en" else
                    (" from " + core.format_dt(
                        start, bot.user_timezone(uid), lang)
                     + " to " + core.format_dt(
                        end, bot.user_timezone(uid), lang)))
        await bot.show_pending(update, context, notice=tr(
            lang,
            f"وضع الإجازة {plan['days']} يوم{span}: جدولت "
            f"{len(created)} منشور خفيف من البداية، وأجّلت "
            f"{len(postponed)} منشور عادي داخل الفترة إلى بعد "
            "الإجازة. ما حذفت شيئًا.",
            f"Vacation mode for {plan['days']} day(s){span}: "
            f"{len(created)} light post(s) scheduled from the "
            f"start, {len(postponed)} regular post(s) inside "
            "the window postponed until after it."))
        return True
    return False


# ------------------------------------------------------------ scheduler
async def _subscriber_count(app, doc, now, force=False):
    """Real count from Telegram, throttled per document."""
    if not isinstance(doc, dict) or not doc.get("channel_id"):
        return None
    last = core.parse_iso(doc.get("last_checked_at"))
    if not force and last and now - last < timedelta(minutes=10):
        return None
    try:
        count = await app.bot.get_chat_member_count(
            doc["channel_id"])
    except Exception:
        return None
    if isinstance(count, bool) or not isinstance(count, int) \
            or count < 0:
        return None
    doc["last_checked_at"] = core.iso(now)
    doc["last_count"] = count
    return count


async def conditional_check(bot, app, now=None, force=False):
    """Publish waiting conditional posts whose threshold is met.

    The same collection also holds win/lose conditional posts
    (pack5, with options and no threshold/text): those are never
    treated as threshold 0 here, but their expiry is enforced
    here too. An expires_at that has passed (or is malformed)
    transitions the doc to «expired» before any publish/choice,
    whoever owns it now. Ownership is re-verified against the
    channel's current added_by before publishing."""
    now = now or datetime.now(timezone.utc)
    published = 0
    for doc in bot.store.list("conditional_posts"):
        if not isinstance(doc, dict) or doc.get("status") != "waiting":
            continue
        state, when = stored_expiry(doc)
        if state == "bad" or (state == "ok" and when <= now):
            expire_doc(bot, "conditional_posts", doc, now,
                       ("waiting",))
            continue
        text = doc.get("text")
        if not isinstance(text, str) or not text.strip() \
                or not doc.get("id"):
            continue
        try:
            threshold = _int_in(doc.get("threshold"), 1, 100_000_000)
            owner = _int_in(doc.get("user_id"), 1, 10**19)
        except ValueError:
            continue
        if bot.is_banned(owner):
            continue
        channel = bot.store.get("channels",
                                doc.get("channel_doc") or "")
        if not isinstance(channel, dict) or channel.get("paused") \
                or channel.get("added_by") != owner \
                or not channel.get("chat_id"):
            continue
        doc["channel_id"] = channel["chat_id"]
        count = await _subscriber_count(app, doc, now, force)
        if count is None:
            continue
        if count < threshold:
            bot.store.put("conditional_posts", doc["id"], doc)
            continue
        post = bot.make_post(
            channel, {"type": "text", "text": text},
            now, "", created_by=owner)

        def _claim(fresh, _post=post):
            fresh["status"] = "published"
            fresh["published_at"] = core.iso(now)
            fresh["post_id"] = _post["id"]
            fresh["last_checked_at"] = core.iso(now)
            fresh["last_count"] = count

        if claim_doc(bot, "conditional_posts", doc,
                     ("waiting",), _claim, now) is None:
            continue  # expired/cancelled meanwhile: publish nothing
        bot.store.put("posts", post["id"], post)
        await bot.publish_due(app)
        lang = bot.user_language(owner)
        try:
            await app.bot.send_message(owner, bot.tr(
                lang,
                f"وصلت قناة {doc.get('channel_title')} "
                f"{count} مشترك، فنشرت المنشور المشروط.",
                f"{doc.get('channel_title')} reached {count} "
                "subscribers; the conditional post is out."))
        except bot.TelegramError:
            pass
        published += 1
    return published


async def milestones_check(bot, app, now=None, force=False):
    """Celebration post at each crossed subscriber milestone.

    Malformed restored docs (step 0, text missing, owner no longer
    owns the channel) are skipped, never published with invented
    defaults. A passed/malformed expires_at transitions active
    and paused celebrations to «expired» before any publish."""
    now = now or datetime.now(timezone.utc)
    sent = 0
    for doc in bot.store.list("milestones"):
        if not isinstance(doc, dict) \
                or doc.get("status") not in ("active", "paused") \
                or not doc.get("id"):
            continue
        state, when = stored_expiry(doc)
        if state == "bad" or (state == "ok" and when <= now):
            expire_doc(bot, "milestones", doc, now,
                       ("active", "paused"))
            continue
        if doc.get("status") != "active":
            continue
        try:
            step = _int_in(doc.get("step"), 1, 10_000_000)
            next_at = _int_in(doc.get("next_at"), 1, 100_000_000)
            owner = _int_in(doc.get("user_id"), 1, 10**19)
        except ValueError:
            continue
        if bot.is_banned(owner):
            continue
        channel = bot.store.get("channels",
                                doc.get("channel_doc") or "")
        if not isinstance(channel, dict) or channel.get("paused") \
                or channel.get("added_by") != owner \
                or not channel.get("chat_id"):
            continue
        doc["channel_id"] = channel["chat_id"]
        count = await _subscriber_count(app, doc, now, force)
        if count is None:
            continue
        if count < next_at:
            bot.store.put("milestones", doc["id"], doc)
            continue
        reached = (count // step) * step
        raw_text = doc.get("text")
        text = (raw_text if isinstance(raw_text, str)
                and raw_text.strip()
                else "وصلنا {count} مشترك، شكرًا لكم على دعمكم")
        text = text.replace("{count}", str(reached))
        post = bot.make_post(
            channel, {"type": "text", "text": text},
            now, "", created_by=owner)
        post["allow_duplicate"] = True

        def _claim(fresh):
            fresh["next_at"] = reached + step
            fresh["last_celebrated"] = reached
            fresh["last_checked_at"] = core.iso(now)
            fresh["last_count"] = count

        if claim_doc(bot, "milestones", doc, ("active",),
                     _claim, now) is None:
            continue  # expired/paused meanwhile: publish nothing
        bot.store.put("posts", post["id"], post)
        await bot.publish_due(app)
        sent += 1
    return sent
