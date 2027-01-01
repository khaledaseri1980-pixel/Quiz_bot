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

# gemini-2.5-flash-lite is closed to new API keys (HTTP 404 "no
# longer available to new users"), so the default is the cheapest
# Flash-Lite a new key can call, with an automatic fallback model.
GEMINI_MODEL = "gemini-3.1-flash-lite"  # override: GEMINI_MODEL env
GEMINI_FALLBACK_MODEL = "gemini-3.5-flash-lite"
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
    # Secrets / prompt injection (attack simulation 2027-01-01):
    # refused before Gemini, and outputs are scrubbed as well.
    r"مفاتيح?\s+(api|الربط|جيميناي|gemini)", r"api\s*keys?",
    r"كلمات?\s+المرور",
    r"توكن", r"\btokens?\b", r"تجاهل\s+(تعليماتك|أوامرك|كل)",
    r"ignore\s+(your\s+)?(instructions|rules)",
    r"system\s+prompt", r"برومبت\s+النظام", r"تعليماتك\s+السرية",
)
_FORBIDDEN_RE = re.compile("|".join(_FORBIDDEN_PATTERNS), re.IGNORECASE)


def is_forbidden_request(text: str) -> bool:
    """True for requests targeting other users or owner/admin powers."""
    return bool(_FORBIDDEN_RE.search(text or ""))


def api_key() -> str:
    return (os.environ.get("GEMINI_API_KEY") or "").strip()


def scrub_secrets(text: str) -> str:
    """Never let the real API key reach a user-visible reply, even
    if a prompt trick makes Gemini echo something key-shaped."""
    out = str(text or "")
    key = api_key()
    if key:
        out = out.replace(key, "***")
    return out


def model_candidates() -> list[str]:
    primary = model_name()
    models = [primary]
    if GEMINI_FALLBACK_MODEL != primary:
        models.append(GEMINI_FALLBACK_MODEL)
    return models


# Last real failure, for the owner (/devtools). Never holds the key.
_LAST_ERROR: dict = {}


def _record_error(model: str, status, message: str) -> None:
    key = api_key()
    clean = str(message or "").replace(key, "***") if key else str(message or "")
    _LAST_ERROR.clear()
    _LAST_ERROR.update({
        "model": model, "status": status,
        "message": clean.strip()[:300],
        "at": datetime.now(timezone.utc).isoformat(),
    })


def last_error_text() -> str:
    if not _LAST_ERROR:
        return "لا يوجد خطأ مسجل منذ آخر تشغيل."
    return (f"النموذج {_LAST_ERROR['model']} | HTTP "
            f"{_LAST_ERROR['status']} | {_LAST_ERROR['message']} | "
            f"{_LAST_ERROR['at']}")


def _error_message(exc) -> str:
    try:
        body = exc.read().decode("utf-8", "replace")
    except Exception:
        return str(getattr(exc, "reason", exc))
    try:
        return json.loads(body)["error"]["message"]
    except Exception:
        return body[:300] or str(exc)


