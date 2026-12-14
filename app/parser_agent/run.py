from __future__ import annotations

import codecs
import hashlib
import json
import re
from dataclasses import asdict
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from pathlib import Path
from typing import Any

import httpx
import yaml

from app import config
from app.news_feeds import canonical_url, parse_feed
from app.observability import json_log
from app.parser_agent.models import ChangeItem, FetchResult, Source


_FRONT_MATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_SPACE_RE = re.compile(r"\s+")
_DATE_ISO_RE = re.compile(r"\b(20\d{2}-[01]\d-[0-3]\d)\b")
_DATE_DMY_RE = re.compile(r"\b([0-3]?\d\.[01]?\d\.20\d{2})\b")
_DATE_RU_RE = re.compile(
    r"\b([0-3]?\d)\s+(января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)\s+(20\d{2})\b",
    re.IGNORECASE,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _slugify(s: str) -> str:
    s = s.strip().lower()
    s = re.sub(r"[^a-z0-9а-яё]+", "-", s, flags=re.IGNORECASE)
    s = re.sub(r"-{2,}", "-", s).strip("-")
    return s or "item"


def _stable_id(prefix: str, raw: str) -> str:
    h = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]  # noqa: S324 (non-security)
    return f"{prefix}-{h}"


def _load_sources(path: Path) -> list[Source]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    items = raw.get("sources") or []
    out: list[Source] = []
    for s in items:
        if not isinstance(s, dict):
            continue
        sid = str(s.get("id") or "").strip()
        url = str(s.get("url") or "").strip()
        if not sid or not url:
            continue
        out.append(
            Source(
                id=sid,
                title=str(s.get("title") or sid).strip(),
                url=url,
                priority=str(s.get("priority") or "low").strip(),
                level=int(s.get("level") or 3),
                content_type=str(s.get("content_type") or "").strip(),
                frequency=str(s.get("frequency") or "").strip(),
                status=str(s.get("status") or "").strip(),
                category=str(s.get("category") or "product.general").strip(),
            )
        )
    return out


def _state_paths(source_id: str) -> tuple[Path, Path]:
    safe = _slugify(source_id)
    state_dir = config.MONITORING_DIR / "state"
    snap_dir = config.MONITORING_DIR / "snapshots"
    state_dir.mkdir(parents=True, exist_ok=True)
    snap_dir.mkdir(parents=True, exist_ok=True)
    return state_dir / f"{safe}.json", snap_dir / f"{safe}.txt"


def _read_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _write_state(path: Path, data: dict[str, Any]) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# --- RSS/Atom-ленты ---------------------------------------------------------------
# Лента — это XML, а не HTML. Общий «вырезатель тегов» её портит: заголовок в CDATA
# без «>» внутри уходит целиком (блок от «<» до первого «>» принят за тег), в тексте
# остаётся дата сборки ленты, которая меняется при каждом запросе, а кодировку из
# XML-декларации никто не читает (Гарант отдаёт windows-1251 без charset в заголовке).

FEED_MAX_ITEMS = 30
FEED_SUMMARY_CHARS = 500
FEED_HEADLINE_CHARS = 160
_FEED_HEAD_RE = re.compile(rb"^\s*(?:<\?xml[^>]*\?>\s*)?(?:<!DOCTYPE[^>[]*\s*)?<(?:rss|feed|rdf:RDF)\b", re.IGNORECASE)
_XML_ENCODING_RE = re.compile(rb"""<\?xml[^>]*?encoding\s*=\s*["']([\w.-]+)["']""", re.IGNORECASE)
_CONTENT_TYPE_ENCODING_RE = re.compile(r"""charset\s*=\s*["']?([\w.-]+)""", re.IGNORECASE)
_ANY_URL_RE = re.compile(r"https?://\S+")
_URL_TAIL_RE = re.compile(r"\s+https?://\S+\s*$")


def _decode_feed(body: bytes, content_type: str | None) -> str:
    """Кодировка ленты: из заголовка ответа, иначе из XML-декларации, иначе UTF-8."""
    enc = ""
    m = _CONTENT_TYPE_ENCODING_RE.search(content_type or "")
    if m:
        enc = m.group(1)
    if not enc:
        m = _XML_ENCODING_RE.search(body[:400])
        if m:
            enc = m.group(1).decode("ascii", errors="replace")
    if body.startswith(codecs.BOM_UTF8) and enc.lower().replace("-", "") in ("", "utf8"):
        enc = "utf-8-sig"
    for cand in (enc, "utf-8"):
        if not cand:
            continue
        try:
            return body.decode(cand)
        except (LookupError, UnicodeDecodeError):
            continue
    return body.decode("utf-8", errors="replace")


