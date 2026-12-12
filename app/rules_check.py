"""Автоматическая проверка текста по правилам канала (см. экран «📜 Правила»).

Возвращает понятную автору причину отказа или None, если нарушений нет.
Маты/оскорбления/спам, повторы и бессмыслица проверяются раньше, при приёме
поста (handlers/posting.py) — здесь только содержательные правила.
"""
import re
from typing import Optional

# Возраст младше 14: «12 лет», «13-летняя», «в 6 классе».
_AGE = re.compile(
    r"\b(?:[1-9]|1[0-3])\s*[-–]?\s*(?:лет|год(?:а|ик\w*)?|летн\w*)\b"
    r"|\b[1-7]\s*(?:-?\s*(?:го|й|ой))?\s*класс\w*\b"
    r"|\b(?:малолет\w*|первоклас\w*|младшеклас\w*)\b",
    re.I,
)
# «знаю его 5 лет», «3 года назад», «через 2 года» — это не возраст.
_NOT_AGE_BEFORE = re.compile(r"(?:через|за|уже|последние|знаю\s+\w+|знакомы|встречаемся|около|почти)\s*$", re.I)
_NOT_AGE_AFTER = re.compile(r"^\s*(?:назад|подряд|спустя|стаж\w*|работ\w*|как|уже|не\s)", re.I)


def _mentions_minor(text: str) -> bool:
    for m in _AGE.finditer(text):
        if "класс" in m.group(0).lower() or not m.group(0)[0].isdigit():
            return True
        before, after = text[max(0, m.start() - 25):m.start()], text[m.end():m.end() + 15]
        if _NOT_AGE_BEFORE.search(before) or _NOT_AGE_AFTER.search(after):
            continue
        return True
    return False


_DRUGS = re.compile(
    r"\b(?:наркот\w*|закладк\w*|кладмен\w*|спайс\w*|мефедрон\w*|меф\b|гашиш\w*|марихуан\w*|"
    r"кокаин\w*|амфетамин\w*|героин\w*|травк[аеиуой]\b|шишк[иа]\s+курит\w*|снюс\w*|насвай\w*|"
    r"нюхает\s+\w+|солями|соли\s+(?:курит|нюха)\w*)",
    re.I,
)
_PITBIKE = re.compile(r"(?:пит\s*-?\s*байк\w*|питбаик\w*|pit\s*-?\s*bike\w*)", re.I)

# Не по теме канала (канал — посты о людях).
_OFFTOPIC = [
    (re.compile(r"\b(?:отдам|кто\s+отда[её]т|продам|продаю|куплю|продажа|купить|закажите|услуги?)\b", re.I),
     "объявления о покупке, продаже и услугах"),
    (re.compile(r"\b(?:потерял|потеряла|потеряно|потерялс[яь]|наш[её]л|найден[аоы]?|нашли)\b", re.I),
     "объявления о потерянных и найденных вещах"),
    (re.compile(r"\b(?:щенк\w*|кот[её]н\w*|котят\w*|кошечк\w*)\b", re.I),
     "объявления о животных"),
    (re.compile(r"\b(?:маникюр\w*|наращивани\w*|ресниц\w*|кератин\w*|репетитор\w*|ломбард\w*)\b", re.I),
     "рекламу услуг"),
]

RULE_MINORS = "Нельзя публиковать посты о детях младше 14 лет."
RULE_DRUGS = "Нельзя публиковать посты о запрещённых веществах."
RULE_PITBIKE = "Посты о питбайкерах не публикуются."


def check_text(text: str) -> Optional[str]:
    """Причина отказа (для автора) или None."""
    text = text or ""
    if _mentions_minor(text):
        return RULE_MINORS
    if _DRUGS.search(text):
        return RULE_DRUGS
    if _PITBIKE.search(text):
        return RULE_PITBIKE
    for pattern, what in _OFFTOPIC:
        if pattern.search(text):
            return f"Канал публикует посты о людях, а не {what}."
    return None
