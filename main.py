import asyncio
import json
import logging
import os
import pathlib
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
TWIBOOST_API_KEY = (os.getenv("TWIBOOST_API_KEY") or "").strip()
TWIBOOST_API_URL = "https://twiboost.com/api/v2"
CONFIG_PATH = pathlib.Path(os.getenv("CONFIG_PATH", "autosmm_config.json"))

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

bot = Bot(token=TG_TOKEN)
dp = Dispatcher()

# ---------- Конфиг Auto SMM (с поддержкой разных лотов) ----------
DEFAULT_SMM_CONFIG = {
    "enabled": False,
    "ask_link_template": (
        "Привет, [namebuy]! Спасибо за оплату заказа #{order_id} 🙌\n"
        "Пришли, пожалуйста, ссылку (http/https), куда нужно запустить накрутку."
    ),
    "started_template": (
        "✅ Принял, [namebuy]! Запустил накрутку.\n"
        "🆔 Номер заказа twiboost: #{twi_id}\n"
        "🔢 Количество: {qty}"
    ),
    # Словарь привязанных лотов:
    # "lot_id": {"service_id": 5527, "quantity": 100, "title": "ТГ сабы"}
    "lots": {
        # Пример (можно удалить или заменить через команду /smm_lot_add):
        # "12345678": {"service_id": 5527, "quantity": 100, "title": "Подписчики ТГ"}
    },
}


def load_smm_config() -> dict:
    if CONFIG_PATH.exists():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            cfg = DEFAULT_SMM_CONFIG.copy()
            cfg.update(data)
            if not isinstance(cfg.get("lots"), dict):
                cfg["lots"] = {}
            return cfg
        except Exception as e:
            logging.error(f"Ошибка чтения конфига Auto SMM: {e}")
    return DEFAULT_SMM_CONFIG.copy()


def save_smm_config(cfg: dict):
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        logging.error(f"Ошибка сохранения конфига Auto SMM: {e}")


smm_cfg = load_smm_config()

# Ожидание ссылки от покупателя:
# chat_id -> {"order_id": str, "lot_id": str, "service_id": int, "quantity": int, "buyer": str}
pending_link_chats: dict[int, dict] = {}
processed_orders: set[str] = set()
processed_links: set[str] = set()


# ---------- API twiboost.com ----------
class TwiBoostAPI:
    def __init__(self, api_key: str):
        self.api_key = api_key

    def _post(self, payload: dict) -> dict:
        if not self.api_key:
            raise RuntimeError("Не задан TWIBOOST_API_KEY в Railway Variables")
        data = {"key": self.api_key, **payload}
        r = requests.post(TWIBOOST_API_URL, data=data, timeout=20)
        r.raise_for_status()
        res = r.json()
        if isinstance(res, dict) and res.get("error"):
            raise RuntimeError(str(res["error"]))
        return res

    def get_balance(self) -> dict:
        return self._post({"action": "balance"})

    def create_order(self, service_id: int, link: str, quantity: int) -> dict:
        return self._post({
            "action": "add",
            "service": int(service_id),
            "link": link,
            "quantity": int(quantity),
        })


smm = TwiBoostAPI(TWIBOOST_API_KEY)


