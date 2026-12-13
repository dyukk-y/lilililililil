"""
Сервисные функции, которым для работы нужен объект Bot (проверка подписки
через Telegram API, публикация в канал, отправка постов на ревью, удаление
постов по заявкам, поиск автора, приоритетное ускорение и т.д.). Отделены
от app.database, где лежат "чистые" операции с БД.
"""
import asyncio
from app.auth import is_admin as _is_admin
import logging
import re
from html import escape, unescape
from typing import Any, Dict, List, Optional, Tuple
from datetime import datetime, timedelta

from aiogram.exceptions import TelegramForbiddenError
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

import aiosqlite

from app.config import DB_NAME, REQUIRED_SUBSCRIPTIONS, TIMEZONE, ADMINS, DELETION_REVIEWERS, LOCAL_AI_REQUIRED
from app.runtime_settings import get as get_setting
from app.loader import bot
from app.decision_engine import evaluate
from app.media_analysis import analyze_media, phash_distance
from app.database import (
    get_post_by_id, update_post_message_ids, try_finalize_post, try_finalize_post_revert,
    claim_post_for_publishing, finish_publishing, fail_publishing, get_stuck_publishing_posts, get_stuck_intro_comments,
    log, approve_and_schedule, increment_mention_count, get_orphaned_moderation_posts,
    get_stuck_manual_review_posts, set_post_auto_status, set_channel_message_id,
    get_post_channel_message_id, mark_post_deleted, create_deletion_request,
    get_deletion_request, claim_deletion_request, reopen_deletion_request, get_expired_deletion_requests,
    set_deletion_request_admin_refs, get_username_by_user_id, has_auto_approve_trigger,
    set_post_review_deadline, get_expired_manual_review_posts, get_total_pending_count,
    get_post_by_channel_message_id, mark_intro_comment_posted, finish_intro_comment, reset_intro_comment_claim,
    record_ai_feedback, record_ai_correction, adjust_user_trust, get_ai_stats,
    get_user_trust_score, get_recent_photo_hashes, set_ai_analysis,
    get_active_advertising_subscriptions, expire_advertising_subscriptions, get_post_source,
)
from app.keyboards import (
    moderation_keyboard, deletion_reviewer_keyboard, deletion_resolved_keyboard,
    intro_comment_keyboard, disabled_moderation_keyboard,
)
from app.scheduler import pick_schedule_slot, rebalance_daily_queue
from app.moderation_photo import check_photo_nsfw, check_photo_nsfw_ex, photo_detector_available
from app.utils import CAPTION_LIMIT, TEXT_LIMIT, h, shorten
from app.tg_ui import SUCCESS, btn, send_with_effect, tg_time

logger = logging.getLogger(__name__)

_TAG_RE = re.compile(r"<[^>]+>")
_MENTION_RE = re.compile(r"@([A-Za-z0-9_]{5,32})")
_TME_PUBLIC_RE = re.compile(r"t\.me/([A-Za-z0-9_]+)/(\d+)")
_TME_PRIVATE_RE = re.compile(r"t\.me/c/(\d+)/(\d+)")

_channel_username_cache: Optional[str] = None
_bot_username_cache: Optional[str] = None


async def check_subscription(user_id: int) -> Tuple[bool, List[Dict[str, Any]]]:
    """Проверяет подписку пользователя на обязательные каналы и группы
    (работает и с открытыми, и с закрытыми — закрытые тоже проверяются
    через get_chat_member, для этого боту достаточно быть их участником/админом)."""
    unsubscribed = []
    # Временные рекламные подписки живут отдельно от постоянных и
    # автоматически исчезают после оплаченного срока.
    # Просроченные записи помечает фоновый advertising_expiry_loop, а выборка
    # ниже и так берёт только действующие (expires_at > now) — поэтому здесь
    # не нужна запись в БД на каждое сообщение пользователя.
    try:
        temporary_subs = await get_active_advertising_subscriptions()
    except Exception:
        logger.exception("Не удалось загрузить временные рекламные подписки")
        temporary_subs = []

    subscriptions = list(REQUIRED_SUBSCRIPTIONS) + temporary_subs
    seen = set()
    for sub in subscriptions:
        key = (sub.get("type"), str(sub.get("id")))
        if key in seen:
            continue
        seen.add(key)
        # Telegram Bot API не предоставляет способ проверить,
        # подписан ли пользователь на другого бота. Такой объект
        # показывается как обязательный переход, но не блокирует
        # пользователя навсегда. Каналы/группы проверяются реально.
        if sub.get("type") == "bot":
            continue

        try:
            chat_id = int(sub["id"])
            try:
                chat_member = await bot.get_chat_member(chat_id=chat_id, user_id=user_id)
                if chat_member.status in ("member", "administrator", "creator"):
                    continue
                unsubscribed.append(sub)
            except TelegramForbiddenError:
                logger.error(f"Бот не имеет прав для проверки {sub['type']} {sub['name']} (ID: {chat_id})")
                unsubscribed.append(sub)
            except Exception as e:
                logger.error(f"Ошибка при проверке подписки на {sub['type']} {sub['id']}: {e}")
                unsubscribed.append(sub)
        except ValueError:
            try:
                chat = await bot.get_chat(chat_id=sub["id"])
                chat_member = await bot.get_chat_member(chat_id=chat.id, user_id=user_id)
                if chat_member.status in ("member", "administrator", "creator"):
                    continue
                unsubscribed.append(sub)
            except Exception as e:
                logger.error(f"Ошибка при проверке подписки на {sub['type']} {sub['id']}: {e}")
                unsubscribed.append(sub)

    return len(unsubscribed) == 0, unsubscribed


async def notify_admins_outcome(post_id: int, status: str, reason: Optional[str] = None) -> None:
    """Отправляет администраторам ГОТОВЫЙ результат — пост уже опубликован
    или отклонён. Админы больше не видят пост в ожидании решения (это
    только у модераторов, см. send_post_for_review) — сюда попадает только
    финальный итог, с полной информацией об авторе и кнопкой "кто это сделал"."""
    try:
        admins_chat_id = get_setting("ADMINS_CHAT_ID")
        if not admins_chat_id:
            return

        async with aiosqlite.connect(DB_NAME) as db:
            cur = await db.execute("""
                SELECT p.text, p.photo, p.user_id, u.username, p.moderator_id
                FROM posts p
                LEFT JOIN users u ON p.user_id = u.user_id
                WHERE p.id=?
            """, (post_id,))
            row = await cur.fetchone()

            if not row:
                return

            text, photo, user_id, username, moderator_id = row

            if status == "published":
                header = f"✅ <b>Пост #{post_id} опубликован</b>"
                button_text = "👤 Кто опубликовал"
                callback_data = f"who_pub_{post_id}"
            elif status == "rejected":
                header = f"❌ <b>Пост #{post_id} отклонён</b>"
                button_text = "👤 Кто отклонил"
                callback_data = f"who_rej_{post_id}"
            else:
                return

            limit = CAPTION_LIMIT if photo else TEXT_LIMIT
            footer = (
                f"\n\n👤 <b>Автор:</b> @{h(username or 'без username')}\n"
                f"🆔 <b>ID автора:</b> <code>{user_id}</code>"
            )
            if status == "rejected" and reason:
                footer += f"\n📝 <b>Причина:</b> {h(shorten(reason, 300))}"
            # Текст поста обрезаем так, чтобы карточка гарантированно влезла
            # в лимит Telegram (1024 символа для подписи к фото).
            budget = max(50, limit - len(header) - len(footer) - 40)
            admin_text = (
                f"{header}\n\n"
                f"📄 <b>Текст:</b>\n{h(shorten(text or '', budget))}"
                f"{footer}"
            )

            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=button_text, callback_data=callback_data),
                 btn("📋 ID автора", copy=user_id)],
            ] + ([[btn("✅ Всё-таки опубликовать", f"force_pub_{post_id}", style=SUCCESS)]]
                 if status == "rejected"
                 # «ИИ ошибся» = «зря опубликовано» — только под опубликованными.
                 else [[InlineKeyboardButton(text="🤖 ИИ ошибся", callback_data=f"ai_error_{post_id}")]]))
            topic_id = get_setting("ADMINS_TOPIC_ID") or None

            try:
                if photo:
                    await bot.send_photo(
                        chat_id=admins_chat_id, message_thread_id=topic_id, photo=photo,
                        caption=admin_text, parse_mode="HTML", reply_markup=kb,
                    )
                else:
                    await bot.send_message(
                        chat_id=admins_chat_id, message_thread_id=topic_id,
                        text=admin_text, parse_mode="HTML", reply_markup=kb,
                    )
            except Exception as e:
                logger.warning(f"Не удалось отправить с темой в чат админов: {e}. Пробую без темы.")
                try:
                    if photo:
                        await bot.send_photo(admins_chat_id, photo, caption=admin_text, parse_mode="HTML", reply_markup=kb)
                    else:
                        await bot.send_message(admins_chat_id, admin_text, parse_mode="HTML", reply_markup=kb)
                except Exception as e2:
                    logger.error(f"Критическая ошибка отправки итога поста #{post_id} администраторам: {e2}")

    except Exception as e:
        logger.error(f"Ошибка отправки итога поста #{post_id} администраторам: {e}")


