#!/usr/bin/env python3
"""Live check of how Gemini understands written commands.

Needs GEMINI_API_KEY and spends one request per non-refused case.
Nothing is executed: only the parsed action is compared."""
import json
import sys
import time
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ai_assistant  # noqa: E402
import core  # noqa: E402

TZ = "Asia/Riyadh"


def main() -> int:
    if not ai_assistant.api_key():
        print("GEMINI_API_KEY is not set")
        return 2
    cases = json.loads(Path(__file__).with_name(
        "gemini_cases.json").read_text(encoding="utf-8"))
    start = core.now_tz(TZ) + timedelta(days=1)
    posts = [{"id": f"p{i}", "caption": f"منشور {i}",
              "channel_title": "قناتي", "content": {"type": "text"},
              "scheduled_at": core.iso(start + timedelta(days=i))}
             for i in range(5)]
    passed = total = 0
    for case in cases:
        total += 1
        if case.get("refuse"):
            ok = ai_assistant.is_forbidden_request(case["text"])
            got = "refused" if ok else "not refused"
        else:
            try:
                got = ai_assistant.call_gemini(
                    case["text"], posts, TZ,
                    previous=case.get("previous"))
                ok = all(got.get(k) == v
                         for k, v in case["expect"].items())
            except ValueError as exc:
                got, ok = str(exc), False
            time.sleep(5)  # stay inside free-tier rate limits
        passed += ok
        print("PASS" if ok else "FAIL", case["text"], "" if ok else got)
    print(f"{passed}/{total} passed")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
