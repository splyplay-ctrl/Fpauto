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
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

TG_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID") or "0")
WEBAPP_URL = (os.getenv("WEBAPP_URL") or "").strip()
PORT = int(os.getenv("PORT", 8080))
TWIBOOST_API_KEY = (os.getenv("TWIBOOST_API_KEY") or "").strip()
TWIBOOST_API_URL = "https://twiboost.com/api/v2"

# ---------- Хранилище на Railway Volume (/data) ----------
DATA_DIR = pathlib.Path(os.getenv("DATA_DIR", "/data"))
if not DATA_DIR.exists():
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
    except Exception:
        DATA_DIR = pathlib.Path(".")

USERS_PATH = pathlib.Path(os.getenv("USERS_PATH", str(DATA_DIR / "users_data.json")))

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

bot = Bot(token=TG_TOKEN)
dp = Dispatcher()

DEFAULT_USER_SMM = {
    "enabled": False,
    "ask_link_template": (
        "Привет, [namebuy]! Спасибо за оплату заказа #{order_id} 🙌\n"
        "Пришли, пожалуйста, ссылку (http/https) для выполнения заказа."
    ),
    "started_template": (
        "✅ Принял, [namebuy]! Заказ запущен в работу.\n"
        "🆔 Номер заявки: #{twi_id}\n"
        "🔢 Количество: {qty}\n"
        "📊 Проверить статус: напиши !статус"
    ),
    "completed_template": (
        "🎉 Заказ #{order_id} выполнен!\n"
        "Пожалуйста, подтвердите выполнение заказа и оставьте отзыв — "
        "если не сложно, упомяните, что всё прошло автоматически. Спасибо! 🙌"
    ),
    "failed_template": (
        "⚠️ По заказу #{order_id} возникла проблема при выполнении. "
        "Продавец уже получил уведомление и скоро поможет."
    ),
    "lots": {},
}

