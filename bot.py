#!/usr/bin/env python3
"""Telegram quiz bot: PDF/text/image -> quiz, true/false, flashcards, timed quiz.

Features: multiple-choice + true/false with instant correction, question
question language Arabic/English/auto (/language) + separate bot UI
language Arabic/English (/uilanguage), flashcards (flip/know/don't),
image questions via optional vision LLM or Tesseract OCR (Arabic+English),
per-question timer, persistent results + leaderboard + mistake review (SQLite).
Token: TELEGRAM_BOT_TOKEN env var (never hardcode / never paste in chat).
Optional LLM: GEMINI_API_KEY (+ GEMINI_MODEL) preferred, OPENAI_API_KEY
(+ OPENAI_MODEL, OPENAI_BASE_URL) as fallback. Smart questions/explanations/
summary/flashcards and image vision use whichever key is set (Gemini first).
Without any LLM key, falls back to extractive cloze generation + OCR.
"""
import asyncio, base64, copy, hashlib, io, json, math, os, random, re, logging, secrets, sqlite3, threading, time
from collections import OrderedDict, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, LabeledPrice, Update
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, PreCheckoutQueryHandler, filters)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("quiz-bot")

def _env_int(name, default, lo, hi):
    """Env int clamped to [lo,hi]; bad values fall back to default (no crash,
    no negative prices/limits from a typo in hosting variables)."""
    try: return max(lo, min(hi, int(os.getenv(name, str(default)))))
    except Exception: return default

def _env_float(name, default, lo, hi):
    try: return max(lo, min(hi, float(os.getenv(name, str(default)))))
    except Exception: return default

MAX_QUESTIONS = _env_int("QUIZ_MAX_QUESTIONS", 10, 1, 100)
DEFAULT_QUESTIONS = _env_int("QUIZ_DEFAULT_QUESTIONS", 5, 1, 100)
# Absolute safety caps (anti-abuse / hosting + LLM cost). Within these caps,
# larger content is allowed and simply costs more tokens (see pricing below).
MAX_PDF_MB = _env_float("QUIZ_MAX_PDF_MB", 20, 0.1, 50)
MAX_PDF_PAGES = _env_int("QUIZ_MAX_PDF_PAGES", 200, 1, 1000)
MAX_IMAGE_MB = _env_float("QUIZ_MAX_IMAGE_MB", 10, 0.1, 20)
MAX_TEXT_CHARS = _env_int("QUIZ_MAX_TEXT_CHARS", 60000, 1000, 200000)
LLM_MAX_INPUT_CHARS = max(1000, min(MAX_TEXT_CHARS,
    _env_int("QUIZ_LLM_MAX_INPUT_CHARS", 60000, 1000, 200000)))
COOLDOWN_SECONDS = _env_int("QUIZ_COOLDOWN_SECONDS", 60, 0, 3600)  # anti-spam wait between generations
DAILY_LIMIT = _env_int("QUIZ_DAILY_LIMIT", 20, 1, 10000)
MAX_CONCURRENT = _env_int("QUIZ_MAX_CONCURRENT", 3, 1, 20)
DEFAULT_TIMER = _env_int("QUIZ_DEFAULT_TIMER_SECONDS", 30, 5, 300)
DB_PATH = os.getenv("QUIZ_DB_PATH", "quiz.db")
BLOCKED_USERS = {int(x) for x in os.getenv("QUIZ_BLOCKED_USERS", "").replace(",", " ").split() if x.isdigit()}
ADMIN_IDS = {int(x) for x in os.getenv("QUIZ_ADMIN_IDS", "").replace(",", " ").split() if x.isdigit()}
FREE_TOKENS = _env_int("QUIZ_FREE_TOKENS", 50, 0, 100000)          # one-time welcome credit
COST_PER_QUESTION = _env_int("QUIZ_COST_PER_QUESTION", 1, 0, 10000)
COST_PER_CARD = _env_int("QUIZ_COST_PER_CARD", 1, 0, 10000)
COST_IMAGE_EXTRA = _env_int("QUIZ_COST_IMAGE_EXTRA", 5, 0, 10000) # OCR/vision surcharge
COST_SUMMARY = _env_int("QUIZ_COST_SUMMARY", 3, 0, 10000)
# Size pricing: the included amount is free of size surcharge; every started
# block beyond it adds tokens, so a bigger file/text costs more but is not
# blocked until the absolute caps above. All values are env-tunable.
INCLUDED_TEXT_CHARS = _env_int("QUIZ_INCLUDED_TEXT_CHARS", 5000, 0, 200000)
TEXT_BLOCK_CHARS = _env_int("QUIZ_TEXT_BLOCK_CHARS", 5000, 1, 200000)
COST_TEXT_BLOCK = _env_int("QUIZ_COST_TEXT_BLOCK", 2, 0, 10000)
INCLUDED_PDF_PAGES = _env_int("QUIZ_INCLUDED_PDF_PAGES", 10, 0, 1000)
PDF_PAGE_BLOCK = _env_int("QUIZ_PDF_PAGE_BLOCK", 10, 1, 1000)
COST_PDF_PAGE_BLOCK = _env_int("QUIZ_COST_PDF_PAGE_BLOCK", 1, 0, 10000)
INCLUDED_FILE_MB = _env_float("QUIZ_INCLUDED_FILE_MB", 1, 0, 50)
FILE_BLOCK_MB = _env_float("QUIZ_FILE_BLOCK_MB", 5, 0.1, 50)
COST_FILE_BLOCK = _env_int("QUIZ_COST_FILE_BLOCK", 1, 0, 10000)
INCLUDED_IMAGE_MB = _env_float("QUIZ_INCLUDED_IMAGE_MB", 1, 0, 50)
IMAGE_BLOCK_MB = _env_float("QUIZ_IMAGE_BLOCK_MB", 1, 0.1, 50)
COST_IMAGE_BLOCK = _env_int("QUIZ_COST_IMAGE_BLOCK", 1, 0, 10000)
FREE_DAILY_GENERATIONS = _env_int("QUIZ_FREE_DAILY_GENERATIONS", 5, 0, 10000)
PAID_DAILY_GENERATIONS = _env_int("QUIZ_PAID_DAILY_GENERATIONS", 50, 0, 10000)
# token packs: (id, tokens, price in Telegram Stars)
PLANS = [("pack50", 50, _env_int("QUIZ_PLAN50_STARS", 50, 1, 1000000)),
         ("pack150", 150, _env_int("QUIZ_PLAN150_STARS", 120, 1, 1000000)),
         ("pack500", 500, _env_int("QUIZ_PLAN500_STARS", 350, 1, 1000000))]
MONTHLY_TOKENS = _env_int("QUIZ_MONTHLY_TOKENS", 300, 1, 1000000)
MONTHLY_STARS = _env_int("QUIZ_MONTHLY_STARS", 200, 1, 1000000)
DIFFICULTIES = {"easy": "سهل 🟢", "medium": "متوسط 🟡", "hard": "صعب 🔴"}
LANGUAGES = {"auto": "🔄 تلقائي / Auto", "ar": "🇸🇦 العربية", "en": "🇬🇧 English"}
UI_LANGUAGES = {"ar": "🇸🇦 العربية", "en": "🇬🇧 English"}  # bot interface language (separate from question language)
TF_OPTIONS = {"ar": ["صح ✅", "خطأ ❌"], "en": ["True ✅", "False ❌"]}
REFERRAL_REWARD = _env_int("QUIZ_REFERRAL_REWARD", 5, 0, 10000)        # tokens to referrer
REFERRAL_BONUS = _env_int("QUIZ_REFERRAL_BONUS", 5, 0, 10000)          # extra tokens to new user
REFERRAL_MAX = _env_int("QUIZ_REFERRAL_MAX", 20, 0, 100000)             # lifetime rewarded referrals
REFERRAL_DAILY_MAX = _env_int("QUIZ_REFERRAL_DAILY_MAX", 5, 0, 10000)  # rewarded referrals/day
EXAM_DEFAULT_QUESTIONS = _env_int("QUIZ_EXAM_DEFAULT_QUESTIONS", 20, 1, 200)
EXAM_MAX_QUESTIONS = _env_int("QUIZ_EXAM_MAX_QUESTIONS", 30, 1, 200)
EXAM_DEFAULT_MINUTES = _env_int("QUIZ_EXAM_DEFAULT_MINUTES", 30, 1, 600)
EXAM_PASS_PCT = _env_int("QUIZ_EXAM_PASS_PCT", 60, 0, 100)
REMINDER_TZ_OFFSET = _env_float("QUIZ_REMINDER_TZ_OFFSET", 3, -12, 14)  # Saudi default UTC+3
REMINDER_WINDOW_MINUTES = _env_int("QUIZ_REMINDER_WINDOW_MINUTES", 120, 1, 1440)
REENGAGE_AFTER_DAYS = _env_int("QUIZ_REENGAGE_AFTER_DAYS", 3, 1, 365)
REENGAGE_COOLDOWN_DAYS = _env_int("QUIZ_REENGAGE_COOLDOWN_DAYS", 7, 1, 365)
CHALLENGE_EXPIRY_DAYS = _env_int("QUIZ_CHALLENGE_EXPIRY_DAYS", 30, 1, 365)
TEACHER_TOKENS = _env_int("QUIZ_TEACHER_TOKENS", 2000, 1, 1000000)
TEACHER_STARS = _env_int("QUIZ_TEACHER_STARS", 1200, 1, 1000000)
GROUP_TOKENS = _env_int("QUIZ_GROUP_TOKENS", 5000, 1, 1000000)
GROUP_STARS = _env_int("QUIZ_GROUP_STARS", 2500, 1, 1000000)
BACKUP_INTERVAL_HOURS = _env_float("QUIZ_BACKUP_INTERVAL_HOURS", 24, 0, 8760)
BACKUP_KEEP = _env_int("QUIZ_BACKUP_KEEP", 7, 1, 100)
BACKUP_DIR = os.getenv("QUIZ_BACKUP_DIR", "")
STATUS_PORT = _env_int("QUIZ_STATUS_PORT", 8081, 0, 65535)
ERROR_ALERT_COOLDOWN = _env_int("QUIZ_ERROR_ALERT_COOLDOWN_SECONDS", 600, 0, 86400)
MAX_IMAGE_PIXELS = _env_int("QUIZ_MAX_IMAGE_PIXELS", 40000000, 1000000, 200000000)
MAX_GRANT_TOKENS = _env_int("QUIZ_MAX_GRANT_TOKENS", 100000, 1, 10000000)
STATUS_HOST = os.getenv("QUIZ_STATUS_HOST", "127.0.0.1").strip() or "127.0.0.1"
START_TIME = time.time()
ERROR_COUNT = 0
_last_error_alert: dict[str, float] = {}
EXTRA_PLANS = [("teacher", TEACHER_TOKENS, TEACHER_STARS), ("group", GROUP_TOKENS, GROUP_STARS)]
ALL_PLANS = PLANS + EXTRA_PLANS
PLAN_LABELS = {"teacher": "👩‍🏫 باقة معلم", "group": "👥 باقة مجموعة/مدرسة"}
_generation_sem = asyncio.Semaphore(MAX_CONCURRENT)
_last_request: dict[int, float] = {}
_daily: dict[int, deque] = defaultdict(deque)
_rate_buckets: dict[tuple, deque] = {}
_rate_lock = threading.Lock()

_SECRET_ENV_NAMES = ("TELEGRAM_BOT_TOKEN", "GEMINI_API_KEY", "OPENAI_API_KEY",
                     "WEBHOOK_SECRET", "QUIZ_STATUS_TOKEN")
