import asyncio
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    BotCommand
)

# ================= НАСТРОЙКИ =================
BOT_TOKEN = "9035941301:AAEZZV3e9-YQF7DM5qsCfavXT02zkzHQytk"
ADMIN_ID = 729503232
CHANNEL_ID = -1003940048482
CHANNEL_URL = "https://t.me/vip_bunker"
MANAGER_URL = "https://t.me/manager_vip_bunker"

PRICE_RUB = 1000
CARD_NUMBER = "2202 2053 1633 0601"
BANK_NAME = "Сбербанк"

# Часовой пояс по умолчанию (UTC+5 — Оренбург / Екатеринбург).
# Если при вводе времени написать "МСК", бот автоматически посчитает по Москве (UTC+3).
LOCAL_TZ_OFFSET = 5
# За сколько минут до начала матча автоматически закрывать выдачу прогноза
CLOSE_BEFORE_MINUTES = 5

# Защита от фейков: True = пускать только тех, у кого установлен @username в Telegram
REQUIRE_USERNAME = True
# Максимальный ID для защиты от свежесозданных аккаунтов-однодневок (0 = выключено)
MAX_ALLOWED_USER_ID = 0
# =============================================

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
router = Router()
dp.include_router(router)

LOCAL_TZ = timezone(timedelta(hours=LOCAL_TZ_OFFSET))
MSK_TZ = timezone(timedelta(hours=3))

DATA_DIR = os.getenv("DATA_DIR", ".")
os.makedirs(DATA_DIR, exist_ok=True)
conn = sqlite3.connect(os.path.join(DATA_DIR, "vip_bunker.db"))
cursor = conn.cursor()

cursor.execute("""
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    has_debt INTEGER DEFAULT 0,
    took_current INTEGER DEFAULT 0
)
""")
cursor.execute("""
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
)
""")
defaults = {
    "current_pick": "",
    "current_photo": "",
    "current_odds": "",
    "current_time": "",
    "close_ts": "0",
    "welcome_photo": "",
    "pick_closed": "0"
}
for k, v in defaults.items():
    cursor.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))
conn.commit()


def get_setting(key: str) -> str:
    cursor.execute("SELECT value FROM settings WHERE key = ?", (key,))
    row = cursor.fetchone()
    return row[0] if row else ""


def set_setting(key: str, value: str):
    cursor.execute("UPDATE settings SET value = ? WHERE key = ?", (value, key))
    conn.commit()


def parse_start_timestamp(time_str: str) -> tuple[int, str]:
    is_msk = bool(re.search(r"(мск|msk)", time_str, re.IGNORECASE))
    target_tz = MSK_TZ if is_msk else LOCAL_TZ
    now_dt = datetime.now(target_tz)

    start_dt = None

    m_date = re.search(r"(\d{1,2})[./](\d{1,2})\s+(\d{1,2})[:.-](\d{2})", time_str)
    if m_date:
        day, month, hour, minute = map(int, m_date.groups())
        try:
            start_dt = datetime(now_dt.year, month, day, hour, minute, tzinfo=target_tz)
            if start_dt < now_dt - timedelta(days=30):
                start_dt = start_dt.replace(year=now_dt.year + 1)
        except ValueError:
            start_dt = None
    else:
        m_time = re.search(r"(\d{1,2})[:.-](\d{2})", time_str)
        if m_time:
            hour, minute = map(int, m_time.groups())
            if 0 <= hour <= 23 and 0 <= minute <= 59:
                start_dt = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if start_dt <= now_dt - timedelta(hours=2):
                    start_dt += timedelta(days=1)

    if not start_dt:
        return 0, time_str

    close_dt = start_dt - timedelta(minutes=CLOSE_BEFORE_MINUTES)
    msk_time_str = start_dt.astimezone(MSK_TZ).strftime("%H:%M МСК")
    if is_msk:
        display_time = msk_time_str
    else:
        local_time_str = start_dt.strftime("%H:%M")
        display_time = f"{msk_time_str} ({local_time_str} местн.)"

    return int(close_dt.timestamp()), display_time


def is_pick_closed_now() -> bool:
    if get_setting("pick_closed") == "1":
        return True
    close_ts_str = get_setting("close_ts")
    if close_ts_str and close_ts_str.isdigit():
        close_ts = int(close_ts_str)
        if close_ts > 0 and datetime.now(timezone.utc).timestamp() >= close_ts:
            set_setting("pick_closed", "1")
            return True
    return False


def register_user(user_id: int, username: str):
    uname = f"@{username}" if username else f"ID:{user_id}"
    cursor.execute(
        "INSERT OR IGNORE INTO users (user_id, username) VALUES (?, ?)",
        (user_id, uname)
    )
    cursor.execute("UPDATE users SET username = ? WHERE user_id = ?", (uname, user_id))
    conn.commit()


def get_user(user_id: int):
    cursor.execute("SELECT user_id, username, has_debt, took_current FROM users WHERE user_id = ?", (user_id,))
    return cursor.fetchone()


class BotStates(StatesGroup):
    waiting_pick_odds = State()
    waiting_pick_time = State()
    waiting_new_pick = State()
    waiting_welcome_photo = State()
    waiting_receipt = State()
    waiting_broadcast = State()


async def is_subscribed(user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id=CHANNEL_ID, user_id=user_id)
        return member.status in ("member", "administrator", "creator")
    except Exception:
        return False


def check_antifake(user_obj) -> tuple[bool, str]:
    if user_obj.id == ADMIN_ID:
        return True, ""
    if REQUIRE_USERNAME and not user_obj.username:
        return False, (
            "🛡 <b>Защита от фейковых аккаунтов</b>\n\n"
            "Для получения прогнозов на послеоплату в вашем профиле Telegram должно быть установлено <b>имя пользователя (@username)</b>.\n\n"
            "Укажите @username в настройках Telegram (Настройки → Имя пользователя) и нажмите кнопку ниже:"
        )
    if MAX_ALLOWED_USER_ID > 0 and user_obj.id > MAX_ALLOWED_USER_ID:
        return False, (
            "🛡 <b>Ограничение для новых аккаунтов</b>\n\n"
            "Автоматическая выдача послеоплаты недоступна для свежесозданных аккаунтов. "
            "Для ручного допуска напишите нашему менеджеру:"
        )
    return True, ""


