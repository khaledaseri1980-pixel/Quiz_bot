"""Fifth flexible-feature pack (Khaled 2027-01-01: «سويها كلها
الا ١ و ١٠»). Eight features, all behind preview-and-confirm:
weekly digest post, translate ALL scheduled posts in place,
two-outcome ready posts chosen by one tap, media-library topic
classification, comment reply that actually publishes, scheduling
around an event/matches, short+long article versions for two
channels, and a channel-silence alarm. Voice publishing (1) and
photos-to-video (10) were explicitly excluded and are NOT here.
Gemini only interprets/writes; ownership, validation and execution
live here and in bot.py. Nothing runs before the user confirms.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

import core
import milestone_actions

ACTIONS = ("weekly_digest_post", "translate_all_scheduled",
           "conditional_posts", "classify_library",
           "comment_reply_publish", "event_schedule",
           "article_two_versions", "silence_alert")

PROMPT_LINES = (
    '- {"action":"weekly_digest_post","text":"one digest post '
    'summarizing this week published posts above",'
    '"channel_name":"optional exact own channel",'
    '"new_time":"YYYY-MM-DD HH:MM","immediate":false} weekly '
    "summary of the channel's posts published as ONE post "
    "(«سوّ ملخص أسبوعي لمنشوراتي وانشره»). Use only the "
    "published posts above; if none, clarify.\n"
    '- {"action":"translate_all_scheduled","language":"en",'
    '"items":[{"position":1,"text":"translated text"},...]} '
    "translate EVERY pending scheduled post above IN PLACE to "
    "that language («غيّر لغة كل المجدول للإنجليزي»): one item "
    "per position, all positions, same posts and times, no new "
    "channel. This differs from translate_channel (copy to "
    "another channel).\n"
    '- {"action":"conditional_posts","channel_name":"optional",'
    '"expires_at":"YYYY-MM-DD HH:MM optional",'
    '"options":[{"label":"فوز","text":"full ready post"},'
    '{"label":"خسارة","text":"full ready post"}]} two ready '
    "posts for two outcomes, user picks one by tap when the "
    "event ends («انشر ذا إذا فاز فريقي», win/lose posts). "
    "Write both texts yourself from the topic given. "
    "expires_at only when the user gave a deadline; after it "
    "neither outcome can be chosen.\n"
    '- {"action":"classify_library"} classify the media library '
    "by topic automatically («رتّب صوري حسب الموضوع», "
    "«صنّف مكتبة الوسائط»).\n"
    '- {"action":"comment_reply_publish","comment":"the pasted '
    'comment","text":"the reply to publish",'
    '"channel_name":"optional exact own channel"} write a reply '
    "to the pasted comment AND publish it in the channel after "
    "preview («اكتب ردًا على ذا التعليق وانشره»). Only when "
    "they ask to publish; a mere suggestion is comment_reply.\n"
    '- {"action":"event_schedule","event_name":"match/event",'
    '"channel_name":"optional","items":[{"text":"post",'
    '"new_time":"YYYY-MM-DD HH:MM"},...]} schedule posts '
    "around an event/matches whose times the user gave "
    "(«جدول منشوراتي حول مباريات فريقي»): before/during/after "
    "posts at exact local times derived from the given times. "
    "If no event times were given, clarify and ask for them.\n"
    '- {"action":"article_two_versions","short_text":"short '
    'version","long_text":"long version",'
    '"short_channel":"exact own channel",'
    '"long_channel":"exact own channel",'
    '"new_time":"YYYY-MM-DD HH:MM","immediate":false} short '
    "and long versions of the given article for two channels "
    "(«سوّ نسخة مختصرة من ذا المقال» لقناتين).\n"
    '- {"action":"silence_alert","days":1,"enabled":true,'
    '"channel_names":["exact own channel",...],'
    '"all_channels":false} alert the user if publishing stops '
    "for that many days («نبهني إذا وقف النشر يوم» = days 1); "
    "enabled false stops it.\n"
)


def _clean(value, limit=3500):
    if isinstance(value, (dict, list, bool)):
        raise ValueError("bad_caption")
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
        name = milestone_actions.channel_name_value(item)
        if name and name.lower() not in seen:
            seen.add(name.lower())
            names.append(name)
    return names, core.safe_bool(action.get("all_channels"))


def _when(action, tz_name):
    if action.get("immediate") is True:
        return "", True
    raw = str(action.get("new_time") or "").strip()
    if not raw:
        return "", True
    when = core.parse_when(raw, tz_name)
    if when <= datetime.now(timezone.utc) \
            or when > datetime.now(timezone.utc) \
            + timedelta(days=366):
        raise ValueError("past_time")
    return core.iso(when), False


def validate(action, posts, published, tz_name):
    """Normalized plan or None when not one of these actions."""
    kind = action.get("action")
    if kind not in ACTIONS:
        return None
    if kind == "weekly_digest_post":
        if not published:
            raise ValueError("bad_position")
        plan = {"action": kind, "text": _clean(action.get("text")),
                "channel_name": milestone_actions.channel_name_value(
                                    action.get("channel_name"))}
        plan["new_time"], plan["immediate"] = _when(action, tz_name)
        return plan
    if kind == "translate_all_scheduled":
        raw = action.get("items")
        if not posts or not isinstance(raw, list) \
                or len(raw) != len(posts):
            raise ValueError("bad_caption")
        items, seen = [], set()
        for item in raw:
            if not isinstance(item, dict):
                raise ValueError("bad_caption")
            pos = item.get("position")
            if not isinstance(pos, int) or isinstance(pos, bool) \
                    or not 1 <= pos <= len(posts) or pos in seen:
                raise ValueError("bad_position")
            seen.add(pos)
            items.append({"position": pos,
                          "post_id": posts[pos - 1]["id"],
                          "text": _clean(item.get("text"))})
        items.sort(key=lambda i: i["position"])
        return {"action": kind, "items": items,
                "language": str(action.get("language")
                                or "").strip()[:40]}
    if kind == "conditional_posts":
        raw = action.get("options")
        if not isinstance(raw, list) or len(raw) != 2:
            raise ValueError("bad_caption")
        options = [{"label": _clean(o.get("label"), 40),
                    "text": _clean(o.get("text"))}
                   for o in raw if isinstance(o, dict)]
        if len(options) != 2 \
                or options[0]["label"] == options[1]["label"]:
            raise ValueError("bad_caption")
        plan = {"action": kind, "options": options,
                "channel_name": milestone_actions.channel_name_value(
                                    action.get("channel_name"))}
        expires = milestone_actions.parse_expiry(action, tz_name)
        if expires:
            plan["expires_at"] = expires
        return plan
    if kind == "classify_library":
        return {"action": kind}
    if kind == "comment_reply_publish":
        return {"action": kind,
                "comment": _clean(action.get("comment"), 1000),
                "text": _clean(action.get("text")),
                "channel_name": milestone_actions.channel_name_value(
                                    action.get("channel_name"))}
    if kind == "event_schedule":
        raw = action.get("items")
        if not isinstance(raw, list) or not 1 <= len(raw) <= 20:
            raise ValueError("bad_caption")
        items = []
        for item in raw:
            if not isinstance(item, dict):
                raise ValueError("bad_caption")
            when_iso, _imm = _when(
                {"new_time": item.get("new_time")}, tz_name)
            if not when_iso:
                raise ValueError("bad_time")
            items.append({"text": _clean(item.get("text")),
                          "new_time": when_iso})
        seen_items, unique = set(), []
        for item in items:
            key = (item["text"], item["new_time"])
            if key not in seen_items:
                seen_items.add(key)
                unique.append(item)
        items = unique
        items.sort(key=lambda i: i["new_time"])
        return {"action": kind, "items": items,
                "event_name": str(action.get("event_name")
                                  or "").strip()[:200],
                "channel_name": milestone_actions.channel_name_value(
                                    action.get("channel_name"))}
    if kind == "article_two_versions":
        plan = {"action": kind,
                "short_text": _clean(action.get("short_text")),
                "long_text": _clean(action.get("long_text")),
                "short_channel":
                    milestone_actions.channel_name_value(
                        action.get("short_channel")),
                "long_channel":
                    milestone_actions.channel_name_value(
                        action.get("long_channel"))}
        if not plan["short_channel"] or not plan["long_channel"]:
            raise ValueError("bad_channel")
        plan["new_time"], plan["immediate"] = _when(action, tz_name)
        return plan
    if kind == "silence_alert":
        names, all_channels = _names(action)
        days = action.get("days", 1)
        if isinstance(days, str):
            digits = days.strip().translate(str.maketrans(
                "٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789"))
            try:
                days = float(digits) if len(digits) <= 12 else -1
            except ValueError:
                days = -1
        if not isinstance(days, (int, float)) \
                or isinstance(days, bool) or not 0 < days <= 90:
            raise ValueError("bad_time")
        return {"action": kind, "days": float(days),
                "enabled": action.get("enabled", True) is True,
                "channel_names": names,
                "all_channels": all_channels}
    return None


def plan_cost(plan):
    kind = plan.get("action")
    if kind == "translate_all_scheduled":
        return max(1, len(plan.get("items") or []))
    if kind == "event_schedule":
        return max(1, len(plan.get("items") or []))
    if kind in ("classify_library", "silence_alert"):
        return 0
    if kind == "article_two_versions":
        return 2
    return 1


# ------------------------------------------------- library topics
TOPICS = (
    ("سيارات", ("سيارة", "سيارات", "محرك سيارة", "car", "auto")),
    ("كهرباء", ("كهرب", "محرك", "قاطع", "مكيف", "ثلاج", "غسال",
                "سخان", "مصباح", "بطاري", "مولد", "electric",
                "motor", "fridge", "battery")),
    ("طبخ", ("طبخ", "وصفة", "وصفات", "أكل", "مطبخ", "قهوة",
              "recipe", "food", "cooking")),
    ("رياضة", ("مباراة", "كرة", "فريق", "هدف", "رياضة", "نادي",
                "match", "football", "sport")),
    ("تقنية", ("هاتف", "جوال", "كمبيوتر", "تطبيق", "برمج",
                "ذكاء", "phone", "computer", "app", "tech")),
    ("تعليم", ("درس", "تعليم", "لغة", "إنجليزي", "انجليزي",
                "مدرسة", "lesson", "english", "learn")),
    ("طبيعة", ("طبيعة", "بحر", "جبل", "شجرة", "حيوان", "قطة",
                "كلب", "nature", "sea", "animal")),
    ("أخبار", ("خبر", "أخبار", "عاجل", "news")),
)


def classify_item(item):
    """Topic from caption/file name only (no image vision); honest
    fallback «أخرى» when nothing matches."""
    if not isinstance(item, dict):
        return "أخرى"
    content = item.get("content")
    if not isinstance(content, dict):
        content = {}
    hay = " ".join([str(item.get("caption") or ""),
                    str(content.get("file_name") or "")]).lower()
    if not hay.strip():
        return "أخرى"
    for topic, words in TOPICS:
        for w in words:
            if w.isascii():
                # Word boundaries: "car" must not match "card",
                # "app" must not match "happy", "sea" not "search".
                if re.search(r"\b" + re.escape(w) + r"s?\b", hay):
                    return topic
            elif w in hay:
                return topic
    return "أخرى"


# ------------------------------------------------------- enriching
def _resolve_one(bot, uid, name):
    """Exactly one own channel for a title / document id /
    @username / chat_id reference; similar names never guessed
    (shared resolver with milestone_actions)."""
    return milestone_actions.resolve_channel_ref(
        bot.own_channels_all(uid), name,
        match_fn=getattr(bot, "match_channels", None))


def enrich(bot, uid, plan):
    """Fill channel/assignment details for the preview. False when
    a named channel is not exactly one of the user's own."""
    kind = plan["action"]
    if kind in ("weekly_digest_post", "conditional_posts",
                "comment_reply_publish", "event_schedule"):
        channel = _resolve_one(bot, uid, plan.get("channel_name"))
        if channel is None:
            return False
        plan["channel_id"] = channel["id"]
        plan["channel_title"] = channel.get("title")
        return True
    if kind == "article_two_versions":
        short = _resolve_one(bot, uid, plan["short_channel"])
        long = _resolve_one(bot, uid, plan["long_channel"])
        if short is None or long is None or short["id"] == long["id"]:
            return False
        plan["short_channel_id"] = short["id"]
        plan["short_channel_title"] = short.get("title")
        plan["long_channel_id"] = long["id"]
        plan["long_channel_title"] = long.get("title")
        return True
    if kind == "silence_alert":
        channels = bot.own_channels_all(uid)
        if plan.get("all_channels"):
            chosen = list(channels)
        elif plan.get("channel_names"):
            chosen, seen = [], set()
            for name in plan["channel_names"]:
                channel = milestone_actions.resolve_channel_ref(
                    channels, name,
                    match_fn=getattr(bot, "match_channels", None))
                if channel is None:
                    return False
                if channel["id"] not in seen:
                    seen.add(channel["id"])
                    chosen.append(channel)
        elif len(channels) == 1:
            chosen = list(channels)
        else:
            return False
        if not chosen:
            return False
        plan["targets"] = [{"channel_id": c["id"],
                            "channel_title": c.get("title")}
                           for c in chosen]
        return True
    if kind == "classify_library":
        items = [m for m in bot.store.list("media")
                 if isinstance(m, dict) and m.get("id")
                 and m.get("added_by") == uid]
        def _label(m):
            caption = m.get("caption")
            if isinstance(caption, str) and caption:
                return caption[:60]
            content = m.get("content")
            name = content.get("file_name") \
                if isinstance(content, dict) else ""
            return name[:60] if isinstance(name, str) else ""
        assignments = [{"media_id": m["id"],
                        "topic": classify_item(m),
                        "label": _label(m)}
                       for m in items]
        counts = {}
        for a in assignments:
            counts[a["topic"]] = counts.get(a["topic"], 0) + 1
        plan["assignments"] = assignments
        plan["counts"] = counts
        return True
    if kind == "translate_all_scheduled":
        pending = {p["id"]: p for p in bot.ai_own_pending(uid)}
        for item in plan["items"]:
            post = pending.get(item["post_id"])
            if post is None:
                return False
            content = post.get("content")
            if not isinstance(content, dict):
                content = {}
            old = content.get("text")
            if not isinstance(old, str) or not old:
                caption = post.get("caption")
                old = caption if isinstance(caption, str) else ""
            item["channel_title"] = post.get("channel_title")
            item["old_text"] = old[:120]
            item["is_caption"] = content.get("type") != "text"
            item["skipped"] = bool(item["is_caption"]
                                   and len(item["text"]) > 1024)
        return True
    return True


