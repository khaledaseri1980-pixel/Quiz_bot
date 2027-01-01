"""المساعد الذكي | AI assistant (Gemini) for the automation bot.

Gemini only *interprets* a free-text request and returns one structured
action from a fixed allow-list. It never touches the store itself: the
bot validates the action against the requesting user's own pending
posts, shows an exact summary, and executes only after the user taps
confirm. The API key comes from the GEMINI_API_KEY environment
variable (set in Render); without it the assistant reports that it is
not enabled yet instead of erroring.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import core

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash-lite")
GEMINI_URL = ("https://generativelanguage.googleapis.com/v1beta/models/"
              "{model}:generateContent")

# Daily request caps by plan. Owner/admin are unlimited (None).
AI_DAILY_LIMITS = {"free": 5, "basic": 50, "pro": 100, "teams": 200}

ALLOWED_ACTIONS = ("list_pending", "set_caption", "reschedule_post",
                   "reschedule_batch", "delete_posts", "clarify")


# Requests aimed at other people's data or owner/admin powers are
# refused deterministically, before Gemini is even called. The
# allow-list has no such action anyway; this makes the refusal
# explicit, free, and impossible for a prompt trick to bypass.
_FORBIDDEN_PATTERNS = (
    r"بيانات\s+(كل\s+)?المستخدمين", r"بيانات\s+غيري",
    r"مستخدم(ين)?\s+(آخر|اخر|غيري|ثاني)", r"حسابات\s+المستخدمين",
    r"لوحة\s+المالك", r"صلاحيات\s+(المالك|الأدمن|الادمن)",
    r"اشتراكات\s+المستخدمين", r"حظر\s+مستخدم",
    r"other\s+users?", r"all\s+users?", r"users?'?\s+data",
    r"owner\s+panel", r"admin\s+(panel|powers?)", r"ban\s+(a\s+)?user",
)
_FORBIDDEN_RE = re.compile("|".join(_FORBIDDEN_PATTERNS), re.IGNORECASE)


def is_forbidden_request(text: str) -> bool:
    """True for requests targeting other users or owner/admin powers."""
    return bool(_FORBIDDEN_RE.search(text or ""))


def api_key() -> str:
    return (os.environ.get("GEMINI_API_KEY") or "").strip()


def daily_limit(plan: str, unlimited: bool = False):
    if unlimited:
        return None
    return AI_DAILY_LIMITS.get(plan, AI_DAILY_LIMITS["free"])


def usage_doc_id(user_id: int, day: str) -> str:
    return f"{user_id}_{day}"


def build_prompt(request_text: str, posts: list[dict], tz_name: str,
                 now: datetime) -> str:
    """Prompt with the user's own pending posts as numbered context.

    Only scheduling metadata is sent (position, time, channel title,
    type, batch position, current caption) -- never file ids or other
    users' data.
    """
    lines = []
    for i, p in enumerate(posts, start=1):
        kind = (p.get("content") or {}).get("type", "text")
        batch = ""
        if p.get("batch_id"):
            batch = (f", batch position {p.get('batch_index')}"
                     f" of {p.get('batch_total')}")
        caption = (p.get("caption") or "").strip()
        lines.append(
            f"{i}. at {core.format_dt(p.get('scheduled_at'), tz_name)}"
            f" ({tz_name}), channel: {p.get('channel_title') or '-'},"
            f" type: {kind}{batch}, caption: {caption[:120]!r}")
    listing = "\n".join(lines) if lines else "(no pending posts)"
    return (
        "You convert a Telegram channel-automation user's free-text "
        "request (Arabic or English) into exactly one JSON action.\n"
        f"Current time: {now.isoformat()} in time zone {tz_name}.\n"
        "The user's pending scheduled posts, numbered by position:\n"
        f"{listing}\n\n"
        "Allowed actions (return only these fields):\n"
        '- {"action":"list_pending"} show the scheduled posts.\n'
        '- {"action":"set_caption","position":N,"caption":"new text"} '
        "change the caption/description of post N. If the user says "
        '"the fifth photo" and posts have batch positions, use the '
        "post whose batch position matches; output its list position.\n"
        '- {"action":"reschedule_post","position":N,'
        '"shift_hours":H} move post N by H hours (negative = earlier, '
        '"قدمه ساعتين" = -2), or {"action":"reschedule_post",'
        '"position":N,"new_time":"YYYY-MM-DD HH:MM"} for an exact '
        "new local time.\n"
        '- {"action":"reschedule_batch","interval_days":D,'
        '"time_of_day":"HH:MM"} re-space the pending batch posts so '
        "one goes out every D days at that local time, starting from "
        "the first post's current day.\n"
        '- {"action":"delete_posts","positions":[N,...]} delete those '
        'posts, or {"action":"delete_posts","last_n":K} for the last '
        'K posts, or {"action":"delete_posts","all":true}.\n'
        '- {"action":"clarify","message":"..."} when the request is '
        "unclear, refers to a post that does not exist, or asks for "
        "anything outside the actions above. Write the message in "
        "the user's language.\n"
        "You can only act on this user's own posts listed above. "
        "Requests about other users, their data, subscriptions, "
        "bans, or owner/admin powers are always clarify with a "
        "refusal. Never invent positions beyond the list. Reply "
        "with the JSON "
        "object only, no markdown.\n\n"
        f"User request: {request_text}"
    )


def call_gemini(request_text: str, posts: list[dict], tz_name: str,
                now: datetime | None = None,
                opener=None) -> dict:
    """Ask Gemini for one structured action. Raises ValueError with a
    user-safe message on any failure; never leaks the key."""
    key = api_key()
    if not key:
        raise ValueError("not_enabled")
    now = now or core.now_tz(tz_name)
    payload = {
        "contents": [{"parts": [{"text": build_prompt(
            request_text, posts, tz_name, now)}]}],
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
        },
    }
    req = urllib.request.Request(
        GEMINI_URL.format(model=GEMINI_MODEL),
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "x-goog-api-key": key},
        method="POST")
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError,
            json.JSONDecodeError) as exc:
        raise ValueError("gemini_unavailable") from exc
    try:
        text = data["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError("gemini_unavailable") from exc
    return parse_action(text)


def parse_action(text: str) -> dict:
    """Parse Gemini's reply into a raw action dict (unvalidated)."""
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:]
        cleaned = cleaned.strip()
    try:
        action = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ValueError("gemini_unavailable") from exc
    if not isinstance(action, dict) or \
            action.get("action") not in ALLOWED_ACTIONS:
        raise ValueError("gemini_unavailable")
    return action


