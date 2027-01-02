"""Word-request actions added 2027-01-01 (Khaled: «سويها كلها»).

Ten features, all behind the assistant's preview-and-confirm flow:
publish to all/several channels (same or per-channel times), edit a
published caption, pin/unpin the last post, polls, personal
reminders, link summaries, repeating a published post, pausing /
resuming publishing, channel signature, and an instant balance /
plan answer. Gemini only interprets; validation, channel ownership
and execution live here and in bot.py. Nothing runs before the user
confirms the exact preview (the balance answer is read-only).
"""
from __future__ import annotations

import html as html_module
import ipaddress
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import core

ACTIONS = ("publish_channels", "edit_published_caption", "pin_last",
           "create_poll", "reminder", "repeat_post",
           "pause_publishing", "resume_publishing", "set_signature")

PROMPT_LINES = (
    '- {"action":"publish_channels","text":"full post text",'
    '"channel_names":["exact own channel name",...],'
    '"all_channels":false,"new_time":"YYYY-MM-DD HH:MM",'
    '"immediate":false,"times":[{"channel_name":"name",'
    '"new_time":"YYYY-MM-DD HH:MM"}]} publish/schedule ONE text '
    "post to several named own channels or ALL own channels "
    "(«انشرها في كل قنواتي بكرة 8», «انشر ذا في قناتي الأولى "
    "8 والثانية 9»). times only when channels have DIFFERENT "
    "times; otherwise new_time/immediate applies to all. "
    "immediate true for «الحين».\n"
    '- {"action":"edit_published_caption","channel_names":'
    '["exact own channel name",...],"all_channels":false,'
    '"caption":"new caption"} edit the caption/text of the LAST '
    "post the bot published in each named own channel (or all), "
    "after publishing («عدّل وصف آخر منشور في القناتين إلى "
    "كذا»). Per-channel captions: use \"captions\":"
    '[{"channel_name":"name","caption":"..."}] instead.\n'
    '- {"action":"pin_last","channel_names":["exact own channel '
    'name",...],"all_channels":false,"pin":true} pin (pin true) '
    "or unpin (pin false) the last post the bot published in "
    "each named own channel or all («ثبّت آخر منشور», «فك "
    "تثبيت آخر منشور»).\n"
    '- {"action":"create_poll","question":"poll question",'
    '"options":["option 1","option 2"],'
    '"channel_names":["exact own channel name"],'
    '"all_channels":false,"new_time":"YYYY-MM-DD HH:MM",'
    '"immediate":false} create a poll from the request '
    "(«سوّ استطلاع رأي عن كذا وانشره»): write the question and "
    "2-10 sensible options yourself when the user only gave a "
    "topic. No channel named: empty channel_names.\n"
    '- {"action":"reminder","text":"what to remind about",'
    '"minutes":120} personal reminder («ذكّرني بعد ساعتين '
    "بكذا»): minutes from now, or \"new_time\":"
    '"YYYY-MM-DD HH:MM" for an exact local time.\n'
    '- {"action":"repeat_post","position":N,'
    '"new_time":"YYYY-MM-DD HH:MM","immediate":false} repeat a '
    "previously published post AS IS (same media/caption) from "
    "the published list above («كرر منشور أمس اليوم» = the "
    "published post from yesterday; position in that list). "
    "This differs from recycle_post, which rewrites wording.\n"
    '- {"action":"pause_publishing","channel_names":'
    '["exact own channel name",...],"all_channels":false,'
    '"days":7} pause publishing for a number of days in named '
    "own channels or all («أوقف النشر أسبوع»); scheduled posts "
    "are postponed, never deleted.\n"
    '- {"action":"resume_publishing","channel_names":'
    '["exact own channel name",...],"all_channels":false} '
    "resume publishing now («استأنف النشر», «شغّل النشر»).\n"
    '- {"action":"set_signature","channel_names":'
    '["exact own channel name"],"all_channels":false,'
    '"signature":"signature text"} set the channel signature '
    "appended under future posts («غيّر توقيع قناتي إلى كذا»). "
    "Empty signature removes it.\n"
)


def _one_line(value, limit=120):
    """Channel titles/names are user-controlled: one line only,
    so a crafted title cannot forge extra preview/result lines
    (line injection) or reorder them with bidi controls."""
    if not isinstance(value, (str, int, float)) \
            or isinstance(value, bool):
        return "-"
    text = " ".join(re.sub(
        r"[\x00-\x1f\x7f\u2028\u2029\u202a-\u202e\u2066-\u2069"
        r"\u200b-\u200f\ufeff]+", " ", str(value)).split())
    return text[:limit].strip() or "-"


