"""Реклама: мастер, публикация сейчас/по расписанию, менеджер."""
from datetime import datetime, timedelta

import aiosqlite
import pytest

from app.config import DB_NAME, TIMEZONE
from app.loader import bot
from tests import helpers as H
from tests.conftest import ADMIN_ID

pytestmark = pytest.mark.asyncio(loop_scope="session")
CHANNEL = -1001000000001


async def feed(dp, upd):
    await dp.feed_update(bot, upd)


def _buttons(markup):
    return [b for row in markup.inline_keyboard for b in row]


def _last_markup(fake):
    for call in reversed(fake.calls):
        if getattr(call, "reply_markup", None) is not None:
            return call.reply_markup
    raise AssertionError("нет клавиатуры")


async def _start_post_draft(dp, fake):
    await feed(dp, H.message_update(ADMIN_ID, "/post"))
    await feed(dp, H.callback_update(ADMIN_ID, "ad_type:post"))
    await feed(dp, H.message_update(ADMIN_ID, "Реклама кофейни ☕"))
    ad_id = int(_last_markup(fake).inline_keyboard[0][0].callback_data.split(":")[1])
    return ad_id


async def test_post_ad_publish_now_and_manage(app_ready, fake):
    from app.database import get_ad
    ad_id = await _start_post_draft(app_ready, fake)
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_duration:{ad_id}:48"))
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_pin:{ad_id}:24"))
    summary = fake.of("EditMessageText")[-1]
    assert "Проверьте рекламу" in summary.text
    assert {"ad_confirm:" + str(ad_id), "ad_schedule:" + str(ad_id)} <= {b.callback_data for b in _buttons(summary.reply_markup)}

    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_confirm:{ad_id}"))
    ad = await get_ad(ad_id)
    assert ad["status"] == "published"
    assert [c for c in fake.of("CopyMessage") if int(c.chat_id) == CHANNEL]
    assert fake.of("PinChatMessage")

    # Менеджер: реклама видна в списке, продление и снятие закрепа работают
    await feed(app_ready, H.callback_update(ADMIN_ID, "admin_ad_post"))
    hub = fake.of("EditMessageText")[-1]
    assert f"#{ad_id}" in hub.text
    before = (await get_ad(ad_id))["expires_at"]
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_extend:{ad_id}:24"))
    after = (await get_ad(ad_id))["expires_at"]
    assert datetime.fromisoformat(after) - datetime.fromisoformat(before) == timedelta(hours=24)
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_unpin_now:{ad_id}"))
    assert (await get_ad(ad_id))["pin_expires_at"] is None
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_delete_now:{ad_id}"))
    assert (await get_ad(ad_id))["status"] == "published"  # сначала подтверждение
    assert "Удалить рекламу" in fake.of("EditMessageText")[-1].text
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_delete_yes:{ad_id}"))
    assert (await get_ad(ad_id))["status"] == "expired"


async def test_combo_with_relative_broadcasts_scheduled_then_published(app_ready, fake):
    from app.database import get_ad
    from app.handlers.advertising import publish_due_scheduled_ads
    await feed(app_ready, H.message_update(ADMIN_ID, "/post"))
    await feed(app_ready, H.callback_update(ADMIN_ID, "ad_type:combo"))
    await feed(app_ready, H.message_update(ADMIN_ID, "Комбо-реклама"))
    ad_id = int(_buttons(_last_markup(fake))[0].callback_data.split(":")[1])
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_combo:{ad_id}:72"))
    # Быстрая кнопка: рассылка через 24 ч после публикации
    assert any(b.callback_data == f"ad_bt:{ad_id}:24" for b in _buttons(_last_markup(fake)))
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_bt:{ad_id}:24"))
    assert "через 24 ч." in fake.of("EditMessageText")[-1].text

    when = datetime.now(TIMEZONE) + timedelta(hours=5)
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_schedule:{ad_id}"))
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_sched_at:{ad_id}:{int(when.timestamp())}"))
    ad = await get_ad(ad_id)
    assert ad["status"] == "scheduled"
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT scheduled_at FROM advertising_broadcasts WHERE ad_id=?", (ad_id,))
        (sched,) = await cur.fetchone()
    # Рассылка отсчитана от времени публикации, а не от момента настройки.
    assert abs((datetime.fromisoformat(sched) - when).total_seconds() - 24 * 3600) < 5

    # Пока время не пришло — ничего не публикуется
    await publish_due_scheduled_ads()
    assert (await get_ad(ad_id))["status"] == "scheduled"
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE advertising_posts SET publish_at=? WHERE id=?",
                         ((datetime.now(TIMEZONE) - timedelta(minutes=1)).isoformat(), ad_id))
        await db.commit()
    assert await publish_due_scheduled_ads() == 1
    assert (await get_ad(ad_id))["status"] == "published"
    note = [c for c in fake.of("SendMessage") if int(c.chat_id) == ADMIN_ID][-1]
    assert f"#{ad_id} опубликована" in note.text