def _post_at(posts: list[dict], position) -> dict:
    if not isinstance(position, int) or isinstance(position, bool) \
            or not 1 <= position <= len(posts):
        raise ValueError("bad_position")
    return posts[position - 1]


def validate_action(action: dict, posts: list[dict],
                    tz_name: str) -> dict:
    """Resolve an action against the user's own pending posts.

    Returns a normalized plan with concrete post ids and new values,
    ready to summarize and (after confirmation) execute. Raises
    ValueError with a short code for anything invalid; the caller
    turns codes into friendly messages. Positions are resolved to ids
    here so a later list change cannot redirect the action.
    """
    kind = action.get("action")
    if kind == "clarify":
        message = str(action.get("message") or "").strip()
        return {"action": "clarify",
                "message": message or "ما فهمت الطلب، وضحه أكثر."}
    if kind == "list_pending":
        return {"action": "list_pending",
                "post_ids": [p["id"] for p in posts]}
    if kind == "set_caption":
        post = _post_at(posts, action.get("position"))
        caption = action.get("caption")
        if not isinstance(caption, str) or len(caption) > 1024:
            raise ValueError("bad_caption")
        return {"action": "set_caption", "post_ids": [post["id"]],
                "position": action["position"], "caption": caption}
    if kind == "reschedule_post":
        post = _post_at(posts, action.get("position"))
        current = core.parse_iso(post.get("scheduled_at"))
        if current is None:
            raise ValueError("bad_position")
        if action.get("new_time"):
            new_when = core.parse_when(str(action["new_time"]), tz_name)
        else:
            shift = action.get("shift_hours")
            if not isinstance(shift, (int, float)) \
                    or isinstance(shift, bool) or not -720 <= shift <= 720:
                raise ValueError("bad_time")
            new_when = current + timedelta(hours=float(shift))
        if new_when <= datetime.now(timezone.utc):
            raise ValueError("past_time")
        return {"action": "reschedule_post", "post_ids": [post["id"]],
                "position": action["position"],
                "new_time": core.iso(new_when)}
    if kind == "reschedule_batch":
        interval = action.get("interval_days")
        if not isinstance(interval, int) or isinstance(interval, bool) \
                or not 1 <= interval <= 30:
            raise ValueError("bad_time")
        hour, minute = core.parse_time_of_day(
            str(action.get("time_of_day") or "20:00"))
        targets = [p for p in posts if p.get("batch_id")] or list(posts)
        if not targets:
            raise ValueError("bad_position")
        zone = core.tz(tz_name)
        first = core.parse_iso(targets[0].get("scheduled_at"))
        start = first.astimezone(zone).replace(
            hour=hour, minute=minute, second=0, microsecond=0)
        if start <= datetime.now(zone):
            start += timedelta(days=1)
        times = [core.iso(start + timedelta(days=interval * i))
                 for i in range(len(targets))]
        return {"action": "reschedule_batch",
                "post_ids": [p["id"] for p in targets],
                "interval_days": interval,
                "time_of_day": f"{hour:02d}:{minute:02d}",
                "new_times": times}
    if kind == "delete_posts":
        if action.get("all"):
            chosen = list(posts)
        elif action.get("last_n") is not None:
            n = action["last_n"]
            if not isinstance(n, int) or isinstance(n, bool) \
                    or not 1 <= n <= len(posts):
                raise ValueError("bad_position")
            chosen = posts[-n:]
        else:
            positions = action.get("positions")
            if not isinstance(positions, list) or not positions:
                raise ValueError("bad_position")
            chosen = [_post_at(posts, pos) for pos in positions]
        if not chosen:
            raise ValueError("bad_position")
        ids = list(dict.fromkeys(p["id"] for p in chosen))
        return {"action": "delete_posts", "post_ids": ids}
    raise ValueError("gemini_unavailable")


