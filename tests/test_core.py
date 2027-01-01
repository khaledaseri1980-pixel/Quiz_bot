import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import core  # noqa: E402
from store import JsonStore  # noqa: E402

BASE = datetime(2026, 12, 30, 12, 0, tzinfo=core.tz())


def test_batch_15_daily():
    times = core.distribute_batch(15, core.parse_when("بكرة 8 مساءً", base=BASE))
    assert len(times) == 15
    assert times[0].day == 31 and times[0].hour == 20
    assert (times[-1] - times[0]).days == 14


def test_batch_interval():
    times = core.distribute_batch(3, BASE, interval_days=2)
    assert [(t - BASE).days for t in times] == [0, 2, 4]


def test_parse_when_variants():
    assert core.parse_when("الآن", base=BASE) == BASE
    assert core.parse_when("+2h", base=BASE) == BASE + timedelta(hours=2)
    assert core.parse_when("2027-01-05 20:00", base=BASE).hour == 20
    assert core.parse_when("٩:٤٠ صباحا", base=BASE).hour == 9
    bare = core.parse_when("09:00", base=BASE)  # past -> tomorrow
    assert bare.day == 31


def test_recurrence():
    assert core.parse_recurrence("يوميًا") == {"kind": "daily"}
    assert core.parse_recurrence("كل 3 أيام") == {"kind": "interval", "days": 3}
    assert core.parse_recurrence("بدون تكرار") is None
    rule = core.parse_recurrence("أيام السبت والاثنين")
    nxt = core.next_recurrence(BASE, rule)  # Wed 2026-12-30 -> Sat
    assert nxt.weekday() == 5


def test_template_and_buttons_no_emoji():
    assert core.render_template("{title} {n}/{total}",
                                {"title": "درس", "n": 2, "total": 15}) \
        == "درس 2/15"
    rows = core.parse_inline_buttons("🔥 اشترك | https://t.me/x ;; الموقع | https://example.com")
    assert rows[0][0]["text"] == "اشترك"
    assert all(not core._EMOJI_RE.search(b["text"])
               for row in rows for b in row)


def test_no_emoji_on_any_button_in_bot_source():
    src = (Path(__file__).resolve().parents[1] / "bot.py").read_text(
        encoding="utf-8")
    # every InlineKeyboardButton label region must be emoji-free; the
    # whole UI was stripped, so assert no emoji anywhere in bot.py
    assert not core._EMOJI_RE.search(src)


def test_dedup():
    digest = core.content_hash("photo", "uniq1", "", "وصف")
    logs = [{"channel_id": -1001, "content_hash": digest,
             "status": "published",
             "published_at": core.iso(datetime.now(timezone.utc))}]
    assert core.is_duplicate(logs, -1001, digest)
    assert not core.is_duplicate(logs, -1002, digest)
    assert not core.is_duplicate([], -1001, digest)


def test_roles():
    assert core.role_can("owner", "restore")
    assert core.role_can("editor", "schedule")
    assert not core.role_can("editor", "manage_channels")
    assert not core.role_can("viewer", "schedule")
    assert not core.role_can(None, "view")


def test_stats_low_stock_due():
    channels = [{"chat_id": -1, "title": "أ"}, {"chat_id": -2, "title": "ب"}]
    posts = [{"channel_id": -1, "status": "pending",
              "scheduled_at": core.iso(BASE - timedelta(hours=1))},
             {"channel_id": -1, "status": "published",
              "scheduled_at": core.iso(BASE)}]
    stats = core.compute_stats(posts, [], channels)
    assert stats["totals"] == {"pending": 1, "published": 1, "failed": 0}
    low = core.low_stock_channels(stats, threshold=3)
    assert {c["channel_id"] for c in low} == {"-1", "-2"}
    assert len(core.due_posts(posts, BASE.astimezone(timezone.utc))) == 1


def test_backup_roundtrip_strips_secrets():
    payload = core.make_backup({
        "channels": [{"id": "ch_1", "chat_id": -1, "token": "secret"}],
        "templates": [], "posts": [], "media": [], "roles": []})
    clean = core.validate_backup(payload)
    assert "token" not in clean["channels"][0]
    try:
        core.validate_backup({"app": "other"})
        raise AssertionError("should reject")
    except ValueError:
        pass