async def test_schedule_manual_date_and_cancel(app_ready, fake):
    from app.database import get_ad
    ad_id = await _start_post_draft(app_ready, fake)
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_duration:{ad_id}:24"))
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_pin:{ad_id}:0"))
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_schedule:{ad_id}"))
    await feed(app_ready, H.message_update(ADMIN_ID, "01.01.2020 10:00"))
    assert "в будущем" in fake.of("SendMessage")[-1].text
    future = datetime.now(TIMEZONE) + timedelta(days=2)
    await feed(app_ready, H.message_update(ADMIN_ID, future.strftime("%d.%m.%Y %H:%M")))
    assert (await get_ad(ad_id))["status"] == "scheduled"
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_unschedule:{ad_id}"))
    assert (await get_ad(ad_id))["status"] == "cancelled"


async def test_failed_scheduled_publish_can_be_retried(app_ready, fake):
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import CopyMessage
    from app.database import get_ad, schedule_advertising_post
    from app.handlers.advertising import publish_due_scheduled_ads
    ad_id = await _start_post_draft(app_ready, fake)
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_duration:{ad_id}:24"))
    await schedule_advertising_post(ad_id, datetime.now(TIMEZONE) - timedelta(minutes=1))
    fake.fail_methods["CopyMessage"] = TelegramBadRequest(method=CopyMessage(chat_id=1, from_chat_id=1, message_id=1), message="chat not found")
    await publish_due_scheduled_ads()
    assert (await get_ad(ad_id))["status"] == "error"
    assert "Не удалось опубликовать" in [c for c in fake.of("SendMessage") if int(c.chat_id) == ADMIN_ID][-1].text

    fake.fail_methods.pop("CopyMessage")
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_card:{ad_id}"))
    assert any(b.callback_data == f"ad_publish_scheduled:{ad_id}" for b in _buttons(_last_markup(fake)))
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_publish_scheduled:{ad_id}"))
    assert (await get_ad(ad_id))["status"] == "published"


async def test_broadcast_outside_paid_period_is_rejected(app_ready, fake):
    await feed(app_ready, H.message_update(ADMIN_ID, "/post"))
    await feed(app_ready, H.callback_update(ADMIN_ID, "ad_type:combo"))
    await feed(app_ready, H.message_update(ADMIN_ID, "Комбо"))
    ad_id = int(_buttons(_last_markup(fake))[0].callback_data.split(":")[1])
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_combo:{ad_id}:72"))
    late = datetime.now(TIMEZONE) + timedelta(days=10)
    await feed(app_ready, H.message_update(ADMIN_ID, late.strftime("%d.%m.%Y %H:%M")))
    assert "оплаченный срок" in fake.of("SendMessage")[-1].text