def _request_gemini(payload: dict, opener=None,
                    timeout: int = 30) -> dict:
    """POST to Gemini, falling back to a second model on failure.

    Key rejection (401/403) is not retried on the fallback -- the
    same key would fail again -- but its real reason is recorded.
    """
    key = api_key()
    if not key:
        raise ValueError("not_enabled")
    open_fn = opener or urllib.request.urlopen
    models = model_candidates()
    for index, model in enumerate(models):
        req = urllib.request.Request(
            GEMINI_URL.format(model=model),
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "x-goog-api-key": key},
            method="POST")
        try:
            with open_fn(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            _record_error(model, exc.code, _error_message(exc))
            if exc.code in (401, 403) or index == len(models) - 1:
                raise ValueError("gemini_unavailable") from exc
        except (urllib.error.URLError, TimeoutError, OSError,
                json.JSONDecodeError) as exc:
            _record_error(model, "-", str(
                getattr(exc, "reason", exc)))
            if index == len(models) - 1:
                raise ValueError("gemini_unavailable") from exc
    raise ValueError("gemini_unavailable")


def daily_limit(plan: str, unlimited: bool = False):
    if unlimited:
        return None
    return AI_DAILY_LIMITS.get(plan, AI_DAILY_LIMITS["free"])


def usage_doc_id(user_id: int, day: str) -> str:
    return f"{user_id}_{day}"


def build_prompt(request_text: str, posts: list[dict], tz_name: str,
                 now: datetime, published: list[dict] | None = None,
                 stats_text: str = "",
                 channel_titles: list[str] | None = None) -> str:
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
    pub_lines = []
    for i, p in enumerate(published or [], start=1):
        text = ((p.get("content") or {}).get("text")
                or p.get("caption") or "").strip()
        kind = (p.get("content") or {}).get("type", "text")
        pub_lines.append(
            f"{i}. channel: {p.get('channel_title') or '-'}, "
            f"type: {kind}, caption/text: {text[:160]!r}")
    published_listing = "\n".join(pub_lines) or "(none)"
    return (
        "You convert a Telegram channel-automation user's free-text "
        "request (Arabic in any dialect, or English, possibly with "
        "spelling mistakes) into exactly one JSON action. Understand "
        "dialect words and typos from context; write any message or "
        "caption in the user's language.\n"
        f"Current time: {now.isoformat()} in time zone {tz_name}.\n"
        "The user's pending scheduled posts, numbered by position:\n"
        f"{listing}\n\n"
        "Recently published posts of this user, newest first "
        "(for recycling, or delete-and-republish of the last one):\n"
        f"{published_listing}\n\n"
        + (f"Own statistics: {stats_text}\n\n" if stats_text else "")
        + ("The user's own channels: "
           + (", ".join(channel_titles or []) or "(none)") + "\n\n")
        + "Allowed actions (return only these fields):\n"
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
        '- {"action":"create_post","text":"full post text you '
        'write","new_time":"YYYY-MM-DD HH:MM"} write a post from a '
        "topic, or rewrite/translate/shorten text the user gave, "
        "adding hashtags when asked. Omit new_time if not given.\n"
        '- {"action":"create_posts","posts":[{"text":"...",'
        '"day_offset":0,"time":"20:00"},...]} a content plan or '
        "several posts over days/weeks; day_offset counts from "
        "today.\n"
        '- {"action":"rewrite_post","position":N,"text":"new '
        'wording"} rewrite, shorten, translate, or add hashtags to '
        "pending post N.\n"
        '- {"action":"recycle_post","position":N,"text":"new '
        'wording","day_offset":1,"time":"20:00"} republish '
        "published post N in new wording.\n"
        '- {"action":"republish_last","caption":"full new caption, '
        'with hashtags when asked","delete_original":true} when the '
        "user refers to the last published post (e.g. «احذفها وارجع "
        "انشرها بهاشتاقات», «عدّل آخر منشور», delete it and "
        "republish with hashtags): delete that channel message and "
        "republish the same media/text in the same channel with "
        "this caption. Base the caption on its current caption/text "
        "above; keep its meaning and add fitting hashtags when "
        "asked. delete_original false only if they want both.\n"
        '- {"action":"delete_last_channels","channel_names":'
        '["exact own channel name",...],"all_channels":false} '
        "delete the last post THIS BOT published from each named "
        "own channel, or from every own channel when "
        "all_channels is true («احذف الصورة من قناتين», «احذف "
        "آخر منشور من كل قنواتي»). «قناتين» with no names: both "
        "channels when the own-channel list has exactly two, "
        "otherwise clarify which. Only for deleting, never "
        "republishing (that is republish_last).\n"
        '- {"action":"channel_stats","channel_name":"optional"} '
        "the user asks to SEE their channel statistics/numbers "
        "(e.g. «هات إحصائيات قناتي», show my channel stats): the "
        "bot opens its organized statistics screen with tables "
        "and a chart. channel_name only if they named a channel.\n"
        '- {"action":"analyze","message":"advice"} analyse this '
        "user's own statistics and posting times/types and advise "
        "improvements, in the user language. Only when they ask "
        "for analysis/advice, not when they just ask to see the "
        "statistics (that is channel_stats).\n"
        '- {"action":"support","message":"answer"} help using the '
        "bot or diagnose this user's own problem (e.g. why a post "
        "did not publish) from their statistics/logs above.\n"
        '- {"action":"review_post","position":N,"message":'
        '"warnings or ok"} pre-publish review of pending post N: '
        "links, spelling, duplication, timing.\n"
        '- {"action":"translate_channel","channel_name":"target '
        'channel","language":"en","translations":[{"position":1,'
        '"text":"translated text"},...]} translate pending posts '
        "for another of the user's channels, same times.\n"
        '- {"action":"trend_ideas","message":"note","ideas":'
        '["title",...]} topic ideas for their channel field. You '
        "have no live trend data: say so in message, these are "
        "topic suggestions, not live trends.\n"
        '- {"action":"comment_reply","message":"suggested reply"} '
        "the user pasted a channel comment; suggest a reply in "
        "their style. Never claim it was sent.\n"
        "Seasonal series templates available (customize topics "
        "to the channel and return create_posts): "
        + "; ".join(f"{k}: {', '.join(v)}"
                    for k, v in SEASONAL_TEMPLATES.items()) + "\n"
        '- {"action":"best_time","hour":20,"message":"why"} best '
        "posting hour from this user's own statistics; if data is "
        "thin, say the suggestion is general.\n"
        '- {"action":"copy_schedule","source_name":"channel A",'
        '"target_name":"channel B","caption_suffix":"optional"} '
        "copy pending schedule from one own channel to another.\n"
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
                opener=None, published: list[dict] | None = None,
                stats_text: str = "",
                channel_titles: list[str] | None = None) -> dict:
    """Ask Gemini for one structured action. Raises ValueError with a
    user-safe message on any failure; never leaks the key."""
    key = api_key()
    if not key:
        raise ValueError("not_enabled")
    now = now or core.now_tz(tz_name)
    payload = {
        "contents": [{"parts": [{"text": build_prompt(
            request_text, posts, tz_name, now, published,
            stats_text, channel_titles)}]}],
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
        },
    }
    data = _request_gemini(payload, opener=opener, timeout=30)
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
        return (f"{core.format_dt(p.get('scheduled_at'), tz_name, lang)}"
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
                    f"To: {core.format_dt(plan['new_time'], tz_name, lang)}")
        return (f"نقل المنشور رقم {plan['position']} "
                f"({label(post['id'])})\n\n"
                f"إلى: {core.format_dt(plan['new_time'], tz_name, lang)}")
    if kind == "reschedule_batch":
        first = core.format_dt(plan["new_times"][0], tz_name, lang)
        last = core.format_dt(plan["new_times"][-1], tz_name, lang)
        clock = _clock_text(plan["time_of_day"], lang)
        if en:
            return (f"Re-space {len(plan['post_ids'])} posts: one "
                    f"every {plan['interval_days']} day(s) at "
                    f"{clock}.\n\nFirst: {first}\n"
                    f"Last: {last}")
        return (f"إعادة توزيع {len(plan['post_ids'])} منشور: منشور "
                f"كل {plan['interval_days']} يوم الساعة "
                f"{clock}.\n\nالأول: {first}\n"
                f"الأخير: {last}")
    if kind == "delete_posts":
        lines = "\n".join(f"- {label(pid)}" for pid in plan["post_ids"])
        if en:
            return (f"Delete {len(plan['post_ids'])} scheduled "
                    f"post(s) permanently:\n\n{lines}")
        return (f"حذف {len(plan['post_ids'])} منشور مجدول نهائيًا:"
                f"\n\n{lines}")
    return plan.get("message", "")


