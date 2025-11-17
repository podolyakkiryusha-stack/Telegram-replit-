#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Telegram bot — hybrid OpenFDA cache + original features.

Features:
- Questions storage (sqlite)
- Admin panel inside Telegram
- Pharmacies lookup (Overpass)
- Interaction checker:
    * local rules & synonyms
    * fuzzy mapping (rapidfuzz)
    * OpenFDA query on miss -> saved to local cache (fda_cache.sqlite)
- Reminders for medications (persisted in SQLite + JobQueue)
"""

import os
import logging
import sqlite3
import json
import re
from datetime import datetime, timedelta, time as dtime
from typing import Optional, Dict, Any, List

import httpx
from geopy.distance import geodesic
from rapidfuzz import process, fuzz

from telegram import (
    ReplyKeyboardMarkup, ReplyKeyboardRemove, InlineKeyboardButton,
    InlineKeyboardMarkup, Update, KeyboardButton
)
from telegram.ext import (
    ApplicationBuilder, ContextTypes, CommandHandler, MessageHandler,
    CallbackQueryHandler, filters
)

# ================== Settings ==================
TOKEN = "8414030524:AAEAuRaEi6V-xh2xSy5Y1u8X_e7dNebhW1I"  # <-- оставь свой токен
ADMIN_IDS = [348516917, 343772891]  # <-- при необходимости измени
DB_FILE = "bot_data.sqlite3"
SYNONYMS_FILE = "drug_synonyms.json"
OPENFDA_BASE = "https://api.fda.gov/drug/label.json"
FDA_CACHE_DB = "fda_cache.sqlite"

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ================== Bot DB (questions + reminders) ==================
def init_db():
    conn = sqlite3.connect(DB_FILE, check_same_thread=False)
    cur = conn.cursor()
    cur.execute("""
    CREATE TABLE IF NOT EXISTS questions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        question TEXT NOT NULL,
        attachments TEXT,
        status TEXT NOT NULL DEFAULT 'new',
        created_at TEXT NOT NULL
    )
    """)
    # reminders table
    cur.execute("""
    CREATE TABLE IF NOT EXISTS reminders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id INTEGER NOT NULL,
        drug TEXT NOT NULL,
        time_str TEXT,               -- "HH:MM" optional (for interval may be used to align)
        freq_type TEXT NOT NULL,     -- "daily" or "interval"
        interval_hours INTEGER,      -- for interval (e.g., 8,12,24)
        start_at TEXT,               -- ISO date when reminder starts
        end_at TEXT,                 -- ISO date when reminder ends (nullable)
        created_at TEXT NOT NULL
    )
    """)
    conn.commit()
    return conn

DB = init_db()

# Questions helpers (unchanged)
def add_question(user_id: int, question: str, attachments: Optional[list] = None) -> int:
    cur = DB.cursor()
    now = datetime.utcnow().isoformat()
    attach_json = json.dumps(attachments or [], ensure_ascii=False)
    cur.execute(
        "INSERT INTO questions (user_id, question, attachments, status, created_at) VALUES (?, ?, ?, ?, ?)",
        (user_id, question, attach_json, "new", now)
    )
    DB.commit()
    return cur.lastrowid

def get_all_questions(limit: int = 100, search: Optional[str] = None) -> list:
    cur = DB.cursor()
    if search:
        q = f"%{search}%"
        cur.execute(
            "SELECT id, user_id, question, attachments, status, created_at FROM questions "
            "WHERE question LIKE ? ORDER BY created_at DESC LIMIT ?",
            (q, limit)
        )
    else:
        cur.execute("SELECT id, user_id, question, attachments, status, created_at FROM questions ORDER BY created_at DESC LIMIT ?", (limit,))
    rows = cur.fetchall()
    questions = []
    for r in rows:
        questions.append({
            "id": r[0],
            "user_id": r[1],
            "question": r[2],
            "attachments": json.loads(r[3] or "[]"),
            "status": r[4],
            "created_at": r[5],
        })
    return questions

def get_question(qid: int) -> Optional[dict]:
    cur = DB.cursor()
    cur.execute("SELECT id, user_id, question, attachments, status, created_at FROM questions WHERE id = ?", (qid,))
    r = cur.fetchone()
    if not r:
        return None
    return {
        "id": r[0],
        "user_id": r[1],
        "question": r[2],
        "attachments": json.loads(r[3] or "[]"),
        "status": r[4],
        "created_at": r[5],
    }

def update_question_status(qid: int, status: str):
    cur = DB.cursor()
    cur.execute("UPDATE questions SET status = ? WHERE id = ?", (status, qid))
    DB.commit()

# Reminders DB helpers
def add_reminder_db(chat_id: int, drug: str, time_str: Optional[str], freq_type: str,
                    interval_hours: Optional[int], start_at: Optional[str], end_at: Optional[str]) -> int:
    cur = DB.cursor()
    now = datetime.utcnow().isoformat()
    cur.execute("""
        INSERT INTO reminders (chat_id, drug, time_str, freq_type, interval_hours, start_at, end_at, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (chat_id, drug, time_str, freq_type, interval_hours, start_at, end_at, now))
    DB.commit()
    return cur.lastrowid

