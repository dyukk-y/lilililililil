"""Восстановление базы из файла копии (как в sgugit): /admin → «♻️ Восстановить»
(или команда /restore) → прислать файл из сообщения «💾 Резервная копия базы»
→ подтвердить. Перед заменой текущая база сохраняется в BACKUP_DIR."""
import logging
from io import BytesIO

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.auth import AdminOnly
from app.config import SUPER_ADMINS
from app.persistence import TELEGRAM_DOWNLOAD_LIMIT, owner_id, push_backup, restore_from_bytes
from app.states import BackupRestoreState
from app.tg_ui import DANGER, btn
from app.utils import h

logger = logging.getLogger(__name__)
router = Router()

# Скачанный файл держим в памяти до подтверждения (не в FSM: он большой).
_PENDING: dict[int, bytes] = {}


async def download_file(bot, file_id: str) -> bytes:
    buf = await bot.download(file_id, destination=BytesIO())
    return buf.getvalue()


def can_restore(user_id: int) -> bool:
    return user_id in SUPER_ADMINS or user_id == owner_id()


def _cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="restore_cancel")]])


async def _ask_file(message: Message, state: FSMContext) -> None:
    await state.set_state(BackupRestoreState.wait_file)
    await message.answer(
        "♻️ <b>Восстановление базы</b>\n\n"
        "Пришлите файл копии — из сообщения «💾 Резервная копия базы» "
        "(<code>smotrbot-backup-….db.gz</code>) или из кнопки «🗄 Бэкап» (<code>.db</code>).\n\n"
        "⚠️ Все текущие данные будут заменены. Перед заменой бот сохранит копию текущей базы.",
        parse_mode="HTML", reply_markup=_cancel_kb(),
    )


@router.message(Command("restore"), AdminOnly())
async def restore_command(msg: Message, state: FSMContext):
    if not can_restore(msg.from_user.id):
        return await msg.answer("🚫 Восстанавливать базу может только главный администратор.")
    await _ask_file(msg, state)


@router.callback_query(F.data == "admin_restore")
async def restore_button(cb: CallbackQuery, state: FSMContext):
    if not can_restore(cb.from_user.id):
        return await cb.answer("🚫 Только для главного администратора.", show_alert=True)
    await cb.answer()
    await _ask_file(cb.message, state)


@router.callback_query(F.data == "restore_cancel")
async def restore_cancel(cb: CallbackQuery, state: FSMContext):
    _PENDING.pop(cb.from_user.id, None)
    await state.clear()
    await cb.answer("Отменено")
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


@router.message(BackupRestoreState.wait_file, F.document)
async def restore_file(msg: Message, state: FSMContext):
    if not can_restore(msg.from_user.id):
        await state.clear()
        return
    doc = msg.document
    if doc.file_size and doc.file_size > TELEGRAM_DOWNLOAD_LIMIT:
        return await msg.answer("❌ Файл больше 20 МБ — Telegram не даёт боту его скачать.",
                                reply_markup=_cancel_kb())
    blob = await download_file(msg.bot, doc.file_id)
    # Проверяем файл до подтверждения, ничего не меняя.
    from app.persistence import _inspect, _unpack
    import os
    import tempfile
    try:
        raw = _unpack(blob)
        fd, tmp = tempfile.mkstemp(suffix=".db")
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
        try:
            counts = _inspect(tmp)
        finally:
            os.remove(tmp)
    except ValueError as e:
        return await msg.answer(f"❌ {h(e)}\nПришлите другой файл.", reply_markup=_cancel_kb())

    _PENDING[msg.from_user.id] = blob
    await state.set_state(BackupRestoreState.confirm)
    await msg.answer(
        f"📦 Копия <code>{h(doc.file_name or 'без имени')}</code>\n"
        f"👤 Пользователей: <b>{counts['users']}</b>\n📝 Постов: <b>{counts['posts']}</b>\n\n"
        "Все текущие данные будут заменены. Продолжить?",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [btn("⚠️ Да, восстановить", "restore_confirm", style=DANGER)],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="restore_cancel")],
        ]),
    )


@router.message(BackupRestoreState.wait_file)
async def restore_not_file(msg: Message):
    await msg.answer("Пришлите файл копии документом или нажмите «Отмена».", reply_markup=_cancel_kb())


@router.callback_query(BackupRestoreState.confirm, F.data == "restore_confirm")
async def restore_confirm(cb: CallbackQuery, state: FSMContext):
    blob = _PENDING.pop(cb.from_user.id, None)
    await state.clear()
    if not blob or not can_restore(cb.from_user.id):
        return await cb.answer("Файл не найден, начните заново: /restore", show_alert=True)
    await cb.answer("⏳ Восстанавливаю…")
    try:
        counts = await restore_from_bytes(blob)
        await reload_after_restore()
    except ValueError as e:
        return await cb.message.answer(f"❌ {h(e)}")
    except Exception as e:
        logger.exception("Ошибка восстановления базы")
        return await cb.message.answer(f"❌ Не удалось восстановить: {h(e)}")
    from app.database import log
    await log("restore", f"admin {cb.from_user.id} восстановил базу: {counts}")
    await cb.message.answer(
        f"✅ <b>База восстановлена</b>\n👤 Пользователей: {counts['users']}\n📝 Постов: {counts['posts']}",
        parse_mode="HTML",
    )
    try:
        await push_backup(cb.message.bot, "после восстановления", force=True)
    except Exception:
        logger.warning("Не удалось обновить копию в Telegram после восстановления", exc_info=True)


async def reload_after_restore() -> None:
    """Догоняет схему (миграции) и перечитывает настройки из восстановленной базы."""
    from app.database import init_db
    from app.loader import dp
    from app.runtime_settings import load_settings
    await init_db()
    await load_settings()
    storage = dp.storage
    cache = getattr(storage, "_cache", None)
    if isinstance(cache, dict):
        cache.clear()
    # Хранилище диалогов держит своё соединение и создаёт таблицу только при
    # первом подключении. В старой копии таблицы может не быть — переподключаем.
    conn = getattr(storage, "_db", None)
    if conn is not None:
        storage._db = None
        try:
            await conn.close()
        except Exception:
            pass