# ---------- Мультиюзерное хранилище ----------
# users_db[str(uid)] = {
#   "golden_key": "...",
#   "smm_cfg": {...},
#   "processed_orders": [...],
#   "processed_links": [...],
#   "active_orders": {str(chat_id): {...}},
# }
def load_users_db() -> dict:
    if USERS_PATH.exists():
        try:
            data = json.loads(USERS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                logging.info(f"Загружена база пользователей из {USERS_PATH} (пользователей: {len(data)})")
                return data
        except Exception as e:
            logging.error(f"Ошибка чтения {USERS_PATH}: {e}")
    return {}


def save_users_db():
    try:
        USERS_PATH.parent.mkdir(parents=True, exist_ok=True)
        USERS_PATH.write_text(
            json.dumps(users_db, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as e:
        logging.error(f"Ошибка сохранения {USERS_PATH}: {e}")


users_db: dict = load_users_db()
fp_clients: dict[int, "DirectFunPay"] = {}
awaiting_golden_key: set[int] = set()
awaiting_smm_key: set[int] = set()
pending_link_chats: dict[int, dict[int, dict]] = {}  # uid -> {chat_id: ctx}


def get_user_record(uid: int) -> dict:
    key = str(uid)
    if key not in users_db:
        users_db[key] = {
            "golden_key": "",
            "smm_cfg": json.loads(json.dumps(DEFAULT_USER_SMM)),
            "processed_orders": [],
            "processed_links": [],
            "active_orders": {},
        }
    rec = users_db[key]
    if "smm_cfg" not in rec or not isinstance(rec["smm_cfg"], dict):
        rec["smm_cfg"] = json.loads(json.dumps(DEFAULT_USER_SMM))
    else:
        for k, v in DEFAULT_USER_SMM.items():
            rec["smm_cfg"].setdefault(k, json.loads(json.dumps(v)))
    rec.setdefault("smm_api_key", "")
    rec.setdefault("processed_orders", [])
    rec.setdefault("processed_links", [])
    rec.setdefault("active_orders", {})
    return rec


def get_user_smm_key(uid: int) -> str:
    """Для ADMIN_ID берём ключ из Variables, для остальных — из users_data.json."""
    if uid == ADMIN_ID and TWIBOOST_API_KEY:
        return TWIBOOST_API_KEY
    rec = get_user_record(uid)
    return (rec.get("smm_api_key") or "").strip()


def get_user_smm(uid: int) -> "TwiBoostAPI | None":
    key = get_user_smm_key(uid)
    if not key:
        return None
    return TwiBoostAPI(key)


def get_user_fp(uid: int) -> "DirectFunPay | None":
    rec = get_user_record(uid)
    gkey = (rec.get("golden_key") or "").strip()
    if not gkey:
        fp_clients.pop(uid, None)
        return None
    client = fp_clients.get(uid)
    if client is None or client.golden_key != gkey:
        client = DirectFunPay(gkey)
        fp_clients[uid] = client
    return client


def get_user_pending(uid: int) -> dict[int, dict]:
    return pending_link_chats.setdefault(uid, {})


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

    def get_order_status(self, order_id: int | str) -> dict:
        return self._post({
            "action": "status",
            "order": int(order_id),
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
        self._lot_title_cache: dict[str, tuple[float, list[str]]] = {}

    def get_lot_titles(self, lot_id: str, fresh: bool = False) -> list[str]:
        lid = str(lot_id).strip()
        if not lid.isdigit():
            return []

        now_ts = time.time()
        hit = self._lot_title_cache.get(lid)
        if not fresh and hit and (now_ts - hit[0] < 900):
            return hit[1]

        titles: list[str] = []
        url = f"https://funpay.com/lots/offer?id={lid}"
        try:
            r = self.session.get(url, timeout=15)
            if r.status_code == 200:
                soup = BeautifulSoup(r.text, "html.parser")
                for sel in [".param-item h5", ".offer-header h1", "h1.page-header", "h1"]:
                    for el in soup.select(sel):
                        t = el.get_text(" ", strip=True)
                        if t and len(t) >= 3 and t not in titles:
                            titles.append(t)
                og = soup.select_one('meta[property="og:title"]')
                if og and og.get("content"):
                    og_t = og["content"].split("/")[0].split("—")[0].strip()
                    if og_t and len(og_t) >= 3 and og_t not in titles:
                        titles.append(og_t)
                for p in soup.select(".param-item"):
                    h = p.select_one("h5")
                    v = p.select_one("div")
                    if h and v and ("описание" in h.get_text(strip=True).lower() or "summary" in h.get_text(strip=True).lower()):
                        vt = v.get_text(" ", strip=True)
                        if vt and len(vt) >= 3 and vt not in titles:
                            titles.insert(0, vt)
                logging.info(f"[LOT_TITLES] {lid} → {titles[:3]}")
            else:
                logging.warning(f"[LOT_TITLES] {lid}: статус {r.status_code} на {url}")
        except Exception as e:
            logging.error(f"[LOT_TITLES] {lid}: ошибка {e}")

        if titles or not hit:
            self._lot_title_cache[lid] = (now_ts, titles)
        return titles if titles else (hit[1] if hit else [])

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

    def get_chats(self, limit: int = 25) -> list[dict]:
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

    def get_orders_raw(self, limit: int = 15, only_paid: bool = True) -> list[dict]:
        r = self.session.get("https://funpay.com/orders/trade", timeout=15)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")

        orders = []
        for row in soup.select("a.tc-item")[:limit]:
            status_el = row.select_one(".tc-status")
            status_text = (status_el.get_text(strip=True) if status_el else "").lower()
            if only_paid and ("оплачен" not in status_text and "paid" not in status_text):
                continue

            order_el = row.select_one(".tc-order")
            order_id = order_el.get_text(strip=True).lstrip("#") if order_el else ""
            if not order_id:
                continue

            desc_el = row.select_one(".order-desc")
            desc_text = desc_el.get_text(" ", strip=True) if desc_el else ""

            buyer_el = row.select_one(".media-user-name")
            buyer_name = buyer_el.get_text(strip=True) if buyer_el else ""

            href = row.get("href") or ""
            orders.append({
                "order_id": order_id,
                "desc": desc_text,
                "buyer": buyer_name,
                "href": href,
                "status": status_text,
            })
        return orders

    def get_paid_orders(self, limit: int = 15) -> list[dict]:
        return self.get_orders_raw(limit=limit, only_paid=True)

    def find_chat_id_by_buyer(self, buyer_name: str) -> int | None:
        if not buyer_name:
            return None
        for c in self.get_chats(limit=30):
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


# ---------- Поиск совпадения лота ----------
def normalize_text(s: str) -> str:
    return re.sub(r"[^a-zа-я0-9]+", " ", (s or "").lower()).strip()


def match_lot(uid: int, fp: DirectFunPay, lot_id: str | None, desc: str) -> tuple[str | None, str]:
    rec = get_user_record(uid)
    lots = rec["smm_cfg"].get("lots") or {}
    if lot_id and lot_id in lots:
        return lot_id, "по ID"

    desc_low = (desc or "").lower()
    desc_norm = normalize_text(desc)
    desc_words = set(desc_norm.split())

    for lid, info in lots.items():
        if lid in desc_low:
            return lid, "ID в описании"

        candidates: list[tuple[str, str]] = []
        for fetched_t in fp.get_lot_titles(lid):
            candidates.append((fetched_t, "по странице лота"))
        manual_t = (info.get("title") or "").strip()
        if manual_t:
            candidates.append((manual_t, "по названию"))

        for title, src_label in candidates:
            title_norm = normalize_text(title)
            if not title_norm:
                continue

            if len(title_norm) >= 3 and desc_norm.startswith(title_norm):
                return lid, f"{src_label} (начало: {title[:35]})"

            if len(title_norm) >= 4 and title_norm in desc_norm:
                return lid, f"{src_label} ({title[:35]})"

            title_words = [w for w in title_norm.split() if len(w) >= 2 or w.isdigit()]
            if title_words:
                matched = sum(1 for w in title_words if w in desc_words)
                if matched / len(title_words) >= 0.7:
                    return lid, f"{src_label} (слова {matched}/{len(title_words)})"

    return None, ""


# ---------- Клавиатуры ----------
def get_main_keyboard(uid: int) -> InlineKeyboardMarkup:
    rows = []
    if WEBAPP_URL:
        sep = "&" if "?" in WEBAPP_URL else "?"
        rows.append([
            InlineKeyboardButton(
                text="📱 Открыть чаты (Mini App)",
                web_app=WebAppInfo(url=f"{WEBAPP_URL}{sep}uid={uid}"),
            )
        ])
    rows.append([InlineKeyboardButton(text="📈 Auto SMM", callback_data="smm_menu")])
    rows.append([InlineKeyboardButton(text="💰 Проверить баланс", callback_data="check_balance")])
    rows.append([InlineKeyboardButton(text="📡 Статус FunPay", callback_data="check_status")])
    rows.append([InlineKeyboardButton(text="🔑 Сменить GOLDEN_KEY", callback_data="change_key")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_smm_keyboard(uid: int) -> InlineKeyboardMarkup:
    cfg = get_user_record(uid)["smm_cfg"]
    toggle_text = "🔴 Выключить Auto SMM" if cfg["enabled"] else "🟢 Включить Auto SMM"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=toggle_text, callback_data="smm_toggle")],
        [InlineKeyboardButton(text="🧪 Тест / Отладка заказов", callback_data="smm_debug")],
        [InlineKeyboardButton(text="🔄 Проверить старые заказы", callback_data="smm_scan_now")],
        [InlineKeyboardButton(text="💰 Баланс сервиса", callback_data="smm_balance")],
        [InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back_main")],
    ])


def format_smm_text(uid: int) -> str:
    rec = get_user_record(uid)
    cfg = rec["smm_cfg"]
    state = "🟢 ВКЛЮЧЁН" if cfg["enabled"] else "🔴 ВЫКЛЮЧЕН"
    ukey = get_user_smm_key(uid)
    if uid == ADMIN_ID and TWIBOOST_API_KEY:
        key_ok = "✅ задан (из Variables админа)"
    elif ukey:
        key_ok = "✅ задан (твой личный)"
    else:
        key_ok = "❌ не задан"
    lots = cfg.get("lots") or {}
    pending_cnt = len(get_user_pending(uid))
    active_cnt = len(rec.get("active_orders") or {})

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
        lots_block = "<i>Пока не добавлен ни один лот.</i>"

    return (
        f"📈 <b>Auto SMM</b>\n\n"
        f"Статус: <b>{state}</b>\n"
        f"API-ключ сервиса: {key_ok}\n"
        f"💾 Хранилище: <code>{USERS_PATH}</code>\n"
        f"Ожидают ссылку: <b>{pending_cnt}</b> | В работе: <b>{active_cnt}</b>\n\n"
        f"<b>Привязанные лоты:</b>\n{lots_block}\n\n"
        f"<b>Команды управления:</b>\n"
        f"• <code>/smm_lot_add LOT_ID SERVICE_ID QTY Название</code>\n"
        f"• <code>/smm_lot_del LOT_ID</code> — удалить лот\n"
        f"• <code>/smm_debug</code> — тест заказов\n"
        f"• <code>/set_key</code> — сменить GOLDEN_KEY\n"
        f"• <code>/del_key</code> — удалить GOLDEN_KEY"
    )


# ---------- Логика Auto SMM для конкретного пользователя ----------
STATUS_RU = {
    "pending": "В очереди",
    "in progress": "В процессе",
    "processing": "Обрабатывается",
    "completed": "Выполнен",
    "done": "Выполнен",
    "success": "Выполнен",
    "partial": "Частично выполнен",
    "canceled": "Отменён",
    "cancelled": "Отменён",
    "failed": "Ошибка",
    "error": "Ошибка",
}


def process_link_in_chat(uid: int, fp: DirectFunPay, chat_id: int, text: str, buyer_name: str, loop: asyncio.AbstractEventLoop):
    rec = get_user_record(uid)
    cfg = rec["smm_cfg"]
    user_smm = get_user_smm(uid)
    if not cfg["enabled"] or not user_smm:
        return
    pend = get_user_pending(uid)
    if chat_id not in pend:
        return

    urls = re.findall(r"https?://[^\s]+", text or "")
    if not urls:
        return

    url = urls[0].rstrip(".,;!?)")
    ctx = pend.pop(chat_id)
    dedup_key = f"{chat_id}:{ctx['order_id']}:{url}"
    if dedup_key in rec["processed_links"]:
        return

    buyer_name = ctx.get("buyer") or buyer_name or "друг"
    service_id = ctx["service_id"]
    qty = ctx["quantity"]

    try:
        order_res = user_smm.create_order(service_id=service_id, link=url, quantity=qty)
        api_id = order_res.get("order")
        if not api_id:
            return

        rec["processed_links"].append(dedup_key)
        rec["processed_links"] = rec["processed_links"][-1000:]
        rec["active_orders"][str(chat_id)] = {
            "order_id": ctx["order_id"],
            "lot_id": ctx["lot_id"],
            "api_order_id": int(api_id),
            "qty": int(qty),
            "buyer": buyer_name,
            "link": url,
            "created_at": time.time(),
        }
        save_users_db()

        reply_text = (
            cfg["started_template"]
            .replace("[namebuy]", buyer_name)
            .replace("{twi_id}", str(api_id))
            .replace("{qty}", str(qty))
        )
        fp.send_message(chat_id, reply_text)

        notify = (
            f"📈 <b>Auto SMM: заказ отправлен в работу!</b>\n"
            f"🆔 Номер заявки: <code>{api_id}</code>\n"
            f"🛒 FunPay заказ: <code>#{ctx['order_id']}</code> (лот <code>{ctx['lot_id']}</code>)\n"
            f"👤 Покупатель: <b>{buyer_name}</b> (<code>{chat_id}</code>)\n"
            f"🔧 Услуга: <code>{service_id}</code> | Кол-во: <code>{qty}</code>\n"
            f"🔗 {url}"
        )
        asyncio.run_coroutine_threadsafe(
            bot.send_message(uid, notify, parse_mode="HTML", disable_web_page_preview=True),
            loop,
        )
    except Exception as e:
        pend[chat_id] = ctx
        logging.error(f"[{uid}] Auto SMM error: {e}")
        asyncio.run_coroutine_threadsafe(
            bot.send_message(uid, f"⚠️ <b>Auto SMM ошибка</b> ({url}):\n<code>{e}</code>", parse_mode="HTML"),
            loop,
        )


def handle_chat_command(uid: int, fp: DirectFunPay, chat_id: int, text: str) -> bool:
    cmd = (text or "").strip().lower()
    if cmd in ("!помощь", "!help", "!команды"):
        fp.send_message(
            chat_id,
            "📌 Доступные команды:\n"
            "• !статус — проверить текущий статус и остаток по заказу\n"
            "• !прогресс — то же самое\n"
            "• !помощь — показать этот список",
        )
        return True

    if cmd not in ("!статус", "!status", "!прогресс", "!progress"):
        return False

    rec = get_user_record(uid)
    ao = rec["active_orders"].get(str(chat_id))
    if not ao:
        fp.send_message(chat_id, "ℹ️ Сейчас нет активных заказов в работе.")
        return True

    try:
        user_smm = get_user_smm(uid)
        if not user_smm:
            fp.send_message(chat_id, "⚠️ API-ключ сервиса не настроен.")
            return True
        st = user_smm.get_order_status(ao["api_order_id"])
        raw_status = str(st.get("status") or "").strip().lower()
        status_ru = STATUS_RU.get(raw_status, st.get("status") or "В обработке")
        remains = st.get("remains")
        remains_text = str(remains) if remains is not None and remains != "" else "—"
        start_count = st.get("start_count")
        start_text = str(start_count) if start_count is not None and start_count != "" else "—"

        fp.send_message(
            chat_id,
            f"📊 Статус заказа #{ao['order_id']}:\n"
            f"• Состояние: {status_ru}\n"
            f"• Заказано: {ao['qty']}\n"
            f"• Начальное значение: {start_text}\n"
            f"• Осталось: {remains_text}",
        )
    except Exception as e:
        logging.error(f"[{uid}] Ошибка проверки статуса для чата {chat_id}: {e}")
        fp.send_message(chat_id, "⚠️ Не удалось получить статус прямо сейчас, попробуйте чуть позже.")
    return True


def check_active_orders(uid: int, fp: DirectFunPay, loop: asyncio.AbstractEventLoop):
    rec = get_user_record(uid)
    cfg = rec["smm_cfg"]
    user_smm = get_user_smm(uid)
    if not cfg["enabled"] or not rec["active_orders"] or not user_smm:
        return

    changed = False
    for chat_key, ao in list(rec["active_orders"].items()):
        chat_id = int(chat_key)
        try:
            st = user_smm.get_order_status(ao["api_order_id"])
        except Exception as e:
            logging.error(f"[{uid}] Ошибка статуса заказа #{ao['order_id']}: {e}")
            continue

        raw_status = str(st.get("status") or "").strip().lower()
        remains = st.get("remains")
        remains_zero = (remains is not None and str(remains).strip() == "0")

        if raw_status in ("completed", "done", "success", "partial") or remains_zero:
            msg_text = (
                cfg.get("completed_template", DEFAULT_USER_SMM["completed_template"])
                .replace("[namebuy]", ao.get("buyer") or "друг")
                .replace("{order_id}", str(ao["order_id"]))
                .replace("{qty}", str(ao["qty"]))
            )
            try:
                fp.send_message(chat_id, msg_text)
            except Exception as e:
                logging.error(f"[{uid}] Не удалось отправить финал в чат {chat_id}: {e}")

            rec["active_orders"].pop(chat_key, None)
            changed = True
            asyncio.run_coroutine_threadsafe(
                bot.send_message(
                    uid,
                    f"✅ <b>Заказ #{ao['order_id']} выполнен!</b>\n"
                    f"👤 Покупатель: <b>{ao.get('buyer')}</b> (<code>{chat_id}</code>)\n"
                    f"🆔 Заявка: <code>{ao['api_order_id']}</code> | Статус: <b>{STATUS_RU.get(raw_status, raw_status)}</b>\n"
                    f"📩 Покупателю отправлена просьба подтвердить заказ и оставить отзыв.",
                    parse_mode="HTML",
                ),
                loop,
            )
        elif raw_status in ("canceled", "cancelled", "failed", "error"):
            fail_text = (
                cfg.get("failed_template", DEFAULT_USER_SMM["failed_template"])
                .replace("[namebuy]", ao.get("buyer") or "друг")
                .replace("{order_id}", str(ao["order_id"]))
            )
            try:
                fp.send_message(chat_id, fail_text)
            except Exception as e:
                logging.error(f"[{uid}] Не удалось отправить ошибку в чат {chat_id}: {e}")

            rec["active_orders"].pop(chat_key, None)
            changed = True
            asyncio.run_coroutine_threadsafe(
                bot.send_message(
                    uid,
                    f"❌ <b>Заказ #{ao['order_id']} отменён/ошибка!</b>\n"
                    f"👤 Покупатель: <b>{ao.get('buyer')}</b> (<code>{chat_id}</code>)\n"
                    f"🆔 Заявка: <code>{ao['api_order_id']}</code> | Статус: <b>{STATUS_RU.get(raw_status, raw_status)}</b>",
                    parse_mode="HTML",
                ),
                loop,
            )

    if changed:
        save_users_db()


def check_new_paid_orders(uid: int, fp: DirectFunPay, loop: asyncio.AbstractEventLoop):
    rec = get_user_record(uid)
    cfg = rec["smm_cfg"]
    if not cfg["enabled"] or not cfg.get("lots"):
        return

    try:
        orders = fp.get_paid_orders(limit=15)
    except Exception as e:
        logging.error(f"[{uid}] Ошибка чтения заказов FunPay: {e}")
        return

    lots = cfg["lots"]
    pend = get_user_pending(uid)
    for o in orders:
        oid = o["order_id"]
        if oid in rec["processed_orders"]:
            continue

        matched_lot_id, reason = match_lot(uid, fp, None, o["desc"])
        logging.info(f"[{uid}] Проверяю заказ #{oid} от {o['buyer']} | match={matched_lot_id} ({reason})")

        if not matched_lot_id:
            continue

        chat_id = fp.find_chat_id_by_buyer(o["buyer"])
        if not chat_id:
            logging.warning(f"[{uid}] Не найден chat_id для покупателя {o['buyer']} (заказ #{oid})")
            continue

        lot_info = lots[matched_lot_id]
        rec["processed_orders"].append(oid)
        rec["processed_orders"] = rec["processed_orders"][-1000:]
        save_users_db()
        pend[chat_id] = {
            "order_id": oid,
            "lot_id": matched_lot_id,
            "service_id": int(lot_info["service_id"]),
            "quantity": int(lot_info["quantity"]),
            "buyer": o["buyer"],
        }

        # Всегда просим ссылку заново для каждого нового заказа
        ask_text = (
            cfg["ask_link_template"]
            .replace("[namebuy]", o["buyer"] or "друг")
            .replace("{order_id}", oid)
        )
        try:
            fp.send_message(chat_id, ask_text)
            logging.info(f"[{uid}] Запрос ссылки отправлен в чат {chat_id} по заказу #{oid}")
            asyncio.run_coroutine_threadsafe(
                bot.send_message(
                    uid,
                    f"🛒 <b>Заказ по лоту {matched_lot_id}!</b> ({reason})\n"
                    f"🆔 Заказ: <code>#{oid}</code>\n"
                    f"👤 Покупатель: <b>{o['buyer']}</b> (<code>{chat_id}</code>)\n"
                    f"📩 Бот попросил у покупателя ссылку в чате.",
                    parse_mode="HTML",
                ),
                loop,
            )
        except Exception as e:
            logging.error(f"[{uid}] Ошибка отправки запроса ссылки: {e}")


def build_debug_report(uid: int) -> str:
    fp = get_user_fp(uid)
    if not fp:
        return "🔑 Сначала привяжи свой GOLDEN_KEY командой /set_key"

    lots = get_user_record(uid)["smm_cfg"].get("lots") or {}
    lines = [
        "🧪 <b>Проверка лотов по ID и заказов:</b>",
        f"💾 Хранилище: <code>{USERS_PATH}</code> (лотов: <b>{len(lots)}</b>)\n",
    ]

    if not lots:
        lines.append("⚠️ <b>У тебя ещё не добавлен ни один лот!</b>")
        lines.append("Добавь лот: <code>/smm_lot_add LOT_ID SERVICE_ID QTY Название</code>\n")
    else:
        lines.append("<b>1) Проверка лотов на FunPay (/lots/offer?id=...):</b>")
        for lid, info in lots.items():
            fetched = fp.get_lot_titles(lid, fresh=True)
            if fetched:
                lines.append(
                    f"  ✅ Лот <code>{lid}</code> НАЙДЕН\n"
                    f"     • На FunPay: <i>{fetched[0][:70]}</i>\n"
                    f"     • В боте: <i>{info.get('title')}</i> (service <code>{info['service_id']}</code>, qty <code>{info['quantity']}</code>)"
                )
            else:
                lines.append(
                    f"  ❌ Лот <code>{lid}</code> НЕ НАЙДЕН на FunPay (проверь ID лота)\n"
                    f"     • В боте: <i>{info.get('title')}</i>"
                )
        lines.append("")

    lines.append("<b>2) Последние заказы (/orders/trade):</b>")
    try:
        orders = fp.get_orders_raw(limit=5, only_paid=False)
    except Exception as e:
        lines.append(f"❌ Ошибка получения /orders/trade: <code>{e}</code>")
        return "\n".join(lines)

    if not orders:
        lines.append("<i>Активных или недавних заказов сейчас нет.</i>")
        return "\n".join(lines)

    for o in orders:
        matched_lot_id, reason = match_lot(uid, fp, None, o["desc"])
        if matched_lot_id:
            match_mark = f"✅ СОВПАЛ ({reason})"
            display_lot_id = matched_lot_id
        else:
            match_mark = "❌ не в списке"
            display_lot_id = "—"

        lines.append(
            f"• Заказ <code>#{o['order_id']}</code> | <b>{o['status']}</b>\n"
            f"  👤 Покупатель: <code>{o['buyer']}</code>\n"
            f"  🆔 lot_id: <code>{display_lot_id}</code> → {match_mark}\n"
            f"  📝 Описание: <i>{o['desc'][:80]}</i>\n"
        )
    return "\n".join(lines)


# ---------- Фоновый опрос всех пользователей ----------
def chat_watcher(loop: asyncio.AbstractEventLoop):
    last_seen: dict[tuple[int, int], str] = {}
    tick = 0
    while True:
        try:
            for uid_str in list(users_db.keys()):
                if not uid_str.isdigit():
                    continue
                uid = int(uid_str)
                fp = get_user_fp(uid)
                if not fp:
                    continue

                try:
                    if not fp.csrf_token:
                        fp.refresh_profile()
                        logging.info(f"[{uid}] Подключён к FunPay: {fp.username} ({fp.balance})")

                    chats = fp.get_chats(limit=15)
                    for c in chats:
                        cid = c["id"]
                        preview = c["last_msg"]
                        key = (uid, cid)
                        if key in last_seen and last_seen[key] != preview and preview:
                            text_to_tg = (
                                f"📩 <b>Новое сообщение на FunPay</b>\n"
                                f"👤 Чат: <b>{c['name']}</b>\n"
                                f"🆔 ChatID: <code>{cid}</code>\n\n"
                                f"{preview}"
                            )
                            kb = None
                            if WEBAPP_URL:
                                sep = "&" if "?" in WEBAPP_URL else "?"
                                kb = InlineKeyboardMarkup(inline_keyboard=[[
                                    InlineKeyboardButton(
                                        text="📱 Открыть в Mini App",
                                        web_app=WebAppInfo(url=f"{WEBAPP_URL}{sep}uid={uid}"),
                                    )
                                ]])
                            asyncio.run_coroutine_threadsafe(
                                bot.send_message(uid, text_to_tg, reply_markup=kb, parse_mode="HTML"),
                                loop,
                            )
                            if not handle_chat_command(uid, fp, cid, preview):
                                process_link_in_chat(uid, fp, cid, preview, c["name"], loop)
                        last_seen[key] = preview

                    if tick % 2 == 0:
                        check_new_paid_orders(uid, fp, loop)

                    if tick % 6 == 0:
                        check_active_orders(uid, fp, loop)
                except Exception as ue:
                    logging.error(f"[{uid}] Ошибка опроса аккаунта: {ue}")

            tick += 1
        except Exception as e:
            logging.error(f"Ошибка главного цикла опроса: {e}")

        time.sleep(10)


# ---------- Веб-сервер для Mini App ----------
def _resolve_api_uid(request: web.Request) -> int:
    q = request.query.get("uid") or ""
    if q.isdigit():
        return int(q)
    return ADMIN_ID


async def handle_index(request: web.Request):
    return web.FileResponse("index.html")


async def handle_health(request: web.Request):
    return web.json_response({"ok": True, "users": len(users_db)})


async def api_chats(request: web.Request):
    uid = _resolve_api_uid(request)
    fp = get_user_fp(uid)
    if not fp:
        return web.json_response({"ok": False, "error": "GOLDEN_KEY не задан"})
    try:
        chats = await asyncio.to_thread(fp.get_chats)
        return web.json_response({"ok": True, "chats": chats})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)})


async def api_chat_history(request: web.Request):
    uid = _resolve_api_uid(request)
    fp = get_user_fp(uid)
    if not fp:
        return web.json_response({"ok": False, "error": "GOLDEN_KEY не задан"})
    chat_id = int(request.match_info["chat_id"])
    try:
        data = await asyncio.to_thread(fp.get_chat_messages, chat_id)
        return web.json_response({"ok": True, **data})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)})


