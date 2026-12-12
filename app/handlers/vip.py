"""VIP-подписка за Telegram Stars (Telegram сам списывает оплату раз в 30 дней).

Что даёт VIP:
- каждый пост автоматически уходит в приоритетную проверку (как платное
  ускорение, только без оплаты за каждый пост);
- VIP_FREE_REVEALS бесплатных расшифровок автора в месяц;
- скидка VIP_PIN_DISCOUNT_PERCENT% на закреп своего поста;
- бесплатная повторная отправка поста, который модераторы не успели проверить;
- значок 👑 в профиле.

Оплата идёт по ссылке createInvoiceLink с subscription_period=30 дней.
Каждое списание (первое и продления) приходит обычным successful_payment
с payload «vip|<user_id>» и обрабатывается в handlers/payments.py.
Отменить автопродление можно здесь же (editUserStarSubscription) или в
настройках Telegram — тогда VIP просто доработает до конца оплаченного срока.
"""
import logging
from datetime import datetime, timedelta

from aiogram import F, Router
from aiogram.types import CallbackQuery, LabeledPrice, Message

from app.config import TIMEZONE
from app.database import (
    consume_vip_reveal, get_post_by_id, get_star_purchase, get_username_by_user_id, get_vip,
    activate_vip, is_banned, log, record_star_purchase, return_vip_reveal, set_vip_canceled,
)
from app.keyboards import author_revealed_keyboard, menu_btn, vip_keyboard
from app.monetization import VIP_PERIOD_SECONDS, plural, stars_shop_button
from app.runtime_settings import get as get_setting
from app.tg_ui import EFFECT_CONFETTI, send_with_effect, tg_time

logger = logging.getLogger(__name__)
router = Router()


def vip_perks_text() -> str:
    reveals = get_setting("VIP_FREE_REVEALS")
    discount = get_setting("VIP_PIN_DISCOUNT_PERCENT")
    hours = get_setting("PRIORITY_GUARANTEE_HOURS")
    boost = get_setting("PRIORITY_BOOST_PRICE_STARS")
    reveal_price = get_setting("AUTHOR_LOOKUP_PRICE_STARS")
    lines = [f"⚡ Все ваши посты — в приоритетной проверке (до {hours} ч), без оплаты {boost} ⭐ за каждый"]
    if reveals:
        word = plural(reveals, "бесплатная расшифровка", "бесплатные расшифровки", "бесплатных расшифровок")
        lines.append(f"🔎 {reveals} {word} автора в месяц (обычно {reveal_price} ⭐ каждая)")
    if discount:
        lines.append(f"📌 Скидка {discount}% на закреп своего поста")
    lines.append("🔁 Бесплатная повторная отправка, если модераторы не успели")
    lines.append("👑 Значок VIP в профиле")
    return "\n".join(f"• {line}" for line in lines)


async def _invoice_link(bot, user_id: int) -> str | None:
    price = get_setting("VIP_PRICE_STARS")
    try:
        return await bot.create_invoice_link(
            title="VIP-статус на 30 дней",
            description="Приоритетная проверка всех постов, бесплатные расшифровки автора и скидки. "
                        "Продлевается автоматически, отключить можно в любой момент.",
            payload=f"vip|{user_id}",
            currency="XTR",
            prices=[LabeledPrice(label="VIP на 30 дней", amount=price)],
            subscription_period=VIP_PERIOD_SECONDS,
        )
    except Exception:
        logger.exception("Не удалось создать ссылку на VIP-подписку")
        return None


async def render_vip(bot, user_id: int):
    """(текст, клавиатура) экрана VIP."""
    vip = await get_vip(user_id)
    price = get_setting("VIP_PRICE_STARS")
    if vip:
        left = max(0, get_setting("VIP_FREE_REVEALS") - vip["reveals_used"])
        renew = ("⏸ Автопродление отключено — VIP действует до конца оплаченного срока."
                 if vip["is_canceled"] else f"🔄 Продлится автоматически за {price} ⭐.")
        text = (
            "👑 <b>У вас VIP-статус</b>\n\n"
            f"📅 Действует до: {tg_time(vip['expires_at'])}\n"
            f"🔎 Бесплатных расшифровок осталось: <b>{left}</b>\n"
            f"{renew}\n\n"
            f"<b>Что входит:</b>\n{vip_perks_text()}"
        )
        return text, vip_keyboard(None, active=True, canceled=vip["is_canceled"], shop_button=None)

    link = await _invoice_link(bot, user_id)
    text = (
        f"👑 <b>VIP-статус — {price} ⭐ в месяц</b>\n\n"
        f"{vip_perks_text()}\n\n"
        "<i>Оплата раз в 30 дней, отключить автопродление можно в любой момент.</i>"
    )
    if not link:
        text += "\n\n⚠️ Оформление временно недоступно, попробуйте позже."
    return text, vip_keyboard(link, active=False, canceled=False, shop_button=stars_shop_button())


