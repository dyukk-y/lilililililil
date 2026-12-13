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
_down_until = {"text": 0.0, "vision": 0.0}  # после сбоя не дёргаем API минуту
_DOWN_PAUSE = 60
# Модель для фото, найденная автоматически при запуске (см. startup_check):
# если LLM_VISION_MODEL не задана, бот пробует, принимает ли фото основная модель.
_auto_vision_model: Optional[str] = None
_usage = {"day": "", "count": 0}     # счётчик запросов за сутки (лимит LLM_DAILY_LIMIT)

SYSTEM_PROMPT = """Ты — модератор анонимного Telegram-канала посёлка Маслянино. Аудитория — 14+.
Канал публикует посты жителей. ВСЁ ЭТО НОРМАЛЬНО И ПУБЛИКУЕТСЯ (ok):
- посты о людях: «расскажите про…», «кто это?», «что за тип @username?»,
  «понравился мальчик, дайте юз», «познакомлюсь», «ищу девушку с остановки»;
- посты с фото и короткой подписью — описывать человека на фото НЕ нужно:
  «кто это?», «понравился, расскажите», «дайте инст» — достаточно;
- имя, фамилия, @username, «увидела в комментах» — НЕ личные данные, это нормально;
- вопросы и новости о жизни посёлка: каток, горка, парк, ДК, школа, магазины,
  мероприятия, дороги, транспорт, «работает ли завтра каток?», «что за шум у…»;
- школа, класс, группа, шарага, лагерь, смена: «из 3 школы 10 класс», «из 17 группы»,
  «кто едет на смену в Олимпиец?», «с кем познакомиться из 14 группы?»;
- просьбы: «дайте юз/акк/инст», «дайте номер секции», «посоветуйте мастера ресниц»,
  «кто отдаёт щенка?», «никто не терял кошечку?», «кто пойдёт в кино в ДК?»;
- «занят(а)?», «есть шансы?», «как по общению?», «чем дышит?», «краш», «типок», «девка»;
- жалобы и вопросы о людях без оскорблений: «что за пацаны кидали камни на мосту?»;
- признания, благодарности, приветы, мнения, сленг, ошибки, эмоции, очень короткие посты.
«Мальчик», «девочка», «малая», «пацан», «малолетки» — обычные слова о подростках, не о детях.
Типичный пост канала: «👩 Расскажите про Имя Фамилию, занят?», «🧑 Кто такая @username?
Понравилась», «👩 Что за мальчик? Понравился» (с фото).

По умолчанию — ok. Отклоняй (reject) ТОЛЬКО при ЯВНОМ нарушении и укажи код:
- insult — прямые оскорбления, унижение, мат в адрес человека, травля, угрозы;
- sexual — интимные подробности, сексуальные домогательства, разглашение интимного;
- minor — явно о ребёнке младше 14: возраст до 13 лет, 1–7 класс, «в садик»;
- drugs — запрещённые вещества;
- pitbike — питбайкеры;
- private — номер телефона, домашний адрес, паспортные данные;
- ads — автор рекламирует СВОЙ товар или услугу: «продаю…», «делаю маникюр, пишите»,
  ссылки на магазины и каналы. Просьба посоветовать мастера, отдать или найти
  животное, вопрос «кто продаёт…?» — это НЕ реклама;
- spam — бессмысленный набор символов;
- duplicate — сегодня в канале уже был пост С ТЕМ ЖЕ ВОПРОСОМ или О ТОМ ЖЕ ЧЕЛОВЕКЕ
  (список сегодняшних постов — в сообщении). Разные люди или разные вопросы — не повтор;
  подписи к фото вроде «расскажите о ней» — не повтор (на фото могут быть разные люди).

Если сомневаешься — ok. unsure — только если пост очень похож на нарушение.

Ответь ТОЛЬКО JSON без пояснений:
{"verdict": "ok" | "reject" | "unsure", "rule": "код правила или пусто", "reason": "коротко по-русски, для автора, без упоминания ИИ"}"""


VISION_PROMPT = """Ты — модератор фото для анонимного Telegram-канала посёлка, аудитория 14+.
По умолчанию фото ПОДХОДИТ (ok): люди и подростки, селфи, компании, места посёлка,
скриншоты профилей, сторис и комментариев, мемы, животные, пейзажи — всё нормально.
Подпись может быть короткой («кто это?», «расскажите») — это нормально.
Отклоняй (reject) ТОЛЬКО при явном нарушении и укажи код:
- sexual — обнажённое тело, нижнее бельё, интимный контент;
- minor — на фото явно маленький ребёнок (дошкольник или младший школьник);
- gore — кровь, жестокость, насилие;
- drugs — наркотики;
- private — читаемый паспорт, документ, номер телефона или домашний адрес.
Сомневаешься — ok.
Ответь ТОЛЬКО JSON: {"verdict": "ok" | "reject" | "unsure", "rule": "код или пусто", "reason": "коротко по-русски, для автора"}"""

