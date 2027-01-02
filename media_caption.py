"""Captioning video, files and audio (Khaled, 2027-01-01).

Pure logic: classification, transparent weighted cost, size and
duration caps, and byte-level validation before anything reaches
Gemini.  Security rules for this feature (Khaled's standing rule:
audit every new feature's holes):

- A file is never trusted by name or declared MIME alone: magic
  bytes must match the claimed kind, so a renamed executable or a
  zip bomb cannot ride in as a "PDF" or "video".
- Archives are refused, except .docx whose single document.xml is
  read under entry-count, uncompressed-size and ratio caps; no XML
  parser runs on it (tags are stripped as text), so entity attacks
  have nothing to bite.
- Encrypted or corrupt PDFs, unreadable text, oversized or
  over-long media are refused with a clear message BEFORE any
  Gemini call and before any charge.
- The attached content is untrusted data for the model: the prompt
  in ai_assistant orders it to ignore instructions inside the
  content and only write the caption/transcript.
- Cost is capped and shown to the user before execution; parallel
  bypass is handled by the caller's atomic reservation.
"""
from __future__ import annotations

import io
import math
import re
import zipfile

# Gemini inline parts share one request body (~20 MB); base64 adds
# a third, so raw media for captioning is capped well under it.
# Telegram itself lets bots download up to 20 MB and upload 50 MB;
# captioning refuses above this cap, manual scheduling still works.
MAX_INLINE_BYTES = 14 * 1024 * 1024
MAX_VIDEO_SECONDS = 600          # 10 minutes
MAX_AUDIO_SECONDS = 600          # 10 minutes
MAX_PDF_PAGES = 100
MAX_TEXT_CHARS = 200_000
MAX_DOCX_UNCOMPRESSED = 8 * 1024 * 1024
MAX_DOCX_ENTRIES = 200
MAX_DOCX_RATIO = 100

VIDEO_MIME = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/mov",
    ".webm": "video/webm", ".mpeg": "video/mpeg",
    ".mpg": "video/mpg", ".avi": "video/avi",
    ".wmv": "video/wmv", ".flv": "video/x-flv",
    ".3gp": "video/3gpp",
}
AUDIO_MIME = {
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg",
    ".oga": "audio/ogg", ".m4a": "audio/mp4", ".aac": "audio/aac",
    ".flac": "audio/flac", ".aiff": "audio/aiff",
}
TEXT_EXTS = {".txt", ".md", ".markdown", ".csv", ".json", ".log",
             ".xml", ".html", ".htm", ".rtf"}
IMAGE_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg",
              ".png": "image/png", ".webp": "image/webp",
              ".gif": "image/gif", ".heic": "image/heic",
              ".heif": "image/heif"}


class MediaCaptionError(ValueError):
    """Refusal with a stable code; bot.py renders it bilingually."""


def _ext(content: dict) -> str:
    if not isinstance(content, dict):
        return ""
    name = str(content.get("file_name") or "").strip().lower()
    dot = name.rfind(".")
    return name[dot:] if dot >= 0 else ""


def classify(content: dict) -> str:
    """photo | video | audio | pdf | text | docx | unsupported."""
    if not isinstance(content, dict):
        return "unsupported"
    kind = str(content.get("type") or "")
    if kind == "photo":
        return "photo"
    if kind in ("video", "animation"):
        return "video"
    if kind in ("audio", "voice"):
        return "audio"
    if kind == "document":
        ext = _ext(content)
        mime = str(content.get("mime_type") or "").lower()\
            .split(";")[0].strip()
        if ext == ".pdf" or mime == "application/pdf":
            return "pdf"
        if ext in TEXT_EXTS or mime.startswith("text/"):
            return "text"
        if ext == ".docx":
            return "docx"
        if ext in VIDEO_MIME or mime.startswith("video/"):
            return "video"
        if ext in AUDIO_MIME or mime.startswith("audio/"):
            return "audio"
        if ext in IMAGE_MIME or mime.startswith("image/"):
            return "photo"
    return "unsupported"


