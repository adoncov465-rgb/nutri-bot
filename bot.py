import asyncio
import json
import logging
import os
from datetime import datetime, timedelta
from io import BytesIO

import aiosqlite
import pytz
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from google import genai
from google.genai import types as genai_types

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.getenv("BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
TZ = pytz.timezone("Europe/Kyiv")

# Если подключён Volume на Railway (/data), база хранится там вечно
DB_PATH = "/data/nutri.db" if os.path.isdir("/data") else "nutri.db"
MODEL_NAME = "gemini-3.5-flash-lite"
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())
ai_client = genai.Client(api_key=GEMINI_API_KEY)
MODEL_NAME = "gemini-2.5-flash"


class ProfileSetup(StatesGroup):
    gender = State()
    age = State()
    weight = State()
    height = State()
    activity = State()
    goal = State()


def main_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📊 Статистика"), KeyboardButton(text="💧 +250 мл")],
            [KeyboardButton(text="❌ Отменить запись"), KeyboardButton(text="👤 Профиль")],
            [KeyboardButton(text="🔔 Вечерний итог")],
        ],
        resize_keyboard=True,
    )


def stats_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Сегодня", callback_data="stat_day"),
                InlineKeyboardButton(text="Неделя", callback_data="stat_week"),
            ],
            [
                InlineKeyboardButton(text="Месяц", callback_data="stat_month"),
                InlineKeyboardButton(text="Год", callback_data="stat_year"),
            ],
        ]
    )


def progress_bar(current: float, target: float, length: int = 10) -> str:
    if target <= 0:
        return "⬜" * length
    ratio = min(current / target, 1.0)
    filled = int(round(ratio * length))
    return "🟩" * filled + "⬜" * (length - filled)


