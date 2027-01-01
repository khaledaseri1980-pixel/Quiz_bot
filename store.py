"""Storage layer: Firebase Firestore, optional Storage, local fallback.

- Firestore is used when a service account is configured
  (FIREBASE_CREDENTIALS_JSON inline, or GOOGLE_APPLICATION_CREDENTIALS path).
- Otherwise a JSON file store is used for local development only; on
  Render's free tier that file is wiped on redeploy, so production must
  configure Firebase (see README).
- Firebase Storage is OPTIONAL and off by default: it now requires the
  Blaze billing plan, so the media library defaults to storing only the
  Telegram file_id (plus caption/metadata) in Firestore, which is enough
  for this bot to re-post the media. No bucket is required. Setting
  FIREBASE_STORAGE_BUCKET opts in to also copying files to Storage.
"""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from copy import deepcopy

def safe_doc_id(doc_id) -> str:
    """Reject path separators instead of rewriting (no collisions)."""
    value = str(doc_id)
    if not value or "/" in value or value in (".", "..") \
            or len(value.encode("utf-8")) > 1500:
        raise ValueError(f"unsafe document id: {value[:80]!r}")
    return value


def safe_collection(collection) -> str:
    value = str(collection)
    if value not in COLLECTIONS:
        raise ValueError(f"unknown collection: {value[:80]!r}")
    return value


COLLECTIONS = ("channels", "templates", "posts", "media", "roles", "logs",
               "settings", "subscriptions", "payments", "users",
               "discount_codes", "ai_usage", "addons", "trash",
               "reactions", "comments", "reminders",
               "conditional_posts", "milestones", "contests",
               "channel_join_requests", "blacklist", "staff_log",
               "support_tickets", "bot_updates", "staff_tasks",
               "batch_cycles", "ai_pending", "ai_misses",
               "protection_backups", "protection_strikes",
               "weekly_checks", "owner_log", "limit_queue", "invite_claims",
               "ad_deals", "ad_balances", "ad_exchanges", "giveaways",
               "setup_requests", "gift_codes", "loyalty",
               "shared_drafts", "protection_log",
               "protection_members", "deleted_hashes",
               "image_decisions", "impersonation_alerts",
               "smart_alert_marks", "group_cmd_pending",
               "group_warnings", "pending_welcomes")


