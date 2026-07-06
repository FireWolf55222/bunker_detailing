import asyncio
import logging
import sqlite3
import html
import re
from datetime import datetime
from os import getenv, path

from aiogram import Bot, Dispatcher, Router, types
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    ReplyKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardRemove,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    CallbackQuery,
    FSInputFile,
)
from aiogram_calendar import SimpleCalendar, SimpleCalendarCallback
from dotenv import load_dotenv

# ---------- Загрузка переменных окружения ----------
load_dotenv()
BOT_TOKEN = getenv("BOT_TOKEN")
MANAGER_ID = getenv("MANAGER_ID")
if not BOT_TOKEN or not MANAGER_ID:
    raise ValueError("Не заданы BOT_TOKEN или MANAGER_ID в .env")
MANAGER_ID = int(MANAGER_ID)

logging.basicConfig(level=logging.INFO)

# ---------- База данных ----------
DB_NAME = "bunker_requests.db"

def init_db():
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            username TEXT,
            service TEXT,
            date_time TEXT,
            car TEXT,
            phone TEXT,
            comment TEXT,
            status TEXT DEFAULT 'новая',
            created_at TEXT
        )
    """)
    conn.commit()
    conn.close()

def save_request(user_id, username, service, date_time, car, phone, comment):
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO requests (user_id, username, service, date_time, car, phone, comment, status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'новая', ?)
    """, (user_id, username, service, date_time, car, phone, comment, datetime.now().isoformat()))
    conn.commit()
    conn.close()
    return cur.lastrowid

def get_requests(limit=5, offset=0, status_filter=None):
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    query = "SELECT id, user_id, username, service, date_time, car, phone, comment, status, created_at FROM requests"
    params = []
    if status_filter and status_filter != 'все':
        query += " WHERE status = ?"
        params.append(status_filter)
    query += " ORDER BY id DESC LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    cur.execute(query, params)
    rows = cur.fetchall()
    conn.close()
    return rows

def count_requests(status_filter=None):
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    query = "SELECT COUNT(*) FROM requests"
    params = []
    if status_filter and status_filter != 'все':
        query += " WHERE status = ?"
        params.append(status_filter)
    cur.execute(query, params)
    count = cur.fetchone()[0]
    conn.close()
    return count

def get_request_by_id(req_id):
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    cur.execute("SELECT * FROM requests WHERE id = ?", (req_id,))
    row = cur.fetchone()
    conn.close()
    return row

def update_request_status(req_id, new_status):
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    cur.execute("UPDATE requests SET status = ? WHERE id = ?", (new_status, req_id))
    conn.commit()
    conn.close()

def delete_request(req_id):
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    cur.execute("DELETE FROM requests WHERE id = ?", (req_id,))
    conn.commit()
    conn.close()

def get_stats():
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM requests")
    total = cur.fetchone()[0]
    cur.execute("SELECT service, COUNT(*) FROM requests GROUP BY service")
    by_service = cur.fetchall()
    cur.execute("SELECT status, COUNT(*) FROM requests GROUP BY status")
    by_status = cur.fetchall()
    conn.close()
    return total, by_service, by_status

# ---------- FSM состояния ----------
class Booking(StatesGroup):
    waiting_service = State()
    waiting_other_service = State()
    waiting_date = State()
    waiting_time = State()
    waiting_car = State()
    waiting_phone = State()
    waiting_comment = State()
    waiting_confirm = State()

# ---------- Клавиатуры ----------
skip_kb = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="Пропустить")]],
    resize_keyboard=True,
    one_time_keyboard=True
)

confirm_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="✅ Да, всё верно"), KeyboardButton(text="❌ Нет, исправить")]
    ],
    resize_keyboard=True,
    one_time_keyboard=True
)

# ---------- Инициализация бота ----------
bot = Bot(token=BOT_TOKEN)
storage = MemoryStorage()
dp = Dispatcher(storage=storage)
router = Router()
dp.include_router(router)

# ---------- Вспомогательные функции для админки ----------
def format_request_row(row):
    req_id, user_id, username, service, date_time, car, phone, comment, status, created_at = row
    status_emoji = {
        'новая': '🟢',
        'подтверждена': '🟡',
        'выполнена': '🟣',
        'отменена': '🔴'
    }.get(status, '⚪')
    date_short = datetime.fromisoformat(created_at).strftime("%d.%m %H:%M")
    return f"{status_emoji} #{req_id} {html.escape(service)} — {html.escape(car)} ({date_short})"

