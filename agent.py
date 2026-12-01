import asyncio, hashlib, html, logging, operator, os, random, re, secrets, sys
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from logging.handlers import RotatingFileHandler
from typing import Annotated, Any, Awaitable, Callable, Dict, Optional, TypedDict

import aiosqlite, httpx
from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, Message, ReplyKeyboardMarkup, TelegramObject
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from bs4 import BeautifulSoup
from docx import Document
from dotenv import load_dotenv
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field
from pypdf import PdfReader
from search_logger import log_search_operation

os.makedirs("data/resumes", exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[RotatingFileHandler("data/security_audit.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8"), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("tg_job_agent")

load_dotenv()
BOT_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
ADMIN_ID = int(os.getenv("TELEGRAM_CHAT_ID") or 0)
ADMIN_PIN = (os.getenv("ADMIN_PIN") or "").strip()
LOCAL_BASE_URL = (os.getenv("OPENAI_BASE_URL") or "http://localhost:11434/v1").strip()
LOCAL_API_KEY = (os.getenv("OPENAI_API_KEY") or "ollama").strip()
LOCAL_MODEL = (os.getenv("LLM_MODEL") or "qwen2.5:14b").strip()
DEFAULT_CLOUD_URL = (os.getenv("CLOUD_BASE_URL") or "https://openai.com").strip()
DEFAULT_CLOUD_KEY = (os.getenv("CLOUD_API_KEY") or "").strip()
DEFAULT_CLOUD_MODEL = (os.getenv("CLOUD_LLM_MODEL") or "gpt-4o-mini").strip()
DB_PATH = "data/job_agent.db"

def validate_env_secrets():
    if not BOT_TOKEN or ":" not in BOT_TOKEN or ADMIN_ID <= 0:
        log.critical("Не заданы TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID в файле .env.")
        sys.exit(1)
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_RESUME_CHARS = 15000
ALLOWED_MIMES = {".pdf": "application/pdf", ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document", ".txt": "text/plain"}
CHANNEL_RE = re.compile(r"^(@[a-zA-Z0-9_]{4,32}|https?://t\.me/(?:s/)?[a-zA-Z0-9_]{4,32})/?$")
AUTHENTICATED_ADMINS: set[int] = set()

class ContactType(str, Enum):
    TG_USER = "tg_user"
    URL = "url"
    EMAIL = "email"
    NONE = "none"

class PostData(BaseModel):
    channel_slug: str
    message_id: int
    text: str
    post_url: str
    @property
    def uid(self) -> str:
        return f"{self.channel_slug}:{self.message_id}"

class StructuredResume(BaseModel):
    desired_role_and_terms: str = Field(description="1. ЖЕЛАЕМАЯ ДОЛЖНОСТЬ И УСЛОВИЯ")
    latest_job_no_achievements: str = Field(description="Самое свежее место работы: ТОЛЬКО компания, период, должность, зона ответственности и повседневные обязанности. СТРОГО ИСКЛЮЧИТЬ блок 'Ключевые достижения' и результаты.")
    experience_13_years: str = Field(description="2. ОПЫТ РАБОТЫ за последние 13 лет полностью (Место работы, период, должность, обязанности и достижения)")
    skills_and_competencies: str = Field(description="3. КЛЮЧЕВЫЕ НАВЫКИ И КОМПЕТЕНЦИИ")
    education_and_courses: str = Field(description="4. ОБРАЗОВАНИЕ И КУРСЫ")
    about_and_recommendations: str = Field(description="5. О СЕБЕ И РЕКОМЕНДАЦИИ")

class TargetedKeywords(BaseModel):
    keywords: list[str] = Field(description="Список из 8-12 ключевых слов или коротких фраз для поиска вакансий")
class VacancyEval(BaseModel):
    is_vacancy: bool = Field(description="True если в посте ищут специалиста, руководителя, лида или консультанта; False только для рекламы курсов, новостей и чужих резюме")
    role_score: int = Field(ge=1, le=10, description="Оценка совпадения уровня роли и грейда (1-10)")
    skills_score: int = Field(ge=1, le=10, description="Оценка совпадения управленческих и профильных компетенций (1-10)")
    terms_score: int = Field(ge=1, le=10, description="Оценка совпадения условий работы и домена (1-10)")
    title: str = Field(description="Название позиции из поста")
    company: str = Field(description="Название компании или 'Не указана'")
    contact_type: str = Field(description="Строго одно из значений: tg_user, url, email, none")
    contact_value: str = Field(description="@username, URL-ссылка, email или пустая строка")
    reason: str = Field(description="Краткое обоснование оценки на русском (1-2 предложения)")
def normalize_channel_slug(raw: str) -> str:
    return re.sub(r"^https?://t\.me/(?:s/)?", "", raw.strip().rstrip("/")).lstrip("@")

def parse_channel_list(raw_text: str) -> list[str]:
    res = []
    for tok in re.split(r"[\s,;]+", raw_text.strip()):
        if tok and CHANNEL_RE.match(tok):
            s = normalize_channel_slug(tok)
            if s and s not in res:
                res.append(s)
    return res

def verify_file_signature(path: str, ext: str) -> bool:
    with open(path, "rb") as f:
        h = f.read(8)
    return h.startswith(b"%PDF-") if ext == ".pdf" else (h.startswith(b"PK\x03\x04") if ext == ".docx" else (b"\x00" not in h))

def extract_text_safe(path: str, ext: str, limit: int = MAX_RESUME_CHARS) -> str:
    if not verify_file_signature(path, ext):
        raise ValueError("Сигнатура файла не соответствует формату.")
    if ext == ".pdf":
        text = "\n".join(p.extract_text() or "" for p in PdfReader(path).pages)
    elif ext == ".docx":
        text = "\n".join(p.text for p in Document(path).paragraphs if p.text.strip())
    else:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    clean = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text).strip()
    if not clean:
        raise ValueError("Файл пуст.")
    return clean[:limit]

def text_hash(text: str) -> str:
    return hashlib.sha256(re.sub(r"[^a-zа-я0-9]", "", re.sub(r"https?://\S+", "", text.lower())).encode("utf-8")).hexdigest()

async def get_db():
    db = await aiosqlite.connect(DB_PATH)
    await db.execute("PRAGMA journal_mode=WAL;")
    await db.execute("PRAGMA foreign_keys=ON;")
    db.row_factory = aiosqlite.Row
    return db

async def ensure_user_profile(db, user_id: int, role: str):
    default_mode = "local" if role == "admin" else "cloud"
    await db.execute(
        "INSERT OR IGNORE INTO profile (user_id, raw_resume, modified_resume, file_path, tpl, min_score, search_depth_days, mod_llm_mode, custom_cloud_url, custom_cloud_key, custom_cloud_model, stop_words) VALUES (?, '', '', NULL, 'Здравствуйте! Заинтересовала вакансия {title} в компании {company}. Буду рад обсудить детали.', 7, 7, ?, NULL, NULL, NULL, '')",
        (user_id, default_mode),
    )

async def init_db():
    db = await get_db()
    try:
        await db.execute("CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, public_uid TEXT UNIQUE NOT NULL, username TEXT, role TEXT DEFAULT 'user', is_active INTEGER DEFAULT 1, channel_limit INTEGER DEFAULT NULL, created_at TEXT)")
        await db.execute("CREATE TABLE IF NOT EXISTS invites (code TEXT PRIMARY KEY, created_at TEXT, used_by INTEGER DEFAULT NULL, used_at TEXT DEFAULT NULL)")
        await db.execute("CREATE TABLE IF NOT EXISTS profile (user_id INTEGER PRIMARY KEY, raw_resume TEXT DEFAULT '', modified_resume TEXT DEFAULT '', file_path TEXT, tpl TEXT, min_score INTEGER DEFAULT 7, search_depth_days INTEGER DEFAULT 7, mod_llm_mode TEXT DEFAULT 'cloud', custom_cloud_url TEXT, custom_cloud_key TEXT, custom_cloud_model TEXT, stop_words TEXT DEFAULT '')")
        p_cols = [r["name"] for r in await (await db.execute("PRAGMA table_info(profile)")).fetchall()]
        if "stop_words" not in p_cols:
            await db.execute("ALTER TABLE profile ADD COLUMN stop_words TEXT DEFAULT ''")
        await db.execute("CREATE TABLE IF NOT EXISTS keyword_sets (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, name TEXT NOT NULL, keywords TEXT NOT NULL, is_active INTEGER DEFAULT 1, UNIQUE(user_id, name))")
        await db.execute("CREATE TABLE IF NOT EXISTS channels (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, slug TEXT NOT NULL, title TEXT, is_active INTEGER DEFAULT 1, last_id INTEGER DEFAULT 0)")
        await db.execute("CREATE TABLE IF NOT EXISTS user_channel_state (user_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, last_id INTEGER DEFAULT 0, PRIMARY KEY(user_id, channel_id))")
        await db.execute("DELETE FROM channels WHERE id NOT IN (SELECT MIN(id) FROM channels GROUP BY slug)")
        await db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_channels_global_slug ON channels(slug)")
        await db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_ucs_user_chan ON user_channel_state(user_id, channel_id)")
        await db.execute("UPDATE user_channel_state SET is_active = 1 WHERE is_active IS NULL")
        await db.execute("INSERT OR IGNORE INTO user_channel_state (user_id, channel_id, last_id) SELECT user_id, id, last_id FROM channels")
        ucs_cols = [r["name"] for r in await (await db.execute("PRAGMA table_info(user_channel_state)")).fetchall()]
        if "is_active" not in ucs_cols:
            await db.execute("ALTER TABLE user_channel_state ADD COLUMN is_active INTEGER DEFAULT 1")
            await db.execute("UPDATE user_channel_state SET is_active = COALESCE((SELECT c.is_active FROM channels c WHERE c.id = user_channel_state.channel_id), 1)")
        await db.execute("CREATE TABLE IF NOT EXISTS vacancies (user_id INTEGER NOT NULL, uid TEXT NOT NULL, hash TEXT, channel TEXT, url TEXT, title TEXT, company TEXT, c_type TEXT, c_val TEXT, score INTEGER, reason TEXT, letter TEXT, status TEXT, csrf_token TEXT, created TEXT, PRIMARY KEY(user_id, uid))")
        await db.execute("INSERT OR IGNORE INTO users (user_id, public_uid, username, role, is_active, channel_limit, created_at) VALUES (?, 'USR-ADMIN1', 'admin', 'admin', 1, NULL, ?)", (ADMIN_ID, datetime.now().isoformat()))
        await ensure_user_profile(db, ADMIN_ID, "admin")
        await db.commit()
    finally:
        await db.close()

async def get_user(user_id: int) -> Optional[dict]:
    db = await get_db()
    try:
        row = await (await db.execute("SELECT * FROM users WHERE user_id=?", (user_id,))).fetchone()
        return dict(row) if row else None
    finally:
        await db.close()

async def get_profile(user_id: int) -> dict:
    db = await get_db()
    try:
        row = await (await db.execute("SELECT * FROM profile WHERE user_id=?", (user_id,))).fetchone()
        return dict(row)
    finally:
        await db.close()

async def get_active_keywords(user_id: int) -> tuple[str, str]:
    db = await get_db()
    try:
        rows = await (await db.execute("SELECT name, keywords FROM keyword_sets WHERE user_id=? AND is_active=1 ORDER BY id", (user_id,))).fetchall()
        if not rows:
            return "не выбраны", ""
        names = ", ".join(r["name"] for r in rows)
        tags = ", ".join(dict.fromkeys(t.strip() for r in rows for t in r["keywords"].split(",") if t.strip()))
        return names, tags
    finally:
        await db.close()

async def fetch_channel_web_posts(slug: str, min_id: int = 0, depth_days: int = 7) -> tuple[Optional[str], list[PostData]]:
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/128.0.0.0 Safari/537.36"}
    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=max(1, depth_days))
    ch_title, posts, seen_ids, before_id = None, [], set(), None
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        for _ in range(10):
            resp = None
            q = f"?before={before_id}" if before_id else ""
            for domain in ("t.me", "telegram.me"):
                try:
                    r = await client.get(f"https://{domain}/s/{slug}{q}", headers=headers)
                    if r.status_code == 200:
                        resp = r
                        break
                except Exception as e:
                    log.warning(f"Сбой {domain}/s/{slug}{q}: {e}")
            if resp is None:
                break
            soup = BeautifulSoup(resp.text, "html.parser")
            if ch_title is None:
                t_el = soup.select_one(".tgme_channel_info_header_title span")
                if not t_el:
                    return None, []
                ch_title = t_el.get_text(strip=True)
            widgets = soup.select(".tgme_widget_message")
            if not widgets:
                break
            min_page_id, reached_cutoff = None, False
            for w in widgets:
                dp_attr = w.get("data-post", "")
                if "/" not in dp_attr:
                    continue
                try:
                    msg_id = int(dp_attr.split("/")[-1])
                except ValueError:
                    continue
                if min_page_id is None or msg_id < min_page_id:
                    min_page_id = msg_id
                t_tag = w.select_one("time[datetime]")
                if t_tag and t_tag.get("datetime"):
                    try:
                        if datetime.fromisoformat(t_tag["datetime"].replace("Z", "+00:00")) < cutoff_dt:
                            reached_cutoff = True
                            continue
                    except ValueError:
                        pass
                if msg_id <= min_id or msg_id in seen_ids:
                    continue
                seen_ids.add(msg_id)
                txt_el = w.select_one(".tgme_widget_message_text")
                if not txt_el:
                    continue
                for br in txt_el.find_all("br"):
                    br.replace_with("\n")
                raw_txt = txt_el.get_text().strip()
                if len(raw_txt) >= 80:
                    posts.append(PostData(channel_slug=slug, message_id=msg_id, text=raw_txt, post_url=f"{'/'.join(['https:/', 't.me', slug, str(msg_id)])}"))
            if reached_cutoff or not min_page_id or min_page_id <= min_id or min_page_id <= 1:
                break
            before_id = min_page_id
            await asyncio.sleep(0.5)
    posts.sort(key=lambda x: x.message_id)
    return ch_title, posts
class MultiUserAuthMiddleware(BaseMiddleware):
    async def __call__(self, handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]], event: TelegramObject, data: Dict[str, Any]) -> Any:
        user = data.get("event_from_user")
        if not user or user.is_bot:
            return None
        db_user = await get_user(user.id)
        if db_user:
            return await handler(event, data) if db_user["is_active"] else None
        msg = getattr(event, "message", None)
        if msg and msg.text:
            return await handler(event, data)
        return None
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
dp.update.outer_middleware(MultiUserAuthMiddleware())