def summarize(plan, lang="ar", tz_name="Asia/Riyadh"):
    en = lang == "en"
    kind = plan["action"]
    when = (("immediately after confirm" if en
             else "فورًا بعد التأكيد") if plan.get("immediate")
            else core.format_dt(plan.get("new_time"), tz_name, lang))
    if kind == "weekly_digest_post":
        return ((f"Publish this weekly digest in "
                 f"{plan.get('channel_title')} ({when}):\n\n"
                 if en else
                 f"نشر ملخص الأسبوع ذا في "
                 f"{plan.get('channel_title')} ({when}):\n\n")
                + plan["text"])
    if kind == "translate_all_scheduled":
        lines = [(f"Translate all {len(plan['items'])} scheduled "
                  f"post(s) in place to {plan.get('language') or ''}"
                  " (same posts, same times):" if en else
                  f"ترجمة كل المنشورات المجدولة "
                  f"({len(plan['items'])}) في مكانها إلى "
                  f"{plan.get('language') or ''} "
                  "(نفس المنشورات والأوقات):"), ""]
        for it in plan["items"]:
            note = ""
            if it.get("skipped"):
                note = (" [skipped: caption too long]" if en
                        else " [يُتخطى: الوصف أطول من حد الوسائط]")
            lines.append(f"{it['position']}. {it['text'][:140]}"
                         + note)
        return "\n".join(lines)
    if kind == "conditional_posts":
        lines = [(f"Prepare two ready posts for "
                  f"{plan.get('channel_title')}; after confirming, "
                  "you pick one by tap when the event ends and "
                  "only that one publishes:" if en else
                  f"تجهيز منشورين جاهزين لقناة "
                  f"{plan.get('channel_title')}؛ بعد التأكيد "
                  "تختار واحدًا بضغطة وقت انتهاء الحدث، وينشر "
                  "المختار فقط:"), ""]
        for o in plan["options"]:
            lines += [o["label"] + ":", o["text"], ""]
        if plan.get("expires_at"):
            lines.append(
                ("Expires " if en else "ينتهي ")
                + core.format_dt(plan["expires_at"], tz_name, lang)
                + ("; after that neither outcome can be chosen."
                   if en else
                   "؛ وبعدها ما ينختار أي احتمال."))
        return "\n".join(lines).strip()
    if kind == "classify_library":
        counts = plan.get("counts") or {}
        if not counts:
            return ("Your media library is empty; nothing to "
                    "classify." if en else
                    "مكتبة الوسائط فاضية، ما فيه شيء يتصنف.")
        lines = [("Classify the media library by topic "
                  "(from captions/file names; items with no "
                  "matching words go to «أخرى»):" if en else
                  "تصنيف مكتبة الوسائط حسب الموضوع (من الوصف "
                  "واسم الملف؛ وما لا يطابق يروح «أخرى»):"), ""]
        lines += [f"- {topic}: {n}" for topic, n in
                  sorted(counts.items(), key=lambda kv: -kv[1])]
        lines += ["", ("After that, searching the library by a "
                       "topic word finds its items." if en else
                       "وبعدها بحث المكتبة بكلمة الموضوع يطلع "
                       "عناصره.")]
        return "\n".join(lines)
    if kind == "comment_reply_publish":
        return ((f"Reply to this comment and publish the reply "
                 f"in {plan.get('channel_title')}:\n\nComment: "
                 f"{plan['comment']}\n\nReply:\n{plan['text']}\n\n"
                 "Note: it publishes as a channel post; bots "
                 "cannot reply inside the discussion thread."
                 if en else
                 f"الرد على ذا التعليق ونشر الرد في "
                 f"{plan.get('channel_title')}:\n\nالتعليق: "
                 f"{plan['comment']}\n\nالرد:\n{plan['text']}\n\n"
                 "ملاحظة: ينشر كمنشور في القناة؛ البوت ما يقدر "
                 "يرد داخل سلسلة النقاش نفسها."))
    if kind == "event_schedule":
        lines = [(f"Schedule {len(plan['items'])} post(s) around "
                  f"{plan.get('event_name') or 'the event'} in "
                  f"{plan.get('channel_title')}:" if en else
                  f"جدولة {len(plan['items'])} منشور حول "
                  f"{plan.get('event_name') or 'الحدث'} في "
                  f"{plan.get('channel_title')}:"), ""]
        for it in plan["items"]:
            lines.append("- " + core.format_dt(
                it["new_time"], tz_name, lang)
                + ": " + it["text"][:120])
        return "\n".join(lines)
    if kind == "article_two_versions":
        return ((f"Short version to "
                 f"{plan.get('short_channel_title')} and long "
                 f"version to {plan.get('long_channel_title')} "
                 f"({when}):\n\nShort:\n{plan['short_text']}\n\n"
                 f"Long:\n{plan['long_text']}" if en else
                 f"النسخة المختصرة إلى "
                 f"{plan.get('short_channel_title')} والطويلة "
                 f"إلى {plan.get('long_channel_title')} "
                 f"({when}):\n\nالمختصرة:\n{plan['short_text']}"
                 f"\n\nالطويلة:\n{plan['long_text']}"))
    if kind == "silence_alert":
        titles = "، ".join(t.get("channel_title") or "-"
                            for t in plan.get("targets") or [])
        days = plan["days"]
        days = int(days) if days == int(days) else days
        if not plan.get("enabled"):
            return (f"Turn off the silence alarm for: {titles}"
                    if en else
                    f"إيقاف إنذار الصمت عن: {titles}")
        return ((f"Alert me if publishing stops for {days} "
                 f"day(s) in: {titles}" if en else
                 f"تنبيهي إذا وقف النشر {days} يوم في: {titles}"))
    return ""


