"""
Платное ускорение проверки поста ("⚡ Ускорить проверку" под сообщением
"Ваш пост отправлен на модерацию") и повторная отправка поста, который
отклонили только потому, что модераторы не успели ("🔁 Отправить снова").

Гарантия: оплаченный пост проверяют в течение PRIORITY_GUARANTEE_HOURS,
иначе звёзды возвращаются автоматически (services.check_priority_guarantees),
а админам до этого приходят напоминания. Обработка
pre_checkout_query/successful_payment централизована в handlers/payments.py.
"""
import logging

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message, InlineKeyboardMarkup, InlineKeyboardButton

from app.auth import is_admin
from app.runtime_settings import get as get_setting
from app.database import (
    get_post_by_id, get_post_reject_info, get_star_purchase, has_pending_priority, is_banned, is_vip,
    record_star_purchase,
)
from app.keyboards import menu_btn
from app.monetization import send_star_invoice
from app.services import publish_priority_post, refund_stars, resubmit_post, start_priority
from app.states import AdminPostState
from app.tg_ui import tg_time

logger = logging.getLogger(__name__)

router = Router()

RESUBMIT_REASON_MARK = "решение не было принято"


@router.callback_query(F.data.startswith("priority_boost_"))
async def priority_boost_start(cb: CallbackQuery):
    if await is_banned(cb.from_user.id):
        return await cb.answer("🚫 Вы заблокированы.", show_alert=True)

    try:
        post_id = int(cb.data.split("_")[2])
    except (ValueError, IndexError):
        return await cb.answer("❌ Неверный запрос.", show_alert=True)
    post = await get_post_by_id(post_id)
    if not post:
        return await cb.answer("❌ Пост не найден.", show_alert=True)

    if post[1] != cb.from_user.id:
        return await cb.answer("❌ Это не ваш пост.", show_alert=True)

    if post[5] not in ("moderation", "approved"):
        return await cb.answer("❌ Этот пост уже обработан, ускорять больше нечего.", show_alert=True)

    if await has_pending_priority(post_id):
        return await cb.answer("✅ Пост уже в приоритете — модераторы уведомлены.", show_alert=True)

    await cb.answer()
    price = get_setting("PRIORITY_BOOST_PRICE_STARS")
    hours = get_setting("PRIORITY_GUARANTEE_HOURS")
    await send_star_invoice(
        cb.message.bot, cb.message.chat.id,
        title="Ускорение проверки поста",
        description=(f"Пост #{post_id} проверят вне общей очереди в течение {hours} ч. "
                     "Не успеют — звёзды вернутся автоматически."),
        payload=f"priority|{post_id}|{cb.from_user.id}",
        label="Ускорение проверки",
        amount=price,
    )


async def complete_priority_boost(msg: Message, post_id: int) -> None:
    """Вызывается из handlers/payments.py после успешной оплаты."""
    payment = msg.successful_payment
    charge_id = payment.telegram_payment_charge_id
    if not await record_star_purchase(msg.from_user.id, "priority_boost", post_id, payment.total_amount, charge_id):
        return  # повторная доставка того же платежа

    post = await get_post_by_id(post_id)
    if not post or post[5] not in ("moderation", "approved"):
        # Пост успели обработать между счётом и оплатой — ускорять нечего.
        await refund_stars(msg.from_user.id, charge_id, payment.total_amount, post_id,
                           "пост уже обработан к моменту оплаты ускорения")
        await msg.answer("ℹ️ Пост уже обработан, поэтому звёзды за ускорение возвращены.",
                         reply_markup=menu_btn())
        return

    deadline = await start_priority(post_id, msg.from_user.id, charge_id, payment.total_amount)
    if (await get_post_by_id(post_id))[5] == "rejected":
        return  # снят как повтор — отказ и возврат звёзд автор уже получил
    if deadline is None:
        return await msg.answer(await _instant_text(post_id, "⚡ <b>Оплата получена — пост уже в канале!</b>"),
                                parse_mode="HTML", reply_markup=menu_btn())
    await msg.answer(
        "🚀 <b>Оплата получена! Пост поставлен в приоритет.</b>\n\n"
        f"Модераторы проверят его до {tg_time(deadline, '%H:%M')}. "
        "Если не успеют — звёзды вернутся автоматически.",
        parse_mode="HTML",
        reply_markup=menu_btn(),
    )