def _clean(value, limit=3500):
    text = str(value or "").strip()
    if not text or len(text) > limit:
        raise ValueError("bad_caption")
    return text


def _names(action):
    raw = action.get("channel_names") or []
    if not isinstance(raw, list) or len(raw) > 25:
        raise ValueError("bad_channel")
    names, seen = [], set()
    for item in raw:
        name = str(item or "").strip()[:200]
        if name and name.lower() not in seen:
            seen.add(name.lower())
            names.append(name)
    return names, core.safe_bool(action.get("all_channels"))


def _when(action, tz_name, required=False):
    """(iso_time, immediate) from new_time/immediate fields."""
    if action.get("immediate"):
        return "", True
    raw = str(action.get("new_time") or "").strip()
    if not raw:
        if required:
            raise ValueError("bad_time")
        return "", False
    when = core.parse_when(raw, tz_name)
    if when <= datetime.now(timezone.utc):
        raise ValueError("past_time")
    return core.iso(when), False


def validate(action, posts, published, tz_name):
    """Normalized plan or None when not one of these actions."""
    if not isinstance(action, dict):
        return None
    kind = action.get("action")
    if kind not in ACTIONS:
        return None
    names, all_channels = _names(action)
    if kind == "publish_channels":
        if not names and not all_channels:
            raise ValueError("bad_channel")
        plan = {"action": kind, "text": _clean(action.get("text")),
                "channel_names": names, "all_channels": all_channels}
        plan["new_time"], plan["immediate"] = _when(action, tz_name)
        if not plan["new_time"] and not plan["immediate"]:
            plan["immediate"] = True
        times = {}
        for item in action.get("times") or []:
            if not isinstance(item, dict):
                raise ValueError("bad_time")
            when_iso, _imm = _when(item, tz_name, required=True)
            times[str(item.get("channel_name") or "").strip()
                  .lower()] = when_iso
        plan["times"] = times
        return plan
    if kind == "edit_published_caption":
        if not names and not all_channels:
            raise ValueError("bad_channel")
        captions = {}
        for item in action.get("captions") or []:
            if not isinstance(item, dict):
                raise ValueError("bad_caption")
            captions[str(item.get("channel_name") or "").strip()
                     .lower()] = _clean(item.get("caption"), 1024)
        caption = str(action.get("caption") or "").strip()
        if not captions and not caption:
            raise ValueError("bad_caption")
        if len(caption) > 1024:
            raise ValueError("bad_caption")
        return {"action": kind, "channel_names": names,
                "all_channels": all_channels, "caption": caption,
                "captions": captions}
    if kind == "pin_last":
        if not names and not all_channels:
            names = []  # unnamed: bot resolves the only channel
        return {"action": kind, "channel_names": names,
                "all_channels": all_channels,
                "pin": core.safe_bool(action.get("pin", True), True)}
    if kind == "create_poll":
        question = _clean(action.get("question"), 300)
        raw = action.get("options")
        if not isinstance(raw, list) or not 2 <= len(raw) <= 10:
            raise ValueError("bad_caption")
        options = [_clean(o, 100) for o in raw]
        if len(set(options)) != len(options):
            raise ValueError("bad_caption")
        plan = {"action": kind, "question": question,
                "options": options, "channel_names": names,
                "all_channels": all_channels}
        plan["new_time"], plan["immediate"] = _when(action, tz_name)
        if not plan["new_time"] and not plan["immediate"]:
            plan["immediate"] = True
        _close = action.get("close_hours") or action.get("poll_close_hours")
        if isinstance(_close,(int,float)) and not isinstance(_close,bool) and 1 <= _close <= 24*30:
            plan["poll_close_hours"] = int(_close)
        return plan
    if kind == "reminder":
        text = _clean(action.get("text"), 500)
        if action.get("new_time"):
            when_iso, _imm = _when(action, tz_name, required=True)
        else:
            minutes = action.get("minutes")
            if not isinstance(minutes, (int, float)) \
                    or isinstance(minutes, bool) \
                    or not 1 <= minutes <= 60 * 24 * 60:
                raise ValueError("bad_time")
            when_iso = core.iso(datetime.now(timezone.utc)
                                + timedelta(minutes=float(minutes)))
        return {"action": kind, "text": text, "remind_at": when_iso}
    if kind == "repeat_post":
        position = action.get("position")
        if not isinstance(position, int) \
                or isinstance(position, bool) \
                or not 1 <= position <= len(published):
            raise ValueError("bad_position")
        plan = {"action": kind,
                "source_id": published[position - 1]["id"],
                "position": position}
        plan["new_time"], plan["immediate"] = _when(action, tz_name)
        if not plan["new_time"] and not plan["immediate"]:
            plan["immediate"] = True
        return plan
    if kind == "pause_publishing":
        days = action.get("days", 7)
        if not isinstance(days, (int, float)) \
                or isinstance(days, bool) or not 0 < days <= 365:
            raise ValueError("bad_time")
        return {"action": kind, "channel_names": names,
                "all_channels": all_channels, "days": float(days)}
    if kind == "resume_publishing":
        return {"action": kind, "channel_names": names,
                "all_channels": all_channels}
    if kind == "set_signature":
        signature = str(action.get("signature") or "").strip()
        if len(signature) > 500:
            raise ValueError("bad_caption")
        return {"action": kind, "channel_names": names,
                "all_channels": all_channels,
                "signature": signature}
    return None


