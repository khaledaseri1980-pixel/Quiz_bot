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
    "الي اللقاء": ("إلى اللقاء. سعيد بخدمتك.",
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
    # More famous whole phrases (full-audit-1). Every key is in
    # normalize() form and none is a screen/button name, so a
    # greeting never steals navigation or a real request: the
    # whole message must still be exactly the phrase.
    "سلام": ("وعليكم السلام. كيف أقدر أساعدك؟",
             "Wa alaikum assalam. How can I help you?"),
    "سلامات": ("الله يسلّمك. كيف أقدر أساعدك؟",
               "Hello and welcome. How can I help you?"),
    "هاي": ("أهلًا وسهلًا بك. كيف أقدر أساعدك؟",
            "Hello and welcome. How can I help you?"),
    "هلو": ("أهلًا وسهلًا بك. كيف أقدر أساعدك؟",
            "Hello and welcome. How can I help you?"),
    "مراحب": ("مرحبًا بك. كيف أقدر أساعدك؟",
              "Welcome. How can I help you?"),
    "يا مرحبا": ("مرحبًا بك. كيف أقدر أساعدك؟",
                 "Welcome. How can I help you?"),
    "يا اهلا": ("أهلًا وسهلًا بك. كيف أقدر أساعدك؟",
                "Hello and welcome. How can I help you?"),
    "اهلا وسهلا بك": ("أهلًا وسهلًا بك. كيف أقدر أساعدك؟",
                      "Hello and welcome. How can I help you?"),
    "اهلين وسهلين": ("أهلًا وسهلًا بك. كيف أقدر أساعدك؟",
                     "Hello and welcome. How can I help you?"),
    "هلا وغلا": ("أهلًا وسهلًا بك. كيف أقدر أساعدك؟",
                 "Hello and welcome. How can I help you?"),
    "حياك": ("حيّاك الله وبيّاك. كيف أقدر أساعدك؟",
             "Welcome. How can I help you?"),
    "نورت": ("النور نورك. كيف أقدر أساعدك؟",
             "Welcome. How can I help you?"),
    "منور": ("النور نورك. كيف أقدر أساعدك؟",
             "Welcome. How can I help you?"),
    "صباح الورد": ("صباح النور والسرور. كيف أقدر أساعدك؟",
                   "Good morning. How can I help you?"),
    "مساء الورد": ("مساء النور والسرور. كيف أقدر أساعدك؟",
                   "Good evening. How can I help you?"),
    "تصبح علي خير": ("وأنت من أهل الخير. سعيد بخدمتك.",
                     "Good night. Glad to help."),
    "تصبحون علي خير": ("وأنتم من أهل الخير. سعيد بخدمتك.",
                       "Good night. Glad to help."),
    "كيف الاحوال": ("بخير والحمد لله. كيف أقدر أساعدك؟",
                    "I am well, thank you. How can I help you?"),
    "شخبارك": ("بخير والحمد لله. كيف أقدر أساعدك؟",
               "I am well, thank you. How can I help you?"),
    "اخبارك ايه": ("بخير والحمد لله. كيف أقدر أساعدك؟",
                   "I am well, thank you. How can I help you?"),
    "ازيك": ("بخير والحمد لله. كيف أقدر أساعدك؟",
             "I am well, thank you. How can I help you?"),
    "عامل ايه": ("بخير والحمد لله. كيف أقدر أساعدك؟",
                 "I am well, thank you. How can I help you?"),
    "شنحوالك": ("لاباس، الحمد لله. كيف أقدر أساعدك؟",
                "I am well, thank you. How can I help you?"),
    "لاباس عليك": ("لاباس، الحمد لله. كيف أقدر أساعدك؟",
                   "I am well, thank you. How can I help you?"),
    "كيداير لاباس": ("لاباس، الحمد لله. كيف أقدر أساعدك؟",
                     "I am well, thank you. How can I help you?"),
    "مشكور": ("العفو، سعيد بمساعدتك.",
              "You are welcome, glad to help."),
    "مشكورين": ("العفو، سعيد بمساعدتك.",
                "You are welcome, glad to help."),
    "الف شكر": ("العفو، سعيد بمساعدتك.",
                "You are welcome, glad to help."),
    "شكرا كثير": ("العفو، سعيد بمساعدتك.",
                  "You are welcome, glad to help."),
    "يسلمو": ("الله يسلّمك. كيف أقدر أساعدك؟",
              "Thank you. How can I help you?"),
    "تسلم ايدك": ("الله يسلّمك. كيف أقدر أساعدك؟",
                  "Thank you. How can I help you?"),
    "الله يسلمك": ("الله يسلّمك ويبارك فيك. كيف أقدر أساعدك؟",
                   "Thank you. How can I help you?"),
    "ما قصرت": ("العفو، سعيد بمساعدتك.",
                "You are welcome, glad to help."),
    "ماقصرت": ("العفو، سعيد بمساعدتك.",
               "You are welcome, glad to help."),
    "الله يجزاك خير": ("وإياك، بارك الله فيك.",
                       "And you too, thank you."),
    "حاضر": ("تمام. كيف أقدر أساعدك؟",
             "Okay. How can I help you?"),
    "ابشر": ("تمام. كيف أقدر أساعدك؟",
             "Okay. How can I help you?"),
    "اوك": ("تمام. كيف أقدر أساعدك؟",
            "Okay. How can I help you?"),
    "ممتاز": ("سعيد أن الأمر ناسبك. كيف أقدر أساعدك؟",
              "Glad to hear it. How can I help you?"),
    "رايع": ("سعيد أن الأمر ناسبك. كيف أقدر أساعدك؟",
             "Glad to hear it. How can I help you?"),
    "جميل": ("سعيد أن الأمر ناسبك. كيف أقدر أساعدك؟",
             "Glad to hear it. How can I help you?"),
    "حلو": ("سعيد أن الأمر ناسبك. كيف أقدر أساعدك؟",
            "Glad to hear it. How can I help you?"),
    "زين": ("سعيد أن الأمر ناسبك. كيف أقدر أساعدك؟",
            "Glad to hear it. How can I help you?"),
    "طيب": ("تمام. كيف أقدر أساعدك؟",
            "Okay. How can I help you?"),
    "باي": ("في أمان الله. سعيد بخدمتك.",
            "Goodbye. Glad to help."),
    "اشوفك بعدين": ("إلى اللقاء. سعيد بخدمتك.",
                    "See you later. Glad to help."),
    "في امان الله": ("في أمان الله. سعيد بخدمتك.",
                     "Goodbye. Glad to help."),
    "وداعا": ("إلى اللقاء. سعيد بخدمتك.",
              "Goodbye. Glad to help."),
    "good afternoon": ("Good afternoon. How can I help you?",
                       "Good afternoon. How can I help you?"),
    "greetings": ("Hello and welcome. How can I help you?",
                  "Hello and welcome. How can I help you?"),
    "hiya": ("Hello and welcome. How can I help you?",
             "Hello and welcome. How can I help you?"),
    "howdy": ("Hello and welcome. How can I help you?",
              "Hello and welcome. How can I help you?"),
    "yo": ("Hello and welcome. How can I help you?",
           "Hello and welcome. How can I help you?"),
    # normalize() turns «what's» into «what s».
    "what s up": ("I am well, thank you. How can I help you?",
                  "I am well, thank you. How can I help you?"),
    "how s it going": ("I am well, thank you. How can I help you?",
                       "I am well, thank you. How can I help you?"),
    "how is it going": ("I am well, thank you. How can I help you?",
                        "I am well, thank you. How can I help you?"),
    "good to see you": ("Good to see you too. How can I help you?",
                        "Good to see you too. How can I help you?"),
    "welcome back": ("Welcome back. How can I help you?",
                     "Welcome back. How can I help you?"),
    "thank you so much": ("You are welcome, glad to help.",
                          "You are welcome, glad to help."),
    "thanks a lot": ("You are welcome, glad to help.",
                     "You are welcome, glad to help."),
    "many thanks": ("You are welcome, glad to help.",
                    "You are welcome, glad to help."),
    "much appreciated": ("You are welcome, glad to help.",
                         "You are welcome, glad to help."),
    "great": ("Glad to hear it. How can I help you?",
              "Glad to hear it. How can I help you?"),
    "awesome": ("Glad to hear it. How can I help you?",
                "Glad to hear it. How can I help you?"),
    "perfect": ("Glad to hear it. How can I help you?",
                "Glad to hear it. How can I help you?"),
    "nice": ("Glad to hear it. How can I help you?",
             "Glad to hear it. How can I help you?"),
    "cool": ("Glad to hear it. How can I help you?",
             "Glad to hear it. How can I help you?"),
    "see you": ("See you soon. Glad to help.",
                "See you soon. Glad to help."),
    "see you later": ("See you later. Glad to help.",
                      "See you later. Glad to help."),
    "take care": ("Take care. Glad to help.",
                  "Take care. Glad to help."),
    "have a nice day": ("Have a nice day. Glad to help.",
                        "Have a nice day. Glad to help."),
    "salam": ("Wa alaikum assalam. How can I help you?",
              "Wa alaikum assalam. How can I help you?"),
    "salaam": ("Wa alaikum assalam. How can I help you?",
               "Wa alaikum assalam. How can I help you?"),
    "assalamualaikum": ("Wa alaikum assalam. How can I help you?",
                        "Wa alaikum assalam. How can I help you?"),
    "wa alaikum assalam": ("Welcome. How can I help you?",
                           "Welcome. How can I help you?"),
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