def _feed_date(raw: Any) -> str:
    """Дата записи ленты → «ДД.ММ.ГГГГ» по UTC. Не разобралась — пусто."""
    v = str(raw or "").strip()
    if not v:
        return ""
    try:
        try:
            dt = parsedate_to_datetime(v)  # RSS 2.0: «Mon, 14 Dec 2026 18:35:00 +0300»
        except (TypeError, ValueError):
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))  # Atom: «2026-12-14T18:35:00+03:00»
    except (TypeError, ValueError):
        return ""
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%d.%m.%Y")


def _feed_to_text(xml_text: str) -> str:
    """Лента → строки записей: «[дата] Заголовок. Описание — ссылка».

    Поля канала (дата сборки, описание сайта) не входят. Поэтому текст отличается
    от прошлого только тогда, когда изменился набор записей.
    """
    try:
        items = parse_feed(xml_text)
    except Exception:  # noqa: BLE001 — XML не разбрался, значит ленты нет
        return ""
    lines: list[str] = []
    for it in items[:FEED_MAX_ITEMS]:
        title = str(it.get("title") or "").strip()
        raw_url = str(it.get("url") or "").strip()
        url = canonical_url(raw_url) or raw_url
        # Ссылки внутри описания («Читать дальше …») убираем: ссылка записи стоит в конце строки.
        summary = " ".join(_ANY_URL_RE.sub(" ", str(it.get("summary") or "")).split())
        if len(summary) > FEED_SUMMARY_CHARS:
            summary = summary[: FEED_SUMMARY_CHARS - 1].rstrip() + "…"
        day = _feed_date(it.get("published"))
        # Заголовок в ленте обычно без точки; отделяем его от описания.
        head = f"[{day}] {title}".strip() if day else title
        if head and not head.endswith((".", "!", "?", "…")):
            head += "."
        line = " ".join(p for p in (head, summary, url) if p)
        if line:
            lines.append(line)
    return "\n".join(lines)


def _feed_headline(text: str) -> str:
    """Первая строка ленты без даты в скобках и без ссылки в конце, не длиннее FEED_HEADLINE_CHARS."""
    first = re.sub(r"^\[[^\]]*\]\s*", "", (text or "").split("\n", 1)[0].strip())
    first = " ".join(_URL_TAIL_RE.sub("", first).split())
    if len(first) > FEED_HEADLINE_CHARS:
        first = first[: FEED_HEADLINE_CHARS - 1].rstrip() + "…"
    return first


def _feed_summary(*, source_title: str, cur_text: str, is_new: bool, classification: str = "") -> str:
    """Summary элемента пакета для ленты: сколько записей и заголовок первой.
    `_human_summary` здесь бесполезна: тему она ищет в первых словах текста,
    а для ленты это первая запись."""
    count = len([line for line in cur_text.split("\n") if line.strip()])
    cls_tag = f"[{classification}] " if classification and classification != "product.general" else ""
    headline = _feed_headline(cur_text) or "записей нет"
    return f"{cls_tag}{source_title}: {count} записей, первая — «{headline}» ({'Новое' if is_new else 'Обновление'})"


def _strip_html_to_text(html: str) -> str:
    # Remove scripts/styles early.
    html = re.sub(r"(?is)<(script|style|noscript)\b.*?>.*?</\1>", " ", html)
    # Prefer main/article blocks if present.
    m = re.search(r"(?is)<(main|article)\b.*?>.*?</\1>", html)
    if m:
        html = m.group(0)
    # Drop all tags.
    text = re.sub(r"(?is)<[^>]+>", " ", html)
    text = unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