def redact(text) -> str:
    """Strip secrets from anything headed to logs / admin alerts."""
    out = str(text or "")
    for name in _SECRET_ENV_NAMES:
        val = os.getenv(name) or ""
        if len(val) >= 8:
            out = out.replace(val, "[redacted]")
    out = re.sub(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b", "[redacted-token]", out)
    out = re.sub(r"(?i)(bearer\s+|api[_-]?key[=:\s]+|x-goog-api-key[=:\s]+)[^\s,;]+",
                 r"\1[redacted]", out)
    return out[:1000]

class _RedactLogFilter(logging.Filter):
    """Redact secrets from every log record (incl. httpx/telegram library
    logs, which otherwise print the full api.telegram.org/bot<TOKEN>/ URL)."""
    def filter(self, record):
        try:
            record.msg = redact(record.getMessage())
            record.args = ()
        except Exception:
            pass
        return True

def _install_log_redaction():
    f = _RedactLogFilter()
    for handler in logging.getLogger().handlers:
        handler.addFilter(f)
    # Library request logs are noisy and embed the bot token in the URL;
    # keep warnings/errors only (still redacted by the filter above).
    for name in ("httpx", "httpcore", "telegram", "telegram.ext"):
        logging.getLogger(name).setLevel(logging.WARNING)

_install_log_redaction()

def rate_allowed(user_id, bucket, limit, window_seconds):
    """Sliding-window per-user rate limit. Returns (ok, retry_after_seconds)."""
    if limit <= 0:
        return False, int(window_seconds)
    now = time.time()
    key = (int(user_id or 0), bucket)
    with _rate_lock:
        q = _rate_buckets.setdefault(key, deque())
        while q and q[0] <= now - window_seconds:
            q.popleft()
        if len(q) >= limit:
            return False, max(1, int(q[0] + window_seconds - now) + 1)
        q.append(now)
        if len(_rate_buckets) > 20000:  # bound memory under user-id churn
            for k in [k for k, v in _rate_buckets.items() if not v][:5000]:
                _rate_buckets.pop(k, None)
        return True, 0

# ---------- storage (results / leaderboard / mistakes) ----------
_db_lock = threading.Lock()

def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn

def init_db():
    try:
        d = os.path.dirname(os.path.abspath(DB_PATH))
        os.makedirs(d, exist_ok=True)
        with _db_lock, db() as c:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS results(
              id INTEGER PRIMARY KEY, user_id INTEGER, name TEXT, score INTEGER,
              total INTEGER, pct INTEGER, elapsed INTEGER, mode TEXT, created TEXT);
            CREATE TABLE IF NOT EXISTS mistakes(
              id INTEGER PRIMARY KEY, user_id INTEGER, name TEXT, question TEXT,
              options TEXT, correct INTEGER, chosen INTEGER, explanation TEXT, created TEXT);
            CREATE TABLE IF NOT EXISTS users(
              user_id INTEGER PRIMARY KEY, name TEXT, balance INTEGER DEFAULT 0,
              difficulty TEXT DEFAULT 'medium', total_spent INTEGER DEFAULT 0,
              total_bought INTEGER DEFAULT 0, created TEXT);
            CREATE TABLE IF NOT EXISTS payments(
              id INTEGER PRIMARY KEY, user_id INTEGER, charge_id TEXT UNIQUE,
              plan TEXT, tokens INTEGER, stars INTEGER, created TEXT);
            CREATE TABLE IF NOT EXISTS usage(
              id INTEGER PRIMARY KEY, user_id INTEGER, kind TEXT, cost INTEGER, created TEXT);
            CREATE TABLE IF NOT EXISTS ledger(
              id INTEGER PRIMARY KEY, user_id INTEGER, delta INTEGER, reason TEXT, created TEXT);
            CREATE TABLE IF NOT EXISTS referrals(
              id INTEGER PRIMARY KEY, referrer_id INTEGER, referred_id INTEGER UNIQUE,
              rewarded INTEGER DEFAULT 0, created TEXT);
            CREATE TABLE IF NOT EXISTS reminders(
              user_id INTEGER PRIMARY KEY, chat_id INTEGER, time_hhmm TEXT,
              enabled INTEGER DEFAULT 1, last_sent TEXT, created TEXT);
            CREATE TABLE IF NOT EXISTS challenges(
              code TEXT PRIMARY KEY, creator_id INTEGER, creator_name TEXT,
              creator_score INTEGER, total INTEGER, questions TEXT,
              created TEXT, expires TEXT);
            CREATE TABLE IF NOT EXISTS challenge_results(
              id INTEGER PRIMARY KEY, code TEXT, user_id INTEGER, name TEXT,
              score INTEGER, total INTEGER, created TEXT, UNIQUE(code,user_id));
            CREATE TABLE IF NOT EXISTS classes(
              code TEXT PRIMARY KEY, owner_id INTEGER, name TEXT, created TEXT);
            CREATE TABLE IF NOT EXISTS class_members(
              code TEXT, user_id INTEGER, name TEXT, joined TEXT,
              PRIMARY KEY(code,user_id));
            CREATE TABLE IF NOT EXISTS support_tickets(
              id INTEGER PRIMARY KEY, user_id INTEGER, name TEXT, username TEXT,
              text TEXT, status TEXT DEFAULT 'open', created TEXT);
            """)
            c.executescript("""
            CREATE INDEX IF NOT EXISTS idx_usage_user_created ON usage(user_id, created);
            CREATE INDEX IF NOT EXISTS idx_ledger_user ON ledger(user_id, id);
            CREATE INDEX IF NOT EXISTS idx_mistakes_user ON mistakes(user_id, id);
            CREATE INDEX IF NOT EXISTS idx_results_user ON results(user_id, id);
            CREATE INDEX IF NOT EXISTS idx_classes_owner ON classes(owner_id);
            CREATE INDEX IF NOT EXISTS idx_members_user ON class_members(user_id);
            CREATE INDEX IF NOT EXISTS idx_support_status ON support_tickets(status, id);
            """)
            for col, ddl in [("difficulty", "ALTER TABLE results ADD COLUMN difficulty TEXT DEFAULT 'medium'"),
                             ("language", "ALTER TABLE users ADD COLUMN language TEXT DEFAULT 'auto'"),
                             ("ui_language", "ALTER TABLE users ADD COLUMN ui_language TEXT DEFAULT 'ar'"),
                             ("referred_by", "ALTER TABLE users ADD COLUMN referred_by INTEGER"),
                             ("last_chat_id", "ALTER TABLE users ADD COLUMN last_chat_id INTEGER"),
                             ("last_seen", "ALTER TABLE users ADD COLUMN last_seen TEXT"),
                             ("streak", "ALTER TABLE users ADD COLUMN streak INTEGER DEFAULT 0"),
                             ("best_streak", "ALTER TABLE users ADD COLUMN best_streak INTEGER DEFAULT 0"),
                             ("last_active", "ALTER TABLE users ADD COLUMN last_active TEXT"),
                             ("notify_optin", "ALTER TABLE users ADD COLUMN notify_optin INTEGER DEFAULT 0"),
                             ("last_reengaged", "ALTER TABLE users ADD COLUMN last_reengaged TEXT")]:
                try: c.execute(ddl)
                except Exception: pass
        try: os.chmod(DB_PATH, 0o600)
        except Exception: pass
    except Exception:
        log.exception("DB init failed; results/leaderboard/mistakes disabled")

def save_result(user_id, name, score, total, elapsed, mode, difficulty='medium'):
    try:
        with _db_lock, db() as c:
            c.execute("INSERT INTO results(user_id,name,score,total,pct,elapsed,mode,created,difficulty)"
                      " VALUES(?,?,?,?,?,?,?,?,?)",
                      (user_id, name, score, total, round(100*score/max(total,1)),
                       int(elapsed), mode, datetime.now(timezone.utc).isoformat(), difficulty))
    except Exception:
        log.exception("save_result failed")

def save_mistake(user_id, name, q, chosen):
    try:
        with _db_lock, db() as c:
            c.execute("INSERT INTO mistakes(user_id,name,question,options,correct,chosen,explanation,created)"
                      " VALUES(?,?,?,?,?,?,?,?)",
                      (user_id, name, q.text, json.dumps(q.options, ensure_ascii=False),
                       q.correct, chosen, q.explanation,
                       datetime.now(timezone.utc).isoformat()))
            # keep only latest 100 mistakes per user
            c.execute("DELETE FROM mistakes WHERE user_id=? AND id NOT IN"
                      " (SELECT id FROM mistakes WHERE user_id=? ORDER BY id DESC LIMIT 100)",
                      (user_id, user_id))
    except Exception:
        log.exception("save_mistake failed")

def get_mistakes(user_id, limit=10):
    try:
        with _db_lock, db() as c:
            return c.execute("SELECT * FROM mistakes WHERE user_id=? ORDER BY id DESC LIMIT ?",
                             (user_id, limit)).fetchall()
    except Exception:
        log.exception("get_mistakes failed"); return []

def delete_mistake(mid, user_id=None):
    try:
        with _db_lock, db() as c:
            if user_id is None:
                c.execute("DELETE FROM mistakes WHERE id=?", (mid,))
            else:  # ownership check: never delete another user's mistake
                c.execute("DELETE FROM mistakes WHERE id=? AND user_id=?", (mid, user_id))
    except Exception:
        log.exception("delete_mistake failed")

def clear_mistakes(user_id):
    try:
        with _db_lock, db() as c:
            c.execute("DELETE FROM mistakes WHERE user_id=?", (user_id,))
    except Exception:
        log.exception("clear_mistakes failed")


# ---------- wallet / credits / limits ----------
def _now(): return datetime.now(timezone.utc).isoformat()
def ensure_user(user_id, name=""):
    """Create user with one-time FREE_TOKENS welcome credit. Returns balance."""
    try:
        with _db_lock, db() as c:
            row = c.execute("SELECT balance FROM users WHERE user_id=?", (user_id,)).fetchone()
            if row is None:
                c.execute("INSERT INTO users(user_id,name,balance,created) VALUES(?,?,?,?)",
                          (user_id, name, FREE_TOKENS, _now()))
                c.execute("INSERT INTO ledger(user_id,delta,reason,created) VALUES(?,?,?,?)",
                          (user_id, FREE_TOKENS, "welcome_free", _now()))
                return FREE_TOKENS
            if name: c.execute("UPDATE users SET name=? WHERE user_id=?", (name, user_id))
            return row["balance"]
    except Exception:
        log.exception("ensure_user failed"); return 0

def get_balance(user_id, name=""): return ensure_user(user_id, name)

def user_exists(user_id):
    try:
        with _db_lock, db() as c:
            return c.execute("SELECT 1 FROM users WHERE user_id=?", (user_id,)).fetchone() is not None
    except Exception:
        return False

def charge(user_id, name, cost, kind):
    """Atomically deduct cost if affordable. Returns (ok, balance_after_or_current)."""
    ensure_user(user_id, name)
    if cost <= 0: return True, get_balance(user_id)
    try:
        with _db_lock, db() as c:
            cur = c.execute("UPDATE users SET balance=balance-?, total_spent=total_spent+?"
                            " WHERE user_id=? AND balance>=?", (cost, cost, user_id, cost))
            bal = c.execute("SELECT balance FROM users WHERE user_id=?", (user_id,)).fetchone()["balance"]
            if cur.rowcount == 0: return False, bal
            c.execute("INSERT INTO ledger(user_id,delta,reason,created) VALUES(?,?,?,?)",
                      (user_id, -cost, kind, _now()))
            c.execute("INSERT INTO usage(user_id,kind,cost,created) VALUES(?,?,?,?)",
                      (user_id, kind, cost, _now()))
            return True, bal
    except Exception:
        log.exception("charge failed"); return False, get_balance(user_id)

def refund(user_id, cost, kind):
    if cost <= 0: return
    try:
        with _db_lock, db() as c:
            c.execute("UPDATE users SET balance=balance+?, total_spent=MAX(total_spent-?,0) WHERE user_id=?",
                      (cost, cost, user_id))
            c.execute("INSERT INTO ledger(user_id,delta,reason,created) VALUES(?,?,?,?)",
                      (user_id, cost, "refund:"+kind, _now()))
    except Exception: log.exception("refund failed")

def grant_tokens(user_id, amount, reason="admin_grant"):
    amount = int(amount)
    if not (1 <= amount <= MAX_GRANT_TOKENS):
        raise ValueError("grant amount out of range")
    ensure_user(user_id)
    with _db_lock, db() as c:
        c.execute("UPDATE users SET balance=balance+? WHERE user_id=?", (amount, user_id))
        c.execute("INSERT INTO ledger(user_id,delta,reason,created) VALUES(?,?,?,?)",
                  (user_id, amount, reason, _now()))
        return c.execute("SELECT balance FROM users WHERE user_id=?", (user_id,)).fetchone()["balance"]

def claim_referral(new_user_id, name, referrer_id):
    """First-touch referral for a BRAND-NEW user only. Returns dict or None.
    Anti-abuse: no self-referral, referrer must already exist & not be blocked,
    one referral per new user (UNIQUE), referrer reward capped daily + lifetime."""
    if not referrer_id or referrer_id == new_user_id or referrer_id in BLOCKED_USERS:
        return None
    try:
        with _db_lock, db() as c:
            if c.execute("SELECT 1 FROM users WHERE user_id=?", (new_user_id,)).fetchone():
                return None  # existing user: no referral farming
            if not c.execute("SELECT 1 FROM users WHERE user_id=?", (referrer_id,)).fetchone():
                return None  # unknown referrer
            balance = FREE_TOKENS + REFERRAL_BONUS
            c.execute("INSERT INTO users(user_id,name,balance,referred_by,created) VALUES(?,?,?,?,?)",
                      (new_user_id, name, balance, referrer_id, _now()))
            c.execute("INSERT INTO ledger(user_id,delta,reason,created) VALUES(?,?,?,?)",
                      (new_user_id, FREE_TOKENS, "welcome_free", _now()))
            c.execute("INSERT INTO ledger(user_id,delta,reason,created) VALUES(?,?,?,?)",
                      (new_user_id, REFERRAL_BONUS, "referral_bonus", _now()))
            lifetime = c.execute("SELECT COUNT(*) n FROM referrals WHERE referrer_id=? AND rewarded=1",
                                 (referrer_id,)).fetchone()["n"]
            today = c.execute("SELECT COUNT(*) n FROM referrals WHERE referrer_id=? AND rewarded=1"
                              " AND created>=date('now')", (referrer_id,)).fetchone()["n"]
            rewarded = 1 if (lifetime < REFERRAL_MAX and today < REFERRAL_DAILY_MAX) else 0
            c.execute("INSERT INTO referrals(referrer_id,referred_id,rewarded,created) VALUES(?,?,?,?)",
                      (referrer_id, new_user_id, rewarded, _now()))
            if rewarded:
                c.execute("UPDATE users SET balance=balance+? WHERE user_id=?",
                          (REFERRAL_REWARD, referrer_id))
                c.execute("INSERT INTO ledger(user_id,delta,reason,created) VALUES(?,?,?,?)",
                          (referrer_id, REFERRAL_REWARD, "referral_reward", _now()))
            return {"bonus": REFERRAL_BONUS, "balance": balance, "rewarded": bool(rewarded),
                    "referrer_id": referrer_id}
    except Exception:
        log.exception("claim_referral failed"); return None

def referral_stats(user_id):
    ensure_user(user_id)
    try:
        with _db_lock, db() as c:
            r = c.execute("SELECT COUNT(*) invited, SUM(rewarded) rewarded FROM referrals"
                          " WHERE referrer_id=?", (user_id,)).fetchone()
            today = c.execute("SELECT COUNT(*) n FROM referrals WHERE referrer_id=? AND rewarded=1"
                              " AND created>=date('now')", (user_id,)).fetchone()["n"]
            invited, rewarded = r["invited"] or 0, r["rewarded"] or 0
            return {"invited": invited, "rewarded": rewarded, "today": today,
                    "earned": rewarded * REFERRAL_REWARD,
                    "remaining": max(0, REFERRAL_MAX - rewarded)}
    except Exception:
        return {"invited": 0, "rewarded": 0, "today": 0, "earned": 0, "remaining": REFERRAL_MAX}

def local_now():
    return datetime.now(timezone.utc) + timedelta(hours=REMINDER_TZ_OFFSET)

def touch_user(user_id, name="", chat_id=None):
    ensure_user(user_id, name)
    try:
        with _db_lock, db() as c:
            if chat_id:
                c.execute("UPDATE users SET last_chat_id=?, last_seen=? WHERE user_id=?",
                          (chat_id, _now(), user_id))
            else:
                c.execute("UPDATE users SET last_seen=? WHERE user_id=?", (_now(), user_id))
    except Exception: log.exception("touch_user failed")

def update_streak(user_id, name=""):
    """Mark study activity today (local tz). Returns (streak, best_streak, is_new_day)."""
    ensure_user(user_id, name)
    today = local_now().date()
    try:
        with _db_lock, db() as c:
            r = c.execute("SELECT streak,best_streak,last_active FROM users WHERE user_id=?",
                          (user_id,)).fetchone()
            streak, best, last = (r["streak"] or 0), (r["best_streak"] or 0), r["last_active"]
            if last == today.isoformat():
                return streak, best, False
            streak = streak + 1 if last == (today - timedelta(days=1)).isoformat() else 1
            best = max(best, streak)
            c.execute("UPDATE users SET streak=?,best_streak=?,last_active=?,last_seen=? WHERE user_id=?",
                      (streak, best, today.isoformat(), _now(), user_id))
            return streak, best, True
    except Exception:
        log.exception("update_streak failed"); return 0, 0, False

def streak_info(user_id):
    ensure_user(user_id)
    try:
        with _db_lock, db() as c:
            r = c.execute("SELECT streak,best_streak,last_active FROM users WHERE user_id=?",
                          (user_id,)).fetchone()
            agg = c.execute("SELECT COUNT(*) n, SUM(score) pts, MAX(pct) best,"
                            " SUM(CASE WHEN pct=100 THEN 1 ELSE 0 END) perfect,"
                            " SUM(CASE WHEN mode='exam' AND pct>=? THEN 1 ELSE 0 END) exam_pass"
                            " FROM results WHERE user_id=?", (EXAM_PASS_PCT, user_id)).fetchone()
            return {"streak": r["streak"] or 0, "best_streak": r["best_streak"] or 0,
                    "last_active": r["last_active"], "quizzes": agg["n"] or 0,
                    "points": agg["pts"] or 0, "best_pct": agg["best"] or 0,
                    "perfect": agg["perfect"] or 0, "exam_pass": agg["exam_pass"] or 0}
    except Exception:
        return {"streak":0,"best_streak":0,"last_active":None,"quizzes":0,"points":0,
                "best_pct":0,"perfect":0,"exam_pass":0}

def badges_for(info):
    earned, locked = [], []
    def add(cond, label):
        (earned if cond else locked).append(label)
    add(info["quizzes"] >= 1, "🌱 أول اختبار")
    add(info["quizzes"] >= 10, "📚 10 اختبارات")
    add(info["quizzes"] >= 50, "🎓 50 اختبارًا")
    add(info["best_streak"] >= 3, "🔥 سلسلة 3 أيام")
    add(info["best_streak"] >= 7, "🔥🔥 سلسلة 7 أيام")
    add(info["best_streak"] >= 30, "👑 سلسلة 30 يومًا")
    add(info["points"] >= 100, "⭐ 100 نقطة")
    add(info["points"] >= 500, "💎 500 نقطة")
    add(info["perfect"] >= 1, "🏆 نتيجة كاملة 100%")
    add(info["exam_pass"] >= 1, "🎓 اجتياز امتحان")
    return earned, locked

def serialize_questions(qs):
    return [{"text": q.text, "options": list(q.options), "correct": q.correct,
             "explanation": q.explanation, "kind": getattr(q, "kind", "mcq")} for q in qs]

def deserialize_questions(data):
    if isinstance(data, str): data = json.loads(data)
    return [Question(d["text"], list(d["options"]), int(d["correct"]),
                     d.get("explanation", ""), kind=d.get("kind", "mcq")) for d in data]

def generations_today(user_id):
    try:
        with _db_lock, db() as c:
            return c.execute("SELECT COUNT(*) n FROM usage WHERE user_id=? AND created>=date('now')",
                             (user_id,)).fetchone()["n"]
    except Exception: return 0

def get_difficulty(user_id):
    ensure_user(user_id)
    try:
        with _db_lock, db() as c:
            r = c.execute("SELECT difficulty FROM users WHERE user_id=?", (user_id,)).fetchone()
            return r["difficulty"] if r and r["difficulty"] in DIFFICULTIES else "medium"
    except Exception: return "medium"

def set_difficulty(user_id, diff):
    ensure_user(user_id)
    with _db_lock, db() as c:
        c.execute("UPDATE users SET difficulty=? WHERE user_id=?", (diff, user_id))

def get_language(user_id):
    """Stored question-language preference: auto | ar | en."""
    ensure_user(user_id)
    try:
        with _db_lock, db() as c:
            r = c.execute("SELECT language FROM users WHERE user_id=?", (user_id,)).fetchone()
            return r["language"] if r and r["language"] in LANGUAGES else "auto"
    except Exception: return "auto"

def set_language(user_id, lang):
    ensure_user(user_id)
    with _db_lock, db() as c:
        c.execute("UPDATE users SET language=? WHERE user_id=?", (lang, user_id))

def get_ui_language(user_id):
    """Stored bot-interface language: ar | en (separate from question language)."""
    if not user_id:
        return "ar"
    ensure_user(user_id)
    try:
        with _db_lock, db() as c:
            r = c.execute("SELECT ui_language FROM users WHERE user_id=?", (user_id,)).fetchone()
            return r["ui_language"] if r and r["ui_language"] in UI_LANGUAGES else "ar"
    except Exception:
        return "ar"

def set_ui_language(user_id, lang):
    ensure_user(user_id)
    with _db_lock, db() as c:
        c.execute("UPDATE users SET ui_language=? WHERE user_id=?", (lang, user_id))

def ui_lang(user_id):
    return get_ui_language(user_id)

def pricing_text(ui="ar"):
    """Clear size-based token pricing shown before upload / in balance."""
    if ui == "en":
        return (f"🪙 Pricing: question/card {COST_PER_QUESTION} token • summary {COST_SUMMARY} • "
                f"image +{COST_IMAGE_EXTRA}. First {INCLUDED_TEXT_CHARS:,} characters, "
                f"{INCLUDED_PDF_PAGES} PDF pages and {INCLUDED_FILE_MB:g} MB file size have no size fee; "
                f"after that +{COST_TEXT_BLOCK} per started {TEXT_BLOCK_CHARS:,} characters, "
                f"+{COST_PDF_PAGE_BLOCK} per started {PDF_PAGE_BLOCK} pages, "
                f"+{COST_FILE_BLOCK} per started {FILE_BLOCK_MB:g} MB, and image "
                f"+{COST_IMAGE_BLOCK} per started {IMAGE_BLOCK_MB:g} MB over {INCLUDED_IMAGE_MB:g} MB. "
                "Exam size fee is doubled (content is processed twice).")
    return (f"🪙 التسعير: سؤال/بطاقة {COST_PER_QUESTION} توكن • ملخص {COST_SUMMARY} • صورة +{COST_IMAGE_EXTRA}. "
            f"أول {INCLUDED_TEXT_CHARS:,} حرف و{INCLUDED_PDF_PAGES} صفحات PDF و{INCLUDED_FILE_MB:g} ميجا بدون رسم حجم؛ "
            f"بعدها +{COST_TEXT_BLOCK} لكل {TEXT_BLOCK_CHARS:,} حرف تبدأ، "
            f"+{COST_PDF_PAGE_BLOCK} لكل {PDF_PAGE_BLOCK} صفحات تبدأ، "
            f"+{COST_FILE_BLOCK} لكل {FILE_BLOCK_MB:g} ميجا تبدأ، والصورة +{COST_IMAGE_BLOCK} "
            f"لكل {IMAGE_BLOCK_MB:g} ميجا فوق {INCLUDED_IMAGE_MB:g} ميجا. رسم حجم الامتحان مضاعف (يُعالج المحتوى مرتين).")

def cooldown_text(ui="ar"):
    """Per-user wait between generation requests, shown in help (anti-spam)."""
    if not COOLDOWN_SECONDS:
        return ""
    if ui == "en":
        return (f"⏳ Please wait {COOLDOWN_SECONDS} seconds between generation "
                "requests (anti-spam). If you send sooner, the bot will tell "
                "you exactly how many seconds are left. Daily cap: "
                f"{FREE_DAILY_GENERATIONS} generations/day free, "
                f"{PAID_DAILY_GENERATIONS}/day after buying tokens.")
    return (f"⏳ انتظر {COOLDOWN_SECONDS} ثانية بين كل طلب توليد وآخر (لمنع السبام). "
            "إذا أرسلت قبلها، بيقول لك البوت كم ثانية باقية بالضبط. "
            f"والحد اليومي: {FREE_DAILY_GENERATIONS} عمليات توليد/يوم مجانًا، "
            f"و{PAID_DAILY_GENERATIONS}/يوم بعد شراء توكنز.")

def limits_text(ui="ar"):
    """Absolute caps + size pricing, shown before upload (env-configurable)."""
    if ui == "en":
        return (f"📏 Max: PDF {MAX_PDF_MB:g} MB / {MAX_PDF_PAGES} pages • "
                f"text {MAX_TEXT_CHARS:,} characters • image {MAX_IMAGE_MB:g} MB. "
                "Bigger content costs more tokens, up to these caps.\n" + pricing_text(ui))
    return (f"📏 الحد الأقصى: PDF {MAX_PDF_MB:g} ميجا / {MAX_PDF_PAGES} صفحة • "
            f"نص {MAX_TEXT_CHARS:,} حرف • صورة {MAX_IMAGE_MB:g} ميجا. "
            "المحتوى الأكبر يكلف توكنز أكثر حتى هذه الحدود.\n" + pricing_text(ui))

def _blocks_over(amount, included, block):
    """Started blocks beyond the included amount (0 when within it)."""
    return math.ceil(max(0.0, float(amount or 0) - float(included)) / float(block)) if amount else 0

def content_cost_breakdown(text_chars=0, pdf_pages=0, file_mb=0, image_mb=0,
                           include_processing=True):
    """Size surcharge breakdown. Processing fees (pages/file/image size) are
    charged only for fresh uploads, not when reusing already-read content."""
    text_fee = _blocks_over(text_chars, INCLUDED_TEXT_CHARS, TEXT_BLOCK_CHARS) * COST_TEXT_BLOCK
    pages_fee = file_fee = image_fee = 0
    if include_processing:
        pages_fee = _blocks_over(pdf_pages, INCLUDED_PDF_PAGES, PDF_PAGE_BLOCK) * COST_PDF_PAGE_BLOCK
        file_fee = _blocks_over(file_mb, INCLUDED_FILE_MB, FILE_BLOCK_MB) * COST_FILE_BLOCK
        image_fee = _blocks_over(image_mb, INCLUDED_IMAGE_MB, IMAGE_BLOCK_MB) * COST_IMAGE_BLOCK
    return {"text_fee": text_fee, "pages_fee": pages_fee, "file_fee": file_fee,
            "image_fee": image_fee,
            "total": text_fee + pages_fee + file_fee + image_fee}

def generation_limit(user_id):
    """Daily generation cap: paying users get the higher limit."""
    bought = 0
    try:
        with _db_lock, db() as c:
            row = c.execute("SELECT total_bought FROM users WHERE user_id=?", (user_id,)).fetchone()
            bought = row[0] if row else 0
    except Exception:
        pass
    return PAID_DAILY_GENERATIONS if bought > 0 else FREE_DAILY_GENERATIONS

def detect_language(text):
    """'ar' if Arabic letters dominate, else 'en'."""
    ar = len(re.findall(r"[؀-ۿ]", text or ""))
    en = len(re.findall(r"[A-Za-z]", text or ""))
    return "ar" if ar >= en and ar > 0 else "en"

def resolve_language(pref, text):
    """Effective question language: explicit pref wins, auto follows the text."""
    return pref if pref in ("ar", "en") else detect_language(text)

def cost_for(mode, count, is_image=False, content_fee=0):
    base = count * (COST_PER_CARD if mode == "cards" else COST_PER_QUESTION)
    # Exam runs generation twice (MCQ + true/false), so its size fee doubles.
    size_fee = content_fee * (2 if mode == "exam" else 1)
    return base + (COST_IMAGE_EXTRA if is_image else 0) + size_fee

def cost_breakdown_text(mode, count, is_image, breakdown, ui="ar"):
    base = count * (COST_PER_CARD if mode == "cards" else COST_PER_QUESTION)
    size_fee = breakdown["total"] * (2 if mode == "exam" else 1)
    if ui == "en":
        parts = [f"base {base}"]
        if is_image: parts.append(f"image +{COST_IMAGE_EXTRA}")
        if size_fee: parts.append(f"size +{size_fee}")
        return " + ".join(parts)
    parts = [f"الأساسي {base}"]
    if is_image: parts.append(f"الصورة +{COST_IMAGE_EXTRA}")
    if size_fee: parts.append(f"الحجم +{size_fee}")
    return " + ".join(parts)

# ---------- models / sessions ----------
@dataclass
class Question:
    text: str
    options: list
    correct: int
    explanation: str = ""
    mistake_id: int = 0
    kind: str = "mcq"               # mcq | tf

@dataclass
class Card:
    front: str
    back: str

@dataclass
class Session:
    questions: list = field(default_factory=list)
    idx: int = 0
    score: int = 0
    answered: bool = False
    started: float = field(default_factory=time.time)
    per_q_seconds: int = 0          # 0 = untimed
    mode: str = "quiz"              # quiz | timed | truefalse | exam | mistakes
    message_id: int = 0
    timer_task: object = None
    mistakes: list = field(default_factory=list)  # (question, chosen)
    difficulty: str = "medium"
    language: str = "ar"
    exam: bool = False              # no instant correction; report at end
    total_seconds: int = 0          # exam overall time limit
    answers: list = field(default_factory=list)  # exam: chosen index or -1
    exam_task: object = None
    finished: bool = False
    name: str = ""
    challenge_code: str = ""
    creator_id: int = 0
    creator_name: str = ""
    creator_score: int = -1

@dataclass
class Deck:
    cards: list = field(default_factory=list)
    idx: int = 0
    known: int = 0
    unknown: list = field(default_factory=list)
    flipped: bool = False

SESSIONS: dict[tuple[int,int], Session] = {}
DECKS: dict[tuple[int,int], Deck] = {}

# ---------- extraction: PDF / image OCR / vision ----------
def extract_pdf_meta(data: bytes):
    """Return (text, page_count); page count feeds size pricing."""
    if not data[:1024].lstrip().startswith(b"%PDF-"):
        raise ValueError("⚠️ هذا الملف مو PDF سليم. أرسل ملف PDF صحيح.")
    from PyPDF2 import PdfReader
    reader = PdfReader(io.BytesIO(data))
    if len(reader.pages) > MAX_PDF_PAGES:
        raise ValueError(
            f"⚠️ ملف الـPDF فيه {len(reader.pages)} صفحة، والحد الأقصى {MAX_PDF_PAGES} صفحة.\n"
            f"قسّم الملف أو أرسل الجزء المطلوب بس (حتى {MAX_PDF_PAGES} صفحة و{MAX_PDF_MB:g} ميجا).")
    parts, total = [], 0
    for page in reader.pages:
        chunk = page.extract_text() or ""
        total += len(chunk) + 1
        if total > MAX_TEXT_CHARS:
            raise ValueError(
                f"⚠️ نص الـPDF أكبر من الحد الأقصى ({MAX_TEXT_CHARS:,} حرف). "
                "ما خصمنا شيئًا. قسّم الملف لأجزاء أصغر.")
        parts.append(chunk)
    return "\n".join(parts), len(reader.pages)

def extract_pdf(data: bytes) -> str:
    return extract_pdf_meta(data)[0]

def ocr_image(data: bytes) -> str:
    """Tesseract OCR (Arabic+English). Needs tesseract binary (in Dockerfile)."""
    try:
        import pytesseract
        from PIL import Image, ImageOps
        Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
        img = Image.open(io.BytesIO(data))
        if img.width * img.height > MAX_IMAGE_PIXELS:
            log.warning("image rejected: too many pixels")
            return ""
        img = img.convert("L")
        if max(img.size) > 2600:  # huge photos: OCR speed, negligible accuracy loss
            img.thumbnail((2600, 2600))
        if max(img.size) < 1600:  # upscale small images for OCR accuracy
            scale = 1600 / max(img.size)
            img = img.resize((int(img.width*scale), int(img.height*scale)))
        img = ImageOps.autocontrast(img)
        try:
            text = pytesseract.image_to_string(img, lang="ara+eng")
        except Exception:
            text = pytesseract.image_to_string(img)  # ara data missing -> default
        return (text or "").strip()[:MAX_TEXT_CHARS]
    except Exception as e:
        log.warning("OCR failed: %s", redact(e))
        return ""

def _gemini_parts(content):
    """OpenAI-style message content -> Gemini parts (text + inline images)."""
    if isinstance(content, str):
        return [{"text": content}]
    parts = []
    for item in content or []:
        if not isinstance(item, dict):
            parts.append({"text": str(item)})
        elif item.get("type") == "text":
            parts.append({"text": item.get("text", "")})
        elif item.get("type") == "image_url":
            url = (item.get("image_url") or {}).get("url", "")
            m = re.match(r"data:([^;]+);base64,(.*)", url, re.S)
            if m:
                parts.append({"inline_data": {"mime_type": m.group(1), "data": m.group(2)}})
            elif url:
                parts.append({"text": f"[image: {url}]"})
    return parts or [{"text": ""}]

_gen_cache = OrderedDict()
_gen_cache_lock = threading.Lock()
def _cache_get(key):
    with _gen_cache_lock:
        v = _gen_cache.get(key)
        if v is not None:
            _gen_cache.move_to_end(key)
            return copy.deepcopy(v)
    return None
def _cache_put(key, value):
    if not value: return
    with _gen_cache_lock:
        _gen_cache[key] = copy.deepcopy(value)
        _gen_cache.move_to_end(key)
        while len(_gen_cache) > 32:
            _gen_cache.popitem(last=False)
def _cache_key(kind, text, n, difficulty, language):
    h = hashlib.sha256(text.encode('utf-8', 'ignore')).hexdigest()
    return (kind, h, n, difficulty, language,
            os.getenv('GEMINI_MODEL','') if os.getenv('GEMINI_API_KEY') else os.getenv('OPENAI_MODEL',''))
def _representative_text(text, n):
    """Evenly sample a long document instead of sending all 60k chars for a
    few questions: same coverage (start/middle/end), far less LLM latency.
    Budget scales with question count so quality/coverage is preserved."""
    budget = max(9000, min(LLM_MAX_INPUT_CHARS, 1800 * max(1, n)))
    if len(text) <= budget:
        return text
    chunks = 6
    size = budget // chunks
    starts = [round(i * (len(text) - size) / (chunks - 1)) for i in range(chunks)]
    return "\n\n[...]\n\n".join(text[st:st+size] for st in starts)

def _gemini_chat(messages, timeout=60, json_mode=False, max_output_tokens=8192, thinking_budget=None):
    """Google Gemini generateContent REST (no SDK needed). Key in header,
    never in the URL. Model: GEMINI_MODEL (default gemini-2.5-flash)."""
    import urllib.request, urllib.parse
    key = os.getenv("GEMINI_API_KEY")
    model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip().removeprefix("models/")
    contents, system = [], []
    for msg in messages:
        role = msg.get("role", "user")
        if role == "system":
            system.extend(_gemini_parts(msg.get("content", "")))
        else:
            contents.append({"role": "model" if role == "assistant" else "user",
                             "parts": _gemini_parts(msg.get("content", ""))})
    gen = {"temperature": 0.4, "maxOutputTokens": max(512, min(8192, max_output_tokens))}
    if thinking_budget is not None:
        # Extraction is grounded in the supplied text; long hidden thinking
        # is the main latency on 2.5-flash and adds little quality here.
        gen["thinkingConfig"] = {"thinkingBudget": thinking_budget}
    body = {"contents": contents, "generationConfig": gen}
    if system:
        body["systemInstruction"] = {"parts": system}
    if json_mode:
        body["generationConfig"]["responseMimeType"] = "application/json"
    url = ("https://generativelanguage.googleapis.com/v1beta/models/"
           + urllib.parse.quote(model, safe="") + ":generateContent")
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(),
        headers={"x-goog-api-key": key, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.load(r)
    texts = []
    for cand in data.get("candidates") or []:
        for part in (cand.get("content") or {}).get("parts") or []:
            if part.get("text"):
                texts.append(part["text"])
    if not texts:
        raise RuntimeError("Gemini empty/blocked response")
    return "".join(texts)

def _openai_chat(messages, timeout=60):
    import urllib.request
    key = os.getenv("OPENAI_API_KEY")
    base = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    if not base.startswith("https://"):
        raise RuntimeError("OPENAI_BASE_URL must start with https://")
    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
    req = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps({"model": model, "temperature": 0.4, "messages": messages}).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)["choices"][0]["message"]["content"]

def llm_chat(messages, timeout=60, json_mode=False, max_output_tokens=8192, thinking_budget=None):
    """Gemini first (GEMINI_API_KEY), OpenAI-compatible fallback.
    Returns None when no key is set (callers then use extractive fallback)."""
    if os.getenv("GEMINI_API_KEY"):
        try:
            return _gemini_chat(messages, timeout=timeout, json_mode=json_mode,
                                max_output_tokens=max_output_tokens,
                                thinking_budget=thinking_budget)
        except Exception as e:
            if not os.getenv("OPENAI_API_KEY"):
                raise
            log.warning("Gemini failed, falling back to OpenAI: %s", redact(e))
    if os.getenv("OPENAI_API_KEY"):
        return _openai_chat(messages, timeout=timeout)
    return None

def llm_provider() -> str:
    if os.getenv("GEMINI_API_KEY"):
        return f"Gemini ({os.getenv('GEMINI_MODEL', 'gemini-2.5-flash')})"
    if os.getenv("OPENAI_API_KEY"):
        return f"OpenAI ({os.getenv('OPENAI_MODEL', 'gpt-4o-mini')})"
    return "بدون LLM (استخلاصي)"

def _shrink_image_for_vision(data: bytes, mime: str):
    """Cap vision upload at 2048px/JPEG q88: text stays readable, upload and
    vision latency drop a lot on phone photos. Falls back to original."""
    if len(data) <= 700_000:
        return data, mime
    try:
        from PIL import Image, ImageOps
        Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
        img = Image.open(io.BytesIO(data))
        if img.width * img.height > MAX_IMAGE_PIXELS:
            return data, mime
        img = ImageOps.exif_transpose(img).convert("RGB")
        img.thumbnail((2048, 2048))
        out = io.BytesIO(); img.save(out, "JPEG", quality=88, optimize=True)
        shrunk = out.getvalue()
        return (shrunk, "image/jpeg") if len(shrunk) < len(data) else (data, mime)
    except Exception:
        return data, mime

def vision_image_text(data: bytes, mime: str = "image/jpeg") -> str:
    """Optional vision LLM: transcribe image (incl. existing questions) verbatim."""
    if not (os.getenv("GEMINI_API_KEY") or os.getenv("OPENAI_API_KEY")):
        return ""
    try:
        data, mime = _shrink_image_for_vision(data, mime)
        b64 = base64.b64encode(data).decode()
        content = llm_chat([{"role": "user", "content": [
            {"type": "text", "text": "Transcribe ALL text in this scanned image verbatim, "
             "in its original language(s) — mixed Arabic/English stays mixed. "
             "Preserve structure: table rows/columns (use | between cells), "
             "vocabulary entries with part of speech and level, formulas and "
             "symbols, code indentation, dates, numbered steps, and questions "
             "with their options. Do not translate, summarize, or guess: mark "
             "genuinely illegible parts as [غير واضح]. Reply with the text only."},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}]}],
            timeout=90)
        return (content or "").strip()[:MAX_TEXT_CHARS]
    except Exception as e:
        log.warning("Vision failed, falling back to OCR: %s", redact(e))
        return ""

def valid_image_signature(data: bytes) -> bool:
    return (data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n"
            or data[:6] in (b"GIF87a", b"GIF89a")
            or (data[:4] == b"RIFF" and data[8:12] == b"WEBP"))

def extract_image_text(data: bytes, mime: str = "image/jpeg") -> str:
    if not valid_image_signature(data):
        return ""
    return vision_image_text(data, mime) or ocr_image(data)


# ---------- front matter / index / authors vs study content ----------
# A book's table of contents, back index, title/copyright page, dedication,
# acknowledgements, bibliography and author bylines are NOT study material:
# never generate questions from them (no "who wrote it / which page / what
# chapter comes after X"). Definitions, rules and ready questions ARE study
# material and must be kept even when they look like short labelled lines.
_SKIP_HEADING_RE = re.compile(
    r"^(?:فهرس(?:\s+المحتويات|\s+الموضوعات)?|المحتويات|محتويات\s+الكتاب|"
    r"قائمة\s+المحتويات|الفهرس|كشاف|دليل\s+المحتويات|"
    r"table\s+of\s+contents|contents|index|"
    r"المراجع|المصادر(?:\s+والمراجع)?|قائمة\s+(?:المراجع|المصادر)|"
    r"bibliography|references|works\s+cited|"
    r"حقوق\s+(?:النشر|الطبع)|جميع\s+الحقوق\s+محفوظة|copyright|"
    r"إهداء|الاهداء|dedication|شكر\s+وتقدير|كلمة\s+شكر|acknowledge?ments?|"
    r"عن\s+المؤلف(?:ة)?|نبذة\s+عن\s+المؤلف(?:ة)?|سيرة\s+المؤلف(?:ة)?|"
    r"about\s+the\s+authors?|author\s+biograph(?:y|ies)|"
    r"قائمة\s+(?:الجداول|الأشكال|الصور|الخرائط)|"
    r"list\s+of\s+(?:tables|figures|illustrations)|"
    r"بيانات\s+(?:النشر|الفهرسة)|صفحة\s+العنوان|title\s+page)"
    r"\s*[:：.]?\s*$", re.I)
# A heading that ends a skipped section and starts real content again.
_CONTENT_HEADING_RE = re.compile(
    r"^(?:الفصل|الباب|الوحدة|الدرس|المحاضرة|المقدمة|التمهيد|"
    r"تعريفات?|مصطلحات|القواعد|قواعد|أسئلة|تدريبات|تمارين|"
    r"chapter|unit|lesson|lecture|introduction|definitions?|glossary|"
    r"rules?|grammar|questions?|exercises?)\b[^\n]{0,80}$", re.I)
_AUTHOR_LINE_RE = re.compile(
    r"^(?:تأليف|المؤلف(?:ون|ة)?|مؤلف(?:ون)?|إعداد|اعداد|تحقيق|ترجمة|مراجعة|"
    r"إشراف|اشراف|تقديم|بقلم|كتب(?:ه|تها)?|author(?:s)?|by|edited\s+by|"
    r"written\s+by|prepared\s+by|translated\s+by)\s*[:：\-–—]?\s*\S[^\n]{0,90}$", re.I)
_PUBLISH_LINE_RE = re.compile(
    r"^(?:دار\s+النشر|الناشر|الطبعة|رقم\s+الإيداع|ردمك|isbn|issn|doi|"
    r"publisher|published\s+by|edition|printing|all\s+rights\s+reserved|"
    r"جميع\s+الحقوق\s+محفوظة|حقوق\s+الطبع\s+والنشر|©|"
    r"طُبع|طبع\s+في|printed\s+in)\b[^\n]{0,110}$", re.I)
# TOC entry: title + dot leaders / dash + page number, or chapter/unit label
# + page number. Definitions ("المصطلح: شرح طويل...") have no trailing page
# number and are kept; ready questions end with ?/options and are kept.
_TOC_LINE_RE = re.compile(
    r"^(?:(?:الفصل|الباب|الوحدة|الدرس|المبحث|المطلب|chapter|unit|lesson|part|section)"
    r"\s+(?:\d+|[٠-٩]+|الأول|الثاني|الثالث|الرابع|الخامس|السادس|السابع|الثامن|التاسع|العاشر|"
    r"one|two|three|four|five|six|seven|eight|nine|ten)\b[^\n]{0,90}?"
    r"(?:\.{2,}|…|\s{2,}|[-–—])?\s*(?:\d{1,4}|[٠-٩]{1,4})\s*$"
    r"|[^\n؟?]{2,90}?(?:\.{2,}|…{1,}|·{2,}|_{3,})\s*(?:\d{1,4}|[٠-٩]{1,4})\s*)$", re.I)
# Back-index entry: term + page numbers only ("الخلية، 12، 45" / "cell 12, 45").
_INDEX_LINE_RE = re.compile(
    r"^[^\n:：؟?]{1,45}?[،,]?\s+(?:\d{1,4}|[٠-٩]{1,4})"
    r"(?:\s*[-–—,،]\s*(?:\d{1,4}|[٠-٩]{1,4}))*\s*$")
# Bibliography entry: author-ish start + year / publisher cues.
_REFERENCE_LINE_RE = re.compile(
    r"^[^\n]{3,120}\((?:1[0-9]{3}|20[0-9]{2})\)[^\n]{0,120}$")
_STUDY_LINE_RE = re.compile(
    r"(?:[؟?]|^(?:تعريف|القاعدة|قاعدة|ملاحظة|تنبيه|مثال|سؤال|جواب|إجابة|"
    r"definition|rule|note|example|question|answer)\b|"
    r"[:：]\s*\S+(?:\s+\S+){4,})", re.I)

def strip_non_study_material(text):
    """Remove TOC/index/front-matter/author/bibliography lines and sections,
    keeping definitions, rules, questions and body text. Idempotent. If the
    whole input is only such material, returns '' so generation fails and
    tokens are refunded instead of quizzing the index."""
    lines = (text or "").splitlines()
    out, skipping = [], False
    for raw in lines:
        line = raw.strip()
        if not line:
            if not skipping:
                out.append(raw)
            continue
        if _SKIP_HEADING_RE.match(line):
            skipping = True
            continue
        if skipping:
            # A real content heading, a definition/rule/question line, or a
            # long prose sentence ends the skipped section. Short TOC/index/
            # reference lines keep it going.
            if (_CONTENT_HEADING_RE.match(line) and not _TOC_LINE_RE.match(line)) \
                    or _STUDY_LINE_RE.search(line) and len(line.split()) >= 6 \
                    or len(line) > 160:
                skipping = False
            else:
                continue
        if _AUTHOR_LINE_RE.match(line) or _PUBLISH_LINE_RE.match(line):
            continue
        if _TOC_LINE_RE.match(line) and not _STUDY_LINE_RE.search(line):
            continue
        if _INDEX_LINE_RE.match(line) and len(line.split()) <= 6 \
                and not re.search(r"[:：=<>+*/×÷-]", line):
            continue
        if _REFERENCE_LINE_RE.match(line) and re.search(
                r"دار|نشر|مجلة|journal|press|publisher|university|جامعة", line, re.I):
            continue
        out.append(raw)
    cleaned = "\n".join(out).strip()
    # Only headings/short fragments left -> not study material.
    kept = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    substantive = [ln for ln in kept
                   if len(ln) >= 25 or _STUDY_LINE_RE.search(ln)
                   or re.match(r"^[^:：]{1,40}[:：]\s*\S", ln)]
    # A bare vocabulary/checklist is many short lines: that is content.
    return cleaned if substantive or len(kept) >= 8 else ""

# ---------- generation ----------
def _parse_json(content):
    content = re.sub(r"^```(?:json)?|```$", "", (content or "").strip(), flags=re.M)
    return json.loads(content)

def _lang_instruction(language):
    return {"ar": "in Arabic (Modern Standard Arabic), translating the content if needed",
            "en": "in English, translating the content if needed"}.get(
                language, "in the same language as the text")

# ---------- vocabulary lists (e.g. Oxford 3000) ----------
# A word list is NOT prose: many entries have no meaning in the file at all
# (just "abandon v. B2"), so the usual "only facts in the text" rule would
# make meaning questions impossible. Detect the list shape first, then ask
# the LLM for word-meaning questions using its lexical knowledge, with the
# list deciding WHICH words are tested.
_VOCAB_POS = (r"(?:n|v|adj|adv|prep|pron|det|conj|exclam|modal|aux|num|"
              r"noun|verb|adjective|adverb|preposition|pronoun|determiner|"
              r"conjunction|interjection)")
_VOCAB_LEVEL = r"(?:A1|A2|B1|B2|C1|C2)"
_VOCAB_EN_WORD = r"[A-Za-z][A-Za-z'’\-]*"
_VOCAB_AR_WORD = r"[؀-ۿ][؀-ۿً-ٰٟ]*"
_VOCAB_TITLE_WORDS = {
    "the", "word", "words", "vocabulary", "list", "lists", "oxford", "page",
    "contents", "content", "introduction", "appendix", "index", "level",
    "levels", "english", "arabic", "meaning", "meanings", "definition",
    "definitions", "part", "speech", "قائمة", "كلمات", "الكلمات", "مفردات",
    "المفردات", "معاني", "المعاني", "صفحة", "المحتويات", "مقدمة"}

def _clean_vocab_word(word):
    return re.sub(r"\s+", " ", (word or "").strip(" \t.,:;()[]{}\"'«»-–—")).strip()

def _parse_vocab_head(head):
    """'abandon (v.) B2' / 'ability n.' / 'take off phr v' -> (word,pos,level)."""
    head = re.sub(r"/[^/\n]{1,40}/", " ", head or "")  # phonetic transcription
    head = _clean_vocab_word(head)
    if not head:
        return None
    level = ""
    m = re.search(rf"\b({_VOCAB_LEVEL})\b\s*$", head, re.I)
    if m:
        level = m.group(1).upper(); head = _clean_vocab_word(head[:m.start()])
    pos = ""
    m = re.search(rf"\(?\b(phr\s*v|{_VOCAB_POS})\.?\)?\s*$", head, re.I)
    if m and len(head[:m.start()].strip()) >= 1:
        pos = m.group(1).lower().replace(" ", ""); head = _clean_vocab_word(head[:m.start()])
    # level may come before pos in some layouts: "abandon B2 v."
    if not level:
        m = re.search(rf"\b({_VOCAB_LEVEL})\b\s*$", head, re.I)
        if m:
            level = m.group(1).upper(); head = _clean_vocab_word(head[:m.start()])
    if not head or len(head.split()) > 3:
        return None
    if not (re.fullmatch(rf"{_VOCAB_EN_WORD}(?:\s+{_VOCAB_EN_WORD}){{0,2}}", head)
            or re.fullmatch(rf"{_VOCAB_AR_WORD}(?:\s+{_VOCAB_AR_WORD}){{0,2}}", head)):
        return None
    if all(w.lower() in _VOCAB_TITLE_WORDS for w in head.split()):
        return None
    return head, pos, level

def _parse_vocab_line(line):
    """One extracted line -> [(word, pos, level, meaning), ...] (maybe [])."""
    raw = (line or "").strip()
    if len(raw) < 2 or re.fullmatch(r"\d{1,4}", raw):
        return []
    raw = re.sub(r"^\s*(?:[-•*▪◦]\s*)?(?:\d{1,4}\s*[.)\-]\s*)?", "", raw).strip()
    if not raw:
        return []
    # Several entries flattened into one line by PDF columns:
    # "abandon v. B2 ability n. A2 able adj. A1 ..."
    inline = re.findall(
        rf"\b({_VOCAB_EN_WORD})\s+\(?({_VOCAB_POS})\.?\)?(?:\s+({_VOCAB_LEVEL}))?\b",
        raw, re.I)
    if len(inline) >= 3:
        out = []
        for word, pos, level in inline:
            if word.lower() not in _VOCAB_TITLE_WORDS:
                out.append((_clean_vocab_word(word), pos.lower(),
                            (level or "").upper(), ""))
        if len(out) >= 3:
            return out
    # Comma/semicolon separated word list on one line.
    if raw.count(",") + raw.count("،") + raw.count(";") >= 4:
        parts = [p.strip() for p in re.split(r"[,،;؛]", raw) if p.strip()]
        heads = [_parse_vocab_head(p) for p in parts]
        if len(parts) >= 5 and sum(1 for h in heads if h) >= max(5, len(parts) - 1):
            return [(h[0], h[1], h[2], "") for h in heads if h]
    # "word (pos) level - meaning" / "word: meaning" / tab-separated table.
    m = re.split(r"\t+|\s+[-–—:=|]\s+|:\s+", raw, maxsplit=1)
    if len(m) == 2 and m[1].strip():
        head = _parse_vocab_head(m[0])
        if head:
            return [(head[0], head[1], head[2], m[1].strip(" ."))]
    # "abandon v. يترك" (English head, Arabic meaning, no separator) and reverse.
    m = re.match(rf"^({_VOCAB_EN_WORD}(?:\s+{_VOCAB_EN_WORD}){{0,2}}"
                 rf"(?:\s+\(?{_VOCAB_POS}\.?\)?)?(?:\s+{_VOCAB_LEVEL})?)\s+"
                 rf"([؀-ۿ].{{1,80}})$", raw, re.I)
    if m:
        head = _parse_vocab_head(m.group(1))
        if head:
            return [(head[0], head[1], head[2], m.group(2).strip(" ."))]
    m = re.match(rf"^({_VOCAB_AR_WORD}(?:\s+{_VOCAB_AR_WORD}){{0,2}})\s+"
                 rf"([A-Za-z].{{1,80}})$", raw)
    if m and len(m.group(2).split()) <= 8:
        head = _parse_vocab_head(m.group(1))
        if head:
            return [(head[0], head[1], head[2], m.group(2).strip(" ."))]
    # Bare entry: "abandon v. B2", "ability n.", or just "abandon".
    head = _parse_vocab_head(raw)
    if head and (head[1] or head[2] or len(raw.split()) <= 3):
        return [(head[0], head[1], head[2], "")]
    return []

def _vocab_info(text):
    """(entries, matched_ratio). Entries deduped, order preserved."""
    entries, seen = [], set()
    substantive = matched = 0
    for line in (text or "").splitlines():
        if len(line.strip()) < 3 or re.fullmatch(r"\s*\d{1,4}\s*", line):
            continue
        substantive += 1
        found = _parse_vocab_line(line)
        if found:
            matched += 1
            for entry in found:
                key = entry[0].lower()
                if key not in seen:
                    seen.add(key); entries.append(entry)
    ratio = matched / substantive if substantive else 0.0
    return entries, ratio

def vocab_entries(text):
    return _vocab_info(text)[0]

def is_vocabulary_list(text, entries=None, ratio=None):
    if entries is None or ratio is None:
        entries, ratio = _vocab_info(text)
    if len(entries) < 8:
        return False
    title_hint = bool(re.search(
        r"oxford\s*3000|word\s*list|vocabulary|قائمة\s*(?:الكلمات|المفردات)|"
        r"أهم\s*\d+\s*كلمة", text or "", re.I))
    return (ratio >= 0.35 or (title_hint and ratio >= 0.2)
            or (len(entries) >= 50 and ratio >= 0.25))

def _vocab_meaning_language(language, entries):
    """Language for meanings/options. Explicit setting wins; auto means the
    learner's other language (English words -> Arabic meanings by default,
    since this bot's audience is Arabic-speaking; begin_content passes the
    UI language explicitly when it knows it)."""
    if language in ("ar", "en"):
        return language
    english = sum(1 for e in entries if re.match(r"[A-Za-z]", e[0]))
    return "ar" if english >= len(entries) / 2 else "en"

def _vocab_sample(entries, n, difficulty='medium'):
    """Random subset to test from (so repeat quizzes cover new words),
    preferring CEFR levels that fit the difficulty when levels are present."""
    preferred = {"easy": {"A1", "A2"}, "medium": {"A2", "B1", "B2"},
                 "hard": {"B2", "C1", "C2"}}.get(difficulty, set())
    rank = {"A1": 1, "A2": 2, "B1": 3, "B2": 4, "C1": 5, "C2": 6}
    target = {"easy": 1.5, "medium": 3.0, "hard": 5.0}.get(difficulty, 3.0)
    pool = [e for e in entries if e[2] in preferred]
    size = min(len(entries), max(40, n * 6))
    if len(pool) >= size:
        chosen = random.sample(pool, size)
    elif len(pool) >= max(n * 2, 6):
        # Enough on-level words: test only from them, even if sample is small.
        chosen = list(pool); random.shuffle(chosen)
    else:
        # Supplement with the nearest levels, never the far end first.
        ordered = sorted(entries, key=lambda e: abs(rank.get(e[2], 3) - target))
        chosen = ordered[:size]; random.shuffle(chosen)
    lines = []
    for word, pos, level, meaning in chosen:
        tag = ", ".join(x for x in (pos, level) if x)
        line = f"- {word}" + (f" ({tag})" if tag else "")
        if meaning:
            line += f" — {meaning}"
        lines.append(line)
    return "\n".join(lines)

def _vocab_prompt(text, entries, n, difficulty, language, kind):
    meaning_lang = _vocab_meaning_language(language, entries)
    lang_name = "Arabic (Modern Standard Arabic)" if meaning_lang == "ar" else "English"
    sample = _vocab_sample(entries, n, difficulty)
    common = (
        "IMPORTANT: the content is a VOCABULARY WORD LIST (like Oxford 3000), "
        "not an article. The list decides WHICH words are tested; most entries "
        "have no meaning in the source, so use your own lexical knowledge for "
        "the correct meaning (this overrides any source-only rule). If an entry "
        "does include a meaning, use that meaning (translate it if needed). "
        "Test word MEANING only: never ask about spelling, part of speech, CEFR "
        "level, alphabetical order, or whether a word is in the list. Each "
        "question targets a DIFFERENT word from the list below. "
        + _difficulty_guidance(difficulty)
        + "Distractors must be meanings of OTHER words "
        "in the list where possible, preferably the same part of speech, "
        "plausible but clearly wrong for the target word; never use a synonym "
        "or another sense of the target word as a distractor. Vary the position "
        "of the correct option. Explanation: the correct meaning plus one short "
        "example sentence using the target word. ")
    if kind == "tf":
        ask = (f"Create {n} true/false VOCABULARY statements {('in Arabic' if meaning_lang == 'ar' else 'in English')}. "
               "Each statement has exactly this shape: "
               + ('«كلمة "WORD" تعني: MEANING»' if meaning_lang == "ar"
                  else '"WORD" means MEANING.')
               + " About half are true (correct meaning) and half false (meaning "
               "of a different word from the list, same part of speech if possible). "
               "Options must be exactly the two true/false labels in the statement "
               "language (صح/خطأ or True/False), correct=0 for true, 1 for false. ")
    else:
        ask = (f"Create {n} multiple-choice VOCABULARY MEANING questions. "
               "Each question text is exactly: "
               + ('«ما معنى كلمة "WORD"؟»' if meaning_lang == "ar"
                  else '«What does "WORD" mean?»')
               + f" with WORD replaced by the target word. The 4 options are short "
               f"meanings in {lang_name} (a few words each, no full sentences), "
               "exactly one correct. ")
    return (ask + common
            + "Reply ONLY with JSON: "
            '{"questions":[{"text":str,"options":[str,str,str,str],'
            '"correct":int,"explanation":str}]}\n\nWORD LIST (sample):\n' + sample)

# ---------- greetings / too-short text ----------
_GREETING_RE = re.compile(
    r"^(?:السلام عليكم(?: ورحمة الله(?: وبركاته)?)?|وعليكم السلام(?: ورحمة الله(?: وبركاته)?)?|"
    r"مرحبا|مرحبًا|اهلا(?: وسهلا)?|أهلا(?: وسهلا)?|هلا|هاي|صباح الخير|مساء الخير|"
    r"كيف حالك|كيف الحال|شلونك|شخبارك|شكرا|شكرًا|جزاك الله خيرا|جزاك الله خيرًا|"
    r"تمام|اوكي|أوكي|حسنا|حسنًا|مع السلامة|الى اللقاء|إلى اللقاء|تصبح على خير|"
    r"جمعة مباركة|مبارك|hi|hello|hey|good morning|good evening|good afternoon|"
    r"how are you|thanks|thank you|ok|okay|bye|goodbye|see you)"
    r"(?:\s+(?:يا|بوت|bot|كيف حالك|كيف الحال|how are you|there|all|everyone|"
    r"شكرا|شكرًا|thanks|thank you)){0,3}$", re.I)

def social_or_short_kind(text):
    """'greeting' / 'short' when text is chat, not quiz content; else None.
    A short vocabulary list is content, not chat."""
    stripped = (text or "").strip()
    if not stripped:
        return "short"
    if len(vocab_entries(stripped)) >= 4:
        return None
    # Link-only / emoji-only / heavily repeated gibberish is not material.
    without_urls = re.sub(r"https?://\S+|www\.\S+", " ", stripped)
    if len(without_urls.strip()) < 20 and len(without_urls.strip()) < len(stripped):
        return "short"
    tokens = stripped.split()
    if len(tokens) >= 20 and len(set(t.lower() for t in tokens)) / len(tokens) < 0.15:
        return "short"
    lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    if len(lines) >= 6 and len(set(lines)) / len(lines) < 0.2:
        return "short"
    if len(stripped) > 80 and " " not in stripped and "\n" not in stripped:
        return "short"
    normalized = re.sub(r"[\U0001F000-\U0001FAFF☀-➿️]", " ", stripped)
    normalized = re.sub(r"[ً-ٰٟ]", "", normalized)  # Arabic diacritics
    normalized = re.sub(r"[.!؟?،,؛;:…~_=\-+*/\\|()\[\]{}<>\"'«»]+", " ", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip().lower()
    if normalized and _GREETING_RE.fullmatch(normalized):
        return "greeting"
    if len(stripped) < 60 and len(stripped.split()) <= 9:
        return "short"
    return None

# ---------- content-type inference ----------
def _content_signals(text):
    """Cheap deterministic hints for the LLM prompt. Hints only: the model
    must verify the real content type itself before choosing a style."""
    t = text or ""
    lines = [ln.strip() for ln in t.splitlines() if ln.strip()]
    signals = []
    entries, ratio = _vocab_info(t)
    if is_vocabulary_list(t, entries, ratio):
        signals.append("vocabulary word list")
    if len(re.findall(r"(?m)^\s*(?:[A-Da-d]|[أ-د])\s*[.)\-:]", t)) >= 4 \
            or len(re.findall(r"[؟?]", t)) >= 3:
        signals.append("may already contain questions/options")
    code_hits = len(re.findall(
        r"(?m)^\s*(?:def |class |import |from \w+ import|function\b|const |let |"
        r"var |public |private |#include|SELECT\b|<\w+>|if\s*\(|for\s*\(|"
        r"while\s*\(|return\b|print\s*\()", t))
    if code_hits >= 2 or (code_hits >= 1 and (t.count("{") + t.count("}") >= 2
                                               or t.count(";") >= 2
                                               or "\n    " in t)):
        signals.append("code/programming")
    if len(re.findall(r"\d+\s*[-+*/×÷=<>]\s*\d+", t)) >= 3 \
            or len(re.findall(r"[√π∑∫≤≥≠±²³]", t)) >= 2:
        signals.append("math/formulas/numbers")
    table_lines = sum(1 for ln in lines
                      if ln.count("|") >= 2 or ln.count("\t") >= 2
                      or len(re.findall(r"\d+(?:[.,]\d+)?%?", ln)) >= 3)
    if table_lines >= 3:
        signals.append("table/data")
    if len(re.findall(r"\b(?:1[0-9]{3}|20[0-9]{2})\b", t)) >= 3:
        signals.append("dates/timeline")
    if len(re.findall(r"(?m)^\s*[^:\n]{1,25}:\s+\S", t)) >= 4:
        signals.append("dialogue or labelled entries")
    if len(re.findall(r"(?m)^\s*(?:step\s*)?\d{1,2}\s*[.)\-:]\s+\S", t, re.I)) >= 3:
        signals.append("numbered steps/list")
    if len(re.findall(r"(?i)\b(?:first|then|next|finally|أولًا|ثم|بعد ذلك|أخيرًا)\b", t)) >= 3:
        signals.append("procedure/sequence")
    if len(re.findall(r"(?im)^\s*(?:q|question|س|سؤال)\s*\d*\s*[:.)\-]", t)) >= 2 \
            and len(re.findall(r"(?im)^\s*(?:a|answer|ج|جواب|إجابة)\s*\d*\s*[:.)\-]", t)) >= 2:
        signals.append("ready Q&A")
    if len(re.findall(r"(?m)^\s*(?:[-•*▪◦]\s+\S.{0,70})$", t)) >= 6:
        signals.append("slides/bullet points")
    if len(re.findall(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", t)) >= 3:
        signals.append("lecture transcript/timestamps")
    if re.search(r"(?i)مقارنة|الفرق بين|أوجه الشبه|comparison|versus|\bvs\.?\b|"
                 r"advantages and disadvantages|المزايا والعيوب", t):
        signals.append("comparison")
    if re.search(r"(?i)مثال محلول|أمثلة محلولة|solved example|worked example|"
                 r"خطوات الحل|الحل\s*[:：]", t):
        signals.append("solved examples")
    if re.search(r"قال تعالى|قال رسول الله|ﷺ|سورة|آية|حديث|فقه|شرع", t):
        signals.append("religious text")
    if re.search(r"(?i)مادة\s*\(?\d+|المادة\s+\S+\s+من|نظام|لائحة|قانون|"
                 r"article\s+\d+|regulation|statute|liability|penalty", t):
        signals.append("legal/regulatory text")
    ar_chars = len(re.findall(r"[؀-ۿ]", t)); en_chars = len(re.findall(r"[A-Za-z]", t))
    if ar_chars >= 40 and en_chars >= 40:
        signals.append("mixed Arabic/English")
    if len(re.findall(r"(?i)ريال|دولار|درهم|SAR|USD|\$|€|فاتورة|منيو|قائمة أسعار", t)) >= 2:
        signals.append("menu/prices/invoice")
    if len(re.findall(r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b", t)) >= 3:
        signals.append("schedule/timetable")
    if re.search(r"(?i)جواز سفر|رقم الهوية|بطاقة ائتمان|passport|national id|"
                 r"credit card|\b\d{4}[- ]\d{4}[- ]\d{4}[- ]\d{4}\b", t):
        signals.append("sensitive personal/financial document (do not repeat values)")
    return signals

def _difficulty_guidance(difficulty):
    """Difficulty must change the questions themselves, not just a label."""
    return {
        "easy": (
            "DIFFICULTY = EASY, apply it strictly: direct recall/recognition of "
            "the most important, explicit points; one step only; familiar, "
            "concrete context; short question wording; distractors clearly "
            "different from the answer (a learner who studied once can eliminate "
            "them). Vocabulary: common/concrete words (CEFR A1-A2 when levels "
            "are given), meanings from clearly different fields. Math/code: one "
            "operation, small numbers, short trace. No exceptions, edge cases, "
            "or fine nuance. "),
        "hard": (
            "DIFFICULTY = HARD, apply it strictly: analysis and transfer, not "
            "recall; combine two facts or steps; exceptions, edge cases, and "
            "fine distinctions the material supports; distractors very close to "
            "the answer (common misconceptions, near-synonyms, off-by-one/"
            "unit/order errors) yet exactly one defensible answer; less obvious "
            "but still fair details. Vocabulary: less common/abstract words "
            "(CEFR B2-C2 when levels are given), near meanings, register or "
            "collocation nuance. Math/code: multi-step, unit conversion, "
            "spotting the subtle error, longer trace. Never make it hard by "
            "being ambiguous, obscure, or trick-worded. "),
    }.get(difficulty, (
        "DIFFICULTY = MEDIUM, apply it strictly: understanding and application, "
        "not copying; one inference or two short steps; a new example/scenario "
        "where the type allows; distractors from the same field/concept that a "
        "partially-prepared learner might pick. Vocabulary: mid-frequency "
        "words (CEFR A2-B2 when levels are given), distractors from the same "
        "semantic field. Math/code: two steps or a short loop/condition trace. "))

def _content_style_guidance(text):
    signals = _content_signals(text)
    hint = ("Detected signals (hints only, verify them yourself): "
            + ", ".join(signals) + ". ") if signals else ""
    return (
        hint
        + "Before writing anything, silently infer: (1) the content type, "
        "(2) the learner's likely goal, (3) the best question style for THIS "
        "material. Then match the style to the type: "
        "vocabulary list -> word-meaning questions; "
        "grammar/language lesson -> choose the correct form, spot the error, "
        "or use the structure in a new sentence (not definitions only); "
        "dialogue/conversation -> comprehension, speaker intent, appropriate "
        "next response, phrase meaning in context; "
        "story/narrative -> sequence, cause and effect, character motive, "
        "inference (not trivial names only); "
        "science/concepts -> apply the concept, predict an outcome, cause and "
        "effect, distractors from common misconceptions; "
        "math/formulas -> calculate, choose the next step, or find the error, "
        "with numeric distractors from plausible mistakes and a worked "
        "explanation; every problem must be solvable from the given numbers; "
        "code -> predict the output, find the bug, or what a function does, "
        "tracing the code exactly; "
        "table/data -> read values accurately, compare, find trends, max/min, "
        "differences or ratios; "
        "procedure/manual/safety -> correct order, next step, or what to do in "
        "a realistic scenario, safety-critical points first; "
        "history/timeline -> chronology, cause and consequence, significance; "
        "rules/law/policy -> apply the rule to a scenario, exceptions, what is "
        "required or prohibited; "
        "religious/classical text -> meaning in context and the main teaching, "
        "attribution only when the text gives it, no invented doctrine; "
        "argument/essay -> main claim, evidence, hidden assumption, "
        "counterargument, conclusion; "
        "FRONT MATTER IS NOT STUDY MATERIAL: silently skip the table of ""contents/index (الفهرس/المحتويات/الكشاف), title and copyright pages, ""dedications, acknowledgements, author/editor/translator bylines and ""about-the-author pages, publisher/edition/ISBN data, lists of ""tables/figures, and bibliography/reference lists. Never ask who ""wrote/edited/translated/published the material, on which page or in ""which chapter something appears, or what the contents order is. This ""does NOT remove real content: definitions (term: meaning), grammar/""other rules, ready questions with options, and body text are study ""material even when they are short labelled lines — quiz those. A ""person named inside the body as a subject (scientist, ruler, ""character) is content; only byline/author-of-this-document names are ""skipped. If the material is ONLY front matter/index/authors, produce ""no questions from it. "
                "definitions/glossary -> match term and definition in both directions "
        "and distinguish similar terms; "
        "checklist/plain list -> grouping, category, missing item, application; "
        "existing questions -> reuse them and fix OCR errors instead of "
        "inventing new ones, preserving the correct answer; "
        "ready Q&A -> build questions from the pairs (including reverse "
        "questions: given the answer, choose the question/term), deduplicate, "
        "and do not contradict the given answers; "
        "lecture/transcript -> main points, the lecturer's examples and "
        "emphasis, connections between ideas; ignore timestamps and filler; "
        "slides/bullets -> infer the topic from titles and connect the "
        "fragments into complete ideas; never ask about slide numbers or "
        "bullet order; "
        "comparison -> similarities, differences, which option fits a given "
        "criterion, advantages/disadvantages in a scenario; "
        "solved examples -> a similar new problem with different numbers/"
        "details, the next step, or spotting the error; do not merely repeat "
        "the same example with the same numbers; "
        "religious text -> meaning in context, main teaching, and attribution "
        "only when the text gives it; distinguish the text itself from "
        "commentary/opinion and never issue a ruling beyond the material; "
        "legal/regulatory text -> elements, conditions, exceptions, deadlines, "
        "penalties, and applying the article to a scenario; distinguish "
        "obligation, permission, and prohibition exactly as written; "
        "poetry/literature -> meaning of images, theme, speaker's feeling, "
        "effect of a word choice; "
        "research/news/biography -> findings vs opinions, evidence strength, "
        "who did what and why it matters; "
        "recipes/instructions -> quantities, order, timing, substitutions, "
        "what goes wrong if a step is skipped; "
        "unusual material, adapt the same way: memes/jokes/songs/poems -> "
        "meaning, theme, wordplay, what makes it funny/moving; "
        "ads/marketing -> the claim, target audience, persuasion technique, "
        "and what evidence is missing (treat claims as claims, not facts); "
        "CVs/emails/chat logs -> roles, sequence, intent, key facts, without "
        "exposing private details; menus/prices/invoices/receipts -> totals, "
        "comparisons, best value, reading line items accurately; "
        "schedules/timetables/itineraries/calendars -> times, durations, "
        "order, conflicts, what happens next; maps/directions/diagram labels "
        "-> locations, routes, parts and their functions as labelled; "
        "game/sport rules -> legal moves, scoring, fouls, scenario decisions; "
        "puzzles/crosswords -> clues and logic, never spoil by asking the "
        "printed answer directly; forms/certificates/specs -> fields, "
        "requirements, limits, compatibility; mind maps/outlines/flowcharts/"
        "org charts/family trees -> hierarchy, relationships, paths, what "
        "belongs where; notes/brainstorms/to-do/shopping lists -> grouping, "
        "priorities, missing items, next actions; opinion/satire/entertainment "
        "claims -> distinguish claim, evidence, and joke/exaggeration. "
        "Sensitive personal or financial documents (IDs, passports, bank/card "
        "numbers, passwords, private addresses/phones): never quiz or repeat "
        "the sensitive values; only ask about general, non-sensitive structure "
        "if possible. Gibberish, random characters, emoji-only, link-only, or "
        "heavily repeated text is not quiz material: produce no invented "
        "questions from it. "
        "Mixed material -> mix styles in proportion to the material. "
        "Quality rules for every type: each question is self-contained with "
        "enough context; test understanding/application, not copying a phrase; "
        "distractors are plausible misconceptions or close alternatives, never "
        "silly or obviously unrelated; avoid negative wording unless essential, "
        "'all of the above', ambiguous questions, and trivia about page "
        "numbers, formatting, or where something was mentioned. Facts come from "
        "the text; general knowledge may be used only for vocabulary meanings, "
        "language/grammar usage, math/code reasoning, and realistic scenarios "
        "that apply the text. Scanned/OCR material: silently repair obvious "
        "OCR errors from context, but never build a question on a word, number, "
        "or symbol that is genuinely illegible or uncertain. Mixed-language "
        "material: keep target terms, proper names, code, and formulas in their "
        "original language/script; put the question and meanings in the "
        "requested question language, and do not translate a term when the "
        "term itself is what is being tested. The explanation teaches why the "
        "correct answer is right (and, when useful, why the tempting wrong "
        "option is wrong). ")

def _norm_for_dedup(s):
    s = re.sub(r"[ً-ٰٟ]", "", str(s or "").lower())
    s = re.sub(r"[^\w؀-ۿ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()

def _question_dedup_key(q):
    # Vocabulary questions dedupe by target word even if wording differs.
    m = re.search(r'"([^"]{1,40})"', q.text or "")
    if m and re.search(r"معنى|means|mean\?", q.text or "", re.I):
        return "vocab:" + _norm_for_dedup(m.group(1))
    return _norm_for_dedup(q.text)

def _review_questions(qs, n, kind='mcq'):
    """Deterministic quality review: drop duplicates (same question or same
    vocabulary target), invalid/duplicate options, 'all of the above', and
    empty explanations. Returns (clean_questions, issue_count)."""
    clean, seen, issues = [], set(), 0
    want = 2 if kind == "tf" else 4
    for q in qs or []:
        opts = [str(o).strip() for o in (q.options or [])]
        if kind == "tf" and len(opts) == 2:
            # Normalize true/false labels (with or without emoji).
            joined = " ".join(opts).lower()
            opts = list(TF_OPTIONS["en" if "true" in joined else "ar"])
        bad = (
            not (q.text or "").strip()
            or len(opts) != want
            or any(not o or len(o) > 300 for o in opts)
            or len({_norm_for_dedup(o) for o in opts}) != want
            or not (0 <= q.correct < want)
            or not (q.explanation or "").strip()
            or any(re.search(r"all of the above|none of the above|كل ما سبق|جميع ما سبق",
                             o, re.I) for o in opts)
            or re.search(r"من\s+(?:هو\s+)?(?:مؤلف|كاتب|مترجم|محقق|معدّ|معد)\s+"
                         r"(?:هذا\s+)?(?:الكتاب|المادة|النص|الملف)|"
                         r"who\s+(?:wrote|authored|edited|translated|published)\s+"
                         r"(?:this|the)\s+(?:book|material|text|document)|"
                         r"(?:في\s+)?أي\s+(?:صفحة|فصل|باب)\s+(?:يوجد|يقع|ورد)|"
                         r"on\s+which\s+page|in\s+which\s+chapter\s+does|"
                         r"فهرس\s+المحتويات|table\s+of\s+contents",
                         q.text or "", re.I))
        key = _question_dedup_key(q)
        if bad or not key or key in seen:
            issues += 1
            continue
        seen.add(key)
        clean.append(Question(q.text.strip(), opts, q.correct,
                              q.explanation.strip(), kind=kind))
        if len(clean) >= n:
            break
    return clean, issues

def _review_cards(cards, n):
    clean, seen, issues = [], set(), 0
    for c in cards or []:
        key = _norm_for_dedup(c.front)
        if not key or key in seen or not (c.back or "").strip():
            issues += 1
            continue
        seen.add(key); clean.append(Card(c.front.strip(), c.back.strip()))
        if len(clean) >= n:
            break
    return clean, issues

def _parse_llm_questions(content, n, kind):
    qs = []
    want = 2 if kind == "tf" else 4
    for q in _parse_json(content)["questions"][:max(n, 1) + 5]:
        opts = [str(o) for o in q["options"]][:want]
        if len(opts) == want and 0 <= int(q["correct"]) < want:
            qs.append(Question(str(q["text"]), opts, int(q["correct"]),
                               str(q.get("explanation", "")), kind=kind))
    return qs

def llm_questions(text: str, n: int, difficulty='medium', language='auto', kind='mcq'):
    text = strip_non_study_material(text)
    entries, ratio = _vocab_info(text)
    if is_vocabulary_list(text, entries, ratio):
        prompt = _vocab_prompt(text, entries, n, difficulty, language, kind)
        # Cache on the sampled words, not the whole list, so a repeat quiz
        # from the same big list covers different words.
        ck = _cache_key('vocab:'+kind, prompt, n, difficulty, language)
    else:
        prompt = (
            f"From the material below, create {n} "
            + ("true/false statements" if kind == "tf" else "multiple-choice quiz questions")
            + f" {_lang_instruction(language)}. "
            + _difficulty_guidance(difficulty)
            + _content_style_guidance(text)
            + ("Each statement is clearly true or clearly false; false statements "
               "change one key relation, number, cause, or condition (not a trivial "
               "word swap). Options must be exactly the two true/false labels in "
               "the question language (صح/خطأ or True/False), correct=0 for true, "
               "1 for false. About half true, half false. "
               if kind == "tf" else "Each question: 4 options, exactly one correct. ")
            + "Vary the position of the correct option. "
            "Short explanation of WHY the correct answer is right (2-3 sentences, "
            "teaching style). Reply ONLY with JSON: "
            '{"questions":[{"text":str,"options":[str,str,str,str],'
            '"correct":int,"explanation":str}]}\n\nMATERIAL:\n'
            + _representative_text(text, n))
        ck = _cache_key('q:'+kind, text, n, difficulty, language)
    hit = _cache_get(ck)
    if hit is not None: return hit
    try:
        content = llm_chat([{"role": "user", "content": prompt}],
            json_mode=True, max_output_tokens=max(1200, 420*n),
            thinking_budget=512 if difficulty == 'hard' else 0)
        if not content:
            return None
        qs, issues = _review_questions(_parse_llm_questions(content, n, kind), n, kind)
        if len(qs) < n:
            # Quality review found duplicates/invalid/short output: one refill
            # call for the missing count only, explicitly avoiding repeats.
            missing = n - len(qs)
            existing = "\n".join("- " + q.text for q in qs) or "(none)"
            refill_prompt = (
                prompt + f"\n\nQUALITY REVIEW: a previous attempt produced "
                f"{len(qs)} valid unique questions ({issues} duplicate/invalid "
                f"dropped). Create exactly {missing} NEW questions in the same "
                "style and JSON format, different from these existing ones and "
                "from each other, each with unique options and an explanation:\n"
                + existing)
            try:
                refill = llm_chat([{"role": "user", "content": refill_prompt}],
                    json_mode=True, max_output_tokens=max(900, 420*missing),
                    thinking_budget=512 if difficulty == 'hard' else 0)
                if refill:
                    qs, _ = _review_questions(
                        qs + _parse_llm_questions(refill, missing, kind), n, kind)
            except Exception as e:
                log.warning("LLM refill failed: %s", redact(e))
        if qs: _cache_put(ck, qs)
        return qs or None
    except Exception as e:
        log.warning("LLM questions failed, using fallback: %s", redact(e))
        return None

def llm_cards(text: str, n: int, difficulty='medium', language='auto'):
    text = strip_non_study_material(text)
    entries, ratio = _vocab_info(text)
    if is_vocabulary_list(text, entries, ratio):
        meaning_lang = _vocab_meaning_language(language, entries)
        lang_name = "Arabic" if meaning_lang == "ar" else "English"
        sample = _vocab_sample(entries, n, difficulty)
        prompt = (
            f"Create {n} vocabulary flashcards from the word list below "
            ". Each card targets a DIFFERENT word. "
            + _difficulty_guidance(difficulty)
            + "Front: the word alone (plus its part of speech if given). Back: its "
            f"meaning in {lang_name} plus one short example sentence using it. "
            "Use the meaning in the list when present; otherwise use your lexical "
            "knowledge — most entries have no meaning in the source. "
            "Reply ONLY with JSON: "
            '{"cards":[{"front":str,"back":str}]}\n\nWORD LIST (sample):\n' + sample)
        ck = _cache_key('vocab:cards', prompt, n, difficulty, language)
    else:
        prompt = (
            f"From the material below, create {n} study flashcards "
            f"{_lang_instruction(language)}. "
            + _difficulty_guidance(difficulty)
            + _content_style_guidance(text)
            + "Adapt the card shape to the content type: term->definition, "
            "word->meaning+example, formula->when/how to use it, event->date and "
            "significance, rule->what it requires, code concept->what it does, "
            "step->what comes next. Front: a short prompt that makes the learner "
            "recall, not copy. Back: concise answer with the key detail. "
            "Reply ONLY with JSON: "
            '{"cards":[{"front":str,"back":str}]}\n\nMATERIAL:\n'
            + _representative_text(text, n))
        ck = _cache_key('cards', text, n, difficulty, language)
    hit = _cache_get(ck)
    if hit is not None: return hit
    try:
        content = llm_chat([{"role": "user", "content": prompt}],
            json_mode=True, max_output_tokens=max(900, 260*n), thinking_budget=0)
        if not content:
            return None
        raw_cards = [Card(str(c["front"]), str(c["back"]))
                     for c in _parse_json(content)["cards"][:n + 5]
                     if c.get("front") and c.get("back")]
        cards, issues = _review_cards(raw_cards, n)
        if len(cards) < n:
            missing = n - len(cards)
            existing = "\n".join("- " + c.front for c in cards) or "(none)"
            try:
                refill = llm_chat([{"role": "user", "content":
                    prompt + f"\n\nQUALITY REVIEW: create exactly {missing} NEW "
                    "cards in the same style and JSON format, different from "
                    "these existing fronts:\n" + existing}],
                    json_mode=True, max_output_tokens=max(700, 260*missing),
                    thinking_budget=0)
                if refill:
                    extra = [Card(str(c["front"]), str(c["back"]))
                             for c in _parse_json(refill)["cards"][:missing + 5]
                             if c.get("front") and c.get("back")]
                    cards, _ = _review_cards(cards + extra, n)
            except Exception as e:
                log.warning("LLM card refill failed: %s", redact(e))
        if cards: _cache_put(ck, cards)
        return cards or None
    except Exception as e:
        log.warning("LLM cards failed, using fallback: %s", redact(e))
        return None

STOP = set("the a an and or of to in is are was were be been for on with as at by from "
           "that this it its not but have has had will would can could should may might "
           "في من إلى على أن إن ما لا لم لن هو هي كان كانت يكون هذا هذه ذلك التي الذي مع عن بعد قبل عند لدى بين غير كل أي أيضا".split())

def _sentences(text):
    return [s.strip() for s in re.split(r"(?<=[.!؟?])\s+|\n+", text) if len(s.strip()) > 40]

def _terms(s):
    out = []
    for w in s.split():
        t = w.strip(".,:;()[]{}\"'«»")
        if len(t) > 3 and t.lower() not in STOP and not t.isdigit():
            out.append(t)
    return out

def _vocab_extractive(text, n, language, kind='mcq', difficulty='medium'):
    """No-LLM fallback for word lists. Only works when the list itself
    carries meanings; a bare word list needs the LLM's lexical knowledge,
    so return [] (refund) instead of nonsense fill-in-the-blank questions."""
    entries, ratio = _vocab_info(text)
    if not is_vocabulary_list(text, entries, ratio):
        return None
    with_meaning = [e for e in entries if e[3]]
    if len(with_meaning) < 4:
        return []
    lang = _vocab_meaning_language(language, entries)
    # Difficulty changes the words themselves: CEFR level when present,
    # otherwise word length as a rough frequency proxy.
    level_rank = {"A1":1,"A2":2,"B1":3,"B2":4,"C1":5,"C2":6}
    def hardness(e): return (level_rank.get(e[2], 3), len(e[0]))
    pool = sorted(with_meaning, key=hardness)
    if difficulty == 'easy':
        pool = pool[:max(n*3, 12)]
    elif difficulty == 'hard':
        pool = pool[-max(n*3, 12):]
    random.shuffle(pool)
    if kind == 'cards':
        return [Card(e[0] + (f" ({e[1]})" if e[1] else ""), e[3])
                for e in pool[:n]]
    qs = []
    for i, entry in enumerate(pool[:n]):
        word, pos, _level, meaning = entry
        others = [e for e in with_meaning if e[0] != word and e[3] != meaning]
        same_pos = [e for e in others if pos and e[1] == pos]
        # Easy: distractors from anywhere (clearly different). Medium/hard:
        # same part of speech first (closer, harder to eliminate).
        source = others if difficulty == 'easy' else (same_pos or others)
        distractors = random.sample(source, min(3, len(source)))
        if kind == 'tf':
            make_false = (i % 2 == 1) and bool(distractors)
            shown = distractors[0][3] if make_false else meaning
            statement = (f'كلمة "{word}" تعني: {shown}' if lang == 'ar'
                         else f'"{word}" means {shown}.')
            expl = (f'💡 الشرح: معنى "{word}" هو: {meaning}' if lang == 'ar'
                    else f'💡 Explanation: "{word}" means {meaning}.')
            qs.append(Question(statement, list(TF_OPTIONS[lang]),
                               1 if make_false else 0, expl, kind='tf'))
        else:
            if len(distractors) < 3:
                continue
            options = [d[3] for d in distractors] + [meaning]
            random.shuffle(options)
            qtext = (f'ما معنى كلمة "{word}"؟' if lang == 'ar'
                     else f'What does "{word}" mean?')
            expl = (f'💡 الشرح: معنى "{word}" هو: {meaning}' if lang == 'ar'
                    else f'💡 Explanation: "{word}" means {meaning}.')
            qs.append(Question(qtext, options, options.index(meaning), expl))
    return qs

def extractive_questions(text: str, n: int, difficulty='medium', language='auto'):
    text = strip_non_study_material(text)
    vocab_qs = _vocab_extractive(text, n, language, 'mcq', difficulty)
    if vocab_qs is not None:
        return vocab_qs
    sentences = _sentences(text)
    # easy: shorter sentences; hard: longer/denser sentences first
    sentences.sort(key=len, reverse=(difficulty == 'hard'))
    if difficulty == 'medium': random.shuffle(sentences)
    vocab = list({t for s in sentences for t in _terms(s)})
    random.shuffle(sentences)
    qs = []
    pool = (sentences * ((n // max(len(sentences), 1)) + 1)) if sentences else []
    for i, s in enumerate(pool):
        if len(qs) >= n:
            break
        cand = _terms(s)
        if not cand or len(vocab) < 4:
            continue
        ranked = sorted(cand, key=len, reverse=(difficulty != 'easy'))
        answer = ranked[(i // max(len(sentences), 1)) % len(ranked)]
        options = random.sample([v for v in vocab if v != answer], 3) + [answer]
        random.shuffle(options)
        lang = resolve_language(language, text)
        head = "Fill in the blank:" if lang == "en" else "أكمل الفراغ:"
        expl = (f"💡 Explanation: the correct word is '{answer}' — original sentence: {s}"
                if lang == "en" else
                f"💡 الشرح: الكلمة الصحيحة «{answer}» لأنها تكمل الجملة الأصلية: {s}")
        qs.append(Question(f"{head}\n{s.replace(answer, '_____', 1)}",
                           options, options.index(answer), expl))
    return qs

def extractive_cards(text: str, n: int, difficulty='medium', language='auto'):
    text = strip_non_study_material(text)
    vocab_cards = _vocab_extractive(text, n, language, 'cards', difficulty)
    if vocab_cards is not None:
        return vocab_cards
    sentences = _sentences(text)
    random.shuffle(sentences)
    cards = []
    for s in sentences:
        if len(cards) >= n:
            break
        cand = _terms(s)
        if not cand:
            continue
        answer = max(cand, key=len)
        head = "What is the missing word?" if resolve_language(language, text) == "en" else "ما الكلمة الناقصة؟"
        cards.append(Card(f"{head}\n{s.replace(answer, '_____', 1)}",
                          f"{answer}\n\n{s}"))
    return cards

def extractive_truefalse(text: str, n: int, difficulty='medium', language='auto'):
    text = strip_non_study_material(text)
    """True statement = original sentence; false = key term swapped with another."""
    vocab_qs = _vocab_extractive(text, n, language, 'tf', difficulty)
    if vocab_qs is not None:
        return vocab_qs
    lang = resolve_language(language, text)
    sentences = _sentences(text)
    random.shuffle(sentences)
    vocab = list({t for s in sentences for t in _terms(s)})
    qs = []
    pool = (sentences * ((n // max(len(sentences), 1)) + 1)) if sentences else []
    for i, s in enumerate(pool):
        if len(qs) >= n:
            break
        cand = _terms(s)
        if not cand:
            continue
        make_false = (len(qs) % 2 == 1)  # balanced true/false
        statement, correct = s, 0
        if make_false:
            ranked = sorted(cand, key=len, reverse=True)
            answer = ranked[(i // max(len(sentences), 1)) % len(ranked)]
            others = [v for v in vocab if v != answer]
            if not others:
                continue
            statement = s.replace(answer, random.choice(others), 1)
            correct = 1
        expl = (f"💡 Explanation: the original text says: {s}" if lang == "en"
                else f"💡 الشرح: النص الأصلي يقول: {s}")
        qs.append(Question(statement, list(TF_OPTIONS[lang]), correct, expl, kind="tf"))
    return qs

def make_questions(text, n, difficulty='medium', language='auto', kind='mcq', cap=None):
    n = max(1, min(n, cap or MAX_QUESTIONS))
    if kind == "tf":
        return (llm_questions(text, n, difficulty, language, kind="tf")
                or extractive_truefalse(text, n, difficulty, language))
    return (llm_questions(text, n, difficulty, language)
            or extractive_questions(text, n, difficulty, language))

def make_exam_questions(text, n, difficulty='medium', language='auto'):
    """Mixed exam: ~70% multiple-choice + ~30% true/false, shuffled."""
    n = max(1, min(n, EXAM_MAX_QUESTIONS))
    tf_n = max(1, round(n * 0.3)) if n >= 4 else 0
    if tf_n:
        # MCQ + true/false are independent LLM calls: run them in parallel
        # instead of waiting for one then the other.
        with ThreadPoolExecutor(max_workers=2) as ex:
            f_mcq = ex.submit(make_questions, text, n - tf_n, difficulty, language,
                              cap=EXAM_MAX_QUESTIONS)
            f_tf = ex.submit(make_questions, text, tf_n, difficulty, language,
                             kind="tf", cap=EXAM_MAX_QUESTIONS)
            qs = f_mcq.result() + f_tf.result()
    else:
        qs = make_questions(text, n, difficulty, language, cap=EXAM_MAX_QUESTIONS)
    # Dedup across MCQ + true/false (same question / same vocabulary target).
    seen, unique = set(), []
    for q in qs:
        key = _question_dedup_key(q)
        if key and key not in seen:
            seen.add(key); unique.append(q)
    random.shuffle(unique)
    return unique[:n]

def make_cards(text, n, difficulty='medium', language='auto'):
    n = max(1, min(n, MAX_QUESTIONS))
    return (llm_cards(text, n, difficulty, language)
            or extractive_cards(text, n, difficulty, language))

def make_summary(text, language='auto'):
    text = strip_non_study_material(text)
    entries, ratio = _vocab_info(text)
    try:
        if is_vocabulary_list(text, entries, ratio):
            meaning_lang = _vocab_meaning_language(language, entries)
            prompt = (
                "The material is a VOCABULARY WORD LIST. Do not summarize it as "
                "prose. Write a short study guide "
                + ("in Arabic" if meaning_lang == "ar" else "in English")
                + f": how many words it contains (about {len(entries)} detected), "
                "the levels/themes they cover, 8 example words with their meanings, "
                "and a practical plan to learn them in batches. Use your lexical "
                "knowledge for meanings. Be concise.\n\nWORD LIST (sample):\n"
                + _vocab_sample(entries, 12))
        else:
            prompt = (
                f"Summarize the material below {_lang_instruction(language)} for a student. "
                + _content_style_guidance(text)
                + "Adapt the summary shape to the content type (main idea and key "
                "points for prose; rules and exceptions for law/policy; steps for "
                "procedures; key values/trends for tables; formulas and when to use "
                "them for math; chronology for history). End with important terms "
                "and 3 likely exam questions with brief answers. Base facts only on "
                "the material; do not invent facts. Be concise.\n\nMATERIAL:\n"
                + _representative_text(text, 12))
        content = llm_chat([{"role": "user", "content": prompt}],
            max_output_tokens=1800, thinking_budget=0)
        if content: return content.strip()[:3900]
    except Exception as e: log.warning("LLM summary failed: %s", redact(e))
    if is_vocabulary_list(text, entries, ratio):
        sample = entries[:15]
        return ("📝 قائمة كلمات\n\n"
                f"عدد الكلمات المكتشفة: {len(entries)} تقريبًا.\n"
                "أمثلة من القائمة:\n"
                + "\n".join("• " + e[0] + (f" — {e[3]}" if e[3] else "")
                            for e in sample))[:3900]
    sents = sorted(_sentences(text), key=len, reverse=True)[:8]
    terms = list(dict.fromkeys(t for s in sents for t in _terms(s)))[:15]
    return ("📝 ملخص المحتوى\n\nأهم النقاط:\n" + "\n".join("• " + s for s in sents)
            + "\n\nمصطلحات مهمة: " + "، ".join(terms))[:3900]

# ---------- safety / rate limits ----------
async def guard(update: Update) -> bool:
    user = update.effective_user
    if not user or user.id in BLOCKED_USERS:
        return False
    now = time.time()
    elapsed = now - _last_request.get(user.id, 0)
    if elapsed < COOLDOWN_SECONDS:
        remaining = max(1, math.ceil(COOLDOWN_SECONDS - elapsed))
        kb = main_menu_kb() if update.effective_chat and update.effective_chat.type == "private" else None
        if ui_lang(user.id) == "en":
            msg = (f"⏳ Please wait: {remaining} second(s) left before a new "
                   f"generation request (wait is {COOLDOWN_SECONDS} seconds between "
                   "requests, anti-spam). Nothing was charged.")
        else:
            msg = (f"⏳ انتظر شوي: باقي {remaining} ثانية قبل طلب توليد جديد "
                   f"(الانتظار بين كل طلب وآخر {COOLDOWN_SECONDS} ثانية لمنع السبام). "
                   "ما انخصم منك شيء.")
        await update.message.reply_text(msg, reply_markup=kb)
        return False
    _last_request[user.id] = now
    touch_user(user.id, display_name(user),
               update.effective_chat.id if update.effective_chat else None)
    return True

def blocked(update) -> bool:
    u = update.effective_user
    return not u or u.id in BLOCKED_USERS

def is_admin(user_id) -> bool:
    return bool(user_id) and int(user_id) in ADMIN_IDS

async def require_admin(update, private_only=True) -> bool:
    """Admin-only gate; sensitive admin screens only in private chat so
    user/payment data never leaks into a group."""
    user = update.effective_user
    if not user or user.id in BLOCKED_USERS or not is_admin(user.id):
        try: await update.message.reply_text("هذا الأمر للإدارة فقط.")
        except Exception: pass
        return False
    chat = update.effective_chat
    if private_only and chat and chat.type != "private":
        try: await update.message.reply_text("أوامر الإدارة تشتغل في محادثة خاصة مع البوت فقط 🔒")
        except Exception: pass
        return False
    return True

def display_name(user) -> str:
    return (user.first_name or user.username or "مستخدم")[:30]

async def _safe_edit(message, text, reply_markup=None, **kwargs):
    """Edit a bot message in place. Returns True on success / no-change.
    Never spawns a duplicate menu message on a transient edit error."""
    text = (text or "")[:4096]
    edit_kwargs = {k: v for k, v in kwargs.items()
                   if k in ("parse_mode", "entities", "link_preview_options")}
    try:
        await message.edit_text(text, reply_markup=reply_markup, **edit_kwargs)
        return True
    except Exception as e:
        if "not modified" in str(e).lower():
            return True
        log.warning("edit-in-place failed: %s", redact(e))
        return False

async def _cq_edit(cq, text, reply_markup=None, **kwargs):
    return await _safe_edit(cq.message, text, reply_markup=reply_markup, **kwargs)

class _NavMessage:
    """Button-navigation message: reply_text edits the tapped/status message
    in place instead of sending a new menu/screen each time."""
    def __init__(self, message):
        object.__setattr__(self, "_msg", message)
    def __getattr__(self, name):
        return getattr(object.__getattribute__(self, "_msg"), name)
    def __setattr__(self, name, value):
        setattr(object.__getattribute__(self, "_msg"), name, value)
    async def reply_text(self, text, **kwargs):
        msg = object.__getattribute__(self, "_msg")
        if await _safe_edit(msg, text, **kwargs):
            return msg
        # Only if the old message is gone/uneditable do we send a replacement;
        # transient errors must not duplicate menus.
        return await msg.reply_text(text, **kwargs)
    async def edit_text(self, text, **kwargs):
        msg = object.__getattribute__(self, "_msg")
        await _safe_edit(msg, text, **kwargs)
        return msg
    async def reply_document(self, document, **kwargs):
        msg = object.__getattribute__(self, "_msg")
        kb = kwargs.pop("reply_markup", None)
        sent = await msg.reply_document(document, **kwargs)
        if kb is not None:
            await _safe_edit(msg, kwargs.get("caption") or "تم ✅", reply_markup=kb)
        return sent

class _NavUpdate:
    """Update shim: handlers replying via update.message edit one message."""
    def __init__(self, cq=None, message=None, user=None, chat=None):
        if cq is not None:
            self.effective_chat = cq.message.chat
            self.effective_user = cq.from_user
            self.message = _NavMessage(cq.message)
            self.callback_query = cq
        else:
            self.effective_chat = chat or message.chat
            self.effective_user = user
            self.message = _NavMessage(message)
            self.callback_query = None

def _set_pending(ctx, kind, message, prompt="", cancel="menu:main", **extra):
    ctx.user_data["pending_input"] = {
        "kind": kind, "chat_id": message.chat_id, "message_id": message.message_id,
        "prompt": prompt, "cancel": cancel, **extra}

async def _edit_prompt(ctx, pending, update, text, reply_markup=None):
    """Edit the bot prompt message the user just answered; fall back to a
    new message if it can no longer be edited. Returns message_id used."""
    chat_id, message_id = pending.get("chat_id"), pending.get("message_id")
    if chat_id and message_id:
        try:
            await ctx.bot.edit_message_text(text, chat_id=chat_id,
                                            message_id=message_id,
                                            reply_markup=reply_markup)
            return message_id
        except Exception as e:
            if "not modified" in str(e).lower():
                return message_id
            log.warning("prompt edit failed; sending new message", exc_info=True)
    sent = await update.message.reply_text(text, reply_markup=reply_markup)
    return sent.message_id

async def _retry_pending(update, ctx, pending, error):
    kb = InlineKeyboardMarkup([[InlineKeyboardButton(
        "↩️ الرجوع", callback_data=pending.get("cancel") or "menu:main")]])
    text = error + ("\n\n" + pending["prompt"] if pending.get("prompt") else "")
    pending["message_id"] = await _edit_prompt(ctx, pending, update, text, kb)
    pending["chat_id"] = update.effective_chat.id
    ctx.user_data["pending_input"] = pending

# ---------- directive parsing (caption / first line) ----------
def parse_directive(raw: str):
    """Returns (mode, count, per_q_seconds, rest, difficulty, language, exam_minutes).
    Examples: '10' | 'بطاقات 8' | 'صح وخطأ 10' | 'امتحان 20 30' | 'مؤقت 30'
    | '10 صعب انجليزي' | 'true false english'"""
    mode, count, seconds, difficulty, language = "quiz", DEFAULT_QUESTIONS, 0, None, None
    exam_minutes = 0
    text = raw or ""
    for pat, lang in [(r"بالعربي|عربي|arabic", "ar"), (r"بالانجليزي|بالإنجليزي|انجليزي|إنجليزي|english", "en"),
                      (r"تلقائي|auto", "auto")]:
        if re.search(pat, text, re.I):
            language = lang; text = re.sub(pat, "", text, flags=re.I); break
    for pat, diff in [(r"سهل|easy", "easy"), (r"متوسط|medium", "medium"), (r"صعب|hard", "hard")]:
        if re.search(pat, text, re.I):
            difficulty = diff; text = re.sub(pat, "", text, flags=re.I); break
    if re.search(r"امتحان|اختبار\s*نهائي|exam", text, re.I):
        mode = "exam"; count = EXAM_DEFAULT_QUESTIONS; exam_minutes = EXAM_DEFAULT_MINUTES
        text = re.sub(r"امتحان|اختبار\s*نهائي|exam", "", text, flags=re.I)
    elif re.search(r"صح\s*(?:و|/|أو)?\s*خطأ|true\s*(?:/|or|and)?\s*false|\btf\b", text, re.I):
        mode = "truefalse"
        text = re.sub(r"صح\s*(?:و|/|أو)?\s*خطأ|true\s*(?:/|or|and)?\s*false|\btf\b", "", text, flags=re.I)
    m = re.search(r"(?:مؤقت|timed)\s*(\d{1,3})?", text, re.I)
    if m:
        if mode == "quiz":
            mode = "timed"
        seconds = int(m.group(1)) if m.group(1) else DEFAULT_TIMER
        text = text[:m.start()] + text[m.end():]
    if re.search(r"بطاقات|فلاش|flash|cards?", text, re.I):
        mode = "cards"
        text = re.sub(r"بطاقات|فلاش\s*كاردز?|flashcards?|cards?", "", text, flags=re.I)
    nums = re.findall(r"\b(\d{1,3})\b", text)
    if nums:
        count = int(nums[0])
        text = re.sub(r"\b\d{1,3}\b", "", text, count=1)
        if mode == "exam" and len(nums) > 1:
            exam_minutes = int(nums[1])
            text = re.sub(r"\b\d{1,3}\b", "", text, count=1)
    cap = EXAM_MAX_QUESTIONS if mode == "exam" else MAX_QUESTIONS
    return (mode, max(1, min(count, cap)), max(0, min(seconds, 300)),
            text.strip(" \n:-"), difficulty, language,
            max(1, min(exam_minutes, 180)) if exam_minutes else 0)

# ---------- quiz flow ----------
async def send_question(key, ctx, intro=""):
    chat_id, _ = key
    s = SESSIONS[key]
    q = s.questions[s.idx]
    s.answered = False
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"{chr(65+i)}. {opt}", callback_data=f"ans:{s.idx}:{i}")]
         for i, opt in enumerate(q.options)]
        + [[InlineKeyboardButton("↩️ الرجوع", callback_data="menu:cancel")]])
    timer = f" ⏱ {s.per_q_seconds} ثانية" if s.per_q_seconds else ""
    head = f"السؤال {s.idx+1}/{len(s.questions)}{timer}"
    if s.exam and s.total_seconds:
        remain = max(0, int(s.total_seconds - (time.time() - s.started)))
        head = (f"🎓 امتحان — السؤال {s.idx+1}/{len(s.questions)}"
                f" • الوقت المتبقي {remain//60}:{remain%60:02d}")
    body = (intro + "\n\n" if intro else "") + f"{head}\n\n{q.text}"
    if s.message_id:
        # Same message for the whole quiz: edit, never a new question message.
        try:
            await ctx.bot.edit_message_text(body[:4096], chat_id=chat_id,
                                            message_id=s.message_id, reply_markup=kb)
        except Exception as e:
            if "not modified" not in str(e).lower():
                log.warning("question edit failed: %s", redact(e))
                msg = await ctx.bot.send_message(chat_id, body, reply_markup=kb)
                s.message_id = msg.message_id
    else:
        msg = await ctx.bot.send_message(chat_id, body, reply_markup=kb)
        s.message_id = msg.message_id
    if s.per_q_seconds:
        s.timer_task = asyncio.create_task(_timeout(key, ctx, s.idx, s.per_q_seconds))

async def _timeout(key, ctx, idx, seconds):
    try:
        await asyncio.sleep(seconds)
    except asyncio.CancelledError:
        return
    s = SESSIONS.get(key)
    if not s or s.idx != idx or s.answered:
        return
    await _resolve(key, ctx, chosen=-1)

async def _resolve(key, ctx, chosen, cq=None):
    """Score current question (chosen=-1 = timeout), show verdict, advance/finish."""
    chat_id, user_id = key
    s = SESSIONS.get(key)
    if not s or s.answered or s.idx >= len(s.questions):
        return
    s.answered = True
    if s.timer_task and not s.timer_task.done():
        s.timer_task.cancel()
    q = s.questions[s.idx]
    if s.exam:
        # record silently, no verdict until the end
        while len(s.answers) <= s.idx:
            s.answers.append(-1)
        s.answers[s.idx] = chosen
        s.idx += 1
        if s.idx < len(s.questions):
            await send_question(key, ctx)
        else:
            await finish_exam(key, ctx, cq=cq)
        return
    if chosen == q.correct:
        s.score += 1
        verdict = "✅ صحيح!"
        if q.mistake_id:
            await asyncio.to_thread(delete_mistake, q.mistake_id, user_id)
    else:
        head = "⏰ انتهى الوقت!" if chosen < 0 else "❌ خطأ."
        verdict = f"{head} الصحيحة: {chr(65+q.correct)}. {q.options[q.correct]}"
        s.mistakes.append((q, chosen))
        if not q.mistake_id:  # retry-mistakes wrong again: keep original row, no dup
            name = display_name(cq.from_user) if cq else ""
            await asyncio.to_thread(save_mistake, user_id, name, q, chosen)
    verdict += f"\n{q.explanation}" if q.explanation else \
        f"\n💡 الشرح: الإجابة الصحيحة «{q.options[q.correct]}»."
    body = f"السؤال {s.idx+1}/{len(s.questions)}\n\n{q.text}\n\n{verdict}"
    if s.idx + 1 < len(s.questions):
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("التالي ⏭", callback_data="ans:next")],
            [InlineKeyboardButton("↩️ الرجوع", callback_data="menu:cancel")]])
        if cq:
            await _cq_edit(cq, body, reply_markup=kb)
        else:
            try:
                await ctx.bot.edit_message_text(body[:4096], chat_id=chat_id,
                                                message_id=s.message_id, reply_markup=kb)
            except Exception as e:
                log.warning("edit verdict failed: %s", redact(e))
        return
    # finished: save result + summary + mistake-review buttons
    elapsed = time.time() - s.started
    pct = round(100 * s.score / len(s.questions))
    name = display_name(cq.from_user) if cq else ""
    await asyncio.to_thread(save_result, user_id, name, s.score,
                            len(s.questions), elapsed, s.mode, s.difficulty)
    mins, secs = divmod(int(elapsed), 60)
    try:
        ctx.user_data["last_questions"] = serialize_questions(s.questions)
        ctx.user_data["last_score"] = s.score
        ctx.user_data["last_total"] = len(s.questions)
    except Exception: pass
    streak, best_streak, new_day = await asyncio.to_thread(update_streak, user_id, name)
    lines = [f"انتهى الاختبار! 🏁",
             f"نتيجتك: {s.score}/{len(s.questions)} ({pct}%)",
             f"الوقت: {mins}:{secs:02d}"]
    if streak:
        lines.append(f"🔥 سلسلة مذاكرتك: {streak} يوم (الأفضل {best_streak})")
    if s.challenge_code:
        verdict = await record_challenge_result(ctx, s, user_id, name)
        if verdict: lines.append(verdict)
    kb = None
    if s.mistakes:
        lines.append(f"عندك {len(s.mistakes)} خطأ — راجعهم وتعلّم منهم 👇")
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔍 مراجعة أخطائي", callback_data="mistakes:show")],
            [InlineKeyboardButton("🔁 إعادة اختبار الأخطاء", callback_data="mistakes:retry")],
            [InlineKeyboardButton("⚔️ تحدَّ صديقًا بنفس الأسئلة", callback_data="challenge:create")],
            [InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="menu:main")],
        ])
    else:
        lines.append("بدون أخطاء! 🎉")
    lines.append("أرسل محتوى جديد، أو اختر من القائمة 👇")
    if kb is None:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("⚔️ تحدَّ صديقًا بنفس الأسئلة", callback_data="challenge:create")],
            [InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="menu:main")]])
    del SESSIONS[key]
    final = body + "\n\n" + "\n".join(lines)
    try:
        await ctx.bot.edit_message_text(final[:4096], chat_id=chat_id,
                                        message_id=s.message_id, reply_markup=kb)
    except Exception as e:
        if "not modified" not in str(e).lower():
            await ctx.bot.send_message(chat_id, final, reply_markup=kb)

async def _exam_timeout(key, ctx):
    s = SESSIONS.get(key)
    if not s: return
    try: await asyncio.sleep(s.total_seconds)
    except asyncio.CancelledError: return
    if SESSIONS.get(key) is s and not s.finished:
        await finish_exam(key, ctx)

async def finish_exam(key, ctx, cq=None):
    chat_id, user_id = key
    s = SESSIONS.get(key)
    if not s or s.finished: return
    s.finished = True
    if s.exam_task and not s.exam_task.done(): s.exam_task.cancel()
    if s.timer_task and not s.timer_task.done(): s.timer_task.cancel()
    while len(s.answers) < len(s.questions): s.answers.append(-1)
    s.score = sum(1 for q, a in zip(s.questions, s.answers) if a == q.correct)
    mcq = [(q, a) for q, a in zip(s.questions, s.answers) if q.kind != "tf"]
    tf = [(q, a) for q, a in zip(s.questions, s.answers) if q.kind == "tf"]
    elapsed = time.time() - s.started
    pct = round(100 * s.score / max(len(s.questions), 1))
    name = s.name or (display_name(cq.from_user) if cq else "")
    await asyncio.to_thread(save_result, user_id, name, s.score, len(s.questions),
                            elapsed, "exam", s.difficulty)
    wrong = [(q, a) for q, a in zip(s.questions, s.answers) if a != q.correct]
    for q, a in wrong:
        await asyncio.to_thread(save_mistake, user_id, name, q, a)
    mins, secs = divmod(int(elapsed), 60)
    try:
        ctx.user_data["last_questions"] = serialize_questions(s.questions)
        ctx.user_data["last_score"] = s.score
        ctx.user_data["last_total"] = len(s.questions)
    except Exception: pass
    streak, best_streak, new_day = await asyncio.to_thread(update_streak, user_id, name)
    lines = ["🎓 انتهى الامتحان!",
             f"نتيجتك: {s.score}/{len(s.questions)} ({pct}%) — "
             + ("ناجح 🎉" if pct >= EXAM_PASS_PCT else f"لم تصل حد النجاح ({EXAM_PASS_PCT}%) 💪"),
             f"اختيار من متعدد: {sum(1 for q,a in mcq if a==q.correct)}/{len(mcq)}"
             + (f" • صح/خطأ: {sum(1 for q,a in tf if a==q.correct)}/{len(tf)}" if tf else ""),
             f"الوقت المستخدم: {mins}:{secs:02d}",
             f"🔥 سلسلة مذاكرتك: {streak} يوم (الأفضل {best_streak})"]
    if wrong:
        lines.append(f"\n🔍 مراجعة أخطائك ({len(wrong)}):")
        for i, (q, a) in enumerate(wrong[:10], 1):
            yours = "⏰ لم تُجب" if a < 0 else q.options[a]
            lines.append(f"{i}. {q.text[:160]}\nإجابتك: {yours} | الصحيحة: {q.options[q.correct]}"
                         + (f"\n{q.explanation}" if q.explanation else ""))
        if len(wrong) > 10: lines.append(f"…و{len(wrong)-10} أخطاء أخرى في «أخطائي»")
    else:
        lines.append("بدون أخطاء! 🏆")
    kb_rows = []
    if wrong:
        kb_rows.append([InlineKeyboardButton("🔁 إعادة اختبار الأخطاء", callback_data="mistakes:retry")])
    kb_rows.append([InlineKeyboardButton("⚔️ تحدَّ صديقًا", callback_data="challenge:create")])
    kb_rows.append([InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="menu:main")])
    kb = InlineKeyboardMarkup(kb_rows)
    del SESSIONS[key]
    try:
        await ctx.bot.edit_message_text("\n".join(lines)[:4096], chat_id=chat_id,
                                        message_id=s.message_id, reply_markup=kb)
    except Exception as e:
        if "not modified" not in str(e).lower():
            await ctx.bot.send_message(chat_id, "\n".join(lines)[:4000], reply_markup=kb)

async def begin_quiz_questions(update, ctx, qs, mode="quiz", per_q_seconds=0,
                               difficulty='medium', language='ar', exam_minutes=0,
                               challenge_code="", creator_id=0, creator_name="",
                               creator_score=-1, notice=""):
    key = (update.effective_chat.id, update.effective_user.id)
    old = SESSIONS.get(key)
    if old:
        for t in (old.timer_task, old.exam_task):
            if t and not t.done(): t.cancel()
    exam = mode == "exam"
    total_seconds = int(exam_minutes * 60) if exam and exam_minutes else 0
    SESSIONS[key] = Session(questions=qs, per_q_seconds=0 if exam else per_q_seconds,
                            mode=mode, difficulty=difficulty, language=language,
                            exam=exam, total_seconds=total_seconds,
                            name=display_name(update.effective_user),
                            challenge_code=challenge_code, creator_id=creator_id,
                            creator_name=creator_name, creator_score=creator_score)
    lang_label = LANGUAGES.get(language, language)
    if challenge_code:
        label = (f"⚔️ تحدي من {creator_name or 'صديقك'}: {len(qs)} سؤال — "
                 f"نتيجته {creator_score}/{len(qs)}. تقدر تتفوق عليه؟ 💪")
    elif exam:
        label = (f"🎓 امتحان: {len(qs)} سؤال (اختيار من متعدد + صح/خطأ) • "
                 f"الوقت الكلي {exam_minutes} دقيقة • المستوى: {DIFFICULTIES[difficulty]} • "
                 f"اللغة: {lang_label}\nلا تصحيح فوري — النتيجة والمراجعة في النهاية. بالتوفيق!")
    elif mode == "truefalse":
        label = (f"✅❌ اختبار صح/خطأ: {len(qs)} أسئلة • المستوى: {DIFFICULTIES[difficulty]} • "
                 f"اللغة: {lang_label}. بالتوفيق! 🎯")
    else:
        kind = f"اختبار مؤقت ({per_q_seconds} ثانية/سؤال)" if per_q_seconds else "اختبار"
        label = f"جهز {kind}: {len(qs)} أسئلة • المستوى: {DIFFICULTIES[difficulty]} • اللغة: {lang_label}. بالتوفيق! 🎯"
    if isinstance(update.message, _NavMessage):
        SESSIONS[key].message_id = update.message.message_id
    if exam and total_seconds:
        SESSIONS[key].exam_task = asyncio.create_task(_exam_timeout(key, ctx))
    await send_question(key, ctx, intro=(notice + "\n" + label) if notice else label)

async def _reply_social_or_short(update, text):
    """Greetings/short chat are not quiz content: reply kindly, charge
    nothing, consume no cooldown, and keep any pending menu choice.
    Returns True when handled. Silent in groups (no spam there)."""
    kind = social_or_short_kind(text)
    if not kind:
        return False
    chat = update.effective_chat
    if chat and chat.type != "private":
        return True
    user = update.effective_user
    ensure_user(user.id, display_name(user))
    ui = ui_lang(user.id)
    if kind == "greeting":
        if ui == "en":
            msg = ("Hello! 👋\nSend me a PDF, image, text, or a word list "
                   "(like Oxford 3000) and I will turn it into a quiz, "
                   "or choose from the menu 👇")
        elif "السلام عليكم" in (text or ""):
            msg = ("وعليكم السلام ورحمة الله وبركاته 👋\n"
                   "أرسل لي PDF أو صورة أو نصًا أو قائمة كلمات (مثل Oxford 3000) "
                   "وأحوّلها لاختبار، أو اختر من القائمة 👇")
        else:
            msg = ("أهلًا بك 👋\n"
                   "أرسل لي PDF أو صورة أو نصًا أو قائمة كلمات (مثل Oxford 3000) "
                   "وأحوّلها لاختبار، أو اختر من القائمة 👇")
    else:
        msg = ("That text is too short to build a quiz from. Nothing was "
               "charged. Send a longer text, a PDF, an image, or a word list 👇"
               if ui == "en" else
               "هذا النص قصير جدًا لعمل اختبار منه، وما خصمت منك شيء. "
               "أرسل نصًا أطول أو PDF أو صورة أو قائمة كلمات 👇")
    await update.message.reply_text(msg, reply_markup=main_menu_kb(user.id))
    return True

async def begin_content(update, ctx, text, mode, count, seconds, difficulty=None,
                        is_image=False, language=None, exam_minutes=0,
                        source_meta=None, charge_processing=True):
    """Generate from content, charging base + size fee atomically before any
    LLM generation. Oversized content is rejected (never silently cut)."""
    if await _reply_social_or_short(update, text):
        return
    if not isinstance(update.message, _NavMessage):
        status = await update.message.reply_text("أجهز… ⏳")
        update = _NavUpdate(message=status, user=update.effective_user,
                            chat=update.effective_chat)
    user = update.effective_user
    ui = ui_lang(user.id)
    if len(text) > MAX_TEXT_CHARS:
        await update.message.reply_text(
            f"⚠️ المحتوى {len(text):,} حرف، والحد الأقصى {MAX_TEXT_CHARS:,} حرف. "
            "ما خصمنا شيئًا. قسّم المحتوى لأجزاء أصغر وأرسل كل جزء لوحده."
            if ui != "en" else
            f"⚠️ This content is {len(text):,} characters; the maximum is {MAX_TEXT_CHARS:,}. "
            "Nothing was charged. Split it into smaller parts and send each part separately.",
            reply_markup=main_menu_kb(user.id))
        return
    meta = dict(source_meta or {})
    meta["text_chars"] = len(text)
    ctx.user_data["last_text"] = text
    ctx.user_data["last_content_meta"] = meta
    difficulty = difficulty or get_difficulty(user.id)
    pref_lang = language or get_language(user.id)
    eff_lang = resolve_language(pref_lang, text)
    if pref_lang == "auto" and is_vocabulary_list(text):
        # Word list: meanings in the learner's UI language (Arabic UI ->
        # Arabic meanings for English words), unless explicitly set.
        eff_lang = ui if ui in ("ar", "en") else eff_lang
    if mode == "exam" and not exam_minutes:
        exam_minutes = EXAM_DEFAULT_MINUTES
    breakdown = content_cost_breakdown(
        text_chars=len(text), pdf_pages=meta.get("pdf_pages", 0),
        file_mb=meta.get("file_mb", 0), image_mb=meta.get("image_mb", 0),
        include_processing=charge_processing)
    cost = cost_for(mode, count, is_image and charge_processing, breakdown["total"])
    breakdown_label = cost_breakdown_text(mode, count, is_image and charge_processing, breakdown, ui)
    # per-user daily generation limit (free vs paying balance holders)
    bal = get_balance(user.id, display_name(user))
    limit = generation_limit(user.id)
    if generations_today(user.id) >= limit:
        await update.message.reply_text(
            f"وصلت حد اليوم ({limit} عملية توليد). جرّب بكرة، أو اشحن توكنز لرفع الحد 🙏",
            reply_markup=main_menu_kb())
        return
    ok, bal = charge(user.id, display_name(user), cost,
                     f"{mode}:{difficulty}:{eff_lang}:chars{len(text)}")
    if not ok:
        await update.message.reply_text(
            (f"🪙 رصيدك {bal} توكن، وهذه العملية تحتاج {cost} توكن ({breakdown_label}) — "
             f"ينقصك {cost-bal}. قلّل عدد الأسئلة أو حجم المحتوى، أو اشحن توكنز."
             if ui != "en" else
             f"🪙 Your balance is {bal} tokens; this needs {cost} ({breakdown_label}) — "
             f"you are short {cost-bal}. Reduce the questions/content size or buy tokens."),
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⭐ شراء توكنز", callback_data="menu:buy"),
                 InlineKeyboardButton("🪙 رصيدي", callback_data="menu:balance")],
                [InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="menu:main")]]))
        return
    async with _generation_sem:
        if mode == "cards":
            cards = await asyncio.to_thread(make_cards, text, count, difficulty, eff_lang)
        elif mode == "exam":
            qs = await asyncio.to_thread(make_exam_questions, text, count, difficulty, eff_lang)
        elif mode == "truefalse":
            qs = await asyncio.to_thread(make_questions, text, count, difficulty, eff_lang, "tf")
        else:
            qs = await asyncio.to_thread(make_questions, text, count, difficulty, eff_lang)
    if mode == "cards":
        if not cards:
            refund(user.id, cost, mode)
            await update.message.reply_text(
                "ما قدرت أطلع بطاقات من قائمة الكلمات، ورجعنا لك التوكنز. جرّب مرة ثانية."
                if is_vocabulary_list(text) else
                "ما قدرت أطلع بطاقات من هذا المحتوى، ورجعنا لك التوكنز. جرّب نصًا أطول.",
                reply_markup=main_menu_kb())
            return
        key = (update.effective_chat.id, user.id)
        DECKS[key] = Deck(cards=cards)
        await send_card(key, ctx, edit_msg=update.message._msg,
                        intro=(f"جهزت {len(cards)} بطاقة 🃏 • المستوى: {DIFFICULTIES[difficulty]} • "
                               f"اللغة: {LANGUAGES[eff_lang]} • خصمنا {cost} توكن "
                               f"({breakdown_label})، باقي {bal} 🪙"))
        return
    if not qs:
        refund(user.id, cost, mode)
        await update.message.reply_text(
            "ما قدرت أطلع أسئلة معاني من قائمة الكلمات، ورجعنا لك التوكنز. جرّب مرة ثانية."
            if is_vocabulary_list(text) else
            "ما قدرت أطلع أسئلة من هذا المحتوى، ورجعنا لك التوكنز. جرّب نصًا أطول أو صورة أوضح.",
            reply_markup=main_menu_kb())
        return
    await begin_quiz_questions(update, ctx, qs, mode=mode, per_q_seconds=seconds,
                               difficulty=difficulty, language=eff_lang, exam_minutes=exam_minutes,
                               notice=f"🪙 خصمنا {cost} توكن ({breakdown_label})، باقي {bal}")

# ---------- flashcards flow ----------
async def send_card(key, ctx, edit_msg=None, intro=""):
    chat_id, _ = key
    d = DECKS[key]
    card = d.cards[d.idx]
    d.flipped = False
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("اقلب البطاقة 🔄", callback_data="card:flip")],
        [InlineKeyboardButton("↩️ الرجوع", callback_data="menu:cancel")]])
    body = (intro + "\n\n" if intro else "") + f"🃏 بطاقة {d.idx+1}/{len(d.cards)}\n\n{card.front}"
    if edit_msg:
        await _safe_edit(edit_msg, body, reply_markup=kb)
    else:
        await ctx.bot.send_message(chat_id, body, reply_markup=kb)

async def on_card(update, ctx):
    cq = update.callback_query
    await cq.answer()
    key = (cq.message.chat_id, cq.from_user.id)
    d = DECKS.get(key)
    action = cq.data.split(":")[1]
    ctx.user_data.pop("pending_input", None)
    if action == "review_unknown":
        # unknown deck stored in user_data at finish
        cards = ctx.user_data.pop("unknown_cards", [])
        if not cards:
            await _cq_edit(cq, "ما فيه بطاقات للمراجعة.", reply_markup=main_menu_kb())
            return
        DECKS[key] = Deck(cards=cards)
        await send_card(key, ctx, edit_msg=cq.message)
        return
    if not d or d.idx >= len(d.cards):
        return
    card = d.cards[d.idx]
    if action == "flip" and not d.flipped:
        d.flipped = True
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("أعرفها ✅", callback_data="card:know"),
             InlineKeyboardButton("ما أعرفها ❌", callback_data="card:dont")],
            [InlineKeyboardButton("↩️ الرجوع", callback_data="menu:cancel")]])
        await _cq_edit(cq, 
            f"🃏 بطاقة {d.idx+1}/{len(d.cards)}\n\n{card.front}\n\n———\n{card.back}",
            reply_markup=kb)
        return
    if action in ("know", "dont") and d.flipped:
        if action == "know":
            d.known += 1
        else:
            d.unknown.append(card)
        d.idx += 1
        if d.idx < len(d.cards):
            await send_card(key, ctx, edit_msg=cq.message)
            return
        total = len(d.cards)
        pct = round(100 * d.known / total)
        kb_rows = []
        if d.unknown:
            ctx.user_data["unknown_cards"] = d.unknown
            kb_rows.append([InlineKeyboardButton(
                f"🔁 مراجعة اللي ما عرفتها ({len(d.unknown)})",
                callback_data="card:review_unknown")])
        kb_rows.append([InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="menu:main")])
        kb = InlineKeyboardMarkup(kb_rows)
        del DECKS[key]
        await _cq_edit(cq, 
            f"انتهت البطاقات! 🃏\nعرفتها: {d.known}/{total} ({pct}%)\n"
            "أرسل محتوى جديد لبطاقات جديدة، أو ارجع للقائمة 👇", reply_markup=kb)

# ---------- mistake review ----------
def mistakes_text(rows):
    if not rows:
        return "ما عندك أخطاء محفوظة 🎉 كمّل اختبارات وبتظهر أخطاؤك هنا للمراجعة."
    parts = [f"🔍 مراجعة أخطائك (آخر {len(rows)}):"]
    for i, r in enumerate(rows, 1):
        opts = json.loads(r["options"])
        yours = "⏰ انتهى الوقت" if r["chosen"] < 0 else \
            f"{chr(65+r['chosen'])}. {opts[r['chosen']]}" if 0 <= r["chosen"] < len(opts) else "—"
        parts.append(
            f"\n{i}. {r['question']}\n"
            f"إجابتك: {yours}\n"
            f"الصحيحة: {chr(65+r['correct'])}. {opts[r['correct']]}"
            + (f"\n{r['explanation']}" if r["explanation"] else ""))
    return "\n".join(parts)[:4000]

def mistakes_kb(rows):
    if not rows:
        return _back_kb("study", "↩️ حسابي وتقدمي")
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔁 إعادة اختبار الأخطاء", callback_data="mistakes:retry")],
        [InlineKeyboardButton("🗑 مسح الأخطاء", callback_data="mistakes:clear")],
        [InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="menu:main")],
    ])

async def show_mistakes(update, ctx):
    if blocked(update):
        return
    rows = await asyncio.to_thread(get_mistakes, update.effective_user.id, 10)
    await update.message.reply_text(mistakes_text(rows), reply_markup=mistakes_kb(rows))

async def retry_mistakes(update, ctx, cq=None):
    user = cq.from_user if cq else update.effective_user
    chat_id = cq.message.chat_id if cq else update.effective_chat.id
    rows = await asyncio.to_thread(get_mistakes, user.id, MAX_QUESTIONS)
    if not rows:
        msg = "ما عندك أخطاء محفوظة لإعادتها 🎉"
        if cq:
            await _cq_edit(cq, msg, reply_markup=_back_kb("study", "↩️ حسابي وتقدمي"))
        else:
            await update.message.reply_text(msg, reply_markup=_back_kb("study", "↩️ حسابي وتقدمي"))
        return
    qs = []
    for r in rows:
        opts = json.loads(r["options"])
        order = list(range(len(opts)))
        random.shuffle(order)  # reshuffle so position isn't memorised
        qs.append(Question(r["question"], [opts[i] for i in order],
                           order.index(r["correct"]), r["explanation"] or "",
                           mistake_id=r["id"]))
    random.shuffle(qs)
    # fake-minimal update shim for begin_quiz_questions
    class _Shim:
        effective_chat = type("C", (), {"id": chat_id})()
        effective_user = user
        message = _NavMessage(cq.message) if cq else update.message
    await begin_quiz_questions(_Shim(), ctx, qs, mode="mistakes")

async def on_mistakes_cb(update, ctx):
    cq = update.callback_query
    await cq.answer()
    ctx.user_data.pop("pending_input", None)
    action = cq.data.split(":")[1]
    if action == "show":
        rows = await asyncio.to_thread(get_mistakes, cq.from_user.id, 10)
        await _cq_edit(cq, mistakes_text(rows), reply_markup=mistakes_kb(rows))
    elif action == "retry":
        await retry_mistakes(update, ctx, cq=cq)
    elif action == "clear":
        await asyncio.to_thread(clear_mistakes, cq.from_user.id)
        await _cq_edit(cq, "انمسحت أخطاؤك المحفوظة 🗑",
                                   reply_markup=_back_kb("study", "↩️ حسابي وتقدمي"))

# ---------- results / leaderboard ----------
async def results_cmd(update, ctx):
    if blocked(update):
        return
    uid = update.effective_user.id
    def fetch():
        with _db_lock, db() as c:
            rows = c.execute("SELECT * FROM results WHERE user_id=? ORDER BY id DESC LIMIT 10",
                             (uid,)).fetchall()
            agg = c.execute("SELECT COUNT(*) n, AVG(pct) avg_pct, MAX(pct) best,"
                            " SUM(score) pts FROM results WHERE user_id=?", (uid,)).fetchone()
            return rows, agg
    try:
        rows, agg = await asyncio.to_thread(fetch)
    except Exception:
        await update.message.reply_text("النتائج غير متاحة حاليًا.",
                                        reply_markup=_back_kb("study", "↩️ حسابي وتقدمي")); return
    if not rows:
        await update.message.reply_text("ما عندك نتائج بعد. أرسل PDF أو نص أو صورة وابدأ أول اختبار 📝",
                                        reply_markup=_back_kb("study", "↩️ حسابي وتقدمي"))
        return
    mode_ar = {"quiz": "عادي", "timed": "مؤقت ⏱", "truefalse": "صح/خطأ ✅❌",
               "exam": "امتحان 🎓", "mistakes": "مراجعة أخطاء 🔁"}
    lines = [f"📊 نتائجك: {agg['n']} اختبار | متوسط {round(agg['avg_pct'] or 0)}% | "
             f"الأفضل {agg['best'] or 0}% | مجموع نقاط {agg['pts'] or 0}\n"]
    for r in rows:
        date = (r["created"] or "")[:10]
        mins, secs = divmod(int(r["elapsed"] or 0), 60)
        diff = DIFFICULTIES.get(r["difficulty"] or "medium", "")
        lines.append(f"• {date} — {r['score']}/{r['total']} ({r['pct']}%) "
                     f"{mode_ar.get(r['mode'], r['mode'])} {diff} — {mins}:{secs:02d}")
    await update.message.reply_text("\n".join(lines),
                                    reply_markup=_back_kb("study", "↩️ حسابي وتقدمي"))

async def leaderboard_cmd(update, ctx):
    if blocked(update):
        return
    def fetch():
        with _db_lock, db() as c:
            return c.execute(
                "SELECT user_id, MAX(name) name, SUM(score) pts, COUNT(*) n,"
                " AVG(pct) avg_pct, MAX(pct) best FROM results GROUP BY user_id"
                " ORDER BY pts DESC, avg_pct DESC LIMIT 10").fetchall()
    try:
        rows = await asyncio.to_thread(fetch)
    except Exception:
        await update.message.reply_text("الترتيب غير متاح حاليًا.",
                                        reply_markup=_back_kb("study", "↩️ حسابي وتقدمي")); return
    if not rows:
        await update.message.reply_text("الترتيب فاضي بعد — كن أول واحد يكمّل اختبار 🏆",
                                        reply_markup=_back_kb("study", "↩️ حسابي وتقدمي"))
        return
    medals = ["🥇", "🥈", "🥉"]
    lines = ["🏆 ترتيب الأبطال (حسب مجموع النقاط):"]
    for i, r in enumerate(rows):
        mark = medals[i] if i < 3 else f"{i+1}."
        you = " ← أنت" if r["user_id"] == update.effective_user.id else ""
        lines.append(f"{mark} {r['name'] or 'مستخدم'} — {r['pts']} نقطة | "
                     f"{r['n']} اختبار | متوسط {round(r['avg_pct'] or 0)}%{you}")
    await update.message.reply_text("\n".join(lines),
                                    reply_markup=_back_kb("study", "↩️ حسابي وتقدمي"))


# ---------- summary / wallet / plans / admin ----------
async def summary_cmd(update, ctx):
    text = ctx.user_data.get("last_text")
    if text and await _reply_social_or_short(update, text):
        return
    if not await guard(update): return
    if not text:
        await update.message.reply_text("أرسل PDF أو نص أو صورة أولًا، ثم اختر «ملخص المحتوى» من قائمة الاختبار.",
                                        reply_markup=_back_kb("tests", "↩️ أنواع الاختبار")); return
    user = update.effective_user
    if len(text) > MAX_TEXT_CHARS:
        await update.message.reply_text(
            f"⚠️ المحتوى أكبر من الحد الأقصى ({MAX_TEXT_CHARS:,} حرف). قسّمه وأرسله من جديد.",
            reply_markup=_back_kb("tests", "↩️ أنواع الاختبار")); return
    size_fee = content_cost_breakdown(text_chars=len(text), include_processing=False)["total"]
    total_cost = COST_SUMMARY + size_fee
    ok, bal = charge(user.id, display_name(user), total_cost, f"summary:chars{len(text)}")
    if not ok:
        await update.message.reply_text(
            f"🪙 رصيدك {bal} توكن، والملخص يحتاج {total_cost} "
            f"(الأساسي {COST_SUMMARY} + الحجم {size_fee}) — ينقصك {total_cost-bal}.",
                                        reply_markup=InlineKeyboardMarkup([
                                            [InlineKeyboardButton("⭐ شراء توكنز", callback_data="menu:buy")],
                                            [InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="menu:main")]])); return
    if not isinstance(update.message, _NavMessage):
        _status = await update.message.reply_text("أجهز الملخص… 📝")
        update = _NavUpdate(message=_status, user=user, chat=update.effective_chat)
    else:
        await update.message.reply_text("أجهز الملخص… 📝")
    async with _generation_sem:
        summary = await asyncio.to_thread(make_summary, text, get_language(user.id))
    ctx.user_data["last_summary"] = summary
    await update.message.reply_text(
        summary + f"\n\n🪙 خصمنا {total_cost} توكن (الأساسي {COST_SUMMARY} + الحجم {size_fee})، باقي {bal}",
        reply_markup=_back_kb("tests", "↩️ أنواع الاختبار"))

async def balance_cmd(update, ctx):
    if blocked(update): return
    user = update.effective_user
    bal = get_balance(user.id, display_name(user))
    await update.message.reply_text(
        f"🪙 رصيدك: {bal} توكن\n" + pricing_text(ui_lang(user.id)) +
        f"\nعمليات اليوم: {generations_today(user.id)}",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("⭐ شراء توكنز", callback_data="menu:buy")],
            [InlineKeyboardButton("↩️ التوكنز", callback_data="menu:tokens"),
             InlineKeyboardButton("🏠 القائمة", callback_data="menu:main")]]))

def plans_kb():
    rows = []
    for pid, t, stars in ALL_PLANS:
        label = PLAN_LABELS.get(pid, f"🪙 {t} توكن")
        rows.append([InlineKeyboardButton(f"{label}: {t} توكن — {stars} ⭐",
                                          callback_data=f"buy:{pid}")])
    rows.append([InlineKeyboardButton(
        f"👑 اشتراك شهري: {MONTHLY_TOKENS} توكن/شهر — {MONTHLY_STARS} ⭐",
        callback_data="buy:monthly")])
    rows.append([InlineKeyboardButton("↩️ التوكنز", callback_data="menu:tokens"),
                 InlineKeyboardButton("🏠 القائمة", callback_data="menu:main")])
    return InlineKeyboardMarkup(rows)

async def buy_cmd(update, ctx):
    if blocked(update): return
    user = update.effective_user
    touch_user(user.id, display_name(user), update.effective_chat.id)
    bal = get_balance(user.id, display_name(user))
    await update.message.reply_text(
        f"⭐ شراء توكنز\n🪙 رصيدك الحالي: {bal} توكن\n" + pricing_text(ui_lang(user.id)) +
        "\nاختر باقة (الدفع بنجوم تلجرام ⭐):",
        reply_markup=plans_kb())

async def on_buy_cb(update, ctx):
    cq = update.callback_query
    if cq.from_user.id in BLOCKED_USERS:
        await cq.answer("محظور.", show_alert=True); return
    ok_rate, retry = rate_allowed(cq.from_user.id, "invoice", 5, 600)
    if not ok_rate:
        await cq.answer(f"طلبات دفع كثيرة. انتظر {retry} ثانية.", show_alert=True); return
    await cq.answer()
    ctx.user_data.pop("pending_input", None)
    plan = cq.data.split(":")[1]
    if plan == "monthly":
        title, tokens, stars, sub = "اشتراك شهري", MONTHLY_TOKENS, MONTHLY_STARS, 2592000
        desc = f"{tokens} توكن كل شهر لتوليد الأسئلة والبطاقات والملخصات. يتجدد تلقائيًا ويمكن إلغاؤه من إعدادات تلجرام."
    else:
        found = [p for p in ALL_PLANS if p[0] == plan]
        if not found: return
        _, tokens, stars, sub = found[0][0], found[0][1], found[0][2], None
        title = f"{PLAN_LABELS.get(plan, str(tokens)+' توكن')} — {tokens} توكن"
        desc = f"{tokens} توكن لتوليد الأسئلة والبطاقات والملخصات في بوت الاختبارات."
    kwargs = dict(chat_id=cq.message.chat_id, title=title, description=desc,
                  payload=f"tokens:{plan}:{tokens}", currency="XTR",
                  prices=[LabeledPrice(title, stars)])
    if sub: kwargs["subscription_period"] = sub
    try:
        await ctx.bot.send_invoice(**kwargs)
    except Exception:
        log.exception("send_invoice failed")
        await _cq_edit(cq, 
            "ما قدرت أفتح الدفع حاليًا. جرّب مرة ثانية.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⭐ رجوع للباقات", callback_data="menu:buy")],
                [InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="menu:main")]]))

def plan_catalog():
    """plan_id -> (tokens, stars). Payment amounts are validated against
    this catalog, never trusted from the invoice payload alone."""
    cat = {pid: (tokens, stars) for pid, tokens, stars in ALL_PLANS}
    cat["monthly"] = (MONTHLY_TOKENS, MONTHLY_STARS)
    return cat

def parse_payment_payload(payload):
    parts = (payload or "").split(":")
    if len(parts) != 3 or parts[0] != "tokens":
        return None
    plan = parts[1]
    cat = plan_catalog()
    if plan not in cat:
        return None
    try: tokens = int(parts[2])
    except Exception: return None
    expected_tokens, expected_stars = cat[plan]
    if tokens != expected_tokens:
        return None
    return plan, expected_tokens, expected_stars

async def pre_checkout(update, ctx):
    q = update.pre_checkout_query
    parsed = parse_payment_payload(q.invoice_payload)
    ok = (q.currency == "XTR" and parsed is not None
          and q.total_amount == parsed[2]
          and q.from_user.id not in BLOCKED_USERS)
    if not ok:
        log.warning("pre_checkout rejected user=%s", getattr(q.from_user, "id", "?"))
    await q.answer(ok=ok, error_message=None if ok else "باقة غير صالحة أو تغيّر سعرها. اختر الباقة من جديد.")

async def notify_admins(ctx, text, exclude_id=None):
    for aid in ADMIN_IDS:
        if aid == exclude_id: continue
        try: await ctx.bot.send_message(aid, text)
        except Exception: log.warning("admin notify failed for %s", aid, exc_info=True)

async def on_paid(update, ctx):
    sp = update.message.successful_payment
    user = update.effective_user
    parsed = parse_payment_payload(sp.invoice_payload)
    charge_id = (sp.telegram_payment_charge_id or "").strip()
    if (parsed is None or sp.currency != "XTR" or not charge_id
            or sp.total_amount != parsed[2]):
        # Never credit from payload alone; alert admins (redacted, no secrets).
        log.warning("payment rejected user=%s plan_payload=%s amount=%s",
                    user.id, redact(sp.invoice_payload), sp.total_amount)
        await notify_admins(ctx, "⚠️ دفعة مرفوضة للتحقق: payload/مبلغ لا يطابق الباقات. "
                                 f"المستخدم {user.id}، المدفوع {sp.total_amount} ⭐")
        await update.message.reply_text(
            "وصل الدفع لكن ما قدرنا نتحقق من الباقة تلقائيًا. تواصل مع الدعم واذكر وقت الدفع 🙏",
            reply_markup=main_menu_kb(user.id))
        return
    plan, tokens, _stars = parsed
    ensure_user(user.id, display_name(user))
    touch_user(user.id, display_name(user), update.effective_chat.id)
    duplicate = False
    try:
        with _db_lock, db() as c:
            existing = c.execute(
                "SELECT user_id,plan,tokens,stars FROM payments WHERE charge_id=?",
                (charge_id,)).fetchone()
            if existing:
                duplicate = True
                if (existing["user_id"] != user.id or existing["plan"] != plan
                        or existing["tokens"] != tokens or existing["stars"] != sp.total_amount):
                    log.warning("payment charge_id mismatch user=%s", user.id)
                    await notify_admins(ctx, "⚠️ تنبيه دفع: charge_id مكرر ببيانات مختلفة. "
                                             f"المستخدم {user.id}")
            else:
                c.execute("INSERT INTO payments(user_id,charge_id,plan,tokens,stars,created)"
                          " VALUES(?,?,?,?,?,?)",
                          (user.id, charge_id, plan, tokens, sp.total_amount, _now()))
                c.execute("UPDATE users SET balance=balance+?, total_bought=total_bought+? WHERE user_id=?",
                          (tokens, tokens, user.id))
                c.execute("INSERT INTO ledger(user_id,delta,reason,created) VALUES(?,?,?,?)",
                          (user.id, tokens, f"stars:{plan}", _now()))
    except Exception:
        log.exception("credit payment failed")
        await notify_admins(ctx, f"⚠️ فشل إضافة توكنز بعد دفع ناجح. المستخدم {user.id}، الباقة {plan}")
        await update.message.reply_text(
            "وصل الدفع، لكن إضافة التوكنز تعثرت. تواصل مع الدعم واذكر وقت الدفع 🙏",
            reply_markup=main_menu_kb(user.id))
        return
    bal = get_balance(user.id)
    if duplicate:
        await update.message.reply_text(
            f"هذه الدفعة مسجلة من قبل، ما أضفناها مرتين ✅ رصيدك الآن {bal} 🪙",
            reply_markup=main_menu_kb(user.id))
        return
    await update.message.reply_text(
        f"تم الدفع بنجاح ⭐ أضفنا {tokens} توكن. رصيدك الآن {bal} 🪙 بالتوفيق!",
        reply_markup=main_menu_kb(user.id))
    uname = f"@{user.username}" if user.username else "بدون معرف"
    await notify_admins(ctx,
        f"💰 شراء جديد!\nالمستخدم: {display_name(user)} ({uname}) — id {user.id}\n"
        f"الباقة: {plan} | التوكنز: {tokens} | المدفوع: {sp.total_amount} ⭐\n"
        f"رصيده الآن: {bal} توكن")

async def difficulty_cmd(update, ctx):
    if blocked(update): return
    arg = (ctx.args[0].lower() if ctx.args else "")
    mapping = {"easy": "easy", "سهل": "easy", "medium": "medium", "متوسط": "medium",
               "hard": "hard", "صعب": "hard"}
    if arg in mapping:
        set_difficulty(update.effective_user.id, mapping[arg])
        await update.message.reply_text(f"مستواك الآن: {DIFFICULTIES[mapping[arg]]}",
                                        reply_markup=_back_kb("settings", "↩️ الإعدادات"))
        return
    kb = InlineKeyboardMarkup([[InlineKeyboardButton(v, callback_data=f"diff:{k}")]
                               for k, v in DIFFICULTIES.items()]
                              + [[InlineKeyboardButton("↩️ الإعدادات", callback_data="menu:settings"),
                                  InlineKeyboardButton("🏠 القائمة", callback_data="menu:main")]])
    cur = get_difficulty(update.effective_user.id)
    await update.message.reply_text(f"🎚 مستوى الصعوبة\n\nالحالي: {DIFFICULTIES[cur]}\nاختر مستوى الأسئلة:",
                                    reply_markup=kb)

async def on_diff_cb(update, ctx):
    cq = update.callback_query
    if cq.from_user.id in BLOCKED_USERS:
        await cq.answer("محظور.", show_alert=True); return
    await cq.answer()
    ctx.user_data.pop("pending_input", None)
    diff = cq.data.split(":")[1] if ":" in cq.data else ""
    if diff in DIFFICULTIES:
        set_difficulty(cq.from_user.id, diff)
        await _cq_edit(cq, f"مستواك الآن: {DIFFICULTIES[diff]}",
                                   reply_markup=_back_kb("settings", "↩️ الإعدادات"))

async def language_cmd(update, ctx):
    """🌐 لغة الأسئلة — question language: auto | ar | en."""
    if blocked(update): return
    uid = update.effective_user.id
    ui = ui_lang(uid)
    arg = (ctx.args[0].lower() if ctx.args else "")
    mapping = {"ar": "ar", "arabic": "ar", "عربي": "ar", "en": "en", "english": "en",
               "انجليزي": "en", "إنجليزي": "en", "auto": "auto", "تلقائي": "auto"}
    if arg in mapping:
        set_language(uid, mapping[arg])
        msg = (f"Question language: {LANGUAGES[mapping[arg]]}" if ui == "en"
               else f"لغة الأسئلة الآن: {LANGUAGES[mapping[arg]]}")
        await update.message.reply_text(msg, reply_markup=_back_kb("settings", user_id=uid))
        return
    cur = get_language(uid)
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton(("✓ " if k == cur else "") + v, callback_data=f"lang:{k}")]
         for k, v in LANGUAGES.items()]
        + [[InlineKeyboardButton("↩️ Settings" if ui == "en" else "↩️ الإعدادات",
                                 callback_data="menu:settings"),
            InlineKeyboardButton("🏠 Menu" if ui == "en" else "🏠 القائمة",
                                 callback_data="menu:main")]])
    if ui == "en":
        text = (f"🌐 Question language\n\nCurrent: {LANGUAGES[cur]}\n\n"
                "🔄 Auto — follows your content\n"
                "🇸🇦 العربية — questions in Arabic\n"
                "🇬🇧 English — questions in English\n\n"
                "Translation needs an AI key.")
    else:
        text = (f"🌐 لغة الأسئلة\n\nالحالية: {LANGUAGES[cur]}\n\n"
                "🔄 تلقائي — حسب محتواك\n"
                "🇸🇦 العربية — الأسئلة بالعربي\n"
                "🇬🇧 English — الأسئلة بالإنجليزي\n\n"
                "الترجمة تحتاج مفتاح ذكاء.")
    await update.message.reply_text(text, reply_markup=kb)

async def on_lang_cb(update, ctx):
    cq = update.callback_query
    if cq.from_user.id in BLOCKED_USERS:
        await cq.answer("محظور.", show_alert=True); return
    await cq.answer()
    ctx.user_data.pop("pending_input", None)
    lang = cq.data.split(":")[1] if ":" in cq.data else ""
    if lang in LANGUAGES:
        set_language(cq.from_user.id, lang)
        ui = ui_lang(cq.from_user.id)
        msg = (f"🌐 Question language: {LANGUAGES[lang]}\n"
               "It applies to new quizzes, flashcards and summaries." if ui == "en" else
               f"🌐 لغة الأسئلة الآن: {LANGUAGES[lang]}\n"
               "تنطبق على الاختبارات والبطاقات والملخصات الجديدة.")
        await _cq_edit(cq, msg, reply_markup=_back_kb("settings", user_id=cq.from_user.id))

async def ui_language_cmd(update, ctx):
    """🗣 لغة البوت — bot interface language: ar | en (separate setting)."""
    if blocked(update): return
    uid = update.effective_user.id
    arg = (ctx.args[0].lower() if ctx.args else "")
    mapping = {"ar": "ar", "arabic": "ar", "عربي": "ar", "en": "en", "english": "en",
               "انجليزي": "en", "إنجليزي": "en"}
    if arg in mapping:
        set_ui_language(uid, mapping[arg])
        ui = mapping[arg]
        msg = (f"Bot language: {UI_LANGUAGES[ui]}" if ui == "en"
               else f"لغة البوت الآن: {UI_LANGUAGES[ui]}")
        await update.message.reply_text(msg, reply_markup=_back_kb("settings", user_id=uid))
        return
    ui = ui_lang(uid)
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton(("✓ " if k == ui else "") + v, callback_data=f"uilang:{k}")]
         for k, v in UI_LANGUAGES.items()]
        + [[InlineKeyboardButton("↩️ Settings" if ui == "en" else "↩️ الإعدادات",
                                 callback_data="menu:settings"),
            InlineKeyboardButton("🏠 Menu" if ui == "en" else "🏠 القائمة",
                                 callback_data="menu:main")]])
    if ui == "en":
        text = (f"🗣 Bot language\n\nCurrent: {UI_LANGUAGES[ui]}\n\n"
                "Menus and buttons only.\n"
                "Separate from question language.")
    else:
        text = (f"🗣 لغة البوت\n\nالحالية: {UI_LANGUAGES[ui]}\n\n"
                "للقوائم والأزرار فقط.\n"
                "منفصلة عن لغة الأسئلة.")
    await update.message.reply_text(text, reply_markup=kb)

async def on_ui_lang_cb(update, ctx):
    cq = update.callback_query
    if cq.from_user.id in BLOCKED_USERS:
        await cq.answer("محظور.", show_alert=True); return
    await cq.answer()
    ctx.user_data.pop("pending_input", None)
    lang = cq.data.split(":")[1] if ":" in cq.data else ""
    if lang in UI_LANGUAGES:
        set_ui_language(cq.from_user.id, lang)
        msg = (f"🗣 Bot language: {UI_LANGUAGES[lang]}\nMenus are now in English."
               if lang == "en" else
               f"🗣 لغة البوت الآن: {UI_LANGUAGES[lang]}\nالقوائم صارت بالعربي.")
        await _cq_edit(cq, msg + "\n\n" + menu_text("main", cq.from_user.id),
                                   reply_markup=main_menu_kb(cq.from_user.id))

async def referral_cmd(update, ctx):
    if blocked(update): return
    user = update.effective_user
    ensure_user(user.id, display_name(user))
    me = await ctx.bot.get_me()
    link = f"https://t.me/{me.username}?start=ref_{user.id}"
    st = referral_stats(user.id)
    await update.message.reply_text(
        f"🎁 ادعُ أصدقاءك واكسب توكنز مجانية!\n\nرابطك:\n{link}\n\n"
        f"كل صديق جديد يسجل من رابطك: أنت +{REFERRAL_REWARD} توكن، وهو +{REFERRAL_BONUS} توكن إضافية.\n"
        f"دعوت: {st['invited']} | مكافآت محسوبة: {st['rewarded']} | كسبت: {st['earned']} توكن 🪙\n"
        f"الحد: {REFERRAL_DAILY_MAX} مكافآت/يوم و{REFERRAL_MAX} إجمالًا (باقي لك {st['remaining']}).",
        reply_markup=_back_kb("tokens", "↩️ التوكنز"))

# ---------- reminders / re-engagement ----------
def parse_hhmm(raw):
    m = re.fullmatch(r"(\d{1,2})[:.](\d{2})", (raw or "").strip())
    if not m: return None
    h, mi = int(m.group(1)), int(m.group(2))
    return f"{h:02d}:{mi:02d}" if 0 <= h <= 23 and 0 <= mi <= 59 else None

def set_reminder(user_id, chat_id, hhmm):
    ensure_user(user_id)
    with _db_lock, db() as c:
        c.execute("INSERT INTO reminders(user_id,chat_id,time_hhmm,enabled,created) VALUES(?,?,?,1,?)"
                  " ON CONFLICT(user_id) DO UPDATE SET chat_id=excluded.chat_id,"
                  " time_hhmm=excluded.time_hhmm, enabled=1",
                  (user_id, chat_id, hhmm, _now()))

def get_reminder(user_id):
    try:
        with _db_lock, db() as c:
            return c.execute("SELECT * FROM reminders WHERE user_id=?", (user_id,)).fetchone()
    except Exception: return None

def reminder_kb():
    B = InlineKeyboardButton
    return InlineKeyboardMarkup([
        [B("🌅 7:00 صباحًا", callback_data="remind:07:00"), B("☀️ 12:00 ظهرًا", callback_data="remind:12:00")],
        [B("🌆 18:00 مساءً", callback_data="remind:18:00"), B("🌙 20:00 مساءً", callback_data="remind:20:00")],
        [B("🔕 إيقاف التذكير", callback_data="remind:off")],
        [B("↩️ الإعدادات", callback_data="menu:settings"), B("🏠 القائمة", callback_data="menu:main")]])

async def remind_cmd(update, ctx):
    if blocked(update): return
    user = update.effective_user
    touch_user(user.id, display_name(user), update.effective_chat.id)
    arg = (ctx.args[0].lower() if ctx.args else "")
    if arg in ("off", "stop", "إيقاف", "وقف"):
        with _db_lock, db() as c:
            c.execute("UPDATE reminders SET enabled=0 WHERE user_id=?", (user.id,))
        await update.message.reply_text("🔕 أوقفنا تذكير المذاكرة اليومي.",
                                        reply_markup=_back_kb("settings", "↩️ الإعدادات")); return
    hhmm = parse_hhmm(arg)
    if hhmm:
        await asyncio.to_thread(set_reminder, user.id, update.effective_chat.id, hhmm)
        await update.message.reply_text(
            f"⏰ تمام! بنذكّرك بالمذاكرة كل يوم الساعة {hhmm} (توقيت السعودية).",
            reply_markup=_back_kb("settings", "↩️ الإعدادات")); return
    r = get_reminder(user.id)
    cur = f"تذكيرك الحالي: {r['time_hhmm']} يوميًا ✅" if r and r["enabled"] else "ما عندك تذكير مفعّل."
    await update.message.reply_text(
        f"⏰ تذكير مذاكرة\n\n{cur}\nاختر الوقت:",
        reply_markup=reminder_kb())

async def on_remind_cb(update, ctx):
    cq = update.callback_query; await cq.answer()
    ctx.user_data.pop("pending_input", None)
    val = cq.data.split(":", 1)[1]
    if val == "off":
        with _db_lock, db() as c:
            c.execute("UPDATE reminders SET enabled=0 WHERE user_id=?", (cq.from_user.id,))
        await _cq_edit(cq, "🔕 أوقفنا تذكير المذاكرة.",
                                   reply_markup=_back_kb("settings", "↩️ الإعدادات")); return
    hhmm = parse_hhmm(val)
    if hhmm:
        await asyncio.to_thread(set_reminder, cq.from_user.id, cq.message.chat_id, hhmm)
        await _cq_edit(cq, f"⏰ تمام! بنذكّرك كل يوم الساعة {hhmm} (توقيت السعودية).",
                                   reply_markup=_back_kb("settings", "↩️ الإعدادات"))

def due_reminders(now_local=None):
    now_local = now_local or local_now()
    today = now_local.date().isoformat()
    start = now_local - timedelta(minutes=REMINDER_WINDOW_MINUTES)
    try:
        with _db_lock, db() as c:
            rows = c.execute("SELECT * FROM reminders WHERE enabled=1"
                             " AND (last_sent IS NULL OR last_sent<>?)", (today,)).fetchall()
    except Exception:
        log.exception("due_reminders failed"); return []
    due = []
    for r in rows:
        hhmm = parse_hhmm(r["time_hhmm"] or "")
        if not hhmm: continue
        h, mi = map(int, hhmm.split(":"))
        when = now_local.replace(hour=h, minute=mi, second=0, microsecond=0)
        if start <= when <= now_local:
            due.append(r)
    return due

async def notify_cmd(update, ctx):
    if blocked(update): return
    user = update.effective_user
    touch_user(user.id, display_name(user), update.effective_chat.id)
    arg = (ctx.args[0].lower() if ctx.args else "")
    if arg in ("on", "تشغيل", "فعّل", "فعل"):
        with _db_lock, db() as c:
            c.execute("UPDATE users SET notify_optin=1 WHERE user_id=?", (user.id,))
        await update.message.reply_text("🔔 فعّلنا إشعارات العودة: بنذكّرك إذا غبت كم يوم.",
                                        reply_markup=_back_kb("settings", "↩️ الإعدادات")); return
    if arg in ("off", "stop", "إيقاف", "وقف"):
        with _db_lock, db() as c:
            c.execute("UPDATE users SET notify_optin=0 WHERE user_id=?", (user.id,))
        await update.message.reply_text("🔕 أوقفنا إشعارات العودة.",
                                        reply_markup=_back_kb("settings", "↩️ الإعدادات")); return
    with _db_lock, db() as c:
        r = c.execute("SELECT notify_optin FROM users WHERE user_id=?", (user.id,)).fetchone()
    on = bool(r and r["notify_optin"])
    B = InlineKeyboardButton
    await update.message.reply_text(
        f"🔔 إشعارات العودة\n\nالحالة: {'مفعّلة ✅' if on else 'موقوفة'}\n"
        f"نذكّرك إذا غبت {REENGAGE_AFTER_DAYS} أيام.\n"
        f"بحد أقصى مرة كل {REENGAGE_COOLDOWN_DAYS} أيام.",
        reply_markup=InlineKeyboardMarkup([
            [B("🔔 تفعيل", callback_data="notify:on"), B("🔕 إيقاف", callback_data="notify:off")],
            [B("↩️ الإعدادات", callback_data="menu:settings"), B("🏠 القائمة", callback_data="menu:main")]]))

async def on_notify_cb(update, ctx):
    cq = update.callback_query; await cq.answer()
    ctx.user_data.pop("pending_input", None)
    val = cq.data.split(":")[1]
    ensure_user(cq.from_user.id, display_name(cq.from_user))
    with _db_lock, db() as c:
        c.execute("UPDATE users SET notify_optin=?, last_chat_id=? WHERE user_id=?",
                  (1 if val == "on" else 0, cq.message.chat_id, cq.from_user.id))
    await _cq_edit(cq, "🔔 فعّلنا إشعارات العودة." if val == "on" else "🔕 أوقفنا إشعارات العودة.",
                               reply_markup=_back_kb("settings", "↩️ الإعدادات"))

async def _send_reminders(bot):
    today = local_now().date().isoformat()
    for r in due_reminders():
        info = streak_info(r["user_id"])
        streak_line = f"\n🔥 سلسلتك الحالية {info['streak']} يوم — لا تكسرها!" if info["streak"] else ""
        try:
            await bot.send_message(r["chat_id"],
                "⏰ وقت المذاكرة! أرسل PDF أو صورة أو نصًا وأجهز لك اختبارًا سريعًا 📝"
                f"{streak_line}",
                reply_markup=main_menu_kb())
            with _db_lock, db() as c:
                c.execute("UPDATE reminders SET last_sent=? WHERE user_id=?", (today, r["user_id"]))
        except Exception:
            log.warning("reminder send failed user=%s", r["user_id"], exc_info=True)
            with _db_lock, db() as c:
                c.execute("UPDATE reminders SET last_sent=? WHERE user_id=?", (today, r["user_id"]))

async def _send_reengagement(bot):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=REENGAGE_AFTER_DAYS)).isoformat()
    cooldown = (datetime.now(timezone.utc) - timedelta(days=REENGAGE_COOLDOWN_DAYS)).isoformat()
    try:
        with _db_lock, db() as c:
            rows = c.execute(
                "SELECT user_id,name,last_chat_id,streak FROM users WHERE notify_optin=1"
                " AND last_chat_id IS NOT NULL AND last_seen IS NOT NULL AND last_seen<?"
                " AND (last_reengaged IS NULL OR last_reengaged<?) LIMIT 50",
                (cutoff, cooldown)).fetchall()
    except Exception:
        log.exception("reengagement fetch failed"); return
    for r in rows:
        streak_line = f" سلسلتك كانت {r['streak']} يوم 🔥" if r["streak"] else ""
        try:
            await bot.send_message(r["last_chat_id"],
                f"وحشتنا يا {r['name'] or 'بطل'} 👋{streak_line}\n"
                "أرسل محتوى جديد وأجهز لك اختبارًا 📝\n"
                "لإيقاف هذه الرسائل: من الإعدادات ← إشعارات العودة", reply_markup=main_menu_kb())
        except Exception:
            log.warning("reengagement send failed user=%s", r["user_id"], exc_info=True)
            with _db_lock, db() as c:
                c.execute("UPDATE users SET notify_optin=0 WHERE user_id=?", (r["user_id"],))
            continue
        with _db_lock, db() as c:
            c.execute("UPDATE users SET last_reengaged=? WHERE user_id=?", (_now(), r["user_id"]))

async def notify_admins_for_app(app, text):
    for aid in ADMIN_IDS:
        try: await app.bot.send_message(aid, text)
        except Exception: log.warning("admin notify failed for %s", aid, exc_info=True)

async def _background_loop(app):
    last_reengage = 0.0
    while True:
        try:
            await _send_reminders(app.bot)
            if time.time() - last_reengage >= 3600:
                last_reengage = time.time()
                await _send_reengagement(app.bot)
                if backup_due():
                    path = await asyncio.to_thread(make_backup)
                    log.info("auto backup done: %s", path)
                    await notify_admins_for_app(app,
                        f"💾 نسخة احتياطية تلقائية جاهزة: {os.path.basename(path)}\n"
                        "⚠️ النسخة على نفس قرص الاستضافة؛ نزّل /backup دوريًا واحفظها خارجه، "
                        "خصوصًا قبل البيع/إعادة النشر.")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("background loop error")
        await asyncio.sleep(60)

async def _post_init(app):
    app.bot_data["background_task"] = asyncio.create_task(_background_loop(app))

# ---------- friend challenges ----------
def create_challenge(creator_id, creator_name, questions_data, creator_score):
    code = secrets.token_hex(4)
    expires = (datetime.now(timezone.utc) + timedelta(days=CHALLENGE_EXPIRY_DAYS)).isoformat()
    with _db_lock, db() as c:
        c.execute("INSERT INTO challenges(code,creator_id,creator_name,creator_score,total,questions,created,expires)"
                  " VALUES(?,?,?,?,?,?,?,?)",
                  (code, creator_id, creator_name, creator_score, len(questions_data),
                   json.dumps(questions_data, ensure_ascii=False), _now(), expires))
    return code

def get_challenge(code):
    try:
        with _db_lock, db() as c:
            r = c.execute("SELECT * FROM challenges WHERE code=?", (code,)).fetchone()
            if r and r["expires"] and r["expires"] < _now():
                return None
            return r
    except Exception: return None

async def record_challenge_result(ctx, s, user_id, name):
    try:
        with _db_lock, db() as c:
            cur = c.execute("INSERT OR IGNORE INTO challenge_results(code,user_id,name,score,total,created)"
                            " VALUES(?,?,?,?,?,?)",
                            (s.challenge_code, user_id, name, s.score, len(s.questions), _now()))
            if cur.rowcount == 0:
                return "⚔️ سبق لعبت هذا التحدي، نتيجتك الأولى هي المحسوبة."
    except Exception:
        log.exception("challenge result save failed"); return ""
    if s.score > s.creator_score:
        verdict = f"⚔️ فزت على {s.creator_name}! نتيجتك {s.score} مقابل {s.creator_score} 🏆"
    elif s.score == s.creator_score:
        verdict = f"⚔️ تعادل مع {s.creator_name}: {s.score} مقابل {s.creator_score} 🤝"
    else:
        verdict = f"⚔️ {s.creator_name} تفوق عليك: {s.creator_score} مقابل {s.score}. حاول مرة ثانية بمحتوى جديد 💪"
    if s.creator_id and s.creator_id != user_id:
        try:
            await ctx.bot.send_message(s.creator_id,
                f"⚔️ {name} لعب تحديك! نتيجته {s.score}/{len(s.questions)} ونتيجتك {s.creator_score}/{len(s.questions)}.")
        except Exception: pass
    return verdict

async def _challenge_link(ctx, code):
    me = await ctx.bot.get_me()
    return f"https://t.me/{me.username}?start=challenge_{code}"

async def challenge_cmd(update, ctx):
    if blocked(update): return
    user = update.effective_user
    touch_user(user.id, display_name(user), update.effective_chat.id)
    qs = ctx.user_data.get("last_questions")
    if not qs:
        await update.message.reply_text(
            "⚔️ تحدي صديق: كمّل اختبارًا أولًا، ثم اضغط «تحدَّ صديقًا» في النتيجة — "
            "أو أرسل محتوى الحين وأجهز اختبارك.", reply_markup=_back_kb("more", "↩️ المزيد والدعم")); return
    ok_rate, retry = rate_allowed(user.id, "challenge_create", 10, 3600)
    if not ok_rate:
        await update.message.reply_text(f"تحديات كثيرة في وقت قصير. انتظر {retry//60 + 1} دقيقة 🙏",
                                        reply_markup=_back_kb("more", "↩️ المزيد والدعم")); return
    score = int(ctx.user_data.get("last_score", 0))
    code = await asyncio.to_thread(create_challenge, user.id, display_name(user), qs, score)
    link = await _challenge_link(ctx, code)
    await update.message.reply_text(
        f"⚔️ تحديك جاهز! نتيجتك {score}/{len(qs)}\nأرسل الرابط لصديقك يلعب نفس الأسئلة مجانًا:\n{link}\n"
        f"الرابط صالح {CHALLENGE_EXPIRY_DAYS} يومًا، وكل صديق يلعب مرة وحدة.",
        reply_markup=_back_kb("more", "↩️ المزيد والدعم"))

async def on_challenge_cb(update, ctx):
    cq = update.callback_query; await cq.answer()
    ctx.user_data.pop("pending_input", None)
    await challenge_cmd(_NavUpdate(cq), ctx)

async def challenges_cmd(update, ctx):
    if blocked(update): return
    uid = update.effective_user.id
    def fetch():
        with _db_lock, db() as c:
            return c.execute(
                "SELECT ch.*, COUNT(cr.id) players, MAX(cr.score) best FROM challenges ch"
                " LEFT JOIN challenge_results cr ON cr.code=ch.code WHERE ch.creator_id=?"
                " GROUP BY ch.code ORDER BY ch.created DESC LIMIT 10", (uid,)).fetchall()
    rows = await asyncio.to_thread(fetch)
    if not rows:
        await update.message.reply_text("ما سويت تحديات بعد. كمّل اختبارًا واضغط «تحدَّ صديقًا» ⚔️",
                                        reply_markup=_back_kb("more", "↩️ المزيد والدعم")); return
    lines = ["⚔️ تحدياتك:"]
    for r in rows:
        lines.append(f"• {r['code']} — نتيجتك {r['creator_score']}/{r['total']} | "
                     f"لاعبون: {r['players']} | أفضل نتيجة ضدهم: {r['best'] if r['best'] is not None else '—'}")
    await update.message.reply_text("\n".join(lines),
                                    reply_markup=_back_kb("more", "↩️ المزيد والدعم"))

async def start_challenge(update, ctx, code):
    user = update.effective_user
    ch = await asyncio.to_thread(get_challenge, code)
    if not ch:
        await update.message.reply_text("رابط التحدي غير صالح أو منتهي 😕", reply_markup=main_menu_kb()); return False
    if ch["creator_id"] == user.id:
        await update.message.reply_text("هذا تحديك أنت 😄 أرسل الرابط لصديقك.", reply_markup=main_menu_kb()); return True
    with _db_lock, db() as c:
        played = c.execute("SELECT 1 FROM challenge_results WHERE code=? AND user_id=?",
                           (code, user.id)).fetchone()
    if played:
        await update.message.reply_text("سبق لعبت هذا التحدي ⚔️ سوِّ تحديًا جديدًا من اختبارك الجاي.",
                                        reply_markup=main_menu_kb()); return True
    qs = deserialize_questions(ch["questions"])
    await begin_quiz_questions(update, ctx, qs, mode="challenge",
                               challenge_code=code, creator_id=ch["creator_id"],
                               creator_name=ch["creator_name"] or "صديقك",
                               creator_score=ch["creator_score"])
    return True

# ---------- teacher classes / groups of students ----------
def create_class(owner_id, name):
    code = secrets.token_hex(4).upper()  # 8 hex chars
    with _db_lock, db() as c:
        c.execute("INSERT INTO classes(code,owner_id,name,created) VALUES(?,?,?,?)",
                  (code, owner_id, name[:60], _now()))
        c.execute("INSERT OR IGNORE INTO class_members(code,user_id,name,joined) VALUES(?,?,?,?)",
                  (code, owner_id, "", _now()))
    return code

def join_class(code, user_id, name):
    code = (code or "").strip().upper()
    with _db_lock, db() as c:
        cls = c.execute("SELECT * FROM classes WHERE code=?", (code,)).fetchone()
        if not cls: return None
        cur = c.execute("INSERT OR IGNORE INTO class_members(code,user_id,name,joined) VALUES(?,?,?,?)",
                        (code, user_id, name, _now()))
        return cls, cur.rowcount > 0

def transfer_tokens(from_id, to_ids, amount_each, reason):
    """Deduct amount_each*len(to_ids) from sender, grant each. Returns (ok, balance)."""
    to_ids = list(dict.fromkeys(int(u) for u in to_ids if int(u) > 0 and int(u) != int(from_id)))
    if not (1 <= int(amount_each) <= 1000) or not to_ids or len(to_ids) > 1000:
        return False, get_balance(from_id)
    total = amount_each * len(to_ids)
    ensure_user(from_id)
    with _db_lock, db() as c:
        cur = c.execute("UPDATE users SET balance=balance-? WHERE user_id=? AND balance>=?",
                        (total, from_id, total))
        bal = c.execute("SELECT balance FROM users WHERE user_id=?", (from_id,)).fetchone()["balance"]
        if cur.rowcount == 0: return False, bal
        c.execute("INSERT INTO ledger(user_id,delta,reason,created) VALUES(?,?,?,?)",
                  (from_id, -total, reason, _now()))
        for uid in to_ids:
            c.execute("INSERT OR IGNORE INTO users(user_id,name,balance,created) VALUES(?,?,?,?)",
                      (uid, "", FREE_TOKENS, _now()))
            c.execute("UPDATE users SET balance=balance+? WHERE user_id=?", (amount_each, uid))
            c.execute("INSERT INTO ledger(user_id,delta,reason,created) VALUES(?,?,?,?)",
                      (uid, amount_each, reason, _now()))
        return True, bal

def _class_lists(user_id):
    with _db_lock, db() as c:
        mine = c.execute("SELECT * FROM classes WHERE owner_id=? ORDER BY created DESC",
                         (user_id,)).fetchall()
        joined = c.execute("SELECT cl.* FROM classes cl JOIN class_members m ON m.code=cl.code"
                           " WHERE m.user_id=? AND cl.owner_id<>? ORDER BY cl.created DESC",
                           (user_id, user_id)).fetchall()
    return mine, joined

def _class_fetch(code):
    code = (code or "").strip().upper()
    with _db_lock, db() as c:
        cls = c.execute("SELECT * FROM classes WHERE code=?", (code,)).fetchone()
        members = c.execute("SELECT * FROM class_members WHERE code=? ORDER BY joined",
                            (code,)).fetchall() if cls else []
    return cls, members

def _class_home_screen(user_id, prefix=""):
    mine, joined = _class_lists(user_id)
    B = InlineKeyboardButton
    lines = []
    if prefix: lines.append(prefix)
    lines += ["👩‍🏫 فصولي", "",
              "➕ إنشاء فصل جديد — للمعلم",
              "🔑 انضمام لفصل برمز — للطالب"]
    rows = [[B("➕ إنشاء فصل جديد", callback_data="class:create")],
            [B("🔑 انضمام لفصل برمز", callback_data="class:join")]]
    if mine:
        lines.append("\nفصولك:")
        for cl in mine[:8]:
            lines.append(f"• «{cl['name']}» — {cl['code']}")
            rows.append([B(f"👩‍🏫 {cl['name'][:30]} ({cl['code']})",
                           callback_data=f"class:open:{cl['code']}")])
        if len(mine) > 8: lines.append(f"…و{len(mine)-8} فصول أخرى")
    if joined:
        lines.append("\nمنضم إليها:")
        for cl in joined[:8]:
            lines.append(f"• «{cl['name']}» — {cl['code']}")
            rows.append([B(f"🎓 {cl['name'][:30]} ({cl['code']})",
                           callback_data=f"class:open:{cl['code']}")])
        if len(joined) > 8: lines.append(f"…و{len(joined)-8} فصول أخرى")
    if not mine and not joined:
        lines.append("\nما عندك فصول بعد — ابدأ بزر إنشاء أو انضمام 👇")
    rows.append([B("⭐ باقات المعلم/المجموعة", callback_data="menu:buy")])
    rows.append([B("↩️ المزيد والدعم", callback_data="menu:more"),
                 B("🏠 القائمة", callback_data="menu:main")])
    return "\n".join(lines)[:4000], InlineKeyboardMarkup(rows)

async def show_class_home(update, ctx, prefix=""):
    text, kb = _class_home_screen(update.effective_user.id, prefix)
    await update.message.reply_text(text, reply_markup=kb)

async def _class_detail_screen(ctx, user, code, prefix=""):
    cls, members = _class_fetch(code)
    if not cls: return None
    is_owner = cls["owner_id"] == user.id
    is_member = any(m["user_id"] == user.id for m in members)
    if not is_owner and not is_member: return None
    students = [m for m in members if m["user_id"] != cls["owner_id"]]
    B = InlineKeyboardButton
    lines = []
    if prefix: lines.append(prefix)
    lines += [f"👩‍🏫 فصل «{cls['name']}»",
              f"رمز الفصل: {cls['code']}",
              f"الطلاب: {len(students)}"]
    rows = []
    if is_owner:
        me = await ctx.bot.get_me()
        link = f"https://t.me/{me.username}?start=class_{cls['code']}"
        lines += ["", "رابط انضمام الطلاب:", link,
                  "أو يضغط الطالب «انضمام لفصل برمز» ويدخل الرمز فوق."]
        rows += [[B("👥 الطلاب", callback_data=f"class:students:{cls['code']}")],
                 [B("🎁 توزيع توكنز", callback_data=f"class:give:{cls['code']}"),
                  B("📣 إعلان للطلاب", callback_data=f"class:announce:{cls['code']}")]]
    else:
        lines.append("أنت طالب في هذا الفصل 🎓")
        rows.append([B("🚪 مغادرة الفصل", callback_data=f"class:leave:{cls['code']}")])
    rows.append([B("↩️ فصولي", callback_data="class:home"),
                 B("🏠 القائمة", callback_data="menu:main")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)

async def show_class_detail(update, ctx, code, prefix=""):
    screen = await _class_detail_screen(ctx, update.effective_user, code, prefix)
    if not screen:
        await show_class_home(update, ctx, "ما لقينا الفصل، أو ما أنت عضو فيه."); return
    text, kb = screen
    await update.message.reply_text(text, reply_markup=kb)

def _class_students_screen(user, code):
    cls, members = _class_fetch(code)
    if not cls or cls["owner_id"] != user.id: return None
    students = [m for m in members if m["user_id"] != user.id]
    lines = [f"👥 طلاب فصل «{cls['name']}» ({cls['code']}) — {len(students)} طالب"]
    if not students:
        lines.append("ما انضم أحد بعد. شارك رابط/رمز الفصل مع طلابك من صفحة الفصل.")
    for m in students[:50]:
        info = streak_info(m["user_id"])
        lines.append(f"• {m['name'] or m['user_id']} — {info['quizzes']} اختبار، "
                     f"متوسط أفضل {info['best_pct']}%، سلسلة {info['streak']} 🔥")
    B = InlineKeyboardButton
    kb = InlineKeyboardMarkup([
        [B("↩️ رجوع للفصل", callback_data=f"class:open:{cls['code']}"),
         B("👩‍🏫 فصولي", callback_data="class:home")],
        [B("🏠 القائمة الرئيسية", callback_data="menu:main")]])
    return "\n".join(lines)[:4000], kb

async def prompt_class_input(update, ctx, kind, code=None, error=""):
    """Ask for the next typed value (name/code/amount/announcement).
    The prompt edits the tapped message; the answer edits it again."""
    B = InlineKeyboardButton
    cancel = "class:home"
    if kind == "class_create":
        text = ("➕ إنشاء فصل جديد\n\nاكتب اسم الفصل الحين في رسالة وحدة 👇\n"
                "مثال: رياضيات ثالث متوسط")
    elif kind == "class_join":
        text = ("🔑 انضمام لفصل\n\nاكتب رمز الفصل اللي أعطاك إياه معلمك 👇\n"
                "مثال: A1B2C3")
    elif kind == "class_give":
        cls, _ = _class_fetch(code or "")
        text = (f"🎁 توزيع توكنز — فصل «{cls['name'] if cls else ''}»\n\n"
                "اكتب كم توكن لكل طالب 👇\nمثال: 20\n"
                "(ينخصم من رصيدك: العدد × عدد الطلاب)")
        cancel = f"class:open:{code}"
    elif kind == "class_announce":
        cls, _ = _class_fetch(code or "")
        text = (f"📣 إعلان لطلاب فصل «{cls['name'] if cls else ''}»\n\n"
                "اكتب نص الإعلان الحين 👇")
        cancel = f"class:open:{code}"
    else:
        return
    if error: text = error + "\n\n" + text
    kb = InlineKeyboardMarkup([[B("↩️ الرجوع", callback_data=cancel)]])
    sent = await update.message.reply_text(text, reply_markup=kb)
    _set_pending(ctx, kind, sent, prompt=text, cancel=cancel, code=code)

def _extract_class_code(text):
    text = (text or "").strip()
    m = re.search(r"class_([0-9A-Za-z]+)", text)
    if m: return m.group(1).upper()
    found = re.findall(r"[0-9A-Za-z]{4,12}", text)
    return found[-1].upper() if found else ""

def _parse_amount(text):
    digits = str(text or "").translate(
        str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789"))
    m = re.search(r"\d+", digits)
    return int(m.group()) if m else None

async def handle_class_pending(update, ctx, pending, text=None):
    user = update.effective_user
    text = (update.message.text if text is None else text) or ""
    text = text.strip()
    kind, code = pending.get("kind"), pending.get("code")
    touch_user(user.id, display_name(user), update.effective_chat.id)
    if kind == "class_create":
        ok_rate, retry = rate_allowed(user.id, "class_create", 5, 3600)
        if not ok_rate:
            await _retry_pending(update, ctx, pending,
                                 f"⚠️ إنشاء فصول كثير. انتظر {retry//60 + 1} دقيقة."); return
        name = " ".join(text.split())
        if not name or len(name) > 60:
            await _retry_pending(update, ctx, pending,
                                 "⚠️ اكتب اسم فصل من 1 إلى 60 حرف."); return
        ctx.user_data.pop("pending_input", None)
        new_code = await asyncio.to_thread(create_class, user.id, name)
        screen = await _class_detail_screen(ctx, user, new_code,
                                            f"✅ أنشأنا فصل «{name}» 🎉")
        await _edit_prompt(ctx, pending, update, screen[0], screen[1]); return
    if kind == "class_join":
        ok_rate, retry = rate_allowed(user.id, "class_join", 10, 600)
        if not ok_rate:
            await _retry_pending(update, ctx, pending,
                                 f"⚠️ محاولات انضمام كثيرة. انتظر {retry} ثانية."); return
        joined_code = _extract_class_code(text)
        joined = await asyncio.to_thread(join_class, joined_code, user.id,
                                         display_name(user)) if joined_code else None
        if not joined:
            await _retry_pending(update, ctx, pending,
                                 "⚠️ رمز الفصل غير صحيح. تأكد منه واكتبه مرة ثانية."); return
        cls, is_new = joined
        ctx.user_data.pop("pending_input", None)
        screen = await _class_detail_screen(
            ctx, user, cls["code"],
            "✅ انضممت للفصل 🎉" if is_new else "أنت عضو أصلًا في هذا الفصل ✅")
        await _edit_prompt(ctx, pending, update, screen[0], screen[1]); return
    # give / announce: owner only
    cls, members = _class_fetch(code or "")
    if not cls or cls["owner_id"] != user.id:
        ctx.user_data.pop("pending_input", None)
        text2, kb = _class_home_screen(user.id, "ما لقينا الفصل، أو ما أنت صاحبه.")
        await _edit_prompt(ctx, pending, update, text2, kb); return
    students = [m for m in members if m["user_id"] != user.id]
    if kind == "class_give":
        amount = _parse_amount(text)
        if amount is None or not (1 <= amount <= 1000):
            await _retry_pending(update, ctx, pending,
                                 "⚠️ اكتب عدد توكنز صحيح من 1 إلى 1000. مثال: 20"); return
        if not students:
            ctx.user_data.pop("pending_input", None)
            screen = await _class_detail_screen(
                ctx, user, cls["code"], "ما فيه طلاب في الفصل بعد — شارك الرمز/الرابط أولًا.")
            await _edit_prompt(ctx, pending, update, screen[0], screen[1]); return
        ok, bal = await asyncio.to_thread(
            transfer_tokens, user.id, [m["user_id"] for m in students], amount,
            f"class:{cls['code']}")
        if not ok:
            await _retry_pending(
                update, ctx, pending,
                f"⚠️ رصيدك {bal} توكن، وتحتاج {amount*len(students)} لتوزيع {amount} "
                f"على {len(students)} طالب. اكتب عددًا أقل، أو اضغط الرجوع واشحن."); return
        ctx.user_data.pop("pending_input", None)
        for m in students:
            try: await ctx.bot.send_message(
                    m["user_id"], f"🎁 معلمك أضاف لك {amount} توكن في فصل «{cls['name']}» 🪙")
            except Exception: pass
        screen = await _class_detail_screen(
            ctx, user, cls["code"],
            f"✅ وزعنا {amount} توكن على {len(students)} طالب. باقي رصيدك {bal} 🪙")
        await _edit_prompt(ctx, pending, update, screen[0], screen[1]); return
    if kind == "class_announce":
        ok_rate, retry = rate_allowed(user.id, "class_announce", 5, 3600)
        if not ok_rate:
            await _retry_pending(update, ctx, pending,
                                 f"⚠️ إعلانات كثيرة. انتظر {retry//60 + 1} دقيقة."); return
        if not text or len(text) > 2000:
            await _retry_pending(update, ctx, pending,
                                 "⚠️ اكتب إعلانًا من 1 إلى 2000 حرف."); return
        ctx.user_data.pop("pending_input", None)
        sent = 0
        for m in students:
            try:
                await ctx.bot.send_message(m["user_id"],
                                           f"📣 إعلان فصل «{cls['name']}»:\n{text}")
                sent += 1
            except Exception: pass
        screen = await _class_detail_screen(
            ctx, user, cls["code"], f"📣 وصل الإعلان إلى {sent}/{len(students)} طالب.")
        await _edit_prompt(ctx, pending, update, screen[0], screen[1]); return

async def on_class_cb(update, ctx):
    cq = update.callback_query
    await cq.answer()
    if cq.from_user.id in BLOCKED_USERS: return
    ctx.user_data.pop("pending_input", None)
    parts = cq.data.split(":")
    action = parts[1] if len(parts) > 1 else "home"
    code = parts[2].upper() if len(parts) > 2 else None
    shim = _NavUpdate(cq)
    touch_user(cq.from_user.id, display_name(cq.from_user), cq.message.chat_id)
    if action == "create":
        await prompt_class_input(shim, ctx, "class_create")
    elif action == "join":
        await prompt_class_input(shim, ctx, "class_join")
    elif action == "open" and code:
        await show_class_detail(shim, ctx, code)
    elif action == "students" and code:
        screen = _class_students_screen(cq.from_user, code)
        if screen:
            await shim.message.reply_text(screen[0], reply_markup=screen[1])
        else:
            await show_class_detail(shim, ctx, code)
    elif action in ("give", "announce") and code:
        cls, _ = _class_fetch(code)
        if cls and cls["owner_id"] == cq.from_user.id:
            await prompt_class_input(shim, ctx, f"class_{action}", code=code)
        else:
            await show_class_detail(shim, ctx, code)
    elif action == "leave" and code:
        cls, _ = _class_fetch(code)
        name = cls["name"] if cls else code
        B = InlineKeyboardButton
        await shim.message.reply_text(
            f"🚪 مغادرة فصل «{name}»؟\nتقدر ترجع بعدين بالرمز أو الرابط.",
            reply_markup=InlineKeyboardMarkup([
                [B("نعم، غادر الفصل", callback_data=f"class:leave_confirm:{code}")],
                [B("↩️ رجوع للفصل", callback_data=f"class:open:{code}")]]))
    elif action == "leave_confirm" and code:
        cls, _ = _class_fetch(code)
        if cls and cls["owner_id"] != cq.from_user.id:
            with _db_lock, db() as c:
                c.execute("DELETE FROM class_members WHERE code=? AND user_id=?",
                          (code, cq.from_user.id))
            await show_class_home(shim, ctx, f"طلعت من فصل «{cls['name']}».")
        else:
            await show_class_home(shim, ctx)
    else:
        await show_class_home(shim, ctx)

async def class_cmd(update, ctx):
    """Button-first class flow; legacy subcommands still work but are
    never required — every step is reachable from buttons/prompts."""
    if blocked(update): return
    user = update.effective_user
    touch_user(user.id, display_name(user), update.effective_chat.id)
    ctx.user_data.pop("pending_input", None)
    args = ctx.args or []
    sub = args[0].lower() if args else "list"
    if sub == "create":
        name = " ".join(args[1:]).strip()
        if name:
            code = await asyncio.to_thread(create_class, user.id, name[:60])
            await show_class_detail(update, ctx, code, f"✅ أنشأنا فصل «{name[:60]}» 🎉")
        else:
            await prompt_class_input(update, ctx, "class_create")
        return
    if sub == "join":
        if len(args) > 1:
            joined = await asyncio.to_thread(join_class, args[1], user.id,
                                             display_name(user))
            if joined:
                cls, is_new = joined
                await show_class_detail(
                    update, ctx, cls["code"],
                    "✅ انضممت للفصل 🎉" if is_new else "أنت عضو أصلًا في هذا الفصل ✅")
            else:
                await prompt_class_input(update, ctx, "class_join",
                                         error="⚠️ رمز الفصل غير صحيح.")
        else:
            await prompt_class_input(update, ctx, "class_join")
        return
    if sub in ("students", "give", "announce", "leave"):
        if len(args) < 2:
            await show_class_home(update, ctx, "اختر فصلًا من الأزرار 👇"); return
        code = args[1].strip().upper()
        if sub == "students":
            screen = _class_students_screen(user, code)
            if screen:
                await update.message.reply_text(screen[0], reply_markup=screen[1])
            else:
                await show_class_detail(update, ctx, code)
            return
        if sub == "leave":
            cls, _ = _class_fetch(code)
            B = InlineKeyboardButton
            await update.message.reply_text(
                f"🚪 مغادرة فصل «{cls['name'] if cls else code}»؟",
                reply_markup=InlineKeyboardMarkup([
                    [B("نعم، غادر الفصل", callback_data=f"class:leave_confirm:{code}")],
                    [B("↩️ رجوع للفصل", callback_data=f"class:open:{code}")]]))
            return
        # give / announce: value from args if present, else prompt for it
        value = " ".join(args[2:]).strip()
        if value:
            pending = {"kind": f"class_{sub}", "code": code, "chat_id": None,
                       "message_id": None, "prompt": "", "cancel": f"class:open:{code}"}
            await handle_class_pending(update, ctx, pending, text=value)
        else:
            await prompt_class_input(update, ctx, f"class_{sub}", code=code)
        return
    await show_class_home(update, ctx)

# ---------- streaks / badges ----------
async def badges_cmd(update, ctx):
    if blocked(update): return
    user = update.effective_user
    touch_user(user.id, display_name(user), update.effective_chat.id)
    info = streak_info(user.id)
    earned, locked = badges_for(info)
    lines = [f"🔥 سلسلة مذاكرتك: {info['streak']} يوم (الأفضل {info['best_streak']})",
             f"📊 اختبارات: {info['quizzes']} | نقاط: {info['points']} | أفضل نتيجة: {info['best_pct']}%",
             "\n🏅 شاراتك:"]
    lines += [f"✅ {b}" for b in earned] or ["لسا ما كسبت شارات — كمّل أول اختبار 🌱"]
    if locked:
        lines.append("\n🔒 شارات قادمة:")
        lines += [f"• {b}" for b in locked]
    lines.append("\nحافظ على سلسلتك: أي اختبار كل يوم يحسب يوم مذاكرة 🔥")
    await update.message.reply_text("\n".join(lines),
                                    reply_markup=_back_kb("study", "↩️ حسابي وتقدمي"))

# ---------- weakness analysis ----------
async def weakness_cmd(update, ctx):
    if blocked(update): return
    uid = update.effective_user.id
    def fetch():
        with _db_lock, db() as c:
            mistakes = c.execute("SELECT question FROM mistakes WHERE user_id=? ORDER BY id DESC LIMIT 100",
                                 (uid,)).fetchall()
            by_mode = c.execute("SELECT mode, COUNT(*) n, AVG(pct) avg_pct FROM results"
                                " WHERE user_id=? GROUP BY mode ORDER BY avg_pct", (uid,)).fetchall()
            by_diff = c.execute("SELECT difficulty, COUNT(*) n, AVG(pct) avg_pct FROM results"
                                " WHERE user_id=? GROUP BY difficulty ORDER BY avg_pct", (uid,)).fetchall()
            agg = c.execute("SELECT COUNT(*) n, AVG(pct) avg_pct FROM results WHERE user_id=?",
                            (uid,)).fetchone()
            return mistakes, by_mode, by_diff, agg
    mistakes, by_mode, by_diff, agg = await asyncio.to_thread(fetch)
    if not agg["n"]:
        await update.message.reply_text("ما عندك نتائج بعد لتحليل نقاط الضعف. كمّل كم اختبار أولًا 📝",
                                        reply_markup=_back_kb("study", "↩️ حسابي وتقدمي")); return
    from collections import Counter
    counter = Counter()
    for r in mistakes:
        for term in _terms(r["question"]):
            if len(term) > 2: counter[term] += 1
    mode_ar = {"quiz": "عادي", "timed": "مؤقت ⏱", "truefalse": "صح/خطأ", "exam": "امتحان 🎓",
               "mistakes": "مراجعة أخطاء", "challenge": "تحدي ⚔️", "group": "مجموعة 👥"}
    lines = [f"🎯 تحليل نقاط الضعف\nمتوسطك العام: {round(agg['avg_pct'] or 0)}% في {agg['n']} اختبار",
             f"أخطاء محفوظة للمراجعة: {len(mistakes)}"]
    if by_mode:
        lines.append("\nأداؤك حسب النوع (الأضعف أولًا):")
        for r in by_mode:
            lines.append(f"• {mode_ar.get(r['mode'], r['mode'])}: {round(r['avg_pct'] or 0)}% ({r['n']} اختبار)")
    if by_diff:
        lines.append("\nأداؤك حسب المستوى:")
        for r in by_diff:
            lines.append(f"• {DIFFICULTIES.get(r['difficulty'] or 'medium', r['difficulty'])}: "
                         f"{round(r['avg_pct'] or 0)}% ({r['n']} اختبار)")
    if counter:
        lines.append("\nأكثر المصطلحات تكرارًا في أخطائك (ركّز عليها):")
        lines.append("، ".join(f"{t} ({n})" for t, n in counter.most_common(10)))
    lines.append("\n💡 خطة سريعة: أعد اختبار أخطائك، ثم أعد اختبار نفس المحتوى بمستوى أسهل، "
                 "ثم ارفع المستوى تدريجيًا. وبطاقات الحفظ تثبّت المصطلحات.")
    B = InlineKeyboardButton
    await update.message.reply_text("\n".join(lines)[:4000], reply_markup=InlineKeyboardMarkup([
        [B("🔁 إعادة اختبار الأخطاء", callback_data="mistakes:retry")],
        [B("↩️ حسابي وتقدمي", callback_data="menu:study"),
         B("🏠 القائمة", callback_data="menu:main")]]))

# ---------- group mode (quiz inside a Telegram group) ----------
@dataclass
class GroupSession:
    starter_id: int = 0
    questions: list = field(default_factory=list)
    idx: int = 0
    scores: dict = field(default_factory=dict)
    names: dict = field(default_factory=dict)
    answered: set = field(default_factory=set)
    per_q_seconds: int = 30
    message_id: int = 0
    task: object = None
    finished: bool = False

GROUP_SESSIONS: dict[int, GroupSession] = {}

async def groupquiz_cmd(update, ctx):
    if blocked(update): return
    chat = update.effective_chat
    user = update.effective_user
    if chat.type == "private":
        await update.message.reply_text(
            "👥 وضع المجموعة\n\n"
            "يشتغل داخل قروب تلجرام.\n"
            "أضف البوت للقروب وأرسل المحتوى هناك،\n"
            "ثم اختر وضع المجموعة.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("👩‍🏫 فصولي/مجموعاتي", callback_data="menu:class")],
                [InlineKeyboardButton("↩️ المزيد والدعم", callback_data="menu:more"),
                 InlineKeyboardButton("🏠 القائمة", callback_data="menu:main")]])); return
    text = ctx.user_data.get("last_text")
    if not text or social_or_short_kind(text):
        await update.message.reply_text(
            "أرسل المحتوى (PDF/نص/صورة) هنا في القروب أولًا، ثم اكتب /groupquiz 👥"); return
    nums = [int(a) for a in ctx.args if a.isdigit()]
    count = max(1, min(nums[0] if nums else DEFAULT_QUESTIONS, MAX_QUESTIONS))
    seconds = max(10, min(nums[1] if len(nums) > 1 else DEFAULT_TIMER, 120))
    if len(text) > MAX_TEXT_CHARS:
        await update.message.reply_text(
            f"⚠️ المحتوى أكبر من الحد الأقصى ({MAX_TEXT_CHARS:,} حرف). قسّمه وأرسله من جديد."); return
    size_fee = content_cost_breakdown(text_chars=len(text), include_processing=False)["total"]
    cost = cost_for("quiz", count, content_fee=size_fee)
    ok, bal = charge(user.id, display_name(user), cost, f"groupquiz:chars{len(text)}")
    if not ok:
        await update.message.reply_text(
            f"🪙 رصيدك {bal} توكن، واختبار المجموعة يحتاج {cost} "
            f"(الأساسي {count*COST_PER_QUESTION} + الحجم {size_fee}) — ينقصك {cost-bal}."); return
    async with _generation_sem:
        qs = await asyncio.to_thread(make_questions, text, count,
                                     get_difficulty(user.id), get_language(user.id))
    if not qs:
        refund(user.id, cost, "groupquiz")
        await update.message.reply_text("ما قدرت أطلع أسئلة من المحتوى، ورجعنا التوكنز."); return
    old = GROUP_SESSIONS.pop(chat.id, None)
    if old and old.task and not old.task.done(): old.task.cancel()
    GROUP_SESSIONS[chat.id] = GroupSession(starter_id=user.id, questions=qs, per_q_seconds=seconds)
    intro = (f"👥 اختبار مجموعة: {len(qs)} أسئلة، {seconds} ثانية لكل سؤال. خصمنا {cost} توكن (باقي {bal}). "
             "كل عضو يجاوب مرة وحدة لكل سؤال، والصحيحة بنقطة. جاهزين؟ 🎯")
    if isinstance(update.message, _NavMessage):
        GROUP_SESSIONS[chat.id].message_id = update.message.message_id
    await send_group_question(chat.id, ctx, intro=intro)

async def send_group_question(chat_id, ctx, intro=""):
    g = GROUP_SESSIONS.get(chat_id)
    if not g or g.finished: return
    q = g.questions[g.idx]
    g.answered = set()
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"{chr(65+i)}. {opt}", callback_data=f"gans:{g.idx}:{i}")]
         for i, opt in enumerate(q.options)]
        + [[InlineKeyboardButton("⏭ إنهاء السؤال الآن (للبادئ)", callback_data="group:skip"),
            InlineKeyboardButton("↩️ الرجوع (للبادئ)", callback_data="group:cancel")]])
    body = (intro + "\n\n" if intro else "") + f"👥 السؤال {g.idx+1}/{len(g.questions)} ⏱ {g.per_q_seconds} ثانية\n\n{q.text}"
    if g.message_id:
        try:
            await ctx.bot.edit_message_text(body[:4096], chat_id=chat_id,
                                            message_id=g.message_id, reply_markup=kb)
        except Exception as e:
            if "not modified" not in str(e).lower():
                msg = await ctx.bot.send_message(chat_id, body, reply_markup=kb)
                g.message_id = msg.message_id
    else:
        msg = await ctx.bot.send_message(chat_id, body, reply_markup=kb)
        g.message_id = msg.message_id
    g.task = asyncio.create_task(_group_timeout(chat_id, ctx, g.idx))

async def _group_timeout(chat_id, ctx, idx):
    g = GROUP_SESSIONS.get(chat_id)
    if not g: return
    try: await asyncio.sleep(g.per_q_seconds)
    except asyncio.CancelledError: return
    if GROUP_SESSIONS.get(chat_id) is g and g.idx == idx and not g.finished:
        await reveal_group_question(chat_id, ctx)

async def reveal_group_question(chat_id, ctx):
    g = GROUP_SESSIONS.get(chat_id)
    if not g or g.finished: return
    if g.task and not g.task.done(): g.task.cancel()
    q = g.questions[g.idx]
    board = sorted(g.scores.items(), key=lambda kv: -kv[1])
    board_text = "\n".join(f"{i+1}. {g.names.get(uid, uid)} — {pts} نقطة"
                           for i, (uid, pts) in enumerate(board[:10])) or "لسا ما فيه نقاط."
    body = (f"👥 السؤال {g.idx+1}/{len(g.questions)}\n\n{q.text}\n\n"
            f"✅ الصحيحة: {chr(65+q.correct)}. {q.options[q.correct]}\n{q.explanation}\n\n"
            f"🏆 الترتيب:\n{board_text}")
    last = g.idx + 1 >= len(g.questions)
    kb = InlineKeyboardMarkup([[InlineKeyboardButton(
        "🏁 النتيجة (للبادئ)" if last else "التالي ⏭ (للبادئ)",
        callback_data="group:next")]])
    try:
        await ctx.bot.edit_message_text(body[:4096], chat_id=chat_id,
                                        message_id=g.message_id, reply_markup=kb)
    except Exception as e:
        if "not modified" not in str(e).lower():
            log.warning("group reveal edit failed: %s", redact(e))

async def finish_group(chat_id, ctx):
    g = GROUP_SESSIONS.pop(chat_id, None)
    if not g: return
    g.finished = True
    board = sorted(g.scores.items(), key=lambda kv: -kv[1])
    for uid, pts in board:
        await asyncio.to_thread(save_result, uid, g.names.get(uid, ""), pts,
                                len(g.questions), 0, "group")
        await asyncio.to_thread(update_streak, uid, g.names.get(uid, ""))
    medals = ["🥇", "🥈", "🥉"]
    lines = ["👥 انتهى اختبار المجموعة! 🏁", "🏆 النتيجة النهائية:"]
    if board:
        for i, (uid, pts) in enumerate(board):
            lines.append(f"{medals[i] if i < 3 else str(i+1)+'.'} {g.names.get(uid, uid)} — "
                         f"{pts}/{len(g.questions)} نقطة")
        lines.append(f"\nمبروك {g.names.get(board[0][0], '')} 🎉")
    else:
        lines.append("ما أحد جاوب 😅 جرّبوا مرة ثانية")
    try:
        await ctx.bot.edit_message_text("\n".join(lines)[:4096], chat_id=chat_id,
                                        message_id=g.message_id)
    except Exception as e:
        if "not modified" not in str(e).lower():
            await ctx.bot.send_message(chat_id, "\n".join(lines))

async def on_group_answer(update, ctx):
    cq = update.callback_query
    chat_id = cq.message.chat_id
    g = GROUP_SESSIONS.get(chat_id)
    ctx.user_data.pop("pending_input", None)
    if cq.data == "group:cancel":
        if g and cq.from_user.id == g.starter_id:
            await cq.answer("أُلغي اختبار المجموعة.")
            if g.task and not g.task.done(): g.task.cancel()
            GROUP_SESSIONS.pop(chat_id, None)
            await _cq_edit(cq, "✖️ أُلغي اختبار المجموعة.")
        else:
            await cq.answer("زر الرجوع للبادئ فقط 🙏", show_alert=True)
        return
    if cq.data == "group:next":
        if g and cq.from_user.id == g.starter_id:
            await cq.answer()
            g.idx += 1
            if g.idx < len(g.questions):
                await send_group_question(chat_id, ctx)
            else:
                await finish_group(chat_id, ctx)
        else:
            await cq.answer("زر التالي للبادئ فقط 🙏", show_alert=True)
        return
    if cq.data == "group:skip":
        if g and cq.from_user.id == g.starter_id:
            await cq.answer("ننهي السؤال…")
            await reveal_group_question(chat_id, ctx)
        else:
            await cq.answer("زر الإنهاء للبادئ فقط 🙏", show_alert=True)
        return
    if not g or g.finished:
        await cq.answer("ما فيه اختبار مجموعة شغال.", show_alert=True); return
    parts = cq.data.split(":")
    if (len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit()
            or int(parts[1]) != g.idx or g.idx >= len(g.questions)
            or int(parts[2]) >= len(g.questions[g.idx].options)):
        await cq.answer("هذا سؤال قديم.", show_alert=True); return
    uid = cq.from_user.id
    if uid in BLOCKED_USERS:
        await cq.answer("محظور.", show_alert=True); return
    if uid in g.answered:
        await cq.answer("جاوبت على هذا السؤال خلاص ✅", show_alert=True); return
    g.answered.add(uid)
    g.names[uid] = display_name(cq.from_user)
    g.scores.setdefault(uid, 0)
    if int(parts[2]) == g.questions[g.idx].correct:
        g.scores[uid] += 1
    await cq.answer("سُجّلت إجابتك ✅ النتيجة بعد انتهاء الوقت.")



# ---------- user support / reports ----------
async def send_support(update, ctx, text, pending=None):
    user = update.effective_user
    text = (text or "").strip()[:2000]
    if not text:
        await update.message.reply_text(
            "اكتب مشكلتك أو بلاغك في رسالة وحدة 👇",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("↩️ الرجوع", callback_data="menu:main")]]))
        return
    ok_rate, retry = rate_allowed(user.id, "support", 3, 3600)
    if not ok_rate:
        await update.message.reply_text(
            f"وصلتنا بلاغات كثيرة منك. انتظر {retry//60 + 1} دقيقة ثم أرسل من جديد 🙏",
            reply_markup=main_menu_kb(user.id)); return
    touch_user(user.id, display_name(user), update.effective_chat.id)
    with _db_lock, db() as c:
        cur = c.execute("INSERT INTO support_tickets(user_id,name,username,text,created) VALUES(?,?,?,?,?)",
                        (user.id, display_name(user), user.username or "", text, _now()))
        ticket_id = cur.lastrowid
    uname = f"@{user.username}" if user.username else "بدون معرف"
    await notify_admins(ctx,
        f"🆘 دعم/بلاغ جديد #{ticket_id}\nالمستخدم: {display_name(user)} ({uname}) — id {user.id}\n"
        f"الرسالة: {text}\n\nللرد عليه: /reply {user.id} نص الرد")
    done = f"✅ وصلت رسالتك للإدارة (رقم البلاغ #{ticket_id}). بنرد عليك هنا إن شاء الله."
    if pending:
        await _edit_prompt(ctx, pending, update, done, main_menu_kb())
    else:
        await update.message.reply_text(done, reply_markup=main_menu_kb())

async def support_cmd(update, ctx):
    if blocked(update): return
    if ctx.args:
        await send_support(update, ctx, " ".join(ctx.args)); return
    text = "🆘 اكتب مشكلتك أو بلاغك في رسالة وحدة الحين، وبنحوّلها للإدارة مباشرة 👇"
    sent = await update.message.reply_text(
        text, reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("↩️ الرجوع", callback_data="menu:main")]]))
    _set_pending(ctx, "support", sent, prompt=text, cancel="menu:main")

async def handle_pending_input(update, ctx):
    """Route a typed answer to the prompt that asked for it (class/support).
    Returns True if consumed. Typing «إلغاء» cancels any prompt."""
    pending = ctx.user_data.get("pending_input")
    if not pending: return False
    text = (update.message.text or "").strip()
    if text in ("إلغاء", "الغاء", "cancel", "Cancel", "↩️ الرجوع"):
        ctx.user_data.pop("pending_input", None)
        await _edit_prompt(ctx, pending, update,
                           "أُلغي.\n" + MAIN_MENU_TEXT, main_menu_kb())
        return True
    kind = pending.get("kind", "")
    if kind.startswith("class_"):
        await handle_class_pending(update, ctx, pending); return True
    if kind == "support":
        if not text:
            await _retry_pending(update, ctx, pending, "⚠️ اكتب رسالتك أولًا."); return True
        ctx.user_data.pop("pending_input", None)
        await send_support(update, ctx, text, pending=pending); return True
    ctx.user_data.pop("pending_input", None)
    return False

async def reply_cmd(update, ctx):
    if not await require_admin(update): return
    if len(ctx.args) < 2 or not ctx.args[0].isdigit():
        await update.message.reply_text("الاستخدام: /reply <user_id> نص الرد"); return
    uid = int(ctx.args[0]); text = " ".join(ctx.args[1:]).strip()[:3500]
    if uid <= 0 or not text:
        await update.message.reply_text("الاستخدام: /reply <user_id> نص الرد"); return
    try:
        await ctx.bot.send_message(uid, f"💬 رد من إدارة بوت الاختبارات:\n{text}")
    except Exception:
        await update.message.reply_text("ما قدرت أوصل الرد للمستخدم (يمكن حظر البوت)."); return
    with _db_lock, db() as c:
        c.execute("UPDATE support_tickets SET status='answered' WHERE user_id=? AND status='open'", (uid,))
    await update.message.reply_text(f"✅ وصل ردك للمستخدم {uid}.")

async def tickets_cmd(update, ctx):
    if not await require_admin(update): return
    with _db_lock, db() as c:
        rows = c.execute("SELECT * FROM support_tickets ORDER BY id DESC LIMIT 15").fetchall()
    if not rows:
        await update.message.reply_text("ما فيه بلاغات دعم بعد 🆘", reply_markup=admin_kb()); return
    lines = ["🆘 آخر بلاغات الدعم:"]
    for r in rows:
        lines.append(f"#{r['id']} [{r['status']}] {r['name'] or r['user_id']} (id {r['user_id']}): {r['text'][:160]}")
    lines.append("\nللرد: /reply <user_id> نص الرد")
    await update.message.reply_text("\n".join(lines)[:4000], reply_markup=admin_kb())


# ---------- auto backup / error monitoring / status ----------
def backup_dir():
    if BACKUP_DIR: return BACKUP_DIR
    return os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "backups")

def list_backups():
    d = backup_dir()
    try:
        files = [os.path.join(d, f) for f in os.listdir(d)
                 if f.startswith("quiz-") and f.endswith(".db")]
        return sorted(files, key=os.path.getmtime, reverse=True)
    except Exception:
        return []

def make_backup():
    """Consistent SQLite backup via the backup API + rotation. Returns path.
    Backup contains balances/user data: private perms, unique name, atomic
    rename, integrity check before it counts as a backup."""
    d = backup_dir(); os.makedirs(d, exist_ok=True)
    try: os.chmod(d, 0o700)
    except Exception: pass
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    dest_path = os.path.join(d, f"quiz-{stamp}-{secrets.token_hex(3)}.db")
    tmp_path = dest_path + ".tmp"
    with _db_lock:
        src = sqlite3.connect(DB_PATH); dst = sqlite3.connect(tmp_path)
        try:
            src.backup(dst)
            ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
            if ok != "ok":
                raise RuntimeError("backup integrity check failed")
        finally:
            dst.close(); src.close()
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, dest_path)
    for old in list_backups()[max(BACKUP_KEEP, 1):]:
        try: os.remove(old)
        except Exception: pass
    return dest_path

def backup_due():
    if BACKUP_INTERVAL_HOURS <= 0: return False
    files = list_backups()
    if not files: return True
    return time.time() - os.path.getmtime(files[0]) >= BACKUP_INTERVAL_HOURS * 3600

async def backup_cmd(update, ctx):
    if not await require_admin(update): return
    ok_rate, retry = rate_allowed(update.effective_user.id, "backup", 3, 3600)
    if not ok_rate:
        await update.message.reply_text(f"نسخ احتياطية كثيرة. انتظر {retry//60 + 1} دقيقة."); return
    await update.message.reply_text("أجهز نسخة احتياطية من قاعدة البيانات… 💾")
    try:
        path = await asyncio.to_thread(make_backup)
    except Exception:
        log.exception("manual backup failed")
        await update.message.reply_text("فشل النسخ الاحتياطي. راجع السجلات.",
                                        reply_markup=admin_kb()); return
    size_kb = os.path.getsize(path) // 1024
    with open(path, "rb") as f:
        await update.message.reply_document(
            InputFile(f, filename=os.path.basename(path)),
            caption=(f"💾 نسخة احتياطية ({size_kb} KB). ⚠️ سرية: فيها بيانات المستخدمين والأرصدة والمدفوعات. "
                     "احفظها خارج الاستضافة في مكان آمن، لا تشاركها ولا ترفعها لأي مكان عام."),
            reply_markup=admin_kb())
    await notify_admins(ctx, f"💾 سوّى الأدمن نسخة احتياطية يدوية: {os.path.basename(path)} ({size_kb} KB)",
                        exclude_id=update.effective_user.id)

def status_data():
    data = {"ok": True, "uptime_seconds": int(time.time() - START_TIME),
            "errors": ERROR_COUNT, "db_ok": False, "users": None,
            "quizzes": None, "last_backup": None, "time_utc": _now(),
            "llm": llm_provider()}
    try:
        with _db_lock, db() as c:
            c.execute("SELECT 1").fetchone()
            data["db_ok"] = True
            data["users"] = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
            data["quizzes"] = c.execute("SELECT COUNT(*) n FROM results").fetchone()["n"]
    except Exception:
        data["ok"] = False
    files = list_backups()
    if files:
        data["last_backup"] = datetime.fromtimestamp(
            os.path.getmtime(files[0]), timezone.utc).isoformat()
    return data

def status_html():
    d = status_data()
    up = d["uptime_seconds"]; days, rem = divmod(up, 86400); hrs, rem = divmod(rem, 3600); mins = rem // 60
    return f"""<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<title>حالة بوت الاختبارات</title><meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{{font-family:sans-serif;background:#0f172a;color:#e2e8f0;text-align:center;padding:40px}}
.card{{background:#1e293b;border-radius:16px;padding:24px;max-width:480px;margin:auto}}
.ok{{color:#4ade80}}.bad{{color:#f87171}}</style></head><body><div class="card">
<h1>📝 بوت الاختبارات</h1>
<p class="{'ok' if d['ok'] else 'bad'}">{'✅ يعمل' if d['ok'] else '⚠️ فيه مشكلة'}</p>
<p>مدة التشغيل: {days} يوم {hrs} ساعة {mins} دقيقة</p>
<p>قاعدة البيانات: {'✅ سليمة' if d['db_ok'] else '❌ خطأ'}</p>
<p>المستخدمون: {d['users']} | الاختبارات المنجزة: {d['quizzes']}</p>
<p>آخر نسخة احتياطية: {d['last_backup'] or 'لا يوجد بعد'}</p>
<p>أخطاء منذ التشغيل: {d['errors']}</p></div></body></html>"""

def start_status_server(host=None, port=None):
    host = STATUS_HOST if host is None else host
    port = STATUS_PORT if port is None else port
    if port <= 0: return None
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            if path in ("/", "/health", "/healthz"):
                # Public liveness only: no counts, errors, backup or LLM detail.
                body = json.dumps({"ok": status_data()["db_ok"]}).encode()
                ctype = "application/json"
            elif path in ("/status", "/api/status"):
                token = os.getenv("QUIZ_STATUS_TOKEN", "")
                provided = self.headers.get("X-Status-Token", "")
                if not token or not secrets.compare_digest(provided, token):
                    self.send_response(401); self.end_headers()
                    self.wfile.write(b"unauthorized"); return
                if path == "/api/status":
                    body, ctype = json.dumps(status_data()).encode(), "application/json"
                else:
                    body, ctype = status_html().encode(), "text/html; charset=utf-8"
            else:
                self.send_response(404); self.end_headers(); return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers(); self.wfile.write(body)
        def log_message(self, *args): pass
    try:
        server = ThreadingHTTPServer((host, port), Handler)
    except Exception:
        log.exception("status server failed to start on %s:%s", host, port); return None
    threading.Thread(target=server.serve_forever, daemon=True, name="status-server").start()
    log.info("Health/status server on %s:%s (/health public; /status needs X-Status-Token)",
             host, port)
    return server

async def status_cmd(update, ctx):
    if blocked(update): return
    d = await asyncio.to_thread(status_data)
    up = d["uptime_seconds"]; days, rem = divmod(up, 86400); hrs, rem = divmod(rem, 3600); mins = rem // 60
    lines = [f"{'✅ البوت يعمل' if d['ok'] else '⚠️ فيه مشكلة'}",
             f"مدة التشغيل: {days} يوم {hrs} ساعة {mins} دقيقة",
             f"قاعدة البيانات: {'سليمة ✅' if d['db_ok'] else 'خطأ ❌'}"]
    if update.effective_user.id in ADMIN_IDS:
        lines += [f"المستخدمون: {d['users']} | اختبارات منجزة: {d['quizzes']}",
                  f"أخطاء منذ التشغيل: {d['errors']}",
                  f"آخر نسخة احتياطية: {(d['last_backup'] or 'لا يوجد')[:19]}",
                  f"الذكاء الاصطناعي: {d['llm']}",
                  f"صفحة الحالة: المنفذ {STATUS_PORT} (/status و /health)"]
    await update.message.reply_text("\n".join(lines), reply_markup=main_menu_kb())

async def error_handler(update, ctx):
    global ERROR_COUNT
    ERROR_COUNT += 1
    err = ctx.error
    log.error("Unhandled error: %s: %s", type(err).__name__ if err else "unknown",
              redact(err))
    key = type(err).__name__ if err else "unknown"
    now = time.time()
    if now - _last_error_alert.get(key, 0) < ERROR_ALERT_COOLDOWN:
        return
    _last_error_alert[key] = now
    who = ""
    try:
        if update and getattr(update, "effective_user", None):
            who = f"\nالمستخدم: {update.effective_user.id}"
    except Exception: pass
    await notify_admins(ctx,
        f"🚨 خطأ في البوت ({key})\n{redact(err)[:500]}{who}\n"
        f"إجمالي الأخطاء منذ التشغيل: {ERROR_COUNT}. التفاصيل في سجلات الاستضافة.")

# ---------- main menu UX ----------
# Menu text above the buttons: a title, a blank line, then one short line
# per button (same emoji + name as the button, em dash, few-word hint).
# Short lines keep Arabic RTL rendering tidy and avoid wrapping/crowding;
# no slash lists or parentheticals. Navigation edits the same message.
MENU_TEXTS = {
 "ar": {
  "main": ("🏠 القائمة الرئيسية\n"
    "\n"
    "📝 اختبار — من ملف أو صورة أو نص\n"
    "🪙 التوكنز — رصيدك والشراء\n"
    "👤 حسابي وتقدمي — نتائجك وأخطاؤك\n"
    "⚙️ الإعدادات — المستوى واللغة والتذكير\n"
    "🎁 المزيد والدعم — تحديات وفصول ومساعدة"),
  "tests": ("📝 اختبار\n"
    "\n"
    "📝 اختيار من متعدد — تصحيح وشرح فوري\n"
    "✅❌ صح / خطأ — عبارات سريعة\n"
    "🎓 امتحان — النتيجة في النهاية\n"
    "⏱ اختبار مؤقت — وقت لكل سؤال\n"
    "🃏 بطاقات حفظ — حفظ ومراجعة\n"
    "🗒 ملخص المحتوى — أهم النقاط"),
  "tokens": ("🪙 التوكنز\n"
    "\n"
    "🪙 رصيدي — كم باقي عندك\n"
    "⭐ شراء توكنز — باقات بالنجوم\n"
    "🎁 دعوة صديق — توكنز مجانية"),
  "study": ("👤 حسابي وتقدمي\n"
    "\n"
    "🔍 أخطائي — راجعها وأعدها\n"
    "📊 نتائجي — آخر اختباراتك\n"
    "🏆 الترتيب — الأفضل بالنقاط\n"
    "🎯 نقاط ضعفي — وين تركز\n"
    "🔥 سلسلتي وشاراتي — أيامك وإنجازاتك"),
  "more": ("🎁 المزيد والدعم\n"
    "\n"
    "⚔️ تحدي صديق — نفس أسئلتك له\n"
    "👩‍🏫 فصولي — إنشاء أو انضمام برمز\n"
    "👥 وضع المجموعة — اختبار في قروب\n"
    "🆘 دعم / بلاغ — رسالة للإدارة\n"
    "❓ مساعدة — شرح الميزات"),
 },
 "en": {
  "main": ("🏠 Main menu\n"
    "\n"
    "📝 Quiz — from a file, image or text\n"
    "🪙 Tokens — balance and buying\n"
    "👤 My account — results and mistakes\n"
    "⚙️ Settings — level, language, reminders\n"
    "🎁 More & support — challenges, classes, help"),
  "tests": ("📝 Quiz\n"
    "\n"
    "📝 Multiple choice — instant marking\n"
    "✅❌ True / False — quick statements\n"
    "🎓 Exam — result at the end\n"
    "⏱ Timed quiz — time per question\n"
    "🃏 Flashcards — memorise and review\n"
    "🗒 Summary — the key points"),
  "tokens": ("🪙 Tokens\n"
    "\n"
    "🪙 My balance — what is left\n"
    "⭐ Buy tokens — packs with Stars\n"
    "🎁 Invite a friend — free tokens"),
  "study": ("👤 My account & progress\n"
    "\n"
    "🔍 My mistakes — review and retry\n"
    "📊 My results — recent quizzes\n"
    "🏆 Leaderboard — top by points\n"
    "🎯 My weak points — where to focus\n"
    "🔥 Streak & badges — days and wins"),
  "more": ("🎁 More & support\n"
    "\n"
    "⚔️ Challenge a friend — your questions\n"
    "👩‍🏫 My classes — create or join by code\n"
    "👥 Group mode — quiz in a group\n"
    "🆘 Support / report — message admins\n"
    "❓ Help — every feature explained"),
 },
}

def limits_short_text(ui="ar"):
    """One tidy caps line for the tests menu (full pricing stays on the
    send-content prompt, balance and buy screens)."""
    if ui == "en":
        return (f"📏 Max: PDF {MAX_PDF_MB:g} MB, {MAX_PDF_PAGES} pages\n"
                f"text {MAX_TEXT_CHARS:,} chars · image {MAX_IMAGE_MB:g} MB")
    return (f"📏 الحد الأقصى: ملف {MAX_PDF_MB:g} ميجا، {MAX_PDF_PAGES} صفحة\n"
            f"نص {MAX_TEXT_CHARS:,} حرف · صورة {MAX_IMAGE_MB:g} ميجا")

def menu_text(name, user_id=None):
    """Menu message in the user's bot (UI) language; settings shows current choices."""
    ui = ui_lang(user_id) if user_id else "ar"
    if name == "settings":
        qlang = LANGUAGES[get_language(user_id)] if user_id else LANGUAGES["auto"]
        blang = UI_LANGUAGES[ui]
        if ui == "en":
            return ("⚙️ Settings\n"
                    "\n"
                    "🎚 Difficulty — easy, medium, hard\n"
                    f"🌐 Question language — {qlang}\n"
                    f"🗣 Bot language — {blang}\n"
                    "⏰ Study reminder — daily nudge\n"
                    "🔔 Come-back alerts — if you are away")
        return ("⚙️ الإعدادات\n"
                "\n"
                "🎚 مستوى الصعوبة — سهل، متوسط، صعب\n"
                f"🌐 لغة الأسئلة — {qlang}\n"
                f"🗣 لغة البوت — {blang}\n"
                "⏰ تذكير مذاكرة — تنبيه يومي\n"
                "🔔 إشعارات العودة — إذا غبت")
    if name == "tests":
        return MENU_TEXTS[ui][name] + "\n\n" + limits_short_text(ui)
    return MENU_TEXTS[ui][name]

# Back-compat constants (Arabic defaults)
MAIN_MENU_TEXT = MENU_TEXTS["ar"]["main"]
TESTS_MENU_TEXT = MENU_TEXTS["ar"]["tests"]
TOKENS_MENU_TEXT = MENU_TEXTS["ar"]["tokens"]
STUDY_MENU_TEXT = MENU_TEXTS["ar"]["study"]
SETTINGS_MENU_TEXT = menu_text("settings")
MORE_MENU_TEXT = MENU_TEXTS["ar"]["more"]

_BACK_LABELS = {
 "ar": {"main": "🏠 القائمة الرئيسية", "settings": "↩️ الإعدادات", "tokens": "↩️ التوكنز",
        "study": "↩️ حسابي وتقدمي", "tests": "↩️ أنواع الاختبار", "more": "↩️ المزيد والدعم"},
 "en": {"main": "🏠 Main menu", "settings": "↩️ Settings", "tokens": "↩️ Tokens",
        "study": "↩️ My account & progress", "tests": "↩️ Quiz types", "more": "↩️ More & support"},
}

def _back_row(user_id=None):
    ui = ui_lang(user_id) if user_id else "ar"
    return [InlineKeyboardButton(_BACK_LABELS[ui]["main"], callback_data="menu:main")]

def _back_kb(action="main", label=None, user_id=None):
    ui = ui_lang(user_id) if user_id else "ar"
    if label is None or ui == "en":
        label = _BACK_LABELS[ui].get(action, _BACK_LABELS[ui]["main"])
    row = [InlineKeyboardButton(label, callback_data=f"menu:{action}")]
    if action != "main":
        row.append(InlineKeyboardButton("🏠 Menu" if ui == "en" else "🏠 القائمة",
                                        callback_data="menu:main"))
    return InlineKeyboardMarkup([row])

def main_menu_kb(user_id=None):
    """Hierarchical menu: only five main groups; details live in submenus."""
    B = InlineKeyboardButton
    if user_id and ui_lang(user_id) == "en":
        return InlineKeyboardMarkup([
            [B("📝 Quiz", callback_data="menu:tests")],
            [B("🪙 Tokens", callback_data="menu:tokens"),
             B("👤 My account & progress", callback_data="menu:study")],
            [B("⚙️ Settings", callback_data="menu:settings"),
             B("🎁 More & support", callback_data="menu:more")],
        ])
    return InlineKeyboardMarkup([
        [B("📝 اختبار", callback_data="menu:tests")],
        [B("🪙 التوكنز", callback_data="menu:tokens"),
         B("👤 حسابي وتقدمي", callback_data="menu:study")],
        [B("⚙️ الإعدادات", callback_data="menu:settings"),
         B("🎁 المزيد والدعم", callback_data="menu:more")],
    ])

def tests_menu_kb(user_id=None):
    B = InlineKeyboardButton
    if user_id and ui_lang(user_id) == "en":
        return InlineKeyboardMarkup([
            [B("📝 Multiple choice", callback_data="menu:quiz"),
             B("✅❌ True/False", callback_data="menu:truefalse")],
            [B("🎓 Exam", callback_data="menu:exam"),
             B("⏱ Timed quiz", callback_data="menu:timed")],
            [B("🃏 Flashcards", callback_data="menu:cards"),
             B("🗒 Content summary", callback_data="menu:summary")],
            [B("↩️ Back", callback_data="menu:cancel")],
            _back_row(user_id),
        ])
    return InlineKeyboardMarkup([
        [B("📝 اختيار من متعدد", callback_data="menu:quiz"),
         B("✅❌ صح/خطأ", callback_data="menu:truefalse")],
        [B("🎓 امتحان", callback_data="menu:exam"),
         B("⏱ اختبار مؤقت", callback_data="menu:timed")],
        [B("🃏 بطاقات حفظ", callback_data="menu:cards"),
         B("🗒 ملخص المحتوى", callback_data="menu:summary")],
        [B("↩️ الرجوع", callback_data="menu:cancel")],
        _back_row(user_id),
    ])

def tokens_menu_kb(user_id=None):
    B = InlineKeyboardButton
    if user_id and ui_lang(user_id) == "en":
        return InlineKeyboardMarkup([
            [B("🪙 My balance", callback_data="menu:balance"),
             B("⭐ Buy tokens", callback_data="menu:buy")],
            [B("🎁 Invite a friend", callback_data="menu:referral")],
            _back_row(user_id),
        ])
    return InlineKeyboardMarkup([
        [B("🪙 رصيدي", callback_data="menu:balance"),
         B("⭐ شراء توكنز", callback_data="menu:buy")],
        [B("🎁 دعوة صديق", callback_data="menu:referral")],
        _back_row(user_id),
    ])

def study_menu_kb(user_id=None):
    B = InlineKeyboardButton
    if user_id and ui_lang(user_id) == "en":
        return InlineKeyboardMarkup([
            [B("🔍 My mistakes", callback_data="menu:mistakes"),
             B("📊 My results", callback_data="menu:results")],
            [B("🏆 Leaderboard", callback_data="menu:leaderboard"),
             B("🎯 My weak points", callback_data="menu:weakness")],
            [B("🔥 Streak & badges", callback_data="menu:badges")],
            _back_row(user_id),
        ])
    return InlineKeyboardMarkup([
        [B("🔍 أخطائي", callback_data="menu:mistakes"),
         B("📊 نتائجي", callback_data="menu:results")],
        [B("🏆 الترتيب", callback_data="menu:leaderboard"),
         B("🎯 نقاط ضعفي", callback_data="menu:weakness")],
        [B("🔥 سلسلتي وشاراتي", callback_data="menu:badges")],
        _back_row(user_id),
    ])

def settings_menu_kb(user_id=None):
    B = InlineKeyboardButton
    if user_id and ui_lang(user_id) == "en":
        return InlineKeyboardMarkup([
            [B("🎚 Difficulty", callback_data="menu:difficulty")],
            [B("🌐 Question language", callback_data="menu:language"),
             B("🗣 Bot language", callback_data="menu:uilanguage")],
            [B("⏰ Study reminder", callback_data="menu:remind"),
             B("🔔 Come-back notifications", callback_data="menu:notify")],
            _back_row(user_id),
        ])
    return InlineKeyboardMarkup([
        [B("🎚 مستوى الصعوبة", callback_data="menu:difficulty")],
        [B("🌐 لغة الأسئلة", callback_data="menu:language"),
         B("🗣 لغة البوت", callback_data="menu:uilanguage")],
        [B("⏰ تذكير مذاكرة", callback_data="menu:remind"),
         B("🔔 إشعارات العودة", callback_data="menu:notify")],
        _back_row(user_id),
    ])

def more_menu_kb(user_id=None):
    B = InlineKeyboardButton
    if user_id and ui_lang(user_id) == "en":
        return InlineKeyboardMarkup([
            [B("⚔️ Challenge a friend", callback_data="menu:challenge"),
             B("👩‍🏫 My classes/groups", callback_data="menu:class")],
            [B("👥 Group mode", callback_data="menu:group"),
             B("🆘 Support / report", callback_data="menu:support")],
            [B("❓ Help", callback_data="menu:help")],
            _back_row(user_id),
        ])
    return InlineKeyboardMarkup([
        [B("⚔️ تحدي صديق", callback_data="menu:challenge"),
         B("👩‍🏫 فصولي/مجموعاتي", callback_data="menu:class")],
        [B("👥 وضع المجموعة", callback_data="menu:group"),
         B("🆘 دعم / بلاغ", callback_data="menu:support")],
        [B("❓ مساعدة", callback_data="menu:help")],
        _back_row(user_id),
    ])

def back_menu_kb(user_id=None):
    return InlineKeyboardMarkup([_back_row(user_id)])

MENU_MODES = {"quiz": ("quiz", DEFAULT_QUESTIONS, 0, 0),
              "truefalse": ("truefalse", DEFAULT_QUESTIONS, 0, 0),
              "exam": ("exam", EXAM_DEFAULT_QUESTIONS, 0, EXAM_DEFAULT_MINUTES),
              "timed": ("timed", DEFAULT_QUESTIONS, DEFAULT_TIMER, 0),
              "cards": ("cards", DEFAULT_QUESTIONS, 0, 0)}
MODE_LABEL = {"quiz": "اختبار 📝", "truefalse": "صح/خطأ ✅❌", "exam": "امتحان 🎓",
              "timed": "اختبار مؤقت ⏱", "cards": "بطاقات 🃏"}

async def menu_cmd(update, ctx):
    if blocked(update): return
    ctx.user_data.pop("pending_input", None)
    touch_user(update.effective_user.id, display_name(update.effective_user),
               update.effective_chat.id)
    uid = update.effective_user.id
    await update.message.reply_text(menu_text("main", uid), reply_markup=main_menu_kb(uid))

async def on_menu_cb(update, ctx):
    cq = update.callback_query
    await cq.answer()
    if cq.from_user.id in BLOCKED_USERS: return
    # Any menu navigation cancels a typed-input prompt (class/support/...).
    ctx.user_data.pop("pending_input", None)
    action = cq.data.split(":")[1] if ":" in cq.data else "main"
    # Handlers replying via update.message edit this same message in place.
    shim = _NavUpdate(cq)
    if action == "tests":
        await _cq_edit(cq, menu_text("tests", cq.from_user.id), reply_markup=tests_menu_kb(cq.from_user.id))
    elif action == "tokens":
        await _cq_edit(cq, menu_text("tokens", cq.from_user.id), reply_markup=tokens_menu_kb(cq.from_user.id))
    elif action == "study":
        await _cq_edit(cq, menu_text("study", cq.from_user.id), reply_markup=study_menu_kb(cq.from_user.id))
    elif action == "settings":
        await _cq_edit(cq, menu_text("settings", cq.from_user.id), reply_markup=settings_menu_kb(cq.from_user.id))
    elif action == "more":
        await _cq_edit(cq, menu_text("more", cq.from_user.id), reply_markup=more_menu_kb(cq.from_user.id))
    elif action == "help":
        uid = cq.from_user.id
        await _cq_edit(cq, HELP_EN if ui_lang(uid) == "en" else HELP,
                                   reply_markup=_back_kb("more", user_id=uid))
    elif action == "cancel":
        key = (cq.message.chat_id, cq.from_user.id)
        sess = SESSIONS.pop(key, None)
        if sess:
            for t in (sess.timer_task, sess.exam_task):
                if t and not t.done(): t.cancel()
        DECKS.pop(key, None)
        ctx.user_data.pop("pending", None)
        uid = cq.from_user.id
        await _cq_edit(cq, ("Cancelled.\n" if ui_lang(uid) == "en" else "أُلغي الحالي.\n")
                                   + menu_text("main", uid),
                                   reply_markup=main_menu_kb(uid))
    elif action in MENU_MODES:
        mode, count, seconds, exam_minutes = MENU_MODES[action]
        if ctx.user_data.get("last_text"):
            await _from_last(shim, ctx, mode, count, seconds, exam_minutes=exam_minutes)
        else:
            ctx.user_data["pending"] = (mode, count, seconds, exam_minutes)
            uid = cq.from_user.id
            prompt = (f"You chose: {MODE_LABEL[mode]}\n\nSend a PDF, image or text now "
                      f"and I will prepare it right away 👇\n" + limits_text("en")
                      if ui_lang(uid) == "en" else
                      f"اخترت: {MODE_LABEL[mode]}\n\nأرسل الحين PDF أو صورة أو نص، "
                      f"وأجهزه لك مباشرة 👇\n" + limits_text("ar"))
            await _cq_edit(cq, 
                prompt,
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("↩️ رجوع لأنواع الاختبار", callback_data="menu:tests")],
                     [InlineKeyboardButton("↩️ الرجوع", callback_data="menu:cancel"),
                      InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="menu:main")]]))
    elif action == "summary": await summary_cmd(shim, ctx)
    elif action == "mistakes": await show_mistakes(shim, ctx)
    elif action == "results": await results_cmd(shim, ctx)
    elif action == "leaderboard": await leaderboard_cmd(shim, ctx)
    elif action == "referral": await referral_cmd(shim, ctx)
    elif action == "difficulty":
        ctx.args = []; await difficulty_cmd(shim, ctx)
    elif action == "language":
        ctx.args = []; await language_cmd(shim, ctx)
    elif action == "uilanguage":
        ctx.args = []; await ui_language_cmd(shim, ctx)
    elif action == "balance": await balance_cmd(shim, ctx)
    elif action == "buy": await buy_cmd(shim, ctx)
    elif action == "badges": await badges_cmd(shim, ctx)
    elif action == "weakness": await weakness_cmd(shim, ctx)
    elif action == "challenge": await challenge_cmd(shim, ctx)
    elif action == "remind": ctx.args = []; await remind_cmd(shim, ctx)
    elif action == "class": ctx.args = []; await class_cmd(shim, ctx)
    elif action == "group": ctx.args = []; await groupquiz_cmd(shim, ctx)
    elif action == "notify": ctx.args = []; await notify_cmd(shim, ctx)
    elif action == "support": ctx.args = []; await support_cmd(shim, ctx)
    else:  # main + any stale button from an older version
        await _cq_edit(cq, menu_text("main", cq.from_user.id),
                                   reply_markup=main_menu_kb(cq.from_user.id))

async def myid_cmd(update, ctx):
    await update.message.reply_text(f"معرّفك: {update.effective_user.id}")

async def grant_cmd(update, ctx):
    if not await require_admin(update): return
    ok_rate, retry = rate_allowed(update.effective_user.id, "grant", 30, 3600)
    if not ok_rate:
        await update.message.reply_text(f"منح كثير في وقت قصير. انتظر {retry} ثانية."); return
    if len(ctx.args) != 2 or not ctx.args[0].isdigit() or not ctx.args[1].isdigit():
        await update.message.reply_text("الاستخدام: /grant <user_id> <amount>"); return
    uid, amount = int(ctx.args[0]), int(ctx.args[1])
    if uid <= 0 or not (1 <= amount <= MAX_GRANT_TOKENS):
        await update.message.reply_text(f"الكمية لازم من 1 إلى {MAX_GRANT_TOKENS:,} توكن."); return
    bal = grant_tokens(uid, amount)
    await update.message.reply_text(f"أضفنا {amount} توكن للمستخدم {uid}. رصيده الآن {bal} 🪙")
    try: await ctx.bot.send_message(uid, f"أضافت الإدارة {amount} توكن لرصيدك 🎁 رصيدك الآن {bal} 🪙")
    except Exception: pass

def admin_kb():
    B = InlineKeyboardButton
    return InlineKeyboardMarkup([
        [B("📊 إحصائيات", callback_data="admin:stats"), B("👥 المستخدمون", callback_data="admin:users")],
        [B("💰 آخر المشتريات", callback_data="admin:payments"), B("🆘 بلاغات الدعم", callback_data="admin:tickets")],
        [B("💾 نسخة احتياطية الآن", callback_data="admin:backup"), B("🩺 حالة البوت", callback_data="admin:status")],
        [B("🏠 القائمة الرئيسية", callback_data="menu:main")]])

def admin_stats_text():
    with _db_lock, db() as c:
        u = c.execute("SELECT COUNT(*) n, SUM(balance) bal, SUM(total_bought) bought,"
                      " SUM(total_spent) spent, SUM(notify_optin) notify_on FROM users").fetchone()
        pay = c.execute("SELECT COUNT(*) n, SUM(stars) stars FROM payments").fetchone()
        today = c.execute("SELECT COUNT(*) n FROM usage WHERE created>=date('now')").fetchone()
        ref = c.execute("SELECT COUNT(*) n, SUM(rewarded) rw FROM referrals").fetchone()
        rem = c.execute("SELECT COUNT(*) n FROM reminders WHERE enabled=1").fetchone()
        ch = c.execute("SELECT COUNT(*) n FROM challenges").fetchone()
        cls = c.execute("SELECT COUNT(*) n FROM classes").fetchone()
    return (f"👑 لوحة الإدارة\nالمستخدمون: {u['n']} | أرصدتهم: {u['bal'] or 0} توكن\n"
            f"مشتريات: {pay['n']} عملية = {pay['stars'] or 0} ⭐ | توكنز مشتراة: {u['bought'] or 0}\n"
            f"توكنز مستهلكة: {u['spent'] or 0} | عمليات توليد اليوم: {today['n']}\n"
            f"إحالات: {ref['n']} (مكافآت: {ref['rw'] or 0}) | تحديات: {ch['n']} | فصول: {cls['n']}\n"
            f"تذكيرات مفعّلة: {rem['n']} | إشعارات عودة: {u['notify_on'] or 0}\n\n"
            "أوامر: /grant <id> <amount> • /broadcast نص")

async def admin_cmd(update, ctx):
    if not await require_admin(update): return
    text = await asyncio.to_thread(admin_stats_text)
    await update.message.reply_text(text, reply_markup=admin_kb())

async def users_cmd(update, ctx):
    if not await require_admin(update): return
    with _db_lock, db() as c:
        rows = c.execute("SELECT user_id,name,balance,total_bought,total_spent,last_seen"
                         " FROM users ORDER BY last_seen DESC LIMIT 15").fetchall()
    lines = ["👥 آخر المستخدمين نشاطًا:"]
    for r in rows:
        lines.append(f"• {r['name'] or '—'} (id {r['user_id']}) — رصيد {r['balance']} | "
                     f"اشترى {r['total_bought']} | صرف {r['total_spent']} | آخر ظهور {(r['last_seen'] or '')[:16]}")
    await update.message.reply_text("\n".join(lines)[:4000], reply_markup=admin_kb())

async def payments_cmd(update, ctx):
    if not await require_admin(update): return
    with _db_lock, db() as c:
        rows = c.execute("SELECT p.*, u.name FROM payments p LEFT JOIN users u ON u.user_id=p.user_id"
                         " ORDER BY p.id DESC LIMIT 15").fetchall()
    if not rows:
        await update.message.reply_text("ما فيه مشتريات بعد 💰", reply_markup=admin_kb()); return
    lines = ["💰 آخر المشتريات:"]
    for r in rows:
        lines.append(f"• {(r['created'] or '')[:16]} — {r['name'] or r['user_id']} | "
                     f"{r['plan']} | {r['tokens']} توكن | {r['stars']} ⭐")
    await update.message.reply_text("\n".join(lines)[:4000], reply_markup=admin_kb())

async def broadcast_cmd(update, ctx):
    if not await require_admin(update): return
    ok_rate, retry = rate_allowed(update.effective_user.id, "broadcast", 2, 3600)
    if not ok_rate:
        await update.message.reply_text(f"بث كثير في وقت قصير. انتظر {retry} ثانية."); return
    text = " ".join(ctx.args or []).strip()[:3500]
    if not text:
        await update.message.reply_text("الاستخدام: /broadcast نص الرسالة لكل المستخدمين"); return
    with _db_lock, db() as c:
        rows = c.execute("SELECT DISTINCT last_chat_id FROM users"
                         " WHERE last_chat_id IS NOT NULL").fetchall()
    sent = failed = 0
    for r in rows:
        try:
            await ctx.bot.send_message(r["last_chat_id"], f"📣 {text}")
            sent += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)
    await update.message.reply_text(f"📣 أرسلنا الإعلان إلى {sent} محادثة، وفشل {failed}.",
                                    reply_markup=admin_kb())

async def on_admin_cb(update, ctx):
    cq = update.callback_query; await cq.answer()
    ctx.user_data.pop("pending_input", None)
    if not is_admin(cq.from_user.id) or cq.from_user.id in BLOCKED_USERS:
        await _cq_edit(cq, "هذا للإدارة فقط.", reply_markup=main_menu_kb()); return
    if cq.message.chat.type != "private":
        await _cq_edit(cq, "لوحة الإدارة في محادثة خاصة مع البوت فقط 🔒",
                                   reply_markup=main_menu_kb()); return
    action = cq.data.split(":")[1] if ":" in cq.data else "stats"
    shim = _NavUpdate(cq)
    if action == "users": await users_cmd(shim, ctx)
    elif action == "payments": await payments_cmd(shim, ctx)
    elif action == "tickets": await tickets_cmd(shim, ctx)
    elif action == "backup": await backup_cmd(shim, ctx)
    elif action == "status": await status_cmd(shim, ctx)
    else:
        await _cq_edit(cq, await asyncio.to_thread(admin_stats_text),
                                   reply_markup=admin_kb())

# ---------- content handlers ----------
WELCOME = (
    "أهلًا بك في اختبرني 📝\n"
    "أرسل PDF أو صورة أو نصًا أو قائمة كلمات، وأفهم نوع المحتوى وأحوّله لاختبار مناسب بتصحيح وشرح فوري.\n"
    f"🎁 رصيدك الابتدائي {FREE_TOKENS} توكن مجانًا.\n"
    + limits_text("ar") + "\n\n"
    "اختر من القائمة، أو أرسل محتواك مباشرة 👇")

HELP = (
    "أهلًا! أنا بوت الاختبارات 📝\n\n"
    "أرسل لي PDF أو نصًا أو صورة 📷 — قائمة كلمات، جدول، معادلات، كود، محاضرة، شرائح، أسئلة جاهزة، قانون… أفهم نوعه وأختار أسلوب الأسئلة المناسب.\n"
    "التنقل بالأزرار يعدّل نفس الرسالة، وكل شاشة فيها زر رجوع.\n\n"
    "• 📝 اختبار: اختيار من متعدد بتصحيح وشرح فوري\n"
    "• ✅❌ صح/خطأ • 🎓 امتحان مختلط بمؤقت كلي، النتيجة بالنهاية\n"
    "• ⏱ مؤقت لكل سؤال • 🃏 بطاقات حفظ • 🗒 ملخص آخر محتوى\n"
    "• 👤 حسابي وتقدمي: أخطائي ونتائجي والترتيب ونقاط ضعفي وشاراتي\n"
    "• 🪙 التوكنز: رصيدي وشراء باقات بنجوم تلجرام ودعوة صديق\n"
    "• ⚙️ الإعدادات: المستوى و🌐 لغة الأسئلة (تلقائي/عربي/English) و🗣 لغة البوت (عربي/English) وتذكير المذاكرة وإشعارات العودة\n"
    "• ⚔️ تحدي صديق بنفس أسئلتك\n"
    "• 👩‍🏫 فصولي: أنشئ فصلًا بزر واكتب اسمه، أو انضم بزر واكتب الرمز — بدون أوامر\n"
    "• 👥 وضع المجموعة: اختبار داخل قروب تلجرام\n"
    "• 🆘 دعم/بلاغ: اكتب رسالتك وتوصل للإدارة\n\n"
    + limits_text("ar") + "\n" + cooldown_text("ar") + "\n\n"
    "حيلة: اكتب في تعليق الملف/الصورة: «صح وخطأ 10» أو «امتحان 20 30» أو «بطاقات 8» أو «10 صعب انجليزي».")

WELCOME_EN = (
    "Welcome to Quiz Me 📝\n"
    "Send a PDF, image, text or word list; I infer the content type and turn it into a fitting quiz with instant "
    "marking and explanations.\n"
    f"🎁 Your starting balance is {FREE_TOKENS} free tokens.\n"
    + limits_text("en") + "\n\n"
    "Choose from the menu, or send your content directly 👇")

HELP_EN = (
    "Hi! I am the quiz bot 📝\n\n"
    "Send me a PDF, text or image 📷 — word list, table, formulas, code, lecture, slides, ready Q&A, law… I infer the type and pick the right question style.\n"
    "Button navigation edits the same message, and every screen has a back button.\n\n"
    "• 📝 Quiz: multiple choice with instant marking and explanation\n"
    "• ✅❌ True/False • 🎓 mixed exam with an overall timer\n"
    "• ⏱ Timed per question • 🃏 Flashcards • 🗒 Summary of your last content\n"
    "• 👤 My account & progress: mistakes, results, leaderboard, weak points, badges\n"
    "• 🪙 Tokens: balance, buy packs with Telegram Stars, invite a friend\n"
    "• ⚙️ Settings: difficulty, 🌐 Question language (auto/Arabic/English), "
    "🗣 Bot language (Arabic/English), study reminder, come-back notifications\n"
    "• ⚔️ Challenge a friend with your questions\n"
    "• 👩‍🏫 My classes: create with a button and type a name, or join with a code\n"
    "• 👥 Group mode: a quiz inside a Telegram group\n"
    "• 🆘 Support/report: write a message and it reaches the admins\n\n"
    + limits_text("en") + "\n" + cooldown_text("en") + "\n\n"
    "Tip: write in a file/image caption: \"truefalse 10\", \"exam 20 30\", "
    "\"cards 8\" or \"10 hard english\".")

async def start(update, ctx):
    if blocked(update): return
    ctx.user_data.pop("pending_input", None)
    user = update.effective_user
    is_new = not user_exists(user.id)
    note = ""
    arg = ctx.args[0] if ctx.args else ""
    m = re.fullmatch(r"ref_(\d+)", arg or "")
    if m:
        claim = await asyncio.to_thread(claim_referral, user.id, display_name(user), int(m.group(1)))
        if claim:
            note = (f"\n\n🎁 سجلت من رابط دعوة: رصيدك {claim['balance']} توكن "
                    f"(فيه {claim['bonus']} إضافية). بالتوفيق!")
            if claim["rewarded"]:
                try:
                    await ctx.bot.send_message(
                        claim["referrer_id"],
                        f"🎁 صديق جديد سجل من رابطك! أضفنا لك {REFERRAL_REWARD} توكن 🪙")
                except Exception: pass
    touch_user(user.id, display_name(user), update.effective_chat.id)
    cm = re.fullmatch(r"challenge_([0-9a-fA-F]+)", arg or "")
    if cm and await start_challenge(update, ctx, cm.group(1).lower()):
        return
    km = re.fullmatch(r"class_([0-9A-Za-z]+)", arg or "")
    if km:
        joined = await asyncio.to_thread(join_class, km.group(1), user.id, display_name(user))
        if joined:
            cls, is_new_member = joined
            await update.message.reply_text(
                f"{'✅ انضممت' if is_new_member else 'أنت عضو أصلًا'} في فصل «{cls['name']}» 👩‍🏫\n"
                "أرسل محتوى وابدأ اختبارك، أو اختر من القائمة 👇",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("👩‍🏫 فصولي", callback_data="class:home")],
                    [InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="menu:main")]]))
            return
    if is_new:
        await update.message.reply_text(
            (WELCOME_EN if ui_lang(user.id) == "en" else WELCOME) + note,
            reply_markup=main_menu_kb(user.id))
    else:
        bal = get_balance(user.id)
        if ui_lang(user.id) == "en":
            msg = (f"Welcome back 👋 Your balance is {bal} tokens 🪙\n"
                   "Send new content (PDF/image/text) or choose from the menu 👇")
        else:
            msg = (f"أهلًا بعودتك 👋 رصيدك {bal} توكن 🪙\n"
                   "أرسل محتوى جديد (PDF/صورة/نص) أو اختر من القائمة 👇")
        await update.message.reply_text(msg + note, reply_markup=main_menu_kb(user.id))

