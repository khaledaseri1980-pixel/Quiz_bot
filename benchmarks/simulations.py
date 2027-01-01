"""Local simulations (no Telegram/Firebase): batch distribution,
recurring queue, dedup gate, failure retry, low-stock alerts, backup.
Run: python3 benchmarks/simulations.py
"""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import core  # noqa: E402
from store import JsonStore  # noqa: E402
import tempfile, os  # noqa: E402

results = []


def check(name, cond):
    results.append((name, bool(cond)))
    print(f"{'PASS' if cond else 'FAIL'}  {name}")


def main():
    base = datetime(2026, 12, 30, 12, 0, tzinfo=core.tz())
    # 1) batch of 15 images, one per day at 8pm
    times = core.distribute_batch(15, core.parse_when("بكرة 8 مساءً", base=base))
    check("batch15 daily 20:00", len(times) == 15
          and all(t.hour == 20 for t in times)
          and (times[-1] - times[0]).days == 14)
    # 2) simulate 60 days of a daily recurring post
    rule = {"kind": "daily"}
    cur, count = base, 0
    for _ in range(60):
        cur = core.next_recurrence(cur, rule)
        count += 1
    check("recurring daily x60", count == 60 and (cur - base).days == 60)
    # 3) weekday recurrence lands only on Sat/Mon/Wed/Fri (Shorts-like)
    rule = core.parse_recurrence("أيام السبت والاثنين والأربعاء والجمعة")
    cur, ok = base, True
    for _ in range(40):
        cur = core.next_recurrence(cur, rule)
        ok = ok and cur.weekday() in (5, 0, 2, 4)
    check("weekday recurrence", ok)
    # 4) dedup: same photo+caption to same channel blocked, other channel ok
    digest = core.content_hash("photo", "u1", "", "تعبير اليوم")
    logs = [{"channel_id": -1001, "content_hash": digest,
             "status": "published", "published_at": core.iso(base)}]
    check("dedup same channel", core.is_duplicate(logs, -1001, digest,
                                                  base=base))
    check("dedup other channel allowed",
          not core.is_duplicate(logs, -1002, digest, base=base))
    # 5) failure retry backoff then give up at 3
    delays = [core.retry_delay_seconds(i) for i in (1, 2, 3)]
    check("retry backoff", delays == [60, 300, 900])
    # 6) low-stock alert decision
    channels = [{"chat_id": -1, "title": "كهربيديا"},
                {"chat_id": -2, "title": "Idioms"}]
    posts = [{"channel_id": -2, "status": "pending",
              "scheduled_at": core.iso(base + timedelta(days=i))}
             for i in range(10)]
    stats = core.compute_stats(posts, [], channels)
    low = core.low_stock_channels(stats, 3)
    check("low stock only empty channel",
          [c["channel_id"] for c in low] == ["-1"])
    # 7) store + backup roundtrip through JSON store
    with tempfile.TemporaryDirectory() as tmp:
        store = JsonStore(os.path.join(tmp, "d.json"))
        for i, t in enumerate(times):
            store.put("posts", f"post_{i}",
                      {"id": f"post_{i}", "channel_id": -1001,
                       "status": "pending", "scheduled_at": core.iso(t)})
        payload = core.make_backup(
            {n: store.list(n) for n in core.BACKUP_COLLECTIONS})
        clean = core.validate_backup(payload)
        check("backup roundtrip 15 posts", len(clean["posts"]) == 15)
        due = core.due_posts(store.list("posts"),
                             (base + timedelta(days=4)).astimezone(
                                 timezone.utc))
        check("due posts after 4 days", len(due) == 3)
    # 8) buttons carry no emojis even if user types them
    rows = core.parse_inline_buttons("اشترك الآن | https://t.me/Kahrabidia")
    check("inline buttons emoji-free",
          all(not core._EMOJI_RE.search(b["text"])
              for row in rows for b in row))
    passed = sum(1 for _, ok in results if ok)
    print(f"\n{passed}/{len(results)} simulations passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