async def _disable_moderator_card(post_id: int, status: str) -> None:
    """Меняет кнопки карточки в чате модераторов на итоговую
    («✅ Опубликовано»/«❌ Отказано») — независимо от того, кто принял
    решение: модератор, админ, планировщик или таймаут модерации.

    Функция была описана в CHANGES.md (версия 9), но потерялась в коде —
    после автопубликации карточка оставалась с активными кнопками.
    """
    try:
        async with aiosqlite.connect(DB_NAME) as db:
            cur = await db.execute(
                "SELECT message_id_moderators, chat_id_moderators FROM posts WHERE id=?",
                (post_id,),
            )
            row = await cur.fetchone()
        if not row or not row[0] or not row[1]:
            return
        await bot.edit_message_reply_markup(
            chat_id=row[1], message_id=row[0],
            reply_markup=disabled_moderation_keyboard(post_id, status),
        )
    except Exception as e:
        if "message is not modified" not in str(e):
            logger.info("Не удалось обновить карточку модераторов поста #%s: %s", post_id, e)


async def channel_post_link(channel_message_id: Optional[int]) -> Optional[str]:
    """Ссылка на сообщение в основном канале (публичном или приватном)."""
    if not channel_message_id:
        return None
    username = await _get_channel_username()
    if username:
        return f"https://t.me/{username}/{channel_message_id}"
    channel_id = str(get_setting("MAIN_CHANNEL_ID"))
    if channel_id.startswith("-100"):
        return f"https://t.me/c/{channel_id[4:]}/{channel_message_id}"
    return None


async def notify_author_published(post_id: int, user_id: int, channel_message_id: int) -> None:
    """Сообщает автору, что пост опубликован, со ссылкой и кнопкой закрепа.
    Не раскрывает, было ли это автоматически или вручную."""
    if not get_setting("NOTIFY_AUTHOR_ON_PUBLISH") or not user_id:
        return
    from app.keyboards import published_author_keyboard
    link = await channel_post_link(channel_message_id)
    try:
        await send_with_effect(
            bot, user_id,
            f"🎉 <b>Пост #{post_id} опубликован</b>\n\n"
            "<i>Хотите больше просмотров? Закрепите пост вверху канала.</i>",
            parse_mode="HTML",
            reply_markup=published_author_keyboard(post_id, link),
        )
    except Exception as e:
        # Автор мог заблокировать бота — это не ошибка публикации.
        logger.info("Не удалось уведомить автора поста #%s о публикации: %s", post_id, e)


async def publish_post(post_id: int, moderator_id: int = 0) -> Tuple[bool, str]:
    """Надёжная публикация: DB-claim -> Telegram -> DB-finish.
    Если Telegram упал, пост возвращается в очередь с retry и никогда не
    помечается опубликованным до фактического успешного ответа Telegram."""
    post = await get_post_by_id(post_id)
    if not post:
        return False, "not_found"
    status = post[5]
    if status == "published":
        return False, "already_processed"
    if status not in ("moderation", "approved"):
        return False, "already_processed"
    if not moderator_id:
        # Последняя проверка повторов — в момент выхода. Пока пост ждал в
        # очереди или у модераторов, такой же мог уже выйти. Ручная
        # публикация админом (moderator_id > 0) — его решение, не трогаем.
        from app.auth import is_admin
        from app.duplicates import find_today_duplicate, reason_text
        if not is_admin(post[1]):
            dup = await find_today_duplicate(post[2], has_photo=bool(post[3]), exclude_post_id=post_id,
                                             published_only=True)
            if dup:
                await log("duplicate_today", f"post #{post_id}: снят с публикации — {dup[2]} (#{dup[0]})")
                await reject_post(post_id, moderator_id=None, reason=reason_text(dup[2]))
                await refund_pending_boosts(post_id, "такой же пост вышел раньше, пока этот ждал в очереди")
                return False, "duplicate"
    if not await claim_post_for_publishing(post_id, moderator_id):
        return False, "already_processed"
    _, user_id, text, photo, _, _ = post
    source, dm_chat_id, dm_message_id, _price = await get_post_source(post_id)
    if source == "suggested":
        return await _publish_suggested(post_id, dm_chat_id, dm_message_id, moderator_id)
    try:
        chat_id = get_setting("MAIN_CHANNEL_ID")
        if photo:
            sent = await bot.send_photo(chat_id=chat_id, photo=photo, caption=escape(text or ""), parse_mode="HTML")
        else:
            sent = await bot.send_message(chat_id=chat_id, text=escape(text or ""), parse_mode="HTML")
    except Exception as e:
        outcome = await fail_publishing(post_id, str(e), retry=True)
        logger.exception("Ошибка публикации поста #%s", post_id)
        if outcome == "gave_up":
            await _alert_publish_gave_up(post_id, str(e))
        return False, "telegram_publish_failed"

    # Сообщение уже в канале. Дальше ни в коем случае нельзя возвращать пост
    # в очередь (fail_publishing) — это привело бы к повторной публикации.
    try:
        finished = await finish_publishing(post_id, sent.message_id)
    except Exception:
        logger.exception("Пост #%s опубликован, но статус в БД не обновился — пробую ещё раз", post_id)
        await asyncio.sleep(1)
        finished = await finish_publishing(post_id, sent.message_id)
    if not finished:
        logger.error("Пост #%s опубликован (msg %s), но не был в статусе publishing", post_id, sent.message_id)
        await set_channel_message_id(post_id, sent.message_id)
        return False, "db_finalize_failed"

    for step, coro in (
        ("ai_feedback", lambda: record_ai_feedback(post_id, "published", 2.0 if moderator_id == 0 else 4.0)),
        ("mentions", lambda: register_mentions_from_text(text)),
        ("notify_admins", lambda: notify_admins_outcome(post_id, "published")),
        ("moderator_card", lambda: _disable_moderator_card(post_id, "published")),
        ("notify_author", lambda: notify_author_published(post_id, user_id, sent.message_id)),
        ("log", lambda: log("publish", f"post #{post_id} published by {moderator_id or 'bot'}")),
    ):
        try:
            await coro()
        except Exception:
            logger.exception("Пост #%s опубликован, но шаг %s завершился ошибкой", post_id, step)
    return True, "published"


async def _alert_publish_gave_up(post_id: int, error: str) -> None:
    from app.alerts import notify_admins
    await notify_admins(
        f"⚠️ Пост #{post_id} не удалось опубликовать после нескольких попыток.\n"
        f"Ошибка: <code>{h(error[:300])}</code>\n"
        "Пост возвращён на ручную модерацию — опубликуйте или отклоните его вручную.",
        key=f"publish_gave_up_{post_id}", cooldown=86400,
    )


async def recover_stuck_publishing(older_than_minutes: int = 15) -> int:
    """Посты, зависшие в 'publishing' (процесс прервался между отправкой в
    канал и записью результата). Если номер сообщения в канале известен —
    пост уже вышел, просто фиксируем это; иначе возвращаем в очередь.
    Раньше это делалось только при перезапуске бота."""
    fixed = 0
    for post_id, channel_message_id in await get_stuck_publishing_posts(older_than_minutes):
        try:
            if channel_message_id:
                await finish_publishing(post_id, channel_message_id)
            else:
                await fail_publishing(post_id, "stuck_in_publishing", retry=True)
            fixed += 1
        except Exception:
            logger.exception("Не удалось восстановить зависшую публикацию #%s", post_id)
    return fixed


async def _publish_suggested(post_id: int, dm_chat_id: int, dm_message_id: int,
                             moderator_id: int) -> Tuple[bool, str]:
    """Одобряет предложенный пост — публикует его сам Telegram."""
    from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
    try:
        await bot.approve_suggested_post(chat_id=dm_chat_id, message_id=dm_message_id)
    except (TelegramBadRequest, TelegramForbiddenError) as e:
        # Постоянная ошибка (предложение уже обработано, нет прав) — повтор
        # не поможет: снимаем пост с очереди и сообщаем админам.
        from app.database import mark_suggested_failed
        await mark_suggested_failed(post_id, f"Telegram отказал в публикации: {str(e)[:200]}")
        await _disable_moderator_card(post_id, "rejected")
        from app.alerts import notify_admins
        await notify_admins(
            f"⚠️ Не удалось одобрить предложенный пост #{post_id}: <code>{h(str(e)[:300])}</code>\n"
            "Проверьте, что бот — админ канала с правами «Публикация сообщений» и "
            "«Управление личными сообщениями».",
            key="suggested_rights", cooldown=3600,
        )
        return False, "telegram_publish_failed"
    except Exception as e:
        if await fail_publishing(post_id, str(e), retry=True) == "gave_up":
            await _alert_publish_gave_up(post_id, str(e))
        logger.exception("Ошибка одобрения предложенного поста #%s", post_id)
        return False, "telegram_publish_failed"

    await finish_publishing(post_id, None)
    for step, coro in (
        ("ai_feedback", lambda: record_ai_feedback(post_id, "published", 2.0 if moderator_id == 0 else 4.0)),
        ("notify_admins", lambda: notify_admins_outcome(post_id, "published")),
        ("moderator_card", lambda: _disable_moderator_card(post_id, "published")),
        ("log", lambda: log("publish", f"suggested post #{post_id} approved by {moderator_id or 'bot'}")),
    ):
        try:
            await coro()
        except Exception:
            logger.exception("Предложенный пост #%s одобрен, но шаг %s завершился ошибкой", post_id, step)
    return True, "published"


