"""
Планировщик автопубликации, ребалансировки дневной квоты и резервного
копирования БД.

Ничего не хранится в памяти процесса: расписание публикаций живёт в колонке
posts.scheduled_time, поэтому при падении и перезапуске бота ничего не
"забывается" — фоновый цикл просто продолжает проверять БД по таймеру.

Все "тонкие" параметры (окно публикации, дневной лимит, зазор между
слотами, интервал бэкапа) читаются через app.runtime_settings.get() КАЖДЫЙ
раз заново — это позволяет супер-администраторам менять их прямо в
админ-панели без перезапуска бота (см. handlers/settings_admin.py).
"""
import asyncio
import logging
import os
import random
from datetime import datetime, timedelta
from datetime import time as dt_time
from typing import Awaitable, Callable, Optional

import aiosqlite
from html import escape as _esc

from app.config import DB_NAME, TIMEZONE, BACKUP_DIR
from app.runtime_settings import get as get_setting
from app.database import (
    get_queue_count_for_date, get_scheduled_times_for_date,
    get_published_count_for_date, get_due_posts, get_future_scheduled_posts,
    approve_and_schedule,
)

logger = logging.getLogger(__name__)


def _window_bounds(target_date, now: Optional[datetime] = None):
    """Возвращает (нижняя граница слота, конец окна) для указанной даты,
    с учётом того, что для СЕГОДНЯ нижняя граница не может быть раньше
    текущего момента (+2 минуты про запас)."""
    window_start = datetime.combine(
        target_date, dt_time(get_setting("PUBLISH_WINDOW_START_HOUR"), 0), tzinfo=TIMEZONE
    )
    window_end = datetime.combine(
        target_date, dt_time(get_setting("PUBLISH_WINDOW_END_HOUR"), get_setting("PUBLISH_WINDOW_END_MINUTE")),
        tzinfo=TIMEZONE,
    )
    if window_end <= window_start:
        window_end += timedelta(days=1)
    lower_bound = window_start
    if now is not None and target_date == now.date():
        lower_bound = max(window_start, now + timedelta(minutes=2))
    return lower_bound, window_end


async def _pick_slot_within_date(target_date, now: datetime) -> Optional[datetime]:
    """Подбирает случайный свободный слот СТРОГО в пределах указанной даты
    (без проверки дневного лимита — это ответственность вызывающего кода).
    None, если в этот день уже физически не осталось места/времени."""
    lower_bound, window_end = _window_bounds(target_date, now)
    if lower_bound >= window_end:
        return None

    date_str = target_date.isoformat()
    min_gap_seconds = get_setting("MIN_SLOT_GAP_MINUTES") * 60
    existing = [
        datetime.fromisoformat(t).replace(tzinfo=TIMEZONE)
        for t in await get_scheduled_times_for_date(date_str)
    ]

    span_seconds = int((window_end - lower_bound).total_seconds())
    for _ in range(80):
        candidate = lower_bound + timedelta(seconds=random.randint(0, span_seconds))
        if all(abs((candidate - e).total_seconds()) >= min_gap_seconds for e in existing):
            return candidate

    return None


async def pick_schedule_slot() -> datetime:
    """Подбирает случайное время публикации в пределах окна (по умолчанию
    8:00-23:59 по Новосибирску), учитывая дневной лимит публикаций и
    минимальный зазор между уже занятыми слотами. Если день заполнен —
    переносит на ближайший свободный день."""
    now = datetime.now(TIMEZONE)
    target_date = now.date()

    _, window_end_today = _window_bounds(target_date, now=None)
    if now >= window_end_today:
        target_date += timedelta(days=1)

    for _ in range(366):  # защита от неожиданного бесконечного цикла
        date_str = target_date.isoformat()
        queued = await get_queue_count_for_date(date_str)
        published = await get_published_count_for_date(date_str)

        if queued + published >= get_setting("DAILY_PUBLISH_LIMIT"):
            target_date += timedelta(days=1)
            continue

        slot = await _pick_slot_within_date(target_date, now)
        if slot is not None:
            return slot

        target_date += timedelta(days=1)

    return datetime.now(TIMEZONE) + timedelta(hours=1)


