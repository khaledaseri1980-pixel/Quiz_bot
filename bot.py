#!/usr/bin/env python3
"""Telegram quiz bot: PDF/text/image -> quiz, flashcards, timed quiz.

Features: multiple-choice with instant correction, flashcards (flip/know/don't),
image questions via optional vision LLM or Tesseract OCR (Arabic+English),
per-question timer, persistent results + leaderboard + mistake review (SQLite).
Token: TELEGRAM_BOT_TOKEN env var (never hardcode / never paste in chat).
Optional LLM: OPENAI_API_KEY (+ OPENAI_MODEL, OPENAI_BASE_URL).
Without LLM, falls back to extractive cloze generation + OCR for images.
"""
import asyncio, base64, io, json, os, random, re, logging, sqlite3, threading, time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, Update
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
FREE_TOKENS = int(os.getenv("QUIZ_FREE_TOKENS", "20"))          # one-time welcome credit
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
            """)
            for col, ddl in [("difficulty", "ALTER TABLE results ADD COLUMN difficulty TEXT DEFAULT 'medium'")]:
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
    mode: str = "quiz"              # quiz | timed | mistakes
    message_id: int = 0
    timer_task: object = None
    mistakes: list = field(default_factory=list)  # (question, chosen)
    difficulty: str = "medium"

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

def llm_questions(text: str, n: int, difficulty='medium'):
    try:
        content = llm_chat([{"role": "user", "content":
            f"From the text below, create {n} multiple-choice quiz questions in the "
            f"same language as the text. Difficulty: {difficulty} "
            "(easy=direct recall, medium=understanding/application, hard=analysis, "
            "tricky distractors, multi-step). If the text already contains questions with "
            "options, use them (fix OCR errors). Each: 4 options, exactly one correct, "
            "short explanation of WHY the correct answer is right (2-3 sentences, teaching style). Reply ONLY with JSON: "
            '{"questions":[{"text":str,"options":[str,str,str,str],'
            '"correct":int,"explanation":str}]}\n\nTEXT:\n' + text[:12000]}])
        if not content:
            return None
        qs = []
        for q in _parse_json(content)["questions"][:n]:
            opts = [str(o) for o in q["options"]][:4]
            if len(opts) == 4 and 0 <= int(q["correct"]) < 4:
                qs.append(Question(str(q["text"]), opts, int(q["correct"]),
                                   str(q.get("explanation", ""))))
        return qs or None
    except Exception as e:
        log.warning("LLM questions failed, using fallback: %s", e)
        return None

def llm_cards(text: str, n: int, difficulty='medium'):
    try:
        content = llm_chat([{"role": "user", "content":
            f"From the text below, create {n} study flashcards (difficulty: {difficulty}) in the same language "
            "as the text. Front: a term or short question. Back: concise answer/"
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

def extractive_questions(text: str, n: int, difficulty='medium'):
    sentences = _sentences(text)
    # easy: shorter sentences; hard: longer/denser sentences first
    sentences.sort(key=len, reverse=(difficulty == 'hard'))
    if difficulty == 'medium': random.shuffle(sentences)
    vocab = list({t for s in sentences for t in _terms(s)})
    random.shuffle(sentences)
    qs = []
    for s in sentences:
        if len(qs) >= n:
            break
        cand = _terms(s)
        if not cand or len(vocab) < 4:
            continue
        answer = (min(cand, key=len) if difficulty == 'easy' else max(cand, key=len))
        options = random.sample([v for v in vocab if v != answer], 3) + [answer]
        random.shuffle(options)
        qs.append(Question(f"أكمل الفراغ:\n{s.replace(answer, '_____', 1)}",
                           options, options.index(answer),
                           f"💡 الشرح: الكلمة الصحيحة «{answer}» لأنها تكمل الجملة الأصلية: {s}"))
    return qs

def extractive_cards(text: str, n: int, difficulty='medium'):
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
        cards.append(Card(f"ما الكلمة الناقصة؟\n{s.replace(answer, '_____', 1)}",
                          f"{answer}\n\n{s}"))
    return cards

def make_questions(text, n, difficulty='medium'):
    n = max(1, min(n, MAX_QUESTIONS))
    return llm_questions(text, n, difficulty) or extractive_questions(text, n, difficulty)

def make_cards(text, n, difficulty='medium'):
    n = max(1, min(n, MAX_QUESTIONS))
    return llm_cards(text, n, difficulty) or extractive_cards(text, n, difficulty)

def make_summary(text):
    try:
        content = llm_chat([{"role": "user", "content":
            "Summarize the text below in its own language for a student: main idea, "
            "key points as bullets, important terms with brief definitions, and "
            "3 likely exam questions. Be concise.\n\nTEXT:\n" + text[:12000]}])
        if content: return content.strip()[:3900]
    except Exception: log.warning("LLM summary failed", exc_info=True)
    # extractive fallback: longest informative sentences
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
    ensure_user(user.id, display_name(user))
    return True

def blocked(update) -> bool:
    u = update.effective_user
    return not u or u.id in BLOCKED_USERS

def display_name(user) -> str:
    return (user.first_name or user.username or "مستخدم")[:30]

# ---------- directive parsing (caption / first line) ----------
def parse_directive(raw: str):
    """Returns (mode, count, per_q_seconds, rest).
    Examples: '10' | 'بطاقات 8' | 'مؤقت 30' | '10 مؤقت 20' | 'cards' | 'timed 45'"""
    mode, count, seconds, difficulty = "quiz", DEFAULT_QUESTIONS, 0, None
    text = raw or ""
    for pat, diff in [(r"سهل|easy", "easy"), (r"متوسط|medium", "medium"), (r"صعب|hard", "hard")]:
        if re.search(pat, text, re.I):
            difficulty = diff; text = re.sub(pat, "", text, flags=re.I); break
    m = re.search(r"(?:مؤقت|timed)\s*(\d{1,3})?", text, re.I)
    if m:
        mode = "timed"
        seconds = int(m.group(1)) if m.group(1) else DEFAULT_TIMER
        text = text[:m.start()] + text[m.end():]
    if re.search(r"بطاقات|فلاش|flash|cards?", text, re.I):
        mode = "cards"
        text = re.sub(r"بطاقات|فلاش\s*كاردز?|flashcards?|cards?", "", text, flags=re.I)
    m = re.search(r"\b(\d{1,2})\b", text)
    if m:
        count = int(m.group(1))
        text = text[:m.start()] + text[m.end():]
    return mode, max(1, min(count, MAX_QUESTIONS)), max(0, min(seconds, 300)), text.strip(" \n:-"), difficulty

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
    msg = await ctx.bot.send_message(
        chat_id, f"السؤال {s.idx+1}/{len(s.questions)}{timer}\n\n{q.text}", reply_markup=kb)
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
    lines = [f"انتهى الاختبار! 🏁",
             f"نتيجتك: {s.score}/{len(s.questions)} ({pct}%)",
             f"الوقت: {mins}:{secs:02d}"]
    kb = None
    if s.mistakes:
        lines.append(f"عندك {len(s.mistakes)} خطأ — راجعهم وتعلّم منهم 👇")
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔍 مراجعة أخطائي", callback_data="mistakes:show")],
            [InlineKeyboardButton("🔁 إعادة اختبار الأخطاء", callback_data="mistakes:retry")],
        ])
    else:
        lines.append("بدون أخطاء! 🎉")
    lines.append("أرسل محتوى جديد، أو /quiz أو /cards أو /timed من نفس المحتوى.")
    del SESSIONS[key]
    await ctx.bot.send_message(chat_id, "\n".join(lines), reply_markup=kb)

async def begin_quiz_questions(update, ctx, qs, mode="quiz", per_q_seconds=0, difficulty='medium'):
    key = (update.effective_chat.id, update.effective_user.id)
    old = SESSIONS.get(key)
    if old and old.timer_task and not old.timer_task.done():
        old.timer_task.cancel()
    SESSIONS[key] = Session(questions=qs, per_q_seconds=per_q_seconds,
                            mode="timed" if per_q_seconds else mode, difficulty=difficulty)
    label = f"اختبار مؤقت ({per_q_seconds} ثانية/سؤال)" if per_q_seconds else "اختبار"
    await update.message.reply_text(f"جهز {label}: {len(qs)} أسئلة • المستوى: {DIFFICULTIES[difficulty]}. بالتوفيق! 🎯")
    await send_question(key, ctx)

async def begin_content(update, ctx, text, mode, count, seconds, difficulty=None, is_image=False):
    text = text[:MAX_TEXT_CHARS]
    ctx.user_data["last_text"] = text
    user = update.effective_user
    difficulty = difficulty or get_difficulty(user.id)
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
    ok, bal = charge(user.id, display_name(user), cost, f"{mode}:{difficulty}")
    if not ok:
        await update.message.reply_text(
            f"رصيدك {bal} توكن، وهذه العملية تحتاج {cost} توكن 🪙\n"
            "اشحن من /buy أو شوف رصيدك /balance")
        return
    async with _generation_sem:
        if mode == "cards":
            cards = await asyncio.to_thread(make_cards, text, count, difficulty)
        else:
            qs = await asyncio.to_thread(make_questions, text, count, difficulty)
    if mode == "cards":
        if not cards:
            refund(user.id, cost, mode)
            await update.message.reply_text("ما قدرت أطلع بطاقات من هذا المحتوى، ورجعنا لك التوكنز. جرّب نصًا أطول.")
            return
        key = (update.effective_chat.id, user.id)
        DECKS[key] = Deck(cards=cards)
        await update.message.reply_text(
            f"جهزت {len(cards)} بطاقة 🃏 • المستوى: {DIFFICULTIES[difficulty]} • "
            f"خصمنا {cost} توكن، باقي {bal} 🪙")
        await send_card(key, ctx)
        return
    if not qs:
        refund(user.id, cost, mode)
        await update.message.reply_text(
            "ما قدرت أطلع أسئلة من هذا المحتوى، ورجعنا لك التوكنز. جرّب نصًا أطول أو صورة أوضح.")
        return
    await begin_quiz_questions(update, ctx, qs, mode=mode, per_q_seconds=seconds, difficulty=difficulty)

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
    mode_ar = {"quiz": "عادي", "timed": "مؤقت ⏱", "mistakes": "مراجعة أخطاء 🔁"}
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
        summary = await asyncio.to_thread(make_summary, text)
    await update.message.reply_text(summary + f"\n\n🪙 خصمنا {COST_SUMMARY} توكن، باقي {bal}")

async def balance_cmd(update, ctx):
    if blocked(update): return
    user = update.effective_user
    bal = get_balance(user.id, display_name(user))
    await update.message.reply_text(
        f"🪙 رصيدك: {bal} توكن\n"
        f"التكلفة: سؤال/بطاقة = {COST_PER_QUESTION} توكن • صورة +{COST_IMAGE_EXTRA} • ملخص {COST_SUMMARY}\n"
        f"عمليات اليوم: {generations_today(user.id)}\nللشحن: /buy")

def plans_kb():
    rows = [[InlineKeyboardButton(f"🪙 {t} توكن — {stars} ⭐", callback_data=f"buy:{pid}")]
            for pid, t, stars in PLANS]
    rows.append([InlineKeyboardButton(
        f"👑 اشتراك شهري: {MONTHLY_TOKENS} توكن/شهر — {MONTHLY_STARS} ⭐",
        callback_data="buy:monthly")])
    return InlineKeyboardMarkup(rows)

async def buy_cmd(update, ctx):
    if blocked(update): return
    bal = get_balance(update.effective_user.id, display_name(update.effective_user))
    await update.message.reply_text(
        f"🪙 رصيدك الحالي: {bal} توكن\nاختر باقة (الدفع بنجوم تلجرام ⭐):",
        reply_markup=plans_kb())

async def on_buy_cb(update, ctx):
    cq = update.callback_query
    await cq.answer()
    plan = cq.data.split(":")[1]
    if plan == "monthly":
        title, tokens, stars, sub = "اشتراك شهري", MONTHLY_TOKENS, MONTHLY_STARS, 2592000
        desc = f"{tokens} توكن كل شهر لتوليد الأسئلة والبطاقات والملخصات. يتجدد تلقائيًا ويمكن إلغاؤه من إعدادات تلجرام."
    else:
        found = [p for p in PLANS if p[0] == plan]
        if not found: return
        _, tokens, stars, sub = found[0][0], found[0][1], found[0][2], None
        title = f"{tokens} توكن"
        desc = f"{tokens} توكن لتوليد الأسئلة والبطاقات والملخصات في بوت الاختبارات."
    kwargs = dict(chat_id=cq.message.chat_id, title=title, description=desc,
                  payload=f"tokens:{plan}:{tokens}", currency="XTR",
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

async def on_paid(update, ctx):
    sp = update.message.successful_payment
    user = update.effective_user
    try:
        _, plan, tokens = sp.invoice_payload.split(":")
        tokens = int(tokens)
    except Exception:
        log.warning("bad payment payload"); return
    ensure_user(user.id, display_name(user))
    try:
        with _db_lock, db() as c:
            cur = c.execute("INSERT OR IGNORE INTO payments(user_id,charge_id,plan,tokens,stars,created)"
                            " VALUES(?,?,?,?,?,?)",
                            (user.id, sp.telegram_payment_charge_id, plan, tokens,
                             sp.total_amount, _now()))
            if cur.rowcount == 0:
                return  # duplicate delivery: already credited
            c.execute("UPDATE users SET balance=balance+?, total_bought=total_bought+? WHERE user_id=?",
                      (tokens, tokens, user.id))
            c.execute("INSERT INTO ledger(user_id,delta,reason,created) VALUES(?,?,?,?)",
                      (user.id, tokens, f"stars:{plan}", _now()))
    except Exception:
        log.exception("credit payment failed"); return
    bal = get_balance(user.id)
    await update.message.reply_text(
        f"تم الدفع بنجاح ⭐ أضفنا {tokens} توكن. رصيدك الآن {bal} 🪙 بالتوفيق!")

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
                               for k, v in DIFFICULTIES.items()])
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

async def admin_cmd(update, ctx):
    if update.effective_user.id not in ADMIN_IDS:
        await update.message.reply_text("هذا الأمر للإدارة فقط."); return
    def fetch():
        with _db_lock, db() as c:
            u = c.execute("SELECT COUNT(*) n, SUM(balance) bal, SUM(total_bought) bought,"
                          " SUM(total_spent) spent FROM users").fetchone()
            pay = c.execute("SELECT COUNT(*) n, SUM(stars) stars FROM payments").fetchone()
            today = c.execute("SELECT COUNT(*) n FROM usage WHERE created>=date('now')").fetchone()
            return u, pay, today
    u, pay, today = await asyncio.to_thread(fetch)
    await update.message.reply_text(
        f"👑 الإدارة\nالمستخدمون: {u['n']} | أرصدتهم: {u['bal'] or 0} توكن\n"
        f"مشتريات: {pay['n']} عملية = {pay['stars'] or 0} ⭐ | توكنز مشتراة: {u['bought'] or 0}\n"
        f"توكنز مستهلكة: {u['spent'] or 0} | عمليات توليد اليوم: {today['n']}")

# ---------- content handlers ----------
HELP = (
    "أهلًا! أنا بوت الاختبارات 📝\n\n"
    "أرسل لي واحدًا من:\n"
    "• ملف PDF\n• نص / أسئلة\n• صورة فيها نص أو أسئلة 📷\n\n"
    "وأحوّله لاختبار اختيار من متعدد بتصحيح فوري.\n\n"
    "أوامر:\n"
    "/quiz 10 — اختبار من آخر محتوى (10 أسئلة)\n"
    "/timed 30 — اختبار مؤقت: 30 ثانية لكل سؤال ⏱\n"
    "/cards 8 — بطاقات حفظ من آخر محتوى 🃏\n"
    "/mistakes — مراجعة أخطائك 🔍\n"
    "/retry — إعادة اختبار أخطائك 🔁\n"
    "/results — نتائجك 📊\n"
    "/leaderboard — ترتيب الأبطال 🏆\n"
    "/summary — ملخص آخر محتوى 📝\n"
    "/difficulty — مستوى الصعوبة (سهل/متوسط/صعب)\n"
    "/balance — رصيد التوكنز 🪙\n"
    "/buy — شراء توكنز بنجوم تلجرام ⭐\n"
    "/cancel — إلغاء الحالي\n\n"
    "حيلة: اكتب في تعليق الملف/الصورة: «بطاقات 8» أو «مؤقت 30» أو «10 صعب».")

async def start(update, ctx):
    if not blocked(update):
        await update.message.reply_text(HELP)

async def on_text(update, ctx):
    if not await guard(update):
        return
    raw = update.message.text
    first, _, rest = raw.partition("\n")
    mode, count, seconds, leftover, diff = parse_directive(first)
    # directive only counts if first line is short and had a keyword/number
    if len(first) <= 30 and (mode != "quiz" or leftover == ""):
        text = rest if rest.strip() else ""
        if not text:
            await update.message.reply_text("أرسل المحتوى بعد الأمر، أو أرسل PDF/صورة.")
            return
        await begin_content(update, ctx, text, mode, count, seconds, difficulty=diff)
    else:
        await begin_content(update, ctx, raw, "quiz", DEFAULT_QUESTIONS, 0)

async def on_pdf(update, ctx):
    if not await guard(update):
        return
    doc = update.message.document
    if doc.file_size and doc.file_size > MAX_PDF_MB * 1024 * 1024:
        await update.message.reply_text(f"الملف أكبر من {MAX_PDF_MB:g} ميجا. صغّره وحاول مرة ثانية.")
        return
    mode, count, seconds, _, diff = parse_directive(update.message.caption or "")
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
    await begin_content(update, ctx, text, mode, count, seconds, difficulty=diff)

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
    mode, count, seconds, _, diff = parse_directive(msg.caption or "")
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
    await begin_content(update, ctx, text, mode, count, seconds, difficulty=diff, is_image=True)

async def _from_last(update, ctx, mode, count, seconds):
    if not await guard(update):
        return
    text = ctx.user_data.get("last_text")
    if not text:
        await update.message.reply_text("أرسل PDF أو نص أو صورة أولًا.")
        return
    await begin_content(update, ctx, text, mode, count, seconds)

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
    if s and s.timer_task and not s.timer_task.done():
        s.timer_task.cancel()
    DECKS.pop(key, None)
    await update.message.reply_text("أُلغي الحالي.")

def main():
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise SystemExit("TELEGRAM_BOT_TOKEN env var is required (see README).")
    init_db()
    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(CommandHandler("quiz", quiz_cmd))
    app.add_handler(CommandHandler("timed", timed_cmd))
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
    app.add_handler(PreCheckoutQueryHandler(pre_checkout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, on_paid))
    app.add_handler(CallbackQueryHandler(on_buy_cb, pattern=r"^buy:"))
    app.add_handler(CallbackQueryHandler(on_diff_cb, pattern=r"^diff:"))
    app.add_handler(MessageHandler(filters.Document.PDF, on_pdf))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, on_image))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(CallbackQueryHandler(on_answer, pattern=r"^ans:"))
    app.add_handler(CallbackQueryHandler(on_card, pattern=r"^card:"))
    app.add_handler(CallbackQueryHandler(on_mistakes_cb, pattern=r"^mistakes:"))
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
