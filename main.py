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
ADMIN_ID = int(os.getenv("ADMIN_ID"))
GOLDEN_KEY = (os.getenv("GOLDEN_KEY") or "").strip()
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

CONFIG_PATH = pathlib.Path(os.getenv("CONFIG_PATH", str(DATA_DIR / "autosmm_config.json")))
STATE_PATH = pathlib.Path(os.getenv("STATE_PATH", str(DATA_DIR / "autosmm_state.json")))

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


def load_smm_config() -> dict:
    if CONFIG_PATH.exists():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            cfg = DEFAULT_SMM_CONFIG.copy()
            cfg.update(data)
            if not isinstance(cfg.get("lots"), dict):
                cfg["lots"] = {}
            logging.info(f"Загружен конфиг Auto SMM из {CONFIG_PATH} (лотов: {len(cfg['lots'])})")
            return cfg
        except Exception as e:
            logging.error(f"Ошибка чтения конфига Auto SMM: {e}")
    return DEFAULT_SMM_CONFIG.copy()


def save_smm_config(cfg: dict):
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        logging.info(f"Конфиг Auto SMM сохранён в {CONFIG_PATH}")
    except Exception as e:
        logging.error(f"Ошибка сохранения конфига Auto SMM: {e}")


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            active_raw = data.get("active_orders", {})
            active_orders_loaded = {int(k): v for k, v in active_raw.items() if str(k).isdigit()}
            return {
                "processed_orders": set(data.get("processed_orders", [])),
                "processed_links": set(data.get("processed_links", [])),
                "active_orders": active_orders_loaded,
            }
        except Exception as e:
            logging.error(f"Ошибка чтения state: {e}")
    return {"processed_orders": set(), "processed_links": set(), "active_orders": {}}