def get_reminders_for_chat(chat_id: int) -> List[dict]:
    cur = DB.cursor()
    cur.execute("SELECT id, drug, time_str, freq_type, interval_hours, start_at, end_at, created_at FROM reminders WHERE chat_id = ? ORDER BY id", (chat_id,))
    rows = cur.fetchall()
    res = []
    for r in rows:
        res.append({
            "id": r[0],
            "drug": r[1],
            "time_str": r[2],
            "freq_type": r[3],
            "interval_hours": r[4],
            "start_at": r[5],
            "end_at": r[6],
            "created_at": r[7],
        })
    return res

def get_reminder(rem_id: int) -> Optional[dict]:
    cur = DB.cursor()
    cur.execute("SELECT id, chat_id, drug, time_str, freq_type, interval_hours, start_at, end_at, created_at FROM reminders WHERE id = ?", (rem_id,))
    r = cur.fetchone()
    if not r:
        return None
    return {
        "id": r[0],
        "chat_id": r[1],
        "drug": r[2],
        "time_str": r[3],
        "freq_type": r[4],
        "interval_hours": r[5],
        "start_at": r[6],
        "end_at": r[7],
        "created_at": r[8],
    }

def delete_reminder_db(rem_id: int):
    cur = DB.cursor()
    cur.execute("DELETE FROM reminders WHERE id = ?", (rem_id,))
    DB.commit()

# ================== UI keyboard (with reminders) ==================
def get_main_keyboard(is_admin=False):
    keyboard = [
        ["💬 Консультация специалиста"],
        ["💊 Сайт для заказа препаратов"],
        ["📍 Аптеки рядом"],
        ["🧪 Взаимодействие лекарств"],
        ["⏰ Напоминание о приёме", "📋 Мои напоминания"]
    ]
    if is_admin:
        keyboard.append(["⚙️ Админ-панель"])
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)

# ================== Synonyms load (unchanged) ==================
DEFAULT_SYNONYMS = {
    "нурофен": "ибупрофен",
    "ибупрофен": "ибупрофен",
    "advil": "ибупрофен",
    "аспирин": "аспирин",
    "aspirin": "аспирин",
    "парацетамол": "парацетамол",
    "paracetamol": "парацетамол",
    "пенталгин": "парацетамол",
    "виагра": "силденафил",
    "силденафил": "силденафил",
    "нитроглицерин": "нитроглицерин"
}

def load_synonyms(path: str = SYNONYMS_FILE) -> Dict[str, str]:
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            logger.info("Loaded synonyms (%d) from %s", len(data), path)
            normalized = {}
            for k, v in data.items():
                normalized[k.lower()] = v.lower() if isinstance(v, str) else v
            return normalized
        except Exception:
            logger.exception("Failed to load synonyms file, using defaults")
            return {k: v for k, v in DEFAULT_SYNONYMS.items()}
    else:
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(DEFAULT_SYNONYMS, f, ensure_ascii=False, indent=2)
            logger.info("Created template synonyms file at %s", path)
        except Exception:
            logger.exception("Failed to create synonyms file template")
        return {k: v for k, v in DEFAULT_SYNONYMS.items()}

DRUG_SYNONYMS = load_synonyms(SYNONYMS_FILE)
CANONICAL_NAMES = sorted(list(set(DRUG_SYNONYMS.values())))
KNOWN_DRUG_NAMES = list(set(list(DRUG_SYNONYMS.keys()) + CANONICAL_NAMES))

# ================== Interaction groups & rules (unchanged) ==================
DRUG_GROUPS = {
    "ибупрофен": "НПВС",
    "аспирин": "НПВС",
    "диклофенак": "НПВС",
    "парацетамол": "аналгетик",
    "силденафил": "ингибитор_фдэ5",
    "нитроглицерин": "нитраты",
}

INTERACTION_RULES = [
    { "pair": ("НПВС","НПВС"), "severity":"warning", "text":"⚠️ Одновременный приём двух НПВС повышает риск кровотечений и раздражения ЖКТ; проконсультируйтесь." },
    { "pair": ("нитраты","ингибитор_фдэ5"), "severity":"danger", "text":"❌ ОПАСНО: сочетание нитратов и ингибиторов ФДЭ-5 (напр., силденафил) может вызвать резкое падение АД." },
    { "pair": ("аналгетик","НПВС"), "severity":"ok", "text":"✅ Парацетамол и НПВС часто совместимы при соблюдении дозировок." },
    { "pair": ("нитроглицерин","силденафил"), "severity":"danger", "text":"❌ НИТРОГЛИЦЕРИН + СИЛДЕНАФИЛ — опасная комбинация (резкое падение давления)." }
]

