#!/usr/bin/env python3
"""Telegram quiz bot: PDF/text/image -> quiz, true/false, flashcards, timed quiz.

Features: multiple-choice + true/false with instant correction, question
language Arabic/English/auto (/language), flashcards (flip/know/don't),
image questions via optional vision LLM or Tesseract OCR (Arabic+English),
per-question timer, persistent results + leaderboard + mistake review (SQLite).
Token: TELEGRAM_BOT_TOKEN env var (never hardcode / never paste in chat).
Optional LLM: OPENAI_API_KEY (+ OPENAI_MODEL, OPENAI_BASE_URL).
Without LLM, falls back to extractive cloze generation + OCR for images.
"""
import asyncio, base64, io, json, os, random, re, logging, secrets, sqlite3, threading, time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, LabeledPrice, Update
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, PreCheckoutQueryHandler, filters)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("quiz-bot")

MAX_QUESTIONS = int(os.getenv("QUIZ_MAX_QUESTIONS", "10"))
DEFAULT_QUESTIONS = int(os.getenv("QUIZ_DEFAULT_QUESTIONS", "5"))
MAX_PDF_MB = float(os.getenv("QUIZ_MAX_PDF_MB", "10"))
MAX_PDF_PAGES = int(os.getenv("QUIZ_MAX_PDF_PAGES", "100"))
MAX_IMAGE_MB = float(os.getenv("QUIZ_MAX_IMAGE_MB", "10"))
MAX_TEXT_CHARS = int(os.getenv("QUIZ_MAX_TEXT_CHARS", "30000"))
COOLDOWN_SECONDS = int(os.getenv("QUIZ_COOLDOWN_SECONDS", "20"))
DAILY_LIMIT = int(os.getenv("QUIZ_DAILY_LIMIT", "20"))
MAX_CONCURRENT = int(os.getenv("QUIZ_MAX_CONCURRENT", "3"))
DEFAULT_TIMER = int(os.getenv("QUIZ_DEFAULT_TIMER_SECONDS", "30"))
DB_PATH = os.getenv("QUIZ_DB_PATH", "quiz.db")
BLOCKED_USERS = {int(x) for x in os.getenv("QUIZ_BLOCKED_USERS", "").replace(",", " ").split() if x.isdigit()}
ADMIN_IDS = {int(x) for x in os.getenv("QUIZ_ADMIN_IDS", "").replace(",", " ").split() if x.isdigit()}
FREE_TOKENS = int(os.getenv("QUIZ_FREE_TOKENS", "50"))          # one-time welcome credit
COST_PER_QUESTION = int(os.getenv("QUIZ_COST_PER_QUESTION", "1"))
COST_PER_CARD = int(os.getenv("QUIZ_COST_PER_CARD", "1"))
COST_IMAGE_EXTRA = int(os.getenv("QUIZ_COST_IMAGE_EXTRA", "5")) # OCR/vision surcharge
COST_SUMMARY = int(os.getenv("QUIZ_COST_SUMMARY", "3"))
FREE_DAILY_GENERATIONS = int(os.getenv("QUIZ_FREE_DAILY_GENERATIONS", "5"))
PAID_DAILY_GENERATIONS = int(os.getenv("QUIZ_PAID_DAILY_GENERATIONS", "50"))
# token packs: (id, tokens, price in Telegram Stars)
PLANS = [("pack50", 50, int(os.getenv("QUIZ_PLAN50_STARS", "50"))),
         ("pack150", 150, int(os.getenv("QUIZ_PLAN150_STARS", "120"))),
         ("pack500", 500, int(os.getenv("QUIZ_PLAN500_STARS", "350")))]
MONTHLY_TOKENS = int(os.getenv("QUIZ_MONTHLY_TOKENS", "300"))
MONTHLY_STARS = int(os.getenv("QUIZ_MONTHLY_STARS", "200"))
DIFFICULTIES = {"easy": "سهل 🟢", "medium": "متوسط 🟡", "hard": "صعب 🔴"}
LANGUAGES = {"auto": "تلقائي 🌐 (حسب النص)", "ar": "العربية 🇸🇦", "en": "English 🇬🇧"}
TF_OPTIONS = {"ar": ["صح ✅", "خطأ ❌"], "en": ["True ✅", "False ❌"]}
REFERRAL_REWARD = int(os.getenv("QUIZ_REFERRAL_REWARD", "5"))        # tokens to referrer
REFERRAL_BONUS = int(os.getenv("QUIZ_REFERRAL_BONUS", "5"))          # extra tokens to new user
REFERRAL_MAX = int(os.getenv("QUIZ_REFERRAL_MAX", "20"))             # lifetime rewarded referrals
REFERRAL_DAILY_MAX = int(os.getenv("QUIZ_REFERRAL_DAILY_MAX", "5"))  # rewarded referrals/day
EXAM_DEFAULT_QUESTIONS = int(os.getenv("QUIZ_EXAM_DEFAULT_QUESTIONS", "20"))
EXAM_MAX_QUESTIONS = int(os.getenv("QUIZ_EXAM_MAX_QUESTIONS", "30"))
EXAM_DEFAULT_MINUTES = int(os.getenv("QUIZ_EXAM_DEFAULT_MINUTES", "30"))
EXAM_PASS_PCT = int(os.getenv("QUIZ_EXAM_PASS_PCT", "60"))
REMINDER_TZ_OFFSET = float(os.getenv("QUIZ_REMINDER_TZ_OFFSET", "3"))  # Saudi default UTC+3
REMINDER_WINDOW_MINUTES = int(os.getenv("QUIZ_REMINDER_WINDOW_MINUTES", "120"))
REENGAGE_AFTER_DAYS = int(os.getenv("QUIZ_REENGAGE_AFTER_DAYS", "3"))
REENGAGE_COOLDOWN_DAYS = int(os.getenv("QUIZ_REENGAGE_COOLDOWN_DAYS", "7"))
CHALLENGE_EXPIRY_DAYS = int(os.getenv("QUIZ_CHALLENGE_EXPIRY_DAYS", "30"))
DAILY_REWARD_TOKENS = int(os.getenv("QUIZ_DAILY_REWARD_TOKENS", "2"))
CERTIFICATE_MIN_PCT = int(os.getenv("QUIZ_CERTIFICATE_MIN_PCT", "80"))
TEACHER_TOKENS = int(os.getenv("QUIZ_TEACHER_TOKENS", "2000"))
TEACHER_STARS = int(os.getenv("QUIZ_TEACHER_STARS", "1200"))
GROUP_TOKENS = int(os.getenv("QUIZ_GROUP_TOKENS", "5000"))
GROUP_STARS = int(os.getenv("QUIZ_GROUP_STARS", "2500"))
BACKUP_INTERVAL_HOURS = float(os.getenv("QUIZ_BACKUP_INTERVAL_HOURS", "24"))
BACKUP_KEEP = int(os.getenv("QUIZ_BACKUP_KEEP", "7"))
BACKUP_DIR = os.getenv("QUIZ_BACKUP_DIR", "")
STATUS_PORT = int(os.getenv("QUIZ_STATUS_PORT", "8081"))
ERROR_ALERT_COOLDOWN = int(os.getenv("QUIZ_ERROR_ALERT_COOLDOWN_SECONDS", "600"))
START_TIME = time.time()
ERROR_COUNT = 0
_last_error_alert: dict[str, float] = {}
EXTRA_PLANS = [("teacher", TEACHER_TOKENS, TEACHER_STARS), ("group", GROUP_TOKENS, GROUP_STARS)]
ALL_PLANS = PLANS + EXTRA_PLANS
PLAN_LABELS = {"teacher": "👩‍🏫 باقة معلم", "group": "👥 باقة مجموعة/مدرسة"}
_generation_sem = asyncio.Semaphore(MAX_CONCURRENT)
_last_request: dict[int, float] = {}
_daily: dict[int, deque] = defaultdict(deque)

