"""Новизна источников автоконтента (Шеф 14.12, задача «схожие новости»).

Парсер кладёт в change-пакет по одному элементу на отслеживаемый источник —
«мониторинговую» статью, которая каждый прогон перезаписывается целиком.
Для главной страницы портала или RSS-ленты это почти всегда вчерашний текст
с новой меткой времени и новым счётчиком, а публикация из такого элемента
повторяет вчерашнюю.

Здесь решается, что в элементе действительно нового против прошлого прогона.
Текст режется на слова-шинглы; числа маскируются, чтобы счётчик и даты
не считались новостью.

Вердикт по элементу:
  NEW   — появился новый текст: элемент идёт в публикацию, модель получает
          только новый фрагмент;
  STATS — изменились только числа (счётчик): не чаще раза в месяц;
  STALE — ничего нового: элемент не идёт в публикацию.

Состояние: data/content/source_novelty_state.json (runtime, вне git).
"""

from __future__ import annotations

import json
import re
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app import config
from app.news_significance import has_counter_phrase, strip_counter_phrases

SHINGLE_K = 8  # слов в шингле
MIN_NEW_RUN = SHINGLE_K + 2  # минимальная серия новых шинглов подряд (≈ 3 новых слова)
RUN_GAP_WORDS = SHINGLE_K + 4  # серии ближе этого расстояния сливаются в один фрагмент
CONTEXT_WORDS = 10  # сколько слов контекста добавляется вокруг нового фрагмента
EXCERPT_LIMIT = 900
STATE_TTL_DAYS = 90

VERDICT_NEW = "new"
VERDICT_STATS = "stats"
VERDICT_STALE = "stale"

REASON_NO_NEW_INFO = "no_new_info"
REASON_STATS_COUNTER = "stats_counter"

_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


@dataclass
class SourceVerdict:
    """Что нового в элементе источника против прошлого прогона."""

    verdict: str
    spans: list[tuple[int, int]] = field(default_factory=list)  # интервалы нового текста (символы)


@dataclass
class PackageVerdict:
    """Результат фильтра change-пакета."""

    fresh: list[dict] = field(default_factory=list)  # элементы для публикации (с готовым excerpt)
    dropped: list[dict] = field(default_factory=list)  # {"source_id", "source_title", "reason"}
    verdicts: dict[str, str] = field(default_factory=dict)
    stats_released: bool = False  # счётчик месяца выпущен этим прогоном
    texts: dict[str, str] = field(default_factory=dict)  # ключ → текст текущей версии


@dataclass
class NoveltyState:
    """Хэши шинглов прошлой версии каждого источника."""

    prev: dict[str, dict[str, Any]] = field(default_factory=dict)
    version: int = 1


def _state_path() -> Path:
    return config.DATA_DIR / "content" / "source_novelty_state.json"


def load_novelty_state() -> NoveltyState:
    path = _state_path()
    if not path.is_file():
        return NoveltyState()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return NoveltyState()
    if not isinstance(raw, dict):
        return NoveltyState()
    prev: dict[str, dict[str, Any]] = {}
    for key, val in (raw.get("prev") or {}).items():
        if not isinstance(val, dict):
            continue
        try:
            prev[str(key)] = {
                "m": [int(x) for x in (val.get("m") or [])],
                "r": [int(x) for x in (val.get("r") or [])],
                "ts": str(val.get("ts") or ""),
            }
        except Exception:  # noqa: BLE001
            continue
    return NoveltyState(prev=prev, version=int(raw.get("version") or 1))


def save_novelty_state(state: NoveltyState) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state.__dict__, ensure_ascii=False), encoding="utf-8")


def _tokens(text: str) -> list[tuple[int, int, str]]:
    """Слова с позициями: (начало, конец, слово в нижнем регистре)."""
    return [(m.start(), m.end(), m.group().lower()) for m in _TOKEN_RE.finditer(text)]


def _shingles(tokens: list[tuple[int, int, str]], *, masked: bool, k: int = SHINGLE_K) -> list[int]:
    words = ["0" if any(ch.isdigit() for ch in tok) else tok for _, _, tok in tokens] if masked else [tok for _, _, tok in tokens]
    if not words:
        return []
    if len(words) < k:  # короткий текст сравнивается целиком
        words = words + [""] * (k - len(words))
    return [zlib.crc32(" ".join(words[i : i + k]).encode("utf-8")) for i in range(len(words) - k + 1)]


def _runs(flags: list[bool], min_len: int) -> list[tuple[int, int]]:
    """Серии подряд идущих True длиной не меньше min_len: (первый, последний) индекс."""
    out: list[tuple[int, int]] = []
    start: int | None = None
    for i, flag in enumerate(flags + [False]):
        if flag and start is None:
            start = i
        elif not flag and start is not None:
            if i - start >= min_len:
                out.append((start, i - 1))
            start = None
    return out


