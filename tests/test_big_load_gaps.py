"""Big-load gaps (Teams scale: 25 channels / 5,000 scheduled /
20,000 media items).

Covers: gzip backup + legacy restore, plan-compatible restore caps
with compressed/decompressed byte ceilings, single-pass secret
stripping, batched trash_posts with aggregated staff log, cached
put_many list rebuild, one-pass compare_channels_rows, and paged
general statistics (no silent [:3500] cut).
"""
import asyncio
import gzip
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bot
import core
import store as store_module

UID = 4242
OWNER = 999
NOW = datetime.now(timezone.utc)
FAKE_TOKEN = "123456789:" + "A" * 35


def setup_bot(tmp_path, monkeypatch):
    fresh = store_module.JsonStore(str(tmp_path / "data.json"))
    monkeypatch.setattr(bot, "store", fresh)
    return fresh


class CountingStore:
    """Delegating wrapper that counts write/read calls by method."""

    def __init__(self, inner):
        self.inner = inner
        self.calls = {}

    def __getattr__(self, name):
        target = getattr(self.inner, name)
        if not callable(target):
            return target

        def counted(*args, **kwargs):
            key = (name, args[0] if args else "")
            self.calls[key] = self.calls.get(key, 0) + 1
            return target(*args, **kwargs)

        return counted

    @property
    def versions(self):
        return self.inner.versions


# ------------------------------------------------------------ backup
def _teams_data():
    channels = [{"id": f"ch{i}", "chat_id": -1000 - i,
                 "title": f"قناة {i}", "added_by": UID}
                for i in range(25)]
    posts = [{"id": f"post{i}", "channel_doc": f"ch{i % 25}",
              "channel_id": -1000 - (i % 25), "created_by": UID,
              "status": "pending",
              "scheduled_at": core.iso(NOW + timedelta(days=1)),
              "caption": "درس كهرباء مهم عن المحركات والمفاتيح " * 3,
              "content": {"type": "photo",
                          "file_id": f"file_{i}",
                          "file_unique_id": f"uniq_{i}"}}
             for i in range(5000)]
    media = [{"id": f"media{i}", "added_by": UID,
              "caption": "وسائط تعليمية عن الدوائر الكهربائية " * 2,
              "content": {"type": "photo", "file_id": f"mfile_{i}",
                          "file_unique_id": f"muniq_{i}"},
              "created_at": core.iso(NOW)}
             for i in range(20000)]
    return {"channels": channels, "templates": [], "posts": posts,
            "media": media, "roles": [{"user_id": UID,
                                       "role": "owner"}]}


def test_backup_gzip_teams_scale_roundtrip(tmp_path, monkeypatch):
    fresh = setup_bot(tmp_path, monkeypatch)
    data = _teams_data()
    data["channels"][0]["bot_token"] = "SECRETVAL"
    data["channels"][0]["note"] = "password: hunter2"
    monkeypatch.setenv("GEMINI_API_KEY", "live-secret-value-123")
    data["channels"][1]["note"] = "المفتاح live-secret-value-123 هنا"
    for name, items in data.items():
        if items:
            fresh.put_many(name, items)

    raw = bot.backup_bytes()
    assert raw[:2] == b"\x1f\x8b"  # gzip, not indented JSON
    assert len(raw) < core.BACKUP_MAX_COMPRESSED_BYTES
    plain = gzip.decompress(raw)
    # Compression must actually shrink the compact JSON a lot.
    assert len(raw) < len(plain) // 3
    for secret in (b"SECRETVAL", b"hunter2",
                   b"live-secret-value-123"):
        assert secret not in plain

    clean = core.parse_backup_bytes(raw)
    assert len(clean["channels"]) == 25
    assert len(clean["posts"]) == 5000
    assert len(clean["media"]) == 20000
    assert clean["roles"] == []  # never exported/restored


