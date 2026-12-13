import asyncio
from aiogram import F, Router
from aiogram.types import *
from aiogram.fsm.context import FSMContext
from aiogram.exceptions import TelegramBadRequest
from datetime import datetime

import aiosqlite

from app.loader import bot, logger
from app.config import DB_NAME
from app.runtime_settings import get as get_setting
from app.database import *
from app.keyboards import *
from app.states import *
from app.validators import *
from app.services import *
from aiogram.filters import Command
from app.auth import AdminOnly, is_admin as _is_admin
from app.utils import h

router = Router()

# ================== КТО ОПУБЛИКОВАЛ/ОТКЛОНИЛ ==================
@router.callback_query(F.data.startswith("who_pub_"))
async def who_published(cb: CallbackQuery):
    try:
        post_id = int(cb.data.split("_")[2])
    except (ValueError, IndexError):
        return await cb.answer("❌ Неверный ID поста", show_alert=True)
    
    moderator_id, mod_username, reject_reason = await get_post_moderator_info(post_id)
    
    if moderator_id is None:
        return await cb.answer("❌ Информация о модераторе не найдена", show_alert=True)

    if moderator_id == 0:
        text = "🤖 Опубликовано автоматически ботом (по расписанию)."
    elif mod_username:
        text = f"👤 Опубликовал: @{mod_username}\nID: {moderator_id}"
    else:
        text = f"👤 Опубликовал: ID {moderator_id} (юзернейм неизвестен)"

    # Всплывающее окно Telegram не поддерживает HTML и ограничено ~200
    # символами — поэтому текст здесь простой и короткий, без разметки.
    await cb.answer(text, show_alert=True)

@router.callback_query(F.data.startswith("who_rej_"))
async def who_rejected(cb: CallbackQuery):
    try:
        post_id = int(cb.data.split("_")[2])
    except (ValueError, IndexError):
        return await cb.answer("❌ Неверный ID поста", show_alert=True)
    
    moderator_id, mod_username, reject_reason = await get_post_moderator_info(post_id)
    
    if moderator_id is None or not reject_reason:
        return await cb.answer("❌ Информация об отклонении не найдена", show_alert=True)

    if moderator_id == 0:
        base = "🤖 Отклонено автоматически ботом."
    elif mod_username:
        base = f"👤 Отклонил: @{mod_username}"
    else:
        base = f"👤 Отклонил: ID {moderator_id}"

    text = f"{base}\nПричина: {reject_reason}"
    # Всплывающее окно Telegram ограничено ~200 символами и не поддерживает
    # HTML — обрезаем длинные причины, чтобы гарантированно уместиться.
    if len(text) > 200:
        text = text[:197] + "..."

    await cb.answer(text, show_alert=True)

# ================== ПУБЛИКАЦИЯ (одним кликом, без лишнего второго подтверждения) ==================
@router.callback_query(F.data.regexp(r"^pub_\d+$"))
async def confirm_pub(cb: CallbackQuery):
    # Действие разрешено только из чата модераторов — это единственное
    # место, где показываются кнопки решения. Чат администраторов теперь
    # получает только готовый итог (см. services.notify_admins_outcome),
    # без кнопок вообще.
    if not await validate_chat_for_moderation(cb):
        return await cb.answer("⚠️ Это действие доступно только в теме модерации", show_alert=True)
    
    try:
        pid = int(cb.data.split("_")[1])
    except ValueError:
        return await cb.answer("Неверный ID поста", show_alert=True)

    # Используем общую services.publish_post — она же используется и для
    # автопубликации по расписанию, и для форс-паблиша из админ-панели.
    ok, reason = await publish_post(pid, moderator_id=cb.from_user.id)

    if not ok:
        messages = {
            "already_processed": "❌ Этот пост уже обработан (опубликован/отклонён кем-то ещё)!",
            "not_found": "❌ Пост не найден.",
        }
        return await cb.answer(messages.get(reason, f"❌ Ошибка публикации: {reason}"), show_alert=True)

    await cb.answer("✅ Пост опубликован!", show_alert=True)

    # Отключаем кнопки на самой карточке, чтобы по ней нельзя было кликнуть повторно.
    try:
        await bot.edit_message_reply_markup(
            chat_id=cb.message.chat.id,
            message_id=cb.message.message_id,
            reply_markup=disabled_moderation_keyboard(pid, "published"),
        )
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            logger.warning(f"Не удалось отключить кнопки карточки поста #{pid}: {e}")
    except Exception as e:
        logger.warning(f"Не удалось отключить кнопки карточки поста #{pid}: {e}")

