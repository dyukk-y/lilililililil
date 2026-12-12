"""Сохранность базы — схема как в проекте sgugit.

1. База, бэкапы и лог лежат в постоянной папке data (/app/data на Bothost),
   см. app.config.DB_NAME / DATA_DIR.
2. Копия базы живёт в ОДНОМ сообщении у владельца бота (первый из
   SUPER_ADMINS, иначе первый из ADMINS): при первом запуске бот присылает
   файл, дальше заменяет его в этом же сообщении (edit_message_media) — раз
   в сутки и после изменений, — а в подписи ведёт историю. Предыдущие версии
   лежат в BACKUP_DIR на сервере.
3. Восстановление из файла копии в админ-панели (handlers/backup_restore.py).

Дополнительно к sgugit: сообщение с копией закрепляется, и если при запуске
база оказалась пустой (папку data стёрли), бот сам восстанавливает её —
сначала из локальной копии, а если и её нет, то из закреплённого файла в
Telegram.
"""
import asyncio
import gzip
import hashlib
import json
import logging
import os
import sqlite3
import tempfile
from datetime import datetime
from io import BytesIO
from typing import Optional, Tuple

from app.config import ADMINS, BACKUP_DIR, DATA_DIR, DB_NAME, SUPER_ADMINS, TIMEZONE

logger = logging.getLogger(__name__)

BACKUP_PREFIX = "smotrbot-backup-"
STATE_FILE = os.path.join(DATA_DIR, "backup_state.json")
REQUIRED_TABLES = ("posts", "users")
# getFile у Bot API отдаёт файлы не больше 20 МБ.
TELEGRAM_DOWNLOAD_LIMIT = 20 * 1024 * 1024


def owner_id() -> Optional[int]:
    if SUPER_ADMINS:
        return SUPER_ADMINS[0]
    return ADMINS[0] if ADMINS else None


# ================== СОСТОЯНИЕ (id сообщения, история) ==================
def _load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(state: dict) -> None:
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        tmp = STATE_FILE + ".part"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)
    except OSError:
        logger.warning("Не удалось сохранить состояние бэкапа", exc_info=True)


# ================== ПРОВЕРКИ ==================
def db_is_empty(path: Optional[str] = None) -> bool:
    """Нет файла, или в нём нет ни одного пользователя и поста."""
    path = path or DB_NAME
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return True
    try:
        con = sqlite3.connect(path, timeout=30)
        try:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not all(t in tables for t in REQUIRED_TABLES):
                return True
            users = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            posts = con.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
            return users == 0 and posts == 0
        finally:
            con.close()
    except sqlite3.Error:
        return True


def _inspect(path: str) -> dict:
    """Проверяет, что файл — база этого бота. Возвращает число записей."""
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("Файл копии повреждён.")
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not all(t in tables for t in REQUIRED_TABLES):
                raise ValueError("Это не копия базы этого бота.")
            return {
                "users": con.execute("SELECT COUNT(*) FROM users").fetchone()[0],
                "posts": con.execute("SELECT COUNT(*) FROM posts").fetchone()[0],
            }
        finally:
            con.close()
    except sqlite3.DatabaseError as e:
        raise ValueError("Файл не похож на копию базы бота.") from e


# ================== СНИМОК ==================
def _snapshot_sync() -> bytes:
    """Консистентный снимок базы (SQLite Online Backup API), сжатый gzip."""
    fd, tmp = tempfile.mkstemp(suffix=".db", dir=DATA_DIR if os.path.isdir(DATA_DIR) else None)
    os.close(fd)
    try:
        src = sqlite3.connect(DB_NAME, timeout=30)
        try:
            dst = sqlite3.connect(tmp)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        with open(tmp, "rb") as f:
            raw = f.read()
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    return gzip.compress(raw, 6)