# ------------------------------------------------------------ execute
async def _publish_text(bot, context, uid, channel, text,
                        new_time="", immediate=True):
    when = (datetime.now(timezone.utc) if immediate or not new_time
            else core.parse_iso(new_time))
    post = bot.make_post(channel, {"type": "text", "text": text},
                         when, "", created_by=uid)
    bot.store.put("posts", post["id"], post)
    if when <= datetime.now(timezone.utc):
        await bot.publish_due(context.application)
        fresh = bot.store.get("posts", post["id"]) or {}
        return fresh.get("status") == "published", post
    return None, post  # scheduled


async def execute(bot, update, context, plan):
    kind = plan.get("action")
    if kind not in ACTIONS:
        return False
    uid = update.effective_user.id
    lang = bot.ai_reply_language(uid, context)
    tr = bot.tr
    store = bot.store
    if kind == "conditional_posts":
        ok, _expires = milestone_actions.plan_expiry_ok(plan)
        if not ok:
            await bot.show_ai(update, context, notice=tr(
                lang, "موعد الانتهاء صار في الماضي أو غير صالح، "
                "فما جهزت شيئًا. اطلبه من جديد بموعد قادم.",
                "The expiry is past or invalid; nothing was "
                "prepared. Ask again with a future date."))
            return True
    if not enrich(bot, uid, plan):
        await bot.show_ai(update, context, notice=tr(
            lang, "تغيرت قنواتك أو منشوراتك، فما نفذت شيئًا.",
            "Your channels/posts changed; nothing was changed."))
        return True
    own = {c["id"]: c for c in bot.own_channels_all(uid)}

    if kind in ("weekly_digest_post", "comment_reply_publish"):
        if await bot.limit_hit(update, context, "posts", adding=1):
            return True
        channel = own[plan["channel_id"]]
        done, _post = await _publish_text(
            bot, context, uid, channel, plan["text"],
            plan.get("new_time"), plan.get("immediate", True))
        notice = tr(
            lang,
            (f"نُشر في {channel.get('title')}." if done
             else "مجدول في " + str(channel.get("title")) + "."
             if done is None else
             "ما اكتمل النشر الحين وبيعاد تلقائيًا. شيّك سجل النشر."),
            (f"Published in {channel.get('title')}." if done
             else f"Scheduled in {channel.get('title')}."
             if done is None else
             "Publishing did not complete yet; it will retry."))
        await bot.show_pending(update, context, notice=notice)
        return True

    if kind == "article_two_versions":
        if await bot.limit_hit(update, context, "posts", adding=2):
            return True
        lines = [tr(lang, "النتيجة:", "Results:"), ""]
        for cid, text in ((plan["short_channel_id"],
                           plan["short_text"]),
                          (plan["long_channel_id"],
                           plan["long_text"])):
            channel = own[cid]
            done, _post = await _publish_text(
                bot, context, uid, channel, text,
                plan.get("new_time"), plan.get("immediate", True))
            lines.append(tr(
                lang,
                f"- {channel.get('title')}: "
                + ("نُشرت." if done else "مجدولة."
                   if done is None else "ما اكتملت وستعاد."),
                f"- {channel.get('title')}: "
                + ("published." if done else "scheduled."
                   if done is None else "will retry.")))
        await bot.show_pending(update, context,
                               notice="\n".join(lines))
        return True

    if kind == "event_schedule":
        if await bot.limit_hit(update, context, "posts",
                               adding=len(plan["items"])):
            return True
        channel = own[plan["channel_id"]]
        for item in plan["items"]:
            post = bot.make_post(
                channel, {"type": "text", "text": item["text"]},
                core.parse_iso(item["new_time"]), "",
                created_by=uid)
            store.put("posts", post["id"], post)
        await bot.show_pending(update, context, notice=tr(
            lang,
            f"جدولت {len(plan['items'])} منشور حول "
            f"{plan.get('event_name') or 'الحدث'} في "
            f"{channel.get('title')}.",
            f"Scheduled {len(plan['items'])} post(s) around "
            f"{plan.get('event_name') or 'the event'} in "
            f"{channel.get('title')}."))
        return True

    if kind == "translate_all_scheduled":
        pending = {p["id"]: p for p in bot.ai_own_pending(uid)}
        done = skipped = 0
        for item in plan["items"]:
            post = pending.get(item["post_id"])
            if post is None or item.get("skipped"):
                skipped += 1
                continue
            raw_content = post.get("content")
            content = dict(raw_content) \
                if isinstance(raw_content, dict) else {}
            if content.get("type") == "text":
                content["text"] = item["text"]
                post["content"] = content
            else:
                post["caption"] = item["text"][:1024]
            post["content_hash"] = core.content_hash(
                content.get("type", ""),
                content.get("file_unique_id", ""),
                content.get("text", ""), post.get("caption") or "")
            store.put("posts", post["id"], post)
            done += 1
        await bot.show_pending(update, context, notice=tr(
            lang,
            f"ترجمت {done} منشور مجدول في مكانه"
            + (f"، وتخطيت {skipped}." if skipped else "."),
            f"Translated {done} scheduled post(s) in place"
            + (f", skipped {skipped}." if skipped else ".")))
        return True

    if kind == "conditional_posts":
        channel = own[plan["channel_id"]]
        doc = {"id": core.new_id("cond_"), "user_id": uid,
               "channel_doc": channel["id"],
               "channel_title": channel.get("title"),
               "options": plan["options"],
               **({"expires_at": plan["expires_at"]}
                  if plan.get("expires_at") else {}),
               "status": "waiting",
               "created_at": core.iso(datetime.now(timezone.utc))}
        store.put("conditional_posts", doc["id"], doc)
        rows = [[InlineKeyboardButton(
            core.strip_emojis(o["label"]) or o["label"],
            callback_data=f"pack5_cond:{doc['id']}:{i}")]
            for i, o in enumerate(plan["options"])]
        rows.append([InlineKeyboardButton(
            tr(lang, "الرجوع", "Back"), callback_data="ai")])
        await context.bot.send_message(
            uid,
            tr(lang,
               f"منشورا الاحتمالين جاهزان لقناة "
               f"{channel.get('title')}. وقت ينتهي الحدث اضغط "
               "الاحتمال اللي صار، وينشر هو بس:",
               f"Both outcome posts are ready for "
               f"{channel.get('title')}. When the event ends, "
               "tap the outcome that happened; only it "
               "publishes:"),
            reply_markup=InlineKeyboardMarkup(rows))
        await bot.show_ai(update, context, notice=tr(
            lang, "جهزت منشوري الاحتمالين، وبعثت لك أزرار "
                  "الاختيار. ما نُشر شيء بعد.",
            "Both outcome posts are ready; I sent you the "
            "choice buttons. Nothing published yet."))
        return True

    if kind == "classify_library":
        done = 0
        for a in plan.get("assignments") or []:
            item = store.get("media", a["media_id"])
            if item is None or item.get("added_by") != uid:
                continue
            item["topic"] = a["topic"]
            store.put("media", item["id"], item)
            done += 1
        counts = plan.get("counts") or {}
        detail = "، ".join(f"{t}: {n}" for t, n in
                            sorted(counts.items(),
                                   key=lambda kv: -kv[1]))
        await bot.show_ai(update, context, notice=tr(
            lang,
            f"صنّفت {done} عنصر في مكتبتك ({detail}). ابحث في "
            "المكتبة بكلمة الموضوع تطلع عناصره.",
            f"Classified {done} library item(s) ({detail}). "
            "Search the library by topic word to find them."))
        return True

    if kind == "silence_alert":
        lines = [tr(lang, "النتيجة:", "Results:"), ""]
        for target in plan.get("targets") or []:
            channel = own[target["channel_id"]]
            if plan.get("enabled"):
                channel["silence_alert_days"] = plan["days"]
                channel.pop("silence_alerted_for", None)
            else:
                channel.pop("silence_alert_days", None)
                channel.pop("silence_alerted_for", None)
            store.put("channels", channel["id"], channel)
            lines.append(tr(
                lang,
                f"- {channel.get('title')}: "
                + (f"إنذار صمت بعد {plan['days']:g} يوم."
                   if plan.get("enabled") else "أوقفت إنذار الصمت."),
                f"- {channel.get('title')}: "
                + (f"silence alarm after {plan['days']:g} day(s)."
                   if plan.get("enabled")
                   else "silence alarm off.")))
        await bot.show_ai(update, context,
                          notice="\n".join(lines))
        return True
    return False