# ---------- Прямой клиент FunPay ----------
class DirectFunPay:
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

    def refresh_profile(self):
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
            self.balance = bal_el.get_text(strip=True)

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

    def get_paid_orders(self, limit: int = 10) -> list[dict]:
        """Парсит последние оплаченные заказы на странице продаж (/orders/trade)."""
        r = self.session.get("https://funpay.com/orders/trade", timeout=15)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")

        orders = []
        for row in soup.select("a.tc-item")[:limit]:
            # Проверяем только оплаченные (не закрытые и не возврат)
            classes = row.get("class") or []
            status_el = row.select_one(".tc-status")
            status_text = (status_el.get_text(strip=True) if status_el else "").lower()
            if "оплачен" not in status_text and "paid" not in status_text:
                continue

            order_el = row.select_one(".tc-order")
            order_id = order_el.get_text(strip=True).lstrip("#") if order_el else ""
            if not order_id:
                continue

            desc_el = row.select_one(".order-desc")
            desc_text = desc_el.get_text(" ", strip=True) if desc_el else ""

            # Ищем ID лота внутри ссылки или описания
            lot_id = None
            lot_link = row.select_one("a[href*='lots/offer?id=']")
            if lot_link:
                m = re.search(r"id=(\d+)", lot_link.get("href") or "")
                if m:
                    lot_id = m.group(1)

            buyer_el = row.select_one(".media-user-name")
            buyer_name = buyer_el.get_text(strip=True) if buyer_el else ""

            href = row.get("href") or ""
            orders.append({
                "order_id": order_id,
                "lot_id": lot_id,
                "desc": desc_text,
                "buyer": buyer_name,
                "href": href,
                "status": status_text,
                "classes": classes,
            })
        return orders

    def find_chat_id_by_buyer(self, buyer_name: str) -> int | None:
        if not buyer_name:
            return None
        for c in self.get_chats(limit=25):
            if c["name"].lower() == buyer_name.lower():
                return c["id"]
        return None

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

        files = {"file": (filename, image_bytes, content_type)}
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


# ---------- Клавиатуры ----------
def get_main_keyboard() -> InlineKeyboardMarkup:
    rows = []
    if WEBAPP_URL:
        rows.append([
            InlineKeyboardButton(
                text="📱 Открыть чаты (Mini App)",
                web_app=WebAppInfo(url=WEBAPP_URL),
            )
        ])
    rows.append([InlineKeyboardButton(text="📈 Auto SMM (twiboost)", callback_data="smm_menu")])
    rows.append([InlineKeyboardButton(text="💰 Проверить баланс", callback_data="check_balance")])
    rows.append([InlineKeyboardButton(text="📡 Статус FunPay", callback_data="check_status")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_smm_keyboard() -> InlineKeyboardMarkup:
    toggle_text = "🔴 Выключить Auto SMM" if smm_cfg["enabled"] else "🟢 Включить Auto SMM"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=toggle_text, callback_data="smm_toggle")],
        [InlineKeyboardButton(text="💰 Баланс twiboost", callback_data="smm_balance")],
        [InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back_main")],
    ])


def format_smm_text() -> str:
    state = "🟢 ВКЛЮЧЁН" if smm_cfg["enabled"] else "🔴 ВЫКЛЮЧЕН"
    key_ok = "✅ задан" if TWIBOOST_API_KEY else "❌ не задан (добавь TWIBOOST_API_KEY)"
    lots = smm_cfg.get("lots") or {}

    if lots:
        lots_lines = []
        for lid, info in lots.items():
            title = info.get("title") or "Без названия"
            lots_lines.append(
                f"• Лот <code>{lid}</code> ({title}) → "
                f"service <code>{info['service_id']}</code> | qty <code>{info['quantity']}</code>"
            )
        lots_block = "\n".join(lots_lines)
    else:
        lots_block = "<i>Пока не добавлен ни один лот. Бот ждёт, пока ты привяжешь лот.</i>"

    return (
        f"📈 <b>Auto SMM (twiboost.com)</b>\n\n"
        f"Статус: <b>{state}</b>\n"
        f"API-ключ: {key_ok}\n"
        f"Ожидают ссылку: <b>{len(pending_link_chats)}</b> чат(ов)\n\n"
        f"<b>Привязанные лоты:</b>\n{lots_block}\n\n"
        f"<b>Команды управления:</b>\n"
        f"• <code>/smm_lot_add LOT_ID SERVICE_ID QTY Название</code>\n"
        f"  Пример: <code>/smm_lot_add 12345678 5527 100 ТГ сабы</code>\n"
        f"• <code>/smm_lot_del LOT_ID</code> — удалить лот\n"
        f"• <code>/smm_add https://... SERVICE_ID QTY</code> — ручной заказ"
    )


