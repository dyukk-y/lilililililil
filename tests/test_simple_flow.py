"""Упрощённый сценарий отправки поста: без выбора «с фото / без фото»,
пост можно прислать сразу, без кнопок."""
import aiosqlite
import pytest
from aiogram.types import PhotoSize

from app.config import DB_NAME
from app.loader import bot
from tests import helpers as H

pytestmark = pytest.mark.asyncio(loop_scope="session")

PHOTO = [PhotoSize(file_id="ph9", file_unique_id="u9", width=10, height=10)]


async def feed(dp, upd):
    await dp.feed_update(bot, upd)


async def _posts(uid):
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT text, photo FROM posts WHERE user_id=?", (uid,))
        return await cur.fetchall()


async def test_offer_goes_straight_to_input(app_ready, fake):
    uid = 9101
    await feed(app_ready, H.message_update(uid, "/start"))
    await feed(app_ready, H.callback_update(uid, "offer"))
    prompt = fake.of("EditMessageText")[-1]
    assert "Пришлите текст поста" in prompt.text
    buttons = {b.callback_data for r in prompt.reply_markup.inline_keyboard for b in r}
    assert "with_photo" not in buttons and "no_photo" not in buttons


async def test_text_without_buttons_becomes_draft(app_ready, fake):
    uid = 9102
    await feed(app_ready, H.message_update(uid, "/start"))
    await feed(app_ready, H.message_update(uid, "🧑 кто знает парня с вокзала"))
    preview = fake.of("SendMessage")[-1]
    assert preview.text == "🧑 кто знает парня с вокзала"
    assert preview.reply_markup.inline_keyboard[0][0].callback_data == "post_send"
    assert await _posts(uid) == []  # без подтверждения ничего не создаётся
    await feed(app_ready, H.callback_update(uid, "post_send"))
    assert len(await _posts(uid)) == 1


async def test_photo_without_caption_then_text(app_ready, fake):
    uid = 9103
    await feed(app_ready, H.message_update(uid, "/start"))
    await feed(app_ready, H.callback_update(uid, "offer"))
    await feed(app_ready, H.message_update(uid, None, photo=PHOTO))
    assert "текст к нему" in fake.of("SendMessage")[-1].text
    await feed(app_ready, H.message_update(uid, "девушка в красном у школы"))
    # эмодзи нет — бот спрашивает «О ком пост?», фото не теряется
    await feed(app_ready, H.callback_update(uid, "addemoji_f"))
    preview = fake.of("SendPhoto")[-1]
    assert preview.photo == "ph9" and preview.caption.startswith("👩 девушка в красном")
    await feed(app_ready, H.callback_update(uid, "post_send"))
    rows = await _posts(uid)
    assert len(rows) == 1 and rows[0][1] == "ph9"


async def test_new_photo_in_preview_keeps_text(app_ready, fake):
    uid = 9104
    await feed(app_ready, H.message_update(uid, "/start"))
    await feed(app_ready, H.message_update(uid, "🧑 парень на синей машине"))
    await feed(app_ready, H.message_update(uid, None, photo=PHOTO))
    preview = fake.of("SendPhoto")[-1]
    assert preview.photo == "ph9" and preview.caption == "🧑 парень на синей машине"


async def test_edit_button_keeps_preview(app_ready, fake):
    uid = 9105
    await feed(app_ready, H.message_update(uid, "/start"))
    await feed(app_ready, H.message_update(uid, "🧑 парень в зелёной куртке"))
    await feed(app_ready, H.callback_update(uid, "post_edit"))
    assert "пришлите исправленный текст" in fake.of("AnswerCallbackQuery")[-1].text
    await feed(app_ready, H.message_update(uid, "🧑 парень в жёлтой куртке"))
    await feed(app_ready, H.callback_update(uid, "post_send"))
    rows = await _posts(uid)
    assert len(rows) == 1 and "жёлтой" in rows[0][0]


async def test_short_text_outside_flow_gets_hint(app_ready, fake):
    uid = 9106
    await feed(app_ready, H.message_update(uid, "/start"))
    await feed(app_ready, H.message_update(uid, "ок"))
    assert "Не совсем понял" in fake.of("SendMessage")[-1].text
    assert await _posts(uid) == []


async def test_banned_user_text_is_not_drafted(app_ready, fake):
    from types import SimpleNamespace
    from app.database import ban_user
    uid = 9107
    await feed(app_ready, H.message_update(uid, "/start"))
    await ban_user(uid, "test", SimpleNamespace(id=1, username="admin"))
    await feed(app_ready, H.message_update(uid, "🧑 какой-то текст про парня"))
    assert "заблокированы" in fake.of("SendMessage")[-1].text