def _when_text(plan, lang, tz_name):
    if plan.get("immediate"):
        return "immediately after confirm" if lang == "en" \
            else "فورًا بعد التأكيد"
    return core.format_dt(plan.get("new_time"), tz_name, lang)


def _targets_text(plan, lang):
    titles = [_one_line(t.get("channel_title"))
              for t in plan.get("targets") or []]
    if titles:
        return "، ".join(titles) if lang != "en" else ", ".join(titles)
    names = plan.get("channel_names") or []
    if plan.get("all_channels"):
        return "all your channels" if lang == "en" else "كل قنواتك"
    return "، ".join(_one_line(n) for n in names) if names else (
        "your channel" if lang == "en" else "قناتك")


def summarize(plan, lang="ar", tz_name="Asia/Riyadh"):
    en = lang == "en"
    kind = plan["action"]
    where = _targets_text(plan, lang)
    if kind == "publish_channels":
        lines = [("Publish this post to: " if en
                  else "نشر هذا المنشور في: ") + where, "",
                 plan["text"], ""]
        for t in plan.get("targets") or []:
            when = t.get("new_time")
            lines.append("- " + _one_line(t.get("channel_title")) + ": "
                         + (core.format_dt(when, tz_name, lang)
                            if when else _when_text(plan, lang,
                                                    tz_name)))
        if not plan.get("targets"):
            lines.append(("Time: " if en else "الوقت: ")
                         + _when_text(plan, lang, tz_name))
        return "\n".join(lines)
    if kind == "edit_published_caption":
        lines = [("Edit the caption of the last published post in: "
                  if en else
                  "تعديل وصف آخر منشور منشور في: ") + where, ""]
        for t in plan.get("targets") or []:
            cap = t.get("caption") or plan.get("caption") or ""
            known = t.get("known", True)
            lines.append("- " + _one_line(t.get("channel_title")) + ": "
                         + (cap if known else (
                             "I do not know its last bot-published "
                             "post; skipped." if en else
                             "ما أعرف آخر منشور نشره البوت فيها، "
                             "فتُتخطى.")))
        if not plan.get("targets"):
            lines.append(plan.get("caption") or "")
        return "\n".join(lines)
    if kind == "pin_last":
        verb = ("Pin" if plan.get("pin") else "Unpin") if en else \
            ("تثبيت" if plan.get("pin") else "فك تثبيت")
        lines = [verb + (" the last published post in: " if en
                         else " آخر منشور منشور في: ") + where, ""]
        for t in plan.get("targets") or []:
            lines.append("- " + _one_line(t.get("channel_title")) + ": "
                         + (str(t.get("caption") or "")[:120]
                            if t.get("known", True) else (
                                "unknown last post; skipped."
                                if en else
                                "ما أعرف آخر منشور فيها، فتُتخطى.")))
        return "\n".join(lines)
    if kind == "create_poll":
        lines = [("Create this poll in: " if en
                  else "إنشاء استطلاع الرأي في: ") + where, "",
                 plan["question"], ""]
        lines += [f"{i}. {o}" for i, o in
                  enumerate(plan["options"], start=1)]
        lines += ["", ("Time: " if en else "الوقت: ")
                  + _when_text(plan, lang, tz_name)]
        return "\n".join(lines)
    if kind == "reminder":
        return (("Remind you at " if en else "أذكّرك في ")
                + core.format_dt(plan["remind_at"], tz_name, lang)
                + (" about:\n\n" if en else " بـ:\n\n")
                + plan["text"])
    if kind == "repeat_post":
        return (("Repeat this published post as is in " if en
                 else "تكرار هذا المنشور المنشور كما هو في ")
                + (_one_line(plan.get("channel_title"))
                   if plan.get("channel_title") else where)
                + ":\n\n" + str(plan.get("preview_text") or "")[:500]
                + "\n\n" + ("Time: " if en else "الوقت: ")
                + _when_text(plan, lang, tz_name))
    if kind == "pause_publishing":
        days = plan["days"]
        days = int(days) if days == int(days) else days
        return (("Pause publishing for " + str(days)
                 + " day(s) in: " + where
                 + "\n\nScheduled posts are postponed, not deleted; "
                   "publishing resumes automatically, or say "
                   "\"resume publishing\".") if en else
                ("إيقاف النشر مؤقتًا " + str(days) + " يوم في: "
                 + where
                 + "\n\nالمجدول يتأجل ولا يُحذف، ويرجع النشر "
                   "تلقائيًا بعد المدة، أو قل «استأنف النشر»."))
    if kind == "resume_publishing":
        return (("Resume publishing now in: " + where) if en
                else ("استئناف النشر الحين في: " + where))
    if kind == "set_signature":
        if not plan.get("signature"):
            return (("Remove the signature from: " + where) if en
                    else ("حذف توقيع: " + where))
        return (("Set this signature under future posts in: "
                 + where + "\n\n" + plan["signature"]) if en else
                ("تعيين هذا التوقيع تحت المنشورات الجاية في: "
                 + where + "\n\n" + plan["signature"]))
    return ""


