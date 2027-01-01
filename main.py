import asyncio
import logging
import os
import re
import threading

from aiogram import Bot, Dispatcher, F
from aiogram.types import Message
from dotenv import load_dotenv
from FunPayAPI import Account
from FunPayAPI.updater.events import NewMessageEvent
from FunPayAPI.updater.runner import Runner

load_dotenv()
logging.basicConfig(level=logging.INFO)

TG_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID"))  # Твой Telegram ID (цифрами)
GOLDEN_KEY = os.getenv("GOLDEN_KEY")

bot = Bot(token=TG_TOKEN)
dp = Dispatcher()

# Авторизация в FunPay
acc = Account(GOLDEN_KEY).get()
runner = Runner(acc)


def funpay_listener(loop: asyncio.AbstractEventLoop):
    """Слушает новые сообщения на FunPay в отдельном потоке."""
    logging.info(f"Подключен к FunPay как: {acc.username} (Баланс: {acc.balance} {acc.currency})")
    for event in runner.listen(requests_delay=4.0):
        if isinstance(event, NewMessageEvent):
            msg = event.message
            # Игнорируем свои же сообщения и системные уведомления, если нужно
            if msg.author_id == acc.id:
                continue

            text_to_tg = (
                f"📩 <b>Новое сообщение на FunPay</b>\n"
                f"👤 От: <b>{msg.author}</b>\n"
                f"🆔 ChatID: <code>{msg.chat_id}</code>\n\n"
                f"{msg.text}"
            )
            # Отправляем уведомление в Telegram из потока
            asyncio.run_coroutine_threadsafe(
                bot.send_message(ADMIN_ID, text_to_tg, parse_mode="HTML"),
                loop,
            )


@dp.message(F.from_user.id == ADMIN_ID, F.text == "/balance")
async def cmd_balance(message: Message):
    acc.get()  # Обновляем данные
    await message.answer(f"💰 Баланс FunPay: <b>{acc.balance} {acc.currency}</b>", parse_mode="HTML")


@dp.message(F.from_user.id == ADMIN_ID, F.reply_to_message)
async def reply_to_funpay(message: Message):
    """Отвечает на FunPay, если ты сделал Reply на пересланное сообщение."""
    reply_text = message.reply_to_message.text or ""
    match = re.search(r"ChatID:\s*(\d+)", reply_text)
    if not match:
        return

    chat_id = int(match.group(1))
    try:
        # Отправляем сообщение в отдельном потоке, чтобы не тормозить aiogram
        await asyncio.to_thread(acc.send_message, chat_id, message.text)
        await message.reply("✅ Отправлено на FunPay!")
    except Exception as e:
        await message.reply(f"❌ Ошибка отправки: {e}")


async def main():
    loop = asyncio.get_running_loop()
    # Запускаем слушатель FunPay в фоновом потоке
    thread = threading.Thread(target=funpay_listener, args=(loop,), daemon=True)
    thread.start()

    logging.info("Telegram-бот запущен!")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