def test_restore_accepts_legacy_plain_json():
    payload = core.make_backup(_teams_data())
    clean = core.parse_backup_bytes(
        json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    assert len(clean["media"]) == 20000
    assert clean["roles"] == []


def test_backup_collection_over_20k_no_longer_collapses():
    payload = {"app": "telegram-automation-bot", "data": {
        "media": [{"id": f"m{i}"} for i in range(25000)]}}
    assert len(core.validate_backup(payload)["media"]) == 25000
    # Export never collapses on size either, even past restore caps.
    big = {"media": [{"id": f"m{i}"} for i in range(
        core.BACKUP_COLLECTION_LIMITS["media"] + 1)]}
    assert len(core.make_backup(big)["data"]["media"]) == \
        core.BACKUP_COLLECTION_LIMITS["media"] + 1
    # But restore still has a hard per-collection ceiling.
    payload["data"]["media"] = big["media"]
    with pytest.raises(ValueError):
        core.validate_backup(payload)


def test_backup_byte_caps_and_corrupt_gzip(monkeypatch):
    with pytest.raises(ValueError):
        core.parse_backup_bytes(b"\x1f\x8b not really gzip")
    with pytest.raises(ValueError):
        core.parse_backup_bytes(gzip.compress(b"not json"))
    # Zip bomb: small compressed, expands past the decompressed cap.
    monkeypatch.setattr(core, "BACKUP_MAX_DECOMPRESSED_BYTES", 1000)
    with pytest.raises(ValueError):
        core.parse_backup_bytes(gzip.compress(b"0" * 5000))
    # Compressed cap is enforced before decompression.
    monkeypatch.setattr(core, "BACKUP_MAX_COMPRESSED_BYTES", 10)
    with pytest.raises(ValueError):
        core.parse_backup_bytes(gzip.compress(b"0" * 5000))


def test_backup_secret_stripping_single_pass_shapes():
    clean = core.validate_backup({
        "app": "telegram-automation-bot", "data": {"channels": [{
            "id": "c1", "title": "قناة", "apiKey": "S1",
            "nested": {"privateKey": "S2", "keep": "yes"},
            "note": f"توكن {FAKE_TOKEN}",
            "labelled": "token: abc123 بقية النص",
            "bearer": "Bearer abcdefgh12345678",
            "history": [f"سر {FAKE_TOKEN}", "عادي"],
        }]}})
    channel = clean["channels"][0]
    text = json.dumps(clean, ensure_ascii=False)
    for secret in ("S1", "S2", FAKE_TOKEN, "abc123",
                   "abcdefgh12345678"):
        assert secret not in text
    assert channel["nested"] == {"keep": "yes"}
    assert channel["labelled"] == "token: *** بقية النص"
    assert channel["history"] == ["***", "عادي"]


def test_restore_backup_handler_gzip_and_legacy(tmp_path, monkeypatch):
    fresh = setup_bot(tmp_path, monkeypatch)
    monkeypatch.setattr(bot, "OWNER_IDS", {OWNER})
    monkeypatch.setattr(bot, "main_menu_for", lambda uid: None)
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append(text)

    monkeypatch.setattr(bot, "render", fake_render)
    payload = core.make_backup({
        "channels": [{"id": "c1", "chat_id": -1, "title": "قناة"}],
        "posts": [{"id": "p1", "status": "pending"}],
        "roles": [{"user_id": 7, "role": "owner"}]})

    def restore(raw):
        async def download():
            return bytearray(raw)

        doc = SimpleNamespace(
            file_size=len(raw),
            get_file=lambda: _async_value(
                SimpleNamespace(download_as_bytearray=download)))
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=OWNER),
            message=SimpleNamespace(document=doc))
        context = SimpleNamespace(user_data={"state": "restore"})
        asyncio.run(bot.restore_backup(update, context))

    restore(core.encode_backup(payload))          # new gzip format
    assert fresh.get("channels", "c1")["title"] == "قناة"
    assert fresh.get("roles", "7") is None
    restore(json.dumps(payload).encode("utf-8"))  # legacy plain JSON
    assert fresh.get("posts", "p1")["status"] == "pending"
    assert seen[-1].startswith("استعدت النسخة")


async def _async_value(value):
    return value