# --- Клавиатуры ---
def sub_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 Подписаться на канал", url=CHANNEL_URL)],
        [InlineKeyboardButton(text="✅ Я подписался", callback_data="check_sub")],
        [
            InlineKeyboardButton(text="❓ Вопросы", callback_data="faq_menu"),
            InlineKeyboardButton(text="💬 Написать...", url=MANAGER_URL)
        ]
    ])


def main_client_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👉 ПОЛУЧИТЬ ПРОГНОЗ", callback_data="get_pick", style="success")],
        [
            InlineKeyboardButton(text="❓ Вопросы", callback_data="faq_menu"),
            InlineKeyboardButton(text="💬 Написать...", url=MANAGER_URL)
        ]
    ])


def faq_menu_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🤝 Как это работает?", callback_data="faq_how")],
        [InlineKeyboardButton(text="💰 Сколько стоит?", callback_data="faq_price")],
        [InlineKeyboardButton(text="🕒 Когда выходит прогноз?", callback_data="faq_time")],
        [InlineKeyboardButton(text="💵 Какую сумму ставить?", callback_data="faq_bank")],
        [InlineKeyboardButton(text="💳 Как оплатить?", callback_data="faq_pay")],
        [InlineKeyboardButton(text="⏳ Не успеваю оплатить", callback_data="faq_late")],
        [InlineKeyboardButton(text="🤔 Не поставил — нужно платить?", callback_data="faq_nobet")],
        [InlineKeyboardButton(text="📉 У букмекера другой кэф", callback_data="faq_odds")],
        [InlineKeyboardButton(text="⚠️ Матч отменили или возврат", callback_data="faq_refund")],
        [InlineKeyboardButton(text="⏸ Почему новый прогноз недоступен?", callback_data="faq_blocked")],
        [
            InlineKeyboardButton(text="💬 Написать нам", url=MANAGER_URL),
            InlineKeyboardButton(text="🏠 Меню", callback_data="back_main")
        ]
    ])


def faq_answer_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="⬅️ К вопросам", callback_data="faq_menu"),
            InlineKeyboardButton(text="🏠 Меню", callback_data="back_main")
        ],
        [InlineKeyboardButton(text="💬 Написать нам", url=MANAGER_URL)]
    ])


def agree_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"🤝 Согласен ({PRICE_RUB} ₽ при заходе)", callback_data="confirm_take", style="success")],
        [
            InlineKeyboardButton(text="❓ Вопросы", callback_data="faq_menu"),
            InlineKeyboardButton(text="🏠 Меню", callback_data="back_main")
        ]
    ])


def debt_pay_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🧾 Отправить скриншот чека", callback_data="send_receipt", style="primary")],
        [
            InlineKeyboardButton(text="❓ Вопросы", callback_data="faq_menu"),
            InlineKeyboardButton(text="💬 Написать...", url=MANAGER_URL)
        ]
    ])


def support_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="❓ Частые вопросы", callback_data="faq_menu"),
            InlineKeyboardButton(text="💬 Написать менеджеру", url=MANAGER_URL)
        ],
        [InlineKeyboardButton(text="🏠 Главное меню", callback_data="back_main")]
    ])


def admin_kb(took_count: int = 0, debt_count: int = 0):
    is_closed = is_pick_closed_now()
    toggle_text = "🟢 Открыть выдачу прогноза" if is_closed else "🔒 Закрыть выдачу (Стоп-тайм)"

    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Выложить новый прогноз", callback_data="admin_new_pick")],
        [InlineKeyboardButton(text=toggle_text, callback_data="admin_toggle_close")],
        [InlineKeyboardButton(text="✅ Прогноз ЗАШЁЛ (разослать реквизиты)", callback_data="admin_win")],
        [InlineKeyboardButton(text="❌ Прогноз НЕ ЗАШЁЛ (обнулить)", callback_data="admin_lose")],
        [
            InlineKeyboardButton(text=f"📊 Взяли: {took_count} | Долги: {debt_count}", callback_data="admin_stats"),
            InlineKeyboardButton(text="👥 Все в базе", callback_data="admin_all_users")
        ],
        [
            InlineKeyboardButton(text="📢 Рассылка", callback_data="admin_broadcast"),
            InlineKeyboardButton(text="🖼 Баннер", callback_data="admin_welcome_photo")
        ],
        [
            InlineKeyboardButton(text="🔄 Обновить", callback_data="admin_refresh"),
            InlineKeyboardButton(text="🔓 Снять долг", callback_data="admin_unblock_menu")
        ]
    ])


