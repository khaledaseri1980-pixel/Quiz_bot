"""Contest + advertiser features (Khaled 2027-01-01, sixth list:
«سوي ٨ و ٩ و١٠»). Three features behind preview-and-confirm:
a follower contest (post, collect participants from discussion
comments when available, random winner only after the user
confirms, winner announcement previewed before publishing),
an ad-price review from actually tracked subscribers/engagement,
and a channel profile for advertisers with real tracked numbers
only. Views are never invented: Telegram gives bots none.
Gemini only interprets/writes; ownership, validation, pricing
math and execution live here and in bot.py."""
from __future__ import annotations

import asyncio
import re
import secrets
from datetime import datetime, timedelta, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

import core

ACTIONS = ("create_contest", "pick_contest_winner",
           "ad_price_review", "channel_profile")

PROMPT_LINES = (
    '- {"action":"create_contest","text":"full contest post",'
    '"channel_name":"optional exact own channel","prize":"prize",'
    '"conditions":"entry conditions","duration_days":3,'
    '"new_time":"YYYY-MM-DD HH:MM","immediate":false} follower '
    "contest («سوّ مسابقة لمتابعيني»): write the full contest "
    "post yourself from the prize/conditions/duration given; "
    "entry is by commenting on the post. If prize or duration "
    "is missing, clarify and ask.\n"
    '- {"action":"pick_contest_winner","channel_name":"optional",'
    '"names":["name",...]} pick a random winner for the latest '
    "open contest («اختر فائز المسابقة»): names only when the "
    "user pasted participant names manually; otherwise empty "
    "and participants come from tracked discussion comments.\n"
    '- {"action":"ad_price_review","channel_name":"optional",'
    '"currency":"optional ISO code"} suggest an ad price for '
    "the channel from its tracked subscribers and engagement "
    "(«راجع أسعار إعلاناتي», «كم أبيع إعلان في قناتي؟»). If "
    "the user names a currency («بالدولار», «in euros», EGP), "
    "put its ISO code in currency (SAR, USD, EUR, EGP, AED, "
    "KWD, QAR, JOD, GBP, MAD); otherwise leave it empty.\n"
    '- {"action":"channel_profile","channel_name":"optional",'
    '"currency":"optional ISO code"} channel profile for '
    "advertisers with real tracked numbers («جهز ملف تعريف "
    "قناتي للمعلنين»); same currency rule as ad_price_review.\n"
)

# Ad-price currencies (Khaled 2027-01-01: «ليش الحساب فقط
# بالريال ممكن المستخدم غير سعودي»). The heuristic computes in
# SAR; other currencies are an approximate conversion at the
# fixed rates below, always declared as approximate in the
# reply. Rates are units of the currency per 1 SAR.
CURRENCIES = {
    "SAR": ("ريال سعودي", "Saudi riyal", 1.0,
            ("ريال", "ر.س", "saudi riyal", "riyals")),
    "USD": ("دولار أمريكي", "US dollar", 0.2666,
            ("دولار", "dollar", "dollars", "$")),
    "EUR": ("يورو", "euro", 0.245,
            ("يورو", "euro", "euros", "€")),
    "EGP": ("جنيه مصري", "Egyptian pound", 12.6,
            ("جنيه مصري", "جنيه", "egyptian pound")),
    "AED": ("درهم إماراتي", "UAE dirham", 0.979,
            ("درهم", "dirham", "dirhams")),
    "KWD": ("دينار كويتي", "Kuwaiti dinar", 0.082,
            ("دينار كويتي", "kuwaiti dinar")),
    "QAR": ("ريال قطري", "Qatari riyal", 0.971,
            ("ريال قطري", "qatari riyal")),
    "JOD": ("دينار أردني", "Jordanian dinar", 0.189,
            ("دينار أردني", "jordanian dinar")),
    "GBP": ("جنيه إسترليني", "British pound", 0.21,
            ("جنيه إسترليني", "استرليني", "pound sterling",
             "british pound", "£")),
    "MAD": ("درهم مغربي", "Moroccan dirham", 2.66,
            ("درهم مغربي", "moroccan dirham")),
}