async def conditional_choice(bot, update, context, doc_id, index):
    """One tap at event end: publish only the chosen outcome.

    A passed/malformed expires_at transitions the doc to
    «expired» before any choice publishes -- checked on sight
    and again inside the atomic claim, so a tap racing the
    deadline cannot publish after it."""
    uid = update.effective_user.id
    lang = bot.ai_reply_language(uid, context)
    tr = bot.tr
    now = datetime.now(timezone.utc)
    doc = bot.store.get("conditional_posts", doc_id)
    options = doc.get("options") if isinstance(doc, dict) else None
    if not isinstance(doc, dict) or doc.get("user_id") != uid \
            or doc.get("status") != "waiting" \
            or isinstance(index, bool) or not isinstance(index, int) \
            or not isinstance(options, list) \
            or not 0 <= index < len(options) \
            or not isinstance(options[index], dict) \
            or not isinstance(options[index].get("text"), str) \
            or not options[index]["text"].strip():
        await bot.show_ai(update, context, notice=tr(
            lang, "ذا الاختيار ما عاد متاح (يمكن استخدمته).",
            "That choice is no longer available."))
        return
    state, when = milestone_actions.stored_expiry(doc)
    if state == "bad" or (state == "ok" and when <= now):
        milestone_actions.expire_doc(
            bot, "conditional_posts", doc, now, ("waiting",))
        await bot.show_ai(update, context, notice=tr(
            lang, "انتهى موعد ذا الاختيار، فما نشرت شيئًا.",
            "That choice has expired; nothing was published."))
        return
    channel = next((c for c in bot.own_channels_all(uid)
                    if c["id"] == doc.get("channel_doc")), None)
    if channel is None:
        await bot.show_ai(update, context, notice=tr(
            lang, "القناة ما عادت عندك، فما نشرت شيئًا.",
            "That channel is no longer yours; nothing published."))
        return
    if await bot.limit_hit(update, context, "posts", adding=1):
        return
    option = doc["options"][index]

    def _claim(fresh):
        fresh["status"] = "used"
        fresh["chosen"] = index
        fresh["used_at"] = core.iso(now)

    claimed = milestone_actions.claim_doc(
        bot, "conditional_posts", doc, ("waiting",), _claim, now,
        guard=lambda fresh: fresh.get("user_id") == uid)
    if claimed is None:
        fresh = bot.store.get("conditional_posts", doc_id)
        expired = isinstance(fresh, dict) \
            and fresh.get("status") == "expired"
        await bot.show_ai(update, context, notice=tr(
            lang,
            "انتهى موعد ذا الاختيار، فما نشرت شيئًا." if expired
            else "ذا الاختيار ما عاد متاح (يمكن استخدمته).",
            "That choice has expired; nothing was published."
            if expired else
            "That choice is no longer available."))
        return
    done, _post = await _publish_text(
        bot, context, uid, channel, option["text"])
    label = option.get("label") or ""
    await bot.show_pending(update, context, notice=tr(
        lang,
        (f"نشرت منشور «{label}» في "
         f"{channel.get('title')}، والثاني انحذف من الانتظار."
         if done else
         "ما اكتمل النشر الحين وبيعاد تلقائيًا. شيّك سجل النشر."),
        (f"Published the «{label}» post in "
         f"{channel.get('title')}; the other was discarded."
         if done else
         "Publishing did not complete yet; it will retry.")))


