"""Гарантия ускорения, новые цены закрепа, повторная отправка, VIP-подписка
и ссылка «купить звёзды» у каждой оплаты."""
import itertools
from datetime import datetime, timedelta

import aiosqlite
import pytest
from aiogram.types import SuccessfulPayment

from app.config import DB_NAME, TIMEZONE
from app.loader import bot
from tests import helpers as H
from tests.conftest import ADMIN_ID

pytestmark = pytest.mark.asyncio(loop_scope="session")
SHOP_URL = "https://t.me/theyasha_bot?start=ref_6702947726"
_charges = itertools.count(1)


async def feed(dp, upd):
    await dp.feed_update(bot, upd)


async def _post(uid, status="moderation", text="🧑 расскажите про этого парня"):
    from app.database import create_post, register_user
    await register_user(H.user(uid))
    pid = await create_post(uid, text, None)
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE posts SET status=? WHERE id=?", (status, pid))
        await db.commit()
    return pid


def _assert_pay_keyboard(invoice, amount):
    rows = invoice.reply_markup.inline_keyboard
    assert rows[0][0].pay is True and str(amount) in rows[0][0].text
    assert any(b.url == SHOP_URL for row in rows for b in row), "нет ссылки «купить звёзды»"


async def _boosts(post_id):
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT id, status, charge_id FROM priority_boosts WHERE post_id=?", (post_id,))
        return await cur.fetchall()


async def _shift_boost(post_id, *, deadline_minutes=None, reminder_minutes=None):
    now = datetime.now(TIMEZONE).replace(tzinfo=None)
    async with aiosqlite.connect(DB_NAME) as db:
        if deadline_minutes is not None:
            await db.execute("UPDATE priority_boosts SET deadline=? WHERE post_id=?",
                             ((now + timedelta(minutes=deadline_minutes)).isoformat(), post_id))
        if reminder_minutes is not None:
            await db.execute("UPDATE priority_boosts SET last_reminder_at=? WHERE post_id=?",
                             ((now + timedelta(minutes=reminder_minutes)).isoformat(), post_id))
        await db.commit()


def vip_payment(uid, *, first=True, amount=299):
    sp = SuccessfulPayment(
        currency="XTR", total_amount=amount, invoice_payload=f"vip|{uid}",
        telegram_payment_charge_id=f"vip_charge_{next(_charges)}", provider_payment_charge_id="",
        subscription_expiration_date=int((datetime.now(TIMEZONE) + timedelta(days=30)).timestamp()),
        is_recurring=True, is_first_recurring=first,
    )
    return H.message_update(uid, successful_payment=sp)


# ---------- Закреп: цены по срокам ----------
async def test_pin_prices_cheaper_for_longer_and_invoice_has_shop_link(app_ready, fake):
    from app.services import publish_post
    uid = 9101
    pid = await _post(uid)
    assert (await publish_post(pid, moderator_id=ADMIN_ID))[0]
    await feed(app_ready, H.callback_update(uid, f"pin_offer_{pid}"))
    offer = fake.of("SendMessage")[-1]
    labels = [b.text for row in offer.reply_markup.inline_keyboard for b in row]
    assert any("24 ч · 125 ⭐" in t for t in labels), labels
    assert "экономия" in offer.text

    await feed(app_ready, H.callback_update(uid, f"pin_buy_{pid}_24"))
    invoice = fake.of("SendInvoice")[-1]
    assert invoice.prices[0].amount == 125
    _assert_pay_keyboard(invoice, 125)


async def test_pin_prices_setting_validation(app_ready):
    from app.runtime_settings import get, set_value
    ok, _ = await set_value("PIN_PRICES", "1:15, 24:x")
    assert not ok
    ok, _ = await set_value("PIN_PRICES", "24:125,1:15,3:39,6:69,12:99")
    assert ok and get("PIN_PRICES") == "1:15,3:39,6:69,12:99,24:125"