def normalize_currency(value):
    """ISO code from a code or a named currency, else ''."""
    text = str(value or "").strip().lower()
    if not text:
        return ""
    if text.upper() in CURRENCIES:
        return text.upper()
    for code, (_ar, _en, _rate, aliases) in CURRENCIES.items():
        if text in aliases:
            return code
    # Longest contained alias wins: «بالريال القطري» must resolve
    # to QAR, not SAR via the shorter generic «ريال» (same for
    # درهم مغربي/جنيه إسترليني). The definite article «ال» is
    # stripped from both sides first, since «الريال القطري» does
    # not literally contain the alias «ريال قطري».
    def _bare(s):
        return re.sub(r"(^|\s|[بل])ال(?=[\u0621-\u064a])",
                      r"\1", s)
    bare = _bare(text)
    # A negated mention («مو بالدولار، باليورو» / "not in
    # dollars, in euros") must not win over the currency the
    # user actually chose: an occurrence whose clause (since
    # the last comma) carries a negation before it is skipped.
    neg = re.compile(
        r"(?:^|\s)(?:مو|ما|لا|مش|ماشي|ليس|ليست|not|no|never|"
        r"n't)(?:\s|$)")
    best, best_len = "", 0
    for code, (_ar, _en, _rate, aliases) in CURRENCIES.items():
        for alias in aliases:
            alias_bare = _bare(alias)
            if len(alias_bare) <= 2 and alias_bare not in "$€£":
                continue
            start = 0
            while True:
                idx = bare.find(alias_bare, start)
                if idx < 0:
                    break
                clause = bare[max(bare.rfind(",", 0, idx),
                                  bare.rfind("،", 0, idx),
                                  bare.rfind("؛", 0, idx)) + 1:idx]
                if not neg.search(clause) \
                        and len(alias_bare) > best_len:
                    best, best_len = code, len(alias_bare)
                start = idx + 1
    return best


def currency_label(code, lang="ar"):
    ar, en, _rate, _aliases = CURRENCIES.get(
        code, CURRENCIES["SAR"])
    return en if lang == "en" else ar


def resolve_currency(bot, uid, plan, lang="ar"):
    """Request currency, else the saved setting, else SAR for
    Arabic and USD for English."""
    chosen = normalize_currency(plan.get("currency"))
    if chosen:
        return chosen
    settings = {}
    getter = getattr(bot, "get_user_settings", None)
    if getter is not None:
        try:
            settings = getter(uid) or {}
        except Exception:
            settings = {}
    chosen = normalize_currency(settings.get("ad_currency"))
    if chosen:
        return chosen
    return "USD" if lang == "en" else "SAR"


def _nice(value):
    if value >= 1000:
        step = 50
    elif value >= 100:
        step = 5
    elif value >= 20:
        step = 1
    elif value >= 5:
        step = 0.5
    else:
        step = 0.1
    rounded = round(value / step) * step
    if rounded == int(rounded):
        return int(rounded)
    return round(rounded, 1)


def _safe_amount(value):
    """Finite non-negative float from anything, else 0."""
    try:
        amount = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if amount != amount or amount in (float("inf"), float("-inf")):
        return 0.0
    return max(0.0, amount)