class JsonStore:
    """Local/dev store with the same interface as FirestoreStore."""

    backend = "json-local"

    def __init__(self, path: str = "data.json"):
        self.path = path
        self._lock = threading.Lock()
        self.versions = {name: 0 for name in COLLECTIONS}
        self._data = {name: {} for name in COLLECTIONS}
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    loaded = json.load(fh)
                for name in COLLECTIONS:
                    self._data[name] = loaded.get(name, {})
            except (ValueError, OSError):
                pass

    def _save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self._data, fh, ensure_ascii=False)
        os.replace(tmp, self.path)

    def put(self, collection: str, doc_id: str, doc: dict) -> dict:
        collection, doc_id = safe_collection(collection), safe_doc_id(doc_id)
        with self._lock:
            self._data.setdefault(collection, {})[doc_id] = deepcopy(doc)
            self.versions[collection] = self.versions.get(collection, 0) + 1
            self._save()
        return doc

    def get(self, collection: str, doc_id: str) -> dict | None:
        try:
            collection, doc_id = safe_collection(collection), safe_doc_id(doc_id)
        except ValueError:
            return None
        doc = self._data.get(collection, {}).get(doc_id)
        return deepcopy(doc) if doc else None

    def delete(self, collection: str, doc_id: str) -> bool:
        try:
            collection, doc_id = safe_collection(collection), safe_doc_id(doc_id)
        except ValueError:
            return False
        with self._lock:
            existed = self._data.get(collection, {}).pop(doc_id, None) is not None
            self.versions[collection] = self.versions.get(collection, 0) + 1
            self._save()
        return existed

    def list(self, collection: str) -> list[dict]:
        collection = safe_collection(collection)
        return [deepcopy(d) for d in self._data.get(collection, {}).values()]

    def transact_docs(self, keys, fn):
        """Atomic read-modify-write over [(collection, doc_id)].

        fn({key: doc_or_None}) -> (updates, result); updates maps
        key -> doc to write or None to delete. Nothing written if
        fn raises.
        """
        keys = [(safe_collection(c), safe_doc_id(i)) for c, i in keys]
        with self._lock:
            current = {k: deepcopy(self._data.get(k[0], {}).get(k[1]))
                       for k in keys}
            updates, result = fn(current)
            # Validate every target before writing any: a junk key
            # mid-map must not leave a half-applied transaction.
            checked = [(safe_collection(c), safe_doc_id(i), doc)
                       for (c, i), doc in (updates or {}).items()]
            for collection, doc_id, doc in checked:
                if doc is None:
                    self._data.get(collection, {}).pop(doc_id, None)
                else:
                    self._data.setdefault(collection, {})[doc_id] = deepcopy(doc)
                self.versions[collection] = self.versions.get(collection, 0) + 1
            if updates:
                self._save()
            return result

    def put_many(self, collection: str, docs: list[dict]) -> int:
        collection = safe_collection(collection)
        # Validate all ids first: a junk id mid-list writes nothing
        # (sim1000), instead of leaving the earlier docs behind.
        prepared = []
        for doc in docs:
            if not isinstance(doc, dict):
                raise ValueError("put_many doc is not a dict")
            doc_id = doc.get("id") or doc.get("user_id")
            if doc_id is not None:
                prepared.append((safe_doc_id(doc_id), doc))
        with self._lock:
            self.versions[collection] = self.versions.get(collection, 0) + 1
            for doc_id, doc in prepared:
                self._data.setdefault(collection, {})[doc_id] = \
                    deepcopy(doc)
            self._save()
        return len(docs)

    async def aput_many(self, collection: str, docs: list[dict]):
        return await asyncio.to_thread(self.put_many, collection, docs)

    async def alist(self, collection: str):
        return self.list(collection)

    async def adelete_many(self, collection: str, doc_ids: list):
        return await asyncio.to_thread(
            self.delete_many, collection, doc_ids)

    def delete_many(self, collection: str, doc_ids: list) -> int:
        collection = safe_collection(collection)
        deleted = 0
        with self._lock:
            self.versions[collection] = self.versions.get(collection, 0) + 1
            for doc_id in doc_ids:
                try:
                    key = safe_doc_id(doc_id)
                except ValueError:
                    continue
                if self._data.get(collection, {}).pop(
                        key, None) is not None:
                    deleted += 1
            self._save()
        return deleted