def normalize_name(s: str) -> str:
    if not s:
        return ""
    s = s.lower().strip()
    s = s.replace("ё", "е")
    s = re.sub(r"[^\w\s\-\/]", " ", s)
    s = re.sub(r"\s+", " ", s)
    return s

def map_synonym(name: str) -> str:
    if not name:
        return ""
    n = normalize_name(name)
    if n in DRUG_SYNONYMS:
        return DRUG_SYNONYMS[n]
    candidate = process.extractOne(n, list(DRUG_SYNONYMS.keys()), scorer=fuzz.WRatio)
    if candidate and candidate[1] >= 80:
        return DRUG_SYNONYMS.get(candidate[0], candidate[0])
    cand2 = process.extractOne(n, CANONICAL_NAMES, scorer=fuzz.WRatio)
    if cand2 and cand2[1] >= 85:
        return cand2[0]
    return n

def get_group(substance: str) -> str:
    s = (substance or "").lower().strip()
    return DRUG_GROUPS.get(s, s)

def find_interaction_by_rules(a: str, b: str) -> Optional[dict]:
    a = a.lower().strip(); b = b.lower().strip()
    # substance-substance exact
    for rule in INTERACTION_RULES:
        p1, p2 = rule["pair"]
        if (a == p1 and b == p2) or (a == p2 and b == p1):
            return rule
    # group-group
    ga = get_group(a); gb = get_group(b)
    for rule in INTERACTION_RULES:
        p1, p2 = rule["pair"]
        if (ga == p1 and gb == p2) or (ga == p2 and gb == p1):
            return rule
    return None

# ================== Local simple fallback (old) ==================
def check_interaction_simple(drug1: str, drug2: str) -> str:
    d1 = (drug1 or "").strip().lower()
    d2 = (drug2 or "").strip().lower()
    interactions = {
        ("аспирин", "ибупрофен"): "⚠️ Нежелательное сочетание: повышается риск кровотечений.",
        ("нитроглицерин", "силденафил"): "❌ ОПАСНО: резкое падение давления.",
        ("парацетамол", "ибупрофен"): "✅ Совместимы при корректных дозировках.",
    }
    if (d1, d2) in interactions:
        return interactions[(d1, d2)]
    if (d2, d1) in interactions:
        return interactions[(d2, d1)]
    return f"ℹ️ Нет данных в локальной базе о взаимодействии между «{drug1}» и «{drug2}»."