# ================== ОТКЛОНЕНИЕ ==================
async def reset_reject_state(post_id: int, message_id: int, chat_id: int, text: str, photo: str = None):
    # Пост мог быть уже отклонён другим модератором (готовой причиной) или
    # опубликован — тогда возвращать активные кнопки нельзя.
    if await get_post_status(post_id) not in ("moderation", "approved"):
        return
    try:
        if photo:
            await bot.edit_message_caption(
                chat_id=chat_id,
                message_id=message_id,
                caption=text,
                parse_mode='HTML',
                reply_markup=moderation_keyboard(post_id)
            )
        else:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                parse_mode='HTML',
                reply_markup=moderation_keyboard(post_id)
            )
        logger.info(f"✅ Состояние отказа для поста #{post_id} сброшено")
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            logger.error(f"Ошибка при сбросе состояния отказа: {e}")
    except Exception as e:
        logger.error(f"Ошибка при сбросе состояния отказа: {e}")

async def reject_timeout_handler(state: FSMContext, post_id: int, message_id: int, 
                                chat_id: int, original_text: str, photo: str = None):
    await asyncio.sleep(60)
    
    data = await state.get_data()
    current_post_id = data.get("post_id")
    
    if current_post_id == post_id:
        current_state = await state.get_state()
        if current_state == RejectState.wait_reason.state:
            await state.clear()
            await reset_reject_state(post_id, message_id, chat_id, original_text, photo)

@router.callback_query(F.data.startswith("rej_"))
async def reject(cb: CallbackQuery, state: FSMContext):
    if not await validate_chat_for_moderation(cb):
        return await cb.answer("⚠️ Это действие доступно только в теме модерации", show_alert=True)
    
    try:
        pid = int(cb.data.split("_")[1])
    except ValueError:
        return await cb.answer("Неверный ID поста", show_alert=True)
    
    current_status = await get_post_status(pid)
    if current_status == "published":
        await cb.answer("❌ Этот пост уже опубликован!", show_alert=True)
        return
    elif current_status == "rejected":
        await cb.answer("❌ Этот пост уже отклонен!", show_alert=True)
        return
    
    message_id = cb.message.message_id
    chat_id = cb.message.chat.id
    topic_id = cb.message.message_thread_id
    
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute(
            "SELECT text, photo FROM posts WHERE id=?",
            (pid,)
        )
        row = await cur.fetchone()
        if not row:
            return await cb.answer("Пост не найден", show_alert=True)
        
        post_text, photo = row
        # html_text сохраняет разметку карточки (жирный, цитаты) и
        # экранирует пользовательский текст. Раньше брался «голый» text —
        # форматирование терялось, а символы "<"/"&" в тексте поста ломали
        # последующее редактирование карточки.
        original_text = cb.message.html_text if (cb.message.text or cb.message.caption) else ""
        if not original_text:
            original_text = f"Пост #{pid}\n\n{h(post_text)}"

    await state.set_state(RejectState.wait_reason)
    await state.update_data(
        post_id=pid,
        message_id=message_id,
        chat_id=chat_id,
        topic_id=topic_id,
        original_text=original_text,
        photo=photo,
        timestamp=datetime.now()
    )

    kb = reject_reasons_keyboard(pid, "rejr", f"cancel_rej_{pid}")

    # Отвечаем в ТОТ ЖЕ чат/тему, откуда пришёл клик (модераторы или
    # администраторы) — раньше это было жёстко зашито на чат модераторов,
    # из-за чего для постов, доступных только админам, ответ "опишите
    # причину" улетал бы не туда.
    await bot.send_message(
        chat_id=chat_id,
        message_thread_id=topic_id,
        text=f"❌ Отказ по посту #{pid}\n\nВыберите причину кнопкой или напишите свою (у вас 1 минута):",
        reply_markup=kb
    )
    await cb.answer()
    
    asyncio.create_task(reject_timeout_handler(state, pid, message_id, chat_id, original_text, photo))

