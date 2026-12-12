"""Меню команд Telegram (кнопка «/» у поля ввода).

Обычные пользователи видят только /start, /help, /cancel. Админам меню
с служебными командами ставится лично (BotCommandScopeChat). Telegram
отказывает, если админ ещё ни разу не писал боту, — поэтому меню
повторно ставится при его /start и /admin."""
import logging

from aiogram.types import BotCommand, BotCommandScopeAllPrivateChats, BotCommandScopeChat

logger = logging.getLogger(__name__)

USER_COMMANDS = [
    BotCommand(command="start", description="Главное меню"),
    BotCommand(command="help", description="Как пользоваться ботом"),
    BotCommand(command="cancel", description="Отменить действие"),
]

ADMIN_COMMANDS = [
    BotCommand(command="admin", description="Админ-панель"),
    BotCommand(command="post", description="Рекламный пост"),
    BotCommand(command="publish", description="Опубликовать отклонённый: /publish 24"),
    BotCommand(command="recheck", description="Перепроверить автоотказы: /recheck 7"),
    BotCommand(command="ai", description="Проверить ИИ-модератора"),
    BotCommand(command="ban", description="Заблокировать: /ban id причина"),
    BotCommand(command="unban", description="Разблокировать: /unban id"),
]

SUPER_COMMANDS = [
    BotCommand(command="restore", description="Восстановить базу из копии"),
]

_done: set[int] = set()


def admin_commands_for(user_id: int) -> list[BotCommand]:
    from app.config import SUPER_ADMINS
    from app.persistence import owner_id
    cmds = USER_COMMANDS + ADMIN_COMMANDS
    if user_id in SUPER_ADMINS or user_id == owner_id():
        cmds = cmds + SUPER_COMMANDS
    return cmds


async def ensure_admin_commands(bot, user_id: int) -> None:
    """Ставит админу личное меню команд (один раз за запуск)."""
    from app.auth import is_admin
    if user_id in _done or not is_admin(user_id):
        return
    try:
        await bot.set_my_commands(admin_commands_for(user_id), scope=BotCommandScopeChat(chat_id=user_id))
        _done.add(user_id)
    except Exception:
        logger.debug("Меню команд для админа %s не поставлено", user_id, exc_info=True)


async def setup_commands(bot) -> None:
    from app.auth import admin_ids_from_environment
    from app.config import ADMINS
    try:
        await bot.set_my_commands(USER_COMMANDS, scope=BotCommandScopeAllPrivateChats())
    except Exception:
        logger.warning("Не удалось установить меню команд", exc_info=True)
        return
    for admin_id in set(ADMINS) | admin_ids_from_environment():
        await ensure_admin_commands(bot, admin_id)
