"""Повторы за сегодня: один и тот же пост не должен выходить в канал
несколько раз в день («работает каток?» десять раз).

Пост считается повтором, если сегодня (по местному времени) в канале или в
очереди на публикацию уже есть пост:
- на ту же тему о жизни посёлка (каток, горка, ёлка, смена, кино, ДК, свет/вода,
  автобусы, происшествия) — для постов-вопросов, не о конкретном человеке;
- о том же человеке: тот же @username или те же имя и фамилия;
- с почти тем же текстом.
"""
import re
from datetime import datetime
from difflib import SequenceMatcher
from typing import Optional

import aiosqlite

from app.config import DB_NAME, TIMEZONE
from app.runtime_settings import get as get_setting

# Пост о конкретном человеке — для него тема (каток и т.п.) не важна:
# «кто катался на горке в красной куртке?» — это поиск человека, не вопрос о горке.
_PERSON = re.compile(
    r"расскаж|кто так(?:ой|ая|ие)|что за (?:мальчик|девочк|парн|пацан|девушк|тип|девк|чел)|понрав|занят|"
    r"\bюз|\bакк|инст|как по общению|чем дышит|познаком|найдись|отзовись|краш",
    re.I,
)

TOPICS = {
    "каток": r"катк|каток|коньк",
    "горка": r"горк[аиеуой]|ватрушк|тюбинг",
    "ёлка и праздник": r"[её]лк[аиеуой]|новогод|салют|фейерверк",
    "кино": r"\bкино\b|кинотеатр|фильм",
    "ДК и мероприятия": r"\bдк\b|дом[еа]? культуры|концерт|дискотек|мероприяти",
    "свет и вода": r"нет света|нет воды|отключ\w* (?:свет|вод)|свет дали|воду дали",
    "пожар": r"пожар|горит|что за дым",
    "ДТП": r"\bдтп\b|авари|сбил[аи]?\b",
    "шум и сирены": r"что случилось|что за шум|сирен|взрыв|хлопк",
}
# Смены: разные лагеря — разные вопросы («Олимпиец» ≠ «Юбилейный»).
_CAMP = re.compile(r"\bсмен[уаеы]\b|лагер", re.I)
_CAMPS = {"олимпиец": r"олимпи[ейц]", "юбилейный": r"юбилейн", "гранит": r"гранит"}
# Автобусы: разные направления — разные вопросы.
_BUS = re.compile(r"автобус|маршрутк|расписани", re.I)
_PLACE = re.compile(r"(?:до|в|из|на)\s+([а-яё]{4,})", re.I)
_TOPIC_RE = {k: re.compile(v, re.I) for k, v in TOPICS.items()}
_USERNAME = re.compile(r"@([A-Za-z0-9_]{4,})")
# Пары слов с заглавной буквы, с перекрытием: «Понравился Ваня Иванов» →
# («Понравился», «Ваня»), («Ваня», «Иванов»).
_CAP = re.compile(r"(?=\b([А-ЯЁ][а-яё]{2,})\s+([А-ЯЁ][а-яё]{2,})\b)")
_NOT_NAMES = {"расскажите", "расскажи", "кто", "что", "дайте", "маслянино", "привет", "подскажите",
              "помогите", "есть", "как", "где", "какой", "какая", "можно", "очень", "сегодня", "вчера",
              "понравился", "понравилась", "понравились", "занят", "занята", "знаю", "видела", "видел",
              "пожалуйста", "хочу", "срочно", "новый", "год", "олимпиец", "юбилейный", "дом", "культуры",
              "новосибирск", "черепаново", "бажинск", "павино", "школа", "школы", "группа", "группы"}


def _norm(text: str) -> str:
    t = re.sub(r"[^\w@\s]", " ", (text or "").lower())
    return " ".join(w for w in t.split() if w not in ("или",))


def topics(text: str) -> set[str]:
    text = text or ""
    if _PERSON.search(text):
        return set()
    found = {k for k, rx in _TOPIC_RE.items() if rx.search(text)}
    if _CAMP.search(text) or any(re.search(v, text, re.I) for v in _CAMPS.values()):
        camps = [k for k, v in _CAMPS.items() if re.search(v, text, re.I)]
        found |= {f"смена ({c})" for c in camps} or {"смена в лагере"}
    if _BUS.search(text):
        places = {m.lower()[:5] for m in _PLACE.findall(text)} - {"маслян", "центр", "сколь", "котор"}
        found |= {f"автобус ({p})" for p in places} or {"автобусы"}
    return found


def people(text: str) -> set[str]:
    keys = {"@" + u.lower() for u in _USERNAME.findall(text or "")}
    for a, b in _CAP.findall(text or ""):
        if a.lower() in _NOT_NAMES or b.lower() in _NOT_NAMES:
            continue
        # «Алину Старшинскую» и «Алина Старшинская» — один человек.
        keys.add(" ".join(sorted((a.lower()[:4], b.lower()[:5]))))
    return keys


async def today_posts(exclude_post_id: Optional[int] = None, published_only: bool = False
                      ) -> list[tuple[int, str, Optional[int], bool]]:
    """(id, текст, id сообщения в канале, есть фото).

    Обычно — сегодня опубликованные и все, что стоят в очереди (одобренный
    вчера поздно вечером пост выйдет сегодня). published_only — только
    вышедшие сегодня: последняя проверка перед самой публикацией."""
    start = datetime.now(TIMEZONE).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None).isoformat()
    if published_only:
        where = "status='published' AND published_at >= ?"
    else:
        where = ("((status='published' AND COALESCE(published_at, time) >= ?) "
                 "OR status IN ('approved','publishing'))")
    async with aiosqlite.connect(DB_NAME) as db:
        cur = await db.execute(
            f"SELECT id, text, channel_message_id, photo FROM posts WHERE {where} AND id != ? ORDER BY id",
            (start, exclude_post_id or 0))
        return [(r[0], r[1] or "", r[2], bool(r[3])) for r in await cur.fetchall()]


async def find_today_duplicate(text: str, has_photo: bool = False, exclude_post_id: Optional[int] = None,
                               published_only: bool = False) -> Optional[tuple[int, Optional[int], str]]:
    """(id поста-оригинала, id сообщения в канале, что совпало) или None."""
    if not get_setting("DUPLICATE_TODAY"):
        return None
    my_topics, my_people, my_norm = topics(text), people(text), _norm(text)
    threshold = float(get_setting("DUPLICATE_TODAY_SIMILARITY"))
    for pid, other, msg_id, other_photo in await today_posts(exclude_post_id, published_only):
        common = my_topics & topics(other)
        if common:
            return pid, msg_id, f"вопрос про {sorted(common)[0]}"
        if my_people & people(other):
            return pid, msg_id, "пост о том же человеке"
        # Подписи к фото часто одинаковые («расскажите о ней»), а люди на
        # фото разные — текст сравниваем только у постов без фото.
        if has_photo or other_photo:
            continue
        o = _norm(other)
        if my_norm and o and SequenceMatcher(None, my_norm, o).ratio() >= threshold:
            return pid, msg_id, "почти такой же текст"
    return None


def reason_text(what: str) -> str:
    return (f"Такой пост сегодня уже был в канале ({what}). "
            "Загляните в комментарии к нему — возможно, там уже ответили. Завтра можно отправить снова.")
