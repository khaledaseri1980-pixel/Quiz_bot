"""Keep a waiting request (and its charge receipt) across restarts.

The record is emptied before an update is handled and written again
after it. A crash in the middle therefore loses the waiting request
instead of running or charging it twice."""
from __future__ import annotations

import json
import math
import re
import time
from datetime import datetime

COLLECTION = "ai_pending"
PENDING_KEYS = (
    "ai_plan", "ai_photo_plan", "ai_photo_content", "ai_media_pending",
    "ai_cap_items", "ai_charge_receipt", "smart_bulk_cancel", "smart_undo",
    "smart_voice", "smart_clarify", "smart_suggestions", "bulk_delete_ok", "ai_turn",
    "ai_misread", "ai_learn_offer")
_seen: dict = {}  # uid -> (store, has a saved record)

# A plan's charge rides beside it in these keys.  They are only
# meaningful while that exact plan waits for confirmation: an
# orphaned cost (plan cancelled/expired/replaced through a side
# path that armed a new plan without touching the cost) used to
# be charged against the NEXT confirmation, even when that plan
# was already paid for or free.
PLAN_COST_KEYS = ("ai_plan_cost", "ai_plan_feature", "ai_last_cost")
_MAX_PLAN_COST = 10_000


def _safe_cost(value) -> int:
    if isinstance(value, bool):
        return 0
    try:
        cost = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, min(_MAX_PLAN_COST, cost))


def clear_plan_cost(user_data: dict) -> None:
    """Drop any waiting-plan charge keys, plan itself untouched."""
    for key in PLAN_COST_KEYS:
        user_data.pop(key, None)


def sanitize_plan_cost(user_data: dict) -> bool:
    """Make the cost keys safe to confirm against.  True if the
    stored cost was dropped or rewritten.

    No waiting plan -> no charge may ride along.  A waiting plan
    keeps its cost, but only as a bounded non-negative integer
    with a plain feature name: a restored negative or giant cost
    must never mint balance or drain it at confirmation."""
    if not isinstance(user_data, dict):
        return False
    if not user_data.get("ai_plan"):
        had = any(k in user_data for k in PLAN_COST_KEYS)
        clear_plan_cost(user_data)
        return had
    changed = False
    if "ai_plan_cost" in user_data:
        cost = _safe_cost(user_data.get("ai_plan_cost"))
        if cost != user_data.get("ai_plan_cost"):
            user_data["ai_plan_cost"] = cost
            changed = True
    feature = user_data.get("ai_plan_feature")
    if feature is not None and not (
            isinstance(feature, str)
            and re.fullmatch(r"[a-z0-9_]{1,64}", feature)):
        user_data.pop("ai_plan_feature", None)
        changed = True
    if "ai_last_cost" in user_data:
        last = _safe_cost(user_data.get("ai_last_cost"))
        if last != user_data.get("ai_last_cost"):
            user_data["ai_last_cost"] = last
            changed = True
    return changed


def arm_plan(user_data: dict, plan, cost: int = 0,
             feature: str | None = None) -> dict:
    """Arm a waiting plan together with ITS cost, atomically.

    Every path that stores a plan for confirmation -- the main
    preview and the side paths (link summary already charged,
    free local review, overflow resume already charged, channel
    picking) -- must go through here or clear the cost keys, so
    a previous plan's cost can never be charged on this plan's
    confirmation.  cost=0 means already charged or free."""
    user_data["ai_plan"] = plan
    user_data["ai_plan_at"] = time.monotonic()
    user_data["ai_plan_cost"] = _safe_cost(cost)
    if feature and re.fullmatch(r"[a-z0-9_]{1,64}", str(feature)):
        user_data["ai_plan_feature"] = str(feature)
    else:
        user_data.pop("ai_plan_feature", None)
    user_data["ai_last_cost"] = _safe_cost(cost)
    return user_data


def orphan_receipt(user_data: dict):
    """Pop a charge receipt that no longer belongs to a waiting
    plan, returning it for the caller to refund.

    A receipt legitimately waits only beside its plan or on the
    when-screen (state ai_when).  Left orphaned it would either
    be overwritten by the next charge (refund lost) or refunded
    against an unrelated free plan's failure.  This module never
    refunds by itself: money movement stays with the caller."""
    if not isinstance(user_data, dict):
        return None
    if user_data.get("ai_plan") \
            or user_data.get("state") == "ai_when":
        return None
    return user_data.pop("ai_charge_receipt", None)


def _is_pending(data: dict) -> bool:
    return any(data.get(k) for k in PENDING_KEYS) \
        or str(data.get("state") or "").startswith("ai_")


