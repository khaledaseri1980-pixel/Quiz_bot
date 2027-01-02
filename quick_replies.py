"""Ready replies to famous short phrases (Khaled 2027-01-02:
«خلي في ردود جاهزة على العبارات المشهورة مثل السلام عليكم أو
الو»).

Local and instant: no Gemini call, no written-command credit.
Matching is whole-message only after safe normalisation, so a
greeting attached to a real request («السلام عليكم انشر...»,
«شكرا بس عدّل...») never matches and keeps its normal route.
Length is capped, digits/links/commands never become a greeting,
and repeated letters are collapsed only within reason.
"""

import re

MAX_LEN = 60

# normalised phrase -> (arabic reply, english reply)
_REPLIES = {
    "السلام عليكم": (
        "وعليكم السلام ورحمة الله وبركاته. كيف أقدر أساعدك؟",
        "Wa alaikum assalam. How can I help you?"),
    "سلام عليكم": (
        "وعليكم السلام ورحمة الله وبركاته. كيف أقدر أساعدك؟",
        "Wa alaikum assalam. How can I help you?"),
    "السلام عليكم ورحمه الله": (
        "وعليكم السلام ورحمة الله وبركاته. كيف أقدر أساعدك؟",
        "Wa alaikum assalam wa rahmatullah. How can I help you?"),
    "السلام عليكم ورحمه الله وبركاته": (
        "وعليكم السلام ورحمة الله وبركاته. كيف أقدر أساعدك؟",
        "Wa alaikum assalam wa rahmatullahi wa barakatuh. "
        "How can I help you?"),
    "وعليكم السلام": (
        "أهلًا بك. كيف أقدر أساعدك؟",
        "Welcome. How can I help you?"),
    "الو": ("أهلًا بك، أنا معك. كيف أقدر أساعدك؟",
            "Hello, I am here. How can I help you?"),
    "هلا": ("أهلًا وسهلًا بك. كيف أقدر أساعدك؟",
            "Hello and welcome. How can I help you?"),
    "هلا والله": ("أهلًا وسهلًا بك. كيف أقدر أساعدك؟",
                  "Hello and welcome. How can I help you?"),
    "يا هلا": ("أهلًا وسهلًا بك. كيف أقدر أساعدك؟",
               "Hello and welcome. How can I help you?"),
    "مرحبا": ("مرحبًا بك. كيف أقدر أساعدك؟",
              "Welcome. How can I help you?"),
    "مرحبا بك": ("مرحبًا بك. كيف أقدر أساعدك؟",
                 "Welcome. How can I help you?"),
    "اهلا": ("أهلًا وسهلًا بك. كيف أقدر أساعدك؟",
             "Hello and welcome. How can I help you?"),
    "اهلا وسهلا": ("أهلًا وسهلًا بك. كيف أقدر أساعدك؟",
                   "Hello and welcome. How can I help you?"),
    "اهلين": ("أهلًا وسهلًا بك. كيف أقدر أساعدك؟",
              "Hello and welcome. How can I help you?"),
    "صباح الخير": ("صباح النور والسرور. كيف أقدر أساعدك؟",
                   "Good morning. How can I help you?"),
    "مساء الخير": ("مساء النور والسرور. كيف أقدر أساعدك؟",
                   "Good evening. How can I help you?"),
    "كيف حالك": ("بخير والحمد لله. كيف أقدر أساعدك؟",
                 "I am well, thank you. How can I help you?"),
    "كيفك": ("بخير والحمد لله. كيف أقدر أساعدك؟",
             "I am well, thank you. How can I help you?"),
    "شلونك": ("بخير والحمد لله. كيف أقدر أساعدك؟",
              "I am well, thank you. How can I help you?"),
    "اخبارك": ("بخير والحمد لله. كيف أقدر أساعدك؟",
               "I am well, thank you. How can I help you?"),
    "شكرا": ("العفو، سعيد بمساعدتك.",
             "You are welcome, glad to help."),
    "شكرا لك": ("العفو، سعيد بمساعدتك.",
                "You are welcome, glad to help."),
    "شكرا جزيلا": ("العفو، سعيد بمساعدتك.",
                   "You are welcome, glad to help."),
    "جزاك الله خيرا": ("وإياك، بارك الله فيك.",
                       "And you too, thank you."),
    "جزاك الله خير": ("وإياك، بارك الله فيك.",
                      "And you too, thank you."),
    "تمام": ("تمام. كيف أقدر أساعدك؟",
             "Great. How can I help you?"),
    "اوكي": ("تمام. كيف أقدر أساعدك؟",
             "Okay. How can I help you?"),
    "مع السلامه": ("في أمان الله. سعيد بخدمتك.",
                   "Goodbye. Glad to help."),
    "الى اللقاء": ("إلى اللقاء. سعيد بخدمتك.",
                   "See you soon. Glad to help."),
    "hello": ("Hello and welcome. How can I help you?",
              "Hello and welcome. How can I help you?"),
    "hi": ("Hello and welcome. How can I help you?",
           "Hello and welcome. How can I help you?"),
    "hey": ("Hello and welcome. How can I help you?",
            "Hello and welcome. How can I help you?"),
    "good morning": ("Good morning. How can I help you?",
                     "Good morning. How can I help you?"),
    "good evening": ("Good evening. How can I help you?",
                     "Good evening. How can I help you?"),
    "thank you": ("You are welcome, glad to help.",
                  "You are welcome, glad to help."),
    "thanks": ("You are welcome, glad to help.",
               "You are welcome, glad to help."),
    "how are you": ("I am well, thank you. How can I help you?",
                    "I am well, thank you. How can I help you?"),
    "bye": ("Goodbye. Glad to help.",
            "Goodbye. Glad to help."),
    "goodbye": ("Goodbye. Glad to help.",
                "Goodbye. Glad to help."),
    "ok": ("Okay. How can I help you?",
           "Okay. How can I help you?"),
    "okay": ("Okay. How can I help you?",
             "Okay. How can I help you?"),
    "وعليكم السلام ورحمه الله وبركاته": (
        "أهلًا بك. كيف أقدر أساعدك؟",
        "Welcome. How can I help you?"),
    "صباح النور": ("صباح النور والسرور. كيف أقدر أساعدك؟",
                   "Good morning. How can I help you?"),
    "مساء النور": ("مساء النور والسرور. كيف أقدر أساعدك؟",
                   "Good evening. How can I help you?"),
    "حياك الله": ("حيّاك الله وبيّاك. كيف أقدر أساعدك؟",
                  "Welcome. How can I help you?"),
    "اهلا بك": ("أهلًا وسهلًا بك. كيف أقدر أساعدك؟",
                "Hello and welcome. How can I help you?"),
    "يعطيك العافيه": ("الله يعافيك. كيف أقدر أساعدك؟",
                      "Thank you. How can I help you?"),
    "الله يعطيك العافيه": ("الله يعافيك ويبارك فيك. كيف أقدر أساعدك؟",
                           "Thank you. How can I help you?"),
    "تسلم": ("الله يسلّمك. كيف أقدر أساعدك؟",
             "Thank you. How can I help you?"),
    "ممنون": ("العفو، سعيد بمساعدتك.",
              "You are welcome, glad to help."),
    "بارك الله فيك": ("وفيك بارك الله. كيف أقدر أساعدك؟",
                      "And you too, thank you."),
    "كيداير": ("لاباس، الحمد لله. كيف أقدر أساعدك؟",
               "I am well, thank you. How can I help you?"),
    "لاباس": ("لاباس، الحمد لله. كيف أقدر أساعدك؟",
              "I am well, thank you. How can I help you?"),
    "good night": ("Good night. Glad to help.",
                   "Good night. Glad to help."),
    "thx": ("You are welcome, glad to help.",
            "You are welcome, glad to help."),
    "welcome": ("Welcome. How can I help you?",
                "Welcome. How can I help you?"),
    "assalamu alaikum": (
        "Wa alaikum assalam. How can I help you?",
        "Wa alaikum assalam. How can I help you?"),
}

