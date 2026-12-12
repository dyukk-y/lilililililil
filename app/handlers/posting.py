from aiogram import F, Router
from aiogram.types import *
from aiogram.fsm.context import FSMContext

from app.loader import logger
from app.auth import is_admin as _is_admin
from app.config import ADMINS
from app.runtime_settings import get as get_setting
from app.text_quality import detect_gibberish
from app.database import *
from app.keyboards import *
from app.states import *
from app.validators import *
from app.services import *
from app.utils import h
from app.tg_ui import react
from app.monetization import queue_wait_text
from app.autoban import register_violation
from app.emoji_rules import add_person_emoji, missing_emoji_message

router = Router()


def _daily_limit() -> int:
    return get_setting("USER_DAILY_POST_LIMIT")


async def _limit_reached(user_id: int) -> bool:
    """Дневной лимит постов (настройка USER_DAILY_POST_LIMIT, раньше было
    жёстко зашито число 5 и настройка из админ-панели ни на что не влияла)."""
    return await posts_today(user_id) >= _daily_limit()


def _limit_text() -> str:
    return f"🔒 Лимит: {_daily_limit()} постов в день."

# ================== OFFER ==================
@router.callback_query(F.data == "offer")
async def offer(cb: CallbackQuery):
    if await is_banned(cb.from_user.id):
        return await cb.answer("🚫 Вы заблокированы.", show_alert=True)
    if await _limit_reached(cb.from_user.id):
        return await cb.answer(_limit_text(), show_alert=True)

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📷 С фото", callback_data="with_photo")],
        [InlineKeyboardButton(text="📝 Без фото", callback_data="no_photo")],
        [InlineKeyboardButton(text="⬅ Назад", callback_data="menu")]
    ])
    await cb.message.edit_text(
        "Выберите тип поста:\n\n"
        "⚠️ <b>Важно:</b>\n"
        "Помните о правилах публикации. Пост проходит модерацию, "
        "срок рассмотрения — до 24 часов.",
        parse_mode='HTML',
        reply_markup=kb
    )

# ================== WITH PHOTO ==================
@router.callback_query(F.data == "with_photo")
async def with_photo(cb: CallbackQuery, state: FSMContext):
    if await is_banned(cb.from_user.id):
        return await cb.answer("🚫 Вы заблокированы.", show_alert=True)
    
    await state.set_state(PostState.wait_photo)
    await cb.message.edit_text(
        "Пришлите фото для публикации. 📷\n\n"
        "<i>Можно сразу с подписью — если укажете текст с эмодзи 🧑/👩 "
        "прямо в подписи к фото, отдельно присылать его не нужно.</i>",
        parse_mode='HTML',
        reply_markup=back_to_previous()
    )

@router.message(PostState.wait_photo)
async def get_photo(msg: Message, state: FSMContext):
    if await is_banned(msg.from_user.id):
        return await msg.answer("🚫 Вы заблокированы и не можете отправлять посты.")
    
    if not msg.photo:
        return await msg.answer("❗ Нужно отправить именно фото.", reply_markup=back_to_previous())
    
    await state.update_data(photo=msg.photo[-1].file_id)
    await state.set_state(PostState.wait_text_after_photo)

    # Фото пришло сразу с подписью (обычное поведение на телефоне — фото и
    # текст отправляются одним действием) — раньше бот эту подпись
    # полностью игнорировал и просил прислать текст ЕЩЁ РАЗ отдельным
    # сообщением, из-за чего не видел эмодзи 🧑/👩, если пользователь указал
    # его именно в подписи. Теперь подпись обрабатывается сразу как текст
    # поста. Состояние выставлено ДО этой проверки: если подпись не пройдёт
    # валидацию, следующее сообщение пользователя (уже просто текст, без
    # фото) всё равно попадёт в правильный хендлер ниже.
    if msg.caption:
        await _finalize_photo_post(msg, state, msg.caption)
        return

    await msg.answer(
        "✅ Фото принято.\n\n"
        "📝 <b>Теперь пришли текст к фото:</b>\n\n"
        "⚠️ Начните текст с эмодзи: 🧑 (парень) или 👩 (девушка)",
        parse_mode='HTML',
        reply_markup=back_to_post_type()
    )

