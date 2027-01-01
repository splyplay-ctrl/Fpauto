import asyncio
import logging
import os
import re
import tempfile
import threading

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    Message,
    WebAppInfo,
)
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
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()
PORT = int(os.getenv("PORT", 8080))

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)

bot = Bot(token=TG_TOKEN)
dp = Dispatcher()

acc = None
runner = None


def init_funpay():
    """Подключается к FunPay в фоне, чтобы не блокировать запуск веб-сервера Railway."""
    global acc, runner
    try:
        acc = Account(GOLDEN_KEY, user_agent=USER_AGENT).get()
        runner = Runner(acc)
        logging.info(f"Подключен к FunPay как: {acc.username} (Баланс: {acc.balance} {acc.currency})")
    except Exception as e:
        logging.error(f"Ошибка при авторизации в FunPay: {e}")


def get_main_keyboard() -> InlineKeyboardMarkup:
    rows = []
    if WEBAPP_URL:
        rows.append([
            InlineKeyboardButton(
                text="📱 Открыть чаты (Mini App)",
                web_app=WebAppInfo(url=WEBAPP_URL),
            )
        ])
    rows.append([InlineKeyboardButton(text="💰 Проверить баланс", callback_data="check_balance")])
    rows.append([InlineKeyboardButton(text="📡 Статус FunPay", callback_data="check_status")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ---------- Парсинг FunPay ----------
def get_chats_list() -> list[dict]:
    resp = acc.method("get", "chat/", {}, {}, raise_not_200=True)
    soup = BeautifulSoup(resp.text, "html.parser")

    chats = []
    for item in soup.select("a.contact-item")[:20]:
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


def get_chat_messages(chat_id: int, limit: int = 30) -> dict:
    resp = acc.method("get", f"chat/?node={chat_id}", {}, {}, raise_not_200=True)
    soup = BeautifulSoup(resp.text, "html.parser")

    header_name = soup.select_one(".chat-header .media-user-name")
    name = header_name.get_text(strip=True) if header_name else f"Chat {chat_id}"

    messages = []
    last_author = name
    for item in soup.select(".chat-msg-item")[-limit:]:
        author_el = item.select_one(".media-user-name")
        if author_el:
            last_author = author_el.get_text(strip=True)

        text_el = item.select_one(".chat-msg-text")
        text = text_el.get_text("\n", strip=True) if text_el else ""

        img_link = item.select_one("a.chat-img-link")
        image_url = img_link.get("href") if img_link else None
        if not image_url:
            img_el = item.select_one(".chat-msg-text img, .chat-img")
            if img_el:
                image_url = img_el.get("src")

        if not text and not image_url:
            text = "[вложение]"

        messages.append({
            "author": last_author,
            "text": text,
            "image_url": image_url,
            "is_me": (last_author == acc.username),
        })
    return {"name": name, "messages": messages}


def upload_and_send_image(chat_id: int, image_bytes: bytes, ext: str = ".jpg"):
    """Сохраняет картинку во временный файл, загружает на FunPay и отправляет в чат."""
    with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
        tmp.write(image_bytes)
        tmp_path = tmp.name

    try:
        image_id = acc.upload_image(tmp_path)
        acc.send_image(chat_id, image_id)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


# ---------- Веб-сервер для Mini App ----------
async def handle_index(request: web.Request):
    return web.FileResponse("index.html")


async def handle_health(request: web.Request):
    return web.json_response({"ok": True, "funpay_connected": acc is not None})


async def api_chats(request: web.Request):
    if not acc:
        return web.json_response({"ok": False, "error": "FunPay ещё подключается или не подключён"})
    try:
        chats = await asyncio.to_thread(get_chats_list)
        return web.json_response({"ok": True, "chats": chats})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)})


async def api_chat_history(request: web.Request):
    if not acc:
        return web.json_response({"ok": False, "error": "FunPay не подключён"})
    chat_id = int(request.match_info["chat_id"])
    try:
        data = await asyncio.to_thread(get_chat_messages, chat_id)
        return web.json_response({"ok": True, **data})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)})