async def api_send_message(request: web.Request):
    uid = _resolve_api_uid(request)
    fp = get_user_fp(uid)
    if not fp:
        return web.json_response({"ok": False, "error": "GOLDEN_KEY не задан"})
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
    uid = _resolve_api_uid(request)
    fp = get_user_fp(uid)
    if not fp:
        return web.json_response({"ok": False, "error": "GOLDEN_KEY не задан"})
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
@dp.message(Command("start", "menu"))
async def cmd_start(message: Message):
    uid = message.from_user.id
    rec = get_user_record(uid)
    if not (rec.get("golden_key") or "").strip():
        awaiting_golden_key.add(uid)
        await message.answer(
            "🔑 <b>Привет! Для начала работы пришли свой <code>GOLDEN_KEY</code> от FunPay.</b>\n\n"
            "• Ключ сохраняется на сервере отдельно только для твоего Telegram-аккаунта.\n"
            "• После сохранения я сразу удалю твоё сообщение с ключом из чата.",
            parse_mode="HTML",
        )
        return

    awaiting_golden_key.discard(uid)
    await message.answer(
        "🤖 <b>Помощник FunPay готов к работе!</b>\nВыбери действие:",
        reply_markup=get_main_keyboard(uid),
        parse_mode="HTML",
    )


