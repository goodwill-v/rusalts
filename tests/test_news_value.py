"""Оценка практической пользы новости для читателя (Шеф 14.12, «мизерный смысл»).

Сеть не нужна: вызов модели подменяется. Проверяем разбор ответа, границу
оценки, переспрос пропущенного и поведение при сбое модели.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import config, news_value as nv
from app.routerai import RouterAIError, RouterAIUsage


class FakeChat:
    """Подмена вызова модели: ответы по очереди, запоминает, что ей отправили."""

    def __init__(self, replies: list) -> None:
        self.replies = list(replies)
        self.calls: list[dict] = []

    async def __call__(self, *, base_url: str, api_key: str, model: str, messages: list[dict], timeout_s: float):
        self.calls.append({"model": model, "messages": messages, "timeout_s": timeout_s})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply, RouterAIUsage(input_tokens=100, output_tokens=20, cost_usd=0.004, model=model), {}


def _sent(chat: FakeChat, call: int = -1) -> list[dict]:
    return json.loads(chat.calls[call]["messages"][1]["content"])


def _items(n: int) -> list[dict]:
    return [
        {"source_id": f"src-{i}", "source_title": f"Источник {i}", "excerpt": f"Текст элемента {i}", "article_path": "/x/a.md"}
        for i in range(n)
    ]


async def _no_sleep(_seconds: float) -> None:
    return None


def _run_filter(items, chat, **kwargs) -> nv.ValueResult:
    return asyncio.run(nv.filter_by_reader_value(items, chat=chat, model="fake/cheap", **kwargs))


def test_plain_array_is_parsed() -> None:
    got = nv.parse_scores('[{"id": 0, "score": 3, "why": "срок и штраф"}, {"id": 2, "score": "1", "why": "повод"}]')

    assert got == {0: nv.ValueScore(3, "срок и штраф"), 2: nv.ValueScore(1, "повод")}


def test_fenced_array_with_text_around_is_parsed() -> None:
    text = 'Вот оценки:\n```json\n[{"id": 1, "score": 2, "why": "новая функция"}]\n```\nКонец.'

    assert list(nv.parse_scores(text)) == [1]


def test_object_answer_is_parsed() -> None:
    wrapped = '{"оценки": [{"id": 0, "score": 2, "why": "риск"}]}'
    single = '{"id": 0, "score": 0, "why": "счётчик"}'

    assert list(nv.parse_scores(wrapped)) == [0]
    assert list(nv.parse_scores(single)) == [0]


def test_invalid_rows_are_skipped() -> None:
    text = (
        '[{"id": 0, "score": "2 балла"}, {"id": 1, "score": 7}, {"score": 2}, '
        '{"id": "a", "score": 2}, {"id": 4, "score": true}, {"id": 5, "score": 2.0}, "строка", 7]'
    )

    assert list(nv.parse_scores(text)) == [5]
    assert nv.parse_scores("модель передумала") == {}


def test_only_useful_items_pass() -> None:
    chat = FakeChat(['[{"id": 0, "score": 0, "why": "счётчик репозиториев"}, {"id": 1, "score": 2, "why": "новая функция"}, {"id": 2, "score": 3, "why": "штрафы и срок"}]'])

    res = _run_filter(_items(3), chat)

    assert [it["source_id"] for it in res.passed] == ["src-1", "src-2"]
    assert [it["reader_value"] for it in res.passed] == ["новая функция", "штрафы и срок"]
    assert res.dropped == [
        {"source_id": "src-0", "source_title": "Источник 0", "reason": nv.REASON_LOW_VALUE, "score": 0, "why": "счётчик репозиториев"}
    ]
    assert res.error == ""


def test_score_one_fails_and_two_passes() -> None:
    chat = FakeChat(['[{"id": 0, "score": 1, "why": "повод"}, {"id": 1, "score": 2, "why": "требование"}]'])

    res = _run_filter(_items(2), chat)

    assert [it["source_id"] for it in res.passed] == ["src-1"]
    assert [d["score"] for d in res.dropped] == [1]


def test_passed_items_are_copies_and_keep_excerpt() -> None:
    items = _items(1)
    chat = FakeChat(['[{"id": 0, "score": 3, "why": "инструкция"}]'])

    res = _run_filter(items, chat)

    assert "reader_value" not in items[0]  # исходный элемент не меняется
    assert res.passed[0]["excerpt"] == "Текст элемента 0"


def test_missing_ids_are_asked_again() -> None:
    chat = FakeChat(['[{"id": 0, "score": 3, "why": "инструкция"}]', '[{"id": 1, "score": 0, "why": "меморандум"}]'])

    res = _run_filter(_items(2), chat, retry_sleep=_no_sleep)

    assert len(chat.calls) == 2
    assert [e["id"] for e in _sent(chat)] == [1]  # переспрашиваем только пропущенное
    assert [it["source_id"] for it in res.passed] == ["src-0"]
    assert [d["reason"] for d in res.dropped] == [nv.REASON_LOW_VALUE]
    assert res.error == ""


def test_item_left_unscored_is_dropped() -> None:
    chat = FakeChat(['[{"id": 0, "score": 2, "why": "риск"}]', '[{"id": 0, "score": 2, "why": "риск"}]'])

    res = _run_filter(_items(2), chat, retry_sleep=_no_sleep)

    assert len(chat.calls) == nv.ATTEMPTS
    assert [it["source_id"] for it in res.passed] == ["src-0"]
    assert res.dropped == [{"source_id": "src-1", "source_title": "Источник 1", "reason": nv.REASON_UNSCORED}]
    assert res.error == ""


def test_unparseable_answer_counts_as_failure() -> None:
    chat = FakeChat(["не JSON", '[{"id": 0, "score": 3, "why": "инструкция"}]'])

    res = _run_filter(_items(1), chat, retry_sleep=_no_sleep)

    assert [it["source_id"] for it in res.passed] == ["src-0"]
    assert res.error == ""


def test_model_failure_opens_the_filter() -> None:
    chat = FakeChat([RouterAIError("RouterAI HTTP 503"), RouterAIError("RouterAI request failed")])
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    res = _run_filter(_items(2), chat, retry_sleep=sleep)

    assert [it["source_id"] for it in res.passed] == ["src-0", "src-1"]  # работаем, как до фильтра
    assert res.dropped == [] and "RouterAI HTTP 503" not in res.error
    assert res.error.startswith("RouterAIError: RouterAI request failed")
    assert len(chat.calls) == nv.ATTEMPTS and sleeps == [1.0]


def test_failure_then_success_filters_normally() -> None:
    chat = FakeChat([RouterAIError("timeout"), '[{"id": 0, "score": 0, "why": "счётчик"}, {"id": 1, "score": 3, "why": "срок"}]'])

    res = _run_filter(_items(2), chat, retry_sleep=_no_sleep)

    assert res.error == ""
    assert [it["source_id"] for it in res.passed] == ["src-1"]


def test_partial_answer_then_failure_opens_the_filter() -> None:
    chat = FakeChat(['[{"id": 0, "score": 0, "why": "счётчик"}]', RouterAIError("timeout")])

    res = _run_filter(_items(2), chat, retry_sleep=_no_sleep)

    assert res.error != ""  # оценки неполные — отбор не делаем
    assert [it["source_id"] for it in res.passed] == ["src-0", "src-1"]


def test_empty_items_do_not_call_the_model() -> None:
    chat = FakeChat([])

    res = _run_filter([], chat)

    assert res == nv.ValueResult(model="fake/cheap")
    assert chat.calls == []


def test_scorer_gets_title_and_text_only() -> None:
    items = _items(1)
    items[0]["excerpt"] = "Слово " * 400 + " хвост за пределом"
    chat = FakeChat(['[{"id": 0, "score": 2, "why": "риск"}]'])

    _run_filter(items, chat)

    (sent,) = _sent(chat)
    assert set(sent) == {"id", "title", "text"}
    assert sent["id"] == 0 and sent["title"] == "Источник 0"
    assert len(sent["text"]) == nv.TEXT_CHARS and "хвост за пределом" not in sent["text"]
    assert chat.calls[0]["model"] == "fake/cheap" and chat.calls[0]["timeout_s"] == nv.TIMEOUT_S
    assert "Оцени практическую пользу" in chat.calls[0]["messages"][0]["content"]


def test_summary_is_used_when_there_is_no_excerpt() -> None:
    chat = FakeChat(['[{"id": 0, "score": 2, "why": "риск"}]'])

    _run_filter([{"source_id": "s", "summary": "Коротко:   новая\nфункция"}], chat)

    (sent,) = _sent(chat)
    assert sent["text"] == "Коротко: новая функция"


def test_links_are_removed_from_scorer_text() -> None:
    chat = FakeChat(['[{"id": 0, "score": 2, "why": "риск"}]'])
    excerpt = "Налоговые изменения 2027 года: как пересчитать модель. https://klerk.ru/a/123/?utm_source=rss Следующая запись."

    _run_filter([{"source_id": "s", "excerpt": excerpt}], chat)

    (sent,) = _sent(chat)
    assert sent["text"] == "Налоговые изменения 2027 года: как пересчитать модель. Следующая запись."


def test_usage_is_reported_for_each_attempt() -> None:
    chat = FakeChat(['[{"id": 0, "score": 2, "why": "риск"}]'])
    seen: list[tuple[float, int]] = []

    _run_filter(_items(1), chat, on_usage=lambda usage, attempt: seen.append((usage.cost_usd, attempt)))

    assert seen == [(0.004, 1)]


def test_default_model_is_the_cheap_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "ROUTERAI_CHEAP_MODEL", "vendor/cheap-test")
    captured: dict = {}

    async def chat(**kwargs):
        captured["model"] = kwargs["model"]
        return '[{"id": 0, "score": 3, "why": "ok"}]', RouterAIUsage(), {}

    asyncio.run(nv.filter_by_reader_value(_items(1), chat=chat))

    assert captured["model"] == "vendor/cheap-test"