async def reject_post(post_id: int, moderator_id: Optional[int] = None, reason: str = "",
                      offer_resubmit: bool = False, silent: bool = False) -> bool:
    """Атомарно отклоняет пост и выполняет общие побочные действия.

    Все точки отклонения (модератор, админ, приоритетная заявка и таймаут)
    проходят через одну функцию, поэтому гонка с публикацией не приводит к
    двойной обработке или повторному уведомлению.
    """
    post = await get_post_by_id(post_id)
    if not post or post[5] not in ("moderation", "approved"):
        return False

    # None означает автоматическое решение (таймаут), а реальный Telegram ID
    # сохраняется для ручного решения.
    ok = await try_finalize_post(
        post_id,
        moderator_id if moderator_id is not None else 0,
        "rejected",
        reason or "Не указана",
    )
    if not ok:
        return False

    user_id = post[1]
    if silent:
        # Повторный отказ при перепроверке: автор и админы уже знают об отказе,
        # доверие автора второй раз не снижаем.
        await _disable_moderator_card(post_id, "rejected")
        return True
    try:
        await record_ai_feedback(post_id, "rejected", -5.0)
    except Exception:
        logger.exception("Не удалось записать AI feedback для отклонённого поста #%s", post_id)

    source, dm_chat_id, dm_message_id, _price = await get_post_source(post_id)
    if source == "suggested":
        # Автор узнаёт об отказе прямо в личных сообщениях канала.
        try:
            await bot.decline_suggested_post(chat_id=dm_chat_id, message_id=dm_message_id,
                                             comment=(reason or "Не подходит для канала")[:128])
        except Exception as e:
            logger.info("Не удалось отклонить предложенный пост #%s в Telegram: %s", post_id, e)
    else:
        try:
            text = (
                f"❌ <b>Пост #{post_id} отклонён</b>\n\n"
                f"<blockquote>Причина: {escape(reason or 'не указана')}</blockquote>"
            )
            markup = None
            if offer_resubmit:
                extra, markup = await _resubmit_offer(post_id, user_id)
                text += extra
            await bot.send_message(chat_id=user_id, text=text, parse_mode="HTML", reply_markup=markup)
        except Exception:
            # Пользователь мог заблокировать бота — это не должно отменять уже
            # успешно зафиксированное решение в БД.
            logger.info("Не удалось уведомить автора поста #%s об отклонении", post_id)

    try:
        await notify_admins_outcome(post_id, "rejected", reason or "Не указана")
    except Exception:
        logger.exception("Не удалось отправить итог отклонения поста #%s администраторам", post_id)

    await _disable_moderator_card(post_id, "rejected")

    await log(
        "reject",
        f"post #{post_id} rejected by {moderator_id if moderator_id is not None else 'bot'}: {reason or 'Не указана'}",
    )
    return True


async def mark_ai_error(post_id: int, admin_id: int) -> bool:
    if not _is_admin(admin_id):
        return False
    ok = await record_ai_correction(post_id, admin_id)
    if ok:
        await log("ai_correction", f"post #{post_id}: admin {admin_id} marked AI error")
    return ok


# ================== АВТОМОДЕРАЦИЯ / АВТОПУБЛИКАЦИЯ / РУЧНАЯ МОДЕРАЦИЯ ==================
async def register_mentions_from_text(text: str) -> None:
    """При публикации поста ищет в тексте @упоминания зарегистрированных
    пользователей и увеличивает им счётчик упоминаний в профиле."""
    if not text:
        return
    for username in set(_MENTION_RE.findall(text)):
        await increment_mention_count(username)


async def send_post_for_review(post_id: int, scheduled_time: Optional[datetime],
                                manual_reason: str = "", autopilot_hours: Optional[int] = None) -> None:
    """Карточка нового поста для МОДЕРАТОРОВ — единственное место, где
    решается судьба поста до публикации (кнопки "Опубликовать сейчас"/
    "Отказать"). Администраторы теперь ничего не видят на этом этапе —
    только итог, когда пост уже опубликован или отклонён (см.
    notify_admins_outcome), без действий с их стороны.

    - если scheduled_time задан — пост автоматически одобрен и ждёт своего
      времени публикации (модератор может опубликовать раньше или отклонить);
    - если scheduled_time=None — пост ждёт РУЧНОГО решения модератора
      (фото, либо текст без ключевых фраз для автопубликации; manual_reason
      поясняет, почему именно).
    Имя/юзернейм автора в этой карточке никогда не указывается — модератор
    видит только текст/фото поста."""
    post = await get_post_by_id(post_id)
    if not post:
        return
    _, user_id, text, photo, _, _ = post

    # Подтягиваем диагностику, чтобы модератор сразу видел состояние
    # автоматических проверок, но не видел личные данные автора.
    ai_score = None
    ai_conf = None
    ai_decision = None
    ai_reason = ""
    ocr_text = ""
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute(
            "SELECT ai_score, ai_confidence, ai_decision, ai_reason, ocr_text "
            "FROM posts WHERE id=?", (post_id,)
        )
        analysis = await cur.fetchone()
        if analysis:
            ai_score, ai_conf, ai_decision, ai_reason, ocr_text = analysis

    if scheduled_time:
        header = (
            f"🤖 <b>ПОСТ #{post_id} · ГОТОВ К ПУБЛИКАЦИИ</b>\n"
            f"<blockquote>🕐 <b>По расписанию:</b> {tg_time(scheduled_time)}</blockquote>\n"
        )
    else:
        if autopilot_hours:
            deadline_line = f"<b>🤖 Если не решите за {autopilot_hours} ч. — решит автопилот.</b>\n"
        else:
            deadline_line = f"<b>⏳ Автоотклонение через {get_setting('MODERATION_TIMEOUT_HOURS')} ч.</b>\n"
        header = (
            f"🔎 <b>ПОСТ #{post_id} · НУЖНО РЕШЕНИЕ</b>\n"
            f"{deadline_line}"
            f"<blockquote><b>Причина ручной проверки:</b> {escape(manual_reason or 'дополнительная проверка')}</blockquote>\n"
        )

    if ai_score is not None:
        if float(ai_conf or 0) >= 0.85:
            ai_badge = "🟢 Высокая"
        elif float(ai_conf or 0) >= 0.68:
            ai_badge = "🟡 Средняя"
        else:
            ai_badge = "🔴 Низкая"
        ai_block = (
            f"🤖 <b>Проверка ИИ</b>\n"
            f"<blockquote><b>Оценка:</b> {float(ai_score):.0f}/100 · <b>Уверенность:</b> {float(ai_conf or 0):.0%}\n"
            f"<b>Надёжность:</b> {ai_badge}\n"
            f"<b>Решение:</b> {'автоматически' if ai_decision == 'auto' else 'ручная проверка'}</blockquote>\n\n"
        )
    else:
        ai_block = "🤖 <b>Проверка ИИ</b> — анализ ещё не сохранён\n\n"

    source, _dm_chat, _dm_msg, price = await get_post_source(post_id)
    if source == "suggested":
        header += ("📨 <b>Предложен в личных сообщениях канала</b>"
                   + (f" · 💰 <b>{price} ⭐</b>" if price else "") + "\n")
    mod_text = _build_review_text(
        header, ai_block, text, ocr_text, ai_reason,
        limit=CAPTION_LIMIT if photo else TEXT_LIMIT,
    )

    async def _send(chat_id: int, topic_id: int, keyboard, review_text: str):
        if not chat_id:
            return None
        try:
            if photo:
                return await bot.send_photo(
                    chat_id=chat_id, message_thread_id=topic_id or None, photo=photo,
                    caption=review_text, parse_mode="HTML", reply_markup=keyboard,
                )
            return await bot.send_message(
                chat_id=chat_id, message_thread_id=topic_id or None, text=review_text,
                parse_mode="HTML", reply_markup=keyboard,
            )
        except Exception as e:
            logger.warning(f"Не удалось отправить пост #{post_id} в чат {chat_id} с темой: {e}. Пробую без темы.")
            try:
                if photo:
                    return await bot.send_photo(
                        chat_id=chat_id, photo=photo, caption=review_text,
                        parse_mode="HTML", reply_markup=keyboard,
                    )
                return await bot.send_message(
                    chat_id=chat_id, text=review_text, parse_mode="HTML", reply_markup=keyboard,
                )
            except Exception as e2:
                logger.error(f"Критическая ошибка отправки поста #{post_id} в чат {chat_id}: {e2}")
                return None

    mod_msg = await _send(
        get_setting("MODERATORS_CHAT_ID"), get_setting("MODERATORS_TOPIC_ID"),
        moderation_keyboard(post_id), mod_text,
    )
    if mod_msg:
        await update_post_message_ids(post_id, moderators_message_id=mod_msg.message_id)


