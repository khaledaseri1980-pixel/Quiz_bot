"""Storage layer: Firebase Firestore + Storage, with local fallbacks.

- Firestore is used when a service account is configured
  (FIREBASE_CREDENTIALS_JSON inline, or GOOGLE_APPLICATION_CREDENTIALS path).
- Otherwise a JSON file store is used for local development only; on
  Render's free tier that file is wiped on redeploy, so production must
  configure Firebase (see README).
- Firebase Storage is used for the media library when
  FIREBASE_STORAGE_BUCKET is set; otherwise media is referenced by its
  Telegram file_id, which is enough to re-post it.
"""
from __future__ import annotations

import json
import os
import threading
from copy import deepcopy

COLLECTIONS = ("channels", "templates", "posts", "media", "roles", "logs",
               "settings")


class JsonStore:
    """Local/dev store with the same interface as FirestoreStore."""

    backend = "json-local"

    def __init__(self, path: str = "data.json"):
        self.path = path
        self._lock = threading.Lock()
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
        with self._lock:
            self._data[collection][str(doc_id)] = deepcopy(doc)
            self._save()
        return doc

    def get(self, collection: str, doc_id: str) -> dict | None:
        doc = self._data[collection].get(str(doc_id))
        return deepcopy(doc) if doc else None

    def delete(self, collection: str, doc_id: str) -> bool:
        with self._lock:
            existed = self._data[collection].pop(str(doc_id), None) is not None
            self._save()
        return existed

    def list(self, collection: str) -> list[dict]:
        return [deepcopy(d) for d in self._data[collection].values()]


class FirestoreStore:
    backend = "firestore"

    def __init__(self, db):
        self.db = db

    def put(self, collection: str, doc_id: str, doc: dict) -> dict:
        self.db.collection(collection).document(str(doc_id)).set(doc)
        return doc

    def get(self, collection: str, doc_id: str) -> dict | None:
        snap = self.db.collection(collection).document(str(doc_id)).get()
        return snap.to_dict() if snap.exists else None

    def delete(self, collection: str, doc_id: str) -> bool:
        ref = self.db.collection(collection).document(str(doc_id))
        existed = ref.get().exists
        ref.delete()
        return existed

    def list(self, collection: str) -> list[dict]:
        return [snap.to_dict() for snap in
                self.db.collection(collection).stream()]


class MediaStorage:
    """Firebase Storage wrapper; no-op (Telegram file_id only) if unset."""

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
    bucket = os.environ.get("FIREBASE_STORAGE_BUCKET", "").strip() or None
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
    try:
        app = _firebase_app()
    except Exception as exc:  # bad credentials etc. -> loud fallback
        print(f"[store] Firebase init failed ({exc}); using local JSON")
        app = None
    if app is None:
        path = os.environ.get("AUTOMATION_DATA_PATH", "data.json")
        return JsonStore(path), MediaStorage()
    from firebase_admin import firestore, storage

    bucket = None
    if os.environ.get("FIREBASE_STORAGE_BUCKET"):
        bucket = storage.bucket()
    return FirestoreStore(firestore.client()), MediaStorage(bucket)
