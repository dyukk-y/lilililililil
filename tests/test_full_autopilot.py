"""Полный автопилот модерации и мгновенная публикация ускоренных постов."""
import io

import aiosqlite
import pytest

from app.config import DB_NAME
from app.loader import bot
from tests import helpers as H

pytestmark = pytest.mark.asyncio(loop_scope="session")

CHANNEL = -1001000000001


@pytest.fixture()
def full(monkeypatch):
    from app import ai_learning
    from app.runtime_settings import SETTINGS
    monkeypatch.setitem(SETTINGS, "AUTOPILOT_FULL", 1)
    monkeypatch.setattr(ai_learning, "predict", lambda text: None)
    return SETTINGS


async def feed(dp, upd):
    await dp.feed_update(bot, upd)


async def _new(uid, text, photo=None):
    from app.database import create_post, register_user
    await register_user(H.user(uid))
    return await create_post(uid, text, photo)


async def _status(pid):
    from app.database import get_post_status
    return await get_post_status(pid)


async def _reason(pid):
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT reject_reason FROM posts WHERE id=?", (pid,))
        row = await cur.fetchone()
        return row[0] if row else None


# ---------- Правила канала ----------
async def test_rules_check():
    from app.rules_check import check_text
    assert check_text("🧑 ей 12 лет, кто знает") and "14" in check_text("🧑 ей 12 лет, кто знает")
    assert check_text("👩 учится в 6 классе")
    assert check_text("🧑 питбайкер на районе")
    assert check_text("🧑 у кого есть закладки")
    for ok in ("🧑 продам велосипед недорого", "👩 потеряла ключи у школы",
               "👩 работает завтра каток в мамоново?", "👩 Расскажите про Алину Старшинскую",
               "🧑 понравился мальчик, дайте юз!!", "👩 Что за тип @cheettas ? Увидела в комментах",
               "🧑 знаю его 5 лет, кто он", "🧑 видела 3 года назад", "🧑 парню 17 лет, кто знает",
               "👩 девушка из 10 класса", "🧑 кто знает этого парня с остановки"):
        assert check_text(ok) is None, ok


# ---------- Решение сразу, без людей ----------
async def test_normal_text_is_approved_instantly(app_ready, fake, full):
    from app.services import route_new_post
    pid = await _new(9501, "🧑 кто знает парня в синей куртке с остановки")
    await route_new_post(pid)
    assert await _status(pid) == "approved"


async def test_rule_violation_is_rejected_instantly_with_reason(app_ready, fake, full):
    from app.services import route_new_post
    pid = await _new(9502, "🧑 у кого есть закладки, подскажите")
    await route_new_post(pid)
    assert await _status(pid) == "rejected"
    note = [c for c in fake.of("SendMessage") if int(c.chat_id) == 9502][-1]
    assert "запрещённых веществах" in note.text


async def test_user_sees_only_rejection_not_submitted(app_ready, fake, full):
    uid = 9503
    await feed(app_ready, H.message_update(uid, "/start"))
    await feed(app_ready, H.message_update(uid, "🧑 этому мальчику 11 лет, кто знает его"))
    await feed(app_ready, H.callback_update(uid, "post_send"))
    texts = [c.text or "" for c in fake.of("SendMessage") if int(c.chat_id) == uid]
    assert "младше 14" in texts[-1]
    assert not any("отправлен на модерацию" in t for t in texts)


async def test_approved_post_offers_instant_publication(app_ready, fake, full):
    uid = 9504
    await feed(app_ready, H.message_update(uid, "/start"))
    await feed(app_ready, H.message_update(uid, "🧑 расскажите про парня в зелёной кепке"))
    await feed(app_ready, H.callback_update(uid, "post_send"))
    note = [c for c in fake.of("SendMessage") if "отправлен на модерацию" in (c.text or "")][-1]
    btn = note.reply_markup.inline_keyboard[0][0]
    assert btn.callback_data.startswith("priority_boost_") and "Опубликовать сразу" in btn.text


# ---------- Ускорение: прошёл проверку → публикуем моментально ----------
async def test_paid_boost_of_approved_post_publishes_instantly(app_ready, fake, full):
    from app.services import route_new_post
    uid = 9505
    pid = await _new(uid, "🧑 кто знает девушку в красном пальто")
    await route_new_post(pid)
    assert await _status(pid) == "approved"
    await feed(app_ready, H.pre_checkout_update(uid, f"priority|{pid}|{uid}"))
    assert fake.of("AnswerPreCheckoutQuery")[-1].ok is True
    await feed(app_ready, H.payment_update(uid, f"priority|{pid}|{uid}"))
    assert await _status(pid) == "published"
    assert any(int(c.chat_id) == CHANNEL and "красном пальто" in (c.text or "") for c in fake.of("SendMessage"))
    last = [c for c in fake.of("SendMessage") if int(c.chat_id) == uid][-1]
    assert "уже в канале" in last.text or "опубликован" in last.text
    # админам не надо напоминать о посте, который уже вышел
    assert not any("Приоритетная публикация" in (c.text or "") for c in fake.of("SendMessage"))
    assert not fake.of("RefundStarPayment")