FAQ_ANSWERS = {
    "faq_how": (
        "🤝 <b>Как это работает?</b>\n\n"
        "1. Вы нажимаете «Получить прогноз» и подтверждаете участие.\n"
        "2. Бот сразу выдаёт актуальный прогноз или экспресс.\n"
        f"3. Если прогноз заходит — вы оплачиваете <b>{PRICE_RUB} ₽</b> по реквизитам в боте.\n"
        "4. Если прогноз не заходит — вы ничего не платите (<b>0 ₽</b>)."
    ),
    "faq_price": (
        f"💰 <b>Сколько стоит?</b>\n\n"
        f"Стоимость одного зашедшего прогноза — фиксированная: <b>{PRICE_RUB} ₽</b>.\n"
        "Никаких предоплат и скрытых комиссий: платите только по факту победы."
    ),
    "faq_time": (
        "🕒 <b>Когда выходит прогноз?</b>\n\n"
        "Прогнозы публикуются ежедневно по мере появления уверенных матчей в линии. "
        "Как только новый прогноз загружен — в нашем основном канале выходит анонс, а в бот приходит уведомление. "
        f"Забрать прогноз можно строго до начала матча (выдача закрывается за {CLOSE_BEFORE_MINUTES} мин. до старта)."
    ),
    "faq_bank": (
        "💵 <b>Какую сумму ставить?</b>\n\n"
        "Ставьте комфортную для вас сумму, чтобы чистая прибыль с учётом коэффициента перекрывала стоимость послеоплаты "
        f"(<b>{PRICE_RUB} ₽</b>) и приносила плюс на дистанции. Рекомендуем выделять 5–10% от игрового банка."
    ),
    "faq_pay": (
        "💳 <b>Как оплатить?</b>\n\n"
        f"После захода прогноза бот пришлёт реквизиты карты <b>{BANK_NAME}</b>. "
        "Переведите сумму, нажмите кнопку <b>«🧾 Отправить скриншот чека»</b> и прикрепите фото/скриншот перевода — "
        "после проверки доступ к новым прогнозам сразу откроется."
    ),
    "faq_late": (
        "⏳ <b>Не успеваю оплатить</b>\n\n"
        "Ничего страшного: ваш аккаунт не удаляется, просто временно приостанавливается выдача новых прогнозов. "
        "Как только появится возможность — оплатите прошлый зашедший прогноз, и доступ сразу восстановится. "
        "Если возникла нестандартная ситуация — напишите менеджеру."
    ),
    "faq_nobet": (
        "🤔 <b>Не поставил — нужно платить?</b>\n\n"
        "Нажимая кнопку «Согласен» перед получением прогноза, вы фиксируете участие в послеоплате. "
        "Система автоматически учитывает каждый выданный прогноз: чтобы брать следующие матчи, предыдущий зашедший прогноз должен быть оплачен."
    ),
    "faq_odds": (
        "📉 <b>У букмекера другой кэф</b>\n\n"
        "Коэффициенты в линии меняются в реальном времени в зависимости от прогрузов. "
        "Если кэф просел незначительно (на 0.05–0.15) — можно заходить. Если сильно упал — уточните у менеджера перед ставкой."
    ),
    "faq_refund": (
        "⚠️ <b>Матч отменили или возврат</b>\n\n"
        "Если по матчу произошёл полный возврат (расход с кэфом 1.00) или отмена игры — оплата не требуется. "
        "Если в экспрессе одно событие пошло возвратом, а итоговый купон всё равно сыграл в плюс — прогноз считается зашедшим."
    ),
    "faq_blocked": (
        "⏸ <b>Почему новый прогноз недоступен?</b>\n\n"
        "Возможны три причины:\n"
        f"1. За вами числится неоплаченный предыдущий выигрышный прогноз (<b>{PRICE_RUB} ₽</b>) — оплатите его по реквизитам в боте.\n"
        f"2. До начала матча осталось менее {CLOSE_BEFORE_MINUTES} минут или игра уже началась (стоп-тайм).\n"
        "3. Новый прогноз ещё не загружен аналитиком — следите за анонсами в канале."
    )
}


def get_payment_text(header: str) -> str:
    return (
        f"⛔️ <b>Доступ к новым прогнозам закрыт!</b>\n\n"
        f"{header}\n\n"
        f"💰 <b>К оплате:</b> <b>{PRICE_RUB} ₽</b>\n"
        f"💳 <b>Реквизиты ({BANK_NAME}):</b>\n"
        f"<code>{CARD_NUMBER}</code>\n"
        f"<i>(Нажмите на номер карты выше, чтобы скопировать)</i>\n\n"
        f"После перевода нажмите кнопку <b>«🧾 Отправить скриншот чека»</b> ниже или напишите менеджеру."
    )


async def send_payment_details(chat_id: int, header: str):
    await bot.send_message(
        chat_id=chat_id,
        text=get_payment_text(header),
        reply_markup=debt_pay_kb(),
        parse_mode="HTML"
    )


def build_announce_text() -> str:
    odds = get_setting("current_odds")
    start_time = get_setting("current_time")
    details = ""
    if odds:
        details += f"📊 <b>Коэффициент:</b> <code>{odds}</code>\n"
    if start_time:
        details += f"⏰ <b>Начало матча:</b> <code>{start_time}</code>\n"
    if details:
        details += "\n"

    return (
        "🔥 <b>ГОТОВ НОВЫЙ ПРОГНОЗ НА ПОСЛЕОПЛАТУ!</b>\n\n"
        f"{details}"
        "💰 <b>Условия:</b>\n"
        f"✅ Зашёл — оплата <b>{PRICE_RUB} ₽</b>\n"
        "❌ Не зашёл — <b>0 ₽</b>\n\n"
        f"👇 Нажмите кнопку ниже (выдача закроется за {CLOSE_BEFORE_MINUTES} мин. до старта):"
    )


async def send_welcome_screen(chat_id: int):
    odds = get_setting("current_odds")
    start_time = get_setting("current_time")
    pick_text = get_setting("current_pick")
    is_closed = is_pick_closed_now()

    active_info = ""
    if pick_text:
        if is_closed:
            active_info = "🔒 <b>Приём заявок на текущий матч закрыт (стоп-тайм).</b> Ожидайте следующий прогноз!\n\n"
        else:
            active_info = "🔥 <b>Актуальный матч уже загружен!</b>\n"
            if odds:
                active_info += f"📊 <b>Коэффициент:</b> <code>{odds}</code>\n"
            if start_time:
                active_info += f"⏰ <b>Начало:</b> <code>{start_time}</code>\n"
            active_info += "\n"

    welcome_text = (
        "🤑 <b>ПРОГНОЗЫ НА ПОСЛЕОПЛАТУ</b>\n"
        "от канала <b>«VIP BUNKER»</b>\n\n"
        "Платите, только если прогноз зашёл.\n\n"
        "1️⃣ Сначала прогноз — деньги потом, и только за победу\n"
        "2️⃣ Не зашёл — ничего не платите (<b>0 ₽</b>)\n"
        f"3️⃣ Зашёл — <b>{PRICE_RUB} ₽</b>, и берёте следующий\n\n"
        f"{active_info}"
        "👇 Актуальный прогноз — по кнопке ниже\n\n"
        "<i>18+</i>"
    )
    welcome_photo = get_setting("welcome_photo")
    if welcome_photo:
        try:
            await bot.send_photo(
                chat_id=chat_id,
                photo=welcome_photo,
                caption=welcome_text,
                reply_markup=main_client_kb(),
                parse_mode="HTML"
            )
            return
        except Exception:
            pass

    await bot.send_message(
        chat_id=chat_id,
        text=welcome_text,
        reply_markup=main_client_kb(),
        parse_mode="HTML"
    )