# ---------- Ускорение: текст, гарантия, возврат, напоминания ----------
async def test_submission_message_shows_wait_and_guarantee(app_ready, fake, monkeypatch):
    from app import ai_learning
    monkeypatch.setattr(ai_learning, "predict", lambda text: None)  # не зависеть от обучения в других тестах
    uid = 9201
    await feed(app_ready, H.message_update(uid, "/start"))
    await feed(app_ready, H.callback_update(uid, "no_photo"))
    await feed(app_ready, H.message_update(uid, "🧑 расскажите про парня в зелёной куртке"))
    await feed(app_ready, H.callback_update(uid, "post_send"))
    note = [c for c in fake.of("SendMessage") if "отправлен на модерацию" in (c.text or "")][-1]
    assert "Обычное ожидание" in note.text
    assert "вернутся автоматически" in note.text
    first = note.reply_markup.inline_keyboard[0][0]
    assert first.callback_data.startswith("priority_boost_") and "50 ⭐" in first.text


async def test_boost_refunded_when_moderators_late(app_ready, fake):
    from app.services import check_priority_guarantees
    uid = 9202
    pid = await _post(uid)
    await feed(app_ready, H.callback_update(uid, f"priority_boost_{pid}"))
    _assert_pay_keyboard(fake.of("SendInvoice")[-1], 50)

    await feed(app_ready, H.payment_update(uid, f"priority|{pid}|{uid}", 50))
    rows = await _boosts(pid)
    assert len(rows) == 1 and rows[0][1] == "pending"
    # Повторное нажатие не выставляет второй счёт
    invoices = len(fake.of("SendInvoice"))
    await feed(app_ready, H.callback_update(uid, f"priority_boost_{pid}"))
    assert len(fake.of("SendInvoice")) == invoices

    # Напоминание админам, пока срок не вышел
    await _shift_boost(pid, reminder_minutes=-120)
    await check_priority_guarantees()
    reminders = [c for c in fake.of("SendMessage") if "Напоминание" in (c.text or "")]
    assert reminders and int(reminders[-1].chat_id) == ADMIN_ID

    # Срок вышел — звёзды возвращаются один раз
    await _shift_boost(pid, deadline_minutes=-1)
    await check_priority_guarantees()
    await check_priority_guarantees()
    assert len(fake.of("RefundStarPayment")) == 1
    assert (await _boosts(pid))[0][1] == "refunded"
    assert any("возвращены" in (c.text or "") for c in fake.of("SendMessage") if int(c.chat_id) == uid)
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT amount_stars FROM star_purchases WHERE user_id=? AND kind='refund'", (uid,))
        assert (await cur.fetchone())[0] == -50


async def test_boost_closed_without_refund_when_processed_in_time(app_ready, fake):
    from app.services import check_priority_guarantees, publish_post
    uid = 9203
    pid = await _post(uid)
    await feed(app_ready, H.payment_update(uid, f"priority|{pid}|{uid}", 50))
    assert (await publish_post(pid, moderator_id=ADMIN_ID))[0]
    await _shift_boost(pid, deadline_minutes=-1)
    await check_priority_guarantees()
    assert not fake.of("RefundStarPayment")
    assert (await _boosts(pid))[0][1] == "done"


async def test_boost_paid_for_already_processed_post_is_refunded(app_ready, fake):
    uid = 9204
    pid = await _post(uid, status="rejected")
    await feed(app_ready, H.payment_update(uid, f"priority|{pid}|{uid}", 50))
    assert fake.of("RefundStarPayment")
    assert not await _boosts(pid)