def get_status_kb(req_id):
    buttons = [
        [InlineKeyboardButton(text="🟢 Новая", callback_data=f"setstatus_{req_id}_новая"),
         InlineKeyboardButton(text="🟡 Подтверждена", callback_data=f"setstatus_{req_id}_подтверждена")],
        [InlineKeyboardButton(text="🟣 Выполнена", callback_data=f"setstatus_{req_id}_выполнена"),
         InlineKeyboardButton(text="🔴 Отменена", callback_data=f"setstatus_{req_id}_отменена")],
        [InlineKeyboardButton(text="🗑 Удалить", callback_data=f"delete_{req_id}")]
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)

# ---------- Обработчики клиентской части ----------
@router.message(Command("start"))
async def cmd_start(message: types.Message, state: FSMContext):
    await state.clear()
    photo_path = "welcome.jpg"
    caption = (
        "🚗 <b>Добро пожаловать в BUNKER Detailing!</b>\n\n"
        "Мы заботимся о вашем автомобиле, чтобы он сиял как новый. ✨\n"
        "Наши услуги:\n"
        "• 🧼 Мойка кузова\n"
        "• ✨ Полировка\n"
        "• 🛡 Керамическое покрытие\n"
        "• 🧹 Химчистка салона\n"
        "• 🎨 Комплексная подготовка\n\n"
        "📍 <b>Адрес:</b> Тюмень, ул. Сиреневая, 25\n"
        "📞 <b>Телефон:</b> <a href='tel:+79222220572'>+7 (922) 222-05-72</a>\n"
        "Нажмите кнопку ниже, чтобы записаться! 👇"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Записаться", callback_data="start_booking")]
    ])
    if path.exists(photo_path):
        photo = FSInputFile(photo_path)
        await message.answer_photo(photo, caption=caption, reply_markup=kb, parse_mode="HTML")
    else:
        await message.answer(caption, reply_markup=kb, parse_mode="HTML")

@router.callback_query(lambda c: c.data == "start_booking")
async def start_booking(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.delete()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🧼 Мойка", callback_data="service_Мойка")],
        [InlineKeyboardButton(text="✨ Полировка", callback_data="service_Полировка")],
        [InlineKeyboardButton(text="🛡 Керамика", callback_data="service_Керамика")],
        [InlineKeyboardButton(text="🧹 Химчистка", callback_data="service_Химчистка")],
        [InlineKeyboardButton(text="🎨 Комплекс", callback_data="service_Комплекс")],
        [InlineKeyboardButton(text="✏️ Другое (впишу сам)", callback_data="service_Другое")]
    ])
    await callback.message.answer(
        "🛠 <b>Выберите услугу</b> или нажмите «Другое», чтобы ввести свой вариант:",
        reply_markup=kb,
        parse_mode="HTML"
    )
    await state.set_state(Booking.waiting_service)

