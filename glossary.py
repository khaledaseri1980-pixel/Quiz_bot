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

# Classified by dialect (2027-01-02 expansion). Same hint-only
# rule: a word here never acts by itself.
DIALECTS = {
 "gulf": {
  "delete": "شيله اشيله امسحه احذفه طيّره فكنا منه|شيل ذا",
  "publish now": "نزّله دزّه طرشه ارسله حطّه|نزله الحين",
  "schedule": "جدوله وقّته خلّه لبعدين|حطه بالجدولة",
  "move later": "ودّه بعدين ودّه بكرة أخّره خلّه عقب|خلّه لبعدين",
  "move earlier": "قدّمه بكّر فيه عجّل فيه|قرّبه شوي",
  "edit": "عدّله غيّره بدّله صلّحه|زبّطه",
  "show": "ورّني علّمني وش عندي|هات اللي عندي",
  "want": "ابغى أبي ودي نبغى|ودي اسوي",
  "now": "الحين ذلحين توّه|على طول",
  "tomorrow": "بكرة باكر عقب باكر|بعد بكرة",
  "all": "الكل كلها جميعها|كل شي",
  "except": "إلا ما عدا غيره|بس مو ذا",
  "repeat": "كرّره عيده ردّده|مرة ثانية",
  "stop": "وقّفه خلاص وقف|لا عاد",
  "pin": "ثبّته علّقه فوق|خلّه مثبت",
  "copy": "انسخه سوّ مثله|نفسه بالضبط",
 },
 "egyptian": {
  "delete": "شيله امسحه احذفه الغيه|شيل ده|امسح ده",
  "publish now": "نزّله ابعته حطّه انشره|نزله دلوقتي",
  "schedule": "جدوله خلّيه لبعدين|حطه في الجدولة",
  "move later": "أجّله أخّره خلّيه لبكرة|وديه لبكرة",
  "move earlier": "قدّمه بدري عجّل بيه|قرّبه شوية",
  "edit": "عدّله غيّره صلّحه ظبّطه|زبطه",
  "show": "ورّيني فرّجني هات|عايز أشوف",
  "want": "عايز عاوز نفسي|عايز أعمل",
  "now": "دلوقتي دلوقت حالًا|على طول",
  "tomorrow": "بكرة بعد بكرة|بكره الصبح",
  "all": "كله كلهم جميعهم|كل حاجة",
  "except": "إلا ما عدا غير|بس مش ده",
  "repeat": "كرّره عيده تاني|مرة كمان",
  "stop": "وقّفه خلاص كفاية|بلاش كده",
  "pin": "ثبّته علّقه|خليه مثبت",
  "copy": "انسخه اعمل زيه|نفسه بالظبط",
 },
 "levantine": {
  "delete": "شيلو امسحو احذفو الغيه|شيل هاد",
  "publish now": "نزّلو ابعتو حطّو انشرو|نزلو هلق",
  "schedule": "جدولو خلّيه لبعدين|حطو بالجدولة",
  "move later": "أجّلو أخّرو خلّيه لبكرا|وديه لبكرا",
  "move earlier": "قدّمو بكّر فيه|قرّبو شوي",
  "edit": "عدّلو غيّرو صلّحو زبّطو|ظبطو",
  "show": "فرجيني ورجيني هات|بدي شوف",
  "want": "بدي بدّي حابب|بدي اعمل",
  "now": "هلق هلأ هسا|دغري",
  "tomorrow": "بكرا بعد بكرا|بكرا الصبح",
  "all": "كلو كلن جميعن|كل شي",
  "except": "إلا ما عدا غير|بس مو هاد",
  "repeat": "كرّرو عيدو|مرة تانية",
  "stop": "وقّفو خلص بكفي|بلا هالشي",
  "pin": "ثبّتو علّقو|خليه مثبت",
  "copy": "انسخو اعمل متلو|نفسو تمامًا",
 },
 "iraqi": {
  "delete": "شيله امسحه احذفه الغيه|شيل هذا",
  "publish now": "نزّله دزّه ابعثه حطّه|نزله هسه",
  "schedule": "جدوله خلّيه لبعدين|خليه بالجدولة",
  "move later": "أجّله أخّره خلّيه لباجر|وديه لباجر",
  "move earlier": "قدّمه بكّر بيه|قرّبه شوية",
  "edit": "عدّله غيّره صلّحه|رتبّه",
  "show": "شوفني فرجيني جيب|أريد أشوف",
  "want": "أريد اريد أشتهي|أريد أسوي",
  "now": "هسه هسع هسة|رأسًا",
  "tomorrow": "باجر عقب باجر|باجر الصبح",
  "all": "كله كلهم جميعهم|كلشي",
  "except": "إلا ما عدا غير|بس مو هذا",
  "repeat": "كرّره عيده همين|مرة لخ",
  "stop": "وقّفه خلاص كافي|عوفه",
  "pin": "ثبّته علّقه|خليه مثبت",
  "copy": "انسخه سوّي مثله|نفسه بالضبط",
 },
 "maghrebi": {
  "delete": "حيّدو مسحو حيدو|حيد هادا",
  "publish now": "صيفطو نزّلو حطّو|صيفطو دابا",
  "schedule": "برمجو خلّيه لغدا|حطو فالبرمجة",
  "move later": "أجّلو أخّرو خلّيه لغدا|خليه من بعد",
  "move earlier": "قدّمو قرّبو|بكّر بيه",
  "edit": "بدّلو صلّحو عدّلو|قادّو",
  "show": "ورّيني بيّن ليا جيب|بغيت نشوف",
  "want": "بغيت نبغي بغينا|بغيت ندير",
  "now": "دابا دابا نيت|فيسع",
  "tomorrow": "غدا بعد غدا|غدا الصباح",
  "all": "كلو كلشي جميعو|كلشي كامل",
  "except": "إلا من غير غير|غير هادا لا",
  "repeat": "عاودو كرّرو|مرة أخرى",
  "stop": "حبّسو صافي باركا|بلا ما تكمل",
  "pin": "ثبّتو علّقو|خليه مثبت",
  "copy": "نسخو دير بحالو|نفسو نيت",
 },
 "yemeni": {
  "delete": "شيله امسحه احذفه|شيل ذا",
  "publish now": "نزّله ارسله حطّه|نزله ذلحين",
  "schedule": "جدوله خلّيه لبعدين|حطه بالجدولة",
  "move later": "أجّله أخّره خلّيه لبكرة|وديه لبكرة",
  "move earlier": "قدّمه بكّر به|قرّبه قليل",
  "edit": "عدّله غيّره صلّحه|سوّيه تمام",
  "show": "ورّني هات|اشتي اشوف",
  "want": "اشتي أشتي ابغى|اشتي اسوي",
  "now": "ذلحين الآن حالًا|على طول",
  "tomorrow": "بكرة بعد بكرة|بكرة الصبح",
  "all": "كله كلهم جميعهم|كل شي",
  "except": "إلا ما عدا غير|بس مو ذا",
  "repeat": "كرّره عيده|مرة ثانية",
  "stop": "وقّفه خلاص يكفي|لا عاد تسوي",
  "pin": "ثبّته علّقه|خليه مثبت",
  "copy": "انسخه سوّ مثله|نفسه تمام",
 },
 "sudanese": {
  "delete": "شيلو امسحو احذفو|شيل ده",
  "publish now": "نزّلو رسّلو حطّو|نزلو هسي",
  "schedule": "جدولو خلّيهو لبعدين|حطو في الجدولة",
  "move later": "أجّلو أخّرو خلّيهو لبكرة|وديهو لبكرة",
  "move earlier": "قدّمو قرّبو|بكّر بيهو",
  "edit": "عدّلو غيّرو صلّحو|ظبطو",
  "show": "ورّيني جيب|داير أشوف",
  "want": "داير دايرة عايز|داير أعمل",
  "now": "هسي هسا حالًا|طوالي",
  "tomorrow": "بكرة بعد بكرة|بكرة الصباح",
  "all": "كلو كلهم جميعهم|أي حاجة",
  "except": "إلا ما عدا غير|بس ما ده",
  "repeat": "كرّرو عيدو تاني|مرة تانية",
  "stop": "وقّفو خلاص كفاية|خليهو",
  "pin": "ثبّتو علّقو|خليه مثبت",
  "copy": "انسخو أعمل زيو|نفسو بالضبط",
 },
 "english": {
  "delete": "delete remove cancel scrap|take it down|get rid of it",
  "publish now": "publish post send share|post it now|put it up",
  "schedule": "schedule queue plan|set it up for later",
  "move later": "delay postpone|push it back|move it later",
  "move earlier": "earlier|bring it forward|move it up",
  "edit": "edit change rewrite fix|tweak it",
  "show": "show list view display|let me see",
  "want": "want need|i want to|i need to",
  "now": "now asap|right away|immediately",
  "tomorrow": "tomorrow|the day after tomorrow",
  "all": "all everything every|all of them",
  "except": "except|apart from|but not",
  "repeat": "repeat again|one more time|do it again",
  "stop": "stop pause halt|never mind that",
  "pin": "pin|pin it to the top",
  "copy": "copy duplicate|same as that",
 },
}
# More compound / famous colloquial phrases.
PHRASES.update({
 "من الآخر": "in short, the final decision",
 "على راسي": "a courtesy, ignore it",
 "ما عليك": "do not worry, a courtesy",
 "خلاص تمام": "agreed, keep as planned",
 "زي ما قلت لك": "as previously said",
 "نفس الكلام": "the same text again",
 "أول شي": "firstly, step one",
 "آخر شي": "lastly, final step",
 "قبل ما تنشر": "before publishing, a condition",
 "بعد ما تنشر": "after publishing, a sequence",
 "واحد واحد": "one by one",
 "حبة حبة": "little by little, one by one",
 "على مهلك": "take your time, no rush",
 "بسرعة بسرعة": "urgently, as soon as possible",
 "مو الحين": "not now, later",
 "مش دلوقتي": "not now, later",
 "مو هلق": "not now, later",
 "مو هسه": "not now, later",
 "ماشي الحال": "acceptable, keep it",
 "تمام التمام": "perfect, agreed",
 "يا ريت": "a wish, please if possible",
 "إن أمكن": "if possible, optional",
 "إذا تقدر": "if you can, optional",
 "لو تقدر": "if you can, optional",
 "as soon as possible": "urgently, now",
 "one by one": "sequentially, one at a time",
 "day by day": "daily, gradually",
 "week by week": "weekly, gradually",
 "from now on": "starting now, recurring",
 "at the end of the day": "finally, in conclusion",
 "first things first": "step one before the rest",
})


def total_entries() -> int:
    """Words + phrases + times in the whole book (for reports)."""
    def count(groups):
        first, *rest = groups.split("|")
        return len(first.split()) + len(rest)
    return (sum(count(v) for v in WORDS.values())
            + sum(count(v) for d in DIALECTS.values()
                  for v in d.values())
            + len(PHRASES) + len(TIMES))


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
    for dialect, meanings in DIALECTS.items():
        for meaning, groups in meanings.items():
            first, *rest = groups.split("|")
            hit = [w for w in first.split() + rest if _found(w, text)]
            if hit:
                lines.append(
                    f"{'/'.join(hit[:3])} = {meaning} ({dialect})")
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