class States(StatesGroup):
    invite = State()
    pin = State()
    resume = State()
    tpl = State()
    ch_add = State()
    ch_bulk = State()
    ch_edit_slug = State()
    kw_create_name = State()
    kw_create_tags = State()
    kw_edit_tags = State()
    score = State()
    depth_days = State()
    depth_weeks = State()
    cloud_url = State()
    cloud_key = State()
    cloud_model = State()
    admin_set_limit = State()
    stop_words_input = State()
    edit_letter = State()

class GraphState(TypedDict):
    user_id: int
    force_recheck: bool
    posts: Annotated[list[PostData], operator.add]
    candidates: list[dict]
    decisions: dict[str, str]
def get_local_llm() -> ChatOpenAI:
    return ChatOpenAI(model=LOCAL_MODEL, base_url=LOCAL_BASE_URL, api_key=LOCAL_API_KEY, temperature=0.1, extra_body={"options": {"num_ctx": 16384}} if "11434" in LOCAL_BASE_URL else None)

async def get_user_llm(user_id: int) -> tuple[ChatOpenAI, str]:
    u = await get_user(user_id)
    p = await get_profile(user_id)
    # 1. Приоритет: персональные настройки пользователя в меню «⚙️ Настройки»
    if p.get("custom_cloud_url") and p.get("custom_cloud_key") and p.get("custom_cloud_model"):
        return ChatOpenAI(
            model=p["custom_cloud_model"],
            base_url=p["custom_cloud_url"],
            api_key=p["custom_cloud_key"],
            temperature=0.1,
        ), f"Своя LLM ({p['custom_cloud_model']})"

    # 2. Локальная Ollama (ТОЛЬКО если у администратора явно выбран режим local)
    if p.get("mod_llm_mode") == "local":
        return get_local_llm(), f"Локальная Ollama ({LOCAL_MODEL})"

    # 3. Системная облачная LLM из .env (без отката на локальную видеокарту!)
    cloud_key = (os.getenv("CLOUD_API_KEY") or DEFAULT_CLOUD_KEY or "").strip()
    cloud_url = (os.getenv("CLOUD_BASE_URL") or DEFAULT_CLOUD_URL or "https://openai.com").strip()
    cloud_model = (os.getenv("CLOUD_LLM_MODEL") or DEFAULT_CLOUD_MODEL or "gpt-4o-mini").strip()

    if not cloud_key:
        raise ValueError(
            "Облачная LLM выбрана, но ключ CLOUD_API_KEY не задан! "
            "Укажите CLOUD_API_KEY в файле .env или заполните «Свой URL / Key / Model» в «⚙️ Настройки»."
        )
    return ChatOpenAI(model=cloud_model, base_url=cloud_url, api_key=cloud_key, temperature=0.1), f"Облачная LLM ({cloud_model})"
modify_prompt = ChatPromptTemplate.from_messages([
    ("system",
     "Структурируй резюме (до 15000 симв.) по полям БЕЗ ПОТЕРИ ФАКТОВ:\n"
     "1. desired_role_and_terms — ЖЕЛАЕМАЯ ДОЛЖНОСТЬ И УСЛОВИЯ.\n"
     "2. latest_job_no_achievements — выдели отдельно самое свежее (последнее) место работы, включив ТОЛЬКО должность, зону ответственности и обязанности. Раздел 'Ключевые достижения' в это поле НЕ включай.\n"
     "3. experience_13_years — ОПЫТ РАБОТЫ за последние 13 лет полностью (включая последнее место, обязанности и все достижения).\n"
     "4. skills_and_competencies — КЛЮЧЕВЫЕ НАВЫКИ И КОМПЕТЕНЦИИ.\n"
     "5. education_and_courses — ОБРАЗОВАНИЕ И КУРСЫ.\n"
     "6. about_and_recommendations — О СЕБЕ И РЕКОМЕНДАЦИИ."),
    ("human", "РЕЗЮМЕ:\n{raw_resume}")
])

keywords_only_prompt = ChatPromptTemplate.from_messages([
    ("system",
     "Сформируй список из 8-12 ключевых слов или коротких фраз для поиска вакансий на основе ЖЕЛАЕМОЙ ДОЛЖНОСТИ И УСЛОВИЙ, а также должностных обязанностей с САМОГО СВЕЖЕГО места работы.\n"
     "ТРЕБОВАНИЯ К ЯЗЫКУ И СОДЕРЖАНИЮ:\n"
     "- Формулируй ключевые слова и компетенции преимущественно НА РУССКОМ ЯЗЫКЕ (так, как их пишут в российских вакансиях, например: Руководитель отдела тестирования, Директор по качеству, Управление процессами, Стратегическое планирование).\n"
     "- Дополнительно включи 2-3 общепринятых международных названия целевой должности (например: QA Head, QA Director, CTO), так как в Telegram-каналах они часто используются на английском.\n"
     "- Ориентируйся на уровень занимаемой должности, масштаб ответственности и ключевые навыки, применяемые в повседневной работе."),
    ("human", "ЖЕЛАЕМАЯ ДОЛЖНОСТЬ И УСЛОВИЯ:\n{desired}\n\nОБЯЗАННОСТИ НА ПОСЛЕДНЕМ МЕСТЕ РАБОТЫ (БЕЗ ДОСТИЖЕНИЙ):\n{latest_job}")
])

eval_prompt = ChatPromptTemplate.from_messages([
    ("system",
     "Ты опытный IT-рекрутер для руководителей и senior-специалистов.\n"
     "Оцени пост из Telegram-канала относительно профиля кандидата и приоритетных ключевых слов:\n"
     "1. is_vacancy: ставь true, если в посте ищут сотрудника, руководителя, лида или эксперта. Ставь false ТОЛЬКО для рекламы курсов, новостей и резюме кандидатов.\n"
     "2. Выставь 3 раздельные оценки от 1 до 10: role_score (уровень роли), skills_score (компетенции и ключевые слова), terms_score (условия и домен).\n"
     "3. Извлеки title, company, contact_type (tg_user/url/email/none), contact_value и краткое обоснование reason на русском."),
    ("human", "ПРИОРИТЕТНЫЕ КЛЮЧЕВЫЕ СЛОВА: {keywords}\n\nПРОФИЛЬ КАНДИДАТА:\n{resume}\n\nПОСТ (@{ch}):\n{text}")
])

async def build_modified_resume(user_id: int, raw_text: str) -> tuple[str, str, str]:
    llm_inst, label = await get_user_llm(user_id)
    sr: StructuredResume = await (modify_prompt | llm_inst.with_structured_output(StructuredResume)).ainvoke({"raw_resume": raw_text[:MAX_RESUME_CHARS]})
    tk: TargetedKeywords = await (keywords_only_prompt | llm_inst.with_structured_output(TargetedKeywords)).ainvoke({
        "desired": sr.desired_role_and_terms,
        "latest_job": sr.latest_job_no_achievements,
    })
    clean_kws = []
    for item in (tk.keywords or []):
        for part in re.split(r"[,;]+", item):
            tag = part.strip()
            if tag and tag.lower() not in [x.lower() for x in clean_kws]:
                clean_kws.append(tag)
    kw = ", ".join(clean_kws) if clean_kws else "не выделены"
    mod = f"1. ЖЕЛАЕМАЯ ДОЛЖНОСТЬ И УСЛОВИЯ:\n{sr.desired_role_and_terms}\n\n2. ОПЫТ РАБОТЫ ЗА ПОСЛЕДНИЕ 13 ЛЕТ:\n{sr.experience_13_years}\n\n3. КЛЮЧЕВЫЕ НАВЫКИ И КОМПЕТЕНЦИИ:\n{sr.skills_and_competencies}\n\n4. ОБРАЗОВАНИЕ И КУРСЫ:\n{sr.education_and_courses}\n\n5. О СЕБЕ И РЕКОМЕНДАЦИИ:\n{sr.about_and_recommendations}"
    return mod, kw, label

def _compact_resume_for_scoring(mod_resume: str) -> str:
    """Формирует сфокусированный «Профиль для скоринга» (до 2200 симв.): Желаемая должность + 2 последних места работы + Ключевые компетенции."""
    sec1, sec2, sec3 = "", "", ""
    m1 = re.search(r"1\.\s*ЖЕЛАЕМАЯ ДОЛЖНОСТЬ И УСЛОВИЯ:\s*(.*?)(?=\n\s*2\.\s*ОПЫТ РАБОТЫ|$)", mod_resume, re.S)
    m2 = re.search(r"2\.\s*ОПЫТ РАБОТЫ.*?:\s*(.*?)(?=\n\s*3\.\s*КЛЮЧЕВЫЕ НАВЫКИ|$)", mod_resume, re.S)
    m3 = re.search(r"3\.\s*КЛЮЧЕВЫЕ НАВЫКИ И КОМПЕТЕНЦИИ:\s*(.*?)(?=\n\s*4\.\s*ОБРАЗОВАНИЕ|$)", mod_resume, re.S)

    if m1:
        sec1 = "ЖЕЛАЕМАЯ ДОЛЖНОСТЬ И УСЛОВИЯ:\n" + m1.group(1).strip()[:450]
    if m2:
        exp_raw = m2.group(1).strip()
        # Разделяем опыт на отдельные места работы по двойному переносу строки или маркерам периодов/компаний
        jobs = [j.strip() for j in re.split(r"\n{2,}", exp_raw) if j.strip()]
        latest_two = "\n\n".join(jobs[:2]) if jobs else exp_raw
        sec2 = "ДВА ПОСЛЕДНИХ МЕСТА РАБОТЫ:\n" + latest_two[:1150]
    if m3:
        sec3 = "КЛЮЧЕВЫЕ КОМПЕТЕНЦИИ:\n" + m3.group(1).strip()[:520]

    combined = "\n\n".join(x for x in (sec1, sec2, sec3) if x).strip()
    if not combined:
        combined = mod_resume.strip()
    return combined[:2200]
def parse_stop_words(raw: str) -> list[str]:
    if not raw:
        return []
    res = []
    for part in re.split(r"[,;\r\n]+", raw):
        w = re.sub(r"\s+", " ", part).strip()
        if w and w.lower() not in [x.lower() for x in res]:
            res.append(w)
    return res

def find_matched_stop_word(text: str, stop_words: list[str]) -> Optional[str]:
    """Умный поиск стоп-слов с учётом словоформ (для слов >= 5 букв) и точных границ для коротких тегов."""
    if not text or not stop_words:
        return None
    low_text = text.lower()
    for sw in stop_words:
        sw_low = sw.lower().strip()
        if not sw_low:
            continue
        words = sw_low.split()
        if len(words) == 1 and len(sw_low) >= 5 and sw_low.isalpha():
            stem = sw_low[:-1] if len(sw_low) <= 6 else sw_low[:-2]
            pattern = r"(?<![a-zа-яё0-9_])" + re.escape(stem) + r"[a-zа-яё]*"
        else:
            pattern = r"(?<![a-zа-яё0-9_])" + re.escape(sw_low) + r"(?![a-zа-яё0-9_])"
        if re.search(pattern, low_text):
            return sw
    return None

