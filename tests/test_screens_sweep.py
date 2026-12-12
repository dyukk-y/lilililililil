"""Обход всех экранов меню: ни одна кнопка не должна падать с ошибкой."""
import logging

import pytest

from app.loader import bot
from tests import helpers as H
from tests.conftest import ADMIN_ID

pytestmark = pytest.mark.asyncio(loop_scope="session")


def _static_callbacks(markup):
    out = []
    for row in markup.inline_keyboard:
        for b in row:
            if b.callback_data:
                out.append(b.callback_data)
    return out


async def _sweep(app_ready, fake, uid, start_markup, caplog, skip=()):
    seen, queue = set(), list(_static_callbacks(start_markup))
    while queue:
        data = queue.pop(0)
        if data in seen or data in skip:
            continue
        seen.add(data)
        n = len(fake.calls)
        caplog.clear()
        await app_ready.feed_update(bot, H.callback_update(uid, data))
        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert not errors, (data, [r.getMessage() for r in errors])
        for c in fake.calls[n:]:
            text = getattr(c, "text", None) or ""
            assert "Произошла ошибка" not in text, data
            markup = getattr(c, "reply_markup", None)
            if markup is not None and hasattr(markup, "inline_keyboard"):
                queue.extend(_static_callbacks(markup))
    return seen


# Кнопки, которые запускают действия (оплату, удаление, рассылку и т.п.),
# а не открывают экран, — в обход не входят.
_ACTIONS = {
    "offer", "donate", "delete_post_request", "author_lookup_start", "admin_backup_now",
    "export_users", "admin_restore", "admin_ai_retrain", "broadcast", "add_pub_blacklist",
    "remove_pub_blacklist", "add_auto_phrase", "remove_auto_phrase", "admin_ad_post",
    "add_channel_subscription", "add_group_subscription", "remove_subscription",
    "settings_intro_comment", "vip_renew_off", "vip_renew_on", "cancel_action", "admin_recheck",
}


async def test_user_screens(app_ready, fake, caplog):
    from app.keyboards import main_menu
    uid = 99501
    await app_ready.feed_update(bot, H.message_update(uid, "/start"))
    seen = await _sweep(app_ready, fake, uid, main_menu(), caplog, skip=_ACTIONS)
    assert {"profile", "vip", "faq", "rules", "ads", "admins", "my_posts"} <= seen


async def test_admin_screens(app_ready, fake, caplog):
    from app.keyboards import admin_menu
    await app_ready.feed_update(bot, H.message_update(ADMIN_ID, "/start"))
    seen = await _sweep(app_ready, fake, ADMIN_ID, admin_menu(True), caplog,
                        skip=_ACTIONS | {"settings_list"})
    assert {"admin_mod", "admin_sys", "admin_stats", "admin_ai_stats", "admin_logs",
            "banned_users", "pub_blacklist", "manage_subscriptions", "pending_posts"} <= seen