@dp.message(Command("set_key"))
async def cmd_set_key(message: Message):
    uid = message.from_user.id
    awaiting_golden_key.add(uid)
    await message.answer(
        "🔑 Пришли новый <b>GOLDEN_KEY</b> от своего аккаунта FunPay.\n"
        "После проверки сообщение с ключом будет удалено.",
        parse_mode="HTML",
    )


@dp.message(Command("del_key"))
async def cmd_del_key(message: Message):
    uid = message.from_user.id
    rec = get_user_record(uid)
    rec["golden_key"] = ""
    rec["smm_cfg"]["enabled"] = False
    fp_clients.pop(uid, None)
    awaiting_golden_key.discard(uid)
    save_users_db()
    await message.answer(
        "🗑 Твой <b>GOLDEN_KEY</b> удалён из хранилища, мониторинг остановлен.\n"
        "Чтобы снова подключить аккаунт, нажми /start или /set_key.",
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "change_key")
async def cb_change_key(callback: CallbackQuery):
    uid = callback.from_user.id
    await callback.answer()
    awaiting_golden_key.add(uid)
    await callback.message.answer(
        "🔑 Пришли новый <b>GOLDEN_KEY</b> от своего аккаунта FunPay.\n"
        "После проверки сообщение с ключом будет удалено.",
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "back_main")
async def cb_back_main(callback: CallbackQuery):
    uid = callback.from_user.id
    await callback.answer()
    await callback.message.edit_text(
        "🤖 <b>Помощник FunPay готов к работе!</b>\nВыбери действие:",
        reply_markup=get_main_keyboard(uid),
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "smm_menu")
async def cb_smm_menu(callback: CallbackQuery):
    uid = callback.from_user.id
    await callback.answer()
    if not get_user_smm_key(uid):
        awaiting_smm_key.add(uid)
        await callback.message.answer(
            "🔑 <b>Для работы Auto SMM пришли свой личный API-ключ от сервиса.</b>\n\n"
            "• Ключ сохраняется отдельно только для твоего аккаунта.\n"
            "• После проверки я сразу удалю твоё сообщение с ключом.",
            parse_mode="HTML",
        )
        return
    await callback.message.edit_text(
        format_smm_text(uid),
        reply_markup=get_smm_keyboard(uid),
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "smm_toggle")
async def cb_smm_toggle(callback: CallbackQuery):
    uid = callback.from_user.id
    fp = get_user_fp(uid)
    if not fp:
        await callback.answer("Сначала привяжи GOLDEN_KEY!", show_alert=True)
        return

    cfg = get_user_record(uid)["smm_cfg"]
    cfg["enabled"] = not cfg["enabled"]
    save_users_db()
    if cfg["enabled"]:
        await callback.answer("Auto SMM включён! Проверяю текущие заказы...")
        loop = asyncio.get_running_loop()
        threading.Thread(target=check_new_paid_orders, args=(uid, fp, loop), daemon=True).start()
    else:
        await callback.answer("Auto SMM выключен")
    await callback.message.edit_text(
        format_smm_text(uid),
        reply_markup=get_smm_keyboard(uid),
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "smm_debug")
async def cb_smm_debug(callback: CallbackQuery):
    uid = callback.from_user.id
    await callback.answer("Собираю отчёт по заказам...")
    report = await asyncio.to_thread(build_debug_report, uid)
    await callback.message.answer(report, parse_mode="HTML")


