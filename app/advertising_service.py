"""Публикация рекламного поста — единая логика для «опубликовать сейчас»
и для публикации по расписанию (advertising_expiry_loop).

Раньше вся публикация жила внутри обработчика кнопки и зависела от
данных диалога (FSM) — запланировать публикацию на потом было нельзя.
Теперь всё нужное хранится в БД (advertising_posts / advertising_broadcasts),
и опубликовать рекламу может как админ, так и фоновая задача.
"""
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.config import TIMEZONE
from app.database import (
    activate_advertising_subscription, finish_advertising_expiry, get_ad, log, publish_advertising_post,
    set_advertising_error, shift_advertising_broadcasts,
)
from app.loader import bot
from app.runtime_settings import get as get_setting

logger = logging.getLogger(__name__)

COMBOS = {
    "24": {"label": "24 часа", "duration": 24, "pin": 24, "subscription": 0, "broadcasts": 0},
    "48": {"label": "48 часов", "duration": 48, "pin": 48, "subscription": 0, "broadcasts": 0},
    "72": {"label": "72 часа", "duration": 72, "pin": 72, "subscription": 0, "broadcasts": 1},
    "week": {"label": "Неделя", "duration": 168, "pin": 72, "subscription": 24, "broadcasts": 0},
    "week_plus": {"label": "Неделя+", "duration": 168, "pin": 72, "subscription": 72, "broadcasts": 3},
}


def hours_label(hours: int) -> str:
    if hours and hours % 24 == 0 and hours >= 48:
        days = hours // 24
        return "7 дней" if days == 7 else f"{days} дн."
    return f"{hours} ч."


def pin_label(hours: int) -> str:
    return hours_label(hours) if hours else "без закрепа"


# ------------------------------------------------------------------
# Кнопки под рекламным постом
# ------------------------------------------------------------------
MAX_BUTTON_ROWS = 8
MAX_BUTTONS_IN_ROW = 3
_URL_RE = re.compile(r"^(?:https?://\S+|tg://\S+|t\.me/\S+|@[A-Za-z0-9_]{4,64})$")
_TAIL_URL_RE = re.compile(r"^(.*\S)\s+(https?://\S+|tg://\S+|t\.me/\S+|@[A-Za-z0-9_]{4,64})$")
_SEP_RE = re.compile(r"\s+[-–—]\s+|\s*[-–—]\s*(?=https?://|tg://|t\.me/|@)")

BUTTONS_HELP = (
    "🔘 <b>Кнопки под постом</b>\n\n"
    "Пришлите кнопки, каждую строку — отдельный ряд:\n"
    "<code>Текст кнопки - https://ссылка</code>\n\n"
    "Несколько кнопок в одном ряду — через <code>|</code>:\n"
    "<code>Каталог - https://site.ru | Написать - @username</code>\n\n"
    f"До {MAX_BUTTON_ROWS} рядов, до {MAX_BUTTONS_IN_ROW} кнопок в ряду."
)


def _normalize_url(url: str) -> str:
    url = url.strip()
    if url.startswith("@"):
        return "https://t.me/" + url[1:]
    if url.startswith("t.me/"):
        return "https://" + url
    return url


def parse_buttons(text: str) -> tuple[Optional[list], Optional[str]]:
    """Текст от админа → [[{text, url}, …], …] или (None, ошибка)."""
    rows = []
    for line_no, line in enumerate((text or "").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        row = []
        for part in line.split("|"):
            part = part.strip()
            pieces = _SEP_RE.split(part, maxsplit=1)
            if len(pieces) != 2:
                m = _TAIL_URL_RE.match(part)  # «Текст https://…» — без дефиса
                pieces = [m.group(1), m.group(2)] if m else pieces
            if len(pieces) != 2 or not pieces[0].strip() or not pieces[1].strip():
                return None, f"Строка {line_no}: нужно «Текст - ссылка» — «{part[:40]}»."
            label, url = pieces[0].strip(), pieces[1].strip()
            if not _URL_RE.match(url):
                return None, f"Строка {line_no}: «{url[:40]}» — не ссылка (нужно https://…, t.me/… или @username)."
            if len(label) > 40:
                return None, f"Строка {line_no}: текст кнопки длиннее 40 символов."
            row.append({"text": label, "url": _normalize_url(url)})
        if len(row) > MAX_BUTTONS_IN_ROW:
            return None, f"Строка {line_no}: больше {MAX_BUTTONS_IN_ROW} кнопок в ряду."
        rows.append(row)
    if not rows:
        return None, "Не нашёл ни одной кнопки."
    if len(rows) > MAX_BUTTON_ROWS:
        return None, f"Больше {MAX_BUTTON_ROWS} рядов кнопок."
    return rows, None


def buttons_markup(buttons_json: Optional[str]) -> Optional[InlineKeyboardMarkup]:
    if not buttons_json:
        return None
    try:
        rows = json.loads(buttons_json)
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=b["text"], url=b["url"]) for b in row] for row in rows
        ])
    except Exception:
        logger.warning("Повреждены кнопки рекламы: %r", buttons_json)
        return None


def buttons_count(buttons_json: Optional[str]) -> int:
    try:
        return sum(len(r) for r in json.loads(buttons_json)) if buttons_json else 0
    except Exception:
        return 0