async def _instant_text(post_id: int, header: str) -> str:
    """Сообщение «пост прошёл автопроверку и сразу опубликован» со ссылкой."""
    from app.services import channel_post_link
    link = None
    try:
        from app.database import get_post_channel_message_id
        link = await channel_post_link(await get_post_channel_message_id(post_id))
    except Exception:
        pass
    text = header + "\n\nПост прошёл автоматическую проверку и опубликован без очереди."
    if link:
        text += f'\n\n👉 <a href="{link}">Смотреть пост</a>'
    return text


# ================== ПОВТОРНАЯ ОТПРАВКА С ПРИОРИТЕТОМ ==================
async def validate_resubmit(payer_id: int, post_id: int) -> str | None:
    """Текст ошибки или None. Используется и перед счётом, и в pre_checkout."""
    info = await get_post_reject_info(post_id)
    if not info:
        return "Пост не найден."
    user_id, _text, _photo, status, _moderator, reason, source = info
    if user_id != payer_id:
        return "Это не ваш пост."
    if source != "bot" or status != "rejected" or RESUBMIT_REASON_MARK not in (reason or ""):
        return "Повторно можно отправить только пост, который модераторы не успели проверить."
    if await get_star_purchase(payer_id, post_id, "resubmit"):
        return "Этот пост уже отправлен повторно."
    return None


@router.callback_query(F.data.startswith("resubmit_"))
async def resubmit_start(cb: CallbackQuery):
    if await is_banned(cb.from_user.id):
        return await cb.answer("🚫 Вы заблокированы.", show_alert=True)
    try:
        post_id = int(cb.data.split("_")[1])
    except (ValueError, IndexError):
        return await cb.answer("❌ Неверный запрос.", show_alert=True)
    error = await validate_resubmit(cb.from_user.id, post_id)
    if error:
        return await cb.answer(f"❌ {error}", show_alert=True)

    if await is_vip(cb.from_user.id):
        if not await record_star_purchase(cb.from_user.id, "resubmit", post_id, 0, None):
            return await cb.answer("❌ Этот пост уже отправлен повторно.", show_alert=True)
        await cb.answer()
        await _do_resubmit(cb.message, cb.from_user.id, post_id, charge_id=None, amount=0)
        return

    await cb.answer()
    price = get_setting("PRIORITY_BOOST_PRICE_STARS")
    hours = get_setting("PRIORITY_GUARANTEE_HOURS")
    await send_star_invoice(
        cb.message.bot, cb.message.chat.id,
        title="Повторная отправка с приоритетом",
        description=(f"Пост #{post_id} уйдёт на проверку снова — вне общей очереди, в течение {hours} ч. "
                     "Не успеют — звёзды вернутся автоматически."),
        payload=f"resubmit|{post_id}|{cb.from_user.id}",
        label="Повторная отправка",
        amount=price,
    )


async def complete_resubmit(msg: Message, post_id: int) -> None:
    """Вызывается из handlers/payments.py после успешной оплаты."""
    payment = msg.successful_payment
    charge_id = payment.telegram_payment_charge_id
    if not await record_star_purchase(msg.from_user.id, "resubmit", post_id, payment.total_amount, charge_id):
        return  # повторная доставка того же платежа
    await _do_resubmit(msg, msg.from_user.id, post_id, charge_id=charge_id, amount=payment.total_amount)