async def silence_check(bot, app, now=None):
    """Alert once per silence period when a channel with the alarm
    on has had no bot-published post for the chosen days.

    Malformed restored values (days text/huge, published_at junk,
    channel without id) are skipped, never crash the scheduler."""
    now = now or datetime.now(timezone.utc)
    sent = 0
    posts = [p for p in bot.store.list("posts") if isinstance(p, dict)]
    for channel in bot.store.list("channels"):
        if not isinstance(channel, dict) or not channel.get("id"):
            continue
        days = core.safe_float(channel.get("silence_alert_days"))
        if not 0 < days <= 90:
            continue
        owner = channel.get("added_by")
        if not owner or isinstance(owner, bool):
            continue
        published = [p for p in posts
                     if p.get("channel_doc") == channel["id"]
                     and p.get("status") in ("published", "sent",
                                             "done")
                     and isinstance(p.get("published_at"), str)
                     and p.get("published_at")]
        last = max((p["published_at"] for p in published),
                   default=channel.get("created_at")
                   if isinstance(channel.get("created_at"), str)
                   else "")
        last_dt = core.parse_iso(last) if last else None
        if last_dt is None:
            continue
        if now - last_dt < timedelta(days=days):
            if channel.get("silence_alerted_for"):
                channel.pop("silence_alerted_for", None)
                bot.store.put("channels", channel["id"], channel)
            continue
        if channel.get("silence_alerted_for") == last:
            continue
        lang = bot.user_language(owner)
        text = bot.tr(
            lang,
            f"تنبيه صمت: قناة {channel.get('title')} ما نزل "
            f"فيها منشور من {days:g} يوم أو أكثر. "
            "جدول منشورات جديدة قبل ما توقف القناة.",
            f"Silence alarm: {channel.get('title')} has had no "
            f"post for {days:g} day(s) or more. Schedule "
            "new posts before the channel stalls.")
        try:
            await app.bot.send_message(owner, text)
        except bot.TelegramError:
            continue
        channel["silence_alerted_for"] = last
        bot.store.put("channels", channel["id"], channel)
        sent += 1
    return sent
