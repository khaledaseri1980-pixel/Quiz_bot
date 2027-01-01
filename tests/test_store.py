import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from store import JsonStore, MediaStorage, configured_bucket, make_store  # noqa: E402


def test_storage_optional_no_bucket_by_default():
    assert configured_bucket({}) is None
    assert configured_bucket({"FIREBASE_STORAGE_BUCKET": ""}) is None
    assert configured_bucket({"FIREBASE_STORAGE_BUCKET": "  "}) is None
    assert configured_bucket(
        {"FIREBASE_STORAGE_BUCKET": " x.appspot.com "}) == "x.appspot.com"


def test_media_storage_disabled_is_noop():
    media = MediaStorage()
    assert not media.enabled
    assert media.upload("media/x.jpg", b"data") is None
    assert media.download("media/x.jpg") is None
    media.delete("media/x.jpg")  # must not raise


def test_make_store_without_firebase_or_bucket(monkeypatch, tmp_path):
    for key in ("FIREBASE_CREDENTIALS_JSON", "GOOGLE_APPLICATION_CREDENTIALS",
                "FIREBASE_STORAGE_BUCKET"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AUTOMATION_DATA_PATH", str(tmp_path / "data.json"))
    store, media = make_store()
    assert store.backend == "json-local"
    assert not media.enabled


def test_media_library_file_id_only_roundtrip(tmp_path):
    store = JsonStore(str(tmp_path / "data.json"))
    doc = {"id": "media_1",
           "content": {"type": "photo", "file_id": "AgACAgIAAxk",
                       "file_unique_id": "AQAD"},
           "caption": "درس", "storage_path": ""}
    store.put("media", doc["id"], doc)
    saved = store.get("media", "media_1")
    assert saved["content"]["file_id"] == "AgACAgIAAxk"
    assert saved["storage_path"] == ""


class CountingStore:
    backend = "counting"

    def __init__(self):
        self.data = {"users": {"1": {"id": "1", "settings": {"language": "ar"}}},
                     "posts": {"p1": {"id": "p1", "status": "pending"}}}
        self.gets = 0
        self.lists = 0
        self.put_many_calls = 0
        self.delete_many_calls = 0

    def get(self, collection, doc_id):
        self.gets += 1
        doc = self.data.get(collection, {}).get(str(doc_id))
        return dict(doc) if doc else None

    def list(self, collection):
        self.lists += 1
        return [dict(d) for d in self.data.get(collection, {}).values()]

    def put(self, collection, doc_id, doc):
        self.data.setdefault(collection, {})[str(doc_id)] = dict(doc)
        return doc

    def delete(self, collection, doc_id):
        return self.data.get(collection, {}).pop(str(doc_id), None) is not None

    def put_many(self, collection, docs):
        self.put_many_calls += 1
        for doc in docs:
            self.put(collection, doc["id"], doc)
        return len(docs)

    def delete_many(self, collection, doc_ids):
        self.delete_many_calls += 1
        for doc_id in doc_ids:
            self.delete(collection, doc_id)
        return len(doc_ids)


def test_cached_store_avoids_repeated_reads_and_expires():
    from store import CachedStore
    now = [1000.0]
    inner = CountingStore()
    cached = CachedStore(inner, ttls={"users": 30, "posts": 15},
                         clock=lambda: now[0])
    for _ in range(5):
        assert cached.get("users", "1")["id"] == "1"
    assert inner.gets == 1 and cached.hits == 4
    # A fresh list answers later doc reads without another query.
    assert len(cached.list("posts")) == 1
    assert cached.get("posts", "p1")["status"] == "pending"
    assert cached.get("posts", "missing") is None
    assert inner.lists == 1 and inner.gets == 1
    # Mutation of a returned doc must not poison the cache.
    doc = cached.get("users", "1")
    doc["settings"]["language"] = "en"
    assert cached.get("users", "1")["settings"]["language"] == "ar"
    # Write-through: reads see the new value with no extra query.
    cached.put("users", "1", {"id": "1", "settings": {"language": "en"}})
    assert cached.get("users", "1")["settings"]["language"] == "en"
    assert inner.gets == 1
    # After TTL the stale value is served instantly and refreshed in
    # the background (stale-while-revalidate), exactly one refresh.
    now[0] += 31
    assert cached.get("users", "1")["id"] == "1"
    import time as _time
    deadline = _time.time() + 2
    while _time.time() < deadline and inner.gets < 2:
        _time.sleep(0.01)
    assert inner.gets == 2


def test_cached_store_batch_and_async():
    import asyncio
    from store import CachedStore
    inner = CountingStore()
    cached = CachedStore(inner)
    docs = [{"id": f"p{i}", "status": "pending"} for i in range(10)]
    assert asyncio.run(cached.aput_many("posts", docs)) == 10
    assert inner.put_many_calls == 1
    assert len(asyncio.run(cached.alist("posts"))) >= 10
    assert inner.lists == 1
    asyncio.run(cached.alist("posts"))
    assert inner.lists == 1  # repeat served from cache
    assert asyncio.run(cached.adelete_many(
        "posts", [d["id"] for d in docs])) == 10
    assert inner.delete_many_calls == 1
    assert asyncio.run(cached.aget("posts", "p0")) is None
    asyncio.run(cached.awarm(("users", "posts")))
    assert cached.cache_stats()["misses"] >= 1