async def help_cmd(update, ctx):
    if blocked(update): return
    ensure_user(update.effective_user.id, display_name(update.effective_user))
    uid = update.effective_user.id
    await update.message.reply_text(HELP_EN if ui_lang(uid) == "en" else HELP,
                                    reply_markup=_back_kb("more", user_id=uid))

def _apply_pending(ctx, mode, count, seconds, exam_minutes):
    """Menu-chosen mode waiting for content; caption directive wins if explicit."""
    pending = ctx.user_data.pop("pending", None)
    if pending and mode == "quiz" and not seconds:
        return pending
    return mode, count, seconds, exam_minutes

async def on_text(update, ctx):
    if blocked(update): return
    if await handle_pending_input(update, ctx):
        return
    raw = update.message.text
    first, _, rest = raw.partition("\n")
    mode, count, seconds, leftover, diff, lang, exam_min = parse_directive(first)
    # directive only counts if first line is short and had a keyword/number
    directive_applies = len(first) <= 30 and (mode != "quiz" or leftover == "")
    candidate = rest if directive_applies and rest.strip() else ("" if directive_applies else raw)
    # Greetings/short chat: answer kindly BEFORE the cooldown guard, so they
    # never consume the wait, tokens, or a pending menu choice.
    if candidate and await _reply_social_or_short(update, candidate):
        return
    if not await guard(update):
        return
    if directive_applies:
        text = rest if rest.strip() else ""
        if not text:
            await update.message.reply_text("أرسل المحتوى بعد الأمر، أو أرسل PDF/صورة.",
                                            reply_markup=main_menu_kb())
            return
        await begin_content(update, ctx, text, mode, count, seconds, difficulty=diff,
                            language=lang, exam_minutes=exam_min)
    else:
        mode, count, seconds, exam_min = _apply_pending(ctx, "quiz", DEFAULT_QUESTIONS, 0, 0)
        await begin_content(update, ctx, raw, mode, count, seconds, exam_minutes=exam_min)