# ------------------------------------------------------- link summary
_URL_RE = re.compile(r"https?://[^\s<>\"]+")


def find_link(text):
    match = _URL_RE.search(text or "")
    return match.group(0).rstrip(".,)؛،") if match else ""


def wants_link_summary(text):
    low = (text or "").lower()
    return bool(find_link(text)) and any(w in low for w in (
        "لخص", "ملخص", "summar", "انشر ذا الرابط", "انشر الرابط",
        "publish this link", "post this link"))


def _ip_blocked(ip) -> bool:
    return (ip.is_private or ip.is_loopback or ip.is_reserved
            or ip.is_link_local or ip.is_multicast
            or ip.is_unspecified)


def _host_blocked(host):
    host = (host or "").strip().lower().strip("[]")
    if not host or host in ("localhost",) \
            or host.endswith((".local", ".internal")):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return _ip_blocked(ip)


def _url_blocked(url) -> bool:
    """SSRF guard: scheme, literal host, and every DNS answer must
    be public. A domain resolving to a private/metadata address is
    blocked, not just a literal private IP in the URL."""
    parsed = urllib.parse.urlparse(url or "")
    try:
        port = parsed.port
    except ValueError:
        return True
    if parsed.scheme not in ("http", "https") \
            or _host_blocked(parsed.hostname) \
            or port not in (None, 80, 443):
        return True
    host = (parsed.hostname or "").strip("[]")
    try:
        ipaddress.ip_address(host)
        return False  # literal already checked above
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return True
    if not infos:
        return True
    for info in infos:
        try:
            if _ip_blocked(ipaddress.ip_address(info[4][0])):
                return True
        except ValueError:
            return True
    return False


class _GuardedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-validate every redirect hop; a public URL must not bounce
    the fetch into a private address."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if _url_blocked(newurl):
            raise ValueError("link_unavailable")
        return super().redirect_request(
            req, fp, code, msg, headers, newurl)


def fetch_link_text(url, opener=None):
    """Readable text of a public web page. Raises
    ValueError('link_unavailable') when it cannot be read."""
    if opener is None and _url_blocked(url):
        raise ValueError("link_unavailable")
    if opener is not None:
        parsed = urllib.parse.urlparse(url or "")
        if parsed.scheme not in ("http", "https") \
                or _host_blocked(parsed.hostname):
            raise ValueError("link_unavailable")
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0"})
    open_fn = opener or urllib.request.build_opener(
        _GuardedRedirectHandler()).open
    try:
        with open_fn(req, timeout=20) as resp:
            raw = resp.read(600_000)
            charset = "utf-8"
            headers = getattr(resp, "headers", None)
            if headers is not None:
                try:
                    charset = headers.get_content_charset() or charset
                except Exception:
                    pass
    except Exception as exc:
        raise ValueError("link_unavailable") from exc
    if isinstance(raw, (bytes, bytearray)):
        try:
            page = raw.decode(charset, "replace")
        except (LookupError, ValueError):
            # A server naming a bogus charset must not crash the
            # request; fall back to utf-8 like a missing header.
            page = raw.decode("utf-8", "replace")
    else:
        page = str(raw)
    title = ""
    match = re.search(r"<title[^>]*>(.*?)</title>", page,
                      re.S | re.I)
    if match:
        title = html_module.unescape(
            re.sub(r"<[^>]+>", " ", match.group(1))).strip()
    page = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ",
                  page, flags=re.S | re.I)
    text = html_module.unescape(re.sub(r"<[^>]+>", " ", page))
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) < 80:
        raise ValueError("link_unavailable")
    return {"title": title[:300], "text": text[:8000], "url": url}


