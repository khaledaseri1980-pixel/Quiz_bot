"""Word navigation: type a screen/button name, open that screen.

Khaled 2027-01-01: «ابغى لما اقول لبوت زر يوجهني له مثلا قلت
المساعدة يوجهني للمساعدة او قلت الجدولة يوجهني لها أو قلت
قنواتي يطلع لي قنواتي».

Pure matching only -- no I/O, no credit, no Gemini. A message is
navigation only when, after stripping a leading directing verb
(«افتح», «ودني», «open», ...), it is exactly a known screen name
or alias in Arabic, English or dialect. Longer requests that merely
mention a screen («انشر في قنواتي ذي الرسالة...») never match, so
direct requests keep going to the assistant untouched.

Ambiguous names («الإعلانات» could be the ads contact screen or the
guaranteed ad marketplace) return candidates for buttons instead of
guessing.
"""

import re
import unicodedata

# key -> (Arabic label, English label, aliases)
SCREENS = {
    "home": ("القائمة الرئيسية", "Main menu", (
        "القائمة الرئيسية", "الرئيسية", "القائمة", "البداية",
        "main menu", "home", "menu", "start")),
    "channels": ("القنوات والمجموعات", "Channels and groups", (
        "القنوات", "قنواتي", "قنوات", "إدارة القنوات",
        "المجموعات", "مجموعاتي", "مجموعات", "قنواتي ومجموعاتي",
        "channels", "my channels", "groups", "my groups")),
    "schedule": ("جدولة منشور", "Schedule a post", (
        "الجدولة", "جدولة", "جدولة منشور", "جدولة منشور جديد",
        "schedule", "scheduling", "schedule a post")),
    "batch": ("دفعة صور/وسائط", "Photo/media batch", (
        "دفعة صور", "دفعة وسائط", "دفعة صور/وسائط", "الدفعات",
        "دفعات", "batch", "media batch", "photo batch")),
    "media": ("مكتبة الوسائط", "Media library", (
        "مكتبة الوسائط", "المكتبة", "مكتبتي", "الوسائط",
        "media library", "library", "media")),
    "templates": ("القوالب", "Templates", (
        "القوالب", "قوالبي", "templates", "my templates")),
    "pending": ("المجدولة", "Scheduled posts", (
        "المجدولة", "المنشورات المجدولة", "مجدولاتي",
        "scheduled", "scheduled posts", "pending")),
    "plans": ("الاشتراك والخطط", "Subscription and plans", (
        "الخطط", "الاشتراك", "الاشتراك والخطط", "خطتي",
        "plans", "subscription", "my plan", "pricing")),
    "ads": ("للإعلانات", "For advertising", (
        "للإعلانات", "اعلان عندكم", "أعلن عندكم",
        "advertise with you")),
    "ads_market": ("سوق الإعلانات المضمون",
                   "Guaranteed ad marketplace", (
        "سوق الإعلانات", "سوق الإعلانات المضمون", "سوق الاعلانات",
        "ad marketplace", "ads market", "marketplace")),
    "ai": ("اوصف للبوت ما تريد", "Describe what you want", (
        "اوصف للبوت ما تريد", "الأوامر الكتابية", "أمر كتابي",
        "الطلبات بالكلام", "طلب بالكلام", "الطلبات الذكية",
        "طلب ذكي", "النشر بالكلام",
        "describe what you want", "written commands",
        "requests in words", "smart requests", "word requests",
        "publishing by words")),
    "help": ("المساعدة", "Help", (
        "المساعدة", "مساعدة", "الدعم", "شرح الاستخدام",
        "help", "support")),
    "features": ("خصائص البوت", "Bot features", (
        "خصائص البوت", "الخصائص", "المزايا", "مزايا البوت",
        "features", "bot features")),
    "settings": ("الإعدادات", "Settings", (
        "الإعدادات", "اعدادات", "اعداداتي", "settings", "my settings")),
    "language": ("اللغة", "Language", (
        "اللغة", "تغيير اللغة", "language")),
    "terms": ("الشروط والأحكام", "Terms and Conditions", (
        "الشروط", "الشروط والأحكام", "terms")),
    "privacy": ("سياسة الخصوصية", "Privacy Policy", (
        "الخصوصية", "سياسة الخصوصية", "privacy")),
    "stats": ("الإحصائيات", "Statistics", (
        "الإحصائيات", "احصائيات", "احصائياتي", "statistics", "stats")),
    "log": ("سجل النشر", "Publishing log", (
        "السجل", "سجل النشر", "سجلي", "log", "publishing log")),
    "protection": ("الحماية", "Protection", (
        "الحماية", "حماية", "حماية القناة", "حماية النقاش",
        "protection")),
    "invite": ("رابط دعوتي", "My invite link", (
        "رابط دعوتي", "الدعوة", "دعوتي", "invite", "my invite")),
    "trash": ("سلة المحذوفات", "Trash", (
        "سلة المحذوفات", "المحذوفات", "trash")),
    "owner": ("لوحة المالك", "Owner panel", (
        "لوحة المالك", "المالك", "owner", "owner panel")),
    "devtools": ("أدوات المطور", "Developer tools", (
        "أدوات المطور", "المطور", "devtools", "developer tools")),
}

