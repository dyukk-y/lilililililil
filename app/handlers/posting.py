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
from aiogram.filters import StateFilter
from app.utils import h, main_menu_text, edit_text_or_caption
from app.tg_ui import btn, react
from app.monetization import plural, queue_wait_text
from app.autoban import register_violation
from app.emoji_rules import add_person_emoji, find_person_emoji, missing_emoji_message, starts_with_person_emoji

router = Router()


def _daily_limit() -> int:
    return get_setting("USER_DAILY_POST_LIMIT")


async def _limit_reached(user_id: int) -> bool:
    """Дневной лимит постов (настройка USER_DAILY_POST_LIMIT, раньше было
    жёстко зашито число 5 и настройка из админ-панели ни на что не влияла)."""
    return await posts_today(user_id) >= _daily_limit()


def _limit_text() -> str:
    n = _daily_limit()
    return f"⏳ Лимит: {n} {plural(n, 'пост', 'поста', 'постов')} в день. Возвращайтесь завтра 🙂"

# ================== ПРЕДЛОЖИТЬ ПОСТ ==================
# Весь сценарий — одно состояние: пользователь просто присылает текст или
# фото (с подписью или без). Раньше сначала надо было выбрать «С фото / Без
# фото», а без эмодзи 🧑/👩 бот отвечал длинной ошибкой. Теперь бот сам
# переносит эмодзи в начало, а если его нет — спрашивает «О ком пост?».
POST_PROMPT = (
    "✍️ <b>Новый пост</b>\n\n"
    "Пришлите текст поста — можно сразу с фото 📷\n\n"
    "<blockquote>💡 Например:\n"
    "<i>🧑 Парень в синей куртке, видела тебя утром на остановке у школы. Отзовись!</i></blockquote>\n\n"
    "🔒 Анонимно\n👀 Перед отправкой покажу, как будет выглядеть\n⏳ Проверка — до 24 часов"
)


def cancel_post_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отмена", callback_data="menu")]
    ])


async def start_post_draft(state: FSMContext) -> None:
    """Чистый черновик: следующий текст/фото пользователя — это пост."""
    await state.set_data({})
    await state.set_state(PostState.wait_text_only)


# «with_photo», «no_photo», «back_to_previous_step» — кнопки из старых
# сообщений: ведут туда же, чтобы не показывать «кнопка устарела».
@router.callback_query(F.data.in_({"offer", "with_photo", "no_photo", "back_to_previous_step"}))
async def offer(cb: CallbackQuery, state: FSMContext):
    if await is_banned(cb.from_user.id):
        return await cb.answer("🚫 Вы заблокированы.", show_alert=True)
    if await _limit_reached(cb.from_user.id):
        return await cb.answer(_limit_text(), show_alert=True)
    await start_post_draft(state)
    await cb.answer()
    await edit_text_or_caption(cb.message, POST_PROMPT, parse_mode='HTML',
                               reply_markup=cancel_post_keyboard())


@router.message(StateFilter(PostState.wait_text_only, PostState.wait_photo,
                            PostState.wait_text_after_photo))
async def get_post_content(msg: Message, state: FSMContext):
    """Текст, фото с подписью или фото без подписи — в любом порядке."""
    if await is_banned(msg.from_user.id):
        await state.clear()
        return await msg.answer("🚫 Вы заблокированы и не можете отправлять посты.")

    if msg.photo:
        # Новое фото заменяет прежнее; текст, если был, сохраняется.
        await state.update_data(photo=msg.photo[-1].file_id)
        text = msg.caption
        if not text:
            await state.set_state(PostState.wait_text_after_photo)
            return await msg.answer("📷 <b>Фото на месте!</b>\nТеперь напишите текст к нему 👇",
                                    parse_mode='HTML', reply_markup=cancel_post_keyboard())
        return await handle_draft(msg, state, text)

    if not msg.text:
        return await msg.answer("✍️ Пришлите текст поста — стикеры и голосовые не подойдут.",
                                reply_markup=cancel_post_keyboard())
    if msg.text.startswith("/"):
        # Незнакомая команда посреди черновика — не текст поста.
        return await msg.answer("⌨️ Это похоже на команду, а не на текст поста.\n"
                                "Пришлите текст — или /cancel, чтобы выйти.",
                                reply_markup=cancel_post_keyboard())
    await handle_draft(msg, state, msg.text)


async def handle_draft(msg: Message, state: FSMContext, text: str, user_id: int | None = None,
                       src_msg_id: int | None = None) -> None:
    """Проверки → предпросмотр. Фото берётся из черновика."""
    photo = (await state.get_data()).get("photo")
    text = await _passes_auto_checks(msg, state, text, has_photo=bool(photo), user_id=user_id)
    if text is None:
        return
    await _show_preview(msg, state, text, photo, src_msg_id=src_msg_id)