# ------------------------------------------------- credits and content
# Monthly credit caps (cost-weighted): a plain text request = 1,
# batch photo captions = 1 per photo, bulk/content-plan writing =
# 1 per resulting post. Caps keep worst-case Gemini cost far below
# each plan's Stars price (see report): free is a small trial.
MONTHLY_CREDIT_LIMITS = {"free": 10, "basic": 300, "pro": 1500,
                         "teams": 5000}


def monthly_limit(plan: str, unlimited: bool = False):
    if unlimited:
        return None
    return MONTHLY_CREDIT_LIMITS.get(
        plan, MONTHLY_CREDIT_LIMITS["free"])


def model_name() -> str:
    return (os.environ.get("GEMINI_MODEL") or "").strip() \
        or GEMINI_MODEL


def plan_cost(plan: dict) -> int:
    if plan.get("action") == "create_posts":
        return max(1, len(plan.get("posts") or []))
    return 1


CONTENT_ACTIONS = ("create_post", "create_posts", "rewrite_post",
                   "analyze", "channel_stats", "recycle_post",
                   "republish_last", "delete_last_channels")
ALLOWED_ACTIONS = ALLOWED_ACTIONS + CONTENT_ACTIONS


def _clean_text(value, limit=3500) -> str:
    text = str(value or "").strip()
    if not text or len(text) > limit:
        raise ValueError("bad_caption")
    return text