async def _fetch(source: Source, *, client: httpx.AsyncClient) -> FetchResult:
    state_path, _snap_path = _state_paths(source.id)
    st = _read_state(state_path)

    headers: dict[str, str] = {
        "User-Agent": "ALT-Parser/0.1 (+daily-monitoring; contact: internal)",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    if st.get("etag"):
        headers["If-None-Match"] = str(st["etag"])
    if st.get("last_modified"):
        headers["If-Modified-Since"] = str(st["last_modified"])

    r = await client.get(source.url, headers=headers, follow_redirects=True)
    if r.status_code == 304:
        return FetchResult(
            source=source,
            status=304,
            final_url=str(r.url),
            etag=st.get("etag"),
            last_modified=st.get("last_modified"),
            content_type=r.headers.get("content-type"),
            text="",
        )

    raw_text = ""
    is_feed = False
    if r.status_code < 400:
        body = r.content or b""
        if _FEED_HEAD_RE.match(body[:600]):
            raw_text = _feed_to_text(_decode_feed(body, r.headers.get("content-type")))
            is_feed = True
        if not raw_text:
            # Не лента или XML не разобрался — как раньше, вырезаем теги из HTML.
            raw_text = _strip_html_to_text(r.text or "")
            is_feed = False

    etag = r.headers.get("etag")
    last_mod = r.headers.get("last-modified")
    return FetchResult(
        source=source,
        status=r.status_code,
        final_url=str(r.url),
        etag=str(etag).strip() if etag else None,
        last_modified=str(last_mod).strip() if last_mod else None,
        content_type=r.headers.get("content-type"),
        text=raw_text,
        is_feed=is_feed,
    )


def _classify(source: Source) -> tuple[str, str]:
    """
    Определяет classification и section_path по источнику.
    Приоритет: явное поле category из sources.json, затем URL-эвристика.
    """
    cat = source.category
    sid = source.id.lower()
    url = source.url.lower()

    # Явная категория из конфига — высший приоритет
    if cat == "ai":
        return "ai.business", "AI_и_автоматизация/Искусственный_интеллект"
    if cat == "legal":
        return "legal.regulatory", "Регуляторика_и_комплаенс/Законы_и_требования"
    if cat == "digital-sovereign":
        return "digital.sovereign", "Цифровой_суверенитет/Импортозамещение"
    if cat == "platform":
        return "platform.update", "Платформы/MAX_и_VK"
    if cat == "news":
        return "news.feed", "Новости_и_изменения/Новостные_ленты"

    # Fallback: URL-эвристика для legacy-совместимости
    ct = (source.content_type or "").lower()
    if any(x in url for x in ("rkn.gov.ru", "digital.gov.ru")) or any(x in sid for x in ("roskomnadzor", "mintsifry")):
        return "legal.regulatory", "Регуляторика_и_комплаенс/Законы_и_требования"
    if "dev.max.ru" in url or "changelog" in sid or "sdk" in ct or "api" in ct or "github" in url or "github" in sid:
        return "tech.changelog", "Платформы/Разработчикам"
    if "news" in url or "новости" in ct:
        return "news.official", "Новости_и_изменения/Важные_объявления"
    return "product.general", "Платформы/Обзор"


def _extract_front_matter(text: str) -> tuple[dict[str, Any], str]:
    m = _FRONT_MATTER_RE.search(text)
    if not m:
        return {}, text
    meta_raw = m.group(1)
    body = text[m.end() :]
    meta = yaml.safe_load(meta_raw) or {}
    if not isinstance(meta, dict):
        meta = {}
    return meta, body.lstrip()


def _write_article(
    *,
    section_path: str,
    article_id: str,
    title: str,
    updated_at_utc: str,
    sources: list[dict[str, str]],
    body: str,
    legal_fields: dict[str, str | None] | None = None,
) -> Path:
    rel_dir = Path("knowledge_base") / "articles" / Path(*section_path.split("/"))
    out_dir = (config.BASE_DIR / rel_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{article_id}.md"

    meta: dict[str, Any] = {
        "id": article_id,
        "section_path": section_path,
        "title": title,
        "updated_at_utc": updated_at_utc,
        "keywords": [],
        "legal_relevance": "none",
        "sources": sources,
    }
    if legal_fields:
        for k in ("legal_relevance", "legal_status", "effective_from", "jurisdiction"):
            v = legal_fields.get(k)
            if v is not None:
                meta[k] = v

    if path.is_file():
        old = path.read_text(encoding="utf-8")
        old_meta, _old_body = _extract_front_matter(old)
        if isinstance(old_meta, dict):
            # Preserve existing keywords if any.
            kws = old_meta.get("keywords")
            if isinstance(kws, list) and kws:
                meta["keywords"] = [str(x) for x in kws if str(x).strip()]
            # Preserve legal fields if already set.
            for k in ("legal_relevance", "legal_status", "effective_from", "jurisdiction"):
                if old_meta.get(k) is not None and (not legal_fields or legal_fields.get(k) is None):
                    meta[k] = old_meta.get(k)

    fm = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False).strip()
    content = f"---\n{fm}\n---\n\n{body.strip()}\n"
    path.write_text(content, encoding="utf-8")
    return path


def _append_kb_changelog(*, ts_utc: str, change: ChangeItem) -> None:
    kb_dir = config.KNOWLEDGE_BASE_DIR
    month_key = ts_utc[:7]  # YYYY-MM
    jsonl_path = kb_dir / "changelog" / f"{month_key}.jsonl"
    md_path = kb_dir / "changelog" / f"{month_key}.md"
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)

    jsonl_rec = {
        "ts": ts_utc,
        "type": "kb_update",
        "article_id": change.article_id,
        "section_path": change.section_path,
        "change_package_item_id": change.item_id,
        "summary": change.summary,
        "sources": change.links,
    }
    with jsonl_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(jsonl_rec, ensure_ascii=False) + "\n")

    day_key = ts_utc[:10]
    if not md_path.is_file():
        md_path.write_text(f"# Журнал изменений Базы знаний — {month_key}\n\n", encoding="utf-8")
    existing = md_path.read_text(encoding="utf-8")
    if f"## {day_key}\n" not in existing:
        with md_path.open("a", encoding="utf-8") as f:
            f.write(f"\n## {day_key}\n\n")
    with md_path.open("a", encoding="utf-8") as f:
        f.write(f"- {change.summary} (источник: {change.source_url})\n")