# ---------- Повторная отправка после отказа по таймауту ----------
async def test_timeout_rejection_offers_paid_resubmit(app_ready, fake):
    from app.services import reject_post
    uid = 9301
    pid = await _post(uid)
    await reject_post(pid, None, "Автоматический отказ: решение не было принято в течение 24 ч.",
                      offer_resubmit=True)
    notice = [c for c in fake.of("SendMessage") if int(c.chat_id) == uid][-1]
    btn = notice.reply_markup.inline_keyboard[0][0]
    assert btn.callback_data == f"resubmit_{pid}" and "50 ⭐" in btn.text

    await feed(app_ready, H.callback_update(uid, f"resubmit_{pid}"))
    invoice = fake.of("SendInvoice")[-1]
    assert invoice.payload == f"resubmit|{pid}|{uid}"
    _assert_pay_keyboard(invoice, 50)

    await feed(app_ready, H.pre_checkout_update(uid, f"resubmit|{pid}|{uid}"))
    assert fake.of("AnswerPreCheckoutQuery")[-1].ok is True
    await feed(app_ready, H.payment_update(uid, f"resubmit|{pid}|{uid}", 50))

    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT id, status FROM posts WHERE user_id=? AND id>? ORDER BY id", (uid, pid))
        new = await cur.fetchall()
    assert len(new) == 1
    new_id, status = new[0]
    # Прошедший автопроверку повтор публикуется сразу; иначе ждёт модератора.
    assert status in ("moderation", "approved", "published"), status
    assert (await _boosts(new_id))[0][2], "у оплаченного повтора должна быть гарантия с возвратом"
    assert not fake.of("RefundStarPayment")

    # Второй раз тот же пост отправить нельзя
    await feed(app_ready, H.pre_checkout_update(uid, f"resubmit|{pid}|{uid}"))
    assert fake.of("AnswerPreCheckoutQuery")[-1].ok is False


async def test_moderator_rejection_cannot_be_resubmitted(app_ready, fake):
    from app.services import reject_post
    uid = 9302
    pid = await _post(uid)
    await reject_post(pid, ADMIN_ID, "не подходит")
    notice = [c for c in fake.of("SendMessage") if int(c.chat_id) == uid][-1]
    assert notice.reply_markup is None
    await feed(app_ready, H.pre_checkout_update(uid, f"resubmit|{pid}|{uid}"))
    assert fake.of("AnswerPreCheckoutQuery")[-1].ok is False


# ---------- VIP-подписка ----------
async def test_vip_screen_creates_subscription_link(app_ready, fake):
    uid = 9401
    await feed(app_ready, H.message_update(uid, "/start"))
    await feed(app_ready, H.callback_update(uid, "vip"))
    link_call = fake.of("CreateInvoiceLink")[-1]
    assert link_call.subscription_period == 30 * 24 * 3600 and link_call.currency == "XTR"
    assert link_call.payload == f"vip|{uid}"
    screen = fake.of("EditMessageText")[-1]
    urls = [b.url for row in screen.reply_markup.inline_keyboard for b in row if b.url]
    assert "https://t.me/$test_invoice" in urls and SHOP_URL in urls