@router.callback_query(Booking.waiting_service)
async def process_service_selection(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    service = callback.data.replace("service_", "")
    if service == "Другое":
        await callback.message.edit_text(
            "✏️ Напишите, какая услуга вас интересует:",
            reply_markup=None
        )
        await state.set_state(Booking.waiting_other_service)
    else:
        await state.update_data(service=service)
        # Создаём календарь с русской локализацией
        calendar = SimpleCalendar(locale='ru')  # <--- ВОТ ЗДЕСЬ РУСИФИКАЦИЯ
        await callback.message.answer(
            "📅 <b>Выберите дату</b> в календаре ниже (листайте стрелками):",
            reply_markup=await calendar.start_calendar(),
            parse_mode="HTML"
        )
        await state.set_state(Booking.waiting_date)

@router.message(Booking.waiting_other_service)
async def process_other_service(message: types.Message, state: FSMContext):
    if not message.text.strip():
        await message.answer("Пожалуйста, напишите название услуги.")
        return
    await state.update_data(service=message.text.strip())
    calendar = SimpleCalendar(locale='ru')  # <--- РУСИФИКАЦИЯ
    await message.answer(
        "📅 <b>Выберите дату</b> в календаре ниже (листайте стрелками):",
        reply_markup=await calendar.start_calendar(),
        parse_mode="HTML"
    )
    await state.set_state(Booking.waiting_date)

# Обработчик выбора даты из календаря
@router.callback_query(SimpleCalendarCallback.filter())
async def process_calendar(callback: CallbackQuery, callback_data: SimpleCalendarCallback, state: FSMContext):
    calendar = SimpleCalendar(locale='ru')  # тоже русифицируем обработчик
    selected, date = await calendar.process_selection(callback, callback_data)
    if selected:
        await state.update_data(date=date.strftime("%d.%m.%Y"))
        await callback.message.edit_text(
            f"📅 Выбрана дата: <b>{date.strftime('%d.%m.%Y')}</b>\n"
            "Теперь укажите время (например, <i>14:00</i>):",
            parse_mode="HTML"
        )
        await state.set_state(Booking.waiting_time)

@router.message(Booking.waiting_time)
async def process_time(message: types.Message, state: FSMContext):
    time_str = message.text.strip()
    if not re.match(r'\d{2}:\d{2}', time_str):
        await message.answer(
            "❌ Неверный формат. Пожалуйста, укажите время в формате <b>ЧЧ:ММ</b>\n"
            "Например: <i>14:00</i>",
            parse_mode="HTML"
        )
        return
    data = await state.get_data()
    date_part = data.get("date", "")
    date_time = f"{date_part} {time_str}"
    await state.update_data(date_time=date_time)
    await message.answer(
        "🚘 <b>Укажите марку и модель автомобиля</b>\n"
        "Например: <i>Toyota Camry</i>",
        parse_mode="HTML"
    )
    await state.set_state(Booking.waiting_car)

@router.message(Booking.waiting_car)
async def process_car(message: types.Message, state: FSMContext):
    car = message.text.strip()
    if not car:
        await message.answer("Пожалуйста, введите марку и модель.")
        return
    await state.update_data(car=car)
    await message.answer(
        "📞 <b>Укажите ваш контактный телефон</b>\n"
        "Например: <i>+7 (123) 456-78-90</i>",
        parse_mode="HTML"
    )
    await state.set_state(Booking.waiting_phone)

@router.message(Booking.waiting_phone)
async def process_phone(message: types.Message, state: FSMContext):
    phone = message.text.strip()
    if not phone:
        await message.answer("Пожалуйста, укажите телефон для связи.")
        return
    if not any(ch.isdigit() for ch in phone):
        await message.answer("❌ Номер должен содержать цифры. Попробуйте ещё раз.")
        return
    await state.update_data(phone=phone)
    await message.answer(
        "💬 <b>Комментарий к заявке</b> (необязательно)\n"
        "Если есть особые пожелания, напишите их. Или нажмите «Пропустить».",
        reply_markup=skip_kb,
        parse_mode="HTML"
    )
    await state.set_state(Booking.waiting_comment)

@router.message(Booking.waiting_comment)
async def process_comment(message: types.Message, state: FSMContext):
    comment = message.text.strip()
    if comment == "Пропустить":
        comment = "Без комментария"
    await state.update_data(comment=comment)
    data = await state.get_data()
    text = (
        "✅ <b>Проверьте введённые данные:</b>\n\n"
        f"🛠 Услуга: <b>{html.escape(data.get('service'))}</b>\n"
        f"📅 Дата/время: <b>{html.escape(data.get('date_time'))}</b>\n"
        f"🚘 Авто: <b>{html.escape(data.get('car'))}</b>\n"
        f"📞 Телефон: <b>{html.escape(data.get('phone'))}</b>\n"
        f"💬 Комментарий: <b>{html.escape(data.get('comment'))}</b>\n\n"
        "Всё верно? Нажмите «Да» или «Нет»."
    )
    await message.answer(text, reply_markup=confirm_kb, parse_mode="HTML")
    await state.set_state(Booking.waiting_confirm)

@router.message(Booking.waiting_confirm)
async def process_confirm(message: types.Message, state: FSMContext):
    if message.text == "✅ Да, всё верно":
        data = await state.get_data()
        user_id = message.from_user.id
        username = message.from_user.username or "Не указан"
        req_id = save_request(
            user_id,
            username,
            data.get('service'),
            data.get('date_time'),
            data.get('car'),
            data.get('phone'),
            data.get('comment')
        )
        report = (
            f"🚗 <b>Новая заявка # {req_id}</b>\n"
            f"🛠 Услуга: {html.escape(data.get('service'))}\n"
            f"📅 Дата/время: {html.escape(data.get('date_time'))}\n"
            f"🚘 Авто: {html.escape(data.get('car'))}\n"
            f"📞 Телефон: {html.escape(data.get('phone'))}\n"
            f"💬 Комментарий: {html.escape(data.get('comment'))}\n"
            f"👤 От: @{html.escape(username)} (ID: {user_id})"
        )
        try:
            await bot.send_message(chat_id=MANAGER_ID, text=report, parse_mode="HTML")
        except Exception as e:
            logging.error(f"Не удалось отправить менеджеру: {e}")
            await message.answer(
                "⚠️ Произошла ошибка при отправке. Мы уже работаем над этим.\n"
                "Попробуйте позже или свяжитесь с нами по телефону.",
                reply_markup=ReplyKeyboardRemove()
            )
            await state.clear()
            return
        await message.answer(
            "✅ <b>Спасибо!</b> Ваша заявка принята.\n"
            "Наш менеджер свяжется с вами в ближайшее время для подтверждения. 📞\n\n"
            "Оставайтесь на связи! 🚗",
            reply_markup=ReplyKeyboardRemove(),
            parse_mode="HTML"
        )
        await state.clear()
    elif message.text == "❌ Нет, исправить":
        await message.answer(
            "Хорошо, давайте начнём заново. Нажмите /start, чтобы перезапустить запись.",
            reply_markup=ReplyKeyboardRemove()
        )
        await state.clear()
    else:
        await message.answer(
            "Пожалуйста, нажмите одну из кнопок: «✅ Да» или «❌ Нет».",
            reply_markup=confirm_kb
        )

# ---------- Админ-панель ----------
@router.message(Command("admin"))
async def admin_panel(message: types.Message):
    if message.from_user.id != MANAGER_ID:
        await message.answer("⛔ У вас нет доступа.")
        return
    await show_main_menu(message)

async def show_main_menu(message: types.Message, edit=False):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📋 Список заявок", callback_data="list_all")],
        [InlineKeyboardButton(text="📊 Статистика", callback_data="stats")],
        [InlineKeyboardButton(text="🔍 Фильтр по статусу", callback_data="filter_menu")]
    ])
    text = "🏢 <b>Админ-панель BUNKER</b>\nВыберите действие:"
    if edit:
        await message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    else:
        await message.answer(text, reply_markup=kb, parse_mode="HTML")

