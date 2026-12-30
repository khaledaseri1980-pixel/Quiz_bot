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

import json
import os
import threading
from copy import deepcopy

COLLECTIONS = ("channels", "templates", "posts", "media", "roles", "logs",
               "settings", "subscriptions", "payments", "users")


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
    try:
        app = _firebase_app()
    except Exception as exc:  # bad credentials etc. -> loud fallback
        print(f"[store] Firebase init failed ({exc}); using local JSON")
        app = None
    if app is None:
        path = os.environ.get("AUTOMATION_DATA_PATH", "data.json")
        return JsonStore(path), MediaStorage()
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
    return FirestoreStore(firestore.client()), MediaStorage(bucket)
