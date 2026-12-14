"""Фильтры значимости новостей (Шеф 14.12, задача «схожие новости»).

1. Новости-«счётчики» («Реестр операторов ПДн добрался до 2 681 661 организации»)
   — подобную статистику приводим не чаще раза в месяц.
2. Схожие новости: если заголовок почти повторяет уже виденный — отбрасывается.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import datetime, timezone
from difflib import SequenceMatcher
from typing import Any

# Подлежащее-«счётчик»: то, что считают.
_COUNTER_SUBJECT_RE = re.compile(r"\b(?:реестр\w*|количеств\w*|численност\w*|числ\w*|счетчик\w*)")
# Предикат динамики показателя: «вырос до», «перевалил за», «прибавил 5 записей».
_COUNTER_PREDICATE_RE = re.compile(
    r"\b(?:добра\w*|достиг\w*|дошл\w*|перевалил\w*|перешагнул\w*|преодолел\w*|прибавил\w*|прирос\w*|"
    r"вырос\w*|дорос\w*|увеличил\w*|поднял\w*|подрос\w*|сократил\w*|снизил\w*|уменьшил\w*|насчитыва\w*|"
    r"пополнил\w*|добавил\w*|превысил\w*|составля\w*|составил\w*|стал\w*|стало|приблизил\w*|подошл\w*)"
    r"\s+(?:до|на|за|отметк\w*|порог\w*|уровн\w*|величин\w*|\d)"
)
# «уже N», «всего N» и «N оператор / организаций / записей».
_TOTAL_RE = re.compile(r"\b(?:уже|всего|итого)\s+\d")
_UNIT_AFTER_NUM_RE = re.compile(
    r"\d\s+(?:оператор\w*|организац\w*|компани\w*|запис\w*|участник\w*|пользовател\w*|подписчик\w*|"
    r"абонент\w*|клиент\w*|портал\w*|сайт\w*|репозитори\w*|проект\w*)"
)
# Число-величина: три и более цифр (с разрядными пробелами) либо «700 млн / 2 66 млн».
# Одно- и двузначные (проценты, «13 репозиториев») величиной не считаются.
_VALUE_RE = re.compile(r"\d(?:\s?\d){2,}|\d\s(?:млн|тыс)\b")
# Фраза-«счётчик» в тексте источника: сегмент между разделителями [.!?<>|],
# где «реестр … N … оператор/организаций/записей».
_COUNTER_PHRASE_RE = re.compile(
    r"[^.!?<>|]*?\bреестр\w*[^.!?<>|]{0,200}?\d[\d\s\u00a0]*\d[^.!?<>|]{0,120}?"
    r"(?:оператор\w*|организац\w*|запис\w*|пользовател\w*|подписчик\w*|участник\w*)[^.!?<>|]*",
    re.IGNORECASE,
)

_SIM_THRESHOLD = 0.55  # порог «схожести» нормализованных заголовков


def _normalize(text: str) -> str:
    t = (text or "").lower().replace("ё", "е")
    return re.sub(r"[^\w\s]", " ", t)


def _parse_ts(ts: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(ts or "").replace("Z", "+00:00"))
    except Exception:  # noqa: BLE001
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def is_stats_counter(title: str, summary: str = "") -> bool:
    """Новости-счётчики: текущее значение или динамика числа («реестр вырос до N»).
    Решение Шефа 14.12 — подобную статистику показываем не чаще раза в месяц.

    Признаки: число-величина + динамика показателя («вырос до», «уже N») +
    предмет счёта (реестр/количество либо «N оператор / организаций / записей»).
    """
    text = f"{_normalize(title)} {_normalize(summary)}"
    if not _VALUE_RE.search(text):
        return False
    if not (_COUNTER_PREDICATE_RE.search(text) or _TOTAL_RE.search(text)):
        return False
    return bool(_COUNTER_SUBJECT_RE.search(text) or _UNIT_AFTER_NUM_RE.search(text))


def counter_month(rows: Iterable[tuple[Any, str]]) -> str:
    """«YYYY-MM» самого позднего выхода новости-счётчика; «» — счётчиков нет.
    rows: (дата ISO, заголовок)."""
    latest: datetime | None = None
    for ts, title in rows:
        if not is_stats_counter(str(title or "")):
            continue
        dt = _parse_ts(ts if isinstance(ts, str) else "")
        if dt is not None and (latest is None or dt > latest):
            latest = dt
    return latest.strftime("%Y-%m") if latest else ""


def has_counter_phrase(text: str) -> bool:
    """В тексте источника есть фраза-счётчик («в реестре содержится информация
    о 2 683 219 операторах»)."""
    return bool(_COUNTER_PHRASE_RE.search(text or ""))


def strip_counter_phrases(text: str) -> str:
    """Убирает из текста источника фразы-счётчики — чтобы модель не делала
    из них заголовок, когда счётчик в этом месяце уже выходил."""
    cleaned = _COUNTER_PHRASE_RE.sub(" ", text or "")
    return " ".join(cleaned.split())


def is_similar(title_a: str, title_b: str) -> bool:
    """Заголовки «про одно и то же» (нормализованная близость ≥ порога)."""
    na, nb = _normalize(title_a), _normalize(title_b)
    if not na or not nb:
        return False
    return SequenceMatcher(None, na, nb).ratio() >= _SIM_THRESHOLD


def is_similar_to_any(title: str, seen_titles: list[str]) -> bool:
    return any(is_similar(title, seen) for seen in seen_titles)
