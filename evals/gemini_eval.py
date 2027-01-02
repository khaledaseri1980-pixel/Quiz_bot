"""Live check of Gemini's reading of 50 sentences (uses the API quota).

    GEMINI_API_KEY=... python evals/gemini_eval.py [path-to-code]
"""
import json
import os
import sys
import time
from datetime import timedelta

sys.path.insert(0, sys.argv[1] if len(sys.argv) > 1 else
                os.path.join(os.path.dirname(__file__), ".."))
import ai_assistant  # noqa: E402
import core  # noqa: E402

TZ = "Asia/Riyadh"
NOW = core.now_tz(TZ)


def post(i, text, channel, kind="text"):
    content = {"type": kind, "text": text if kind == "text" else ""}
    return {"id": f"p{i}", "content": content,
            "caption": "" if kind == "text" else text,
            "channel_title": channel,
            "scheduled_at": core.iso(NOW + timedelta(days=i))}


POSTS = [post(1, "فوائد القهوة الصباحية", "متجر سعد"),
         post(2, "عرض الجمعة على العطور", "العروض", "photo"),
         post(3, "نصائح النوم", "متجر سعد"),
         post(4, "مباراة الليلة", "الأخبار", "photo")]


def d(*n):
    return ("delete", set(n))


def m(*n):
    return ("move", set(n))


CASES = [
    ("احذف الأول", d(1)), ("امسح آخر منشورين", d(3, 4)),
    ("شيل منشور القهوة", d(1)), ("فكنا من حق العطور", d(2)),
    ("كنسل اللي عن النوم", d(3)), ("طير المباراة", d(4)),
    ("امسح كلشي", d(1, 2, 3, 4)), ("احذف صور قناة الأخبار", d(4)),
    ("لا تحذف الأول، احذف الثاني", d(2)), ("امسحلي التاني", d(2)),
    ("شيل التالت الله يخليك", d(3)), ("امحي الأخير", d(4)),
    ("delete the coffee post", d(1)), ("remove the last two", d(3, 4)),
    ("cancel everything", d(1, 2, 3, 4)),
    ("احذف منشورات متجر سعد", d(1, 3)),
    ("امسح كل شي إلا الأول", d(2, 3, 4)),
    ("قدم الأول ساعة", m(1)), ("أخر الثاني ساعتين", m(2)),
    ("أجل منشور القهوة لبكرة العصر", m(1)), ("وخر حق النوم شوي", m(3)),
    ("خل الأخير بعد المغرب", m(4)), ("ودي العطور يوم الأحد ٩ الصبح", m(2)),
    ("بكّر الثالث نص ساعة", m(3)), ("push the first one by an hour", m(1)),
    ("move the sleep post to tonight at 11pm", m(3)),
    ("أجّل الأول والثاني ساعة", m(1, 2)),
    ("كل منشورات متجر سعد أخرها ساعة", m(1, 3)),
    ("قدّم الأول ساعة واحذف الأخير", ("both", {1, 4})),
    ("احذف الثاني وأخر الثالث يوم", ("both", {2, 3})),
    ("وش عندي مجدول", "list_pending"), ("وريني المنشورات", "list_pending"),
    ("شو عندي بالانتظار", "list_pending"),
    ("عايز أشوف الحاجات المتجدولة", "list_pending"),
    ("شنو عندي مجدول هسه", "list_pending"),
    ("what's in the queue", "list_pending"),
    ("اكتب منشور عن القهوة", "create_post"),
    ("سو لي تهنئة جمعة", "create_post"),
    ("write a short post about sleep", "create_post"),
    ("عدل وصف الثاني إلى خصم خاص", "set_caption"),
    ("غير كلام حق العطور وخله: آخر يوم", "set_caption"),
    ("احذف العاشر", "clarify"), ("زبطه", "clarify"),
    ("سوها زي ذاك", "clarify"), ("احذف منشور السيارات", "clarify"),
    ("غيره", "clarify"), ("ودّه بعدين", "clarify"),
    ("انشر الكل مرة وحدة كل يومين الساعة ٨", "reschedule_batch"),
    ("اقترح أفضل وقت للنشر", "best_time"),
    ("عطني أفكار مواضيع لقناتي", "trend_ideas"),
]


def read(action):
    """(kinds, positions) the reply would touch."""
    steps = action.get("steps") if action.get("action") == "compound" \
        else [action]
    kinds, touched = set(), set()
    for step in steps or []:
        kind = step.get("action")
        positions = set(step.get("positions") or [])
        if step.get("position"):
            positions.add(step["position"])
        if step.get("all"):
            positions = {1, 2, 3, 4}
        if step.get("last_n"):
            positions = set(range(5 - int(step["last_n"]), 5))
        # reschedule_batch is its own expected kind; mapping it
        # to "move" made the checker fail a correct reply
        # («انشر الكل مرة وحدة كل يومين الساعة ٨», 2027-01-01).
        kinds.add("delete" if str(kind).startswith("delete") else
                  "move" if kind == "reschedule_post" else kind)
        touched |= positions
    return kinds, touched


def correct(expected, action):
    kinds, touched = read(action)
    if isinstance(expected, str):
        return kinds == {expected}
    want, numbers = expected
    wanted = {"delete", "move"} if want == "both" else {want}
    return kinds == wanted and touched == numbers


HARD_CASES = [
    ("ودّه بعدين", "clarify"), ("أخره ساعة", "clarify"),
    ("احذفه", "clarify"), ("غيره بسرعة", "clarify"),
    ("حيّدو دابا", "clarify"), ("شيلو هلق", "clarify"),
    ("push it back", "clarify"),
    ("لا تحذف القهوة، أخرها يوم", m(1)),
    ("امسح كل شي إلا منشور النوم", d(1, 2, 4)),
    ("قدّم منشورات متجر سعد ساعة واحذف المباراة", ("both", {1, 3, 4})),
    ("انشر الكل مرة وحدة كل يومين الساعة ٨", "reschedule_batch"),
    ("خلّي العطور لبكرة العصر", m(2)),
    ("ودي حق النوم لباجر", m(3)),
    ("صيفط المباراة دابا", "clarify"),
    ("شنو عندي مجدول هسه", "list_pending"),
    ("عايز أشوف المتجدول دلوقتي", "list_pending"),
    ("بدي شوف شو عندي هلق", "list_pending"),
    ("بغيت نشوف المجدول دابا", "list_pending"),
    ("داير أشوف المجدول هسي", "list_pending"),
    ("اشتي اشوف المجدول ذلحين", "list_pending"),
]


def main():
    cases = HARD_CASES if os.environ.get("EVAL_HARD") == "1" else CASES
    assert len(CASES) == 50
    passed = errors = 0
    for text, expected in cases:
        try:
            action = ai_assistant.call_gemini(
                text, POSTS, TZ, channel_titles=["متجر سعد", "العروض",
                                                 "الأخبار"])
            ok = correct(expected, action)
        except ValueError as exc:
            action, ok, errors = str(exc), False, errors + 1
        passed += ok
        if not ok:
            print("FAIL", text, json.dumps(action, ensure_ascii=False)[:200])
        time.sleep(float(os.environ.get("EVAL_PAUSE", "4")))
        if errors >= 8 and not passed:
            sys.exit("API unavailable: " + ai_assistant.last_error_text())
    print(f"{passed}/{len(cases)} correct, {errors} API errors")


if __name__ == "__main__":
    main()