# ---------- Логика Auto SMM по заказам и сообщениям ----------
def check_new_paid_orders(loop: asyncio.AbstractEventLoop):
    """Ищет новые оплаченные заказы по привязанным лотам и просит у покупателя ссылку."""
    if not smm_cfg["enabled"] or not smm_cfg.get("lots"):
        return

    try:
        orders = fp.get_paid_orders(limit=10)
    except Exception as e:
        logging.error(f"Ошибка чтения заказов FunPay: {e}")
        return

    lots = smm_cfg["lots"]
    for o in orders:
        oid = o["order_id"]
        if oid in processed_orders:
            continue

        # Ищем совпадение по lot_id из ссылки ИЛИ по наличию lot_id в описании
        matched_lot_id = None
        if o["lot_id"] and o["lot_id"] in lots:
            matched_lot_id = o["lot_id"]
        else:
            for lid in lots.keys():
                if lid in (o["desc"] or ""):
                    matched_lot_id = lid
                    break

        if not matched_lot_id:
            continue  # чужой лот — бот не вмешивается

        chat_id = fp.find_chat_id_by_buyer(o["buyer"])
        if not chat_id:
            continue

        lot_info = lots[matched_lot_id]
        processed_orders.add(oid)
        pending_link_chats[chat_id] = {
            "order_id": oid,
            "lot_id": matched_lot_id,
            "service_id": int(lot_info["service_id"]),
            "quantity": int(lot_info["quantity"]),
            "buyer": o["buyer"],
        }

        ask_text = (
            smm_cfg["ask_link_template"]
            .replace("[namebuy]", o["buyer"] or "друг")
            .replace("{order_id}", oid)
        )
        try:
            fp.send_message(chat_id, ask_text)
            asyncio.run_coroutine_threadsafe(
                bot.send_message(
                    ADMIN_ID,
                    f"🛒 <b>Новый заказ по лоту {matched_lot_id}!</b>\n"
                    f"🆔 Заказ: <code>#{oid}</code>\n"
                    f"👤 Покупатель: <b>{o['buyer']}</b> (<code>{chat_id}</code>)\n"
                    f"📩 Бот попросил у покупателя ссылку в чате.",
                    parse_mode="HTML",
                ),
                loop,
            )
        except Exception as e:
            logging.error(f"Ошибка отправки запроса ссылки: {e}")


def handle_auto_smm_message(chat: dict, loop: asyncio.AbstractEventLoop):
    """Если чат в списке ожидания ссылки — берёт ссылку и отправляет на twiboost."""
    if not smm_cfg["enabled"] or not TWIBOOST_API_KEY:
        return

    chat_id = chat["id"]
    if chat_id not in pending_link_chats:
        return  # бот отвечает только по заказам нужных лотов!

    text = chat.get("last_msg") or ""
    urls = re.findall(r"https?://[^\s]+", text)
    if not urls:
        return

    url = urls[0].rstrip(".,;!?)")
    dedup_key = f"{chat_id}:{url}"
    if dedup_key in processed_links:
        return

    ctx = pending_link_chats.pop(chat_id)
    buyer_name = ctx.get("buyer") or chat.get("name") or "друг"
    service_id = ctx["service_id"]
    qty = ctx["quantity"]

    try:
        order_res = smm.create_order(service_id=service_id, link=url, quantity=qty)
        twi_id = order_res.get("order")
        if not twi_id:
            return

        processed_links.add(dedup_key)

        reply_text = (
            smm_cfg["started_template"]
            .replace("[namebuy]", buyer_name)
            .replace("{twi_id}", str(twi_id))
            .replace("{qty}", str(qty))
        )
        fp.send_message(chat_id, reply_text)

        notify = (
            f"📈 <b>Auto SMM: заказ отправлен на twiboost!</b>\n"
            f"🆔 twiboost ID: <code>{twi_id}</code>\n"
            f"🛒 FunPay заказ: <code>#{ctx['order_id']}</code> (лот <code>{ctx['lot_id']}</code>)\n"
            f"👤 Покупатель: <b>{buyer_name}</b> (<code>{chat_id}</code>)\n"
            f"🔧 Услуга: <code>{service_id}</code> | Кол-во: <code>{qty}</code>\n"
            f"🔗 {url}"
        )
        asyncio.run_coroutine_threadsafe(
            bot.send_message(ADMIN_ID, notify, parse_mode="HTML", disable_web_page_preview=True),
            loop,
        )
    except Exception as e:
        # Возвращаем в ожидание, чтобы можно было повторить
        pending_link_chats[chat_id] = ctx
        logging.error(f"Auto SMM error: {e}")
        asyncio.run_coroutine_threadsafe(
            bot.send_message(ADMIN_ID, f"⚠️ <b>Auto SMM ошибка</b> ({url}):\n<code>{e}</code>", parse_mode="HTML"),
            loop,
        )