def _build_review_text(header: str, ai_block: str, text: Optional[str], ocr_text: Optional[str],
                       ai_reason: Optional[str], limit: int) -> str:
    """Собирает карточку модерации, гарантированно укладываясь в лимит.

    Раньше к фото прикреплялись текст поста + до 700 символов OCR + до 700
    символов комментария ИИ — карточка легко превышала лимит подписи в 1024
    символа, Telegram отклонял отправку, модераторы НЕ получали пост, и
    через 24 часа он автоматически отклонялся. Теперь необязательные блоки
    (OCR, комментарий ИИ) сокращаются, а затем отбрасываются при нехватке
    места; текст поста сохраняется максимально полно.
    """
    def build(ocr_len: int, reason_len: int, text_len: int) -> str:
        result = (
            f"{header}{ai_block}📝 <b>Текст публикации</b>\n"
            f"<blockquote>{h(shorten(text or 'Без текста', text_len))}</blockquote>"
        )
        # Второстепенные блоки — свёрнутыми цитатами: карточка короткая,
        # а модератор раскрывает подробности одним нажатием.
        if ocr_text and ocr_len > 0:
            result += f"\n\n🔤 <b>Текст на фото</b>\n<blockquote expandable>{h(shorten(ocr_text, ocr_len))}</blockquote>"
        if ai_reason and reason_len > 0:
            result += f"\n\n💡 <b>Комментарий ИИ</b>\n<blockquote expandable>{h(shorten(ai_reason, reason_len))}</blockquote>"
        return result

    def visible_len(value: str) -> int:
        # Лимит Telegram считается по видимым символам (после разбора HTML).
        return len(unescape(_TAG_RE.sub("", value)))

    text_len = len(text or "") or 20
    for ocr_len, reason_len in ((700, 700), (300, 300), (150, 150), (0, 200), (0, 0)):
        candidate = build(ocr_len, reason_len, text_len)
        if visible_len(candidate) <= limit:
            return candidate
    # Даже без доп. блоков не влезает — сокращаем сам текст поста.
    overflow = visible_len(build(0, 0, text_len)) - limit
    return build(0, 0, max(20, text_len - overflow - 5))


async def process_new_post(post_id: int) -> None:
    """Конвейер для постов, прошедших автомодерацию полностью: подбираем
    слот публикации, переводим в очередь. Пользователю НИЧЕГО дополнительно
    не пишем здесь — единое сообщение "отправлено на модерацию, вы в
    очереди" уже отправлено сразу при приёме поста (см. handlers/posting.py) —
    бот сознательно не раскрывает пользователю сам факт автопубликации."""
    scheduled_time = await pick_schedule_slot()
    await approve_and_schedule(post_id, scheduled_time)
    await send_post_for_review(post_id, scheduled_time)
    await log("auto_approve", f"post #{post_id} scheduled at {scheduled_time.isoformat()}")


async def process_new_post_manual_review(post_id: int, manual_reason: str = "",
                                         autopilot_hours: Optional[int] = None) -> None:
    """Конвейер для постов, требующих решения человека (фото, либо текст без
    ключевых фраз для автопубликации). Пользователю дополнительно ничего не
    пишем (см. process_new_post) — только карточка модераторам/админам."""
    await send_post_for_review(post_id, scheduled_time=None, manual_reason=manual_reason,
                               autopilot_hours=autopilot_hours)
    await log("manual_review_required", f"post #{post_id} requires manual review: {manual_reason}")


async def route_new_post(post_id: int, photo_checked: bool = False, recheck: bool = False) -> None:
    """Единый production decision engine. Жёсткие проверки выполняются до
    этой функции; здесь принимается только маршрут auto/manual."""
    post = await get_post_by_id(post_id)
    if not post:
        return
    _, user_id, text, photo, _, _ = post

    # Повтор за сегодня (каток, тот же человек, тот же текст) — сразу отказ.
    from app.auth import is_admin
    from app.duplicates import find_today_duplicate, reason_text
    if not is_admin(user_id):
        dup = await find_today_duplicate(text, has_photo=bool(photo), exclude_post_id=post_id)
        if dup:
            await log("duplicate_today", f"post #{post_id}: {dup[2]} (уже есть #{dup[0]})")
            await reject_post(post_id, moderator_id=None, reason=reason_text(dup[2]), silent=recheck)
            return
    has_trigger = await has_auto_approve_trigger(text)
    trust = await get_user_trust_score(user_id)
    media_ok = True
    media_reason = ""
    ocr_text = ""
    # Для полного автопилота: причина отказа по фото (для автора) и признак
    # «фото проверить автоматически не удалось» — тогда решает человек.
    media_reject: Optional[str] = None
    media_unverifiable = False
    media_bytes: Optional[bytes] = None

    if photo:
        try:
            buf = await bot.download(photo)
            media_bytes = buf.read()
            phash, ocr_text, ocr_ok, media_reason = await analyze_media(media_bytes)
            async with aiosqlite.connect(DB_NAME) as db:
                await db.execute("UPDATE posts SET photo_hash=?, ocr_text=? WHERE id=?", (phash, ocr_text[:3000], post_id))
                await db.commit()
            if not ocr_ok:
                # Слова вроде «цена»/«реклама» на скриншоте — не повод для
                # отказа: распознанный текст увидит ИИ-модератор.
                media_ok = False
            recent = await get_recent_photo_hashes(phash)
            if any(phash_distance(phash, old) <= 4 for old in recent if old):
                # Повтор фотографии в течение 72 часов не запрещаем навсегда,
                # но отправляем человеку для проверки. После окна повтор разрешён.
                media_ok = False
                media_reason = "фото уже встречалось недавно"
                media_unverifiable = True  # повтор фото решает человек
            detector_ok = await asyncio.to_thread(photo_detector_available)
            if not detector_ok:
                media_ok = False
                media_reason = "локальный " + PHOTO_WAIT_MARK
                media_unverifiable = True
            elif not photo_checked:
                # Если фото уже проверено при приёме поста (handlers/posting.py),
                # повторно гонять NudeNet не нужно. Иначе проверяем уже
                # скачанные байты, а не скачиваем файл ещё раз.
                checked, is_explicit, nsfw_class, nsfw_score = await check_photo_nsfw_ex(media_bytes)
                if not checked:
                    media_ok = False
                    media_reason = "локальный " + PHOTO_WAIT_MARK
                    media_unverifiable = True
                elif is_explicit:
                    media_ok = False
                    media_reason = f"обнаружен потенциально запрещённый контент ({nsfw_class}, {nsfw_score:.2f})"
                    media_reject = "На фото запрещённый контент."
        except Exception:
            logger.exception("Ошибка анализа медиа поста #%s", post_id)
            media_ok = False
            media_reason = "ошибка анализа фото"
            media_unverifiable = True

    if photo and media_bytes and not media_reject:
        # ИИ, который видит изображения (если подключён): возраст, интим,
        # скриншоты с личными данными — то, что не ловят NudeNet и OCR.
        from app import llm
        vision = await llm.moderate_photo(media_bytes, text)
        if vision:
            v_verdict, v_reason = vision
            await log("llm_vision", f"post #{post_id}: {v_verdict} — {v_reason}")
            media_reason = (media_reason + "; " if media_reason else "") + f"ИИ по фото: {v_verdict} ({v_reason})"
            if v_verdict == "reject":
                media_ok = False
                media_reject = v_reason or "Фото не подходит для канала."
            elif v_verdict == "unsure":
                media_ok = False
                media_unverifiable = True
            elif media_unverifiable and media_bytes:
                # ИИ посмотрел фото — недоступность NudeNet больше не повод ждать человека.
                media_unverifiable = False
                media_ok = True

    analysis_text = text
    if ocr_text:
        analysis_text += "\n[ТЕКСТ С ФОТО]: " + ocr_text
    decision = await evaluate(analysis_text, trust=trust, has_trigger=has_trigger, media_ok=media_ok)
    final_reason = decision.reason
    if media_reason:
        final_reason += f"; {media_reason}"
    await set_ai_analysis(post_id, decision.score, decision.confidence, decision.decision, final_reason, ocr_text)
    await log("decision_engine", f"post #{post_id}: score={decision.score}; confidence={decision.confidence:.2f}; trust={trust:.1f}; decision={decision.decision}; reason={final_reason}")

    if get_setting("AI_SHADOW_MODE"):
        # Теневой режим: анализ и статистика сохраняются, но реальный маршрут
        # остаётся ручным. Удобно для безопасной калибровки порога.
        await set_post_auto_status(post_id, "shadow_manual")
        deadline = datetime.now(TIMEZONE) + timedelta(hours=get_setting("MODERATION_TIMEOUT_HOURS"))
        await set_post_review_deadline(post_id, deadline)
        await process_new_post_manual_review(post_id, "теневой режим ИИ: реальное решение не изменено")
        return

    from app import autopilot
    force_manual = False
    if get_setting("AUTOPILOT_FULL"):
        verdict, why = autopilot.full_decision(text, ocr_text, decision, media_reject, media_unverifiable)
        if verdict in ("publish", "manual"):
            # Явных нарушений нет — финальное слово за ИИ-модератором (если
            # подключён). Он видит текст и распознанный текст с фото.
            # Сбой ИИ = None, тогда остаётся решение правил.
            from app import llm
            from app.duplicates import today_posts
            today = ([t for _, t, _, _ in await today_posts(post_id)]
                     if get_setting("DUPLICATE_TODAY") else None)
            ai = await llm.moderate(text, ocr_text, has_photo=bool(photo), today=today)
            if ai:
                ai_verdict, ai_reason = ai
                await log("llm", f"post #{post_id}: {ai_verdict} — {ai_reason}")
                await set_ai_analysis(post_id, decision.score, decision.confidence, decision.decision,
                                      f"{final_reason}; ИИ-модератор: {ai_verdict} ({ai_reason})", ocr_text)
                if ai_verdict == "reject":
                    verdict, why = "reject", ai_reason or autopilot.AUTO_REJECT_REASON
                elif ai_verdict == "unsure":
                    verdict = "manual"
                    final_reason += f"; ИИ-модератор сомневается: {ai_reason}"
                else:
                    # ИИ одобрил: сомнения локальных моделей снимаются. Человеку
                    # уходит только фото, которое не удалось проверить, или повтор фото.
                    verdict = "manual" if media_unverifiable else "publish"
        if verdict == "publish":
            await log("autopilot_full", f"post #{post_id}: одобрен")
            await process_new_post(post_id)
            return
        if verdict == "reject":
            await log("autopilot_full", f"post #{post_id}: отклонён — {why}")
            await reject_post(post_id, moderator_id=None, reason=why, silent=recheck)
            return
        # verdict == "manual": фото не удалось проверить или ИИ сомневается —
        # решает человек (текст — в течение AUTOPILOT_DECIDE_HOURS).
        force_manual = True

    if not force_manual and decision.decision == "auto" and media_ok:
        await process_new_post(post_id)
        return

    if force_manual:
        pass
    elif not photo:
        verdict = autopilot.text_decision(decision)
        if verdict == "publish":
            await log("autopilot", f"post #{post_id}: автопубликация (модель {decision.learned:.0%})")
            await process_new_post(post_id)
            return
        if verdict == "reject":
            await log("autopilot", f"post #{post_id}: автоотказ (модель {decision.learned:.0%})")
            await reject_post(post_id, moderator_id=None, reason=autopilot.AUTO_REJECT_REASON, silent=recheck)
            return
    elif autopilot.photo_allowed(decision, media_ok) and await autopilot.is_trusted_author(user_id):
        await log("autopilot", f"post #{post_id}: фото доверенного автора {user_id} — в очередь")
        await process_new_post(post_id)
        return

    await set_post_auto_status(post_id, "pending_manual_review")
    # Текст при включённом автопилоте не ждёт сутки: через
    # AUTOPILOT_DECIDE_HOURS решение примет автопилот.
    autopilot_hours = get_setting("AUTOPILOT_DECIDE_HOURS") if (not photo and get_setting("AUTOPILOT_TEXT")) else None
    hours = autopilot_hours or get_setting("MODERATION_TIMEOUT_HOURS")
    await set_post_review_deadline(post_id, datetime.now(TIMEZONE) + timedelta(hours=hours))
    reason = f"ИИ {decision.score}/100, уверенность {decision.confidence:.0%}: {final_reason}"
    await process_new_post_manual_review(post_id, reason, autopilot_hours=autopilot_hours)


