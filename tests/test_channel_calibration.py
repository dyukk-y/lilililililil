"""Посты того же вида, что реально выходят в канал (имена обезличены):
автопроверка не должна их отклонять."""
import pytest

from app.rules_check import check_text
from app.validators import validate_post_text

PUBLISHED_LIKE = [
    ("👩 / Расскажите про Имя Фамилия, занят? Шансы есть?", False),
    ("🧑 Кто такая @username? Как по общению?", False),
    ("👩 Кто такой Имя Фамилия с 3 школы 11 класса? Понравился подруге", False),
    ("👩 расскажите пожалуйста про Фамилия Имя из 17 группы. Хочю познакомится)", False),
    ("🧑 или 👩 / Что за девочка сегодня в новом фикспрайсе была?", False),
    ("👩 Кто занимаешься ламинированием ресниц в маслянино? Посоветуйте хорошего мастера", False),
    ("👩 никто не терял кошечку? бегает по свободному", True),
    ("👩 / Может кто отдает щенка маленькой породы?", False),
    ("🧑 / Кто едет в Олимпиец на профильную смену с 23 по 29 ноября", False),
    ("🧑 Кто-нибудь знает когда каток в центре зальют?", False),
    ("🧑 Кто знает, открыли ли каток в центре или малолетнем парке?", False),
    ("🧑 Расскажите о этих малолеток, которые кидали в нас камни на мосту.", False),
    ("🧑 / Расскажите что за девочка? Ник рафаэль спайс занята нет?", False),
    ("👩 / Что за мальчик? / Понравился", True),
    ("🧑 / Что за девочка?", True),
    ("🧑 расскажите о ней", True),
    ("🧑 или 👩 можете скинуть номер рукопашки или ММА", False),
    ("👩 Что за типочки снеговика на стадионе построили?", False),
]


@pytest.mark.parametrize("text,photo", PUBLISHED_LIKE)
def test_channel_style_posts_pass(text, photo):
    assert check_text(text) is None, text
    assert validate_post_text(text, has_photo=photo)[0], text


@pytest.mark.parametrize("text", [
    "🧑 ей 12 лет, кто знает",
    "👩 кто такая из 6 класса",
    "👩 расскажите про новенькую с 7а класса",
    "👩 / С кем можно пообщаться 11-13 лет девочки",
    "🧑 у кого есть закладки",
    "🧑 спайс курит за гаражами",
    "🧑 питбайкеры опять гоняют",
])
def test_real_violations_still_caught(text):
    assert check_text(text), text


def test_all_real_channel_posts_pass_auto_checks():
    """Каждый реальный пост из канала проходит автопроверку бота."""
    from app.channel_examples import CHANNEL_POSTS
    from app.text_quality import detect_gibberish
    assert len(CHANNEL_POSTS) > 500
    for text, photo in CHANNEL_POSTS:
        assert check_text(text) is None, text
        assert validate_post_text(text, has_photo=photo)[0], text
        assert not detect_gibberish(text)[0], text


def test_channel_posts_are_anonymized():
    import re
    from app.channel_examples import CHANNEL_POSTS
    for text, _ in CHANNEL_POSTS:
        assert not re.search(r"@(?!ник\b)\w", text), text


def test_ai_prompt_contains_channel_posts():
    from app import llm
    block = llm.channel_block()
    assert "РЕАЛЬНЫЕ ПОСТЫ" in block and block.count("\n- ") >= 50
    assert "каток" in block.lower() or "смен" in block.lower()


@pytest.mark.asyncio(loop_scope="session")
async def test_learning_model_uses_channel_posts(app_ready):
    from app import ai_learning
    from app.channel_examples import CHANNEL_POSTS
    samples = await ai_learning._load_samples()
    texts = {t for t, label in samples if label == "ok"}
    assert CHANNEL_POSTS[0][0] in texts


@pytest.mark.asyncio(loop_scope="session")
async def test_force_publish_does_not_teach_model_to_reject(app_ready, fake):
    import aiosqlite
    from app.config import DB_NAME
    from app.database import create_post
    from app.loader import bot
    from app.services import reject_post
    from tests import helpers as H
    from tests.conftest import ADMIN_ID
    from app.database import register_user
    await register_user(H.user(9740))
    pid = await create_post(9740, "👩 Расскажите про Имя Фамилия, занят?", None)
    await reject_post(pid, moderator_id=None, reason="тест")
    await app_ready.feed_update(bot, H.callback_update(ADMIN_ID, f"force_pub_{pid}"))
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute("SELECT COUNT(*) FROM ai_corrections WHERE post_id=?", (pid,))
        assert (await cur.fetchone())[0] == 0
        cur = await db.execute("SELECT status, moderator_id FROM posts WHERE id=?", (pid,))
        status, mod = await cur.fetchone()
    assert status == "published" and mod == ADMIN_ID