# ================== FDA CACHE (SQLite) (unchanged) ==================
def init_fda_cache():
    conn = sqlite3.connect(FDA_CACHE_DB, check_same_thread=False)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS interactions_cache (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            drug1 TEXT NOT NULL,
            drug2 TEXT NOT NULL,
            result_short TEXT,
            result_full TEXT,
            updated_at TEXT NOT NULL
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_cache_pair ON interactions_cache(drug1, drug2);")
    conn.commit()
    return conn

FDA_CACHE = init_fda_cache()

def cache_get(drug1: str, drug2: str) -> Optional[dict]:
    cur = FDA_CACHE.cursor()
    cur.execute("""
        SELECT result_short, result_full FROM interactions_cache
        WHERE (drug1=? AND drug2=?) OR (drug1=? AND drug2=?)
        LIMIT 1
    """, (drug1, drug2, drug2, drug1))
    row = cur.fetchone()
    if not row:
        return None
    return {"short": row[0], "full": row[1]}

def cache_put(drug1: str, drug2: str, short: str, full: str):
    cur = FDA_CACHE.cursor()
    cur.execute("""
        INSERT INTO interactions_cache (drug1, drug2, result_short, result_full, updated_at)
        VALUES (?, ?, ?, ?, ?)
    """, (drug1, drug2, short, full, datetime.utcnow().isoformat()))
    FDA_CACHE.commit()

# ================== OpenFDA query (async) with cache usage (unchanged) ==================
async def openfda_interaction(drug1: str, drug2: str) -> Dict[str, Any]:
    # 1) try cache
    cached = cache_get(drug1, drug2)
    if cached:
        return {"short": cached["short"], "full": cached["full"], "found": True}

    # 2) query OpenFDA
    d1 = normalize_name(drug1)
    d2 = normalize_name(drug2)
    found = False
    short = ""
    full = ""
    async with httpx.AsyncClient(timeout=18) as client:
        try:
            # try searching some likely fields
            fields = ["interactions", "warnings", "precautions", "adverse_reactions", "contraindications"]
            for field in fields:
                q = f'{field}:"{d1}"'
                params = {"search": q, "limit": 5}
                r = await client.get(OPENFDA_BASE, params=params)
                if r.status_code != 200:
                    continue
                data = r.json()
                for res in data.get("results", []):
                    texts = []
                    def collect(o):
                        if isinstance(o, str):
                            texts.append(o)
                        elif isinstance(o, dict):
                            for v in o.values():
                                collect(v)
                        elif isinstance(o, list):
                            for it in o:
                                collect(it)
                    collect(res)
                    big = "\n".join(texts).lower()
                    if d2 in big:
                        found = True
                        idx = big.find(d2)
                        start = max(0, idx - 300)
                        end = min(len(big), idx + 300)
                        snippet = big[start:end].replace("\n", " ")
                        short = (snippet[:400] + "...") if len(snippet) > 400 else snippet
                        full = snippet
                        break
                if found:
                    break
            # fallback general search
            if not found:
                qboth = f'"{d1}"+{d2}'
                r2 = await client.get(OPENFDA_BASE, params={"search": qboth, "limit": 5})
                if r2.status_code == 200:
                    data2 = r2.json()
                    for res in data2.get("results", []):
                        texts = []
                        def collect(o):
                            if isinstance(o, str):
                                texts.append(o)
                            elif isinstance(o, dict):
                                for v in o.values():
                                    collect(v)
                            elif isinstance(o, list):
                                for it in o:
                                    collect(it)
                        collect(res)
                        big = "\n".join(texts).lower()
                        if d1 in big and d2 in big:
                            found = True
                            idx = big.find(d2) if big.find(d2) != -1 else big.find(d1)
                            start = max(0, idx - 300)
                            end = min(len(big), idx + 300)
                            snippet = big[start:end].replace("\n", " ")
                            short = (snippet[:400] + "...") if len(snippet) > 400 else snippet
                            full = snippet
                            break
        except Exception as e:
            logger.exception("OpenFDA error")
            return {"short": f"Ошибка при обращении к OpenFDA: {e}", "full": "", "found": False}

    if found:
        try:
            cache_put(drug1, drug2, short, full)
        except Exception:
            logger.exception("Failed to cache OpenFDA result")
        return {"short": short, "full": full, "found": True}
    return {"short": "", "full": "", "found": False}

# ================== Unified enhanced checker (unchanged) ==================
async def check_interaction_enhanced(drug1: str, drug2: str) -> Dict[str, Any]:
    s1 = map_synonym(drug1)
    s2 = map_synonym(drug2)
    rule = find_interaction_by_rules(s1, s2)
    of_result = None

    if rule:
        # still try to get OpenFDA evidence
        of_result = await openfda_interaction(s1, s2)
        text = rule["text"]
        if of_result.get("found"):
            text += "\n\nДополнительно (OpenFDA):\n" + of_result.get("short")
        return {"text": text, "found_openfda": of_result.get("found", False), "openfda_full": of_result.get("full", "")}
    else:
        of_result = await openfda_interaction(s1, s2)
        if of_result.get("found"):
            text = "⚠ Найдено упоминание в OpenFDA:\n" + of_result.get("short")
            return {"text": text, "found_openfda": True, "openfda_full": of_result.get("full", "")}
        else:
            # fallback to simple local map
            simple = check_interaction_simple(s1, s2)
            return {"text": simple, "found_openfda": False, "openfda_full": ""}

# ================== Reminders scheduling helpers ==================
def parse_time_str(time_str: str) -> Optional[dtime]:
    """Parse 'HH:MM' -> datetime.time"""
    try:
        hh, mm = map(int, time_str.split(":"))
        return dtime(hour=hh, minute=mm)
    except Exception:
        return None

def seconds_until_next_time(target_time: dtime) -> int:
    now = datetime.now()
    today_target = datetime.combine(now.date(), target_time)
    if today_target <= now:
        today_target = today_target + timedelta(days=1)
    delta = today_target - now
    return int(delta.total_seconds())

async def reminder_job(context: ContextTypes.DEFAULT_TYPE):
    job = context.job
    data = job.data or {}
    chat_id = data.get("chat_id")
    drug = data.get("drug")
    rem_id = data.get("rem_id")
    end_at = data.get("end_at")
    # check end date if exists
    if end_at:
        try:
            end_dt = datetime.fromisoformat(end_at)
            if datetime.utcnow() > end_dt:
                # remove job and DB entry
                try:
                    for j in context.application.job_queue.get_jobs_by_name(f"reminder_{rem_id}"):
                        j.schedule_removal()
                except Exception:
                    logger.exception("Failed to remove job by name")
                delete_reminder_db(rem_id)
                return
        except Exception:
            pass

    # send message
    try:
        await context.bot.send_message(chat_id=chat_id, text=f"⏰ Пора принять лекарство: {drug}")
    except Exception:
        logger.exception("Failed to send reminder message")

def schedule_reminder_in_jobqueue(application, rem: dict):
    """
    rem: dict from get_reminder or get_reminders_for_chat rows.
    Schedules job and names it 'reminder_{id}'
    """
    jqueue = application.job_queue
    rem_id = rem["id"]
    chat_id = rem["chat_id"] if "chat_id" in rem else rem.get("chat_id")
    # If chat_id missing (from get_reminder), try to fetch via query
    if not chat_id:
        # get full rem
        full = get_reminder(rem_id)
        if full:
            chat_id = full["chat_id"]
    drug = rem["drug"]
    time_str = rem.get("time_str")
    freq_type = rem.get("freq_type")
    interval_hours = rem.get("interval_hours") or 0
    end_at = rem.get("end_at")

    job_name = f"reminder_{rem_id}"

    # remove existing jobs with same name to avoid duplicates
    try:
        for j in application.job_queue.get_jobs_by_name(job_name):
            j.schedule_removal()
    except Exception:
        logger.exception("While removing existing jobs")

    if freq_type == "daily":
        t = parse_time_str(time_str) if time_str else dtime(hour=9, minute=0)
        # schedule daily at given time
        jqueue.run_daily(
            reminder_job,
            time=t,
            data={"chat_id": chat_id, "drug": drug, "rem_id": rem_id, "end_at": end_at},
            name=job_name
        )
    else:
        # interval
        interval_seconds = max(1, int(interval_hours)) * 3600
        first = 0
        if time_str:
            parsed = parse_time_str(time_str)
            if parsed:
                first = seconds_until_next_time(parsed)
        # schedule repeating
        jqueue.run_repeating(
            reminder_job,
            interval=interval_seconds,
            first=first,
            data={"chat_id": chat_id, "drug": drug, "rem_id": rem_id, "end_at": end_at},
            name=job_name
        )

# ================== Handlers ==================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    await update.message.reply_text(
        "Привет! Я ваш помощник.\nВыберите действие:",
        reply_markup=get_main_keyboard(user_id in ADMIN_IDS)
    )

