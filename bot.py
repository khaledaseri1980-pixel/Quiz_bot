#!/usr/bin/env python3
"""Telegram quiz bot: PDF/text -> multiple-choice quiz with inline buttons + score.

Token: TELEGRAM_BOT_TOKEN env var (never hardcode / never paste in chat).
Optional LLM: OPENAI_API_KEY (+ OPENAI_MODEL, OPENAI_BASE_URL) for better questions.
Without LLM, falls back to extractive cloze-style question generation.
"""
import asyncio, io, json, os, random, re, logging, time
from collections import defaultdict, deque
from dataclasses import dataclass, field

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("quiz-bot")

MAX_QUESTIONS = int(os.getenv("QUIZ_MAX_QUESTIONS", "10"))
DEFAULT_QUESTIONS = int(os.getenv("QUIZ_DEFAULT_QUESTIONS", "5"))
MAX_PDF_MB = float(os.getenv("QUIZ_MAX_PDF_MB", "10"))
MAX_PDF_PAGES = int(os.getenv("QUIZ_MAX_PDF_PAGES", "100"))
MAX_TEXT_CHARS = int(os.getenv("QUIZ_MAX_TEXT_CHARS", "30000"))
COOLDOWN_SECONDS = int(os.getenv("QUIZ_COOLDOWN_SECONDS", "20"))
DAILY_LIMIT = int(os.getenv("QUIZ_DAILY_LIMIT", "20"))
MAX_CONCURRENT = int(os.getenv("QUIZ_MAX_CONCURRENT", "3"))
BLOCKED_USERS = {int(x) for x in os.getenv("QUIZ_BLOCKED_USERS", "").replace(",", " ").split() if x.isdigit()}
_generation_sem = asyncio.Semaphore(MAX_CONCURRENT)
_last_request: dict[int, float] = {}
_daily: dict[int, deque] = defaultdict(deque)

@dataclass
class Question:
    text: str
    options: list
    correct: int  # index
    explanation: str = ""

@dataclass
class Session:
    questions: list = field(default_factory=list)
    idx: int = 0
    score: int = 0
    answered: bool = False

SESSIONS: dict[tuple[int,int], Session] = {}  # (chat_id, user_id): no cross-user hijack

# ---------- text extraction ----------
def extract_pdf(data: bytes) -> str:
    from PyPDF2 import PdfReader
    reader = PdfReader(io.BytesIO(data))
    if len(reader.pages) > MAX_PDF_PAGES:
        raise ValueError(f"الملف أكثر من {MAX_PDF_PAGES} صفحة")
    return "\n".join((p.extract_text() or "") for p in reader.pages[:MAX_PDF_PAGES])[:MAX_TEXT_CHARS]

