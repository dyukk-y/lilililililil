"""Постоянная база (схема sgugit): путь в data, копия в Telegram,
восстановление из файла и автовосстановление пустой базы."""
import gzip
import os

import pytest
from aiogram.types import Document

from app.config import DATA_DIR, DB_NAME
from app.loader import bot
from tests import helpers as H
from tests.conftest import ADMIN_ID

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest.mark.filterwarnings("ignore::pytest.PytestWarning")
def test_relative_db_path_goes_to_persistent_data_dir():
    from app.config import in_data_dir, outside_data_dir
    assert in_data_dir("smotrbot.db", "x.db") == os.path.join(DATA_DIR, "smotrbot.db")
    assert in_data_dir("data/smotrbot.db", "x.db") == os.path.join(DATA_DIR, "smotrbot.db")
    assert in_data_dir("sqlite:///data/bot.db", "x.db") == os.path.join(DATA_DIR, "bot.db")
    assert in_data_dir("", "smotrbot.db") == os.path.join(DATA_DIR, "smotrbot.db")
    assert in_data_dir("/srv/other.db", "x.db") == "/srv/other.db"
    assert outside_data_dir("/srv/other.db") and not outside_data_dir(DB_NAME)


async def test_push_backup_sends_pins_then_edits_same_message(app_ready, fake):
    from app import persistence
    if os.path.exists(persistence.STATE_FILE):
        os.remove(persistence.STATE_FILE)
    assert await persistence.push_backup(bot, "первый запуск", force=True)
    doc = fake.of("SendDocument")[-1]
    assert int(doc.chat_id) == ADMIN_ID and doc.document.filename.startswith(persistence.BACKUP_PREFIX)
    assert fake.of("PinChatMessage")
    # Без изменений и без force — ничего не отправляется
    assert not await persistence.push_backup(bot, "после изменений")
    # Дальше файл заменяется в том же сообщении
    assert await persistence.push_backup(bot, "ежедневная", force=True)
    assert fake.of("EditMessageMedia") and len(fake.of("SendDocument")) == 1
    assert any(f.startswith(persistence.BACKUP_PREFIX) for f in os.listdir(persistence.BACKUP_DIR))


async def test_restore_roundtrip_replaces_data(app_ready, fake):
    from app import persistence
    from app.database import create_post, get_post_by_id, register_user
    await register_user(H.user(8801))
    _, blob = await persistence.snapshot()
    pid = await create_post(8801, "🧑 пост после бэкапа", None)
    counts = await persistence.restore_from_bytes(blob)
    assert counts["users"] >= 1
    assert await get_post_by_id(pid) is None  # данные вернулись к копии


async def test_restore_rejects_foreign_file(app_ready):
    from app import persistence
    with pytest.raises(ValueError):
        await persistence.restore_from_bytes(gzip.compress(b"not a database at all"))


async def test_auto_restore_empty_db_from_local_backup(app_ready, tmp_path, monkeypatch):
    from app import persistence
    _, blob = await persistence.snapshot()
    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / f"{persistence.BACKUP_PREFIX}20260101-0000.db.gz").write_bytes(blob)
    empty_db = tmp_path / "fresh.db"
    monkeypatch.setattr(persistence, "DB_NAME", str(empty_db))
    monkeypatch.setattr(persistence, "BACKUP_DIR", str(backups))
    assert persistence.db_is_empty(str(empty_db))
    source = await persistence.auto_restore_if_empty(bot)
    assert source and "локальной копии" in source
    assert not persistence.db_is_empty(str(empty_db))
    # Непустую базу не трогает
    assert await persistence.auto_restore_if_empty(bot) is None


async def test_restore_via_admin_panel(app_ready, fake, monkeypatch):
    from app import persistence
    from app.database import create_post, get_post_by_id
    _, blob = await persistence.snapshot()
    pid = await create_post(ADMIN_ID, "🧑 удалится при восстановлении", None)

    from app.handlers import backup_restore

    async def fake_download(_bot, _file_id):
        return blob
    monkeypatch.setattr(backup_restore, "download_file", fake_download)

    await app_ready.feed_update(bot, H.callback_update(ADMIN_ID, "admin_restore"))
    doc = Document(file_id="f1", file_unique_id="u1", file_name="smotrbot-backup-x.db.gz", file_size=len(blob))
    await app_ready.feed_update(bot, H.message_update(ADMIN_ID, document=doc))
    ask = fake.of("SendMessage")[-1]
    assert "Продолжить" in ask.text
    await app_ready.feed_update(bot, H.callback_update(ADMIN_ID, "restore_confirm"))
    assert "восстановлена" in fake.of("SendMessage")[-1].text or any(
        "восстановлена" in (c.text or "") for c in fake.of("SendMessage"))
    assert await get_post_by_id(pid) is None


async def test_restore_forbidden_for_regular_user(app_ready, fake):
    await app_ready.feed_update(bot, H.message_update(8802, "/restore"))
    assert "Не совсем понял" in fake.of("SendMessage")[-1].text
