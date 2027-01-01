import asyncio
import json
import logging
import os
import re
import threading
import time

import requests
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

load_dotenv()
logging.basicConfig(level=logging.INFO)

TG_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID"))
GOLDEN_KEY = (os.getenv("GOLDEN_KEY") or "").strip()
WEBAPP_URL = (os.getenv("WEBAPP_URL") or "").strip()
PORT = int(os.getenv("PORT", 8080))

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

bot = Bot(token=TG_TOKEN)
dp = Dispatcher()


class DirectFunPay:
    """Работает с FunPay напрямую через requests — без багов FunPayAPI."""

    def __init__(self, golden_key: str):
        self.golden_key = golden_key
        self.session = requests.Session()
        self.session.cookies.set("golden_key", golden_key, domain="funpay.com")
        self.session.headers.update({
            "User-Agent": USER_AGENT,
            "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
        })
        self.username = None
        self.user_id = None
        self.csrf_token = None
        self.balance = "0"
        self.currency = "₽"

    def refresh_profile(self):
        """Загружает главную страницу, достаёт ник, ID, csrf-token и баланс."""
        r = self.session.get("https://funpay.com/", timeout=15)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")

        body = soup.find("body")
        if body and body.get("data-app-data"):
            try:
                app_data = json.loads(body["data-app-data"])
                self.csrf_token = app_data.get("csrf-token")
                self.user_id = app_data.get("userId")
            except Exception:
                pass

        name_el = soup.select_one(".user-link-name")
        if name_el:
            self.username = name_el.get_text(strip=True)

        bal_el = soup.select_one(".badge-balance")
        if bal_el:
            text = bal_el.get_text(strip=True)
            self.balance = text
            self.currency = ""

        if not self.csrf_token:
            raise RuntimeError("Не удалось получить csrf-token. Проверь GOLDEN_KEY.")
        return True

    def get_chats(self, limit: int = 20) -> list[dict]:
        r = self.session.get("https://funpay.com/chat/", timeout=15)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")

        chats = []
        for item in soup.select("a.contact-item")[:limit]:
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

    def get_chat_messages(self, chat_id: int, limit: int = 30) -> dict:
        r = self.session.get(f"https://funpay.com/chat/?node={chat_id}", timeout=15)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")

        # Обновляем csrf_token и user_id прямо со страницы чата
        body = soup.find("body")
        if body and body.get("data-app-data"):
            try:
                app_data = json.loads(body["data-app-data"])
                self.csrf_token = app_data.get("csrf-token") or self.csrf_token
                self.user_id = app_data.get("userId") or self.user_id
            except Exception:
                pass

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
                "is_me": (self.username is not None and last_author == self.username),
            })
        return {"name": name, "messages": messages}

    def send_message(self, chat_id: int, text: str = "", image_id: int | None = None):
        if not self.csrf_token:
            self.refresh_profile()

        req_data = {
            "action": "chat_message",
            "data": {
                "node": chat_id,
                "last_message": -1,
                "content": text,
            },
        }
        if image_id is not None:
            req_data["data"]["image_id"] = image_id

        payload = {
            "objects": json.dumps([]),
            "request": json.dumps(req_data),
            "csrf_token": self.csrf_token,
        }
        headers = {
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"https://funpay.com/chat/?node={chat_id}",
            "Origin": "https://funpay.com",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        }
        r = self.session.post("https://funpay.com/runner/", data=payload, headers=headers, timeout=15)
        if r.status_code != 200:
            raise RuntimeError(f"FunPay вернул {r.status_code}: {r.text[:250]}")

        res = r.json()
        resp_obj = res.get("response") or {}
        if resp_obj.get("error"):
            raise RuntimeError(f"FunPay error: {resp_obj['error']}")
        return res

    def upload_and_send_image(self, chat_id: int, image_bytes: bytes, filename: str = "photo.jpg", content_type: str = "image/jpeg"):
        if not self.csrf_token:
            self.refresh_profile()

        files = {
            "file": (filename, image_bytes, content_type),
        }
        headers = {
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"https://funpay.com/chat/?node={chat_id}",
            "Origin": "https://funpay.com",
        }
        r = self.session.post("https://funpay.com/file/addChatImage", files=files, headers=headers, timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"Ошибка загрузки фото ({r.status_code}): {r.text[:250]}")

        data = r.json()
        file_id = data.get("fileId")
        if not file_id:
            raise RuntimeError(f"FunPay не вернул fileId: {data}")

        return self.send_message(chat_id, text="", image_id=int(file_id))


fp = DirectFunPay(GOLDEN_KEY)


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