async def recover_pending_posts() -> None:
    """Вызывается при старте бота: дообрабатывает посты, которые не были
    доведены до конца конвейера — например, если процесс упал между
    вставкой записи в БД и выбором маршрута, либо между выбором маршрута и
    отправкой карточки модераторам. Ничего не теряется — посты уже в БД
    (SQLite + WAL), просто нужно доиграть их обработку до конца."""
    orphaned = await get_orphaned_moderation_posts()
    for post_id in orphaned:
        logger.info(f"Восстанавливаю маршрутизацию поста #{post_id} после перезапуска бота")
        try:
            await route_new_post(post_id)
        except Exception:
            logger.exception(f"Не удалось восстановить обработку поста #{post_id}")

    for post_id in await get_stuck_intro_comments():
        try:
            await reset_intro_comment_claim(post_id)
        except Exception:
            logger.exception("Не удалось освободить зависший claim первого комментария #%s", post_id)

    await recover_stuck_publishing(older_than_minutes=0)

    stuck = await get_stuck_manual_review_posts()
    for post_id in stuck:
        logger.info(f"Дошлю карточку поста #{post_id} модераторам после перезапуска бота")
        try:
            await send_post_for_review(post_id, scheduled_time=None)
        except Exception:
            logger.exception(f"Не удалось дослать карточку поста #{post_id} модераторам")


async def _handle_expired_review(post_id: int) -> None:
    """Срок ручной проверки истёк без решения модератора."""
    from app import autopilot
    from app.database import approve_and_schedule_if_pending, get_post_for_autopilot
    row = await get_post_for_autopilot(post_id)
    if not row:
        return
    text, photo, ai_score, created = row

    if not photo and get_setting("AUTOPILOT_TEXT"):
        if autopilot.timeout_should_publish(text, ai_score):
            slot = await pick_schedule_slot()
            if await approve_and_schedule_if_pending(post_id, slot):
                await log("autopilot", f"post #{post_id}: модератор не ответил — автопилот одобрил")
                from app.database import has_pending_priority
                if await has_pending_priority(post_id):
                    await publish_post(post_id, moderator_id=0)
            return
        # Сомнительный пост не отклоняем сразу — модераторы получают обычный
        # полный срок (ниже).

    if not photo:
        # Автопилот выключили, пока пост ждал короткий срок: даём модераторам
        # обычный полный срок, а не отклоняем раньше времени.
        try:
            full_deadline = datetime.fromisoformat(created) + timedelta(hours=get_setting("MODERATION_TIMEOUT_HOURS"))
            if full_deadline > datetime.now(TIMEZONE).replace(tzinfo=None):
                await set_post_review_deadline(post_id, full_deadline)
                return
        except (TypeError, ValueError):
            pass

    timeout_hours = get_setting("MODERATION_TIMEOUT_HOURS")
    ok = await reject_post(
        post_id, moderator_id=None,
        reason=f"Автоматический отказ: решение не было принято в течение {timeout_hours} ч.",
        offer_resubmit=True,
    )
    if ok:
        await log("moderation_expired", f"post #{post_id} auto-rejected (timeout)")


async def moderation_expiry_loop() -> None:
    """Фоновая задача: раз в минуту обрабатывает посты, срок ручной
    проверки которых истёк (автопилот или автоотказ)."""
    while True:
        try:
            for post_id in await get_expired_manual_review_posts():
                try:
                    await _handle_expired_review(post_id)
                except Exception:
                    logger.exception(f"Ошибка обработки просроченного поста #{post_id}")
        except Exception:
            logger.exception("Ошибка в цикле проверки просроченной модерации")
        try:
            await recover_stuck_publishing(older_than_minutes=15)
        except Exception:
            logger.exception("Ошибка восстановления зависших публикаций")
        await asyncio.sleep(60)


# ================== NSFW-ПРОВЕРКА ФОТО ==================
async def screen_photo_ex(photo_file_id: str) -> Tuple[bool, bool, Optional[str], float]:
    """Скачивает фото по file_id и прогоняет через NudeNet.
    (проверено, is_explicit, class_name, score); проверено=False — фото
    проверить не удалось (тогда его проверит route_new_post)."""
    try:
        buf = await bot.download(photo_file_id)
        image_bytes = buf.read()
    except Exception:
        logger.exception(f"Не удалось скачать фото {photo_file_id} для NSFW-проверки")
        return False, False, None, 0.0
    return await check_photo_nsfw_ex(image_bytes)


async def screen_photo(photo_file_id: str) -> Tuple[bool, Optional[str], float]:
    """(is_explicit, class_name, score) — см. app/moderation_photo.py."""
    _, explicit, cls, score = await screen_photo_ex(photo_file_id)
    return explicit, cls, score


# ================== ПРИОРИТЕТНОЕ УСКОРЕНИЕ ПРОВЕРКИ (Telegram Stars) ==================
async def apply_priority_boost(post_id: int, payer_id: int, header: Optional[str] = None) -> None:
    post = await get_post_by_id(post_id)
    if not post:
        return
    if post[5] == "approved":
        await approve_and_schedule(post_id, datetime.now(TIMEZONE))
    await _notify_admins_priority(post_id, payer_id, header=header)
    await log("priority_boost", f"post #{post_id} boosted by user {payer_id}")


async def publish_priority_post(post_id: int, admin_id: int) -> Tuple[bool, str]:
    """Публикация прямо из ЛС администратора, без поиска поста в группе."""
    if not _is_admin(admin_id):
        return False, "forbidden"
    post = await get_post_by_id(post_id)
    if not post:
        return False, "not_found"
    if post[5] not in ("moderation", "approved"):
        return False, "already_processed"
    return await publish_post(post_id, moderator_id=admin_id)