# ================== ПРЕДПРОСМОТР ПЕРЕД ОТПРАВКОЙ ==================
async def _show_preview(msg: Message, state: FSMContext, text: str, photo: str | None,
                        src_msg_id: int | None = None) -> None:
    """Одно сообщение: пост ровно так, как он будет выглядеть в канале, и
    кнопки «Отправить / Изменить / Удалить». src_msg_id — сообщение
    пользователя с текстом поста (если вызывается из кнопки, msg — это
    сообщение бота)."""
    src_msg_id = src_msg_id or msg.message_id
    await state.update_data(draft_text=text, photo=photo, src_msg_id=src_msg_id, emoji_draft=None)
    await state.set_state(PostState.confirm)
    # 👀 на сообщении пользователя — видно, что бот его получил.
    await react(msg.bot, msg.chat.id, src_msg_id, "👀")
    if photo:
        await msg.answer_photo(photo=photo, caption=h(text), parse_mode='HTML', reply_markup=post_preview_keyboard())
    else:
        await msg.answer(h(text), parse_mode='HTML', reply_markup=post_preview_keyboard())


@router.message(PostState.confirm)
async def preview_new_text(msg: Message, state: FSMContext):
    """Вместо нажатия кнопки пользователь прислал исправленный текст, новое
    фото (с подписью или без) — обновляем черновик и показываем заново."""
    data = await state.get_data()
    if msg.photo:
        await state.update_data(photo=msg.photo[-1].file_id)
    text = msg.text or msg.caption or (data.get("draft_text") if msg.photo else None)
    if not text:
        return await msg.answer("✏️ Пришлите исправленный текст или нажмите «✅ Отправить» выше 👆")
    await handle_draft(msg, state, text)


@router.callback_query(F.data == "post_edit")
async def preview_edit(cb: CallbackQuery, state: FSMContext):
    """Править можно, просто прислав новый текст — отдельный режим не нужен."""
    if await state.get_state() != PostState.confirm.state:
        return await cb.answer("⚠️ Черновик уже отправлен или устарел.", show_alert=True)
    data = await state.get_data()
    await cb.answer(
        "✏️ Просто пришлите исправленный текст сообщением"
        + (" — фото останется. Можно прислать и новое фото." if data.get("photo") else " — можно добавить фото."),
        show_alert=True,
    )