# ---------- Исправления и кнопки (версия 27) ----------
async def _published_ad(dp, fake, *, buttons_text=None, pin=24):
    ad_id = await _start_post_draft(dp, fake)
    await feed(dp, H.callback_update(ADMIN_ID, f"ad_duration:{ad_id}:48"))
    await feed(dp, H.callback_update(ADMIN_ID, f"ad_pin:{ad_id}:{pin}"))
    if buttons_text:
        await feed(dp, H.callback_update(ADMIN_ID, f"ad_buttons:{ad_id}"))
        await feed(dp, H.message_update(ADMIN_ID, buttons_text))
    await feed(dp, H.callback_update(ADMIN_ID, f"ad_confirm:{ad_id}"))
    return ad_id


async def test_pin_expiry_unpins_the_right_message(app_ready, fake):
    """Раньше номер сообщения уходил в business_connection_id, и закреп не снимался."""
    from app.database import get_ad
    from app.scheduler import _process_ad_expiry
    ad_id = await _published_ad(app_ready, fake)
    ad = await get_ad(ad_id)
    await _process_ad_expiry(ad_id, ad["channel_message_id"], ad["expires_at"],
                             (datetime.now(TIMEZONE) - timedelta(minutes=1)).isoformat(), datetime.now(TIMEZONE))
    unpin = fake.of("UnpinChatMessage")[-1]
    assert unpin.message_id == ad["channel_message_id"] and unpin.business_connection_id is None
    assert (await get_ad(ad_id))["pin_expires_at"] is None


async def test_buttons_in_draft_preview_and_channel(app_ready, fake):
    from app.database import get_ad
    ad_id = await _start_post_draft(app_ready, fake)
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_duration:{ad_id}:24"))
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_pin:{ad_id}:0"))
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_buttons:{ad_id}"))
    await feed(app_ready, H.message_update(ADMIN_ID, "Каталог - https://shop.ru | Написать - @coffee_admin\nМеню https://menu.ru"))
    preview = fake.of("CopyMessage")[-1]
    urls = [b.url for row in preview.reply_markup.inline_keyboard for b in row]
    assert urls == ["https://shop.ru", "https://t.me/coffee_admin", "https://menu.ru"]
    summary = fake.of("SendMessage")[-1]
    assert "Кнопки: <b>3</b>" in summary.text
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_confirm:{ad_id}"))
    to_channel = [c for c in fake.of("CopyMessage") if int(c.chat_id) == CHANNEL][-1]
    assert [b.url for row in to_channel.reply_markup.inline_keyboard for b in row][0] == "https://shop.ru"
    assert (await get_ad(ad_id))["status"] == "published"


async def test_bad_buttons_explained(app_ready, fake):
    ad_id = await _start_post_draft(app_ready, fake)
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_duration:{ad_id}:24"))
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_pin:{ad_id}:0"))
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_buttons:{ad_id}"))
    await feed(app_ready, H.message_update(ADMIN_ID, "просто текст без ссылки"))
    assert "Текст - ссылка" in fake.of("SendMessage")[-1].text


async def test_edit_buttons_of_published_ad(app_ready, fake):
    from app.database import get_ad
    ad_id = await _published_ad(app_ready, fake)
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_buttons:{ad_id}"))
    await feed(app_ready, H.message_update(ADMIN_ID, "Заказать - https://order.ru"))
    edit = fake.of("EditMessageReplyMarkup")[-1]
    assert edit.message_id == (await get_ad(ad_id))["channel_message_id"]
    assert edit.reply_markup.inline_keyboard[0][0].url == "https://order.ru"
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_buttons_clear:{ad_id}"))
    assert fake.of("EditMessageReplyMarkup")[-1].reply_markup is None
    assert (await get_ad(ad_id))["buttons"] is None


async def test_early_delete_ends_subscription_and_broadcasts(app_ready, fake):
    from app.database import add_advertising_broadcast, add_advertising_subscription, get_ad
    ad_id = await _published_ad(app_ready, fake)
    now = datetime.now(TIMEZONE)
    await add_advertising_subscription(ad_id, {"type": "channel", "id": "-100777", "username": "@x", "name": "X",
                                               "url": "https://t.me/x"}, now, now + timedelta(hours=24))
    await add_advertising_broadcast(ad_id, 1, now + timedelta(hours=5))
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_delete_now:{ad_id}"))
    assert "подписка закончится" in fake.of("EditMessageText")[-1].text
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_delete_yes:{ad_id}"))
    assert (await get_ad(ad_id))["status"] == "expired"
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT status FROM advertising_subscriptions WHERE ad_id=?", (ad_id,))
        assert (await cur.fetchone())[0] == "expired"
        cur = await db.execute("SELECT status FROM advertising_broadcasts WHERE ad_id=?", (ad_id,))
        assert (await cur.fetchone())[0] == "cancelled"