class FirestoreStore:
    backend = "firestore"

    def __init__(self, db):
        self.db = db

    def put(self, collection: str, doc_id: str, doc: dict) -> dict:
        collection, doc_id = safe_collection(collection), safe_doc_id(doc_id)
        self.db.collection(collection).document(doc_id).set(doc)
        return doc

    def get(self, collection: str, doc_id: str) -> dict | None:
        try:
            collection, doc_id = safe_collection(collection), safe_doc_id(doc_id)
        except ValueError:
            return None
        snap = self.db.collection(collection).document(doc_id).get()
        return snap.to_dict() if snap.exists else None

    def delete(self, collection: str, doc_id: str) -> bool:
        try:
            collection, doc_id = safe_collection(collection), safe_doc_id(doc_id)
        except ValueError:
            return False
        self.db.collection(collection).document(doc_id).delete()
        return True

    def list(self, collection: str) -> list[dict]:
        collection = safe_collection(collection)
        return [snap.to_dict() for snap in
                self.db.collection(collection).stream()]

    def transact_docs(self, keys, fn):
        """Firestore transaction; see JsonStore.transact_docs."""
        from firebase_admin import firestore
        keys = [(safe_collection(c), safe_doc_id(i)) for c, i in keys]
        refs = {k: self.db.collection(k[0]).document(k[1]) for k in keys}

        @firestore.transactional
        def _run(transaction):
            current = {}
            for key, ref in refs.items():
                snap = ref.get(transaction=transaction)
                current[key] = snap.to_dict() if snap.exists else None
            updates, result = fn(current)
            checked = [(safe_collection(c), safe_doc_id(i), doc)
                       for (c, i), doc in (updates or {}).items()]
            for collection, doc_id, doc in checked:
                ref = self.db.collection(collection).document(doc_id)
                if doc is None:
                    transaction.delete(ref)
                else:
                    transaction.set(ref, doc)
            return result

        return _run(self.db.transaction())

    def put_many(self, collection: str, docs: list[dict]) -> int:
        collection = safe_collection(collection)
        # Validate every id before the first batch commits, so a
        # junk id mid-list cannot leave earlier batches written.
        prepared = []
        for doc in docs:
            if not isinstance(doc, dict):
                raise ValueError("put_many doc is not a dict")
            doc_id = doc.get("id") or doc.get("user_id")
            if doc_id is not None:
                prepared.append((safe_doc_id(doc_id), doc))
        col = self.db.collection(collection)
        for start in range(0, len(prepared), 500):
            batch = self.db.batch()
            for doc_id, doc in prepared[start:start + 500]:
                batch.set(col.document(doc_id), doc)
            batch.commit()
        return len(docs)

    async def aput_many(self, collection: str, docs: list[dict]):
        return await asyncio.to_thread(self.put_many, collection, docs)

    async def adelete_many(self, collection: str, doc_ids: list):
        return await asyncio.to_thread(
            self.delete_many, collection, doc_ids)

    def delete_many(self, collection: str, doc_ids: list) -> int:
        collection = safe_collection(collection)
        keys = []
        for doc_id in doc_ids:
            try:
                keys.append(safe_doc_id(doc_id))
            except ValueError:
                continue
        col = self.db.collection(collection)
        deleted = 0
        for start in range(0, len(keys), 500):
            refs = [col.document(k) for k in keys[start:start + 500]]
            # Count only docs that actually exist (sim1000); a
            # batch delete of a missing doc is a silent no-op.
            try:
                existing = [ref for ref, snap in zip(
                    refs, self.db.get_all(refs)) if snap.exists]
            except Exception:
                existing = refs
            if not existing:
                continue
            batch = self.db.batch()
            for ref in existing:
                batch.delete(ref)
            batch.commit()
            deleted += len(existing)
        return deleted


# Short TTLs: this bot is the only writer, and every write goes through
# the cache (write-through), so cached data stays correct for its own
# changes. TTL only bounds staleness from manual Firestore edits or a
# second instance. Override all with AUTOMATION_CACHE_TTL_SECONDS.
# Long TTLs are safe for this bot's own data: every write is
# write-through, so the cache never serves a stale copy of a change
# the bot itself made. TTL only bounds staleness from manual Firestore
# edits, and expired entries refresh in the background (below).
CACHE_TTLS = {"posts": 120, "logs": 120, "users": 300, "roles": 300,
              "subscriptions": 300, "settings": 300, "channels": 300,
              "templates": 300, "media": 300, "payments": 300}


