"""ИИ-модератор на внешней языковой модели (OpenAI-совместимый API).

Подходит любой сервис с эндпоинтом POST {LLM_API_URL}/chat/completions:
- официальный DeepSeek API: LLM_API_URL=https://api.deepseek.com/v1,
  LLM_API_KEY=ключ с platform.deepseek.com, LLM_MODEL=deepseek-chat;
- самостоятельно запущенный прокси (например, deepseek-free-api):
  LLM_API_URL=http://адрес:18632/v1, LLM_API_KEY=любой.

Если ИИ не настроен или недоступен, бот работает как раньше — по правилам
из app/rules_check.py. Сбой ИИ никогда не блокирует публикацию.
"""
import asyncio
import json
import logging
import re
import time
from typing import Optional

import aiohttp

from app import config
from app.runtime_settings import get as get_setting

logger = logging.getLogger(__name__)

_sem = asyncio.Semaphore(2)          # не больше 2 запросов одновременно
_down_until = 0.0                    # после сбоя не дёргаем API минуту
_DOWN_PAUSE = 60

SYSTEM_PROMPT = """Ты — модератор анонимного Telegram-канала небольшого посёлка. В канал
присылают посты о людях: «кто знает этого парня», «расскажите про девушку»,
знакомства, поиск человека, которого видели.

ОТКЛОНЯЙ пост (reject), если в нём:
- оскорбления, унижение, травля, угрозы, разглашение интимного;
- человек младше 14 лет (по возрасту, классу, описанию «ребёнок»);
- запрещённые вещества (наркотики, снюс и т.п.);
- питбайкеры;
- реклама, продажа, услуги, потерянные вещи, животные — не про людей;
- личные данные: номер телефона, адрес, фамилия с целью травли;
- бессмыслица или текст не о человеке.

ОДОБРЯЙ (ok) обычные посты о людях, даже с ошибками и сленгом.
Если не уверен — unsure.

Ответь ТОЛЬКО JSON без пояснений:
{"verdict": "ok" | "reject" | "unsure", "reason": "коротко по-русски, для автора, без упоминания ИИ"}"""


def is_configured() -> bool:
    return bool(config.LLM_API_URL and config.LLM_API_KEY)


def enabled() -> bool:
    return is_configured() and bool(get_setting("LLM_MODERATION"))


def _parse(content: str) -> Optional[tuple[str, str]]:
    m = re.search(r"\{.*\}", content or "", re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except ValueError:
        return None
    verdict = str(data.get("verdict", "")).strip().lower()
    if verdict not in ("ok", "reject", "unsure"):
        return None
    reason = str(data.get("reason") or "").strip()[:300]
    return verdict, reason


async def _chat(messages: list[dict]) -> Optional[str]:
    global _down_until
    if time.monotonic() < _down_until:
        return None
    url = config.LLM_API_URL.rstrip("/") + "/chat/completions"
    body = {"model": config.LLM_MODEL, "messages": messages, "temperature": 0, "stream": False}
    headers = {"Authorization": f"Bearer {config.LLM_API_KEY}", "Content-Type": "application/json"}
    try:
        async with _sem:
            timeout = aiohttp.ClientTimeout(total=config.LLM_TIMEOUT)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(url, json=body, headers=headers) as resp:
                    if resp.status != 200:
                        logger.warning("ИИ ответил %s: %s", resp.status, (await resp.text())[:300])
                        _down_until = time.monotonic() + _DOWN_PAUSE
                        return None
                    data = await resp.json(content_type=None)
        return data["choices"][0]["message"]["content"]
    except Exception as e:
        logger.warning("ИИ недоступен: %s", e)
        _down_until = time.monotonic() + _DOWN_PAUSE
        return None


async def moderate(text: str, ocr_text: str = "", has_photo: bool = False) -> Optional[tuple[str, str]]:
    """('ok'|'reject'|'unsure', причина) или None, если ИИ выключен/недоступен."""
    if not enabled():
        return None
    user = f"Пост:\n{text}"
    if ocr_text:
        user += f"\n\nТекст, распознанный на фото:\n{ocr_text[:1000]}"
    if has_photo:
        user += "\n\n(К посту приложено фото; само фото ты не видишь.)"
    content = await _chat([{"role": "system", "content": SYSTEM_PROMPT},
                           {"role": "user", "content": user}])
    result = _parse(content) if content else None
    if content and not result:
        logger.warning("Не удалось разобрать ответ ИИ: %r", content[:300])
    return result


async def ping() -> tuple[bool, str]:
    """Проверка подключения для админа."""
    if not is_configured():
        return False, "не настроен (нет LLM_API_URL / LLM_API_KEY)"
    global _down_until
    _down_until = 0.0
    started = time.monotonic()
    result = await moderate("🧑 кто знает парня в синей куртке с остановки") if enabled() else None
    if not enabled():
        content = await _chat([{"role": "user", "content": "Ответь одним словом: ok"}])
        result = ("ok", "") if content else None
    if result is None:
        return False, "нет ответа (проверьте адрес, ключ и модель)"
    return True, f"работает, ответ за {time.monotonic() - started:.1f} с"
