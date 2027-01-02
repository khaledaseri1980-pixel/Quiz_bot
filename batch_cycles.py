"""Batch repeat cycles + random order (pure logic, no I/O).

A batch can run once (default), a fixed number of cycles, or
endlessly until stopped. Only the next cycle is ever materialised
as scheduled posts, so an endless cycle never fills the database
or bypasses the scheduled-post capacity.
"""
import random
import re

MAX_CYCLES = 100


def item_key(item):
    if not isinstance(item, dict):
        return str(item)
    return str(item.get("file_id") or item.get("text")
               or item.get("caption") or id(item))


def shuffled(items, rng=None, avoid_first_key=None):
    """New shuffled copy; first item differs from avoid_first_key
    when possible (no same item twice across a cycle boundary)."""
    out = list(items)
    (rng or random).shuffle(out)
    if avoid_first_key and len(out) > 1 \
            and item_key(out[0]) == avoid_first_key:
        for i in range(1, len(out)):
            if item_key(out[i]) != avoid_first_key:
                out[0], out[i] = out[i], out[0]
                break
    return out


def ordered_items(items, order, rng=None, avoid_first_key=None):
    if order == "random":
        return shuffled(items, rng, avoid_first_key)
    return list(items)


def parse_options(text):
    """Parse repeat/random wishes from a direct request.

    Returns dict with optional order/cycles keys, or None.
    cycles: 1 = once, 0 = endless, N = N total cycles.
    """
    low = (text or "").lower()
    out = {}
    negated = any(w in low for w in (
        "بدون تكرار", "بلا تكرار", "لا تكرر", "ما تكرر",
        "don't repeat", "do not repeat", "no repeat",
        "without repeating", "never repeat"))
    neg_random = any(w in low for w in (
        "مو عشوائي", "مش عشوائي", "ليس عشوائي", "لا عشوائي",
        "بدون عشوائي", "بلا عشوائي", "بدون خلط", "بلا خلط",
        "لا تخلط", "ما تخلط", "not random", "no random",
        "never random", "without random", "not shuffled",
        "no shuffle", "don't shuffle", "do not shuffle"))
    if neg_random:
        out["order"] = "ordered"
    elif any(w in low for w in ("عشوائي", "عشوائيا", "خلط", "اخلط",
                              "random", "shuffle")):
        out["order"] = "random"
    elif any(w in low for w in ("بالترتيب", "in order", "ordered")):
        out["order"] = "ordered"
    # An explicit count («كرر 3 مرة», «999 مرة», «repeat once»)
    # always wins over a bare «كرر/repeat» and is capped: it must
    # never fall through to endless (sim1000).
    def _negated_before(pos):
        # Negation immediately before this count only («مو مرتين»,
        # "not twice"); an earlier negated count must not poison a
        # later positive one («مو مرتين، ثلاث مرات»).
        window = low[max(0, pos - 16):pos]
        return bool(re.search(
            r"(?:^|[\s،,؛;])(?:مو|مش|لا|ليس|ليست|not|never|no)\s+$",
            window))
    m = next((mm for mm in re.finditer(
        r"(-?\d+(?:[.,٫]\d+)?)\s*(دورات|دورة|مرات|مرة|مره|times?|cycles?)",
        low) if not _negated_before(mm.start())), None)
    words = {"دورتين": 2, "مرتين": 2, "twice": 2}
    for stem, n in (("ثلاث", 3), ("أربع", 4), ("اربع", 4),
                    ("خمس", 5), ("ست", 6), ("سبع", 7),
                    ("ثمان", 8), ("تسع", 9), ("عشر", 10)):
        for unit in ("دورات", "دورة", "مرات", "مرة", "مره"):
            words[f"{stem} {unit}"] = n
            words[f"{stem}ة {unit}"] = n
    for stem, n in (("three", 3), ("four", 4), ("five", 5),
                    ("six", 6), ("seven", 7), ("eight", 8),
                    ("nine", 9), ("ten", 10)):
        for unit in ("times", "time", "cycles", "cycle"):
            words[f"{stem} {unit}"] = n
    # Earliest non-negated word count wins («ثلاث مرات مو مرتين»
    # is three, not two).
    _hits = []
    for w, n in words.items():
        start = 0
        while True:
            i = low.find(w, start)
            if i < 0:
                break
            if not _negated_before(i):
                _hits.append((i, -len(w), n))
            start = i + 1
    counted = min(_hits)[2] if _hits else None
    if m:
        raw = m.group(1).translate(
            str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
        if raw.startswith("-"):
            counted = 1  # «-3 times» never becomes three repeats
        else:
            whole, _, frac = raw.replace(",", ".").replace(
                "٫", ".").partition(".")
            whole = whole.lstrip("0") or "0"
            # Never int() an attacker-sized digit string.
            if len(whole) > 3:
                counted = MAX_CYCLES
            else:
                value = int(whole) + (0.5 if frac[:1] >= "5" else 0)
                counted = max(1, min(MAX_CYCLES, int(value + 0.5)))
    if negated:
        out["cycles"] = 1
    elif counted is not None:
        out["cycles"] = counted
    elif any(w in low for w in ("مرة واحدة", "مره واحده", "مرة وحدة",
                              "مره وحده", "دورة واحدة", "once only",
                              "one time", "one cycle")) \
            or re.search(r"\bonce\b(?!\s+(?:a|per|every)\b)", low) \
            or re.search(r"(?:كرر\w*|repeat)\s+(?:مرة|مره)\b"
                         r"(?!\s+كل\b)", low):
        out["cycles"] = 1
    elif any(w in low for w in ("بلا نهاية", "بدون نهاية", "لانهائي",
                                "endless", "forever", "keep repeating")):
        out["cycles"] = 0
    elif any(w in low for w in ("كرر", "تكرار", "إذا خلصت",
                                "اذا خلصت", "repeat", "again")) \
            and not re.search(r"\bonce\s+(?:a|per|every)\b", low):
        out["cycles"] = 0
    return out or None


def is_stop_request(text):
    low = (text or "").lower()
    if any(w in low for w in ("لا توقف", "لا أوقف", "لا اوقف",
                               "ما توقف", "ما توقفش", "مش توقف",
                               "لا تلغي", "ما تلغي", "لا تحذف تكرار",
                               "ما تحذف تكرار", "don't stop",
                               "do not stop", "never stop",
                               "not stop", "no stopping")):
        return False
    stop = any(w in low for w in ("أوقف", "اوقف", "وقف", "احذف",
                                  "إلغاء", "الغاء", "stop", "cancel",
                                  "delete"))
    cycle = any(w in low for w in ("دورة", "الدورة", "تكرار الدفعة",
                                   "تكرارها", "batch cycle",
                                   "repeating batch", "repeat cycle"))
    return stop and cycle


def valid_cycles(value):
    if isinstance(value, bool):
        return 1  # restored False must never mean endless (0)
    if isinstance(value, float):
        if value != value:
            return 1
        if value == float("inf"):
            return MAX_CYCLES
        if value == float("-inf"):
            return 1
    if isinstance(value, str) and len(value.strip().lstrip("+-")) > 3 \
            and value.strip().lstrip("+-").isdigit():
        return MAX_CYCLES if not value.strip().startswith("-") else 1
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        return 1
    if n == 0:
        return 0
    return max(1, min(MAX_CYCLES, n))