def test_channel_ref_and_retry():
    assert core.validate_channel_ref("Kahrabidia") == "@Kahrabidia"
    assert core.validate_channel_ref("-1001234567890") == "-1001234567890"
    assert [core.retry_delay_seconds(i) for i in (1, 2, 3)] == [60, 300, 900]


def test_json_store(tmp_path):
    store = JsonStore(str(tmp_path / "data.json"))
    store.put("channels", "ch_1", {"id": "ch_1", "chat_id": -1})
    assert store.get("channels", "ch_1")["chat_id"] == -1
    assert len(store.list("channels")) == 1
    assert store.delete("channels", "ch_1")
    assert store.list("channels") == []


def test_preset_buttons_and_preview():
    rows = core.preset_button("watch", "https://youtube.com/watch?v=x")
    assert rows == [[{"text": "شاهد المقطع",
                      "url": "https://youtube.com/watch?v=x"}]]
    text = core.buttons_preview_text(rows)
    assert "شاهد المقطع" in text and "youtube.com" in text
    assert core.buttons_preview_text([]) == "بدون أزرار تحت المنشور."
    for bad in ("", "youtube.com", "ftp://x"):
        try:
            core.preset_button("website", bad)
            raise AssertionError("bad link accepted")
        except ValueError:
            pass
    # every preset label is emoji-free
    for _key, label in core.PRESET_BUTTONS:
        assert core.strip_emojis(label) == label


def test_button_errors_explain_with_example():
    try:
        core.parse_inline_buttons("اشترك بدون رابط")
        raise AssertionError("accepted")
    except ValueError as exc:
        assert "اشترك | https://t.me/YourChannel" in str(exc)


def test_parse_when_rejects_explicit_past_and_far():
    # Simulation 2027-01-01 15:58: a typed past time must not
    # silently publish now, and year 9999 is not a schedule.
    for bad in ("اليوم 8 صباحا", "2020-01-01 20:00",
                "9999-12-31 20:00"):
        try:
            core.parse_when(bad, base=BASE)
            raise AssertionError(f"accepted {bad}")
        except ValueError:
            pass
    assert core.parse_when("الآن", base=BASE) == BASE
    assert core.parse_when("بكرة 8 مساءً", base=BASE).day == 31


def test_recurrence_negation_and_bounds():
    assert core.parse_recurrence("لا تكرر يوميا") is None
    assert core.parse_recurrence("بدون تكرار يوميًا") is None
    assert core.parse_recurrence("مو يوميا، مرة وحدة بس") is None
    assert core.parse_recurrence("مو يوميا، أسبوعيا") == \
        {"kind": "weekly"}
    for bad in ("كل 0 يوم", "كل 9999 يوم", "السبت 25:99"):
        try:
            core.parse_recurrence(bad)
            raise AssertionError(f"accepted {bad}")
        except ValueError:
            pass


def test_next_recurrence_malformed_rule_never_crashes():
    assert core.next_recurrence(
        BASE, {"kind": "times", "weekdays": [5],
               "times": ["25:99"]}) is None
    assert core.next_recurrence(
        BASE, {"kind": "weekdays", "weekdays": ["x"]}) is None
    nxt = core.next_recurrence(BASE, {"kind": "interval",
                                      "days": "x"})
    assert (nxt - BASE).days == 1
    nxt = core.next_recurrence(BASE, {"kind": "interval",
                                      "days": 10 ** 9})
    assert (nxt - BASE).days == 365
    assert core.next_recurrence(None, {"kind": "daily"}) is None


def test_button_url_and_label_validation():
    for bad in ("اشترك | https://exa mple.com/a b",
                "اشترك | https://",
                "x" * 101 + " | https://example.com"):
        try:
            core.parse_inline_buttons(bad)
            raise AssertionError(f"accepted {bad[:30]}")
        except ValueError:
            pass
    try:
        core.preset_button("website", "https://")
        raise AssertionError("accepted empty host")
    except ValueError:
        pass
    rows = core.parse_inline_buttons(
        "اشترك | tg://resolve?domain=Kahrabidia")
    assert rows[0][0]["url"].startswith("tg://")
