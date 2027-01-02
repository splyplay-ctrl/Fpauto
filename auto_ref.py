import asyncio
import logging
import os
import pathlib
import random
import re
from typing import Optional

from telethon import TelegramClient
from telethon.errors import (
    FloodWaitError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    InviteRequestSentError,
    UserAlreadyParticipantError,
)
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import ImportChatInviteRequest
from telethon.tl.types import KeyboardButtonCallback, KeyboardButtonUrl

logger = logging.getLogger(__name__)

DATA_DIR = pathlib.Path(os.getenv("DATA_DIR", "/data"))
SESSIONS_DIR = DATA_DIR / "ref_sessions"
SESSIONS_DIR.mkdir(parents=True, exist_ok=True)

CHECK_KEYWORDS = (
    "проверить",
    "проверка",
    "продолжить",
    "подписался",
    "я подписался",
    "готово",
    "снова",
    "check",
    "verify",
    "done",
    "continue",
)

TG_LINK_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me)/"
    r"(?:(\+[A-Za-z0-9_-]+)|joinchat/([A-Za-z0-9_-]+)|([A-Za-z0-9_]{3,}))"
    r"(?:\?start=([A-Za-z0-9_-]+))?",
    re.IGNORECASE,
)


def get_session_path(uid: int) -> str:
    return str(SESSIONS_DIR / f"user_{uid}")


def parse_tg_link(url: str) -> Optional[dict]:
    """
    Возвращает словарь:
      {"type": "invite", "hash": "..."}
      {"type": "entity", "username": "...", "start": "..."}
    """
    m = TG_LINK_RE.search(url or "")
    if not m:
        return None
    plus_hash, joinchat_hash, username, start_param = m.groups()
    if plus_hash:
        return {"type": "invite", "hash": plus_hash.lstrip("+")}
    if joinchat_hash:
        return {"type": "invite", "hash": joinchat_hash}
    if username:
        low = username.lower()
        if low in ("share", "proxy", "socks", "addstickers", "addemoji", "iv"):
            return None
        return {"type": "entity", "username": username, "start": start_param or ""}
    return None


async def _handle_link(client: TelegramClient, parsed: dict) -> tuple[bool, str]:
    """Подписывается на канал/чат или запускает бота по распарсенной ссылке."""
    try:
        if parsed["type"] == "invite":
            await client(ImportChatInviteRequest(parsed["hash"]))
            return True, f"invite:+{parsed['hash'][:8]}..."

        username = parsed["username"]
        start_param = parsed.get("start") or ""

        entity = await client.get_entity(username)
        # Если это бот — отправляем /start (с payload, если есть)
        if getattr(entity, "bot", False):
            cmd = f"/start {start_param}".strip()
            await client.send_message(entity, cmd)
            return True, f"bot:@{username} ({cmd})"

        # Если канал / супергруппа
        await client(JoinChannelRequest(entity))
        return True, f"join:@{username}"

    except UserAlreadyParticipantError:
        target = parsed.get("username") or f"+{parsed.get('hash', '')[:8]}"
        return True, f"already:{target}"
    except InviteRequestSentError:
        return True, f"request_sent:+{parsed.get('hash', '')[:8]}"
    except (InviteHashExpiredError, InviteHashInvalidError):
        return False, f"invalid_invite:+{parsed.get('hash', '')[:8]}"
    except FloodWaitError as e:
        wait_s = int(e.seconds) + 2
        logger.warning(f"[auto_ref] FloodWait {wait_s}s")
        await asyncio.sleep(wait_s)
        return False, f"floodwait:{e.seconds}s"
    except Exception as e:
        target = parsed.get("username") or parsed.get("hash", "?")
        return False, f"err:{target} ({type(e).__name__}: {e})"