# ---------- Фоновый опрос новых сообщений (без багнутого runner) ----------
def chat_watcher(loop: asyncio.AbstractEventLoop):
    last_seen: dict[int, str] = {}
    while True:
        try:
            if not fp.csrf_token:
                fp.refresh_profile()
                logging.info(f"Подключён к FunPay: {fp.username} ({fp.balance})")

            chats = fp.get_chats(limit=10)
            for c in chats:
                cid = c["id"]
                preview = c["last_msg"]
                if cid in last_seen and last_seen[cid] != preview and preview:
                    text_to_tg = (
                        f"📩 <b>Новое сообщение на FunPay</b>\n"
                        f"👤 Чат: <b>{c['name']}</b>\n"
                        f"🆔 ChatID: <code>{cid}</code>\n\n"
                        f"{preview}"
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
                last_seen[cid] = preview
        except Exception as e:
            logging.error(f"Ошибка опроса чатов: {e}")

        time.sleep(10)


# ---------- Веб-сервер для Mini App ----------
async def handle_index(request: web.Request):
    return web.FileResponse("index.html")


async def handle_health(request: web.Request):
    return web.json_response({"ok": True, "user": fp.username})


async def api_chats(request: web.Request):
    try:
        chats = await asyncio.to_thread(fp.get_chats)
        return web.json_response({"ok": True, "chats": chats})
    except Exception as e:
        logging.error(f"api_chats error: {e}")
        return web.json_response({"ok": False, "error": str(e)})


async def api_chat_history(request: web.Request):
    chat_id = int(request.match_info["chat_id"])
    try:
        data = await asyncio.to_thread(fp.get_chat_messages, chat_id)
        return web.json_response({"ok": True, **data})
    except Exception as e:
        logging.error(f"api_chat_history error: {e}")
        return web.json_response({"ok": False, "error": str(e)})


async def api_send_message(request: web.Request):
    chat_id = int(request.match_info["chat_id"])
    try:
        body = await request.json()
        text = (body.get("text") or "").strip()
        if not text:
            return web.json_response({"ok": False, "error": "Пустое сообщение"})
        await asyncio.to_thread(fp.send_message, chat_id, text)
        return web.json_response({"ok": True})
    except Exception as e:
        logging.error(f"api_send_message error: {e}")
        return web.json_response({"ok": False, "error": str(e)})


async def api_send_image(request: web.Request):
    chat_id = int(request.match_info["chat_id"])
    try:
        reader = await request.multipart()
        field = await reader.next()
        if not field or field.name != "image":
            return web.json_response({"ok": False, "error": "Файл не найден"})

        filename = field.filename or "photo.jpg"
        content_type = field.headers.get("Content-Type", "image/jpeg")
        image_bytes = bytes(await field.read())

        if not image_bytes:
            return web.json_response({"ok": False, "error": "Пустой файл"})

        await asyncio.to_thread(fp.upload_and_send_image, chat_id, image_bytes, filename, content_type)
        return web.json_response({"ok": True})
    except Exception as e:
        logging.error(f"api_send_image error: {e}")
        return web.json_response({"ok": False, "error": str(e)})


# ---------- Хендлеры Telegram-бота ----------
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
    try:
        await asyncio.to_thread(fp.refresh_profile)
        await callback.message.answer(
            f"💰 <b>Баланс FunPay:</b> {fp.balance}\n👤 Аккаунт: <b>{fp.username}</b>",
            reply_markup=get_main_keyboard(),
            parse_mode="HTML",
        )
    except Exception as e:
        await callback.message.answer(f"❌ Ошибка баланса: <code>{e}</code>", parse_mode="HTML")


@dp.callback_query(F.from_user.id == ADMIN_ID, F.data == "check_status")
async def cb_status(callback: CallbackQuery):
    await callback.answer()
    if fp.username:
        text = (
            f"✅ <b>Статус:</b> Подключён\n"
            f"👤 Ник: <b>{fp.username}</b>\n"
            f"💰 Баланс: <b>{fp.balance}</b>\n"
            f"🌐 Mini App: {'✅ Настроен' if WEBAPP_URL else '⚠️ Нет WEBAPP_URL'}"
        )
    else:
        text = "❌ <b>Статус:</b> Не подключён (проверь GOLDEN_KEY)"
    await callback.message.answer(text, reply_markup=get_main_keyboard(), parse_mode="HTML")


@dp.message(F.from_user.id == ADMIN_ID, F.reply_to_message)
async def reply_to_funpay(message: Message):
    match = re.search(r"ChatID:\s*(\d+)", message.reply_to_message.text or "")
    if not match:
        return
    chat_id = int(match.group(1))
    try:
        await asyncio.to_thread(fp.send_message, chat_id, message.text)
        await message.reply("✅ Отправлено на FunPay!")
    except Exception as e:
        await message.reply(f"❌ Ошибка отправки: {e}")


async def main():
    # 1. Мгновенно запускаем веб-сервер (чтобы Railway не показывал заглушку)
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

    # 2. Запускаем фоновый опрос чатов
    loop = asyncio.get_running_loop()
    thread = threading.Thread(target=chat_watcher, args=(loop,), daemon=True)
    thread.start()

    # 3. Синяя кнопка меню в ТГ
    if WEBAPP_URL:
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text="Чаты", web_app=WebAppInfo(url=WEBAPP_URL))
        )

    logging.info("Telegram-бот запущен!")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
