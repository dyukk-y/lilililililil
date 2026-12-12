"""Надёжность: дневной лимит, сбои публикации, зависшие посты, гонки и
защита от двойной оплаты."""
import asyncio
from datetime import datetime, timedelta

import aiosqlite
import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage

from app.config import DB_NAME, TIMEZONE
from app.loader import bot
from tests import helpers as H
from tests.conftest import ADMIN_ID

pytestmark = pytest.mark.asyncio(loop_scope="session")


def _now():
    return datetime.now(TIMEZONE).replace(tzinfo=None)


async def _post(uid, status="moderation", **cols):
    from app.database import create_post, register_user
    await register_user(H.user(uid))
    pid = await create_post(uid, "🧑 расскажите про этого парня", None)
    sets = {"status": status, **cols}
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(f"UPDATE posts SET {', '.join(f'{k}=?' for k in sets)} WHERE id=?",
                         (*sets.values(), pid))
        await db.commit()
    return pid


async def _row(pid, cols):
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute(f"SELECT {cols} FROM posts WHERE id=?", (pid,))
        return await cur.fetchone()


async def test_manual_publish_counts_toward_daily_limit(app_ready, fake):
    from app.database import get_published_count_for_date
    from app.services import publish_post
    today = _now().date().isoformat()
    before = await get_published_count_for_date(today)
    pid = await _post(7101)  # ручная модерация: scheduled_time нет
    assert (await publish_post(pid, moderator_id=ADMIN_ID))[0]
    assert await get_published_count_for_date(today) == before + 1

    # Досрочная публикация поста, запланированного на завтра, — тоже на сегодня
    tomorrow = (_now() + timedelta(days=1)).replace(hour=12).isoformat()
    pid2 = await _post(7101, status="approved", scheduled_time=tomorrow)
    assert (await publish_post(pid2, moderator_id=ADMIN_ID))[0]
    assert await get_published_count_for_date(today) == before + 2


async def test_failed_manual_publish_is_retried_not_stuck(app_ready, fake):
    from app.database import get_due_posts
    from app.services import publish_post
    pid = await _post(7102)
    fake.fail_methods["SendMessage"] = TelegramBadRequest(method=SendMessage(chat_id=1, text="x"), message="boom")
    ok, reason = await publish_post(pid, moderator_id=ADMIN_ID)
    fake.fail_methods.clear()
    assert not ok and reason == "telegram_publish_failed"
    status, scheduled = await _row(pid, "status, scheduled_time")
    assert status == "approved" and scheduled, "раньше пост зависал в очереди без времени публикации"
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE posts SET publish_next_retry_at=NULL WHERE id=?", (pid,))
        await db.commit()
    assert pid in await get_due_posts()


async def test_publish_gives_up_after_max_attempts(app_ready, fake):
    from app.database import MAX_PUBLISH_ATTEMPTS
    from app.services import publish_post
    pid = await _post(7103, status="approved", scheduled_time=_now().isoformat(),
                      publish_attempts=MAX_PUBLISH_ATTEMPTS)
    fake.fail_methods["SendMessage"] = TelegramBadRequest(method=SendMessage(chat_id=1, text="x"), message="bad photo")
    await publish_post(pid)
    fake.fail_methods.clear()
    status, auto_status, deadline = await _row(pid, "status, auto_status, review_deadline")
    assert status == "moderation" and auto_status == "pending_manual_review" and deadline
    assert any("не удалось опубликовать" in (c.text or "") for c in fake.of("SendMessage"))


async def test_shadow_mode_posts_expire(app_ready):
    from app.database import get_expired_manual_review_posts
    pid = await _post(7104, auto_status="shadow_manual",
                      review_deadline=(_now() - timedelta(minutes=1)).isoformat())
    assert pid in await get_expired_manual_review_posts()


async def test_stuck_publishing_recovered_without_restart(app_ready, fake):
    from app.services import recover_stuck_publishing
    old = (_now() - timedelta(hours=1)).isoformat()
    sent = await _post(7105, status="publishing", publishing_started_at=old, channel_message_id=555)
    lost = await _post(7105, status="publishing", publishing_started_at=old)
    fresh = await _post(7105, status="publishing", publishing_started_at=_now().isoformat())
    assert await recover_stuck_publishing(15) >= 2
    assert (await _row(sent, "status"))[0] == "published"
    assert (await _row(lost, "status"))[0] == "approved"
    assert (await _row(fresh, "status"))[0] == "publishing"  # ещё идёт, не трогаем


# Страховка: хранилище состояний и так очищает черновик сразу, но защита
# от параллельного двойного нажатия не должна зависеть от этой детали.
async def test_double_tap_send_creates_one_post(app_ready, fake):
    uid = 7106
    await app_ready.feed_update(bot, H.message_update(uid, "/start"))
    await app_ready.feed_update(bot, H.callback_update(uid, "no_photo"))
    await app_ready.feed_update(bot, H.message_update(uid, "🧑 расскажите про парня в оранжевой шапке"))
    await asyncio.gather(
        app_ready.feed_update(bot, H.callback_update(uid, "post_send")),
        app_ready.feed_update(bot, H.callback_update(uid, "post_send")),
    )
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT COUNT(*) FROM posts WHERE user_id=?", (uid,))
        assert (await cur.fetchone())[0] == 1


async def test_priority_cannot_be_paid_twice(app_ready, fake):
    uid = 7107
    pid = await _post(uid)
    await app_ready.feed_update(bot, H.pre_checkout_update(uid, f"priority|{pid}|{uid}"))
    assert fake.of("AnswerPreCheckoutQuery")[-1].ok is True
    await app_ready.feed_update(bot, H.payment_update(uid, f"priority|{pid}|{uid}", 50))
    await app_ready.feed_update(bot, H.pre_checkout_update(uid, f"priority|{pid}|{uid}"))
    assert fake.of("AnswerPreCheckoutQuery")[-1].ok is False


async def test_vip_cannot_be_bought_twice(app_ready, fake):
    from app.database import activate_vip
    uid = 7108
    await activate_vip(uid, datetime.now(TIMEZONE) + timedelta(days=20), "ch_vip_x", is_first=True)
    await app_ready.feed_update(bot, H.pre_checkout_update(uid, f"vip|{uid}", 299))
    assert fake.of("AnswerPreCheckoutQuery")[-1].ok is False
    # В момент продления (срок почти вышел) оплата проходит
    await activate_vip(uid, datetime.now(TIMEZONE) + timedelta(hours=1), "ch_vip_y", is_first=False)
    await app_ready.feed_update(bot, H.pre_checkout_update(uid, f"vip|{uid}", 299))
    assert fake.of("AnswerPreCheckoutQuery")[-1].ok is True


async def test_ad_delivery_gives_up_after_attempts(app_ready):
    from app.database import AD_DELIVERY_MAX_ATTEMPTS, claim_advertising_delivery, retry_advertising_delivery
    bid, uid = 999001, 7109
    for _ in range(AD_DELIVERY_MAX_ATTEMPTS):
        assert await claim_advertising_delivery(bid, uid)
        await retry_advertising_delivery(bid, uid, "flood wait")
    assert not await claim_advertising_delivery(bid, uid)  # больше не повторяется
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT status FROM advertising_broadcast_deliveries WHERE broadcast_id=? AND user_id=?",
                               (bid, uid))
        assert (await cur.fetchone())[0] == "failed"
