import os
import asyncio
import logging
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo

import aiosqlite
from aiogram import Bot, Dispatcher, Router, F
from aiogram.filters import Command
from aiogram.types import (
    Message,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    CallbackQuery,
    ReplyKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardRemove,
)
from aiogram.fsm.state import StatesGroup, State
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from apscheduler.schedulers.asyncio import AsyncIOScheduler


# ====== НАСТРОЙКИ ======
MSK = ZoneInfo("Europe/Moscow")
DAILY_REMIND_HOUR = 18
DAILY_REMIND_MINUTE = 0

DB_PATH = "study_bot.sqlite"
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("Не найден BOT_TOKEN. Установи переменную окружения BOT_TOKEN.")

logging.basicConfig(level=logging.INFO)
router = Router()

# ====== КЛАВИАТУРА (ИНТЕРФЕЙС) ======
MAIN_KB = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="➕ Добавить тест"), KeyboardButton(text="📋 Активные")],
        [KeyboardButton(text="📦 Архив"), KeyboardButton(text="⚙️ Помощь")],
    ],
    resize_keyboard=True,
)

CANCEL_KB = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="❌ Отмена")]],
    resize_keyboard=True,
)


# ====== FSM (ПОШАГОВЫЙ ВВОД) ======
class AddTest(StatesGroup):
    name = State()
    open_dt = State()
    close_dt = State()


# ====== БАЗА ДАННЫХ ======
CREATE_SQL = """
CREATE TABLE IF NOT EXISTS tests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    open_dt TEXT NOT NULL,
    close_dt TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',   -- active | done | expired
    opened_sent INTEGER NOT NULL DEFAULT 0,  -- 0/1
    last_remind_date TEXT                    -- 'YYYY-MM-DD' (MSK)
);
"""

INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_tests_chat_status ON tests(chat_id, status);
"""


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(CREATE_SQL)
        await db.execute(INDEX_SQL)
        await db.commit()


# ====== УТИЛИТЫ ======
def parse_msk_datetime(s: str) -> datetime:
    """
    Принимает:
      - 'DD.MM.YYYY HH:MM'
      - 'DD.MM HH:MM' (год берём текущий по МСК)
    Возвращает datetime с tz=MSK.
    """
    s = (s or "").strip()
    fmts = ["%d.%m.%Y %H:%M", "%d.%m %H:%M"]
    last_err = None
    for fmt in fmts:
        try:
            dt = datetime.strptime(s, fmt)
            if fmt == "%d.%m %H:%M":
                dt = dt.replace(year=datetime.now(MSK).year)
            return dt.replace(tzinfo=MSK)
        except Exception as e:
            last_err = e
    raise ValueError(f"Не смог распознать дату/время: '{s}'. Пример: 21.02.2026 10:00") from last_err


def fmt_dt(dt: datetime) -> str:
    return dt.astimezone(MSK).strftime("%d.%m.%Y %H:%M МСК")


def remaining_human(now: datetime, close_dt: datetime) -> str:
    """
    Возвращает 'осталось 6ч 20м' или 'осталось 2д 3ч' или 'срок вышел'
    """
    delta = close_dt - now
    if delta.total_seconds() <= 0:
        return "срок вышел"

    days = delta.days
    seconds = delta.seconds
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60

    if days >= 1:
        if hours > 0:
            return f"осталось {days}д {hours}ч"
        return f"осталось {days}д"
    if hours >= 1:
        return f"осталось {hours}ч {minutes}м" if minutes else f"осталось {hours}ч"
    return f"осталось {minutes}м"


def test_keyboard(test_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Сделано", callback_data=f"done:{test_id}"),
                InlineKeyboardButton(text="🗑 Удалить", callback_data=f"del:{test_id}"),
            ],
        ]
    )


async def auto_expire_for_chat(chat_id: int):
    """
    Для данного чата помечает все активные тесты с прошедшим close_dt как expired.
    Чтобы 'Активные' не захламлялись.
    """
    now = datetime.now(MSK)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT id, close_dt FROM tests WHERE chat_id=? AND status='active'",
            (chat_id,),
        )
        rows = await cur.fetchall()
        for test_id, close_iso in rows:
            close_dt = datetime.fromisoformat(close_iso).astimezone(MSK)
            if now >= close_dt:
                await db.execute("UPDATE tests SET status='expired' WHERE id=?", (test_id,))
        await db.commit()


# ====== ОТМЕНА ======
@router.message(F.text == "❌ Отмена")
async def cancel_any(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Ок, отменено.", reply_markup=MAIN_KB)


# ====== START/HELP ======
@router.message(Command("start"))
async def cmd_start(message: Message):
    await message.answer(
        "Привет! Я бот-напоминалка по тестам.\n"
        f"🔔 Напоминаю каждый день в {DAILY_REMIND_HOUR:02d}:{DAILY_REMIND_MINUTE:02d} МСК, пока не отметишь ✅.\n\n"
        "Жми кнопки ниже 👇",
        reply_markup=MAIN_KB,
    )


@router.message(F.text == "⚙️ Помощь")
async def help_menu(message: Message):
    await message.answer(
        "Как пользоваться:\n"
        "➕ Добавить тест\n"
        "📋 Активные — текущие тесты\n"
        "📦 Архив\n\n"
        "Формат даты:\n"
        "• 21.02 10:00\n"
        "• 21.02.2026 10:00\n\n",
        reply_markup=MAIN_KB,
    )


# ====== МАСТЕР ДОБАВЛЕНИЯ ======
@router.message(F.text == "➕ Добавить тест")
async def add_test_start(message: Message, state: FSMContext):
    await state.set_state(AddTest.name)
    await message.answer(
        "Введи *название* теста:",
        parse_mode="Markdown",
        reply_markup=CANCEL_KB,
    )


@router.message(AddTest.name)
async def add_test_name(message: Message, state: FSMContext):
    name = (message.text or "").strip()
    if len(name) < 2:
        await message.answer("Название слишком короткое. Введи ещё раз:", reply_markup=CANCEL_KB)
        return
    await state.update_data(name=name)
    await state.set_state(AddTest.open_dt)
    await message.answer(
        "Когда *откроется*? Пример: `21.02 10:00`",
        parse_mode="Markdown",
        reply_markup=CANCEL_KB,
    )


@router.message(AddTest.open_dt)
async def add_test_open(message: Message, state: FSMContext):
    try:
        open_dt = parse_msk_datetime(message.text)
    except ValueError:
        await message.answer(
            "Не понял дату. Пример: `21.02 10:00` или `21.02.2026 10:00`",
            parse_mode="Markdown",
            reply_markup=CANCEL_KB,
        )
        return

    await state.update_data(open_dt=open_dt.isoformat())
    await state.set_state(AddTest.close_dt)
    await message.answer(
        "До какого времени *доступен*? Пример: `24.02 23:59`",
        parse_mode="Markdown",
        reply_markup=CANCEL_KB,
    )


@router.message(AddTest.close_dt)
async def add_test_close(message: Message, state: FSMContext):
    data = await state.get_data()
    name = data["name"]
    open_dt = datetime.fromisoformat(data["open_dt"]).astimezone(MSK)

    try:
        close_dt = parse_msk_datetime(message.text)
    except ValueError:
        await message.answer(
            "Не понял дату. Пример: `24.02 23:59` или `24.02.2026 23:59`",
            parse_mode="Markdown",
            reply_markup=CANCEL_KB,
        )
        return

    if close_dt <= open_dt:
        await message.answer("Закрытие должно быть позже открытия. Введи дату закрытия ещё раз:", reply_markup=CANCEL_KB)
        return

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO tests(chat_id, name, open_dt, close_dt, status, opened_sent, last_remind_date) "
            "VALUES (?, ?, ?, ?, 'active', 0, NULL)",
            (message.chat.id, name, open_dt.isoformat(), close_dt.isoformat()),
        )
        await db.commit()
        cur = await db.execute("SELECT last_insert_rowid()")
        test_id = (await cur.fetchone())[0]

    await state.clear()

    await message.answer(
        f"✅ Добавлено: **{name}**\n"
        f"Откроется: **{fmt_dt(open_dt)}**\n"
        f"Закроется: **{fmt_dt(close_dt)}**\n"
        f"Напоминания: каждый день в **{DAILY_REMIND_HOUR:02d}:{DAILY_REMIND_MINUTE:02d} МСК**",
        parse_mode="Markdown",
        reply_markup=MAIN_KB,
    )

    # Карточка с кнопками
    now = datetime.now(MSK)
    rem = remaining_human(now, close_dt) if now >= open_dt else f"откроется через {remaining_human(now, open_dt).replace('осталось', '').strip()}"
    await message.answer(
        f"**{name}**\n"
        f"Окно: **{fmt_dt(open_dt)}** → **{fmt_dt(close_dt)}**\n"
        f"⏳ {rem}",
        parse_mode="Markdown",
        reply_markup=test_keyboard(test_id),
    )


# ====== АКТИВНЫЕ (БЕЗ ID) ======
@router.message(F.text == "📋 Активные")
async def list_active(message: Message):
    await auto_expire_for_chat(message.chat.id)
    await send_tests(message, statuses=("active",))


# ====== АРХИВ ======
@router.message(F.text == "📦 Архив")
async def list_archive(message: Message):
    await auto_expire_for_chat(message.chat.id)
    await send_tests(message, statuses=("done", "expired"))


async def send_tests(message: Message, statuses: tuple[str, ...]):
    placeholders = ",".join(["?"] * len(statuses))
    params = (message.chat.id, *statuses)

    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            f"SELECT id, name, open_dt, close_dt, status "
            f"FROM tests WHERE chat_id=? AND status IN ({placeholders}) "
            f"ORDER BY close_dt ASC",
            params,
        )
        rows = await cur.fetchall()

    if not rows:
        if statuses == ("active",):
            await message.answer("Активных тестов нет. Жми ➕ Добавить тест.", reply_markup=MAIN_KB)
        else:
            await message.answer("Архив пуст.", reply_markup=MAIN_KB)
        return

    now = datetime.now(MSK)

    title = "📋 Активные тесты" if statuses == ("active",) else "📦 Архив"
    await message.answer(f"{title}: {len(rows)} шт.", reply_markup=MAIN_KB)

    for (test_id, name, open_iso, close_iso, status) in rows:
        open_dt = datetime.fromisoformat(open_iso).astimezone(MSK)
        close_dt = datetime.fromisoformat(close_iso).astimezone(MSK)

        if status == "active":
            if now < open_dt:
                state = "⏳ Ещё не открылся"
                rem = f"откроется через {remaining_human(now, open_dt).replace('осталось', '').strip()}"
            else:
                state = "🟢 Открыт"
                rem = remaining_human(now, close_dt)
        elif status == "done":
            state = "✅ Выполнен"
            rem = "—"
        else:
            state = "🔴 Просрочен"
            rem = "—"

        text = (
            f"**{name}**\n"
            f"{state}\n"
            f"Окно: **{fmt_dt(open_dt)}** → **{fmt_dt(close_dt)}**"
        )
        if status == "active":
            text += f"\n⏳ {rem}\nНапоминания: каждый день в **{DAILY_REMIND_HOUR:02d}:{DAILY_REMIND_MINUTE:02d} МСК**"
            kb = test_keyboard(test_id)
        else:
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🗑 Удалить", callback_data=f"del:{test_id}")]]
            )

        await message.answer(text, parse_mode="Markdown", reply_markup=kb)


# ====== CALLBACK КНОПКИ ======
@router.callback_query(F.data.startswith("done:"))
async def cb_done(call: CallbackQuery):
    test_id = int(call.data.split(":")[1])

    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "UPDATE tests SET status='done' WHERE chat_id=? AND id=?",
            (call.message.chat.id, test_id),
        )
        await db.commit()

    if cur.rowcount == 0:
        await call.answer("Не нашёл тест (возможно уже удалён).", show_alert=True)
        return

    await call.answer("Отмечено как сделано ✅")
    await call.message.edit_reply_markup(reply_markup=None)


@router.callback_query(F.data.startswith("del:"))
async def cb_del(call: CallbackQuery):
    test_id = int(call.data.split(":")[1])

    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "DELETE FROM tests WHERE chat_id=? AND id=?",
            (call.message.chat.id, test_id),
        )
        await db.commit()

    if cur.rowcount == 0:
        await call.answer("Не нашёл тест (возможно уже удалён).", show_alert=True)
        return

    await call.answer("Удалено 🗑")
    await call.message.edit_reply_markup(reply_markup=None)


# ====== ПЛАНИРОВЩИКИ ======
async def job_check_open_close(bot: Bot):
    """
    Каждую минуту:
      - если тест стал открыт -> отправить "Открылся" (один раз)
      - если срок вышел -> пометить expired
    """
    now = datetime.now(MSK)

    async with aiosqlite.connect(DB_PATH) as db:
        # Открытие
        cur = await db.execute(
            "SELECT id, chat_id, name, open_dt, close_dt FROM tests "
            "WHERE status='active' AND opened_sent=0"
        )
        rows = await cur.fetchall()

        for test_id, chat_id, name, open_iso, close_iso in rows:
            open_dt = datetime.fromisoformat(open_iso).astimezone(MSK)
            close_dt = datetime.fromisoformat(close_iso).astimezone(MSK)

            if now >= open_dt and now < close_dt:
                await bot.send_message(
                    chat_id,
                    f"🟢 Открылся тест: **{name}**\n"
                    f"Доступен до: **{fmt_dt(close_dt)}**\n"
                    f"⏳ {remaining_human(now, close_dt)}\n"
                    "Когда завершишь — нажми ✅",
                    parse_mode="Markdown",
                    reply_markup=test_keyboard(test_id),
                )
                await db.execute("UPDATE tests SET opened_sent=1 WHERE id=?", (test_id,))

        # Просрочка
        cur2 = await db.execute("SELECT id, close_dt FROM tests WHERE status='active'")
        rows2 = await cur2.fetchall()

        for test_id, close_iso in rows2:
            close_dt = datetime.fromisoformat(close_iso).astimezone(MSK)
            if now >= close_dt:
                await db.execute("UPDATE tests SET status='expired' WHERE id=?", (test_id,))

        await db.commit()


async def job_daily_reminders(bot: Bot):
    """
    Каждый день в 18:00 МСК:
      - напоминает по всем активным тестам, которые уже открыты и не закрыты
      - и ещё не напоминал сегодня
    """
    now = datetime.now(MSK)
    today = date.today().isoformat()

    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT id, chat_id, name, open_dt, close_dt, last_remind_date "
            "FROM tests WHERE status='active' AND opened_sent=1"
        )
        rows = await cur.fetchall()

        for test_id, chat_id, name, open_iso, close_iso, last_date in rows:
            open_dt = datetime.fromisoformat(open_iso).astimezone(MSK)
            close_dt = datetime.fromisoformat(close_iso).astimezone(MSK)

            if not (now >= open_dt and now < close_dt):
                continue
            if last_date == today:
                continue

            await bot.send_message(
                chat_id,
                f"🔔 Напоминание: **{name}** ещё не отмечен как выполненный.\n"
                f"Окно закрывается: **{fmt_dt(close_dt)}**\n"
                f"⏳ {remaining_human(now, close_dt)}\n"
                "Нажми ✅ когда сделаешь.",
                parse_mode="Markdown",
                reply_markup=test_keyboard(test_id),
            )

            await db.execute(
                "UPDATE tests SET last_remind_date=? WHERE id=?",
                (today, test_id),
            )

        await db.commit()


# ====== ЗАПУСК ======
async def main():
    await init_db()

    bot = Bot(BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    scheduler = AsyncIOScheduler(timezone=MSK)
    scheduler.add_job(job_check_open_close, "interval", minutes=1, args=[bot])
    scheduler.add_job(
        job_daily_reminders,
        "cron",
        hour=DAILY_REMIND_HOUR,
        minute=DAILY_REMIND_MINUTE,
        args=[bot],
    )
    scheduler.start()

    logging.info("Бот запущен. Напоминания в 18:00 МСК.")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