# Отказ засчитывается, только если ИИ назвал одно из этих правил. Отказ «по
# собственному мнению» (без кода правила) не принимается — пост идёт дальше.
REJECT_RULES = {"insult", "sexual", "minor", "drugs", "pitbike", "private", "ads", "spam", "gore", "duplicate"}


def is_configured() -> bool:
    return bool(config.LLM_API_URL and config.LLM_API_KEY)


def enabled() -> bool:
    return is_configured() and bool(get_setting("LLM_MODERATION"))


def _parse(content: str) -> Optional[tuple[str, str]]:
    full = _parse_full(content)
    return full[:2] if full else None


def _parse_full(content: str) -> Optional[tuple[str, str, str]]:
    """(вердикт, причина, код правила)."""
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
    rule = str(data.get("rule") or "").strip().lower()
    if verdict == "reject" and rule not in REJECT_RULES:
        # Отказ без явного правила — не отказ: пусть решает человек.
        logger.info("ИИ отклонил без правила (%r): %s — отправлено человеку", rule, reason)
        return "unsure", reason, rule
    return verdict, reason, rule


def vision_model() -> Optional[str]:
    return config.LLM_VISION_MODEL or _auto_vision_model


def vision_enabled() -> bool:
    return bool(vision_model() and config.LLM_VISION_URL and config.LLM_VISION_KEY
                and get_setting("LLM_MODERATION"))


def _take_quota() -> bool:
    """Дневной лимит запросов — защита баланса от неожиданного наплыва."""
    from datetime import date
    today = date.today().isoformat()
    if _usage["day"] != today:
        _usage["day"], _usage["count"] = today, 0
    if _usage["count"] >= int(get_setting("LLM_DAILY_LIMIT")):
        return False
    _usage["count"] += 1
    return True


_HTTP_HINTS = {
    401: "неверный ключ LLM_API_KEY",
    402: "закончился баланс — пополните счёт",
    429: "слишком много запросов",
}


async def _alert(text: str, key: str) -> None:
    try:
        from app.alerts import notify_admins
        await notify_admins(f"🤖 <b>ИИ-модератор:</b> {text}\nПока он недоступен, посты проверяются по правилам.",
                            key=key, cooldown=6 * 3600)
    except Exception:
        pass


async def _chat(messages: list[dict], vision: bool = False, quiet: bool = False) -> Optional[str]:
    """quiet — пробный запрос (проверка фото при запуске): без оповещений."""
    kind = "vision" if vision else "text"
    if time.monotonic() < _down_until[kind]:
        return None
    if not _take_quota():
        await _alert(f"достигнут дневной лимит запросов ({get_setting('LLM_DAILY_LIMIT')}).", "llm_quota")
        return None
    base, key, model = ((config.LLM_VISION_URL, config.LLM_VISION_KEY, vision_model()) if vision
                        else (config.LLM_API_URL, config.LLM_API_KEY, config.LLM_MODEL))
    url = base.rstrip("/") + "/chat/completions"
    body = {"model": model, "messages": messages, "temperature": 0, "stream": False}
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    try:
        async with _sem:
            timeout = aiohttp.ClientTimeout(total=config.LLM_TIMEOUT)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(url, json=body, headers=headers) as resp:
                    if resp.status != 200:
                        logger.warning("ИИ ответил %s: %s", resp.status, (await resp.text())[:300])
                        _down_until[kind] = time.monotonic() + _DOWN_PAUSE
                        if not quiet and resp.status in _HTTP_HINTS:
                            await _alert(_HTTP_HINTS[resp.status], f"llm_http_{resp.status}")
                        return None
                    data = await resp.json(content_type=None)
        return data["choices"][0]["message"]["content"]
    except Exception as e:
        logger.warning("ИИ недоступен: %s", e)
        _down_until[kind] = time.monotonic() + _DOWN_PAUSE
        return None


# Калибровка по самому каналу: примеры вышедших постов и отказов людей.
# Обновляется раз в 6 часов — стабильный текст промпта дешевле (кэш DeepSeek).
_EXAMPLES_TTL = 6 * 3600
_examples: dict = {"at": 0.0, "prompt": "", "ok": 0, "bad": 0}