_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def _safe_number(value):
    """Finite float from a number or numeric string, else None.
    Booleans and absurd magnitudes are not numbers here."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip().translate(_AR_DIGITS)
        if not value or len(value) > 20:
            return None
    try:
        amount = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if amount != amount or amount in (float("inf"), float("-inf")) \
            or abs(amount) > 10 ** 12:
        return None
    return amount


def _safe_count(value):
    amount = _safe_number(value)
    return int(amount) if amount is not None and amount > 0 else 0


def _clean_names(raw):
    """Participant names from anything: real strings only, one
    string is one name, duplicates folded case-insensitively."""
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    names, seen = [], set()
    for item in raw[:500]:
        if not isinstance(item, str):
            continue
        name = item.strip()[:120]
        if name and name.lower() not in seen:
            seen.add(name.lower())
            names.append(name)
    return names


def convert_range(low_sar, high_sar, code):
    rate = CURRENCIES.get(code, CURRENCIES["SAR"])[2]
    a, b = _safe_amount(low_sar), _safe_amount(high_sar)
    if b < a:
        a, b = b, a
    low = _nice(a * rate)
    high = _nice(b * rate)
    if high <= low:
        high = _nice(low * 1.2 + 0.1)
    return low, high


def price_range_text(stats, code, lang="ar"):
    """Suggested range in the chosen currency, or '' when the
    tracked data cannot support an honest price."""
    low, high, _reasons, _enough = ad_price(stats)
    if low is None:
        return ""
    low, high = convert_range(low, high, code)
    return f"{low}–{high} {currency_label(code, lang)}"


def _clean(value, limit=3500):
    text = str(value or "").strip()
    if not text or len(text) > limit:
        raise ValueError("bad_caption")
    return text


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
    if not isinstance(action, dict):
        return None
    kind = action.get("action")
    if kind not in ACTIONS:
        return None
    if kind == "create_contest":
        days = _safe_number(action.get("duration_days"))
        if days is None or not 0 < days <= 90:
            raise ValueError("bad_time")
        plan = {"action": kind, "text": _clean(action.get("text")),
                "channel_name": str(action.get("channel_name")
                                    or "").strip()[:200],
                "prize": str(action.get("prize") or "").strip()[:300],
                "conditions": str(action.get("conditions")
                                  or "").strip()[:500],
                "duration_days": float(days)}
        plan["new_time"], plan["immediate"] = _when(action, tz_name)
        return plan
    if kind == "pick_contest_winner":
        raw = action.get("names") or []
        if isinstance(raw, (list, tuple)) and len(raw) > 500:
            raise ValueError("bad_caption")
        names = _clean_names(raw)
        return {"action": kind, "names": names,
                "channel_name": str(action.get("channel_name")
                                    or "").strip()[:200]}
    return {"action": kind,
            "channel_name": str(action.get("channel_name")
                                or "").strip()[:200],
            "currency": normalize_currency(
                action.get("currency"))}


def plan_cost(plan):
    # Ad-price review and the advertiser profile are read-only
    # reports over tracked data; no extra model work beyond the
    # interpretation already done.
    if plan.get("action") in ("ad_price_review", "channel_profile"):
        return 0
    return 1


# ------------------------------------------------------- real stats
def channel_stats(bot, channel, subscribers=None):
    """Only numbers the bot actually tracked. subscribers: live
    count when fetched, else the latest daily snapshot, else
    None (declared, never invented)."""
    store = bot.store
    mine = [p for p in store.list("posts") if isinstance(p, dict)
            and (p.get("channel_doc") == channel.get("id")
                 or p.get("channel_id") == channel.get("chat_id"))]
    published = [p for p in mine if p.get("status") == "published"]
    pending = [p for p in mine if p.get("status") == "pending"]
    history = [h for h in (channel.get("stats_history") or [])
               if isinstance(h, dict)
               and _safe_number(h.get("subscribers")) is not None
               and _safe_number(h.get("subscribers")) >= 0]
    # Restored history may be unordered: growth is oldest to
    # newest by snapshot date, never list position.
    history.sort(key=lambda h: str(h.get("date") or ""))
    if subscribers is not None:
        live = _safe_number(subscribers)
        subscribers = int(live) if live is not None \
            and live >= 0 else None
    if subscribers is None and history:
        subscribers = int(_safe_number(
            history[-1].get("subscribers")))
    growth = (int(_safe_number(history[-1].get("subscribers")))
              - int(_safe_number(history[0].get("subscribers")))
              if len(history) >= 2 else None)
    growth_since = history[0].get("date") if growth is not None \
        else None
    reactions = [r for r in store.list("reactions")
                 if isinstance(r, dict)
                 and r.get("chat_id") == channel.get("chat_id")]
    reactions_total = sum(_safe_count(r.get("total"))
                          for r in reactions)
    comments = [c for c in store.list("comments")
                if isinstance(c, dict)
                and c.get("chat_id") == channel.get("chat_id")]
    comments_total = sum(_safe_count(c.get("count"))
                         for c in comments)
    now = datetime.now(timezone.utc)
    last14 = 0
    by_hour = [0] * 24
    for post in published:
        when = core.parse_iso(post.get("published_at")
                              or post.get("scheduled_at"))
        if when and when <= now:
            if now - when <= timedelta(days=14):
                last14 += 1
            by_hour[when.hour] += 1
    best_hour = max(range(24), key=lambda h: by_hour[h]) \
        if any(by_hour) else None
    engaged_posts = len([r for r in reactions
                         if _safe_count(r.get("total")) > 0])
    return {
        "subscribers": subscribers,
        "growth": growth, "growth_since": growth_since,
        "snapshots": len(history),
        "published": len(published), "pending": len(pending),
        "last14": last14, "best_hour": best_hour,
        "reactions_total": reactions_total,
        "comments_total": comments_total,
        "engaged_posts": engaged_posts,
    }


def ad_price(stats):
    """(low, high, reasons, enough_data) in SAR per ad post.

    Transparent heuristic, declared as an estimate: a base rate
    per 1,000 subscribers, scaled by tracked engagement per post
    (reactions + comments the bot actually recorded). No
    subscriber count means no price at all, never an invented
    one."""
    subs = _safe_number(stats.get("subscribers"))
    if subs is None or subs < 50:
        return None, None, [], False
    subs = int(subs)
    published = int(_safe_amount(stats.get("published")))
    reactions = int(_safe_amount(stats.get("reactions_total")))
    comments = int(_safe_amount(stats.get("comments_total")))
    per_post = 0.0
    if published:
        per_post = (reactions + comments) / max(1, published)
    rate = per_post / subs if subs else 0.0  # engagement per sub
    # SAR per 1,000 subscribers for one ad post.
    if rate >= 0.02:
        base, level = 40.0, "تفاعل مرصود قوي"
    elif rate >= 0.008:
        base, level = 28.0, "تفاعل مرصود متوسط"
    elif rate >= 0.002:
        base, level = 18.0, "تفاعل مرصود خفيف"
    else:
        base, level = 12.0, "تفاعل مرصود قليل أو غير مرصود بعد"
    mid = subs / 1000.0 * base
    def _round5(value):
        return max(5, int(round(value / 5.0)) * 5)
    low, high = _round5(mid * 0.7), _round5(mid * 1.4)
    if high <= low:
        high = low + 5
    reasons = [
        f"المشتركون المرصودون: {subs}",
        f"متوسط التفاعل المرصود لكل منشور: {per_post:.1f} "
        f"(تفاعلات {reactions} + تعليقات "
        f"{comments} على {published} "
        "منشور منشور)",
        f"تصنيف التفاعل: {level}",
    ]
    enough = bool(published >= 5 and (reactions + comments) > 0)
    return low, high, reasons, enough


def profile_text(channel, stats, lang="ar", currency="SAR"):
    en = lang == "en"
    title = " ".join(str(channel.get("title") or "-").split()).replace(":", "-").replace("：", "-")[:120]
    username = " ".join(str(channel.get("username") or "").split())[:64]
    lines = [(f"Channel profile: {title}" if en
              else f"ملف تعريف قناة: {title}")]
    if username:
        lines.append(username)
    lines.append("")
    subs = stats.get("subscribers")
    lines.append(
        (f"Subscribers: {subs}" if subs is not None else
         "Subscribers: not tracked yet") if en else
        (f"المشتركون: {subs}" if subs is not None else
         "المشتركون: غير مرصودين بعد"))
    growth = _safe_number(stats.get("growth"))
    if growth is not None:
        lines.append(
            f"Growth: {int(growth):+d} since "
            f"{stats.get('growth_since')}" if en else
            f"النمو: {int(growth):+d} منذ "
            f"{stats.get('growth_since')}")
    lines += [
        (f"Published posts (via the bot): {_safe_count(stats.get('published'))}"
         if en else
         f"منشورات منشورة عبر البوت: {_safe_count(stats.get('published'))}"),
        (f"Posts in the last 14 days: {_safe_count(stats.get('last14'))}"
         if en else
         f"منشورات آخر 14 يومًا: {_safe_count(stats.get('last14'))}"),
        (f"Tracked reactions: {_safe_count(stats.get('reactions_total'))}"
         if en else
         f"التفاعلات المرصودة: {_safe_count(stats.get('reactions_total'))}"),
        (f"Tracked comments: {_safe_count(stats.get('comments_total'))}"
         if en else
         f"التعليقات المرصودة: {_safe_count(stats.get('comments_total'))}"),
    ]
    if stats.get("best_hour") is not None:
        lines.append(
            f"Most active publishing hour (UTC): "
            f"{stats['best_hour']}:00" if en else
            f"أكثر ساعة نشرًا (UTC): {stats['best_hour']}:00")
    price = price_range_text(stats, currency, lang)
    if price:
        lines.append(
            f"Suggested ad price: {price} per ad post "
            "(approximate conversion)" if en else
            f"سعر إعلان مقترح: {price} للمنشور الإعلاني "
            "(تحويل تقريبي)")
    lines += ["",
              ("Note: views are not available to bots on "
               "Telegram, so no view numbers are claimed here. "
               "Reactions/comments are tracked from when "
               "tracking started." if en else
               "ملاحظة: المشاهدات غير متاحة للبوتات في تلجرام، "
               "فلا أرقام مشاهدات مدعاة هنا. التفاعلات "
               "والتعليقات مرصودة منذ بدء الرصد فقط.")]
    return "\n".join(lines)


# --------------------------------------------------------- contests
def open_contest(bot, uid, channel_doc=None):
    contests = [c for c in bot.store.list("contests")
                if isinstance(c, dict)
                and c.get("user_id") == uid
                and c.get("status") == "open"
                and (channel_doc is None
                     or c.get("channel_doc") == channel_doc)]
    if not contests:
        return None
    contests.sort(key=lambda c: c.get("created_at")
                  if isinstance(c.get("created_at"), str) else "")
    return contests[-1]


def contest_participants(bot, contest):
    """Unique participants from tracked discussion comments on
    the contest post. Empty when comments never reached the bot
    (bot not admin in the discussion group, or tracking started
    after the comments) — declared, never guessed."""
    post = bot.store.get("posts", contest.get("post_id") or "") \
        or {}
    message_id = contest.get("message_id") or post.get("message_id")
    chat_id = contest.get("chat_id") or post.get("channel_id")
    if not message_id or not chat_id:
        return []
    doc = bot.store.get("comments", f"{chat_id}_{message_id}") \
        or {}
    names, seen = [], set()
    for person in doc.get("participants") or []:
        if not isinstance(person, dict):
            continue
        label = person.get("username") or person.get("name")
        label = label.strip() if isinstance(label, str) else ""
        key = str(person.get("user_id") or label).lower()
        if label and key not in seen:
            seen.add(key)
            names.append(label)
    return names


def _resolve_one(bot, uid, name):
    channels = bot.own_channels_all(uid)
    matches = bot.match_channels(channels, name)
    return matches[0] if len(matches) == 1 else None


def enrich(bot, uid, plan):
    """Fill channel/contest/stats details for the preview. False
    when a named channel is not exactly one of the user's own."""
    kind = plan["action"]
    if kind == "pick_contest_winner":
        channel = None
        if plan.get("channel_name"):
            channel = _resolve_one(bot, uid, plan["channel_name"])
            if channel is None:
                return False
        contest = open_contest(
            bot, uid, channel["id"] if channel else None)
        plan["contest_id"] = contest["id"] if contest else ""
        plan["channel_title"] = (contest.get("channel_title")
                                 if contest else
                                 channel.get("title")
                                 if channel else "")
        tracked = contest_participants(bot, contest) \
            if contest else []
        merged = _clean_names(
            tracked + _clean_names(plan.get("names")))
        plan["participants"] = merged
        plan["tracked_count"] = len(tracked)
        return True
    channel = _resolve_one(bot, uid, plan.get("channel_name"))
    if channel is None:
        return False
    plan["channel_id"] = channel["id"]
    plan["channel_title"] = channel.get("title")
    if kind in ("ad_price_review", "channel_profile"):
        lang = plan.get("reply_lang") or "ar"
        plan["currency"] = resolve_currency(bot, uid, plan, lang)
        stats = channel_stats(bot, channel)
        plan["stats"] = stats
        if kind == "ad_price_review":
            low_sar, high_sar, reasons, enough = ad_price(stats)
            if low_sar is None:
                plan["price_low"] = plan["price_high"] = None
            else:
                plan["price_low"], plan["price_high"] = \
                    convert_range(low_sar, high_sar,
                                  plan["currency"])
            plan["price_reasons"] = reasons
            plan["enough_data"] = enough
        else:
            plan["profile"] = profile_text(
                channel, stats, lang, plan["currency"])
    return True