def call_gemini_link_summary(page, request_text, channel_titles,
                             opener=None):
    """Summarize a fetched page into a channel-ready post."""
    import ai_assistant
    prompt = (
        "The user wants this web page published to their Telegram "
        "channel with a fitting summary. Write the post in the "
        "user's language, concise, with the source link at the "
        "end. Use only facts in the page text; never invent.\n"
        "Their channels: " + (", ".join(
            _one_line(t) for t in channel_titles
            if isinstance(t, str) and t.strip()) or "(none)")
        + "\nReply JSON only: "
        '{"text":"full post text including the link",'
        '"channel_name":"exact own channel name or empty",'
        '"all_channels":false}\n'
        f"Page title: {page.get('title')}\n"
        f"Page URL: {page.get('url')}\n"
        f"Page text: {page.get('text')}\n\n"
        f"User request: {request_text}")
    result = ai_assistant._gemini_json(
        [{"text": prompt}], opener=opener)
    text = _clean(result.get("text"), 3500)
    if page.get("url") and page["url"] not in text:
        text = (text + "\n\n" + page["url"])[:3500]
    return {"text": text,
            "channel_name": str(result.get("channel_name")
                                or "").strip()[:200],
            "all_channels": bool(result.get("all_channels"))}


# ------------------------------------------------------------- balance
_BALANCE_PATTERNS = (
    r"كم باقي من رصيدي", r"رصيدي وخطتي", r"كم رصيدي",
    r"وش خطتي", r"ما هي خطتي", r"خطتي ورصيدي",
    r"how much (balance|credit)", r"my (balance|plan|credits)\b",
    r"remaining (balance|credits?)")
_BALANCE_RE = re.compile("|".join(_BALANCE_PATTERNS), re.IGNORECASE)


def is_balance_request(text):
    return bool(_BALANCE_RE.search(text or ""))


def balance_text(bot, uid, lang="ar"):
    """Instant read-only answer: plan, balance, expiry, usage."""
    plan = bot.user_plan(uid)
    sub = bot.subscription(uid) or {}
    remaining = bot.ai_credits_remaining(uid)
    month_limit = bot.ai_assistant.monthly_limit(
        plan, unlimited=bot.is_unlimited(uid))
    addons = bot.user_addons(uid)
    tz_name = bot.user_timezone(uid)
    if lang == "en":
        name = "Owner/Admin (unlimited)" if plan == "owner" \
            else bot.PLAN_NAMES_EN.get(plan, plan)
        lines = ["Your plan and balance", "",
                 f"Plan: {name}"]
        if plan not in ("free", "owner") and sub.get("expires_at"):
            lines.append("Expires: " + core.format_dt(
                sub["expires_at"], tz_name, lang))
        lines.append("Smart-request balance this month: "
                     + ("unlimited" if remaining is None else
                        f"{remaining} of {month_limit}"))
        if addons.get("ai_balance"):
            lines.append("Extra purchased requests: "
                         f"{addons['ai_balance']}")
        lines.append(f"Channels: {bot.channel_count(uid)} of "
                     f"{bot.plan_limit(uid, 'channels') or 'unlimited'}")
        lines.append(f"Scheduled posts: {bot.pending_count(uid)} of "
                     f"{bot.plan_limit(uid, 'posts') or 'unlimited'}")
        return "\n".join(lines)
    name = "المالك/الأدمن (بدون حد)" if plan == "owner" \
        else core.PLANS.get(plan, {}).get("name", plan)
    lines = ["خطتك ورصيدك", "", f"الخطة: {name}"]
    if plan not in ("free", "owner") and sub.get("expires_at"):
        lines.append("تنتهي: " + core.format_dt(
            sub["expires_at"], tz_name, lang))
    lines.append("رصيد أوامرك الكتابية هذا الشهر: "
                 + ("بدون حد" if remaining is None else
                    f"{remaining} من {month_limit}"))
    if addons.get("ai_balance"):
        lines.append(f"طلبات إضافية مشتراة: {addons['ai_balance']}")
    lines.append(f"القنوات: {bot.channel_count(uid)} من "
                 f"{bot.plan_limit(uid, 'channels') or 'بدون حد'}")
    lines.append(f"المنشورات المجدولة: {bot.pending_count(uid)} من "
                 f"{bot.plan_limit(uid, 'posts') or 'بدون حد'}")
    return "\n".join(lines)