@router.callback_query(F.data.startswith("cancel_rej_"))
async def cancel_rej(cb: CallbackQuery, state: FSMContext):
    try:
        pid = int(cb.data.split("_")[2])
    except ValueError:
        return await cb.answer("❌ Ошибка", show_alert=True)
    
    data = await state.get_data()
    current_post_id = data.get("post_id")
    
    if current_post_id != pid:
        return await cb.answer("❌ Несоответствие ID поста", show_alert=True)
    
    message_id = data.get("message_id")
    chat_id = data.get("chat_id")
    original_text = data.get("original_text")
    photo = data.get("photo")
    
    await state.clear()
    await reset_reject_state(pid, message_id, chat_id, original_text, photo)
    await cb.answer("❌ Отмена отклонения")

@router.message(RejectState.wait_reason)
async def reject_reason(msg: Message, state: FSMContext):
    data = await state.get_data()
    pid = data.get("post_id")
    if not pid:
        return await msg.answer("Ошибка: не найден ID поста.")
    
    message_id = data.get("message_id")
    chat_id = data.get("chat_id")
    topic_id = data.get("topic_id")
    original_text = data.get("original_text")
    photo = data.get("photo")
    timestamp = data.get("timestamp")
    
    if timestamp and (datetime.now() - timestamp).total_seconds() > 70:
        await state.clear()
        await reset_reject_state(pid, message_id, chat_id, original_text, photo)
        return await bot.send_message(
            chat_id=chat_id,
            message_thread_id=topic_id,
            text="⚠️ Время на указание причины истекло. Действие отменено."
        )
    
    reason_text = (msg.text or msg.caption or "").strip()
    if not reason_text:
        return await msg.answer("❌ Причина должна быть текстом. Опишите причину отказа.")

    await state.clear()

    # Общая services.reject_post: атомарный переход статуса, обновление
    # карточки у администраторов и уведомление автора — всё в одном месте,
    # без дублирования логики (как было раньше).
    ok = await reject_post(pid, moderator_id=msg.from_user.id, reason=reason_text)
    if not ok:
        return await msg.answer("⚠️ Этот пост уже был обработан другим модератором.")

    try:
        if photo:
            await bot.edit_message_caption(
                chat_id=chat_id,
                message_id=message_id,
                caption=original_text,
                parse_mode='HTML',
                reply_markup=disabled_moderation_keyboard(pid, "rejected")
            )
        else:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=original_text,
                parse_mode='HTML',
                reply_markup=disabled_moderation_keyboard(pid, "rejected")
            )
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            logger.error(f"Ошибка при обновлении сообщения: {e}")
    except Exception as e:
        logger.error(f"Ошибка при обновлении сообщения: {e}")

    await bot.send_message(
        chat_id=chat_id,
        message_thread_id=topic_id,
        text="✅ Причина отправлена пользователю."
    )

@router.callback_query(F.data == "disabled")
async def disabled_button_handler(cb: CallbackQuery):
    await cb.answer("❌ Это действие недоступно - пост уже был обработан модератором", show_alert=True)