def summarize(plan, lang="ar", tz_name="Asia/Riyadh"):
    en = lang == "en"
    kind = plan["action"]
    if kind == "create_contest":
        when = (("immediately after confirm" if en
                 else "فورًا بعد التأكيد")
                if plan.get("immediate")
                else core.format_dt(plan.get("new_time"),
                                    tz_name, lang))
        days = _safe_number(plan.get("duration_days")) or 0
        days = int(days) if days == int(days) else days
        head = (f"Publish this contest in "
                f"{plan.get('channel_title')} ({when}), open "
                f"for {days} day(s); entry by commenting on "
                "the post. Participants are collected from "
                "discussion comments only if they reach the "
                "bot (bot admin in the discussion group); "
                "otherwise you paste the names when picking "
                "the winner:\n\n" if en else
                f"نشر المسابقة ذي في {plan.get('channel_title')} "
                f"({when})، وتظل مفتوحة {days} يوم؛ الدخول "
                "بالتعليق على المنشور. المشاركون يُجمعون من "
                "تعليقات مجموعة النقاش فقط إن وصلت للبوت "
                "(البوت مشرف في مجموعة النقاش)، وإلا تلصق "
                "الأسماء بنفسك وقت اختيار الفائز:\n\n")
        return head + plan["text"]
    if kind == "pick_contest_winner":
        people = _clean_names(plan.get("participants"))
        if not plan.get("contest_id") and not people:
            return ("No open contest found and no names given. "
                    "Create a contest first, or paste the "
                    "participant names." if en else
                    "ما لقيت مسابقة مفتوحة ولا أسماء معطاة. "
                    "سوّ مسابقة أولًا، أو الصق أسماء المشاركين.")
        if not people:
            return ("The contest is open but no participants "
                    "were tracked: discussion comments did not "
                    "reach the bot (it must be admin in the "
                    "discussion group, and comments before "
                    "tracking never arrive). Paste the "
                    "participant names and ask again; nothing "
                    "will be picked now." if en else
                    "المسابقة مفتوحة لكن ما رُصد مشاركون: "
                    "تعليقات مجموعة النقاش ما وصلت للبوت "
                    "(لازم يكون مشرفًا في مجموعة النقاش، "
                    "والتعليقات قبل بدء الرصد ما توصل أبدًا). "
                    "الصق أسماء المشاركين واطلب مرة ثانية؛ "
                    "ما بيُختار أحد الحين.")
        listed = "، ".join(people[:30])
        more = (f" (+{len(people) - 30})"
                if len(people) > 30 else "")
        return ((f"Pick ONE random winner from "
                 f"{len(people)} participant(s) in "
                 f"{plan.get('channel_title')}: {listed}{more}"
                 "\n\nAfter confirming, I pick and show you "
                 "the announcement preview before publishing."
                 if en else
                 f"اختيار فائز واحد عشوائيًا من {len(people)} "
                 f"مشارك في {plan.get('channel_title')}: "
                 f"{listed}{more}\n\nبعد التأكيد أختار وأعرض "
                 "لك معاينة إعلان الفائز قبل النشر."))
    if kind == "ad_price_review":
        code = plan.get("currency") or (
            "USD" if en else "SAR")
        return (f"Review the ad price for "
                f"{plan.get('channel_title')} in "
                f"{currency_label(code, lang)} from tracked "
                "subscribers and engagement only. Confirm to "
                "see the suggested range and its reasons."
                if en else
                f"مراجعة سعر إعلان قناة "
                f"{plan.get('channel_title')} بـ"
                f"{currency_label(code, lang)} من المشتركين "
                "والتفاعل المرصود فقط. أكّد عشان تشوف "
                "النطاق المقترح وأسبابه.")
    if kind == "channel_profile":
        return (("Advertiser profile draft for "
                 f"{plan.get('channel_title')} (real tracked "
                 "numbers only). Confirm to get the final "
                 "copyable text:\n\n" if en else
                 f"مسودة ملف تعريف قناة "
                 f"{plan.get('channel_title')} للمعلنين "
                 "(أرقام حقيقية مرصودة فقط). أكّد عشان يصلك "
                 "النص النهائي جاهزًا للنسخ والإرسال:\n\n")
                + (plan.get("profile") or ""))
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
        return fresh.get("status") == "published", fresh or post
    return None, post  # scheduled