def save_state():
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        STATE_PATH.write_text(
            json.dumps(
                {
                    "processed_orders": list(processed_orders)[-1000:],
                    "processed_links": list(processed_links)[-1000:],
                    "active_orders": {str(k): v for k, v in active_orders.items()},
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    except Exception as e:
        logging.error(f"Ошибка сохранения state: {e}")


smm_cfg = load_smm_config()
_state = load_state()
processed_orders: set[str] = _state["processed_orders"]
processed_links: set[str] = _state["processed_links"]
active_orders: dict[int, dict] = _state["active_orders"]
pending_link_chats: dict[int, dict] = {}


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
        """
        Подтягивает название лота с его публичной страницы:
        https://funpay.com/lots/offer?id={lot_id}
        Кэширует на 15 минут, чтобы не дёргать FunPay на каждый заказ.
        """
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
                # 1) Главный заголовок на странице лота
                for sel in [".param-item h5", ".offer-header h1", "h1.page-header", "h1"]:
                    for el in soup.select(sel):
                        t = el.get_text(" ", strip=True)
                        if t and len(t) >= 3 and t not in titles:
                            titles.append(t)
                # 2) meta og:title (обычно содержит точное название лота)
                og = soup.select_one('meta[property="og:title"]')
                if og and og.get("content"):
                    og_t = og["content"].split("/")[0].split("—")[0].strip()
                    if og_t and len(og_t) >= 3 and og_t not in titles:
                        titles.append(og_t)
                # 3) краткое описание лота (param-item с заголовком "Краткое описание")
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
        """Парсит заказы на /orders/trade."""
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

    def get_order_lot_id(self, order_href: str, order_id: str = "") -> str | None:
        """
        Заходит на страницу заказа и достаёт цифровой ID лота.
        Также пишет ПОДРОБНУЮ причину в консоль, если lot_id не найден.
        """
        if not order_href:
            logging.warning(f"[DEBUG LOT_ID] #{order_id}: пустой order_href")
            return None

        url = order_href if order_href.startswith("http") else f"https://funpay.com{order_href}"
        try:
            r = self.session.get(url, timeout=15)
            r.raise_for_status()
            html = r.text

            patterns = [
                ("lots/offer?id=", r"lots/offer\?id=(\d+)"),
                ("chips/offer?id=", r"chips/offer\?id=(\d+)"),
                ("offerEdit?node=&offer=", r"lots/offerEdit\?node=\d+&offer=(\d+)"),
                ("offerEdit?offer=", r"lots/offerEdit\?offer=(\d+)"),
                ("offer=", r"offer=(\d+)"),
                ("data-offer=", r'data-offer=["\']?(\d+)'),
                ('"offer_id":', r'"offer_id"\s*:\s*"?(\d+)'),
                ("offer_id=", r"offer_id=(\d+)"),
            ]
            for name, pat in patterns:
                m = re.search(pat, html)
                if m:
                    logging.info(f"[DEBUG LOT_ID] #{order_id}: НАЙДЕН {m.group(1)} по паттерну '{name}'")
                    return m.group(1)

            soup = BeautifulSoup(html, "html.parser")
            offer_links = []
            for a in soup.select("a[href]"):
                href = a.get("href") or ""
                if "offer" in href or "lot" in href:
                    offer_links.append(href)
                    if "id=" in href:
                        m = re.search(r"id=(\d+)", href)
                        if m:
                            logging.info(f"[DEBUG LOT_ID] #{order_id}: НАЙДЕН {m.group(1)} в ссылке {href}")
                            return m.group(1)

            # Если не нашли — печатаем диагностику в консоль Railway
            logging.warning(
                f"[DEBUG LOT_ID] #{order_id}: НЕ НАЙДЕН на {url} "
                f"(status={r.status_code}, len={len(html)}, final_url={r.url})"
            )
            if offer_links:
                logging.warning(f"[DEBUG LOT_ID] #{order_id}: ссылки со словами offer/lot: {offer_links[:10]}")
                # На FunPay страница заказа часто содержит только раздел /lots/703/ без offer_id —
                # это нормально, сработает матчинг по началу/полному названию лота.
            else:
                logging.warning(f"[DEBUG LOT_ID] #{order_id}: на странице заказа вообще нет ссылок со словами offer/lot.")

            # Проверяем, не редиректнуло ли на логин / капчу
            title_el = soup.find("title")
            page_title = title_el.get_text(strip=True) if title_el else "без title"
            logging.warning(f"[DEBUG LOT_ID] #{order_id}: <title> = '{page_title}'")

        except Exception as e:
            logging.error(f"[DEBUG LOT_ID] #{order_id}: ошибка запроса {url}: {e}")
        return None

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


fp = DirectFunPay(GOLDEN_KEY)


# ---------- Поиск совпадения лота ----------
def normalize_text(s: str) -> str:
    return re.sub(r"[^a-zа-я0-9]+", " ", (s or "").lower()).strip()


def match_lot(lot_id: str | None, desc: str) -> tuple[str | None, str]:
    """
    Возвращает (matched_lot_id, причина совпадения).
    Приоритет:
    1) Точный lot_id (если FunPay вернул offer_id на странице заказа)
    2) Авто-сверка по реальному названию лота, подтянутому с /lots/offer?id={lot_id}
    3) Сверка по вручную заданному title (начало / вхождение / >= 70% слов)
    """
    lots = smm_cfg.get("lots") or {}
    if lot_id and lot_id in lots:
        return lot_id, "по ID"

    desc_low = (desc or "").lower()
    desc_norm = normalize_text(desc)
    desc_words = set(desc_norm.split())

    for lid, info in lots.items():
        if lid in desc_low:
            return lid, "ID в описании"

        # Собираем кандидатов: сначала реальные названия со страницы лота, потом ручной title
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
def get_main_keyboard() -> InlineKeyboardMarkup:
    rows = []
    if WEBAPP_URL:
        rows.append([
            InlineKeyboardButton(
                text="📱 Открыть чаты (Mini App)",
                web_app=WebAppInfo(url=WEBAPP_URL),
            )
        ])
    rows.append([InlineKeyboardButton(text="📈 Auto SMM", callback_data="smm_menu")])
    rows.append([InlineKeyboardButton(text="💰 Проверить баланс", callback_data="check_balance")])
    rows.append([InlineKeyboardButton(text="📡 Статус FunPay", callback_data="check_status")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_smm_keyboard() -> InlineKeyboardMarkup:
    toggle_text = "🔴 Выключить Auto SMM" if smm_cfg["enabled"] else "🟢 Включить Auto SMM"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=toggle_text, callback_data="smm_toggle")],
        [InlineKeyboardButton(text="🧪 Тест / Отладка заказов", callback_data="smm_debug")],
        [InlineKeyboardButton(text="🔄 Проверить старые заказы", callback_data="smm_scan_now")],
        [InlineKeyboardButton(text="💰 Баланс сервиса", callback_data="smm_balance")],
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
        lots_block = "<i>Пока не добавлен ни один лот.</i>"

    return (
        f"📈 <b>Auto SMM</b>\n\n"
        f"Статус: <b>{state}</b>\n"
        f"API-ключ: {key_ok}\n"
        f"💾 Хранилище: <code>{CONFIG_PATH}</code>\n"
        f"Ожидают ссылку: <b>{len(pending_link_chats)}</b> чат(ов)\n\n"
        f"<b>Привязанные лоты:</b>\n{lots_block}\n\n"
        f"<b>Команды управления:</b>\n"
        f"• <code>/smm_lot_add LOT_ID SERVICE_ID QTY Название</code>\n"
        f"• <code>/smm_lot_del LOT_ID</code> — удалить лот\n"
        f"• <code>/smm_debug</code> — показать все заказы и их lot_id\n"
        f"• <code>/smm_test_lot LOT_ID</code> — тест без покупки\n"
        f"• <code>/smm_add https://... SERVICE_ID QTY</code> — ручной заказ"
    )


# ---------- Логика Auto SMM по заказам и сообщениям ----------
def process_link_in_chat(chat_id: int, text: str, buyer_name: str, loop: asyncio.AbstractEventLoop):
    if not smm_cfg["enabled"] or not TWIBOOST_API_KEY:
        return
    if chat_id not in pending_link_chats:
        return

    urls = re.findall(r"https?://[^\s]+", text or "")
    if not urls:
        return

    url = urls[0].rstrip(".,;!?)")
    ctx = pending_link_chats.pop(chat_id)
    dedup_key = f"{chat_id}:{ctx['order_id']}:{url}"
    if dedup_key in processed_links:
        return

    buyer_name = ctx.get("buyer") or buyer_name or "друг"
    service_id = ctx["service_id"]
    qty = ctx["quantity"]

    try:
        order_res = smm.create_order(service_id=service_id, link=url, quantity=qty)
        twi_id = order_res.get("order")
        if not twi_id:
            return

        processed_links.add(dedup_key)
        active_orders[chat_id] = {
            "order_id": ctx["order_id"],
            "lot_id": ctx["lot_id"],
            "api_order_id": int(twi_id),
            "qty": int(qty),
            "buyer": buyer_name,
            "link": url,
            "created_at": time.time(),
        }
        save_state()

        reply_text = (
            smm_cfg["started_template"]
            .replace("[namebuy]", buyer_name)
            .replace("{twi_id}", str(twi_id))
            .replace("{qty}", str(qty))
        )
        fp.send_message(chat_id, reply_text)

        notify = (
            f"📈 <b>Auto SMM: заказ отправлен в работу!</b>\n"
            f"🆔 Номер заявки: <code>{twi_id}</code>\n"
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
        pending_link_chats[chat_id] = ctx
        logging.error(f"Auto SMM error: {e}")
        asyncio.run_coroutine_threadsafe(
            bot.send_message(ADMIN_ID, f"⚠️ <b>Auto SMM ошибка</b> ({url}):\n<code>{e}</code>", parse_mode="HTML"),
            loop,
        )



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


def handle_chat_command(chat_id: int, text: str) -> bool:
    """Обрабатывает команды покупателя в чате FunPay (!статус, !прогресс, !помощь)."""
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

    ao = active_orders.get(chat_id)
    if not ao:
        fp.send_message(chat_id, "ℹ️ Сейчас нет активных заказов в работе.")
        return True

    try:
        st = smm.get_order_status(ao["api_order_id"])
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
        logging.error(f"Ошибка проверки статуса для чата {chat_id}: {e}")
        fp.send_message(chat_id, "⚠️ Не удалось получить статус прямо сейчас, попробуйте чуть позже.")
    return True


def check_active_orders(loop: asyncio.AbstractEventLoop):
    """Фоново проверяет выполнение активных заказов и шлёт финальное сообщение."""
    if not smm_cfg["enabled"] or not active_orders:
        return

    changed = False
    for chat_id, ao in list(active_orders.items()):
        try:
            st = smm.get_order_status(ao["api_order_id"])
        except Exception as e:
            logging.error(f"Ошибка статуса заказа #{ao['order_id']}: {e}")
            continue

        raw_status = str(st.get("status") or "").strip().lower()
        remains = st.get("remains")
        remains_zero = (remains is not None and str(remains).strip() == "0")

        if raw_status in ("completed", "done", "success", "partial") or remains_zero:
            msg_text = (
                smm_cfg.get("completed_template", DEFAULT_SMM_CONFIG["completed_template"])
                .replace("[namebuy]", ao.get("buyer") or "друг")
                .replace("{order_id}", str(ao["order_id"]))
                .replace("{qty}", str(ao["qty"]))
            )
            try:
                fp.send_message(chat_id, msg_text)
            except Exception as e:
                logging.error(f"Не удалось отправить финал в чат {chat_id}: {e}")

            active_orders.pop(chat_id, None)
            changed = True
            asyncio.run_coroutine_threadsafe(
                bot.send_message(
                    ADMIN_ID,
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
                smm_cfg.get("failed_template", DEFAULT_SMM_CONFIG["failed_template"])
                .replace("[namebuy]", ao.get("buyer") or "друг")
                .replace("{order_id}", str(ao["order_id"]))
            )
            try:
                fp.send_message(chat_id, fail_text)
            except Exception as e:
                logging.error(f"Не удалось отправить ошибку в чат {chat_id}: {e}")

            active_orders.pop(chat_id, None)
            changed = True
            asyncio.run_coroutine_threadsafe(
                bot.send_message(
                    ADMIN_ID,
                    f"❌ <b>Заказ #{ao['order_id']} отменён/ошибка!</b>\n"
                    f"👤 Покупатель: <b>{ao.get('buyer')}</b> (<code>{chat_id}</code>)\n"
                    f"🆔 Заявка: <code>{ao['api_order_id']}</code> | Статус: <b>{STATUS_RU.get(raw_status, raw_status)}</b>",
                    parse_mode="HTML",
                ),
                loop,
            )

    if changed:
        save_state()


def check_new_paid_orders(loop: asyncio.AbstractEventLoop):
    if not smm_cfg["enabled"] or not smm_cfg.get("lots"):
        return

    try:
        orders = fp.get_paid_orders(limit=15)
    except Exception as e:
        logging.error(f"Ошибка чтения заказов FunPay: {e}")
        return

    lots = smm_cfg["lots"]
    for o in orders:
        oid = o["order_id"]
        if oid in processed_orders:
            continue

        matched_lot_id, reason = match_lot(None, o["desc"])
        logging.info(f"Проверяю заказ #{oid} от {o['buyer']} | match={matched_lot_id} ({reason})")

        if not matched_lot_id:
            continue

        chat_id = fp.find_chat_id_by_buyer(o["buyer"])
        if not chat_id:
            logging.warning(f"Не найден chat_id для покупателя {o['buyer']} (заказ #{oid})")
            continue

        lot_info = lots[matched_lot_id]
        processed_orders.add(oid)
        save_state()
        pending_link_chats[chat_id] = {
            "order_id": oid,
            "lot_id": matched_lot_id,
            "service_id": int(lot_info["service_id"]),
            "quantity": int(lot_info["quantity"]),
            "buyer": o["buyer"],
        }

        # Всегда просим ссылку заново для каждого нового заказа

        ask_text = (
            smm_cfg["ask_link_template"]
            .replace("[namebuy]", o["buyer"] or "друг")
            .replace("{order_id}", oid)
        )
        try:
            fp.send_message(chat_id, ask_text)
            logging.info(f"Запрос ссылки отправлен в чат {chat_id} по заказу #{oid}")
            asyncio.run_coroutine_threadsafe(
                bot.send_message(
                    ADMIN_ID,
                    f"🛒 <b>Заказ по лоту {matched_lot_id}!</b> ({reason})\n"
                    f"🆔 Заказ: <code>#{oid}</code>\n"
                    f"👤 Покупатель: <b>{o['buyer']}</b> (<code>{chat_id}</code>)\n"
                    f"📩 Бот попросил у покупателя ссылку в чате.",
                    parse_mode="HTML",
                ),
                loop,
            )
        except Exception as e:
            logging.error(f"Ошибка отправки запроса ссылки: {e}")


# ---------- Диагностика без покупок ----------
def build_debug_report() -> str:
    try:
        orders = fp.get_orders_raw(limit=5, only_paid=False)
    except Exception as e:
        return f"❌ Ошибка получения /orders/trade: <code>{e}</code>"

    if not orders:
        return "⚠️ На странице /orders/trade вообще не найдено заказов."

    lots = smm_cfg.get("lots") or {}
    lines = [
        "🧪 <b>Тест / Отладка последних заказов (/orders/trade):</b>",
        f"💾 Конфиг: <code>{CONFIG_PATH}</code> (лотов: <b>{len(lots)}</b>)\n",
    ]
    if lots:
        lines.append("<b>Твои лоты в конфиге:</b>")
        for lid, info in lots.items():
            lines.append(f"  • <code>{lid}</code> — <i>{info.get('title')}</i>")
        lines.append("")

    for o in orders:
        matched_lot_id, reason = match_lot(None, o["desc"])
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


# ---------- Фоновый опрос чатов и заказов ----------
def chat_watcher(loop: asyncio.AbstractEventLoop):
    last_seen: dict[int, str] = {}
    tick = 0
    while True:
        try:
            if not fp.csrf_token:
                fp.refresh_profile()
                logging.info(f"Подключён к FunPay: {fp.username} ({fp.balance})")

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
                    if not handle_chat_command(cid, preview):
                        process_link_in_chat(cid, preview, c["name"], loop)
                last_seen[cid] = preview

            if tick % 2 == 0:
                check_new_paid_orders(loop)

            if tick % 6 == 0:
                check_active_orders(loop)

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
    if smm_cfg["enabled"]:
        await callback.answer("Auto SMM включён! Проверяю текущие заказы...")
        loop = asyncio.get_running_loop()
        threading.Thread(target=check_new_paid_orders, args=(loop,), daemon=True).start()
    else:
        await callback.answer("Auto SMM выключен")
    await callback.message.edit_text(
        format_smm_text(),
        reply_markup=get_smm_keyboard(),
        parse_mode="HTML",
    )


@dp.callback_query(F.from_user.id == ADMIN_ID, F.data == "smm_debug")
async def cb_smm_debug(callback: CallbackQuery):
    await callback.answer("Собираю отчёт по заказам...")
    report = await asyncio.to_thread(build_debug_report)
    await callback.message.answer(report, parse_mode="HTML")


@dp.message(F.from_user.id == ADMIN_ID, Command("smm_debug"))
async def cmd_smm_debug(message: Message):
    await message.reply("⏳ Проверяю заказы на FunPay...")
    report = await asyncio.to_thread(build_debug_report)
    await message.reply(report, parse_mode="HTML")


@dp.message(F.from_user.id == ADMIN_ID, Command("smm_test_lot"))
async def cmd_smm_test_lot(message: Message):
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.reply("Использование: <code>/smm_test_lot LOT_ID</code>", parse_mode="HTML")
        return
    lot_id = parts[1]
    lots = smm_cfg.get("lots") or {}
    if lot_id not in lots:
        await message.reply(
            f"❌ Лот <code>{lot_id}</code> НЕ найден в списке Auto SMM.\n"
            f"Добавь его командой:\n<code>/smm_lot_add {lot_id} 5527 100 Название</code>",
            parse_mode="HTML",
        )
        return
    info = lots[lot_id]
    ask_preview = (
        smm_cfg["ask_link_template"]
        .replace("[namebuy]", "ТестовыйПокупатель")
        .replace("{order_id}", "TEST123")
    )
    await message.reply(
        f"✅ <b>Тест лота <code>{lot_id}</code> пройден!</b>\n"
        f"• Название: {info.get('title')}\n"
        f"• service_id: <code>{info['service_id']}</code>\n"
        f"• Кол-во: <code>{info['quantity']}</code>\n\n"
        f"<b>Вот что бот написал бы покупателю:</b>\n{ask_preview}",
        parse_mode="HTML",
    )


@dp.callback_query(F.from_user.id == ADMIN_ID, F.data == "smm_scan_now")
async def cb_smm_scan_now(callback: CallbackQuery):
    if not smm_cfg["enabled"]:
        await callback.answer("Сначала включи Auto SMM!", show_alert=True)
        return
    await callback.answer("Проверяю оплаченные заказы...")
    loop = asyncio.get_running_loop()
    threading.Thread(target=check_new_paid_orders, args=(loop,), daemon=True).start()


@dp.callback_query(F.from_user.id == ADMIN_ID, F.data == "smm_balance")
async def cb_smm_balance(callback: CallbackQuery):
    await callback.answer("Проверяю баланс...")
    try:
        res = await asyncio.to_thread(smm.get_balance)
        bal = res.get("balance", "?")
        cur = res.get("currency", "")
        await callback.message.answer(f"💰 <b>Баланс сервиса:</b> {bal} {cur}", parse_mode="HTML")
    except Exception as e:
        await callback.message.answer(f"❌ Ошибка проверки баланса: <code>{e}</code>", parse_mode="HTML")


@dp.message(F.from_user.id == ADMIN_ID, Command("smm_lot_add"))
async def cmd_smm_lot_add(message: Message):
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

    smm_cfg.setdefault("lots", {})[lot_id] = {
        "service_id": service_id,
        "quantity": qty,
        "title": title,
    }
    save_smm_config(smm_cfg)
    await message.reply(
        f"✅ Лот <code>{lot_id}</code> ({title}) привязан и сохранён в <code>{CONFIG_PATH}</code>!\n"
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
            f"(лотов: {len(smm_cfg.get('lots', {}))})\n"
            f"💾 Volume: <code>{CONFIG_PATH}</code>"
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
