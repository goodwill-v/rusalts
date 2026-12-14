"""Практическая польза новости для читателя (Шеф 14.12, «мизерный смысл»).

Шеф: «Наши новости дают слабую информацию для пользы читателей. В критерий
мизерного смысла внеси необходимость практической пользы для читателей».

Мизерный смысл — это новость без практической пользы: повод (вышла версия,
подписали меморандум) или цифра без действия (счётчик реестра, число
репозиториев). Польза — из стратегии АЛТ: читатели — руководители бизнесов
и разработчики, миссия — эффективность за счёт автоматизации процессов
с помощью ИИ.

Оценку ставит дешёвая модель по сырью: по тому тексту элемента, который потом
видит модель-генератор. Оценка идёт до генерации, чтобы генератор не тратил
публикацию на элемент без пользы. Шкала:

  3 — прямая польза: понятно, что делать или какой инструмент применить,
      есть срок, условие, цена или результат в цифрах;
  2 — польза для части читателей без подробностей либо полезен сам факт
      изменения (новая функция, требование, риск);
  1 — только повод: событие или цифра без действия для читателя;
  0 — нет пользы: счётчик, корпоративная новость без последствий, не наша тема.

В публикацию идут элементы с оценкой не ниже SCORE_MIN. Объяснение модели
полезно генератору: оно показывает, в чём именно польза элемента, поэтому
проходит в элементе полем `reader_value`.

Если оценка целиком не удалась (модель недоступна), фильтр пропускается:
элементы идут в публикацию, как работало до фильтра. Фильтр улучшает отбор,
а не защищает от вреда, и сбой не должен останавливать конвейер.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app import config
from app.routerai import chat_completion

SCORE_MIN = 2  # ниже — «мизерный смысл»: в публикацию не идёт
TITLE_CHARS = 160
TEXT_CHARS = 700
ATTEMPTS = 2  # модель недоступна или ответ не разобрался — повторяем
TIMEOUT_S = 90.0

REASON_LOW_VALUE = "low_value"
REASON_UNSCORED = "unscored"

_URL_RE = re.compile(r"https?://\S+")

SYSTEM_PROMPT = """Ты — редактор, который отбирает новости для сайта АЛТ (Альтернативные Легальные Технологии).
Читатели — руководители бизнесов и предприятий и разработчики.
Миссия сайта: повышать эффективность деятельности за счёт автоматизации и автономизации процессов с помощью ИИ; подбирать инструменты под деятельность заказчика.
Тема материалов: эффективность в условиях ограничений (бюджет, кадры, время, санкции и импортозамещение, регуляторика, устаревшие технологии), отечественные платформы (МАКС, VK), правовые требования (152-ФЗ и другие).

Оцени практическую пользу каждой новости для читателя:
3 — прямая польза: понятно, что делать или какой инструмент применить; есть срок, условие, цена или результат в цифрах.
2 — есть польза для части читателей без подробностей, либо полезен сам факт изменения (новая функция, требование, риск).
1 — только повод: событие или цифра без действия для читателя.
0 — нет пользы: счётчик («в реестре N организаций»), число репозиториев или подписчиков, корпоративная новость без последствий, общие слова, не наша тема.