async def collect_node(state: GraphState):
    uid = state["user_id"]
    force = bool(state.get("force_recheck", False))
    u = await get_user(uid)
    p = await get_profile(uid)
    kw_names, kw_tags = await get_active_keywords(uid)
    stop_list = parse_stop_words(p.get("stop_words") or "")
    posts: list[PostData] = []
    db = await get_db()
    try:
        chs = [dict(r) for r in await (await db.execute(
            "SELECT c.*, COALESCE(ucs.is_active, c.is_active) AS user_active, COALESCE(ucs.last_id, 0) AS user_last_id "
            "FROM channels c LEFT JOIN user_channel_state ucs ON ucs.channel_id = c.id AND ucs.user_id = ? "
            "WHERE COALESCE(ucs.is_active, c.is_active) = 1 ORDER BY c.id",
            (uid,)
        )).fetchall()]
        if u and u.get("channel_limit") is not None:
            chs = chs[:int(u["channel_limit"])]
        op_name = "СТАРТ_ПОВТОРНОГО_ПОИСКА" if force else "СТАРТ_ПОИСКА"
        log_search_operation(
            u["public_uid"], op_name, f"[{kw_names}] {kw_tags}",
            f"Глубина: {p['search_depth_days']} дн.; Каналов: {len(chs)}; Повтор: {force}; Стоп-слов: {len(stop_list)}"
        )
        for c in chs:
            cur_last_id = int(c["user_last_id"] or 0)
            effective_min_id = 0 if force else cur_last_id
            _, fetched = await fetch_channel_web_posts(c["slug"], min_id=effective_min_id, depth_days=int(p["search_depth_days"] or 7))
            max_id, new_cnt, stopped_cnt = cur_last_id, 0, 0
            for post in fetched:
                if post.message_id > max_id:
                    max_id = post.message_id
                if not force and await (await db.execute("SELECT 1 FROM vacancies WHERE user_id=? AND (uid=? OR hash=?)", (uid, post.uid, text_hash(post.text)))).fetchone():
                    continue
                matched_sw = find_matched_stop_word(post.text, stop_list)
                if matched_sw:
                    stopped_cnt += 1
                    await db.execute(
                        "INSERT OR REPLACE INTO vacancies VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (uid, post.uid, text_hash(post.text), post.channel_slug, post.post_url, "Отсеяно стоп-словом", "—", "none", "", 1, f"Стоп-слово: {matched_sw}", "", "low", secrets.token_hex(4), date.today().isoformat())
                    )
                    log_search_operation(u["public_uid"], "ОТСЕЯНО_СТОП_СЛОВОМ", f"[{kw_names}] {kw_tags}", f"{post.uid} | Сработало стоп-слово: «{matched_sw}»")
                    continue
                posts.append(post)
                new_cnt += 1
            if max_id > cur_last_id:
                await db.execute(
                    "INSERT INTO user_channel_state (user_id, channel_id, last_id, is_active) VALUES (?, ?, ?, 1) "
                    "ON CONFLICT(user_id, channel_id) DO UPDATE SET last_id=excluded.last_id",
                    (uid, c["id"], max_id)
                )
            log_search_operation(u["public_uid"], "СКАНИРОВАНИЕ_КАНАЛА", f"[{kw_names}] {kw_tags}", f"@{c['slug']}: в LLM = {new_cnt}; отсеяно стоп-словами = {stopped_cnt}")
        await db.commit()
    finally:
        await db.close()
    return {"posts": posts}

async def analyze_node(state: GraphState):
    uid = state["user_id"]
    u = await get_user(uid)
    p = await get_profile(uid)
    full_resume = (p["modified_resume"] or p["raw_resume"]).strip()
    if not full_resume:
        return {"candidates": []}
    compact_resume = _compact_resume_for_scoring(full_resume)
    kw_names, kw_tags = await get_active_keywords(uid)
    llm_inst, _ = await get_user_llm(uid)
    chain = eval_prompt | llm_inst.with_structured_output(VacancyEval)
    cands = []
    posts_list = state.get("posts", [])
    db = await get_db()
    try:
        for post in posts_list:
            try:
                ev: VacancyEval = await chain.ainvoke({
                    "keywords": kw_tags or "по резюме",
                    "resume": compact_resume,
                    "ch": post.channel_slug,
                    "text": post.text[:2500],
                })
            except Exception as e:
                log.error(f"LLM error {post.uid}: {e}")
                log_search_operation(u["public_uid"], "ОШИБКА_LLM", f"[{kw_names}] {kw_tags}", f"{post.uid}: {str(e)[:120]}")
                continue

            total_score = max(1, min(10, round(ev.role_score * 0.45 + ev.skills_score * 0.40 + ev.terms_score * 0.15)))
            c_type = ev.contact_type.strip().lower() if ev.contact_type in ("tg_user", "url", "email", "none") else "none"
            status = "pending" if (ev.is_vacancy and total_score >= p["min_score"]) else "low"
            letter = p["tpl"].replace("{title}", ev.title).replace("{company}", ev.company) if status == "pending" else ""
            csrf = secrets.token_hex(4)

            await db.execute(
                "INSERT OR REPLACE INTO vacancies VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (uid, post.uid, text_hash(post.text), post.channel_slug, post.post_url, ev.title, ev.company, c_type, ev.contact_value, total_score, ev.reason, letter, status, csrf, date.today().isoformat())
            )
            if status == "pending":
                log_search_operation(u["public_uid"], "НАЙДЕНА_ПОЗИЦИЯ", f"[{kw_names}] {kw_tags}", f"{ev.title} ({ev.company}) | @{post.channel_slug} | Итог: {total_score}/10 (Роль:{ev.role_score}, Навыки:{ev.skills_score}, Усл:{ev.terms_score})")
                cands.append({
                    "uid": post.uid, "channel": post.channel_slug, "url": post.post_url,
                    "title": ev.title, "company": ev.company, "c_type": c_type, "c_val": ev.contact_value,
                    "score": total_score, "reason": f"[Роль:{ev.role_score}/10, Навыки:{ev.skills_score}/10] {ev.reason}",
                    "letter": letter, "csrf": csrf
                })
            else:
                log_search_operation(u["public_uid"], "ОТСЕЯНО_ФИЛЬТРОМ", f"[{kw_names}] {kw_tags}", f"{post.uid} | Вакансия:{ev.is_vacancy} | Итог:{total_score}/10 | {ev.title}")
        log_search_operation(u["public_uid"], "ЗАВЕРШЕНИЕ_ПОИСКА", f"[{kw_names}] {kw_tags}", f"Оценено постов: {len(posts_list)}; Отобрано карточек: {len(cands)}")
        await db.commit()
    finally:
        await db.close()
    return {"candidates": cands}
async def decision_node(state: GraphState):
    uid = state["user_id"]
    u = await get_user(uid)
    kw_names, kw_tags = await get_active_keywords(uid)
    db = await get_db()
    try:
        for v_uid, dec in state.get("decisions", {}).items():
            st = "applied" if dec == "applied" else "rejected"
            await db.execute("UPDATE vacancies SET status=? WHERE user_id=? AND uid=?", (st, uid, v_uid))
            log_search_operation(u["public_uid"], "РЕШЕНИЕ_ПОЛЬЗОВАТЕЛЯ", f"[{kw_names}] {kw_tags}", f"{v_uid} -> {st}")
        await db.commit()
    finally:
        await db.close()
    return {}

graph = None

async def main_kb(user_id: int) -> ReplyKeyboardMarkup:
    u = await get_user(user_id)
    rows = [[KeyboardButton(text="🔍 Поиск"), KeyboardButton(text="📊 Отчет")], [KeyboardButton(text="📄 Резюме"), KeyboardButton(text="🏷 Ключевые слова")], [KeyboardButton(text="✉️ Шаблон"), KeyboardButton(text="📢 Каналы")], [KeyboardButton(text="⚙️ Настройки")]]
    if u and u["role"] == "admin":
        rows[-1].append(KeyboardButton(text="👥 Пользователи"))
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)

def vac_kb(tid: str, v_uid: str, csrf: str, c_type: str, c_val: str):
    rows = []
    val = (c_val or "").strip()
    if c_type == "tg_user" and val:
        cu = re.sub(r"^https?://(?:t\.me|telegram\.me)/", "", val).lstrip("@").split()[0][0]
        if re.match(r"^[a-zA-Z0-9_]{4,32}$", cu):
            rows.append([InlineKeyboardButton(text=f"💬 Написать @{cu}", url=f"https://t.me{cu}")])
    elif c_type == "url" and val:
        clean_url = val.split()[0][0]
        if re.match(r"^https?://[^\s<>\"']+\.[^\s<>\"']+$", clean_url):
            rows.append([InlineKeyboardButton(text="🔗 Перейти к отклику", url=clean_url)])
    rows.append([InlineKeyboardButton(text="✅ Откликнулся", callback_data=f"v:ok:{tid}:{v_uid}:{csrf}"), InlineKeyboardButton(text="✏️ Изменить", callback_data=f"v:ed:{tid}:{v_uid}:{csrf}")])
    rows.append([InlineKeyboardButton(text="❌ Пропустить", callback_data=f"v:no:{tid}:{v_uid}:{csrf}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

async def run_search_for_user(user_id: int, manual=False, force_recheck=False):
    p = await get_profile(user_id)
    if not (p["modified_resume"] or p["raw_resume"]).strip():
        if manual:
            await bot.send_message(user_id, "⚠️ Сначала загрузите резюме («📄 Резюме»).")
        return
    try:
        await get_user_llm(user_id)
    except Exception as e:
        if manual:
            await bot.send_message(user_id, f"⚠️ {html.escape(str(e))}", parse_mode="HTML")
        return
    tid = f"r_{user_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    st = await graph.ainvoke({"user_id": user_id, "force_recheck": force_recheck, "posts": [], "candidates": [], "decisions": {}}, config={"configurable": {"thread_id": tid}})
    cands = st.get("candidates", [])
    if not cands and manual:
        return await bot.send_message(user_id, "🔍 Подходящих вакансий не найдено.")
    for v in cands:
        txt = f"📌 <b>{html.escape(v['title'])}</b> ({html.escape(v['company'])})\n📢 @{html.escape(v['channel'])} | <a href=\"{html.escape(v['url'], quote=True)}\">Пост</a> | ⭐ <b>{v['score']}/10</b>\n💡 <i>{html.escape(v['reason'])}</i>\n👤 Контакт: <code>{html.escape(v['c_val'] or 'см. пост')}</code>\n\n✉️ <b>Письмо:</b>\n<pre>{html.escape(v['letter'])}</pre>"
        try:
            await bot.send_message(user_id, txt, parse_mode="HTML", reply_markup=vac_kb(tid, v["uid"], v["csrf"], v["c_type"], v["c_val"]), disable_web_page_preview=True)
        except Exception as e:
            log.error(f"Ошибка отправки карточки {v['uid']}: {e}")
            await bot.send_message(user_id, txt, parse_mode="HTML", reply_markup=vac_kb(tid, v["uid"], v["csrf"], "none", ""), disable_web_page_preview=True)
        await asyncio.sleep(0.8)
async def run_scheduled_search_all():
    db = await get_db()
    try:
        users = [r["user_id"] for r in await (await db.execute("SELECT user_id FROM users WHERE is_active=1")).fetchall()]
    finally:
        await db.close()
    for uid in users:
        try: await run_search_for_user(uid, manual=False)
        except Exception as e: log.error(f"Ошибка планового поиска {uid}: {e}")

async def run_report_for_user(user_id: int):
    today = date.today().isoformat()
    u = await get_user(user_id)
    kw_names, _ = await get_active_keywords(user_id)
    db = await get_db()
    try:
        tot = (await (await db.execute("SELECT COUNT(*) c FROM vacancies WHERE user_id=? AND created=?", (user_id, today))).fetchone())["c"]
        app_t = (await (await db.execute("SELECT COUNT(*) c FROM vacancies WHERE user_id=? AND created=? AND status='applied'", (user_id, today))).fetchone())["c"]
    finally:
        await db.close()
    await bot.send_message(user_id, f"📊 <b>Отчет ({u['public_uid']})</b>\n🏷 Наборы: <b>{html.escape(kw_names)}</b>\n📥 Постов за день: <b>{tot}</b>\n✅ Откликов: <b>{app_t}</b>\n📁 Лог: <code>logs/search_operations_{u['public_uid']}.log</code>", parse_mode="HTML")

async def run_scheduled_report_all():
    db = await get_db()
    try:
        users = [r["user_id"] for r in await (await db.execute("SELECT user_id FROM users WHERE is_active=1")).fetchall()]
    finally:
        await db.close()
    for uid in users:
        try: await run_report_for_user(uid)
        except Exception: pass
async def is_unlocked(user_id: int) -> bool:
    u = await get_user(user_id)
    if not u or not u["is_active"]: return False
    return (user_id in AUTHENTICATED_ADMINS) if (u["role"] == "admin" and ADMIN_PIN) else True

@dp.message(Command("start"))
async def start_cmd(m: Message, state: FSMContext):
    await state.clear()
    uid = m.from_user.id
    u = await get_user(uid)
    if not u:
        parts = (m.text or "").split(maxsplit=1)
        if len(parts) == 2 and parts[1].strip().upper().startswith("INV-"):
            return await register_with_invite(m, parts[1].strip().upper())
        await state.set_state(States.invite)
        return await m.answer("🔐 Доступ по приглашениям. Введите одноразовый инвайт-код (<code>INV-...</code>):", parse_mode="HTML")
    if u["role"] == "admin" and ADMIN_PIN and uid not in AUTHENTICATED_ADMINS:
        await state.set_state(States.pin)
        return await m.answer("🔐 Введите PIN-код администратора:")
    await m.answer(f"🤖 Добро пожаловать! Ваш ID: <code>{u['public_uid']}</code>", parse_mode="HTML", reply_markup=await main_kb(uid))

async def register_with_invite(m: Message, code: str):
    uid = m.from_user.id
    clean_code = code.strip().upper()
    db = await get_db()
    try:
        inv = await (await db.execute("SELECT * FROM invites WHERE code=? AND used_by IS NULL", (clean_code,))).fetchone()
        if not inv:
            return await m.answer("❌ Неверный или уже использованный инвайт-код. Проверьте код или запросите новый у администратора.")
        pub_uid = f"USR-{secrets.token_hex(3).upper()}"
        now = datetime.now().isoformat()
        await db.execute("UPDATE invites SET used_by=?, used_at=? WHERE code=?", (uid, now, clean_code))
        await db.execute(
            "INSERT INTO users (user_id, public_uid, username, role, is_active, channel_limit, created_at) VALUES (?, ?, ?, 'user', 1, NULL, ?)",
            (uid, pub_uid, m.from_user.username or "", now)
        )
        await ensure_user_profile(db, uid, "user")
        await db.commit()
    finally:
        await db.close()
    log_search_operation(pub_uid, "РЕГИСТРАЦИЯ", "нет", f"Telegram ID: {uid}; Инвайт: {clean_code}")
    await m.answer(
        f"✅ <b>Регистрация завершена!</b> Ваш уникальный ID: <code>{pub_uid}</code>\n"
        f"Нижнее меню управления уже готово 👇",
        parse_mode="HTML",
        reply_markup=await main_kb(uid)
    )
    txt, kb = render_onboarding_step(1, pub_uid)
    await m.answer(txt, parse_mode="HTML", reply_markup=kb)

def render_onboarding_step(step: int, pub_uid: str = "") -> tuple[str, InlineKeyboardMarkup]:
    if step == 1:
        txt = (
            "👋 <b>Добро пожаловать в ИИ-агент поиска вакансий!</b> (Шаг 1 из 4)\n\n"
            "🤖 <b>Что умеет бот:</b>\n"
            "• Автоматически сканирует общий список Telegram-каналов каждые 2 часа и по кнопке <b>«🔍 Поиск»</b>.\n"
            "• Сравнивает каждую вакансию с вашим профилем по 3 критериям (Роль, Навыки, Условия) и ставит балл от 1 до 10.\n"
            "• Готовит персональный отклик, но <b>ничего не отправляет без вашего подтверждения</b>."
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Далее: Шаг 2/4 (Резюме) ➡️", callback_data="onb:2")],
            [InlineKeyboardButton(text="⏭ Пропустить обучение", callback_data="onb:done")]
        ])
    elif step == 2:
        txt = (
            "📄 <b>Шаг 2 из 4: Загрузка резюме и авто-подбор слов</b>\n\n"
            "1. Нажмите <b>«📄 Резюме»</b> в нижнем меню (или просто отправьте файл <code>.pdf</code>, <code>.docx</code>, <code>.txt</code> прямо в этот чат).\n"
            "2. Нейросеть сама структурирует ваш опыт и <b>автоматически сформирует список ключевых слов</b> на основе вашей желаемой должности и последнего места работы.\n"
            "3. В разделе <b>«🏷 Ключевые слова»</b> вы сможете создавать свои списки, редактировать их и включать сразу несколько наборов галочками."
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="onb:1"), InlineKeyboardButton(text="Далее: Шаг 3/4 (Фильтры) ➡️", callback_data="onb:3")],
            [InlineKeyboardButton(text="⏭ Пропустить обучение", callback_data="onb:done")]
        ])
    elif step == 3:
        txt = (
            "⚙️ <b>Шаг 3 из 4: Гибкие настройки и стоп-слова</b>\n\n"
            "В разделе <b>«⚙️ Настройки»</b> вы управляете качеством отбора:\n"
            "• <b>Глубина поиска</b> — за сколько дней/недель проверять историю каналов.\n"
            "• <b>Мин. балл</b> — порог оценки ИИ (рекомендуется 7–8 из 10).\n"
            "• <b>🚫 Стоп-слова</b> — мгновенный отсев неподходящих постов (учитывает падежи и окончания).\n"
            "• <b>Выбор LLM</b> — переключение между локальной, облачной или вашей собственной нейросетью."
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="onb:2"), InlineKeyboardButton(text="Далее: Шаг 4/4 (Отклики) ➡️", callback_data="onb:4")],
            [InlineKeyboardButton(text="⏭ Пропустить обучение", callback_data="onb:done")]
        ])
    else:
        txt = (
            "🚀 <b>Шаг 4 из 4: Карточки вакансий и старт работы</b>\n\n"
            "• В разделе <b>«✉️ Шаблон»</b> настройте текст письма (используйте <code>{title}</code> и <code>{company}</code>).\n"
            "• В разделе <b>«📢 Каналы»</b> уже подключена общая база каналов — вы можете смотреть её или пополнять.\n"
            "• Под каждой найденной вакансией будут кнопки: <b>«✅ Откликнулся»</b>, <b>«✏️ Изменить»</b> и <b>«❌ Пропустить»</b> (удаляет карточку из ленты).\n\n"
            "💡 <i>Вызвать эту памятку повторно можно в любой момент командой /help.</i>"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📄 Загрузить резюме сейчас", callback_data="onb:go_resume")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="onb:3"), InlineKeyboardButton(text="✅ Начать работу", callback_data="onb:done")]
        ])
    return txt, kb