class CachedStore:
    """TTL cache + single-flight reads + async wrappers over a store.

    Repeated get/list calls inside one request (settings, role, plan,
    channel/post lists are read many times per screen) hit memory
    instead of Firestore. Concurrent misses for the same key collapse
    into one underlying read. Writes update the cache in place.
    """

    def __init__(self, inner, ttls=None, clock=time.monotonic):
        self.inner = inner
        self.backend = inner.backend
        override = os.environ.get("AUTOMATION_CACHE_TTL_SECONDS", "").strip()
        self.ttls = dict(CACHE_TTLS if ttls is None else ttls)
        if override:
            try:
                seconds = max(0.0, float(override))
                self.ttls = {name: seconds for name in COLLECTIONS}
            except ValueError:
                pass
        self._clock = clock
        self._lock = threading.Lock()
        self._key_locks: dict[str, threading.Lock] = {}
        self._docs: dict[tuple, tuple] = {}    # (col,id)->(expiry,doc|None)
        self._lists: dict[str, tuple] = {}     # col->(expiry,[docs])
        self.hits = 0
        self.misses = 0
        # Per-collection write versions: per-tap memoisation in bot.py
        # compares these so a write inside the same tap invalidates
        # exactly the affected collection, never serving stale lists.
        self.versions = {name: 0 for name in COLLECTIONS}
        self._refreshing: set[str] = set()

    def _ttl(self, collection: str) -> float:
        return float(self.ttls.get(collection, 30))

    def _key_lock(self, key: str) -> threading.Lock:
        with self._lock:
            return self._key_locks.setdefault(key, threading.Lock())

    def _fresh_doc(self, collection, doc_id):
        entry = self._docs.get((collection, str(doc_id)))
        if entry and entry[0] > self._clock():
            return True, entry[1]
        # A fresh collection list also answers doc reads (incl. missing).
        listing = self._lists.get(collection)
        if listing and listing[0] > self._clock():
            for doc in listing[1]:
                if str(doc.get("id") or doc.get("user_id")) == str(doc_id):
                    return True, doc
            return True, None
        return False, None

    def _stale_doc(self, collection, doc_id):
        entry = self._docs.get((collection, str(doc_id)))
        if entry:
            return True, entry[1]
        listing = self._lists.get(collection)
        if listing:
            for doc in listing[1]:
                if str(doc.get("id") or doc.get("user_id")) == str(doc_id):
                    return True, doc
            return True, None
        return False, None

    def _refresh_in_background(self, key, loader):
        """Stale-while-revalidate: never block a screen on Firestore
        when a (possibly slightly old) cached value exists."""
        with self._lock:
            if key in self._refreshing:
                return
            self._refreshing.add(key)
        def run():
            try:
                loader()
            except Exception as exc:  # keep serving stale on failure
                print(f"[store] background cache refresh failed: {exc}")
            finally:
                with self._lock:
                    self._refreshing.discard(key)
        threading.Thread(target=run, daemon=True,
                         name=f"cache-refresh-{key}").start()

    def _load_doc(self, collection, doc_id):
        doc = self.inner.get(collection, doc_id)
        self._docs[(collection, str(doc_id))] = (
            self._clock() + self._ttl(collection), deepcopy(doc))
        return doc

    def _load_list(self, collection):
        docs = self.inner.list(collection)
        expiry = self._clock() + self._ttl(collection)
        self._lists[collection] = (expiry, deepcopy(docs))
        for doc in docs:
            doc_id = doc.get("id") or doc.get("user_id")
            if doc_id is not None:
                self._docs[(collection, str(doc_id))] = (
                    expiry, deepcopy(doc))
        return docs

    def get(self, collection: str, doc_id: str) -> dict | None:
        found, doc = self._fresh_doc(collection, doc_id)
        if found:
            self.hits += 1
            return deepcopy(doc) if doc else None
        stale_found, stale = self._stale_doc(collection, doc_id)
        if stale_found:
            self.hits += 1
            self._refresh_in_background(
                f"doc:{collection}:{doc_id}",
                lambda: self._load_doc(collection, doc_id))
            return deepcopy(stale) if stale else None
        with self._key_lock(f"doc:{collection}:{doc_id}"):
            found, doc = self._fresh_doc(collection, doc_id)
            if found:
                self.hits += 1
                return deepcopy(doc) if doc else None
            self.misses += 1
            doc = self._load_doc(collection, doc_id)
            return deepcopy(doc) if doc else None

    def list(self, collection: str) -> list[dict]:
        entry = self._lists.get(collection)
        if entry and entry[0] > self._clock():
            self.hits += 1
            return deepcopy(entry[1])
        if entry:  # stale: serve now, refresh behind the scenes
            self.hits += 1
            self._refresh_in_background(
                f"list:{collection}",
                lambda: self._load_list(collection))
            return deepcopy(entry[1])
        with self._key_lock(f"list:{collection}"):
            entry = self._lists.get(collection)
            if entry and entry[0] > self._clock():
                self.hits += 1
                return deepcopy(entry[1])
            self.misses += 1
            return deepcopy(self._load_list(collection))

    def _cache_put(self, collection: str, doc: dict, doc_id=None):
        doc_id = doc_id or doc.get("id") or doc.get("user_id")
        if doc_id is None:
            return
        expiry = self._clock() + self._ttl(collection)
        self._docs[(collection, str(doc_id))] = (expiry, deepcopy(doc))
        entry = self._lists.get(collection)
        if entry:
            docs = [d for d in entry[1]
                    if str(d.get("id") or d.get("user_id")) != str(doc_id)]
            docs.append(deepcopy(doc))
            self._lists[collection] = (expiry, docs)

    def _cache_put_many(self, collection: str, docs: list[dict]):
        """Batch form of _cache_put: one list rebuild for the whole
        batch. Calling _cache_put per doc rebuilt (and deep-copied
        around) the cached list every time, so put_many of a few
        thousand docs was quadratic in the collection size."""
        expiry = self._clock() + self._ttl(collection)
        prepared = {}
        for doc in docs:
            doc_id = doc.get("id") or doc.get("user_id")
            if doc_id is None:
                continue
            key = str(doc_id)
            self._docs[(collection, key)] = (expiry, deepcopy(doc))
            # Reinsert so a repeated id keeps its last position,
            # matching sequential _cache_put order.
            prepared.pop(key, None)
            prepared[key] = deepcopy(doc)
        entry = self._lists.get(collection)
        if entry and prepared:
            kept = [d for d in entry[1]
                    if str(d.get("id") or d.get("user_id"))
                    not in prepared]
            self._lists[collection] = (
                expiry, kept + list(prepared.values()))

    def _bump(self, collection: str):
        self.versions[collection] = self.versions.get(collection, 0) + 1

    def put(self, collection: str, doc_id: str, doc: dict) -> dict:
        collection, doc_id = safe_collection(collection), safe_doc_id(doc_id)
        self._bump(collection)
        result = self.inner.put(collection, doc_id, doc)
        self._cache_put(collection, doc, doc_id)
        return result

    def put_many(self, collection: str, docs: list[dict]) -> int:
        collection = safe_collection(collection)
        # Validate before any write/cache update (sim1000 atomicity).
        for doc in docs:
            if not isinstance(doc, dict):
                raise ValueError("put_many doc is not a dict")
            doc_id = doc.get("id") or doc.get("user_id")
            if doc_id is not None:
                safe_doc_id(doc_id)
        self._bump(collection)
        if hasattr(self.inner, "put_many"):
            count = self.inner.put_many(collection, docs)
        else:
            for doc in docs:
                self.inner.put(collection,
                               str(doc.get("id") or doc.get("user_id")), doc)
            count = len(docs)
        self._cache_put_many(collection, docs)
        return count

    def delete(self, collection: str, doc_id: str) -> bool:
        try:
            collection, doc_id = safe_collection(collection), safe_doc_id(doc_id)
        except ValueError:
            return False
        self._bump(collection)
        result = self.inner.delete(collection, doc_id)
        self._cache_delete(collection, [doc_id])
        return result

    def delete_many(self, collection: str, doc_ids: list) -> int:
        collection = safe_collection(collection)
        self._bump(collection)
        if hasattr(self.inner, "delete_many"):
            count = self.inner.delete_many(collection, doc_ids)
        else:
            count = sum(1 for doc_id in doc_ids
                        if self.inner.delete(collection, doc_id))
        self._cache_delete(collection, doc_ids)
        return count

    def _cache_delete(self, collection: str, doc_ids: list):
        ids = {str(i) for i in doc_ids}
        expiry = self._clock() + self._ttl(collection)
        for doc_id in ids:
            self._docs[(collection, doc_id)] = (expiry, None)
        entry = self._lists.get(collection)
        if entry:
            docs = [d for d in entry[1]
                    if str(d.get("id") or d.get("user_id")) not in ids]
            self._lists[collection] = (expiry, docs)

    def transact_docs(self, keys, fn):
        """Atomic inner transaction; reads fresh state, never TTL
        cache (money/quota), then cache updated with committed."""
        keys = [(safe_collection(c), safe_doc_id(i)) for c, i in keys]
        committed = {}
        def _fn(current):
            # Firestore may retry the transaction function under
            # contention; only the final attempt commits, so drop
            # any updates computed by earlier attempts instead of
            # poisoning the cache with uncommitted values.
            committed.clear()
            updates, result = fn(current)
            committed.update(updates or {})
            return updates, result
        if hasattr(self.inner, "transact_docs"):
            result = self.inner.transact_docs(keys, _fn)
        else:
            with self._key_lock("transact"):
                current = {k: self.inner.get(k[0], k[1]) for k in keys}
                updates, result = _fn(current)
                for (collection, doc_id), doc in (updates or {}).items():
                    if doc is None:
                        self.inner.delete(collection, doc_id)
                    else:
                        self.inner.put(collection, doc_id, doc)
        for (collection, doc_id), doc in committed.items():
            self._bump(collection)
            if doc is None:
                self._cache_delete(collection, [doc_id])
            else:
                self._cache_put(collection, doc, doc_id)
        return result

    async def atransact_docs(self, keys, fn):
        return await asyncio.to_thread(self.transact_docs, keys, fn)

    def invalidate(self, collection: str | None = None):
        if collection is None:
            self._docs.clear()
            self._lists.clear()
        else:
            self._lists.pop(collection, None)
            for key in [k for k in self._docs if k[0] == collection]:
                del self._docs[key]

    def peek_doc(self, collection: str, doc_id: str):
        """(found, doc) from memory only; never touches Firestore."""
        found, doc = self._fresh_doc(collection, doc_id)
        if not found:
            found, doc = self._stale_doc(collection, doc_id)
        return found, (deepcopy(doc) if doc else None)

    def peek_list(self, collection: str):
        """(found, docs) from memory only; never touches Firestore."""
        entry = self._lists.get(collection)
        if entry is None:
            return False, None
        return True, deepcopy(entry[1])

    def cache_stats(self) -> dict:
        return {"hits": self.hits, "misses": self.misses,
                "docs": len(self._docs), "lists": len(self._lists)}

    # Async API: blocking Firestore/JSON work runs in a worker thread,
    # never on the event loop. Cache hits return immediately.
    async def aget(self, collection: str, doc_id: str):
        found, doc = self._fresh_doc(collection, doc_id)
        if not found:
            found, doc = self._stale_doc(collection, doc_id)
            if found:
                self._refresh_in_background(
                    f"doc:{collection}:{doc_id}",
                    lambda: self._load_doc(collection, doc_id))
        if found:
            self.hits += 1
            return deepcopy(doc) if doc else None
        return await asyncio.to_thread(self.get, collection, doc_id)

    async def alist(self, collection: str):
        entry = self._lists.get(collection)
        if entry:
            if entry[0] <= self._clock():
                self._refresh_in_background(
                    f"list:{collection}",
                    lambda: self._load_list(collection))
            self.hits += 1
            return deepcopy(entry[1])
        return await asyncio.to_thread(self.list, collection)

    async def aput(self, collection: str, doc_id: str, doc: dict):
        return await asyncio.to_thread(self.put, collection, doc_id, doc)

    async def aput_many(self, collection: str, docs: list[dict]):
        return await asyncio.to_thread(self.put_many, collection, docs)

    async def adelete(self, collection: str, doc_id: str):
        return await asyncio.to_thread(self.delete, collection, doc_id)

    async def adelete_many(self, collection: str, doc_ids: list):
        return await asyncio.to_thread(
            self.delete_many, collection, doc_ids)

    async def awarm(self, collections=COLLECTIONS):
        """Preload collections in parallel so first screens are instant."""
        await asyncio.gather(
            *(self.alist(name) for name in collections),
            return_exceptions=True)