# main user handler (extended for reminders)
async def handle_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    text = (update.message.text or "").strip()
    chat_id = update.message.chat_id

    # --- Quick interaction detection (unchanged) ---
    if re.search(r"(совмест|можно|взаим|пить|принимать|сочет|совместимо)", text.lower()) and any(x in text.lower() for x in [" с ", ",", " и "]):
        parts = re.split(r"[,;]| с | и | и/или ", text, flags=re.IGNORECASE)
        parts = [p.strip() for p in parts if len(p.strip()) > 2]
        if len(parts) >= 2:
            d1, d2 = parts[0], parts[1]
            res = await check_interaction_enhanced(d1, d2)
            if res.get("found_openfda"):
                # save last pair to fetch full on request
                context.user_data["last_interaction"] = {"d1": d1, "d2": d2, "full": res.get("openfda_full")}
                kb = InlineKeyboardMarkup([[InlineKeyboardButton("Подробнее (OpenFDA)", callback_data="fda_full")]])
                await update.message.reply_text(res["text"], reply_markup=kb)
            else:
                await update.message.reply_text(res["text"], reply_markup=get_main_keyboard(chat_id in ADMIN_IDS))
            return

    # ================= Reminders flow =================
    # Start creation
    if text == "⏰ Напоминание о приёме":
        context.user_data["reminder_create"] = {"step": 1}
        await update.message.reply_text("Введите название лекарства:", reply_markup=ReplyKeyboardRemove())
        return

    # List reminders
    if text == "📋 Мои напоминания":
        rems = get_reminders_for_chat(chat_id)
        if not rems:
            await update.message.reply_text("У вас нет активных напоминаний.", reply_markup=get_main_keyboard(chat_id in ADMIN_IDS))
            return
        for r in rems:
            desc = f"#{r['id']} — {r['drug']} | {r['freq_type']}"
            if r.get("time_str"):
                desc += f" @ {r['time_str']}"
            if r.get("interval_hours"):
                desc += f" every {r['interval_hours']}h"
            if r.get("end_at"):
                desc += f" до {r['end_at']}"
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("Удалить", callback_data=f"rem_del:{r['id']}")]])
            await update.message.reply_text(desc, reply_markup=kb)
        await update.message.reply_text("Выше — ваши напоминания.", reply_markup=get_main_keyboard(chat_id in ADMIN_IDS))
        return

    # If in creation flow
    if "reminder_create" in context.user_data:
        state = context.user_data["reminder_create"]
        step = state.get("step", 1)
        # step1: drug
        if step == 1:
            state["drug"] = text
            state["step"] = 2
            await update.message.reply_text("Введите время (HH:MM) для первого напоминания или 'нет' для пропуска (будет использовано текущее время):")
            return
        # step2: time
        if step == 2:
            time_input = text.lower()
            if time_input == "нет" or time_input == "нет.":
                state["time_str"] = None
            else:
                # validate
                parsed = parse_time_str(time_input)
                if not parsed:
                    await update.message.reply_text("Неверный формат времени. Введите в виде HH:MM (например 09:30) или 'нет':")
                    return
                state["time_str"] = time_input
            state["step"] = 3
            await update.message.reply_text("Выберите частоту напоминаний:", reply_markup=ReplyKeyboardMarkup(
                [["Каждый день"], ["Каждые 8 часов"], ["Каждые 12 часов"], ["Каждые 24 часа"]], resize_keyboard=True, one_time_keyboard=True
            ))
            return
        # step3: frequency
        if step == 3:
            freq = text.lower()
            if freq == "каждый день":
                state["freq_type"] = "daily"
                state["interval_hours"] = None
            elif freq.startswith("каждые"):
                # parse hours
                try:
                    hours = int(re.search(r"\d+", freq).group())
                    state["freq_type"] = "interval"
                    state["interval_hours"] = hours
                except Exception:
                    await update.message.reply_text("Не удалось распознать интервал. Выберите один из вариантов.")
                    return
            else:
                await update.message.reply_text("Выберите один из предложенных вариантов.")
                return
            state["step"] = 4
            await update.message.reply_text("На сколько дней установить напоминание? Введите число (например 7) или 0 для бессрочно:")
            return
        # step4: days
        if step == 4:
            try:
                days = int(text)
                if days < 0:
                    raise ValueError
            except Exception:
                await update.message.reply_text("Введите корректное целое число дней (0 = бессрочно).")
                return
            # finalize: save to DB and schedule
            drug = state.get("drug")
            time_str = state.get("time_str")
            freq_type = state.get("freq_type")
            interval_hours = state.get("interval_hours")
            start_at = datetime.utcnow().isoformat()
            end_at = None
            if days > 0:
                end_dt = datetime.utcnow() + timedelta(days=days)
                end_at = end_dt.isoformat()
            rem_id = add_reminder_db(chat_id, drug, time_str, freq_type, interval_hours, start_at, end_at)
            # schedule in jobqueue
            rem_record = get_reminder(rem_id)
            try:
                schedule_reminder_in_jobqueue(context.application, rem_record)
            except Exception:
                logger.exception("Failed to schedule reminder after creation")
            # cleanup state
            context.user_data.pop("reminder_create", None)
            await update.message.reply_text(f"✅ Напоминание создано (id #{rem_id}).", reply_markup=get_main_keyboard(chat_id in ADMIN_IDS))
            return

    # ================= other existing flows =================
    # stateful interaction flow (unchanged)
    if text == "🧪 Взаимодействие лекарств":
        context.user_data["drug_interaction"] = {"step": 1}
        await update.message.reply_text("Введите название первого лекарства:", reply_markup=ReplyKeyboardRemove())
        return

    if "drug_interaction" in context.user_data:
        state = context.user_data["drug_interaction"]
        step = state.get("step", 1)
        if step == 1:
            state["drug1"] = text
            state["step"] = 2
            await update.message.reply_text("Введите название второго лекарства:")
            return
        elif step == 2:
            state["drug2"] = text
            d1 = state.get("drug1")
            d2 = state.get("drug2")
            res = await check_interaction_enhanced(d1, d2)
            context.user_data.pop("drug_interaction", None)
            if res.get("found_openfda"):
                context.user_data["last_interaction"] = {"d1": d1, "d2": d2, "full": res.get("openfda_full")}
                kb = InlineKeyboardMarkup([[InlineKeyboardButton("Подробнее (OpenFDA)", callback_data="fda_full")]])
                await update.message.reply_text(res["text"], reply_markup=kb)
            else:
                await update.message.reply_text(res["text"], reply_markup=get_main_keyboard(chat_id in ADMIN_IDS))
            return

    # consultation
    if text == "💬 Консультация специалиста":
        context.user_data["awaiting_question"] = True
        await update.message.reply_text("Опишите вашу проблему и/или прикрепите файлы. Затем отправьте текст с вопросом.", reply_markup=ReplyKeyboardRemove())
        return

    if context.user_data.get("awaiting_question"):
        context.user_data.pop("awaiting_question", None)
        attachments = []
        if update.message.photo:
            for p in update.message.photo:
                attachments.append({"type":"photo", "file_id": p.file_id})
        if update.message.document:
            d = update.message.document
            attachments.append({"type":"document", "file_id": d.file_id, "file_name": getattr(d, "file_name", "")})
        message_text = update.message.text or update.message.caption or ""
        if not message_text and attachments:
            message_text = "Вопрос с вложениями"
        if not message_text:
            await update.message.reply_text("Пожалуйста, пришлите текст вопроса или вложение.")
            return
        qid = add_question(chat_id, message_text, attachments=attachments)
        for admin_id in ADMIN_IDS:
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("Просмотреть", callback_data=f"qshow:{qid}")],
                [InlineKeyboardButton("Ответить", callback_data=f"qreply:{qid}")]
            ])
            try:
                await context.bot.send_message(chat_id=admin_id, text=f"📩 Новый вопрос #{qid} от {chat_id}:\n{message_text}", reply_markup=kb)
            except Exception:
                logger.exception("Не удалось уведомить администраатора")
        await update.message.reply_text("Ваш вопрос отправлен специалисту.", reply_markup=get_main_keyboard(chat_id in ADMIN_IDS))
        return

    # other flows (unchanged)
    if text == "💊 Сайт для заказа препаратов":
        await update.message.reply_text("Сайт для заказа: https://pharma.by/", reply_markup=get_main_keyboard(chat_id in ADMIN_IDS))
        return

    if text == "📍 Аптеки рядом":
        kb = ReplyKeyboardMarkup([[KeyboardButton("Отправить геолокацию", request_location=True)]], resize_keyboard=True, one_time_keyboard=True)
        context.user_data["awaiting_location"] = True
        await update.message.reply_text("Пожалуйста, отправьте вашу геолокацию:", reply_markup=kb)
        return

    if text == "⚙️ Админ-панель" and chat_id in ADMIN_IDS:
        await show_admin_panel(update, context)
        return