async def publisher_loop(publish_func: Callable[[int], Awaitable[None]]) -> None:
    """Фоновая задача: раз в 30 секунд публикует посты, время которых подошло."""
    while True:
        try:
            due_ids = await get_due_posts()
            for post_id in due_ids:
                try:
                    await publish_func(post_id)
                except Exception:
                    logger.exception(f"Ошибка автопубликации поста #{post_id}")
        except Exception:
            logger.exception("Ошибка в цикле автопубликации")
        await asyncio.sleep(30)


async def rebalance_daily_queue() -> int:
    """Если сегодня опубликовано+запланировано меньше дневного лимита
    (например, из-за удалённых постов или переноса на другие дни при
    перегрузке очереди) — подтягивает на сегодня ближайшие по времени
    посты, изначально запланированные на будущие дни. Возвращает, сколько
    постов было перенесено."""
    now = datetime.now(TIMEZONE)
    today = now.date()

    _, window_end_today = _window_bounds(today, now=None)
    if now >= window_end_today:
        return 0  # окно публикации на сегодня уже закрыто, переносить некуда

    today_str = today.isoformat()
    daily_limit = get_setting("DAILY_PUBLISH_LIMIT")
    moved = 0

    while True:
        published_today = await get_published_count_for_date(today_str)
        queued_today = await get_queue_count_for_date(today_str)
        shortfall = daily_limit - (published_today + queued_today)
        if shortfall <= 0:
            break

        candidates = await get_future_scheduled_posts(today_str, limit=shortfall)
        if not candidates:
            break

        progressed = False
        for post_id in candidates:
            slot = await _pick_slot_within_date(today, now)
            if slot is None:
                break
            await approve_and_schedule(post_id, slot)
            moved += 1
            progressed = True
            logger.info(f"Ребалансировка очереди: пост #{post_id} перенесён на сегодня ({slot.isoformat()})")

        if not progressed:
            break

    return moved


async def rebalance_loop() -> None:
    """Фоновая задача: периодически проверяет, не образовалась ли нехватка
    публикаций за сегодня (удаление поста, недобор постов днём и т.п.), и
    подтягивает посты с будущих дней, чтобы дневная квота выполнялась."""
    while True:
        try:
            moved = await rebalance_daily_queue()
            if moved:
                logger.info(f"Ребалансировка очереди: перенесено на сегодня {moved} пост(ов)")
        except Exception:
            logger.exception("Ошибка в цикле ребалансировки дневной квоты")
        await asyncio.sleep(900)  # каждые 15 минут


