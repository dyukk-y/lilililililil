"""
Конфигурация бота.

Все значения читаются из переменных окружения (.env). Никаких реальных
ID чатов/токенов/админов в коде не хранится — используйте .env.example
как шаблон и создайте свой .env (он не должен коммититься в git).
"""
import os
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()


def _required(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise ValueError(
            f"Переменная окружения {name} обязательна. "
            f"Скопируйте .env.example в .env и заполните значения."
        )
    return value


def _required_int(name: str) -> int:
    return int(_required(name))


def _optional_int(name: str, default: int = 0) -> int:
    value = os.getenv(name)
    return int(value) if value else default


def _optional_float(name: str, default: float) -> float:
    value = os.getenv(name)
    return float(value) if value else default


# ================== ОБЯЗАТЕЛЬНЫЕ ПЕРЕМЕННЫЕ ==================
BOT_TOKEN = _required("BOT_TOKEN")
MAIN_CHANNEL_ID = _required_int("MAIN_CHANNEL_ID")
COMMENTS_CHAT_ID = _optional_int("COMMENTS_CHAT_ID")

# ================== НЕОБЯЗАТЕЛЬНЫЕ ПЕРЕМЕННЫЕ ==================
MODERATORS_CHAT_ID = _optional_int("MODERATORS_CHAT_ID")
MODERATORS_TOPIC_ID = _optional_int("MODERATORS_TOPIC_ID")

ADMINS_CHAT_ID = _optional_int("ADMINS_CHAT_ID")
ADMINS_TOPIC_ID = _optional_int("ADMINS_TOPIC_ID")

# Список ID администраторов через запятую, например: "111111,222222"
_ADMINS_STR = os.getenv("ADMINS", "")
# Нормализуем список администраторов: допускаются пробелы, переносы строк
# и случайный BOM в начале .env. Это особенно важно после ручного редактирования
# файла на Windows/через панель хостинга.
ADMINS = []
for _uid in _ADMINS_STR.replace("\ufeff", "").replace("\n", ",").split(","):
    _uid = _uid.strip()
    if not _uid:
        continue
    try:
        ADMINS.append(int(_uid))
    except ValueError as exc:
        raise ValueError(f"Некорректный Telegram user_id в ADMINS: {_uid!r}") from exc
if not ADMINS:
    raise ValueError(
        "Переменная окружения ADMINS обязательна и должна содержать "
        "хотя бы один Telegram user_id администратора."
    )

MODERATORS: list[int] = []

# ================== ПОСТОЯННОЕ ХРАНИЛИЩЕ ==================
# Как в проекте sgugit: все данные бота (база, бэкапы, лог) живут в папке
# data рядом с кодом — в контейнере это /app/data, которую Bothost сохраняет
# между обновлениями (Persistent Storage). Всё, что лежит вне неё, стирается
# при каждом деплое.
#
# Раньше README называл значением по умолчанию просто «smotrbot.db». Если
# так и указать DB_NAME в панели, файл оказывался в /app/smotrbot.db — вне
# постоянной папки — и база «слетала» при каждом передеплое. Теперь любой
# относительный путь (smotrbot.db, data/smotrbot.db) кладётся в DATA_DIR.
_PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.abspath(os.getenv("DATA_DIR", "").strip() or os.path.join(_PROJECT_DIR, "data"))


def in_data_dir(value: str | None, default_name: str) -> str:
    """Относительный путь -> внутри DATA_DIR; абсолютный — как есть."""
    value = (value or "").strip() or default_name
    if value.startswith("sqlite:///"):  # формат DATABASE_URL из sgugit
        value = value[len("sqlite:///"):]
    if os.path.isabs(value):
        return value
    parts = [p for p in value.replace("\\", "/").split("/") if p and p != "."]
    if parts and parts[0] == "data":
        parts = parts[1:]
    return os.path.join(DATA_DIR, *(parts or [default_name]))


DB_NAME = in_data_dir(os.getenv("DB_NAME"), "smotrbot.db")


def outside_data_dir(path: str) -> bool:
    try:
        return os.path.commonpath([os.path.abspath(path), DATA_DIR]) != DATA_DIR
    except ValueError:
        return True

# Список обязательных подписок подгружается из БД при старте
# (см. app.database.load_subscriptions_from_db). Здесь — лишь
# начальное состояние, список мутируется НА МЕСТЕ (не переприсваивается),
# чтобы все модули, импортировавшие его, видели актуальные данные.
REQUIRED_SUBSCRIPTIONS: list[dict] = []

# ================== АВТОПУБЛИКАЦИЯ ==================
# Все "плавающие" даты/окна публикации считаются по этому часовому поясу,
# независимо от того, в каком часовом поясе находится сам сервер.
TIMEZONE = ZoneInfo(os.getenv("PUBLISH_TIMEZONE", "Asia/Novosibirsk"))

# Окно публикации в течение дня (по TIMEZONE)
PUBLISH_WINDOW_START_HOUR = _optional_int("PUBLISH_WINDOW_START_HOUR", 8)
PUBLISH_WINDOW_END_HOUR = _optional_int("PUBLISH_WINDOW_END_HOUR", 23)
PUBLISH_WINDOW_END_MINUTE = _optional_int("PUBLISH_WINDOW_END_MINUTE", 59)

# Сколько постов максимум публикуется за один день
DAILY_PUBLISH_LIMIT = _optional_int("DAILY_PUBLISH_LIMIT", 10)
USER_DAILY_POST_LIMIT = _optional_int("USER_DAILY_POST_LIMIT", 5)
MAX_POST_LENGTH = _optional_int("MAX_POST_LENGTH", 100)

# ================== ЛОКАЛЬНЫЙ БЕСПЛАТНЫЙ ИИ ==================
# RAM-friendly defaults: L3 is substantially smaller than L12 while retaining
# multilingual semantic classification. The model is loaded lazily on the
# first text that actually needs semantic analysis.
LOCAL_AI_MODEL = os.getenv("LOCAL_AI_MODEL", "disabled")
LOCAL_AI_REQUIRED = os.getenv("LOCAL_AI_REQUIRED", "false").lower() in ("1", "true", "yes", "on")
AI_SHADOW_MODE = 1 if os.getenv("AI_SHADOW_MODE", "false").lower() in ("1", "true", "yes", "on") else 0
LOCAL_AI_PRELOAD = os.getenv("LOCAL_AI_PRELOAD", "false").lower() in ("1", "true", "yes", "on")
LOCAL_AI_MAX_LENGTH = _optional_int("LOCAL_AI_MAX_LENGTH", 128)
LOCAL_AI_THREADS = _optional_int("LOCAL_AI_THREADS", 1)

# NudeNet is also loaded lazily. In low-memory mode it is released after each
# photo batch instead of occupying RAM continuously between submissions.
LOW_MEMORY_MODE = os.getenv("LOW_MEMORY_MODE", "true").lower() in ("1", "true", "yes", "on")

# Минимальный зазор между временем публикации двух постов (минуты) —
# чтобы случайные слоты не "слипались" в один момент
MIN_SLOT_GAP_MINUTES = _optional_int("MIN_SLOT_GAP_MINUTES", 20)

# ================== АВТОМОДЕРАЦИЯ ==================
# Если похожий текст (нечёткое сравнение) уже встречался в базе
# столько раз или больше — новый пост автоматически отклоняется.
DUPLICATE_REPEAT_LIMIT = _optional_int("DUPLICATE_REPEAT_LIMIT", 5)
# Порог "похожести" текстов (0..1) для нечёткого сравнения дубликатов.
DUPLICATE_SIMILARITY_THRESHOLD = _optional_float("DUPLICATE_SIMILARITY_THRESHOLD", 0.87)
# Почти одинаковый текст снова разрешён после этого окна. Это важно для канала:
# один и тот же пользователь может повторно спросить о человеке через 2–3 дня.
DUPLICATE_LOOKBACK_HOURS = _optional_int("DUPLICATE_LOOKBACK_HOURS", 72)
PHOTO_DUPLICATE_LOOKBACK_HOURS = _optional_int("PHOTO_DUPLICATE_LOOKBACK_HOURS", 72)
# Повтор за сегодня: тот же вопрос о посёлке (каток, горка…), тот же человек
# или почти тот же текст уже есть в канале/очереди сегодня — пост отклоняется.
DUPLICATE_TODAY = int(os.getenv("DUPLICATE_TODAY", "true").strip().lower() in ("1", "true", "yes", "on"))
DUPLICATE_TODAY_SIMILARITY = _optional_float("DUPLICATE_TODAY_SIMILARITY", 0.8)

# ================== РЕЗЕРВНОЕ КОПИРОВАНИЕ БД ==================
BACKUP_DIR = in_data_dir(os.getenv("BACKUP_DIR"), "backups")
# Копия базы в Telegram: одно сообщение у владельца (первый из SUPER_ADMINS,
# иначе первый из ADMINS), файл в нём обновляется. Сообщение закрепляется —
# по нему бот сам восстановит базу, если папка data окажется пустой.
TELEGRAM_BACKUP = 0 if os.getenv("TELEGRAM_BACKUP", "true").lower() in ("0", "false", "no", "off") else 1
AUTO_RESTORE = 0 if os.getenv("AUTO_RESTORE", "true").lower() in ("0", "false", "no", "off") else 1
BACKUP_INTERVAL_MINUTES = _optional_int("BACKUP_INTERVAL_MINUTES", 60)
BACKUP_KEEP_LAST = _optional_int("BACKUP_KEEP_LAST", 48)

# ================== NSFW-ПРОВЕРКА ФОТО (NudeNet) ==================
# Явная нагота с уверенностью выше порога -> автоматический отказ.
# Любое другое фото (не прошедшее порог явного отказа) НЕ публикуется
# автоматически — всегда уходит на обязательную ручную модерацию,
# т.к. возраст на фото автоматика оценить надёжно не может.
NSFW_EXPLICIT_THRESHOLD = _optional_float("NSFW_EXPLICIT_THRESHOLD", 0.65)

# ================== ЗАЯВКИ НА УДАЛЕНИЕ ПОСТА ==================
# Кому уходит заявка на удаление, если инициатор не автор поста и не
# упомянут в его тексте. ID через запятую.
_DELETION_REVIEWERS_STR = os.getenv("DELETION_REVIEWERS", "")
DELETION_REVIEWERS = [int(uid.strip()) for uid in _DELETION_REVIEWERS_STR.split(",") if uid.strip()]
DELETION_REQUEST_TIMEOUT_HOURS = _optional_int("DELETION_REQUEST_TIMEOUT_HOURS", 24)

# ================== ОБЩИЙ СРОК РУЧНОЙ МОДЕРАЦИИ ==================
# Если пост ушёл на ручную модерацию (фото, либо текст без ключевых фраз
# для автопубликации) и за это время никто из модераторов не принял
# решение — пост автоматически отклоняется.
MODERATION_TIMEOUT_HOURS = _optional_int("MODERATION_TIMEOUT_HOURS", 24)

# ================== ПЛАТНАЯ РАСШИФРОВКА АВТОРА (Telegram Stars) ==================
AUTHOR_LOOKUP_PRICE_STARS = _optional_int("AUTHOR_LOOKUP_PRICE_STARS", 100)

# ================== ПЛАТНОЕ УСКОРЕНИЕ ПРОВЕРКИ (Telegram Stars) ==================
PRIORITY_BOOST_PRICE_STARS = _optional_int("PRIORITY_BOOST_PRICE_STARS", 50)

# ================== ПЛАТНАЯ РАЗБЛОКИРОВКА (бот/канал/комментарии, Telegram Stars) ==================
UNLOCK_PRICE_STARS = _optional_int("UNLOCK_PRICE_STARS", 50)

# ================== ПЛАТНОЕ ЗАКРЕПЛЕНИЕ СВОЕГО ПОСТА (Telegram Stars) ==================
# Цена за 1 час закрепа; варианты длительности — PIN_HOURS_OPTIONS.
PIN_PRICE_STARS_PER_HOUR = _optional_int("PIN_PRICE_STARS_PER_HOUR", 15)
PIN_HOURS_OPTIONS = (1, 3, 6, 12, 24)
# Цены закрепа по срокам «часы:звёзды» — чем дольше, тем дешевле час.
# Редактируется в админ-панели (⭐ Цены). PIN_PRICE_STARS_PER_HOUR больше
# не используется и оставлен только для совместимости со старыми .env.
PIN_PRICES = os.getenv("PIN_PRICES", "1:15,3:39,6:69,12:99,24:125")

# ================== ГАРАНТИЯ ПЛАТНОГО УСКОРЕНИЯ ==================
# Оплаченный пост должен быть проверен за столько часов, иначе звёзды
# возвращаются автоматически. Пока пост ждёт — администраторам приходят
# напоминания раз в PRIORITY_REMIND_MINUTES минут.
PRIORITY_GUARANTEE_HOURS = _optional_int("PRIORITY_GUARANTEE_HOURS", 3)
PRIORITY_REMIND_MINUTES = _optional_int("PRIORITY_REMIND_MINUTES", 60)

# ================== VIP-ПОДПИСКА (Telegram Stars, раз в 30 дней) ==================
VIP_PRICE_STARS = _optional_int("VIP_PRICE_STARS", 299)
VIP_FREE_REVEALS = _optional_int("VIP_FREE_REVEALS", 2)
VIP_PIN_DISCOUNT_PERCENT = _optional_int("VIP_PIN_DISCOUNT_PERCENT", 20)

# ================== ССЫЛКА «КУПИТЬ ЗВЁЗДЫ» РЯДОМ С КАЖДОЙ ОПЛАТОЙ ==================
STARS_SHOP_URL = os.getenv("STARS_SHOP_URL", "https://t.me/theyasha_bot?start=ref_6702947726")
STARS_SHOP_LABEL = os.getenv("STARS_SHOP_LABEL", "💫 Не хватает звёзд? Купить")

# ================== УВЕДОМЛЕНИЕ АВТОРУ О ПУБЛИКАЦИИ ==================
# 1 — автор получает сообщение «пост опубликован» со ссылкой на пост.
NOTIFY_AUTHOR_ON_PUBLISH = 0 if os.getenv("NOTIFY_AUTHOR_ON_PUBLISH", "true").lower() in ("0", "false", "no", "off") else 1

# «Богатые» сообщения Telegram (таблицы, заголовки) в админ-панели.
# При ошибке бот сам откатывается на обычный текст; 0 — выключить совсем.
RICH_MESSAGES = 0 if os.getenv("RICH_MESSAGES", "true").lower() in ("0", "false", "no", "off") else 1

# ================== АВТОПИЛОТ МОДЕРАЦИИ (см. app/autopilot.py) ==================
def _flag(name: str, default: str) -> int:
    return 0 if os.getenv(name, default).lower() in ("0", "false", "no", "off") else 1


AUTOPILOT_TEXT = _flag("AUTOPILOT_TEXT", "true")
# Полный автопилот: каждый пост проверяется по правилам канала и сразу
# одобряется или отклоняется. Человеку уходят только фото, которые
# невозможно проверить автоматически (анализатор фото недоступен).
AUTOPILOT_FULL = _flag("AUTOPILOT_FULL", "true")

# ИИ-модератор на внешней языковой модели (см. app/llm.py). Пусто — выключен.
LLM_API_URL = os.getenv("LLM_API_URL", "https://api.deepseek.com/v1").strip()
LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
LLM_MODEL = os.getenv("LLM_MODEL", "deepseek-chat").strip()
LLM_TIMEOUT = _optional_int("LLM_TIMEOUT", 25)
LLM_MODERATION = _flag("LLM_MODERATION", "true")
LLM_DAILY_LIMIT = _optional_int("LLM_DAILY_LIMIT", 3000)
# Проверка самих фото моделью, которая видит изображения (DeepSeek API их не
# видит). Пустая LLM_VISION_MODEL — выключено. Адрес и ключ по умолчанию те же.
LLM_VISION_MODEL = os.getenv("LLM_VISION_MODEL", "").strip()
LLM_VISION_URL = os.getenv("LLM_VISION_URL", "").strip() or LLM_API_URL
LLM_VISION_KEY = os.getenv("LLM_VISION_KEY", "").strip() or LLM_API_KEY
AUTOPILOT_DECIDE_HOURS = _optional_int("AUTOPILOT_DECIDE_HOURS", 2)
AUTOPILOT_TRUSTED_PHOTOS = _flag("AUTOPILOT_TRUSTED_PHOTOS", "true")
TRUSTED_MIN_PUBLISHED = _optional_int("TRUSTED_MIN_PUBLISHED", 5)

# ================== АВТОНАКАЗАНИЯ (см. app/autoban.py) ==================
AUTOBAN_ENABLED = _flag("AUTOBAN_ENABLED", "true")
AUTOBAN_VIOLATIONS = _optional_int("AUTOBAN_VIOLATIONS", 3)

# ================== СУПЕР-АДМИНИСТРАТОРЫ ==================
# Расширенные права: редактирование динамических настроек бота (цены,
# лимиты, ID чатов и т.д. — см. app/runtime_settings.py) и выгрузка
# списка пользователей в Excel. Это подмножество ADMINS с дополнительными
# правами, а не отдельный независимый список.
_SUPER_ADMINS_STR = os.getenv("SUPER_ADMINS", "")
SUPER_ADMINS = [int(uid.strip()) for uid in _SUPER_ADMINS_STR.split(",") if uid.strip()]

# ================== ПЕРВЫЙ КОММЕНТАРИЙ ПОД ПОСТОМ В КАНАЛЕ ==================
# Требует, чтобы к MAIN_CHANNEL_ID была привязана группа обсуждений и эта же
# группа была указана как COMMENTS_CHAT_ID — бот должен быть её участником.
#
# ВАЖНО про имена переменных: канонические имена — INTRO_COMMENT_*.
# На случай, если где-то в .env по ошибке использованы имена FIRST_COMMENT_*
# (так тоже логично было бы назвать), ниже это тоже поддерживается как
# запасной вариант — чтобы бот не "терял" настройки только из-за разницы в
# названии переменной.
def _env_with_alias(primary: str, alias: str, default: str) -> str:
    value = os.getenv(primary)
    if value is not None:
        return value
    value = os.getenv(alias)
    if value is not None:
        return value
    return default


INTRO_COMMENT_TEXT = _env_with_alias("INTRO_COMMENT_TEXT", "FIRST_COMMENT_TEXT", "🤝 Будьте вежливы друг к другу — уважайте собеседников и автора поста!")
INTRO_COMMENT_BTN1_LABEL = _env_with_alias("INTRO_COMMENT_BTN1_LABEL", "FIRST_COMMENT_BTN_OFFER_TEXT", "✍️ Предложить пост")
INTRO_COMMENT_BTN1_URL = _env_with_alias("INTRO_COMMENT_BTN1_URL", "FIRST_COMMENT_BTN_OFFER_URL", "https://t.me/smotrmaslyanino_bot")
INTRO_COMMENT_BTN2_LABEL = _env_with_alias("INTRO_COMMENT_BTN2_LABEL", "FIRST_COMMENT_BTN_STARS_TEXT", "⭐ Звёзды")
INTRO_COMMENT_BTN2_URL = _env_with_alias("INTRO_COMMENT_BTN2_URL", "FIRST_COMMENT_BTN_STARS_URL", "https://t.me/theyasha_bot?start=ref_6702947726")
INTRO_COMMENT_BTN3_LABEL = _env_with_alias("INTRO_COMMENT_BTN3_LABEL", "FIRST_COMMENT_BTN_VPN_TEXT", "🛡 VPN")
INTRO_COMMENT_BTN3_URL = _env_with_alias("INTRO_COMMENT_BTN3_URL", "FIRST_COMMENT_BTN_VPN_URL", "https://t.me/YashaVPN_robot")