@router.message(PostState.wait_text_after_photo)
async def get_text_after_photo(msg: Message, state: FSMContext):
    if await is_banned(msg.from_user.id):
        return await msg.answer("🚫 Вы заблокированы и не можете отправлять посты.")

    if msg.photo:
        # Пользователь прислал другое фото вместо текста — заменяем фото
        # (с подписью — сразу обрабатываем как готовый пост).
        await state.update_data(photo=msg.photo[-1].file_id)
        if msg.caption:
            return await _finalize_photo_post(msg, state, msg.caption)
        return await msg.answer("✅ Фото заменено. Теперь пришлите текст к фото.", reply_markup=back_to_post_type())

    if not msg.text:
        return await msg.answer("❗ Пришлите текст поста обычным сообщением.", reply_markup=back_to_post_type())

    await _finalize_photo_post(msg, state, msg.text)


async def _finalize_photo_post(msg: Message, state: FSMContext, text: str) -> None:
    """Общая логика для фото-поста: применяется и когда текст пришёл сразу
    подписью к фото, и когда пришёл отдельным следующим сообщением."""
    if not await _passes_auto_checks(msg, state, text, has_photo=True):
        return

    data = await state.get_data()
    if not data.get("photo"):
        await state.clear()
        return await msg.answer("⚠️ Фото потерялось, начните заново.", reply_markup=menu_btn())

    await _show_preview(msg, state, text, data["photo"])


# ================== ПРЕДПРОСМОТР ПЕРЕД ОТПРАВКОЙ ==================
async def _show_preview(msg: Message, state: FSMContext, text: str, photo: str | None,
                        src_msg_id: int | None = None) -> None:
    """Показывает пост ровно так, как он будет выглядеть в канале, с кнопками
    «Отправить / Изменить / Отмена». Опечатку можно исправить до модерации.
    src_msg_id — сообщение пользователя с текстом поста (если вызывается из
    кнопки, msg — это сообщение бота)."""
    src_msg_id = src_msg_id or msg.message_id
    await state.update_data(draft_text=text, photo=photo, src_msg_id=src_msg_id)
    await state.set_state(PostState.confirm)
    # 👀 на сообщении пользователя — видно, что бот его получил.
    await react(msg.bot, msg.chat.id, src_msg_id, "👀")
    await msg.answer("👀 <b>Так пост будет выглядеть в канале:</b>", parse_mode='HTML')
    if photo:
        await msg.answer_photo(photo=photo, caption=h(text), parse_mode='HTML', reply_markup=post_preview_keyboard())
    else:
        await msg.answer(h(text), parse_mode='HTML', reply_markup=post_preview_keyboard())


@router.message(PostState.confirm)
async def preview_new_text(msg: Message, state: FSMContext):
    """Вместо нажатия кнопки пользователь прислал исправленный текст (или
    новое фото с подписью) — обновляем черновик и показываем заново."""
    data = await state.get_data()
    photo = data.get("photo")
    if msg.photo:
        photo = msg.photo[-1].file_id
        await state.update_data(photo=photo)
    text = msg.text or msg.caption
    if not text:
        return await msg.answer("✏️ Пришлите исправленный текст или нажмите «✅ Отправить» выше.")
    if not await _passes_auto_checks(msg, state, text, has_photo=bool(photo)):
        return
    await _show_preview(msg, state, text, photo)