# ---------- Фоновый опрос чатов и заказов ----------
def chat_watcher(loop: asyncio.AbstractEventLoop):
    last_seen: dict[int, str] = {}
    tick = 0
    while True:
        try:
            if not fp.csrf_token:
                fp.refresh_profile()
                logging.info(f"Подключён к FunPay: {fp.username} ({fp.balance})")

            # Каждые 10 секунд проверяем чаты
            chats = fp.get_chats(limit=15)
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
                    handle_auto_smm_message(c, loop)
                last_seen[cid] = preview

            # Каждые 20 секунд проверяем новые оплаченные заказы по нужным лотам
            if tick % 2 == 0:
                check_new_paid_orders(loop)

            tick += 1
        except Exception as e:
            logging.error(f"Ошибка опроса чатов/заказов: {e}")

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
        return web.json_response({"ok": False, "error": str(e)})


async def api_chat_history(request: web.Request):
    chat_id = int(request.match_info["chat_id"])
    try:
        data = await asyncio.to_thread(fp.get_chat_messages, chat_id)
        return web.json_response({"ok": True, **data})
    except Exception as e:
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
        return web.json_response({"ok": False, "error": str(e)})


# ---------- Хендлеры Telegram-бота ----------
@dp.message(F.from_user.id == ADMIN_ID, Command("start", "menu"))
async def cmd_start(message: Message):
    await message.answer(
        "🤖 <b>Помощник FunPay готов к работе!</b>\nВыбери действие:",
        reply_markup=get_main_keyboard(),
        parse_mode="HTML",
    )


@dp.callback_query(F.from_user.id == ADMIN_ID, F.data == "back_main")
async def cb_back_main(callback: CallbackQuery):
    await callback.answer()
    await callback.message.edit_text(
        "🤖 <b>Помощник FunPay готов к работе!</b>\nВыбери действие:",
        reply_markup=get_main_keyboard(),
        parse_mode="HTML",
    )


@dp.callback_query(F.from_user.id == ADMIN_ID, F.data == "smm_menu")
async def cb_smm_menu(callback: CallbackQuery):
    await callback.answer()
    await callback.message.edit_text(
        format_smm_text(),
        reply_markup=get_smm_keyboard(),
        parse_mode="HTML",
    )


@dp.callback_query(F.from_user.id == ADMIN_ID, F.data == "smm_toggle")
async def cb_smm_toggle(callback: CallbackQuery):
    smm_cfg["enabled"] = not smm_cfg["enabled"]
    save_smm_config(smm_cfg)
    await callback.answer("Auto SMM включён" if smm_cfg["enabled"] else "Auto SMM выключен")
    await callback.message.edit_text(
        format_smm_text(),
        reply_markup=get_smm_keyboard(),
        parse_mode="HTML",
    )