# ------------------------------------------------------------------
# Снятие закрепа и удаление из канала — единая логика для таймера и кнопок
# ------------------------------------------------------------------
async def unpin_ad_message(channel_message_id: int) -> bool:
    """ВАЖНО: message_id передаётся ИМЕНОВАННЫМ аргументом. В aiogram вторым
    позиционным параметром unpin_chat_message идёт business_connection_id —
    раньше номер сообщения попадал туда, Telegram отвечал ошибкой, и
    закреп рекламы по истечении срока не снимался никогда."""
    try:
        await bot.unpin_chat_message(chat_id=get_setting("MAIN_CHANNEL_ID"), message_id=channel_message_id)
        return True
    except Exception as e:
        if "not found" in str(e).lower() or "not pinned" in str(e).lower():
            return True
        logger.warning("Не удалось снять закреп с рекламы (msg %s): %s", channel_message_id, e)
        return False


async def remove_ad(ad_id: int) -> tuple[bool, Optional[str]]:
    """Снимает закреп, удаляет пост из канала и завершает рекламу (подписка
    и оставшиеся рассылки тоже заканчиваются). (ok, текст ошибки)."""
    ad = await get_ad(ad_id)
    if not ad or ad["status"] != "published":
        return True, None
    msg_id = ad["channel_message_id"]
    if msg_id:
        await unpin_ad_message(msg_id)
        try:
            await bot.delete_message(chat_id=get_setting("MAIN_CHANNEL_ID"), message_id=msg_id)
        except Exception as e:
            if "message to delete not found" not in str(e).lower():
                return False, str(e)
    await finish_advertising_expiry(ad_id, deleted=True)
    await log("advertising_removed", f"ad #{ad_id}")
    return True, None


async def check_channel_rights() -> list[str]:
    """Каких прав админа в канале не хватает боту для рекламы."""
    try:
        member = await bot.get_chat_member(get_setting("MAIN_CHANNEL_ID"), bot.id)
    except Exception as e:
        return [f"не удалось проверить права бота в канале ({e})"]
    if getattr(member, "status", "") == "creator":
        return []
    if getattr(member, "status", "") != "administrator":
        return ["бот не администратор канала"]
    missing = []
    for attr, label in (("can_post_messages", "публикация сообщений"),
                        ("can_edit_messages", "редактирование сообщений"),
                        ("can_delete_messages", "удаление сообщений"),
                        ("can_pin_messages", "закрепление сообщений")):
        if getattr(member, attr, None) is False:
            missing.append(label)
    return missing


@dataclass
class PublishResult:
    ok: bool
    channel_message_id: int | None = None
    warnings: list[str] = field(default_factory=list)
    error: str | None = None


async def publish_ad(ad_id: int) -> PublishResult:
    """Публикует черновик/запланированную рекламу: копия предпросмотра в
    канал, закреп, временная обязательная подписка. Идемпотентно: повторный
    вызов для уже опубликованной рекламы ничего не делает."""
    ad = await get_ad(ad_id)
    if not ad or ad["status"] not in ("draft", "scheduled"):
        return PublishResult(False, error="already_processed")

    channel_id = get_setting("MAIN_CHANNEL_ID")
    source_chat = ad["preview_chat_id"] or ad["source_chat_id"]
    source_msg = ad["preview_message_id"] or ad["source_message_id"]
    try:
        copied = await bot.copy_message(chat_id=channel_id, from_chat_id=source_chat, message_id=source_msg,
                                        reply_markup=buttons_markup(ad.get("buttons")))
    except Exception as e:
        logger.exception("Реклама #%s: не удалось скопировать пост в канал", ad_id)
        await set_advertising_error(ad_id, str(e))
        return PublishResult(False, error=str(e))

    pin_hours = int(ad["pin_duration_hours"] or 0)
    if not await publish_advertising_post(ad_id, copied.message_id, pin_hours):
        # Кто-то опубликовал параллельно — убираем дубль из канала.
        try:
            await bot.delete_message(channel_id, copied.message_id)
        except Exception:
            pass
        return PublishResult(False, error="already_processed")

    result = PublishResult(True, channel_message_id=copied.message_id)
    # Рассылки запланированной рекламы считались от плановой даты. Если она
    # вышла позже (сбой, повтор вручную) — сдвигаем их на столько же.
    if ad.get("publish_at"):
        try:
            delta = datetime.now(TIMEZONE) - datetime.fromisoformat(ad["publish_at"])
            if delta > timedelta(minutes=2):
                await shift_advertising_broadcasts(ad_id, delta)
        except (TypeError, ValueError):
            pass
    if pin_hours:
        try:
            await bot.pin_chat_message(channel_id, copied.message_id, disable_notification=True)
        except Exception as e:
            result.warnings.append("не удалось закрепить")
            logger.warning("Реклама #%s: не удалось закрепить: %s", ad_id, e)

    combo = COMBOS.get(ad["combo_key"] or "")
    if combo and combo["subscription"]:
        try:
            if not await activate_advertising_subscription(ad_id, datetime.now(TIMEZONE)):
                result.warnings.append("обязательная подписка не активирована")
        except Exception:
            result.warnings.append("обязательная подписка не активирована")
            logger.exception("Реклама #%s: ошибка активации подписки", ad_id)

    await log("advertising_publish", f"ad #{ad_id}: {ad['ad_type']}, {ad['duration_hours']}h, pin={pin_hours}h")
    return result