def _backup_sync(target_path: str) -> None:
    """Консистентная копия БД через SQLite Online Backup API.

    Раньше файл копировался через shutil.copy2 прямо во время работы бота:
    если в этот момент шла запись, резервная копия могла оказаться
    повреждённой (а WAL-журнал в неё не попадал вовсе). backup() делает
    корректный снимок даже при параллельной записи.
    """
    import sqlite3

    tmp_path = target_path + ".part"
    src = sqlite3.connect(DB_NAME, timeout=30)
    try:
        dst = sqlite3.connect(tmp_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    os.replace(tmp_path, target_path)


async def make_backup() -> str:
    """Делает консистентный снимок БД в BACKUP_DIR, ротируя старые копии
    (оставляя последние BACKUP_KEEP_LAST)."""
    os.makedirs(BACKUP_DIR, exist_ok=True)

    timestamp = datetime.now(TIMEZONE).strftime("%Y%m%d_%H%M%S")
    backup_path = os.path.join(BACKUP_DIR, f"smotrbot_{timestamp}.db")
    # Копирование большого файла — блокирующая операция, выполняем в потоке,
    # чтобы бот продолжал отвечать пользователям.
    await asyncio.to_thread(_backup_sync, backup_path)
    logger.info(f"Резервная копия БД сохранена: {backup_path}")

    backups = sorted(
        f for f in os.listdir(BACKUP_DIR) if f.startswith("smotrbot_") and f.endswith(".db")
    )
    keep_last = get_setting("BACKUP_KEEP_LAST")
    while len(backups) > keep_last:
        oldest = backups.pop(0)
        try:
            os.remove(os.path.join(BACKUP_DIR, oldest))
        except OSError:
            pass

    return backup_path


async def backup_loop() -> None:
    """Фоновая задача: периодически создаёт резервную копию БД."""
    while True:
        try:
            await make_backup()
        except Exception:
            logger.exception("Ошибка при резервном копировании БД")
        await asyncio.sleep(get_setting("BACKUP_INTERVAL_MINUTES") * 60)

async def _process_ad_expiry(ad_id: int, channel_message_id: int, expires_at, pin_expires_at, now) -> None:
    """Срок рекламы или её закрепа истёк."""
    from app.advertising_service import remove_ad, unpin_ad_message
    from app.database import finish_advertising_expiry
    expires = datetime.fromisoformat(expires_at) if expires_at else None
    pin_expires = datetime.fromisoformat(pin_expires_at) if pin_expires_at else None

    if expires and now >= expires:
        ok, error = await remove_ad(ad_id)
        if ok:
            logger.info("Рекламный пост #%s удалён по истечении срока", ad_id)
            return
        # Повтор каждые 20 секунд, предупреждение — не чаще раза в 6 часов.
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
        from app.alerts import notify_admins
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Попробовать снова", callback_data=f"ad_delete_yes:{ad_id}")],
            [InlineKeyboardButton(text="✅ Я удалил вручную", callback_data=f"ad_mark_deleted:{ad_id}")],
        ])
        if await notify_admins(
            f"⚠️ <b>Не удаётся удалить рекламный пост #{ad_id}</b> по истечении срока.\n"
            f"<code>{_esc((error or '')[:200])}</code>\n\n"
            "Дайте боту в канале право «Удаление сообщений» или удалите пост вручную "
            "и нажмите «Я удалил вручную».",
            key=f"ad_delete_{ad_id}", cooldown=6 * 3600, reply_markup=kb,
        ):
            logger.warning("Не удалось удалить рекламный пост #%s: %s", ad_id, error)
    elif pin_expires and now >= pin_expires:
        if await unpin_ad_message(channel_message_id):
            await finish_advertising_expiry(ad_id, deleted=False)
            logger.info("С рекламного поста #%s снят закреп по истечении срока", ad_id)
        else:
            from app.alerts import notify_admins
            await notify_admins(
                f"⚠️ Не удаётся снять закреп с рекламы #{ad_id}. Дайте боту право "
                "«Закрепление сообщений» в канале или снимите закреп вручную.",
                key=f"ad_unpin_{ad_id}", cooldown=6 * 3600,
            )