@dp.message(Command("help"))
async def help_cmd(m: Message):
    uid = m.from_user.id
    if not await is_unlocked(uid):
        return await m.answer("🔐 Сначала пройдите регистрацию через /start.")
    u = await get_user(uid)
    txt, kb = render_onboarding_step(1, u["public_uid"] if u else "")
    await m.answer(txt, parse_mode="HTML", reply_markup=kb)

@dp.callback_query(F.data.startswith("onb:"))
async def onboarding_cb(cb: CallbackQuery, state: FSMContext):
    uid = cb.from_user.id
    if not await is_unlocked(uid):
        return await cb.answer("🔐 Требуется /start", show_alert=True)
    action = cb.data.split(":", 1)[1]
    if action == "done":
        await cb.message.edit_text(
            "🎯 <b>Ознакомление завершено!</b>\n\n"
            "Рекомендуемый первый шаг — нажмите <b>«📄 Резюме»</b> в нижнем меню, загрузите ваше резюме и запустите <b>«🔍 Поиск»</b>.",
            parse_mode="HTML"
        )
        return await cb.answer("Готово к работе!")
    if action == "go_resume":
        await cb.message.edit_text("📄 <b>Отличный старт!</b> Переходим к загрузке резюме:", parse_mode="HTML")
        await state.set_state(States.res_wait)
        await cb.message.answer("📄 Отправьте текст резюме или прикрепите файл (<code>.pdf</code>, <code>.docx</code>, <code>.txt</code>):", parse_mode="HTML")
        return await cb.answer()
    step = int(action)
    txt, kb = render_onboarding_step(step)
    await cb.message.edit_text(txt, parse_mode="HTML", reply_markup=kb)
    await cb.answer()

@dp.message(States.invite)
async def process_invite_state(m: Message, state: FSMContext):
    if m.text:
        await state.clear()
        await register_with_invite(m, m.text.strip().upper())
@dp.message(States.pin)
async def check_pin(m: Message, state: FSMContext):
    if m.text and secrets.compare_digest(m.text.strip(), ADMIN_PIN):
        AUTHENTICATED_ADMINS.add(m.from_user.id)
        await state.clear()
        await m.answer("✅ Доступ разрешён.", reply_markup=await main_kb(m.from_user.id))
    else:
        await m.answer("❌ Неверный PIN-код:")

@dp.message(F.text == "🔍 Поиск")
async def search_btn(m: Message):
    uid = m.from_user.id
    if not await is_unlocked(uid): return await m.answer("🔐 Сначала /start.")
    u = await get_user(uid)
    if u and u["role"] == "admin":
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🆕 Обычный поиск (только новые посты)", callback_data="srch:new")],
            [InlineKeyboardButton(text="🔄 Повторный поиск (включая просмотренные)", callback_data="srch:recheck")],
        ])
        return await m.answer("🔍 <b>Выберите режим поиска (Администратор):</b>", parse_mode="HTML", reply_markup=kb)
    await m.answer("🔍 Сканирую каналы и оцениваю вакансии...")
    await run_search_for_user(uid, manual=True, force_recheck=False)

@dp.callback_query(F.data.in_({"srch:new", "srch:recheck"}))
async def search_mode_cb(cb: CallbackQuery):
    uid = cb.from_user.id
    if not await is_unlocked(uid): return await cb.answer("🔐 Требуется /start", show_alert=True)
    u = await get_user(uid)
    is_recheck = (cb.data == "srch:recheck")
    if is_recheck and (not u or u["role"] != "admin"):
        return await cb.answer("⛔️ Повторный поиск доступен только администратору.", show_alert=True)
    await cb.message.edit_text("🔄 Запускаю <b>повторный поиск</b> по всем постам за выбранную глубину..." if is_recheck else "🔍 Сканирую каналы (только новые посты)...", parse_mode="HTML")
    await cb.answer()
    await run_search_for_user(uid, manual=True, force_recheck=is_recheck)
@dp.message(F.text == "📊 Отчет")
async def report_btn(m: Message):
    if not await is_unlocked(m.from_user.id): return await m.answer("🔐 Сначала /start.")
    await run_report_for_user(m.from_user.id)