def _spans(tokens: list[tuple[int, int, str]], runs: list[tuple[int, int]], k: int) -> list[tuple[int, int]]:
    """Серии новых шинглов → интервалы текста (символы) с контекстом по краям.

    Шингл — это k слов. Серия начинается шинглом, в котором появилось новое
    слово, и заканчивается шинглом, который начинается с последнего нового
    слова: дальше идут старые слова в новом окружении (начало следующей
    статьи ленты), их в фрагмент не берём."""
    if not tokens:
        return []
    n = len(tokens)
    word_spans: list[tuple[int, int]] = []
    for first, last in runs:
        a = max(0, first - CONTEXT_WORDS)
        b = min(n - 1, last + CONTEXT_WORDS)
        if word_spans and a - word_spans[-1][1] <= RUN_GAP_WORDS:
            word_spans[-1] = (word_spans[-1][0], b)
        else:
            word_spans.append((a, b))
    return [(tokens[a][0], tokens[b][1]) for a, b in word_spans]


def evaluate_text(text: str, prev: dict[str, Any] | None) -> SourceVerdict:
    """Что нового в тексте источника против прошлой версии."""
    if not prev or not text:
        return SourceVerdict(VERDICT_NEW)  # первое знакомство с источником — всё новое
    tokens = _tokens(text)
    masked_now = _shingles(tokens, masked=True)
    raw_now = _shingles(tokens, masked=False)
    masked_before = set(prev.get("m") or [])
    raw_before = set(prev.get("r") or [])
    runs = _runs([h not in masked_before for h in masked_now], MIN_NEW_RUN)
    if runs:
        return SourceVerdict(VERDICT_NEW, spans=_spans(tokens, runs, SHINGLE_K))
    # Нового текста нет. Число поменялось внутри прежней фразы (серия из K шинглов
    # вокруг него) и в тексте есть фраза-счётчик — это счётчик. Метки времени и
    # стыки при перестановке серию такой длины не дают и новостью не считаются.
    numeric = [mh in masked_before and rh not in raw_before for mh, rh in zip(masked_now, raw_now)]
    if _runs(numeric, SHINGLE_K) and has_counter_phrase(text):
        return SourceVerdict(VERDICT_STATS)
    return SourceVerdict(VERDICT_STALE)


def build_excerpt(text: str, spans: list[tuple[int, int]], *, limit: int = EXCERPT_LIMIT) -> str:
    """Фрагмент для модели: новый текст (если известен) либо начало источника."""
    text = text or ""
    if not spans:
        return text[:limit]
    parts = [text[start:end].strip() for start, end in spans]
    joined = " […] ".join(p for p in parts if p).strip()
    if not joined:
        return text[:limit]
    if len(joined) > limit:
        joined = joined[: limit - 1].rstrip() + "…"
    return joined


def evaluate_package(
    items: list[dict],
    *,
    state: NoveltyState,
    read_text: Callable[[str], str],
    stats_free: bool,
) -> PackageVerdict:
    """Фильтр change-пакета: что идёт в публикацию и что отброшено.

    stats_free — счётчик в этом месяце ещё не выходил: тогда один элемент-счётчик
    проходит, а из остальных элементов фразы-счётчики вырезаются.
    """
    res = PackageVerdict()
    for it in items:
        if not isinstance(it, dict):
            continue
        source_id = str(it.get("source_id") or "").strip()
        source_title = str(it.get("source_title") or source_id or "источник").strip()
        key = source_id or str(it.get("article_id") or "").strip() or source_title
        text = read_text(str(it.get("article_path") or ""))
        verdict = evaluate_text(text, state.prev.get(key))
        res.verdicts[key] = verdict.verdict
        if text:
            res.texts[key] = text

        if verdict.verdict == VERDICT_STALE:
            res.dropped.append({"source_id": key, "source_title": source_title, "reason": REASON_NO_NEW_INFO})
            continue
        if verdict.verdict == VERDICT_STATS:
            if res.stats_released or not stats_free:
                res.dropped.append({"source_id": key, "source_title": source_title, "reason": REASON_STATS_COUNTER})
                continue
            res.stats_released = True

        fresh = dict(it)
        if text:
            excerpt = build_excerpt(text, verdict.spans)
            if not stats_free:
                excerpt = strip_counter_phrases(excerpt)
            fresh["excerpt"] = excerpt
        res.fresh.append(fresh)
    return res


def _remember(text: str, now: datetime) -> dict[str, Any]:
    tokens = _tokens(text)
    return {"m": _shingles(tokens, masked=True), "r": _shingles(tokens, masked=False), "ts": now.replace(microsecond=0).isoformat()}


def _parse_ts(ts: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(ts or "").replace("Z", "+00:00"))
    except Exception:  # noqa: BLE001
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def commit_package(res: PackageVerdict, state: NoveltyState, *, now: datetime | None = None) -> None:
    """Запомнить текущие версии источников пакета — в следующий раз сравниваем с ними."""
    now = now or datetime.now(timezone.utc)
    for key, text in res.texts.items():
        state.prev[key] = _remember(text, now)
    cutoff = now - timedelta(days=STATE_TTL_DAYS)
    for key in [k for k, v in state.prev.items() if (dt := _parse_ts(v.get("ts"))) is not None and dt < cutoff]:
        del state.prev[key]