async def on_pdf(update, ctx):
    if not await guard(update):
        return
    doc = update.message.document
    if doc.file_size and doc.file_size > MAX_PDF_MB * 1024 * 1024:
        ui = ui_lang(update.effective_user.id)
        actual = doc.file_size / (1024 * 1024)
        await update.message.reply_text(
            f"⚠️ ملف الـPDF حجمه {actual:.1f} ميجا، والحد الأقصى {MAX_PDF_MB:g} ميجا "
            f"و{MAX_PDF_PAGES} صفحة. صغّر الملف أو قسّمه وحاول مرة ثانية."
            if ui != "en" else
            f"⚠️ This PDF is {actual:.1f} MB; the limit is {MAX_PDF_MB:g} MB "
            f"and {MAX_PDF_PAGES} pages. Compress or split it and try again.")
        return
    mode, count, seconds, _, diff, lang, exam_min = parse_directive(update.message.caption or "")
    mode, count, seconds, exam_min = _apply_pending(ctx, mode, count, seconds, exam_min)
    user = update.effective_user
    file_mb = (doc.file_size or 0) / (1024 * 1024)
    # Minimum possible cost (pages/text unknown yet): don't download for a
    # user who cannot afford even the base + file-size fee.
    min_fee = content_cost_breakdown(file_mb=file_mb)["total"]
    min_cost = cost_for(mode, count, content_fee=min_fee)
    bal = get_balance(user.id, display_name(user))
    if generations_today(user.id) >= generation_limit(user.id):
        await update.message.reply_text(
            f"وصلت حد اليوم ({generation_limit(user.id)} عملية توليد). جرّب بكرة 🙏",
            reply_markup=main_menu_kb(user.id)); return
    if bal < min_cost:
        await update.message.reply_text(
            f"🪙 رصيدك {bal} توكن، وهذه العملية تحتاج على الأقل {min_cost} توكن "
            "(قد تزيد حسب عدد الصفحات وطول النص). قلّل الأسئلة/الحجم أو اشحن توكنز.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⭐ شراء توكنز", callback_data="menu:buy")],
                [InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="menu:main")]])); return
    _status = await update.message.reply_text("أقرأ الملف وأجهز… ⏳")
    update = _NavUpdate(message=_status, user=user, chat=update.effective_chat)
    f = await doc.get_file()
    data = bytes(await f.download_as_bytearray())
    if len(data) > MAX_PDF_MB * 1024 * 1024:  # file_size was missing/unreliable
        ui = ui_lang(update.effective_user.id)
        actual = len(data) / (1024 * 1024)
        await update.message.reply_text(
            f"⚠️ ملف الـPDF حجمه {actual:.1f} ميجا، والحد الأقصى {MAX_PDF_MB:g} ميجا "
            f"و{MAX_PDF_PAGES} صفحة. صغّر الملف أو قسّمه وحاول مرة ثانية."
            if ui != "en" else
            f"⚠️ This PDF is {actual:.1f} MB; the limit is {MAX_PDF_MB:g} MB "
            f"and {MAX_PDF_PAGES} pages. Compress or split it and try again.")
        return
    try:
        text, pdf_pages = await asyncio.to_thread(extract_pdf_meta, data)
    except ValueError as e:
        await update.message.reply_text(str(e)); return
    except Exception:
        log.exception("PDF extract failed")
        await update.message.reply_text("ما قدرت أقرأ الـPDF. تأكد إنه سليم وفيه نص."); return
    if len(text.strip()) < 100:
        await update.message.reply_text(
            "الملف ما فيه نص كافٍ (يمكن صفحاته صور). جرّب ترسل الصفحات كصور 📷")
        return
    await begin_content(update, ctx, text, mode, count, seconds, difficulty=diff,
                        language=lang, exam_minutes=exam_min,
                        source_meta={"pdf_pages": pdf_pages,
                                     "file_mb": len(data) / (1024 * 1024)})