def today_str() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d")


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                gender TEXT,
                age INTEGER,
                weight REAL,
                height REAL,
                activity REAL,
                goal TEXT,
                kcal_norm INTEGER,
                p_norm INTEGER,
                f_norm INTEGER,
                c_norm INTEGER,
                water_norm INTEGER,
                evening_notify INTEGER DEFAULT 1
            )"""
        )
        await db.execute(
            """CREATE TABLE IF NOT EXISTS meals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                date TEXT,
                time TEXT,
                name TEXT,
                kcal REAL,
                protein REAL,
                fat REAL,
                carbs REAL
            )"""
        )
        await db.execute(
            """CREATE TABLE IF NOT EXISTS water (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                date TEXT,
                ml INTEGER
            )"""
        )
        await db.execute(
            """CREATE TABLE IF NOT EXISTS weight_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                date TEXT,
                weight REAL
            )"""
        )
        await db.commit()


async def get_user(user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)) as cur:
            return await cur.fetchone()


async def get_day_summary(user_id: int, date: str):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM meals WHERE user_id = ? AND date = ? ORDER BY id ASC",
            (user_id, date),
        ) as cur:
            meals = await cur.fetchall()
        async with db.execute(
            "SELECT COALESCE(SUM(ml), 0) as total_water FROM water WHERE user_id = ? AND date = ?",
            (user_id, date),
        ) as cur:
            water_row = await cur.fetchone()
    kcal = sum(m["kcal"] for m in meals)
    p = sum(m["protein"] for m in meals)
    f = sum(m["fat"] for m in meals)
    c = sum(m["carbs"] for m in meals)
    return {
        "meals": meals,
        "kcal": round(kcal),
        "p": round(p, 1),
        "f": round(f, 1),
        "c": round(c, 1),
        "water": water_row["total_water"],
    }


def calculate_norms(gender: str, age: int, weight: float, height: float, activity: float, goal: str):
    if gender == "m":
        bmr = 10 * weight + 6.25 * height - 5 * age + 5
    else:
        bmr = 10 * weight + 6.25 * height - 5 * age - 161
    tdee = bmr * activity
    if goal == "lose":
        kcal = int(tdee * 0.85)
    elif goal == "gain":
        kcal = int(tdee * 1.15)
    else:
        kcal = int(tdee)
    p = int((kcal * 0.30) / 4)
    f = int((kcal * 0.25) / 9)
    c = int((kcal * 0.45) / 4)
    water = int(weight * 30)
    return kcal, p, f, c, water


# --- СТАРТ И НАСТРОЙКА ПРОФИЛЯ ---
@dp.message(Command("start"))
async def cmd_start(message: types.Message, state: FSMContext):
    user = await get_user(message.from_user.id)
    if user:
        await message.answer(
            "С возвращением! 🥗\n\n"
            "Просто напишите, что съели, отправьте **фото тарелки** или **голосовое сообщение** — я всё посчитаю и запишу.\n"
            "Также можно писать вес (например, `вес 78.5`) или спрашивать рецепты.",
            reply_markup=main_menu(),
            parse_mode="Markdown",
        )
        return

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="👨 Мужской", callback_data="gender_m"),
                InlineKeyboardButton(text="👩 Женский", callback_data="gender_f"),
            ]
        ]
    )
    await message.answer(
        "Привет! Я твой **ИИ-нутрициолог** 🥗\n\n"
        "Я умею:\n"
        "• Считать КБЖУ по **тексту, фото тарелки и голосовым**\n"
        "• Вести статистику за **день, неделю, месяц и год**\n"
        "• Отслеживать **воду и вес**\n"
        "• Придумывать **рецепты** из того, что есть дома\n\n"
        "Давай за 30 секунд рассчитаем твою дневную норму. Выбери пол:",
        reply_markup=kb,
        parse_mode="Markdown",
    )
    await state.set_state(ProfileSetup.gender)


@dp.callback_query(ProfileSetup.gender, F.data.startswith("gender_"))
async def setup_gender(call: types.CallbackQuery, state: FSMContext):
    await state.update_data(gender=call.data.split("_")[1])
    await call.message.edit_text("Сколько тебе полных лет? (Напиши числом, например: `28`)", parse_mode="Markdown")
    await state.set_state(ProfileSetup.age)


@dp.message(ProfileSetup.age)
async def setup_age(message: types.Message, state: FSMContext):
    if not message.text or not message.text.strip().isdigit():
        await message.answer("Напиши возраст просто числом, например: 28")
        return
    await state.update_data(age=int(message.text.strip()))
    await message.answer("Какой у тебя сейчас вес в кг? (Например: `75.5`)", parse_mode="Markdown")
    await state.set_state(ProfileSetup.weight)


@dp.message(ProfileSetup.weight)
async def setup_weight(message: types.Message, state: FSMContext):
    try:
        w = float(message.text.replace(",", ".").strip())
    except Exception:
        await message.answer("Напиши вес числом, например: 75.5")
        return
    await state.update_data(weight=w)
    await message.answer("Какой у тебя рост в см? (Например: `178`)", parse_mode="Markdown")
    await state.set_state(ProfileSetup.height)


@dp.message(ProfileSetup.height)
async def setup_height(message: types.Message, state: FSMContext):
    try:
        h = float(message.text.replace(",", ".").strip())
    except Exception:
        await message.answer("Напиши рост числом в см, например: 178")
        return
    await state.update_data(height=h)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🪑 Сидячий образ жизни", callback_data="act_1.2")],
            [InlineKeyboardButton(text="🚶 Лёгкая активность (1–3 трен/нед)", callback_data="act_1.375")],
            [InlineKeyboardButton(text="🏃 Средняя (3–5 трен/нед)", callback_data="act_1.55")],
            [InlineKeyboardButton(text="🔥 Высокая (6–7 трен/нед)", callback_data="act_1.725")],
        ]
    )
    await message.answer("Выбери уровень своей активности:", reply_markup=kb)
    await state.set_state(ProfileSetup.activity)


@dp.callback_query(ProfileSetup.activity, F.data.startswith("act_"))
async def setup_activity(call: types.CallbackQuery, state: FSMContext):
    await state.update_data(activity=float(call.data.split("_")[1]))
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📉 Похудеть", callback_data="goal_lose")],
            [InlineKeyboardButton(text="⚖️ Удержать вес", callback_data="goal_maintain")],
            [InlineKeyboardButton(text="💪 Набрать массу", callback_data="goal_gain")],
        ]
    )
    await call.message.edit_text("Какая твоя главная цель?", reply_markup=kb)
    await state.set_state(ProfileSetup.goal)


@dp.callback_query(ProfileSetup.goal, F.data.startswith("goal_"))
async def setup_goal(call: types.CallbackQuery, state: FSMContext):
    goal = call.data.split("_")[1]
    data = await state.get_data()
    kcal, p, f, c, water = calculate_norms(
        data["gender"], data["age"], data["weight"], data["height"], data["activity"], goal
    )
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT OR REPLACE INTO users
            (user_id, gender, age, weight, height, activity, goal, kcal_norm, p_norm, f_norm, c_norm, water_norm, evening_notify)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)""",
            (call.from_user.id, data["gender"], data["age"], data["weight"], data["height"], data["activity"], goal, kcal, p, f, c, water),
        )
        await db.execute(
            "INSERT INTO weight_log (user_id, date, weight) VALUES (?, ?, ?)",
            (call.from_user.id, today_str(), data["weight"]),
        )
        await db.commit()
    await state.clear()
    await call.message.delete()
    await call.message.answer(
        f"✅ **Профиль настроен! Твоя дневная норма:**\n\n"
        f"🔥 Калории: **{kcal} ккал**\n"
        f"🥩 Белки: **{p} г** | 🥑 Жиры: **{f} г** | 🍞 Углеводы: **{c} г**\n"
        f"💧 Вода: **{water} мл**\n\n"
        f"Теперь просто пиши, что съел, отправляй **фото еды** или **голосовые**!",
        reply_markup=main_menu(),
        parse_mode="Markdown",
    )