def _channel_sample(n_people: int = 40) -> list[str]:
    """Подборка реальных постов канала для промпта: все «не о людях»
    (каток, смены, посоветуйте, животные…) и равномерная выборка остальных."""
    from app.channel_examples import CHANNEL_POSTS
    topic = re.compile(r"каток|катк|горк|парк|смен|лагер|олимпи|кино|дк\b|щенк|кош|котен|посоветуйте|"
                       r"подскажите|где можно|где в|репетитор|ресниц|жиль|секци|рукопаш|карате", re.I)
    other = [t for t, _ in CHANNEL_POSTS if topic.search(t)][:25]
    people = [(t + (" [фото]" if ph else "")) for t, ph in CHANNEL_POSTS if not topic.search(t)]
    step = max(1, len(people) // n_people)
    return people[::step][:n_people] + other


_CHANNEL_BLOCK = ""


def channel_block() -> str:
    """Статичный блок с реальными постами канала (одинаковый в каждом
    запросе — дешевле за счёт кэша DeepSeek)."""
    global _CHANNEL_BLOCK
    if not _CHANNEL_BLOCK:
        _CHANNEL_BLOCK = ("РЕАЛЬНЫЕ ПОСТЫ, КОТОРЫЕ ВЫШЛИ В ЭТОМ КАНАЛЕ (имена заменены на «Имя», "
                          "@username на «@ник»). Посты такого вида ВСЕГДА одобряй:\n"
                          + "\n".join(f"- {t}" for t in _channel_sample()))
    return _CHANNEL_BLOCK


async def _examples_block(force: bool = False) -> str:
    if not force and time.monotonic() - _examples["at"] < _EXAMPLES_TTL and _examples["at"]:
        return _examples["prompt"]
    try:
        from app.database import get_moderation_examples
        ok, bad = await get_moderation_examples()
    except Exception:
        logger.exception("Не удалось загрузить примеры для ИИ")
        return _examples["prompt"]
    parts = []
    if ok:
        parts.append("ТАК ВЫГЛЯДЯТ ПОСТЫ, КОТОРЫЕ УЖЕ ВЫШЛИ В КАНАЛЕ (это норма — похожие посты одобряй):\n"
                     + "\n".join(f"- {t}" for t in ok))
    if bad:
        parts.append("Посты, которые отклонили модераторы-люди (отклоняй только ПОХОЖИЕ по сути нарушения):\n"
                     + "\n".join(f"- {t} → {r or 'без причины'}" for t, r in bad))
    _examples.update(at=time.monotonic(), prompt="\n\n".join(parts), ok=len(ok), bad=len(bad))
    return _examples["prompt"]


def examples_stats() -> tuple[int, int]:
    return _examples["ok"], _examples["bad"]


async def moderate(text: str, ocr_text: str = "", has_photo: bool = False,
                   today: Optional[list[str]] = None) -> Optional[tuple[str, str]]:
    """('ok'|'reject'|'unsure', причина) или None, если ИИ выключен/недоступен."""
    if not enabled():
        return None
    user = f"Пост:\n{text}"
    if ocr_text:
        user += f"\n\nТекст, распознанный на фото:\n{ocr_text[:1000]}"
    if has_photo:
        user += ("\n\n(К посту приложено фото — его проверяют отдельно. Короткая подпись к фото "
                 "вроде «кто это?» — это нормально.)")
    if today:
        user += ("\n\nСЕГОДНЯ В КАНАЛЕ УЖЕ БЫЛИ (для правила duplicate):\n"
                 + "\n".join(f"- {' '.join(t.split())[:150]}" for t in today[-30:]))
    examples = await _examples_block()
    system = SYSTEM_PROMPT + "\n\n" + channel_block() + ("\n\n" + examples if examples else "")
    content = await _chat([{"role": "system", "content": system},
                           {"role": "user", "content": user}])
    full = _parse_full(content) if content else None
    if content and not full:
        logger.warning("Не удалось разобрать ответ ИИ: %r", content[:300])
        return None
    if not full:
        return None
    verdict, reason, rule = full
    if verdict == "reject" and rule == "duplicate" and (has_photo or not today):
        # ИИ не видит фото: одинаковая подпись к фото — разные люди. А без
        # списка сегодняшних постов «повтор» — догадка.
        logger.info("ИИ счёл повтором пост с фото/без списка — не засчитано: %s", reason)
        return "ok", ""
    return verdict, reason


def _shrink_jpeg(data: bytes, side: int = 768) -> bytes:
    """Уменьшает фото перед отправкой: дешевле и быстрее."""
    import io
    from PIL import Image
    img = Image.open(io.BytesIO(data)).convert("RGB")
    img.thumbnail((side, side))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=85)
    return out.getvalue()