async def on_image(update, ctx):
    if not await guard(update):
        return
    msg = update.message
    if msg.photo:
        photo = msg.photo[-1]  # largest
        size, mime, file_id = photo.file_size, "image/jpeg", photo.file_id
    else:
        doc = msg.document
        size, mime, file_id = doc.file_size, doc.mime_type or "image/jpeg", doc.file_id
    if size and size > MAX_IMAGE_MB * 1024 * 1024:
        ui = ui_lang(update.effective_user.id)
        actual = size / (1024 * 1024)
        await msg.reply_text(
            f"⚠️ الصورة حجمها {actual:.1f} ميجا، والحد الأقصى {MAX_IMAGE_MB:g} ميجا. صغّرها وحاول مرة ثانية."
            if ui != "en" else
            f"⚠️ This image is {actual:.1f} MB; the limit is {MAX_IMAGE_MB:g} MB. "
            "Compress it and try again.")
        return
    mode, count, seconds, _, diff, lang, exam_min = parse_directive(msg.caption or "")
    mode, count, seconds, exam_min = _apply_pending(ctx, mode, count, seconds, exam_min)
    user = update.effective_user
    image_mb = (size or 0) / (1024 * 1024)
    # Vision/OCR is the expensive step: verify daily limit + minimum balance
    # BEFORE downloading or calling the LLM, so it cannot be farmed for free.
    min_fee = content_cost_breakdown(image_mb=image_mb)["total"]
    min_cost = cost_for(mode, count, is_image=True, content_fee=min_fee)
    bal = get_balance(user.id, display_name(user))
    if generations_today(user.id) >= generation_limit(user.id):
        await msg.reply_text(
            f"وصلت حد اليوم ({generation_limit(user.id)} عملية توليد). جرّب بكرة 🙏",
            reply_markup=main_menu_kb(user.id)); return
    if bal < min_cost:
        await msg.reply_text(
            f"🪙 رصيدك {bal} توكن، والصورة تحتاج على الأقل {min_cost} توكن "
            "(قد تزيد حسب طول النص المستخرج). قلّل الأسئلة أو اشحن توكنز.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⭐ شراء توكنز", callback_data="menu:buy")],
                [InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="menu:main")]])); return
    _status = await update.message.reply_text("أقرأ الصورة وأستخرج الأسئلة… 📷⏳")
    update = _NavUpdate(message=_status, user=user, chat=update.effective_chat)
    f = await ctx.bot.get_file(file_id)
    data = bytes(await f.download_as_bytearray())
    if len(data) > MAX_IMAGE_MB * 1024 * 1024:
        await update.message.reply_text(
            f"⚠️ الصورة أكبر من الحد الأقصى ({MAX_IMAGE_MB:g} ميجا). صغّرها وحاول مرة ثانية.")
        return
    if not valid_image_signature(data):
        await update.message.reply_text("⚠️ هذا الملف مو صورة سليمة (JPG/PNG/WebP). أرسل صورة صحيحة.")
        return
    async with _generation_sem:
        text = await asyncio.to_thread(extract_image_text, data, mime)
    if len(text.strip()) < 40:
        await update.message.reply_text(
            "ما قدرت أقرأ نصًا كافيًا من الصورة 😕\n"
            "جرّب صورة أوضح وأقرب للنص وإضاءة زينة، أو أرسل النص مكتوبًا.")
        return
    await begin_content(update, ctx, text, mode, count, seconds, difficulty=diff,
                        is_image=True, language=lang, exam_minutes=exam_min,
                        source_meta={"image_mb": len(data) / (1024 * 1024)})