async def send_pick_to_user(chat_id: int, header_text: str):
    pick_text = get_setting("current_pick")
    pick_photo = get_setting("current_photo")
    odds = get_setting("current_odds")
    start_time = get_setting("current_time")

    meta_block = ""
    if odds:
        meta_block += f"📊 <b>Коэффициент:</b> <code>{odds}</code>\n"
    if start_time:
        meta_block += f"⏰ <b>Начало матча:</b> <code>{start_time}</code>\n"
    if meta_block:
        meta_block += "\n"

    full_caption = f"{header_text}\n\n{meta_block}{pick_text}\n\n🍀 Ждём захода! После матча бот пришлёт уведомление."
    if pick_photo:
        await bot.send_photo(
            chat_id=chat_id,
            photo=pick_photo,
            caption=full_caption,
            reply_markup=support_kb(),
            parse_mode="HTML"
        )
    else:
        await bot.send_message(
            chat_id=chat_id,
            text=full_caption,
            reply_markup=support_kb(),
            parse_mode="HTML"
        )


def build_admin_panel():
    pick_text = get_setting("current_pick")
    pick_photo = get_setting("current_photo")
    odds = get_setting("current_odds")
    start_time = get_setting("current_time")
    welcome_photo = get_setting("welcome_photo")
    is_closed = is_pick_closed_now()
    close_ts = int(get_setting("close_ts") or "0")

    cursor.execute("SELECT COUNT(*) FROM users WHERE took_current = 1")
    took_count = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM users WHERE has_debt = 1")
    debt_count = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM users")
    total_users = cursor.fetchone()[0]

    status_pick = pick_text if pick_text else "<i>Нет активного прогноза</i>"
    photo_mark = " (с картинкой 🖼)" if pick_photo else ""
    banner_mark = "✅ установлен" if welcome_photo else "❌ не задан"

    if is_closed:
        pick_state = "🔒 ЗАКРЫТА (стоп-тайм)"
    elif close_ts > 0:
        dt_local = datetime.fromtimestamp(close_ts, LOCAL_TZ).strftime("%H:%M")
        dt_msk = datetime.fromtimestamp(close_ts, MSK_TZ).strftime("%H:%M")
        pick_state = f"🟢 ОТКРЫТА (закроется в {dt_local} местн. / {dt_msk} МСК)"
    else:
        pick_state = "🟢 ОТКРЫТА (вручную)"

    meta_str = ""
    if odds or start_time:
        meta_str = f"📊 <b>Кэф:</b> {odds or '-'} | ⏰ <b>Начало:</b> {start_time or '-'}\n"

    text = (
        f"⚙️ <b>Панель администратора VIP BUNKER</b>\n\n"
        f"👥 <b>Всего в боте:</b> {total_users} чел.\n"
        f"🟢 <b>Взяли текущий прогноз:</b> <b>{took_count} чел.</b>\n"
        f"🔴 <b>Должников:</b> <b>{debt_count} чел.</b>\n"
        f"🚦 <b>Выдача прогноза:</b> {pick_state}\n\n"
        f"<b>Баннер приветствия:</b> {banner_mark}\n"
        f"<b>Карта:</b> <code>{CARD_NUMBER}</code> ({BANK_NAME})\n"
        f"{meta_str}"
        f"<b>Текущий прогноз{photo_mark}:</b>\n{status_pick}"
    )
    return text, admin_kb(took_count=took_count, debt_count=debt_count)


# --- Команды и навигация клиента ---
@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    is_new = get_user(message.from_user.id) is None
    register_user(message.from_user.id, message.from_user.username)

    if is_new and message.from_user.id != ADMIN_ID:
        uname = f"@{message.from_user.username}" if message.from_user.username else f"ID:{message.from_user.id}"
        try:
            await bot.send_message(
                chat_id=ADMIN_ID,
                text=f"🆕 <b>Новый пользователь запустил бота:</b> {uname} (<code>{message.from_user.id}</code>)",
                parse_mode="HTML"
            )
        except Exception:
            pass

    if not await is_subscribed(message.from_user.id):
        await message.answer(
            "👋 Привет! Доступ к прогнозам по системе <b>«Послеоплата»</b> открыт только для подписчиков нашего канала.\n\n"
            "Подпишитесь и нажмите кнопку проверки ниже:",
            reply_markup=sub_kb(),
            parse_mode="HTML"
        )
        return

    user = get_user(message.from_user.id)
    if user and user[2] == 1:
        await send_payment_details(
            chat_id=message.from_user.id,
            header="За вами числится неоплаченный прошлый выигрышный прогноз."
        )
        return

    await send_welcome_screen(message.from_user.id)


@router.message(Command("faq"))
async def cmd_faq(message: Message):
    await message.answer(
        "❓ <b>ЧАСТЫЕ ВОПРОСЫ</b>\n\n"
        "Выберите вопрос — ответим сразу. Не нашли свой — нажмите «💬 Написать нам».",
        reply_markup=faq_menu_kb(),
        parse_mode="HTML"
    )