async def moderate_photo(image: bytes, caption: str = "", quiet: bool = False) -> Optional[tuple[str, str]]:
    """Проверка самого фото vision-моделью. None — выключено/недоступно."""
    if not vision_enabled():
        return None
    import base64
    try:
        jpeg = await asyncio.to_thread(_shrink_jpeg, image)
    except Exception:
        logger.warning("Не удалось подготовить фото для ИИ")
        return None
    url = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()
    content = await _chat([
        {"role": "system", "content": VISION_PROMPT},
        {"role": "user", "content": [
            {"type": "text", "text": f"Подпись к фото:\n{caption or '(нет)'}"},
            {"type": "image_url", "image_url": {"url": url}},
        ]},
    ], vision=True, quiet=quiet)
    result = _parse(content) if content else None
    if content and not result:
        logger.warning("Не удалось разобрать ответ ИИ по фото: %r", content[:300])
    return result


async def ping() -> tuple[bool, str]:
    """Проверка подключения для админа."""
    if not is_configured():
        return False, "не настроен (нет LLM_API_URL / LLM_API_KEY)"
    _down_until["text"] = _down_until["vision"] = 0.0
    started = time.monotonic()
    result = await moderate("🧑 кто знает парня в синей куртке с остановки") if enabled() else None
    if not enabled():
        content = await _chat([{"role": "user", "content": "Ответь одним словом: ok"}])
        result = ("ok", "") if content else None
    if result is None:
        return False, "нет ответа (проверьте адрес, ключ и модель)"
    return True, f"работает, ответ за {time.monotonic() - started:.1f} с"


_PROBE_COLOR = (0, 160, 60)          # насыщенный зелёный
_PROBE_WORDS = ("зел", "green")


async def ping_vision() -> tuple[bool, str]:
    """Действительно ли модель ВИДИТ фото.

    Раньше проверка считала «видит», если модель просто ответила на запрос с
    картинкой. Но API может принять картинку и молча её выбросить — тогда
    модель отвечает вслепую, и бот ошибочно доверял ей проверку фото.
    Теперь модели показывают зелёный квадрат и спрашивают цвет: угадать
    вслепую почти невозможно."""
    if not vision_enabled():
        return False, "не подключена"
    import base64
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (96, 96), _PROBE_COLOR).save(buf, "JPEG", quality=90)
    url = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    _down_until["vision"] = 0.0
    content = await _chat([{"role": "user", "content": [
        {"type": "text", "text": "Какого цвета эта картинка? Ответь одним словом."},
        {"type": "image_url", "image_url": {"url": url}},
    ]}], vision=True, quiet=True)
    if content is None:
        return False, "модель не принимает фото"
    answer = content.strip().lower()
    if any(w in answer for w in _PROBE_WORDS):
        return True, "видит фото"
    logger.info("Проба зрения: модель не назвала цвет картинки, ответ %r", content[:200])
    return False, "модель принимает запрос, но саму картинку не видит"


async def detect_vision() -> tuple[bool, str]:
    """Единая проверка фото — для отчёта при запуске и для /ai, чтобы они
    никогда не расходились. Если отдельная модель для фото не задана,
    пробуем основную; видит — проверка фото ИИ включается, нет — выключается."""
    global _auto_vision_model
    if config.LLM_VISION_MODEL:
        ok, info = await ping_vision()
        return ok, f"{config.LLM_VISION_MODEL}: {info}"
    if not (config.LLM_VISION_URL == config.LLM_API_URL and config.LLM_VISION_KEY == config.LLM_API_KEY):
        return False, "не подключена"
    _auto_vision_model = config.LLM_MODEL
    ok, info = await ping_vision()
    if not ok:
        _auto_vision_model = None
    return ok, info


async def startup_check() -> Optional[str]:
    """При запуске: работает ли ИИ и видит ли модель фото. Возвращает текст
    отчёта для админов (None — ИИ не настроен)."""
    if not is_configured():
        return None
    ok, info = await ping()
    if not ok:
        return f"❌ <b>ИИ-модератор не отвечает:</b> {info}. Посты проверяются по правилам."
    lines = [f"✅ <b>ИИ-модератор DeepSeek</b> {info}."]
    v_ok, v_info = await detect_vision()
    lines.append(await photo_status_line(v_ok, v_info))
    return "\n".join(lines)


async def photo_status_line(v_ok: bool, v_info: str) -> str:
    """Честная строка о проверке фото: кто их реально проверяет."""
    from app.moderation_photo import photo_detector_available
    try:
        nudenet = await asyncio.to_thread(photo_detector_available)
    except Exception:
        nudenet = False
    if v_ok:
        return f"✅ Фото: ИИ {v_info}" + (" + NudeNet." if nudenet else ".")
    if nudenet:
        return f"✅ Фото: проверяет NudeNet (обнажёнка) + текст на фото. ИИ: {v_info}."
    return (f"⚠️ <b>Фото проверить некому</b>: NudeNet не загрузился, ИИ: {v_info}. "
            "Посты с фото будут ждать модераторов. Проверьте, что на Bothost хватает памяти "
            "(NudeNet нужно ~300 МБ) и установлен пакет nudenet.")