# Names that legitimately point at more than one screen: offer
# buttons, never guess.
AMBIGUOUS = {
    "الإعلانات": ("ads", "ads_market"),
    "اعلانات": ("ads", "ads_market"),
    "ads": ("ads", "ads_market"),
    "اعلان": ("ads", "ads_market"),
    "الإعلان": ("ads", "ads_market"),
    "الاعلان": ("ads", "ads_market"),
    "advertising": ("ads", "ads_market"),
}

# Leading directing verbs/phrases, Arabic dialect + fusha + English.
_VERBS = (
    "افتح لي", "افتحلي", "افتح", "ودني على", "ودني ل", "ودني",
    "وديني ل", "وديني", "روحني ل", "روحني", "وجهني ل",
    "وجهني", "روح ل", "روح", "اذهب إلى", "اذهب الى", "اذهب",
    "ابغى اشوف", "ابغى أشوف", "ابغى", "أبغى", "ابغا", "اريد",
    "أريد", "عايز", "بدي", "بغيت", "عرض", "اعرض",
    "ورني", "أرني", "هات", "جيب لي", "جيب", "خذني ل", "خذني",
    "بغيت نشوف", "نشوف", "نشوفو", "عايز اشوف", "بدي شوف", "شوف",
    "وين", "open", "show me", "show", "go to", "take me to",
    "i want", "please open", "please", "plz", "pls",
)

_DIACRITICS = re.compile(r"[ً-ٰٟـ]")
_PUNCT = re.compile(r"[؟?!.,،؛:«»\"'()\[\]{}|/\\_-]+")


def normalize(text: str) -> str:
    """Fold Arabic spelling variants so «الإحصائيات»/«الاحصائيات»
    and «المساعدة»/«المساعده» match the same alias."""
    if not isinstance(text, str):
        return ""
    text = unicodedata.normalize("NFKC", text)
    text = "".join(ch for ch in text
                   if unicodedata.category(ch)[0] not in ("C", "S"))
    text = _DIACRITICS.sub("", text)
    text = (text.replace("إ", "ا").replace("أ", "ا")
            .replace("آ", "ا").replace("ة", "ه")
            .replace("ى", "ي").replace("ؤ", "و")
            .replace("ئ", "ي"))
    text = _PUNCT.sub(" ", text.lower())
    return " ".join(text.split())


def _strip_verb(norm: str) -> str:
    for verb in sorted(_VERBS, key=len, reverse=True):
        v = normalize(verb)
        if norm == v:
            return ""
        if norm.startswith(v + " "):
            rest = norm[len(v):].strip()
            # «ودني للمساعدة»: the ل of direction sticks to the
            # definite article, للمساعدة = ل + المساعدة.
            if rest.startswith("لل") and len(rest) > 2:
                rest = "ال" + rest[2:]
            return rest
    return norm


_ALIAS_INDEX = {}
for _key, (_ar, _en, _aliases) in SCREENS.items():
    for _alias in _aliases:
        _ALIAS_INDEX.setdefault(normalize(_alias), set()).add(_key)