@dp.message(Command("smm_debug"))
async def cmd_smm_debug(message: Message):
    uid = message.from_user.id
    await message.reply("⏳ Проверяю заказы на FunPay...")
    report = await asyncio.to_thread(build_debug_report, uid)
    await message.reply(report, parse_mode="HTML")


@dp.callback_query(F.data == "smm_scan_now")
async def cb_smm_scan_now(callback: CallbackQuery):
    uid = callback.from_user.id
    fp = get_user_fp(uid)
    cfg = get_user_record(uid)["smm_cfg"]
    if not fp:
        await callback.answer("Сначала привяжи GOLDEN_KEY!", show_alert=True)
        return
    if not cfg["enabled"]:
        await callback.answer("Сначала включи Auto SMM!", show_alert=True)
        return
    await callback.answer("Проверяю оплаченные заказы...")
    loop = asyncio.get_running_loop()
    threading.Thread(target=check_new_paid_orders, args=(uid, fp, loop), daemon=True).start()


@dp.callback_query(F.data == "smm_balance")
async def cb_smm_balance(callback: CallbackQuery):
    uid = callback.from_user.id
    user_smm = get_user_smm(uid)
    if not user_smm:
        await callback.answer("Сначала задай свой API-ключ!", show_alert=True)
        return
    await callback.answer("Проверяю баланс...")
    try:
        res = await asyncio.to_thread(user_smm.get_balance)
        bal = res.get("balance", "?")
        cur = res.get("currency", "")
        await callback.message.answer(f"💰 <b>Баланс сервиса:</b> {bal} {cur}", parse_mode="HTML")
    except Exception as e:
        await callback.message.answer(f"❌ Ошибка проверки баланса: <code>{e}</code>", parse_mode="HTML")