async def test_expiry_delete_failure_alerts_with_buttons(app_ready, fake):
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import DeleteMessage
    from app.database import get_ad
    from app.scheduler import _process_ad_expiry
    ad_id = await _published_ad(app_ready, fake)
    ad = await get_ad(ad_id)
    fake.fail_methods["DeleteMessage"] = TelegramBadRequest(
        method=DeleteMessage(chat_id=CHANNEL, message_id=1), message="Bad Request: message can't be deleted")
    try:
        past = (datetime.now(TIMEZONE) - timedelta(minutes=1)).isoformat()
        await _process_ad_expiry(ad_id, ad["channel_message_id"], past, None, datetime.now(TIMEZONE))
    finally:
        fake.fail_methods.pop("DeleteMessage")
    assert (await get_ad(ad_id))["status"] == "published"  # не помечаем удалённой
    alert = [c for c in fake.of("SendMessage") if "Не удаётся удалить рекламный пост" in (c.text or "")][-1]
    data = [b.callback_data for row in alert.reply_markup.inline_keyboard for b in row]
    assert f"ad_mark_deleted:{ad_id}" in data
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_mark_deleted:{ad_id}"))
    assert (await get_ad(ad_id))["status"] == "expired"


async def test_late_publication_shifts_broadcasts(app_ready, fake):
    from app.advertising_service import publish_ad
    from app.database import add_advertising_broadcast, schedule_advertising_post
    ad_id = await _start_post_draft(app_ready, fake)
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_duration:{ad_id}:48"))
    await feed(app_ready, H.callback_update(ADMIN_ID, f"ad_pin:{ad_id}:0"))
    planned = datetime.now(TIMEZONE) - timedelta(hours=2)  # должна была выйти 2 ч назад
    await add_advertising_broadcast(ad_id, 1, planned + timedelta(hours=3))
    assert await schedule_advertising_post(ad_id, planned)
    assert (await publish_ad(ad_id)).ok
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT scheduled_at FROM advertising_broadcasts WHERE ad_id=?", (ad_id,))
        at = datetime.fromisoformat((await cur.fetchone())[0])
    assert at > datetime.now(TIMEZONE) + timedelta(hours=2, minutes=50)


async def test_parse_buttons_formats():
    from app.advertising_service import parse_buttons
    rows, err = parse_buttons("A - https://a.ru | B — t.me/b\nC https://c.ru")
    assert err is None and [[b["url"] for b in r] for r in rows] == [["https://a.ru", "https://t.me/b"], ["https://c.ru"]]
    assert parse_buttons("A - not a link")[1]
    assert parse_buttons("A - https://a | B - https://b | C - https://c | D - https://d")[1]


async def test_channel_rights_check(app_ready, fake, monkeypatch):
    from aiogram.types import ChatMemberAdministrator, User
    from app import advertising_service

    async def fake_member(chat_id, user_id):
        return ChatMemberAdministrator(
            user=User(id=user_id, is_bot=True, first_name="B"), can_be_edited=False, is_anonymous=False,
            can_manage_chat=True, can_delete_messages=False, can_manage_video_chats=False,
            can_restrict_members=False, can_promote_members=False, can_change_info=False,
            can_invite_users=True, can_post_stories=False, can_edit_stories=False, can_delete_stories=False,
            can_post_messages=True, can_edit_messages=True, can_pin_messages=False)

    monkeypatch.setattr(advertising_service.bot, "get_chat_member", fake_member)
    missing = await advertising_service.check_channel_rights()
    assert missing == ["удаление сообщений", "закрепление сообщений"]
