"""Helpers that make Gemini's reading of a request safer and richer."""
from __future__ import annotations

import re
from datetime import datetime

import core

WEEKDAYS = ("Monday/الاثنين", "Tuesday/الثلاثاء", "Wednesday/الأربعاء",
            "Thursday/الخميس", "Friday/الجمعة", "Saturday/السبت",
            "Sunday/الأحد")

EXAMPLES = (
    "Examples of colloquial requests and their JSON:\n"
    "«ودّه بكرة» (post 2 was just discussed) -> "
    '{"action":"reschedule_post","position":2,"shift_hours":24}\n'
    "«شيل اللي عن القهوة» -> delete_posts with the position whose text "
    "is about coffee\n"
    "«أجّل حق الخميس ساعتين» -> reschedule_post on the Thursday post, "
    "shift_hours 2\n"
    "«امسح صور قناة الأخبار» -> "
    '{"action":"select_posts","operation":"delete",'
    '"filter":{"channel":"الأخبار","type":"photo"}}\n'
    "«كل منشورات الجمعة أخّرها ساعة إلا الأول» -> "
    '{"action":"select_posts","operation":"shift","shift_hours":1,'
    '"filter":{"weekday":4},"except_positions":[1]}\n'
    "«زبطه» with no clear target -> clarify with options\n"
)

SELECT_RULE = (
    '- {"action":"select_posts","operation":"delete"|"shift",'
    '"shift_hours":H,"filter":{"channel":"name","weekday":0-6 (Monday=0),'
    '"type":"text|photo|video|audio|document","keyword":"word"},'
    '"except_positions":[N]} for every pending post matching ALL the '
    "filter fields. Use it for conditions; at least one filter field.\n")


def weekday(value, tz_name: str) -> str:
    when = core.parse_iso(value) if isinstance(value, str) else value
    return WEEKDAYS[when.astimezone(core.tz(tz_name)).weekday()] \
        if when else "-"


def post_text(post: dict) -> str:
    return " ".join(str(post.get("caption")
                        or (post.get("content") or {}).get("text")
                        or "").split())


def _norm(text) -> str:
    return re.sub("[أإآ]", "ا", str(text or "").strip().lower())


def expand_selection(action: dict, posts: list[dict],
                     tz_name: str) -> dict:
    """Turn select_posts into an ordinary action on exact positions.

    Anything unknown or empty becomes a question: a filter is never
    silently widened."""
    if action.get("action") == "compound":
        return {**action, "steps": [
            expand_selection(s, posts, tz_name)
            for s in action.get("steps") or []]}
    if action.get("action") != "select_posts":
        return action
    ask = {"action": "clarify",
           "message": "ما لقيت منشورات تطابق الشرط، وضّح أي منشورات "
                      "تقصد. / No post matches; which ones?"}
    rule = action.get("filter")
    if not isinstance(rule, dict) or not rule or set(rule) - {
            "channel", "weekday", "type", "keyword"} \
            or any(v in (None, "") for v in rule.values()):
        return ask
    skip = {p for p in action.get("except_positions") or []
            if isinstance(p, int)}
    chosen = []
    for position, post in enumerate(posts, start=1):
        if position in skip:
            continue
        if "channel" in rule and _norm(rule["channel"]) not in _norm(
                post.get("channel_title")):
            continue
        if "weekday" in rule:
            when = core.parse_iso(post.get("scheduled_at"))
            if not when or str(when.astimezone(core.tz(tz_name))
                               .weekday()) != str(rule["weekday"]):
                continue
        if "type" in rule and (post.get("content") or {}).get(
                "type", "text") != rule["type"]:
            continue
        if "keyword" in rule and _norm(rule["keyword"]) not in _norm(
                post_text(post)):
            continue
        chosen.append(position)
    if not chosen:
        return ask
    if action.get("operation") == "delete":
        return {"action": "delete_posts", "positions": chosen}
    if action.get("operation") == "shift":
        return {"action": "reschedule_batch", "positions": chosen,
                "shift_hours": action.get("shift_hours")}
    return ask