# ---------- question generation ----------
def llm_questions(text: str, n: int):
    """Return list[Question] via OpenAI-compatible API, or None if unavailable/fails."""
    key = os.getenv("OPENAI_API_KEY")
    if not key:
        return None
    try:
        import urllib.request
        base = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
        prompt = (
            f"From the text below, create {n} multiple-choice quiz questions in the "
            "same language as the text. Each: 4 options, exactly one correct, short "
            "explanation. Reply ONLY with JSON: "
            '{"questions":[{"text":str,"options":[str,str,str,str],'
            '"correct":int,"explanation":str}]}\n\nTEXT:\n' + text[:12000])
        req = urllib.request.Request(
            base + "/chat/completions",
            data=json.dumps({"model": model, "temperature": 0.4,
                             "messages": [{"role": "user", "content": prompt}]}).encode(),
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            content = json.load(r)["choices"][0]["message"]["content"]
        content = re.sub(r"^```(?:json)?|```$", "", content.strip(), flags=re.M)
        qs = []
        for q in json.loads(content)["questions"][:n]:
            opts = [str(o) for o in q["options"]][:4]
            if len(opts) == 4 and 0 <= int(q["correct"]) < 4:
                qs.append(Question(str(q["text"]), opts, int(q["correct"]),
                                   str(q.get("explanation", ""))))
        return qs or None
    except Exception as e:
        log.warning("LLM generation failed, using fallback: %s", e)
        return None

STOP = set("the a an and or of to in is are was were be been for on with as at by from "
           "that this it its not but have has had will would can could should may might "
           "في من إلى على أن إن ما لا لم لن هو هي كان كانت يكون هذا هذه ذلك التي الذي مع عن بعد قبل عند لدى بين غير كل أي أيضا".split())

def extractive_questions(text: str, n: int):
    """Cloze questions: blank a key term in a sentence, distractors from other terms."""
    sentences = [s.strip() for s in re.split(r"(?<=[.!؟?])\s+|\n+", text) if len(s.strip()) > 40]
    def terms(s):
        return [w.strip(".,:;()[]{}\"'«»") for w in s.split()
                if len(w.strip(".,:;()[]{}\"'«»")) > 3
                and w.strip(".,:;()[]{}\"'«»").lower() not in STOP
                and not w.strip(".,:;()[]{}\"'«»").isdigit()]
    vocab = list({t for s in sentences for t in terms(s)})
    random.shuffle(sentences)
    qs = []
    for s in sentences:
        if len(qs) >= n:
            break
        cand = terms(s)
        if not cand or len(vocab) < 4:
            continue
        answer = max(cand, key=len)
        distractors = random.sample([v for v in vocab if v != answer], 3)
        options = distractors + [answer]
        random.shuffle(options)
        blanked = s.replace(answer, "_____", 1)
        qs.append(Question(f"أكمل الفراغ:\n{blanked}", options, options.index(answer),
                           f"الإجابة الصحيحة: {answer}"))
    return qs

def make_questions(text: str, n: int):
    n = max(1, min(n, MAX_QUESTIONS))
    return llm_questions(text, n) or extractive_questions(text, n)

# ---------- safety / rate limits ----------
async def guard(update: Update) -> bool:
    """Per-user cooldown + rolling daily quota + blocklist. True = allowed."""
    user = update.effective_user
    if not user:
        return False
    if user.id in BLOCKED_USERS:
        return False
    now = time.time()
    if now - _last_request.get(user.id, 0) < COOLDOWN_SECONDS:
        await update.message.reply_text(f"انتظر {COOLDOWN_SECONDS} ثانية بين كل طلب 🙏")
        return False
    q = _daily[user.id]
    while q and q[0] < now - 86400:
        q.popleft()
    if len(q) >= DAILY_LIMIT:
        await update.message.reply_text("وصلت حد اليوم. جرّب بكرة 🙏")
        return False
    _last_request[user.id] = now
    q.append(now)
    return True

# ---------- handlers ----------
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "أهلًا! أنا بوت الاختبارات 📝\n"
        "أرسل لي ملف PDF أو نصًا/أسئلة، وأحوّله لاختبار اختيار من متعدد.\n"
        f"عدد الأسئلة الافتراضي {DEFAULT_QUESTIONS} — غيّره بـ /quiz 10 بعد إرسال المحتوى، "
        "أو أرسل المحتوى ومعه العدد في أول سطر مثل: 10\n"
        "/start للمساعدة")

async def send_question(key, ctx):
    chat_id = key[0]
    s = SESSIONS[key]
    q = s.questions[s.idx]
    s.answered = False
    kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"{chr(65+i)}. {opt}", callback_data=f"ans:{i}")]
         for i, opt in enumerate(q.options)])
    await ctx.bot.send_message(
        chat_id, f"السؤال {s.idx+1}/{len(s.questions)}\n\n{q.text}", reply_markup=kb)

async def begin_quiz(update: Update, ctx, text: str, n: int):
    text = text[:MAX_TEXT_CHARS]
    async with _generation_sem:  # cap parallel LLM/PDF work for all users
        qs = await asyncio.to_thread(make_questions, text, n)
    if not qs:
        await update.message.reply_text(
            "ما قدرت أطلع أسئلة من هذا المحتوى. جرّب نصًا أطول أو PDF فيه نص قابل للنسخ (مو صور).")
        return
    key = (update.effective_chat.id, update.effective_user.id)
    SESSIONS[key] = Session(questions=qs)
    ctx.user_data["last_text"] = text
    await update.message.reply_text(f"جهز الاختبار: {len(qs)} أسئلة. بالتوفيق! 🎯")
    await send_question(key, ctx)

