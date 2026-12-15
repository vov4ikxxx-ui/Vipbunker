import asyncio
import logging
import os
import sqlite3
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    LabeledPrice, PreCheckoutQuery
)

# ================= НАСТРОЙКИ =================
BOT_TOKEN = "9035941301:AAEZZV3e9-YQF7DM5qsCfavXT02zkzHQytk"
PAY_TOKEN = "TEST"
ADMIN_ID = 729503232
CHANNEL_ID = -1003940048482
CHANNEL_URL = "https://t.me/vip_bunker"

PRICE_RUB = 1000
# =============================================

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
router = Router()
dp.include_router(router)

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
cursor.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('current_pick', '')")
conn.commit()


def get_current_pick() -> str:
    cursor.execute("SELECT value FROM settings WHERE key = 'current_pick'")
    row = cursor.fetchone()
    return row[0] if row else ""


def set_current_pick(text: str):
    cursor.execute("UPDATE settings SET value = ? WHERE key = 'current_pick'", (text,))
    conn.commit()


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
    waiting_new_pick = State()


async def is_subscribed(user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id=CHANNEL_ID, user_id=user_id)
        return member.status in ("member", "administrator", "creator")
    except Exception:
        return False


def sub_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 Подписаться на канал", url=CHANNEL_URL)],
        [InlineKeyboardButton(text="✅ Я подписался", callback_data="check_sub")]
    ])


def main_client_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔥 Забрать прогноз (Послеоплата)", callback_data="get_pick")]
    ])


def agree_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"🤝 Согласен ({PRICE_RUB} ₽ при заходе)", callback_data="confirm_take")]
    ])


def pay_invoice_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"💳 Оплатить {PRICE_RUB} ₽", pay=True)]
    ])


def admin_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Выложить новый прогноз", callback_data="admin_new_pick")],
        [InlineKeyboardButton(text="✅ Прогноз ЗАШЁЛ (выставить счёт)", callback_data="admin_win")],
        [InlineKeyboardButton(text="❌ Прогноз НЕ ЗАШЁЛ (обнулить)", callback_data="admin_lose")],
        [InlineKeyboardButton(text="📊 Список должников и участников", callback_data="admin_stats")]
    ])


async def send_payment_invoice(chat_id: int, text_prefix: str):
    await bot.send_invoice(
        chat_id=chat_id,
        title="Оплата зашедшего прогноза",
        description=f"{text_prefix}\nПосле оплаты доступ к новым прогнозам откроется автоматически.",
        payload=f"debt_pay_{chat_id}",
        provider_token=PAY_TOKEN,
        currency="RUB",
        prices=[LabeledPrice(label="Информационно-аналитическая услуга", amount=PRICE_RUB * 100)],
        reply_markup=pay_invoice_kb()
    )


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    register_user(message.from_user.id, message.from_user.username)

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
        await send_payment_invoice(
            chat_id=message.from_user.id,
            text_prefix="⛔️ Доступ закрыт: за вами числится неоплаченный прошлый прогноз."
        )
        return

    await message.answer(
        "👋 Добро пожаловать в бот <b>VIP BUNKER | Послеоплата</b>!\n\n"
        f"Условия простые: прогноз зашёл — оплачиваете <b>{PRICE_RUB} ₽</b>, не зашёл — <b>0 ₽</b>.\n"
        "Нажмите кнопку ниже, чтобы получить актуальный матч:",
        reply_markup=main_client_kb(),
        parse_mode="HTML"
    )


@router.callback_query(F.data == "check_sub")
async def cb_check_sub(call: CallbackQuery):
    if await is_subscribed(call.from_user.id):
        await call.message.edit_text(
            "✅ Подписка подтверждена! Теперь вы можете забрать прогноз:",
            reply_markup=main_client_kb()
        )
    else:
        await call.answer("❌ Вы ещё не подписались на канал!", show_alert=True)