async def snapshot() -> Tuple[str, bytes]:
    blob = await asyncio.to_thread(_snapshot_sync)
    name = f"{BACKUP_PREFIX}{datetime.now(TIMEZONE).strftime('%Y%m%d-%H%M')}.db.gz"
    return name, blob


# ================== ВОССТАНОВЛЕНИЕ ==================
def _unpack(blob: bytes) -> bytes:
    if blob[:2] == b"\x1f\x8b":
        try:
            return gzip.decompress(blob)
        except OSError as e:
            raise ValueError("Не удалось распаковать файл копии.") from e
    return blob


def _restore_sync(blob: bytes) -> dict:
    raw = _unpack(blob)
    os.makedirs(os.path.dirname(os.path.abspath(DB_NAME)), exist_ok=True)
    fd, tmp = tempfile.mkstemp(suffix=".db", dir=os.path.dirname(os.path.abspath(DB_NAME)))
    with os.fdopen(fd, "wb") as f:
        f.write(raw)
    try:
        counts = _inspect(tmp)
        # Копируем внутрь «живой» базы через Backup API: открытые соединения
        # бота продолжают работать и сразу видят восстановленные данные.
        src = sqlite3.connect(tmp)
        try:
            dst = sqlite3.connect(DB_NAME, timeout=30)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        return counts
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


async def restore_from_bytes(blob: bytes, make_safety_copy: bool = True) -> dict:
    """Заменяет все данные бота содержимым копии. ValueError — если файл не
    подходит. Перед заменой текущая база сохраняется в BACKUP_DIR."""
    if make_safety_copy and not db_is_empty():
        from app.scheduler import make_backup
        try:
            await make_backup()
        except Exception:
            logger.warning("Не удалось сохранить копию текущей базы перед восстановлением", exc_info=True)
    counts = await asyncio.to_thread(_restore_sync, blob)
    logger.warning("База восстановлена из копии: %s", counts)
    return counts


def _latest_local_backup() -> Optional[str]:
    if not os.path.isdir(BACKUP_DIR):
        return None
    files = [
        os.path.join(BACKUP_DIR, f) for f in os.listdir(BACKUP_DIR)
        if (f.startswith("smotrbot_") and f.endswith(".db")) or f.startswith(BACKUP_PREFIX)
    ]
    files.sort(key=os.path.getmtime, reverse=True)
    return files[0] if files else None


async def auto_restore_if_empty(bot) -> Optional[str]:
    """Вызывается при запуске ДО init_db. Если база пустая — восстанавливает
    её из последней локальной копии или из закреплённого файла в Telegram.
    Возвращает описание источника или None."""
    if not db_is_empty():
        return None

    path = _latest_local_backup()
    if path:
        try:
            with open(path, "rb") as f:
                counts = await restore_from_bytes(f.read(), make_safety_copy=False)
            return f"локальной копии {os.path.basename(path)} ({counts['posts']} постов, {counts['users']} польз.)"
        except Exception:
            logger.exception("Не удалось восстановить базу из локальной копии %s", path)

    uid = owner_id()
    if not uid:
        return None
    try:
        chat = await bot.get_chat(uid)
        pinned = getattr(chat, "pinned_message", None)
        doc = getattr(pinned, "document", None) if pinned else None
        if not doc or not (doc.file_name or "").startswith(BACKUP_PREFIX):
            return None
        if doc.file_size and doc.file_size > TELEGRAM_DOWNLOAD_LIMIT:
            logger.error("Копия в Telegram больше 20 МБ — бот не может её скачать, восстановите вручную")
            return None
        buf = await bot.download(doc.file_id, destination=BytesIO())
        counts = await restore_from_bytes(buf.getvalue(), make_safety_copy=False)
        return f"копии в Telegram {doc.file_name} ({counts['posts']} постов, {counts['users']} польз.)"
    except Exception:
        logger.exception("Не удалось восстановить базу из Telegram")
        return None