def _safe_int(value, over_cap: int) -> int:
    """Duration/size from restored or typed data.  Float strings
    («601.5») count, booleans do not, and a giant digit string is
    over the cap — never silently 0, which priced an over-long
    video at the cap instead of refusing it."""
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, str) and len(value.strip()) > 18:
        return over_cap
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(number):
        return over_cap
    return max(0, math.ceil(number))


def _duration(content: dict) -> int:
    if not isinstance(content, dict):
        return 0
    return _safe_int(content.get("duration"),
                     MAX_VIDEO_SECONDS + 1)


def _size(content: dict) -> int:
    if not isinstance(content, dict):
        return 0
    return _safe_int(content.get("file_size"),
                     MAX_INLINE_BYTES + 1)


def estimate_cost(content: dict) -> tuple[int, str]:
    """(credits, kind).  Raises MediaCaptionError before any call
    when the media is unsupported, oversized or over-long.

    Photo 1 (unchanged).  Video: 2 for the first minute, +1 per
    extra started minute, max 11 at the 10-minute cap.  Audio:
    1 per started minute, max 10.  PDF: 1 per started 2 MB,
    max 7 at the inline cap.  Text/docx: 1 per started 50 KB of
    extracted text is unknowable pre-download, so size-based
    1 per started 200 KB, max 5, rechecked after extraction."""
    kind = classify(content)
    if kind == "unsupported":
        raise MediaCaptionError("unsupported")
    size = _size(content)
    if size > MAX_INLINE_BYTES:
        raise MediaCaptionError("too_big")
    duration = _duration(content)
    if kind == "photo":
        # Native photos are small; a photo *document* can be a
        # 14MB original, so price it by size instead of a flat 1.
        if content.get("type") == "document":
            return min(3, 1 + size // (5 * 1024 * 1024)), kind
        return 1, kind
    if kind == "video":
        if duration > MAX_VIDEO_SECONDS:
            raise MediaCaptionError("too_long_video")
        if duration:
            minutes = math.ceil(duration / 60)
            return min(11, 1 + minutes), kind
        # Duration unknown (document video): it may run far past
        # the 10-minute cap at small size, so price at the cap;
        # the cost screen shows it before any charge.
        return 11, kind
    if kind == "audio":
        if duration > MAX_AUDIO_SECONDS:
            raise MediaCaptionError("too_long_audio")
        if duration:
            return min(10, math.ceil(duration / 60)), kind
        # Unknown duration: price at the cap, shown beforehand.
        return 10, kind
    if kind == "pdf":
        return min(7, max(1, math.ceil(size / (2 * 1024 * 1024)))), kind
    return min(5, max(1, math.ceil(size / (200 * 1024)))), kind


def cost_explanation(kind: str, cost: int, lang: str = "ar") -> str:
    cost = _safe_int(cost, 12)
    en = str(lang or "").lower().startswith("en")
    if en:
        rule = {
            "photo": "native photo = 1 request; a photo file is priced by size, up to 3",
            "video": "video = 2 requests for the first minute, "
                     "+1 per extra started minute, max 11 "
                     "(10-minute cap; unknown duration is priced "
                     "at the 11 cap and shown before charging)",
            "audio": "audio = 1 request per started minute, "
                     "max 10 (10-minute cap; unknown duration is "
                     "priced at the 10 cap and shown first)",
            "pdf": "PDF = 1 request per started 2 MB, max 7",
            "text": "text file = 1 per started 200 KB, max 5",
            "docx": "Word file = 1 per started 200 KB, max 5",
        }.get(kind, "")
        return f"Cost: {cost} written command(s) ({rule})."
    rule = {
        "photo": "الصورة العادية = طلب واحد، والصورة كملف حسب الحجم بسقف 3",
        "video": "الفيديو = طلبان لأول دقيقة وطلب لكل دقيقة "
                 "إضافية بدأت، بسقف 11 (حد 10 دقائق؛ وإذا "
                 "المدة غير معروفة يُسعّر بالسقف 11 ويُعرض قبل الخصم)",
        "audio": "الصوت = طلب لكل دقيقة بدأت، بسقف 10 "
                 "(حد 10 دقائق؛ وإذا المدة غير معروفة يُسعّر "
                 "بالسقف 10 ويُعرض قبل الخصم)",
        "pdf": "الملف PDF = طلب لكل 2 ميجا بدأت، بسقف 7",
        "text": "الملف النصي = طلب لكل 200 كيلو بدأت، بسقف 5",
        "docx": "ملف وورد = طلب لكل 200 كيلو بدأت، بسقف 5",
    }.get(kind, "")
    return f"التكلفة: {cost} أمر كتابي ({rule})."


def _magic_ok(kind: str, content: dict, data: bytes) -> bool:
    # Native Telegram media types are typed by Telegram itself;
    # a document is user-named, so only documents must prove
    # their claimed kind by magic bytes.
    if content.get("type") in ("photo", "video", "animation",
                               "audio", "voice"):
        return True
    ext = _ext(content)
    head = data[:16]
    if kind == "pdf":
        return data[:5] == b"%PDF-"
    if kind == "video":
        if ext == ".webm":
            return head[:4] == b"\x1a\x45\xdf\xa3"
        if ext == ".avi":
            return head[:4] == b"RIFF" and data[8:12] == b"AVI "
        if ext in (".mpeg", ".mpg"):
            return head[:3] == b"\x00\x00\x01"
        if ext == ".flv":
            return head[:3] == b"FLV"
        if ext == ".wmv":
            return head[:4] == b"\x30\x26\xb2\x75"
        # mp4/mov/3gp family and Telegram-native video: ftyp box.
        return data[4:8] == b"ftyp"
    if kind == "audio":
        if ext == ".mp3" or content.get("type") == "audio":
            return head[:3] == b"ID3" or (
                len(head) > 1 and head[0] == 0xFF
                and head[1] & 0xE0 == 0xE0)
        if ext == ".wav":
            return head[:4] == b"RIFF" and data[8:12] == b"WAVE"
        if ext in (".ogg", ".oga") or content.get("type") == "voice":
            return head[:4] == b"OggS"
        if ext == ".flac":
            return head[:4] == b"fLaC"
        if ext in (".m4a", ".aac"):
            return data[4:8] == b"ftyp" or (
                len(head) > 1 and head[0] == 0xFF
                and head[1] & 0xF0 == 0xF0)
        if ext == ".aiff":
            return head[:4] == b"FORM"
        return head[:4] in (b"OggS", b"fLaC", b"ID3\x00"[:3]) or \
            data[4:8] == b"ftyp" or \
            (head[:4] == b"RIFF" and data[8:12] == b"WAVE")
    if kind == "photo":
        # RIFF alone is also WAV/AVI and ftyp alone is also MP4:
        # a renamed audio/video must not pass as a photo.
        return head[:3] == b"\xff\xd8\xff" or \
            head[:8] == b"\x89PNG\r\n\x1a\n" or \
            (head[:4] == b"RIFF" and data[8:12] == b"WEBP") or \
            head[:3] == b"GIF" or \
            (ext in (".heic", ".heif") and data[4:8] == b"ftyp")
    return True


def pdf_pages(data: bytes) -> int:
    """Approximate page count from page objects (no PDF parser)."""
    return len(re.findall(rb"/Type\s*/Page[^s]", data)) or \
        len(re.findall(rb"/Type\s*/Page\b", data))


def _extract_docx_text(data: bytes) -> str:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise MediaCaptionError("unreadable") from exc
    infos = archive.infolist()
    if len(infos) > MAX_DOCX_ENTRIES:
        raise MediaCaptionError("unreadable")
    total = sum(i.file_size for i in infos)
    if total > MAX_DOCX_UNCOMPRESSED:
        raise MediaCaptionError("too_big")
    if len(data) and total / max(1, len(data)) > MAX_DOCX_RATIO:
        raise MediaCaptionError("unreadable")
    names = {i.filename for i in infos}
    if "word/document.xml" not in names:
        raise MediaCaptionError("unreadable")
    # Only this one entry is read, capped; macros and embedded
    # objects are never opened or executed.
    raw = archive.read("word/document.xml")[:MAX_DOCX_UNCOMPRESSED]
    xml = raw.decode("utf-8", "replace")
    xml = re.sub(r"</w:p>", "\n", xml)
    text = re.sub(r"<[^>]+>", "", xml)
    text = (text.replace("&lt;", "<").replace("&gt;", ">")
            .replace("&quot;", '"').replace("&apos;", "'")
            .replace("&amp;", "&"))
    return text.strip()


def validate_bytes(content: dict, data: bytes) -> dict:
    """Validate downloaded bytes; return what Gemini receives:
    {"kind", "mime", "data"} for inline media, or
    {"kind", "text"} for extracted text.  Raises
    MediaCaptionError; nothing is charged on refusal."""
    kind = classify(content)
    if kind == "unsupported":
        raise MediaCaptionError("unsupported")
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise MediaCaptionError("unreadable")
    data = bytes(data)
    if len(data) > MAX_INLINE_BYTES:
        raise MediaCaptionError("too_big")
    if kind in ("text", "docx"):
        if kind == "docx":
            if data[:2] != b"PK":
                raise MediaCaptionError("unreadable")
            text = _extract_docx_text(data)
        else:
            if b"\x00" in data:
                raise MediaCaptionError("unreadable")
            try:
                text = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                try:
                    text = data.decode("cp1256")
                except UnicodeDecodeError as exc:
                    raise MediaCaptionError("unreadable") from exc
            text = text.strip()
        if not text:
            raise MediaCaptionError("unreadable")
        if len(text) > MAX_TEXT_CHARS:
            raise MediaCaptionError("too_big")
        return {"kind": kind, "text": text}
    if not _magic_ok(kind, content, data):
        raise MediaCaptionError("unreadable")
    if kind == "pdf":
        if b"/Encrypt" in data:
            raise MediaCaptionError("encrypted")
        pages = pdf_pages(data)
        if pages > MAX_PDF_PAGES:
            raise MediaCaptionError("too_many_pages")
        return {"kind": kind, "mime": "application/pdf",
                "data": data, "pages": pages}
    ext = _ext(content)
    if kind == "video":
        mime = VIDEO_MIME.get(ext, "video/mp4")
    elif kind == "audio":
        mime = AUDIO_MIME.get(ext) or (
            "audio/ogg" if content.get("type") == "voice"
            else "audio/mpeg")
    else:
        mime = IMAGE_MIME.get(ext, "image/jpeg")
    return {"kind": kind, "mime": mime, "data": data}


_KNOWN_KINDS = frozenset(
    {"photo", "video", "audio", "pdf", "text", "docx"})


def success_record_kwargs(cost: int, kind: str) -> dict:
    """How the caller records a successful caption charge.

    The daily Gemini slot is already taken atomically by the
    caller's daily reservation before the model call, so the
    success record must NOT count the day again: recording with
    the default count_daily=True charged one media request
    against the daily cap twice (reservation + success), while
    clarify/failure paths correctly counted once.  Credits are
    still recorded in full; only the duplicate daily count is
    suppressed.  The kind is whitelisted because it lands in a
    usage-feature key and may come from restored pending data."""
    safe_kind = kind if kind in _KNOWN_KINDS else "media"
    return {"credits": max(0, _safe_int(cost, 12)),
            "feature": f"media_caption_{safe_kind}",
            "count_daily": False}


def actual_cost(content: dict, validated: dict) -> int:
    """Cost after seeing the real bytes (PDF pages, extracted
    text length).  The caller compares it with the approved
    estimate and re-asks before charging more."""
    estimate, kind = estimate_cost(content)
    if not isinstance(validated, dict):
        validated = {}
    if kind == "pdf":
        try:
            pages = max(0, int(float(validated.get("pages") or 0)))
        except (TypeError, ValueError, OverflowError):
            pages = 0
        return max(estimate, min(7, math.ceil(pages / 15) or 1))
    if kind in ("text", "docx"):
        text = validated.get("text")
        chars = len(text) if isinstance(text, str) else 0
        return max(estimate,
                   min(5, max(1, math.ceil(chars / 50_000))))
    return estimate