@router.callback_query(lambda c: c.data == "admin_main")
async def back_to_main(callback: CallbackQuery):
    await callback.answer()
    await show_main_menu(callback.message, edit=True)

@router.callback_query(lambda c: c.data == "list_all")
async def list_requests(callback: CallbackQuery):
    await callback.answer()
    await show_requests_page(callback.message, status_filter="все", page=0)

@router.callback_query(lambda c: c.data.startswith("list_"))
async def list_with_filter(callback: CallbackQuery):
    await callback.answer()
    parts = callback.data.split("_")
    status = parts[1] if len(parts) > 1 else "все"
    page = int(parts[2]) if len(parts) > 2 else 0
    await show_requests_page(callback.message, status_filter=status, page=page)

async def show_requests_page(message, status_filter="все", page=0):
    per_page = 5
    offset = page * per_page
    rows = get_requests(limit=per_page, offset=offset, status_filter=status_filter)
    total = count_requests(status_filter)
    total_pages = (total + per_page - 1) // per_page

    if not rows:
        text = "📭 Заявок с таким фильтром нет."
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="◀️ Назад", callback_data="admin_main")]
        ])
        await message.edit_text(text, reply_markup=kb)
        return

    lines = [f"📋 <b>Заявки</b> (фильтр: {status_filter}) — стр. {page+1}/{total_pages}"]
    for row in rows:
        lines.append(format_request_row(row))
    text = "\n".join(lines)

    nav_buttons = []
    if page > 0:
        nav_buttons.append(InlineKeyboardButton(text="⬅️", callback_data=f"list_{status_filter}_{page-1}"))
    if page < total_pages - 1:
        nav_buttons.append(InlineKeyboardButton(text="➡️", callback_data=f"list_{status_filter}_{page+1}"))
    kb_buttons = [nav_buttons] if nav_buttons else []

    for row in rows:
        req_id = row[0]
        kb_buttons.append([InlineKeyboardButton(text=f"Детали #{req_id}", callback_data=f"detail_{req_id}")])

    kb_buttons.append([InlineKeyboardButton(text="◀️ Назад в меню", callback_data="admin_main")])
    kb_buttons.append([InlineKeyboardButton(text="🔄 Обновить", callback_data=f"list_{status_filter}_{page}")])

    kb = InlineKeyboardMarkup(inline_keyboard=kb_buttons)
    await message.edit_text(text, reply_markup=kb, parse_mode="HTML")