async def _do_resubmit(msg: Message, user_id: int, post_id: int, charge_id: str | None, amount: int) -> None:
    new_id = await resubmit_post(post_id, user_id)
    new_post = await get_post_by_id(new_id) if new_id else None
    if not new_post or new_post[5] not in ("moderation", "approved"):
        # Пост не прошёл автоматическую проверку заново — деньги не берём.
        if charge_id:
            await refund_stars(user_id, charge_id, amount, post_id, "повторный пост не прошёл автопроверку")
        await msg.answer(
            "❌ Повторно отправленный пост не прошёл автоматическую проверку."
            + (" Звёзды возвращены." if charge_id else ""),
            reply_markup=menu_btn(),
        )
        return
    deadline = await start_priority(
        new_id, user_id, charge_id, amount,
        header=None if charge_id else "👑 <b>VIP: повторная отправка, приоритетная проверка</b>",
    )
    if (await get_post_by_id(new_id))[5] == "rejected":
        return  # снят как повтор — автор уже получил отказ
    if deadline is None:
        return await msg.answer(
            await _instant_text(new_id, f"🔁 <b>Пост отправлен снова как #{new_id} и уже опубликован!</b>"),
            parse_mode="HTML", reply_markup=menu_btn())
    guarantee = ("Если не успеют — звёзды вернутся автоматически." if charge_id
                 else "👑 Бесплатно по VIP-статусу.")
    await msg.answer(
        f"🔁 <b>Пост отправлен снова как #{new_id}</b>\n\n"
        f"Он в приоритете: модераторы проверят его до {tg_time(deadline, '%H:%M')}. {guarantee}",
        parse_mode="HTML",
        reply_markup=menu_btn(),
    )


# ================== КНОПКИ АДМИНИСТРАТОРА В УВЕДОМЛЕНИИ О ПРИОРИТЕТЕ ==================
# Раньше у кнопок «🚀 Опубликовать сейчас» / «❌ Отклонить» в уведомлении о
# платном ускорении вообще не было обработчиков — нажатие ничего не делало,
# хотя пользователь уже заплатил за приоритет.
def _priority_done_keyboard(text: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=text, callback_data="disabled")]])


@router.callback_query(F.data.startswith("priority_pub_"))
async def priority_publish(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return await cb.answer("🚫 У вас нет доступа.", show_alert=True)
    try:
        post_id = int(cb.data.split("_")[2])
    except (ValueError, IndexError):
        return await cb.answer("❌ Неверный ID поста", show_alert=True)

    ok, reason = await publish_priority_post(post_id, cb.from_user.id)
    if not ok:
        messages = {
            "already_processed": "❌ Этот пост уже обработан (опубликован/отклонён).",
            "not_found": "❌ Пост не найден.",
            "forbidden": "🚫 У вас нет доступа.",
        }
        return await cb.answer(messages.get(reason, f"❌ Ошибка публикации: {reason}"), show_alert=True)

    await cb.answer("✅ Пост опубликован!", show_alert=True)
    try:
        await cb.message.edit_reply_markup(reply_markup=_priority_done_keyboard("✅ Опубликовано"))
    except Exception:
        pass


@router.callback_query(F.data.startswith("priority_rej_"))
async def priority_reject(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        return await cb.answer("🚫 У вас нет доступа.", show_alert=True)
    try:
        post_id = int(cb.data.split("_")[2])
    except (ValueError, IndexError):
        return await cb.answer("❌ Неверный ID поста", show_alert=True)

    post = await get_post_by_id(post_id)
    if not post or post[5] not in ("moderation", "approved"):
        return await cb.answer("❌ Этот пост уже обработан.", show_alert=True)

    # Дальше используется тот же сценарий, что и «❌ Отклонить пост» в
    # админ-панели: причина -> предпросмотр -> подтверждение.
    await state.set_state(AdminPostState.wait_reject_reason)
    await state.update_data(post_id=post_id)
    await cb.answer()
    from app.keyboards import reject_reasons_keyboard
    await cb.message.answer(
        f"📝 <b>Причина отклонения поста #{post_id}</b>\n\n"
        "Выберите готовую причину или напишите свою — она будет отправлена автору:",
        parse_mode="HTML",
        reply_markup=reject_reasons_keyboard(post_id, "arejr", "admin_reject_cancel"),
    )
