"""
Railway Quiz Bot — JYOTIJAISVIKASH (v26)

CHANGES vs v25:
═══════════════════════════════════════════════════════════
1. AI Generate: Switched from OpenAI to Anthropic Claude API
   (claude-haiku-4-5-20251001) — fixes HTTP 429 Too Many Requests

2. SECRET KEY ACCESS SYSTEM:
   - Every new user must enter a secret key before using the bot
   - Keys stored in SQLite DB with expiry duration
   - Admin (ADMIN_IDS) can generate keys via /genkey command
   - Key formats: /genkey <key> <days>  (e.g. /genkey ABC123 30)
   - Contact info shown to users who don't have a key

3. GROUP QUIZ RESULT FIX:
   - Users who joined the group (sent ANY message or pressed joinquiz)
     but did NOT press "I am Ready" also get results tracked
   - Passive watchers who answered polls still get results/PDFs

Everything else from v25 preserved unchanged.
═══════════════════════════════════════════════════════════
"""

import os, json, re, datetime, urllib.request, time, asyncio, secrets, urllib.parse, sqlite3
from io import BytesIO
from collections import defaultdict

from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand,
)
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    PollAnswerHandler, CallbackQueryHandler,
    ContextTypes, ConversationHandler, filters,
)
from telegram.constants import ParseMode
from telegram.error import RetryAfter

from reportlab.pdfgen import canvas as rl_canvas
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
import unicodedata, tempfile

try:
    import pytesseract
    from PIL import Image as PILImage
    OCR_AVAILABLE = True
except ImportError:
    OCR_AVAILABLE = False

# ══════════════════════════════════════════════════════════════════════════════
#  CONFIG
# ══════════════════════════════════════════════════════════════════════════════
TOKEN              = os.environ.get("BOT_TOKEN", "8969978492:AAHMsKoKScJ5drqcpo3cSbzK-lMml2HeBQo")
# CHANGE 1: Anthropic Claude API key
ANTHROPIC_API_KEY  = os.environ.get("ANTHROPIC_API_KEY", "")  # Set via env var
ADMIN_IDS          = [1279367955]  # Replace with your actual Telegram user ID(s)
OWNER_USERNAME     = "Jaisvijyotivikash"
OWNER_PHONE        = "Harsh 7004237105"
QUESTIONS_FILE     = "questions.json"
USER_QUESTIONS_DIR = "user_questions"
LEADERBOARD_FILE   = "leaderboard.json"
USER_STATS_FILE    = "user_stats.json"
BATTLE_FILE        = "battles.json"
ACCESS_DB_FILE     = "access_keys.db"
PAGE_W, PAGE_H     = A4

FALLBACK_Q_TIMEOUT = 90

PDF_BRANDING_LINE1 = "VK Quiz : Success begins with practice | Call 9080335018"
PDF_BRANDING_LINE2 = "AOM, ACM & APO Live Test Series | 9080335018 se judne ke liye call karein"

_DIR    = os.path.dirname(os.path.abspath(__file__))
FONT_EN = os.path.join(_DIR, "NotoSans-Regular.ttf")
FONT_HI = os.path.join(_DIR, "NotoSansDevanagari-Regular.ttf")
FONT_BD = os.path.join(_DIR, "NotoSans-Bold.ttf")

def _dl_font(url, dest):
    print(f"Downloading {os.path.basename(dest)} ...")
    urllib.request.urlretrieve(url, dest)

if not os.path.exists(FONT_EN):
    _dl_font("https://github.com/googlefonts/noto-fonts/raw/main/hinted/ttf/NotoSans/NotoSans-Regular.ttf", FONT_EN)
if not os.path.exists(FONT_HI):
    _dl_font("https://github.com/googlefonts/noto-fonts/raw/main/hinted/ttf/NotoSansDevanagari/NotoSansDevanagari-Regular.ttf", FONT_HI)
if not os.path.exists(FONT_BD):
    _dl_font("https://github.com/googlefonts/noto-fonts/raw/main/hinted/ttf/NotoSans/NotoSans-Bold.ttf", FONT_BD)

os.makedirs(os.path.join(_DIR, USER_QUESTIONS_DIR), exist_ok=True)