_DIACRITICS = re.compile(r"[ً-ٰٟ]")
# Emoji / symbols / punctuation are decoration only; digits, links
# and slashes stay disqualifying (checked before stripping).
_DECOR = re.compile(r"[^\w\s]", re.UNICODE)


def normalize(text) -> str:
    """Safe normalisation; '' when the text cannot be a phrase."""
    if not isinstance(text, str):
        return ""
    raw = text.strip()
    if not raw or len(raw) > MAX_LEN:
        return ""
    if any(ch.isdigit() for ch in raw):
        return ""
    low = raw.lower()
    if "://" in low or "t.me/" in low or low.startswith("/"):
        return ""
    cleaned = _DIACRITICS.sub("", low)
    for src, dst in (("أ", "ا"), ("إ", "ا"), ("آ", "ا"),
                     ("ى", "ي"), ("ة", "ه"), ("ؤ", "و"),
                     ("ئ", "ي"), ("ـ", "")):
        cleaned = cleaned.replace(src, dst)
    cleaned = _DECOR.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    # Reasonable letter stretching («هلااا», «helloo»): collapse a
    # run of 3+ identical letters to one, runs of 2 stay («الله»).
    cleaned = re.sub(r"(.)\1{2,}", r"\1", cleaned)
    return cleaned


def _squeezed(phrase: str) -> str:
    return re.sub(r"(.)\1+", r"\1", phrase)


_SQUEEZED = {_squeezed(k): v for k, v in _REPLIES.items()}


def quick_reply(text, lang: str = "ar") -> str | None:
    """Ready reply for a whole famous phrase, else None."""
    phrase = normalize(text)
    if not phrase:
        return None
    # A doubled final letter («هلاا», «شكراا») is the same greeting;
    # squeezed lookup only, whole message still required.
    pair = _REPLIES.get(phrase) or _SQUEEZED.get(_squeezed(phrase))
    if pair is None:
        return None
    return pair[1] if lang == "en" else pair[0]


def phrases() -> tuple:
    return tuple(_REPLIES)