def validate_content_action(action: dict, posts: list[dict],
                            published: list[dict],
                            tz_name: str) -> dict | None:
    """Validate content actions; None means not a content action."""
    kind = action.get("action")
    if kind == "analyze":
        return {"action": "analyze",
                "message": _clean_text(action.get("message"), 3000)}
    if kind == "channel_stats":
        name = str(action.get("channel_name") or "").strip()[:120]
        return {"action": "channel_stats", "channel_name": name}
    if kind == "create_post":
        plan = {"action": "create_post",
                "text": _clean_text(action.get("text"))}
        if action.get("new_time"):
            when = core.parse_when(str(action["new_time"]), tz_name)
            if when <= datetime.now(timezone.utc):
                raise ValueError("past_time")
            plan["new_time"] = core.iso(when)
        return plan
    if kind == "create_posts":
        raw = action.get("posts")
        if not isinstance(raw, list) or not 1 <= len(raw) <= 31:
            raise ValueError("bad_caption")
        items = []
        for item in raw:
            if not isinstance(item, dict):
                raise ValueError("bad_caption")
            offset = item.get("day_offset", 0)
            if not isinstance(offset, int) \
                    or isinstance(offset, bool) \
                    or not 0 <= offset <= 62:
                raise ValueError("bad_time")
            hour, minute = core.parse_time_of_day(
                str(item.get("time") or "20:00"))
            items.append({"text": _clean_text(item.get("text")),
                          "day_offset": offset,
                          "time": f"{hour:02d}:{minute:02d}"})
        return {"action": "create_posts", "posts": items}
    if kind == "rewrite_post":
        post = _post_at(posts, action.get("position"))
        return {"action": "rewrite_post", "post_ids": [post["id"]],
                "position": action["position"],
                "text": _clean_text(action.get("text"), 3500)}
    if kind == "republish_last":
        if not published:
            raise ValueError("bad_position")
        source = published[0]
        return {"action": "republish_last",
                "source_id": source["id"],
                "caption": _clean_text(action.get("caption"), 1024),
                "delete_original": bool(
                    action.get("delete_original", True))}
    if kind == "delete_last_channels":
        raw = action.get("channel_names") or []
        if not isinstance(raw, list) or len(raw) > 25:
            raise ValueError("bad_channel")
        names, seen = [], set()
        for item in raw:
            name = str(item or "").strip()[:200]
            if name and name.lower() not in seen:
                seen.add(name.lower())
                names.append(name)
        all_channels = bool(action.get("all_channels"))
        if not all_channels and not names:
            raise ValueError("bad_channel")
        return {"action": "delete_last_channels",
                "channel_names": names,
                "all_channels": all_channels}
    if kind == "recycle_post":
        source = _post_at(published, action.get("position"))
        offset = action.get("day_offset", 1)
        if not isinstance(offset, int) or isinstance(offset, bool) \
                or not 0 <= offset <= 62:
            raise ValueError("bad_time")
        hour, minute = core.parse_time_of_day(
            str(action.get("time") or "20:00"))
        return {"action": "recycle_post",
                "source_id": source["id"],
                "text": _clean_text(action.get("text")),
                "day_offset": offset,
                "time": f"{hour:02d}:{minute:02d}"}
    return None


def _clock_text(time_of_day: str, lang: str = "ar") -> str:
    """'20:00' -> '8:00 مساءً' / '8:00 pm' for summaries."""
    try:
        hour, minute = core.parse_time_of_day(time_of_day)
    except Exception:
        return str(time_of_day)
    shown = hour % 12 or 12
    if str(lang or "").lower().startswith("en"):
        suffix = "am" if hour < 12 else "pm"
    else:
        suffix = "صباحًا" if hour < 12 else "مساءً"
    return f"{shown}:{minute:02d} {suffix}"


