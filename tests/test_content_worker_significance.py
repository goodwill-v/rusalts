"""Живой путь автоконтента: change-пакет → публикация (Шеф 14.12, «схожие новости»).

Сеть не нужна: генерация подменяется мокой, каталоги — tmp_path.
Проверяем, что в публикацию попадает только новое, счётчик выходит раз в месяц,
а пустой прогон зажигает в админке «значимая информация не найдена».
Оценка практической пользы здесь всегда пропускает элементы: она проверяется
в test_content_worker_value.py.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import config
from app.news_dedup import DigestState, load_digest_state, save_digest_state
from app.news_value import ValueResult
from app.source_novelty import load_novelty_state
from app.workers import content_worker as cw

CUR_MONTH = datetime.now(timezone.utc).strftime("%Y-%m")
TITLE_OK = "В МАКС появилась отправка голосовых сообщений с расшифровкой для рабочих чатов."
TITLE_COUNTER = "Реестр операторов персональных данных добрался до 2 690 004 организации — плюс 2 726 записей"

ART_OLD = "Perplexity запустила многопользовательский режим для автономных агентов Teammates в рабочем пространстве"
ART_NEW = "Российские разработчики собрали открытый детектор подделок документов и проверили его на страховщиках"
RKN = (
    "Главная О уполномоченном органе Реестр операторов --> Поиск по реестру "
    "В настоящее время в реестре содержится информация о 2 681 661 операторах персональных данных > "
    "Расширенный поиск Обращения граждан Информация о порядке подачи и рассмотрения жалоб граждан"
)


class FakeModel:
    """Подмена генерации: выдаёт заголовки по очереди, запоминает, что ей показали."""

    def __init__(self, titles: list[str] | None = None) -> None:
        self.titles = list(titles or [])
        self.calls: list[tuple[list[str], list[str], list[str]]] = []

    async def __call__(self, *, change_package_path: str, items: list[dict], extra_rules: list[str] | None = None):
        self.calls.append(([it["source_id"] for it in items], [it.get("excerpt", "") for it in items], list(extra_rules or [])))
        title = self.titles.pop(0) if self.titles else TITLE_OK
        return title, "Текст сайта для проверки.", "Текст ВК для проверки.", ["https://example.ru"], "fake-model"


def _write_article(path: Path, text: str) -> None:
    path.write_text(f"---\nid: src-test\n---\n\nИсточник\n\nИзвлечённый текст (автоматически):\n{text}\n", encoding="utf-8")


def _item(source_id: str, path: Path) -> dict:
    return {
        "source_id": source_id,
        "source_title": f"Источник {source_id}",
        "article_path": str(path),
        "source_url": f"https://{source_id}",
        "summary": f"{source_id}: мониторинг",
        "classification": "legal.regulatory",
    }


def _run(items: list[dict]) -> None:
    asyncio.run(cw.handle_content_from_change_package(payload={"change_package_path": "/tmp/x/change_package.json", "items": items}))


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "CONTENT_ITEMS_DIR", tmp_path / "content" / "items")
    monkeypatch.setattr(config, "CONTENT_SEQ_PATH", tmp_path / "content" / "seq.txt")
    monkeypatch.setattr(config, "CONTENT_PUBLISHED_SITE_INDEX_PATH", tmp_path / "content" / "published" / "site" / "index.json")
    monkeypatch.setattr(config, "CONTENT_APPROVAL_MODE", "web")
    Path(config.CONTENT_ITEMS_DIR).mkdir(parents=True)

    async def value_pass_all(items: list[dict], **kwargs) -> ValueResult:
        return ValueResult(passed=[dict(it) for it in items])

    monkeypatch.setattr(cw, "filter_by_reader_value", value_pass_all)
    return tmp_path


def _titles() -> list[str]:
    return [it.title for it in cw.list_items()]


def _notice() -> str:
    return load_digest_state().last_no_info_utc


def test_first_run_creates_publication_and_remembers_sources(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    feed, rkn = env / "feed.md", env / "rkn.md"
    _write_article(feed, f"Лента {ART_OLD} Читать далее")
    _write_article(rkn, RKN)
    model = FakeModel()
    monkeypatch.setattr(cw, "_generate_texts", model)
    items = [_item("habr-ai-rss", feed), _item("pd.rkn.gov.ru", rkn)]
    save_digest_state(DigestState(last_no_info_utc="2026-12-14T05:04:00+00:00"))

    _run(items)

    assert _titles() == [TITLE_OK]
    assert set(load_novelty_state().prev) == {"habr-ai-rss", "pd.rkn.gov.ru"}
    assert _notice() == ""  # публикация вышла — окно в админке гаснет


def test_unchanged_sources_make_no_publication_and_light_the_notice(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    feed = env / "feed.md"
    _write_article(feed, f"Лента {ART_OLD} Читать далее")
    model = FakeModel()
    monkeypatch.setattr(cw, "_generate_texts", model)
    items = [_item("habr-ai-rss", feed)]

    _run(items)
    assert len(_titles()) == 1
    _run(items)  # лента та же, только метка времени ушла вперёд
    _write_article(feed, f"Лента (обновлено) {ART_OLD} Читать далее")
    _run(items)

    assert len(model.calls) == 1  # модель не беспокоили
    assert len(_titles()) == 1
    assert _notice() != ""


def test_only_new_source_is_shown_to_model(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    feed, rkn = env / "feed.md", env / "rkn.md"
    _write_article(feed, f"Лента {ART_OLD} Читать далее")
    _write_article(rkn, RKN)
    model = FakeModel()
    monkeypatch.setattr(cw, "_generate_texts", model)
    items = [_item("habr-ai-rss", feed), _item("pd.rkn.gov.ru", rkn)]
    _run(items)

    _write_article(feed, f"Лента {ART_NEW} Читать далее {ART_OLD} Читать далее")
    _run(items)

    assert model.calls[-1][0] == ["habr-ai-rss"]  # портал без изменений не показываем
    assert ART_NEW in model.calls[-1][1][0]
    assert ART_OLD not in model.calls[-1][1][0]  # вчерашняя статья — только хвост контекста


def test_counter_goes_out_once_a_month(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rkn = env / "rkn.md"
    _write_article(rkn, RKN)
    model = FakeModel()
    monkeypatch.setattr(cw, "_generate_texts", model)
    items = [_item("pd.rkn.gov.ru", rkn)]
    _run(items)  # первое знакомство с источником

    _write_article(rkn, RKN.replace("2 681 661", "2 690 004"))
    _run(items)  # месяц свободен — счётчик выходит
    assert load_digest_state().stats_last_month == CUR_MONTH
    assert "2 690 004" in model.calls[-1][1][0]
    calls_after_release = len(model.calls)
    assert len(_titles()) == 2

    _write_article(rkn, RKN.replace("2 681 661", "2 701 377"))
    _run(items)  # месяц занят — публикации нет
    assert len(model.calls) == calls_after_release
    assert len(_titles()) == 2
    assert _notice() != ""


def test_counter_month_is_taken_from_existing_publications(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rkn = env / "rkn.md"
    _write_article(rkn, RKN)
    model = FakeModel()
    monkeypatch.setattr(cw, "_generate_texts", model)
    items = [_item("pd.rkn.gov.ru", rkn)]
    _run(items)

    # как на проде: счётчик уже выходил, состояния фильтра ещё нет
    cw.save_item(
        cw.ContentItem(
            publication_id="00264",
            created_at_utc=datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            status="approved",
            title="Реестр операторов персональных данных добрался до 2 681 661 организации — плюс 2 726 записей",
            site_text="Текст",
            vk_text="Текст",
            internal_note="",
            sources=["https://pd.rkn.gov.ru"],
        )
    )
    save_digest_state(DigestState())

    _write_article(rkn, RKN.replace("2 681 661", "2 690 004"))
    _run(items)

    assert len(model.calls) == 1
    assert "00265" not in [it.publication_id for it in cw.list_items()]


def test_counter_phrase_is_cut_when_month_is_locked(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rkn = env / "rkn.md"
    _write_article(rkn, RKN.replace("Обращения граждан", "Обращения граждан Опубликован приказ о порядке подачи обращений в электронной форме"))
    model = FakeModel()
    monkeypatch.setattr(cw, "_generate_texts", model)
    save_digest_state(DigestState(stats_last_month=CUR_MONTH))

    _run([_item("pd.rkn.gov.ru", rkn)])

    assert len(_titles()) == 1
    assert "2 681 661" not in model.calls[0][1][0]
    assert "Опубликован приказ" in model.calls[0][1][0]


def test_counter_headline_is_blocked_when_month_is_locked(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rkn = env / "rkn.md"
    _write_article(rkn, RKN.replace("Обращения граждан", "Обращения граждан Опубликован приказ о порядке подачи обращений"))
    model = FakeModel([TITLE_COUNTER, TITLE_COUNTER])
    monkeypatch.setattr(cw, "_generate_texts", model)
    save_digest_state(DigestState(stats_last_month=CUR_MONTH))

    _run([_item("pd.rkn.gov.ru", rkn)])

    assert len(model.calls) == 2  # одна перегенерация с явным запретом
    assert any("ЗАПРЕТ" in rule for rule in model.calls[1][2])
    assert cw.list_items() == []
    assert _notice() != ""


def test_blocked_headline_then_normal_one_is_published(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rkn = env / "rkn.md"
    _write_article(rkn, RKN.replace("Обращения граждан", "Обращения граждан Опубликован приказ о порядке подачи обращений"))
    model = FakeModel([TITLE_COUNTER, TITLE_OK])
    monkeypatch.setattr(cw, "_generate_texts", model)
    save_digest_state(DigestState(stats_last_month=CUR_MONTH))

    _run([_item("pd.rkn.gov.ru", rkn)])

    assert _titles() == [TITLE_OK]
    assert _notice() == ""


def test_similar_headline_is_regenerated_but_never_dropped(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rkn = env / "rkn.md"
    _write_article(rkn, RKN.replace("Обращения граждан", "Обращения граждан Опубликован приказ о порядке подачи обращений"))
    similar = "Госдума приняла закон о штрафах за утечки персональных данных"
    model = FakeModel([similar, similar])
    monkeypatch.setattr(cw, "_generate_texts", model)
    # недавно выходило про то же, но иначе сформулированное
    monkeypatch.setattr(cw, "_recent_titles", lambda *, limit=20: ["Штрафы за утечки персональных данных: Госдума приняла закон"])

    _run([_item("pd.rkn.gov.ru", rkn)])

    assert len(model.calls) == 2  # одна перегенерация с запретом повтора
    assert any("ЗАПРЕТ" in rule for rule in model.calls[1][2])
    assert _titles() == [similar]  # новость в источнике новая — не теряем
    assert _notice() == ""


def test_counter_headline_is_allowed_when_month_is_free(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rkn = env / "rkn.md"
    _write_article(rkn, RKN)
    model = FakeModel([TITLE_COUNTER, TITLE_COUNTER])
    monkeypatch.setattr(cw, "_generate_texts", model)

    _run([_item("pd.rkn.gov.ru", rkn)])

    assert _titles() == [TITLE_COUNTER]
    assert len(model.calls) == 1
    assert load_digest_state().stats_last_month == CUR_MONTH


def test_empty_package_makes_no_publication(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    model = FakeModel()
    monkeypatch.setattr(cw, "_generate_texts", model)

    _run([])

    assert model.calls == []
    assert cw.list_items() == []
    assert _notice() != ""


def test_model_failure_still_creates_draft_for_new_items(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    feed = env / "feed.md"
    _write_article(feed, f"Лента {ART_OLD} Читать далее")

    async def failing(**kwargs):
        raise cw.RouterAIError("RouterAI unavailable")

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(cw, "_generate_texts", failing)
    monkeypatch.setattr(cw.asyncio, "sleep", no_sleep)  # паузы между попытками не ждём
    _run([_item("habr-ai-rss", feed)])

    items = cw.list_items()
    assert len(items) == 1 and items[0].status == "needs_edit"
    assert ART_OLD in items[0].site_text