async def _from_last(update, ctx, mode, count, seconds, exam_minutes=0):
    text = ctx.user_data.get("last_text")
    if text and await _reply_social_or_short(update, text):
        return
    if not await guard(update):
        return
    if not text:
        await update.message.reply_text("أرسل PDF أو نص أو صورة أولًا.",
                                        reply_markup=_back_kb("tests", "↩️ أنواع الاختبار"))
        return
    await begin_content(update, ctx, text, mode, count, seconds, exam_minutes=exam_minutes,
                        source_meta=ctx.user_data.get("last_content_meta"),
                        charge_processing=False)

async def quiz_cmd(update, ctx):
    nums = [int(a) for a in ctx.args if a.isdigit()]
    count = nums[0] if nums else DEFAULT_QUESTIONS
    seconds = nums[1] if len(nums) > 1 else 0
    await _from_last(update, ctx, "timed" if seconds else "quiz", count, seconds)

async def timed_cmd(update, ctx):
    nums = [int(a) for a in ctx.args if a.isdigit()]
    seconds = nums[0] if nums else DEFAULT_TIMER
    count = nums[1] if len(nums) > 1 else DEFAULT_QUESTIONS
    await _from_last(update, ctx, "timed", count, max(5, min(seconds, 300)))

async def cards_cmd(update, ctx):
    nums = [int(a) for a in ctx.args if a.isdigit()]
    await _from_last(update, ctx, "cards", nums[0] if nums else DEFAULT_QUESTIONS, 0)

