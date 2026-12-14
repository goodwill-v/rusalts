"""Новизна источников автоконтента (Шеф 14.12, задача «схожие новости»).

Проверяется на текстах, устроенных как реальные «мониторинговые» статьи парсера:
RSS-лента (статьи через «Читать далее ]]>» с меткой времени ленты) и главная
страница портала Роскомнадзора со счётчиком реестра.
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.source_novelty import (
    PackageVerdict,
    VERDICT_NEW,
    VERDICT_STALE,
    VERDICT_STATS,
    NoveltyState,
    build_excerpt,
    commit_package,
    evaluate_package,
    evaluate_text,
    load_novelty_state,
    save_novelty_state,
)
from app import config

NOW = datetime(2026, 12, 16, 5, 0, tzinfo=timezone.utc)

ART1 = "Perplexity запустила многопользовательский режим для автономных агентов Teammates в общем рабочем пространстве"
ART2 = "Российские разработчики собрали открытый детектор подделок документов и проверили его на страховщиках"
ART3 = "В МАКС появилась отправка голосовых сообщений с автоматической расшифровкой для рабочих чатов"
ART4 = "Суд обязал сервис доставки удалить биометрические шаблоны клиентов после отзыва согласия"


def _feed(*articles: str, stamp: str = "Mon, 14 Dec 2026 05:03:46 GMT") -> str:
    return f"Habr https://habr.com/ru/ ru editor@habr.com habr.com {stamp} " + " ".join(f"{a} Читать далее ]]>" for a in articles)


RKN = (
    "Главная О уполномоченном органе Реестр нарушителей Реестр операторов --> Поиск по реестру "
    "В настоящее время в реестре содержится информация о 2 681 661 операторах персональных данных > "
    "Расширенный поиск Обращения граждан Информация о порядке подачи и рассмотрения жалоб граждан"
)


def _seen(text: str) -> dict:
    state = NoveltyState()
    commit_package(PackageVerdict(texts={"s": text}), state, now=NOW)
    return state.prev["s"]


# --- вердикты по одному источнику -------------------------------------------


def test_first_sighting_is_new_without_span() -> None:
    v = evaluate_text(_feed(ART1, ART2), None)
    assert v.verdict == VERDICT_NEW
    assert v.spans == []  # прошлого нет — модель получает начало источника
    assert build_excerpt(_feed(ART1, ART2), v.spans).startswith("Habr https://habr.com")


def test_unchanged_text_is_stale() -> None:
    text = _feed(ART1, ART2)
    assert evaluate_text(text, _seen(text)).verdict == VERDICT_STALE


def test_new_article_is_new_and_span_points_to_it() -> None:
    yesterday = _feed(ART2, ART3, stamp="Sun, 13 Dec 2026 05:03:41 GMT")
    today = _feed(ART1, ART2, ART3)
    v = evaluate_text(today, _seen(yesterday))
    assert v.verdict == VERDICT_NEW
    excerpt = build_excerpt(today, v.spans)
    assert ART1 in excerpt
    assert ART2 not in excerpt  # вчерашняя статья модели не показывается
    assert len(excerpt) <= 900


def test_shrunken_feed_is_stale() -> None:
    yesterday = _feed(ART1, ART2, ART3)
    assert evaluate_text(_feed(ART2, ART3), _seen(yesterday)).verdict == VERDICT_STALE


def test_reordering_is_stale() -> None:
    assert evaluate_text(_feed(ART2, ART1), _seen(_feed(ART1, ART2))).verdict == VERDICT_STALE


def test_small_insertion_is_stale_but_new_sentence_is_new() -> None:
    text = _feed(ART1, ART2)
    seen = _seen(text)
    assert evaluate_text(text.replace("Habr", "Habr очень важно", 1), seen).verdict == VERDICT_STALE
    addition = "Суд впервые оштрафовал оператора за утечку персональных данных клиентов интернет-магазина"
    assert evaluate_text(text.replace(ART1, addition + " " + ART1), seen).verdict == VERDICT_NEW


def test_feed_timestamp_change_is_not_news() -> None:
    yesterday = _feed(ART1, ART2, stamp="Sun, 13 Dec 2026 05:03:41 GMT")
    today = _feed(ART1, ART2, stamp="Mon, 14 Dec 2026 05:03:46 GMT")
    assert evaluate_text(today, _seen(yesterday)).verdict == VERDICT_STALE
    # тот же день недели — ушли только часы и минуты: все восемь шинглов метки новые
    later = _feed(ART1, ART2, stamp="Mon, 14 Dec 2026 09:10:02 GMT")
    assert evaluate_text(later, _seen(today)).verdict == VERDICT_STALE


def test_registry_counter_change_is_stats() -> None:
    seen = _seen(RKN)
    assert evaluate_text(RKN, seen).verdict == VERDICT_STALE
    newer = RKN.replace("2 681 661", "2 690 004")
    assert evaluate_text(newer, seen).verdict == VERDICT_STATS
    # счётчик и настоящая новость — идёт как новость
    with_news = newer.replace("Обращения граждан", "Обращения граждан Опубликован приказ о порядке подачи обращений в электронной форме")
    assert evaluate_text(with_news, seen).verdict == VERDICT_NEW


def test_short_text_without_change_is_stale() -> None:
    seen = _seen("Новая версия 2.45")
    assert evaluate_text("Новая версия 2.45", seen).verdict == VERDICT_STALE


# --- состояние ---------------------------------------------------------------


def test_state_roundtrip_and_ttl(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    state = NoveltyState()
    commit_package(PackageVerdict(texts={"a": _feed(ART1), "b": RKN}), state, now=NOW)
    save_novelty_state(state)
    loaded = load_novelty_state()
    assert set(loaded.prev) == {"a", "b"}
    assert loaded.prev["b"]["m"] == state.prev["b"]["m"]
    assert loaded.prev["b"]["r"] == state.prev["b"]["r"]
    assert evaluate_text(RKN.replace("2 681 661", "2 690 004"), loaded.prev["b"]).verdict == VERDICT_STATS

    # источники старше 90 дней забываются
    commit_package(PackageVerdict(), state, now=datetime(2027, 5, 1, tzinfo=timezone.utc))
    assert state.prev == {}


def test_missing_or_broken_state_is_empty(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    assert load_novelty_state().prev == {}
    path = tmp_path / "content" / "source_novelty_state.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")
    assert load_novelty_state().prev == {}


# --- пакет -------------------------------------------------------------------


def _items(tmp_path: Path, texts: dict[str, str]) -> list[dict]:
    items = []
    for i, (source_id, text) in enumerate(texts.items()):
        p = tmp_path / f"art{i}.md"
        p.write_text(f"---\nid: src-{i}\n---\n\nИсточник\n\nИзвлечённый текст (автоматически):\n{text}\n", encoding="utf-8")
        items.append({"source_id": source_id, "source_title": f"Источник {source_id}", "article_path": str(p), "source_url": f"https://{source_id}"})
    return items


def test_package_passes_everything_on_first_run(tmp_path) -> None:
    items = _items(tmp_path, {"pd.rkn.gov.ru": RKN, "habr-ai-rss": _feed(ART1)})
    pkg = evaluate_package(items, state=NoveltyState(), read_text=lambda p: Path(p).read_text(encoding="utf-8").split("автоматически):", 1)[1], stats_free=False)
    assert [it["source_id"] for it in pkg.fresh] == ["pd.rkn.gov.ru", "habr-ai-rss"]
    assert pkg.dropped == []
    assert pkg.stats_released is False
    # месяц счётчика занят — фраза-счётчик вырезана из того, что увидит модель
    rkn = pkg.fresh[0]["excerpt"]
    assert "2 681 661" not in rkn and "Расширенный поиск" in rkn


def test_package_drops_stale_and_applies_counter_month(tmp_path) -> None:
    read = lambda p: " ".join(Path(p).read_text(encoding="utf-8").split("автоматически):", 1)[1].split())
    feed = _feed(ART1)
    rkn_new = RKN.replace("2 681 661", "2 690 004")
    items = _items(tmp_path, {"habr-ai-rss": feed, "pd.rkn.gov.ru": rkn_new, "pravo.gov.ru": RKN.replace("2 681 661", "2 690 100")})
    state = NoveltyState()
    commit_package(PackageVerdict(texts={"habr-ai-rss": feed, "pd.rkn.gov.ru": RKN, "pravo.gov.ru": RKN}), state, now=NOW)

    locked = evaluate_package(items, state=state, read_text=read, stats_free=False)
    assert locked.fresh == []
    assert [(d["source_id"], d["reason"]) for d in locked.dropped] == [
        ("habr-ai-rss", "no_new_info"),
        ("pd.rkn.gov.ru", "stats_counter"),
        ("pravo.gov.ru", "stats_counter"),
    ]

    free = evaluate_package(items, state=state, read_text=read, stats_free=True)
    # месяц свободен: один счётчик проходит, второй — нет; счётчик модель видит целиком
    assert [it["source_id"] for it in free.fresh] == ["pd.rkn.gov.ru"]
    assert free.stats_released is True
    assert "2 690 004" in free.fresh[0]["excerpt"]
    assert [d["source_id"] for d in free.dropped] == ["habr-ai-rss", "pravo.gov.ru"]


def test_package_gives_model_only_new_fragment(tmp_path) -> None:
    read = lambda p: " ".join(Path(p).read_text(encoding="utf-8").split("автоматически):", 1)[1].split())
    items = _items(tmp_path, {"habr-ai-rss": _feed(ART1, ART2)})
    state = NoveltyState()
    commit_package(PackageVerdict(texts={"habr-ai-rss": _feed(ART2)}), state, now=NOW)
    pkg = evaluate_package(items, state=state, read_text=read, stats_free=False)
    assert pkg.verdicts == {"habr-ai-rss": VERDICT_NEW}
    assert ART1 in pkg.fresh[0]["excerpt"]
    assert ART2 not in pkg.fresh[0]["excerpt"]


def test_package_item_without_article_file_passes_as_before() -> None:
    items = [{"source_id": "x", "source_title": "X", "article_path": "/nonexistent/a.md"}]
    pkg = evaluate_package(items, state=NoveltyState(), read_text=lambda p: "", stats_free=False)
    assert len(pkg.fresh) == 1 and "excerpt" not in pkg.fresh[0]
    assert pkg.texts == {}
