"""
Автоматическая проверка фото на явную наготу (NudeNet, полностью бесплатно
и локально — модель уже идёт в комплекте пакета, интернет при работе не нужен).

Важно понимать границы применимости:
- Ловит только откровенную наготу (обнажённая грудь/гениталии/ягодицы) —
  никаких других категорий (насилие, наркотики и т.п.) не проверяет.
- НЕ умеет и не пытается определять возраст человека на фото — это
  сознательное решение: не существует бесплатного (да и вообще надёжного)
  способа сделать это без риска как пропустить нарушение, так и создать
  ложное обвинение. Именно поэтому любое фото, не попавшее под явный
  автоотказ, обязательно уходит на ручную модерацию (см. handlers/posting.py) —
  автоматика здесь только фильтрует самый очевидный треш, а не заменяет
  человека в вопросах, которые он один может решить ответственно.
"""
import asyncio
import gc
import io
import logging
import threading
import time
from typing import List, Optional, Tuple

from app.runtime_settings import get as get_setting

logger = logging.getLogger(__name__)

# Классы NudeNet, которые считаем однозначно откровенными.
# Специально не включены MALE_BREAST_EXPOSED / BELLY_EXPOSED / FEET_EXPOSED /
# ARMPITS_EXPOSED / FACE_* — это бытовые фото (пляж, спорт и т.п.), а не то,
# что реально запрещают правила канала.
EXPLICIT_CLASSES = {
    "FEMALE_BREAST_EXPOSED",
    "FEMALE_GENITALIA_EXPOSED",
    "MALE_GENITALIA_EXPOSED",
    "BUTTOCKS_EXPOSED",
    "ANUS_EXPOSED",
}

_detector = None
_detector_lock = threading.Lock()
# После неудачной загрузки — пауза и новая попытка (а не отключение до
# перезапуска, как раньше: один сбой при повторной загрузке после простоя
# навсегда выключал проверку фото, и все фото уходили модераторам).
_retry_at = 0.0
_fail_streak = 0
_RETRY_MIN, _RETRY_MAX = 30.0, 600.0
_last_used = 0.0
_last_error: Optional[str] = None
# Одновременно — только одна проверка: две параллельные копии ONNX-инференса
# на 2 vCPU / 1 ГБ RAM дают пик памяти и не ускоряют работу.
_detect_lock = threading.Lock()


def _get_detector(force_retry: bool = False):
    """Ленивая загрузка модели (thread-safe) с повторными попытками."""
    global _detector, _retry_at, _fail_streak, _last_error
    if _detector is not None:
        return _detector
    if not force_retry and time.monotonic() < _retry_at:
        return None

    with _detector_lock:
        if _detector is not None:
            return _detector
        try:
            from nudenet import NudeDetector
            _detector = NudeDetector()
            _fail_streak, _retry_at, _last_error = 0, 0.0, None
            logger.info("NudeNet: модель загружена")
        except Exception as e:
            _fail_streak += 1
            _last_error = f"{type(e).__name__}: {e}"[:200]
            pause = min(_RETRY_MAX, _RETRY_MIN * 2 ** (_fail_streak - 1))
            _retry_at = time.monotonic() + pause
            logger.exception("NudeNet не загрузился (попытка %s), повтор через %d с", _fail_streak, pause)
    return _detector


def last_error() -> Optional[str]:
    return _last_error


def _reset_detector() -> None:
    global _detector
    with _detector_lock:
        _detector = None
    gc.collect()


def _detect_sync(image_bytes: bytes) -> Optional[List[dict]]:
    """Результат детекции или None, если проверить не удалось."""
    global _last_used
    with _detect_lock:
        for attempt in (1, 2):
            detector = _get_detector(force_retry=attempt == 2)
            if detector is None:
                return None
            _last_used = time.monotonic()
            try:
                return detector.detect(image_bytes)
            except Exception:
                # Сломанная сессия ONNX — перезагружаем модель и пробуем ещё раз.
                logger.exception("NudeNet: ошибка проверки (попытка %s) — перезагружаю модель", attempt)
                _reset_detector()
            finally:
                _last_used = time.monotonic()
        return None


def release_if_idle(idle_seconds: float) -> bool:
    """Выгружает модель из памяти (только по нехватке памяти — см.
    alerts.check_memory; по простою модель больше не выгружается).
    Следующая проверка загрузит её заново. True — если выгружена."""
    global _detector
    if _detector is None or time.monotonic() - _last_used < idle_seconds:
        return False
    if not _detect_lock.acquire(blocking=False):
        return False  # прямо сейчас идёт проверка
    try:
        with _detector_lock:
            if _detector is None:
                return False
            _detector = None
    finally:
        _detect_lock.release()
    gc.collect()
    logger.info("NudeNet выгружен из памяти")
    return True


def _probe_image() -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (200, 180, 160)).save(buf, "JPEG")
    return buf.getvalue()


def self_test() -> bool:
    """Загружена ли модель и проходит ли проверку тестовой картинки."""
    return _detect_sync(_probe_image()) is not None


async def check_photo_nsfw_ex(image_bytes: bytes) -> Tuple[bool, bool, Optional[str], float]:
    """(проверено, is_explicit, class_name, score). проверено=False — NudeNet
    сейчас недоступен, фото НЕ проверено."""
    try:
        detections = await asyncio.to_thread(_detect_sync, image_bytes)
    except Exception:
        logger.exception("Ошибка при проверке фото через NudeNet")
        detections = None
    if detections is None:
        return False, False, None, 0.0

    best_class, best_score = None, 0.0
    for det in detections:
        if det["class"] in EXPLICIT_CLASSES and det["score"] > best_score:
            best_class, best_score = det["class"], det["score"]

    if best_class and best_score >= get_setting("NSFW_EXPLICIT_THRESHOLD"):
        return True, True, best_class, best_score
    return True, False, best_class, best_score


async def check_photo_nsfw(image_bytes: bytes) -> Tuple[bool, Optional[str], float]:
    """(is_explicit, class_name, score) — совместимость со старым кодом."""
    _, explicit, cls, score = await check_photo_nsfw_ex(image_bytes)
    return explicit, cls, score


def photo_detector_available() -> bool:
    """Доступен ли локальный детектор фото (при необходимости загружает его).
    Синхронная — вызывается через asyncio.to_thread()."""
    global _last_used
    _last_used = time.monotonic()
    return _get_detector() is not None