# ---------------------------------------------------- target resolving
def resolve_targets(bot, uid, plan):
    """Fill plan['targets'] from the user's OWN channels only.

    Returns False when a named channel is not exactly one of the
    user's own (caller clarifies, publishes nothing). For
    edit/pin, each target carries the last bot-published post of
    that channel, or known=False when the bot does not know it.
    """
    channels = bot.own_channels_all(uid)
    if plan.get("all_channels"):
        chosen = list(channels)
    elif plan.get("channel_names"):
        chosen, seen = [], set()
        for name in plan["channel_names"]:
            matches = bot.match_channels(channels, name)
            if len(matches) != 1:
                return False
            if matches[0]["id"] not in seen:
                seen.add(matches[0]["id"])
                chosen.append(matches[0])
    elif len(channels) == 1:
        chosen = list(channels)
    else:
        return False
    if not chosen:
        return False
    published = bot.ai_own_published(uid, limit=200)
    targets = []
    for channel in chosen:
        target = {"channel_id": channel["id"],
                  "channel_title": channel.get("title")}
        title_key = (channel.get("title") or "").strip().lower()
        if plan["action"] == "publish_channels":
            target["new_time"] = (plan.get("times") or {}).get(
                title_key, "")
        if plan["action"] == "edit_published_caption":
            target["caption"] = (plan.get("captions") or {}).get(
                title_key) or plan.get("caption") or ""
        if plan["action"] in ("edit_published_caption", "pin_last"):
            post = next(
                (x for x in published
                 if x.get("channel_doc") == channel["id"]
                 and x.get("message_id") and x.get("channel_id")),
                None)
            target["post_id"] = post["id"] if post else ""
            target["caption"] = target.get("caption") or (
                ((post.get("caption")
                  or (post.get("content") or {}).get("text")
                  or "")[:160]) if post else "")
            target["known"] = post is not None
        targets.append(target)
    plan["targets"] = targets
    return True