async def _live_subscribers(context, channel):
    try:
        return await context.bot.get_chat_member_count(
            channel["chat_id"])
    except Exception:
        return None


async def execute(bot, update, context, plan):
    kind = plan.get("action")
    if kind not in ACTIONS:
        return False
    uid = update.effective_user.id
    lang = bot.ai_reply_language(uid, context)
    tr = bot.tr
    store = bot.store
    if not enrich(bot, uid, plan):
        await bot.show_ai(update, context, notice=tr(
            lang, "تغيرت قنواتك، فما نفذت شيئًا.",
            "Your channels changed; nothing was changed."))
        return True
    own = {c["id"]: c for c in bot.own_channels_all(uid)}

    if kind == "create_contest":
        if await bot.limit_hit(update, context, "posts", adding=1):
            return True
        channel = own[plan["channel_id"]]
        done, post = await _publish_text(
            bot, context, uid, channel, plan["text"],
            plan.get("new_time"), plan.get("immediate", True))
        starts = core.parse_iso(post.get("scheduled_at")) \
            or datetime.now(timezone.utc)
        contest = {
            "id": core.new_id("contest_"), "user_id": uid,
            "channel_doc": channel["id"],
            "channel_title": channel.get("title"),
            "chat_id": channel.get("chat_id"),
            "post_id": post["id"],
            "message_id": post.get("message_id"),
            "prize": plan.get("prize") or "",
            "conditions": plan.get("conditions") or "",
            "duration_days": _safe_number(
                plan.get("duration_days")) or 1,
            "ends_at": core.iso(starts + timedelta(
                days=_safe_number(plan.get("duration_days"))
                or 1)),
            "status": "open",
            "created_at": core.iso(datetime.now(timezone.utc)),
        }
        store.put("contests", contest["id"], contest)
        notice = tr(
            lang,
            (f"نُشرت المسابقة في {channel.get('title')} "
             f"وتنتهي {core.format_dt(contest['ends_at'], bot.user_timezone(uid))}. "
             "وقت الاختيار قول لي «اختر فائز المسابقة»."
             if done else
             f"جدولت المسابقة في {channel.get('title')} "
             f"وتنتهي {core.format_dt(contest['ends_at'], bot.user_timezone(uid))}."
             if done is None else
             "ما اكتمل نشر المسابقة الحين وبيعاد تلقائيًا، "
             "والمسابقة محفوظة عندي."),
            (f"Contest published in {channel.get('title')}, "
             f"ends {core.format_dt(contest['ends_at'], bot.user_timezone(uid), lang)}. "
             "Say «pick the contest winner» when ready."
             if done else
             f"Contest scheduled in {channel.get('title')}."
             if done is None else
             "Contest publishing will retry; it is saved."))
        await bot.show_pending(update, context, notice=notice)
        return True

    if kind == "pick_contest_winner":
        people = _clean_names(plan.get("participants"))
        contest = store.get("contests", plan.get("contest_id") or "")
        if not isinstance(contest, dict):
            contest = None
        if not people:
            await bot.show_ai(update, context, notice=tr(
                lang,
                "ما فيه مشاركون مرصودون ولا أسماء ملصقة، فما "
                "اخترت أحدًا. تعليقات مجموعة النقاش توصل "
                "للبوت فقط إن كان مشرفًا فيها. الصق أسماء "
                "المشاركين وقول «اختر فائز المسابقة من: ...».",
                "No tracked participants and no pasted names, "
                "so nobody was picked. Discussion comments "
                "reach the bot only if it is admin there. "
                "Paste the names and ask again."))
            return True
        winner = secrets.choice(people)
        import hashlib, json as _json
        draw_record = {
            "participants_hash": hashlib.sha256(_json.dumps(
                sorted(map(str, people)),
                ensure_ascii=False).encode()).hexdigest(),
            "participants_count": len(people),
            "method": "secrets.choice (cryptographic random)"}
        if contest is not None:
            contest["status"] = "winner_picked"
            contest["winner"] = winner
            contest["participants"] = people
            contest["picked_at"] = core.iso(
                datetime.now(timezone.utc))
            contest["draw_record"] = draw_record
            store.put("contests", contest["id"], contest)
            contest_id = contest["id"]
            channel_title = contest.get("channel_title")
            prize = contest.get("prize") or ""
        else:
            contest_id = ""
            channel_title = plan.get("channel_title") or ""
            prize = ""
        announcement = tr(
            lang,
            f"نتيجة المسابقة في {channel_title}\n\n"
            f"الفائز: {winner}"
            + (f"\nالجائزة: {prize}" if prize else "")
            + f"\nعدد المشاركين: {len(people)}\n\n"
            "مبروك للفائز، وشكرًا لكل من شارك.",
            f"Contest result in {channel_title}\n\n"
            f"Winner: {winner}"
            + (f"\nPrize: {prize}" if prize else "")
            + f"\nParticipants: {len(people)}\n\n"
            "Congratulations to the winner, and thanks to "
            "everyone who entered.")
        if contest is not None:
            contest["announcement"] = announcement
            store.put("contests", contest["id"], contest)
            rows = [[InlineKeyboardButton(
                tr(lang, "انشر إعلان الفائز",
                   "Publish the winner announcement"),
                callback_data=f"contest_announce:{contest_id}")],
                [InlineKeyboardButton(
                    tr(lang, "الرجوع", "Back"),
                    callback_data="ai")]]
            await context.bot.send_message(
                uid,
                tr(lang,
                   "اخترت الفائز عشوائيًا. ذي معاينة الإعلان، "
                   "ما نُشر شيء بعد:\n\n",
                   "Winner picked at random. Announcement "
                   "preview, nothing published yet:\n\n")
                + announcement,
                reply_markup=InlineKeyboardMarkup(rows))
            await bot.show_ai(update, context, notice=tr(
                lang,
                f"الفائز: {winner}. بعثت لك معاينة الإعلان "
                "بزر نشر؛ ما نُشر شيء بعد.",
                f"Winner: {winner}. I sent the announcement "
                "preview with a publish button; nothing "
                "published yet."))
        else:
            await bot.show_ai(update, context, notice=tr(
                lang,
                f"الفائز عشوائيًا من {len(people)} اسم: "
                f"{winner}. ما فيه مسابقة محفوظة مرتبطة، فما "
                "نشرت إعلانًا.",
                f"Random winner from {len(people)} names: "
                f"{winner}. No saved contest is linked, so "
                "no announcement was published."))
        return True

    if kind in ("ad_price_review", "channel_profile"):
        channel = own[plan["channel_id"]]
        subscribers = await _live_subscribers(context, channel)
        stats = channel_stats(bot, channel, subscribers)
        code = resolve_currency(bot, uid, plan, lang)
        if kind == "channel_profile":
            text = profile_text(channel, stats, lang, code)
            await context.bot.send_message(uid, text)
            await bot.show_ai(update, context, notice=tr(
                lang,
                "بعثت لك ملف تعريف القناة في رسالة فوق، "
                "جاهز للنسخ والإرسال للمعلنين. أرقامه "
                "مرصودة فقط، وبدون مشاهدات مدعاة.",
                "Sent the channel profile above, ready to "
                "copy to advertisers. Tracked numbers only, "
                "no claimed views."))
            return True
        low_sar, high_sar, reasons, enough = ad_price(stats)
        low = high = None
        if low_sar is not None:
            low, high = convert_range(low_sar, high_sar, code)
        if low is None:
            body = tr(
                lang,
                "ما أقدر أقترح سعرًا صادقًا الحين: المشتركون "
                "غير مرصودين أو أقل من 50. افتح إحصائيات "
                "القناة مرة عشان يبدأ القياس، وبعدها أراجع "
                "السعر من أرقام حقيقية.",
                "No honest price yet: subscribers are not "
                "tracked or under 50. Open channel statistics "
                "once to start measuring, then ask again.")
        else:
            body = tr(
                lang,
                f"سعر إعلان مقترح لقناة {channel.get('title')}: "
                f"{low}–{high} {currency_label(code, lang)} "
                "للمنشور الإعلاني الواحد.\n\n"
                "السبب:\n"
                + "\n".join("- " + r for r in reasons)
                + ("" if code == "SAR" else
                   "\n\nالتحويل من الريال تقريبي بسعر صرف "
                   "ثابت عندي، مو سعر صرف لحظي.")
                + "\n\nذا تقدير من أرقام مرصودة فقط، مو سعر "
                "سوق مضمون؛ المشاهدات غير متاحة للبوت فما "
                "دخلت في الحساب."
                + ("" if enough else
                   "\nتنبيه: بيانات التفاعل قليلة، فالنطاق "
                   "تقريبي أكثر من المعتاد وبيتحسن مع رصد "
                   "أطول."),
                f"Suggested ad price for {channel.get('title')}: "
                f"{low}–{high} {currency_label(code, lang)} "
                "per ad post.\n\nReasons:\n"
                + "\n".join("- " + r for r in reasons)
                + ("" if code == "SAR" else
                   "\n\nConverted from SAR at a fixed "
                   "approximate rate, not a live exchange rate.")
                + "\n\nAn estimate from tracked numbers only, "
                "not a guaranteed market price; views are "
                "unavailable to bots and excluded."
                + ("" if enough else
                   "\nNote: engagement data is thin, so this "
                   "range is rougher than usual."))
        await bot.render(
            update, context, body[:3500],
            reply_markup=bot.back_markup(
                "ai", tr(lang, "الرجوع", "Back")))
        return True
    return False