@dp.message(Command("smm_lot_add"))
async def cmd_smm_lot_add(message: Message):
    uid = message.from_user.id
    parts = (message.text or "").split(maxsplit=4)
    if len(parts) < 4 or not parts[1].isdigit() or not parts[2].isdigit() or not parts[3].isdigit():
        await message.reply(
            "Использование:\n<code>/smm_lot_add LOT_ID SERVICE_ID QTY Название</code>\n"
            "Пример: <code>/smm_lot_add 87038503 5527 100 100 ПОДПИСЧИКОВ НА 1 ДЕНЬ</code>",
            parse_mode="HTML",
        )
        return
    lot_id = parts[1]
    service_id = int(parts[2])
    qty = int(parts[3])
    title = parts[4] if len(parts) >= 5 else f"Лот {lot_id}"

    rec = get_user_record(uid)
    rec["smm_cfg"].setdefault("lots", {})[lot_id] = {
        "service_id": service_id,
        "quantity": qty,
        "title": title,
    }
    save_users_db()
    await message.reply(
        f"✅ Лот <code>{lot_id}</code> ({title}) привязан лично к твоему аккаунту!\n"
        f"🔧 service_id: <code>{service_id}</code> | qty: <code>{qty}</code>",
        parse_mode="HTML",
    )