async def start_priority(post_id: int, user_id: int, charge_id: Optional[str] = None,
                         amount: int = 0, header: Optional[str] = None) -> Optional[datetime]:
    """Ставит пост в приоритет и на контроль гарантии. Для платного ускорения
    передаётся charge_id — по нему звёзды вернутся, если пост не обработают
    за PRIORITY_GUARANTEE_HOURS. Для VIP charge_id нет: возврата нет.

    Пост, который уже прошёл автопроверку (status='approved'), публикуется
    МГНОВЕННО — тогда возвращается None. Иначе (пост ждёт человека)
    админам уходит напоминание и возвращается срок гарантии."""
    from app.database import add_priority_boost
    deadline = await add_priority_boost(post_id, user_id, charge_id, amount,
                                        get_setting("PRIORITY_GUARANTEE_HOURS"))
    post = await get_post_by_id(post_id)
    if post and post[5] == "approved":
        ok, why = await publish_post(post_id, moderator_id=0)
        if ok:
            await log("priority_instant", f"post #{post_id}: ускорен и сразу опубликован")
            return None
        if why == "duplicate":
            # Снят как повтор: автор уже получил отказ и возврат звёзд.
            return datetime.now(TIMEZONE)
        logger.warning("Мгновенная публикация ускоренного поста #%s не удалась: %s", post_id, why)
    if header is None:
        header = "👑 <b>VIP: приоритетная проверка</b>" if charge_id is None else None
    await apply_priority_boost(post_id, user_id, header=header)
    return deadline


async def refund_pending_boosts(post_id: int, why: str) -> None:
    """Возвращает звёзды за ускорение поста, который бот снял не по вине
    автора (например, такой же пост вышел раньше, пока этот ждал очереди)."""
    from app.database import claim_priority_boost, get_pending_priority_boosts
    for boost_id, b_post, user_id, charge_id, amount, *_ in await get_pending_priority_boosts():
        if b_post != post_id or not charge_id:
            continue
        if not await claim_priority_boost(boost_id, "refunded"):
            continue
        if await refund_stars(user_id, charge_id, amount or 0, post_id, why):
            try:
                await bot.send_message(user_id, f"💸 {amount} ⭐ за ускорение поста #{post_id} возвращены: {why}.")
            except Exception:
                pass


async def refund_stars(user_id: int, charge_id: str, amount: int, post_id: Optional[int], why: str) -> bool:
    """Возврат звёзд. Возврат записывается отрицательной суммой, чтобы
    статистика выручки оставалась честной."""
    from app.database import record_star_purchase
    try:
        await bot.refund_star_payment(user_id=user_id, telegram_payment_charge_id=charge_id)
    except Exception:
        logger.exception("Не удалось вернуть звёзды пользователю %s (charge %s)", user_id, charge_id)
        await log("refund_failed", f"user {user_id} charge {charge_id}: {why}")
        return False
    await record_star_purchase(user_id, "refund", post_id, -abs(amount), None)
    await log("refund", f"user {user_id} charge {charge_id} ({amount}⭐): {why}")
    return True


_IN_PROGRESS_STATUSES = ("moderation", "approved", "publishing")