# ---------- storage (results / leaderboard / mistakes) ----------
_db_lock = threading.Lock()

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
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
            CREATE TABLE IF NOT EXISTS coupons(
              code TEXT PRIMARY KEY, discount_pct INTEGER, max_uses INTEGER,
              used INTEGER DEFAULT 0, expires TEXT, created_by INTEGER, created TEXT);
            CREATE TABLE IF NOT EXISTS coupon_redemptions(
              id INTEGER PRIMARY KEY, code TEXT, user_id INTEGER, plan TEXT,
              stars_paid INTEGER, created TEXT, UNIQUE(code,user_id));
            CREATE TABLE IF NOT EXISTS classes(
              code TEXT PRIMARY KEY, owner_id INTEGER, name TEXT, created TEXT);
            CREATE TABLE IF NOT EXISTS class_members(
              code TEXT, user_id INTEGER, name TEXT, joined TEXT,
              PRIMARY KEY(code,user_id));
            CREATE TABLE IF NOT EXISTS daily_answers(
              user_id INTEGER, day TEXT, correct INTEGER, created TEXT,
              PRIMARY KEY(user_id,day));
            CREATE TABLE IF NOT EXISTS support_tickets(
              id INTEGER PRIMARY KEY, user_id INTEGER, name TEXT, username TEXT,
              text TEXT, status TEXT DEFAULT 'open', created TEXT);
            """)
            for col, ddl in [("difficulty", "ALTER TABLE results ADD COLUMN difficulty TEXT DEFAULT 'medium'"),
                             ("language", "ALTER TABLE users ADD COLUMN language TEXT DEFAULT 'auto'"),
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

def delete_mistake(mid):
    try:
        with _db_lock, db() as c:
            c.execute("DELETE FROM mistakes WHERE id=?", (mid,))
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

def detect_language(text):
    """'ar' if Arabic letters dominate, else 'en'."""
    ar = len(re.findall(r"[؀-ۿ]", text or ""))
    en = len(re.findall(r"[A-Za-z]", text or ""))
    return "ar" if ar >= en and ar > 0 else "en"

def resolve_language(pref, text):
    """Effective question language: explicit pref wins, auto follows the text."""
    return pref if pref in ("ar", "en") else detect_language(text)

def cost_for(mode, count, is_image=False):
    base = count * (COST_PER_CARD if mode == "cards" else COST_PER_QUESTION)
    return base + (COST_IMAGE_EXTRA if is_image else 0)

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
def extract_pdf(data: bytes) -> str:
    from PyPDF2 import PdfReader
    reader = PdfReader(io.BytesIO(data))
    if len(reader.pages) > MAX_PDF_PAGES:
        raise ValueError(f"الملف أكثر من {MAX_PDF_PAGES} صفحة")
    return "\n".join((p.extract_text() or "") for p in reader.pages[:MAX_PDF_PAGES])[:MAX_TEXT_CHARS]

def ocr_image(data: bytes) -> str:
    """Tesseract OCR (Arabic+English). Needs tesseract binary (in Dockerfile)."""
    try:
        import pytesseract
        from PIL import Image, ImageOps
        img = Image.open(io.BytesIO(data)).convert("L")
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
        log.warning("OCR failed: %s", e)
        return ""

def llm_chat(messages, timeout=60):
    key = os.getenv("OPENAI_API_KEY")
    if not key:
        return None
    import urllib.request
    base = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
    req = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps({"model": model, "temperature": 0.4, "messages": messages}).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)["choices"][0]["message"]["content"]

def vision_image_text(data: bytes, mime: str = "image/jpeg") -> str:
    """Optional vision LLM: transcribe image (incl. existing questions) verbatim."""
    if not os.getenv("OPENAI_API_KEY"):
        return ""
    try:
        b64 = base64.b64encode(data).decode()
        content = llm_chat([{"role": "user", "content": [
            {"type": "text", "text": "Transcribe ALL text in this image verbatim, "
             "preserving questions and options if present. Reply with the text only."},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}]}],
            timeout=90)
        return (content or "").strip()[:MAX_TEXT_CHARS]
    except Exception as e:
        log.warning("Vision failed, falling back to OCR: %s", e)
        return ""

def extract_image_text(data: bytes, mime: str = "image/jpeg") -> str:
    return vision_image_text(data, mime) or ocr_image(data)

# ---------- generation ----------
def _parse_json(content):
    content = re.sub(r"^```(?:json)?|```$", "", (content or "").strip(), flags=re.M)
    return json.loads(content)

def _lang_instruction(language):
    return {"ar": "in Arabic (Modern Standard Arabic), translating the content if needed",
            "en": "in English, translating the content if needed"}.get(
                language, "in the same language as the text")

def llm_questions(text: str, n: int, difficulty='medium', language='auto', kind='mcq'):
    try:
        content = llm_chat([{"role": "user", "content":
            f"From the text below, create {n} "
            + ("true/false statements" if kind == "tf" else "multiple-choice quiz questions")
            + f" {_lang_instruction(language)}. Difficulty: {difficulty} "
            + "(easy=direct recall, medium=understanding/application, hard=analysis, "
            "tricky distractors, multi-step). If the text already contains questions with "
            "options, use them (fix OCR errors). "
            + ("Each statement is clearly true or clearly false based on the text; "
               "options must be exactly the two true/false labels in the question language "
               "(صح/خطأ or True/False), correct=0 for true, 1 for false. "
               if kind == "tf" else "Each: 4 options, exactly one correct, ")
            + "short explanation of WHY the correct answer is right (2-3 sentences, teaching style). Reply ONLY with JSON: "
            '{"questions":[{"text":str,"options":[str,str,str,str],'
            '"correct":int,"explanation":str}]}\n\nTEXT:\n' + text[:12000]}])
        if not content:
            return None
        qs = []
        want = 2 if kind == "tf" else 4
        for q in _parse_json(content)["questions"][:n]:
            opts = [str(o) for o in q["options"]][:want]
            if len(opts) == want and 0 <= int(q["correct"]) < want:
                qs.append(Question(str(q["text"]), opts, int(q["correct"]),
                                   str(q.get("explanation", "")), kind=kind))
        return qs or None
    except Exception as e:
        log.warning("LLM questions failed, using fallback: %s", e)
        return None

def llm_cards(text: str, n: int, difficulty='medium', language='auto'):
    try:
        content = llm_chat([{"role": "user", "content":
            f"From the text below, create {n} study flashcards (difficulty: {difficulty}) "
            f"{_lang_instruction(language)}. Front: a term or short question. Back: concise answer/"
            "definition. Reply ONLY with JSON: "
            '{"cards":[{"front":str,"back":str}]}\n\nTEXT:\n' + text[:12000]}])
        if not content:
            return None
        cards = [Card(str(c["front"]), str(c["back"]))
                 for c in _parse_json(content)["cards"][:n]
                 if c.get("front") and c.get("back")]
        return cards or None
    except Exception as e:
        log.warning("LLM cards failed, using fallback: %s", e)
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

def extractive_questions(text: str, n: int, difficulty='medium', language='auto'):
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
    """True statement = original sentence; false = key term swapped with another."""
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
    qs = make_questions(text, n - tf_n, difficulty, language, cap=EXAM_MAX_QUESTIONS)
    if tf_n:
        qs += make_questions(text, tf_n, difficulty, language, kind="tf", cap=EXAM_MAX_QUESTIONS)
    random.shuffle(qs)
    return qs[:n]

def make_cards(text, n, difficulty='medium', language='auto'):
    n = max(1, min(n, MAX_QUESTIONS))
    return (llm_cards(text, n, difficulty, language)
            or extractive_cards(text, n, difficulty, language))

def make_summary(text, language='auto'):
    try:
        content = llm_chat([{"role": "user", "content":
            f"Summarize the text below {_lang_instruction(language)} for a student: main idea, "
            "key points as bullets, important terms with brief definitions, and "
            "3 likely exam questions. Be concise.\n\nTEXT:\n" + text[:12000]}])
        if content: return content.strip()[:3900]
    except Exception: log.warning("LLM summary failed", exc_info=True)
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
    if now - _last_request.get(user.id, 0) < COOLDOWN_SECONDS:
        await update.message.reply_text(f"انتظر {COOLDOWN_SECONDS} ثانية بين كل طلب 🙏")
        return False
    _last_request[user.id] = now
    touch_user(user.id, display_name(user),
               update.effective_chat.id if update.effective_chat else None)
    return True

def blocked(update) -> bool:
    u = update.effective_user
    return not u or u.id in BLOCKED_USERS

def display_name(user) -> str:
    return (user.first_name or user.username or "مستخدم")[:30]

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
async def send_question(key, ctx):
    chat_id, _ = key
    s = SESSIONS[key]
    q = s.questions[s.idx]
    s.answered = False
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"{chr(65+i)}. {opt}", callback_data=f"ans:{s.idx}:{i}")]
         for i, opt in enumerate(q.options)])
    timer = f" ⏱ {s.per_q_seconds} ثانية" if s.per_q_seconds else ""
    head = f"السؤال {s.idx+1}/{len(s.questions)}{timer}"
    if s.exam and s.total_seconds:
        remain = max(0, int(s.total_seconds - (time.time() - s.started)))
        head = (f"🎓 امتحان — السؤال {s.idx+1}/{len(s.questions)}"
                f" • الوقت المتبقي {remain//60}:{remain%60:02d}")
    msg = await ctx.bot.send_message(chat_id, f"{head}\n\n{q.text}", reply_markup=kb)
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
        body = f"🎓 امتحان — السؤال {s.idx+1}/{len(s.questions)}\n\n{q.text}\n\n✔️ سُجّلت إجابتك"
        try:
            if cq: await cq.edit_message_text(body)
            else: await ctx.bot.edit_message_text(body, chat_id=chat_id, message_id=s.message_id)
        except Exception: log.warning("exam edit failed", exc_info=True)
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
            await asyncio.to_thread(delete_mistake, q.mistake_id)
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
    try:
        if cq:
            await cq.edit_message_text(body)
        else:
            await ctx.bot.edit_message_text(body, chat_id=chat_id, message_id=s.message_id)
    except Exception:
        log.warning("edit verdict failed", exc_info=True)
    s.idx += 1
    if s.idx < len(s.questions):
        await send_question(key, ctx)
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
            [InlineKeyboardButton("📄 تصدير PDF", callback_data="export:questions"),
             InlineKeyboardButton("🏠 القائمة", callback_data="menu:main")],
        ])
    else:
        lines.append("بدون أخطاء! 🎉")
    lines.append("أرسل محتوى جديد، أو اختر من القائمة 👇")
    if kb is None:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("⚔️ تحدَّ صديقًا بنفس الأسئلة", callback_data="challenge:create")],
            [InlineKeyboardButton("📄 تصدير PDF", callback_data="export:questions"),
             InlineKeyboardButton("🏠 القائمة", callback_data="menu:main")]])
    del SESSIONS[key]
    await ctx.bot.send_message(chat_id, "\n".join(lines), reply_markup=kb)

async def _exam_timeout(key, ctx):
    s = SESSIONS.get(key)
    if not s: return
    try: await asyncio.sleep(s.total_seconds)
    except asyncio.CancelledError: return
    if SESSIONS.get(key) is s and not s.finished:
        await ctx.bot.send_message(key[0], "⏰ انتهى وقت الامتحان! تُسلَّم إجاباتك الآن.")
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
        if len(wrong) > 10: lines.append(f"…و{len(wrong)-10} أخطاء أخرى في /mistakes")
    else:
        lines.append("بدون أخطاء! 🏆")
    kb_rows = []
    if wrong:
        kb_rows.append([InlineKeyboardButton("🔁 إعادة اختبار الأخطاء", callback_data="mistakes:retry")])
    if pct >= CERTIFICATE_MIN_PCT:
        kb_rows.append([InlineKeyboardButton("🏅 شهادة إتمام PDF", callback_data="export:certificate")])
    kb_rows.append([InlineKeyboardButton("⚔️ تحدَّ صديقًا", callback_data="challenge:create"),
                    InlineKeyboardButton("📄 تصدير PDF", callback_data="export:questions")])
    kb_rows.append([InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="menu:main")])
    kb = InlineKeyboardMarkup(kb_rows)
    del SESSIONS[key]
    await ctx.bot.send_message(chat_id, "\n".join(lines)[:4000], reply_markup=kb)

async def begin_quiz_questions(update, ctx, qs, mode="quiz", per_q_seconds=0,
                               difficulty='medium', language='ar', exam_minutes=0,
                               challenge_code="", creator_id=0, creator_name="",
                               creator_score=-1):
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
    await update.message.reply_text(label)
    if exam and total_seconds:
        SESSIONS[key].exam_task = asyncio.create_task(_exam_timeout(key, ctx))
    await send_question(key, ctx)

async def begin_content(update, ctx, text, mode, count, seconds, difficulty=None, is_image=False, language=None, exam_minutes=0):
    text = text[:MAX_TEXT_CHARS]
    ctx.user_data["last_text"] = text
    user = update.effective_user
    difficulty = difficulty or get_difficulty(user.id)
    pref_lang = language or get_language(user.id)
    eff_lang = resolve_language(pref_lang, text)
    if mode == "exam" and not exam_minutes:
        exam_minutes = EXAM_DEFAULT_MINUTES
    cost = cost_for(mode, count, is_image)
    # per-user daily generation limit (free vs paying balance holders)
    bal = get_balance(user.id, display_name(user))
    bought = 0
    try:
        with _db_lock, db() as c:
            bought = c.execute("SELECT total_bought FROM users WHERE user_id=?", (user.id,)).fetchone()[0]
    except Exception: pass
    limit = PAID_DAILY_GENERATIONS if bought > 0 else FREE_DAILY_GENERATIONS
    if generations_today(user.id) >= limit:
        await update.message.reply_text(
            f"وصلت حد اليوم ({limit} عملية توليد). جرّب بكرة، أو اشحن توكنز من /buy لرفع الحد 🙏")
        return
    ok, bal = charge(user.id, display_name(user), cost, f"{mode}:{difficulty}:{eff_lang}")
    if not ok:
        await update.message.reply_text(
            f"رصيدك {bal} توكن، وهذه العملية تحتاج {cost} توكن 🪙\n"
            "اشحن من /buy أو شوف رصيدك /balance")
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
            await update.message.reply_text("ما قدرت أطلع بطاقات من هذا المحتوى، ورجعنا لك التوكنز. جرّب نصًا أطول.")
            return
        key = (update.effective_chat.id, user.id)
        DECKS[key] = Deck(cards=cards)
        await update.message.reply_text(
            f"جهزت {len(cards)} بطاقة 🃏 • المستوى: {DIFFICULTIES[difficulty]} • اللغة: {LANGUAGES[eff_lang]} • "
            f"خصمنا {cost} توكن، باقي {bal} 🪙")
        await send_card(key, ctx)
        return
    if not qs:
        refund(user.id, cost, mode)
        await update.message.reply_text(
            "ما قدرت أطلع أسئلة من هذا المحتوى، ورجعنا لك التوكنز. جرّب نصًا أطول أو صورة أوضح.")
        return
    await update.message.reply_text(f"🪙 خصمنا {cost} توكن، باقي {bal}")
    await begin_quiz_questions(update, ctx, qs, mode=mode, per_q_seconds=seconds,
                               difficulty=difficulty, language=eff_lang, exam_minutes=exam_minutes)

# ---------- flashcards flow ----------
async def send_card(key, ctx, edit_msg=None):
    chat_id, _ = key
    d = DECKS[key]
    card = d.cards[d.idx]
    d.flipped = False
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("اقلب البطاقة 🔄", callback_data="card:flip")]])
    body = f"🃏 بطاقة {d.idx+1}/{len(d.cards)}\n\n{card.front}"
    if edit_msg:
        await edit_msg.edit_text(body, reply_markup=kb)
    else:
        await ctx.bot.send_message(chat_id, body, reply_markup=kb)

async def on_card(update, ctx):
    cq = update.callback_query
    await cq.answer()
    key = (cq.message.chat_id, cq.from_user.id)
    d = DECKS.get(key)
    action = cq.data.split(":")[1]
    if action == "review_unknown":
        # unknown deck stored in user_data at finish
        cards = ctx.user_data.pop("unknown_cards", [])
        if not cards:
            await cq.edit_message_text("ما فيه بطاقات للمراجعة.")
            return
        DECKS[key] = Deck(cards=cards)
        await cq.edit_message_text(f"مراجعة {len(cards)} بطاقة ما عرفتها 💪")
        await send_card(key, ctx)
        return
    if not d or d.idx >= len(d.cards):
        return
    card = d.cards[d.idx]
    if action == "flip" and not d.flipped:
        d.flipped = True
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("أعرفها ✅", callback_data="card:know"),
            InlineKeyboardButton("ما أعرفها ❌", callback_data="card:dont"),
        ]])
        await cq.edit_message_text(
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
        kb = None
        if d.unknown:
            ctx.user_data["unknown_cards"] = d.unknown
            kb = InlineKeyboardMarkup([[InlineKeyboardButton(
                f"🔁 مراجعة اللي ما عرفتها ({len(d.unknown)})",
                callback_data="card:review_unknown")]])
        del DECKS[key]
        await cq.edit_message_text(
            f"انتهت البطاقات! 🃏\nعرفتها: {d.known}/{total} ({pct}%)\n"
            "أرسل محتوى جديد أو /cards لبطاقات جديدة.", reply_markup=kb)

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
        return None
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
            await cq.edit_message_text(msg)
        else:
            await update.message.reply_text(msg)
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
        message = cq.message if cq else update.message
    await begin_quiz_questions(_Shim(), ctx, qs, mode="mistakes")

async def on_mistakes_cb(update, ctx):
    cq = update.callback_query
    await cq.answer()
    action = cq.data.split(":")[1]
    if action == "show":
        rows = await asyncio.to_thread(get_mistakes, cq.from_user.id, 10)
        await cq.edit_message_text(mistakes_text(rows), reply_markup=mistakes_kb(rows))
    elif action == "retry":
        await retry_mistakes(update, ctx, cq=cq)
    elif action == "clear":
        await asyncio.to_thread(clear_mistakes, cq.from_user.id)
        await cq.edit_message_text("انمسحت أخطاؤك المحفوظة 🗑")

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
        await update.message.reply_text("النتائج غير متاحة حاليًا."); return
    if not rows:
        await update.message.reply_text("ما عندك نتائج بعد. أرسل PDF أو نص أو صورة وابدأ أول اختبار 📝")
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
    await update.message.reply_text("\n".join(lines))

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
        await update.message.reply_text("الترتيب غير متاح حاليًا."); return
    if not rows:
        await update.message.reply_text("الترتيب فاضي بعد — كن أول واحد يكمّل اختبار 🏆")
        return
    medals = ["🥇", "🥈", "🥉"]
    lines = ["🏆 ترتيب الأبطال (حسب مجموع النقاط):"]
    for i, r in enumerate(rows):
        mark = medals[i] if i < 3 else f"{i+1}."
        you = " ← أنت" if r["user_id"] == update.effective_user.id else ""
        lines.append(f"{mark} {r['name'] or 'مستخدم'} — {r['pts']} نقطة | "
                     f"{r['n']} اختبار | متوسط {round(r['avg_pct'] or 0)}%{you}")
    await update.message.reply_text("\n".join(lines))


# ---------- summary / wallet / plans / admin ----------
async def summary_cmd(update, ctx):
    if not await guard(update): return
    text = ctx.user_data.get("last_text")
    if not text:
        await update.message.reply_text("أرسل PDF أو نص أو صورة أولًا، ثم /summary"); return
    user = update.effective_user
    ok, bal = charge(user.id, display_name(user), COST_SUMMARY, "summary")
    if not ok:
        await update.message.reply_text(f"رصيدك {bal} توكن، والملخص يحتاج {COST_SUMMARY}. اشحن من /buy 🪙"); return
    await update.message.reply_text("أجهز الملخص… 📝")
    async with _generation_sem:
        summary = await asyncio.to_thread(make_summary, text, get_language(user.id))
    ctx.user_data["last_summary"] = summary
    await update.message.reply_text(summary + f"\n\n🪙 خصمنا {COST_SUMMARY} توكن، باقي {bal}",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
            "📄 تصدير الملخص PDF", callback_data="export:summary")]]))

async def balance_cmd(update, ctx):
    if blocked(update): return
    user = update.effective_user
    bal = get_balance(user.id, display_name(user))
    await update.message.reply_text(
        f"🪙 رصيدك: {bal} توكن\n"
        f"التكلفة: سؤال/بطاقة = {COST_PER_QUESTION} توكن • صورة +{COST_IMAGE_EXTRA} • ملخص {COST_SUMMARY}\n"
        f"عمليات اليوم: {generations_today(user.id)}\nللشحن: /buy")

def discounted_stars(stars, pct):
    return max(1, round(stars * (100 - max(0, min(pct, 90))) / 100)) if pct else stars

def plans_kb(coupon_pct=0):
    rows = []
    for pid, t, stars in ALL_PLANS:
        price = discounted_stars(stars, coupon_pct)
        label = PLAN_LABELS.get(pid, f"🪙 {t} توكن")
        suffix = f" — {price} ⭐ (بدل {stars}، خصم {coupon_pct}%)" if coupon_pct and price < stars else f" — {stars} ⭐"
        rows.append([InlineKeyboardButton(f"{label}: {t} توكن{suffix}", callback_data=f"buy:{pid}")])
    rows.append([InlineKeyboardButton(
        f"👑 اشتراك شهري: {MONTHLY_TOKENS} توكن/شهر — {MONTHLY_STARS} ⭐",
        callback_data="buy:monthly")])
    rows.append([InlineKeyboardButton("🎟 عندي كوبون خصم", callback_data="menu:coupon")])
    return InlineKeyboardMarkup(rows)

async def buy_cmd(update, ctx):
    if blocked(update): return
    user = update.effective_user
    touch_user(user.id, display_name(user), update.effective_chat.id)
    bal = get_balance(user.id, display_name(user))
    code = ctx.user_data.get("coupon_code", "")
    coupon = get_coupon(code, user.id) if code else None
    pct = coupon["discount_pct"] if coupon else 0
    if code and not coupon: ctx.user_data.pop("coupon_code", None)
    note = f"\n🎟 كوبون {code} مفعّل: خصم {pct}% على الباقات (مو الاشتراك الشهري)." if pct else ""
    await update.message.reply_text(
        f"🪙 رصيدك الحالي: {bal} توكن\nاختر باقة (الدفع بنجوم تلجرام ⭐):{note}",
        reply_markup=plans_kb(pct))

async def on_buy_cb(update, ctx):
    cq = update.callback_query
    await cq.answer()
    plan = cq.data.split(":")[1]
    if plan == "monthly":
        title, tokens, stars, sub = "اشتراك شهري", MONTHLY_TOKENS, MONTHLY_STARS, 2592000
        desc = f"{tokens} توكن كل شهر لتوليد الأسئلة والبطاقات والملخصات. يتجدد تلقائيًا ويمكن إلغاؤه من إعدادات تلجرام."
    coupon_code = ""
    if plan != "monthly":
        found = [p for p in ALL_PLANS if p[0] == plan]
        if not found: return
        _, tokens, stars, sub = found[0][0], found[0][1], found[0][2], None
        title = f"{PLAN_LABELS.get(plan, str(tokens)+' توكن')} — {tokens} توكن"
        desc = f"{tokens} توكن لتوليد الأسئلة والبطاقات والملخصات في بوت الاختبارات."
        code = ctx.user_data.get("coupon_code", "")
        coupon = get_coupon(code, cq.from_user.id) if code else None
        if coupon:
            coupon_code = code
            stars = discounted_stars(stars, coupon["discount_pct"])
            desc += f" (خصم كوبون {coupon['discount_pct']}%)"
    kwargs = dict(chat_id=cq.message.chat_id, title=title, description=desc,
                  payload=f"tokens:{plan}:{tokens}:{coupon_code or '-'}", currency="XTR",
                  prices=[LabeledPrice(title, stars)])
    if sub: kwargs["subscription_period"] = sub
    try:
        await ctx.bot.send_invoice(**kwargs)
    except Exception:
        log.exception("send_invoice failed")
        await cq.message.reply_text("ما قدرت أفتح الدفع حاليًا. جرّب مرة ثانية.")

async def pre_checkout(update, ctx):
    q = update.pre_checkout_query
    ok = q.currency == "XTR" and q.invoice_payload.startswith("tokens:")
    await q.answer(ok=ok, error_message=None if ok else "باقة غير صالحة.")

async def notify_admins(ctx, text, exclude_id=None):
    for aid in ADMIN_IDS:
        if aid == exclude_id: continue
        try: await ctx.bot.send_message(aid, text)
        except Exception: log.warning("admin notify failed for %s", aid, exc_info=True)

async def on_paid(update, ctx):
    sp = update.message.successful_payment
    user = update.effective_user
    try:
        parts = sp.invoice_payload.split(":")
        plan, tokens = parts[1], int(parts[2])
        coupon_code = parts[3] if len(parts) > 3 and parts[3] != "-" else ""
    except Exception:
        log.warning("bad payment payload"); return
    touch_user(user.id, display_name(user), update.effective_chat.id)
    coupon_note = ""
    try:
        with _db_lock, db() as c:
            cur = c.execute("INSERT OR IGNORE INTO payments(user_id,charge_id,plan,tokens,stars,created)"
                            " VALUES(?,?,?,?,?,?)",
                            (user.id, sp.telegram_payment_charge_id, plan, tokens,
                             sp.total_amount, _now()))
            if cur.rowcount == 0:
                return
            c.execute("UPDATE users SET balance=balance+?, total_bought=total_bought+? WHERE user_id=?",
                      (tokens, tokens, user.id))
            c.execute("INSERT INTO ledger(user_id,delta,reason,created) VALUES(?,?,?,?)",
                      (user.id, tokens, f"stars:{plan}", _now()))
            if coupon_code:
                cp = c.execute("SELECT * FROM coupons WHERE code=?", (coupon_code,)).fetchone()
                if cp and cp["used"] < cp["max_uses"]:
                    r = c.execute("INSERT OR IGNORE INTO coupon_redemptions(code,user_id,plan,stars_paid,created)"
                                  " VALUES(?,?,?,?,?)", (coupon_code, user.id, plan, sp.total_amount, _now()))
                    if r.rowcount:
                        c.execute("UPDATE coupons SET used=used+1 WHERE code=?", (coupon_code,))
                        coupon_note = f"\n🎟 كوبون {coupon_code} (خصم {cp['discount_pct']}%)"
                    else:
                        coupon_note = f"\n🎟 كوبون {coupon_code} (مستخدم من قبل من نفس المستخدم)"
                else:
                    coupon_note = f"\n⚠️ كوبون {coupon_code} لم يُحتسب (منتهي/مكتمل)"
    except Exception:
        log.exception("credit payment failed"); return
    if coupon_code:
        ctx.user_data.pop("coupon_code", None)
    bal = get_balance(user.id)
    await update.message.reply_text(
        f"تم الدفع بنجاح ⭐ أضفنا {tokens} توكن. رصيدك الآن {bal} 🪙 بالتوفيق!")
    uname = f"@{user.username}" if user.username else "بدون معرف"
    await notify_admins(ctx,
        f"💰 شراء جديد!\nالمستخدم: {display_name(user)} ({uname}) — id {user.id}\n"
        f"الباقة: {plan} | التوكنز: {tokens} | المدفوع: {sp.total_amount} ⭐{coupon_note}\n"
        f"رصيده الآن: {bal} توكن")

async def difficulty_cmd(update, ctx):
    if blocked(update): return
    arg = (ctx.args[0].lower() if ctx.args else "")
    mapping = {"easy": "easy", "سهل": "easy", "medium": "medium", "متوسط": "medium",
               "hard": "hard", "صعب": "hard"}
    if arg in mapping:
        set_difficulty(update.effective_user.id, mapping[arg])
        await update.message.reply_text(f"مستواك الآن: {DIFFICULTIES[mapping[arg]]}")
        return
    kb = InlineKeyboardMarkup([[InlineKeyboardButton(v, callback_data=f"diff:{k}")]
                               for k, v in DIFFICULTIES.items()]
                              + [[InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="menu:main")]])
    cur = get_difficulty(update.effective_user.id)
    await update.message.reply_text(f"مستواك الحالي: {DIFFICULTIES[cur]}\nاختر مستوى الأسئلة:",
                                    reply_markup=kb)

async def on_diff_cb(update, ctx):
    cq = update.callback_query
    await cq.answer()
    diff = cq.data.split(":")[1]
    if diff in DIFFICULTIES:
        set_difficulty(cq.from_user.id, diff)
        await cq.edit_message_text(f"مستواك الآن: {DIFFICULTIES[diff]}")

async def language_cmd(update, ctx):
    if blocked(update): return
    arg = (ctx.args[0].lower() if ctx.args else "")
    mapping = {"ar": "ar", "arabic": "ar", "عربي": "ar", "en": "en", "english": "en",
               "انجليزي": "en", "إنجليزي": "en", "auto": "auto", "تلقائي": "auto"}
    if arg in mapping:
        set_language(update.effective_user.id, mapping[arg])
        await update.message.reply_text(f"لغة الأسئلة الآن: {LANGUAGES[mapping[arg]]}",
                                        reply_markup=main_menu_kb())
        return
    kb = InlineKeyboardMarkup([[InlineKeyboardButton(v, callback_data=f"lang:{k}")]
                               for k, v in LANGUAGES.items()]
                              + [[InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="menu:main")]])
    cur = get_language(update.effective_user.id)
    await update.message.reply_text(
        f"لغة الأسئلة الحالية: {LANGUAGES[cur]}\n"
        "تلقائي = حسب لغة النص. العربية/English تترجم الأسئلة (الترجمة الكاملة تحتاج مفتاح LLM).\nاختر:",
        reply_markup=kb)

async def on_lang_cb(update, ctx):
    cq = update.callback_query
    await cq.answer()
    lang = cq.data.split(":")[1]
    if lang in LANGUAGES:
        set_language(cq.from_user.id, lang)
        await cq.edit_message_text(f"لغة الأسئلة الآن: {LANGUAGES[lang]}", reply_markup=main_menu_kb())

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
        reply_markup=main_menu_kb())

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
        [B("🔕 إيقاف التذكير", callback_data="remind:off"), B("🏠 القائمة", callback_data="menu:main")]])

async def remind_cmd(update, ctx):
    if blocked(update): return
    user = update.effective_user
    touch_user(user.id, display_name(user), update.effective_chat.id)
    arg = (ctx.args[0].lower() if ctx.args else "")
    if arg in ("off", "stop", "إيقاف", "وقف"):
        with _db_lock, db() as c:
            c.execute("UPDATE reminders SET enabled=0 WHERE user_id=?", (user.id,))
        await update.message.reply_text("🔕 أوقفنا تذكير المذاكرة اليومي.", reply_markup=main_menu_kb()); return
    hhmm = parse_hhmm(arg)
    if hhmm:
        await asyncio.to_thread(set_reminder, user.id, update.effective_chat.id, hhmm)
        await update.message.reply_text(
            f"⏰ تمام! بنذكّرك بالمذاكرة كل يوم الساعة {hhmm} (توقيت السعودية).",
            reply_markup=main_menu_kb()); return
    r = get_reminder(user.id)
    cur = f"تذكيرك الحالي: {r['time_hhmm']} يوميًا ✅" if r and r["enabled"] else "ما عندك تذكير مفعّل."
    await update.message.reply_text(
        f"⏰ تذكير المذاكرة اليومي\n{cur}\nاختر وقتًا، أو اكتب /remind 20:00 بأي وقت يناسبك:",
        reply_markup=reminder_kb())

async def on_remind_cb(update, ctx):
    cq = update.callback_query; await cq.answer()
    val = cq.data.split(":", 1)[1]
    if val == "off":
        with _db_lock, db() as c:
            c.execute("UPDATE reminders SET enabled=0 WHERE user_id=?", (cq.from_user.id,))
        await cq.edit_message_text("🔕 أوقفنا تذكير المذاكرة.", reply_markup=main_menu_kb()); return
    hhmm = parse_hhmm(val)
    if hhmm:
        await asyncio.to_thread(set_reminder, cq.from_user.id, cq.message.chat_id, hhmm)
        await cq.edit_message_text(f"⏰ تمام! بنذكّرك كل يوم الساعة {hhmm} (توقيت السعودية).",
                                   reply_markup=main_menu_kb())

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
        await update.message.reply_text("🔔 فعّلنا إشعارات العودة: بنذكّرك إذا غبت كم يوم. للإيقاف /notify off",
                                        reply_markup=main_menu_kb()); return
    if arg in ("off", "stop", "إيقاف", "وقف"):
        with _db_lock, db() as c:
            c.execute("UPDATE users SET notify_optin=0 WHERE user_id=?", (user.id,))
        await update.message.reply_text("🔕 أوقفنا إشعارات العودة.", reply_markup=main_menu_kb()); return
    with _db_lock, db() as c:
        r = c.execute("SELECT notify_optin FROM users WHERE user_id=?", (user.id,)).fetchone()
    on = bool(r and r["notify_optin"])
    B = InlineKeyboardButton
    await update.message.reply_text(
        f"🔔 إشعارات العودة: {'مفعّلة ✅' if on else 'موقوفة'}\n"
        f"إذا فعّلتها وغبت {REENGAGE_AFTER_DAYS} أيام، نرسل لك تذكيرًا لطيفًا (بحد أقصى مرة كل {REENGAGE_COOLDOWN_DAYS} أيام).",
        reply_markup=InlineKeyboardMarkup([
            [B("🔔 تفعيل", callback_data="notify:on"), B("🔕 إيقاف", callback_data="notify:off")],
            [B("🏠 القائمة", callback_data="menu:main")]]))

async def on_notify_cb(update, ctx):
    cq = update.callback_query; await cq.answer()
    val = cq.data.split(":")[1]
    ensure_user(cq.from_user.id, display_name(cq.from_user))
    with _db_lock, db() as c:
        c.execute("UPDATE users SET notify_optin=?, last_chat_id=? WHERE user_id=?",
                  (1 if val == "on" else 0, cq.message.chat_id, cq.from_user.id))
    await cq.edit_message_text("🔔 فعّلنا إشعارات العودة." if val == "on" else "🔕 أوقفنا إشعارات العودة.",
                               reply_markup=main_menu_kb())

async def _send_reminders(bot):
    today = local_now().date().isoformat()
    for r in due_reminders():
        info = streak_info(r["user_id"])
        streak_line = f"\n🔥 سلسلتك الحالية {info['streak']} يوم — لا تكسرها!" if info["streak"] else ""
        try:
            await bot.send_message(r["chat_id"],
                "⏰ وقت المذاكرة! أرسل PDF أو صورة أو نصًا وأجهز لك اختبارًا سريعًا،"
                f" أو جرّب سؤال اليوم المجاني /daily 📝{streak_line}",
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
                "ارجع بسؤال اليوم المجاني /daily، أو أرسل محتوى جديد وأجهز لك اختبارًا 📝\n"
                "لإيقاف هذه الرسائل: /notify off", reply_markup=main_menu_kb())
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
                    await notify_admins_for_app(app, f"💾 نسخة احتياطية تلقائية جاهزة: {os.path.basename(path)}")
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
            "أو أرسل محتوى الحين وأجهز اختبارك.", reply_markup=main_menu_kb()); return
    score = int(ctx.user_data.get("last_score", 0))
    code = await asyncio.to_thread(create_challenge, user.id, display_name(user), qs, score)
    link = await _challenge_link(ctx, code)
    await update.message.reply_text(
        f"⚔️ تحديك جاهز! نتيجتك {score}/{len(qs)}\nأرسل الرابط لصديقك يلعب نفس الأسئلة مجانًا:\n{link}\n"
        f"الرابط صالح {CHALLENGE_EXPIRY_DAYS} يومًا، وكل صديق يلعب مرة وحدة.",
        reply_markup=main_menu_kb())

async def on_challenge_cb(update, ctx):
    cq = update.callback_query; await cq.answer()
    class _Shim:
        effective_chat = cq.message.chat; effective_user = cq.from_user; message = cq.message
    await challenge_cmd(_Shim(), ctx)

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
        await update.message.reply_text("ما سويت تحديات بعد. كمّل اختبارًا واضغط «تحدَّ صديقًا» ⚔️"); return
    lines = ["⚔️ تحدياتك:"]
    for r in rows:
        lines.append(f"• {r['code']} — نتيجتك {r['creator_score']}/{r['total']} | "
                     f"لاعبون: {r['players']} | أفضل نتيجة ضدهم: {r['best'] if r['best'] is not None else '—'}")
    await update.message.reply_text("\n".join(lines), reply_markup=main_menu_kb())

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

# ---------- coupons ----------
def normalize_coupon(code):
    return re.sub(r"[^A-Z0-9_-]", "", (code or "").strip().upper())[:32]

def get_coupon(code, user_id=None):
    code = normalize_coupon(code)
    if not code: return None
    try:
        with _db_lock, db() as c:
            r = c.execute("SELECT * FROM coupons WHERE code=?", (code,)).fetchone()
            if not r or r["used"] >= r["max_uses"]: return None
            if r["expires"] and r["expires"] < _now(): return None
            if user_id and c.execute("SELECT 1 FROM coupon_redemptions WHERE code=? AND user_id=?",
                                     (code, user_id)).fetchone():
                return None
            return r
    except Exception: return None

async def coupon_cmd(update, ctx):
    if blocked(update): return
    user = update.effective_user
    if not ctx.args:
        code = ctx.user_data.get("coupon_code", "")
        await update.message.reply_text(
            ("🎟 كوبونك المفعّل: " + code + "\n" if code else "") +
            "اكتب الكوبون كذا: /coupon CODE\nالخصم ينطبق على باقات التوكنز (مو الاشتراك الشهري)، مرة وحدة لكل مستخدم.",
            reply_markup=main_menu_kb()); return
    code = normalize_coupon(ctx.args[0])
    coupon = get_coupon(code, user.id)
    if not coupon:
        await update.message.reply_text("الكوبون غير صالح أو منتهي أو سبق استخدمته 🎟"); return
    ctx.user_data["coupon_code"] = code
    await update.message.reply_text(
        f"🎟 تم تفعيل كوبون {code}: خصم {coupon['discount_pct']}% على الباقات. اختر باقتك:",
        reply_markup=plans_kb(coupon["discount_pct"]))

async def coupon_create_cmd(update, ctx):
    if update.effective_user.id not in ADMIN_IDS:
        await update.message.reply_text("هذا الأمر للإدارة فقط."); return
    if len(ctx.args) < 3:
        await update.message.reply_text("الاستخدام: /coupon_create CODE خصم% عدد_الاستخدامات [أيام_الصلاحية]\nمثال: /coupon_create WELCOME20 20 100 30"); return
    code = normalize_coupon(ctx.args[0])
    try:
        pct = max(1, min(90, int(ctx.args[1]))); max_uses = max(1, int(ctx.args[2]))
        days = int(ctx.args[3]) if len(ctx.args) > 3 else 30
    except ValueError:
        await update.message.reply_text("الأرقام غير صالحة."); return
    expires = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat() if days > 0 else None
    try:
        with _db_lock, db() as c:
            c.execute("INSERT INTO coupons(code,discount_pct,max_uses,expires,created_by,created)"
                      " VALUES(?,?,?,?,?,?)", (code, pct, max_uses, expires, update.effective_user.id, _now()))
    except Exception:
        await update.message.reply_text("الكوبون موجود من قبل أو صار خطأ."); return
    await update.message.reply_text(f"🎟 أنشأنا كوبون {code}: خصم {pct}%، {max_uses} استخدام، صالح {days} يومًا.")

async def coupons_cmd(update, ctx):
    if update.effective_user.id not in ADMIN_IDS:
        await update.message.reply_text("هذا الأمر للإدارة فقط."); return
    with _db_lock, db() as c:
        rows = c.execute("SELECT * FROM coupons ORDER BY created DESC LIMIT 20").fetchall()
    if not rows:
        await update.message.reply_text("ما فيه كوبونات. أنشئ واحدًا: /coupon_create CODE 20 100 30"); return
    lines = ["🎟 الكوبونات:"]
    for r in rows:
        lines.append(f"• {r['code']} — خصم {r['discount_pct']}% | استُخدم {r['used']}/{r['max_uses']}"
                     f" | ينتهي {(r['expires'] or 'بدون انتهاء')[:10]}")
    await update.message.reply_text("\n".join(lines))

async def coupon_delete_cmd(update, ctx):
    if update.effective_user.id not in ADMIN_IDS:
        await update.message.reply_text("هذا الأمر للإدارة فقط."); return
    if not ctx.args:
        await update.message.reply_text("الاستخدام: /coupon_delete CODE"); return
    code = normalize_coupon(ctx.args[0])
    with _db_lock, db() as c:
        cur = c.execute("DELETE FROM coupons WHERE code=?", (code,))
    await update.message.reply_text(f"انحذف كوبون {code} 🗑" if cur.rowcount else "ما لقينا الكوبون.")

# ---------- teacher classes / groups of students ----------
def create_class(owner_id, name):
    code = secrets.token_hex(3).upper()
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
    total = amount_each * len(to_ids)
    if total <= 0: return True, get_balance(from_id)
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

async def class_cmd(update, ctx):
    if blocked(update): return
    user = update.effective_user
    touch_user(user.id, display_name(user), update.effective_chat.id)
    args = ctx.args or []
    sub = args[0].lower() if args else "list"
    if sub == "create":
        name = " ".join(args[1:]) or f"فصل {display_name(user)}"
        code = await asyncio.to_thread(create_class, user.id, name)
        me = await ctx.bot.get_me()
        await update.message.reply_text(
            f"👩‍🏫 أنشأنا فصل «{name}»\nرمز الفصل: {code}\n"
            f"رابط انضمام الطلاب: https://t.me/{me.username}?start=class_{code}\n"
            f"أو يكتب الطالب: /class join {code}\n\n"
            "أوامرك: /class students " + code + " | /class give " + code + " 20 (20 توكن لكل طالب من رصيدك)"
            " | /class announce " + code + " نص الإعلان",
            reply_markup=main_menu_kb()); return
    if sub == "join":
        if len(args) < 2:
            await update.message.reply_text("الاستخدام: /class join CODE"); return
        joined = await asyncio.to_thread(join_class, args[1], user.id, display_name(user))
        if not joined:
            await update.message.reply_text("رمز الفصل غير صحيح."); return
        cls, is_new = joined
        await update.message.reply_text(
            f"{'✅ انضممت' if is_new else 'أنت عضو أصلًا'} في فصل «{cls['name']}» 👩‍🏫",
            reply_markup=main_menu_kb()); return
    if sub in ("students", "give", "announce", "leave"):
        if len(args) < 2:
            await update.message.reply_text(f"الاستخدام: /class {sub} CODE"); return
        code = args[1].strip().upper()
        with _db_lock, db() as c:
            cls = c.execute("SELECT * FROM classes WHERE code=?", (code,)).fetchone()
            members = c.execute("SELECT * FROM class_members WHERE code=? ORDER BY joined", (code,)).fetchall() if cls else []
        if not cls:
            await update.message.reply_text("ما لقينا الفصل."); return
        if sub == "leave":
            with _db_lock, db() as c:
                c.execute("DELETE FROM class_members WHERE code=? AND user_id=?", (code, user.id))
            await update.message.reply_text(f"طلعت من فصل «{cls['name']}»."); return
        if cls["owner_id"] != user.id:
            await update.message.reply_text("هذا الأمر لصاحب الفصل (المعلم) فقط."); return
        students = [m for m in members if m["user_id"] != user.id]
        if sub == "students":
            lines = [f"👩‍🏫 فصل «{cls['name']}» ({code}) — الطلاب: {len(students)}"]
            for m in students[:50]:
                info = streak_info(m["user_id"])
                lines.append(f"• {m['name'] or m['user_id']} — {info['quizzes']} اختبار، "
                             f"متوسط أفضل {info['best_pct']}%، سلسلة {info['streak']} 🔥")
            await update.message.reply_text("\n".join(lines)[:4000]); return
        if sub == "give":
            if len(args) < 3 or not args[2].isdigit():
                await update.message.reply_text(f"الاستخدام: /class give {code} 20"); return
            amount = max(1, min(1000, int(args[2])))
            if not students:
                await update.message.reply_text("ما فيه طلاب في الفصل بعد."); return
            ok, bal = await asyncio.to_thread(
                transfer_tokens, user.id, [m["user_id"] for m in students], amount, f"class:{code}")
            if not ok:
                await update.message.reply_text(
                    f"رصيدك {bal} توكن، وتحتاج {amount*len(students)} لتوزيع {amount} على {len(students)} طالب. اشحن من /buy ⭐"); return
            for m in students:
                try: await ctx.bot.send_message(m["user_id"],
                        f"🎁 معلمك أضاف لك {amount} توكن في فصل «{cls['name']}» 🪙")
                except Exception: pass
            await update.message.reply_text(
                f"✅ وزعنا {amount} توكن على {len(students)} طالب. باقي رصيدك {bal} 🪙"); return
        if sub == "announce":
            text = " ".join(args[2:]).strip()
            if not text:
                await update.message.reply_text(f"الاستخدام: /class announce {code} نص الإعلان"); return
            sent = 0
            for m in students:
                try:
                    await ctx.bot.send_message(m["user_id"], f"📣 إعلان فصل «{cls['name']}»:\n{text}")
                    sent += 1
                except Exception: pass
            await update.message.reply_text(f"📣 وصل الإعلان إلى {sent}/{len(students)} طالب."); return
    # list (default)
    with _db_lock, db() as c:
        mine = c.execute("SELECT * FROM classes WHERE owner_id=? ORDER BY created DESC", (user.id,)).fetchall()
        joined = c.execute("SELECT cl.* FROM classes cl JOIN class_members m ON m.code=cl.code"
                           " WHERE m.user_id=? AND cl.owner_id<>? ORDER BY cl.created DESC",
                           (user.id, user.id)).fetchall()
    lines = ["👩‍🏫 فصول المعلم/المجموعات:"]
    if mine:
        lines.append("فصولك:")
        for cl in mine: lines.append(f"• «{cl['name']}» — الرمز {cl['code']}")
    if joined:
        lines.append("منضم إليها:")
        for cl in joined: lines.append(f"• «{cl['name']}» — الرمز {cl['code']}")
    if not mine and not joined:
        lines.append("ما عندك فصول بعد.")
    lines.append("\nإنشاء فصل: /class create اسم الفصل\nانضمام: /class join CODE\n"
                 "باقات توكنز كبيرة للمعلم/المدرسة في /buy ⭐")
    await update.message.reply_text("\n".join(lines), reply_markup=main_menu_kb())

# ---------- daily question / streaks / badges ----------
DAILY_BANK = [
    ("كم يساوي 15% من 200؟", ["20", "30", "35", "45"], 1, "15% × 200 = 30"),
    ("ما عاصمة اليابان؟", ["سيول", "بكين", "طوكيو", "بانكوك"], 2, "عاصمة اليابان طوكيو."),
    ("Which word means «سريع»?", ["Slow", "Fast", "Weak", "Late"], 1, "Fast means سريع."),
    ("ما رمز الماء الكيميائي؟", ["CO2", "O2", "H2O", "NaCl"], 2, "الماء H2O."),
    ("كم عدد أضلاع السداسي؟", ["5", "6", "7", "8"], 1, "السداسي له 6 أضلاع."),
    ("من كتب مسرحية هاملت؟", ["ديكنز", "شكسبير", "هوميروس", "دانتي"], 1, "كتبها ويليام شكسبير."),
    ("What is the past tense of «go»?", ["Goed", "Gone to", "Went", "Going"], 2, "Past tense of go is went."),
    ("ما أكبر كوكب في المجموعة الشمسية؟", ["زحل", "المشتري", "نبتون", "الأرض"], 1, "المشتري هو الأكبر."),
    ("كم يساوي 7 × 8؟", ["54", "56", "63", "48"], 1, "7 × 8 = 56."),
    ("ما وحدة قياس القوة؟", ["الجول", "الواط", "النيوتن", "الباسكال"], 2, "وحدة القوة النيوتن."),
    ("Choose the correct sentence:", ["She don't like tea", "She doesn't likes tea",
     "She doesn't like tea", "She not like tea"], 2, "With she/he/it we use doesn't + base verb."),
    ("ما أول عنصر في الجدول الدوري؟", ["الهيليوم", "الأكسجين", "الهيدروجين", "الكربون"], 2, "الهيدروجين رقمه الذري 1."),
    ("كم دقيقة في ساعتين ونصف؟", ["120", "140", "150", "180"], 2, "2.5 × 60 = 150 دقيقة."),
    ("ما لغة البرازيل الرسمية؟", ["الإسبانية", "البرتغالية", "الفرنسية", "الإنجليزية"], 1, "لغة البرازيل البرتغالية."),
]

async def daily_cmd(update, ctx):
    if blocked(update): return
    user = update.effective_user
    touch_user(user.id, display_name(user), update.effective_chat.id)
    today = local_now().date().isoformat()
    with _db_lock, db() as c:
        done = c.execute("SELECT correct FROM daily_answers WHERE user_id=? AND day=?",
                         (user.id, today)).fetchone()
    if done:
        info = streak_info(user.id)
        await update.message.reply_text(
            f"✅ جاوبت سؤال اليوم ({'صح 🎉' if done['correct'] else 'خطأ، بكرة تعوض 💪'}).\n"
            f"🔥 سلسلتك: {info['streak']} يوم. ارجع بكرة لسؤال جديد مجاني!",
            reply_markup=main_menu_kb()); return
    q = None
    text = ctx.user_data.get("last_text")
    if text:
        try:
            async with _generation_sem:
                qs = await asyncio.to_thread(make_questions, text, 1,
                                             get_difficulty(user.id), get_language(user.id))
            if qs: q = qs[0]
        except Exception: q = None
    if q is None:
        t, opts, correct, expl = DAILY_BANK[local_now().date().toordinal() % len(DAILY_BANK)]
        q = Question(t, opts, correct, expl)
    ctx.user_data["daily_q"] = serialize_questions([q])[0]
    ctx.user_data["daily_day"] = today
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"{chr(65+i)}. {opt}", callback_data=f"daily:{i}")]
         for i, opt in enumerate(q.options)])
    await update.message.reply_text(
        f"🌟 سؤال اليوم المجاني (بدون توكنز، والصح يربحك {DAILY_REWARD_TOKENS} توكن):\n\n{q.text}",
        reply_markup=kb)

async def on_daily_cb(update, ctx):
    cq = update.callback_query; await cq.answer()
    user = cq.from_user
    today = local_now().date().isoformat()
    data = ctx.user_data.get("daily_q")
    if not data or ctx.user_data.get("daily_day") != today:
        await cq.edit_message_text("انتهى سؤال اليوم هذا. اكتب /daily لسؤال جديد 🌟"); return
    q = deserialize_questions([data])[0]
    chosen = int(cq.data.split(":")[1])
    correct = 1 if chosen == q.correct else 0
    with _db_lock, db() as c:
        cur = c.execute("INSERT OR IGNORE INTO daily_answers(user_id,day,correct,created) VALUES(?,?,?,?)",
                        (user.id, today, correct, _now()))
        if cur.rowcount == 0:
            await cq.edit_message_text("سبق جاوبت سؤال اليوم ✅ ارجع بكرة 🌟"); return
    streak, best, _ = await asyncio.to_thread(update_streak, user.id, display_name(user))
    reward = ""
    if correct and DAILY_REWARD_TOKENS > 0:
        bal = await asyncio.to_thread(grant_tokens, user.id, DAILY_REWARD_TOKENS, "daily_reward")
        reward = f"\n🎁 ربحت {DAILY_REWARD_TOKENS} توكن، رصيدك {bal} 🪙"
    verdict = "✅ صحيح!" if correct else f"❌ خطأ. الصحيحة: {chr(65+q.correct)}. {q.options[q.correct]}"
    await cq.edit_message_text(
        f"🌟 سؤال اليوم\n\n{q.text}\n\n{verdict}\n{q.explanation}{reward}\n"
        f"🔥 سلسلتك: {streak} يوم (الأفضل {best})",
        reply_markup=main_menu_kb())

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
    lines.append("\nحافظ على سلسلتك: سؤال اليوم /daily أو أي اختبار كل يوم 🔥")
    await update.message.reply_text("\n".join(lines), reply_markup=main_menu_kb())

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
                                        reply_markup=main_menu_kb()); return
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
    lines.append("\n💡 خطة سريعة: راجع أخطاءك /retry، ثم أعد اختبار نفس المحتوى بمستوى أسهل، "
                 "ثم ارفع المستوى تدريجيًا. وبطاقات الحفظ /cards تثبّت المصطلحات.")
    B = InlineKeyboardButton
    await update.message.reply_text("\n".join(lines)[:4000], reply_markup=InlineKeyboardMarkup([
        [B("🔁 إعادة اختبار الأخطاء", callback_data="mistakes:retry")],
        [B("📄 تصدير أخطائي PDF", callback_data="export:mistakes"),
         B("🏠 القائمة", callback_data="menu:main")]]))

# ---------- PDF export / certificate ----------
def _shape_text(text):
    try:
        import arabic_reshaper
        from bidi.algorithm import get_display
        return get_display(arabic_reshaper.reshape(str(text)))
    except Exception:
        return str(text)

def make_pdf_bytes(title, sections):
    """sections: list of (heading, [lines]). Arabic shaped + RTL when Arabic dominates."""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.enums import TA_RIGHT, TA_LEFT, TA_CENTER
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, PageBreak
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    import html as _html
    font = "Helvetica"
    for path in [os.getenv("QUIZ_PDF_FONT", ""),
                 "/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf",
                 "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]:
        if path and os.path.exists(path):
            try:
                pdfmetrics.registerFont(TTFont("QuizFont", path)); font = "QuizFont"; break
            except Exception: pass
    all_text = title + " ".join(h + " ".join(lines) for h, lines in sections)
    rtl = detect_language(all_text) == "ar"
    align = TA_RIGHT if rtl else TA_LEFT
    title_style = ParagraphStyle("t", fontName=font, fontSize=20, leading=28,
                                 alignment=TA_CENTER, spaceAfter=10)
    head_style = ParagraphStyle("h", fontName=font, fontSize=14, leading=20,
                                alignment=align, spaceBefore=12, spaceAfter=6)
    body_style = ParagraphStyle("b", fontName=font, fontSize=11.5, leading=17,
                                alignment=align, spaceAfter=4)
    def para(text, style):
        text = str(text)
        if detect_language(text) == "ar":
            text = _shape_text(text)
        return Paragraph(_html.escape(text).replace("\n", "<br/>"), style)
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, rightMargin=18*mm, leftMargin=18*mm,
                            topMargin=16*mm, bottomMargin=16*mm, title=title)
    story = [para(title, title_style)]
    for heading, lines in sections:
        if heading == "__PAGEBREAK__":
            story.append(PageBreak()); continue
        if heading:
            story.append(para(heading, head_style))
        for line in lines:
            story.append(para(line, body_style) if str(line).strip() else Spacer(1, 4))
    doc.build(story)
    return buf.getvalue()

def build_export(user, ctx, kind):
    """Returns (title, filename, sections) or (None, error_message, None)."""
    name = display_name(user)
    if kind == "questions":
        data = ctx.user_data.get("last_questions")
        if not data:
            return None, "ما فيه أسئلة أخيرة لتصديرها. كمّل اختبارًا أولًا 📝", None
        qs = deserialize_questions(data)
        q_lines, a_lines = [], []
        for i, q in enumerate(qs, 1):
            q_lines.append(f"{i}. {q.text}")
            for j, opt in enumerate(q.options):
                q_lines.append(f"   {chr(65+j)}. {opt}")
            q_lines.append("")
            a_lines.append(f"{i}. {chr(65+q.correct)}. {q.options[q.correct]}"
                           + (f" — {q.explanation}" if q.explanation else ""))
        return ("أسئلة الاختبار", "quiz-questions.pdf",
                [("الأسئلة", q_lines), ("__PAGEBREAK__", []), ("الإجابات والشرح", a_lines)])
    if kind == "mistakes":
        rows = get_mistakes(user.id, 50)
        if not rows:
            return None, "ما عندك أخطاء محفوظة لتصديرها 🎉", None
        lines = []
        for i, r in enumerate(rows, 1):
            opts = json.loads(r["options"])
            yours = "انتهى الوقت" if r["chosen"] < 0 else \
                (opts[r["chosen"]] if 0 <= r["chosen"] < len(opts) else "—")
            lines += [f"{i}. {r['question']}", f"إجابتك: {yours}",
                      f"الصحيحة: {opts[r['correct']]}",
                      (r["explanation"] or ""), ""]
        return ("مراجعة أخطائي", "my-mistakes.pdf", [("", lines)])
    if kind == "results":
        with _db_lock, db() as c:
            rows = c.execute("SELECT * FROM results WHERE user_id=? ORDER BY id DESC LIMIT 50",
                             (user.id,)).fetchall()
            agg = c.execute("SELECT COUNT(*) n, AVG(pct) avg_pct, MAX(pct) best, SUM(score) pts"
                            " FROM results WHERE user_id=?", (user.id,)).fetchone()
        if not rows:
            return None, "ما عندك نتائج بعد لتصديرها.", None
        lines = [f"عدد الاختبارات: {agg['n']} | المتوسط: {round(agg['avg_pct'] or 0)}% | "
                 f"الأفضل: {agg['best'] or 0}% | مجموع النقاط: {agg['pts'] or 0}", ""]
        for r in rows:
            lines.append(f"{(r['created'] or '')[:10]} — {r['score']}/{r['total']} ({r['pct']}%) — {r['mode']}")
        return ("نتائجي", "my-results.pdf", [("", lines)])
    if kind == "summary":
        summary = ctx.user_data.get("last_summary")
        if not summary:
            return None, "ما فيه ملخص أخير. سوِّ ملخصًا أولًا بـ /summary 📄", None
        return ("ملخص المحتوى", "summary.pdf", [("", summary.split("\n"))])
    if kind == "certificate":
        info = streak_info(user.id)
        if info["best_pct"] < CERTIFICATE_MIN_PCT:
            return None, (f"الشهادة تحتاج نتيجة {CERTIFICATE_MIN_PCT}% أو أعلى في اختبار/امتحان. "
                          f"أفضل نتيجتك الحين {info['best_pct']}% — قربت، كمّل 💪"), None
        today = local_now().date().isoformat()
        earned, _ = badges_for(info)
        lines = ["", "شهادة إتمام 🏅", "",
                 f"تشهد منصة بوت الاختبارات بأن الطالب/ة: {name}",
                 f"قد أتم بنجاح اختبارات المذاكرة التفاعلية وحقق أفضل نتيجة {info['best_pct']}%",
                 f"عدد الاختبارات المنجزة: {info['quizzes']} | مجموع النقاط: {info['points']}",
                 f"أفضل سلسلة مذاكرة: {info['best_streak']} يوم",
                 ("الشارات: " + "، ".join(earned)) if earned else "",
                 "", f"التاريخ: {today}", "", "بالتوفيق والنجاح الدائم 🎓"]
        return ("شهادة إتمام", "certificate.pdf", [("", lines)])
    return None, "نوع تصدير غير معروف. جرّب: /export questions|mistakes|results|summary|certificate", None

async def export_cmd(update, ctx, kind=None):
    if blocked(update): return
    user = update.effective_user
    touch_user(user.id, display_name(user), update.effective_chat.id)
    kind = kind or (ctx.args[0].lower() if ctx.args else "")
    aliases = {"أسئلة": "questions", "اختبار": "questions", "أخطاء": "mistakes",
               "نتائج": "results", "ملخص": "summary", "شهادة": "certificate"}
    kind = aliases.get(kind, kind)
    if kind not in ("questions", "mistakes", "results", "summary", "certificate"):
        B = InlineKeyboardButton
        await update.message.reply_text("📄 وش تبغى تصدّر PDF؟", reply_markup=InlineKeyboardMarkup([
            [B("📝 أسئلة آخر اختبار", callback_data="export:questions")],
            [B("🔍 أخطائي", callback_data="export:mistakes"), B("📊 نتائجي", callback_data="export:results")],
            [B("📄 الملخص", callback_data="export:summary"), B("🏅 شهادة إتمام", callback_data="export:certificate")],
            [B("🏠 القائمة", callback_data="menu:main")]])); return
    title, filename_or_err, sections = build_export(user, ctx, kind)
    if not title:
        await update.message.reply_text(filename_or_err, reply_markup=main_menu_kb()); return
    await update.message.reply_text("أجهز ملف PDF… 📄")
    try:
        pdf = await asyncio.to_thread(make_pdf_bytes, title, sections)
    except Exception:
        log.exception("PDF export failed")
        await update.message.reply_text("ما قدرت أجهز الـPDF حاليًا. جرّب مرة ثانية."); return
    await update.message.reply_document(
        InputFile(io.BytesIO(pdf), filename=filename_or_err),
        caption=f"📄 {title} — بالتوفيق!", reply_markup=main_menu_kb())

async def on_export_cb(update, ctx):
    cq = update.callback_query; await cq.answer()
    kind = cq.data.split(":")[1]
    class _Shim:
        effective_chat = cq.message.chat; effective_user = cq.from_user; message = cq.message
    ctx.args = [kind]
    await export_cmd(_Shim(), ctx, kind=kind)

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
            "👥 وضع المجموعة يشتغل داخل قروب تلجرام: أضف البوت للقروب، أرسل المحتوى هناك، "
            "ثم اكتب /groupquiz — كل الأعضاء يجاوبون ونشوف الترتيب بنهاية كل سؤال.\n"
            "للفصول والطلاب: /class", reply_markup=main_menu_kb()); return
    text = ctx.user_data.get("last_text")
    if not text:
        await update.message.reply_text(
            "أرسل المحتوى (PDF/نص/صورة) هنا في القروب أولًا، ثم اكتب /groupquiz 👥"); return
    nums = [int(a) for a in ctx.args if a.isdigit()]
    count = max(1, min(nums[0] if nums else DEFAULT_QUESTIONS, MAX_QUESTIONS))
    seconds = max(10, min(nums[1] if len(nums) > 1 else DEFAULT_TIMER, 120))
    cost = cost_for("quiz", count)
    ok, bal = charge(user.id, display_name(user), cost, "groupquiz")
    if not ok:
        await update.message.reply_text(f"رصيدك {bal} توكن، واختبار المجموعة يحتاج {cost}. اشحن من /buy ⭐"); return
    async with _generation_sem:
        qs = await asyncio.to_thread(make_questions, text, count,
                                     get_difficulty(user.id), get_language(user.id))
    if not qs:
        refund(user.id, cost, "groupquiz")
        await update.message.reply_text("ما قدرت أطلع أسئلة من المحتوى، ورجعنا التوكنز."); return
    old = GROUP_SESSIONS.pop(chat.id, None)
    if old and old.task and not old.task.done(): old.task.cancel()
    GROUP_SESSIONS[chat.id] = GroupSession(starter_id=user.id, questions=qs, per_q_seconds=seconds)
    await update.message.reply_text(
        f"👥 اختبار مجموعة: {len(qs)} أسئلة، {seconds} ثانية لكل سؤال. "
        "كل عضو يجاوب مرة وحدة لكل سؤال، والصحيحة بنقطة. جاهزين؟ 🎯")
    await send_group_question(chat.id, ctx)

async def send_group_question(chat_id, ctx):
    g = GROUP_SESSIONS.get(chat_id)
    if not g or g.finished: return
    q = g.questions[g.idx]
    g.answered = set()
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"{chr(65+i)}. {opt}", callback_data=f"gans:{g.idx}:{i}")]
         for i, opt in enumerate(q.options)]
        + [[InlineKeyboardButton("⏭ إنهاء السؤال الآن (للبادئ)", callback_data="group:skip")]])
    msg = await ctx.bot.send_message(
        chat_id, f"👥 السؤال {g.idx+1}/{len(g.questions)} ⏱ {g.per_q_seconds} ثانية\n\n{q.text}",
        reply_markup=kb)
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
    try:
        await ctx.bot.edit_message_text(body[:4000], chat_id=chat_id, message_id=g.message_id)
    except Exception: log.warning("group reveal edit failed", exc_info=True)
    g.idx += 1
    if g.idx < len(g.questions):
        await send_group_question(chat_id, ctx)
    else:
        await finish_group(chat_id, ctx)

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
        lines.append("ما أحد جاوب 😅 جرّبوا مرة ثانية بـ /groupquiz")
    await ctx.bot.send_message(chat_id, "\n".join(lines))

async def on_group_answer(update, ctx):
    cq = update.callback_query
    chat_id = cq.message.chat_id
    g = GROUP_SESSIONS.get(chat_id)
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
    if len(parts) != 3 or int(parts[1]) != g.idx:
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
async def send_support(update, ctx, text):
    user = update.effective_user
    text = (text or "").strip()[:2000]
    if not text:
        await update.message.reply_text("اكتب رسالتك بعد الأمر: /support وصف المشكلة"); return
    touch_user(user.id, display_name(user), update.effective_chat.id)
    with _db_lock, db() as c:
        cur = c.execute("INSERT INTO support_tickets(user_id,name,username,text,created) VALUES(?,?,?,?,?)",
                        (user.id, display_name(user), user.username or "", text, _now()))
        ticket_id = cur.lastrowid
    uname = f"@{user.username}" if user.username else "بدون معرف"
    await notify_admins(ctx,
        f"🆘 دعم/بلاغ جديد #{ticket_id}\nالمستخدم: {display_name(user)} ({uname}) — id {user.id}\n"
        f"الرسالة: {text}\n\nللرد عليه: /reply {user.id} نص الرد")
    await update.message.reply_text(
        f"✅ وصلت رسالتك للإدارة (رقم البلاغ #{ticket_id}). بنرد عليك هنا إن شاء الله.",
        reply_markup=main_menu_kb())

async def support_cmd(update, ctx):
    if blocked(update): return
    if ctx.args:
        await send_support(update, ctx, " ".join(ctx.args)); return
    ctx.user_data["pending_support"] = True
    await update.message.reply_text(
        "🆘 اكتب مشكلتك أو بلاغك في رسالة وحدة الحين، وبنحوّلها للإدارة مباشرة 👇",
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("✖️ إلغاء", callback_data="menu:main")]]))

async def reply_cmd(update, ctx):
    if update.effective_user.id not in ADMIN_IDS:
        await update.message.reply_text("هذا الأمر للإدارة فقط."); return
    if len(ctx.args) < 2 or not ctx.args[0].lstrip("-").isdigit():
        await update.message.reply_text("الاستخدام: /reply <user_id> نص الرد"); return
    uid = int(ctx.args[0]); text = " ".join(ctx.args[1:])
    try:
        await ctx.bot.send_message(uid, f"💬 رد من إدارة بوت الاختبارات:\n{text}")
    except Exception:
        await update.message.reply_text("ما قدرت أوصل الرد للمستخدم (يمكن حظر البوت)."); return
    with _db_lock, db() as c:
        c.execute("UPDATE support_tickets SET status='answered' WHERE user_id=? AND status='open'", (uid,))
    await update.message.reply_text(f"✅ وصل ردك للمستخدم {uid}.")

async def tickets_cmd(update, ctx):
    if update.effective_user.id not in ADMIN_IDS:
        await update.message.reply_text("هذا الأمر للإدارة فقط."); return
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
    """Consistent SQLite backup via the backup API + rotation. Returns path."""
    d = backup_dir(); os.makedirs(d, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    dest_path = os.path.join(d, f"quiz-{stamp}.db")
    with _db_lock:
        src = sqlite3.connect(DB_PATH); dst = sqlite3.connect(dest_path)
        try:
            src.backup(dst)
        finally:
            dst.close(); src.close()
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
    if update.effective_user.id not in ADMIN_IDS:
        await update.message.reply_text("هذا الأمر للإدارة فقط."); return
    await update.message.reply_text("أجهز نسخة احتياطية من قاعدة البيانات… 💾")
    try:
        path = await asyncio.to_thread(make_backup)
    except Exception:
        log.exception("manual backup failed")
        await update.message.reply_text("فشل النسخ الاحتياطي. راجع السجلات."); return
    size_kb = os.path.getsize(path) // 1024
    with open(path, "rb") as f:
        await update.message.reply_document(
            InputFile(f, filename=os.path.basename(path)),
            caption=f"💾 نسخة احتياطية ({size_kb} KB). احفظها في مكان آمن — فيها بيانات المستخدمين والأرصدة.")
    await notify_admins(ctx, f"💾 سوّى الأدمن نسخة احتياطية يدوية: {os.path.basename(path)} ({size_kb} KB)",
                        exclude_id=update.effective_user.id)

def status_data():
    data = {"ok": True, "uptime_seconds": int(time.time() - START_TIME),
            "errors": ERROR_COUNT, "db_ok": False, "users": None,
            "quizzes": None, "last_backup": None, "time_utc": _now()}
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

def start_status_server():
    if STATUS_PORT <= 0: return None
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            if path in ("/", "/status"):
                body, ctype = status_html().encode(), "text/html; charset=utf-8"
            elif path in ("/health", "/healthz", "/api/status"):
                body, ctype = json.dumps(status_data()).encode(), "application/json"
            else:
                self.send_response(404); self.end_headers(); return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers(); self.wfile.write(body)
        def log_message(self, *args): pass
    try:
        server = ThreadingHTTPServer(("0.0.0.0", STATUS_PORT), Handler)
    except Exception:
        log.exception("status server failed to start on %s", STATUS_PORT); return None
    threading.Thread(target=server.serve_forever, daemon=True, name="status-server").start()
    log.info("Status page on port %s (/status, /health)", STATUS_PORT)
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
                  f"صفحة الحالة: المنفذ {STATUS_PORT} (/status و /health)"]
    await update.message.reply_text("\n".join(lines), reply_markup=main_menu_kb())

async def error_handler(update, ctx):
    global ERROR_COUNT
    ERROR_COUNT += 1
    err = ctx.error
    log.exception("Unhandled error", exc_info=err)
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
        f"🚨 خطأ في البوت ({key})\n{str(err)[:500]}{who}\n"
        f"إجمالي الأخطاء منذ التشغيل: {ERROR_COUNT}. التفاصيل في سجلات الاستضافة.")

# ---------- main menu UX ----------
def _back_row():
    return [InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="menu:main")]

def main_menu_kb():
    """Hierarchical menu: only five main groups; details live in submenus."""
    B = InlineKeyboardButton
    return InlineKeyboardMarkup([
        [B("📝 اختبار", callback_data="menu:tests")],
        [B("🪙 التوكنز", callback_data="menu:tokens"),
         B("👤 حسابي وتقدمي", callback_data="menu:study")],
        [B("⚙️ الإعدادات", callback_data="menu:settings"),
         B("🎁 المزيد والدعم", callback_data="menu:more")],
    ])

def tests_menu_kb():
    B = InlineKeyboardButton
    return InlineKeyboardMarkup([
        [B("📝 اختيار من متعدد", callback_data="menu:quiz"),
         B("✅❌ صح/خطأ", callback_data="menu:truefalse")],
        [B("🎓 امتحان", callback_data="menu:exam"),
         B("⏱ اختبار مؤقت", callback_data="menu:timed")],
        [B("🃏 بطاقات حفظ", callback_data="menu:cards"),
         B("🗒 ملخص المحتوى", callback_data="menu:summary")],
        [B("🌟 سؤال اليوم المجاني", callback_data="menu:daily")],
        [B("✖️ إلغاء الحالي", callback_data="menu:cancel")],
        _back_row(),
    ])

def tokens_menu_kb():
    B = InlineKeyboardButton
    return InlineKeyboardMarkup([
        [B("🪙 رصيدي", callback_data="menu:balance"),
         B("⭐ شراء توكنز", callback_data="menu:buy")],
        [B("🎟 كوبون خصم", callback_data="menu:coupon"),
         B("🎁 دعوة صديق", callback_data="menu:referral")],
        _back_row(),
    ])

def study_menu_kb():
    B = InlineKeyboardButton
    return InlineKeyboardMarkup([
        [B("🔍 أخطائي", callback_data="menu:mistakes"),
         B("📊 نتائجي", callback_data="menu:results")],
        [B("🏆 الترتيب", callback_data="menu:leaderboard"),
         B("🎯 نقاط ضعفي", callback_data="menu:weakness")],
        [B("🔥 سلسلتي وشاراتي", callback_data="menu:badges"),
         B("📤 تصدير PDF", callback_data="menu:export")],
        _back_row(),
    ])

def settings_menu_kb():
    B = InlineKeyboardButton
    return InlineKeyboardMarkup([
        [B("🎚 مستوى الصعوبة", callback_data="menu:difficulty"),
         B("🌐 لغة الأسئلة", callback_data="menu:language")],
        [B("⏰ تذكير مذاكرة", callback_data="menu:remind"),
         B("🔔 إشعارات العودة", callback_data="menu:notify")],
        _back_row(),
    ])

def more_menu_kb():
    B = InlineKeyboardButton
    return InlineKeyboardMarkup([
        [B("⚔️ تحدي صديق", callback_data="menu:challenge"),
         B("👩‍🏫 فصولي/مجموعاتي", callback_data="menu:class")],
        [B("👥 وضع المجموعة", callback_data="menu:group"),
         B("🆘 دعم / بلاغ", callback_data="menu:support")],
        [B("❓ مساعدة", callback_data="menu:help")],
        _back_row(),
    ])

def back_menu_kb():
    return InlineKeyboardMarkup([_back_row()])

MENU_MODES = {"quiz": ("quiz", DEFAULT_QUESTIONS, 0, 0),
              "truefalse": ("truefalse", DEFAULT_QUESTIONS, 0, 0),
              "exam": ("exam", EXAM_DEFAULT_QUESTIONS, 0, EXAM_DEFAULT_MINUTES),
              "timed": ("timed", DEFAULT_QUESTIONS, DEFAULT_TIMER, 0),
              "cards": ("cards", DEFAULT_QUESTIONS, 0, 0)}
MODE_LABEL = {"quiz": "اختبار 📝", "truefalse": "صح/خطأ ✅❌", "exam": "امتحان 🎓",
              "timed": "اختبار مؤقت ⏱", "cards": "بطاقات 🃏"}

async def menu_cmd(update, ctx):
    if blocked(update): return
    touch_user(update.effective_user.id, display_name(update.effective_user),
               update.effective_chat.id)
    await update.message.reply_text("🏠 القائمة الرئيسية — اختر وش تبغى:", reply_markup=main_menu_kb())

async def on_menu_cb(update, ctx):
    cq = update.callback_query
    await cq.answer()
    action = cq.data.split(":")[1]
    # shim so command handlers that use update.message/effective_* work from a button
    class _Shim:
        effective_chat = cq.message.chat
        effective_user = cq.from_user
        message = cq.message
        callback_query = cq
    shim = _Shim()
    if action == "main":
        await cq.edit_message_text("🏠 القائمة الرئيسية — اختر وش تبغى:", reply_markup=main_menu_kb())
    elif action == "tests":
        await cq.edit_message_text("📝 اختبار — اختر النوع:", reply_markup=tests_menu_kb())
    elif action == "tokens":
        await cq.edit_message_text("🪙 التوكنز:", reply_markup=tokens_menu_kb())
    elif action == "study":
        await cq.edit_message_text("👤 حسابي وتقدمي:", reply_markup=study_menu_kb())
    elif action == "settings":
        await cq.edit_message_text("⚙️ الإعدادات:", reply_markup=settings_menu_kb())
    elif action == "more":
        await cq.edit_message_text("🎁 المزيد والدعم:", reply_markup=more_menu_kb())
    elif action == "help":
        await cq.edit_message_text(HELP, reply_markup=back_menu_kb())
    elif action == "cancel":
        key = (cq.message.chat_id, cq.from_user.id)
        sess = SESSIONS.pop(key, None)
        if sess:
            for t in (sess.timer_task, sess.exam_task):
                if t and not t.done(): t.cancel()
        DECKS.pop(key, None)
        ctx.user_data.pop("pending", None)
        await cq.edit_message_text("أُلغي الحالي. 🏠 القائمة الرئيسية:", reply_markup=main_menu_kb())
    elif action in MENU_MODES:
        mode, count, seconds, exam_minutes = MENU_MODES[action]
        if ctx.user_data.get("last_text"):
            await _from_last(shim, ctx, mode, count, seconds, exam_minutes=exam_minutes)
        else:
            ctx.user_data["pending"] = (mode, count, seconds, exam_minutes)
            await cq.edit_message_text(
                f"اخترت: {MODE_LABEL[mode]}\n\nأرسل الحين PDF أو صورة أو نص، وأجهزه لك مباشرة 👇",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("↩️ رجوع لأنواع الاختبار", callback_data="menu:tests")],
                     [InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="menu:main")]]))
    elif action == "summary": await summary_cmd(shim, ctx)
    elif action == "mistakes": await show_mistakes(shim, ctx)
    elif action == "results": await results_cmd(shim, ctx)
    elif action == "leaderboard": await leaderboard_cmd(shim, ctx)
    elif action == "referral": await referral_cmd(shim, ctx)
    elif action == "difficulty":
        ctx.args = []; await difficulty_cmd(shim, ctx)
    elif action == "language":
        ctx.args = []; await language_cmd(shim, ctx)
    elif action == "balance": await balance_cmd(shim, ctx)
    elif action == "buy": await buy_cmd(shim, ctx)
    elif action == "daily": ctx.args = []; await daily_cmd(shim, ctx)
    elif action == "badges": await badges_cmd(shim, ctx)
    elif action == "weakness": await weakness_cmd(shim, ctx)
    elif action == "export": ctx.args = []; await export_cmd(shim, ctx)
    elif action == "challenge": await challenge_cmd(shim, ctx)
    elif action == "remind": ctx.args = []; await remind_cmd(shim, ctx)
    elif action == "class": ctx.args = []; await class_cmd(shim, ctx)
    elif action == "group": ctx.args = []; await groupquiz_cmd(shim, ctx)
    elif action == "coupon": ctx.args = []; await coupon_cmd(shim, ctx)
    elif action == "notify": ctx.args = []; await notify_cmd(shim, ctx)
    elif action == "support": ctx.args = []; await support_cmd(shim, ctx)

async def myid_cmd(update, ctx):
    await update.message.reply_text(f"معرّفك: {update.effective_user.id}")

async def grant_cmd(update, ctx):
    if update.effective_user.id not in ADMIN_IDS:
        await update.message.reply_text("هذا الأمر للإدارة فقط."); return
    if len(ctx.args) < 2 or not ctx.args[0].lstrip("-").isdigit() or not ctx.args[1].lstrip("-").isdigit():
        await update.message.reply_text("الاستخدام: /grant <user_id> <amount>"); return
    uid, amount = int(ctx.args[0]), int(ctx.args[1])
    bal = grant_tokens(uid, amount)
    await update.message.reply_text(f"أضفنا {amount} توكن للمستخدم {uid}. رصيده الآن {bal} 🪙")
    try: await ctx.bot.send_message(uid, f"أضافت الإدارة {amount} توكن لرصيدك 🎁 رصيدك الآن {bal} 🪙")
    except Exception: pass

def admin_kb():
    B = InlineKeyboardButton
    return InlineKeyboardMarkup([
        [B("📊 إحصائيات", callback_data="admin:stats"), B("👥 المستخدمون", callback_data="admin:users")],
        [B("💰 آخر المشتريات", callback_data="admin:payments"), B("🎟 الكوبونات", callback_data="admin:coupons")],
        [B("🆘 بلاغات الدعم", callback_data="admin:tickets"), B("💾 نسخة احتياطية الآن", callback_data="admin:backup")],
        [B("🩺 حالة البوت", callback_data="admin:status")],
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
        daily = c.execute("SELECT COUNT(*) n FROM daily_answers WHERE day=?",
                          (local_now().date().isoformat(),)).fetchone()
    return (f"👑 لوحة الإدارة\nالمستخدمون: {u['n']} | أرصدتهم: {u['bal'] or 0} توكن\n"
            f"مشتريات: {pay['n']} عملية = {pay['stars'] or 0} ⭐ | توكنز مشتراة: {u['bought'] or 0}\n"
            f"توكنز مستهلكة: {u['spent'] or 0} | عمليات توليد اليوم: {today['n']}\n"
            f"إحالات: {ref['n']} (مكافآت: {ref['rw'] or 0}) | تحديات: {ch['n']} | فصول: {cls['n']}\n"
            f"تذكيرات مفعّلة: {rem['n']} | إشعارات عودة: {u['notify_on'] or 0} | أسئلة يومية اليوم: {daily['n']}\n\n"
            "أوامر: /grant <id> <amount> • /coupon_create CODE 20 100 30 • /broadcast نص")

async def admin_cmd(update, ctx):
    if update.effective_user.id not in ADMIN_IDS:
        await update.message.reply_text("هذا الأمر للإدارة فقط."); return
    text = await asyncio.to_thread(admin_stats_text)
    await update.message.reply_text(text, reply_markup=admin_kb())

async def users_cmd(update, ctx):
    if update.effective_user.id not in ADMIN_IDS:
        await update.message.reply_text("هذا الأمر للإدارة فقط."); return
    with _db_lock, db() as c:
        rows = c.execute("SELECT user_id,name,balance,total_bought,total_spent,last_seen"
                         " FROM users ORDER BY last_seen DESC LIMIT 15").fetchall()
    lines = ["👥 آخر المستخدمين نشاطًا:"]
    for r in rows:
        lines.append(f"• {r['name'] or '—'} (id {r['user_id']}) — رصيد {r['balance']} | "
                     f"اشترى {r['total_bought']} | صرف {r['total_spent']} | آخر ظهور {(r['last_seen'] or '')[:16]}")
    await update.message.reply_text("\n".join(lines)[:4000], reply_markup=admin_kb())

async def payments_cmd(update, ctx):
    if update.effective_user.id not in ADMIN_IDS:
        await update.message.reply_text("هذا الأمر للإدارة فقط."); return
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
    if update.effective_user.id not in ADMIN_IDS:
        await update.message.reply_text("هذا الأمر للإدارة فقط."); return
    text = " ".join(ctx.args or []).strip()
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
    if cq.from_user.id not in ADMIN_IDS:
        await cq.edit_message_text("هذا للإدارة فقط."); return
    action = cq.data.split(":")[1]
    class _Shim:
        effective_chat = cq.message.chat; effective_user = cq.from_user; message = cq.message
    if action == "stats":
        await cq.edit_message_text(await asyncio.to_thread(admin_stats_text), reply_markup=admin_kb())
    elif action == "users": await users_cmd(_Shim(), ctx)
    elif action == "payments": await payments_cmd(_Shim(), ctx)
    elif action == "coupons": await coupons_cmd(_Shim(), ctx)
    elif action == "tickets": await tickets_cmd(_Shim(), ctx)
    elif action == "backup": await backup_cmd(_Shim(), ctx)
    elif action == "status": await status_cmd(_Shim(), ctx)

# ---------- content handlers ----------
WELCOME = (
    "أهلًا بك في اختبرني 📝\n"
    "أرسل PDF أو صورة أو نصًا، وأحوّله لاختبار بتصحيح وشرح فوري.\n"
    f"🎁 رصيدك الابتدائي {FREE_TOKENS} توكن مجانًا.\n\n"
    "اختر من القائمة، أو أرسل محتواك مباشرة 👇")

HELP = (
    "أهلًا! أنا بوت الاختبارات 📝\n\n"
    "أرسل لي PDF أو نصًا أو صورة 📷، أو اختر من القائمة تحت 👇\n\n"
    "• 📝 اختبار اختيار من متعدد بتصحيح وشرح فوري\n"
    "• ✅❌ صح/خطأ (/truefalse)\n"
    "• 🎓 امتحان مختلط بمؤقت كلي وبدون تصحيح فوري (/exam 20 30 = 20 سؤال في 30 دقيقة)\n"
    "• ⏱ مؤقت لكل سؤال (/timed 30) • 🃏 بطاقات حفظ (/cards 8) • 📄 ملخص (/summary)\n"
    "• 🌐 لغة الأسئلة عربي/English/تلقائي (/language) • 🎚 المستوى (/difficulty)\n"
    "• 🔍 أخطائي (/mistakes) • 📊 نتائجي (/results) • 🏆 الترتيب (/leaderboard)\n"
    "• 🪙 رصيدي (/balance) • ⭐ شراء (/buy) • 🎁 ادعُ واكسب توكنز (/referral)\n"
    "• 🌟 سؤال اليوم المجاني (/daily) • 🔥 سلسلتي وشاراتي (/badges) • 🎯 نقاط ضعفي (/weakness)\n"
    "• ⚔️ تحدي صديق (/challenge) • ⏰ تذكير مذاكرة (/remind) • 📄 تصدير PDF وشهادة (/export)\n"
    "• 👩‍🏫 فصول المعلم (/class) • 👥 اختبار مجموعة في قروب (/groupquiz) • 🎟 كوبون (/coupon CODE)\n"
    "• 🔔 إشعارات العودة (/notify) — اختيارية وتقدر توقفها أي وقت\n"
    "• 🆘 دعم/بلاغ للإدارة (/support)\n"
    "• 🏠 القائمة (/menu) • ✖️ إلغاء (/cancel)\n\n"
    "حيلة: اكتب في تعليق الملف/الصورة: «صح وخطأ 10» أو «امتحان 20 30» أو «بطاقات 8» أو «10 صعب انجليزي».")

async def start(update, ctx):
    if blocked(update): return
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
                "أرسل محتوى وابدأ اختبارك، أو اختر من القائمة 👇", reply_markup=main_menu_kb())
            return
    if is_new:
        await update.message.reply_text(WELCOME + note, reply_markup=main_menu_kb())
    else:
        bal = get_balance(user.id)
        await update.message.reply_text(
            f"أهلًا بعودتك 👋 رصيدك {bal} توكن 🪙\n"
            "أرسل محتوى جديد (PDF/صورة/نص) أو اختر من القائمة 👇" + note,
            reply_markup=main_menu_kb())

async def help_cmd(update, ctx):
    if blocked(update): return
    ensure_user(update.effective_user.id, display_name(update.effective_user))
    await update.message.reply_text(HELP, reply_markup=back_menu_kb())

def _apply_pending(ctx, mode, count, seconds, exam_minutes):
    """Menu-chosen mode waiting for content; caption directive wins if explicit."""
    pending = ctx.user_data.pop("pending", None)
    if pending and mode == "quiz" and not seconds:
        return pending
    return mode, count, seconds, exam_minutes

async def on_text(update, ctx):
    if blocked(update): return
    if ctx.user_data.pop("pending_support", False):
        await send_support(update, ctx, update.message.text); return
    if not await guard(update):
        return
    raw = update.message.text
    first, _, rest = raw.partition("\n")
    mode, count, seconds, leftover, diff, lang, exam_min = parse_directive(first)
    # directive only counts if first line is short and had a keyword/number
    if len(first) <= 30 and (mode != "quiz" or leftover == ""):
        text = rest if rest.strip() else ""
        if not text:
            await update.message.reply_text("أرسل المحتوى بعد الأمر، أو أرسل PDF/صورة.")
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
        await update.message.reply_text(f"الملف أكبر من {MAX_PDF_MB:g} ميجا. صغّره وحاول مرة ثانية.")
        return
    mode, count, seconds, _, diff, lang, exam_min = parse_directive(update.message.caption or "")
    mode, count, seconds, exam_min = _apply_pending(ctx, mode, count, seconds, exam_min)
    await update.message.reply_text("أقرأ الملف وأجهز… ⏳")
    f = await doc.get_file()
    data = bytes(await f.download_as_bytearray())
    try:
        text = await asyncio.to_thread(extract_pdf, data)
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
                        language=lang, exam_minutes=exam_min)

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
        await msg.reply_text(f"الصورة أكبر من {MAX_IMAGE_MB:g} ميجا. صغّرها وحاول مرة ثانية.")
        return
    mode, count, seconds, _, diff, lang, exam_min = parse_directive(msg.caption or "")
    mode, count, seconds, exam_min = _apply_pending(ctx, mode, count, seconds, exam_min)
    await msg.reply_text("أقرأ الصورة وأستخرج الأسئلة… 📷⏳")
    f = await ctx.bot.get_file(file_id)
    data = bytes(await f.download_as_bytearray())
    async with _generation_sem:
        text = await asyncio.to_thread(extract_image_text, data, mime)
    if len(text.strip()) < 40:
        await msg.reply_text(
            "ما قدرت أقرأ نصًا كافيًا من الصورة 😕\n"
            "جرّب صورة أوضح وأقرب للنص وإضاءة زينة، أو أرسل النص مكتوبًا.")
        return
    await begin_content(update, ctx, text, mode, count, seconds, difficulty=diff,
                        is_image=True, language=lang, exam_minutes=exam_min)

async def _from_last(update, ctx, mode, count, seconds, exam_minutes=0):
    if not await guard(update):
        return
    text = ctx.user_data.get("last_text")
    if not text:
        await update.message.reply_text("أرسل PDF أو نص أو صورة أولًا.")
        return
    await begin_content(update, ctx, text, mode, count, seconds, exam_minutes=exam_minutes)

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
    key = (cq.message.chat_id, cq.from_user.id)
    s = SESSIONS.get(key)
    parts = cq.data.split(":")
    if not s or s.answered or len(parts) != 3 or int(parts[1]) != s.idx:
        return  # stale button from an old question
    await _resolve(key, ctx, chosen=int(parts[2]), cq=cq)

async def cancel(update, ctx):
    key = (update.effective_chat.id, update.effective_user.id)
    s = SESSIONS.pop(key, None)
    if s:
        for t in (s.timer_task, s.exam_task):
            if t and not t.done(): t.cancel()
    DECKS.pop(key, None)
    ctx.user_data.pop("pending", None)
    await update.message.reply_text("أُلغي الحالي. 🏠 القائمة الرئيسية:", reply_markup=main_menu_kb())

def main():
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise SystemExit("TELEGRAM_BOT_TOKEN env var is required (see README).")
    init_db()
    app = Application.builder().token(token).post_init(_post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("quiz", quiz_cmd))
    app.add_handler(CommandHandler("timed", timed_cmd))
    app.add_handler(CommandHandler(["truefalse", "tf"], truefalse_cmd))
    app.add_handler(CommandHandler(["exam", "final"], exam_cmd))
    app.add_handler(CommandHandler(["language", "lang"], language_cmd))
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
    app.add_handler(CommandHandler(["coupon", "discount"], coupon_cmd))
    app.add_handler(CommandHandler("coupon_create", coupon_create_cmd))
    app.add_handler(CommandHandler("coupons", coupons_cmd))
    app.add_handler(CommandHandler("coupon_delete", coupon_delete_cmd))
    app.add_handler(CommandHandler(["class", "classes", "teacher"], class_cmd))
    app.add_handler(CommandHandler(["daily", "dailyquestion"], daily_cmd))
    app.add_handler(CommandHandler(["badges", "streak"], badges_cmd))
    app.add_handler(CommandHandler(["weakness", "weaknesses", "analysis"], weakness_cmd))
    app.add_handler(CommandHandler(["export", "pdf", "certificate"], export_cmd))
    app.add_handler(CommandHandler(["groupquiz", "group"], groupquiz_cmd))
    app.add_handler(CommandHandler(["support", "report", "helpdesk"], support_cmd))
    app.add_handler(CommandHandler("reply", reply_cmd))
    app.add_handler(CommandHandler(["tickets", "supporttickets"], tickets_cmd))
    app.add_handler(CommandHandler(["backup", "dbbackup"], backup_cmd))
    app.add_handler(CommandHandler(["status", "health"], status_cmd))
    app.add_error_handler(error_handler)
    start_status_server()
    app.add_handler(PreCheckoutQueryHandler(pre_checkout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, on_paid))
    app.add_handler(CallbackQueryHandler(on_buy_cb, pattern=r"^buy:"))
    app.add_handler(CallbackQueryHandler(on_diff_cb, pattern=r"^diff:"))
    app.add_handler(CallbackQueryHandler(on_lang_cb, pattern=r"^lang:"))
    app.add_handler(CallbackQueryHandler(on_menu_cb, pattern=r"^menu:"))
    app.add_handler(MessageHandler(filters.Document.PDF, on_pdf))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, on_image))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(CallbackQueryHandler(on_answer, pattern=r"^ans:"))
    app.add_handler(CallbackQueryHandler(on_card, pattern=r"^card:"))
    app.add_handler(CallbackQueryHandler(on_mistakes_cb, pattern=r"^mistakes:"))
    app.add_handler(CallbackQueryHandler(on_remind_cb, pattern=r"^remind:"))
    app.add_handler(CallbackQueryHandler(on_notify_cb, pattern=r"^notify:"))
    app.add_handler(CallbackQueryHandler(on_challenge_cb, pattern=r"^challenge:"))
    app.add_handler(CallbackQueryHandler(on_daily_cb, pattern=r"^daily:"))
    app.add_handler(CallbackQueryHandler(on_export_cb, pattern=r"^export:"))
    app.add_handler(CallbackQueryHandler(on_admin_cb, pattern=r"^admin:"))
    app.add_handler(CallbackQueryHandler(on_group_answer, pattern=r"^(gans:|group:skip)"))
    webhook_url = os.getenv("WEBHOOK_URL", "").rstrip("/")
    if webhook_url:
        port = int(os.getenv("PORT", "10000"))
        secret = os.getenv("WEBHOOK_SECRET", "quiz-webhook")
        log.info("Quiz bot running (webhook) on port %s", port)
        app.run_webhook(listen="0.0.0.0", port=port, url_path=secret,
                        webhook_url=f"{webhook_url}/{secret}",
                        secret_token=os.getenv("WEBHOOK_SECRET_TOKEN") or None)
    else:
        log.info("Quiz bot running (polling)…")
        app.run_polling()

if __name__ == "__main__":
    main()