@dp.message(Command("smm_lot_del"))
async def cmd_smm_lot_del(message: Message):
    uid = message.from_user.id
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.reply("Использование: <code>/smm_lot_del LOT_ID</code>", parse_mode="HTML")
        return
    lot_id = parts[1]
    lots = get_user_record(uid)["smm_cfg"].get("lots", {})
    if lot_id in lots:
        del lots[lot_id]
        save_users_db()
        await message.reply(f"🗑 Лот <code>{lot_id}</code> удалён.", parse_mode="HTML")
    else:
        await message.reply(f"Лот <code>{lot_id}</code> не найден в списке.", parse_mode="HTML")


@dp.callback_query(F.data == "check_balance")
async def cb_balance(callback: CallbackQuery):
    uid = callback.from_user.id
    fp = get_user_fp(uid)
    if not fp:
        await callback.answer("Сначала привяжи GOLDEN_KEY!", show_alert=True)
        return
    await callback.answer("Обновляю баланс...")
    try:
        await asyncio.to_thread(fp.refresh_profile)
        await callback.message.answer(
            f"💰 <b>Баланс FunPay:</b> {fp.balance}\n👤 Аккаунт: <b>{fp.username}</b>",
            reply_markup=get_main_keyboard(uid),
            parse_mode="HTML",
        )
    except Exception as e:
        await callback.message.answer(f"❌ Ошибка баланса: <code>{e}</code>", parse_mode="HTML")