def problem_with(action: dict, posts: list[dict], now: datetime,
                 tz_name: str) -> str:
    """A mistake worth asking Gemini to look at once more."""
    steps = action.get("steps") if action.get("action") == "compound" \
        else [action]
    for step in steps or []:
        kind = step.get("action")
        numbers = []
        if kind in ("set_caption", "reschedule_post", "rewrite_post",
                    "review_post"):
            numbers = [step.get("position")]
        elif kind == "delete_posts" and not step.get("all") \
                and step.get("last_n") is None:
            numbers = step.get("positions") or [None]
        if any(not isinstance(n, int) or not 1 <= n <= len(posts)
               for n in numbers):
            return (f"{kind} used a position that is not in the list "
                    f"(there are {len(posts)} posts)")
        if kind == "reschedule_post" and step.get("new_time"):
            try:
                when = core.parse_when(str(step["new_time"]), tz_name)
            except ValueError:
                when = None
            if when is None or when <= now:
                return "new_time is unreadable or in the past"
        if kind == "reschedule_post" and not step.get("new_time") \
                and step.get("shift_hours") is None:
            return "reschedule_post needs shift_hours or new_time"
    return ""


def correction_note(previous_reply: str, problem: str) -> str:
    return ("\nYour previous reply was: " + previous_reply[:600]
            + f"\nProblem: {problem}. Reply again with one correct JSON. "
            "If the user meant a post or time that does not exist, use "
            "clarify; never swap in a different post.")


_ALIAS = re.compile(
    r"^(?:سم|سمّ|سمي|لقب|لقّب)\s+قناة\s+(.+?)\s+باختصار\s+(.+)$"
    r"|^(?:nickname|alias)\s+channel\s+(.+?)\s+as\s+(.+)$", re.I)


def parse_alias(text: str):
    match = _ALIAS.match(str(text or "").strip())
    if not match:
        return None
    title, alias = [g for g in match.groups() if g is not None]
    title, alias = title.strip(" «»\"'"), alias.strip(" «»\"'.")
    return (title, alias[:30]) if title and alias else None


def apply_aliases(text: str, aliases: dict, titles: dict) -> str:
    """Replace «قناة <alias>» only; the same word elsewhere stays."""
    for alias, channel_id in list((aliases or {}).items())[:20]:
        title = titles.get(channel_id)
        if not title:
            continue
        text = re.sub(
            r"((?:[وبل]|لل)?(?:قناة|القناة|channel)\s+)"
            + re.escape(alias) + r"(?!\w)",
            lambda m, t=title: m.group(1) + t, text, flags=re.I)
    return text


def is_harder(text: str) -> bool:
    """Extra shapes worth the stronger model when a slot is free."""
    low = _norm(text)
    every = any(w in low for w in ("كل ", "جميع", "all ", "every"))
    condition = any(w in low for w in (
        "الا ", "ما عدا", "except", "اللي ", "قناة", "الجمعة", "السبت",
        "الاحد", "الاثنين", "الثلاثاء", "الاربعاء", "الخميس"))
    return every and condition


def summary_line(plan: dict, posts: list[dict], tz_name: str,
                 en: bool = False) -> str:
    """One short sentence naming the posts about to be touched."""
    by_id = {p["id"]: p for p in posts}
    verbs = {"delete_posts": ("تحذف", "delete"),
             "delete_matching": ("تحذف", "delete"),
             "reschedule_post": ("تغيّر موعد", "move"),
             "reschedule_batch": ("تغيّر موعد", "move"),
             "set_caption": ("تغيّر وصف", "edit")}
    parts = []
    for step in plan.get("steps") or [plan]:
        verb = verbs.get(step.get("action"))
        ids = [i for i in step.get("post_ids") or [] if i in by_id]
        if not verb or not ids:
            continue
        first = by_id[ids[0]]
        name = post_text(first)[:30] or weekday(
            first.get("scheduled_at"), tz_name)
        more = len(ids) - 1
        extra = (f" و{more} غيره" if not en else f" and {more} more") \
            if more else ""
        parts.append(f"{verb[1] if en else verb[0]} «{name}»{extra}")
    if not parts:
        return ""
    lead = "In short: " if en else "باختصار: "
    return lead + (" ثم " if not en else ", then ").join(parts)
