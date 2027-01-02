"""Dialect and English word book sent to Gemini as hints.

Only entries whose words appear in the request are sent, so the book
can grow without making every call longer. Hints never act by
themselves: the action is still validated and confirmed."""
from __future__ import annotations

import re

# meaning -> words and phrases (Gulf, Egyptian, Levantine, Iraqi,
# Maghrebi, Yemeni, Sudanese, English)
WORDS = {
    "delete": "احذف امسح شيل اشيل نمسح نشيل الغ الغي كنسل فكنا طير حذف الغاء مسح ازالة "
              "شطب امحي احذفها شيلو|delete|remove|cancel|drop|"
              "get rid of|scrap|emsa7",
    "publish now": "انشر نزل نزّل ارسل دز طرش ابعث ابعت حط صيفط "
                   "رسل|publish|post it|send|share|drop it now",
    "schedule": "جدول جدولة برمج وقت حدد موعد|schedule|queue|plan it|set up",
    "move earlier": "قدم قدّم بكّر بكر عجل عجّل|earlier|bring forward|"
                    "move up",
    "move later": "أخر اخر أجل اجل أخّر وخر أخره ركن|later|delay|"
                  "postpone|push back|push it",
    "change text": "عدل عدّل غير غيّر بدل صلح زبط ظبط ضبط بدّل|edit|"
                   "change|rewrite|fix",
    "show": "ورني وريني ورجيني فرجيني شوفني شوف اعرض طلع عطني هات "
            "أرني|show|list|view|display",
    "want": "ابغى أبغى ابي أبي عايز عاوز بدي أريد اريد نبغي بغيت ودي "
            "داير أشتي اشتي|i want|i need|gonna|wanna",
    "now": "الحين دلوقتي دلوقت هلأ هلق هسه هسع توا دابا ذلحين الآن "
           "فيسع|now|right away|asap|immediately",
    "tomorrow": "بكرة بكرا بكره باكر باچر غدا غدوة|tomorrow|tmrw",
    "today": "اليوم النهارده النهاردة هاليوم|today|tonight",
    "later today": "بعدين بعدها شوي شوية لاحقا|in a bit|later on",
    "what": "وش ايش إيش ايه إيه شو شنو اشنو آش|what",
    "all": "كل كلها كلشي كله جميع الكل|all|everything|every",
    "except": "إلا الا ماعدا ما عدا غير|except|but not|apart from",
    "do not": "لا مو مش ماني مابي مبغى ماشي|don't|do not|never",
    "same as before": "نفسه نفس الشي كمان برضو برضه همين زيه زيها "
                      "مثله|same|also|too|likewise",
    "the last one": "الأخير الاخير آخر واحد اللي تحت التالي|last one|"
                    "latest",
    "the first one": "الأول الاول أول واحد اللي فوق|first one",
}
# compound expressions and well known sayings
PHRASES = {
    "على طول": "immediately", "من غير تأخير": "immediately",
    "قبل شوي": "a short while ago", "بعد شوي": "in about 30 minutes",
    "بعد شوية": "in about 30 minutes",
    "على بال ما": "while waiting until", "أول بأول": "one by one as ready",
    "يوم ورا يوم": "every day", "يوم بعد يوم": "every other day",
    "كل يومين": "every 2 days", "مرة بالأسبوع": "weekly",
    "آخر الأسبوع": "the weekend", "نهاية الأسبوع": "the weekend",
    "بعد بكرة": "the day after tomorrow",
    "بعد بكره": "the day after tomorrow",
    "عقب باكر": "the day after tomorrow",
    "إن شاء الله": "a courtesy, not a condition",
    "الله يعافيك": "a courtesy, ignore it",
    "لو سمحت": "please, ignore it", "تكفى": "please, ignore it",
    "من فضلك": "please, ignore it",
    "خلاص لا": "cancel what was just asked",
    "كنسل الموضوع": "cancel what was just asked",
    "ولا أقول لك": "a correction follows; the later part wins",
    "ولا اقولك": "a correction follows; the later part wins",
    "قصدي": "a correction follows; the later part wins",
    "زي ما هو": "keep unchanged", "على حاله": "keep unchanged",
    "خليه مكانه": "keep unchanged",
    "a couple of hours": "2 hours", "half an hour": "30 minutes",
    "first thing in the morning": "early morning",
    "end of the week": "the weekend", "scratch that": "a correction "
    "follows; the later part wins", "never mind": "cancel what was "
    "just asked", "as is": "keep unchanged",
}
# fixed clock times used when the user names a period, not a time
TIMES = {
    "الفجر": "05:00", "الصبح": "09:00", "الصباح": "09:00",
    "الضحى": "10:00", "الظهر": "12:30", "العصر": "16:00",
    "المغرب": "18:15", "العشا": "20:00", "العشاء": "20:00",
    "الليل": "21:00", "آخر الليل": "23:30", "نص الليل": "00:00",
    "منتصف الليل": "00:00", "dawn": "05:00", "morning": "09:00",
    "noon": "12:00", "afternoon": "16:00", "evening": "19:00",
    "night": "21:00", "midnight": "00:00",
}


def _fold(text: str) -> str:
    text = re.sub("[\u064b-\u0652]", "", str(text or "").lower())
    return re.sub("[أإآ]", "ا", text)


def _found(word: str, text: str) -> bool:
    # Arabic glues و/ف/ب/ل/ال to the front and pronouns to the end
    tail = r"(?:ه|ها|هم|و|ي|لي|ها لي)?"
    return bool(re.search(
        r"(?<!\w)(?:[وفبل]|بال|ال)?" + re.escape(_fold(word)) + tail
        + r"(?!\w)", text))


def hints(request_text: str) -> str:
    # Hints only: a giant pasted text must not stall the request.
    text = _fold(str(request_text or "")[:4000])
    lines = []
    for meaning, groups in WORDS.items():
        first, *rest = groups.split("|")
        hit = [w for w in first.split() + rest if _found(w, text)]
        if meaning == "delete" and _found("drop it now", text):
            hit = [w for w in hit if w != "drop"]
        if hit:
            lines.append(f"{'/'.join(hit[:4])} = {meaning}")
    lines += [f"{phrase} = {meaning}" for phrase, meaning in PHRASES.items()
              if _found(phrase, text)]
    matched_times = [(name, clock) for name, clock in TIMES.items()
                     if _found(name, text)]
    # «آخر الليل» is 23:30 only; the shorter «الليل» inside it must not
    # add a conflicting 21:00 hint.
    kept = []
    for name, clock in sorted(matched_times, key=lambda p: -len(p[0])):
        if not any(name != other and name in other
                   for other, _ in kept):
            kept.append((name, clock))
    lines += [f"{name} = {clock}" for name, clock in kept]
    if not lines:
        return ""
    return ("Word hints (dialect dictionary; use them unless the context "
            "says otherwise; a clock time the user states wins):\n"
            + "\n".join(lines[:30]) + "\n")