# --- КНОПКИ МЕНЮ ---
@dp.message(F.text == "💧 +250 мл")
async def add_water_btn(message: types.Message):
    user = await get_user(message.from_user.id)
    if not user:
        await cmd_start(message, dp.fsm.get_context(bot, message.chat.id, message.from_user.id))
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO water (user_id, date, ml) VALUES (?, ?, ?)",
            (message.from_user.id, today_str(), 250),
        )
        await db.commit()
    summary = await get_day_summary(message.from_user.id, today_str())
    bar = progress_bar(summary["water"], user["water_norm"])
    await message.answer(
        f"💧 Записал +250 мл!\nСегодня: **{summary['water']} / {user['water_norm']} мл**\n{bar}",
        parse_mode="Markdown",
    )


@dp.message(F.text == "❌ Отменить запись")
async def undo_last_meal(message: types.Message):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM meals WHERE user_id = ? ORDER BY id DESC LIMIT 1",
            (message.from_user.id,),
        ) as cur:
            last = await cur.fetchone()
        if not last:
            await message.answer("Пока нет записей для удаления.")
            return
        await db.execute("DELETE FROM meals WHERE id = ?", (last["id"],))
        await db.commit()
    await message.answer(f"🗑 Удалена последняя запись: **{last['name']}** ({round(last['kcal'])} ккал)", parse_mode="Markdown")


@dp.message(F.text == "🔔 Вечерний итог")
async def toggle_notify(message: types.Message):
    user = await get_user(message.from_user.id)
    if not user:
        return
    new_val = 0 if user["evening_notify"] else 1
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET evening_notify = ? WHERE user_id = ?", (new_val, message.from_user.id))
        await db.commit()
    status = "включён ✅ (каждый день в 21:00)" if new_val else "выключен 🔕"
    await message.answer(f"Вечерний итог дня теперь **{status}**.", parse_mode="Markdown")


@dp.message(F.text == "👤 Профиль")
async def show_profile(message: types.Message):
    user = await get_user(message.from_user.id)
    if not user:
        return
    goals = {"lose": "Похудение", "maintain": "Удержание веса", "gain": "Набор массы"}
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔄 Перенастроить профиль", callback_data="reset_profile")]]
    )
    await message.answer(
        f"👤 **Твой профиль:**\n"
        f"• Вес: {user['weight']} кг | Рост: {user['height']} см | Возраст: {user['age']}\n"
        f"• Цель: {goals.get(user['goal'], user['goal'])}\n\n"
        f"🎯 **Дневная норма:**\n"
        f"🔥 {user['kcal_norm']} ккал | 🥩 Б: {user['p_norm']}г | 🥑 Ж: {user['f_norm']}г | 🍞 У: {user['c_norm']}г\n"
        f"💧 Вода: {user['water_norm']} мл",
        reply_markup=kb,
        parse_mode="Markdown",
    )


