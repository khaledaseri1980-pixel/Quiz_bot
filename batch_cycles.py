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
    if any(w in low for w in ("عشوائي", "عشوائيا", "خلط", "اخلط",
                              "random", "shuffle")):
        out["order"] = "random"
    elif any(w in low for w in ("بالترتيب", "in order", "ordered")):
        out["order"] = "ordered"
    if negated:
        out["cycles"] = 1
    elif any(w in low for w in ("مرة واحدة", "مره واحده", "once only",
                              "one time")):
        out["cycles"] = 1
    elif any(w in low for w in ("بلا نهاية", "بدون نهاية", "لانهائي",
                                "endless", "forever", "keep repeating")):
        out["cycles"] = 0
    else:
        m = re.search(r"(\d+)\s*(دورات|دورة|مرات|times|cycles)", low)
        words = {"دورتين": 2, "مرتين": 2, "twice": 2,
                 "ثلاث دورات": 3, "أربع دورات": 4, "خمس دورات": 5}
        for w, n in words.items():
            if w in low:
                out["cycles"] = n
                break
        else:
            if m:
                out["cycles"] = max(1, min(MAX_CYCLES, int(m.group(1))))
            elif any(w in low for w in ("كرر", "تكرار", "إذا خلصت",
                                        "اذا خلصت", "repeat", "again")):
                out["cycles"] = 0
    return out or None


def is_stop_request(text):
    low = (text or "").lower()
    if any(w in low for w in ("لا توقف", "لا أوقف", "لا اوقف",
                               "don't stop", "do not stop")):
        return False
    stop = any(w in low for w in ("أوقف", "اوقف", "وقف", "احذف",
                                  "إلغاء", "الغاء", "stop", "cancel",
                                  "delete"))
    cycle = any(w in low for w in ("دورة", "الدورة", "تكرار الدفعة",
                                   "تكرارها", "batch cycle",
                                   "repeating batch", "repeat cycle"))
    return stop and cycle


def valid_cycles(value):
    try:
        n = int(value)
    except (TypeError, ValueError):
        return 1
    if n == 0:
        return 0
    return max(1, min(MAX_CYCLES, n))