def apply_signature(channel, content, caption):
    """Append the channel signature under a post, once."""
    signature = str((channel or {}).get("signature") or "").strip()
    if not signature or (content or {}).get("type") == "poll":
        return content, caption
    if (content or {}).get("type") == "text":
        text = content.get("text") or ""
        if signature in text:
            return content, caption
        return {**content,
                "text": (text.rstrip() + "\n\n" + signature)[:4096]}, \
            caption
    caption = caption or ""
    if signature in caption:
        return content, caption
    return content, (caption.rstrip()
                     + ("\n\n" if caption.strip() else "")
                     + signature)[:1024]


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

    if kind == "reminder":
        doc = {"id": core.new_id("rem_"), "user_id": uid,
               "text": plan["text"], "remind_at": plan["remind_at"],
               "status": "pending",
               "created_at": core.iso(datetime.now(timezone.utc))}
        store.put("reminders", doc["id"], doc)
        await bot.show_ai(update, context, notice=tr(
            lang,
            "تمام، أذكّرك في "
            + core.format_dt(plan["remind_at"],
                             bot.user_timezone(uid))
            + " بـ: " + plan["text"],
            "Done, I will remind you at "
            + core.format_dt(plan["remind_at"],
                             bot.user_timezone(uid), lang)
            + " about: " + plan["text"]))
        return True

    if kind == "repeat_post":
        source = next((x for x in bot.ai_own_published(uid, limit=200)
                       if x["id"] == plan.get("source_id")), None)
        channel = next((c for c in bot.own_channels_all(uid)
                        if source and c["id"]
                        == source.get("channel_doc")), None)
        if source is None or channel is None:
            await bot.show_ai(update, context, notice=tr(
                lang, "تغيرت بياناتك، فما نفذت شيئًا.",
                "Your data changed; nothing was changed."))
            return True
        if await bot.limit_hit(update, context, "posts", adding=1):
            return True
        when = datetime.now(timezone.utc) if plan.get("immediate") \
            else core.parse_iso(plan["new_time"])
        post = bot.make_post(
            channel, dict(source.get("content") or {}), when,
            source.get("caption") or "",
            buttons=list(source.get("buttons") or []),
            created_by=uid)
        # An intentional repeat must not be eaten by dedup.
        post["allow_duplicate"] = True
        store.put("posts", post["id"], post)
        if plan.get("immediate"):
            await bot.publish_due(context.application)
            fresh = store.get("posts", post["id"]) or {}
            notice = tr(
                lang,
                f"كررت المنشور في {_one_line(channel.get('title'))}."
                if fresh.get("status") == "published" else
                "ما اكتمل التكرار الحين، وبيعاد تلقائيًا. "
                "شيّك سجل النشر.",
                f"Repeated the post in {_one_line(channel.get('title'))}."
                if fresh.get("status") == "published" else
                "Repeat did not complete yet; it will retry.")
        else:
            notice = tr(
                lang,
                "جدولت تكرار المنشور في "
                f"{_one_line(channel.get('title'))} "
                + core.format_dt(when, bot.user_timezone(uid)) + ".",
                f"Scheduled the repeat in {_one_line(channel.get('title'))} "
                "for " + core.format_dt(
                    when, bot.user_timezone(uid), lang) + ".")
        await bot.show_pending(update, context, notice=notice)
        return True

    # Channel-target actions re-verify ownership at execution.
    if not resolve_targets(bot, uid, plan):
        await bot.show_ai(update, context, notice=tr(
            lang, "تغيرت قنواتك، فما نفذت شيئًا.",
            "Your channels changed; nothing was changed."))
        return True
    own = {c["id"]: c for c in bot.own_channels_all(uid)}
    targets = plan["targets"]

    if kind in ("publish_channels", "create_poll"):
        if await bot.limit_hit(update, context, "posts",
                               adding=len(targets)):
            return True
        posts = []
        for target in targets:
            channel = own[target["channel_id"]]
            raw_when = target.get("new_time") or plan.get("new_time")
            when = core.parse_iso(raw_when) if raw_when \
                else datetime.now(timezone.utc)
            if kind == "create_poll":
                content = {"type": "poll",
                           "question": plan["question"],
                           "options": list(plan["options"]),
                           "text": plan["question"]}
                caption = ""
            else:
                content = {"type": "text", "text": plan["text"]}
                caption = ""
            post = bot.make_post(channel, content, when, caption,
                                 created_by=uid)
            if kind == "create_poll" and plan.get("poll_close_hours"):
                post["poll_close_hours"] = plan["poll_close_hours"]
            store.put("posts", post["id"], post)
            posts.append((channel, post))
        if any(p["scheduled_at"] <= core.iso(
                datetime.now(timezone.utc)) for _c, p in posts):
            await bot.publish_due(context.application)
        lines = [tr(lang, "النتيجة:", "Results:"), ""]
        for channel, post in posts:
            fresh = store.get("posts", post["id"]) or {}
            when_text = core.format_dt(
                post["scheduled_at"], bot.user_timezone(uid), lang)
            if fresh.get("status") == "published":
                lines.append(tr(
                    lang, f"- {_one_line(channel.get('title'))}: نُشر.",
                    f"- {_one_line(channel.get('title'))}: published."))
            elif fresh.get("status") == "pending":
                lines.append(tr(
                    lang,
                    f"- {_one_line(channel.get('title'))}: مجدول {when_text}.",
                    f"- {_one_line(channel.get('title'))}: scheduled "
                    f"{when_text}."))
            else:
                lines.append(tr(
                    lang,
                    f"- {_one_line(channel.get('title'))}: ما نُشر "
                    f"({fresh.get('status')}). شيّك سجل النشر.",
                    f"- {_one_line(channel.get('title'))}: not published "
                    f"({fresh.get('status')})."))
        await bot.show_pending(update, context,
                               notice="\n".join(lines))
        return True

    if kind in ("edit_published_caption", "pin_last"):
        published = {x["id"]: x
                     for x in bot.ai_own_published(uid, limit=200)}
        lines = [tr(lang, "النتيجة:", "Results:"), ""]
        for target in targets:
            title = _one_line(target.get("channel_title"))
            post = published.get(target.get("post_id") or "")
            if not target.get("known") or post is None:
                lines.append(tr(
                    lang,
                    f"- {title}: ما أعرف آخر منشور نشره البوت "
                    "فيها، فما غيرت شيئًا.",
                    f"- {title}: I do not know its last "
                    "bot-published post; nothing changed."))
                continue
            try:
                if kind == "pin_last":
                    if plan.get("pin"):
                        await context.bot.pin_chat_message(
                            post["channel_id"], post["message_id"])
                    else:
                        await context.bot.unpin_chat_message(
                            post["channel_id"], post["message_id"])
                    lines.append(tr(
                        lang,
                        f"- {title}: "
                        + ("ثبّت آخر منشور." if plan.get("pin")
                           else "فككت تثبيت آخر منشور."),
                        f"- {title}: "
                        + ("pinned." if plan.get("pin")
                           else "unpinned.")))
                else:
                    caption = target.get("caption") or ""
                    content = post.get("content") or {}
                    if content.get("type") == "text":
                        await context.bot.edit_message_text(
                            caption, chat_id=post["channel_id"],
                            message_id=post["message_id"])
                        post["content"] = {**content,
                                           "text": caption}
                    else:
                        await context.bot.edit_message_caption(
                            chat_id=post["channel_id"],
                            message_id=post["message_id"],
                            caption=caption)
                        post["caption"] = caption
                    store.put("posts", post["id"], post)
                    lines.append(tr(
                        lang, f"- {title}: عدّلت الوصف.",
                        f"- {title}: caption edited."))
            except bot.TelegramError as exc:
                lines.append(tr(
                    lang, f"- {title}: ما قدرت ({exc}).",
                    f"- {title}: could not do it ({exc})."))
        await bot.show_ai(update, context,
                          notice="\n".join(lines))
        return True

    if kind in ("pause_publishing", "resume_publishing",
                "set_signature"):
        lines = [tr(lang, "النتيجة:", "Results:"), ""]
        for target in targets:
            channel = own[target["channel_id"]]
            title = _one_line(channel.get("title"))
            if kind == "pause_publishing":
                until = datetime.now(timezone.utc) + timedelta(
                    days=plan["days"])
                channel["paused"] = True
                channel["paused_until"] = core.iso(until)
                store.put("channels", channel["id"], channel)
                lines.append(tr(
                    lang,
                    f"- {title}: أوقفت النشر حتى "
                    + core.format_dt(until,
                                     bot.user_timezone(uid))
                    + ". المجدول يتأجل ولا يُحذف.",
                    f"- {title}: paused until "
                    + core.format_dt(until,
                                     bot.user_timezone(uid), lang)
                    + ". Scheduled posts are postponed."))
            elif kind == "resume_publishing":
                channel["paused"] = False
                channel.pop("paused_until", None)
                store.put("channels", channel["id"], channel)
                lines.append(tr(
                    lang, f"- {title}: استأنفت النشر.",
                    f"- {title}: publishing resumed."))
            else:
                channel["signature"] = plan.get("signature") or ""
                store.put("channels", channel["id"], channel)
                lines.append(tr(
                    lang,
                    f"- {title}: "
                    + ("عيّنت التوقيع." if plan.get("signature")
                       else "حذفت التوقيع."),
                    f"- {title}: "
                    + ("signature set." if plan.get("signature")
                       else "signature removed.")))
        if kind == "resume_publishing":
            await bot.publish_due(context.application)
        await bot.show_ai(update, context,
                          notice="\n".join(lines))
        return True
    return False