@dp.callback_query(F.data == "reset_profile")
async def reset_profile(call: types.CallbackQuery, state: FSMContext):
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="👨 Мужской", callback_data="gender_m"),
                InlineKeyboardButton(text="👩 Женский", callback_data="gender_f"),
            ]
        ]
    )
    await call.message.edit_text("Обновим данные! Выбери пол:", reply_markup=kb)
    await state.set_state(ProfileSetup.gender)


# --- СТАТИСТИКА (ДЕНЬ / НЕДЕЛЯ / МЕСЯЦ / ГОД) ---
async def format_day_stats(user):
    s = await get_day_summary(user["user_id"], today_str())
    rem_kcal = user["kcal_norm"] - s["kcal"]
    bar = progress_bar(s["kcal"], user["kcal_norm"])
    meals_txt = "\n".join(
        [f"• `{m['time']}` {m['name']} — **{round(m['kcal'])}** ккал" for m in s["meals"]]
    ) or "_Пока ничего не записано_"
    return (
        f"📊 **Статистика за сегодня ({today_str()})**\n\n"
        f"🔥 Калории: **{s['kcal']} / {user['kcal_norm']}** (осталось: {rem_kcal})\n"
        f"{bar}\n"
        f"🥩 Белки: {s['p']} / {user['p_norm']} г\n"
        f"🥑 Жиры: {s['f']} / {user['f_norm']} г\n"
        f"🍞 Углеводы: {s['c']} / {user['c_norm']} г\n"
        f"💧 Вода: {s['water']} / {user['water_norm']} мл\n\n"
        f"🍽 **Приёмы пищи:**\n{meals_txt}"
    )


@dp.message(F.text == "📊 Статистика")
async def cmd_stats(message: types.Message):
    user = await get_user(message.from_user.id)
    if not user:
        return
    txt = await format_day_stats(user)
    await message.answer(txt, reply_markup=stats_keyboard(), parse_mode="Markdown")


@dp.callback_query(F.data.startswith("stat_"))
async def cb_stats(call: types.CallbackQuery):
    user = await get_user(call.from_user.id)
    if not user:
        return
    period = call.data.split("_")[1]
    now = datetime.now(TZ)

    if period == "day":
        txt = await format_day_stats(user)
    elif period == "week":
        start = (now - timedelta(days=6)).strftime("%Y-%m-%d")
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute(
                "SELECT date, SUM(kcal), SUM(protein), SUM(fat), SUM(carbs) FROM meals "
                "WHERE user_id = ? AND date >= ? GROUP BY date ORDER BY date DESC",
                (user["user_id"], start),
            ) as cur:
                rows = await cur.fetchall()
        if not rows:
            txt = "📅 **За последние 7 дней** пока нет записей."
        else:
            lines = []
            for d, k, p, f, c in rows:
                mark = "✅" if k <= user["kcal_norm"] * 1.05 else "⚠️"
                lines.append(f"{mark} `{d}`: **{round(k)}** ккал (Б:{round(p)} Ж:{round(f)} У:{round(c)})")
            avg_k = round(sum(r[1] for r in rows) / len(rows))
            txt = (
                f"📅 **Статистика за 7 дней**\n\n"
                + "\n".join(lines)
                + f"\n\n📈 Среднее: **{avg_k} ккал/день** (норма {user['kcal_norm']})"
            )
    elif period == "month":
        start = (now - timedelta(days=29)).strftime("%Y-%m-%d")
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute(
                "SELECT date, SUM(kcal), SUM(protein), SUM(fat), SUM(carbs) FROM meals "
                "WHERE user_id = ? AND date >= ? GROUP BY date",
                (user["user_id"], start),
            ) as cur:
                rows = await cur.fetchall()
            async with db.execute(
                "SELECT weight FROM weight_log WHERE user_id = ? AND date >= ? ORDER BY id ASC",
                (user["user_id"], start),
            ) as cur:
                weights = [r[0] for r in await cur.fetchall()]
        if not rows:
            txt = "📆 **За последние 30 дней** пока нет записей."
        else:
            avg_k = round(sum(r[1] for r in rows) / len(rows))
            avg_p = round(sum(r[2] for r in rows) / len(rows))
            ok_days = sum(1 for r in rows if r[1] <= user["kcal_norm"] * 1.05)
            w_info = f"\n⚖️ Вес: {weights[0]} → **{weights[-1]} кг**" if len(weights) >= 2 else ""
            txt = (
                f"📆 **Статистика за 30 дней**\n\n"
                f"• Записано дней: **{len(rows)}**\n"
                f"• В рамках нормы: **{ok_days}** дн.\n"
                f"• Средние калории: **{avg_k} ккал/день**\n"
                f"• Средний белок: **{avg_p} г/день**"
                f"{w_info}"
            )
    else:  # year
        year_prefix = now.strftime("%Y-")
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute(
                "SELECT substr(date, 1, 7) as ym, COUNT(DISTINCT date), SUM(kcal) FROM meals "
                "WHERE user_id = ? AND date LIKE ? GROUP BY ym ORDER BY ym DESC",
                (user["user_id"], f"{year_prefix}%"),
            ) as cur:
                rows = await cur.fetchall()
        if not rows:
            txt = f"🗓 **Статистика за {now.year} год** пока пуста."
        else:
            lines = [f"• `{ym}`: {days} дн., ср. **{round(tot / days)}** ккал/день" for ym, days, tot in rows]
            txt = f"🗓 **Статистика за {now.year} год**\n\n" + "\n".join(lines)

    try:
        await call.message.edit_text(txt, reply_markup=stats_keyboard(), parse_mode="Markdown")
    except Exception:
        pass
    await call.answer()