def configured_bucket(env=None) -> str | None:
    """Bucket name if the operator opted in to Firebase Storage.

    Empty/unset (the default) means Storage is disabled and the media
    library lives on Telegram file_id references in Firestore only.
    """
    env = os.environ if env is None else env
    return (env.get("FIREBASE_STORAGE_BUCKET") or "").strip() or None


class MediaStorage:
    """Optional Firebase Storage wrapper; no-op (file_id only) if unset."""

    def __init__(self, bucket=None):
        self.bucket = bucket

    @property
    def enabled(self) -> bool:
        return self.bucket is not None

    def upload(self, path: str, data: bytes, content_type: str = "") -> str | None:
        if not self.enabled:
            return None
        blob = self.bucket.blob(path)
        blob.upload_from_string(data, content_type=content_type or None)
        return path

    def download(self, path: str) -> bytes | None:
        if not self.enabled or not path:
            return None
        return self.bucket.blob(path).download_as_bytes()

    def delete(self, path: str) -> None:
        if self.enabled and path:
            try:
                self.bucket.blob(path).delete()
            except Exception:
                pass


def _firebase_app():
    import firebase_admin
    from firebase_admin import credentials

    if firebase_admin._apps:
        return firebase_admin.get_app()
    inline = os.environ.get("FIREBASE_CREDENTIALS_JSON", "").strip()
    bucket = configured_bucket()
    options = {"storageBucket": bucket} if bucket else None
    if inline:
        cred = credentials.Certificate(json.loads(inline))
    elif os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"):
        cred = credentials.ApplicationDefault()
    else:
        return None
    return firebase_admin.initialize_app(cred, options)