def _find_buttons(msg) -> tuple[list[dict], Optional[object]]:
    """
    Извлекает из сообщения:
      1) список ссылок-спонсоров (url buttons + ссылки из текста)
      2) кнопку проверки (KeyboardButtonCallback), если она есть
    """
    links: list[dict] = []
    seen: set[str] = set()
    check_btn = None

    reply_markup = getattr(msg, "reply_markup", None)
    if reply_markup and getattr(reply_markup, "rows", None):
        for row in reply_markup.rows:
            for btn in row.buttons:
                if isinstance(btn, KeyboardButtonUrl) and btn.url:
                    parsed = parse_tg_link(btn.url)
                    if parsed:
                        key = f"{parsed['type']}:{parsed.get('hash') or parsed.get('username')}:{parsed.get('start', '')}"
                        if key not in seen:
                            seen.add(key)
                            links.append(parsed)
                elif isinstance(btn, KeyboardButtonCallback):
                    label = (btn.text or "").strip().lower()
                    if any(kw in label for kw in CHECK_KEYWORDS):
                        check_btn = btn

    # Запасной поиск ссылок в тексте сообщения
    text = getattr(msg, "message", "") or ""
    for m in TG_LINK_RE.finditer(text):
        parsed = parse_tg_link(m.group(0))
        if parsed:
            key = f"{parsed['type']}:{parsed.get('hash') or parsed.get('username')}:{parsed.get('start', '')}"
            if key not in seen:
                seen.add(key)
                links.append(parsed)

    return links, check_btn


async def run_auto_ref(
    uid: int,
    api_id: int,
    api_hash: str,
    ref_link: str,
    max_rounds: int = 3,
    delay_range: tuple[float, float] = (1.8, 3.8),
) -> dict:
    """
    Основная функция плагина:
      1) Открывает сессию пользователя uid (из /data/ref_sessions/user_<uid>.session)
      2) Отправляет /start <ref_code> целевому боту
      3) Подписывается на все каналы/чаты и запускает ботов из кнопок
      4) Нажимает кнопку 'Проверить' / 'Проверить снова'
      5) Возвращает подробный отчёт
    """
    parsed_ref = parse_tg_link(ref_link)
    if not parsed_ref or parsed_ref["type"] != "entity":
        return {"ok": False, "error": "Неверная реф-ссылка. Нужен формат https://t.me/bot?start=code"}

    bot_username = parsed_ref["username"]
    start_param = parsed_ref.get("start") or ""
    session_path = get_session_path(uid)

    client = TelegramClient(session_path, api_id, api_hash)
    report = {
        "ok": True,
        "bot": bot_username,
        "start_param": start_param,
        "joined": [],
        "failed": [],
        "clicked_check": 0,
        "last_text": "",
    }

    await client.connect()
    try:
        if not await client.is_user_authorized():
            return {"ok": False, "error": "Сессия не авторизована. Сначала войди в аккаунт."}

        bot_entity = await client.get_entity(bot_username)
        start_cmd = f"/start {start_param}".strip()
        await client.send_message(bot_entity, start_cmd)
        await asyncio.sleep(2.5)

        for rnd in range(max_rounds):
            msgs = await client.get_messages(bot_entity, limit=5)
            target_msg = None
            for m in msgs:
                if not getattr(m, "out", False):
                    target_msg = m
                    break

            if not target_msg:
                break

            report["last_text"] = (target_msg.message or "")[:300]
            links, check_btn = _find_buttons(target_msg)

            # Если нет ни ссылок, ни кнопки проверки — значит бот уже пустил дальше
            if not links and not check_btn:
                break

            # Подписываемся на все найденные каналы и запускаем ботов
            for item in links:
                # Не заходим повторно в самого целевого бота
                if item["type"] == "entity" and item["username"].lower() == bot_username.lower():
                    continue
                ok, info = await _handle_link(client, item)
                if ok:
                    report["joined"].append(info)
                else:
                    report["failed"].append(info)
                await asyncio.sleep(random.uniform(*delay_range))

            # Нажимаем кнопку "Проверить" / "Проверить снова"
            if check_btn is not None:
                await asyncio.sleep(1.5)
                try:
                    await target_msg.click(data=check_btn.data)
                    report["clicked_check"] += 1
                    await asyncio.sleep(2.5)
                except Exception as e:
                    logger.warning(f"[auto_ref] Ошибка нажатия кнопки проверки: {e}")
                    break
            else:
                break

        return report
    finally:
        await client.disconnect()