async def test_vip_payment_and_perks(app_ready, fake, monkeypatch):
    from app import ai_learning
    monkeypatch.setattr(ai_learning, "predict", lambda text: None)  # не зависеть от обучения в других тестах
    from app.database import get_vip, is_vip
    uid, author = 9402, 9403
    await feed(app_ready, H.pre_checkout_update(uid, f"vip|{uid}", 299))
    assert fake.of("AnswerPreCheckoutQuery")[-1].ok is True
    await feed(app_ready, H.pre_checkout_update(uid + 100, f"vip|{uid}", 299))
    assert fake.of("AnswerPreCheckoutQuery")[-1].ok is False

    await feed(app_ready, vip_payment(uid))
    assert await is_vip(uid)

    # Пост VIP сразу в приоритете, кнопки платного ускорения нет
    await feed(app_ready, H.message_update(uid, "/start"))
    await feed(app_ready, H.callback_update(uid, "no_photo"))
    await feed(app_ready, H.message_update(uid, "🧑 расскажите про девушку в белом"))
    await feed(app_ready, H.callback_update(uid, "post_send"))
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT MAX(id), status FROM posts WHERE user_id=?", (uid,))
        vip_post, vip_status = await cur.fetchone()
    if vip_status == "published":
        # Пост прошёл автопроверку — VIP публикуется мгновенно, без кнопки ускорения.
        assert not [c for c in fake.of("SendMessage") if c.reply_markup and int(c.chat_id) == uid
                    and any((b.callback_data or "").startswith("priority_boost_")
                            for r in c.reply_markup.inline_keyboard for b in r)]
    else:
        note = [c for c in fake.of("SendMessage") if "отправлен на модерацию" in (c.text or "")][-1]
        assert "У вас VIP" in note.text and note.reply_markup is None
    rows = await _boosts(vip_post)
    if rows:  # пост мог быть отклонён автопроверкой — тогда приоритет не нужен
        assert rows[0][2] is None  # без charge_id: возврата нет

    # Скидка на закреп: 125 * 0.8 = 100
    from app.monetization import pin_discount_for, pin_price_table
    assert pin_price_table(await pin_discount_for(uid))[24] == 100

    # Бесплатная расшифровка автора
    pid = await _post(author, status="published")
    await feed(app_ready, H.callback_update(uid, f"vip_reveal_{pid}"))
    assert "расшифрованы" in fake.of("EditMessageText")[-1].text
    assert (await get_vip(uid))["reveals_used"] == 1
    # Повторный просмотр того же поста не тратит расшифровку
    await feed(app_ready, H.callback_update(uid, f"vip_reveal_{pid}"))
    assert (await get_vip(uid))["reveals_used"] == 1


async def test_vip_free_resubmit_and_renewal_controls(app_ready, fake):
    from app.database import get_vip
    from app.services import reject_post
    uid = 9404
    await feed(app_ready, vip_payment(uid))
    first_charge = (await get_vip(uid))["sub_charge_id"]

    pid = await _post(uid)
    await reject_post(pid, None, "Автоматический отказ: решение не было принято в течение 24 ч.",
                      offer_resubmit=True)
    notice = [c for c in fake.of("SendMessage") if int(c.chat_id) == uid][-1]
    assert "VIP" in notice.reply_markup.inline_keyboard[0][0].text
    invoices = len(fake.of("SendInvoice"))
    await feed(app_ready, H.callback_update(uid, f"resubmit_{pid}"))
    assert len(fake.of("SendInvoice")) == invoices  # бесплатно, без счёта
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT COUNT(*) FROM posts WHERE user_id=? AND id>?", (uid, pid))
        assert (await cur.fetchone())[0] == 1

    # Продление: месяц обновляется, id подписки остаётся от первой оплаты
    await feed(app_ready, vip_payment(uid, first=False))
    vip = await get_vip(uid)
    assert vip["sub_charge_id"] == first_charge and vip["payments"] == 2

    await feed(app_ready, H.callback_update(uid, "vip_renew_off"))
    call = fake.of("EditUserStarSubscription")[-1]
    assert call.is_canceled is True and call.telegram_payment_charge_id == first_charge
    assert (await get_vip(uid))["is_canceled"] is True


# ---------- Ссылка «купить звёзды» у остальных счетов ----------
async def test_reveal_and_unlock_invoices_have_shop_link(app_ready, fake):
    from app.database import ban_user, register_user
    author, buyer = 9501, 9502
    pid = await _post(author, status="published")
    await register_user(H.user(buyer))
    await feed(app_ready, H.callback_update(buyer, f"reveal_author_{pid}"))
    from app.runtime_settings import get
    _assert_pay_keyboard(fake.of("SendInvoice")[-1], get("AUTHOR_LOOKUP_PRICE_STARS"))

    await ban_user(buyer, "тест", H.user(ADMIN_ID))
    await feed(app_ready, H.callback_update(buyer, "unlock_bot"))
    from app.runtime_settings import get
    _assert_pay_keyboard(fake.of("SendInvoice")[-1], get("UNLOCK_PRICE_STARS"))
