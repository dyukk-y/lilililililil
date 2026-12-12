"""Общие помощники платных функций: счёт со ссылкой «купить звёзды»,
цены закрепа (со скидкой VIP), оценка ожидания в очереди."""
import math
from typing import Dict, Optional

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice

from app.runtime_settings import get as get_setting, parse_pin_prices

VIP_PERIOD_SECONDS = 30 * 24 * 3600  # Telegram разрешает только 30 дней


def plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(n)
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def stars_shop_button() -> Optional[InlineKeyboardButton]:
    url = get_setting("STARS_SHOP_URL")
    if not url:
        return None
    return InlineKeyboardButton(text=get_setting("STARS_SHOP_LABEL"), url=url)


def pay_keyboard(amount: int) -> InlineKeyboardMarkup:
    """Клавиатура счёта: первой обязана идти кнопка оплаты, ниже — ссылка,
    где можно купить звёзды, если их не хватает."""
    rows = [[InlineKeyboardButton(text=f"Оплатить {amount} ⭐", pay=True)]]
    shop = stars_shop_button()
    if shop:
        rows.append([shop])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def send_star_invoice(bot, chat_id: int, *, title: str, description: str, payload: str,
                            label: str, amount: int):
    return await bot.send_invoice(
        chat_id=chat_id,
        title=title,
        description=description,
        payload=payload,
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=label, amount=amount)],
        reply_markup=pay_keyboard(amount),
    )


def pin_price_table(discount_percent: int = 0) -> Dict[int, int]:
    """{часы: цена} с учётом скидки (VIP)."""
    try:
        table = parse_pin_prices(get_setting("PIN_PRICES"))
    except ValueError:
        table = {1: 15, 3: 39, 6: 69, 12: 99, 24: 125}
    if discount_percent > 0:
        table = {h: max(1, math.ceil(p * (100 - discount_percent) / 100)) for h, p in table.items()}
    return table


async def pin_discount_for(user_id: int) -> int:
    from app.database import is_vip
    return get_setting("VIP_PIN_DISCOUNT_PERCENT") if await is_vip(user_id) else 0


def queue_wait_text(position: int) -> str:
    """Примерное ожидание без конкретного времени: размер очереди / дневной лимит."""
    limit = max(1, get_setting("DAILY_PUBLISH_LIMIT"))
    days = math.ceil(max(position, 1) / limit)
    if days <= 1:
        return "до суток"
    return f"~{days} {plural(days, 'день', 'дня', 'дней')}"