@dp.callback_query(F.from_user.id == ADMIN_ID, F.data == "smm_balance")
async def cb_smm_balance(callback: CallbackQuery):
    await callback.answer("Проверяю баланс twiboost...")
    try:
        res = await asyncio.to_thread(smm.get_balance)
        bal = res.get("balance", "?")
        cur = res.get("currency", "")
        await callback.message.answer(f"💰 <b>Баланс twiboost:</b> {bal} {cur}", parse_mode="HTML")
    except Exception as e:
        await callback.message.answer(f"❌ Ошибка twiboost: <code>{e}</code>", parse_mode="HTML")


@dp.message(F.from_user.id == ADMIN_ID, Command("smm_lot_add"))
async def cmd_smm_lot_add(message: Message):
    parts = (message.text or "").split(maxsplit=4)
    if len(parts) < 4 or not parts[1].isdigit() or not parts[2].isdigit() or not parts[3].isdigit():
        await message.reply(
            "Использование:\n<code>/smm_lot_add LOT_ID SERVICE_ID QTY Название</code>\n"
            "Пример: <code>/smm_lot_add 12345678 5527 100 ТГ сабы</code>",
            parse_mode="HTML",
        )
        return
    lot_id = parts[1]
    service_id = int(parts[2])
    qty = int(parts[3])
    title = parts[4] if len(parts) >= 5 else f"Лот {lot_id}"

    smm_cfg.setdefault("lots", {})[lot_id] = {
        "service_id": service_id,
        "quantity": qty,
        "title": title,
    }
    save_smm_config(smm_cfg)
    await message.reply(
        f"✅ Лот <code>{lot_id}</code> ({title}) привязан!\n"
        f"🔧 service_id: <code>{service_id}</code> | qty: <code>{qty}</code>",
        parse_mode="HTML",
    )


@dp.message(F.from_user.id == ADMIN_ID, Command("smm_lot_del"))
async def cmd_smm_lot_del(message: Message):
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.reply("Использование: <code>/smm_lot_del LOT_ID</code>", parse_mode="HTML")
        return
    lot_id = parts[1]
    if lot_id in smm_cfg.get("lots", {}):
        del smm_cfg["lots"][lot_id]
        save_smm_config(smm_cfg)
        await message.reply(f"🗑 Лот <code>{lot_id}</code> удалён из Auto SMM.", parse_mode="HTML")
    else:
        await message.reply(f"Лот <code>{lot_id}</code> не найден в списке.", parse_mode="HTML")


@dp.message(F.from_user.id == ADMIN_ID, Command("smm_add"))
async def cmd_smm_add(message: Message):
    parts = (message.text or "").split()
    if len(parts) < 4 or not parts[2].isdigit() or not parts[3].isdigit():
        await message.reply(
            "Использование: <code>/smm_add https://... SERVICE_ID QTY</code>\n"
            "Пример: <code>/smm_add https://t.me/channel 5527 100</code>",
            parse_mode="HTML",
        )
        return
    link, service_id, qty = parts[1], int(parts[2]), int(parts[3])
    try:
        res = await asyncio.to_thread(smm.create_order, service_id, link, qty)
        await message.reply(
            f"✅ <b>Заказ создан!</b>\n🆔 ID: <code>{res.get('order')}</code>\n"
            f"🔧 Услуга: <code>{service_id}</code> | Кол-во: <code>{qty}</code>",
            parse_mode="HTML",
        )
    except Exception as e:
        await message.reply(f"❌ Ошибка заказа: <code>{e}</code>", parse_mode="HTML")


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
            f"📈 Auto SMM: {'🟢 Вкл' if smm_cfg['enabled'] else '🔴 Выкл'} "
            f"(лотов: {len(smm_cfg.get('lots', {}))})"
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

    loop = asyncio.get_running_loop()
    thread = threading.Thread(target=chat_watcher, args=(loop,), daemon=True)
    thread.start()

    if WEBAPP_URL:
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text="Чаты", web_app=WebAppInfo(url=WEBAPP_URL))
        )

    logging.info("Telegram-бот запущен!")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
