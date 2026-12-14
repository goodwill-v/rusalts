"""Парсер читает RSS/Atom-ленты как ленты, а не как HTML (Шеф 14.12, «добавь все сайты»).

Сеть не нужна: ответы подменяются, каталоги — tmp_path. Проверяем кодировку из
XML-декларации, заголовки в CDATA, обход фильтра шума для лент и список источников.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import config
from app.parser_agent import run as pr
from app.parser_agent.models import FetchResult, Source

ROOT = Path(__file__).resolve().parents[1]
NEW_SOURCES = [
    "itweek-rss",
    "habr-admin-rss",
    "sberpro-rss",
    "habr-develop-rss",
    "klerk-rss",
    "habr-management-rss",
    "tproger-rss",
    "cnews-rss",
    "garant-legal-rss",
    "selectel-rss",
]

RSS = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<rss version="2.0"><channel><title>Лента</title><pubDate>Mon, 14 Dec 2026 18:04:12 GMT</pubDate>'
    "<item><title><![CDATA[МФУ без железа: CUPS и свой драйвер]]></title>"
    "<link>https://habr.com/ru/articles/1120026/?utm_source=rss&amp;utm_medium=feed</link>"
    "<description><![CDATA[<p>В аудитории 20 студентов.</p>]]></description>"
    "<pubDate>Sun, 13 Dec 2026 10:40:57 GMT</pubDate></item>"
    "<item><title>Systemd-таймер: точен как часы</title><link>https://habr.com/ru/articles/1120001/</link>"
    "<description>Руководство по замене cron</description>"
    "<pubDate>Sat, 12 Dec 2026 08:00:00 GMT</pubDate></item>"
    "</channel></rss>"
)
ATOM = (
    '<feed xmlns="http://www.w3.org/2005/Atom"><title>Блог</title><updated>2026-12-14T10:57:05Z</updated>'
    "<entry><title>Платформа данных на минималках</title>"
    '<link rel="alternate" href="https://selectel.ru/blog/data-platform-6/"/>'
    "<summary>Разбираем пределы open-source Lakehouse.</summary>"
    "<published>2026-12-14T10:57:03Z</published></entry></feed>"
)
GARANT_CP1251 = (
    '<?xml version="1.0" encoding="windows-1251"?><rss><channel><item>'
    "<title>Правительство установило требования к доверенному ПО</title>"
    "<link>https://www.garant.ru/news/2340557/</link></item></channel></rss>"
).encode("cp1251")


class FakeResponse:
    def __init__(self, body: bytes, *, status: int = 200, content_type: str | None = None) -> None:
        self.content = body
        self.status_code = status
        self.url = "https://example.ru/feed"
        self.headers = {"content-type": content_type} if content_type else {}
        self.text = body.decode("utf-8", errors="replace")


class FakeClient:
    def __init__(self, responses: list[FakeResponse]) -> None:
        self.responses = list(responses)

    async def get(self, url: str, **kwargs) -> FakeResponse:
        return self.responses.pop(0)


def _source(source_id: str = "feed", category: str = "news", priority: str = "medium") -> Source:
    return Source(
        id=source_id,
        title=f"Лента {source_id}",
        url=f"https://example.ru/{source_id}",
        priority=priority,
        level=2,
        content_type="лента",
        frequency="ежедневно",
        status="активен",
        category=category,
    )


def _fetch(body: bytes, *, content_type: str | None = None, status: int = 200) -> FetchResult:
    client = FakeClient([FakeResponse(body, status=status, content_type=content_type)])
    return asyncio.run(pr._fetch(_source(), client=client))


def _rss(*titles: str) -> str:
    items = "".join(
        f"<item><title>{t}</title><link>https://example.ru/{i}</link>"
        f"<description>Описание записи: {t}. Практическое руководство с командами и примерами.</description>"
        f"<pubDate>Mon, 14 Dec 2026 0{i}:00:00 GMT</pubDate></item>"
        for i, t in enumerate(titles)
    )
    return f'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>Лента</title>{items}</channel></rss>'


# --- кодировка ----------------------------------------------------------------------


def test_encoding_is_taken_from_xml_declaration() -> None:
    text = pr._decode_feed(GARANT_CP1251, "application/xml")

    assert "Правительство установило требования к доверенному ПО" in text


def test_encoding_from_header_wins_over_declaration() -> None:
    body = '<?xml version="1.0" encoding="windows-1251"?><rss>Лента</rss>'.encode("utf-8")

    assert "Лента" in pr._decode_feed(body, "text/xml; charset=utf-8")


def test_unknown_encoding_falls_back_to_utf8() -> None:
    body = "<?xml version='1.0' encoding='no-such-8'?><rss>Лента</rss>".encode()

    assert pr._decode_feed(body, None).endswith("<rss>Лента</rss>")
    assert pr._decode_feed(b"\xef\xbb\xbf<rss/>", None) == "<rss/>"  # BOM не мешает разбору


# --- распознавание и разбор ленты ----------------------------------------------------


def test_feed_is_recognized_by_root_element() -> None:
    for ok in (b'<?xml version="1.0"?><rss version="2.0">', b"<feed>", b'<rdf:RDF xmlns:rdf="x">', b"\n <?xml?>\n<rss>"):
        assert pr._FEED_HEAD_RE.match(ok)
    for bad in (b"<html><body>", b'<?xml version="1.0"?><sitemapindex>', b"", b"<rssx>"):
        assert not pr._FEED_HEAD_RE.match(bad)


def test_feed_text_is_one_line_per_entry() -> None:
    text = pr._feed_to_text(RSS)

    assert text.split("\n") == [
        "[13.12.2026] МФУ без железа: CUPS и свой драйвер. В аудитории 20 студентов. https://habr.com/ru/articles/1120026",
        "[12.12.2026] Systemd-таймер: точен как часы. Руководство по замене cron https://habr.com/ru/articles/1120001",
    ]
    assert "18:04:12" not in text and "Лента" not in text  # дата сборки и название канала не входят


def test_atom_feed_is_parsed_too() -> None:
    assert pr._feed_to_text(ATOM) == (
        "[14.12.2026] Платформа данных на минималках. Разбираем пределы open-source Lakehouse. "
        "https://selectel.ru/blog/data-platform-6"
    )


def test_feed_text_is_bounded() -> None:
    many = pr._feed_to_text(_rss(*(f"Запись номер {i}" for i in range(60))))
    long_summary = " ".join(f"слово{i}" for i in range(400))
    one = pr._feed_to_text(f"<rss><channel><item><title>Тема</title><description>{long_summary}</description></item></channel></rss>")

    assert len(many.split("\n")) == pr.FEED_MAX_ITEMS == 30  # из 60 записей берём первые
    summary = one.removeprefix("Тема. ")
    assert len(summary) == pr.FEED_SUMMARY_CHARS and summary.endswith("…")


def test_broken_or_empty_feed_gives_no_text() -> None:
    assert pr._feed_to_text("<rss><channel><item><title>Без закрытия") == ""
    assert pr._feed_to_text("<rss><channel></channel></rss>") == ""


def test_links_inside_descriptions_are_removed() -> None:
    text = pr._feed_to_text(
        "<rss><channel><item><title>Python 3.15</title><link>https://tproger.ru/news/python-315/</link>"
        "<description>Что придётся переписать в коде на C. — Читать дальше « Python 3.15 » https://tproger.ru/news/python-315/</description>"
        "</item></channel></rss>"
    )

    assert text == "Python 3.15. Что придётся переписать в коде на C. — Читать дальше « Python 3.15 » https://tproger.ru/news/python-315"


def test_headline_is_bounded() -> None:
    long_line = "Тема. " + "Подробное описание записи. " * 30
    (line,) = pr._feed_to_text(f"<rss><channel><item><title>{long_line}</title></item></channel></rss>").split("\n")

    headline = pr._feed_headline(line)
    assert len(headline) == pr.FEED_HEADLINE_CHARS and headline.endswith("…")


def test_headline_and_summary_of_a_feed() -> None:
    text = pr._feed_to_text(RSS)

    assert pr._feed_headline(text) == "МФУ без железа: CUPS и свой драйвер. В аудитории 20 студентов."
    assert pr._feed_summary(source_title="Хабр: Администрирование", cur_text=text, is_new=False) == (
        "Хабр: Администрирование: 2 записей, первая — «МФУ без железа: CUPS и свой драйвер. "
        "В аудитории 20 студентов.» (Обновление)"
    )
    assert pr._feed_summary(source_title="Лента", cur_text="", is_new=True).endswith("записей нет» (Новое)")


# --- _fetch --------------------------------------------------------------------------


@pytest.fixture
def dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config, "MONITORING_DIR", tmp_path / "data" / "monitoring")
    return tmp_path


def test_fetch_reads_feed_in_declared_encoding(dirs: Path) -> None:
    fr = _fetch(GARANT_CP1251, content_type="application/xml")

    assert fr.is_feed is True
    assert "Правительство установило требования к доверенному ПО" in fr.text


def test_fetch_keeps_titles_wrapped_in_cdata(dirs: Path) -> None:
    fr = _fetch(RSS.encode(), content_type="text/xml; charset=utf-8")

    assert fr.is_feed is True
    assert "МФУ без железа: CUPS и свой драйвер" in fr.text  # вырезатель тегов съедал такой заголовок целиком
    assert "utm_source" not in fr.text and "]]>" not in fr.text


def test_fetch_treats_html_as_before(dirs: Path) -> None:
    fr = _fetch("<html><body><main>Страница сайта: новости</main></body></html>".encode(), content_type="text/html")

    assert fr.is_feed is False and fr.text == "Страница сайта: новости"


def test_fetch_falls_back_to_html_when_feed_does_not_parse(dirs: Path) -> None:
    fr = _fetch('<?xml version="1.0"?><rss><channel><title>Лента</title>'.encode(), content_type="text/xml")

    assert fr.is_feed is False and "Лента" in fr.text


def test_fetch_not_modified_has_no_feed_flag(dirs: Path) -> None:
    fr = _fetch(b"", status=304)

    assert fr.is_feed is False and fr.text == ""


# --- классификация и список источников ------------------------------------------------


def test_news_category_has_its_own_classification() -> None:
    assert pr._classify(_source(category="news")) == ("news.feed", "Новости_и_изменения/Новостные_ленты")
    assert pr._classify(_source(category="legal")) == ("legal.regulatory", "Регуляторика_и_комплаенс/Законы_и_требования")


def test_source_list_loads_and_new_sources_are_complete() -> None:
    raw = json.loads((ROOT / "parser" / "sources.json").read_text(encoding="utf-8"))
    sources = raw["sources"]
    by_id = {s["id"]: s for s in sources}

    assert len(sources) == raw["meta"]["source_count"] == 52
    assert len(by_id) == len(sources)  # id уникальны
    assert len(pr._load_sources(ROOT / "parser" / "sources.json")) == 52
    for sid in NEW_SOURCES:
        s = by_id[sid]
        assert s["url"].startswith("https://") and s["title"].strip() and s["content_type"].strip()
        assert s["category"] in ("news", "legal") and s["status"] == "✅ Активен"
    assert by_id["garant-legal-rss"]["category"] == "legal"


def test_new_feeds_do_not_displace_official_sources_in_expert_search() -> None:
    """Поиск «официальных источников» берёт первые 4 записи по рангу (приоритет, уровень)."""
    raw = json.loads((ROOT / "parser" / "sources.json").read_text(encoding="utf-8"))

    def rank(s: dict) -> tuple[int, int]:
        pr_ = str(s.get("priority") or "").strip().lower()
        return ({"high": 0, "medium": 1}.get(pr_, 2), int(s.get("level") or 3))

    assert [s["id"] for s in sorted(raw["sources"], key=rank)[:4]] == ["max.ru", "business.max.ru", "dev.max.ru", "GitHub: max-messenger"]


# --- прогон парсера ------------------------------------------------------------------


def _run_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, category: str) -> None:
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "MONITORING_DIR", tmp_path / "data" / "monitoring")
    monkeypatch.setattr(config, "CHANGES_DIR", tmp_path / "data" / "changes")
    monkeypatch.setattr(config, "KNOWLEDGE_BASE_DIR", tmp_path / "knowledge_base")
    monkeypatch.setattr(config, "ensure_data_dirs", lambda: None)
    monkeypatch.setattr(pr, "json_log", lambda event: None)
    (tmp_path / "parser").mkdir()
    (tmp_path / "parser" / "sources.json").write_text(
        json.dumps({"sources": [{"id": "feed", "title": "Лента", "url": "https://example.ru/feed", "category": category}]}, ensure_ascii=False),
        encoding="utf-8",
    )


def _fetches(monkeypatch: pytest.MonkeyPatch, xml_texts: list[str], *, is_feed: bool) -> None:
    """Подмена _fetch: тексты лент по очереди, последний — на все дальнейшие прогоны."""
    texts = [pr._feed_to_text(xml) for xml in xml_texts]
    calls = 0

    async def fake_fetch(source: Source, *, client) -> FetchResult:
        nonlocal calls
        text = texts[min(calls, len(texts) - 1)]
        calls += 1
        return FetchResult(source=source, status=200, final_url=source.url, etag=None, last_modified=None, content_type=None, text=text, is_feed=is_feed)

    monkeypatch.setattr(pr, "_fetch", fake_fetch)


FEED_A = _rss("Аудит логов", "Свой SANE-драйвер", "Таймеры systemd")
FEED_B = _rss("Свой SANE-драйвер", "Таймеры systemd", "Свой CUPS-драйвер")  # окно сдвинулось на одну запись
assert abs(len(FEED_B) - len(FEED_A)) < 30  # по длине текст почти не изменился


def test_feed_shift_is_a_change_even_when_length_stays(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _run_env(monkeypatch, tmp_path, category="news")
    _fetches(monkeypatch, [FEED_A, FEED_B], is_feed=True)

    first = asyncio.run(pr.run_once())
    second = asyncio.run(pr.run_once())

    assert (first["changed"], second["changed"]) == (1, 1)
    (item,) = second["items"]
    assert "Свой CUPS-драйвер" in Path(item["article_path"]).read_text(encoding="utf-8")
    assert item["summary"] == (
        "Лента: 3 записей, первая — «Свой SANE-драйвер. Описание записи: Свой SANE-драйвер. "
        "Практическое руководство с командами и примерами.» (Обновление)"
    )
    assert (item["classification"], item["section_path"]) == ("news.feed", "Новости_и_изменения/Новостные_ленты")


def test_same_entries_give_no_package(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _run_env(monkeypatch, tmp_path, category="news")
    _fetches(monkeypatch, [FEED_A], is_feed=True)

    assert asyncio.run(pr.run_once())["changed"] == 1
    assert asyncio.run(pr.run_once())["changed"] == 0  # записи те же — пакет пуст


def test_html_page_with_the_same_shift_is_still_filtered_as_noise(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Контроль: без признака ленты обновление такой же длины фильтр шума отбрасывает."""
    _run_env(monkeypatch, tmp_path, category="news")
    _fetches(monkeypatch, [FEED_A, FEED_B], is_feed=False)

    assert asyncio.run(pr.run_once())["changed"] == 1
    assert asyncio.run(pr.run_once())["changed"] == 0


def test_legal_feed_keeps_legal_classification(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _run_env(monkeypatch, tmp_path, category="legal")
    _fetches(monkeypatch, [FEED_A], is_feed=True)

    (item,) = asyncio.run(pr.run_once())["items"]

    assert item["classification"] == "legal.regulatory"
    assert item["section_path"] == "Регуляторика_и_комплаенс/Законы_и_требования"