async def test_unverifiable_photo_goes_to_human_and_boost_waits(app_ready, fake, full, monkeypatch):
    """Фото, которое не удалось проверить (анализатор недоступен), ждёт
    человека; оплаченное ускорение — с гарантией и напоминанием админам."""
    from app import services
    from app.services import route_new_post

    async def fake_download(*a, **k):
        return io.BytesIO(b"img")

    async def fake_analyze(data):
        return "0" * 16, "", True, ""

    monkeypatch.setattr(services.bot, "download", fake_download)
    monkeypatch.setattr(services, "analyze_media", fake_analyze)
    monkeypatch.setattr(services, "photo_detector_available", lambda: False)
    uid = 9506
    pid = await _new(uid, "👩 кто знает девушку на фото", photo="ph_x")
    await route_new_post(pid, photo_checked=True)
    assert await _status(pid) == "moderation"
    await feed(app_ready, H.payment_update(uid, f"priority|{pid}|{uid}"))
    assert await _status(pid) == "moderation"
    assert any("Приоритетная публикация" in (c.caption or c.text or "")
               for c in fake.of("SendPhoto") + fake.of("SendMessage"))


async def test_clean_photo_is_approved(app_ready, fake, full, monkeypatch):
    from app import services
    from app.services import route_new_post

    async def fake_download(*a, **k):
        return io.BytesIO(b"img")

    async def fake_analyze(data):
        return "f" * 16, "", True, ""

    monkeypatch.setattr(services.bot, "download", fake_download)
    monkeypatch.setattr(services, "analyze_media", fake_analyze)
    monkeypatch.setattr(services, "photo_detector_available", lambda: True)
    pid = await _new(9507, "👩 кто знает девушку с фото у фонтана", photo="ph_y")
    await route_new_post(pid, photo_checked=True)
    assert await _status(pid) == "approved"


async def test_full_autopilot_off_keeps_manual_flow(app_ready, fake, full):
    from app.services import route_new_post
    full["AUTOPILOT_FULL"] = 0
    pid = await _new(9508, "🧑 продам велосипед, кто купит")
    await route_new_post(pid)
    assert await _status(pid) != "rejected" or "покупке" not in (await _reason(pid) or "")


async def test_photo_with_short_caption_is_valid():
    from app.validators import validate_post_text
    assert validate_post_text("👩 кто это?", has_photo=True)[0]
    assert validate_post_text("🧑 расскажите", has_photo=True)[0]
    assert not validate_post_text("👩 кто это?")[0]  # без фото нужно больше слов


async def test_photo_waiting_for_nudenet_is_rechecked_after_recovery(app_ready, fake, full, monkeypatch):
    """Фото ушло людям, потому что NudeNet не работал; когда он снова работает,
    пост проверяется сам и публикуется, старая карточка модераторов убирается."""
    from app import services
    from app.services import route_new_post, recheck_photo_waiting_posts

    async def fake_download(*a, **k):
        return io.BytesIO(b"img")

    hashes = iter(["5c3a9e17b2d4f860", "0123456789abcdef", "fedcba9876543210", "13579bdf02468ace"] * 3)

    async def fake_analyze(data):
        # у каждого фото свой отпечаток (в очереди могут ждать и другие фото)
        return next(hashes), "", True, ""

    monkeypatch.setattr(services.bot, "download", fake_download)
    monkeypatch.setattr(services, "analyze_media", fake_analyze)
    monkeypatch.setattr(services, "photo_detector_available", lambda: False)
    pid = await _new(9508, "👩 кто знает девушку на фото у школы", photo="ph_z")
    await route_new_post(pid, photo_checked=False)
    assert await _status(pid) == "moderation"

    async def ok_check(data):
        return True, False, None, 0.0

    monkeypatch.setattr(services, "photo_detector_available", lambda: True)
    monkeypatch.setattr(services, "check_photo_nsfw_ex", ok_check)
    assert await recheck_photo_waiting_posts() >= 1
    async with aiosqlite.connect(DB_NAME) as db:
        r = await (await db.execute("SELECT ai_reason, auto_status FROM posts WHERE id=?", (pid,))).fetchone()
    assert await _status(pid) == "approved", r
    assert await recheck_photo_waiting_posts() == 0


async def test_unchecked_photo_is_not_treated_as_checked(app_ready, fake, full, monkeypatch):
    """Если NudeNet в момент проверки не ответил, фото не считается проверенным."""
    from app import services
    from app.services import route_new_post

    async def fake_download(*a, **k):
        return io.BytesIO(b"img")

    async def fake_analyze(data):
        return "93e1c07a5f2b6d48", "", True, ""

    async def not_checked(data):
        return False, False, None, 0.0

    monkeypatch.setattr(services.bot, "download", fake_download)
    monkeypatch.setattr(services, "analyze_media", fake_analyze)
    monkeypatch.setattr(services, "photo_detector_available", lambda: True)
    monkeypatch.setattr(services, "check_photo_nsfw_ex", not_checked)
    pid = await _new(9509, "👩 кто знает девушку с фото на остановке", photo="ph_w")
    await route_new_post(pid, photo_checked=False)
    assert await _status(pid) == "moderation"