# --- УМНЫЙ ИИ-ОБРАБОТЧИК (ТЕКСТ, ФОТО, ГОЛОС) ---
async def process_with_ai(message: types.Message, text_input: str = "", media_bytes: bytes = None, mime_type: str = None):
    user = await get_user(message.from_user.id)
    if not user:
        await message.answer("Сначала давай настроим профиль — нажми /start")
        return

    wait_msg = await message.answer("⏳ Анализирую...")
    s = await get_day_summary(user["user_id"], today_str())
    rem_kcal = user["kcal_norm"] - s["kcal"]
    rem_p = round(user["p_norm"] - s["p"], 1)

    system_prompt = f"""
Ты дружелюбный, профессиональный ИИ-нутрициолог в Telegram. Отвечай на русском языке.
Данные пользователя на сегодня:
- Дневная норма: {user['kcal_norm']} ккал (Б:{user['p_norm']}г, Ж:{user['f_norm']}г, У:{user['c_norm']}г)
- Уже съедено: {s['kcal']} ккал (Б:{s['p']}г, Ж:{s['f']}г, У:{s['c']}г)
- Осталось до нормы: {rem_kcal} ккал, белка: {rem_p}г.

Определи намерение пользователя и верни СТРОГО JSON (без markdown-обёртки):
1) Если пользователь сообщает о съеденной еде (текстом, голосом или фото тарелки):
{{"action": "log_food", "items": [{{"name": "Название с граммовкой", "kcal": 250, "protein": 15, "fat": 8, "carbs": 30}}], "comment": "Короткий совет нутрициолога (1-2 предложения)"}}
2) Если пользователь сообщает о выпитой воде:
{{"action": "log_water", "ml": 300, "comment": "Короткий комментарий"}}
3) Если пользователь сообщает свой текущий вес (например, "вес 78.5"):
{{"action": "log_weight", "weight": 78.5, "comment": "Короткий комментарий"}}
4) Если это вопрос о питании, просьба дать рецепт (в т.ч. по фото холодильника/продуктов) или совет что съесть:
{{"action": "chat", "reply": "Полезный, конкретный ответ с учётом остатка калорий и БЖУ пользователя"}}
"""

    contents = [system_prompt]
    if text_input:
        contents.append(f"Сообщение пользователя: {text_input}")
    if media_bytes and mime_type:
        contents.append(genai_types.Part.from_bytes(data=media_bytes, mime_type=mime_type))

    try:
        resp = await asyncio.to_thread(
            ai_client.models.generate_content,
            model=MODEL_NAME,
            contents=contents,
            config=genai_types.GenerateContentConfig(response_mime_type="application/json"),
        )
        data = json.loads(resp.text)
    except Exception as e:
        logging.error(f"AI error: {e}")
        await wait_msg.edit_text("Не удалось разобрать сообщение 😕 Попробуйте написать чуть подробнее.")
        return

    action = data.get("action")
    now_time = datetime.now(TZ).strftime("%H:%M")

    if action == "log_food" and data.get("items"):
        total_k = 0
        lines = []
        async with aiosqlite.connect(DB_PATH) as db:
            for item in data["items"]:
                k = float(item.get("kcal", 0))
                p = float(item.get("protein", 0))
                f = float(item.get("fat", 0))
                c = float(item.get("carbs", 0))
                name = item.get("name", "Блюдо")
                total_k += k
                lines.append(f"• **{name}** — {round(k)} ккал (Б:{round(p)} Ж:{round(f)} У:{round(c)})")
                await db.execute(
                    "INSERT INTO meals (user_id, date, time, name, kcal, protein, fat, carbs) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (user["user_id"], today_str(), now_time, name, k, p, f, c),
                )
            await db.commit()
        new_rem = rem_kcal - round(total_k)
        await wait_msg.edit_text(
            f"✅ **Записано:**\n"
            + "\n".join(lines)
            + f"\n\n🔥 Остаток на сегодня: **{new_rem} ккал**\n"
            + f"💡 _{data.get('comment', '')}_",
            parse_mode="Markdown",
        )
    elif action == "log_water":
        ml = int(data.get("ml", 250))
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("INSERT INTO water (user_id, date, ml) VALUES (?, ?, ?)", (user["user_id"], today_str(), ml))
            await db.commit()
        await wait_msg.edit_text(f"💧 Записал **{ml} мл** воды! {data.get('comment', '')}", parse_mode="Markdown")
    elif action == "log_weight":
        w = float(data.get("weight", user["weight"]))
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("INSERT INTO weight_log (user_id, date, weight) VALUES (?, ?, ?)", (user["user_id"], today_str(), w))
            await db.execute("UPDATE users SET weight = ? WHERE user_id = ?", (w, user["user_id"]))
            await db.commit()
        await wait_msg.edit_text(f"⚖️ Вес **{w} кг** сохранён в статистику! {data.get('comment', '')}", parse_mode="Markdown")
    else:
        await wait_msg.edit_text(data.get("reply", "Чем я могу помочь по питанию?"), parse_mode="Markdown")