# Inline callback handler (extended for reminders delete & fda_full)
async def inline_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    await query.answer()
    data = query.data or ""

    # fda full (unchanged)
    if data == "fda_full":
        last = context.user_data.get("last_interaction")
        if not last:
            await query.message.reply_text("Детальная информация недоступна.")
            return
        d1 = last.get("d1"); d2 = last.get("d2")
        cached = cache_get(d1, d2)
        if cached and cached.get("full"):
            await query.message.reply_text(cached.get("full"))
            return
        of = await openfda_interaction(d1, d2)
        if not of.get("found"):
            await query.message.reply_text("Детальной информации (OpenFDA) не найдено.")
            return
        await query.message.reply_text(of.get("full"))
        return

    # reminder delete
    if data.startswith("rem_del:"):
        rem_id = int(data.split(":",1)[1])
        rem = get_reminder(rem_id)
        if not rem:
            await query.message.reply_text("Напоминание не найдено.")
            return
        # remove job(s)
        job_name = f"reminder_{rem_id}"
        try:
            for j in context.application.job_queue.get_jobs_by_name(job_name):
                j.schedule_removal()
        except Exception:
            logger.exception("Failed to remove job by name")
        # delete from DB
        delete_reminder_db(rem_id)
        await query.message.reply_text(f"Напоминание #{rem_id} удалено.")
        return

    # admin callbacks (questions) (unchanged)
    if data.startswith("qshow:"):
        qid = int(data.split(":",1)[1])
        q = get_question(qid)
        if not q:
            await query.message.reply_text("Вопрос не найден.")
            return
        text = (
            f"🔎 Вопрос #{q['id']}\n"
            f"От: {q['user_id']}\n"
            f"Дата: {q['created_at']}\n"
            f"Статус: {q['status']}\n\n"
            f"{q['question']}"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("Ответить", callback_data=f"qreply:{qid}"),
             InlineKeyboardButton("Взять в работу", callback_data=f"qwork:{qid}")],
            [InlineKeyboardButton("Закрыть (closed)", callback_data=f"qclose:{qid}")]
        ])
        await query.message.reply_text(text, reply_markup=kb)
        return

    if data.startswith("qreply:"):
        qid = int(data.split(":",1)[1])
        q = get_question(qid)
        if not q:
            await query.message.reply_text("Вопрос не найден.")
            return
        context.user_data["reply_to"] = {"qid": qid, "user_id": q["user_id"]}
        await query.message.reply_text(f"Введите сообщение для пользователя {q['user_id']} (в ответ на вопрос #{qid}):")
        return

    if data.startswith("qwork:"):
        qid = int(data.split(":",1)[1]); update_question_status(qid, "in_progress")
        await query.message.reply_text(f"Вопрос #{qid} помечен как 'in_progress'."); return

    if data.startswith("qclose:"):
        qid = int(data.split(":",1)[1]); update_question_status(qid, "closed")
        await query.message.reply_text(f"Вопрос #{qid} помечен как 'closed'."); return

