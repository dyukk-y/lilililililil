"""Главное меню, «Помощь», профиль и скрытые служебные команды."""
import pytest

from app.loader import bot
from tests import helpers as H
from tests.conftest import ADMIN_ID

pytestmark = pytest.mark.asyncio(loop_scope="session")

USER = 98711


def _last_screen(fake):
    for c in reversed(fake.calls):
        if type(c).__name__ in ("EditMessageText", "SendMessage"):
            return c


def _callbacks(markup):
    return [b.callback_data or b.url for row in markup.inline_keyboard for b in row]


async def test_main_menu_is_short_and_keeps_referral_links(app_ready, fake):
    from app.keyboards import main_menu
    kb = main_menu()
    assert len(kb.inline_keyboard) <= 4
    items = _callbacks(kb)
    assert items[0] == "offer"
    assert {"profile", "vip", "faq"} <= set(items)
    assert "https://t.me/theyasha_bot?start=ref_6702947726" in items
    assert "https://t.me/YashaVPN_robot?start=anhVIOjJ" in items


async def test_help_holds_secondary_sections(app_ready, fake):
    await app_ready.feed_update(bot, H.message_update(USER, "/start"))
    await app_ready.feed_update(bot, H.callback_update(USER, "faq"))
    m = _last_screen(fake)
    assert "Помощь" in m.text
    assert {"rules", "ads", "author_lookup_start", "delete_post_request", "admins", "menu"} <= set(
        _callbacks(m.reply_markup))
    for screen in ("rules", "ads", "admins"):
        await app_ready.feed_update(bot, H.callback_update(USER, screen))
        m = _last_screen(fake)
        assert "faq" in _callbacks(m.reply_markup), screen


async def test_profile_links_my_posts(app_ready, fake):
    await app_ready.feed_update(bot, H.message_update(USER, "/start"))
    await app_ready.feed_update(bot, H.callback_update(USER, "profile"))
    m = _last_screen(fake)
    assert {"my_posts", "vip", "donate", "menu"} <= set(_callbacks(m.reply_markup))


@pytest.mark.parametrize("command", ["/admin", "/post", "/ai", "/restore", "/ban 1", "/unban 1"])
async def test_admin_commands_hidden_from_users(app_ready, fake, command):
    uid = USER + 10 + len(command) * 7 + ord(command[1])
    await app_ready.feed_update(bot, H.message_update(uid, "/start"))
    before = len(fake.of("SendMessage"))
    await app_ready.feed_update(bot, H.message_update(uid, command))
    sent = fake.of("SendMessage")[before:]
    assert sent, command
    text = sent[-1].text
    assert "Не совсем понял" in text
    assert "доступ" not in text.lower()


async def test_admin_gets_personal_command_menu(app_ready, fake):
    from app import bot_commands
    bot_commands._done.discard(ADMIN_ID)
    await app_ready.feed_update(bot, H.message_update(ADMIN_ID, "/start"))
    calls = fake.of("SetMyCommands")
    assert calls
    names = {c.command for c in calls[-1].commands}
    assert {"admin", "post", "ai", "start"} <= names


async def test_user_start_sets_no_admin_menu(app_ready, fake):
    before = len(fake.of("SetMyCommands"))
    await app_ready.feed_update(bot, H.message_update(USER + 1, "/start"))
    assert len(fake.of("SetMyCommands")) == before


async def test_command_during_draft_is_not_post_text(app_ready, fake):
    uid = USER + 500
    await app_ready.feed_update(bot, H.message_update(uid, "/start"))
    await app_ready.feed_update(bot, H.callback_update(uid, "offer"))
    await app_ready.feed_update(bot, H.message_update(uid, "/xyz"))
    assert "похоже на команду" in fake.of("SendMessage")[-1].text