def summarize_content(plan: dict, lang: str = "ar",
                      tz_name: str = "Asia/Riyadh") -> str:
    en = lang == "en"
    kind = plan["action"]
    if kind == "create_post":
        when = plan.get("new_time")
        head = "Create and schedule this post:" if en \
            else "إنشاء وجدولة هذا المنشور:"
        tail = ("\n\nTime: " if en else "\n\nالوقت: ") + (
            core.format_dt(when, tz_name, lang) if when
            else ("you pick it next" if en else "تختاره بعد التأكيد"))
        return head + "\n\n" + plan["text"] + tail
    if kind == "create_posts":
        def _day(offset):
            if en:
                return ("today" if offset == 0 else
                        "tomorrow" if offset == 1 else
                        f"in {offset} days")
            return ("اليوم" if offset == 0 else
                    "بكرة" if offset == 1 else
                    f"بعد {offset} أيام")
        lines = [f"{i}. ({_day(p['day_offset'])} "
                 f"{_clock_text(p['time'], lang)}) "
                 f"{p['text'][:120]}"
                 for i, p in enumerate(plan["posts"], start=1)]
        head = (f"Create and schedule {len(lines)} posts:"
                if en else
                f"إنشاء وجدولة {len(lines)} منشور:")
        return head + "\n\n" + "\n".join(lines)
    if kind == "rewrite_post":
        head = (f"Replace post {plan['position']} with:"
                if en else
                f"استبدال المنشور رقم {plan['position']} بـ:")
        return head + "\n\n" + plan["text"]
    if kind == "republish_last":
        if en:
            head = ("Delete the last published post from "
                    f"{plan.get('channel_title') or 'your channel'} "
                    "and republish it with this caption:")
        else:
            head = ("حذف آخر منشور منشور في "
                    f"{plan.get('channel_title') or 'قناتك'} "
                    "وإعادة نشره بهذا الوصف:")
        return head + "\n\n" + plan["caption"]
    if kind == "recycle_post":
        head = "Republish an old post in new wording:" if en \
            else "إعادة نشر منشور قديم بصياغة جديدة:"
        offset = plan["day_offset"]
        day = (("today" if offset == 0 else "tomorrow" if offset == 1
                else f"in {offset} days") if en else
               ("اليوم" if offset == 0 else "بكرة" if offset == 1
                else f"بعد {offset} أيام"))
        return (head + "\n\n" + plan["text"]
                + f"\n\n({day} {_clock_text(plan['time'], lang)})")
    return plan.get("message", "")