@router.callback_query(F.data == "post_edit")
async def preview_edit(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if await state.get_state() != PostState.confirm.state:
        return await cb.answer("⚠️ Черновик уже отправлен или устарел.", show_alert=True)
    await state.set_state(PostState.wait_text_after_photo if data.get("photo") else PostState.wait_text_only)
    await cb.answer()
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await cb.message.answer(
        "✏️ Пришлите исправленный текст поста"
        + (" (фото сохранится)." if data.get("photo") else "."),
        reply_markup=back_to_post_type(),
    )


@router.callback_query(F.data == "post_cancel")
async def preview_cancel(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.answer("Черновик удалён")
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await cb.message.answer("🗑 Черновик удалён.", reply_markup=main_menu())


# Пользователи, чей пост прямо сейчас отправляется. aiogram обрабатывает
# апдейты параллельно: при быстром двойном нажатии оба обработчика успевали
# прочитать состояние «confirm» до того, как первый его очистит, и
# создавались два одинаковых поста. Проверка и добавление в set идут без
# await между ними, поэтому в asyncio они атомарны.
_sending_now: set[int] = set()


@router.callback_query(F.data == "post_send")
async def preview_send(cb: CallbackQuery, state: FSMContext):
    uid = cb.from_user.id
    if uid in _sending_now:
        return await cb.answer("⏳ Пост уже отправляется…")
    _sending_now.add(uid)
    try:
        await _preview_send(cb, state)
    finally:
        _sending_now.discard(uid)


async def _preview_send(cb: CallbackQuery, state: FSMContext):
    if await state.get_state() != PostState.confirm.state:
        return await cb.answer("⚠️ Этот пост уже отправлен или устарел.", show_alert=True)
    data = await state.get_data()
    text, photo = data.get("draft_text"), data.get("photo")
    # Сразу очищаем состояние: двойное нажатие не создаст два поста.
    await state.clear()
    await cb.answer()
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    if not text:
        return await cb.message.answer("⚠️ Черновик потерялся, начните заново.", reply_markup=main_menu())

    user_id = cb.from_user.id
    if await _limit_reached(user_id):
        return await cb.message.answer(_limit_text(), reply_markup=menu_btn())

    if photo:
        checking_msg = await cb.message.answer("🔎 Проверяю фото...")
        try:
            is_explicit, nsfw_class, nsfw_score = await screen_photo(photo)
        finally:
            try:
                await checking_msg.delete()
            except Exception:
                pass
        if is_explicit:
            await log("auto_reject_nsfw_photo", f"user {user_id}: class={nsfw_class} score={nsfw_score:.2f}")
            return await cb.message.answer(
                "❌ <b>Публикация отклонена</b>\n\nНа фото обнаружен запрещённый контент.",
                parse_mode='HTML', reply_markup=menu_btn(),
            )

    post_id = await create_post(user_id, text, photo)
    logger.info("Создан пост #%s (%s) от пользователя %s", post_id, "фото" if photo else "текст", user_id)
    if data.get("src_msg_id"):
        await react(cb.bot, cb.message.chat.id, data["src_msg_id"], "👍")
    vip = await is_vip(user_id)
    await _notify_submitted(cb.message, post_id, vip=vip)
    await _route_safely(post_id, photo_checked=bool(photo))
    if vip:
        await _vip_priority_safely(post_id, user_id)
    await log("new_post", f"{'photo' if photo else 'text'} post #{post_id} from user {user_id}")


# ================== NO PHOTO ==================
@router.callback_query(F.data == "no_photo")
async def no_photo(cb: CallbackQuery, state: FSMContext):
    if await is_banned(cb.from_user.id):
        return await cb.answer("Вы заблокированы.", show_alert=True)
    
    await state.set_state(PostState.wait_text_only)
    await cb.message.edit_text(
        "Пришлите текст для публикации.\n\n"
        "⚠️ Начните текст с эмодзи: 🧑 (парень) или 👩 (девушка)",
        reply_markup=back_to_previous()
    )

@router.message(PostState.wait_text_only)
async def get_text_only(msg: Message, state: FSMContext):
    if await is_banned(msg.from_user.id):
        return await msg.answer("🚫 Вы заблокированы и не можете отправлять посты.")

    if not msg.text:
        return await msg.answer("❗ Пришлите текст поста обычным сообщением.", reply_markup=back_to_previous())

    if not await _passes_auto_checks(msg, state, msg.text):
        return

    await _show_preview(msg, state, msg.text, None)


async def _route_safely(post_id: int, photo_checked: bool = False) -> None:
    """Маршрутизация уже сохранённого поста. Пользователю к этому моменту
    уже сказано «пост отправлен на модерацию», поэтому сбой здесь не должен
    превращаться в сообщение об ошибке: пост лежит в БД и будет
    дообработан recover_pending_posts при следующем запуске."""
    try:
        await route_new_post(post_id, photo_checked=photo_checked)
    except Exception:
        logger.exception("Не удалось маршрутизировать пост #%s — будет восстановлен при перезапуске", post_id)


async def _vip_priority_safely(post_id: int, user_id: int) -> None:
    """VIP: пост сразу в приоритет (если не отклонён автопроверкой)."""
    try:
        post = await get_post_by_id(post_id)
        if post and post[5] in ("moderation", "approved"):
            from app.services import start_priority
            await start_priority(post_id, user_id)
    except Exception:
        logger.exception("Не удалось поставить VIP-пост #%s в приоритет", post_id)


# ================== ЕДИНОЕ УВЕДОМЛЕНИЕ О ПРИЁМЕ ПОСТА ==================
async def _notify_submitted(msg: Message, post_id: int, vip: bool = False) -> None:
    """Единственное сообщение пользователю сразу после отправки поста.
    Намеренно НЕ раскрывает, будет ли пост опубликован автоматически или
    уйдёт на ручную модерацию, и не называет точное время публикации —
    только размер очереди и примерное ожидание. Под сообщением — кнопка
    платного ускорения с гарантией возврата (у VIP пост уже в приоритете)."""
    position = await get_total_pending_count()
    result_line = ("🔔 Мы сообщим о результате.\n\n" if get_setting("NOTIFY_AUTHOR_ON_PUBLISH")
                   else "🔔 Мы сообщим, если пост будет отклонён.\n\n")
    hours = get_setting("PRIORITY_GUARANTEE_HOURS")
    if vip:
        offer = f"👑 <b>У вас VIP</b> — пост уже в приоритетной проверке (до {hours} ч)."
        markup = None
    else:
        price = get_setting("PRIORITY_BOOST_PRICE_STARS")
        offer = (
            f"⚡ <b>Ускорение — {price} ⭐</b>\n"
            f"Модераторы проверят пост вне очереди, в течение {hours} ч. "
            "Не успеют — звёзды вернутся автоматически."
        )
        markup = priority_boost_keyboard(post_id, price)
    await msg.answer(
        f"✅ <b>Пост #{post_id} отправлен на модерацию</b>\n\n"
        f"📊 Постов в очереди: <b>{position}</b>\n"
        f"⏳ Обычное ожидание: <b>{queue_wait_text(position)}</b>\n"
        + result_line + offer,
        parse_mode='HTML',
        reply_markup=markup,
    )


# ================== ОБЩИЕ АВТОМАТИЧЕСКИЕ ПРОВЕРКИ ПЕРЕД СОЗДАНИЕМ ПОСТА ==================
async def _passes_auto_checks(msg: Message, state: FSMContext, text: str, has_photo: bool = False,
                              user_id: int | None = None) -> bool:
    """Стоп-слова (маты/оскорбления/спам) + валидация текста (в т.ч. минимум
    3 слова, обязательный эмодзи 🧑/👩) + проверка на осмысленность +
    проверка на повторяющийся (нечётко похожий) текст.

    ВАЖНО: текст передаётся явным параметром, а не читается из msg.text —
    для поста с фото и подписью реальный текст лежит в msg.caption, а
    msg.text для такого сообщения всегда пустой (это и было причиной бага,
    когда эмодзи 🧑/👩 в подписи к фото не засчитывался).

    Возвращает False, если пост нужно отклонить ещё до создания записи в
    БД (пользователю уже отправлен ответ)."""
    text = text or ""
    uid = user_id if user_id is not None else msg.from_user.id

    # Лимит проверяется и здесь, а не только при нажатии «Предложить пост»:
    # иначе его можно было обойти, открыв несколько диалогов заранее.
    if await _limit_reached(uid):
        await state.clear()
        await msg.answer(_limit_text(), reply_markup=menu_btn())
        return False

    is_blacklisted, keyword = await is_in_publication_blacklist(text)
    if is_blacklisted:
        await msg.answer(
            f"❌ <b>Публикация отклонена</b>\n\n"
            f"Текст содержит запрещённое слово/фразу (маты, оскорбления или спам): "
            f"<code>{h(keyword.strip())}</code>",
            parse_mode='HTML',
            reply_markup=menu_btn()
        )
        await log("auto_reject_blacklist", f"user {uid}: keyword '{keyword}'")
        await register_violation(msg.bot, uid, "blacklist")
        await state.clear()
        return False

    is_valid, error_message = validate_post_text(text, has_photo=has_photo)
    if not is_valid:
        if error_message == missing_emoji_message():
            # Единственная проблема — нет эмодзи: не заставляем набирать
            # текст заново, а предлагаем добавить его одной кнопкой.
            await state.update_data(emoji_draft=text, emoji_has_photo=has_photo,
                                    emoji_src_msg_id=msg.message_id)
            await msg.answer(error_message, parse_mode='HTML', reply_markup=add_emoji_keyboard())
            return False
        await msg.answer(
            error_message,
            parse_mode='HTML',
            reply_markup=back_to_post_type()
        )
        return False

    # Более строгая проверка на осмысленность текста — только для обычных
    # пользователей. Админам можно писать что угодно (например, тестовые
    # посты).
    if not _is_admin(uid):
        is_gibberish, gibberish_reason = detect_gibberish(text)
        if is_gibberish:
            await msg.answer(
                "❌ <b>Публикация отклонена</b>\n\n"
                "Текст не похож на осмысленное сообщение. Опишите словами, "
                "что вы хотите рассказать.",
                parse_mode='HTML',
                reply_markup=back_to_post_type()
            )
            await log("auto_reject_gibberish", f"user {uid}: {gibberish_reason}")
            await register_violation(msg.bot, uid, "gibberish")
            return False

    duplicate_count = await count_similar_posts(text)
    if duplicate_count >= get_setting("DUPLICATE_REPEAT_LIMIT"):
        await msg.answer(
            "❌ <b>Публикация отклонена</b>\n\n"
            "Такой (или очень похожий) текст уже присылали слишком много раз. "
            "Пришлите, пожалуйста, что-то новое.",
            parse_mode='HTML',
            reply_markup=menu_btn()
        )
        await log("auto_reject_duplicate", f"user {uid}: {duplicate_count} похожих постов")
        await register_violation(msg.bot, uid, "duplicate")
        await state.clear()
        return False

    return True


@router.callback_query(F.data == "back_to_previous_step")
async def back_to_previous_step(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    
    if await is_banned(cb.from_user.id):
        return await cb.answer("🚫 Вы заблокированы.", show_alert=True)
    if await _limit_reached(cb.from_user.id):
        return await cb.answer(_limit_text(), show_alert=True)

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📷 С фото", callback_data="with_photo")],
        [InlineKeyboardButton(text="📝 Без фото", callback_data="no_photo")],
        [InlineKeyboardButton(text="⬅ Назад", callback_data="menu")]
    ])
    
    await cb.message.edit_text(
        "Выберите тип поста:\n\n"
        "⚠️ <b>Важно:</b>\n"
        "Помните о правилах публикации",
        parse_mode='HTML',
        reply_markup=kb
    )
    await cb.answer()


# ================== ДОБАВИТЬ ЭМОДЗИ ОДНОЙ КНОПКОЙ ==================
@router.callback_query(F.data.in_({"addemoji_m", "addemoji_f"}))
async def add_emoji(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    draft = data.get("emoji_draft")
    if not draft or await state.get_state() not in (
        PostState.wait_text_only.state, PostState.wait_text_after_photo.state, PostState.confirm.state,
    ):
        return await cb.answer("⚠️ Черновик устарел — пришлите текст поста ещё раз.", show_alert=True)
    gender = "m" if cb.data == "addemoji_m" else "f"
    text = add_person_emoji(draft, gender)
    has_photo = bool(data.get("emoji_has_photo")) and bool(data.get("photo"))
    await state.update_data(emoji_draft=None)
    await cb.answer("Эмодзи добавлен")
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    if not await _passes_auto_checks(cb.message, state, text, has_photo=has_photo, user_id=cb.from_user.id):
        return
    await _show_preview(cb.message, state, text, data.get("photo") if has_photo else None,
                        src_msg_id=data.get("emoji_src_msg_id"))