@router.callback_query(lambda c: c.data.startswith("detail_"))
async def show_detail(callback: CallbackQuery):
    req_id = int(callback.data.split("_")[1])
    row = get_request_by_id(req_id)
    if not row:
        await callback.answer("Заявка не найдена")
        return
    await callback.answer()
    text = (
        f"📄 <b>Заявка #{row[0]}</b>\n"
        f"👤 Клиент: @{html.escape(row[2] or 'без username')} (ID: {row[1]})\n"
        f"🛠 Услуга: {html.escape(row[3])}\n"
        f"📅 Дата/время: {html.escape(row[4])}\n"
        f"🚘 Авто: {html.escape(row[5])}\n"
        f"📞 Телефон: <a href='tel:{html.escape(row[6])}'>{html.escape(row[6])}</a>\n"
        f"💬 Комментарий: {html.escape(row[7])}\n"
        f"📊 Статус: {row[8]}\n"
        f"📅 Дата создания: {datetime.fromisoformat(row[9]).strftime('%d.%m.%Y %H:%M')}"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="◀️ Назад к списку", callback_data="list_all")],
        *get_status_kb(req_id).inline_keyboard
    ])
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")

@router.callback_query(lambda c: c.data.startswith("setstatus_"))
async def set_status(callback: CallbackQuery):
    _, req_id, new_status = callback.data.split("_")
    req_id = int(req_id)
    update_request_status(req_id, new_status)
    await callback.answer(f"Статус изменён на «{new_status}»")
    await show_detail(callback)

@router.callback_query(lambda c: c.data.startswith("delete_"))
async def delete_req(callback: CallbackQuery):
    req_id = int(callback.data.split("_")[1])
    delete_request(req_id)
    await callback.answer("Заявка удалена")
    await show_requests_page(callback.message, status_filter="все", page=0)

@router.callback_query(lambda c: c.data == "filter_menu")
async def filter_menu(callback: CallbackQuery):
    await callback.answer()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🟢 Все", callback_data="list_все_0")],
        [InlineKeyboardButton(text="🟢 Новые", callback_data="list_новая_0")],
        [InlineKeyboardButton(text="🟡 Подтверждены", callback_data="list_подтверждена_0")],
        [InlineKeyboardButton(text="🟣 Выполнены", callback_data="list_выполнена_0")],
        [InlineKeyboardButton(text="🔴 Отменены", callback_data="list_отменена_0")],
        [InlineKeyboardButton(text="◀️ Назад", callback_data="admin_main")]
    ])
    await callback.message.edit_text("🔍 <b>Выберите статус для фильтрации:</b>", reply_markup=kb, parse_mode="HTML")

@router.callback_query(lambda c: c.data == "stats")
async def show_stats(callback: CallbackQuery):
    await callback.answer()
    total, by_service, by_status = get_stats()
    lines = ["📊 <b>Статистика заявок BUNKER</b>"]
    lines.append(f"Всего: {total}")
    lines.append("\nПо услугам:")
    for s, cnt in by_service:
        lines.append(f"  {html.escape(s)}: {cnt}")
    lines.append("\nПо статусам:")
    for s, cnt in by_status:
        emoji = {'новая':'🟢','подтверждена':'🟡','выполнена':'🟣','отменена':'🔴'}.get(s,'⚪')
        lines.append(f"  {emoji} {s}: {cnt}")
    text = "\n".join(lines)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="◀️ Назад в меню", callback_data="admin_main")]
    ])
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")

# ---------- Запуск ----------
async def main():
    init_db()
    logging.info("Бот BUNKER запущен")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())