async def truefalse_cmd(update, ctx):
    nums = [int(a) for a in ctx.args if a.isdigit()]
    await _from_last(update, ctx, "truefalse", nums[0] if nums else DEFAULT_QUESTIONS,
                     nums[1] if len(nums) > 1 else 0)

async def exam_cmd(update, ctx):
    nums = [int(a) for a in ctx.args if a.isdigit()]
    count = nums[0] if nums else EXAM_DEFAULT_QUESTIONS
    minutes = nums[1] if len(nums) > 1 else EXAM_DEFAULT_MINUTES
    await _from_last(update, ctx, "exam", min(count, EXAM_MAX_QUESTIONS), 0,
                     exam_minutes=max(1, min(minutes, 180)))

async def on_answer(update, ctx):
    cq = update.callback_query
    await cq.answer()
    if cq.data == "ans:next":
        key = (cq.message.chat_id, cq.from_user.id)
        s = SESSIONS.get(key)
        if s and s.answered and s.idx + 1 < len(s.questions):
            s.idx += 1
            s.message_id = cq.message.message_id
            await send_question(key, ctx)
        return
    key = (cq.message.chat_id, cq.from_user.id)
    s = SESSIONS.get(key)
    if cq.from_user.id in BLOCKED_USERS:
        return
    parts = cq.data.split(":")
    if (not s or s.answered or len(parts) != 3 or not parts[1].isdigit()
            or not parts[2].isdigit() or int(parts[1]) != s.idx
            or s.idx >= len(s.questions)
            or int(parts[2]) >= len(s.questions[s.idx].options)):
        return  # stale/tampered button
    await _resolve(key, ctx, chosen=int(parts[2]), cq=cq)