# ------------------------------------------------------------- trash
def test_trash_posts_batched_writes_and_aggregated_log(
        tmp_path, monkeypatch):
    fresh = setup_bot(tmp_path, monkeypatch)
    for i in range(3):
        fresh.put("channels", f"ch{i}", {
            "id": f"ch{i}", "chat_id": -1000 - i,
            "title": f"قناة {i}", "added_by": UID})
    posts = [{"id": f"post{i}", "channel_doc": f"ch{i % 3}",
              "channel_title": f"قناة {i % 3}", "created_by": UID,
              "status": "pending"} for i in range(300)]
    posts.append({"id": "orphan", "channel_doc": "missing",
                  "channel_title": "محذوفة", "created_by": UID,
                  "status": "pending"})
    fresh.put_many("posts", posts)

    counting = CountingStore(fresh)
    monkeypatch.setattr(bot, "store", counting)
    # Duplicate id in the selection counts like before, moves once.
    assert bot.trash_posts(posts + [posts[0]], UID) == len(posts) + 1

    assert counting.calls.get(("put", "trash"), 0) == 0
    assert counting.calls.get(("delete", "posts"), 0) == 0
    assert counting.calls[("put_many", "trash")] == 1
    assert counting.calls[("delete_many", "posts")] == 1
    assert counting.calls[("put_many", "staff_log")] == 1
    # Channel lookup once per distinct channel, not per post.
    assert counting.calls[("get", "channels")] == 4

    assert fresh.list("posts") == []
    trash = fresh.list("trash")
    assert len(trash) == len(posts)
    assert all(t["trashed_by"] == UID and t["purge_at"]
               for t in trash)
    logs = fresh.list("staff_log")
    assert len(logs) == 3  # one aggregated entry per channel
    assert all(log["action"] == "حذف مجدول" for log in logs)
    assert {log["detail"] for log in logs} == {
        f"حذف 100 منشور مجدول من قناة {i}" for i in range(3)}


def test_trash_single_post_keeps_old_log_wording(tmp_path, monkeypatch):
    fresh = setup_bot(tmp_path, monkeypatch)
    fresh.put("channels", "ch0", {"id": "ch0", "chat_id": -1,
                                  "title": "قناة", "added_by": UID})
    post = {"id": "p1", "channel_doc": "ch0",
            "channel_title": "قناة", "created_by": UID}
    fresh.put("posts", "p1", post)
    assert bot.trash_posts([post], UID) == 1
    assert bot.trash_posts([], UID) == 0
    logs = fresh.list("staff_log")
    assert len(logs) == 1
    assert logs[0]["detail"] == "حذف منشور مجدول من قناة"
    assert fresh.get("trash", "p1")["id"] == "p1"
    assert fresh.get("posts", "p1") is None


def test_cached_put_many_batch_cache_correctness(tmp_path):
    inner = store_module.JsonStore(str(tmp_path / "data.json"))
    cached = store_module.CachedStore(inner)
    cached.put_many("media", [{"id": f"m{i}", "v": 0}
                              for i in range(2000)])
    assert len(cached.list("media")) == 2000  # populate list cache
    cached.put_many("media", [{"id": "m0", "v": 1},
                              {"id": "m2000", "v": 2},
                              {"id": "m0", "v": 3}])
    listed = cached.list("media")
    assert len(listed) == 2001
    assert cached.get("media", "m0")["v"] == 3
    # Repeated id keeps its last position, as sequential puts did.
    assert [d["id"] for d in listed[-2:]] == ["m2000", "m0"]
    assert {d["id"]: d["v"] for d in listed} == \
        {d["id"]: d["v"] for d in inner.list("media")}


# ----------------------------------------------------------- compare
def test_compare_channels_rows_one_pass(tmp_path, monkeypatch):
    fresh = setup_bot(tmp_path, monkeypatch)
    channels = [{"id": f"ch{i}", "chat_id": -1000 - i,
                 "title": f"قناة {i}", "added_by": UID,
                 "stats_history": [{"subscribers": 100 + i}]}
                for i in range(25)]
    fresh.put_many("channels", channels)
    posts = []
    for i in range(25):
        for j in range(200):
            status = ("published" if j < 100 else
                      "pending" if j < 180 else "failed")
            posts.append({
                "id": f"p{i}_{j}", "channel_doc": f"ch{i}",
                "channel_id": -1000 - i, "created_by": UID,
                "status": status,
                "published_at": core.iso(
                    NOW - timedelta(days=1 if j < 50 else 20)),
                "scheduled_at": core.iso(NOW)})
    # Another user's post and a doc/chat mismatch (counts for both,
    # as the old OR matching did).
    posts.append({"id": "other", "channel_doc": "ch0",
                  "channel_id": -1000, "created_by": 777,
                  "status": "pending"})
    posts.append({"id": "mismatch", "channel_doc": "ch0",
                  "channel_id": -1001, "created_by": UID,
                  "status": "pending"})
    fresh.put_many("posts", posts)
    fresh.put_many("reactions", [
        {"id": f"r{i}", "chat_id": -1000 - i, "total": i}
        for i in range(25)] + [
        {"id": "rx", "chat_id": -1000, "total": 5}])

    counting = CountingStore(fresh)
    monkeypatch.setattr(bot, "store", counting)
    rows = bot.compare_channels_rows(UID)

    assert counting.calls[("list", "posts")] == 1
    assert counting.calls[("list", "reactions")] == 1
    assert len(rows) == 25
    by_title = {r["title"]: r for r in rows}
    assert by_title["قناة 0"] == {
        "title": "قناة 0", "subscribers": 100, "published_7": 50,
        "published_30": 100, "published_total": 100,
        "pending": 81, "failed": 20, "reactions": 5}
    assert by_title["قناة 1"]["pending"] == 81  # mismatch counted
    assert by_title["قناة 2"]["pending"] == 80
    assert by_title["قناة 24"]["reactions"] == 24
    assert sum(r["published_total"] for r in rows) == 2500