@router.callback_query(F.data == "get_pick")
async def cb_get_pick(call: CallbackQuery):
    user_id = call.from_user.id
    register_user(user_id, call.from_user.username)

    if not await is_subscribed(user_id):
        await call.message.edit_text("❗️ Сначала подпишитесь на канал:", reply_markup=sub_kb())
        return

    user = get_user(user_id)
    if user[2] == 1:
        await call.message.delete()
        await send_payment_invoice(
            chat_id=user_id,
            text_prefix="⛔️ Выдача заблокирована! Оплатите предыдущий выигрышный прогноз."
        )
        return

    pick = get_current_pick()
    if not pick:
        await call.answer("⏳ Сейчас нет активного прогноза. Ожидайте анонс в канале!", show_alert=True)
        return

    if user[3] == 1:
        await call.message.edit_text(
            f"📌 <b>Ваш активный прогноз на послеоплату:</b>\n\n{pick}",
            parse_mode="HTML"
        )
        return

    await call.message.edit_text(
        f"⚠️ <b>Подтвердите участие в послеоплате:</b>\n\n"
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
        return

    pick = get_current_pick()
    if not pick:
        await call.answer("Прогноз уже закрыт или удалён.", show_alert=True)
        return

    cursor.execute("UPDATE users SET took_current = 1 WHERE user_id = ?", (user_id,))
    conn.commit()

    await call.message.edit_text(
        f"✅ <b>Заявка принята! Ваш прогноз:</b>\n\n{pick}\n\n"
        f"🍀 Ждём захода! После матча бот пришлёт уведомление.",
        parse_mode="HTML"
    )


@router.pre_checkout_query()
async def process_pre_checkout(pre_checkout_query: PreCheckoutQuery):
    await bot.answer_pre_checkout_query(pre_checkout_query.id, ok=True)


@router.message(F.successful_payment)
async def process_successful_payment(message: Message):
    user_id = message.from_user.id
    uname = f"@{message.from_user.username}" if message.from_user.username else f"ID:{user_id}"
    total_amount = message.successful_payment.total_amount // 100

    cursor.execute("UPDATE users SET has_debt = 0 WHERE user_id = ?", (user_id,))
    conn.commit()

    await message.answer(
        f"✅ <b>Оплата {total_amount} ₽ успешно прошла!</b>\n\n"
        f"Доступ к новым прогнозам на послеоплату снова открыт.",
        reply_markup=main_client_kb(),
        parse_mode="HTML"
    )

    try:
        await bot.send_message(
            chat_id=ADMIN_ID,
            text=f"💰 <b>Поступила автооплата!</b>\nКлиент: {uname} (<code>{user_id}</code>)\nСумма: <b>{total_amount} ₽</b>\nСтатус долга снят автоматически.",
            parse_mode="HTML"
        )
    except Exception:
        pass


@router.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await state.clear()
    pick = get_current_pick() or "<i>Нет активного прогноза</i>"
    await message.answer(
        f"⚙️ <b>Панель администратора VIP BUNKER</b>\n\n"
        f"<b>Текущий прогноз:</b>\n{pick}",
        reply_markup=admin_kb(),
        parse_mode="HTML"
    )


@router.callback_query(F.data == "admin_new_pick")
async def cb_admin_new_pick(call: CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        return
    await state.set_state(BotStates.waiting_new_pick)
    await call.message.answer(
        "✍️ Отправьте текст нового прогноза (матч, исход, коэффициент).\n"
        "<i>Должники по прошлым матчам останутся заблокированными до оплаты.</i>",
        parse_mode="HTML"
    )
    await call.answer()


@router.message(BotStates.waiting_new_pick)
async def process_new_pick(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    set_current_pick(message.html_text)
    cursor.execute("UPDATE users SET took_current = 0")
    conn.commit()
    await state.clear()
    await message.answer(
        "✅ <b>Новый прогноз сохранён и готов к выдаче!</b>",
        reply_markup=admin_kb(),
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
    set_current_pick("")

    sent_count = 0
    for (uid,) in participants:
        try:
            await send_payment_invoice(
                chat_id=uid,
                text_prefix="🔥 ПОЗДРАВЛЯЕМ! Прогноз ЗАШЁЛ ✅ Новые прогнозы заблокированы до оплаты."
            )
            sent_count += 1
            await asyncio.sleep(0.05)
        except Exception:
            pass

    await call.message.answer(
        f"✅ Готово! Счёт на оплату через ЮKassa выставлен <b>{sent_count}</b> клиентам.\n"
        f"Всем им заблокирован доступ до автоматического прохождения платежа.",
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
    set_current_pick("")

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

    cur_text = ", ".join(current_users) if current_users else "пока никого"
    debt_text = ", ".join(debtors) if debtors else "должников нет"

    await call.message.answer(
        f"📊 <b>Статистика бота:</b>\n\n"
        f"🟢 <b>Взяли текущий прогноз ({len(current_users)}):</b>\n{cur_text}\n\n"
        f"🔴 <b>Заблокированные должники ({len(debtors)}):</b>\n{debt_text}",
        parse_mode="HTML"
    )
    await call.answer()


async def main():
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