@router.callback_query(F.data == "back_main")
async def cb_back_main(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.answer()
    user = get_user(call.from_user.id)
    if user and user[2] == 1:
        await send_payment_details(
            chat_id=call.from_user.id,
            header="За вами числится неоплаченный прошлый выигрышный прогноз."
        )
        return
    await send_welcome_screen(call.from_user.id)


@router.callback_query(F.data == "faq_menu")
async def cb_faq_menu(call: CallbackQuery):
    await call.answer()
    await call.message.answer(
        "❓ <b>ЧАСТЫЕ ВОПРОСЫ</b>\n\n"
        "Выберите вопрос — ответим сразу. Не нашли свой — нажмите «💬 Написать нам».",
        reply_markup=faq_menu_kb(),
        parse_mode="HTML"
    )


@router.callback_query(F.data.in_(FAQ_ANSWERS.keys()))
async def cb_faq_answer(call: CallbackQuery):
    await call.answer()
    answer_text = FAQ_ANSWERS[call.data]
    await call.message.edit_text(
        text=answer_text,
        reply_markup=faq_answer_kb(),
        parse_mode="HTML"
    )


@router.callback_query(F.data == "check_sub")
async def cb_check_sub(call: CallbackQuery):
    if await is_subscribed(call.from_user.id):
        user = get_user(call.from_user.id)
        if user and user[2] == 1:
            await call.message.delete()
            await send_payment_details(
                chat_id=call.from_user.id,
                header="За вами числится неоплаченный прошлый выигрышный прогноз."
            )
            return
        await call.message.delete()
        await send_welcome_screen(call.from_user.id)
    else:
        await call.answer("❌ Вы ещё не подписались на канал!", show_alert=True)


@router.callback_query(F.data == "get_pick")
async def cb_get_pick(call: CallbackQuery):
    user_id = call.from_user.id
    register_user(user_id, call.from_user.username)

    if not await is_subscribed(user_id):
        await call.message.answer("❗️ Сначала подпишитесь на канал:", reply_markup=sub_kb())
        await call.answer()
        return

    user = get_user(user_id)
    if user[2] == 1:
        await call.answer("Сначала оплатите прошлый прогноз!", show_alert=True)
        await send_payment_details(
            chat_id=user_id,
            header="Выдача заблокирована! Оплатите предыдущий выигрышный прогноз."
        )
        return

    ok_user, reason_text = check_antifake(call.from_user)
    if not ok_user:
        await call.answer()
        await call.message.answer(reason_text, reply_markup=support_kb(), parse_mode="HTML")
        return

    pick_text = get_setting("current_pick")
    if not pick_text:
        await call.answer("⏳ Сейчас нет активного прогноза. Ожидайте анонс в канале!", show_alert=True)
        return

    if user[3] == 1:
        await call.answer()
        await send_pick_to_user(user_id, "📌 <b>Ваш активный прогноз на послеоплату:</b>")
        return

    if is_pick_closed_now():
        await call.answer(f"🔒 Приём заявок закрыт (за {CLOSE_BEFORE_MINUTES} мин. до начала матча).", show_alert=True)
        return

    odds = get_setting("current_odds")
    start_time = get_setting("current_time")
    preview_meta = ""
    if odds:
        preview_meta += f"📊 <b>Коэффициент:</b> <code>{odds}</code>\n"
    if start_time:
        preview_meta += f"⏰ <b>Начало матча:</b> <code>{start_time}</code>\n"
    if preview_meta:
        preview_meta += "\n"

    await call.answer()
    await call.message.answer(
        f"⚠️ <b>Подтвердите участие в послеоплате:</b>\n\n"
        f"{preview_meta}"
        f"Если прогноз заходит — вы обязуетесь оплатить <b>{PRICE_RUB} ₽</b>.\n"
        f"В случае неоплаты доступ ко всем следующим прогнозам закрывается автоматически.",
        reply_markup=agree_kb(),
        parse_mode="HTML"
    )


@router.callback_query(F.data == "confirm_take")
async def cb_confirm_take(call: CallbackQuery):
    user_id = call.from_user.id
    user = get_user(user_id)
    if user[2] == 1:
        await call.answer("Сначала оплатите прошлый прогноз!", show_alert=True)
        await send_payment_details(
            chat_id=user_id,
            header="Выдача заблокирована! Оплатите предыдущий выигрышный прогноз."
        )
        return

    ok_user, reason_text = check_antifake(call.from_user)
    if not ok_user:
        await call.answer()
        await call.message.answer(reason_text, reply_markup=support_kb(), parse_mode="HTML")
        return

    pick_text = get_setting("current_pick")
    if not pick_text:
        await call.answer("Прогноз уже закрыт или удалён.", show_alert=True)
        return

    if is_pick_closed_now():
        await call.answer(f"🔒 Приём заявок закрыт (за {CLOSE_BEFORE_MINUTES} мин. до начала матча).", show_alert=True)
        return

    cursor.execute("UPDATE users SET took_current = 1 WHERE user_id = ?", (user_id,))
    conn.commit()

    await call.message.delete()
    await send_pick_to_user(user_id, "✅ <b>Заявка принята! Ваш прогноз:</b>")

    if user_id != ADMIN_ID:
        cursor.execute("SELECT COUNT(*) FROM users WHERE took_current = 1")
        took_now = cursor.fetchone()[0]
        uname = f"@{call.from_user.username}" if call.from_user.username else f"ID:{user_id}"
        try:
            await bot.send_message(
                chat_id=ADMIN_ID,
                text=f"➕ <b>Новый участник!</b> {uname} (<code>{user_id}</code>) забрал прогноз.\nВсего взяли: <b>{took_now} чел.</b>",
                parse_mode="HTML"
            )
        except Exception:
            pass


# --- Отправка и проверка чека ---
@router.callback_query(F.data == "send_receipt")
async def cb_send_receipt(call: CallbackQuery, state: FSMContext):
    await state.set_state(BotStates.waiting_receipt)
    await call.message.answer(
        "📸 Отправьте <b>скриншот (фото) чека</b> об оплате ответным сообщением:",
        parse_mode="HTML"
    )
    await call.answer()


@router.message(BotStates.waiting_receipt, F.photo)
async def process_receipt_photo(message: Message, state: FSMContext):
    user_id = message.from_user.id
    uname = f"@{message.from_user.username}" if message.from_user.username else f"ID:{user_id}"
    photo_id = message.photo[-1].file_id

    admin_verify_kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Подтвердить оплату", callback_data=f"pay_ok_{user_id}", style="success"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"pay_no_{user_id}", style="danger")
        ]
    ])

    await bot.send_photo(
        chat_id=ADMIN_ID,
        photo=photo_id,
        caption=f"💰 <b>Новый чек на проверку!</b>\nОт: {uname} (<code>{user_id}</code>)\nСумма: <b>{PRICE_RUB} ₽</b>",
        reply_markup=admin_verify_kb,
        parse_mode="HTML"
    )

    await state.clear()
    await message.answer(
        "✅ <b>Чек отправлен администратору на проверку!</b>\n"
        "Как только оплата подтвердится, доступ к новым прогнозам откроется автоматически.",
        reply_markup=support_kb(),
        parse_mode="HTML"
    )