async def cancel(update, ctx):
    key = (update.effective_chat.id, update.effective_user.id)
    s = SESSIONS.pop(key, None)
    if s:
        for t in (s.timer_task, s.exam_task):
            if t and not t.done(): t.cancel()
    DECKS.pop(key, None)
    ctx.user_data.pop("pending", None)
    ctx.user_data.pop("pending_input", None)
    uid = update.effective_user.id
    await update.message.reply_text(
        ("Cancelled.\n" if ui_lang(uid) == "en" else "أُلغي الحالي.\n") + menu_text("main", uid),
        reply_markup=main_menu_kb(uid))

def main():
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise SystemExit("TELEGRAM_BOT_TOKEN env var is required (see README).")
    if not ADMIN_IDS:
        log.warning("QUIZ_ADMIN_IDS is empty: admin panel/backup/support replies are disabled "
                    "until the owner id is set.")
    init_db()
    app = Application.builder().token(token).post_init(_post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("quiz", quiz_cmd))
    app.add_handler(CommandHandler("timed", timed_cmd))
    app.add_handler(CommandHandler(["truefalse", "tf"], truefalse_cmd))
    app.add_handler(CommandHandler(["exam", "final"], exam_cmd))
    app.add_handler(CommandHandler(["language", "lang"], language_cmd))
    app.add_handler(CommandHandler(["uilanguage", "botlanguage", "botlang"], ui_language_cmd))
    app.add_handler(CommandHandler(["referral", "invite", "refer"], referral_cmd))
    app.add_handler(CommandHandler(["menu", "main"], menu_cmd))
    app.add_handler(CommandHandler(["cards", "flashcards"], cards_cmd))
    app.add_handler(CommandHandler(["mistakes", "review"], show_mistakes))
    app.add_handler(CommandHandler("retry", lambda u, c: retry_mistakes(u, c)))
    app.add_handler(CommandHandler(["results", "myresults"], results_cmd))
    app.add_handler(CommandHandler(["leaderboard", "top"], leaderboard_cmd))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler(["summary", "summarize"], summary_cmd))
    app.add_handler(CommandHandler(["balance", "tokens"], balance_cmd))
    app.add_handler(CommandHandler(["buy", "plans", "subscribe"], buy_cmd))
    app.add_handler(CommandHandler(["difficulty", "level"], difficulty_cmd))
    app.add_handler(CommandHandler("myid", myid_cmd))
    app.add_handler(CommandHandler("grant", grant_cmd))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CommandHandler(["users", "adminusers"], users_cmd))
    app.add_handler(CommandHandler(["payments", "sales"], payments_cmd))
    app.add_handler(CommandHandler("broadcast", broadcast_cmd))
    app.add_handler(CommandHandler(["remind", "reminder"], remind_cmd))
    app.add_handler(CommandHandler(["notify", "notifications"], notify_cmd))
    app.add_handler(CommandHandler(["challenge", "duel"], challenge_cmd))
    app.add_handler(CommandHandler(["challenges", "mychallenges"], challenges_cmd))
    app.add_handler(CommandHandler(["class", "classes", "teacher"], class_cmd))
    app.add_handler(CommandHandler(["badges", "streak"], badges_cmd))
    app.add_handler(CommandHandler(["weakness", "weaknesses", "analysis"], weakness_cmd))
    app.add_handler(CommandHandler(["groupquiz", "group"], groupquiz_cmd))
    app.add_handler(CommandHandler(["support", "report", "helpdesk"], support_cmd))
    app.add_handler(CommandHandler("reply", reply_cmd))
    app.add_handler(CommandHandler(["tickets", "supporttickets"], tickets_cmd))
    app.add_handler(CommandHandler(["backup", "dbbackup"], backup_cmd))
    app.add_handler(CommandHandler(["status", "health"], status_cmd))
    app.add_error_handler(error_handler)
    app.add_handler(PreCheckoutQueryHandler(pre_checkout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, on_paid))
    app.add_handler(CallbackQueryHandler(on_buy_cb, pattern=r"^buy:"))
    app.add_handler(CallbackQueryHandler(on_diff_cb, pattern=r"^diff:"))
    app.add_handler(CallbackQueryHandler(on_lang_cb, pattern=r"^lang:"))
    app.add_handler(CallbackQueryHandler(on_ui_lang_cb, pattern=r"^uilang:"))
    app.add_handler(CallbackQueryHandler(on_menu_cb, pattern=r"^menu:"))
    app.add_handler(CallbackQueryHandler(on_class_cb, pattern=r"^class:"))
    app.add_handler(MessageHandler(filters.Document.PDF, on_pdf))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, on_image))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(CallbackQueryHandler(on_answer, pattern=r"^ans:"))
    app.add_handler(CallbackQueryHandler(on_card, pattern=r"^card:"))
    app.add_handler(CallbackQueryHandler(on_mistakes_cb, pattern=r"^mistakes:"))
    app.add_handler(CallbackQueryHandler(on_remind_cb, pattern=r"^remind:"))
    app.add_handler(CallbackQueryHandler(on_notify_cb, pattern=r"^notify:"))
    app.add_handler(CallbackQueryHandler(on_challenge_cb, pattern=r"^challenge:"))
    app.add_handler(CallbackQueryHandler(on_admin_cb, pattern=r"^admin:"))
    app.add_handler(CallbackQueryHandler(on_group_answer, pattern=r"^(gans:|group:skip|group:cancel|group:next)"))
    webhook_url = os.getenv("WEBHOOK_URL", "").rstrip("/")
    if not webhook_url and os.getenv("PORT"):
        # Render (and similar) run this as a Web Service and wait for a
        # process to bind $PORT on 0.0.0.0; polling alone never binds, so
        # the deploy hangs ~15 min then fails. Serve /health on $PORT in a
        # thread while polling continues in the main thread.
        render_port = _env_int("PORT", 10000, 1, 65535)
        if start_status_server("0.0.0.0", render_port) is None:
            raise SystemExit(f"could not bind PORT {render_port} for health endpoint")
    else:
        start_status_server()
    if webhook_url:
        if not webhook_url.startswith("https://"):
            raise SystemExit("WEBHOOK_URL must start with https://")
        port = _env_int("PORT", 10000, 1, 65535)
        secret = os.getenv("WEBHOOK_SECRET", "")
        if len(secret) < 16:
            raise SystemExit("WEBHOOK_SECRET must be set to a random value of 16+ characters "
                             "when WEBHOOK_URL is used (see README).")
        log.info("Quiz bot running (webhook) on port %s", port)
        app.run_webhook(listen="0.0.0.0", port=port, url_path=secret,
                        webhook_url=f"{webhook_url}/{secret}",
                        secret_token=os.getenv("WEBHOOK_SECRET_TOKEN") or None)
    else:
        log.info("Quiz bot running (polling)…")
        app.run_polling()

if __name__ == "__main__":
    main()
