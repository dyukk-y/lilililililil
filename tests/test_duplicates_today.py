"""Повторы за сегодня: каток десять раз в день в канал не идёт."""
import aiosqlite
import pytest

from app.loader import bot
from tests import helpers as H

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest.fixture
def dup_on(monkeypatch):
    from app.runtime_settings import SETTINGS
    monkeypatch.setitem(SETTINGS, "DUPLICATE_TODAY", 1)
    monkeypatch.setitem(SETTINGS, "DUPLICATE_TODAY_SIMILARITY", 0.8)


async def _published(uid, text, photo=None, days_ago=0):
    from datetime import datetime, timedelta
    from app.config import DB_NAME, TIMEZONE
    from app.database import create_post, register_user
    await register_user(H.user(uid))
    pid = await create_post(uid, text, photo)
    when = (datetime.now(TIMEZONE).replace(tzinfo=None) - timedelta(days=days_ago)).isoformat()
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE posts SET status='published', time=?, published_at=?, channel_message_id=? WHERE id=?",
                         (when, when, 5000 + pid, pid))
        await db.commit()
    return pid


async def test_topic_and_people_keys():
    from app.duplicates import people, topics
    assert topics("🧑 работает завтра каток в центре?") == {"каток"}
    assert topics("👩 Кто-нибудь знает когда каток зальют") == {"каток"}
    # Поиск человека — не вопрос о катке
    assert topics("👩 что за мальчик был на катке в красной куртке, понравился") == set()
    assert people("👩 Расскажите про Алину Старшинскую") == people("🧑 Кто такая Алина Старшинская?")
    assert "@cheettas" in people("👩 Что за тип @Cheettas ?")


async def test_same_topic_today_is_duplicate(app_ready, dup_on):
    from app.duplicates import find_today_duplicate
    await _published(9801, "🧑 Кто-нибудь знает когда каток в центре зальют?")
    dup = await find_today_duplicate("👩 работает сегодня каток??")
    assert dup and "каток" in dup[2]
    assert await find_today_duplicate("👩 работает сегодня горка у парка??") is None


async def test_yesterday_is_not_duplicate(app_ready, dup_on):
    from app.duplicates import find_today_duplicate
    await _published(9802, "🧑 когда откроют бассейн тут вообще расскажите", days_ago=1)
    await _published(9803, "🧑 Расскажите про @olduser_x, занят?", days_ago=1)
    assert await find_today_duplicate("👩 Расскажите про @olduser_x пожалуйста") is None


async def test_same_person_today_is_duplicate(app_ready, dup_on):
    from app.duplicates import find_today_duplicate
    await _published(9804, "👩 Расскажите про Ярослава Пирогова, занят?")
    assert await find_today_duplicate("🧑 Кто такой Ярослав Пирогов? Как по общению")
    await _published(9805, "👩 расскажите про @dup_user_77 понравился")
    assert await find_today_duplicate("🧑 что за тип @DUP_USER_77 ?")
    assert await find_today_duplicate("🧑 что за тип @other_user_88 ?") is None


async def test_photo_captions_are_not_compared(app_ready, dup_on):
    from app.duplicates import find_today_duplicate
    await _published(9806, "🧑 расскажите о ней, занята? понравилась очень сильно", photo="ph_a")
    # Та же подпись, но к другому фото — другой человек
    assert await find_today_duplicate("🧑 расскажите о ней, занята? понравилась очень сильно",
                                      has_photo=True) is None


async def test_user_gets_instant_duplicate_answer(app_ready, fake, dup_on):
    await _published(9807, "🧑 будет ли сегодня концерт в ДК вечером кто знает")
    uid = 9808
    await app_ready.feed_update(bot, H.message_update(uid, "/start"))
    await app_ready.feed_update(bot, H.message_update(uid, "👩 а что сегодня в ДК будет, концерт?"))
    m = fake.of("SendMessage")[-1]
    assert "сегодня уже был" in m.text
    urls = [b.url for row in m.reply_markup.inline_keyboard for b in row if b.url]
    assert urls  # ссылка на пост в канале


async def test_route_rejects_duplicate(app_ready, fake, dup_on):
    from app.database import create_post, get_post_status, register_user
    from app.services import route_new_post
    await _published(9809, "🧑 когда будут продавать ёлки на площади?")
    await register_user(H.user(9810))
    pid = await create_post(9810, "👩 где купить ёлку, кто знает, когда привезут", None)
    await route_new_post(pid)
    assert await get_post_status(pid) == "rejected"
    note = [c for c in fake.of("SendMessage") if int(c.chat_id) == 9810][-1]
    assert "сегодня уже был" in note.text


async def test_ai_sees_today_posts(app_ready, fake, dup_on, monkeypatch):
    from app import config, llm
    from app.runtime_settings import SETTINGS
    from app.database import create_post, register_user
    from app.services import route_new_post
    monkeypatch.setitem(SETTINGS, "AUTOPILOT_FULL", 1)
    monkeypatch.setitem(SETTINGS, "LLM_MODERATION", 1)
    monkeypatch.setattr(config, "LLM_API_URL", "http://llm.test/v1")
    monkeypatch.setattr(config, "LLM_API_KEY", "sk-test")
    calls = []

    async def fake_chat(messages, vision=False, quiet=False):
        calls.append(messages)
        return '{"verdict": "reject", "rule": "duplicate", "reason": "Такой вопрос сегодня уже был."}'
    monkeypatch.setattr(llm, "_chat", fake_chat)
    await _published(9811, "🧑 подскажите во сколько сегодня закрывается почта")
    await register_user(H.user(9812))
    pid = await create_post(9812, "👩 до скольки сегодня работает почта на центральной?", None)
    await route_new_post(pid)
    assert "СЕГОДНЯ В КАНАЛЕ УЖЕ БЫЛИ" in calls[-1][-1]["content"]
    assert "закрывается почта" in calls[-1][-1]["content"]
    from app.database import get_post_status
    assert await get_post_status(pid) == "rejected"