# ================== КОПИЯ В TELEGRAM ==================
async def push_backup(bot, reason: str, force: bool = False) -> bool:
    """Отправляет/обновляет единственное сообщение с копией у владельца.
    Без force ничего не делает, если база не изменилась с прошлой отправки."""
    from aiogram.types import BufferedInputFile, InputMediaDocument

    uid = owner_id()
    if not uid:
        return False
    name, blob = await snapshot()
    digest = hashlib.sha256(blob).hexdigest()
    state = _load_state()
    if not force and state.get("hash") == digest and state.get("msg_id"):
        state["last_sent"] = datetime.now(TIMEZONE).isoformat()  # проверено, изменений нет
        _save_state(state)
        return False

    # Локальная копия рядом — как в sgugit (предыдущие версии на сервере).
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        with open(os.path.join(BACKUP_DIR, name), "wb") as f:
            f.write(blob)
        olds = sorted(
            (os.path.join(BACKUP_DIR, f) for f in os.listdir(BACKUP_DIR) if f.startswith(BACKUP_PREFIX)),
            key=os.path.getmtime,
        )
        for old in olds[:-72]:
            os.remove(old)
    except OSError:
        logger.warning("Локальная копия бэкапа не сохранена", exc_info=True)

    history = [h for h in state.get("history", []) if isinstance(h, str)]
    history.append(f"{datetime.now(TIMEZONE):%d.%m %H:%M} — {reason}")
    history = history[-10:]
    caption = (
        "💾 Резервная копия базы (файл обновляется в этом сообщении)\n"
        f"Последнее обновление: {history[-1]}\n\n"
        "Чтобы восстановить: /admin → ♻️ Восстановить → пришлите этот файл.\n\n"
        "История:\n" + "\n".join(f"• {h}" for h in reversed(history))
    )[:1000]
    document = BufferedInputFile(blob, filename=name)

    msg_id = int(state.get("msg_id") or 0)
    sent_id = 0
    if msg_id:
        try:
            await bot.edit_message_media(
                chat_id=uid, message_id=msg_id,
                media=InputMediaDocument(media=document, caption=caption),
            )
            sent_id = msg_id
        except Exception as e:
            # Сообщение удалено или его нельзя изменить — пришлём новое.
            logger.info("Бэкап: правка сообщения не удалась (%s), отправляю новое", e)
    if not sent_id:
        try:
            sent = await bot.send_document(uid, document, caption=caption)
            sent_id = sent.message_id
        except Exception as e:
            logger.warning("Бэкап в Telegram не отправлен: %s", e)
            return False
        try:
            await bot.pin_chat_message(uid, sent_id, disable_notification=True)
        except Exception as e:
            logger.info("Не удалось закрепить сообщение с копией: %s", e)

    state.update({"msg_id": sent_id, "hash": digest, "history": history,
                  "last_sent": datetime.now(TIMEZONE).isoformat()})
    if reason == "ежедневная":
        state["daily"] = datetime.now(TIMEZONE).date().isoformat()
    _save_state(state)
    return True


async def telegram_backup_loop() -> None:
    """Как backup_job в sgugit: первый запуск, раз в сутки (после 03:00) и
    раз в час, если база изменилась."""
    from app.config import TELEGRAM_BACKUP
    from app.loader import bot
    if not TELEGRAM_BACKUP:
        return
    await asyncio.sleep(120)
    while True:
        try:
            state = _load_state()
            now = datetime.now(TIMEZONE)
            if not state.get("msg_id"):
                await push_backup(bot, "первый запуск", force=True)
            elif now.hour >= 3 and state.get("daily") != now.date().isoformat():
                await push_backup(bot, "ежедневная", force=True)
            else:
                last = state.get("last_sent")
                age = (now - datetime.fromisoformat(last)).total_seconds() if last else 1e9
                if age >= 3300:
                    await push_backup(bot, "после изменений")
        except Exception:
            logger.exception("Ошибка копии базы в Telegram")
        await asyncio.sleep(300)