Правила: счётчики и статистика без действия — 0 или 1. Выход версии продукта без пользы — 1. Закон, срок, штраф, требование — не ниже 2. Кейс с цифрами — 3.
Ответ — строго JSON-массив без текста вокруг: [{"id": <целое>, "score": <0..3>, "why": "не более 6 слов"}]."""

Chat = Callable[..., Awaitable[tuple[str, Any, Any]]]


@dataclass(frozen=True)
class ValueScore:
    score: int
    reason: str


@dataclass
class ValueResult:
    """Результат фильтра пользы."""

    passed: list[dict] = field(default_factory=list)  # элементы для публикации (+ поле reader_value)
    dropped: list[dict] = field(default_factory=list)  # {"source_id", "source_title", "reason", "score", "why"}
    error: str = ""  # оценка не удалась: фильтр пропущен, passed — все элементы
    model: str = ""


def _entry(index: int, item: dict) -> dict:
    """Что уходит оценщику: название источника и текст, который увидит генератор.
    Ссылки убираем: в ленте они занимают место в отрывке, а пользы не описывают."""
    title = str(item.get("source_title") or item.get("source_id") or "").strip()
    text = " ".join(_URL_RE.sub(" ", str(item.get("excerpt") or item.get("summary") or "")).split())
    return {"id": index, "title": title[:TITLE_CHARS], "text": text[:TEXT_CHARS]}


def _as_score(raw: Any) -> int | None:
    """Оценка из ответа модели: целое от 0 до 3. «true» и «2 балла» не считаются."""
    if isinstance(raw, bool):
        return None
    try:
        number = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if not number.is_integer():
        return None
    score = int(number)
    return score if 0 <= score <= 3 else None


def parse_scores(text: str) -> dict[int, ValueScore]:
    """Ответ модели → {id: оценка}. Записи без id или с оценкой вне 0..3 пропускаем."""
    raw_text = re.sub(r"```(?:json)?|```", "", str(text or "")).strip()
    start, end = raw_text.find("["), raw_text.rfind("]")
    if start != -1 and end > start:
        raw_text = raw_text[start : end + 1]
    try:
        data = json.loads(raw_text)
    except ValueError:
        return {}
    if isinstance(data, dict):
        data = next((v for v in data.values() if isinstance(v, list)), [data])
    if not isinstance(data, list):
        return {}
    out: dict[int, ValueScore] = {}
    for row in data:
        if not isinstance(row, dict):
            continue
        score = _as_score(row.get("score"))
        if score is None:
            continue
        try:
            row_id = int(str(row.get("id")).strip())
        except (TypeError, ValueError):
            continue
        out[row_id] = ValueScore(score=score, reason=str(row.get("why") or "").strip()[:120])
    return out


async def score_entries(
    entries: list[dict],
    *,
    chat: Chat,
    model: str,
    on_usage: Callable[[Any, str], None] | None = None,
    retry_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> tuple[dict[int, ValueScore], str]:
    """Оценить записи. Пропущенное моделью переспрашиваем, всего ATTEMPTS попыток.

    Возвращает оценки и ошибку последней попытки. Ошибка задана — оценки
    считаются неполными, даже если часть модель успела проставить.
    """
    scores: dict[int, ValueScore] = {}
    pending = list(entries)
    error = ""
    for attempt in range(1, ATTEMPTS + 1):
        if not pending:
            break
        try:
            text, usage, _raw = await chat(
                base_url=config.ROUTERAI_BASE_URL,
                api_key=config.ROUTERAI_API_KEY,
                model=model,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": json.dumps(pending, ensure_ascii=False)},
                ],
                timeout_s=TIMEOUT_S,
            )
            if on_usage is not None:
                on_usage(usage, attempt)
            got = parse_scores(text)
            pending = [e for e in pending if e["id"] not in got]
            scores.update(got)
            error = ""
            if not pending:
                break
        except Exception as e:  # noqa: BLE001 — любая ошибка модели: сеть, HTTP, формат
            error = f"{type(e).__name__}: {e}"[:400]
        if attempt < ATTEMPTS:
            await retry_sleep(float(attempt))
    return scores, error


async def filter_by_reader_value(
    items: list[dict],
    *,
    chat: Chat | None = None,
    model: str | None = None,
    on_usage: Callable[[Any, str], None] | None = None,
    retry_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> ValueResult:
    """Разделить элементы пакета: с практической пользой и без неё.

    Не оценённые моделью после всех попыток элементы не проходят: критерий
    пользы обязателен. Если оценка целиком не удалась — пропускаем все элементы
    и возвращаем ошибку (её пишет в журнал вызывающий код).
    """
    chat = chat or chat_completion
    model = model or config.ROUTERAI_CHEAP_MODEL
    entries = [_entry(i, it) for i, it in enumerate(items)]
    scores, error = await score_entries(entries, chat=chat, model=model, on_usage=on_usage, retry_sleep=retry_sleep)
    if error:
        return ValueResult(passed=[dict(it) for it in items], error=error, model=model)
    res = ValueResult(model=model)
    for i, it in enumerate(items):
        meta = {
            "source_id": str(it.get("source_id") or "").strip(),
            "source_title": str(it.get("source_title") or it.get("source_id") or "источник").strip(),
        }
        sc = scores.get(i)
        if sc is None:
            res.dropped.append({**meta, "reason": REASON_UNSCORED})
            continue
        if sc.score < SCORE_MIN:
            res.dropped.append({**meta, "reason": REASON_LOW_VALUE, "score": sc.score, "why": sc.reason})
            continue
        passed = dict(it)
        passed["reader_value"] = sc.reason
        res.passed.append(passed)
    return res