def _write_change_package(*, day: date, items: list[ChangeItem]) -> Path:
    day_dir = config.CHANGES_DIR / day.isoformat()
    day_dir.mkdir(parents=True, exist_ok=True)
    path = day_dir / "change_package.json"
    payload = {
        "meta": {
            "generated_at_utc": _utc_now_iso(),
            "day": day.isoformat(),
            "count": len(items),
            "producer": "parser",
            "version": "0.1",
        },
        "items": [asdict(x) for x in items],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def _summarize_diff(prev: str, cur: str, *, max_len: int = 300) -> str:
    if not prev:
        base = "Новый источник/первая фиксация текста."
    else:
        # Cheap heuristic: length delta + first changed window.
        d = len(cur) - len(prev)
        base = f"Обновление источника: изменение текста (Δ{d} символов)."
    return (base[: max_len - 1] + "…") if len(base) > max_len else base


def _extract_pub_date(text: str) -> str:
    """
    Извлекаем дату публикации из извлечённого текста.
    Это эвристика: для разных сайтов формат отличается.
    """
    t = _SPACE_RE.sub(" ", (text or "")).strip()
    if not t:
        return ""
    m = _DATE_ISO_RE.search(t)
    if m:
        return m.group(1)
    m = _DATE_DMY_RE.search(t)
    if m:
        return m.group(1)
    m = _DATE_RU_RE.search(t)
    if m:
        d, mon, y = m.group(1), m.group(2), m.group(3)
        return f"{int(d):02d} {mon.lower()} {y}"
    return ""


def _extract_topic(text: str, *, max_words: int = 18, max_chars: int = 140) -> str:
    """
    Пытаемся извлечь «ключевую тему» из первых строк текста.
    Если HTML не содержит явного заголовка, берём первые слова, отсекая шум.
    """
    t = _SPACE_RE.sub(" ", (text or "")).strip()
    if not t:
        return ""

    # Частые "шапки/меню" в извлечённом тексте (минимально).
    t = re.sub(r"\b(главная|новости|контакты|войти|регистрация|поиск)\b", " ", t, flags=re.IGNORECASE)
    t = _SPACE_RE.sub(" ", t).strip()

    # Срез до первого "естественного" разделителя.
    cut_pos = len(t)
    for sep in (". ", " | ", " — ", "\n"):
        p = t.find(sep)
        if 20 <= p < cut_pos:
            cut_pos = p
    head = t[:cut_pos].strip()

    words = [w for w in re.split(r"[^\w\dа-яё\-]+", head, flags=re.IGNORECASE) if w]
    if not words:
        return ""
    topic = " ".join(words[:max_words]).strip()
    if len(topic) > max_chars:
        topic = topic[: max_chars - 1].rstrip() + "…"
    return topic


_BOILERPLATE_PATTERNS = re.compile(
    r"(?i)(©|copyright|все права защищены|политика конфиденциальности|"
    r"обработка персональных данных| cookie |футер|подвал|навигация|меню|"
    r"войти|регистрация|вход|обратная связь|написать нам)",
    re.UNICODE,
)


def _is_noise_change(*, delta_chars: int, cur_text: str, source_priority: str) -> bool:
    """
    Проверяет, является ли изменение «шумом», который не стоит превращать в новость.
    Возвращает True, если изменение следует СКРЫТЬ от контент-конвейера.
    База знаний (KB) при этом всё равно обновляется для полноты.
    """
    # Очень маленькие изменения — почти всегда шум (багфикс, дата, меню)
    if delta_chars < 100:
        # Исключение: high-priority source (госсайты могут публиковать короткие важные изменения)
        if source_priority != "high":
            return True
        # Даже для high-priority: если изменение < 30 символов, это почти наверняка шум
        if delta_chars < 30:
            return True

    # Доля нового текста: если изменилось < 1% содержимого — шум
    total = len(cur_text) or 1
    change_ratio = delta_chars / total
    if change_ratio < 0.005 and source_priority != "high":
        return True

    # Проверка на boilerplate-паттерны: если новое содержимое — это только меню/футер
    # Считаем количество boilerplate-слов в сравнении с длиной текста
    boilerplate_matches = len(_BOILERPLATE_PATTERNS.findall(cur_text))
    if boilerplate_matches > 0 and delta_chars < 300:
        bp_ratio = boilerplate_matches / (delta_chars / 100 + 1)
        if bp_ratio > 0.5:
            return True

    return False


def _human_summary(*, source_title: str, prev_text: str, cur_text: str, classification: str = "") -> str:
    pub_date = _extract_pub_date(cur_text)
    topic = _extract_topic(cur_text)
    prefix = "Новое" if not prev_text else "Обновление"
    date_part = pub_date or "дата не найдена"
    topic_part = topic or "тема не распознана"
    # Добавляем classification для контекста, если есть
    cls_tag = f"[{classification}] " if classification and classification != "product.general" else ""
    return f"{cls_tag}{source_title}: {date_part} — {topic_part} ({prefix})"


async def run_once(*, limit: int | None = None) -> dict[str, Any]:
    """
    One-off run: fetch sources, detect changes, update KB and emit change_package.
    Intended to be executed daily at 05:00 UTC by an external scheduler (cron/systemd).
    """
    config.ensure_data_dirs()

    sources_path = config.BASE_DIR / "parser" / "sources.json"
    sources = _load_sources(sources_path)
    if limit is not None:
        sources = sources[: max(0, int(limit))]

    ts = _utc_now_iso()
    today = datetime.now(timezone.utc).date()

    changed_items: list[ChangeItem] = []
    fetch_attempted = 0
    fetched_ok = 0
    changed = 0

    async with httpx.AsyncClient(timeout=25.0) as client:
        for src in sources:
            fetch_attempted += 1
            state_path, snap_path = _state_paths(src.id)
            st = _read_state(state_path)

            try:
                fr = await _fetch(src, client=client)
            except Exception as e:  # noqa: BLE001
                json_log({"type": "parser_fetch_failed", "source_id": src.id, "url": src.url, "error": str(e)})
                continue

            if fr.status == 304:
                continue
            if fr.status >= 400:
                json_log(
                    {
                        "type": "parser_fetch_http_error",
                        "source_id": src.id,
                        "url": src.url,
                        "status": fr.status,
                        "final_url": fr.final_url,
                        "content_type": fr.content_type,
                    }
                )
                continue
            if not fr.text:
                # HTTP OK, но извлечённый текст пустой/не извлёкся (часто из‑за JS/нестандартной разметки).
                json_log(
                    {
                        "type": "parser_extract_empty",
                        "source_id": src.id,
                        "url": src.url,
                        "status": fr.status,
                        "final_url": fr.final_url,
                        "content_type": fr.content_type,
                    }
                )
                continue

            fetched_ok += 1

            prev_text = snap_path.read_text(encoding="utf-8") if snap_path.is_file() else ""
            cur_text = fr.text.strip()
            if prev_text.strip() == cur_text:
                # Even if headers changed, content did not.
                continue

            classification, section_path = _classify(src)

            # === СЕМАНТИЧЕСКИЙ ГЕЙТ ===
            delta = abs(len(cur_text) - len(prev_text))
            is_noise = _is_noise_change(delta_chars=delta, cur_text=cur_text, source_priority=src.priority)
            # Для юридических и цифрового суверенитета — не фильтруем, каждый сигнал важен
            if classification.startswith("legal.") or classification.startswith("digital."):
                is_noise = False
            # Лента не фильтруется по длине: её текст — только записи, и любое отличие текста
            # означает новую или ушедшую запись. А длина при этом почти не меняется: окно
            # записей сдвинулось, и фильтр принял бы обновление за шум.
            if fr.is_feed:
                is_noise = False
            if is_noise:
                json_log({
                    "type": "parser_change_filtered_noise",
                    "source_id": src.id,
                    "delta_chars": delta,
                    "classification": classification,
                })
                # Снепшот и состояние сохраняем, чтобы не передетектить то же изменение
                snap_path.write_text(cur_text + "\n", encoding="utf-8")
                _write_state(state_path, {
                    "source_id": src.id,
                    "url": src.url,
                    "last_run_utc": ts,
                    "etag": fr.etag,
                    "last_modified": fr.last_modified,
                    "content_type": fr.content_type,
                    "final_url": fr.final_url,
                    "last_status": fr.status,
                    "prev_snapshot_len": len(prev_text),
                    "snapshot_len": len(cur_text),
                    "noise_filtered": True,
                })
                continue

            article_id = _stable_id("src", src.id)
            title = f"{src.title} — мониторинг"

            legal_fields: dict[str, str | None] | None = None
            if classification.startswith("legal."):
                legal_fields = {
                    "legal_relevance": "high" if src.priority == "high" else "medium",
                    "legal_status": "unknown",
                    "effective_from": None,
                    "jurisdiction": "РФ",
                }

            body = (
                f"Источник: {src.title}\n\n"
                f"- URL: {fr.final_url}\n"
                f"- Обновлено: {ts}\n\n"
                "Извлечённый текст (автоматически):\n\n"
                f"{cur_text[:20000]}\n"
            )
            article_path = _write_article(
                section_path=section_path,
                article_id=article_id,
                title=title,
                updated_at_utc=ts,
                sources=[{"title": src.title, "url": src.url}],
                body=body,
                legal_fields=legal_fields,
            )

            # Более полезное для новостей резюме: источник + дата (если найдена) + тема.
            # При необходимости технический Δ сохраняется в KB-чейнджлог/статьях.
            if fr.is_feed:
                summary = _feed_summary(source_title=src.title, cur_text=cur_text, is_new=not prev_text)
            else:
                summary = _human_summary(source_title=src.title, prev_text=prev_text, cur_text=cur_text)
            item = ChangeItem(
                item_id=_stable_id("chg", f"{src.id}:{ts}"),
                ts_utc=ts,
                source_id=src.id,
                source_title=src.title,
                source_url=src.url,
                classification=classification,
                section_path=section_path,
                article_id=article_id,
                article_path=str(article_path),
                summary=summary,
                links=[src.url],
            )
            _append_kb_changelog(ts_utc=ts, change=item)
            changed_items.append(item)

            snap_path.write_text(cur_text + "\n", encoding="utf-8")
            _write_state(
                state_path,
                {
                    "source_id": src.id,
                    "url": src.url,
                    "last_run_utc": ts,
                    "etag": fr.etag,
                    "last_modified": fr.last_modified,
                    "content_type": fr.content_type,
                    "final_url": fr.final_url,
                    "last_status": fr.status,
                    "prev_snapshot_len": len(prev_text),
                    "snapshot_len": len(cur_text),
                    "prev_snapshot_sha1": hashlib.sha1(prev_text.encode("utf-8")).hexdigest() if prev_text else None,  # noqa: S324
                    "snapshot_sha1": hashlib.sha1(cur_text.encode("utf-8")).hexdigest(),  # noqa: S324
                },
            )
            changed += 1

    pkg_path = _write_change_package(day=today, items=changed_items)
    json_log(
        {
            "type": "parser_run_complete",
            "ts_utc": ts,
            "sources_total": len(sources),
            # fetched = успешно извлечено (не просто попытка)
            "fetched": fetched_ok,
            "fetch_attempted": fetch_attempted,
            "changed": changed,
            "change_package_path": str(pkg_path),
        }
    )
    return {
        "ok": True,
        "ts_utc": ts,
        "sources_total": len(sources),
        "fetched": fetched_ok,
        "fetch_attempted": fetch_attempted,
        "changed": changed,
        "change_package_path": str(pkg_path),
        "items": [asdict(x) for x in changed_items],
    }