# Admin messages handler (unchanged)
async def handle_admin_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    admin_id = update.effective_user.id
    if admin_id not in ADMIN_IDS:
        return
    intent = context.user_data.get("reply_to")
    if intent:
        qid = intent.get("qid")
        target_user = intent.get("user_id")
        try:
            if update.message.text:
                await context.bot.send_message(chat_id=target_user, text=f"📨 Ответ специалиста (вопрос #{qid}):\n{update.message.text}")
            elif update.message.photo:
                file_id = update.message.photo[-1].file_id
                await context.bot.send_photo(chat_id=target_user, photo=file_id, caption=f"📨 Ответ специалиста (вопрос #{qid})")
            elif update.message.document:
                file_id = update.message.document.file_id
                await context.bot.send_document(chat_id=target_user, document=file_id, caption=f"📨 Ответ специалиста (вопрос #{qid})")
            update_question_status(qid, "answered")
            context.user_data.pop("reply_to", None)
            await update.message.reply_text(f"Ответ отправлен пользователю {target_user} и вопрос #{qid} помечен как answered.")
        except Exception:
            logger.exception("Ошибка при отправке ответа от админа")
        return

# Location handler (unchanged)
async def handle_location(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.location:
        return
    if not context.user_data.get("awaiting_location"):
        return
    context.user_data.pop("awaiting_location", None)
    loc = update.message.location
    user_coords = (loc.latitude, loc.longitude)
    overpass_query = f"""
    [out:json][timeout:30];
    (
      node["amenity"="pharmacy"](around:2000,{loc.latitude},{loc.longitude});
      way["amenity"="pharmacy"](around:2000,{loc.latitude},{loc.longitude});
      relation["amenity"="pharmacy"](around:2000,{loc.latitude},{loc.longitude});
    );
    out center 5;
    """
    async with httpx.AsyncClient(timeout=60) as client:
        try:
            resp = await client.post("https://overpass-api.de/api/interpreter", data=overpass_query)
            data = resp.json()
        except Exception:
            logger.exception("Overpass error:")
            await update.message.reply_text("Ошибка при поиске аптек. Попробуйте позже.", reply_markup=get_main_keyboard(update.message.chat_id in ADMIN_IDS))
            return
    elements = data.get("elements") or []
    if not elements:
        await update.message.reply_text("Аптеки рядом не найдены.", reply_markup=get_main_keyboard(update.message.chat_id in ADMIN_IDS))
        return
    places = []
    for elem in elements:
        if "lat" in elem and "lon" in elem:
            coords = (elem["lat"], elem["lon"])
        elif "center" in elem:
            coords = (elem["center"]["lat"], elem["center"]["lon"])
        else:
            continue
        distance = geodesic(user_coords, coords).meters
        name = elem.get("tags", {}).get("name", "Аптека")
        places.append((distance, name, coords))
    places.sort(key=lambda x: x[0])
    for distance, name, (lat, lon) in places[:5]:
        await context.bot.send_venue(chat_id=update.message.chat_id, latitude=lat, longitude=lon, title=name, address=f"{name} — {int(distance)} м")
    await update.message.reply_text("Выберите действие:", reply_markup=get_main_keyboard(update.message.chat_id in ADMIN_IDS))

# Admin panel (unchanged)
async def show_admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    qs = get_all_questions()
    if not qs:
        await update.message.reply_text("Нет вопросов в базе.", reply_markup=get_main_keyboard(True))
        return
    kb = []
    for q in qs[:20]:
        label = f"#{q['id']} {q['user_id']} [{q['status']}]"
        kb.append([InlineKeyboardButton(label, callback_data=f"qshow:{q['id']}")])
    await update.message.reply_text("Список вопросов (последние):", reply_markup=InlineKeyboardMarkup(kb))

# Build & Run
def build_app():
    app = ApplicationBuilder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(inline_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_user))
    # admin messages: allow text/photo/document
    app.add_handler(MessageHandler(filters.User(ADMIN_IDS) & (filters.TEXT | filters.PHOTO | filters.Document.ALL), handle_admin_messages))
    app.add_handler(MessageHandler(filters.LOCATION, handle_location))
    return app

def main():
    app = build_app()
    logger.info("Bot starting (run_polling)...")

    # Restore reminders from DB and schedule them in jobqueue
    try:
        rems_cur = DB.cursor()
        rems_cur.execute("SELECT id, chat_id, drug, time_str, freq_type, interval_hours, start_at, end_at, created_at FROM reminders")
        rows = rems_cur.fetchall()
        for r in rows:
            rem = {
                "id": r[0],
                "chat_id": r[1],
                "drug": r[2],
                "time_str": r[3],
                "freq_type": r[4],
                "interval_hours": r[5],
                "start_at": r[6],
                "end_at": r[7],
                "created_at": r[8],
            }
            try:
                schedule_reminder_in_jobqueue(app, rem)
            except Exception:
                logger.exception("Failed to schedule reminder on startup for id %s", rem["id"])
    except Exception:
        logger.exception("Failed to load reminders from DB at startup")

    app.run_polling(poll_interval=1.0)

if __name__ == "__main__":
    main()