@router.callback_query(F.data == "post_cancel")
async def preview_cancel(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.answer("🗑 Удалено")
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await cb.message.answer("🗑 Черновик удалён — ничего не отправлено.\n\n" + main_menu_text(cb.from_user.first_name),
                            parse_mode='HTML', reply_markup=main_menu())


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

    photo_checked = False
    if photo:
        checking_msg = await cb.message.answer("🔎 Секунду, проверяю фото…")
        try:
            photo_checked, is_explicit, nsfw_class, nsfw_score = await screen_photo_ex(photo)
        finally:
            try:
                await checking_msg.delete()
            except Exception:
                pass
        if is_explicit:
            await log("auto_reject_nsfw_photo", f"user {user_id}: class={nsfw_class} score={nsfw_score:.2f}")
            return await cb.message.answer(
                "🚫 <b>Это фото не опубликуем</b>\n\nНа нём запрещённый контент.",
                parse_mode='HTML', reply_markup=menu_btn(),
            )

    post_id = await create_post(user_id, text, photo)
    logger.info("Создан пост #%s (%s) от пользователя %s", post_id, "фото" if photo else "текст", user_id)
    if data.get("src_msg_id"):
        await react(cb.bot, cb.message.chat.id, data["src_msg_id"], "👍")
    vip = await is_vip(user_id)
    # Сначала решение автопилота, потом сообщение автору: при отказе автор
    # получает только сообщение об отказе (его отправляет reject_post), а не
    # «отправлен» и сразу «отклонён».
    await _route_safely(post_id, photo_checked=photo_checked)
    post = await get_post_by_id(post_id)
    status = post[5] if post else "moderation"
    if status in ("moderation", "approved"):
        if vip and await _vip_priority_safely(post_id, user_id):
            if not get_setting("NOTIFY_AUTHOR_ON_PUBLISH"):
                await cb.message.answer(f"👑 <b>Пост #{post_id} прошёл проверку и уже опубликован!</b>",
                                        parse_mode='HTML', reply_markup=menu_btn())
        elif (await get_post_by_id(post_id))[5] in ("moderation", "approved"):
            # (если пост сняли как повтор при VIP-публикации — автору уже
            # пришёл отказ, «отправлен» не пишем)
            await _notify_submitted(cb.message, post_id, vip=vip, approved=(status == "approved"))
    await log("new_post", f"{'photo' if photo else 'text'} post #{post_id} from user {user_id}")


async def _route_safely(post_id: int, photo_checked: bool = False) -> None:
    """Маршрутизация уже сохранённого поста. Пользователю к этому моменту
    уже сказано «пост отправлен на модерацию», поэтому сбой здесь не должен
    превращаться в сообщение об ошибке: пост лежит в БД и будет
    дообработан recover_pending_posts при следующем запуске."""
    try:
        await route_new_post(post_id, photo_checked=photo_checked)
    except Exception:
        logger.exception("Не удалось маршрутизировать пост #%s — будет восстановлен при перезапуске", post_id)


async def _vip_priority_safely(post_id: int, user_id: int) -> bool:
    """VIP: пост сразу в приоритет. True — пост уже прошёл автопроверку и
    опубликован мгновенно."""
    try:
        post = await get_post_by_id(post_id)
        if post and post[5] in ("moderation", "approved"):
            from app.services import start_priority
            return await start_priority(post_id, user_id) is None
    except Exception:
        logger.exception("Не удалось поставить VIP-пост #%s в приоритет", post_id)
    return False


# ================== ЕДИНОЕ УВЕДОМЛЕНИЕ О ПРИЁМЕ ПОСТА ==================
async def _notify_submitted(msg: Message, post_id: int, vip: bool = False, approved: bool = False) -> None:
    """Единственное сообщение пользователю сразу после отправки поста.
    Намеренно НЕ раскрывает, будет ли пост опубликован автоматически или
    уйдёт на ручную модерацию, и не называет точное время публикации —
    только размер очереди и примерное ожидание. Под сообщением — кнопка
    платного ускорения с гарантией возврата (у VIP пост уже в приоритете)."""
    position = await get_total_pending_count()
    result_line = ("🔔 Напишу, как только пост выйдет." if get_setting("NOTIFY_AUTHOR_ON_PUBLISH")
                   else "🔔 Напишу, если с постом что-то не так.")
    hours = get_setting("PRIORITY_GUARANTEE_HOURS")
    if vip:
        offer = f"👑 <b>У вас VIP</b> — пост уже проверяют вне очереди (до {hours} ч)."
        markup = None
    elif approved:
        # Пост уже прошёл автопроверку — за звёзды он выйдет моментально.
        price = get_setting("PRIORITY_BOOST_PRICE_STARS")
        offer = (
            f"⚡ <b>Хотите прямо сейчас?</b>\n"
            f"Опубликуем сразу, без очереди — {price} ⭐\n"
            "<i>Если что-то пойдёт не так — звёзды вернутся автоматически.</i>"
        )
        markup = priority_boost_keyboard(post_id, price, instant=True)
    else:
        price = get_setting("PRIORITY_BOOST_PRICE_STARS")
        offer = (
            f"⚡ <b>Хотите быстрее?</b>\n"
            f"Проверим вне очереди за {hours} ч — {price} ⭐\n"
            "<i>Не успеем — звёзды вернутся автоматически.</i>"
        )
        markup = priority_boost_keyboard(post_id, price)
    await msg.answer(
        f"🎉 <b>Готово! Пост #{post_id} отправлен на модерацию</b>\n\n"
        f"<blockquote>📊 В очереди: <b>{position}</b>\n"
        f"⏳ Обычное ожидание: <b>{queue_wait_text(position)}</b></blockquote>\n"
        f"{result_line}\n\n{offer}",
        parse_mode='HTML',
        reply_markup=markup,
    )


# ================== ОБЩИЕ АВТОМАТИЧЕСКИЕ ПРОВЕРКИ ПЕРЕД СОЗДАНИЕМ ПОСТА ==================
async def _passes_auto_checks(msg: Message, state: FSMContext, text: str, has_photo: bool = False,
                              user_id: int | None = None) -> str | None:
    """Стоп-слова (маты/оскорбления/спам) + валидация текста (в т.ч. минимум
    3 слова, обязательный эмодзи 🧑/👩) + проверка на осмысленность +
    проверка на повторяющийся (нечётко похожий) текст.

    ВАЖНО: текст передаётся явным параметром, а не читается из msg.text —
    для поста с фото и подписью реальный текст лежит в msg.caption, а
    msg.text для такого сообщения всегда пустой (это и было причиной бага,
    когда эмодзи 🧑/👩 в подписи к фото не засчитывался).

    Возвращает итоговый текст поста (эмодзи 🧑/👩, стоящий не в начале,
    переносится в начало автоматически) или None, если пост дальше не идёт
    (пользователю уже отправлен ответ)."""
    text = (text or "").strip()
    if text and not starts_with_person_emoji(text):
        found = find_person_emoji(text)
        if found:
            text = add_person_emoji(text, found[2])
    uid = user_id if user_id is not None else msg.from_user.id

    # Лимит проверяется и здесь, а не только при нажатии «Предложить пост»:
    # иначе его можно было обойти, открыв несколько диалогов заранее.
    if await _limit_reached(uid):
        await state.clear()
        await msg.answer(_limit_text(), reply_markup=menu_btn())
        return None

    is_blacklisted, keyword = await is_in_publication_blacklist(text)
    if is_blacklisted:
        await msg.answer(
            f"🚫 <b>Такое не опубликуем</b>\n\n"
            f"В тексте есть запрещённое слово (мат, оскорбление или спам): "
            f"<code>{h(keyword.strip())}</code>",
            parse_mode='HTML',
            reply_markup=menu_btn()
        )
        await log("auto_reject_blacklist", f"user {uid}: keyword '{keyword}'")
        await register_violation(msg.bot, uid, "blacklist")
        await state.clear()
        return None

    is_valid, error_message = validate_post_text(text, has_photo=has_photo)
    if not is_valid:
        if error_message == missing_emoji_message():
            # Единственная проблема — нет эмодзи: не заставляем набирать
            # текст заново, а предлагаем добавить его одной кнопкой.
            await state.update_data(emoji_draft=text, emoji_has_photo=has_photo,
                                    emoji_src_msg_id=msg.message_id)
            await msg.answer(
                "👤 <b>Последний штрих — о ком пост?</b>\n"
                "Нажмите кнопку, нужный значок я поставлю сам.",
                parse_mode='HTML', reply_markup=add_emoji_keyboard())
            return None
        await msg.answer(
            error_message,
            parse_mode='HTML',
            reply_markup=cancel_post_keyboard()
        )
        return None

    # Более строгая проверка на осмысленность текста — только для обычных
    # пользователей. Админам можно писать что угодно (например, тестовые
    # посты).
    if not _is_admin(uid):
        is_gibberish, gibberish_reason = detect_gibberish(text)
        if is_gibberish:
            await msg.answer(
                "🤔 <b>Не получается разобрать текст</b>\n\n"
                "Опишите словами, что хотите рассказать, и пришлите ещё раз.",
                parse_mode='HTML',
                reply_markup=cancel_post_keyboard()
            )
            await log("auto_reject_gibberish", f"user {uid}: {gibberish_reason}")
            await register_violation(msg.bot, uid, "gibberish")
            return None

    duplicate_count = await count_similar_posts(text)
    if duplicate_count >= get_setting("DUPLICATE_REPEAT_LIMIT"):
        await msg.answer(
            "🔁 <b>Такой пост уже был</b>\n\n"
            "Этот (или очень похожий) текст присылали слишком много раз. "
            "Напишите что-нибудь новое 🙂",
            parse_mode='HTML',
            reply_markup=menu_btn()
        )
        await log("auto_reject_duplicate", f"user {uid}: {duplicate_count} похожих постов")
        await register_violation(msg.bot, uid, "duplicate")
        await state.clear()
        return None

    if not _is_admin(uid):
        from app.duplicates import find_today_duplicate
        dup = await find_today_duplicate(text, has_photo=has_photo)
        if dup:
            orig_id, channel_msg, what = dup
            link = await channel_post_link(channel_msg) if channel_msg else None
            await msg.answer(
                "🔁 <b>Такой пост сегодня уже был</b>\n\n"
                f"<blockquote>{h(what[:1].upper() + what[1:])}</blockquote>\n"
                + ("Загляните в комментарии к нему — возможно, там уже ответили.\n" if link
                   else "Он уже стоит в очереди на публикацию.\n")
                + "<i>Завтра можно отправить снова.</i>",
                parse_mode='HTML',
                reply_markup=InlineKeyboardMarkup(inline_keyboard=(
                    [[btn("↗ Открыть пост", url=link)]] if link else []) + [[btn("🏠 Меню", "menu")]]),
            )
            await log("auto_reject_duplicate_today", f"user {uid}: {what} (пост #{orig_id})")
            await state.clear()
            return None

    return text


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
    await cb.answer()
    try:
        await cb.message.edit_text("✅ Пост " + ("о парне 🧑" if gender == "m" else "о девушке 👩"))
    except Exception:
        pass
    text = await _passes_auto_checks(cb.message, state, text, has_photo=has_photo, user_id=cb.from_user.id)
    if text is None:
        return
    await _show_preview(cb.message, state, text, data.get("photo") if has_photo else None,
                        src_msg_id=data.get("emoji_src_msg_id"))
