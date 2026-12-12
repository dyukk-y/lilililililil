"""Общие команды и «страховочные» обработчики. Роутер подключается
ПОСЛЕДНИМ: сюда попадает только то, что не обработал никто другой."""
import logging

from aiogram import F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from app.keyboards import main_menu
from app.utils import main_menu_text

logger = logging.getLogger(__name__)
# commands_router подключается ПЕРВЫМ — иначе внутри сценария (например,
# при вводе текста поста) /cancel воспринимался как текст поста.
commands_router = Router()
# router подключается ПОСЛЕДНИМ — «страховочные» обработчики.
router = Router()

HELP_TEXT = (
    "ℹ️ <b>Как пользоваться ботом</b>\n\n"
    "✍️ <b>Предложить пост</b> — просто пришлите боту текст (можно с фото). "
    "Перед отправкой бот покажет, как пост будет выглядеть.\n"
    "⚡ <b>Ускорить проверку</b> — кнопка под сообщением об отправке.\n"
    "📌 <b>Закрепить пост</b> — кнопка в уведомлении о публикации.\n"
    "🗑 <b>Удалить запись</b> и 🔎 <b>узнать автора</b> — в разделе «Помощь».\n\n"
    "Команды: /start — меню, /cancel — отменить текущее действие."
)


@commands_router.message(Command("cancel"), F.chat.type == "private")
async def cancel_command(msg: Message, state: FSMContext):
    current = await state.get_state()
    if current and current.startswith("AdvertisingState"):
        # У мастера рекламы своя отмена (помечает черновик отменённым).
        raise SkipHandler()
    had_state = current is not None
    await state.clear()
    await msg.answer(
        ("❌ Действие отменено.\n\n" if had_state else "") + main_menu_text(msg.from_user.first_name),
        parse_mode="HTML",
        reply_markup=main_menu(),
    )


@commands_router.message(Command("help"), F.chat.type == "private")
async def help_command(msg: Message):
    await msg.answer(HELP_TEXT, parse_mode="HTML", reply_markup=main_menu())


def _looks_like_post(msg: Message) -> bool:
    if msg.photo:
        return True
    text = (msg.text or "").strip()
    if not text or text.startswith("/"):
        return False
    return len([w for w in text.split() if any(ch.isalpha() for ch in w)]) >= 3


@router.message(F.chat.type == "private", StateFilter(None))
async def fallback_message(msg: Message, state: FSMContext):
    """Сообщение вне сценария. Если это похоже на пост (фото или текст от
    трёх слов) — сразу берём его в работу как черновик: пользователю не
    нужно сначала искать кнопку. Ничего не уйдёт без нажатия «Отправить»
    в предпросмотре. Иначе — короткая подсказка."""
    if msg.successful_payment:
        return
    if _looks_like_post(msg):
        from app.database import is_banned
        from app.handlers import posting
        if await is_banned(msg.from_user.id):
            return await msg.answer("🚫 Вы заблокированы и не можете отправлять посты.")
        if await posting._limit_reached(msg.from_user.id):
            return await msg.answer(posting._limit_text(), reply_markup=main_menu())
        await posting.start_post_draft(state)
        return await posting.get_post_content(msg, state)
    await msg.answer(
        "🤔 Не совсем понял.\n\n"
        "✍️ Чтобы предложить пост — просто пришлите его текст сюда "
        "(можно с фото). Слишком короткие сообщения я не считаю постом.",
        reply_markup=main_menu(),
    )


@router.callback_query()
async def fallback_callback(cb: CallbackQuery):
    """Кнопка без обработчика (например, из очень старого сообщения) —
    раньше она бесконечно «крутилась»."""
    logger.info("Необработанная кнопка: %r", cb.data)
    await cb.answer("⌛ Эта кнопка устарела. Откройте меню заново: /start", show_alert=True)