async def advertising_expiry_loop() -> None:
    """Единый фоновой обработчик рекламных постов, временных подписок и рассылок.

    Все даты хранятся в TIMEZONE (Asia/Novosibirsk по умолчанию). Состояние
    идемпотентно хранится в SQLite, поэтому перезапуск бота не теряет таймеры.
    """
    from app.loader import bot
    from app.database import (
        get_due_advertising_posts,
        expire_advertising_subscriptions, get_due_advertising_broadcasts,
        claim_advertising_broadcast, finish_advertising_broadcast,
        claim_advertising_delivery, finish_advertising_delivery,
        retry_advertising_delivery, get_advertising_delivery_stats,
        get_all_users,
    )
    from app.runtime_settings import get as get_setting

    while True:
        try:
            now = datetime.now(TIMEZONE)
            await expire_advertising_subscriptions(now)

            # Отложенные публикации рекламы.
            from app.handlers.advertising import publish_due_scheduled_ads
            await publish_due_scheduled_ads()

            # Сначала выполняем запланированные рассылки. Рассылка делается
            # копированием исходного сообщения, поэтому Telegram-разметка и медиа
            # не пересобираются вручную.
            due_broadcasts = await get_due_advertising_broadcasts(now)
            for bid, ad_id, seq, scheduled_at, channel_message_id in due_broadcasts:
                if not await claim_advertising_broadcast(bid):
                    continue
                transient_error = None
                try:
                    from app.advertising_service import buttons_markup
                    from app.database import get_ad
                    markup = buttons_markup(((await get_ad(ad_id)) or {}).get("buttons"))
                    user_ids = await get_all_users()
                    for user_id in user_ids:
                        if not await claim_advertising_delivery(bid, user_id):
                            continue
                        try:
                            # Рассылка идёт из уже опубликованного сообщения в канале.
                            # Поэтому удаление/очистка исходного сообщения администратора
                            # больше не ломает запланированную рекламу.
                            await bot.copy_message(
                                chat_id=user_id,
                                from_chat_id=get_setting("MAIN_CHANNEL_ID"),
                                message_id=channel_message_id,
                                reply_markup=markup,  # copy_message кнопки не переносит
                            )
                            await finish_advertising_delivery(bid, user_id, True)
                        except Exception as e:
                            retry_after = getattr(e, "retry_after", None)
                            if retry_after:
                                transient_error = str(e)
                                await retry_advertising_delivery(bid, user_id, transient_error)
                                try:
                                    await asyncio.sleep(float(retry_after) + 0.5)
                                except Exception:
                                    pass
                            else:
                                # Запрещённые/удалившие чат пользователи не должны
                                # заставлять всю рассылку бесконечно повторяться.
                                name = e.__class__.__name__
                                if name in {"TelegramForbiddenError", "TelegramBadRequest", "TelegramNotFound"}:
                                    await finish_advertising_delivery(bid, user_id, False, str(e))
                                else:
                                    transient_error = str(e)
                                    await retry_advertising_delivery(bid, user_id, transient_error)
                            logger.warning("Рекламная рассылка #%s: пользователь %s: %s", bid, user_id, e)
                        await asyncio.sleep(0.05)

                    stats = await get_advertising_delivery_stats(bid)
                    pending = stats.get("pending", 0) + stats.get("sending", 0)
                    if pending:
                        await finish_advertising_broadcast(bid, transient_error or "Остались пользователи для повторной доставки")
                    else:
                        await finish_advertising_broadcast(bid)
                    logger.info(
                        "Рекламная рассылка #%s (ad #%s, #%s): sent=%s failed=%s pending=%s",
                        bid, ad_id, seq, stats.get("sent", 0), stats.get("failed", 0), pending,
                    )
                except Exception as e:
                    await finish_advertising_broadcast(bid, str(e))
                    logger.exception("Ошибка рекламной рассылки #%s", bid)

            due = await get_due_advertising_posts(now)
            for ad_id, channel_message_id, expires_at, pin_expires_at in due:
                if not channel_message_id:
                    continue
                try:
                    await _process_ad_expiry(ad_id, channel_message_id, expires_at, pin_expires_at, now)
                except Exception:
                    logger.exception("Ошибка обработки срока рекламного поста #%s", ad_id)
        except Exception:
            logger.exception("Ошибка в цикле рекламных публикаций")
        await asyncio.sleep(20)



LOG_RETENTION_DAYS = int(os.getenv("LOG_RETENTION_DAYS", "90") or 90)
# Максимальный суммарный объём бэкапов (МБ). Диск на тарифе — 5 ГБ, а
# 48 копий большой базы могут занять его целиком.
BACKUP_MAX_TOTAL_MB = int(os.getenv("BACKUP_MAX_TOTAL_MB", "1024") or 1024)
# Выгрузка NudeNet по простою выключена (0): после выгрузки модель могла не
# загрузиться обратно, и все фото уходили людям. Включать (секунды) — только
# если памяти совсем не хватает.
NUDENET_IDLE_UNLOAD_SECONDS = int(os.getenv("NUDENET_IDLE_UNLOAD_SECONDS", "0") or 0)
# Как часто проверять, что NudeNet жив (секунды).
NUDENET_HEALTH_SECONDS = int(os.getenv("NUDENET_HEALTH_SECONDS", "600") or 600)