_AMBIG_INDEX = {normalize(k): v for k, v in AMBIGUOUS.items()}


def match(text: str):
    """Return (key, candidates).

    key: the single screen to open, or None.
    candidates: screen keys to offer as buttons when the name is
    ambiguous or close to known names; empty when not navigation.
    """
    if not isinstance(text, str):
        return None, []
    raw = text.strip()
    if not raw or len(raw) > 60:
        return None, []
    # Correction: «لا تفتح المساعدة، افتح الإحصائيات» opens the
    # corrected screen, never the negated one and never nothing.
    _parts = [p.strip() for p in re.split(r"[،,؛;]", raw) if p.strip()]
    if len(_parts) >= 2 and set(normalize(_parts[0]).split()) & {
            "لا", "ما", "مو", "مش", "never", "not", "no", "dont", "don"}:
        _key, _cand = match(_parts[-1])
        if _key or _cand:
            return _key, _cand
    full = normalize(raw)
    norm = _strip_verb(full)
    # Trailing politeness: «open my channels please» / «المساعدة
    # لو سمحت» is still just the screen name.
    for _tail in (" please", " plz", " pls", " لو سمحت", " من فضلك",
                  " يعطيك العافيه"):
        if norm.endswith(_tail):
            norm = norm[:-len(_tail)].strip()
    # An exact screen name wins before the negation guard: the ai
    # screen is literally «اوصف للبوت ما تريد», whose «ما» is part
    # of the name, not a negation.
    if norm in _ALIAS_INDEX and norm not in _AMBIG_INDEX:
        keys = _ALIAS_INDEX[norm]
        if len(keys) == 1:
            return next(iter(keys)), []
    if norm in _AMBIG_INDEX:
        return None, list(_AMBIG_INDEX[norm])
    # Negated navigation («الجدولة لا», «لا تفتح المساعدة») is not
    # navigation at all; never let the close-name fallback guess.
    if set(full.split()) & {"لا", "ما", "مو", "مش", "ابدا", "never",
                            "not", "no", "dont", "don"}:
        return None, []
    if norm in _ALIAS_INDEX and norm not in _AMBIG_INDEX:
        keys = _ALIAS_INDEX[norm]
        if len(keys) == 1:
            return next(iter(keys)), []
    # «إلى/لـ» left over after a verb: «ودني للمساعدة» -> «المساعدة»,
    # «روح إلى الحماية» -> «الحماية».
    if norm.startswith("لل") and len(norm) > 2:
        candidate = "ال" + norm[2:]
        if candidate in _ALIAS_INDEX or candidate in _AMBIG_INDEX:
            norm = candidate
    for prefix in ("الي ", "إلى ", "ل"):
        p = normalize(prefix)
        if norm.startswith(p) and len(norm) > len(p):
            candidate = norm[len(p):].strip()
            if candidate in _ALIAS_INDEX or candidate in _AMBIG_INDEX:
                norm = candidate
                break
    if not norm:
        return None, []
    if norm in _AMBIG_INDEX:
        return None, list(_AMBIG_INDEX[norm])
    keys = _ALIAS_INDEX.get(norm)
    if keys:
        if len(keys) == 1:
            return next(iter(keys)), []
        return None, sorted(keys)
    # Doubled final letter typo: «المساعدهه» -> «المساعده».
    if len(norm) > 3 and norm[-1] == norm[-2] and \
            norm[:-1] in _ALIAS_INDEX:
        _keys = _ALIAS_INDEX[norm[:-1]]
        if len(_keys) == 1:
            return next(iter(_keys)), []
    # Close names: the typed words are a prefix of a known alias or
    # share its first word («سوق» -> marketplace, «لوحة» -> owner).
    # Only for very short input so real requests are never stolen.
    if len(norm.split()) <= 2:
        close = []
        for alias, alias_keys in _ALIAS_INDEX.items():
            if alias.startswith(norm + " ") or \
                    norm.startswith(alias + " "):
                for key in alias_keys:
                    if key not in close:
                        close.append(key)
        if len(close) == 1:
            return close[0], []
        if 1 < len(close) <= 4:
            return None, close
    return None, []