@dp.message(F.photo)
async def handle_photo(message: types.Message):
    photo = message.photo[-1]
    buf = BytesIO()
    await bot.download(photo, destination=buf)
    caption = message.caption or "Определи еду на фото и посчитай калории (или предложи рецепт, если это продукты/холодильник)."
    await process_with_ai(message, text_input=caption, media_bytes=buf.getvalue(), mime_type="image/jpeg")


@dp.message(F.voice)
async def handle_voice(message: types.Message):
    buf = BytesIO()
    await bot.download(message.voice, destination=buf)
    await process_with_ai(message, text_input="Прослушай голосовое сообщение и выполни просьбу пользователя.", media_bytes=buf.getvalue(), mime_type="audio/ogg")


@dp.message(F.text)
async def handle_text(message: types.Message):
    await process_with_ai(message, text_input=message.text)


# --- ВЕЧЕРНИЙ ИТОГ В 21:00 ---
async def send_evening_summaries():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE evening_notify = 1") as cur:
            users = await cur.fetchall()
    for user in users:
        try:
            s = await get_day_summary(user["user_id"], today_str())
            if s["kcal"] == 0:
                txt = "🌙 **Вечернее напоминание:** сегодня ты ещё ничего не записывал. Если успел поужинать — просто напиши или надиктуй, я всё посчитаю!"
            else:
                bar = progress_bar(s["kcal"], user["kcal_norm"])
                txt = (
                    f"🌙 **Итоги дня ({today_str()})**\n\n"
                    f"🔥 Съедено: **{s['kcal']} / {user['kcal_norm']} ккал**\n{bar}\n"
                    f"🥩 Б: {s['p']}г | 🥑 Ж: {s['f']}г | 🍞 У: {s['c']}г\n"
                    f"💧 Вода: {s['water']} / {user['water_norm']} мл"
                )
            await bot.send_message(user["user_id"], txt, parse_mode="Markdown")
        except Exception:
            pass


async def main():
    await init_db()
    scheduler = AsyncIOScheduler(timezone=TZ)
    scheduler.add_job(send_evening_summaries, "cron", hour=21, minute=0)
    scheduler.start()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