class _NudeNetHealth:
    """Прогрев при запуске, проверка раз в NUDENET_HEALTH_SECONDS,
    перезагрузка при сбое, перепроверка ждавших фото после восстановления."""

    def __init__(self) -> None:
        self.last_check = None   # loop.time() последней проверки
        self.down_since = None   # loop.time() начала сбоя
        self.alerted = False

    async def tick(self, now: float) -> None:
        if self.last_check is not None and now - self.last_check < (
                NUDENET_HEALTH_SECONDS if self.down_since is None else 60):
            return
        self.last_check = now
        from app import moderation_photo as mp
        ok = await asyncio.to_thread(mp.self_test)
        if ok:
            if self.down_since is not None:
                logger.info("NudeNet снова работает")
                if self.alerted:
                    from app.alerts import notify_admins
                    await notify_admins("✅ <b>Проверка фото снова работает</b> (NudeNet).",
                                        key="nudenet_up", cooldown=0)
            self.down_since, self.alerted = None, False
            from app.services import recheck_photo_waiting_posts
            n = await recheck_photo_waiting_posts()
            if n:
                logger.info("Перепроверено фото-постов после восстановления NudeNet: %s", n)
            return
        if self.down_since is None:
            self.down_since = now
        logger.warning("NudeNet не работает: %s", mp.last_error())
        if not self.alerted and now - self.down_since >= 600:
            self.alerted = True
            from app.alerts import notify_admins
            await notify_admins(
                "📷 <b>Проверка фото (NudeNet) не работает 10+ минут.</b>\n"
                f"Ошибка: <code>{(mp.last_error() or 'нет памяти/модели')[:150]}</code>\n"
                "Бот сам пытается перезапустить её каждую минуту; фото пока проверяет "
                "ИИ по фото, если он подключён, иначе — модераторы. Модели нужно ~300 МБ RAM.",
                key="nudenet_down", cooldown=6 * 3600,
            )


_nudenet_health = _NudeNetHealth()


def _enforce_backup_size_limit() -> int:
    if not os.path.isdir(BACKUP_DIR):
        return 0
    files = sorted(
        os.path.join(BACKUP_DIR, f) for f in os.listdir(BACKUP_DIR)
        if f.startswith("smotrbot_") and f.endswith(".db")
    )
    limit = BACKUP_MAX_TOTAL_MB * 1024 * 1024
    removed = 0
    # Самую свежую копию не удаляем никогда.
    while len(files) > 1 and sum(os.path.getsize(f) for f in files) > limit:
        try:
            os.remove(files.pop(0))
            removed += 1
        except OSError:
            break
    return removed


async def maintenance_loop() -> None:
    """Обслуживание для небольшого тарифа (1 ГБ RAM / 5 ГБ диска):
    - прогрев и проверка NudeNet (перезагрузка при сбое);
    - раз в сутки — чистка старых логов и ограничение объёма бэкапов."""
    from app.config import LOW_MEMORY_MODE
    from app.database import prune_logs
    from app.moderation_photo import release_if_idle

    last_daily = 0.0
    while True:
        try:
            if LOW_MEMORY_MODE and NUDENET_IDLE_UNLOAD_SECONDS > 0:
                await asyncio.to_thread(release_if_idle, NUDENET_IDLE_UNLOAD_SECONDS)
            try:
                await _nudenet_health.tick(asyncio.get_running_loop().time())
            except Exception:
                logger.exception("Ошибка проверки NudeNet")
            from app.handlers.post_pin import unpin_expired
            await unpin_expired()
            from app.autoban import release_expired_bans
            from app.loader import bot
            await release_expired_bans(bot)
            now = asyncio.get_running_loop().time()
            if now - last_daily >= 24 * 3600 or last_daily == 0.0:
                last_daily = now
                deleted = await prune_logs(LOG_RETENTION_DAYS)
                removed = await asyncio.to_thread(_enforce_backup_size_limit)
                if deleted or removed:
                    logger.info("Обслуживание: удалено логов %s, старых бэкапов %s", deleted, removed)
        except Exception:
            logger.exception("Ошибка в цикле обслуживания")
        await asyncio.sleep(60)
