import asyncio
import logging
import os
import re
import threading

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from dotenv import load_dotenv
from FunPayAPI import Account
from FunPayAPI.updater.events import NewMessageEvent
from FunPayAPI.updater.runner import Runner

load_dotenv()
# DEBUG-логирование покажет точную причину ошибок от FunPay (403, 429 и т.д.)
logging.basicConfig(level=logging.DEBUG)

TG_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID"))
GOLDEN_KEY = os.getenv("GOLDEN_KEY")

bot = Bot(token=TG_TOKEN)
dp = Dispatcher()

# Подключаемся к FunPay (если вдруг отвалится на старте, бот не упадёт)
acc = None
runner = None
try:
    acc = Account(GOLDEN_KEY).get()
    runner = Runner(acc)
    logging.info(f"Подключен к FunPay как: {acc.username} (Баланс: {acc.balance} {acc.currency})")
except Exception as e:
    logging.error(f"Ошибка при авторизации в FunPay: {e}")


def get_main_keyboard() -> InlineKeyboardMarkup:
    """Создаёт главное меню с инлайн-кнопками."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💰 Проверить баланс", callback_data="check_balance")],
            [InlineKeyboardButton(text="📡 Статус FunPay", callback_data="check_status")],
        ]
    )


def funpay_listener(loop: asyncio.AbstractEventLoop):
    """Слушает новые сообщения на FunPay в отдельном потоке."""
    if not runner or not acc:
        logging.error("Слушатель FunPay не запущен: нет подключения к аккаунту.")
        return

    logging.info("Слушатель событий FunPay запущен (requests_delay=8.0)...")
    for event in runner.listen(requests_delay=8.0):
        if isinstance(event, NewMessageEvent):
            msg = event.message
            # Игнорируем свои же сообщения
            if msg.author_id == acc.id:
                continue

            text_to_tg = (
                f"📩 <b>Новое сообщение на FunPay</b>\n"
                f"👤 От: <b>{msg.author}</b>\n"
                f"🆔 ChatID: <code>{msg.chat_id}</code>\n\n"
                f"{msg.text}"
            )
            asyncio.run_coroutine_threadsafe(
                bot.send_message(ADMIN_ID, text_to_tg, parse_mode="HTML"),
                loop,
            )


@dp.message(F.from_user.id == ADMIN_ID, Command("start", "menu"))
async def cmd_start(message: Message):
    await message.answer(
        "🤖 <b>Помощник FunPay готов к работе!</b>\nВыбери действие:",
        reply_markup=get_main_keyboard(),
        parse_mode="HTML",
    )


@dp.callback_query(F.from_user.id == ADMIN_ID, F.data == "check_balance")
async def cb_balance(callback: CallbackQuery):
    await callback.answer("Обновляю баланс...")
    if not acc:
        await callback.message.answer("❌ Аккаунт FunPay не подключён. Проверь GOLDEN_KEY и логи Railway.")
        return

    try:
        # Обновляем данные в отдельном потоке, чтобы не тормозить бота
        await asyncio.to_thread(acc.get)
        await callback.message.answer(
            f"💰 <b>Баланс FunPay:</b> {acc.balance} {acc.currency}\n"
            f"👤 Аккаунт: <b>{acc.username}</b>",
            reply_markup=get_main_keyboard(),
            parse_mode="HTML",
        )
    except Exception as e:
        await callback.message.answer(f"❌ Не удалось получить баланс: <code>{e}</code>", parse_mode="HTML")


@dp.callback_query(F.from_user.id == ADMIN_ID, F.data == "check_status")
async def cb_status(callback: CallbackQuery):
    await callback.answer()
    if acc and runner:
        text = (
            f"✅ <b>Статус:</b> Подключён\n"
            f"👤 Ник: <b>{acc.username}</b>\n"
            f"🆔 ID: <code>{acc.id}</code>\n"
            f"⏱ Задержка опроса: 8.0 сек"
        )
    else:
        text = "❌ <b>Статус:</b> Не подключён (смотри логи в Railway)"
    await callback.message.answer(text, reply_markup=get_main_keyboard(), parse_mode="HTML")


@dp.message(F.from_user.id == ADMIN_ID, F.text == "/balance")
async def cmd_balance(message: Message):
    if not acc:
        await message.answer("❌ Аккаунт FunPay не подключён.")
        return
    try:
        await asyncio.to_thread(acc.get)
        await message.answer(
            f"💰 <b>Баланс FunPay:</b> {acc.balance} {acc.currency}",
            reply_markup=get_main_keyboard(),
            parse_mode="HTML",
        )
    except Exception as e:
        await message.answer(f"❌ Ошибка: <code>{e}</code>", parse_mode="HTML")


@dp.message(F.from_user.id == ADMIN_ID, F.reply_to_message)
async def reply_to_funpay(message: Message):
    """Отвечает на FunPay, если ты сделал Reply на пересланное сообщение."""
    if not acc:
        await message.reply("❌ Аккаунт FunPay не подключён.")
        return

    reply_text = message.reply_to_message.text or ""
    match = re.search(r"ChatID:\s*(\d+)", reply_text)
    if not match:
        return

    chat_id = int(match.group(1))
    try:
        await asyncio.to_thread(acc.send_message, chat_id, message.text)
        await message.reply("✅ Отправлено на FunPay!")
    except Exception as e:
        await message.reply(f"❌ Ошибка отправки: {e}")


async def main():
    loop = asyncio.get_running_loop()
    thread = threading.Thread(target=funpay_listener, args=(loop,), daemon=True)
    thread.start()

    logging.info("Telegram-бот запущен!")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
