"""Keep a waiting request (and its charge receipt) across restarts.

The record is emptied before an update is handled and written again
after it. A crash in the middle therefore loses the waiting request
instead of running or charging it twice."""
from __future__ import annotations

import json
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
    r"token|secret|password|passwd|api_?key|private_?key|session|"
    r"cookie|bearer", re.I)


def _scrub(value):
    """Never persist secret-named values with the waiting request."""
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()
                if not _SECRET_KEY.search(str(k))}
    if isinstance(value, (list, tuple)):
        return [_scrub(v) for v in value]
    return value


def _write(store, uid: int, data: str) -> None:
    store.put(COLLECTION, str(uid), {
        "id": str(uid), "user_id": uid, "data": data,
        "saved_at": time.time()})


def begin(store, uid: int, user_data: dict) -> bool:
    """Restore once per process, then claim the record. False means a
    waiting request exists but storage refused the claim: do nothing."""
    seen = _seen.get(uid)
    if seen is None or seen[0] is not store:
        record = store.get(COLLECTION, str(uid)) or {}
        has = bool(record.get("data"))
        if has and not _is_pending(user_data):
            try:
                restored = json.loads(record["data"], object_hook=_decode)
            except Exception:
                restored = None  # corrupt record: drop it, never stick
            if isinstance(restored, dict):
                age = restored.pop("_plan_age", None)
                saved_at = record.get("saved_at", 0)
                if isinstance(age, (int, float)) \
                        and not isinstance(age, bool):
                    if isinstance(saved_at, (int, float)) \
                            and not isinstance(saved_at, bool):
                        age += max(0.0, time.time() - saved_at)
                    restored["ai_plan_at"] = time.monotonic() - age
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
    if not _is_pending(user_data):
        return
    data = _scrub({k: v for k, v in user_data.items()
                   if not str(k).startswith("_") and k != "ai_plan_at"})
    if user_data.get("ai_plan_at") is not None:
        data["_plan_age"] = time.monotonic() - user_data["ai_plan_at"]
    try:
        _write(store, uid, json.dumps(data, ensure_ascii=False,
                                      default=_encode))
    except Exception as exc:
        print(f"[pending] not saved: {type(exc).__name__}")
        return
    _seen[uid] = (store, True)