# ================== ДИАГНОСТИКА ИИ ==================
# Кнопки «🤖 Почему ИИ так решил?» (карточка модерации) и «🤖 ИИ ошибся»
# (итог у администраторов) раньше не имели обработчиков — нажатие
# бесконечно «крутилось» без ответа.
@router.callback_query(F.data.startswith("why_ai_"))
async def why_ai(cb: CallbackQuery):
    try:
        post_id = int(cb.data.split("_")[2])
    except (ValueError, IndexError):
        return await cb.answer("❌ Неверный ID поста", show_alert=True)

    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute(
            "SELECT ai_score, ai_confidence, ai_decision, ai_reason FROM posts WHERE id=?",
            (post_id,),
        )
        row = await cur.fetchone()
    if not row:
        return await cb.answer("❌ Пост не найден.", show_alert=True)

    score, confidence, decision, reason = row
    if score is None:
        return await cb.answer("🤖 Анализ ИИ для этого поста не сохранён.", show_alert=True)

    decision_label = "автопубликация" if decision == "auto" else "ручная проверка"
    text = (
        f"🤖 Пост #{post_id}\n"
        f"Оценка: {float(score):.0f}/100, уверенность {float(confidence or 0):.0%}\n"
        f"Решение: {decision_label}\n"
        f"Причина: {reason or '—'}"
    )
    # Всплывающее окно Telegram ограничено 200 символами.
    if len(text) > 200:
        text = text[:197] + "..."
    await cb.answer(text, show_alert=True)


@router.callback_query(F.data.startswith("ai_error_"))
async def ai_error(cb: CallbackQuery):
    try:
        post_id = int(cb.data.split("_")[2])
    except (ValueError, IndexError):
        return await cb.answer("❌ Неверный ID поста", show_alert=True)

    if not await mark_ai_error(post_id, cb.from_user.id):
        if not _is_admin(cb.from_user.id):
            return await cb.answer("🚫 Отметить ошибку ИИ может только администратор.", show_alert=True)
        return await cb.answer("ℹ️ Вы уже отмечали ошибку ИИ для этого поста.", show_alert=True)
    await cb.answer("✅ Спасибо! Ошибка ИИ учтена.", show_alert=True)


async def _force_publish(post_id: int, admin_id: int) -> tuple[bool, str]:
    """Публикует отклонённый пост по решению админа. (успех, текст для админа)."""
    from app.database import get_post_source, revive_rejected_post
    source = (await get_post_source(post_id))[0]
    if source == "suggested":
        return False, ("ℹ️ Это предложенный пост — Telegram уже вернул его автору, "
                       "опубликовать заново нельзя.")
    if not await revive_rejected_post(post_id):
        return False, f"ℹ️ Пост #{post_id} не найден или уже не в статусе «отклонён»."
    ok, err = await publish_post(post_id, admin_id)
    if not ok:
        return False, f"⚠️ Не удалось опубликовать: {err}. Пост вернулся в очередь."
    # Пост опубликован админом (moderator_id > 0) — для обучения это пример
    # «одобрено». Отметку «ИИ ошибся» НЕ ставим: она означает «зря
    # опубликовано» и учила бы модель отклонять такие посты.
    return True, f"✅ Пост #{post_id} опубликован"


@router.callback_query(F.data.startswith("force_pub_"))
async def force_publish(cb: CallbackQuery):
    """Админ не согласен с отказом — пост публикуется одним нажатием."""
    if not _is_admin(cb.from_user.id):
        return await cb.answer("🚫 Только для администраторов.", show_alert=True)
    try:
        post_id = int(cb.data.rsplit("_", 1)[1])
    except ValueError:
        return await cb.answer("❌ Неверный ID поста", show_alert=True)
    ok, info = await _force_publish(post_id, cb.from_user.id)
    await cb.answer(info, show_alert=not ok)
    if ok:
        try:
            await cb.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=f"✅ Опубликован вручную · {cb.from_user.first_name}",
                                      callback_data="noop")]]))
        except Exception:
            pass