def make_store() -> tuple[object, MediaStorage]:
    """Return (store, media_storage). Falls back to JSON when Firebase
    is not configured, so the bot still runs locally for testing."""
    production = bool(os.environ.get("RENDER")
                      or os.environ.get("AUTOMATION_PRODUCTION"))
    try:
        app = _firebase_app()
    except Exception as exc:
        if production:
            raise RuntimeError(
                "Firebase init failed in production; refusing local "
                f"JSON fallback that would lose data: {exc}") from exc
        print(f"[store] Firebase init failed ({exc}); using local JSON")
        app = None
    if app is None and production:
        raise RuntimeError(
            "Firebase not configured in production "
            "(FIREBASE_CREDENTIALS_JSON missing); refusing local JSON.")
    if app is None:
        path = os.environ.get("AUTOMATION_DATA_PATH", "data.json")
        return CachedStore(JsonStore(path)), MediaStorage()
    from firebase_admin import firestore

    bucket = None
    if configured_bucket():
        # Opt-in only (Blaze plan). A bad/unavailable bucket must not
        # take the bot down: fall back to Telegram file_id references.
        try:
            from firebase_admin import storage
            bucket = storage.bucket()
        except Exception as exc:
            print(f"[store] Firebase Storage unavailable ({exc}); "
                  "media library will use Telegram file_id only")
    return CachedStore(FirestoreStore(firestore.client())), MediaStorage(bucket)