async def check_priority_guarantees() -> None:
    """Один проход контроля гарантии (вызывается раз в минуту):
    - пост обработан → заявка закрыта;
    - срок вышел → звёзды возвращаются автоматически (VIP — без возврата);
    - иначе раз в PRIORITY_REMIND_MINUTES напоминаем админам."""
    from app.database import claim_priority_boost, get_pending_priority_boosts, touch_priority_reminder
    now = datetime.now(TIMEZONE).replace(tzinfo=None)
    remind_every = timedelta(minutes=get_setting("PRIORITY_REMIND_MINUTES"))
    for boost_id, post_id, user_id, charge_id, amount, _created, deadline_s, last_rem_s, status in \
            await get_pending_priority_boosts():
        try:
            if status not in _IN_PROGRESS_STATUSES:
                await claim_priority_boost(boost_id, "done")
                continue
            deadline = datetime.fromisoformat(deadline_s)
            if now >= deadline:
                if not charge_id:
                    await claim_priority_boost(boost_id, "expired")
                    continue
                if not await claim_priority_boost(boost_id, "refunded"):
                    continue
                hours = get_setting("PRIORITY_GUARANTEE_HOURS")
                if await refund_stars(user_id, charge_id, amount or 0, post_id,
                                      f"гарантия ускорения поста #{post_id} не выполнена"):
                    try:
                        await bot.send_message(
                            user_id,
                            f"💸 <b>Звёзды за ускорение поста #{post_id} возвращены</b>\n\n"
                            f"Модераторы не успели проверить пост за {hours} ч — "
                            f"{amount} ⭐ уже вернулись на ваш счёт. Пост остаётся в очереди.",
                            parse_mode="HTML",
                        )
                    except Exception:
                        logger.info("Не удалось сообщить %s о возврате звёзд", user_id)
                else:
                    from app.alerts import notify_admins
                    await notify_admins(
                        f"⚠️ Не удалось автоматически вернуть {amount} ⭐ пользователю "
                        f"<code>{user_id}</code> за ускорение поста #{post_id}. Верните вручную.",
                        key=f"refund_{boost_id}", cooldown=3600,
                    )
                continue
            last = datetime.fromisoformat(last_rem_s) if last_rem_s else now
            if now - last >= remind_every:
                left = max(1, int((deadline - now).total_seconds() // 60))
                waited = max(1, int((now - datetime.fromisoformat(_created)).total_seconds() // 60))
                tail = (f"Автовозврат {amount} ⭐ через {left} мин." if charge_id
                        else f"Гарантия VIP истекает через {left} мин.")
                await _notify_admins_priority(
                    post_id, user_id,
                    header=f"⏰ <b>Напоминание: приоритетный пост ждёт {waited} мин</b>\n{tail}",
                )
                await touch_priority_reminder(boost_id)
        except Exception:
            logger.exception("Ошибка контроля гарантии ускорения #%s", boost_id)


async def priority_guarantee_loop() -> None:
    while True:
        try:
            await check_priority_guarantees()
        except Exception:
            logger.exception("Ошибка в цикле гарантии ускорения")
        await asyncio.sleep(60)


async def _resubmit_offer(post_id: int, user_id: int):
    """Текст и кнопка «отправить снова с приоритетом» для поста, который
    отклонили только потому, что модераторы не успели."""
    from app.database import is_vip
    from app.keyboards import resubmit_keyboard
    vip = await is_vip(user_id)
    price = get_setting("PRIORITY_BOOST_PRICE_STARS")
    hours = get_setting("PRIORITY_GUARANTEE_HOURS")
    if vip:
        extra = ("\n\n👑 Модераторы не успели проверить пост. Как VIP вы можете бесплатно "
                 "отправить его снова — с приоритетной проверкой.")
    else:
        extra = ("\n\n🔁 Модераторы не успели проверить пост. Отправьте его снова с приоритетом: "
                 f"проверка в течение {hours} ч, иначе звёзды вернутся автоматически.")
    return extra, resubmit_keyboard(post_id, price, vip)


async def resubmit_post(original_post_id: int, user_id: int) -> Optional[int]:
    """Создаёт копию отклонённого поста и прогоняет её через обычный конвейер.
    Возвращает id нового поста или None, если исходный пост не найден."""
    from app.database import create_post, get_post_reject_info
    info = await get_post_reject_info(original_post_id)
    if not info:
        return None
    _uid, text, photo, *_ = info
    new_id = await create_post(user_id, text, photo)
    await log("resubmit", f"post #{original_post_id} resubmitted as #{new_id} by {user_id}")
    try:
        await route_new_post(new_id)  # фото проверит сам конвейер
    except Exception:
        logger.exception("Не удалось маршрутизировать повторно отправленный пост #%s", new_id)
    return new_id


async def _notify_admins_priority(post_id: int, payer_id: int, header: Optional[str] = None) -> None:
    post = await get_post_by_id(post_id)
    if not post:
        return
    text_preview = escape((post[2] or "")[:150])
    username = await get_username_by_user_id(payer_id)
    text = (
        f"{header or '🚀 <b>Приоритетная публикация</b>'}\n\n"
        f"👤 Пользователь: @{escape(username) if username else 'без username'}\n"
        f"🆔 ID: <code>{payer_id}</code>\n"
        f"📌 Пост: <b>#{post_id}</b>\n\n"
        f"📄 <b>Текст:</b>\n{text_preview}"
    )
    from app.keyboards import priority_admin_keyboard
    kb = priority_admin_keyboard(post_id)
    for admin_id in ADMINS:
        try:
            if post[3]:
                await bot.send_photo(admin_id, post[3], caption=text, parse_mode="HTML", reply_markup=kb)
            else:
                await bot.send_message(admin_id, text, parse_mode="HTML", reply_markup=kb)
        except Exception as e:
            logger.warning("Не удалось уведомить админа %s о приоритетной публикации: %s", admin_id, e)


# ================== ПОИСК ПОСТА ПО ССЫЛКЕ/ПЕРЕСЛАННОМУ СООБЩЕНИЮ ==================
async def _get_channel_username() -> str:
    global _channel_username_cache
    if _channel_username_cache is not None:
        return _channel_username_cache
    try:
        chat = await bot.get_chat(get_setting("MAIN_CHANNEL_ID"))
        _channel_username_cache = chat.username or ""
    except Exception as e:
        logger.warning(f"Не удалось получить username основного канала: {e}")
        _channel_username_cache = ""
    return _channel_username_cache


async def get_bot_username() -> str:
    """Username самого бота — нужен для deep-link кнопок ("Узнать автора"/
    "Удалить пост" под первым комментарием в группе обсуждений: клик по
    ним должен открыть диалог именно с этим ботом)."""
    global _bot_username_cache
    if _bot_username_cache is not None:
        return _bot_username_cache
    try:
        me = await bot.get_me()
        _bot_username_cache = me.username or ""
    except Exception as e:
        logger.warning(f"Не удалось получить username бота: {e}")
        _bot_username_cache = ""
    return _bot_username_cache


async def resolve_channel_post_id(msg) -> Optional[int]:
    """Определяет ID сообщения в основном канале по пересланному посту или
    по ссылке t.me — используется и в заявке на удаление, и в поиске автора.
    Возвращает None, если распознать не удалось или пост из другого чата."""
    main_channel_id = get_setting("MAIN_CHANNEL_ID")

    origin = getattr(msg, "forward_origin", None)
    if origin is not None and getattr(origin, "type", None) == "channel":
        if origin.chat and origin.chat.id == main_channel_id:
            return origin.message_id

    # legacy-поля на случай другой версии Bot API/aiogram
    forward_chat = getattr(msg, "forward_from_chat", None)
    if forward_chat and forward_chat.id == main_channel_id and getattr(msg, "forward_from_message_id", None):
        return msg.forward_from_message_id

    text = (msg.text or msg.caption or "").strip()
    if not text:
        return None

    m = _TME_PRIVATE_RE.search(text)
    if m:
        internal_id, message_id = m.group(1), int(m.group(2))
        try:
            candidate_chat_id = int(f"-100{internal_id}")
        except ValueError:
            return None
        return message_id if candidate_chat_id == main_channel_id else None

    m = _TME_PUBLIC_RE.search(text)
    if m:
        username, message_id = m.group(1), int(m.group(2))
        channel_username = await _get_channel_username()
        if channel_username and username.lower() == channel_username.lower():
            return message_id
        return None

    return None


# ================== ПЕРВЫЙ КОММЕНТАРИЙ ПОД ПОСТОМ В КАНАЛЕ ==================
async def post_intro_comment(post_id: int, discussion_message_id: int) -> None:
    """Отправляет вводный комментарий ('Будьте вежливы...' + кнопки
    Предложить пост/Купить звёзды/Купить VPN) в группу обсуждений — как
    ОТВЕТ на автоматически пересланное туда сообщение поста, из-за чего он
    отображается в канале как первый комментарий под постом."""
    comments_chat_id = get_setting("COMMENTS_CHAT_ID")
    if not comments_chat_id:
        return

    claimed = await mark_intro_comment_posted(post_id)
    if not claimed:
        return  # уже отправлено (например, обработчик сработал повторно)

    bot_username = await get_bot_username()

    try:
        await bot.send_message(
            chat_id=comments_chat_id,
            text=get_setting("INTRO_COMMENT_TEXT"),
            reply_to_message_id=discussion_message_id,
            reply_markup=intro_comment_keyboard(post_id, bot_username),
        )
        await finish_intro_comment(post_id)
        await log("intro_comment", f"post #{post_id}: посажен первый комментарий")
    except Exception:
        await reset_intro_comment_claim(post_id)
        logger.exception(f"Не удалось отправить первый комментарий под пост #{post_id}")


async def handle_channel_auto_forward(msg) -> None:
    """Вызывается на каждое сообщение в чате комментариев. Если это
    автоматическая пересылка поста из основного канала (создаётся Telegram
    сама, когда у канала подключена группа обсуждений) — сажает под ней
    вводный комментарий. Не имеет отношения к учёту реальных комментариев
    пользователей (см. handlers/comments.py) — это отдельный, более узкий
    случай."""
    if not getattr(msg, "is_automatic_forward", False):
        return

    channel_message_id = await resolve_channel_post_id(msg)
    if not channel_message_id:
        return

    post = await get_post_by_channel_message_id(channel_message_id)
    if not post:
        # Возможно, это предложенный пост из личных сообщений канала: его
        # публикует сам Telegram, и номер в канале мы узнаём только сейчас.
        from app.database import link_suggested_post
        post_id, is_new = await link_suggested_post(channel_message_id, msg.text or msg.caption or "", bool(msg.photo))
        if post_id:
            post = await get_post_by_channel_message_id(channel_message_id)
            if is_new and post:
                await notify_author_published(post_id, post[1], channel_message_id)
    if not post:
        return

    await post_intro_comment(post[0], msg.message_id)


# ================== МАСКИРОВКА ДАННЫХ АВТОРА ==================
def mask_user_id(user_id: int) -> str:
    s = str(user_id)
    if len(s) <= 4:
        return "•" * len(s)
    return s[:2] + "•" * (len(s) - 4) + s[-2:]


def mask_username(username: Optional[str]) -> str:
    if not username:
        return "не установлен"
    if len(username) <= 2:
        return username[0] + "•"
    return username[0] + "•" * (len(username) - 2) + username[-1]


# ================== УДАЛЕНИЕ ОПУБЛИКОВАННОГО ПОСТА ==================
async def delete_published_post(post_id: int, reason: str, decided_by: Optional[int]) -> Tuple[bool, str]:
    post = await get_post_by_id(post_id)
    if not post:
        return False, "not_found"
    _, user_id, text, photo, _, status = post
    if status != "published":
        return False, f"already_{status}"

    channel_message_id = await get_post_channel_message_id(post_id)
    if not channel_message_id:
        return False, "missing_channel_message_id"
    try:
        await bot.delete_message(get_setting("MAIN_CHANNEL_ID"), channel_message_id)
    except Exception as e:
        logger.warning(f"Не удалось удалить сообщение #{channel_message_id} из канала (пост #{post_id}): {e}")
        return False, "telegram_delete_failed"
    await mark_post_deleted(post_id)
    try:
        from app.database import finish_post_pin
        await finish_post_pin(post_id=post_id)
    except Exception:
        logger.exception("Не удалось закрыть закреп удалённого поста #%s", post_id)

    try:
        await bot.send_message(
            user_id,
            f"🗑 <b>Ваш пост удалён из канала</b>\n\n<blockquote>Причина: {h(reason)}</blockquote>",
            parse_mode="HTML",
        )
    except Exception as e:
        logger.warning(f"Не удалось уведомить пользователя {user_id} об удалении поста: {e}")

    await log("post_delete", f"post #{post_id} deleted, decided_by={decided_by}: {reason}")

    # Освободившийся слот в дневной квоте (если пост был опубликован сегодня)
    # тут же подтягивается ребалансировкой — вместо него в этот день должен
    # опубликоваться следующий пост из очереди, если он есть.
    try:
        moved = await rebalance_daily_queue()
        if moved:
            logger.info(f"После удаления поста #{post_id} ребалансировка перенесла на сегодня {moved} пост(ов)")
    except Exception:
        logger.exception(f"Ошибка ребалансировки очереди после удаления поста #{post_id}")

    return True, "ok"


async def submit_deletion_request(post_id: int, requester_id: int, reason: str) -> Tuple[str, Optional[int]]:
    """
    Возвращает (result, request_id), где result:
    'auto_deleted' — инициатор оказался автором или упомянут в посте, удалено сразу
    'pending' — заявка ушла на рассмотрение администрации
    'not_found' / 'not_published' / 'error'
    """
    post = await get_post_by_id(post_id)
    if not post:
        return "not_found", None
    _, author_id, text, photo, _, status = post
    if status != "published":
        return "not_published", None

    is_author = (requester_id == author_id)
    is_mentioned = False
    if text and not is_author:
        mentioned_usernames = {u.lower() for u in _MENTION_RE.findall(text)}
        requester_username = (await get_username_by_user_id(requester_id) or "").lower()
        is_mentioned = bool(requester_username) and requester_username in mentioned_usernames

    if is_author or is_mentioned:
        ok, _ = await delete_published_post(post_id, reason, decided_by=requester_id)
        return ("auto_deleted" if ok else "error"), None

    timeout_hours = get_setting("DELETION_REQUEST_TIMEOUT_HOURS")
    request_id = await create_deletion_request(post_id, requester_id, reason, timeout_hours)
    await _notify_deletion_reviewers(request_id)
    return "pending", request_id


async def _notify_deletion_reviewers(request_id: int) -> None:
    req = await get_deletion_request(request_id)
    if not req:
        return
    _, post_id, requester_id, reason, _status, _created, _expire, _decided_by, _decided_time, _refs = req

    post = await get_post_by_id(post_id)
    post_text_preview = escape((post[2] or "")[:500]) if post else ""
    requester_username = await get_username_by_user_id(requester_id)

    channel_username = await _get_channel_username()
    channel_msg_id = await get_post_channel_message_id(post_id)
    if channel_username and channel_msg_id:
        link_line = f"🔗 <b>Ссылка на пост:</b> https://t.me/{channel_username}/{channel_msg_id}\n"
    else:
        link_line = f"📌 <b>Пост:</b> #{post_id}\n"

    timeout_hours = get_setting("DELETION_REQUEST_TIMEOUT_HOURS")
    text = (
        f"🗑 <b>Заявка на удаление поста</b>\n\n"
        f"{link_line}"
        f"👤 <b>Инициатор:</b> @{escape(requester_username) if requester_username else 'без username'}\n"
        f"🆔 <b>ID инициатора:</b> <code>{requester_id}</code>\n"
        f"📝 <b>Причина:</b> {escape(reason or '')}\n\n"
        f"📄 <b>Текст поста:</b>\n{post_text_preview}\n\n"
        f"⏳ Если никто не ответит в течение {timeout_hours} ч. — заявка отклонится автоматически."
    )

    refs = []
    for reviewer_id in DELETION_REVIEWERS:
        try:
            sent = await bot.send_message(reviewer_id, text, parse_mode="HTML",
                                           reply_markup=deletion_reviewer_keyboard(request_id))
            refs.append(f"{reviewer_id}:{sent.message_id}")
        except Exception as e:
            logger.warning(f"Не удалось отправить заявку на удаление #{request_id} рецензенту {reviewer_id}: {e}")

    if refs:
        await set_deletion_request_admin_refs(request_id, ",".join(refs))


async def _update_deletion_reviewer_messages(admin_refs: Optional[str], button_label: str) -> None:
    if not admin_refs:
        return
    for ref in admin_refs.split(","):
        if ":" not in ref:
            continue
        chat_id_str, message_id_str = ref.split(":", 1)
        try:
            chat_id, message_id = int(chat_id_str), int(message_id_str)
            await bot.edit_message_reply_markup(
                chat_id=chat_id, message_id=message_id,
                reply_markup=deletion_resolved_keyboard(button_label),
            )
        except Exception as e:
            logger.warning(f"Не удалось обновить сообщение о заявке в чате {ref}: {e}")


async def resolve_deletion_request(request_id: int, decided_by: int, approve: bool) -> Tuple[bool, str]:
    """Атомарно фиксирует решение рецензента (первый клик выигрывает)."""
    status = "approved" if approve else "rejected"
    claimed = await claim_deletion_request(request_id, decided_by, status)
    if not claimed:
        return False, "already_decided"

    req = await get_deletion_request(request_id)
    if not req:
        return False, "not_found"
    _, post_id, requester_id, reason, _status, _created, _expire, _decided_by, _decided_time, admin_refs = req

    if approve:
        ok, delete_reason = await delete_published_post(post_id, reason, decided_by)
        if ok:
            button_label = "✅ Удалено"
        else:
            await reopen_deletion_request(request_id)
            button_label = "⚠️ Ошибка удаления — повторить"
            try:
                await bot.send_message(requester_id, f"⚠️ Заявка на удаление поста #{post_id} одобрена, но Telegram не дал удалить пост. Заявка возвращена на повторную обработку.")
            except Exception:
                pass
    else:
        button_label = "❌ Отклонено"
        try:
            await bot.send_message(
                requester_id,
                f"❌ Ваша заявка на удаление поста #{post_id} отклонена администрацией.",
            )
        except Exception as e:
            logger.warning(f"Не удалось уведомить инициатора заявки #{request_id}: {e}")

    await _update_deletion_reviewer_messages(admin_refs, button_label)
    await log("deletion_decision", f"request #{request_id} post #{post_id}: {status} by {decided_by}")
    if approve and button_label != "✅ Удалено":
        return True, "delete_failed"
    return True, status


async def _expire_deletion_request(request_id: int) -> None:
    claimed = await claim_deletion_request(request_id, decided_by=0, status="expired")
    if not claimed:
        return
    req = await get_deletion_request(request_id)
    if not req:
        return
    _, post_id, requester_id, _reason, _status, _created, _expire, _decided_by, _decided_time, admin_refs = req

    timeout_hours = get_setting("DELETION_REQUEST_TIMEOUT_HOURS")
    try:
        await bot.send_message(
            requester_id,
            f"⌛ Заявка на удаление поста #{post_id} автоматически отклонена — "
            f"администрация не ответила в течение {timeout_hours} ч.",
        )
    except Exception as e:
        logger.warning(f"Не удалось уведомить инициатора об истечении заявки #{request_id}: {e}")

    await _update_deletion_reviewer_messages(admin_refs, "⌛ Истекло")
    await log("deletion_expired", f"request #{request_id} post #{post_id} expired")


async def deletion_expiry_loop() -> None:
    """Фоновая задача: раз в 5 минут закрывает заявки на удаление, на
    которые никто из рецензентов не ответил за DELETION_REQUEST_TIMEOUT_HOURS."""
    while True:
        try:
            for request_id in await get_expired_deletion_requests():
                try:
                    await _expire_deletion_request(request_id)
                except Exception:
                    logger.exception(f"Ошибка при истечении заявки на удаление #{request_id}")
        except Exception:
            logger.exception("Ошибка в цикле проверки истёкших заявок на удаление")
        await asyncio.sleep(300)


_TIME_BOUND = re.compile(
    r"сегодня|завтра|вчера|сейчас|только что|утром|вечером|ночью|днём|днем|\bщас\b|"
    r"\d{1,2}[:.]\d{2}|\d{1,2}\s*(?:числа|января|февраля|марта|апреля|мая|июня|июля|августа|"
    r"сентября|октября|ноября|декабря)|смен[уаы]\b",
    re.I,
)


PHOTO_WAIT_MARK = "анализатор фото недоступен"


async def recheck_photo_waiting_posts(limit: int = 50) -> int:
    """Фото-посты, ушедшие людям только потому, что NudeNet был недоступен,
    после его восстановления проверяются заново автоматически. Возвращает
    число перепроверенных постов."""
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute(
            "SELECT id, message_id_moderators, chat_id_moderators FROM posts "
            "WHERE status='moderation' AND photo IS NOT NULL AND photo<>'' "
            "AND ai_reason LIKE ? ORDER BY id LIMIT ?",
            (f"%{PHOTO_WAIT_MARK}%", limit),
        )
        rows = await cur.fetchall()
    done = 0
    for post_id, old_msg, old_chat in rows:
        try:
            await route_new_post(post_id)
        except Exception:
            logger.exception("Перепроверка фото-поста #%s не удалась", post_id)
            continue
        done += 1
        post = await get_post_by_id(post_id)
        status = post[5] if post else None
        async with aiosqlite.connect(DB_NAME) as db:
            cur = await db.execute("SELECT message_id_moderators FROM posts WHERE id=?", (post_id,))
            row = await cur.fetchone()
        new_msg = row[0] if row else None
        if old_msg and old_chat and new_msg != old_msg:
            # Пост ушёл новой карточкой или решён автоматически — старую
            # карточку убираем, чтобы модераторы не решали его второй раз.
            try:
                await bot.delete_message(chat_id=old_chat, message_id=old_msg)
            except Exception:
                try:
                    await bot.edit_message_reply_markup(
                        chat_id=old_chat, message_id=old_msg,
                        reply_markup=disabled_moderation_keyboard(post_id, status or "moderation"))
                except Exception:
                    pass
        elif status in ("approved", "publishing", "published", "rejected"):
            await _disable_moderator_card(post_id, status)
        await log("photo_recheck", f"post #{post_id}: после восстановления NudeNet → {status}")
    return done


async def recheck_auto_rejected(days: int = 7) -> dict:
    """Заново прогоняет автоматически отклонённые посты через текущую
    модерацию. Прошедшие публикуются (автор получит «опубликован»),
    сомнительные уходят людям, снова отклонённые остаются отклонёнными —
    без повторного уведомления автора."""
    from app.database import get_auto_rejected_posts, reopen_rejected_post
    result = {"total": 0, "published": 0, "manual": 0, "rejected": 0, "stale": 0,
              "ids_published": [], "ids_manual": []}
    now = datetime.now(TIMEZONE).replace(tzinfo=None)
    for post_id in await get_auto_rejected_posts(days):
        post = await get_post_by_id(post_id)
        if not post:
            continue
        # «Работает ли сегодня каток?» недельной давности публиковать нельзя:
        # вопрос про конкретный день старше суток остаётся отклонённым.
        try:
            age = now - datetime.fromisoformat(post[4])
        except (TypeError, ValueError):
            age = timedelta(0)
        if age > timedelta(hours=24) and _TIME_BOUND.search(post[2] or ""):
            result["stale"] += 1
            continue
        if not await reopen_rejected_post(post_id):
            continue
        result["total"] += 1
        try:
            await route_new_post(post_id, recheck=True)
        except Exception:
            logger.exception("Перепроверка поста #%s завершилась ошибкой", post_id)
        post = await get_post_by_id(post_id)
        status = post[5] if post else "rejected"
        if status in ("approved", "publishing", "published"):
            result["published"] += 1
            result["ids_published"].append(post_id)
            try:
                await adjust_user_trust(post[1], 5.0)  # вернуть доверие, снятое за ошибочный отказ
            except Exception:
                pass
        elif status == "moderation":
            result["manual"] += 1
            result["ids_manual"].append(post_id)
        else:
            result["rejected"] += 1
    await log("recheck", f"перепроверка за {days} дн.: {result}")
    return result