_announce_lock = asyncio.Lock()


async def announce_winner(bot, update, context, contest_id):
    """Publish the previewed winner announcement (one tap).
    A double tap (or two devices) must publish it once: the
    status is re-checked inside the lock."""
    async with _announce_lock:
        await _announce_winner_locked(
            bot, update, context, contest_id)


async def _announce_winner_locked(bot, update, context, contest_id):
    uid = update.effective_user.id
    lang = bot.ai_reply_language(uid, context)
    tr = bot.tr
    contest = bot.store.get("contests", contest_id)
    if contest is None or contest.get("user_id") != uid \
            or contest.get("status") != "winner_picked" \
            or not contest.get("announcement"):
        await bot.show_ai(update, context, notice=tr(
            lang, "ذا الإعلان ما عاد متاح (يمكن نشرته).",
            "That announcement is no longer available."))
        return
    channel = next((c for c in bot.own_channels_all(uid)
                    if c["id"] == contest.get("channel_doc")), None)
    if channel is None:
        await bot.show_ai(update, context, notice=tr(
            lang, "القناة ما عادت عندك، فما نشرت شيئًا.",
            "That channel is no longer yours; nothing published."))
        return
    if await bot.limit_hit(update, context, "posts", adding=1):
        return
    done, _post = await _publish_text(
        bot, context, uid, channel, contest["announcement"])
    contest["status"] = "announced"
    contest["announced_at"] = core.iso(datetime.now(timezone.utc))
    bot.store.put("contests", contest["id"], contest)
    await bot.show_pending(update, context, notice=tr(
        lang,
        (f"نُشر إعلان الفائز ({contest.get('winner')}) في "
         f"{channel.get('title')}." if done else
         "ما اكتمل نشر الإعلان الحين وبيعاد تلقائيًا."),
        (f"Winner announcement ({contest.get('winner')}) "
         f"published in {channel.get('title')}." if done else
         "Announcement publishing will retry.")))