@dp.callback_query(F.data == "check_status")
async def cb_status(callback: CallbackQuery):
    uid = callback.from_user.id
    fp = get_user_fp(uid)
    rec = get_user_record(uid)
    await callback.answer()
    if fp and fp.username:
        text = (
            f"✅ <b>Статус:</b> Подключён\n"
            f"👤 Ник: <b>{fp.username}</b>\n"
            f"💰 Баланс: <b>{fp.balance}</b>\n"
            f"📈 Auto SMM: {'🟢 Вкл' if rec['smm_cfg']['enabled'] else '🔴 Выкл'} "
            f"(лотов: {len(rec['smm_cfg'].get('lots', {}))})\n"
            f"💾 Volume: <code>{USERS_PATH}</code>"
        )
    elif fp:
        text = "⏳ Ключ сохранён, выполняется подключение к FunPay..."
    else:
        text = "❌ <b>Статус:</b> GOLDEN_KEY не привязан. Нажми /start или /set_key."
    await callback.message.answer(text, reply_markup=get_main_keyboard(uid), parse_mode="HTML")


@dp.message(F.reply_to_message)
async def reply_to_funpay(message: Message):
    uid = message.from_user.id
    match = re.search(r"ChatID:\s*(\d+)", message.reply_to_message.text or "")
    if not match:
        return
    fp = get_user_fp(uid)
    if not fp:
        await message.reply("🔑 Сначала привяжи свой GOLDEN_KEY через /start.")
        return
    chat_id = int(match.group(1))
    try:
        await asyncio.to_thread(fp.send_message, chat_id, message.text)
        await message.reply("✅ Отправлено на FunPay!")
    except Exception as e:
        await message.reply(f"❌ Ошибка отправки: {e}")


@dp.message(F.text)
async def handle_golden_key_input(message: Message):
    uid = message.from_user.id
    text = (message.text or "").strip()
    if text.startswith("/"):
        return

    rec = get_user_record(uid)

    # Если бот ждёт личный API-ключ для Auto SMM
    if uid in awaiting_smm_key:
        try:
            await message.delete()
        except Exception:
            pass

        api_key = text.strip()
        if len(api_key) < 10 or " " in api_key:
            await message.answer("⚠️ Пришли валидный API-ключ одной строкой без пробелов.")
            return

        status_msg = await message.answer("⏳ Проверяю API-ключ...")
        try:
            test_api = TwiBoostAPI(api_key)
            res = await asyncio.to_thread(test_api.get_balance)
            bal = res.get("balance", "?")
            cur = res.get("currency", "")
        except Exception as e:
            await status_msg.edit_text(
                f"❌ Неверный API-ключ или ошибка сервиса:\n<code>{e}</code>\n\n"
                "Попробуй прислать другой ключ.",
                parse_mode="HTML",
            )
            return

        rec["smm_api_key"] = api_key
        awaiting_smm_key.discard(uid)
        save_users_db()
        await status_msg.edit_text(
            f"✅ <b>API-ключ сохранён!</b>\n💰 Баланс: <b>{bal} {cur}</b>",
            reply_markup=get_smm_keyboard(uid),
            parse_mode="HTML",
        )
        return
    if uid not in awaiting_golden_key and (rec.get("golden_key") or "").strip():
        return

    # Удаляем сообщение с ключом из чата для безопасности
    try:
        await message.delete()
    except Exception:
        pass

    candidate_key = text.replace("golden_key=", "").strip()
    if len(candidate_key) < 20 or " " in candidate_key:
        await message.answer(
            "⚠️ Похоже, это не валидный <code>GOLDEN_KEY</code>.\n"
            "Пришли ключ одной строкой без пробелов.",
            parse_mode="HTML",
        )
        return

    status_msg = await message.answer("⏳ Проверяю GOLDEN_KEY на FunPay...")
    try:
        test_fp = DirectFunPay(candidate_key)
        await asyncio.to_thread(test_fp.refresh_profile)
    except Exception as e:
        await status_msg.edit_text(
            f"❌ Не удалось войти с этим GOLDEN_KEY:\n<code>{e}</code>\n\n"
            "Попробуй прислать другой ключ.",
            parse_mode="HTML",
        )
        return

    rec["golden_key"] = candidate_key
    fp_clients[uid] = test_fp
    awaiting_golden_key.discard(uid)
    save_users_db()

    await status_msg.edit_text(
        f"✅ <b>GOLDEN_KEY сохранён!</b>\n"
        f"👤 Аккаунт: <b>{test_fp.username}</b>\n"
        f"💰 Баланс: <b>{test_fp.balance}</b>\n\n"
        f"Теперь бот работает именно с твоим аккаунтом FunPay.",
        reply_markup=get_main_keyboard(uid),
        parse_mode="HTML",
    )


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

    logging.info("Telegram-бот запущен (мультиюзерный режим, хранение GOLDEN_KEY в Volume)!")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