@router.callback_query(F.data == "vip")
async def vip_screen(cb: CallbackQuery):
    if await is_banned(cb.from_user.id):
        return await cb.answer("🚫 Вы заблокированы.", show_alert=True)
    if cb.message.chat.type != "private":
        return await cb.answer("👑 VIP оформляется в личных сообщениях с ботом.", show_alert=True)
    await cb.answer()
    text, kb = await render_vip(cb.message.bot, cb.from_user.id)
    try:
        await cb.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except Exception:
        await cb.message.answer(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data.in_({"vip_renew_off", "vip_renew_on"}))
async def vip_toggle_renew(cb: CallbackQuery):
    vip = await get_vip(cb.from_user.id)
    if not vip or not vip["sub_charge_id"]:
        return await cb.answer("❌ Активной VIP-подписки нет.", show_alert=True)
    cancel = cb.data == "vip_renew_off"
    try:
        await cb.message.bot.edit_user_star_subscription(
            user_id=cb.from_user.id, telegram_payment_charge_id=vip["sub_charge_id"], is_canceled=cancel,
        )
    except Exception:
        logger.exception("Не удалось изменить автопродление VIP пользователя %s", cb.from_user.id)
        return await cb.answer(
            "⚠️ Не получилось. Управлять подпиской можно и в Telegram: Настройки → Мои звёзды.",
            show_alert=True,
        )
    await set_vip_canceled(cb.from_user.id, cancel)
    await log("vip_renew_" + ("off" if cancel else "on"), f"user {cb.from_user.id}")
    await cb.answer("⏸ Автопродление отключено" if cancel else "🔄 Автопродление включено")
    text, kb = await render_vip(cb.message.bot, cb.from_user.id)
    try:
        await cb.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except Exception:
        pass


async def complete_vip(msg: Message) -> None:
    """Вызывается из handlers/payments.py: первая оплата или продление."""
    payment = msg.successful_payment
    user_id = msg.from_user.id
    if not await record_star_purchase(user_id, "vip", None, payment.total_amount,
                                      payment.telegram_payment_charge_id):
        return  # повторная доставка того же платежа
    expires = payment.subscription_expiration_date
    if isinstance(expires, (int, float)):
        expires = datetime.fromtimestamp(expires, TIMEZONE)
    if not expires:
        expires = datetime.now(TIMEZONE) + timedelta(seconds=VIP_PERIOD_SECONDS)
    renewal = bool(payment.is_recurring) and not payment.is_first_recurring
    await activate_vip(user_id, expires, payment.telegram_payment_charge_id, is_first=not renewal)
    await log("vip_payment", f"user {user_id}: {'продление' if renewal else 'оформление'}, "
                             f"{payment.total_amount}⭐, до {expires}")
    if renewal:
        text = (f"👑 <b>VIP продлён</b> до {tg_time(expires)}.\n"
                "Бесплатные расшифровки автора снова доступны.")
    else:
        text = (f"👑 <b>Добро пожаловать в VIP!</b>\n\nСтатус действует до {tg_time(expires)} "
                f"и продлевается автоматически.\n\n{vip_perks_text()}")
    await send_with_effect(msg.bot, msg.chat.id, text, parse_mode="HTML",
                           effect_id=EFFECT_CONFETTI, reply_markup=menu_btn())


# ================== БЕСПЛАТНАЯ РАСШИФРОВКА АВТОРА ПО VIP ==================
@router.callback_query(F.data.startswith("vip_reveal_"))
async def vip_reveal(cb: CallbackQuery):
    from app.handlers.author_lookup import _lookup_text
    if await is_banned(cb.from_user.id):
        return await cb.answer("🚫 Вы заблокированы.", show_alert=True)
    try:
        post_id = int(cb.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        return await cb.answer("❌ Неверный запрос.", show_alert=True)
    post = await get_post_by_id(post_id)
    if not post:
        return await cb.answer("❌ Пост не найден.", show_alert=True)
    author_id = post[1]

    if author_id != cb.from_user.id and not await get_star_purchase(cb.from_user.id, post_id, "author_reveal"):
        if not await consume_vip_reveal(cb.from_user.id, get_setting("VIP_FREE_REVEALS")):
            return await cb.answer("❌ Бесплатные расшифровки в этом месяце закончились.", show_alert=True)
        if not await record_star_purchase(cb.from_user.id, "author_reveal", post_id, 0, None):
            await return_vip_reveal(cb.from_user.id)  # уже было куплено — не списываем
        await log("vip_reveal", f"user {cb.from_user.id} revealed post #{post_id}")

    username = await get_username_by_user_id(author_id)
    await cb.answer()
    await cb.message.edit_text(
        _lookup_text(author_id, username, revealed=True),
        parse_mode="HTML",
        reply_markup=author_revealed_keyboard(author_id, username),
    )