@router.message(BotStates.waiting_receipt)
async def process_receipt_invalid(message: Message):
    await message.answer(
        "❗️ Пожалуйста, отправьте именно <b>скриншот (фотографию)</b> чека об оплате, или нажмите кнопку ниже, чтобы вернуться:",
        reply_markup=debt_pay_kb(),
        parse_mode="HTML"
    )


@router.callback_query(F.data.startswith("pay_ok_"))
async def cb_pay_ok(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return
    target_id = int(call.data.split("_")[2])
    cursor.execute("UPDATE users SET has_debt = 0 WHERE user_id = ?", (target_id,))
    conn.commit()

    await call.message.edit_caption(
        caption=(call.message.caption or "") + "\n\n✅ <b>ОПЛАТА ПОДТВЕРЖДЕНА (Долг снят)</b>",
        parse_mode="HTML"
    )
    try:
        await bot.send_message(
            chat_id=target_id,
            text="✅ <b>Ваша оплата подтверждена!</b>\nДоступ к новым прогнозам на послеоплату снова открыт.",
            reply_markup=main_client_kb(),
            parse_mode="HTML"
        )
    except Exception:
        pass
    await call.answer("Долг снят!")


@router.callback_query(F.data.startswith("pay_no_"))
async def cb_pay_no(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return
    target_id = int(call.data.split("_")[2])

    await call.message.edit_caption(
        caption=(call.message.caption or "") + "\n\n❌ <b>ЧЕК ОТКЛОНЁН (Долг остался)</b>",
        parse_mode="HTML"
    )
    try:
        await send_payment_details(
            chat_id=target_id,
            header="❌ Администратор отклонил отправленный чек. Проверьте перевод и отправьте корректный скриншот оплаты:"
        )
    except Exception:
        pass
    await call.answer("Чек отклонён")


# --- Админ-панель ---
@router.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await state.clear()
    text, kb = build_admin_panel()
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@router.callback_query(F.data == "admin_refresh")
async def cb_admin_refresh(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return
    text, kb = build_admin_panel()
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass
    await call.answer("Данные обновлены!")


@router.callback_query(F.data == "admin_toggle_close")
async def cb_admin_toggle_close(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return
    if not get_setting("current_pick"):
        await call.answer("Сейчас нет активного прогноза!", show_alert=True)
        return

    is_currently_closed = is_pick_closed_now()
    if is_currently_closed:
        set_setting("pick_closed", "0")
        set_setting("close_ts", "0")
        msg = "🟢 Выдача прогноза открыта вручную!"
    else:
        set_setting("pick_closed", "1")
        msg = "🔒 Выдача прогноза закрыта (стоп-тайм)!"

    text, kb = build_admin_panel()
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass
    await call.answer(msg, show_alert=True)


@router.callback_query(F.data == "admin_broadcast")
async def cb_admin_broadcast(call: CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        return
    await state.set_state(BotStates.waiting_broadcast)
    await call.message.answer(
        "📢 <b>Массовая рассылка по базе бота</b>\n\n"
        "Отправьте сообщение (текст, картинку с подписью или кружок/видео), которое нужно разослать всем пользователям.\n"
        "<i>Для отмены нажмите /admin</i>",
        parse_mode="HTML"
    )
    await call.answer()


@router.message(BotStates.waiting_broadcast)
async def process_broadcast(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await state.clear()

    cursor.execute("SELECT user_id FROM users WHERE user_id != ?", (ADMIN_ID,))
    users_list = [r[0] for r in cursor.fetchall()]

    sent_ok = 0
    for uid in users_list:
        try:
            await message.copy_to(chat_id=uid, reply_markup=main_client_kb())
            sent_ok += 1
            await asyncio.sleep(0.05)
        except Exception:
            pass

    panel_text, panel_kb = build_admin_panel()
    await message.answer(
        f"✅ <b>Рассылка завершена!</b> Доставлено: <b>{sent_ok}</b> из {len(users_list)} чел.\n\n" + panel_text,
        reply_markup=panel_kb,
        parse_mode="HTML"
    )


@router.callback_query(F.data == "admin_welcome_photo")
async def cb_admin_welcome_photo(call: CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        return
    await state.set_state(BotStates.waiting_welcome_photo)
    await call.message.answer(
        "🖼 Отправьте <b>картинку-баннер</b> для главного меню (приветствия при /start).\n"
        "<i>Рекомендуемый размер: 1280×720 px.</i>",
        parse_mode="HTML"
    )
    await call.answer()


@router.message(BotStates.waiting_welcome_photo)
async def process_welcome_photo(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    if not message.photo:
        await message.answer("❗️ Пожалуйста, отправьте именно картинку (как фото).")
        return
    set_setting("welcome_photo", message.photo[-1].file_id)
    await state.clear()
    text, kb = build_admin_panel()
    await message.answer(
        "✅ <b>Баннер приветствия сохранён!</b>\n\n" + text,
        reply_markup=kb,
        parse_mode="HTML"
    )


@router.callback_query(F.data == "admin_new_pick")
async def cb_admin_new_pick(call: CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        return
    await state.set_state(BotStates.waiting_pick_odds)
    await call.message.answer(
        "📊 <b>Шаг 1 из 3.</b> Введите общий коэффициент прогноза (например: <code>2.15</code> или <code>3.40</code>):",
        parse_mode="HTML"
    )
    await call.answer()


@router.message(BotStates.waiting_pick_odds)
async def process_pick_odds(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    if not message.text:
        await message.answer("❗️ Введите коэффициент текстом (например, 2.15):")
        return
    await state.update_data(odds=message.text.strip())
    await state.set_state(BotStates.waiting_pick_time)
    await message.answer(
        f"⏰ <b>Шаг 2 из 3.</b> Введите время начала матча.\n"
        f"• По умолчанию берётся <b>ваше местное время (UTC+{LOCAL_TZ_OFFSET})</b> — например: <code>23:30</code>\n"
        f"• Если хотите указать по Москве — добавьте слово МСК: <code>21:30 МСК</code>\n\n"
        f"<i>Бот сам закроет приём заявок за {CLOSE_BEFORE_MINUTES} минут до начала!</i>",
        parse_mode="HTML"
    )


@router.message(BotStates.waiting_pick_time)
async def process_pick_time(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    if not message.text:
        await message.answer("❗️ Введите время начала текстом (например, 23:30 или 21:30 МСК):")
        return
    raw_time = message.text.strip()
    close_ts, display_time = parse_start_timestamp(raw_time)

    await state.update_data(start_time=display_time, close_ts=close_ts)
    await state.set_state(BotStates.waiting_new_pick)

    if close_ts > 0:
        dt_local = datetime.fromtimestamp(close_ts, LOCAL_TZ).strftime("%d.%m в %H:%M местн.")
        dt_msk = datetime.fromtimestamp(close_ts, MSK_TZ).strftime("%H:%M МСК")
        auto_note = (
            f"✅ Таймер стоп-тайма установлен (за {CLOSE_BEFORE_MINUTES} мин. до старта):\n"
            f"🔒 Выдача закроется <b>{dt_local} ({dt_msk})</b>."
        )
    else:
        auto_note = "⚠️ Не удалось автоматически распознать точный час — приём можно будет закрыть вручную кнопкой в /admin."

    await message.answer(
        f"{auto_note}\n\n"
        "✍️ <b>Шаг 3 из 3.</b> Теперь отправьте <b>сам прогноз</b> (текст матча/исхода или <b>фото купона с подписью</b>).\n"
        "<i>Сразу после этого бот разошлёт клиентам красивый анонс.</i>",
        parse_mode="HTML"
    )


@router.message(BotStates.waiting_new_pick)
async def process_new_pick(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return

    data = await state.get_data()
    odds = data.get("odds", "")
    start_time = data.get("start_time", "")
    close_ts = data.get("close_ts", 0)

    if message.photo:
        photo_id = message.photo[-1].file_id
        text = message.html_text or "Прогноз на скриншоте"
        set_setting("current_pick", text)
        set_setting("current_photo", photo_id)
    elif message.text:
        set_setting("current_pick", message.html_text)
        set_setting("current_photo", "")
    else:
        await message.answer("❗️ Отправьте текст или фотографию (картинку) с прогнозом.")
        return

    set_setting("current_odds", odds)
    set_setting("current_time", start_time)
    set_setting("close_ts", str(close_ts))
    set_setting("pick_closed", "0")

    cursor.execute("UPDATE users SET took_current = 0")
    conn.commit()
    await state.clear()

    announce_text = build_announce_text()

    cursor.execute("SELECT user_id, has_debt FROM users WHERE user_id != ?", (ADMIN_ID,))
    all_users = cursor.fetchall()

    notified_clean = 0
    notified_debt = 0

    for uid, has_debt in all_users:
        try:
            if has_debt == 0:
                await bot.send_message(
                    chat_id=uid,
                    text=announce_text,
                    reply_markup=main_client_kb(),
                    parse_mode="HTML"
                )
                notified_clean += 1
            else:
                await bot.send_message(
                    chat_id=uid,
                    text=(
                        "🔥 <b>ВЫШЁЛ НОВЫЙ ПРОГНОЗ НА ПОСЛЕОПЛАТУ!</b>\n\n"
                        f"📊 <b>Коэффициент:</b> <code>{odds}</code>\n"
                        f"⏰ <b>Начало матча:</b> <code>{start_time}</code>\n\n"
                        f"⛔️ Получение заблокировано: за вами числится неоплаченный прошлый прогноз (<b>{PRICE_RUB} ₽</b>).\n"
                        f"Переведите <b>{PRICE_RUB} ₽</b> на карту {BANK_NAME} <code>{CARD_NUMBER}</code> и отправьте чек по кнопке ниже:"
                    ),
                    reply_markup=debt_pay_kb(),
                    parse_mode="HTML"
                )
                notified_debt += 1
            await asyncio.sleep(0.05)
        except Exception:
            pass

    panel_text, panel_kb = build_admin_panel()
    await message.answer(
        f"✅ <b>Новый прогноз сохранён и опубликован!</b>\n"
        f"📨 Уведомлено активных: <b>{notified_clean}</b> | должников: <b>{notified_debt}</b>\n\n" + panel_text,
        reply_markup=panel_kb,
        parse_mode="HTML"
    )


@router.callback_query(F.data == "admin_win")
async def cb_admin_win(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return

    cursor.execute("SELECT user_id FROM users WHERE took_current = 1")
    participants = cursor.fetchall()

    if not participants:
        await call.answer("Никто не брал текущий прогноз!", show_alert=True)
        return

    cursor.execute("UPDATE users SET has_debt = 1, took_current = 0 WHERE took_current = 1")
    conn.commit()
    for k in ("current_pick", "current_photo", "current_odds", "current_time"):
        set_setting(k, "")
    set_setting("close_ts", "0")
    set_setting("pick_closed", "0")

    sent_count = 0
    for (uid,) in participants:
        try:
            await send_payment_details(
                chat_id=uid,
                header="🔥 ПОЗДРАВЛЯЕМ! Прогноз ЗАШЁЛ ✅ Новые прогнозы заблокированы до оплаты."
            )
            sent_count += 1
            await asyncio.sleep(0.05)
        except Exception:
            pass

    await call.message.answer(
        f"✅ Готово! Реквизиты Сбербанка отправлены <b>{sent_count}</b> клиентам.\n"
        f"Всем им заблокирован доступ до подтверждения оплаты.",
        parse_mode="HTML"
    )
    await call.answer()


@router.callback_query(F.data == "admin_lose")
async def cb_admin_lose(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return

    cursor.execute("SELECT user_id FROM users WHERE took_current = 1")
    participants = cursor.fetchall()

    cursor.execute("UPDATE users SET took_current = 0 WHERE took_current = 1")
    conn.commit()
    for k in ("current_pick", "current_photo", "current_odds", "current_time"):
        set_setting(k, "")
    set_setting("close_ts", "0")
    set_setting("pick_closed", "0")

    sent_count = 0
    for (uid,) in participants:
        try:
            await bot.send_message(
                chat_id=uid,
                text=(
                    "❌ <b>К сожалению, прогноз не зашёл.</b>\n\n"
                    "По правилам послеоплаты вы ничего не должны (<b>0 ₽</b>). "
                    "Ждите следующий матч в канале!"
                ),
                reply_markup=main_client_kb(),
                parse_mode="HTML"
            )
            sent_count += 1
            await asyncio.sleep(0.05)
        except Exception:
            pass

    await call.message.answer(
        f"📉 Прогноз закрыт как незашедший. Уведомлено <b>{sent_count}</b> участников.",
        parse_mode="HTML"
    )
    await call.answer()


@router.callback_query(F.data == "admin_stats")
async def cb_admin_stats(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return

    cursor.execute("SELECT username FROM users WHERE took_current = 1")
    current_users = [r[0] for r in cursor.fetchall()]

    cursor.execute("SELECT username FROM users WHERE has_debt = 1")
    debtors = [r[0] for r in cursor.fetchall()]

    cur_text = "\n".join([f"{i+1}. {u}" for i, u in enumerate(current_users)]) if current_users else "пока никого"
    debt_text = "\n".join([f"{i+1}. {u}" for i, u in enumerate(debtors)]) if debtors else "должников нет"

    await call.message.answer(
        f"📊 <b>Подробная статистика:</b>\n\n"
        f"🟢 <b>Взяли текущий прогноз — {len(current_users)} чел.:</b>\n{cur_text}\n\n"
        f"🔴 <b>Заблокированные должники — {len(debtors)} чел.:</b>\n{debt_text}",
        parse_mode="HTML"
    )
    await call.answer()


@router.callback_query(F.data == "admin_all_users")
async def cb_admin_all_users(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return

    cursor.execute("SELECT user_id, username, has_debt, took_current FROM users")
    rows = cursor.fetchall()

    if not rows:
        await call.answer("База пуста", show_alert=True)
        return

    lines = []
    for i, (uid, uname, debt, took) in enumerate(rows, 1):
        tags = []
        if uid == ADMIN_ID:
            tags.append("👑 Админ")
        if took == 1:
            tags.append("🟢 Взял матч")
        if debt == 1:
            tags.append("🔴 Долг")
        tag_str = f" ({', '.join(tags)})" if tags else ""
        lines.append(f"{i}. {uname} [<code>{uid}</code>]{tag_str}")

    await call.message.answer(
        f"👥 <b>Все пользователи в базе бота ({len(rows)} чел.):</b>\n\n" + "\n".join(lines),
        parse_mode="HTML"
    )
    await call.answer()


@router.callback_query(F.data == "admin_unblock_menu")
async def cb_admin_unblock_menu(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return

    cursor.execute("SELECT user_id, username FROM users WHERE has_debt = 1")
    debtors = cursor.fetchall()

    if not debtors:
        await call.answer("Список должников пуст!", show_alert=True)
        return

    buttons = [
        [InlineKeyboardButton(text=f"🔓 Разблокировать {uname}", callback_data=f"unblock_{uid}")]
        for uid, uname in debtors
    ]
    buttons.append([InlineKeyboardButton(text="🧹 Разблокировать ВСЕХ", callback_data="unblock_all")])

    await call.message.answer(
        "Выберите пользователя, с которого нужно снять долг и открыть доступ:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
    )
    await call.answer()


@router.callback_query(F.data == "unblock_all")
async def cb_unblock_all(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return
    cursor.execute("UPDATE users SET has_debt = 0")
    conn.commit()
    await call.message.edit_text("✅ Все пользователи разблокированы, долги обнулены!")
    await call.answer()


@router.callback_query(F.data.startswith("unblock_"))
async def cb_unblock_one(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        return
    target_id = int(call.data.split("_")[1])
    cursor.execute("UPDATE users SET has_debt = 0 WHERE user_id = ?", (target_id,))
    conn.commit()
    await call.message.edit_text(f"✅ Долг снят с пользователя <code>{target_id}</code>, доступ снова открыт!", parse_mode="HTML")
    try:
        await bot.send_message(
            chat_id=target_id,
            text="✅ <b>Доступ к прогнозам на послеоплату снова открыт!</b>",
            reply_markup=main_client_kb(),
            parse_mode="HTML"
        )
    except Exception:
        pass
    await call.answer("Разблокирован!")


# Универсальный перехватчик любых сообщений от клиентов
@router.message()
async def handle_any_message(message: Message):
    register_user(message.from_user.id, message.from_user.username)
    user = get_user(message.from_user.id)

    if user and user[2] == 1:
        await send_payment_details(
            chat_id=message.from_user.id,
            header="Напоминаем: доступ к новым прогнозам закрыт до оплаты предыдущего матча."
        )
        return

    await message.answer(
        "💬 По любым вопросам обратитесь к нашему менеджеру или откройте раздел частых вопросов ниже:",
        reply_markup=support_kb()
    )


async def auto_close_watcher():
    while True:
        try:
            if get_setting("current_pick") and get_setting("pick_closed") != "1":
                close_ts_str = get_setting("close_ts")
                if close_ts_str and close_ts_str.isdigit():
                    close_ts = int(close_ts_str)
                    if close_ts > 0 and datetime.now(timezone.utc).timestamp() >= close_ts:
                        set_setting("pick_closed", "1")
                        cursor.execute("SELECT COUNT(*) FROM users WHERE took_current = 1")
                        took_cnt = cursor.fetchone()[0]
                        try:
                            await bot.send_message(
                                chat_id=ADMIN_ID,
                                text=(
                                    f"🔒 <b>Стоп-тайм (за {CLOSE_BEFORE_MINUTES} мин. до матча)!</b>\n"
                                    f"Приём заявок закрыт автоматически. Итого участников: <b>{took_cnt} чел.</b>"
                                ),
                                parse_mode="HTML"
                            )
                        except Exception:
                            pass
        except Exception:
            pass
        await asyncio.sleep(15)


async def setup_bot_commands():
    await bot.set_my_commands([
        BotCommand(command="start", description="🏠 Главное меню"),
        BotCommand(command="faq", description="❓ Частые вопросы")
    ])


async def main():
    await setup_bot_commands()
    await bot.delete_webhook(drop_pending_updates=True)
    asyncio.create_task(auto_close_watcher())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
