"""Критерий практической пользы в живом пути автоконтента (Шеф 14.12, «мизерный смысл»).

Элемент без пользы для читателя не должен доходить до модели-генератора.
Сеть не нужна: оценка и генерация подменяются, каталоги — tmp_path.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import config, news_value as nv
from app.news_dedup import DigestState, load_digest_state, save_digest_state
from app.routerai import RouterAIError, RouterAIUsage
from app.workers import content_worker as cw

TITLE_OK = "В МАКС появилась отправка голосовых сообщений с расшифровкой для рабочих чатов."
ART_OLD = "Perplexity запустила многопользовательский режим для автономных агентов Teammates в рабочем пространстве"
ART_NEW = "Российские разработчики собрали открытый детектор подделок документов и проверили его на страховщиках"
RKN = (
    "Главная О уполномоченном органе Реестр операторов --> Поиск по реестру "
    "В настоящее время в реестре содержится информация о 2 681 661 операторах персональных данных > "
    "Расширенный поиск Обращения граждан Информация о порядке подачи и рассмотрения жалоб граждан"
)


class FakeModel:
    """Подмена генерации: запоминает элементы, которые ей показали."""

    def __init__(self) -> None:
        self.calls: list[list[dict]] = []

    async def __call__(self, *, change_package_path: str, items: list[dict], extra_rules: list[str] | None = None):
        self.calls.append(items)
        return TITLE_OK, "Текст сайта для проверки.", "Текст ВК для проверки.", ["https://example.ru"], "fake-model"


class FakeScorer:
    """Подмена оценки пользы: ставит оценку по названию источника, помнит, что оценивал."""

    def __init__(self, scores: dict[str, int], *, fail: bool = False, skip: str = "") -> None:
        self.scores = scores
        self.fail = fail
        self.skip = skip  # этот источник модель «не замечает» в каждом ответе
        self.seen: list[list[dict]] = []
        self.assessed: list[str] = []

    async def __call__(self, *, base_url: str, api_key: str, model: str, messages: list[dict], timeout_s: float):
        entries = json.loads(messages[1]["content"])
        self.seen.append(entries)
        self.assessed.extend(e["title"] for e in entries)
        if self.fail:
            raise RouterAIError("RouterAI unavailable")
        rows = [
            {"id": e["id"], "score": next((sc for key, sc in self.scores.items() if key in e["title"]), 3), "why": "шаг и срок"}
            for e in entries
            if not self.skip or self.skip not in e["title"]
        ]
        return json.dumps(rows, ensure_ascii=False), RouterAIUsage(cost_usd=0.004, model=model), {}


def _write_article(path: Path, text: str) -> None:
    path.write_text(f"---\nid: src-test\n---\n\nИсточник\n\nИзвлечённый текст (автоматически):\n{text}\n", encoding="utf-8")


def _item(source_id: str, path: Path) -> dict:
    return {
        "source_id": source_id,
        "source_title": f"Источник {source_id}",
        "article_path": str(path),
        "source_url": f"https://{source_id}",
        "summary": f"{source_id}: мониторинг",
        "classification": "platform.update",
    }


def _run(items: list[dict]) -> None:
    asyncio.run(cw.handle_content_from_change_package(payload={"change_package_path": "/tmp/x/change_package.json", "items": items}))


async def _no_sleep(_seconds: float) -> None:
    return None


async def _value_pass_all(items: list[dict], **kwargs) -> nv.ValueResult:
    return nv.ValueResult(passed=[dict(it) for it in items])


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "CONTENT_ITEMS_DIR", tmp_path / "content" / "items")
    monkeypatch.setattr(config, "CONTENT_SEQ_PATH", tmp_path / "content" / "seq.txt")
    monkeypatch.setattr(config, "CONTENT_PUBLISHED_SITE_INDEX_PATH", tmp_path / "content" / "published" / "site" / "index.json")
    monkeypatch.setattr(config, "CONTENT_APPROVAL_MODE", "web")
    Path(config.CONTENT_ITEMS_DIR).mkdir(parents=True)
    return tmp_path


def _wire(monkeypatch: pytest.MonkeyPatch, scorer: FakeScorer) -> list[dict]:
    """Настоящий фильтр пользы с подменённой моделью; возвращает журнал событий."""
    events: list[dict] = []

    async def value(items: list[dict], *, on_usage=None) -> nv.ValueResult:
        return await nv.filter_by_reader_value(items, chat=scorer, model="fake/cheap", on_usage=on_usage, retry_sleep=_no_sleep)

    monkeypatch.setattr(cw, "filter_by_reader_value", value)
    monkeypatch.setattr(cw, "json_log", events.append)
    return events


def _typed(events: list[dict], kind: str) -> list[dict]:
    return [e for e in events if e.get("type") == kind]


def test_item_without_value_never_reaches_generator(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    feed, rkn = env / "feed.md", env / "rkn.md"
    _write_article(feed, f"Лента {ART_OLD} Читать далее")
    _write_article(rkn, RKN)
    model = FakeModel()
    monkeypatch.setattr(cw, "_generate_texts", model)
    events = _wire(monkeypatch, FakeScorer({"pd.rkn.gov.ru": 0}))
    items = [_item("habr-ai-rss", feed), _item("pd.rkn.gov.ru", rkn)]

    _run(items)

    assert [it["source_id"] for it in model.calls[-1]] == ["habr-ai-rss"]
    assert [it.title for it in cw.list_items()] == [TITLE_OK]
    (dropped,) = _typed(events, "content_value_dropped")
    assert dropped["dropped"] == [
        {"source_id": "pd.rkn.gov.ru", "source_title": "Источник pd.rkn.gov.ru", "reason": "low_value", "score": 0, "why": "шаг и срок"}
    ]
    assert load_digest_state().last_no_info_utc == ""


def test_score_one_is_mizer_too(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    feed = env / "feed.md"
    _write_article(feed, f"Лента {ART_OLD} Читать далее")
    model = FakeModel()
    monkeypatch.setattr(cw, "_generate_texts", model)
    events = _wire(monkeypatch, FakeScorer({"habr-ai-rss": 1}))

    _run([_item("habr-ai-rss", feed)])

    assert model.calls == [] and cw.list_items() == []
    assert _typed(events, "content_no_significant_info")[0]["low_value"] == 1


def test_reader_value_field_reaches_generator(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    feed = env / "feed.md"
    _write_article(feed, f"Лента {ART_OLD} Читать далее")
    model = FakeModel()
    monkeypatch.setattr(cw, "_generate_texts", model)
    _wire(monkeypatch, FakeScorer({}))

    _run([_item("habr-ai-rss", feed)])

    assert model.calls[-1][0]["reader_value"] == "шаг и срок"
    assert model.calls[-1][0]["excerpt"]  # фрагмент источника тоже на месте


def test_scorer_sees_the_new_fragment_only(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    feed = env / "feed.md"
    _write_article(feed, f"Лента {ART_OLD} Читать далее")
    model = FakeModel()
    monkeypatch.setattr(cw, "_generate_texts", model)
    scorer = FakeScorer({})
    _wire(monkeypatch, scorer)
    items = [_item("habr-ai-rss", feed)]
    _run(items)

    _write_article(feed, f"Лента {ART_NEW} Читать далее {ART_OLD} Читать далее")
    _run(items)

    (text,) = [e["text"] for e in scorer.seen[-1]]
    assert ART_NEW in text and ART_OLD not in text  # оценщик и генератор видят одно и то же


def test_low_value_sources_are_not_reassessed_on_next_run(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    feed, rkn = env / "feed.md", env / "rkn.md"
    _write_article(feed, f"Лента {ART_OLD} Читать далее")
    _write_article(rkn, RKN)
    model = FakeModel()
    monkeypatch.setattr(cw, "_generate_texts", model)
    scorer = FakeScorer({"habr-ai-rss": 0, "pd.rkn.gov.ru": 1})
    _wire(monkeypatch, scorer)
    items = [_item("habr-ai-rss", feed), _item("pd.rkn.gov.ru", rkn)]

    _run(items)
    assert model.calls == [] and cw.list_items() == []
    assert load_digest_state().last_no_info_utc != ""  # в админке — «значимая информация не найдена»

    _run(items)  # источники не изменились: статьи без пользы не оцениваем повторно
    assert len(scorer.seen) == 1
    assert set(scorer.assessed) == {"Источник habr-ai-rss", "Источник pd.rkn.gov.ru"}


def test_scorer_failure_keeps_previous_behaviour(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    feed, rkn = env / "feed.md", env / "rkn.md"
    _write_article(feed, f"Лента {ART_OLD} Читать далее")
    _write_article(rkn, RKN)
    model = FakeModel()
    monkeypatch.setattr(cw, "_generate_texts", model)
    events = _wire(monkeypatch, FakeScorer({"habr-ai-rss": 0, "pd.rkn.gov.ru": 0}, fail=True))

    _run([_item("habr-ai-rss", feed), _item("pd.rkn.gov.ru", rkn)])

    assert [it["source_id"] for it in model.calls[-1]] == ["habr-ai-rss", "pd.rkn.gov.ru"]  # как до фильтра
    assert [it.title for it in cw.list_items()] == [TITLE_OK]
    (failed,) = _typed(events, "content_value_failed")
    assert "RouterAI unavailable" in failed["error"]
    assert _typed(events, "content_value_dropped") == []
    assert "reader_value" not in model.calls[-1][0]


def test_monthly_counter_with_low_value_is_not_published(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rkn = env / "rkn.md"
    _write_article(rkn, RKN)
    model = FakeModel()
    monkeypatch.setattr(cw, "_generate_texts", model)
    scorer = FakeScorer({"pd.rkn.gov.ru": 0})
    _wire(monkeypatch, scorer)
    items = [_item("pd.rkn.gov.ru", rkn)]
    monkeypatch.setattr(cw, "filter_by_reader_value", _value_pass_all)  # первое знакомство: оценка не нужна
    _run(items)
    assert len(cw.list_items()) == 1
    events = _wire(monkeypatch, scorer)

    _write_article(rkn, RKN.replace("2 681 661", "2 690 004"))
    _run(items)  # изменилось только число, месяц свободен — новизна пустила, польза забраковала

    assert model.calls[1:] == [] and len(cw.list_items()) == 1  # генератор не беспокоен, публикация одна
    assert _typed(events, "content_value_dropped")[0]["dropped"][0]["score"] == 0
    assert load_digest_state().last_no_info_utc != ""


def test_unscored_item_is_not_published(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    feed, rkn = env / "feed.md", env / "rkn.md"
    _write_article(feed, f"Лента {ART_OLD} Читать далее")
    _write_article(rkn, RKN)
    model = FakeModel()
    monkeypatch.setattr(cw, "_generate_texts", model)
    events = _wire(monkeypatch, FakeScorer({}, skip="pd.rkn.gov.ru"))

    _run([_item("habr-ai-rss", feed), _item("pd.rkn.gov.ru", rkn)])

    assert [it["source_id"] for it in model.calls[-1]] == ["habr-ai-rss"]
    (dropped,) = _typed(events, "content_value_dropped")
    assert [(d["source_id"], d["reason"]) for d in dropped["dropped"]] == [("pd.rkn.gov.ru", "unscored")]


def test_cost_of_scoring_is_logged(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    feed = env / "feed.md"
    _write_article(feed, f"Лента {ART_OLD} Читать далее")
    monkeypatch.setattr(cw, "_generate_texts", FakeModel())
    events = _wire(monkeypatch, FakeScorer({}))

    _run([_item("habr-ai-rss", feed)])

    (usage,) = _typed(events, "routerai_usage")
    assert (usage["purpose"], usage["cost_usd"], usage["attempt"]) == ("content_reader_value", 0.004, 1)


def test_generation_prompt_demands_practical_value(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[dict]] = []

    async def chat(**kwargs):
        seen.append(kwargs["messages"])
        return json.dumps({"site_text_md": TITLE_OK + "\n\nТекст.", "vk_text": "Текст ВК.", "internal_note": ""}), RouterAIUsage(), {}

    monkeypatch.setattr(cw, "chat_completion", chat)

    asyncio.run(
        cw._generate_texts(
            change_package_path="/tmp/x/change_package.json",
            items=[{"source_id": "s", "excerpt": "Фрагмент", "reader_value": "шаг и срок", "source_url": "https://example.ru"}],
        )
    )

    system, user = seen[0][0]["content"], seen[0][1]["content"]
    assert "Дают читателю действие" in system
    assert "Практическая польза обязательна" in user
    assert "`reader_value`" in user and "шаг и срок" in user