def parse_count(text: str):
    """Leading number line = desired question count. Returns (count, rest)."""
    m = re.match(r"^\s*(\d{1,2})\s*\n", text)
    if m:
        return int(m.group(1)), text[m.end():]
    return DEFAULT_QUESTIONS, text

async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    n, text = parse_count(update.message.text)
    await begin_quiz(update, ctx, text, n)

async def on_pdf(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    doc = update.message.document
    if doc.file_size and doc.file_size > MAX_PDF_MB * 1024 * 1024:
        await update.message.reply_text(f"الملف أكبر من {MAX_PDF_MB:g} ميجا. صغّره وحاول مرة ثانية.")
        return
    caption = (update.message.caption or "").strip()
    n = int(caption) if caption.isdigit() else DEFAULT_QUESTIONS
    await update.message.reply_text("أقرأ الملف وأجهز الأسئلة… ⏳")
    f = await doc.get_file()
    data = bytes(await f.download_as_bytearray())
    try:
        text = extract_pdf(data)
    except ValueError as e:
        await update.message.reply_text(str(e))
        return
    except Exception:
        log.exception("PDF extract failed")
        await update.message.reply_text("ما قدرت أقرأ الـPDF. تأكد إنه سليم وفيه نص.")
        return
    if len(text.strip()) < 100:
        await update.message.reply_text("الملف ما فيه نص كافٍ (يمكن صفحاته صور).")
        return
    await begin_quiz(update, ctx, text, n)

async def quiz_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    text = ctx.user_data.get("last_text")
    if not text:
        await update.message.reply_text("أرسل PDF أو نص أولًا.")
        return
    n = int(ctx.args[0]) if ctx.args and ctx.args[0].isdigit() else DEFAULT_QUESTIONS
    await begin_quiz(update, ctx, text, n)

async def on_answer(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    cq = update.callback_query
    await cq.answer()
    chat_id = cq.message.chat_id
    key = (chat_id, cq.from_user.id)
    s = SESSIONS.get(key)
    if not s or s.answered or s.idx >= len(s.questions):
        return
    s.answered = True
    q = s.questions[s.idx]
    chosen = int(cq.data.split(":")[1])
    if chosen == q.correct:
        s.score += 1
        verdict = "✅ صحيح!"
    else:
        verdict = f"❌ خطأ. الصحيحة: {chr(65+q.correct)}. {q.options[q.correct]}"
    if q.explanation:
        verdict += f"\n{q.explanation}"
    await cq.edit_message_text(
        f"السؤال {s.idx+1}/{len(s.questions)}\n\n{q.text}\n\n{verdict}")
    s.idx += 1
    if s.idx < len(s.questions):
        await send_question(key, ctx)
    else:
        pct = round(100 * s.score / len(s.questions))
        await ctx.bot.send_message(
            chat_id,
            f"انتهى الاختبار! 🏁\nنتيجتك: {s.score}/{len(s.questions)} ({pct}%)\n"
            "أرسل محتوى جديد لاختبار آخر، أو /quiz لإعادة توليد أسئلة من نفس المحتوى.")
        del SESSIONS[key]

async def cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    SESSIONS.pop((update.effective_chat.id, update.effective_user.id), None)
    await update.message.reply_text("أُلغي الاختبار الحالي.")

def main():
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise SystemExit("TELEGRAM_BOT_TOKEN env var is required (see README).")
    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("quiz", quiz_cmd))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(MessageHandler(filters.Document.PDF, on_pdf))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(CallbackQueryHandler(on_answer, pattern=r"^ans:"))
    webhook_url = os.getenv("WEBHOOK_URL", "").rstrip("/")
    if webhook_url:  # Render/Railway web service: Telegram pushes updates, PORT binds health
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
