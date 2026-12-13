from aiogram import F, Router
from aiogram.types import *
from aiogram.fsm.context import FSMContext

import aiosqlite

from app.config import (
    DB_NAME,
)
from app.database import *
from app.keyboards import *
from app.states import *
from app.validators import *
from app.services import *
from app.utils import h, main_menu_text, progress_bar, edit_text_or_caption
from app.tg_ui import show_screen, tg_time
from datetime import datetime
from app.runtime_settings import get as get_setting

router = Router()

# ================== UNIVERSAL CANCEL ==================
@router.callback_query(F.data == "cancel_action")
async def cancel_action(cb: CallbackQuery, state: FSMContext):
    """Универсальная отмена пользовательских сценариев.

    Кнопка намеренно не требует админских прав: она используется в
    сценариях «Удалить запись» и «Узнать автора» и должна быть доступна
    любому пользователю, которому эти сценарии доступны.
    """
    await state.clear()
    await cb.answer("Отменено")
    await edit_text_or_caption(
        cb.message,
        main_menu_text(cb.from_user.first_name),
        parse_mode='HTML',
        reply_markup=main_menu(),
    )

# ================== RULES ==================
RULES_TEXT = (
    "📜 <b>Правила канала</b>\n\n"
    "Пост не выйдет, если в нём есть:\n"
    "<blockquote>"
    "🔞 интим, оскорбления, мат\n"
    "🧒 люди младше 14 лет — на фото или в тексте\n"
    "💊 запрещённые вещества\n"
    "🏍 питбайкеры\n"
    "📢 коммерческая реклама и продажи\n"
    "🔁 спам и повторы — один вопрос или один человек раз в день"
    "</blockquote>\n\n"
    "<i>Администрация вправе удалить любой пост.</i>"
)


@router.callback_query(F.data == "rules")
async def rules(cb: CallbackQuery):
    if await is_banned(cb.from_user.id):
        return await cb.answer("🚫 Вы заблокированы.", show_alert=True)
    await show_screen(cb.message, RULES_TEXT, reply_markup=rules_keyboard())


# ================== MENU ==================
@router.callback_query(F.data == "menu")
async def menu(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await show_screen(
        cb.message,
        main_menu_text(cb.from_user.first_name) + "\n\n<i>Бот от @maslyanino, ты сегодня прекрасно выглядишь 😘</i>",
        reply_markup=main_menu(),
    )


def _activity_level(n: int) -> str:
    if n >= 50:
        return "🔥 очень высокая"
    if n >= 20:
        return "🌿 высокая"
    if n >= 5:
        return "🌱 растёт"
    return "🌱 начальная"


# ================== PROFILE ==================
@router.callback_query(F.data == "profile")
async def profile(cb: CallbackQuery):
    if await is_banned(cb.from_user.id):
        return await cb.answer("🚫 Вы заблокированы.", show_alert=True)

    user_id = cb.from_user.id
    today = await posts_today(user_id)
    week = await posts_week(user_id)
    post_stats = await get_user_post_stats(user_id)
    comments_count, mentions_count = await get_user_extra_stats(user_id)

    reg, trust = None, 0.0
    try:
        async with aiosqlite.connect(DB_NAME) as db:
            cur = await db.execute("SELECT reg_date, trust_score FROM users WHERE user_id=?", (user_id,))
            row = await cur.fetchone()
        if row:
            reg = row[0]
            trust = float(row[1]) if row[1] is not None else 0.0
    except Exception:
        pass
    try:
        reg_html = datetime.fromisoformat(reg).strftime("%d.%m.%Y")
    except (TypeError, ValueError):
        reg_html = h(reg or "—")

    in_queue = post_stats.get("approved", 0) + post_stats.get("moderation", 0)
    daily_limit = get_setting('USER_DAILY_POST_LIMIT')
    from app.database import get_vip
    vip = await get_vip(user_id)
    status = (f"👑 <b>VIP</b> · до {tg_time(vip['expires_at'], '%d.%m.%Y')}" if vip
              else "Обычный аккаунт")
    name = h(cb.from_user.first_name or "Профиль")
    username = f" · @{h(cb.from_user.username)}" if cb.from_user.username else ""

    text = (
        f"👤 <b>{name}</b>{username}\n"
        f"{status}\n\n"
        f"<b>Сегодня</b>  {today} из {daily_limit}\n"
        f"{progress_bar(today, daily_limit)}\n\n"
        "<blockquote>"
        f"✅ Опубликовано · <b>{post_stats.get('published', 0)}</b>\n"
        f"⏳ В очереди · <b>{in_queue}</b>\n"
        f"❌ Отклонено · <b>{post_stats.get('rejected', 0)}</b>\n"
        f"🗓 За 7 дней · <b>{week}</b>"
        "</blockquote>\n"
        "<blockquote>"
        f"💬 Комментарии · <b>{comments_count}</b>  🔔 Упоминания · <b>{mentions_count}</b>\n"
        f"⚡ Активность · {_activity_level(comments_count + mentions_count)}\n"
        f"🛡 Доверие · <b>{trust:+.1f}</b>"
        "</blockquote>\n"
        f"<i>С нами с {reg_html} · ID <code>{user_id}</code></i>"
    )
    await show_screen(cb.message, text, reply_markup=profile_keyboard())


# ================== HELP / ADS ==================
@router.callback_query(F.data == "faq")
async def faq(cb: CallbackQuery):
    if await is_banned(cb.from_user.id):
        return await cb.answer("🚫 Вы заблокированы.", show_alert=True)
    limit = get_setting('USER_DAILY_POST_LIMIT')
    await show_screen(
        cb.message,
        "💬 <b>Помощь</b>\n\n"
        "<b>Как предложить пост</b>\n"
        "Пришлите боту текст или фото с подписью — бот покажет предпросмотр, "
        "останется нажать «✅ Отправить».\n\n"
        "<b>Сколько ждать</b>\n"
        "Обычно в течение суток. Без очереди — кнопка «⚡ Ускорить» "
        "или 👑 VIP.\n\n"
        "<b>Лимит</b>\n"
        f"До {limit} постов в сутки.\n\n"
        "<b>Почему отклонили</b>\n"
        "Причина всегда приходит в сообщении. Чаще всего — нарушение "
        "правил или повтор.",
        reply_markup=faq_keyboard(),
    )


@router.callback_query(F.data == "ads")
async def ads(cb: CallbackQuery):
    if await is_banned(cb.from_user.id):
        return await cb.answer("🚫 Вы заблокированы.", show_alert=True)
    await show_screen(
        cb.message,
        "📢 <b>Реклама в канале</b>\n\n"
        "<b>Размещение</b>\n"
        "<blockquote>"
        "24 часа — <b>199 ₽</b>\n"
        "48 часов — <b>289 ₽</b>\n"
        "72 часа — <b>379 ₽</b>\n"
        "Навсегда — <b>419 ₽</b>"
        "</blockquote>\n"
        "<b>Закреп</b> · к стоимости\n"
        "<blockquote>"
        "24 часа — <b>+199 ₽</b>\n"
        "48 часов — <b>+299 ₽</b>\n"
        "72 часа — <b>+399 ₽</b>"
        "</blockquote>\n"
        "<i>Остальные услуги — в прайс-листе.</i>",
        reply_markup=ads_keyboard(),
    )