@router.message(Command("publish"), AdminOnly())
async def force_publish_command(msg: Message):
    """/publish 24 — опубликовать отклонённый пост (например, если ИИ ошибся)."""
    parts = (msg.text or "").split()
    ids = [int(p.lstrip("#")) for p in parts[1:] if p.lstrip("#").isdigit()]
    if not ids:
        return await msg.answer("Использование: <code>/publish 24</code> — можно несколько номеров через пробел.",
                                parse_mode="HTML")
    lines = []
    for pid in ids[:20]:
        lines.append((await _force_publish(pid, msg.from_user.id))[1])
    await msg.answer("\n".join(lines))


def _recheck_report(days: int, r: dict) -> str:
    if not r["total"] and not r.get("stale"):
        return f"♻️ За {days} дн. автоматически отклонённых постов нет."
    lines = [f"♻️ <b>Перепроверка за {days} дн.</b>\n",
             f"<blockquote>Проверено · <b>{r['total']}</b>\n"
             f"✅ Опубликовано / в очереди · <b>{r['published']}</b>\n"
             f"👀 На решение модераторам · <b>{r['manual']}</b>\n"
             f"❌ Отклонено снова · <b>{r['rejected']}</b></blockquote>"]
    if r["ids_published"]:
        lines.append("Опубликованы: " + ", ".join(f"#{i}" for i in r["ids_published"][:40]))
    if r["ids_manual"]:
        lines.append("У модераторов: " + ", ".join(f"#{i}" for i in r["ids_manual"][:40]))
    if r.get("stale"):
        lines.append(f"⏳ Не возвращены как устаревшие (вопрос про конкретный день старше суток): {r['stale']}")
    lines.append("\n<i>Авторы опубликованных постов получат уведомление. Повторно отклонённым "
                 "ничего не придёт; если не согласны — /publish номер.</i>")
    return "\n".join(lines)


async def _run_recheck(message: Message, days: int) -> None:
    wait = await message.answer(f"⏳ Перепроверяю отклонённые посты за {days} дн.…")
    r = await recheck_auto_rejected(days)
    text = _recheck_report(days, r)
    try:
        await message.bot.edit_message_text(chat_id=wait.chat.id, message_id=wait.message_id,
                                            text=text, parse_mode="HTML")
    except Exception:
        await message.answer(text, parse_mode="HTML")


@router.message(Command("recheck"), AdminOnly())
async def recheck_command(msg: Message):
    """/recheck [дней] — перепроверить автоматически отклонённые посты новой модерацией."""
    parts = (msg.text or "").split()
    days = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 7
    await _run_recheck(msg, max(1, min(days, 60)))


@router.callback_query(F.data == "admin_recheck")
async def recheck_button(cb: CallbackQuery):
    if not _is_admin(cb.from_user.id):
        return await cb.answer("🚫 Только для администраторов.", show_alert=True)
    await cb.answer()
    await _run_recheck(cb.message, 7)


@router.callback_query(F.data == "noop")
async def noop(cb: CallbackQuery):
    await cb.answer()


@router.callback_query(F.data.startswith("rejr_"))
async def reject_with_preset(cb: CallbackQuery, state: FSMContext):
    """Отказ готовой причиной одним нажатием — без ручного ввода."""
    if not await validate_chat_for_moderation(cb):
        return await cb.answer("⚠️ Это действие доступно только в теме модерации", show_alert=True)
    try:
        _, pid_s, idx_s = cb.data.split("_")
        pid, reason = int(pid_s), REJECT_REASONS[int(idx_s)]
    except (ValueError, IndexError):
        return await cb.answer("❌ Неверный запрос", show_alert=True)

    data = await state.get_data()
    if data.get("post_id") == pid:
        await state.clear()

    if not await reject_post(pid, moderator_id=cb.from_user.id, reason=reason):
        await cb.answer("⚠️ Этот пост уже обработан.", show_alert=True)
    else:
        await cb.answer(f"✅ Отклонено: {reason}")
    try:
        await cb.message.delete()
    except Exception:
        pass