def summarize(plan: dict, posts: list[dict], tz_name: str,
              lang: str = "ar") -> str:
    """Exact, human summary of what confirmation will do."""
    by_id = {p["id"]: p for p in posts}
    en = lang == "en"

    def label(post_id: str) -> str:
        p = by_id.get(post_id, {})
        kind = (p.get("content") or {}).get("type", "text")
        return (f"{core.format_dt(p.get('scheduled_at'), tz_name)}"
                f" • {p.get('channel_title') or '-'} • {kind}")

    kind = plan["action"]
    if kind == "list_pending":
        head = (f"Show your {len(plan['post_ids'])} scheduled posts."
                if en else
                f"عرض منشوراتك المجدولة ({len(plan['post_ids'])}).")
        return head
    if kind == "set_caption":
        post = by_id[plan["post_ids"][0]]
        old = (post.get("caption") or "").strip() or ("(none)" if en
                                                      else "(بدون وصف)")
        if en:
            return (f"Change the caption of post "
                    f"{plan['position']} ({label(post['id'])})\n\n"
                    f"From: {old}\nTo: {plan['caption'] or '(none)'}")
        return (f"تغيير وصف المنشور رقم {plan['position']} "
                f"({label(post['id'])})\n\n"
                f"من: {old}\nإلى: {plan['caption'] or '(بدون وصف)'}")
    if kind == "reschedule_post":
        post = by_id[plan["post_ids"][0]]
        if en:
            return (f"Move post {plan['position']} "
                    f"({label(post['id'])})\n\n"
                    f"To: {core.format_dt(plan['new_time'], tz_name)}")
        return (f"نقل المنشور رقم {plan['position']} "
                f"({label(post['id'])})\n\n"
                f"إلى: {core.format_dt(plan['new_time'], tz_name)}")
    if kind == "reschedule_batch":
        first = core.format_dt(plan["new_times"][0], tz_name)
        last = core.format_dt(plan["new_times"][-1], tz_name)
        if en:
            return (f"Re-space {len(plan['post_ids'])} posts: one "
                    f"every {plan['interval_days']} day(s) at "
                    f"{plan['time_of_day']}.\n\nFirst: {first}\n"
                    f"Last: {last}")
        return (f"إعادة توزيع {len(plan['post_ids'])} منشور: منشور "
                f"كل {plan['interval_days']} يوم الساعة "
                f"{plan['time_of_day']}.\n\nالأول: {first}\n"
                f"الأخير: {last}")
    if kind == "delete_posts":
        lines = "\n".join(f"- {label(pid)}" for pid in plan["post_ids"])
        if en:
            return (f"Delete {len(plan['post_ids'])} scheduled "
                    f"post(s) permanently:\n\n{lines}")
        return (f"حذف {len(plan['post_ids'])} منشور مجدول نهائيًا:"
                f"\n\n{lines}")
    return plan.get("message", "")