def _encode(value):
    if isinstance(value, datetime):
        return {"__datetime__": value.isoformat()}
    raise TypeError(type(value).__name__)


def _decode(obj):
    if set(obj) == {"__datetime__"}:
        try:
            return datetime.fromisoformat(str(obj["__datetime__"]))
        except ValueError:
            return obj["__datetime__"]
    return obj


_SECRET_KEY = re.compile(
    r"token|secret|password|passwd|api[-_ ]?key|private[-_ ]?key|"
    r"session|cookie|bearer|otp|verification|pincode|cvv|iban|"
    r"card[-_ ]?(?:number|no|num)|(?<![a-z])pin(?![a-z])", re.I)


_DROP = object()


def _scrub(value):
    """Never persist secret-named values with the waiting request, and
    never let one unserializable value lose the whole record (plan and
    charge receipt included): sets become lists, unknown objects and
    non-finite numbers are dropped/nulled in place."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if _SECRET_KEY.search(str(k)):
                continue
            cleaned = _scrub(v)
            if cleaned is not _DROP:
                out[k] = cleaned
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        return [c for c in (_scrub(v) for v in value) if c is not _DROP]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, (str, int, bool, float, datetime)):
        return value
    return _DROP


def _write(store, uid: int, data: str) -> None:
    store.put(COLLECTION, str(uid), {
        "id": str(uid), "user_id": uid, "data": data,
        "saved_at": time.time()})


def begin(store, uid: int, user_data: dict) -> bool:
    """Restore once per process, then claim the record. False means a
    waiting request exists but storage refused the claim: do nothing."""
    sanitize_plan_cost(user_data)
    seen = _seen.get(uid)
    if seen is None or seen[0] is not store:
        try:
            record = store.get(COLLECTION, str(uid)) or {}
        except Exception as exc:
            print(f"[pending] restore failed: {type(exc).__name__}")
            return False  # storage refused: run nothing, like a failed claim
        has = bool(record.get("data"))
        if has and not _is_pending(user_data):
            try:
                restored = json.loads(record["data"], object_hook=_decode)
            except Exception:
                restored = None  # corrupt record: drop it, never stick
            if isinstance(restored, dict):
                age = restored.pop("_plan_age", None)
                # A saved monotonic stamp is meaningless after a restart
                # and a corrupt one must not crash or immortalise a plan.
                restored.pop("ai_plan_at", None)
                saved_at = record.get("saved_at", 0)
                if isinstance(age, (int, float)) \
                        and not isinstance(age, bool) \
                        and math.isfinite(age) and age >= 0:
                    if isinstance(saved_at, (int, float)) \
                            and not isinstance(saved_at, bool) \
                            and math.isfinite(saved_at):
                        age += max(0.0, time.time() - saved_at)
                    age = min(age, 30 * 86400.0)
                    restored["ai_plan_at"] = time.monotonic() - age
                    if age > 600:
                        # Expired while stored: its cost must not
                        # ride onto the next plan's confirmation.
                        clear_plan_cost(restored)
                elif restored.get("ai_plan"):
                    # Unknown age: the confirmation window cannot be
                    # proven, so the plan restores already expired
                    # instead of never expiring.
                    restored["ai_plan_at"] = time.monotonic() - 601
                    clear_plan_cost(restored)
                # Orphaned/invalid cost keys never restore.
                sanitize_plan_cost(restored)
                user_data.update(restored)
        _seen[uid] = seen = (store, has)
    if seen[1]:
        try:
            _write(store, uid, "")
        except Exception as exc:
            print(f"[pending] claim failed: {type(exc).__name__}")
            # Memory may be ahead of storage; run nothing.
            return False
        _seen[uid] = (store, False)
    return True


def end(store, uid: int, user_data: dict) -> None:
    # Even when nothing is persisted, an orphaned cost is dropped
    # from live memory so it cannot charge a later confirmation.
    sanitize_plan_cost(user_data)
    if not _is_pending(user_data):
        return
    data = _scrub({k: v for k, v in user_data.items()
                   if not str(k).startswith("_") and k != "ai_plan_at"})
    plan_at = user_data.get("ai_plan_at")
    if isinstance(plan_at, (int, float)) and not isinstance(plan_at, bool) \
            and math.isfinite(plan_at):
        data["_plan_age"] = max(0.0, time.monotonic() - plan_at)
    try:
        _write(store, uid, json.dumps(data, ensure_ascii=False,
                                      default=_encode))
    except Exception as exc:
        print(f"[pending] not saved: {type(exc).__name__}")
        return
    _seen[uid] = (store, True)