# ------------------------------------------------------------- stats
def _stats_channels(count=25):
    channels = [{"chat_id": -1000 - i,
                 "title": f"قناة رقم {i} " + "طويلة " * 3}
                for i in range(count)]
    return channels, core.compute_stats([], [], channels)


def test_stats_pagination_covers_all_channels():
    channels, stats = _stats_channels()
    seen, page = [], 1
    while True:
        result = bot.format_stats_page(stats, channels, {}, page=page)
        assert len(result["text"]) <= 3500
        assert f"صفحة {result['page']} من {result['pages']}" \
            in result["text"]
        seen += list(range(result["shown"][0],
                           result["shown"][1] + 1))
        if page >= result["pages"]:
            break
        page += 1
    assert seen == list(range(1, 26))  # nothing silently cut
    # Page clamps instead of erroring or going blank.
    assert bot.format_stats_page(stats, channels, {},
                                 page=99)["page"] == result["pages"]
    # First-page wrapper declares the slice in its footer.
    first = bot.format_stats(stats, channels, {})
    assert "صفحة 1 من" in first and "من 25" in first


def test_stats_single_page_unchanged_and_menu_nav():
    channels, stats = _stats_channels(2)
    result = bot.format_stats_page(stats, channels, {})
    assert result["pages"] == 1 and "صفحة" not in result["text"]
    menu = bot.stats_menu()
    assert [(b.text, b.callback_data)
            for row in menu.inline_keyboard for b in row] == [
        ("تحديث الإحصائيات", "stats"),
            ("أرقامي", "bd:numbers"), ("الرجوع", "home")]
    menu = bot.stats_menu(page=2, pages=4)
    callbacks = [b.callback_data
                 for row in menu.inline_keyboard for b in row]
    assert callbacks == ["stats", "bd:numbers", "stats_page:1",
                         "stats_page:current",
                         "stats_page:3", "home"]


def test_show_stats_second_page(tmp_path, monkeypatch):
    setup_bot(tmp_path, monkeypatch)
    channels, stats = _stats_channels()
    monkeypatch.setattr(bot, "channels_for", lambda uid: channels)
    monkeypatch.setattr(bot, "posts_for", lambda uid: [])
    monkeypatch.setattr(bot, "get_user_settings",
                        lambda uid: dict(bot.DEFAULT_USER_SETTINGS))
    monkeypatch.setattr(bot, "user_timezone", lambda uid: "Asia/Riyadh")

    async def no_subscribers(context, channels_list):
        return {}

    monkeypatch.setattr(bot, "subscriber_counts", no_subscribers)
    seen = []

    async def fake_render(update, context, text, reply_markup=None,
                          fresh=False):
        seen.append((text, reply_markup))

    monkeypatch.setattr(bot, "render", fake_render)
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=UID),
        callback_query=SimpleNamespace())
    context = SimpleNamespace(user_data={"stats_page": 2})
    asyncio.run(bot.show_stats(update, context))
    text, markup = seen[-1]
    assert "صفحة 2 من 2" in text
    assert "25. قناة رقم 24" in text
    callbacks = [b.callback_data
                 for row in markup.inline_keyboard for b in row]
    assert "stats_page:1" in callbacks
