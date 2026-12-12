from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import *


from app.config import (
    ADMINS, SUPER_ADMINS, REQUIRED_SUBSCRIPTIONS,
)
from app.database import *
from app.keyboards import *
from app.states import *
from app.validators import *
from app.services import *
from app.tg_ui import show_screen

router = Router()


from app.auth import AdminOnly, is_admin as _is_admin

# ================== ADMIN PANEL ==================
async def _admin_panel_text() -> str:
    """Шапка админ-панели — короткая сводка «что требует внимания»."""
    c = await get_dashboard_counts()
    attention = []
    if c["manual"]:
        attention.append(f"🔎 Ждут решения · <b>{c['manual']}</b>")
    if c["deletion_requests"]:
        attention.append(f"🗑 Заявки на удаление · <b>{c['deletion_requests']}</b>")
    attention_text = "\n".join(attention) if attention else "✅ Всё обработано"
    return (
        "🛠 <b>Админ-панель</b>\n\n"
        f"{attention_text}\n\n"
        "<blockquote>"
        f"👥 Пользователи · <b>{c['users']}</b>  +{c['users_today']} сегодня\n"
        f"📅 В очереди · <b>{c['queued']}</b>\n"
        f"📤 Опубликовано сегодня · <b>{c['published_today']}</b>\n"
        f"⭐ Звёзд сегодня · <b>{c['stars_today']}</b>\n"
        f"🚫 В бане · <b>{c['banned']}</b>"
        "</blockquote>"
    )


@router.message(Command("admin"), AdminOnly())
async def admin_panel_command(msg: Message):
    from app.bot_commands import ensure_admin_commands
    await ensure_admin_commands(msg.bot, msg.from_user.id)
    await msg.answer(
        await _admin_panel_text(), parse_mode='HTML',
        reply_markup=admin_menu(msg.from_user.id in SUPER_ADMINS)
    )

@router.callback_query(F.data == "admin_panel")
async def admin_panel_callback(cb: CallbackQuery):
    if not _is_admin(cb.from_user.id):
        return await cb.answer("🚫 У вас нет доступа.", show_alert=True)
    
    # show_screen: если предыдущий экран был «богатым» сообщением или фото,
    # панель придёт новым сообщением вместо ошибки редактирования.
    await show_screen(cb.message, await _admin_panel_text(),
                      reply_markup=admin_menu(cb.from_user.id in SUPER_ADMINS))

@router.callback_query(F.data == "admin_mod")
async def admin_moderation(cb: CallbackQuery):
    if not _is_admin(cb.from_user.id):
        return await cb.answer("🚫 У вас нет доступа.", show_alert=True)
    from app import llm
    from app.runtime_settings import get as get_setting
    _, banned_count = await get_banned_users(page=1, per_page=1)
    _, words_count = await get_publication_blacklist(page=1, per_page=1)
    auto = "полный" if get_setting("AUTOPILOT_FULL") else "частичный"
    ai = ("работает" if llm.enabled() else "выключен") if llm.is_configured() else "не подключён"
    text = (
        "🛡 <b>Модерация</b>\n\n"
        "<blockquote>"
        f"🤖 Автопилот · {auto}\n"
        f"🧠 ИИ-модератор · {ai}\n"
        f"👤 В бане · <b>{banned_count}</b>\n"
        f"📝 Стоп-слов · <b>{words_count}</b>"
        "</blockquote>"
    )
    await cb.answer()
    await show_screen(cb.message, text, reply_markup=admin_moderation_menu())


@router.callback_query(F.data == "admin_sys")
async def admin_system(cb: CallbackQuery):
    if not _is_admin(cb.from_user.id):
        return await cb.answer("🚫 У вас нет доступа.", show_alert=True)
    from app.config import DB_NAME
    import os
    try:
        size = f"{os.path.getsize(DB_NAME) / 1024 / 1024:.1f} МБ"
    except OSError:
        size = "—"
    is_super = cb.from_user.id in SUPER_ADMINS
    text = (
        "⚙️ <b>Система</b>\n\n"
        f"<blockquote>🗄 База · {size}</blockquote>\n"
        + ("<i>Настройки бота, комментарий к постам, экспорт и восстановление базы.</i>"
           if is_super else "<i>Журнал действий и резервная копия базы.</i>")
    )
    await cb.answer()
    await show_screen(cb.message, text, reply_markup=admin_system_menu(is_super))


@router.callback_query(F.data == "blacklist")
async def blacklist_panel(cb: CallbackQuery):
    if not _is_admin(cb.from_user.id):
        return await cb.answer("🚫 У вас нет доступа.", show_alert=True)
    
    _, banned_count = await get_banned_users(page=1, per_page=1)
    _, blacklist_count = await get_publication_blacklist(page=1, per_page=1)
    
    text = (
        f"🚫 <b>Заблокированные пользователи и стоп-слова</b>\n\n"
        f"📊 <b>Статистика:</b>\n"
        f"👤 Заблокированных пользователей: <b>{banned_count}</b>\n"
        f"📝 Стоп-слов (маты/оскорбления/спам): <b>{blacklist_count}</b>\n\n"
        f"<i>Стоп-слова автоматически отклоняют пост ещё до отправки в очередь "
        f"на публикацию. Список можно свободно редактировать ниже.</i>\n\n"
        f"<i>Выберите действие:</i>"
    )
    
    await cb.message.edit_text(text, parse_mode='HTML', reply_markup=blacklist_menu())