def get_resume_kb(has_resume: bool) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="📤 Загрузить / обновить резюме", callback_data="res:upload")]]
    if has_resume: rows.append([InlineKeyboardButton(text="👁 Показать полное резюме", callback_data="res:full")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

@dp.message(F.text == "📄 Резюме")
async def res_btn(m: Message, state: FSMContext):
    uid = m.from_user.id
    if not await is_unlocked(uid): return await m.answer("🔐 Сначала /start.")
    p = await get_profile(uid)
    await state.set_state(States.resume)
    prev = html.escape(p["modified_resume"][:900]) + ("..." if len(p["modified_resume"]) > 900 else "")
    await m.answer(f"📄 <b>Модифицированное резюме:</b>\n{prev or '<i>Не загружено</i>'}\n\nОтправьте текст или файл .pdf/.docx/.txt:", parse_mode="HTML", reply_markup=get_resume_kb(bool(p["modified_resume"])))

@dp.callback_query(F.data == "res:upload")
async def res_ask_upload(cb: CallbackQuery, state: FSMContext):
    await state.set_state(States.resume)
    await cb.message.answer("📤 Отправьте текст резюме или файл .pdf / .docx / .txt:")
    await cb.answer()

@dp.callback_query(F.data == "res:full")
async def res_show_full(cb: CallbackQuery):
    p = await get_profile(cb.from_user.id)
    ft = p["modified_resume"] or "Не загружено."
    chunks = [ft[i:i+3800] for i in range(0, len(ft), 3800)]
    for idx, ch in enumerate(chunks):
        await cb.message.answer(f"<pre>{html.escape(ch)}</pre>", parse_mode="HTML", reply_markup=get_resume_kb(True) if idx == len(chunks) - 1 else None)
    await cb.answer()

@dp.message(States.resume)
async def res_save(m: Message, state: FSMContext):
    uid = m.from_user.id
    u = await get_user(uid)
    path = None
    try:
        if m.document:
            if (m.document.file_size or 0) > MAX_FILE_BYTES: return await m.answer("❌ Максимум 5 МБ.")
            _, ext = os.path.splitext(m.document.file_name or "")
            ext = ext.lower()
            if ext not in ALLOWED_MIMES or (m.document.mime_type and m.document.mime_type != ALLOWED_MIMES[ext]): return await m.answer("❌ Нужен .pdf, .docx или .txt.")
            os.makedirs(f"data/resumes/{uid}", exist_ok=True)
            path = f"data/resumes/{uid}/resume{ext}"
            await bot.download_file((await bot.get_file(m.document.file_id)).file_path, path)
            raw_txt = extract_text_safe(path, ext, limit=MAX_RESUME_CHARS)
        elif m.text:
            raw_txt = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", m.text).strip()[:MAX_RESUME_CHARS]
        else: return
        if len(raw_txt) < 30: return await m.answer("❌ Минимум 30 символов.")
        await m.answer("⏳ Модифицирую резюме по 6 блокам через LLM...")
        mod_txt, kw_str, label = await build_modified_resume(uid, raw_txt)
        db = await get_db()
        try:
            await db.execute("UPDATE profile SET raw_resume=?, modified_resume=?, file_path=? WHERE user_id=?", (raw_txt, mod_txt, path, uid))
            await db.execute("INSERT INTO keyword_sets (user_id, name, keywords, is_active) VALUES (?, 'Авто из резюме (LLM)', ?, 1) ON CONFLICT(user_id, name) DO UPDATE SET keywords=excluded.keywords, is_active=1", (uid, kw_str))
            await db.commit()
        finally:
            await db.close()
        log_search_operation(u["public_uid"], "МОДИФИКАЦИЯ_РЕЗЮМЕ", kw_str, f"Модель: {label}; Символов: {len(mod_txt)}")
        await state.clear()
        await m.answer(f"✅ Резюме обработано ({html.escape(label)})!\n🏷 Ключевые слова: <code>{html.escape(kw_str)}</code>", parse_mode="HTML", reply_markup=await main_kb(uid))
    except Exception as e:
        if path and os.path.exists(path): os.remove(path)
        await state.clear()
        await m.answer(f"❌ Ошибка: {html.escape(str(e))}", parse_mode="HTML", reply_markup=await main_kb(uid))
async def render_keywords_panel(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    db = await get_db()
    try:
        sets = [dict(r) for r in await (await db.execute("SELECT * FROM keyword_sets WHERE user_id=? ORDER BY id", (user_id,))).fetchall()]
    finally:
        await db.close()
    lines = ["🏷 <b>Списки ключевых слов</b> (можно выбрать несколько):\n"]
    kb = []
    for s in sets:
        mark = "✅ Включён" if s["is_active"] else "⬜️ Выкл"
        lines.append(f"• <b>{html.escape(s['name'])}</b> [{mark}]:\n  <code>{html.escape(s['keywords'])}</code>")
        kb.append([InlineKeyboardButton(text=f"{'✅' if s['is_active'] else '⬜️'} {s['name']}", callback_data=f"kw:tog:{s['id']}"), InlineKeyboardButton(text="✏️ Ред.", callback_data=f"kw:edt:{s['id']}"), InlineKeyboardButton(text="🗑 Удал.", callback_data=f"kw:del:{s['id']}")])
    kb.append([InlineKeyboardButton(text="➕ Создать новый список слов", callback_data="kw:new")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb)

@dp.message(F.text == "🏷 Ключевые слова")
async def kw_menu(m: Message, state: FSMContext):
    if not await is_unlocked(m.from_user.id): return await m.answer("🔐 Сначала /start.")
    await state.clear()
    txt, kb = await render_keywords_panel(m.from_user.id)
    await m.answer(txt, parse_mode="HTML", reply_markup=kb)

@dp.callback_query(F.data == "kw:new")
async def kw_ask_name(cb: CallbackQuery, state: FSMContext):
    await state.set_state(States.kw_create_name)
    await cb.message.answer("✏️ Название нового списка:")
    await cb.answer()

@dp.message(States.kw_create_name)
async def kw_save_name(m: Message, state: FSMContext):
    if m.text and len(m.text.strip()) >= 2:
        await state.update_data(kw_name=re.sub(r"[\x00-\x1f|]", "", m.text).strip()[:50])
        await state.set_state(States.kw_create_tags)
        await m.answer("🏷 Ключевые слова через запятую:")

@dp.message(States.kw_create_tags)
async def kw_save_tags(m: Message, state: FSMContext):
    if m.text and len(m.text.strip()) >= 2:
        uid = m.from_user.id
        tags = re.sub(r"[\x00-\x1f|]", "", m.text).strip()[:500]
        d = await state.get_data()
        db = await get_db()
        try:
            await db.execute("INSERT INTO keyword_sets (user_id, name, keywords, is_active) VALUES (?, ?, ?, 1) ON CONFLICT(user_id, name) DO UPDATE SET keywords=excluded.keywords, is_active=1", (uid, d["kw_name"], tags))
            await db.commit()
        finally:
            await db.close()
        await state.clear()
        txt, kb = await render_keywords_panel(uid)
        await m.answer(txt, parse_mode="HTML", reply_markup=kb)

@dp.callback_query(F.data.startswith("kw:tog:"))
async def kw_toggle(cb: CallbackQuery):
    uid = cb.from_user.id
    kid = int(cb.data.split(":")[-1])
    db = await get_db()
    try:
        await db.execute("UPDATE keyword_sets SET is_active = 1 - is_active WHERE id=?", (kid, uid))
        await db.commit()
    finally:
        await db.close()
    txt, kb = await render_keywords_panel(uid)
    await cb.message.edit_text(txt, parse_mode="HTML", reply_markup=kb)
    await cb.answer()

@dp.callback_query(F.data.startswith("kw:edt:"))
async def kw_ask_edit(cb: CallbackQuery, state: FSMContext):
    kid = int(cb.data.split(":")[-1])
    await state.set_state(States.kw_edit_tags)
    await state.update_data(edit_kw_id=kid)
    await cb.message.answer("✏️ Отправьте новый состав слов через запятую:")
    await cb.answer()

@dp.message(States.kw_edit_tags)
async def kw_save_edit(m: Message, state: FSMContext):
    if m.text and len(m.text.strip()) >= 2:
        uid = m.from_user.id
        tags = re.sub(r"[\x00-\x1f|]", "", m.text).strip()[:500]
        d = await state.get_data()
        db = await get_db()
        try:
            await db.execute("UPDATE keyword_sets SET keywords=? WHERE id=?", (tags, d["edit_kw_id"], uid))
            await db.commit()
        finally:
            await db.close()
        await state.clear()
        txt, kb = await render_keywords_panel(uid)
        await m.answer(txt, parse_mode="HTML", reply_markup=kb)

@dp.callback_query(F.data.startswith("kw:del:"))
async def kw_delete(cb: CallbackQuery):
    uid = cb.from_user.id
    kid = int(cb.data.split(":")[-1])
    db = await get_db()
    try:
        await db.execute("DELETE FROM keyword_sets WHERE id=?", (kid, uid))
        await db.commit()
    finally:
        await db.close()
    txt, kb = await render_keywords_panel(uid)
    await cb.message.edit_text(txt, parse_mode="HTML", reply_markup=kb)
    await cb.answer()

async def check_channel_limit(user_id: int, add_count: int = 1) -> tuple[bool, str]:
    u = await get_user(user_id)
    if not u or u["channel_limit"] is None:
        return True, ""
    db = await get_db()
    try:
        cnt = (await (await db.execute(
            "SELECT COUNT(*) as c FROM channels c LEFT JOIN user_channel_state ucs ON ucs.channel_id = c.id AND ucs.user_id = ? "
            "WHERE COALESCE(ucs.is_active, c.is_active) = 1",
            (user_id,)
        )).fetchone())["c"]
    finally:
        await db.close()
    if cnt + add_count > u["channel_limit"]:
        return False, f"⚠️ Лимит активных каналов ({cnt}/{u['channel_limit']}). Отключите ненужные или обратитесь к администратору."
    return True, ""

async def render_channels_panel(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    u = await get_user(user_id)
    is_admin = bool(u and u["role"] == "admin")
    db = await get_db()
    try:
        rows = [dict(r) for r in await (await db.execute(
            "SELECT c.*, COALESCE(ucs.is_active, c.is_active, 1) AS user_active "
            "FROM channels c LEFT JOIN user_channel_state ucs ON ucs.channel_id = c.id AND ucs.user_id = ? "
            "ORDER BY c.id",
            (user_id,)
        )).fetchall()]
    finally:
        await db.close()
    active_cnt = sum(1 for r in rows if int(r["user_active"] or 0) == 1)
    lim_txt = f" / лимит {u['channel_limit']}" if (u and u["channel_limit"] is not None) else ""
    nl = chr(10)
    lines = [f"📢 <b>Каталог каналов</b> (активно для вас: <b>{active_cnt}</b> из {len(rows)}{lim_txt}):" + nl]
    kb = [[InlineKeyboardButton(text="➕ Добавить в каталог", callback_data="ch:add"), InlineKeyboardButton(text="📥 Импорт списком", callback_data="ch:bulk")]]
    for c in rows:
        is_on = int(c["user_active"] or 0) == 1
        title_clean = html.escape((c["title"] or c["slug"])[:60])
        lines.append(f"• {'✅' if is_on else '⏸'} @{c['slug']} — {title_clean}")
        row_btns = [InlineKeyboardButton(text=f"{'✅ Вкл' if is_on else '⏸ Выкл'} @{c['slug']}", callback_data=f"ch:tog:{c['id']}")]
        if is_admin:
            row_btns.append(InlineKeyboardButton(text="✏️", callback_data=f"ch:ed:{c['id']}"))
            row_btns.append(InlineKeyboardButton(text="🗑", callback_data=f"ch:del:{c['id']}"))
        kb.append(row_btns)
    full_txt = nl.join(lines)
    if len(full_txt) > 3900:
        full_txt = full_txt[:3900] + nl + "..."
    return full_txt, InlineKeyboardMarkup(inline_keyboard=kb)

@dp.message(F.text == "📢 Каналы")
async def channels_menu(m: Message, state: FSMContext):
    if not await is_unlocked(m.from_user.id): return await m.answer("🔐 Сначала /start.")
    await state.clear()
    txt, kb = await render_channels_panel(m.from_user.id)
    await m.answer(txt, parse_mode="HTML", reply_markup=kb)

@dp.callback_query(F.data == "ch:add")
async def ch_ask_add(cb: CallbackQuery, state: FSMContext):
    if not await is_unlocked(cb.from_user.id): return await cb.answer("🔐 Требуется /start", show_alert=True)
    await state.set_state(States.ch_add)
    await cb.message.answer("📢 Введите @username или ссылку на канал:")
    await cb.answer()

@dp.message(States.ch_add)
async def ch_save_add(m: Message, state: FSMContext):
    if not m.text: return
    uid = m.from_user.id
    slugs = parse_channel_list(m.text)
    if not slugs: return await m.answer("⚠️ Некорректный формат канала.")
    slug = slugs
    title, _ = await fetch_channel_web_posts(slug, depth_days=1)
    if not title: return await m.answer("❌ Канал недоступен или является закрытым.")
    ok, _ = await check_channel_limit(uid, 1)
    user_on = 1 if ok else 0
    db = await get_db()
    try:
        await db.execute("INSERT OR IGNORE INTO channels (user_id, slug, title, is_active, last_id) VALUES (?, ?, ?, 1, 0)", (uid, slug, title))
        row = await (await db.execute("SELECT id FROM channels WHERE slug=?", (slug,))).fetchone()
        if row:
            await db.execute(
                "INSERT INTO user_channel_state (user_id, channel_id, last_id, is_active) VALUES (?, ?, 0, ?) "
                "ON CONFLICT(user_id, channel_id) DO UPDATE SET is_active=excluded.is_active",
                (uid, row["id"], user_on)
            )
        await db.commit()
    finally:
        await db.close()
    await state.clear()
    txt, kb = await render_channels_panel(uid)
    nl = chr(10)
    note = "" if user_on else (nl + "⚠️ Канал добавлен в каталог, но выключен для вас (достигнут лимит активных каналов).")
    await m.answer(f"✅ Канал @{slug} добавлен!{note}{nl}{nl}{txt}", parse_mode="HTML", reply_markup=kb)

@dp.callback_query(F.data == "ch:bulk")
async def ch_ask_bulk(cb: CallbackQuery, state: FSMContext):
    if not await is_unlocked(cb.from_user.id): return await cb.answer("🔐 Требуется /start", show_alert=True)
    await state.set_state(States.ch_bulk)
    await cb.message.answer("📥 Отправьте список каналов через запятую/перенос строки или прикрепите .txt файл:")
    await cb.answer()

@dp.message(States.ch_bulk)
async def ch_save_bulk(m: Message, state: FSMContext):
    uid = m.from_user.id
    raw = ""
    if m.document:
        if not m.document.file_name.lower().endswith(".txt"): return await m.answer("⚠️ Поддерживаются только .txt файлы.")
        tmp = os.path.join(UPLOAD_DIR, f"bulk_{uid}.txt")
        await bot.download(m.document, destination=tmp)
        try: raw = extract_text_safe(tmp, ".txt", 20000)
        finally: os.remove(tmp)
    elif m.text:
        raw = m.text
    slugs = parse_channel_list(raw)
    if not slugs: return await m.answer("⚠️ Каналы не распознаны.")
    added = 0
    db = await get_db()
    try:
        for s in slugs:
            ex = await (await db.execute("SELECT id FROM channels WHERE slug=?", (s,))).fetchone()
            if not ex:
                title, _ = await fetch_channel_web_posts(s, depth_days=1)
                if not title: continue
                await db.execute("INSERT INTO channels (user_id, slug, title, is_active, last_id) VALUES (?, ?, ?, 1, 0)", (uid, s, title))
                ex = await (await db.execute("SELECT id FROM channels WHERE slug=?", (s,))).fetchone()
                added += 1
            if ex:
                ok, _ = await check_channel_limit(uid, 1)
                await db.execute(
                    "INSERT INTO user_channel_state (user_id, channel_id, last_id, is_active) VALUES (?, ?, 0, ?) "
                    "ON CONFLICT(user_id, channel_id) DO UPDATE SET is_active=excluded.is_active",
                    (uid, ex["id"], 1 if ok else 0)
                )
        await db.commit()
    finally:
        await db.close()
    await state.clear()
    txt, kb = await render_channels_panel(uid)
    nl = chr(10)
    await m.answer(f"✅ Новых каналов в каталоге: <b>{added}</b> из {len(slugs)}{nl}{nl}{txt}", parse_mode="HTML", reply_markup=kb)

@dp.callback_query(F.data.startswith("ch:tog:"))
async def ch_toggle(cb: CallbackQuery):
    uid = cb.from_user.id
    if not await is_unlocked(uid):
        return await cb.answer("🔐 Требуется /start", show_alert=True)
    cid = int(cb.data.split(":")[-1])
    db = await get_db()
    try:
        row = await (await db.execute(
            "SELECT COALESCE(ucs.is_active, c.is_active, 1) AS cur_active "
            "FROM channels c LEFT JOIN user_channel_state ucs ON ucs.channel_id = c.id AND ucs.user_id = ? "
            "WHERE c.id = ?",
            (uid, cid)
        )).fetchone()
        if not row:
            return await cb.answer("Канал не найден", show_alert=True)
        cur_val = int(row["cur_active"] if row["cur_active"] is not None else 1)
        new_state = 0 if cur_val == 1 else 1
        if new_state == 1:
            ok, msg = await check_channel_limit(uid, 1)
            if not ok:
                return await cb.answer(msg, show_alert=True)
        await db.execute("DELETE FROM user_channel_state WHERE user_id=? AND channel_id=?", (uid, cid))
        await db.execute(
            "INSERT INTO user_channel_state (user_id, channel_id, last_id, is_active) VALUES (?, ?, 0, ?)",
            (uid, cid, new_state)
        )
        await db.commit()
    finally:
        await db.close()
    txt, kb = await render_channels_panel(uid)
    try:
        await cb.message.edit_text(txt, parse_mode="HTML", reply_markup=kb)
    except Exception as e:
        log.warning(f"ch_toggle edit_text fallback for {uid}: {e}")
        try:
            await cb.message.edit_reply_markup(reply_markup=kb)
        except Exception as e2:
            log.error(f"ch_toggle edit_reply_markup failed: {e2}")
    await cb.answer("✅ Канал включён" if new_state else "⏸ Канал выключен")

@dp.callback_query(F.data.startswith("ch:del:"))
async def ch_delete(cb: CallbackQuery):
    u = await get_user(cb.from_user.id)
    if not u or u["role"] != "admin":
        return await cb.answer("⛔️ Удаление из общего каталога доступно только администратору. Вы можете отключить канал для себя кнопкой Вкл/Выкл.", show_alert=True)
    cid = int(cb.data.split(":")[-1])
    db = await get_db()
    try:
        await db.execute("DELETE FROM user_channel_state WHERE channel_id=?", (cid,))
        await db.execute("DELETE FROM channels WHERE id=?", (cid,))
        await db.commit()
    finally:
        await db.close()
    txt, kb = await render_channels_panel(cb.from_user.id)
    await cb.message.edit_text(txt, parse_mode="HTML", reply_markup=kb)
    await cb.answer("Канал удалён из общего каталога")

@dp.callback_query(F.data.startswith(("ch:ed:", "ch:edt:")))
async def ch_ask_edit(cb: CallbackQuery, state: FSMContext):
    u = await get_user(cb.from_user.id)
    if not u or u["role"] != "admin":
        return await cb.answer("⛔️ Редактирование общего каталога доступно только администратору", show_alert=True)
    cid = int(cb.data.split(":")[-1])
    await state.set_state(States.ch_edit_slug)
    await state.update_data(cid=cid)
    await cb.message.answer("✏️ Введите новый @username или ссылку:")
    await cb.answer()

@dp.message(States.ch_edit_slug)
async def ch_save_edit(m: Message, state: FSMContext):
    if not m.text: return
    slugs = parse_channel_list(m.text)
    if not slugs: return await m.answer("⚠️ Некорректный формат.")
    slug = slugs
    title, _ = await fetch_channel_web_posts(slug, depth_days=1)
    if not title: return await m.answer("❌ Канал недоступен.")
    data = await state.get_data()
    db = await get_db()
    try:
        await db.execute("DELETE FROM user_channel_state WHERE channel_id=?", (data["cid"],))
        await db.execute("UPDATE channels SET slug=?, title=?, last_id=0 WHERE id=?", (slug, title, data["cid"]))
        await db.commit()
    finally:
        await db.close()
    await state.clear()
    txt, kb = await render_channels_panel(m.from_user.id)
    await m.answer(txt, parse_mode="HTML", reply_markup=kb)

async def render_keywords_panel(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    db = await get_db()
    try:
        sets = [dict(r) for r in await (await db.execute("SELECT * FROM keyword_sets WHERE user_id=? ORDER BY id", (user_id,))).fetchall()]
    finally:
        await db.close()
    lines = ["🏷 <b>Списки ключевых слов</b> (можно выбрать несколько):\n"]
    kb = []
    for s in sets:
        mark = "✅ Включён" if s["is_active"] else "⬜️ Выкл"
        lines.append(f"• <b>{html.escape(s['name'])}</b> [{mark}]:\n  <code>{html.escape(s['keywords'])}</code>")
        kb.append([InlineKeyboardButton(text=f"{'✅' if s['is_active'] else '⬜️'} {s['name']}", callback_data=f"kw:tog:{s['id']}"), InlineKeyboardButton(text="✏️ Ред.", callback_data=f"kw:edt:{s['id']}"), InlineKeyboardButton(text="🗑 Удал.", callback_data=f"kw:del:{s['id']}")])
    kb.append([InlineKeyboardButton(text="➕ Создать новый список слов", callback_data="kw:new")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb)

@dp.message(F.text == "🏷 Ключевые слова")
async def kw_menu(m: Message, state: FSMContext):
    if not await is_unlocked(m.from_user.id): return await m.answer("🔐 Сначала /start.")
    await state.clear()
    txt, kb = await render_keywords_panel(m.from_user.id)
    await m.answer(txt, parse_mode="HTML", reply_markup=kb)

@dp.callback_query(F.data == "kw:new")
async def kw_ask_name(cb: CallbackQuery, state: FSMContext):
    await state.set_state(States.kw_create_name)
    await cb.message.answer("✏️ Название нового списка:")
    await cb.answer()

@dp.message(States.kw_create_name)
async def kw_save_name(m: Message, state: FSMContext):
    if m.text and len(m.text.strip()) >= 2:
        await state.update_data(kw_name=re.sub(r"[\x00-\x1f|]", "", m.text).strip()[:50])
        await state.set_state(States.kw_create_tags)
        await m.answer("🏷 Ключевые слова через запятую:")

@dp.message(States.kw_create_tags)
async def kw_save_tags(m: Message, state: FSMContext):
    if m.text and len(m.text.strip()) >= 2:
        uid = m.from_user.id
        tags = re.sub(r"[\x00-\x1f|]", "", m.text).strip()[:500]
        d = await state.get_data()
        db = await get_db()
        try:
            await db.execute("INSERT INTO keyword_sets (user_id, name, keywords, is_active) VALUES (?, ?, ?, 1) ON CONFLICT(user_id, name) DO UPDATE SET keywords=excluded.keywords, is_active=1", (uid, d["kw_name"], tags))
            await db.commit()
        finally:
            await db.close()
        await state.clear()
        txt, kb = await render_keywords_panel(uid)
        await m.answer(txt, parse_mode="HTML", reply_markup=kb)

@dp.callback_query(F.data.startswith("kw:tog:"))
async def kw_toggle(cb: CallbackQuery):
    uid = cb.from_user.id
    kid = int(cb.data.split(":")[-1])
    db = await get_db()
    try:
        await db.execute("UPDATE keyword_sets SET is_active = 1 - is_active WHERE id=?", (kid, uid))
        await db.commit()
    finally:
        await db.close()
    txt, kb = await render_keywords_panel(uid)
    await cb.message.edit_text(txt, parse_mode="HTML", reply_markup=kb)
    await cb.answer()

@dp.callback_query(F.data.startswith("kw:edt:"))
async def kw_ask_edit(cb: CallbackQuery, state: FSMContext):
    kid = int(cb.data.split(":")[-1])
    await state.set_state(States.kw_edit_tags)
    await state.update_data(edit_kw_id=kid)
    await cb.message.answer("✏️ Отправьте новый состав слов через запятую:")
    await cb.answer()

@dp.message(States.kw_edit_tags)
async def kw_save_edit(m: Message, state: FSMContext):
    if m.text and len(m.text.strip()) >= 2:
        uid = m.from_user.id
        tags = re.sub(r"[\x00-\x1f|]", "", m.text).strip()[:500]
        d = await state.get_data()
        db = await get_db()
        try:
            await db.execute("UPDATE keyword_sets SET keywords=? WHERE id=?", (tags, d["edit_kw_id"], uid))
            await db.commit()
        finally:
            await db.close()
        await state.clear()
        txt, kb = await render_keywords_panel(uid)
        await m.answer(txt, parse_mode="HTML", reply_markup=kb)

@dp.callback_query(F.data.startswith("kw:del:"))
async def kw_delete(cb: CallbackQuery):
    uid = cb.from_user.id
    kid = int(cb.data.split(":")[-1])
    db = await get_db()
    try:
        await db.execute("DELETE FROM keyword_sets WHERE id=?", (kid, uid))
        await db.commit()
    finally:
        await db.close()
    txt, kb = await render_keywords_panel(uid)
    await cb.message.edit_text(txt, parse_mode="HTML", reply_markup=kb)
    await cb.answer()

async def check_channel_limit(user_id: int, add_count: int = 1) -> tuple[bool, str]:
    u = await get_user(user_id)
    if not u or u["channel_limit"] is None:
        return True, ""
    db = await get_db()
    try:
        cnt = (await (await db.execute(
            "SELECT COUNT(*) as c FROM channels c LEFT JOIN user_channel_state ucs ON ucs.channel_id = c.id AND ucs.user_id = ? "
            "WHERE COALESCE(ucs.is_active, c.is_active) = 1",
            (user_id,)
        )).fetchone())["c"]
    finally:
        await db.close()
    if cnt + add_count > u["channel_limit"]:
        return False, f"⚠️ Лимит активных каналов ({cnt}/{u['channel_limit']}). Отключите ненужные или обратитесь к администратору."
    return True, ""

async def render_keywords_panel(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    db = await get_db()
    try:
        sets = [dict(r) for r in await (await db.execute("SELECT * FROM keyword_sets WHERE user_id=? ORDER BY id", (user_id,))).fetchall()]
    finally:
        await db.close()
    lines = ["🏷 <b>Списки ключевых слов</b> (можно выбрать несколько):\n"]
    kb = []
    for s in sets:
        mark = "✅ Включён" if s["is_active"] else "⬜️ Выкл"
        lines.append(f"• <b>{html.escape(s['name'])}</b> [{mark}]:\n  <code>{html.escape(s['keywords'])}</code>")
        kb.append([InlineKeyboardButton(text=f"{'✅' if s['is_active'] else '⬜️'} {s['name']}", callback_data=f"kw:tog:{s['id']}"), InlineKeyboardButton(text="✏️ Ред.", callback_data=f"kw:edt:{s['id']}"), InlineKeyboardButton(text="🗑 Удал.", callback_data=f"kw:del:{s['id']}")])
    kb.append([InlineKeyboardButton(text="➕ Создать новый список слов", callback_data="kw:new")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb)

@dp.message(F.text == "🏷 Ключевые слова")
async def kw_menu(m: Message, state: FSMContext):
    if not await is_unlocked(m.from_user.id): return await m.answer("🔐 Сначала /start.")
    await state.clear()
    txt, kb = await render_keywords_panel(m.from_user.id)
    await m.answer(txt, parse_mode="HTML", reply_markup=kb)

@dp.callback_query(F.data == "kw:new")
async def kw_ask_name(cb: CallbackQuery, state: FSMContext):
    await state.set_state(States.kw_create_name)
    await cb.message.answer("✏️ Название нового списка:")
    await cb.answer()

@dp.message(States.kw_create_name)
async def kw_save_name(m: Message, state: FSMContext):
    if m.text and len(m.text.strip()) >= 2:
        await state.update_data(kw_name=re.sub(r"[\x00-\x1f|]", "", m.text).strip()[:50])
        await state.set_state(States.kw_create_tags)
        await m.answer("🏷 Ключевые слова через запятую:")

@dp.message(States.kw_create_tags)
async def kw_save_tags(m: Message, state: FSMContext):
    if m.text and len(m.text.strip()) >= 2:
        uid = m.from_user.id
        tags = re.sub(r"[\x00-\x1f|]", "", m.text).strip()[:500]
        d = await state.get_data()
        db = await get_db()
        try:
            await db.execute("INSERT INTO keyword_sets (user_id, name, keywords, is_active) VALUES (?, ?, ?, 1) ON CONFLICT(user_id, name) DO UPDATE SET keywords=excluded.keywords, is_active=1", (uid, d["kw_name"], tags))
            await db.commit()
        finally:
            await db.close()
        await state.clear()
        txt, kb = await render_keywords_panel(uid)
        await m.answer(txt, parse_mode="HTML", reply_markup=kb)

@dp.callback_query(F.data.startswith("kw:tog:"))
async def kw_toggle(cb: CallbackQuery):
    uid = cb.from_user.id
    kid = int(cb.data.split(":")[-1])
    db = await get_db()
    try:
        await db.execute("UPDATE keyword_sets SET is_active = 1 - is_active WHERE id=?", (kid, uid))
        await db.commit()
    finally:
        await db.close()
    txt, kb = await render_keywords_panel(uid)
    await cb.message.edit_text(txt, parse_mode="HTML", reply_markup=kb)
    await cb.answer()

@dp.callback_query(F.data.startswith("kw:edt:"))
async def kw_ask_edit(cb: CallbackQuery, state: FSMContext):
    kid = int(cb.data.split(":")[-1])
    await state.set_state(States.kw_edit_tags)
    await state.update_data(edit_kw_id=kid)
    await cb.message.answer("✏️ Отправьте новый состав слов через запятую:")
    await cb.answer()

@dp.message(States.kw_edit_tags)
async def kw_save_edit(m: Message, state: FSMContext):
    if m.text and len(m.text.strip()) >= 2:
        uid = m.from_user.id
        tags = re.sub(r"[\x00-\x1f|]", "", m.text).strip()[:500]
        d = await state.get_data()
        db = await get_db()
        try:
            await db.execute("UPDATE keyword_sets SET keywords=? WHERE id=?", (tags, d["edit_kw_id"], uid))
            await db.commit()
        finally:
            await db.close()
        await state.clear()
        txt, kb = await render_keywords_panel(uid)
        await m.answer(txt, parse_mode="HTML", reply_markup=kb)

@dp.callback_query(F.data.startswith("kw:del:"))
async def kw_delete(cb: CallbackQuery):
    uid = cb.from_user.id
    kid = int(cb.data.split(":")[-1])
    db = await get_db()
    try:
        await db.execute("DELETE FROM keyword_sets WHERE id=?", (kid, uid))
        await db.commit()
    finally:
        await db.close()
    txt, kb = await render_keywords_panel(uid)
    await cb.message.edit_text(txt, parse_mode="HTML", reply_markup=kb)
    await cb.answer()


@dp.message(F.text == "✉️ Шаблон")
async def tpl_btn(m: Message, state: FSMContext):
    uid = m.from_user.id
    if not await is_unlocked(uid): return await m.answer("🔐 Сначала /start.")
    p = await get_profile(uid)
    await state.set_state(States.tpl)
    await m.answer(f"✉️ Шаблон:\n<pre>{html.escape(p['tpl'])}</pre>\nОтправьте новый:", parse_mode="HTML")

@dp.message(States.tpl)
async def tpl_save(m: Message, state: FSMContext):
    if m.text:
        uid = m.from_user.id
        db = await get_db()
        try:
            await db.execute("UPDATE profile SET tpl=? WHERE user_id=?", (m.text.strip()[:2000], uid))
            await db.commit()
        finally:
            await db.close()
        await state.clear()
        await m.answer("✅ Сохранено.", reply_markup=await main_kb(uid))

async def render_settings_panel(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    p = await get_profile(user_id)
    has_cust = bool(p["custom_cloud_url"] and p["custom_cloud_key"] and p["custom_cloud_model"])
    sw_list = parse_stop_words(p.get("stop_words") or "")
    llm_str = f"Своя ({p['custom_cloud_model']})" if has_cust else (f"Локальная ({LOCAL_MODEL})" if p.get("mod_llm_mode") == "local" else "Облачная LLM")
    txt = (
        f"⚙️ <b>Настройки:</b>\n"
        f"• Глубина: <b>{p['search_depth_days']} дн.</b>\n"
        f"• Мин. балл: <b>{p['min_score']}/10</b>\n"
        f"• Стоп-слова: <b>{len(sw_list)} шт.</b>\n"
        f"• LLM: <b>{html.escape(llm_str)}</b>"
    )
    rows = [
        [InlineKeyboardButton(text="📅 Глубина поиска", callback_data="cfg:depth"), InlineKeyboardButton(text="🎯 Мин. балл", callback_data="cs")],
        [InlineKeyboardButton(text=f"🚫 Стоп-слова ({len(sw_list)})", callback_data="cfg:sw")],
        [InlineKeyboardButton(text="🖥 Локальная LLM", callback_data="cfg:llm:local"), InlineKeyboardButton(text="☁️ Облачная LLM", callback_data="cfg:llm:cloud")],
        [InlineKeyboardButton(text="🔗 Свой URL", callback_data="cfg:curl"), InlineKeyboardButton(text="🔑 Свой Key", callback_data="cfg:ckey"), InlineKeyboardButton(text="🤖 Своя Model", callback_data="cfg:cmod")],
    ]
    return txt, InlineKeyboardMarkup(inline_keyboard=rows)

async def render_stopwords_panel(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    p = await get_profile(user_id)
    sw_list = parse_stop_words(p.get("stop_words") or "")
    body = f"<code>{html.escape(', '.join(sw_list))}</code>" if sw_list else "<i>Ваш список пуст. Посты фильтруются только нейросетью.</i>"
    txt = (
        f"🚫 <b>Ваши персональные стоп-слова</b> (срабатывают до обращения к LLM):\n\n"
        f"{body}\n\n"
        f"<i>Нажмите на слово ниже, чтобы удалить его, или добавьте новые. Слова от 5 букв автоматически учитывают падежи.</i>"
    )
    rows = []
    # Кнопки точечного удаления отдельных стоп-слов (по 3 в ряд)
    for i in range(0, len(sw_list), 3):
        chunk = sw_list[i:i+3]
        rows.append([InlineKeyboardButton(text=f"❌ {w}", callback_data=f"sw:del:{i+j}") for j, w in enumerate(chunk)])
    rows.append([InlineKeyboardButton(text="➕ Добавить стоп-слова", callback_data="sw:add")])
    rows.append([InlineKeyboardButton(text="⚡ Базовый пресет (Junior/стажёр)", callback_data="sw:preset")])
    rows.append([InlineKeyboardButton(text="🗑 Очистить всё", callback_data="sw:clear"), InlineKeyboardButton(text="⬅️ Назад", callback_data="sw:back")])
    return txt, InlineKeyboardMarkup(inline_keyboard=rows)

@dp.callback_query(F.data == "cfg:sw")
async def cfg_sw_menu(cb: CallbackQuery):
    uid = cb.from_user.id
    if not await is_unlocked(uid): return await cb.answer("🔐 Требуется /start", show_alert=True)
    txt, kb = await render_stopwords_panel(uid)
    await cb.message.edit_text(txt, parse_mode="HTML", reply_markup=kb)
    await cb.answer()

@dp.callback_query(F.data == "sw:back")
async def sw_back_cb(cb: CallbackQuery):
    uid = cb.from_user.id
    if not await is_unlocked(uid): return await cb.answer("🔐 Требуется /start", show_alert=True)
    txt, kb = await render_settings_panel(uid)
    warn = ""
    if mode == "cloud":
        try:
            await get_user_llm(uid)
        except Exception as e:
            warn = f"\n\n⚠️ <b>Внимание:</b> {html.escape(str(e))}"
    await cb.message.edit_text(txt + warn, parse_mode="HTML", reply_markup=kb)
    await cb.answer("Режим LLM обновлён")

@dp.callback_query(F.data.startswith("sw:del:"))
async def sw_delete_one(cb: CallbackQuery):
    uid = cb.from_user.id
    if not await is_unlocked(uid): return await cb.answer("🔐 Требуется /start", show_alert=True)
    idx = int(cb.data.split(":")[-1])
    p = await get_profile(uid)
    cur = parse_stop_words(p.get("stop_words") or "")
    if 0 <= idx < len(cur):
        removed = cur.pop(idx)
        db = await get_db()
        try:
            await db.execute("UPDATE profile SET stop_words=? WHERE user_id=?", (", ".join(cur), uid))
            await db.commit()
        finally:
            await db.close()
        await cb.answer(f"Удалено: {removed}")
    else:
        await cb.answer()
    txt, kb = await render_stopwords_panel(uid)
    await cb.message.edit_text(txt, parse_mode="HTML", reply_markup=kb)

@dp.callback_query(F.data == "sw:add")
async def sw_ask_add(cb: CallbackQuery, state: FSMContext):
    if not await is_unlocked(cb.from_user.id): return await cb.answer("🔐 Требуется /start", show_alert=True)
    await state.set_state(States.stop_words_input)
    await cb.message.answer("🚫 Отправьте ваши стоп-слова через запятую или с новой строки (например: <code>Junior, стажёр, релокация, 1С</code>):", parse_mode="HTML")
    await cb.answer()

@dp.message(States.stop_words_input)
async def sw_save_add(m: Message, state: FSMContext):
    if m.text:
        uid = m.from_user.id
        if not await is_unlocked(uid): return
        p = await get_profile(uid)
        cur = parse_stop_words(p.get("stop_words") or "")
        added = parse_stop_words(m.text)
        merged = list(dict.fromkeys(cur + [w for w in added if w.lower() not in [x.lower() for x in cur]]))
        db = await get_db()
        try:
            await db.execute("UPDATE profile SET stop_words=? WHERE user_id=?", (", ".join(merged), uid))
            await db.commit()
        finally:
            await db.close()
        await state.clear()
        txt, kb = await render_stopwords_panel(uid)
        await m.answer(f"✅ Добавлено слов: <b>{len(merged) - len(cur)}</b>\n\n{txt}", parse_mode="HTML", reply_markup=kb)

@dp.callback_query(F.data == "sw:preset")
async def sw_apply_preset(cb: CallbackQuery):
    uid = cb.from_user.id
    if not await is_unlocked(uid): return await cb.answer("🔐 Требуется /start", show_alert=True)
    p = await get_profile(uid)
    cur = parse_stop_words(p.get("stop_words") or "")
    preset = ["Junior", "стажёр", "интерн", "без опыта", "ищу работу", "#резюме"]
    merged = list(dict.fromkeys(cur + [w for w in preset if w.lower() not in [x.lower() for x in cur]]))
    db = await get_db()
    try:
        await db.execute("UPDATE profile SET stop_words=? WHERE user_id=?", (", ".join(merged), uid))
        await db.commit()
    finally:
        await db.close()
    txt, kb = await render_stopwords_panel(uid)
    await cb.message.edit_text(txt, parse_mode="HTML", reply_markup=kb)
    await cb.answer("Базовый пресет добавлен")

@dp.callback_query(F.data == "sw:clear")
async def sw_clear_all(cb: CallbackQuery):
    uid = cb.from_user.id
    if not await is_unlocked(uid): return await cb.answer("🔐 Требуется /start", show_alert=True)
    db = await get_db()
    try:
        await db.execute("UPDATE profile SET stop_words='' WHERE user_id=?", (uid,))
        await db.commit()
    finally:
        await db.close()
    txt, kb = await render_stopwords_panel(uid)
    await cb.message.edit_text(txt, parse_mode="HTML", reply_markup=kb)
    await cb.answer("Список стоп-слов очищен")
@dp.message(F.text == "⚙️ Настройки")
async def cfg_btn(m: Message):
    uid = m.from_user.id
    if not await is_unlocked(uid): return await m.answer("🔐 Сначала /start.")
    txt, kb = await render_settings_panel(uid)
    await m.answer(txt, parse_mode="HTML", reply_markup=kb)

@dp.callback_query(F.data.startswith("cfg:llm:"))
async def cfg_llm_sw(cb: CallbackQuery):
    uid = cb.from_user.id
    if not await is_unlocked(uid):
        return await cb.answer("🔐 Требуется /start", show_alert=True)
    mode = cb.data.split(":")[-1]
    db = await get_db()
    try:
        await db.execute("UPDATE profile SET mod_llm_mode=? WHERE user_id=?", (mode, uid))
        await db.commit()
    finally:
        await db.close()

    txt, kb = await render_settings_panel(uid)
    warn = ""
    alert_text = "Режим LLM обновлён"
    show_popup = False
    if mode == "cloud":
        try:
            await get_user_llm(uid)
        except Exception as e:
            warn = f"\n\n⚠️ <b>Внимание:</b> {html.escape(str(e))}"
            alert_text = f"⚠️ {str(e)}"
            show_popup = True
    try:
        await cb.message.edit_text(txt + warn, parse_mode="HTML", reply_markup=kb)
    except Exception:
        pass
    await cb.answer(alert_text[:195], show_alert=show_popup)

@dp.callback_query(F.data.in_({"cfg:curl", "cfg:ckey", "cfg:cmod"}))
async def cfg_c_ask(cb: CallbackQuery, state: FSMContext):
    m_map = {"cfg:curl": (States.cloud_url, "🔗 Введите Base URL:"), "cfg:ckey": (States.cloud_key, "🔑 Введите API Key:"), "cfg:cmod": (States.cloud_model, "🤖 Введите имя модели:")}
    st, msg = m_map[cb.data]
    await state.set_state(st)
    await cb.message.answer(msg)
    await cb.answer()
@dp.message(States.cloud_url)
async def cfg_c_url(m: Message, state: FSMContext):
    if m.text and m.text.strip().startswith("http"):
        uid = m.from_user.id
        db = await get_db()
        try:
            await db.execute("UPDATE profile SET custom_cloud_url=? WHERE user_id=?", (m.text.strip(), uid))
            await db.commit()
        finally:
            await db.close()
        await state.clear()
        txt, kb = await render_settings_panel(uid)
        await m.answer(txt, parse_mode="HTML", reply_markup=kb)

@dp.message(States.cloud_key)
async def cfg_c_key(m: Message, state: FSMContext):
    if m.text and len(m.text.strip()) >= 8:
        uid = m.from_user.id
        db = await get_db()
        try:
            await db.execute("UPDATE profile SET custom_cloud_key=? WHERE user_id=?", (m.text.strip(), uid))
            await db.commit()
        finally:
            await db.close()
        try: await m.delete()
        except Exception: pass
        await state.clear()
        txt, kb = await render_settings_panel(uid)
        await m.answer(txt, parse_mode="HTML", reply_markup=kb)

@dp.message(States.cloud_model)
async def cfg_c_mod(m: Message, state: FSMContext):
    if m.text and len(m.text.strip()) >= 2:
        uid = m.from_user.id
        db = await get_db()
        try:
            await db.execute("UPDATE profile SET custom_cloud_model=? WHERE user_id=?", (m.text.strip(), uid))
            await db.commit()
        finally:
            await db.close()
        await state.clear()
        txt, kb = await render_settings_panel(uid)
        await m.answer(txt, parse_mode="HTML", reply_markup=kb)

@dp.callback_query(F.data == "cfg:depth")
async def cfg_d_menu(cb: CallbackQuery):
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="1 дн.", callback_data="cfg:ds:1"), InlineKeyboardButton(text="7 дн.", callback_data="cfg:ds:7"), InlineKeyboardButton(text="14 дн.", callback_data="cfg:ds:14")], [InlineKeyboardButton(text="✏️ В днях", callback_data="cfg:di:d"), InlineKeyboardButton(text="✏️ В неделях", callback_data="cfg:di:w")]])
    await cb.message.answer("📅 Выберите глубину поиска:", reply_markup=kb)
    await cb.answer()

@dp.callback_query(F.data.startswith("cfg:ds:"))
async def cfg_d_set(cb: CallbackQuery):
    uid = cb.from_user.id
    days = int(cb.data.split(":")[-1])
    db = await get_db()
    try:
        await db.execute("UPDATE profile SET search_depth_days=? WHERE user_id=?", (days, uid))
        await db.execute("UPDATE channels SET last_id=0 WHERE user_id=?", (uid,))
        await db.commit()
    finally:
        await db.close()
    txt, kb = await render_settings_panel(uid)
    await cb.message.edit_text(txt, parse_mode="HTML", reply_markup=kb)
    await cb.answer()

@dp.callback_query(F.data.startswith("cfg:di:"))
async def cfg_d_inp(cb: CallbackQuery, state: FSMContext):
    u = cb.data.split(":")[-1]
    await state.set_state(States.depth_days if u == "d" else States.depth_weeks)
    await cb.message.answer("Введите число:")
    await cb.answer()

@dp.message(States.depth_days)
async def cfg_d_days(m: Message, state: FSMContext):
    if m.text and m.text.strip().isdigit() and 1 <= int(m.text.strip()) <= 90:
        uid = m.from_user.id
        db = await get_db()
        try:
            await db.execute("UPDATE profile SET search_depth_days=? WHERE user_id=?", (int(m.text.strip()), uid))
            await db.execute("UPDATE channels SET last_id=0 WHERE user_id=?", (uid,))
            await db.commit()
        finally:
            await db.close()
        await state.clear()
        txt, kb = await render_settings_panel(uid)
        await m.answer(txt, parse_mode="HTML", reply_markup=kb)

@dp.message(States.depth_weeks)
async def cfg_d_weeks(m: Message, state: FSMContext):
    if m.text and m.text.strip().isdigit() and 1 <= int(m.text.strip()) <= 12:
        uid = m.from_user.id
        db = await get_db()
        try:
            await db.execute("UPDATE profile SET search_depth_days=? WHERE user_id=?", (int(m.text.strip()) * 7, uid))
            await db.execute("UPDATE channels SET last_id=0 WHERE user_id=?", (uid,))
            await db.commit()
        finally:
            await db.close()
        await state.clear()
        txt, kb = await render_settings_panel(uid)
        await m.answer(txt, parse_mode="HTML", reply_markup=kb)

@dp.callback_query(F.data == "cs")
async def cfg_s_ask(cb: CallbackQuery, state: FSMContext):
    await state.set_state(States.score)
    await cb.message.answer("Введите минимальный балл (1-10):")
    await cb.answer()

@dp.message(States.score)
async def cfg_s_save(m: Message, state: FSMContext):
    if m.text and m.text.strip().isdigit() and 1 <= int(m.text.strip()) <= 10:
        uid = m.from_user.id
        db = await get_db()
        try:
            await db.execute("UPDATE profile SET min_score=? WHERE user_id=?", (int(m.text.strip()), uid))
            await db.commit()
        finally:
            await db.close()
        await state.clear()
        await m.answer("✅ Сохранено.", reply_markup=await main_kb(uid))

BOT_USERNAME_CACHE: Optional[str] = None

async def get_bot_username() -> str:
    global BOT_USERNAME_CACHE
    if not BOT_USERNAME_CACHE:
        me = await bot.get_me()
        BOT_USERNAME_CACHE = me.username or ""
    return BOT_USERNAME_CACHE

async def render_users_panel() -> tuple[str, InlineKeyboardMarkup]:
    bot_uname = await get_bot_username()
    db = await get_db()
    try:
        users = [dict(r) for r in await (await db.execute("SELECT * FROM users ORDER BY created_at")).fetchall()]
        invs = [dict(r) for r in await (await db.execute("SELECT * FROM invites WHERE used_by IS NULL")).fetchall()]
    finally:
        await db.close()
    lines = ["👥 <b>Пользователи системы:</b>\n"]
    kb = [[InlineKeyboardButton(text="🎟 Создать инвайт", callback_data="usr:inv")]]
    for u in users:
        lim = f"{u['channel_limit']} кан." if u["channel_limit"] is not None else "без лимита"
        lines.append(f"• <b>{u['public_uid']}</b> (ID: <code>{u['user_id']}</code>) | {lim} | {'🟢' if u['is_active'] else '🔴'}")
        if u["role"] != "admin":
            kb.append([InlineKeyboardButton(text=f"📊 Лимит {u['public_uid']}", callback_data=f"usr:lim:{u['user_id']}"), InlineKeyboardButton(text="🚫/✅", callback_data=f"usr:tog:{u['user_id']}")])
    if invs:
        lines.append("\n🎟 <b>Активные инвайты (нажмите для копирования):</b>")
        for i in invs:
            code_str = i["code"]
            if bot_uname:
                lines.append(f"• <code>{code_str}</code> — <code>{'/'.join(['https:/', 't.me', bot_uname.lstrip('@')])}?start={code_str}</code>")
            else:
                lines.append(f"• <code>{code_str}</code>")
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb)

@dp.message(F.text == "👥 Пользователи")
async def users_menu(m: Message, state: FSMContext):
    u = await get_user(m.from_user.id)
    if u and u["role"] == "admin":
        await state.clear()
        txt, kb = await render_users_panel()
        await m.answer(txt, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)

@dp.callback_query(F.data == "usr:inv")
async def usr_inv(cb: CallbackQuery):
    u = await get_user(cb.from_user.id)
    if not u or u["role"] != "admin": return
    code = f"INV-{secrets.token_hex(4).upper()}"
    db = await get_db()
    try:
        await db.execute("INSERT INTO invites (code, created_at) VALUES (?, ?)", (code, datetime.now().isoformat()))
        await db.commit()
    finally:
        await db.close()
    bot_uname = await get_bot_username()
    link_block = f"\n🔗 Ссылка для входа в 1 клик:\n<code>{'/'.join(['https:/', 't.me', bot_uname.lstrip('@')])}?start={code}</code>" if bot_uname else ""
    txt, kb = await render_users_panel()
    await cb.message.edit_text(f"🎟 Создан инвайт-код: <code>{code}</code>{link_block}\n\n{txt}", parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    await cb.answer("Инвайт и ссылка созданы")
@dp.callback_query(F.data.startswith("usr:tog:"))
async def usr_tog(cb: CallbackQuery):
    u = await get_user(cb.from_user.id)
    if not u or u["role"] != "admin": return
    tid = int(cb.data.split(":")[-1])
    db = await get_db()
    try:
        await db.execute("UPDATE users SET is_active = 1 - is_active WHERE user_id=? AND role != 'admin'", (tid,))
        await db.commit()
    finally:
        await db.close()
    txt, kb = await render_users_panel()
    await cb.message.edit_text(txt, parse_mode="HTML", reply_markup=kb)
    await cb.answer()
@dp.callback_query(F.data.startswith("usr:lim:"))
async def usr_lim_ask(cb: CallbackQuery, state: FSMContext):
    u = await get_user(cb.from_user.id)
    if not u or u["role"] != "admin": return
    await state.set_state(States.admin_set_limit)
    await state.update_data(limit_target_id=int(cb.data.split(":")[-1]))
    await cb.message.answer("📊 Введите лимит каналов (0 — снять лимит):")
    await cb.answer()

@dp.message(States.admin_set_limit)
async def usr_lim_save(m: Message, state: FSMContext):
    u = await get_user(m.from_user.id)
    if u and u["role"] == "admin" and m.text and m.text.strip().isdigit():
        val = int(m.text.strip())
        d = await state.get_data()
        db = await get_db()
        try:
            await db.execute("UPDATE users SET channel_limit=? WHERE user_id=?", (None if val == 0 else val, d["limit_target_id"]))
            await db.commit()
        finally:
            await db.close()
        await state.clear()
        txt, kb = await render_users_panel()
        await m.answer(txt, parse_mode="HTML", reply_markup=kb)

@dp.callback_query(F.data.startswith("v:"))
async def vac_cb(cb: CallbackQuery, state: FSMContext):
    uid = cb.from_user.id
    if not await is_unlocked(uid):
        return await cb.answer("🔐 Требуется /start", show_alert=True)

    # Формат: v:<act>:<tid>:<channel_slug>:<message_id>:<csrf>
    head_parts = cb.data.split(":", 3)
    if len(head_parts) < 4 or ":" not in head_parts[3]:
        return await cb.answer("Некорректный формат кнопки", show_alert=True)

    _, act, tid, tail = head_parts
    v_uid, csrf = tail.rsplit(":", 1)

    u = await get_user(uid)
    kw_names, kw_tags = await get_active_keywords(uid)
    db = await get_db()
    try:
        vac = await (await db.execute("SELECT csrf_token FROM vacancies WHERE user_id=? AND uid=?", (uid, v_uid))).fetchone()
    finally:
        await db.close()

    if not vac or not secrets.compare_digest(vac["csrf_token"], csrf):
        return await cb.answer("⚠️ Кнопка устарела или недействительна", show_alert=True)

    if act == "ed":
        await state.set_state(States.edit_letter)
        await state.update_data(uid=v_uid, tid=tid)
        await cb.message.answer("✏️ Отправьте новый текст сопроводительного письма:")
        return await cb.answer()

    new_status = "applied" if act == "ok" else "rejected"
    db = await get_db()
    try:
        await db.execute("UPDATE vacancies SET status=? WHERE user_id=? AND uid=?", (new_status, uid, v_uid))
        await db.commit()
    finally:
        await db.close()

    try:
        cfg = {"configurable": {"thread_id": tid}}
        await graph.aupdate_state(cfg, {"user_id": uid, "decisions": {v_uid: new_status}})
    except Exception as e:
        log.warning(f"Чекпоинт графа {tid} не обновлён (статус в БД сохранён): {e}")

    if u:
        log_search_operation(u["public_uid"], "РЕШЕНИЕ_ПОЛЬЗОВАТЕЛЯ", f"[{kw_names}] {kw_tags}", f"{v_uid} -> {new_status}")

    if act == "ok":
        await cb.message.edit_text(cb.message.html_text + "\n\n✅ <b>Статус: Отклик отправлен</b>", parse_mode="HTML", disable_web_page_preview=True)
        await cb.answer("Отмечено как отправленное")
    else:
        try:
            await cb.message.delete()
        except Exception:
            await cb.message.edit_text(cb.message.html_text + "\n\n❌ <b>Статус: Пропущено</b>", parse_mode="HTML", disable_web_page_preview=True)
        await cb.answer("Вакансия пропущена и удалена из ленты")
@dp.message(States.edit_letter)
async def vac_ed_save(m: Message, state: FSMContext):
    if m.text:
        uid = m.from_user.id
        d = await state.get_data()
        cl = m.text.strip()[:2000]
        db = await get_db()
        try:
            await db.execute("UPDATE vacancies SET letter=? WHERE user_id=? AND uid=?", (cl, uid, d["uid"]))
            await db.commit()
            v = await (await db.execute("SELECT * FROM vacancies WHERE user_id=? AND uid=?", (uid, d["uid"]))).fetchone()
        finally:
            await db.close()
        await state.clear()
        if v:
            await m.answer(f"✉️ <b>Обновлено:</b>\n<pre>{html.escape(cl)}</pre>", parse_mode="HTML", reply_markup=vac_kb(d["tid"], d["uid"], v["csrf_token"], v["c_type"], v["c_val"]))

@dp.message(F.document)
async def global_doc(m: Message, state: FSMContext):
    if await is_unlocked(m.from_user.id) and (await state.get_state()) != States.ch_bulk.state:
        await res_save(m, state)

async def main():
    global graph
    validate_env_secrets()
    await init_db()
    b = StateGraph(GraphState)
    b.add_node("collect", collect_node)
    b.add_node("analyze", analyze_node)
    b.add_node("decision", decision_node)
    b.add_edge(START, "collect")
    b.add_edge("collect", "analyze")
    b.add_edge("analyze", "decision")
    b.add_edge("decision", END)
    async with AsyncSqliteSaver.from_conn_string("data/checkpoints.db") as cp:
        graph = b.compile(checkpointer=cp, interrupt_before=["decision"])
        sched = AsyncIOScheduler(timezone="Europe/Moscow")
        sched.add_job(run_scheduled_search_all, "cron", hour="10,12,14,16,18,20", minute=0)
        sched.add_job(run_scheduled_report_all, "cron", hour=20, minute=30)
        sched.start()
        log.info("Многопользовательский ИИ-агент успешно запущен!")
        await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
