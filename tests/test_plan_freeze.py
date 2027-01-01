from datetime import datetime, timedelta, timezone

import plan_freeze

NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)


def ch(cid, day):
    return {"id": cid, "created_at": f"2026-12-{day:02d}T00:00:00+00:00"}


def post(pid, day, channel="c1", creator=7):
    return {"id": pid, "status": "pending", "channel_doc": channel,
            "created_by": creator,
            "scheduled_at": f"2027-01-{day:02d}T20:00:00+00:00",
            "created_at": "2026-12-01T00:00:00+00:00"}


def test_active_channels_oldest_default_and_user_choice():
    channels = [ch("c3", 3), ch("c1", 1), ch("c2", 2)]
    assert plan_freeze.active_channel_ids(channels, 1) == ["c1"]
    assert plan_freeze.active_channel_ids(
        channels, 1, ["c3"]) == ["c3"]
    assert plan_freeze.active_channel_ids(
        channels, 2, ["c3"]) == ["c3", "c1"]
    assert plan_freeze.active_channel_ids(channels, None) == [
        "c1", "c2", "c3"]
    # A forged selection of someone else's channel is ignored.
    assert plan_freeze.active_channel_ids(
        channels, 1, ["other"]) == ["c1"]


def test_frozen_posts_nearest_within_capacity():
    posts = [post(f"p{i}", i + 1) for i in range(15)]
    frozen = plan_freeze.frozen_post_ids(posts, {7: 10}, set())
    assert frozen == {f"p{i}" for i in range(10, 15)}
    # Frozen channel freezes all its posts regardless of capacity.
    posts[0]["channel_doc"] = "c9"
    frozen = plan_freeze.frozen_post_ids(posts, {7: 10}, {"c9"})
    assert "p0" in frozen and len(frozen) == 5
    # Unlimited creator never freezes by capacity.
    assert plan_freeze.frozen_post_ids(posts, {7: None}, set()) == set()


def test_shifted_times_preserve_daily_spacing_no_burst():
    posts = [post("a", 1), post("b", 2), post("c", 3)]
    for p in posts:
        p["scheduled_at"] = p["scheduled_at"].replace(
            "2027-01", "2026-12")
    out = plan_freeze.shifted_times(posts, NOW)
    assert out["a"] > NOW
    assert out["b"] - out["a"] == timedelta(days=1)
    assert out["c"] - out["b"] == timedelta(days=1)
    same = [dict(post("x", 1)), dict(post("y", 1))]
    for p in same:
        p["scheduled_at"] = "2026-12-01T20:00:00+00:00"
    out = plan_freeze.shifted_times(same, NOW)
    assert out["y"] - out["x"] >= timedelta(minutes=5)


def test_expiry_notice_windows():
    assert plan_freeze.expiry_notice_kind(
        NOW + timedelta(days=3), NOW) == "pre3"
    assert plan_freeze.expiry_notice_kind(
        NOW + timedelta(days=2, hours=12), NOW) == "pre3"
    assert plan_freeze.expiry_notice_kind(
        NOW + timedelta(hours=5), NOW) == "expiry"
    assert plan_freeze.expiry_notice_kind(
        NOW - timedelta(hours=5), NOW) == "expiry"
    assert plan_freeze.expiry_notice_kind(
        NOW + timedelta(days=10), NOW) is None
    assert plan_freeze.expiry_notice_kind(None, NOW) is None


def test_free_protection_keeps_basics_only_and_stored_untouched():
    stored = {"id": "c1", "lock_links": True,
              "banned_words": ["spam"], "welcome_enabled": True,
              "ad_detection": True, "profile_watch": True,
              "new_account_watch": True, "lock_media": True,
              "auto_replies": [{"keyword": "x", "reply": "y"}],
              "penalty_mode": "ban", "rate_limit_per_minute": 5}
    eff = plan_freeze.effective_protection(stored, 0)
    assert eff["lock_links"] and eff["banned_words"]
    assert eff["welcome_enabled"]
    assert not eff["ad_detection"] and not eff["profile_watch"]
    assert not eff["new_account_watch"] and not eff["lock_media"]
    assert not eff["auto_replies"] and eff["penalty_mode"] == "warn"
    assert stored["ad_detection"] is True  # stored settings kept
    # Basic: ad detection back, profile watch still Professional+.
    eff = plan_freeze.effective_protection(stored, 1)
    assert eff["ad_detection"] and not eff["profile_watch"]
    eff = plan_freeze.effective_protection(stored, 2)
    assert eff["profile_watch"]
    # Second group on free: welcome/reports only.
    eff = plan_freeze.effective_protection(
        stored, 0, first_protected=False)
    assert not eff["lock_links"] and eff["welcome_enabled"]