async def api_send_message(request: web.Request):
    if not acc:
        return web.json_response({"ok": False, "error": "FunPay не подключён"})
    chat_id = int(request.match_info["chat_id"])
    try:
        body = await request.json()
        text = (body.get("text") or "").strip()
        if not text:
            return web.json_response({"ok": False, "error": "Пустое сообщение"})
        await asyncio.to_thread(acc.send_message, chat_id, text)
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)})


async def api_send_image(request: web.Request):
    if not acc:
        return web.json_response({"ok": False, "error": "FunPay не подключён"})
    chat_id = int(request.match_info["chat_id"])
    try:
        reader = await request.multipart()
        field = await reader.next()
        if not field or field.name != "image":
            return web.json_response({"ok": False, "error": "Файл не найден"})

        filename = field.filename or "photo.jpg"
        ext = os.path.splitext(filename)[1] or ".jpg"
        image_bytes = bytes(await field.read())

        if not image_bytes:
            return web.json_response({"ok": False, "error": "Пустой файл"})

        await asyncio.to_thread(upload_and_send_image, chat_id, image_bytes, ext)
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)})


# ---------- Слушатель новых сообщений ----------
def funpay_listener(loop: asyncio.AbstractEventLoop):
    # Подключаемся к FunPay внутри потока, чтобы старт сервера был мгновенным
    init_funpay()
    if not runner or not acc:
        return
    logging.info("Слушатель событий FunPay запущен (requests_delay=8.0)...")
    for event in runner.listen(requests_delay=8.0):
        if isinstance(event, NewMessageEvent):
            msg = event.message
            if msg.author_id == acc.id:
                continue
            text_to_tg = (
                f"📩 <b>Новое сообщение на FunPay</b>\n"
                f"👤 От: <b>{msg.author}</b>\n"
                f"🆔 ChatID: <code>{msg.chat_id}</code>\n\n"
                f"{msg.text}"
            )
            kb = None
            if WEBAPP_URL:
                kb = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="📱 Открыть в Mini App", web_app=WebAppInfo(url=WEBAPP_URL))
                ]])
            asyncio.run_coroutine_threadsafe(
                bot.send_message(ADMIN_ID, text_to_tg, reply_markup=kb, parse_mode="HTML"),
                loop,
            )


# ---------- Хендлеры бота ----------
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
            f"🌐 Mini App: {'✅ Настроен' if WEBAPP_URL else '⚠️ Добавь WEBAPP_URL в Variables'}"
        )
    else:
        text = "❌ <b>Статус:</b> Не подключён (или ещё подключается)"
    await callback.message.answer(text, reply_markup=get_main_keyboard(), parse_mode="HTML")


@dp.message(F.from_user.id == ADMIN_ID, F.reply_to_message)
async def reply_to_funpay(message: Message):
    if not acc:
        return
    match = re.search(r"ChatID:\s*(\d+)", message.reply_to_message.text or "")
    if not match:
        return
    chat_id = int(match.group(1))
    try:
        await asyncio.to_thread(acc.send_message, chat_id, message.text)
        await message.reply("✅ Отправлено на FunPay!")
    except Exception as e:
        await message.reply(f"❌ Ошибка отправки: {e}")


async def main():
    # 1. Сначала мгновенно поднимаем веб-сервер, чтобы Railway не ругался и не показывал заглушку
    app = web.Application(client_max_size=15 * 1024 * 1024)
    app.router.add_get("/", handle_index)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/api/chats", api_chats)
    app.router.add_get("/api/chat/{chat_id}", api_chat_history)
    app.router.add_post("/api/chat/{chat_id}/send", api_send_message)
    app.router.add_post("/api/chat/{chat_id}/send_image", api_send_image)

    web_runner = web.AppRunner(app)
    await web_runner.setup()
    site = web.TCPSite(web_runner, "0.0.0.0", PORT)
    await site.start()
    logging.info(f"Mini App сервер запущен на порту {PORT}")

    # 2. Запускаем подключение и слушатель FunPay в фоне
    loop = asyncio.get_running_loop()
    thread = threading.Thread(target=funpay_listener, args=(loop,), daemon=True)
    thread.start()

    # 3. Выставляем синюю кнопку меню в ТГ
    if WEBAPP_URL:
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text="Чаты", web_app=WebAppInfo(url=WEBAPP_URL))
        )

    # 4. Запускаем Telegram-бота
    logging.info("Telegram-бот запущен!")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