# --------------------------------------------------------- scheduler
async def reminders_check(bot, app, now=None):
    """Send due personal reminders once, in their time."""
    now = now or datetime.now(timezone.utc)
    sent = 0
    for doc in bot.store.list("reminders"):
        if doc.get("status") != "pending":
            continue
        when = core.parse_iso(doc.get("remind_at"))
        if when is None or when > now:
            continue
        uid = doc.get("user_id")
        lang = bot.user_language(uid) if uid else "ar"
        text = bot.tr(lang, "تذكير:\n\n", "Reminder:\n\n") \
            + str(doc.get("text") or "")
        try:
            await app.bot.send_message(uid, text)
        except bot.TelegramError:
            continue  # retry next tick
        doc["status"] = "sent"
        doc["sent_at"] = core.iso(now)
        bot.store.put("reminders", doc["id"], doc)
        sent += 1
    return sent


async def resume_expired_pauses(bot, app, now=None):
    """Auto-resume channels whose pause duration ended."""
    now = now or datetime.now(timezone.utc)
    resumed = []
    for channel in bot.store.list("channels"):
        if not channel.get("paused"):
            continue
        until = core.parse_iso(channel.get("paused_until"))
        if until is None or until > now:
            continue
        channel["paused"] = False
        channel.pop("paused_until", None)
        bot.store.put("channels", channel["id"], channel)
        resumed.append(channel)
        owner = channel.get("added_by")
        if owner:
            lang = bot.user_language(owner)
            try:
                await app.bot.send_message(owner, bot.tr(
                    lang,
                    f"رجع النشر تلقائيًا في {_one_line(channel.get('title'))} "
                    "بعد انتهاء الإيقاف المؤقت.",
                    "Publishing resumed automatically in "
                    f"{_one_line(channel.get('title'))}."))
            except bot.TelegramError:
                pass
    if resumed:
        await bot.publish_due(app)
    return resumed
