import asyncio
import logging
import os
import re
import threading

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from FunPayAPI import Account
from FunPayAPI.updater.events import NewMessageEvent
from FunPayAPI.updater.runner import Runner

load_dotenv()
logging.basicConfig(level=logging.INFO)

TG_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID"))
GOLDEN_KEY = os.getenv("GOLDEN_KEY")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)

bot = Bot(token=TG_TOKEN)
dp = Dispatcher()

# Хранит ID открытого в данный момент чата FunPay
active_chat: dict[str, int | str | None] = {"chat_id": None, "name": None}

acc = None
runner = None
try:
    acc = Account(GOLDEN_KEY, user_agent=USER_AGENT).get()
    runner = Runner(acc)
    logging.info(f"Подключен к FunPay как: {acc.username} (Баланс: {acc.balance} {acc.currency})")
except Exception as e:
    logging.error(f"Ошибка при авторизации в FunPay: {e}")


def get_main_keyboard() -> InlineKeyboardMarkup:
    """Главное меню."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💬 Чаты с покупателями", callback_data="list_chats")],
            [InlineKeyboardButton(text="💰 Проверить баланс", callback_data="check_balance")],
            [InlineKeyboardButton(text="📡 Статус FunPay", callback_data="check_status")],
        ]
    )


def get_active_chat_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    """Кнопки внутри открытого чата."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Обновить переписку", callback_data=f"open_chat:{chat_id}")],
            [
                InlineKeyboardButton(text="◀️ К списку чатов", callback_data="list_chats"),
                InlineKeyboardButton(text="❌ Закрыть чат", callback_data="close_chat"),
            ],
        ]
    )


def get_chats_list() -> list[dict]:
    """Парсит список последних чатов напрямую со страницы https://funpay.com/chat/."""
    resp = acc.method("get", "chat/", {}, {}, raise_not_200=True)
    soup = BeautifulSoup(resp.text, "html.parser")

    chats = []
    for item in soup.select("a.contact-item")[:12]:
        data_id = item.get("data-id")
        if not data_id or not data_id.isdigit():
            continue

        name_el = item.select_one(".media-user-name")
        msg_el = item.select_one(".contact-item-message")

        chats.append({
            "id": int(data_id),
            "name": name_el.get_text(strip=True) if name_el else f"Chat {data_id}",
            "last_msg": msg_el.get_text(strip=True) if msg_el else "",
        })

    return chats


def format_chat_history(chat_id: int, limit: int = 8) -> tuple[str, str]:
    """Парсит последние сообщения напрямую со страницы чата https://funpay.com/chat/?node=ID."""
    resp = acc.method("get", f"chat/?node={chat_id}", {}, {}, raise_not_200=True)
    soup = BeautifulSoup(resp.text, "html.parser")

    header_name = soup.select_one(".chat-header .media-user-name")
    name = header_name.get_text(strip=True) if header_name else f"Chat {chat_id}"

    items = soup.select(".chat-msg-item")
    if not items:
        return name, "<i>История сообщений пуста.</i>"

    lines = []
    last_author = name
    for item in items[-limit:]:
        author_el = item.select_one(".media-user-name")
        if author_el:
            last_author = author_el.get_text(strip=True)

        text_el = item.select_one(".chat-msg-text")
        text = text_el.get_text("\n", strip=True) if text_el else "[изображение/файл]"

        is_me = (last_author == acc.username)
        prefix = "🟢" if is_me else "🔵"
        display_author = "Ты" if is_me else last_author
        lines.append(f"{prefix} <b>{display_author}:</b> {text}")

    return name, "\n".join(lines)


def funpay_listener(loop: asyncio.AbstractEventLoop):
    """Слушает новые сообщения на FunPay в отдельном потоке."""
    if not runner or not acc:
        logging.error("Слушатель FunPay не запущен: нет подключения к аккаунту.")
        return

    logging.info("Слушатель событий FunPay запущен (requests_delay=8.0)...")
    for event in runner.listen(requests_delay=8.0):
        if isinstance(event, NewMessageEvent):
            msg = event.message
            if msg.author_id == acc.id:
                continue

            if active_chat["chat_id"] == msg.chat_id:
                text_to_tg = f"🔵 <b>{msg.author}:</b> {msg.text}"
                kb = get_active_chat_keyboard(msg.chat_id)
            else:
                text_to_tg = (
                    f"📩 <b>Новое сообщение на FunPay</b>\n"
                    f"👤 От: <b>{msg.author}</b>\n"
                    f"🆔 ChatID: <code>{msg.chat_id}</code>\n\n"
                    f"{msg.text}"
                )
                kb = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text="💬 Открыть этот чат", callback_data=f"open_chat:{msg.chat_id}")]
                    ]
                )

            asyncio.run_coroutine_threadsafe(
                bot.send_message(ADMIN_ID, text_to_tg, reply_markup=kb, parse_mode="HTML"),
                loop,
            )


@dp.message(F.from_user.id == ADMIN_ID, Command("start", "menu"))
async def cmd_start(message: Message):
    active_chat["chat_id"] = None
    active_chat["name"] = None
    await message.answer(
        "🤖 <b>Помощник FunPay готов к работе!</b>\nВыбери действие:",
        reply_markup=get_main_keyboard(),
        parse_mode="HTML",
    )