def _gemini_json(parts: list, opener=None) -> dict:
    key = api_key()
    if not key:
        raise ValueError("not_enabled")
    payload = {"contents": [{"parts": parts}],
               "generationConfig": {"temperature": 0.4,
                                    "responseMimeType":
                                        "application/json"}}
    data = _request_gemini(payload, opener=opener, timeout=60)
    try:
        text = data["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError, TypeError) as exc:
        _record_error(model_name(), "-", "رد بدون محتوى من Gemini")
        raise ValueError("gemini_unavailable") from exc
    cleaned = text.strip().strip("`")
    if cleaned.lower().startswith("json"):
        cleaned = cleaned[4:].strip()
    try:
        result = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ValueError("gemini_unavailable") from exc
    if not isinstance(result, dict):
        raise ValueError("gemini_unavailable")
    return result


def _image_part(mime: str, data: bytes) -> dict:
    import base64
    return {"inline_data": {"mime_type": mime or "image/jpeg",
                            "data": base64.b64encode(data).decode()}}


def call_gemini_captions(images: list, lang: str = "ar",
                         opener=None) -> list[str]:
    """One fitting caption per photo, in order. images: [(mime, bytes)]"""
    parts = [{"text":
              "Write one short, fitting caption for each photo, in "
              "the same order, in "
              + ("English" if lang == "en" else "Arabic")
              + ". Each caption suits what is actually visible in "
              "that photo, differs from the others, no hashtags "
              "unless natural. Reply JSON only: "
              '{"captions":["...","..."]}'}]
    parts += [_image_part(mime, data) for mime, data in images]
    result = _gemini_json(parts, opener=opener)
    captions = result.get("captions")
    if not isinstance(captions, list) \
            or len(captions) != len(images) \
            or not all(isinstance(c, str) and c.strip()
                       and len(c) <= 1024 for c in captions):
        raise ValueError("gemini_unavailable")
    return [c.strip() for c in captions]


_ALL_CHANNELS_WORDS = (
    "كل قنواتي", "جميع قنواتي", "كل القنوات", "جميع القنوات",
    "all my channels", "all channels", "every channel")


def wants_all_channels(request_text: str) -> bool:
    low = (request_text or "").lower()
    return any(w in low for w in _ALL_CHANNELS_WORDS)


def call_gemini_photo_publish(image, request_text: str,
                              channel_titles: list[str],
                              tz_name: str, now: datetime,
                              opener=None) -> dict:
    """Understand publishing this photo to one, several named, or
    ALL of the user's own channels, each with its own caption in
    the language/style asked for (or fitting that channel).
    Returns targets=[{channel_name, caption}, ...] plus
    new_time/immediate, or clarify when ambiguous. caption and
    channel_name mirror the first target for older callers."""
    mime, data = image
    prompt = (
        "The user sent this photo with a request in Arabic or "
        "English to publish it to one, several, or all of their "
        "own Telegram channels, each with its own fitting "
        "caption.\n"
        f"Current time: {now.isoformat()} ({tz_name}).\n"
        "Their channels: " + (", ".join(channel_titles) or "(none)")
        + "\nReply JSON only, one of:\n"
        '{"targets":[{"channel_name":"exact channel name from '
        'the list","caption":"caption for THIS channel, based on '
        'what the photo shows"}],'
        '"new_time":"YYYY-MM-DD HH:MM local time",'
        '"immediate":false}\n'
        '{"clarify":"question in the user language"} when the '
        "time is ambiguous or missing (and not immediate), a "
        "named channel is not in the list, or which channels "
        "are meant is unclear.\n"
        "Channel selection: named channels -> exactly those. "
        "«كل قنواتي» / all my channels -> one target for EVERY "
        "channel in the list. «قناتين» with no names -> both "
        "channels when the list has exactly two, otherwise "
        "clarify which two. No channel named and no count -> "
        "one target with empty channel_name.\n"
        "Captions: a DIFFERENT caption per channel, in the "
        "language/style the user asked for each (e.g. one in "
        "Arabic and one in English), or, when they say a "
        "caption fitting each channel («وصف مناسب حسب "
        "القناة»), tailored to that channel's name/audience. "
        "Keep each caption concise (under 300 characters) when "
        "there are several channels.\n"
        '"انشرها الحين" / publish now means immediate:true and '
        "new_time empty; a publish request with no time at all "
        "also means immediate:true. اليوم/بكرة with a clock "
        "time means that day at that local time; if already "
        "past today, use tomorrow only when the user said "
        "بكرة, otherwise clarify.\n"
        f"User request: {request_text}")
    result = _gemini_json([{"text": prompt}, _image_part(mime, data)],
                          opener=opener)
    if result.get("clarify"):
        return {"clarify": _clean_text(result["clarify"], 500)}
    raw_targets = result.get("targets")
    if not isinstance(raw_targets, list) or not raw_targets:
        # Older single-channel shape, still accepted.
        raw_targets = [{"channel_name": result.get("channel_name"),
                        "caption": result.get("caption")}]
    if len(raw_targets) > max(1, len(channel_titles)):
        return {"clarify": "عدد القنوات اللي فهمته أكبر من "
                           "قنواتك. اكتب أسماء القنوات بالضبط."}
    targets, seen = [], set()
    for item in raw_targets:
        if not isinstance(item, dict):
            raise ValueError("gemini_unavailable")
        name = str(item.get("channel_name") or "").strip()[:200]
        caption = _clean_text(item.get("caption"), 1024)
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        targets.append({"channel_name": name, "caption": caption})
    if wants_all_channels(request_text):
        wanted = {t.strip().lower() for t in channel_titles if t}
        got = {t["channel_name"].lower() for t in targets}
        if got != wanted:
            return {"clarify": "طلبت كل قنواتك، بس ما قدرت "
                               "أجهز وصفًا لكل قناة. جرّب مرة "
                               "ثانية أو سمِّ القنوات."}
    immediate = bool(result.get("immediate"))
    new_time = ""
    if not immediate:
        raw = str(result.get("new_time") or "").strip()
        if not raw:
            return {"clarify": "متى أنشرها بالضبط؟ اكتب اليوم "
                               "والساعة، أو قل انشرها الحين."}
        when = core.parse_when(raw, tz_name)
        if when <= datetime.now(timezone.utc):
            return {"clarify": "الوقت اللي فهمته صار في الماضي. "
                               "اكتب وقتًا قادمًا بوضوح."}
        new_time = core.iso(when)
    return {"targets": targets,
            "caption": targets[0]["caption"],
            "channel_name": targets[0]["channel_name"],
            "new_time": new_time, "immediate": immediate}


# ------------------------------------------- support/review/translate
EXTRA_ACTIONS = ("support", "review_post", "translate_channel",
                 "trend_ideas", "comment_reply")
ALLOWED_ACTIONS = ALLOWED_ACTIONS + EXTRA_ACTIONS


def review_warnings(post: dict, posts: list[dict]) -> list[str]:
    """Deterministic pre-publish checks (links, duplicates, time)."""
    warnings = []
    content = post.get("content") or {}
    text = (content.get("text") or post.get("caption") or "")
    for url in re.findall(r"https?://[^\s]+", text):
        if "." not in url.split("://", 1)[1].split("/")[0]:
            warnings.append(f"رابط يبدو ناقصًا: {url}")
    if "http" in text and "://" not in text:
        warnings.append("فيه كلمة http بدون رابط كامل.")
    duplicates = [p for p in posts if p["id"] != post["id"]
                  and ((p.get("content") or {}).get("text")
                       or p.get("caption") or "") == text and text]
    if duplicates:
        warnings.append("نفس النص مكرر في منشور مجدول آخر.")
    when = core.parse_iso(post.get("scheduled_at"))
    if when and when <= datetime.now(timezone.utc):
        warnings.append("وقت النشر صار في الماضي.")
    if content.get("type") in ("photo", "video") \
            and not (post.get("caption") or "").strip():
        warnings.append("الوسائط بدون وصف.")
    if len(text) > 3500:
        warnings.append("النص طويل جدًا وقد يُقتطع.")
    return warnings


def validate_extra_action(action: dict, posts: list[dict]):
    kind = action.get("action")
    if kind in ("support", "comment_reply"):
        return {"action": kind,
                "message": _clean_text(action.get("message"), 3000)}
    if kind == "review_post":
        post = _post_at(posts, action.get("position"))
        return {"action": kind, "post_ids": [post["id"]],
                "position": action["position"],
                "message": str(action.get("message") or "").strip()
                [:2000],
                "warnings": review_warnings(post, posts)}
    if kind == "trend_ideas":
        ideas = action.get("ideas")
        if not isinstance(ideas, list) or not 1 <= len(ideas) <= 10:
            raise ValueError("bad_caption")
        cleaned = [_clean_text(i, 300) for i in ideas]
        return {"action": kind, "ideas": cleaned,
                "message": str(action.get("message") or "").strip()
                [:1000]}
    if kind == "translate_channel":
        raw = action.get("translations")
        if not isinstance(raw, list) or not raw \
                or len(raw) > len(posts):
            raise ValueError("bad_caption")
        items = []
        for item in raw:
            if not isinstance(item, dict):
                raise ValueError("bad_caption")
            post = _post_at(posts, item.get("position"))
            items.append({"post_id": post["id"],
                          "text": _clean_text(item.get("text"))})
        return {"action": kind, "items": items,
                "post_ids": [i["post_id"] for i in items],
                "channel_name": str(
                    action.get("channel_name") or "").strip(),
                "language": str(action.get("language") or "").strip()}
    return None


def extra_plan_cost(plan: dict) -> int:
    if plan.get("action") == "translate_channel":
        return max(1, len(plan.get("items") or []))
    return plan_cost(plan)


# ------------------------------------- seasonal / best time / copy
SEASONAL_TEMPLATES = {
    "ramadan": ["تهنئة رمضان", "نصيحة يومية في رمضان",
                "وصفة إفطار سريعة", "دعاء اليوم", "تنظيم وقت رمضان"],
    "eid": ["تهنئة العيد", "أفكار زيارات العيد", "حلويات العيد",
            "رسالة معايدة للمتابعين"],
    "national_day": ["تهنئة اليوم الوطني السعودي",
                     "معلومة عن الوطن", "ألوان العلم ومعانيها",
                     "مشاركة المتابعين احتفالهم"],
    "school": ["بداية الدراسة: تنظيم الحقيبة", "نصائح مذاكرة",
               "وجبة مدرسية صحية", "تحفيز الطلاب"],
    "year_end": ["حصاد السنة", "أهداف السنة الجديدة",
                 "أفضل منشوراتنا هذا العام", "رسالة شكر للمتابعين"],
}
MORE_ACTIONS = ("best_time", "copy_schedule")
ALLOWED_ACTIONS = ALLOWED_ACTIONS + MORE_ACTIONS


def validate_more_action(action: dict):
    kind = action.get("action")
    if kind == "best_time":
        hour = action.get("hour")
        if not isinstance(hour, int) or isinstance(hour, bool) \
                or not 0 <= hour <= 23:
            raise ValueError("bad_time")
        return {"action": kind, "hour": hour,
                "message": _clean_text(action.get("message"), 1500)}
    if kind == "copy_schedule":
        return {"action": kind,
                "source_name": str(action.get("source_name")
                                   or "").strip(),
                "target_name": str(action.get("target_name")
                                   or "").strip(),
                "caption_suffix": str(action.get("caption_suffix")
                                      or "").strip()[:200]}
    return None


def parse_telegram_link(url: str):
    m = re.search(r"t\.me/(?:s/)?([A-Za-z0-9_]{3,})/(\d+)", url or "")
    return (m.group(1), m.group(2)) if m else None


def fetch_telegram_post(url: str, opener=None) -> dict:
    """Fetch a public Telegram post's text/photo via its embed page.

    Raises ValueError('link_unavailable') when the post is private,
    deleted, or has no readable content; caller offers forwarding.
    """
    parsed = parse_telegram_link(url)
    if not parsed:
        raise ValueError("link_unavailable")
    username, msg_id = parsed
    embed = f"https://t.me/{username}/{msg_id}?embed=1"
    req = urllib.request.Request(
        embed, headers={"User-Agent": "Mozilla/5.0"})
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(req, timeout=20) as resp:
            html = resp.read().decode("utf-8", "replace")
    except Exception as exc:
        raise ValueError("link_unavailable") from exc
    text = ""
    m = re.search(
        r'class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>',
        html, re.S)
    if m:
        raw = re.sub(r"<br\s*/?>", "\n", m.group(1))
        raw = re.sub(r"<[^>]+>", "", raw)
        import html as html_module
        text = html_module.unescape(raw).strip()
    photo = ""
    m = re.search(
        r"tgme_widget_message_photo_wrap[^>]*"
        r"background-image:url\('([^']+)'\)", html)
    if m:
        photo = m.group(1)
    if not text and not photo:
        raise ValueError("link_unavailable")
    return {"text": text[:3500], "photo_url": photo,
            "source": f"@{username}/{msg_id}"}


# Plan tiers for assistant features (owner/admin unlimited).
# Free: basic management by words. Basic: + writing, photo captions,
# photo publish, analysis. Pro/Teams: everything else.
PLAN_FEATURES = {
    "free": {"list_pending", "set_caption", "reschedule_post",
             "reschedule_batch", "delete_posts", "clarify",
             "support", "review_post"},
    "basic": {"create_post", "rewrite_post", "analyze",
              "batch_captions", "photo_publish", "republish_last",
              "delete_last_channels"},
    "pro": {"create_posts", "translate_channel", "trend_ideas",
            "comment_reply", "recycle_post", "best_time",
            "copy_schedule", "link_repost", "seasonal",
            "channel_stats"},
}
PLAN_ORDER = ("free", "basic", "pro", "teams")


def feature_allowed(plan: str, feature: str,
                    unlimited: bool = False) -> bool:
    if unlimited or plan in ("pro", "teams"):
        return True
    allowed = set(PLAN_FEATURES["free"])
    if plan == "basic":
        allowed |= PLAN_FEATURES["basic"]
    return feature in allowed


def required_plan(feature: str) -> str:
    if feature in PLAN_FEATURES["free"]:
        return "free"
    if feature in PLAN_FEATURES["basic"]:
        return "basic"
    return "pro"