# ══════════════════════════════════════════════════════════════════════════════
#  CHANGE 2: SQLITE ACCESS KEY SYSTEM
# ══════════════════════════════════════════════════════════════════════════════
def _init_access_db():
    con = sqlite3.connect(ACCESS_DB_FILE)
    cur = con.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS keys (
        key TEXT PRIMARY KEY,
        created_by INTEGER,
        duration_days INTEGER,
        note TEXT,
        created_at TEXT
    )""")
    cur.execute("""CREATE TABLE IF NOT EXISTS user_access (
        uid INTEGER PRIMARY KEY,
        key_used TEXT,
        granted_at TEXT,
        expires_at TEXT,
        name TEXT
    )""")
    con.commit(); con.close()

_init_access_db()

def db_add_key(key: str, created_by: int, duration_days: int, note: str = ""):
    con = sqlite3.connect(ACCESS_DB_FILE)
    con.execute("INSERT OR REPLACE INTO keys VALUES (?,?,?,?,?)",
                (key.upper(), created_by, duration_days, note, str(datetime.datetime.now())))
    con.commit(); con.close()

def db_key_exists(key: str) -> dict | None:
    con = sqlite3.connect(ACCESS_DB_FILE)
    row = con.execute("SELECT key,duration_days,note FROM keys WHERE key=?", (key.upper(),)).fetchone()
    con.close()
    return {"key": row[0], "duration_days": row[1], "note": row[2]} if row else None

def db_grant_access(uid: int, name: str, key: str, duration_days: int):
    now = datetime.datetime.now()
    if duration_days == 0:
        expires = "9999-12-31 23:59:59"
    else:
        expires = str(now + datetime.timedelta(days=duration_days))
    con = sqlite3.connect(ACCESS_DB_FILE)
    con.execute("INSERT OR REPLACE INTO user_access VALUES (?,?,?,?,?)",
                (uid, key.upper(), str(now), expires, name))
    con.commit(); con.close()

def db_check_access(uid: int) -> bool:
    """Returns True if user has valid (non-expired) access."""
    if uid in ADMIN_IDS:
        return True
    con = sqlite3.connect(ACCESS_DB_FILE)
    row = con.execute("SELECT expires_at FROM user_access WHERE uid=?", (uid,)).fetchone()
    con.close()
    if not row:
        return False
    expires_str = row[0]
    if expires_str == "9999-12-31 23:59:59":
        return True
    try:
        expires_dt = datetime.datetime.strptime(expires_str[:19], "%Y-%m-%d %H:%M:%S")
        return datetime.datetime.now() < expires_dt
    except:
        return False

def db_get_access_info(uid: int) -> dict | None:
    con = sqlite3.connect(ACCESS_DB_FILE)
    row = con.execute("SELECT key_used,granted_at,expires_at,name FROM user_access WHERE uid=?", (uid,)).fetchone()
    con.close()
    if not row: return None
    return {"key": row[0], "granted_at": row[1], "expires_at": row[2], "name": row[3]}

def db_list_keys() -> list:
    con = sqlite3.connect(ACCESS_DB_FILE)
    rows = con.execute("SELECT key,duration_days,note,created_at FROM keys ORDER BY created_at DESC").fetchall()
    con.close()
    return [{"key": r[0], "days": r[1], "note": r[2], "created": r[3]} for r in rows]

def db_list_users() -> list:
    con = sqlite3.connect(ACCESS_DB_FILE)
    rows = con.execute("SELECT uid,name,key_used,expires_at FROM user_access ORDER BY granted_at DESC").fetchall()
    con.close()
    return [{"uid": r[0], "name": r[1], "key": r[2], "expires": r[3]} for r in rows]

def db_delete_key(key: str):
    con = sqlite3.connect(ACCESS_DB_FILE)
    con.execute("DELETE FROM keys WHERE key=?", (key.upper(),))
    con.commit(); con.close()

def db_revoke_user(uid: int):
    con = sqlite3.connect(ACCESS_DB_FILE)
    con.execute("DELETE FROM user_access WHERE uid=?", (uid,))
    con.commit(); con.close()

# Conversation state for key entry
KEY_ENTRY = 999

# ══════════════════════════════════════════════════════════════════════════════
#  ACCESS GUARD DECORATOR
# ══════════════════════════════════════════════════════════════════════════════
def _no_access_message():
    return (
        "🔒 *Bot Access Required*\n\n"
        "This bot requires a secret access key.\n\n"
        "📲 *Contact to get your key:*\n"
        f"👤 Telegram: @{OWNER_USERNAME}\n"
        f"📞 WhatsApp/Call: {OWNER_PHONE}\n\n"
        "Once you have the key, send it here using:\n"
        "`/enterkey YOUR_SECRET_KEY`\n\n"
        "_Keys are time-limited. Contact owner to renew._"
    )

async def _check_and_prompt(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    """Returns True if user has access, False + sends message if not."""
    uid = update.effective_user.id
    if db_check_access(uid):
        return True
    # Check if expired
    info = db_get_access_info(uid)
    if info:
        # Has record but expired
        msg = (
            "⏰ *Your access has expired!*\n\n"
            f"Key used: `{info['key']}`\n"
            f"Expired: {info['expires_at'][:10]}\n\n"
            "Contact to renew:\n"
            f"👤 @{OWNER_USERNAME}\n"
            f"📞 {OWNER_PHONE}"
        )
    else:
        msg = _no_access_message()
    if update.callback_query:
        try: await update.callback_query.answer("🔒 Access required!", show_alert=True)
        except: pass
        await update.callback_query.message.reply_text(msg, parse_mode=ParseMode.MARKDOWN)
    elif update.message:
        await update.message.reply_text(msg, parse_mode=ParseMode.MARKDOWN)
    return False

# ══════════════════════════════════════════════════════════════════════════════
#  SAFE SEND
# ══════════════════════════════════════════════════════════════════════════════
async def _safe_send(coro_fn, *args, max_retries=5, **kwargs):
    for attempt in range(max_retries):
        try:
            return await coro_fn(*args, **kwargs)
        except RetryAfter as e:
            wait = e.retry_after + 1
            print(f"[RetryAfter] Waiting {wait}s (attempt {attempt+1})")
            await asyncio.sleep(wait)
        except Exception:
            raise
    return await coro_fn(*args, **kwargs)

# ══════════════════════════════════════════════════════════════════════════════
#  CONVERSATION STATES
# ══════════════════════════════════════════════════════════════════════════════
AC_TOPIC_NEW  = 100
AC_TOPIC_NAME = 101
CONTENT_WAIT  = 102
PASTE_WAIT    = 103
REVIEW_WAIT   = 104

SQ_TOPIC = 200
SQ_TITLE = 201
SQ_DESC  = 202
SQ_TIME  = 203

PM_QUESTION = 300
PM_PHOTO    = 301
PM_OPT_A    = 302
PM_OPT_B    = 303
PM_OPT_C    = 304
PM_OPT_D    = 305
PM_ANSWER   = 306

ASK_QUESTION = 400
ASK_PHOTO    = 401
ASK_OPT_A    = 402
ASK_OPT_B    = 403
ASK_OPT_C    = 404
ASK_OPT_D    = 405
ASK_ANSWER   = 406

# ══════════════════════════════════════════════════════════════════════════════
#  RUNTIME STATE
# ══════════════════════════════════════════════════════════════════════════════
user_data_store: dict        = {}
group_sessions:  dict        = {}
pending_group_sessions: dict = {}
quiz_lobby:      dict        = {}
pq_timers:       dict        = {}
gq_timer:        dict        = {}
personal_poll_map: dict      = {}
active_battles:  dict        = {}
pending_battles: dict        = {}

# ══════════════════════════════════════════════════════════════════════════════
#  USER STATS
# ══════════════════════════════════════════════════════════════════════════════
def load_user_stats() -> dict:
    if os.path.exists(USER_STATS_FILE):
        with open(USER_STATS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}

def save_user_stats(stats: dict):
    with open(USER_STATS_FILE, "w", encoding="utf-8") as f:
        json.dump(stats, f, ensure_ascii=False, indent=2)

def get_user_stat(uid: int) -> dict:
    stats = load_user_stats()
    key   = str(uid)
    if key not in stats:
        stats[key] = {
            "name": "", "total_quizzes": 0, "total_correct": 0, "total_wrong": 0,
            "total_questions": 0, "best_score_pct": 0.0, "badges": [],
            "streak_days": 0, "last_quiz_date": "", "streak_peak": 0,
            "topic_stats": {}, "battle_wins": 0, "battle_losses": 0,
        }
        save_user_stats(stats)
    return stats[key]

def update_user_stat(uid: int, name: str, correct: int, wrong: int, total: int,
                     score_pct: float, topic_slug: str = ""):
    stats = load_user_stats()
    key   = str(uid)
    s = stats.get(key, {})
    s["name"]            = name
    s["total_quizzes"]   = s.get("total_quizzes", 0) + 1
    s["total_correct"]   = s.get("total_correct", 0) + correct
    s["total_wrong"]     = s.get("total_wrong",   0) + wrong
    s["total_questions"] = s.get("total_questions",0) + total
    s["best_score_pct"]  = max(s.get("best_score_pct", 0.0), score_pct)
    today = str(datetime.date.today())
    last  = s.get("last_quiz_date", "")
    if last == today:
        pass
    elif last == str(datetime.date.today() - datetime.timedelta(days=1)):
        s["streak_days"] = s.get("streak_days", 0) + 1
    else:
        s["streak_days"] = 1
    s["last_quiz_date"] = today
    s["streak_peak"] = max(s.get("streak_peak", 0), s.get("streak_days", 1))
    if topic_slug:
        ts = s.setdefault("topic_stats", {})
        t  = ts.setdefault(topic_slug, {"correct":0,"wrong":0,"total":0})
        t["correct"] += correct; t["wrong"] += wrong; t["total"] += total
    badges = set(s.get("badges", []))
    q_count = s["total_quizzes"]; c_count = s["total_correct"]; streak = s.get("streak_days", 0)
    if q_count >= 1:   badges.add("Quiz Beginner 🎯")
    if q_count >= 10:  badges.add("Quiz Master 🏅")
    if q_count >= 50:  badges.add("Quiz Legend 👑")
    if c_count >= 50:  badges.add("Railway Expert 🚂")
    if c_count >= 100: badges.add("100 Correct ✅")
    if c_count >= 500: badges.add("500 Correct 🌟")
    if streak >= 7:    badges.add("7-Day Streak 🔥")
    if streak >= 30:   badges.add("30-Day Streak 💎")
    if score_pct >= 100.0: badges.add("Perfect Score 🎖")
    s["badges"] = list(badges)
    stats[key]  = s
    save_user_stats(stats)
    return s

# ══════════════════════════════════════════════════════════════════════════════
#  LEADERBOARD
# ══════════════════════════════════════════════════════════════════════════════
def load_leaderboard():
    if os.path.exists(LEADERBOARD_FILE):
        with open(LEADERBOARD_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return []

def save_to_leaderboard(name, uid, score, correct, wrong, total, cm, nm):
    board = load_leaderboard()
    entry = {"name": name, "uid": uid, "score": round(score, 2),
             "correct": correct, "wrong": wrong, "total": total,
             "date": str(datetime.date.today()), "correct_marks": cm, "neg_marks": nm}
    board.append(entry)
    with open(LEADERBOARD_FILE, "w", encoding="utf-8") as f:
        json.dump(board, f, ensure_ascii=False, indent=2)

def _filter_board(period: str) -> list:
    board = load_leaderboard()
    today = datetime.date.today()
    if period == "daily":
        entries = [e for e in board if e.get("date","") == str(today)]
    elif period == "weekly":
        cutoff = today - datetime.timedelta(days=7)
        entries = [e for e in board if e.get("date","") >= str(cutoff)]
    elif period == "monthly":
        cutoff = today - datetime.timedelta(days=30)
        entries = [e for e in board if e.get("date","") >= str(cutoff)]
    else:
        entries = board
    seen = {}
    for e in entries:
        k = e["uid"]
        if k not in seen or e["score"] > seen[k]["score"]:
            seen[k] = e
    return sorted(seen.values(), key=lambda x: x["score"], reverse=True)

def fmt_seconds(secs):
    secs = int(abs(secs)); m, s = divmod(secs, 60); h, m = divmod(m, 60)
    if h:  return f"{h}h {m}m {s}s"
    if m:  return f"{m}m {s}s"
    return f"{s}s"

# ══════════════════════════════════════════════════════════════════════════════
#  MCQ PARSER
# ══════════════════════════════════════════════════════════════════════════════
_BULLET_STRIP = re.compile(r'^[\s◆●•➤★✦◇○■□»◉▶►\-–—*]+')
_DIFF_TAG     = re.compile(r'\[(easy|medium|hard)\]', re.IGNORECASE)

def parse_mcq_text(text: str) -> list:
    text = (text.replace('\r\n', '\n').replace('\r', '\n')
            .replace('\u3002', '.').replace('\uff09', ')').replace('\uff08', '('))
    Q_START = re.compile(
        r'(?m)^[ \t]*(?:(?:MCQ|Q(?:uestion)?\.?\s*)|(?:Ques(?:tion)?\.?\s*))?'
        r'(\d{1,3})\s*[.):\-]\s*', re.IGNORECASE)
    starts = [(m.start(), m.end()) for m in Q_START.finditer(text)]
    if len(starts) >= 2:
        blocks = [text[e:starts[i+1][0] if i+1 < len(starts) else len(text)].strip()
                  for i, (s, e) in enumerate(starts)]
    else:
        blocks = [b.strip() for b in re.split(r'\n{2,}', text) if b.strip()]
    parsed = [q for q in (_parse_block(b) for b in blocks) if q]
    if len(parsed) <= 1 and '\n' in text:
        parsed = _split_on_answer_lines(text) or parsed
    return parsed

_OPT_PAT = re.compile(r'^[ \t]*[\(\[]?([A-Da-d])[\)\]\.:\s]\s*(.+)', re.IGNORECASE)
_ANS_PAT = re.compile(
    r'(?:(?:answer|ans|correct)\s*(?:/\s*(?:उत्तर|सही\s*उत्तर)\s*)?[:\-]+'
    r'|(?:उत्तर|सही\s*उत्तर)\s*[:\-]+)\s*\(?([A-Da-d1-4])\)?',
    re.IGNORECASE)
_QNUM_STRIP = re.compile(
    r'^[ \t]*(?:(?:MCQ|Q(?:uestion)?\.?\s*)|(?:Ques(?:tion)?\.?\s*))?\d{1,3}\s*[.):\-]\s*',
    re.IGNORECASE)

def _strip_bullets(line: str) -> str:
    return _BULLET_STRIP.sub('', line).strip()

def _split_on_answer_lines(text):
    positions = [m.start() for m in _ANS_PAT.finditer(text)]
    if not positions: return []
    results, prev = [], 0
    for pos in positions:
        eol = text.find('\n', pos); end = eol + 1 if eol != -1 else len(text)
        q = _parse_block(text[prev:end].strip())
        if q: results.append(q)
        prev = end
    return results

def _parse_block(block: str):
    if not block or len(block) < 5: return None
    lines = [l.strip() for l in block.split('\n') if l.strip()]
    if not lines: return None
    q_lines, opt_lines, answer_line, in_opts = [], [], "", False
    difficulty = "medium"
    for line in lines:
        dm = _DIFF_TAG.search(line)
        if dm: difficulty = dm.group(1).lower(); line = _DIFF_TAG.sub('', line).strip()
        if _ANS_PAT.search(line):
            answer_line = line; in_opts = False
        else:
            clean_line = _strip_bullets(line)
            if _OPT_PAT.match(clean_line): in_opts = True; opt_lines.append(clean_line)
            elif _OPT_PAT.match(line):     in_opts = True; opt_lines.append(line)
            elif not in_opts:
                cleaned = _QNUM_STRIP.sub('', line).strip()
                if cleaned: q_lines.append(cleaned)
    question_text = ' '.join(q_lines).strip()
    if not question_text or len(opt_lines) < 2: return None
    options = [_OPT_PAT.match(ol).group(2).strip()[:95]
               for ol in opt_lines[:4] if _OPT_PAT.match(ol)]
    if len(options) < 2: return None
    while len(options) < 4: options.append(f"Option {len(options)+1}")
    answer_idx = 0
    if answer_line:
        m = _ANS_PAT.search(answer_line)
        if m:
            val = m.group(1).upper()
            answer_idx = (max(0, min(3, int(val)-1)) if val.isdigit()
                          else max(0, min(3, ord(val)-ord('A'))))
    return {"question": question_text[:300], "options": options,
            "answer": answer_idx, "photo": None, "difficulty": difficulty}

def ocr_image(image_bytes):
    if not OCR_AVAILABLE: return ""
    try:
        img  = PILImage.open(BytesIO(image_bytes))
        text = pytesseract.image_to_string(img, lang='eng+hin')
        if len(text.strip()) < 20:
            text = pytesseract.image_to_string(img, lang='eng')
        return text
    except Exception as e:
        print(f"OCR error: {e}")
        try: return pytesseract.image_to_string(PILImage.open(BytesIO(image_bytes)))
        except: return ""

# ══════════════════════════════════════════════════════════════════════════════
#  TOPIC / QUESTION BANK
# ══════════════════════════════════════════════════════════════════════════════
def slugify(s: str) -> str:
    s = s.strip().lower()
    s = re.sub(r'[^a-z0-9\s-]', '', s)
    s = re.sub(r'\s+', '-', s)
    s = re.sub(r'-+', '-', s)
    return s[:64] or "topic"

def _topic_file(uid, slug):
    return os.path.join(_DIR, USER_QUESTIONS_DIR, f"{uid}__{slug}.json")

def list_user_topics(uid):
    topics = []; prefix = f"{uid}__"
    try:
        for fname in sorted(os.listdir(os.path.join(_DIR, USER_QUESTIONS_DIR))):
            if fname.startswith(prefix) and fname.endswith(".json"):
                slug = fname[len(prefix):-5]
                fpath = os.path.join(_DIR, USER_QUESTIONS_DIR, fname)
                try:
                    with open(fpath, "r", encoding="utf-8") as fp: data = json.load(fp)
                    meta = data.get("meta", {}); qs = data.get("questions", [])
                    topics.append({"slug": slug, "title": meta.get("title", slug),
                                   "description": meta.get("description", ""),
                                   "count": len(qs),
                                   "q_time_secs": meta.get("q_time_secs", 0)})
                except: pass
    except FileNotFoundError: pass
    return topics

def load_topic_questions(uid, slug):
    fpath = _topic_file(uid, slug)
    if os.path.exists(fpath):
        with open(fpath, "r", encoding="utf-8") as fp:
            return json.load(fp).get("questions", [])
    return []

def load_topic_meta(uid, slug):
    fpath = _topic_file(uid, slug)
    if os.path.exists(fpath):
        with open(fpath, "r", encoding="utf-8") as fp:
            return json.load(fp).get("meta", {})
    return {}

def save_topic(uid, slug, title, description, qs, q_time_secs=0):
    with open(_topic_file(uid, slug), "w", encoding="utf-8") as fp:
        json.dump({"meta": {"title": title, "description": description,
                             "q_time_secs": q_time_secs}, "questions": qs},
                  fp, ensure_ascii=False, indent=2)

def delete_topic(uid, slug):
    fpath = _topic_file(uid, slug)
    if os.path.exists(fpath): os.remove(fpath)

def _unique_slug(uid, base_slug):
    slug, i = base_slug, 1
    while os.path.exists(_topic_file(uid, slug)):
        slug = f"{base_slug}-{i}"; i += 1
    return slug

def _user_file(uid):
    return os.path.join(_DIR, USER_QUESTIONS_DIR, f"{uid}.json")

def load_user_questions(uid):
    f = _user_file(uid)
    if os.path.exists(f):
        with open(f, "r", encoding="utf-8") as fp: return json.load(fp)
    return []

def save_user_questions(uid, qs):
    with open(_user_file(uid), "w", encoding="utf-8") as fp:
        json.dump(qs, fp, ensure_ascii=False, indent=2)

def load_questions():
    if os.path.exists(QUESTIONS_FILE):
        with open(QUESTIONS_FILE, "r", encoding="utf-8") as f: return json.load(f)
    qs = _default_questions(); save_questions(qs); return qs

def save_questions(qs):
    with open(QUESTIONS_FILE, "w", encoding="utf-8") as f:
        json.dump(qs, f, ensure_ascii=False, indent=2)

def _default_questions():
    return [
        {"question": "As per Chapter XI, which vehicle is considered a Trolley?",
         "options": ["Self-propelled vehicle","Vehicle that can be lifted bodily off the line",
                     "Dip Lorry","Motor Trolley"], "answer": 1, "photo": None, "difficulty": "medium"},
        {"question": "A self-propelled trolley driven by a motor is called:",
         "options": ["Lorry","Rail Dolly","Motor Trolley","Cycle Trolley"],
         "answer": 2, "photo": None, "difficulty": "easy"},
        {"question": "Who is responsible for safe trolley working?",
         "options": ["Driver","Guard","Official-in-charge","Station Master"],
         "answer": 2, "photo": None, "difficulty": "easy"},
        {"question": "Before each journey brakes should be:",
         "options": ["Oiled","Painted","Tested","Replaced"], "answer": 2, "photo": None, "difficulty": "easy"},
        {"question": "Minimum persons on trolley in all cases?",
         "options": ["2","3","4","5"], "answer": 2, "photo": None, "difficulty": "medium"},
        {"question": "How much petrol may remain in the tank of a motor trolley?",
         "options": ["5 litres","7 litres","9 litres","12 litres"],
         "answer": 1, "photo": None, "difficulty": "hard"},
    ]

def get_weak_areas(uid: int) -> list:
    s = get_user_stat(uid)
    topic_stats = s.get("topic_stats", {})
    weak = []
    for slug, ts in topic_stats.items():
        total = ts.get("total", 0)
        if total < 3: continue
        pct = ts.get("correct", 0) / total * 100
        weak.append({"slug": slug, "accuracy": pct, "total": total,
                     "correct": ts.get("correct", 0), "wrong": ts.get("wrong", 0)})
    return sorted(weak, key=lambda x: x["accuracy"])

def search_user_topics_by_keyword(uid: int, keyword: str) -> list:
    kw = keyword.strip().lower()
    if not kw: return []
    results = []
    for t in list_user_topics(uid):
        title_match = kw in t["title"].lower() or kw in t["slug"].lower()
        desc_match  = kw in t.get("description","").lower()
        q_match_count = 0
        if not title_match and not desc_match:
            qs = load_topic_questions(uid, t["slug"])
            for q in qs:
                hay = q["question"].lower() + " " + " ".join(o.lower() for o in q.get("options",[]))
                if kw in hay:
                    q_match_count += 1
        if title_match or desc_match or q_match_count > 0:
            reason = ("title match" if title_match else
                      "description match" if desc_match else
                      f"{q_match_count} question(s) match")
            results.append({**t, "match_reason": reason, "q_match_count": q_match_count})
    legacy = load_user_questions(uid)
    if legacy:
        lq_count = sum(1 for q in legacy
                       if kw in q["question"].lower() or
                       any(kw in o.lower() for o in q.get("options",[])))
        if lq_count > 0:
            results.append({
                "slug": "__legacy", "title": "Unsorted", "description": "",
                "count": len(legacy), "q_time_secs": 0,
                "match_reason": f"{lq_count} question(s) match",
                "q_match_count": lq_count,
            })
    return results

# ══════════════════════════════════════════════════════════════════════════════
#  UI HELPERS
# ══════════════════════════════════════════════════════════════════════════════
async def _reply(update: Update, text: str, **kwargs):
    if update.callback_query:
        try: await update.callback_query.answer()
        except: pass
        return await update.callback_query.message.reply_text(text, **kwargs)
    elif update.message:
        return await update.message.reply_text(text, **kwargs)

def marks_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("+1 / -0.25 (Standard)", callback_data="marks_1_0.25"),
         InlineKeyboardButton("+2 / -0.5",             callback_data="marks_2_0.5")],
        [InlineKeyboardButton("+1 / No Negative",      callback_data="marks_1_0"),
         InlineKeyboardButton("+4 / -1 (UPSC style)",  callback_data="marks_4_1")],
        [InlineKeyboardButton("✏️ Custom Marks",        callback_data="marks_custom")],
    ])

def launch_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🎯 Start Personal Quiz", callback_data="launch_personal")],
        [InlineKeyboardButton("👥 Start in Group Chat", callback_data="launch_group")],
        [InlineKeyboardButton("📤 Copy Share Link",     callback_data="launch_sharelink")],
    ])

def review_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Save & Add More",   callback_data="rev_addmore")],
        [InlineKeyboardButton("🎯 Save & Start Quiz", callback_data="rev_startquiz")],
        [InlineKeyboardButton("🗑 Remove a Question", callback_data="rev_remove")],
        [InlineKeyboardButton("📋 View Full Bank",    callback_data="rev_viewall")],
        [InlineKeyboardButton("❌ Discard",           callback_data="rev_discard")],
    ])

def diff_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🟢 Easy Only",   callback_data="diff_easy"),
         InlineKeyboardButton("🟡 Medium Only", callback_data="diff_medium")],
        [InlineKeyboardButton("🔴 Hard Only",   callback_data="diff_hard"),
         InlineKeyboardButton("🌈 All Levels",  callback_data="diff_all")],
    ])

def main_menu_keyboard(uid, total):
    rows = [
        [InlineKeyboardButton("📝 Add Questions",  callback_data="menu_create"),
         InlineKeyboardButton("🎯 Start My Quiz",  callback_data="menu_myquiz")],
        [InlineKeyboardButton("📚 Question Bank",  callback_data="menu_bank"),
         InlineKeyboardButton("🚂 Shared Quiz",    callback_data="menu_sharedquiz")],
        [InlineKeyboardButton("📤 Share Quiz",     callback_data="menu_share"),
         InlineKeyboardButton("🏆 Leaderboard",    callback_data="lb_alltime")],
        [InlineKeyboardButton("🔍 Search Bank",    callback_data="menu_search"),
         InlineKeyboardButton("📊 My Stats",       callback_data="menu_mystats")],
        [InlineKeyboardButton("🧠 Weak Areas",     callback_data="menu_weakareas"),
         InlineKeyboardButton("🤖 AI Generate",    callback_data="menu_aigenerate")],
        [InlineKeyboardButton("⚔️ Battle",         callback_data="menu_battle"),
         InlineKeyboardButton("🗑 Delete All",     callback_data="menu_deleteall")],
        [InlineKeyboardButton("ℹ️ About",          callback_data="menu_about")],
    ]
    if uid in ADMIN_IDS:
        rows.append([InlineKeyboardButton("🔐 Admin Panel", callback_data="menu_admin")])
    return InlineKeyboardMarkup(rows)

def lb_keyboard(period: str):
    periods = [("Daily","lb_daily"),("Weekly","lb_weekly"),
               ("Monthly","lb_monthly"),("All-time","lb_alltime")]
    row = [InlineKeyboardButton(
               ("▶ " if p[1]==f"lb_{period}" else "") + p[0],
               callback_data=p[1]) for p in periods]
    return InlineKeyboardMarkup([row,
        [InlineKeyboardButton("🔙 Back", callback_data="menu_back")]])

WELCOME_TEXT = (
    "🚂 *Welcome to JYOTIJAISVIKASH Railway Quiz Bot!*\n\n"
    "Crafted with love by *Jaisvikash*\n\n"
    "📝 Topic-wise question banks\n"
    "🎯 Personal mock tests\n"
    "👥 Group quiz — ONE poll per question\n"
    "🏆 Multi-period leaderboard (Daily/Weekly/Monthly)\n"
    "🎖 Achievement badges & 🔥 daily streaks\n"
    "📊 /mystats — full performance dashboard\n"
    "🧠 /weakareas — spot your weak topics\n"
    "🤖 /aigenerate — AI creates MCQs for any topic\n"
    "⚔️ /battle — 1v1 quiz challenge (DM only)\n"
    "🔍 /searchq — search topic banks by keyword\n\n"
    "🔥 *Let's go!* 🔥"
)

# ══════════════════════════════════════════════════════════════════════════════
#  CHANGE 2: KEY ENTRY COMMANDS
# ══════════════════════════════════════════════════════════════════════════════
async def cmd_enterkey(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid  = update.effective_user.id
    name = update.effective_user.first_name or "User"
    args = ctx.args
    if not args:
        await update.message.reply_text(
            "🔑 *Enter Your Access Key*\n\nUsage: `/enterkey YOUR_KEY`\n\n"
            f"Don't have a key? Contact:\n👤 @{OWNER_USERNAME}\n📞 {OWNER_PHONE}",
            parse_mode=ParseMode.MARKDOWN)
        return
    key = args[0].strip().upper()
    key_info = db_key_exists(key)
    if not key_info:
        await update.message.reply_text(
            f"❌ *Invalid key!*\n\n`{key}` is not a valid access key.\n\n"
            f"Contact to get a valid key:\n👤 @{OWNER_USERNAME}\n📞 {OWNER_PHONE}",
            parse_mode=ParseMode.MARKDOWN)
        return
    # Grant access
    db_grant_access(uid, name, key, key_info["duration_days"])
    days = key_info["duration_days"]
    duration_str = "Lifetime" if days == 0 else f"{days} days"
    await update.message.reply_text(
        f"✅ *Access Granted!*\n\n"
        f"👤 Welcome, *{name}*!\n"
        f"🔑 Key: `{key}`\n"
        f"⏳ Duration: *{duration_str}*\n\n"
        f"You can now use all bot features.\nType /start to begin! 🚀",
        parse_mode=ParseMode.MARKDOWN)

async def cmd_myaccess(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid  = update.effective_user.id
    info = db_get_access_info(uid)
    if uid in ADMIN_IDS:
        await update.message.reply_text(
            "👑 *Admin Access*\n\nYou have permanent admin access to this bot.",
            parse_mode=ParseMode.MARKDOWN)
        return
    if not info:
        await update.message.reply_text(_no_access_message(), parse_mode=ParseMode.MARKDOWN)
        return
    expires = info["expires_at"]
    if expires == "9999-12-31 23:59:59":
        exp_str = "♾️ Lifetime"
        active  = True
    else:
        try:
            exp_dt  = datetime.datetime.strptime(expires[:19], "%Y-%m-%d %H:%M:%S")
            active  = datetime.datetime.now() < exp_dt
            exp_str = exp_dt.strftime("%d %b %Y")
        except:
            active = False; exp_str = expires
    status = "✅ Active" if active else "❌ Expired"
    await update.message.reply_text(
        f"🔑 *Your Access Info*\n\n"
        f"Key: `{info['key']}`\n"
        f"Status: {status}\n"
        f"Expires: {exp_str}\n"
        f"Granted: {info['granted_at'][:10]}\n\n"
        f"{'Use /start to continue!' if active else f'Contact @{OWNER_USERNAME} to renew.'}",
        parse_mode=ParseMode.MARKDOWN)

# ══════════════════════════════════════════════════════════════════════════════
#  ADMIN KEY MANAGEMENT COMMANDS
# ══════════════════════════════════════════════════════════════════════════════
async def cmd_genkey(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid not in ADMIN_IDS:
        await update.message.reply_text("❌ Admin only."); return
    args = ctx.args
    # /genkey [key] [days] [note]
    # days=0 means lifetime
    if not args:
        # Auto-generate a key
        new_key = secrets.token_urlsafe(8).upper()[:10]
        db_add_key(new_key, uid, 30, "auto-generated")
        await update.message.reply_text(
            f"🔑 *Key Generated!*\n\n`{new_key}`\n\n"
            f"Duration: *30 days*\n\n"
            f"Share with user. They use:\n`/enterkey {new_key}`",
            parse_mode=ParseMode.MARKDOWN)
        return
    key = args[0].upper()
    try:    days = int(args[1]) if len(args) > 1 else 30
    except: days = 30
    note = " ".join(args[2:]) if len(args) > 2 else ""
    db_add_key(key, uid, days, note)
    dur = "Lifetime" if days == 0 else f"{days} days"
    await update.message.reply_text(
        f"✅ *Key Created!*\n\n"
        f"🔑 Key: `{key}`\n"
        f"⏳ Duration: *{dur}*\n"
        f"📝 Note: {note or 'none'}\n\n"
        f"User enters: `/enterkey {key}`",
        parse_mode=ParseMode.MARKDOWN)

async def cmd_listkeys(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid not in ADMIN_IDS:
        await update.message.reply_text("❌ Admin only."); return
    keys = db_list_keys()
    if not keys:
        await update.message.reply_text("No keys created yet. Use /genkey"); return
    lines = [f"🔑 *All Keys ({len(keys)}):*\n"]
    for k in keys[:20]:
        dur = "Lifetime" if k["days"] == 0 else f"{k['days']}d"
        lines.append(f"`{k['key']}` — {dur} | {k['note'] or '-'}")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN)

async def cmd_listusers(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid not in ADMIN_IDS:
        await update.message.reply_text("❌ Admin only."); return
    users = db_list_users()
    if not users:
        await update.message.reply_text("No users have accessed the bot yet."); return
    lines = [f"👥 *Users with Access ({len(users)}):*\n"]
    today = datetime.datetime.now()
    for u in users[:25]:
        exp = u["expires"]
        if exp == "9999-12-31 23:59:59":
            status = "♾️"
        else:
            try:
                exp_dt = datetime.datetime.strptime(exp[:19], "%Y-%m-%d %H:%M:%S")
                status = "✅" if today < exp_dt else "❌"
                exp = exp_dt.strftime("%d/%m/%y")
            except:
                status = "?"
        lines.append(f"{status} *{u['name']}* (ID:{u['uid']}) | Key:`{u['key']}` | Exp:{exp}")
    await update.message.reply_text("\n".join(lines)[:3800], parse_mode=ParseMode.MARKDOWN)

async def cmd_deletekey(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid not in ADMIN_IDS:
        await update.message.reply_text("❌ Admin only."); return
    if not ctx.args:
        await update.message.reply_text("Usage: /deletekey KEY"); return
    key = ctx.args[0].upper()
    # Also revoke all users who used this key
    con = sqlite3.connect(ACCESS_DB_FILE)
    affected = con.execute("SELECT uid FROM user_access WHERE key_used=?", (key,)).fetchall()
    con.execute("DELETE FROM user_access WHERE key_used=?", (key,))
    con.commit(); con.close()
    db_delete_key(key)
    revoked_count = len(affected)
    await update.message.reply_text(
        f"🗑 Key `{key}` deleted.\n👥 {revoked_count} user(s) access revoked.",
        parse_mode=ParseMode.MARKDOWN)

async def cmd_revokeuser(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid not in ADMIN_IDS:
        await update.message.reply_text("❌ Admin only."); return
    if not ctx.args:
        await update.message.reply_text("Usage: /revokeuser USER_ID"); return
    try:    target_uid = int(ctx.args[0])
    except: await update.message.reply_text("Invalid user ID."); return
    db_revoke_user(target_uid)
    await update.message.reply_text(f"✅ Access revoked for user ID `{target_uid}`.",
                                     parse_mode=ParseMode.MARKDOWN)

# ══════════════════════════════════════════════════════════════════════════════
#  /start
# ══════════════════════════════════════════════════════════════════════════════
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid    = update.effective_user.id
    name   = update.effective_user.first_name or "there"
    # Access check
    if not db_check_access(uid):
        await update.message.reply_text(
            f"👋 Hello, *{name}*!\n\n" + _no_access_message(),
            parse_mode=ParseMode.MARKDOWN)
        return
    topics = list_user_topics(uid)
    total  = sum(t["count"] for t in topics) + len(load_user_questions(uid))
    ocr_s  = "✅ OCR ready" if OCR_AVAILABLE else "⚠️ OCR not installed"
    tline  = f"📚 Topics: *{len(topics)}*  |  " if topics else ""
    await update.message.reply_text(WELCOME_TEXT, parse_mode=ParseMode.MARKDOWN)
    await update.message.reply_text(
        f"👋 Hello, *{name}*!\n{tline}📋 Questions: *{total}*\n_{ocr_s}_\n\n👇 *Choose:*",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=main_menu_keyboard(uid, total))

async def cmd_start_deeplink(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id; args = ctx.args; chat_id = update.effective_chat.id
    # Access check first (allow key-based deeplinks to pass)
    if args and args[0].startswith("battle_accept_"):
        if not db_check_access(uid):
            await update.message.reply_text(_no_access_message(), parse_mode=ParseMode.MARKDOWN)
            return
        battle_id = args[0][len("battle_accept_"):]
        await _accept_battle(update, ctx, battle_id); return
    if not db_check_access(uid):
        await update.message.reply_text(
            f"👋 Hello, *{update.effective_user.first_name or 'there'}*!\n\n" + _no_access_message(),
            parse_mode=ParseMode.MARKDOWN)
        return
    if args and args[0].startswith("gquiz_"):
        token  = args[0][len("gquiz_"):]
        invite = quiz_lobby.get(f"invite_{token}")
        if not invite:
            await update.message.reply_text("⚠️ Group quiz link has expired."); return
        await _launch_group_lobby(update, ctx, chat_id, token, invite); return
    if args and args[0].startswith("quiz_"):
        parts = args[0].split("_", 2)
        try:    owner_uid = int(parts[1])
        except: await cmd_start(update, ctx); return
        slug     = parts[2] if len(parts) > 2 else None
        owner_qs = load_topic_questions(owner_uid, slug) if slug else load_user_questions(owner_uid)
        if not owner_qs:
            await update.message.reply_text("⚠️ Quiz link is empty."); return
        meta   = load_topic_meta(owner_uid, slug) if slug else {}
        tname  = meta.get("title", slug.replace("-"," ").title() if slug else "Shared Quiz")
        q_time = meta.get("q_time_secs", 0)
        ctx.user_data["pending_quiz"] = {
            "uid": uid, "qs": owner_qs, "chat_id": chat_id,
            "name": update.effective_user.first_name or "User",
            "title": tname, "description": "", "q_time_secs": q_time, "slug": slug or "",
        }
        await update.message.reply_text(
            f"🎯 *{tname}* — {len(owner_qs)} questions\n\n⚙️ Choose marking scheme:",
            parse_mode=ParseMode.MARKDOWN, reply_markup=marks_keyboard())
    else:
        await cmd_start(update, ctx)

# ══════════════════════════════════════════════════════════════════════════════
#  /mystats
# ══════════════════════════════════════════════════════════════════════════════
async def cmd_mystats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not await _check_and_prompt(update, ctx): return
    name = update.effective_user.first_name or "User"
    s    = get_user_stat(uid)
    total_q  = s.get("total_questions", 0)
    total_c  = s.get("total_correct", 0)
    total_w  = s.get("total_wrong", 0)
    acc      = round(total_c / total_q * 100, 1) if total_q else 0
    quizzes  = s.get("total_quizzes", 0)
    best_pct = s.get("best_score_pct", 0)
    streak   = s.get("streak_days", 0)
    peak     = s.get("streak_peak", 0)
    badges   = s.get("badges", [])
    bw       = s.get("battle_wins", 0)
    bl       = s.get("battle_losses", 0)
    board    = _filter_board("alltime")
    rank     = next((i+1 for i, e in enumerate(board) if e["uid"] == uid), None)
    rank_str = f"🏆 Rank: *#{rank}*" if rank else "🏆 Not on leaderboard yet"
    lines = [
        f"📊 *Performance Dashboard — {name}*\n{'═'*20}",
        f"🎯 Quizzes completed: *{quizzes}*",
        f"✅ Total correct: *{total_c}* / {total_q}",
        f"📈 Overall accuracy: *{acc}%*",
        f"🌟 Best score: *{best_pct:.1f}%*",
        rank_str,
        f"\n🔥 Current streak: *{streak} days* (peak: {peak})",
        f"⚔️ Battles: *{bw} wins / {bl} losses*",
        f"\n🎖 *Badges ({len(badges)}):*",
    ]
    if badges: lines.append("  " + "  ".join(badges))
    else: lines.append("  _None yet — complete quizzes to earn badges!_")
    weak = get_weak_areas(uid)[:3]
    if weak:
        lines.append("\n🧠 *Top Weak Areas:*")
        for w in weak:
            lines.append(f"  ❌ {w['slug']}: {w['accuracy']:.0f}% ({w['correct']}/{w['total']})")
    else:
        lines.append("\n🧠 _No weak area data yet_")
    text = "\n".join(lines)
    kb   = InlineKeyboardMarkup([
        [InlineKeyboardButton("🏆 Leaderboard", callback_data="lb_alltime"),
         InlineKeyboardButton("🧠 Weak Areas",  callback_data="menu_weakareas")],
        [InlineKeyboardButton("🔙 Back",        callback_data="menu_back")],
    ])
    if update.callback_query:
        try: await update.callback_query.answer()
        except: pass
        await update.callback_query.edit_message_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=kb)
    else:
        await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=kb)

# ══════════════════════════════════════════════════════════════════════════════
#  /weakareas
# ══════════════════════════════════════════════════════════════════════════════
async def cmd_weakareas(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not await _check_and_prompt(update, ctx): return
    name   = update.effective_user.first_name or "User"
    weak   = get_weak_areas(uid)
    topics = {t["slug"]: t["title"] for t in list_user_topics(uid)}
    if not weak:
        text = ("🧠 *Weak Area Analyzer*\n\n_Not enough data yet!_\n\n"
                "Complete at least 3 questions per topic.\nUse /myquiz to start.")
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="menu_back")]])
    else:
        lines = [f"🧠 *Weak Areas — {name}*\n{'═'*20}\n"]
        rows  = []
        for i, w in enumerate(weak, 1):
            title = topics.get(w["slug"], w["slug"].replace("-"," ").title())
            bar_fill = int(w["accuracy"] / 10)
            bar = "🟥"*bar_fill + "⬜"*(10-bar_fill)
            icon = "🔴" if w["accuracy"] < 40 else "🟡" if w["accuracy"] < 65 else "🟢"
            lines.append(f"{icon} *{i}. {title}*\n   {bar} {w['accuracy']:.0f}%\n"
                         f"   ✅ {w['correct']} / ❌ {w['wrong']} ({w['total']} attempted)\n")
            if w["slug"] != "__legacy":
                rows.append([InlineKeyboardButton(
                    f"▶ Practice: {title[:25]}", callback_data=f"bank_start_{w['slug']}")])
        lines.append("💡 _Tap a topic below to practice!_")
        rows.append([InlineKeyboardButton("🔙 Back", callback_data="menu_back")])
        text = "\n".join(lines); kb = InlineKeyboardMarkup(rows)
    if update.callback_query:
        try: await update.callback_query.answer()
        except: pass
        await update.callback_query.edit_message_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=kb)
    else:
        await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=kb)

# ══════════════════════════════════════════════════════════════════════════════
#  CHANGE 1: /aigenerate — Anthropic Claude API (fixes HTTP 429)
# ══════════════════════════════════════════════════════════════════════════════
async def cmd_aigenerate(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not await _check_and_prompt(update, ctx): return
    args = ctx.args
    if not args:
        await (update.message or update.callback_query.message).reply_text(
            "🤖 *AI Quiz Generator*\n\n"
            "Usage: `/aigenerate <topic> [count]`\n\n"
            "Examples:\n"
            "`/aigenerate Indian Railways history 10`\n"
            "`/aigenerate Railway signals 15`\n"
            "`/aigenerate GK current affairs 5`\n\n"
            "_Default count: 10. Max: 25._",
            parse_mode=ParseMode.MARKDOWN)
        return
    count = 10
    topic_parts = list(args)
    if topic_parts and topic_parts[-1].isdigit():
        count = min(int(topic_parts.pop()), 25)
    topic = " ".join(topic_parts).strip()
    if not topic:
        await update.message.reply_text("⚠️ Please provide a topic name."); return

    msg = update.message if update.message else update.callback_query.message
    status = await msg.reply_text(
        f"🤖 *Generating {count} MCQs on:* _{topic}_\n\n⏳ Please wait…",
        parse_mode=ParseMode.MARKDOWN)

    # CHANGE 1: Use Anthropic Claude API
    api_key = ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        await status.edit_text(
            "⚠️ *AI not configured.*\n\n"
            "Admin needs to set `ANTHROPIC_API_KEY` environment variable.\n"
            "Use /addcontent to add questions manually.",
            parse_mode=ParseMode.MARKDOWN)
        return

    try:
        prompt = (
            f"Generate exactly {count} multiple-choice questions about: {topic}\n\n"
            "Format each question EXACTLY like this:\n"
            "1. [Question text]\n"
            "A) [Option A]\n"
            "B) [Option B]\n"
            "C) [Option C]\n"
            "D) [Option D]\n"
            "Answer: [A/B/C/D]\n\n"
            "Rules:\n"
            "- Each question must have exactly 4 options\n"
            "- Make questions relevant to Indian competitive exams\n"
            "- No explanations, just the questions in exact format above\n"
            f"- Number questions 1 to {count}"
        )

        payload = json.dumps({
            "model": "claude-haiku-4-5-20251001",
            "max_tokens": 4000,
            "messages": [
                {
                    "role": "user",
                    "content": (
                        "You are an expert MCQ generator for Indian competitive exams. "
                        "Generate only well-formatted MCQs with exactly 4 options each.\n\n"
                        + prompt
                    )
                }
            ]
        }).encode()

        request = urllib.request.Request(
            "https://api.anthropic.com/v1/messages",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            }
        )
        with urllib.request.urlopen(request, timeout=60) as resp:
            data = json.loads(resp.read())

        # Anthropic response format: data["content"][0]["text"]
        ai_text = ""
        for block in data.get("content", []):
            if block.get("type") == "text":
                ai_text += block["text"]

        new_qs = parse_mcq_text(ai_text)

        if not new_qs:
            await status.edit_text(
                "⚠️ AI generated text but couldn't parse questions.\n"
                "Try a more specific topic or fewer questions.")
            return

        slug  = _unique_slug(uid, slugify(topic))
        title = f"AI: {topic[:40]}"
        save_topic(uid, slug, title, f"AI-generated {len(new_qs)} questions", new_qs, 0)

        await status.edit_text(
            f"✅ *AI Generated {len(new_qs)} questions!*\n\n"
            f"📂 Saved to: *{title}*\n\n"
            "Sample:\n" + "\n".join(f"• {q['question'][:60]}..." for q in new_qs[:3])
            + f"\n\nUse /mybank to start this quiz!",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(f"▶ Start Quiz ({len(new_qs)} Qs)",
                                     callback_data=f"bank_start_{slug}"),
            ]]))

    except urllib.error.HTTPError as e:
        err_body = ""
        try: err_body = e.read().decode()[:200]
        except: pass
        await status.edit_text(
            f"⚠️ *AI generation failed:* HTTP {e.code}\n`{err_body}`\n\n"
            "Use /addcontent to add questions manually.",
            parse_mode=ParseMode.MARKDOWN)
    except Exception as e:
        await status.edit_text(
            f"⚠️ *AI generation failed:* `{str(e)[:200]}`\n\n"
            "Use /addcontent to add questions manually.",
            parse_mode=ParseMode.MARKDOWN)

# ══════════════════════════════════════════════════════════════════════════════
#  BATTLE MODE — DM only
# ══════════════════════════════════════════════════════════════════════════════
async def cmd_battle(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid     = update.effective_user.id
    if not await _check_and_prompt(update, ctx): return
    name    = update.effective_user.first_name or "User"
    chat_id = update.effective_chat.id

    if update.effective_chat.type != "private":
        bot_info = await ctx.bot.get_me()
        await update.message.reply_text(
            f"⚔️ *Battle Mode works in DM only!*\n\n"
            f"[Click here to start a battle in DM](https://t.me/{bot_info.username}?start=battle_start)",
            parse_mode=ParseMode.MARKDOWN)
        return

    for bid, b in list(active_battles.items()):
        if uid in (b["p1_uid"], b.get("p2_uid")):
            await update.message.reply_text("⚔️ You already have an active battle!"); return

    topics = list_user_topics(uid); legacy = load_user_questions(uid)
    all_qs = []
    for t in topics: all_qs.extend(load_topic_questions(uid, t["slug"]))
    all_qs.extend(legacy)
    if len(all_qs) < 5:
        await update.message.reply_text(
            "⚔️ You need at least 5 questions in your bank.\nUse /addcontent to add questions.")
        return

    import random
    battle_qs = random.sample(all_qs, min(10, len(all_qs)))
    battle_id = secrets.token_urlsafe(8)
    bot_info  = await ctx.bot.get_me()
    accept_link = f"https://t.me/{bot_info.username}?start=battle_accept_{battle_id}"

    pending_battles[battle_id] = {
        "p1_uid": uid, "p1_name": name,
        "p2_uid": None, "p2_name": None,
        "questions": battle_qs, "chat_id": uid,
        "p1_score": 0, "p2_score": 0,
        "p1_correct": 0, "p2_correct": 0,
        "p1_answers": {}, "p2_answers": {},
        "current_q": 0, "created": time.time(),
    }

    await update.message.reply_text(
        f"⚔️ *Quiz Battle Challenge!*\n\n"
        f"👤 *{name}* challenges you to a {len(battle_qs)}-question quiz!\n\n"
        f"📌 Both players get SAME questions in DM\n"
        f"🏆 Most correct answers wins\n\n"
        f"Share this link to invite:\n`{accept_link}`\n\n"
        f"_Link expires in 10 minutes._",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("🔗 Share Battle Invite", url=accept_link),
            InlineKeyboardButton("❌ Cancel", callback_data=f"battle_cancel_{battle_id}"),
        ]]))

    async def _expire():
        await asyncio.sleep(600)
        if battle_id in pending_battles:
            pending_battles.pop(battle_id, None)
    asyncio.create_task(_expire())

async def _accept_battle(update: Update, ctx: ContextTypes.DEFAULT_TYPE, battle_id: str):
    uid    = update.effective_user.id
    name   = update.effective_user.first_name or "User"
    battle = pending_battles.get(battle_id)
    if not battle:
        await update.message.reply_text("⚠️ Battle invite expired or invalid."); return
    if uid == battle["p1_uid"]:
        await update.message.reply_text("⚠️ You can't accept your own challenge!"); return
    if update.effective_chat.type != "private":
        bot_info = await ctx.bot.get_me()
        await update.message.reply_text(
            f"⚔️ [Accept battle in DM](https://t.me/{bot_info.username}?start=battle_accept_{battle_id})",
            parse_mode=ParseMode.MARKDOWN)
        return

    battle["p2_uid"] = uid; battle["p2_name"] = name
    active_battles[battle_id] = battle
    pending_battles.pop(battle_id, None)
    p1_uid = battle["p1_uid"]

    await update.message.reply_text(
        f"⚔️ *Battle Accepted!*\n\n"
        f"👤 *{battle['p1_name']}* vs *{name}*\n"
        f"📋 {len(battle['questions'])} questions — starting in DM!\n_Starting in 3s…_",
        parse_mode=ParseMode.MARKDOWN)
    try:
        await _safe_send(ctx.bot.send_message, chat_id=p1_uid,
            text=f"⚔️ *{name} accepted your battle!*\n📋 {len(battle['questions'])} Qs — starting now!",
            parse_mode=ParseMode.MARKDOWN)
    except: pass

    await asyncio.sleep(3)
    await _send_battle_question(battle_id, ctx.bot)

async def _send_battle_question(battle_id: str, bot):
    b = active_battles.get(battle_id)
    if not b: return
    q_idx = b["current_q"]; total = len(b["questions"])
    if q_idx >= total:
        await _finish_battle(battle_id, bot); return
    q_obj = b["questions"][q_idx]; b["q_start_time"] = time.time()
    for uid in (b["p1_uid"], b["p2_uid"]):
        if uid is None: continue
        try:
            sent = await _safe_send(bot.send_poll,
                chat_id=uid,
                question=f"⚔️ Battle Q{q_idx+1}/{total}: {q_obj['question'][:290]}",
                options=q_obj["options"], type="quiz",
                correct_option_id=q_obj["answer"], is_anonymous=False, open_period=30)
            personal_poll_map[str(sent.poll.id)] = f"battle_{battle_id}_{uid}"
        except Exception as e:
            print(f"Battle poll error uid={uid}: {e}")
    async def _auto():
        await asyncio.sleep(32)
        b2 = active_battles.get(battle_id)
        if b2 and b2.get("current_q") == q_idx:
            b2["current_q"] += 1
            await _send_battle_question(battle_id, bot)
    asyncio.create_task(_auto())

async def _finish_battle(battle_id: str, bot):
    b = active_battles.pop(battle_id, None)
    if not b: return
    p1 = b["p1_uid"]; p2 = b["p2_uid"]
    p1n = b["p1_name"]; p2n = b["p2_name"] or "Opponent"
    s1 = b["p1_correct"]; s2 = b["p2_correct"]; total = len(b["questions"])
    if s1 > s2:   winner, loser, wn = p1, p2, p1n
    elif s2 > s1: winner, loser, wn = p2, p1, p2n
    else:         winner, loser, wn = None, None, None
    result_text = (f"⚔️ *Battle Result!*\n\n"
                   f"👤 *{p1n}*: {s1}/{total}\n👤 *{p2n}*: {s2}/{total}\n\n")
    if winner:
        result_text += f"🏆 *Winner: {wn}!* 🎉"
        stats = load_user_stats()
        ws = stats.get(str(winner), {}); ws["battle_wins"] = ws.get("battle_wins", 0) + 1
        bs = set(ws.get("badges", [])); bs.add("Battle Victor ⚔️"); ws["badges"] = list(bs)
        stats[str(winner)] = ws
        if loser:
            ls = stats.get(str(loser), {}); ls["battle_losses"] = ls.get("battle_losses", 0) + 1
            stats[str(loser)] = ls
        save_user_stats(stats)
    else:
        result_text += "🤝 *It's a draw!*"
    for uid in (p1, p2):
        if uid:
            try: await _safe_send(bot.send_message, chat_id=uid, text=result_text, parse_mode=ParseMode.MARKDOWN)
            except: pass

async def battle_cancel_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    uid = update.effective_user.id
    battle_id = q.data[len("battle_cancel_"):]
    b = pending_battles.get(battle_id)
    if b and b["p1_uid"] == uid:
        pending_battles.pop(battle_id, None)
        await q.edit_message_text("❌ Battle cancelled.")
    else:
        await q.answer("Not your battle.", show_alert=True)

# ══════════════════════════════════════════════════════════════════════════════
#  /searchq
# ══════════════════════════════════════════════════════════════════════════════
async def cmd_search_q(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not await _check_and_prompt(update, ctx): return
    keyword = " ".join(ctx.args).strip() if ctx.args else ""
    if not keyword:
        await update.message.reply_text(
            "🔍 *Search Your Question Bank*\n\n"
            "Usage: `/searchq <keyword>`\n\n"
            "Finds TOPIC BANKS whose name or questions match.\n"
            "Start any matched topic directly from results.\n\n"
            "Examples:\n`/searchq gk`\n`/searchq railway`\n`/searchq pdf`",
            parse_mode=ParseMode.MARKDOWN)
        return

    results = search_user_topics_by_keyword(uid, keyword)
    if not results:
        await update.message.reply_text(
            f"🔍 No topic banks found for: *{keyword}*\n\nTry a different keyword.",
            parse_mode=ParseMode.MARKDOWN)
        return

    lines = [f"🔍 *Search: \"{keyword}\"* — {len(results)} topic(s) found\n"]
    rows  = []
    for t in results:
        qt   = f" ⏱️{t['q_time_secs']}s" if t.get("q_time_secs") else ""
        reason = t.get("match_reason", "")
        lines.append(f"📂 *{t['title']}*{qt} — {t['count']} Qs\n   _{reason}_\n")
        rows.append([
            InlineKeyboardButton(f"🎯 {t['title'][:22]} ({t['count']})",
                                 callback_data=f"bank_start_{t['slug']}"),
            InlineKeyboardButton("👥 Group", callback_data=f"sq_grp_{t['slug']}"),
        ])
    rows.append([InlineKeyboardButton("🔙 Back", callback_data="menu_back")])
    text = "\n".join(lines)
    if len(text) > 4000: text = text[:3950] + "\n_[truncated]_"
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN,
                                     reply_markup=InlineKeyboardMarkup(rows))

# ══════════════════════════════════════════════════════════════════════════════
#  /mybank
# ══════════════════════════════════════════════════════════════════════════════
async def cmd_my_bank(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not await _check_and_prompt(update, ctx): return
    topics = list_user_topics(uid)
    legacy = load_user_questions(uid)
    if not topics and not legacy:
        await update.message.reply_text("📭 *Bank empty!*\n\nUse /addcontent to add questions.",
                                         parse_mode=ParseMode.MARKDOWN); return
    lines = ["📚 *Your Question Bank*\n"]; rows = []
    for t in topics:
        qt = f" ⏱️{t['q_time_secs']}s" if t.get("q_time_secs") else ""
        lines.append(f"📂 *{t['title']}*{qt} — {t['count']} Qs")
        rows.append([
            InlineKeyboardButton(f"📂 {t['title']} ({t['count']})",
                                 callback_data=f"bank_topic_{t['slug']}"),
            InlineKeyboardButton("▶ Start", callback_data=f"bank_start_{t['slug']}"),
        ])
    if legacy:
        lines.append(f"\n📋 *Unsorted* — {len(legacy)} Qs")
        rows.append([
            InlineKeyboardButton(f"📋 Unsorted ({len(legacy)})", callback_data="bank_topic___legacy"),
            InlineKeyboardButton("▶ Start", callback_data="bank_start___legacy"),
        ])
    total_q = sum(t["count"] for t in topics) + len(legacy)
    lines.append(f"\n*Total: {total_q} questions*")
    rows.append([InlineKeyboardButton("🔍 Search", callback_data="menu_search"),
                 InlineKeyboardButton("🔙 Menu",   callback_data="menu_back")])
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN,
                                     reply_markup=InlineKeyboardMarkup(rows))

# ══════════════════════════════════════════════════════════════════════════════
#  GROUP LOBBY
# ══════════════════════════════════════════════════════════════════════════════
async def _launch_group_lobby(update, ctx, chat_id, token, invite):
    if chat_id in group_sessions:
        await update.message.reply_text("⚠️ A quiz is already running! /endquiz first."); return
    title = invite["title"]; qs = invite["qs"]
    cm = invite["cm"]; nm = invite["nm"]; qsecs = invite.get("q_time_secs", 0)
    qt_line = f"\n⏱️ *{qsecs}s per question*" if qsecs else ""
    lobby_key = f"lobby_{chat_id}"
    quiz_lobby[lobby_key] = {"token": token, "invite": invite,
                              "ready_uids": [], "ready_names": []}
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✋ I am Ready!", callback_data=f"lobby_ready_{token}")],
        [InlineKeyboardButton("▶ Start Now",   callback_data=f"lobby_start_{token}")],
        [InlineKeyboardButton("❌ Cancel",     callback_data=f"lobby_cancel_{token}")],
    ])
    await update.message.reply_text(
        f"🎯 *Group Quiz Lobby!*\n\n📋 *{title}* — {len(qs)} questions\n"
        f"⚙️ Marking: +{cm} / -{nm}{qt_line}\n👤 By: *{invite['name']}*\n\n"
        f"_Tap *I am Ready!* then owner taps *Start Now*._",
        parse_mode=ParseMode.MARKDOWN, reply_markup=kb)

async def lobby_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    uid = update.effective_user.id; name = update.effective_user.first_name or "User"
    chat_id = update.effective_chat.id; data = q.data
    parts = data.split("_", 2); action = parts[1]; token = parts[2]
    lobby_key = f"lobby_{chat_id}"; lobby = quiz_lobby.get(lobby_key)
    if not lobby or lobby["token"] != token:
        await q.answer("⚠️ Lobby expired.", show_alert=True); return
    invite = lobby["invite"]; qsecs = invite.get("q_time_secs", 0)
    qt_line = f"\n⏱️ *{qsecs}s per question*" if qsecs else ""

    if action == "ready":
        if uid not in lobby["ready_uids"]:
            lobby["ready_uids"].append(uid); lobby["ready_names"].append(name)
        cnt = len(lobby["ready_uids"]); names_str = ", ".join(lobby["ready_names"]) or "—"
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(f"✋ I am Ready! ({cnt})", callback_data=f"lobby_ready_{token}")],
            [InlineKeyboardButton("▶ Start Now",              callback_data=f"lobby_start_{token}")],
            [InlineKeyboardButton("❌ Cancel",                callback_data=f"lobby_cancel_{token}")],
        ])
        try:
            await q.edit_message_text(
                f"🎯 *Group Quiz Lobby!*\n\n📋 *{invite['title']}* — {len(invite['qs'])} questions\n"
                f"⚙️ +{invite['cm']} / -{invite['nm']}{qt_line}\n👤 By: *{invite['name']}*\n\n"
                f"✋ *Ready ({cnt}):* {names_str}\n\n_Owner tap *Start Now*!_",
                parse_mode=ParseMode.MARKDOWN, reply_markup=kb)
        except: pass

    elif action == "start":
        if not lobby["ready_uids"]:
            await q.answer("⚠️ Nobody ready yet!", show_alert=True); return
        if uid != invite["uid"] and uid not in ADMIN_IDS:
            await q.answer("⚠️ Only the quiz owner can start.", show_alert=True); return
        quiz_lobby.pop(lobby_key, None); quiz_lobby.pop(f"invite_{token}", None)
        _init_group_session(chat_id, invite["qs"], invite["title"],
                            invite["cm"], invite["nm"], invite.get("q_time_secs", 0))
        session = group_sessions[chat_id]
        # CHANGE 3: Add ALL who clicked ready
        for r_uid, r_name in zip(lobby["ready_uids"], lobby["ready_names"]):
            session["participants"][r_uid] = _new_participant(r_name)
        await q.edit_message_text(
            f"🏁 *Quiz Starting NOW!*\n📋 *{invite['title']}* — {len(invite['qs'])} questions\n"
            f"👥 {len(lobby['ready_uids'])} players\n\n"
            f"📌 ONE poll per question\n🏆 Final rankings + PDF at the end\n\n"
            f"_Note: Anyone in the group can answer polls — results tracked for everyone!_",
            parse_mode=ParseMode.MARKDOWN)
        await _send_group_question(chat_id, ctx.bot)

    elif action == "cancel":
        if uid != invite["uid"] and uid not in ADMIN_IDS:
            await q.answer("⚠️ Only owner can cancel.", show_alert=True); return
        quiz_lobby.pop(lobby_key, None); quiz_lobby.pop(f"invite_{token}", None)
        await q.edit_message_text("❌ *Quiz cancelled.*", parse_mode=ParseMode.MARKDOWN)

# ══════════════════════════════════════════════════════════════════════════════
#  GROUP SESSION HELPERS
# ══════════════════════════════════════════════════════════════════════════════
def _new_participant(name: str) -> dict:
    return {"name": name, "correct": 0, "wrong": 0, "missed": 0,
            "score": 0.0, "start_time": time.time(), "end_time": None,
            "answers": [], "answered_qs": set()}

def _init_group_session(chat_id, qs, title, cm=1.0, nm=0.25, q_time_secs=0):
    group_sessions[chat_id] = {
        "title": title, "questions": qs, "current_q": 0, "current_poll": None,
        "start_time": time.time(), "participants": {}, "correct_marks": cm,
        "neg_marks": nm, "q_time_secs": q_time_secs, "answered_current": set(),
    }

# ══════════════════════════════════════════════════════════════════════════════
#  MARKING SCHEME CALLBACK
# ══════════════════════════════════════════════════════════════════════════════
async def marks_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer(); data = q.data
    if data == "marks_custom":
        await q.edit_message_text(
            "✏️ *Custom Marks*\n\nSend: `correct_marks neg_marks`\nExample: `2 0.5`",
            parse_mode=ParseMode.MARKDOWN)
        ctx.user_data["awaiting_custom_marks"] = True; return
    parts = data.replace("marks_", "").split("_")
    try:    cm, nm = float(parts[0]), float(parts[1])
    except: cm, nm = 1.0, 0.25
    pq = ctx.user_data.get("pending_quiz", {})
    if not pq: await q.edit_message_text("⚠️ Session expired. Start again."); return
    pq["cm"] = cm; pq["nm"] = nm; ctx.user_data["pending_quiz"] = pq
    qsecs = pq.get("q_time_secs", 0)
    qline = f"\n⏱️ *{qsecs}s per question*" if qsecs else ""
    await q.edit_message_text(
        f"✅ *Marking set!* +{cm} / -{nm}{qline}\n\n"
        f"📋 *{pq.get('title','Quiz')}* — {len(pq['qs'])} questions\n\n*How to start?*",
        parse_mode=ParseMode.MARKDOWN, reply_markup=launch_keyboard())

# ══════════════════════════════════════════════════════════════════════════════
#  LAUNCH CALLBACK
# ══════════════════════════════════════════════════════════════════════════════
async def launch_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    uid = update.effective_user.id; action = q.data
    pq = ctx.user_data.get("pending_quiz", {})
    if not pq: await q.edit_message_text("⚠️ Session expired."); return
    cm = pq.get("cm", 1.0); nm = pq.get("nm", 0.25)
    qs = pq["qs"]; title = pq.get("title", "Quiz")
    desc = pq.get("description", ""); qsecs = pq.get("q_time_secs", 0)

    if action == "launch_personal":
        await q.edit_message_text(
            f"🎯 *Starting personal quiz…*\n📋 *{title}* — {len(qs)} questions",
            parse_mode=ParseMode.MARKDOWN)
        await _start_personal_quiz(pq["uid"], qs, pq["chat_id"], pq["name"], ctx.bot,
                                    correct_marks=cm, neg_marks=nm,
                                    quiz_title=title, quiz_desc=desc, q_time_secs=qsecs,
                                    slug=pq.get("slug",""))
        ctx.user_data.pop("pending_quiz", None)

    elif action == "launch_group":
        token = secrets.token_urlsafe(12)
        quiz_lobby[f"invite_{token}"] = {
            "uid": uid, "name": pq["name"], "qs": qs, "title": title,
            "cm": cm, "nm": nm, "q_time_secs": qsecs,
        }
        bot_info = await ctx.bot.get_me()
        group_link = f"https://t.me/{bot_info.username}?startgroup=gquiz_{token}"
        qline = f"\n⏱️ *{qsecs}s per question*" if qsecs else ""
        await q.edit_message_text(
            f"👥 *Start Group Quiz*\n\n📋 *{title}* — {len(qs)} questions\n"
            f"⚙️ +{cm} / -{nm}{qline}\n\nShare link:\n`{group_link}`",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("👥 Share to Group ↗", url=group_link)],
                [InlineKeyboardButton("❌ Cancel",           callback_data="launch_cancel")],
            ]))

    elif action == "launch_sharelink":
        bot_info = await ctx.bot.get_me(); bu = bot_info.username
        slug = pq.get("slug", "")
        link = (f"https://t.me/{bu}?start=quiz_{uid}_{slug}"
                if slug else f"https://t.me/{bu}?start=quiz_{uid}")
        await q.edit_message_text(
            f"📤 *Share Quiz Link*\n\n`{link}`",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🎯 Personal Quiz", callback_data="launch_personal")],
            ]))

    elif action == "launch_cancel":
        ctx.user_data.pop("pending_quiz", None)
        await q.edit_message_text("❌ Cancelled.")

# ══════════════════════════════════════════════════════════════════════════════
#  MENU CALLBACK
# ══════════════════════════════════════════════════════════════════════════════
async def menu_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    uid = update.effective_user.id; action = q.data

    # Access check for menu actions (skip lb_ which is read-only)
    if not action.startswith("lb_") and action not in ("menu_back", "menu_about"):
        if not db_check_access(uid):
            await q.answer("🔒 Access required! Send /start", show_alert=True)
            return

    if action.startswith("lb_"):
        period = action[3:]
        entries = _filter_board(period)
        period_label = {"daily":"Today","weekly":"This Week",
                        "monthly":"This Month","alltime":"All Time"}.get(period,"All Time")
        if not entries:
            text = f"🏆 *Leaderboard — {period_label}*\n\n_No entries yet._"
        else:
            lines = [f"🏆 *Leaderboard — {period_label}*\n"]
            medals = ["🥇","🥈","🥉"]+["🏅"]*97
            for i, e in enumerate(entries[:10]):
                pct = round(e["correct"]/e["total"]*100) if e["total"] else 0
                lines.append(f"{medals[i]} *{e['name']}*\n   {e['score']} pts | {e['correct']}/{e['total']} ({pct}%) | {e['date']}\n")
            text = "\n".join(lines)
        try: await q.edit_message_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=lb_keyboard(period))
        except: pass
        return

    if action == "menu_mystats":    await cmd_mystats(update, ctx); return
    if action == "menu_weakareas":  await cmd_weakareas(update, ctx); return
    if action == "menu_aigenerate":
        await q.edit_message_text(
            "🤖 *AI Quiz Generator (Claude AI)*\n\n"
            "Send: `/aigenerate <topic> [count]`\n\n"
            "Examples:\n"
            "`/aigenerate Indian Railways 10`\n"
            "`/aigenerate GK current affairs 15`\n"
            "`/aigenerate Railway signals 5`\n\n"
            "_Default: 10 questions. Max: 25._",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="menu_back")]]))
        return
    if action == "menu_battle":
        bot_info = await ctx.bot.get_me()
        await q.edit_message_text(
            "⚔️ *1v1 Quiz Battle*\n\nBattle mode works in DM only.\n\nUse /battle in my private chat to start.",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⚔️ Start Battle in DM",
                                      url=f"https://t.me/{bot_info.username}?start=battle_start")],
                [InlineKeyboardButton("🔙 Back", callback_data="menu_back")],
            ]))
        return
    if action == "menu_search":
        await q.edit_message_text(
            "🔍 *Search Your Topic Banks*\n\n"
            "Send: `/searchq <keyword>`\n\n"
            "Returns matching TOPIC BANKS you can start directly.\n"
            "Examples: `/searchq gk` `/searchq railway` `/searchq pdf`",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🔙 Back", callback_data="menu_back")]]))
        return

    if action == "menu_bank":
        await _show_bank_menu(q, uid)
    elif action.startswith("bank_topic_"):
        await _show_topic_detail(q, uid, action[len("bank_topic_"):])
    elif action.startswith("bank_start_"):
        slug = action[len("bank_start_"):]
        qs   = load_topic_questions(uid, slug) if slug != "__legacy" else load_user_questions(uid)
        if not qs: await q.answer("No questions!", show_alert=True); return
        meta  = load_topic_meta(uid, slug) if slug != "__legacy" else {}
        title = meta.get("title", slug.replace("-"," ").title() if slug != "__legacy" else "Unsorted")
        ctx.user_data["pending_quiz_pre"] = {
            "uid": uid, "all_qs": qs, "chat_id": update.effective_chat.id,
            "name": update.effective_user.first_name or "User",
            "title": title, "description": meta.get("description",""),
            "q_time_secs": meta.get("q_time_secs",0), "slug": slug,
        }
        easy_c = sum(1 for x in qs if x.get("difficulty","medium")=="easy")
        med_c  = sum(1 for x in qs if x.get("difficulty","medium")=="medium")
        hard_c = sum(1 for x in qs if x.get("difficulty","medium")=="hard")
        await q.edit_message_text(
            f"📂 *{title}* — {len(qs)} questions\n\n"
            f"🟢 Easy: {easy_c} | 🟡 Medium: {med_c} | 🔴 Hard: {hard_c}\n\n"
            f"Filter by difficulty:",
            parse_mode=ParseMode.MARKDOWN, reply_markup=diff_keyboard())
    elif action.startswith("diff_"):
        diff = action[5:]
        pre  = ctx.user_data.pop("pending_quiz_pre", None)
        if not pre: await q.edit_message_text("⚠️ Session expired."); return
        filtered = pre["all_qs"] if diff == "all" else [x for x in pre["all_qs"] if x.get("difficulty","medium") == diff]
        if not filtered:
            await q.answer(f"No {diff} questions!", show_alert=True)
            ctx.user_data["pending_quiz_pre"] = pre; return
        ctx.user_data["pending_quiz"] = {
            "uid": pre["uid"], "qs": filtered, "chat_id": pre["chat_id"],
            "name": pre["name"], "title": pre["title"],
            "description": pre["description"], "q_time_secs": pre["q_time_secs"],
            "slug": pre["slug"],
        }
        diff_label = {"easy":"🟢 Easy","medium":"🟡 Medium","hard":"🔴 Hard","all":"🌈 All"}.get(diff,"All")
        await q.edit_message_text(
            f"📂 *{pre['title']}* | {diff_label} — {len(filtered)} questions\n\n⚙️ Choose marking scheme:",
            parse_mode=ParseMode.MARKDOWN, reply_markup=marks_keyboard())
    elif action.startswith("sq_grp_"):
        slug = action[len("sq_grp_"):]
        qs   = load_topic_questions(uid, slug) if slug != "__legacy" else load_user_questions(uid)
        if not qs: await q.answer("No questions!", show_alert=True); return
        meta  = load_topic_meta(uid, slug) if slug != "__legacy" else {}
        title = meta.get("title", "Quiz")
        ctx.user_data["pending_quiz"] = {
            "uid": uid, "qs": qs, "chat_id": update.effective_chat.id,
            "name": update.effective_user.first_name or "User",
            "title": title, "description": meta.get("description",""),
            "q_time_secs": meta.get("q_time_secs",0), "slug": slug,
        }
        await q.edit_message_text(
            f"📂 *{title}* — {len(qs)} questions\n\n⚙️ Choose marking scheme:",
            parse_mode=ParseMode.MARKDOWN, reply_markup=marks_keyboard())
    elif action.startswith("bank_del_"):
        slug = action[len("bank_del_"):]
        t = next((x for x in list_user_topics(uid) if x["slug"]==slug), {"title":slug})
        await q.edit_message_text(f"⚠️ *Delete '{t['title']}'?*",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🗑 Yes", callback_data=f"bank_delok_{slug}"),
                InlineKeyboardButton("❌ No",  callback_data=f"bank_topic_{slug}")]]))
    elif action.startswith("bank_delok_"):
        delete_topic(uid, action[len("bank_delok_"):]); await q.edit_message_text("🗑 Topic deleted.")
        await _show_bank_menu(q, uid, edit=False)
    elif action == "menu_about":
        await q.edit_message_text(
            "🤖 *JYOTIJAISVIKASH Quiz Bot v26*\n\nCreated by: *Jaisvikash*\n\n"
            "🆕 *v26 changes:*\n"
            "• 🤖 AI powered by Anthropic Claude (fixes 429 error)\n"
            "• 🔒 Secret key access system\n"
            "• 👥 All group participants get results (not just 'Ready' ones)\n\n"
            f"Contact: @{OWNER_USERNAME}",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="menu_back")]]))
    elif action == "menu_sharedquiz":
        qs = load_questions()
        if not qs: await q.answer("No shared questions!", show_alert=True); return
        ctx.user_data["pending_quiz"] = {
            "uid": uid, "qs": qs, "chat_id": update.effective_chat.id,
            "name": update.effective_user.first_name or "User",
            "title": "Railway Quiz", "description": "", "q_time_secs": 0, "slug": "",
        }
        await q.edit_message_text(f"🚂 *Shared Quiz* — {len(qs)} questions\n\nChoose marking scheme:",
                                   parse_mode=ParseMode.MARKDOWN, reply_markup=marks_keyboard())
    elif action == "menu_share":
        await _show_share_list(q, uid, ctx)
    elif action == "menu_deleteall":
        topics = list_user_topics(uid)
        total  = sum(t["count"] for t in topics) + len(load_user_questions(uid))
        if not total: await q.answer("Bank already empty!", show_alert=True); return
        await q.edit_message_text(f"⚠️ *Delete ALL {total} questions?*",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🗑 YES", callback_data="deleteall_ok"),
                InlineKeyboardButton("❌ Cancel", callback_data="menu_back")]]))
    elif action == "deleteall_ok":
        for t in list_user_topics(uid): delete_topic(uid, t["slug"])
        save_user_questions(uid, [])
        await q.edit_message_text("🗑 All deleted.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="menu_back")]]))
    elif action == "menu_admin":
        if uid not in ADMIN_IDS: await q.answer("Not authorized!", show_alert=True); return
        qs = load_questions(); board = load_leaderboard()
        users = db_list_users(); keys = db_list_keys()
        await q.edit_message_text(
            f"🔐 *Admin Panel*\n\n"
            f"📋 Shared Qs: {len(qs)}\n"
            f"🏆 Leaderboard: {len(board)}\n"
            f"🔑 Active Keys: {len(keys)}\n"
            f"👥 Users: {len(users)}\n\n"
            f"*Key Commands:*\n"
            f"`/genkey [key] [days]` — create key\n"
            f"`/listkeys` — view all keys\n"
            f"`/listusers` — view all users\n"
            f"`/deletekey KEY` — delete a key\n"
            f"`/revokeuser UID` — revoke user access",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="menu_back")]]))
    elif action in ("menu_back", "clear_no"):
        topics = list_user_topics(uid)
        total  = sum(t["count"] for t in topics) + len(load_user_questions(uid))
        name   = update.effective_user.first_name or "there"
        ocr_s  = "✅ OCR ready" if OCR_AVAILABLE else "⚠️ OCR not installed"
        tline  = f"📚 Topics: *{len(topics)}*  |  " if topics else ""
        await q.edit_message_text(
            f"👋 Hello, *{name}*!\n{tline}📋 Questions: *{total}*\n_{ocr_s}_\n\n👇 *Choose:*",
            parse_mode=ParseMode.MARKDOWN, reply_markup=main_menu_keyboard(uid, total))
    elif action == "clear_yes":
        for t in list_user_topics(uid): delete_topic(uid, t["slug"])
        save_user_questions(uid, [])
        await q.edit_message_text("🗑 Bank cleared!",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Menu", callback_data="menu_back")]]))
    elif action.startswith("battle_cancel_"):
        await battle_cancel_callback(update, ctx)

async def _show_bank_menu(q, uid, edit=True):
    topics = list_user_topics(uid); legacy = load_user_questions(uid)
    if not topics and not legacy:
        text = "📭 *Bank empty!*\n\nUse 📝 Add Questions to start."
        kb   = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="menu_back")]])
    else:
        lines = ["📚 *Your Question Bank*\n"]
        for t in topics:
            qt = f" ⏱️{t['q_time_secs']}s" if t.get("q_time_secs") else ""
            lines.append(f"📂 *{t['title']}*{qt} — {t['count']} Qs")
        if legacy: lines.append(f"\n📋 *Unsorted* — {len(legacy)} Qs")
        lines.append(f"\n*Total: {sum(t['count'] for t in topics)+len(legacy)} Qs*")
        rows = []
        for t in topics:
            rows.append([
                InlineKeyboardButton(f"📂 {t['title']} ({t['count']})",
                                     callback_data=f"bank_topic_{t['slug']}"),
                InlineKeyboardButton("▶ Start", callback_data=f"bank_start_{t['slug']}"),
            ])
        if legacy:
            rows.append([
                InlineKeyboardButton(f"📋 Unsorted ({len(legacy)})", callback_data="bank_topic___legacy"),
                InlineKeyboardButton("▶ Start", callback_data="bank_start___legacy"),
            ])
        rows.append([InlineKeyboardButton("🔍 Search", callback_data="menu_search"),
                     InlineKeyboardButton("🔙 Back",   callback_data="menu_back")])
        text = "\n".join(lines); kb = InlineKeyboardMarkup(rows)
    if edit:
        try: await q.edit_message_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=kb)
        except: await q.message.reply_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=kb)
    else:
        await q.message.reply_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=kb)

async def _show_topic_detail(q, uid, slug):
    if slug == "__legacy":
        qs = load_user_questions(uid); title = "Unsorted"; qsecs = 0
    else:
        topics = list_user_topics(uid)
        t = next((x for x in topics if x["slug"]==slug), None)
        if not t: await q.answer("Topic not found!", show_alert=True); return
        qs = load_topic_questions(uid, slug); title = t["title"]; qsecs = t.get("q_time_secs",0)
    qt = f"\n⏱️ *{qsecs}s per question*" if qsecs else ""
    lines = [f"📂 *{title}*{qt}\n📊 *{len(qs)} questions*\n"]
    for i, qq in enumerate(qs[:5], 1):
        lines.append(f"{i}. {qq['question'][:60].replace(chr(10),' ')}...")
    if len(qs) > 5: lines.append(f"_...and {len(qs)-5} more_")
    rows = [
        [InlineKeyboardButton("🎯 Start this quiz", callback_data=f"bank_start_{slug}")],
        [InlineKeyboardButton("🗑 Delete Topic",    callback_data=f"bank_del_{slug}")],
        [InlineKeyboardButton("🔙 Back to Bank",    callback_data="menu_bank")],
    ]
    await q.edit_message_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN,
                              reply_markup=InlineKeyboardMarkup(rows))

async def _show_share_list(q, uid, ctx):
    bot_info = await ctx.bot.get_me(); bu = bot_info.username
    topics = list_user_topics(uid); legacy = load_user_questions(uid)
    if not topics and not legacy:
        await q.edit_message_text("📭 No quizzes yet.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="menu_back")]])); return
    lines = [f"📤 *Your Quizzes*\n\n👤 UID: `{uid}`\n"]
    for t in topics:
        link = f"https://t.me/{bu}?start=quiz_{uid}_{t['slug']}"
        lines.append(f"📂 *{t['title']}* ({t['count']} Qs)\n`{link}`\n")
    if legacy:
        link = f"https://t.me/{bu}?start=quiz_{uid}"
        lines.append(f"📋 *Unsorted* ({len(legacy)} Qs)\n`{link}`\n")
    text = "\n".join(lines)[:3800]
    await q.edit_message_text(text, parse_mode=ParseMode.MARKDOWN,
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="menu_back")]]))

# ══════════════════════════════════════════════════════════════════════════════
#  /addcontent CONVERSATION
# ══════════════════════════════════════════════════════════════════════════════
async def ac_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not await _check_and_prompt(update, ctx): return ConversationHandler.END
    topics = list_user_topics(uid)
    rows = [[InlineKeyboardButton(f"📂 {t['title']} ({t['count']})",
                                  callback_data=f"actopic_{t['slug']}")] for t in topics]
    rows.append([InlineKeyboardButton("➕ New Topic",  callback_data="actopic_new")])
    rows.append([InlineKeyboardButton("📋 Unsorted",  callback_data="actopic___legacy")])
    kb = InlineKeyboardMarkup(rows)
    if update.callback_query:
        try: await update.callback_query.answer()
        except: pass
        await update.callback_query.edit_message_text("📤 *Add Questions — Choose Topic:*",
                                                       parse_mode=ParseMode.MARKDOWN, reply_markup=kb)
    else:
        await update.message.reply_text("📤 *Add Questions — Choose Topic:*",
                                         parse_mode=ParseMode.MARKDOWN, reply_markup=kb)
    return AC_TOPIC_NEW

async def ac_topic_selected(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    uid = update.effective_user.id; action = q.data
    if action == "actopic_new":
        await q.edit_message_text("📂 *New Topic Name:*", parse_mode=ParseMode.MARKDOWN)
        return AC_TOPIC_NAME
    slug = action[len("actopic_"):]
    if slug == "__legacy":
        ctx.user_data["ac_slug"] = "__legacy"; ctx.user_data["ac_title"] = "Unsorted"
    else:
        topics = list_user_topics(uid)
        t = next((x for x in topics if x["slug"]==slug), {"title": slug})
        ctx.user_data["ac_slug"] = slug; ctx.user_data["ac_title"] = t["title"]
    await q.edit_message_text(
        f"✅ Topic: *{ctx.user_data['ac_title']}*\n\nSend questions:\n"
        f"📄 Document\n📝 MCQ text\n\n/cancel to stop.",
        parse_mode=ParseMode.MARKDOWN)
    return CONTENT_WAIT

async def ac_new_topic_name(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id; title = update.message.text.strip()
    if not title: await update.message.reply_text("Send a non-empty name."); return AC_TOPIC_NAME
    slug = _unique_slug(uid, slugify(title))
    ctx.user_data["ac_slug"] = slug; ctx.user_data["ac_title"] = title
    await update.message.reply_text(
        f"✅ New topic: *{title}*\n\nSend questions:\n📄 Document\n📝 MCQ text\n\n/cancel to stop.",
        parse_mode=ParseMode.MARKDOWN)
    return CONTENT_WAIT

async def ac_receive(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message; uid = update.effective_user.id
    text_to_parse = ""; status = None
    if msg.photo:
        status = await msg.reply_text("📷 OCR… ⏳")
        buf = BytesIO()
        await (await ctx.bot.get_file(msg.photo[-1].file_id)).download_to_memory(buf)
        if OCR_AVAILABLE:
            text_to_parse = ocr_image(buf.getvalue())
            if len(text_to_parse.strip()) < 30:
                await status.edit_text("⚠️ OCR failed. Paste text below 👇"); return PASTE_WAIT
            await status.edit_text("🔍 OCR done! Parsing… ⏳")
        else:
            await status.edit_text("⚠️ OCR not installed. Paste text 👇"); return PASTE_WAIT
    elif msg.document:
        if msg.document.file_size > 10_000_000:
            await msg.reply_text("⚠️ File too large."); return CONTENT_WAIT
        status = await msg.reply_text("📄 Reading… ⏳")
        buf = BytesIO()
        await (await ctx.bot.get_file(msg.document.file_id)).download_to_memory(buf)
        text_to_parse = buf.getvalue().decode("utf-8", errors="ignore")[:15000]
    elif msg.text:
        text_to_parse = msg.text; status = await msg.reply_text("📝 Parsing… ⏳")
    else:
        await msg.reply_text("Send photo, doc, or MCQ text."); return CONTENT_WAIT
    new_qs = parse_mcq_text(text_to_parse)
    if not new_qs:
        if status:
            await status.edit_text(
                "⚠️ No MCQs found.\n\nFormat:\n`1. Q?\nA) opt\nAnswer: A`\n\nTry again or /cancel.",
                parse_mode=ParseMode.MARKDOWN)
        return PASTE_WAIT
    ctx.user_data["pending_qs"] = ctx.user_data.get("pending_qs", []) + new_qs
    slug = ctx.user_data.get("ac_slug","__legacy"); title = ctx.user_data.get("ac_title","Unsorted")
    saved = (len(load_topic_questions(uid, slug)) if slug != "__legacy" else len(load_user_questions(uid)))
    if status:
        await status.edit_text(
            _build_review_msg(new_qs, saved) + f"\n\n📂 Saving to: *{title}*",
            parse_mode=ParseMode.MARKDOWN, reply_markup=review_keyboard())
    return REVIEW_WAIT

async def ac_paste_receive(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not update.message.text: await update.message.reply_text("Paste MCQ text."); return PASTE_WAIT
    st = await update.message.reply_text("📝 Parsing… ⏳")
    new_qs = parse_mcq_text(update.message.text)
    if not new_qs: await st.edit_text("⚠️ Still no questions found. Try again or /cancel."); return PASTE_WAIT
    ctx.user_data["pending_qs"] = ctx.user_data.get("pending_qs", []) + new_qs
    slug = ctx.user_data.get("ac_slug","__legacy"); title = ctx.user_data.get("ac_title","Unsorted")
    saved = (len(load_topic_questions(uid, slug)) if slug != "__legacy" else len(load_user_questions(uid)))
    await st.edit_text(
        _build_review_msg(new_qs, saved) + f"\n\n📂 Saving to: *{title}*",
        parse_mode=ParseMode.MARKDOWN, reply_markup=review_keyboard())
    return REVIEW_WAIT

def _build_review_msg(qs, saved_count):
    lines = [f"✅ *{len(qs)} questions extracted!*\n💾 Already saved: {saved_count}\n", "━"*20]
    for i, q in enumerate(qs, 1):
        cl = "ABCD"[q["answer"]] if q["answer"] < 4 else "?"
        ca = q["options"][q["answer"]] if q["answer"] < len(q["options"]) else "?"
        diff_icon = {"easy":"🟢","medium":"🟡","hard":"🔴"}.get(q.get("difficulty","medium"),"🟡")
        lines.append(
            f"*Q{i}.* {diff_icon} {q['question'][:80].replace(chr(10),' ')}\n"
            f"   A) {q['options'][0] if len(q['options'])>0 else '-'}\n"
            f"   B) {q['options'][1] if len(q['options'])>1 else '-'}\n"
            f"   C) {q['options'][2] if len(q['options'])>2 else '-'}\n"
            f"   D) {q['options'][3] if len(q['options'])>3 else '-'}\n"
            f"   ✅ {cl}) {ca}\n")
    lines.append("━"*20+"\n*What to do?*")
    text = "\n".join(lines)
    return text[:3750]+"..." if len(text) > 3800 else text

def _save_to_topic(uid, pending, slug, title):
    if slug == "__legacy":
        ex = load_user_questions(uid); ex.extend(pending); save_user_questions(uid, ex)
    else:
        ex = load_topic_questions(uid, slug); meta = load_topic_meta(uid, slug)
        ex.extend(pending)
        save_topic(uid, slug, title, meta.get("description",""), ex, meta.get("q_time_secs",0))

async def ac_review_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    uid = update.effective_user.id; action = q.data
    pending = ctx.user_data.get("pending_qs", [])
    slug = ctx.user_data.get("ac_slug","__legacy"); title = ctx.user_data.get("ac_title","Unsorted")

    if action == "rev_addmore":
        if pending:
            _save_to_topic(uid, pending, slug, title); ctx.user_data["pending_qs"] = []
            cnt = (len(load_topic_questions(uid, slug)) if slug != "__legacy" else len(load_user_questions(uid)))
            await q.edit_message_text(
                f"✅ *{len(pending)} saved to '{title}'!* Total: {cnt}\n\nSend more or /cancel.",
                parse_mode=ParseMode.MARKDOWN)
        return CONTENT_WAIT
    elif action == "rev_startquiz":
        if pending: _save_to_topic(uid, pending, slug, title); ctx.user_data["pending_qs"] = []
        qs = (load_topic_questions(uid, slug) if slug != "__legacy" else load_user_questions(uid))
        if not qs: await q.edit_message_text("❌ No questions!"); return ConversationHandler.END
        meta = load_topic_meta(uid, slug) if slug != "__legacy" else {}
        q_time = meta.get("q_time_secs", 0)
        ctx.user_data["pending_quiz"] = {
            "uid": uid, "qs": qs, "chat_id": update.effective_chat.id,
            "name": update.effective_user.first_name or "User",
            "title": title, "description": meta.get("description", ""),
            "q_time_secs": q_time, "slug": slug,
        }
        await q.edit_message_text(
            f"✅ *{len(qs)} questions saved!*\n\n⚙️ Choose marking scheme:",
            parse_mode=ParseMode.MARKDOWN, reply_markup=marks_keyboard())
        return ConversationHandler.END
    elif action == "rev_remove":
        if not pending: await q.answer("No pending questions!"); return REVIEW_WAIT
        btns = [[InlineKeyboardButton(f"🗑 Q{i+1}: {pq['question'][:35]}...",
                                      callback_data=f"rmv_{i}")] for i, pq in enumerate(pending)]
        btns.append([InlineKeyboardButton("✅ Done", callback_data="rev_addmore")])
        await q.edit_message_text("🗑 *Tap to remove:*", parse_mode=ParseMode.MARKDOWN,
                                  reply_markup=InlineKeyboardMarkup(btns))
        return REVIEW_WAIT
    elif action == "rev_viewall":
        ex = (load_topic_questions(uid, slug) if slug != "__legacy" else load_user_questions(uid))
        all_qs = ex + pending
        lines = [f"📋 *{title}:* {len(ex)} saved + {len(pending)} pending\n"]
        for i, pq in enumerate(all_qs, 1):
            tag = " _(pending)_" if i > len(ex) else ""
            diff_icon = {"easy":"🟢","medium":"🟡","hard":"🔴"}.get(pq.get("difficulty","medium"),"🟡")
            lines.append(f"{i}. {diff_icon} {pq['question'][:55]}...{tag}")
        text = "\n".join(lines)[:3750]
        await ctx.bot.send_message(chat_id=update.effective_chat.id, text=text,
                                   parse_mode=ParseMode.MARKDOWN)
        return REVIEW_WAIT
    elif action == "rev_discard":
        ctx.user_data["pending_qs"] = []
        await q.edit_message_text("🗑 Discarded."); return ConversationHandler.END
    elif action.startswith("rmv_"):
        idx = int(action.split("_")[1])
        if 0 <= idx < len(pending):
            pending.pop(idx); ctx.user_data["pending_qs"] = pending
            if pending:
                btns = [[InlineKeyboardButton(f"🗑 Q{i+1}: {pq['question'][:35]}...",
                                              callback_data=f"rmv_{i}")] for i, pq in enumerate(pending)]
                btns.append([InlineKeyboardButton("✅ Done", callback_data="rev_addmore")])
                await q.edit_message_text(f"🗑 Removed! *{len(pending)} left.*",
                    parse_mode=ParseMode.MARKDOWN, reply_markup=InlineKeyboardMarkup(btns))
            else:
                await q.edit_message_text("All removed."); return ConversationHandler.END
        return REVIEW_WAIT
    return REVIEW_WAIT

async def ac_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    for k in ("pending_qs","ac_slug","ac_title"): ctx.user_data.pop(k, None)
    await _reply(update, "❌ Cancelled."); return ConversationHandler.END

# ══════════════════════════════════════════════════════════════════════════════
#  SQ WIZARD
# ══════════════════════════════════════════════════════════════════════════════
async def sq_entry(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not await _check_and_prompt(update, ctx): return ConversationHandler.END
    topics = list_user_topics(uid); legacy = load_user_questions(uid)
    if not topics and not legacy:
        msg = "📭 Bank empty! Use 📝 Add Questions first."
        if update.callback_query:
            try: await update.callback_query.answer()
            except: pass
            await update.callback_query.edit_message_text(msg)
        else: await update.message.reply_text(msg)
        return ConversationHandler.END
    rows = [[InlineKeyboardButton(f"📂 {t['title']} ({t['count']} Qs)",
                                  callback_data=f"sq_pick_{t['slug']}")] for t in topics]
    if legacy:
        rows.append([InlineKeyboardButton(f"📋 Unsorted ({len(legacy)} Qs)",
                                          callback_data="sq_pick___legacy")])
    rows.append([InlineKeyboardButton("🌐 All Combined", callback_data="sq_pick___all")])
    rows.append([InlineKeyboardButton("❌ Cancel",       callback_data="sq_cancel")])
    kb = InlineKeyboardMarkup(rows)
    if update.callback_query:
        try: await update.callback_query.answer()
        except: pass
        await update.callback_query.edit_message_text("🎯 *Start My Quiz — Pick a Topic:*",
                                                       parse_mode=ParseMode.MARKDOWN, reply_markup=kb)
    else:
        await update.message.reply_text("🎯 *Start My Quiz — Pick a Topic:*",
                                         parse_mode=ParseMode.MARKDOWN, reply_markup=kb)
    return SQ_TOPIC

async def sq_topic_picked(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    uid = update.effective_user.id; action = q.data
    if action == "sq_cancel": await q.edit_message_text("❌ Cancelled."); return ConversationHandler.END
    slug = action[len("sq_pick_"):]
    if slug == "__all":
        qs = []
        for t in list_user_topics(uid): qs.extend(load_topic_questions(uid, t["slug"]))
        qs.extend(load_user_questions(uid)); topic_name = "All Topics"; q_time_default = 0
    elif slug == "__legacy":
        qs = load_user_questions(uid); topic_name = "Unsorted"; q_time_default = 0
    else:
        qs = load_topic_questions(uid, slug)
        t  = next((x for x in list_user_topics(uid) if x["slug"]==slug), {"title":slug,"q_time_secs":0})
        topic_name = t["title"]; q_time_default = t.get("q_time_secs", 0)
    if not qs: await q.answer("No questions!", show_alert=True); return SQ_TOPIC
    ctx.user_data.update({"sq_qs": qs, "sq_topic": topic_name, "sq_slug": slug,
                           "sq_q_time_default": q_time_default})
    await q.edit_message_text(
        f"✏️ *Quiz Title*\n\nTopic: *{topic_name}* ({len(qs)} Qs)\n\nSend title or /skip:",
        parse_mode=ParseMode.MARKDOWN)
    return SQ_TITLE

async def sq_title_received(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    title = update.message.text.strip()
    if not title: await update.message.reply_text("Send a title."); return SQ_TITLE
    ctx.user_data["sq_title"] = title
    await update.message.reply_text("📝 *Description* (optional, or /skip):", parse_mode=ParseMode.MARKDOWN)
    return SQ_DESC

async def sq_skip_title(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["sq_title"] = ctx.user_data.get("sq_topic","My Quiz")
    await update.message.reply_text("📝 *Description* (optional, or /skip):", parse_mode=ParseMode.MARKDOWN)
    return SQ_DESC

async def sq_desc_received(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["sq_desc"] = update.message.text.strip()
    d = ctx.user_data.get("sq_q_time_default",0); dt = f" (saved: *{d}s*)" if d else ""
    await update.message.reply_text(
        f"⏱️ *Per-Question Time*{dt}\n\nSeconds per question (e.g. `30`), or /skip:",
        parse_mode=ParseMode.MARKDOWN)
    return SQ_TIME

async def sq_skip_desc(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["sq_desc"] = ""
    d = ctx.user_data.get("sq_q_time_default",0); dt = f" (saved: *{d}s*)" if d else ""
    await update.message.reply_text(
        f"⏱️ *Per-Question Time*{dt}\n\nSeconds per question (e.g. `30`), or /skip:",
        parse_mode=ParseMode.MARKDOWN)
    return SQ_TIME

async def sq_time_received(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    raw = re.sub(r'[^0-9]', '', update.message.text.strip())
    try:
        secs = int(raw)
        if secs <= 0: raise ValueError
        ctx.user_data["sq_q_time"] = secs
    except:
        await update.message.reply_text("⚠️ Send a positive number (e.g. `30`) or /skip."); return SQ_TIME
    return await _sq_launch(update, ctx)

async def sq_skip_time(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["sq_q_time"] = 0; return await _sq_launch(update, ctx)

async def _sq_launch(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid    = update.effective_user.id
    qs     = ctx.user_data.pop("sq_qs", [])
    title  = ctx.user_data.pop("sq_title", ctx.user_data.get("sq_topic","My Quiz"))
    desc   = ctx.user_data.pop("sq_desc", "")
    q_time = ctx.user_data.pop("sq_q_time", 0)
    slug   = ctx.user_data.pop("sq_slug", None)
    ctx.user_data.pop("sq_topic",None); ctx.user_data.pop("sq_q_time_default",None)
    if not qs: await _reply(update,"❌ No questions."); return ConversationHandler.END
    if slug and slug not in ("__legacy","__all") and q_time:
        ex = load_topic_questions(uid, slug); meta = load_topic_meta(uid, slug)
        save_topic(uid, slug, meta.get("title",title), meta.get("description",desc), ex, q_time)
    qt_line = f"\n⏱️ *{q_time}s per question*" if q_time else ""
    ctx.user_data["pending_quiz"] = {
        "uid": uid, "qs": qs, "chat_id": update.effective_chat.id,
        "name": update.effective_user.first_name or "User",
        "title": title, "description": desc, "q_time_secs": q_time, "slug": slug or "",
    }
    await _reply(update,
        f"✅ *Quiz configured!*\n\n📋 *{title}*{qt_line}\n📊 {len(qs)} questions\n\n⚙️ Choose marking scheme:",
        parse_mode=ParseMode.MARKDOWN, reply_markup=marks_keyboard())
    return ConversationHandler.END

async def sq_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    for k in ("sq_qs","sq_title","sq_desc","sq_topic","sq_q_time","sq_slug","sq_q_time_default"):
        ctx.user_data.pop(k, None)
    await _reply(update,"❌ Quiz setup cancelled."); return ConversationHandler.END

# ══════════════════════════════════════════════════════════════════════════════
#  MANUAL ADD
# ══════════════════════════════════════════════════════════════════════════════
async def pm_start(u, c):
    if not await _check_and_prompt(u, c): return ConversationHandler.END
    c.user_data["pq"] = {}
    await u.message.reply_text("✏️ *Manual Add — Step 1/7*\n\nSend *question text*.\n/cancel to stop.",
                                parse_mode=ParseMode.MARKDOWN)
    return PM_QUESTION

async def pm_question(u, c):
    t = u.message.text.strip()
    if len(t) > 300: await u.message.reply_text("⚠️ Too long."); return PM_QUESTION
    c.user_data["pq"]["question"] = t
    await u.message.reply_text("📷 *Step 2/7:* Send photo or /skip", parse_mode=ParseMode.MARKDOWN)
    return PM_PHOTO

async def pm_photo(u, c):
    c.user_data["pq"]["photo"] = u.message.photo[-1].file_id
    await u.message.reply_text("✅ Photo!\n\n📝 *Step 3/7:* Send *Option A*", parse_mode=ParseMode.MARKDOWN)
    return PM_OPT_A

async def pm_skip_photo(u, c):
    c.user_data["pq"]["photo"] = None
    await u.message.reply_text("📝 *Step 3/7:* Send *Option A*", parse_mode=ParseMode.MARKDOWN)
    return PM_OPT_A

async def _pm_opt(u, c, key, ns, label):
    t = u.message.text.strip()
    if len(t) > 95: await u.message.reply_text("⚠️ Too long."); return ns - 1
    c.user_data["pq"][key] = t
    await u.message.reply_text(f"📝 Send *{label}*", parse_mode=ParseMode.MARKDOWN)
    return ns

async def pm_opt_a(u, c): return await _pm_opt(u, c, "a", PM_OPT_B, "Option B")
async def pm_opt_b(u, c): return await _pm_opt(u, c, "b", PM_OPT_C, "Option C")
async def pm_opt_c(u, c): return await _pm_opt(u, c, "c", PM_OPT_D, "Option D")

async def pm_opt_d(u, c):
    t = u.message.text.strip()
    if len(t) > 95: await u.message.reply_text("⚠️ Too long."); return PM_OPT_D
    c.user_data["pq"]["d"] = t; pq = c.user_data["pq"]
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"A: {pq['a'][:18]}", callback_data="pans_0"),
         InlineKeyboardButton(f"B: {pq['b'][:18]}", callback_data="pans_1")],
        [InlineKeyboardButton(f"C: {pq['c'][:18]}", callback_data="pans_2"),
         InlineKeyboardButton(f"D: {pq['d'][:18]}", callback_data="pans_3")],
    ])
    await u.message.reply_text(
        f"*Step 7/7 — Tap correct:*\n\n{pq['question']}\n"
        f"A) {pq['a']}\nB) {pq['b']}\nC) {pq['c']}\nD) {pq['d']}",
        parse_mode=ParseMode.MARKDOWN, reply_markup=kb)
    return PM_ANSWER

async def pm_answer(u, c):
    q = u.callback_query; await q.answer()
    idx = int(q.data.split("_")[1]); pq = c.user_data["pq"]; uid = u.effective_user.id
    uqs = load_user_questions(uid)
    uqs.append({"question":pq["question"],"options":[pq["a"],pq["b"],pq["c"],pq["d"]],
                 "answer":idx,"photo":pq.get("photo"),"difficulty":"medium"})
    save_user_questions(uid, uqs)
    await q.edit_message_text(f"✅ Added! Correct: *{'ABCD'[idx]}*. Total: *{len(uqs)}*",
                               parse_mode=ParseMode.MARKDOWN)
    c.user_data.pop("pq",None); return ConversationHandler.END

async def pm_cancel(u, c):
    c.user_data.pop("pq",None); await _reply(u,"❌ Cancelled."); return ConversationHandler.END

# ══════════════════════════════════════════════════════════════════════════════
#  ADMIN ADD
# ══════════════════════════════════════════════════════════════════════════════
async def aq_start(u, c):
    if u.effective_user.id not in ADMIN_IDS:
        await u.message.reply_text("❌ Not authorized."); return ConversationHandler.END
    c.user_data["nq"] = {}
    await u.message.reply_text("📝 *Admin Add Q* — Send question:", parse_mode=ParseMode.MARKDOWN)
    return ASK_QUESTION

async def aq_question(u, c):
    t = u.message.text.strip()
    if len(t) > 300: await u.message.reply_text("Too long."); return ASK_QUESTION
    c.user_data["nq"]["question"] = t; await u.message.reply_text("📷 Photo or /skip"); return ASK_PHOTO

async def aq_photo(u, c):
    c.user_data["nq"]["photo"] = u.message.photo[-1].file_id
    await u.message.reply_text("Send *Option A*", parse_mode=ParseMode.MARKDOWN); return ASK_OPT_A

async def aq_skip_photo(u, c):
    c.user_data["nq"]["photo"] = None
    await u.message.reply_text("Send *Option A*", parse_mode=ParseMode.MARKDOWN); return ASK_OPT_A

async def _aq_opt(u, c, key, ns, label):
    t = u.message.text.strip()
    if len(t) > 95: await u.message.reply_text("Too long."); return ns - 1
    c.user_data["nq"][key] = t
    await u.message.reply_text(f"Send *{label}*", parse_mode=ParseMode.MARKDOWN); return ns

async def aq_opt_a(u, c): return await _aq_opt(u, c, "a", ASK_OPT_B, "Option B")
async def aq_opt_b(u, c): return await _aq_opt(u, c, "b", ASK_OPT_C, "Option C")
async def aq_opt_c(u, c): return await _aq_opt(u, c, "c", ASK_OPT_D, "Option D")

async def aq_opt_d(u, c):
    t = u.message.text.strip()
    if len(t) > 95: await u.message.reply_text("Too long."); return ASK_OPT_D
    c.user_data["nq"]["d"] = t; nq = c.user_data["nq"]
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"A: {nq['a'][:22]}", callback_data="ans_0"),
         InlineKeyboardButton(f"B: {nq['b'][:22]}", callback_data="ans_1")],
        [InlineKeyboardButton(f"C: {nq['c'][:22]}", callback_data="ans_2"),
         InlineKeyboardButton(f"D: {nq['d'][:22]}", callback_data="ans_3")],
    ])
    await u.message.reply_text(
        f"Pick correct:\n{nq['question']}\nA: {nq['a']}\nB: {nq['b']}\nC: {nq['c']}\nD: {nq['d']}",
        reply_markup=kb); return ASK_ANSWER

async def aq_answer(u, c):
    q = u.callback_query; await q.answer(); idx = int(q.data.split("_")[1]); nq = c.user_data["nq"]
    qs = load_questions()
    qs.append({"question":nq["question"],"options":[nq["a"],nq["b"],nq["c"],nq["d"]],
                "answer":idx,"photo":nq.get("photo"),"difficulty":"medium"})
    save_questions(qs)
    await q.edit_message_text(f"✅ Added! Correct: {'ABCD'[idx]}. Total: {len(qs)}")
    c.user_data.pop("nq",None); return ConversationHandler.END

async def aq_cancel(u, c):
    c.user_data.pop("nq",None); await _reply(u,"❌ Cancelled."); return ConversationHandler.END

# ══════════════════════════════════════════════════════════════════════════════
#  COMMANDS
# ══════════════════════════════════════════════════════════════════════════════
async def cmd_my_questions(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not await _check_and_prompt(update, ctx): return
    topics = list_user_topics(uid); legacy = load_user_questions(uid)
    if not topics and not legacy:
        await update.message.reply_text("📭 Bank empty. /addcontent to add."); return
    lines = ["📚 *Your Question Bank*\n"]
    for t in topics:
        qt = f" ⏱️{t['q_time_secs']}s" if t.get("q_time_secs") else ""
        lines.append(f"📂 *{t['title']}*{qt} — {t['count']} Qs")
    if legacy: lines.append(f"📋 *Unsorted* — {len(legacy)} Qs")
    await update.message.reply_text("\n".join(lines)[:3800], parse_mode=ParseMode.MARKDOWN)

async def cmd_clear_mine(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not await _check_and_prompt(update, ctx): return
    topics = list_user_topics(uid)
    total = sum(t["count"] for t in topics) + len(load_user_questions(uid))
    if not total: await update.message.reply_text("Bank already empty."); return
    await update.message.reply_text(
        f"⚠️ *Delete all {total} questions?*", parse_mode=ParseMode.MARKDOWN,
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton(f"🗑 Yes, delete {total}", callback_data="clear_yes"),
            InlineKeyboardButton("❌ Cancel", callback_data="clear_no")]]))

async def cmd_leaderboard(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    entries = _filter_board("alltime")
    if not entries: await update.message.reply_text("🏆 Leaderboard empty!"); return
    lines = ["🏆 *Leaderboard — All Time*\n"]; medals = ["🥇","🥈","🥉"]+["🏅"]*7
    for i, e in enumerate(entries[:10]):
        pct = round(e["correct"]/e["total"]*100) if e["total"] else 0
        lines.append(f"{medals[i]} *{e['name']}*\n   {e['score']} pts | {e['correct']}/{e['total']} ({pct}%) | {e['date']}\n")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN,
                                     reply_markup=lb_keyboard("alltime"))

async def cmd_share_quiz(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not await _check_and_prompt(update, ctx): return
    topics = list_user_topics(uid)
    bot_info = await ctx.bot.get_me(); bu = bot_info.username
    lines = [f"📤 *Share Your Quizzes*\n\n👤 UID: `{uid}`\n"]
    for t in topics:
        link = f"https://t.me/{bu}?start=quiz_{uid}_{t['slug']}"
        lines.append(f"📂 *{t['title']}* ({t['count']} Qs)\n`{link}`\n")
    if not topics: lines.append("No topics yet. Use /addcontent first.")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN)

async def cmd_quiz(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not await _check_and_prompt(update, ctx): return
    qs = load_questions()
    if not qs: await update.message.reply_text("No shared questions yet!"); return
    ctx.user_data["pending_quiz"] = {
        "uid": uid, "qs": qs, "chat_id": update.effective_chat.id,
        "name": update.effective_user.first_name or "User",
        "title": "Railway Quiz", "description": "", "q_time_secs": 0, "slug": "",
    }
    await update.message.reply_text("⚙️ *Select Marking Scheme:*",
                                     parse_mode=ParseMode.MARKDOWN, reply_markup=marks_keyboard())

async def cmd_list(u, c):
    qs = load_questions(); lines = [f"📋 *Shared: {len(qs)}*\n"]
    for i, q in enumerate(qs, 1): lines.append(f"{i}. {q['question'][:55]}...")
    await u.message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN)

async def cmd_delete(u, c):
    if u.effective_user.id not in ADMIN_IDS: await u.message.reply_text("❌ Not authorized."); return
    if not c.args: await u.message.reply_text("Usage: /deletequestion <n>"); return
    try:
        idx = int(c.args[0]) - 1; qs = load_questions()
        if not (0 <= idx < len(qs)): await u.message.reply_text("❌ Invalid."); return
        qs.pop(idx); save_questions(qs); await u.message.reply_text(f"🗑 Deleted. Remaining: {len(qs)}")
    except: await u.message.reply_text("❌ Invalid number.")

# ══════════════════════════════════════════════════════════════════════════════
#  GROUP QUIZ COMMANDS
# ══════════════════════════════════════════════════════════════════════════════
async def cmd_group_quiz(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id; uid = update.effective_user.id
    if not await _check_and_prompt(update, ctx): return
    if chat_id in group_sessions:
        await update.message.reply_text("⚠️ Quiz already running! /endquiz first."); return
    topics = list_user_topics(uid); legacy = load_user_questions(uid); shared = load_questions()
    if not topics and not legacy and not shared:
        await update.message.reply_text("📭 No questions. /addcontent first."); return
    rows = [[InlineKeyboardButton(f"📂 {t['title']} ({t['count']} Qs)",
                                  callback_data=f"grpq_topic_{uid}_{t['slug']}")] for t in topics]
    if legacy:
        rows.append([InlineKeyboardButton(f"📋 My Unsorted ({len(legacy)} Qs)",
                                          callback_data=f"grpq_topic_{uid}___legacy")])
    if shared:
        rows.append([InlineKeyboardButton(f"🚂 Shared Bank ({len(shared)} Qs)",
                                          callback_data="grpq_topic_0___shared")])
    rows.append([InlineKeyboardButton("❌ Cancel", callback_data="grpq_cancel")])
    pending_group_sessions[chat_id] = {"owner_uid": uid, "chat_id": chat_id}
    await update.message.reply_text("🎯 *Group Quiz — Pick question set:*",
                                     parse_mode=ParseMode.MARKDOWN,
                                     reply_markup=InlineKeyboardMarkup(rows))

async def group_topic_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    data = q.data; chat_id = update.effective_chat.id
    if data == "grpq_cancel":
        pending_group_sessions.pop(chat_id, None)
        await q.edit_message_text("❌ Cancelled."); return
    parts = data.split("_", 3); owner_uid = int(parts[2]); slug = parts[3] if len(parts) > 3 else None
    if slug == "__shared":
        qs = load_questions(); quiz_title = "Shared Bank"; q_time = 0
    elif slug == "__legacy":
        qs = load_user_questions(owner_uid); quiz_title = "Unsorted"; q_time = 0
    else:
        meta = load_topic_meta(owner_uid, slug) if slug else {}
        qs = load_topic_questions(owner_uid, slug) if slug else []
        t = next((x for x in list_user_topics(owner_uid) if x["slug"]==slug), {"title": slug or ""})
        quiz_title = meta.get("title", t["title"]); q_time = meta.get("q_time_secs", 0)
    if not qs: await q.answer("No questions!", show_alert=True); return
    pending_group_sessions[chat_id].update({"qs": qs, "title": quiz_title, "q_time": q_time})
    qt_line = f"\n⏱️ *{q_time}s per question*" if q_time else ""
    await q.edit_message_text(
        f"📂 *{quiz_title}* — {len(qs)} questions{qt_line}\n\nChoose marking scheme:",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("+1 / -0.25", callback_data="grpmarks_1_0.25"),
             InlineKeyboardButton("+2 / -0.5",  callback_data="grpmarks_2_0.5")],
            [InlineKeyboardButton("+1 / No Neg",callback_data="grpmarks_1_0"),
             InlineKeyboardButton("+4 / -1",    callback_data="grpmarks_4_1")],
        ]))

async def group_marks_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    chat_id = update.effective_chat.id
    parts = q.data.replace("grpmarks_","").split("_")
    try:    cm, nm = float(parts[0]), float(parts[1])
    except: cm, nm = 1.0, 0.25
    pending = pending_group_sessions.pop(chat_id, None)
    if not pending or "qs" not in pending:
        await q.edit_message_text("⚠️ Session expired. /groupquiz again."); return
    _init_group_session(chat_id, pending["qs"], pending["title"], cm, nm, pending.get("q_time",0))
    qt_line = f"\n⏱️ *{pending.get('q_time',0)}s per question*" if pending.get("q_time") else ""
    await q.edit_message_text(
        f"🏁 *Group Quiz Started!*\n📋 *{len(pending['qs'])} questions* | *{pending['title']}*\n"
        f"⚙️ +{cm} / -{nm}{qt_line}\n\n"
        f"👥 /joinquiz to join\n📌 ONE poll per question\n"
        f"🏆 Final rankings + PDF to DM at end\n\n"
        f"_Anyone who answers a poll gets tracked automatically!_",
        parse_mode=ParseMode.MARKDOWN)

async def cmd_join_quiz(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id; uid = update.effective_user.id
    name    = update.effective_user.first_name or "User"
    if chat_id not in group_sessions:
        await update.message.reply_text("⚠️ No quiz running. Use /groupquiz to start."); return
    session = group_sessions[chat_id]
    if uid in session["participants"]:
        await update.message.reply_text(f"👋 *{name}*, you're already in!", parse_mode=ParseMode.MARKDOWN); return
    session["participants"][uid] = _new_participant(name)
    count = len(session["participants"])
    await update.message.reply_text(
        f"✅ *{name} joined!* ({count} players)\n{len(session['questions'])} questions — Good luck! 🍀",
        parse_mode=ParseMode.MARKDOWN)
    if session.get("current_poll") is None and count == 1:
        await _send_group_question(chat_id, ctx.bot)

async def cmd_end_quiz(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if chat_id not in group_sessions:
        await update.message.reply_text("⚠️ No quiz running."); return
    await _do_end_group_quiz(chat_id, ctx.bot,
                              forced_by=update.effective_user.first_name or "Admin")

# ══════════════════════════════════════════════════════════════════════════════
#  GROUP QUIZ ENGINE
# ══════════════════════════════════════════════════════════════════════════════
async def _send_group_question(chat_id, bot):
    session = group_sessions.get(chat_id)
    if not session: return
    # CHANGE 3: Start quiz even if no one used /joinquiz — we track on poll answer
    old_task = gq_timer.pop(chat_id, None)
    if old_task and not old_task.done(): old_task.cancel()
    q_idx = session["current_q"]; total = len(session["questions"])
    if q_idx >= total:
        await _do_end_group_quiz(chat_id, bot); return
    q_obj = session["questions"][q_idx]; qsecs = session.get("q_time_secs", 0)
    session["answered_current"] = set()
    if q_obj.get("photo"):
        try: await _safe_send(bot.send_photo, chat_id=chat_id, photo=q_obj["photo"],
                              caption=f"📷 Q{q_idx+1}/{total}")
        except: pass
    kwargs = dict(
        chat_id=chat_id,
        question=f"Q{q_idx+1}/{total}: " + q_obj["question"][:290],
        options=q_obj["options"], type="quiz",
        correct_option_id=q_obj["answer"], is_anonymous=False,
    )
    if qsecs and 1 <= qsecs <= 600: kwargs["open_period"] = qsecs
    try:
        sent = await _safe_send(bot.send_poll, **kwargs)
        poll_id_str = str(sent.poll.id)
        session["current_poll"] = poll_id_str
    except Exception as e:
        await _safe_send(bot.send_message, chat_id=chat_id, text=f"⚠️ Poll error: {e}")
        return
    effective_timeout = qsecs if qsecs else FALLBACK_Q_TIMEOUT

    async def _auto_advance():
        try: await asyncio.sleep(effective_timeout + 2)
        except asyncio.CancelledError: return
        s2 = group_sessions.get(chat_id)
        if not s2: return
        if s2.get("current_poll") != poll_id_str: return
        gq_timer.pop(chat_id, None)
        for uid2, p2 in s2["participants"].items():
            if uid2 not in s2["answered_current"]:
                p2["answers"].append({
                    "question": q_obj["question"], "options": q_obj.get("options",[]),
                    "user_answer": "⏰ Timed Out",
                    "correct_answer": q_obj["options"][q_obj["answer"]],
                    "result": "Timed Out", "difficulty": q_obj.get("difficulty","medium"),
                })
                p2["missed"] = p2.get("missed", 0) + 1
                p2["answered_qs"].add(q_idx)
        timeout_label = "⏰ *Time's up!*" if qsecs else "⏩ *Next question…*"
        try:
            await _safe_send(bot.send_message, chat_id=chat_id,
                             text=f"{timeout_label} Q{q_idx+1}/{total}", parse_mode=ParseMode.MARKDOWN)
        except: pass
        s2["current_q"] = q_idx + 1; s2["current_poll"] = None
        await asyncio.sleep(1)
        s3 = group_sessions.get(chat_id)
        if not s3: return
        if s3["current_q"] >= len(s3["questions"]): await _do_end_group_quiz(chat_id, bot)
        else: await _send_group_question(chat_id, bot)

    gq_timer[chat_id] = asyncio.create_task(_auto_advance())

async def _do_end_group_quiz(chat_id, bot, forced_by=None):
    session = group_sessions.get(chat_id)
    if not session: return
    old_task = gq_timer.pop(chat_id, None)
    if old_task and not old_task.done(): old_task.cancel()
    total = len(session["questions"])
    cm    = session.get("correct_marks", 1.0)
    nm    = session.get("neg_marks", 0.25)
    for uid, p in session["participants"].items():
        answered = len(p["answered_qs"])
        p["missed"] = p.get("missed", 0) + max(0, total - answered - p.get("missed", 0))
        if not p.get("end_time"): p["end_time"] = time.time()
    parts  = sorted(session["participants"].items(), key=lambda x: x[1]["score"], reverse=True)
    medals = ["🥇","🥈","🥉"] + ["🏅"]*100

    # Final rankings in group
    lines = [f"🏆 *{session['title']} — Final Rankings!*\n📋 {total} Qs | +{cm}/-{nm}\n{'═'*18}"]
    for rank, (uid, p) in enumerate(parts, 1):
        elapsed = fmt_seconds((p.get("end_time") or time.time()) - p.get("start_time", time.time()))
        pct     = (p["correct"]/total*100) if total else 0
        passed  = pct >= 50
        lines.append(
            f"\n{medals[rank-1]} *#{rank} — {p['name']}*\n"
            f"✅ {p['correct']} | ❌ {p['wrong']} | ⏳ {p.get('missed',0)}\n"
            f"🎯 *{p['score']:.2f}/{total}* ({pct:.1f}%) {'🎉' if passed else '😔'}\n"
            f"⏱️ {elapsed}\n{'─'*14}")
    if not parts: lines.append("\n_Nobody participated._")
    if forced_by: lines.append(f"\n_Ended by {forced_by}_")
    try:
        await _safe_send(bot.send_message, chat_id=chat_id,
                         text="\n".join(lines), parse_mode=ParseMode.MARKDOWN)
    except: pass

    # PDF to DM silently
    for rank, (uid, p) in enumerate(parts, 1):
        pct = (p["correct"]/total*100) if total else 0
        save_to_leaderboard(p["name"], int(uid), p["score"], p["correct"], p["wrong"], total, cm, nm)
        update_user_stat(int(uid), p["name"], p["correct"], p["wrong"], total, pct,
                         topic_slug=session.get("title","").lower().replace(" ","-")[:30])
        try:
            pfile1 = await create_pdf(bot, p["name"], p["score"], p["correct"],
                                       p["wrong"], total, p["answers"], cm, nm)
            with open(pfile1, "rb") as f:
                await _safe_send(bot.send_document, chat_id=uid, document=f,
                    filename=f"result_{p['name'].replace(' ','_')}.pdf",
                    caption=f"📄 *Your Result — {session['title']}*\nScore: {p['score']:.2f}/{total} ({pct:.1f}%)",
                    parse_mode=ParseMode.MARKDOWN)
            os.remove(pfile1)
        except Exception as e:
            print(f"PDF1 DM failed uid {uid}: {e}")
        try:
            pfile2 = await create_pdf_answer_key(bot, p["name"], session["questions"], cm, nm)
            with open(pfile2, "rb") as f:
                await _safe_send(bot.send_document, chat_id=uid, document=f,
                    filename="answer_key.pdf",
                    caption="📋 *Full Answer Key*", parse_mode=ParseMode.MARKDOWN)
            os.remove(pfile2)
        except Exception as e:
            print(f"PDF2 DM failed uid {uid}: {e}")

    elapsed_total = fmt_seconds(time.time() - session.get("start_time", time.time()))
    admin_lines = [f"📊 *Admin Stats — {session['title']}*",
                   f"📋 {total} Qs | ⏱️ {elapsed_total} | 👥 {len(parts)} players"]
    for rank, (uid2, p2) in enumerate(parts, 1):
        pct2 = (p2["correct"]/total*100) if total else 0
        admin_lines.append(f"#{rank} *{p2['name']}* — {p2['score']:.1f} pts ({pct2:.0f}%)")
    admin_text = "\n".join(admin_lines)[:4000]
    for admin_id in ADMIN_IDS:
        try: await _safe_send(bot.send_message, chat_id=admin_id,
                              text=admin_text, parse_mode=ParseMode.MARKDOWN)
        except: pass
    group_sessions.pop(chat_id, None)

# ══════════════════════════════════════════════════════════════════════════════
#  PERSONAL QUIZ ENGINE
# ══════════════════════════════════════════════════════════════════════════════
async def _start_personal_quiz(uid, qs, chat_id, name, bot,
                                correct_marks=1.0, neg_marks=0.25,
                                quiz_title="", quiz_desc="", q_time_secs=0, slug=""):
    user_data_store[uid] = {
        "current": 0, "score": 0.0, "correct": 0, "wrong": 0, "missed": 0,
        "answers": [], "chat_id": chat_id, "name": name, "questions": qs,
        "start_time": time.time(), "correct_marks": correct_marks,
        "neg_marks": neg_marks, "q_time_secs": q_time_secs, "slug": slug,
        "answered_current_q": False,
    }
    qline = f"\n⏱️ *{q_time_secs}s per question*" if q_time_secs else ""
    dline = f"\n📄 _{quiz_desc}_" if quiz_desc else ""
    await _safe_send(bot.send_message, chat_id=chat_id,
        text=(f"🎯 *Personal Quiz Started!*\n\n"
              f"{'📌 *'+quiz_title+'*'+chr(10) if quiz_title else ''}{dline}"
              f"📋 *{len(qs)} questions* | 👤 *{name}*\n"
              f"⚙️ +{correct_marks} / -{neg_marks}{qline}\n\nGood luck! 🍀"),
        parse_mode=ParseMode.MARKDOWN)
    await _send_pq(uid, bot)

async def _send_pq(uid, bot):
    old = pq_timers.pop(uid, None)
    if old and not old.done(): old.cancel()
    d = user_data_store.get(uid)
    if not d: return
    d["answered_current_q"] = False
    q = d["questions"][d["current"]]; num = d["current"]+1; total = len(d["questions"])
    qsecs = d.get("q_time_secs", 0)
    diff_icon = {"easy":"🟢","medium":"🟡","hard":"🔴"}.get(q.get("difficulty","medium"),"")
    if q.get("photo"):
        try: await _safe_send(bot.send_photo, chat_id=d["chat_id"], photo=q["photo"])
        except: pass
    kwargs = dict(
        chat_id=d["chat_id"],
        question=f"{diff_icon} Q{num}/{total}: " + q["question"][:287],
        options=q["options"], type="quiz",
        correct_option_id=q["answer"], is_anonymous=False,
    )
    if qsecs and 1 <= qsecs <= 600: kwargs["open_period"] = qsecs
    sent = await _safe_send(bot.send_poll, **kwargs)
    poll_id_str = str(sent.poll.id)
    personal_poll_map[poll_id_str] = uid

    if qsecs:
        cur_idx = d["current"]
        async def _timeout():
            await asyncio.sleep(qsecs + 1)
            d2 = user_data_store.get(uid)
            if not d2 or d2["current"] != cur_idx: return
            personal_poll_map.pop(poll_id_str, None)
            if not d2.get("answered_current_q"):
                q2 = d2["questions"][cur_idx]
                d2["answers"].append({
                    "_q_idx": cur_idx, "question": q2["question"],
                    "options": q2.get("options",[]), "user_answer": "⏰ Timed Out",
                    "correct_answer": q2["options"][q2["answer"]], "result": "Timed Out",
                    "difficulty": q2.get("difficulty","medium"),
                })
                d2["missed"] += 1
            d2["answered_current_q"] = False
            d2["current"] += 1
            if d2["current"] >= len(d2["questions"]): await _finish_personal_quiz(uid, d2, bot)
            else: await _send_pq(uid, bot)
        pq_timers[uid] = asyncio.create_task(_timeout())

async def _finish_personal_quiz(uid, d, bot):
    old = pq_timers.pop(uid, None)
    if old and not old.done(): old.cancel()
    cm = d.get("correct_marks",1.0); nm = d.get("neg_marks",0.25)
    total = len(d["questions"]); pct = (d["correct"]/total*100) if total else 0
    passed = pct >= 50; elapsed = fmt_seconds(time.time() - d.get("start_time", time.time()))
    save_to_leaderboard(d["name"], uid, d["score"], d["correct"], d["wrong"], total, cm, nm)
    s = update_user_stat(uid, d["name"], d["correct"], d["wrong"], total, pct, topic_slug=d.get("slug",""))
    new_badges = s.get("badges", [])
    badge_line = ("\n🎖 *Badges:* " + " ".join(new_badges[-3:])) if new_badges else ""
    await _safe_send(bot.send_message, chat_id=d["chat_id"],
        text=(f"🏁 *QUIZ COMPLETED!*\n\n"
              f"✅ Correct: *{d['correct']}*\n❌ Wrong: *{d['wrong']}*\n"
              f"⏳ Missed: *{d.get('missed',0)}*\n⏱️ *{elapsed}*\n"
              f"📊 Score: *{d['score']:.2f}/{total}* ({pct:.1f}%)\n"
              f"{'🎉 PASS' if passed else '😔 FAIL'}"
              f"{badge_line}\n\n⏳ Generating PDFs…"),
        parse_mode=ParseMode.MARKDOWN)
    try:
        pfile1 = await create_pdf(bot, d["name"], d["score"], d["correct"], d["wrong"],
                                   total, d["answers"], cm, nm)
        with open(pfile1,"rb") as f:
            await _safe_send(bot.send_document, chat_id=d["chat_id"], document=f,
                             filename=f"result_{d['name'].replace(' ','_')}.pdf",
                             caption="📄 *PDF 1 — Your Result*", parse_mode=ParseMode.MARKDOWN)
        os.remove(pfile1)
    except Exception as e:
        await _safe_send(bot.send_message, chat_id=d["chat_id"], text=f"⚠️ PDF 1 error: {e}")
    try:
        pfile2 = await create_pdf_answer_key(bot, d["name"], d["questions"], cm, nm)
        with open(pfile2,"rb") as f:
            await _safe_send(bot.send_document, chat_id=d["chat_id"], document=f,
                             filename=f"answer_key_{d['name'].replace(' ','_')}.pdf",
                             caption="📋 *PDF 2 — Full Answer Key*", parse_mode=ParseMode.MARKDOWN)
        os.remove(pfile2)
    except Exception as e:
        await _safe_send(bot.send_message, chat_id=d["chat_id"], text=f"⚠️ PDF 2 error: {e}")
    board = _filter_board("alltime")
    rank = next((i+1 for i, e in enumerate(board) if e["uid"]==uid), None)
    if rank:
        await _safe_send(bot.send_message, chat_id=d["chat_id"],
                         text=f"🏆 You're ranked *#{rank}* on the all-time leaderboard!",
                         parse_mode=ParseMode.MARKDOWN)
    user_data_store.pop(uid, None)

# ══════════════════════════════════════════════════════════════════════════════
#  POLL ANSWER HANDLER — CHANGE 3: auto-add participants who answer polls
# ══════════════════════════════════════════════════════════════════════════════
async def on_poll_answer(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ans = update.poll_answer
    if not ans.option_ids: return
    responder_uid = ans.user.id
    sel           = ans.option_ids[0]
    poll_id_str   = str(ans.poll_id)

    # Battle poll?
    battle_key = personal_poll_map.get(poll_id_str, "")
    if isinstance(battle_key, str) and battle_key.startswith("battle_"):
        parts = battle_key.split("_")
        if len(parts) >= 3:
            bid = parts[1]; uid2 = int(parts[2])
            b   = active_battles.get(bid)
            if b and uid2 == responder_uid:
                q_idx = max(0, b["current_q"] - 1)
                is_p1 = (responder_uid == b["p1_uid"])
                q_obj = b["questions"][min(q_idx, len(b["questions"])-1)]
                is_correct = (sel == q_obj["answer"])
                if is_p1:
                    b["p1_answers"][q_idx] = sel
                    if is_correct: b["p1_correct"] += 1; b["p1_score"] += 1
                else:
                    b["p2_answers"][q_idx] = sel
                    if is_correct: b["p2_correct"] += 1; b["p2_score"] += 1
                personal_poll_map.pop(poll_id_str, None)
                if q_idx in b["p1_answers"] and q_idx in b["p2_answers"]:
                    b["current_q"] = q_idx + 1
                    if b["current_q"] >= len(b["questions"]): await _finish_battle(bid, ctx.bot)
                    else:
                        await asyncio.sleep(1)
                        await _send_battle_question(bid, ctx.bot)
        return

    # Group quiz?
    for chat_id, session in list(group_sessions.items()):
        if session.get("current_poll") != poll_id_str: continue
        # CHANGE 3: Auto-add participant if they answered but weren't registered
        if responder_uid not in session["participants"]:
            responder_name = (ans.user.first_name or f"User{responder_uid}")
            session["participants"][responder_uid] = _new_participant(responder_name)
            print(f"[GroupQuiz] Auto-added participant {responder_name} (uid={responder_uid})")
        if responder_uid in session["answered_current"]: return
        q_idx = session["current_q"]
        q_obj = session["questions"][q_idx]
        cm    = session.get("correct_marks", 1.0)
        nm    = session.get("neg_marks",     0.25)
        p     = session["participants"][responder_uid]
        is_correct = (sel == q_obj["answer"])
        p["answers"].append({
            "question": q_obj["question"], "options": q_obj.get("options",[]),
            "user_answer": q_obj["options"][sel],
            "correct_answer": q_obj["options"][q_obj["answer"]],
            "result": "Correct" if is_correct else "Wrong",
            "difficulty": q_obj.get("difficulty","medium"),
        })
        if is_correct: p["score"] += cm; p["correct"] += 1
        else:          p["score"] -= nm; p["wrong"]   += 1
        session["answered_current"].add(responder_uid)
        p["answered_qs"].add(q_idx)
        if not session.get("q_time_secs", 0):
            if len(session["answered_current"]) >= len(session["participants"]):
                old_task = gq_timer.pop(chat_id, None)
                if old_task and not old_task.done(): old_task.cancel()
                session["current_q"] = q_idx + 1; session["current_poll"] = None
                if session["current_q"] >= len(session["questions"]):
                    await _do_end_group_quiz(chat_id, ctx.bot)
                else:
                    await asyncio.sleep(1)
                    await _send_group_question(chat_id, ctx.bot)
        return

    # Personal quiz?
    uid = personal_poll_map.get(poll_id_str)
    if uid is None: uid = responder_uid if responder_uid in user_data_store else None
    if uid is None: return
    if uid != responder_uid: return
    d = user_data_store.get(uid)
    if not d: return
    cur_idx = d["current"]
    q       = d["questions"][cur_idx]
    cm      = d.get("correct_marks",1.0); nm = d.get("neg_marks",0.25)
    qsecs   = d.get("q_time_secs",0)
    is_correct = (sel == q["answer"])
    d["answers"].append({
        "_q_idx": cur_idx, "question": q["question"], "options": q.get("options",[]),
        "user_answer": q["options"][sel], "correct_answer": q["options"][q["answer"]],
        "result": "Correct" if is_correct else "Wrong",
        "difficulty": q.get("difficulty","medium"),
    })
    if is_correct: d["score"] += cm; d["correct"] += 1
    else:          d["score"] -= nm; d["wrong"]   += 1
    if qsecs:
        d["answered_current_q"] = True
        personal_poll_map.pop(poll_id_str, None)
    else:
        personal_poll_map.pop(poll_id_str, None)
        old = pq_timers.pop(uid, None)
        if old and not old.done(): old.cancel()
        d["current"] += 1
        if d["current"] >= len(d["questions"]): await _finish_personal_quiz(uid, d, ctx.bot)
        else: await _send_pq(uid, ctx.bot)

# ══════════════════════════════════════════════════════════════════════════════
#  GLOBAL TEXT DISPATCHER
# ══════════════════════════════════════════════════════════════════════════════
async def _dispatch_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if ctx.user_data.get("awaiting_custom_marks"):
        parts = update.message.text.strip().split()
        try:
            cm = float(parts[0]); nm = float(parts[1]) if len(parts) > 1 else 0.0
        except:
            await update.message.reply_text("⚠️ Send like: `1 0.25`", parse_mode=ParseMode.MARKDOWN); return
        ctx.user_data.pop("awaiting_custom_marks", None)
        pq = ctx.user_data.get("pending_quiz", {})
        if not pq: await update.message.reply_text("⚠️ Session expired."); return
        pq["cm"] = cm; pq["nm"] = nm; ctx.user_data["pending_quiz"] = pq
        await update.message.reply_text(
            f"✅ *+{cm} / -{nm}*\n\n📋 *{pq.get('title','Quiz')}* — {len(pq['qs'])} questions\n\n*How to start?*",
            parse_mode=ParseMode.MARKDOWN, reply_markup=launch_keyboard())

# ══════════════════════════════════════════════════════════════════════════════
#  PDF HELPERS  (unchanged from v25)
# ══════════════════════════════════════════════════════════════════════════════
def _reg_fonts():
    for name, path in [("EN",FONT_EN),("HI",FONT_HI),("BD",FONT_BD)]:
        try: pdfmetrics.registerFont(TTFont(name, path))
        except: pass

def _is_dev(ch):
    try: return unicodedata.name(ch,"").startswith("DEVANAGARI")
    except: return False

def _runs(text):
    if not text: return []
    res, cf, cur = [], ("HI" if _is_dev(text[0]) else "EN"), ""
    for ch in text:
        f = "HI" if _is_dev(ch) else "EN"
        if f == cf: cur += ch
        else:
            if cur: res.append((cf, cur))
            cf, cur = f, ch
    if cur: res.append((cf, cur))
    return res

def _tw(pdf, text, sz): return sum(pdf.stringWidth(r,f,sz) for f,r in _runs(text))

def _dm(pdf, x, y, text, sz=12, center=False, bold=False):
    if not text: return x
    fm = {"EN":"BD" if bold else "EN","HI":"HI"}; rs = _runs(text)
    if center:
        tot = sum(pdf.stringWidth(r,fm[f],sz) for f,r in rs); cx = x-tot/2
        for f,r in rs:
            pdf.setFont(fm[f],sz); pdf.drawString(cx,y,r); cx += pdf.stringWidth(r,fm[f],sz)
        return cx
    cx = x
    for f,r in rs:
        pdf.setFont(fm[f],sz); pdf.drawString(cx,y,r); cx += pdf.stringWidth(r,fm[f],sz)
    return cx

def _wrap(pdf, text, sz, mw, bold=False):
    fm = {"EN":"BD" if bold else "EN","HI":"HI"}
    words = text.split(" "); lines, cur = [], ""
    for w in words:
        test = (cur+" "+w).strip()
        wt = sum(pdf.stringWidth(r,fm[f],sz) for f,r in _runs(test))
        if wt <= mw: cur = test
        else:
            if cur: lines.append(cur); cur = w
    if cur: lines.append(cur)
    return lines or [""]

def _gr(pdf, x, y, w, h, c1, c2, steps=20):
    for i in range(steps):
        t = i/steps
        pdf.setFillColorRGB(c1.red+(c2.red-c1.red)*t,
                             c1.green+(c2.green-c1.green)*t,
                             c1.blue+(c2.blue-c1.blue)*t)
        sh = h/steps; pdf.rect(x,y+i*sh,w,sh+0.5,stroke=0,fill=1)

def _draw_branding(pdf, W):
    pdf.setStrokeColor(colors.HexColor("#1565c0")); pdf.setLineWidth(0.5)
    pdf.line(30, 48, W-30, 48)
    pdf.setFillColor(colors.HexColor("#283593"))
    _dm(pdf, W/2, 35, PDF_BRANDING_LINE1, sz=7, center=True, bold=True)
    pdf.setFillColor(colors.HexColor("#1565c0"))
    _dm(pdf, W/2, 22, PDF_BRANDING_LINE2, sz=7, center=True)

DIFF_COLORS = {
    "easy":   colors.HexColor("#e8f5e9"),
    "medium": colors.HexColor("#fff8e1"),
    "hard":   colors.HexColor("#fce4ec"),
}
DIFF_BORDER = {
    "easy":   colors.HexColor("#43a047"),
    "medium": colors.HexColor("#f9a825"),
    "hard":   colors.HexColor("#e53935"),
}

async def create_pdf(bot, name, score, correct, wrong, total, answers, cm, neg):
    _reg_fonts()
    pct = (correct/total*100) if total else 0; passed = pct >= 50
    fname = tempfile.mktemp(suffix=".pdf"); pdf = rl_canvas.Canvas(fname, pagesize=A4)
    W, H = PAGE_W, PAGE_H; m = 40
    _gr(pdf,0,H/2,W,H/2,colors.HexColor("#1a237e"),colors.HexColor("#283593"))
    _gr(pdf,0,0,W,H/2,colors.HexColor("#283593"),colors.HexColor("#1565c0"))
    pdf.saveState(); pdf.setFillColorRGB(1,1,1,0.05); pdf.setFont("BD",80)
    pdf.translate(W/2,H/2); pdf.rotate(35); pdf.drawCentredString(0,0,"JYOTIJAISVIKASH")
    pdf.restoreState(); pdf.setFillColorRGB(1,1,1)
    _dm(pdf,W/2,H-120,"JYOTIJAISVIKASH Railway Quiz",24,center=True,bold=True)
    _dm(pdf,W/2,H-150,"Result Report",16,center=True)
    cy = H/2+20; pdf.setFillColorRGB(1,1,1,0.12)
    pdf.roundRect(m,cy,W-2*m,180,12,stroke=0,fill=1); pdf.setFillColorRGB(1,1,1)
    _dm(pdf,W/2,cy+150,name,20,center=True,bold=True)
    cp = colors.HexColor("#69f0ae") if passed else colors.HexColor("#ff5252")
    pdf.setFillColor(cp); _dm(pdf,W/2,cy+115,"PASS" if passed else "FAIL",22,center=True,bold=True)
    pdf.setFillColorRGB(1,1,1)
    _dm(pdf,W/2,cy+82,f"Score: {score:.2f}/{total}  ({pct:.1f}%)",14,center=True)
    _dm(pdf,W/2,cy+58,f"Correct:{correct}  Wrong:{wrong}  Missed:{total-correct-wrong}",12,center=True)
    _dm(pdf,W/2,cy+36,f"Marking: +{cm} correct  /  -{neg} wrong",11,center=True)
    _dm(pdf,W/2,cy+14,f"Date: {datetime.date.today()}",10,center=True)
    bx,by,bw,bh = m,H/2-40,W-2*m,18
    pdf.setFillColorRGB(1,1,1,0.2); pdf.roundRect(bx,by,bw,bh,6,stroke=0,fill=1)
    if total:
        fw = bw*(correct/total); pdf.setFillColor(cp)
        pdf.roundRect(bx,by,fw,bh,6,stroke=0,fill=1)
    pdf.setFillColorRGB(1,1,1); _dm(pdf,W/2,by+4,f"{pct:.1f}% accuracy",9,center=True)
    _draw_branding(pdf, W); pdf.showPage()
    _reg_fonts()
    def _new_review_page():
        pdf.setFillColor(colors.HexColor("#f5f5f5")); pdf.rect(0,0,W,H,stroke=0,fill=1)
        _gr(pdf,0,H-55,W,55,colors.HexColor("#1a237e"),colors.HexColor("#1565c0"))
        pdf.setFillColorRGB(1,1,1)
        _dm(pdf,W/2,H-35,f"Quiz Review — {name}",13,center=True,bold=True)
        return H - 75
    cy2 = _new_review_page()
    for qi, ans in enumerate(answers, 1):
        ok   = ans["result"] == "Correct"; to = ans["result"] == "Timed Out"
        diff = ans.get("difficulty","medium")
        cc   = (colors.HexColor("#e8f5e9") if ok else colors.HexColor("#fff3e0") if to
                else DIFF_COLORS.get(diff, colors.HexColor("#ffebee")))
        bc   = (colors.HexColor("#43a047") if ok else colors.HexColor("#ff8f00") if to
                else DIFF_BORDER.get(diff, colors.HexColor("#e53935")))
        ql = _wrap(pdf, ans["question"], 10, W-2*m-24)
        ch = max(8 + len(ql)*12 + 28, 65)
        if cy2 - ch < 60:
            _draw_branding(pdf, W); pdf.showPage(); cy2 = _new_review_page()
        pdf.setFillColor(cc); pdf.roundRect(m, cy2-ch, W-2*m, ch, 6, stroke=0, fill=1)
        pdf.setStrokeColor(bc); pdf.setLineWidth(2)
        pdf.roundRect(m, cy2-ch, W-2*m, ch, 6, stroke=1, fill=0)
        pdf.setFillColor(bc); pdf.circle(m+14, cy2-12, 10, stroke=0, fill=1)
        pdf.setFillColorRGB(1,1,1); pdf.setFont("BD",8)
        pdf.drawCentredString(m+14, cy2-15, f"Q{qi}")
        bt = "✓" if ok else ("⏰" if to else "✗")
        diff_label = {"easy":"E","medium":"M","hard":"H"}.get(diff,"")
        badge_text = f"{bt} {diff_label}"
        pdf.setFillColor(bc); pdf.roundRect(W-m-24, cy2-20, 22, 13, 3, stroke=0, fill=1)
        pdf.setFillColorRGB(1,1,1); pdf.setFont("BD",8); pdf.drawCentredString(W-m-13, cy2-14, badge_text)
        pdf.setFillColor(colors.HexColor("#212121"))
        tx, ty = m+28, cy2-11
        for line in ql: _dm(pdf, tx, ty, line, 10); ty -= 12
        ay = cy2 - ch + 12
        pdf.setFillColor(colors.HexColor("#b71c1c"))
        _dm(pdf, m+8, ay+13, f"Your:    {ans.get('user_answer','?')[:55]}", 9)
        pdf.setFillColor(colors.HexColor("#1b5e20"))
        _dm(pdf, m+8, ay,    f"Correct: {ans.get('correct_answer','?')[:55]}", 9)
        cy2 -= ch + 8
    _draw_branding(pdf, W); pdf.showPage()
    pdf.save(); return fname

async def create_pdf_answer_key(bot, name, questions, cm, neg):
    _reg_fonts()
    fname = tempfile.mktemp(suffix=".pdf")
    pdf   = rl_canvas.Canvas(fname, pagesize=A4)
    W, H  = PAGE_W, PAGE_H; m = 40
    _gr(pdf, 0, H/2, W, H/2, colors.HexColor("#1a237e"), colors.HexColor("#283593"))
    _gr(pdf, 0, 0,   W, H/2, colors.HexColor("#283593"), colors.HexColor("#1565c0"))
    pdf.saveState(); pdf.setFillColorRGB(1,1,1,0.05); pdf.setFont("BD",80)
    pdf.translate(W/2,H/2); pdf.rotate(35); pdf.drawCentredString(0,0,"ANSWER KEY")
    pdf.restoreState(); pdf.setFillColorRGB(1,1,1)
    _dm(pdf,W/2,H-120,"JYOTIJAISVIKASH Railway Quiz",24,center=True,bold=True)
    _dm(pdf,W/2,H-150,"Full Answer Key",16,center=True)
    cy = H/2+20; pdf.setFillColorRGB(1,1,1,0.12)
    pdf.roundRect(m,cy,W-2*m,130,12,stroke=0,fill=1); pdf.setFillColorRGB(1,1,1)
    _dm(pdf,W/2,cy+100,name,18,center=True,bold=True)
    _dm(pdf,W/2,cy+74, f"Total Questions: {len(questions)}",14,center=True)
    _dm(pdf,W/2,cy+52, f"Marking: +{cm} correct  /  -{neg} wrong",11,center=True)
    _dm(pdf,W/2,cy+30, f"Date: {datetime.date.today()}",10,center=True)
    _draw_branding(pdf, W); pdf.showPage()
    _reg_fonts(); opt_labels = ["A","B","C","D"]
    def _new_ak_page():
        pdf.setFillColor(colors.HexColor("#f5f5f5")); pdf.rect(0,0,W,H,stroke=0,fill=1)
        _gr(pdf,0,H-55,W,55,colors.HexColor("#1a237e"),colors.HexColor("#1565c0"))
        pdf.setFillColorRGB(1,1,1)
        _dm(pdf,W/2,H-35,f"Answer Key — {name}",13,center=True,bold=True)
        return H-75
    cy2 = _new_ak_page()
    for qi, q_obj in enumerate(questions, 1):
        q_text  = q_obj.get("question",""); options = q_obj.get("options",[]); ans_idx = q_obj.get("answer",0)
        diff    = q_obj.get("difficulty","medium")
        q_lines = _wrap(pdf, q_text, 10, W-2*m-24)
        ch      = max(10 + len(q_lines)*12 + len(options)*13 + 10, 60)
        if cy2 - ch < 60:
            _draw_branding(pdf, W); pdf.showPage(); cy2 = _new_ak_page()
        bg_color = DIFF_COLORS.get(diff, colors.HexColor("#e3f2fd"))
        border_c = DIFF_BORDER.get(diff, colors.HexColor("#1565c0"))
        pdf.setFillColor(bg_color)
        pdf.roundRect(m, cy2-ch, W-2*m, ch, 6, stroke=0, fill=1)
        pdf.setStrokeColor(border_c); pdf.setLineWidth(1.5)
        pdf.roundRect(m, cy2-ch, W-2*m, ch, 6, stroke=1, fill=0)
        pdf.setFillColor(border_c)
        pdf.circle(m+14, cy2-12, 10, stroke=0, fill=1)
        pdf.setFillColorRGB(1,1,1); pdf.setFont("BD",8)
        pdf.drawCentredString(m+14, cy2-15, f"Q{qi}")
        cl = opt_labels[ans_idx] if ans_idx < 4 else "?"
        diff_badge = {"easy":"E","medium":"M","hard":"H"}.get(diff,"")
        bt = f"{cl} {diff_badge}"
        pdf.setFillColor(colors.HexColor("#43a047"))
        pdf.roundRect(W-m-28, cy2-20, 26, 13, 3, stroke=0, fill=1)
        pdf.setFillColorRGB(1,1,1); pdf.setFont("BD",8)
        pdf.drawCentredString(W-m-15, cy2-14, bt)
        pdf.setFillColor(colors.HexColor("#212121"))
        tx, ty = m+28, cy2-11
        for line in q_lines: _dm(pdf, tx, ty, line, 10); ty -= 12
        for oi, opt in enumerate(options[:4]):
            label = opt_labels[oi]; is_c = (oi == ans_idx); oy = ty - 3
            if is_c:
                pdf.setFillColor(colors.HexColor("#43a047"))
                pdf.roundRect(m+6, oy-10, W-2*m-12, 12, 2, stroke=0, fill=1)
                pdf.setFillColorRGB(1,1,1)
                _dm(pdf, m+10, oy-8, f"✓ {label}) {opt[:72]}", 9, bold=True)
            else:
                pdf.setFillColor(colors.HexColor("#546e7a"))
                _dm(pdf, m+10, oy-8, f"   {label}) {opt[:72]}", 9)
            ty -= 13
        cy2 -= ch + 8
    _draw_branding(pdf, W); pdf.showPage()
    pdf.save(); return fname

# ══════════════════════════════════════════════════════════════════════════════
#  post_init & main
# ══════════════════════════════════════════════════════════════════════════════
async def post_init(app):
    await app.bot.set_my_commands([
        BotCommand("start",         "Main menu"),
        BotCommand("enterkey",      "Enter access key to use bot"),
        BotCommand("myaccess",      "Check your access status"),
        BotCommand("quiz",          "Start shared quiz"),
        BotCommand("myquiz",        "Start your personal quiz"),
        BotCommand("mybank",        "Browse & start topics"),
        BotCommand("addcontent",    "Add questions to a topic"),
        BotCommand("addmanual",     "Add question manually"),
        BotCommand("myquestions",   "View your question bank"),
        BotCommand("searchq",       "Search topic banks by keyword"),
        BotCommand("mystats",       "Your performance dashboard"),
        BotCommand("weakareas",     "Analyze your weak topics"),
        BotCommand("aigenerate",    "AI generates MCQs (Claude AI)"),
        BotCommand("battle",        "1v1 quiz battle (DM only)"),
        BotCommand("clearmine",     "Clear your question bank"),
        BotCommand("sharequiz",     "Share quiz link"),
        BotCommand("groupquiz",     "Start quiz in group"),
        BotCommand("joinquiz",      "Join group quiz"),
        BotCommand("endquiz",       "End group quiz"),
        BotCommand("leaderboard",   "View leaderboard"),
        BotCommand("genkey",        "Admin: generate access key"),
        BotCommand("listkeys",      "Admin: list all keys"),
        BotCommand("listusers",     "Admin: list users with access"),
        BotCommand("skip",          "Skip optional step"),
        BotCommand("cancel",        "Cancel current operation"),
    ])

async def cmd_skip_inline(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    pass

def main():
    print("START")
    # _reg_fonts()
    _init_access_db()
    print("AFTER DB")
    app = Application.builder().token(TOKEN).post_init(post_init).build()

    ac_conv = ConversationHandler(
        entry_points=[CommandHandler("addcontent", ac_start),
                      CallbackQueryHandler(ac_start, pattern="^menu_create$")],
        states={
            AC_TOPIC_NEW:  [CallbackQueryHandler(ac_topic_selected, pattern="^actopic_"),
                            MessageHandler(filters.TEXT & ~filters.COMMAND, ac_new_topic_name)],
            AC_TOPIC_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, ac_new_topic_name)],
            CONTENT_WAIT:  [MessageHandler(filters.PHOTO, ac_receive),
                            MessageHandler(filters.Document.ALL, ac_receive),
                            MessageHandler(filters.TEXT & ~filters.COMMAND, ac_receive)],
            PASTE_WAIT:    [MessageHandler(filters.TEXT & ~filters.COMMAND, ac_paste_receive)],
            REVIEW_WAIT:   [CallbackQueryHandler(ac_review_callback)],
        },
        fallbacks=[CommandHandler("cancel", ac_cancel)],
        per_message=False, allow_reentry=True)

    sq_conv = ConversationHandler(
        entry_points=[CommandHandler("myquiz", sq_entry),
                      CallbackQueryHandler(sq_entry, pattern="^menu_myquiz$")],
        states={
            SQ_TOPIC: [CallbackQueryHandler(sq_topic_picked, pattern="^sq_pick_"),
                       CallbackQueryHandler(sq_cancel,       pattern="^sq_cancel$")],
            SQ_TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, sq_title_received),
                       CommandHandler("skip", sq_skip_title)],
            SQ_DESC:  [MessageHandler(filters.TEXT & ~filters.COMMAND, sq_desc_received),
                       CommandHandler("skip", sq_skip_desc)],
            SQ_TIME:  [MessageHandler(filters.TEXT & ~filters.COMMAND, sq_time_received),
                       CommandHandler("skip", sq_skip_time)],
        },
        fallbacks=[CommandHandler("cancel", sq_cancel)],
        per_message=False, allow_reentry=True)

    pm_conv = ConversationHandler(
        entry_points=[CommandHandler("addmanual", pm_start)],
        states={
            PM_QUESTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, pm_question)],
            PM_PHOTO:    [MessageHandler(filters.PHOTO, pm_photo),
                         CommandHandler("skip", pm_skip_photo)],
            PM_OPT_A:   [MessageHandler(filters.TEXT & ~filters.COMMAND, pm_opt_a)],
            PM_OPT_B:   [MessageHandler(filters.TEXT & ~filters.COMMAND, pm_opt_b)],
            PM_OPT_C:   [MessageHandler(filters.TEXT & ~filters.COMMAND, pm_opt_c)],
            PM_OPT_D:   [MessageHandler(filters.TEXT & ~filters.COMMAND, pm_opt_d)],
            PM_ANSWER:  [CallbackQueryHandler(pm_answer, pattern="^pans_")],
        },
        fallbacks=[CommandHandler("cancel", pm_cancel)],
        per_message=False, allow_reentry=True)

    aq_conv = ConversationHandler(
        entry_points=[CommandHandler("addquestion", aq_start)],
        states={
            ASK_QUESTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, aq_question)],
            ASK_PHOTO:    [MessageHandler(filters.PHOTO, aq_photo),
                          CommandHandler("skip", aq_skip_photo)],
            ASK_OPT_A:   [MessageHandler(filters.TEXT & ~filters.COMMAND, aq_opt_a)],
            ASK_OPT_B:   [MessageHandler(filters.TEXT & ~filters.COMMAND, aq_opt_b)],
            ASK_OPT_C:   [MessageHandler(filters.TEXT & ~filters.COMMAND, aq_opt_c)],
            ASK_OPT_D:   [MessageHandler(filters.TEXT & ~filters.COMMAND, aq_opt_d)],
            ASK_ANSWER:  [CallbackQueryHandler(aq_answer, pattern="^ans_")],
        },
        fallbacks=[CommandHandler("cancel", aq_cancel)],
        per_message=False, allow_reentry=True)

    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, _dispatch_text), group=-1)

    app.add_handler(CommandHandler("start",        cmd_start_deeplink))
    app.add_handler(CommandHandler("enterkey",     cmd_enterkey))
    app.add_handler(CommandHandler("myaccess",     cmd_myaccess))
    app.add_handler(CommandHandler("genkey",       cmd_genkey))
    app.add_handler(CommandHandler("listkeys",     cmd_listkeys))
    app.add_handler(CommandHandler("listusers",    cmd_listusers))
    app.add_handler(CommandHandler("deletekey",    cmd_deletekey))
    app.add_handler(CommandHandler("revokeuser",   cmd_revokeuser))
    app.add_handler(CommandHandler("searchq",      cmd_search_q))
    app.add_handler(CommandHandler("mybank",       cmd_my_bank))
    app.add_handler(CommandHandler("mystats",      cmd_mystats))
    app.add_handler(CommandHandler("weakareas",    cmd_weakareas))
    app.add_handler(CommandHandler("aigenerate",   cmd_aigenerate))
    app.add_handler(CommandHandler("battle",       cmd_battle))

    app.add_handler(sq_conv); app.add_handler(ac_conv)
    app.add_handler(pm_conv); app.add_handler(aq_conv)

    app.add_handler(CommandHandler("quiz",          cmd_quiz))
    app.add_handler(CommandHandler("myquestions",   cmd_my_questions))
    app.add_handler(CommandHandler("clearmine",     cmd_clear_mine))
    app.add_handler(CommandHandler("sharequiz",     cmd_share_quiz))
    app.add_handler(CommandHandler("groupquiz",     cmd_group_quiz))
    app.add_handler(CommandHandler("joinquiz",      cmd_join_quiz))
    app.add_handler(CommandHandler("endquiz",       cmd_end_quiz))
    app.add_handler(CommandHandler("leaderboard",   cmd_leaderboard))
    app.add_handler(CommandHandler("listquestions", cmd_list))
    app.add_handler(CommandHandler("deletequestion",cmd_delete))
    app.add_handler(CommandHandler("skip",          cmd_skip_inline))

    app.add_handler(PollAnswerHandler(on_poll_answer))

    app.add_handler(CallbackQueryHandler(marks_callback,       pattern="^marks_"))
    app.add_handler(CallbackQueryHandler(launch_callback,      pattern="^launch_"))
    app.add_handler(CallbackQueryHandler(lobby_callback,       pattern="^lobby_"))
    app.add_handler(CallbackQueryHandler(group_topic_callback, pattern="^grpq_"))
    app.add_handler(CallbackQueryHandler(group_marks_callback, pattern="^grpmarks_"))
    app.add_handler(CallbackQueryHandler(menu_callback))

    print("✅ Bot v26 — Anthropic Claude AI | SQLite Key Access | Auto-track group participants")
    app.run_polling(
        drop_pending_updates=True,
        allowed_updates=["message", "callback_query", "poll_answer"])

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        import traceback
        traceback.print_exc()
        input("ERROR - Press Enter")