@dp.callback_query(F.from_user.id == ADMIN_ID, F.data == "list_chats")
async def cb_list_chats(callback: CallbackQuery):
    await callback.answer("Загружаю чаты...")
    active_chat["chat_id"] = None
    active_chat["name"] = None

    if not acc:
        await callback.message.answer("❌ Аккаунт FunPay не подключён.")
        return

    try:
        chats = await asyncio.to_thread(get_chats_list)
        if not chats:
            await callback.message.answer("Чатов не найдено.", reply_markup=get_main_keyboard())
            return

        buttons = []
        for chat in chats:
            name = chat["name"]
            last_msg = chat["last_msg"]
            short_msg = (last_msg[:20] + "...") if len(last_msg) > 20 else last_msg
            label = f"👤 {name}" + (f" — {short_msg}" if short_msg else "")
            buttons.append([InlineKeyboardButton(text=label, callback_data=f"open_chat:{chat['id']}")])

        buttons.append([InlineKeyboardButton(text="🔄 Обновить список", callback_data="list_chats")])
        buttons.append([InlineKeyboardButton(text="🏠 Главное меню", callback_data="back_menu")])

        await callback.message.answer(
            "💬 <b>Последние чаты на FunPay:</b>\nНажми на нужный, чтобы открыть переписку и писать прямо сюда.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
            parse_mode="HTML",
        )
    except Exception as e:
        await callback.message.answer(f"❌ Ошибка загрузки чатов: <code>{e}</code>", parse_mode="HTML")


@dp.callback_query(F.from_user.id == ADMIN_ID, F.data.startswith("open_chat:"))
async def cb_open_chat(callback: CallbackQuery):
    chat_id = int(callback.data.split(":")[1])
    await callback.answer("Открываю чат...")

    if not acc:
        await callback.message.answer("❌ Аккаунт FunPay не подключён.")
        return

    try:
        name, history_text = await asyncio.to_thread(format_chat_history, chat_id)
        active_chat["chat_id"] = chat_id
        active_chat["name"] = name

        text = (
            f"💬 <b>Чат с {name}</b> (ID: <code>{chat_id}</code>)\n"
            f"───────────────────\n"
            f"{history_text}\n"
            f"───────────────────\n"
            f"✍️ <i>Режим ответа включён: просто напиши сообщение сюда, и оно отправится на FunPay.</i>"
        )
        await callback.message.answer(
            text,
            reply_markup=get_active_chat_keyboard(chat_id),
            parse_mode="HTML",
        )
    except Exception as e:
        await callback.message.answer(f"❌ Не удалось открыть чат: <code>{e}</code>", parse_mode="HTML")


@dp.callback_query(F.from_user.id == ADMIN_ID, F.data == "close_chat")
async def cb_close_chat(callback: CallbackQuery):
    active_chat["chat_id"] = None
    active_chat["name"] = None
    await callback.answer("Чат закрыт")
    await callback.message.answer(
        "✅ Вышел из режима диалога.",
        reply_markup=get_main_keyboard(),
    )


@dp.callback_query(F.from_user.id == ADMIN_ID, F.data == "back_menu")
async def cb_back_menu(callback: CallbackQuery):
    active_chat["chat_id"] = None
    active_chat["name"] = None
    await callback.answer()
    await callback.message.answer(
        "🤖 <b>Главное меню:</b>",
        reply_markup=get_main_keyboard(),
        parse_mode="HTML",
    )


@dp.callback_query(F.from_user.id == ADMIN_ID, F.data == "check_balance")
async def cb_balance(callback: CallbackQuery):
    await callback.answer("Обновляю баланс...")
    if not acc:
        await callback.message.answer("❌ Аккаунт FunPay не подключён.")
        return
    try:
        await asyncio.to_thread(acc.get)
        await callback.message.answer(
            f"💰 <b>Баланс FunPay:</b> {acc.balance} {acc.currency}\n"
            f"👤 Аккаунт: <b>{acc.username}</b>",
            reply_markup=get_main_keyboard(),
            parse_mode="HTML",
        )
    except Exception as e:
        await callback.message.answer(f"❌ Ошибка баланса: <code>{e}</code>", parse_mode="HTML")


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
    """Reply на уведомление тоже работает."""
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


@dp.message(F.from_user.id == ADMIN_ID, F.text)
async def send_to_active_chat(message: Message):
    """Если открыт чат, любой твой текст улетает прямо в него на FunPay."""
    chat_id = active_chat["chat_id"]
    if not chat_id:
        return
    if not acc:
        await message.reply("❌ Аккаунт FunPay не подключён.")
        return

    try:
        await asyncio.to_thread(acc.send_message, chat_id, message.text)
        await message.reply(
            f"🟢 <b>Отправлено в чат {active_chat['name']}:</b> {message.text}",
            reply_markup=get_active_chat_keyboard(chat_id),
            parse_mode="HTML",
        )
    except Exception as e:
        await message.reply(f"❌ Ошибка отправки: <code>{e}</code>", parse_mode="HTML")


async def main():
    loop = asyncio.get_running_loop()
    thread = threading.Thread(target=funpay_listener, args=(loop,), daemon=True)
    thread.start()
    logging.info("Telegram-бот запущен!")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
