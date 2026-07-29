#!/usr/bin/env python3
"""
Сбор персонализированных фактов о компаниях для холодных писем.

Алгоритм:
  1. Читает companies.csv
  2. Проверяет email (колонка email / contact_email); если нет — ищет на сайте
  3. Без email персонализация не генерируется (письма не пишутся)
  4. Для компаний с email парсит сайт или ищет в DuckDuckGo
  5. Через LLM (provod.ai) формулирует 1–2 предложения факта
  6. Сохраняет результат в CSV с колонками contact_email и personalization

Запуск:
  1. pip install -r requirements.txt
  2. set PROVOD_API_KEY=ваш_ключ   (Windows)  или  export PROVOD_API_KEY=...
  3. python personalize_companies.py
  4. (опционально) python personalize_companies.py --limit 5  # только первые 5 компаний

Ключ также можно передать через --api-key.
"""

from __future__ import annotations

import argparse
import csv
import logging
import os
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from openai import OpenAI

from polza_pipeline.config import (
    COMPANIES_CSV,
    LLM_API_DELAY,
    LLM_MAX_COMPLETION_TOKENS,
    PERSONALIZATION_LIMIT,
    PERSONALIZATION_MAX_PAGE_CHARS,
    PERSONALIZATION_MAX_TEXT_CHARS,
    PERSONALIZATION_REQUEST_DELAY,
    PERSONALIZATION_REQUEST_TIMEOUT,
    PERSONALIZATION_SEARCH_DELAY,
    PERSONALIZED_COMPANIES_CSV,
    PROVOD_API_KEY,
    PROVOD_BASE_URL,
    PROVOD_MODEL,
)

try:
    from duckduckgo_search import DDGS
except ImportError:  # пакет мог быть установлен как ddgs
    try:
        from ddgs import DDGS  # type: ignore
    except ImportError as exc:  # pragma: no cover
        raise SystemExit(
            "Установите duckduckgo-search: pip install duckduckgo-search"
        ) from exc


# ---------------------------------------------------------------------------
# Конфигурация
# ---------------------------------------------------------------------------

DEFAULT_INPUT = COMPANIES_CSV
DEFAULT_OUTPUT = PERSONALIZED_COMPANIES_CSV
DEFAULT_BASE_URL = PROVOD_BASE_URL
DEFAULT_MODEL = PROVOD_MODEL

REQUEST_TIMEOUT = PERSONALIZATION_REQUEST_TIMEOUT
REQUEST_DELAY = PERSONALIZATION_REQUEST_DELAY          # пауза между HTTP-запросами к сайтам
SEARCH_DELAY = PERSONALIZATION_SEARCH_DELAY           # пауза между поисковыми запросами
API_DELAY = LLM_API_DELAY              # пауза между вызовами LLM
MAX_COMPLETION_TOKENS = LLM_MAX_COMPLETION_TOKENS # deepseek-v4 тратит много на reasoning
MAX_TEXT_CHARS = PERSONALIZATION_MAX_TEXT_CHARS        # сколько сырого текста отдаём в LLM
MAX_PAGE_CHARS = PERSONALIZATION_MAX_PAGE_CHARS        # лимит текста с одной страницы
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0.0.0 Safari/537.36"
)

# Пути, которые часто содержат новости / «о нас»
CANDIDATE_PATHS = [
    "",
    "/about",
    "/about-us",
    "/o-nas",
    "/o_kompanii",
    "/company",
    "/contacts",
    "/contact",
    "/kontakty",
    "/kontakt",
    "/news",
    "/novosti",
    "/blog",
    "/press",
    "/media",
    "/events",
    "/sobytiya",
]

EMAIL_RE = re.compile(
    r"[a-zA-Z0-9](?:[a-zA-Z0-9._%+-]{0,62}[a-zA-Z0-9])?"
    r"@[a-zA-Z0-9](?:[a-zA-Z0-9.-]{0,62}[a-zA-Z0-9])?"
    r"\.[a-zA-Z]{2,}",
    re.I,
)

EMAIL_LOCAL_PRIORITY = (
    "info",
    "contact",
    "office",
    "mail",
    "sales",
    "pr",
    "hello",
    "support",
    "hr",
)

EMAIL_BAD_LOCAL = (
    "noreply",
    "no-reply",
    "donotreply",
    "postmaster",
    "webmaster",
    "admin",
    "test",
    "example",
)

EMAIL_BAD_DOMAINS = (
    "example.com",
    "sentry.io",
    "wixpress.com",
    "users.noreply.github.com",
)

FACT_NOT_FOUND = "Факт не найден"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("personalize")


# ---------------------------------------------------------------------------
# HTTP / парсинг сайтов
# ---------------------------------------------------------------------------

session = requests.Session()
session.headers.update(
    {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    }
)


def normalize_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    if not re.match(r"^https?://", url, re.I):
        url = "http://" + url
    return url


def fetch_html(url: str) -> Optional[str]:
    """Скачать HTML страницы. При ошибке вернуть None."""
    try:
        resp = session.get(url, timeout=REQUEST_TIMEOUT, allow_redirects=True)
        if resp.status_code >= 400:
            log.debug("HTTP %s для %s", resp.status_code, url)
            return None
        # пропускаем бинарные ответы
        ctype = resp.headers.get("Content-Type", "")
        if "text" not in ctype and "html" not in ctype and ctype:
            return None
        resp.encoding = resp.apparent_encoding or resp.encoding or "utf-8"
        return resp.text
    except requests.RequestException as exc:
        log.debug("Ошибка запроса %s: %s", url, exc)
        return None


def html_to_text(html: str) -> str:
    """Извлечь читаемый текст из HTML."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "iframe", "nav", "footer", "header"]):
        tag.decompose()
    text = soup.get_text(separator="\n", strip=True)
    # схлопываем пустые строки
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return "\n".join(lines)


def _normalize_email(raw: str) -> str:
    email = (raw or "").strip().lower()
    email = email.strip(".,;:\"'()[]<>")
    if email.startswith("mailto:"):
        email = email[7:]
    if "?" in email:
        email = email.split("?", 1)[0]
    return email.strip()


def _is_valid_email(email: str) -> bool:
    if not email or "@" not in email:
        return False
    if any(ext in email for ext in (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp")):
        return False
    local, _, domain = email.partition("@")
    if not local or not domain or "." not in domain:
        return False
    if any(local.startswith(bad) for bad in EMAIL_BAD_LOCAL):
        return False
    if any(bad in domain for bad in EMAIL_BAD_DOMAINS):
        return False
    return bool(EMAIL_RE.fullmatch(email))


def _score_email(email: str, from_mailto: bool = False) -> int:
    local = email.split("@", 1)[0]
    score = 100 if from_mailto else 0
    for i, prefix in enumerate(EMAIL_LOCAL_PRIORITY):
        if local == prefix or local.startswith(prefix + "."):
            score += 50 - i
            break
    if local in EMAIL_LOCAL_PRIORITY:
        score += 10
    return score


def extract_emails_from_html(html: str) -> List[str]:
    """Извлечь email из HTML: mailto-ссылки и текст страницы."""
    soup = BeautifulSoup(html, "html.parser")
    found: dict[str, int] = {}

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href.lower().startswith("mailto:"):
            continue
        email = _normalize_email(href)
        if _is_valid_email(email):
            found[email] = max(found.get(email, 0), _score_email(email, from_mailto=True))

    for match in EMAIL_RE.findall(html):
        email = _normalize_email(match)
        if _is_valid_email(email):
            found[email] = max(found.get(email, 0), _score_email(email))

    return sorted(found, key=lambda e: (-found[e], e))


def find_email_on_website(website: str) -> str:
    """Ищет email на сайте компании (главная + контакты + типовые пути)."""
    base = normalize_url(website)
    if not base:
        return ""

    candidates: dict[str, int] = {}
    visited: set[str] = set()

    def add_from_page(url: str, html: str) -> None:
        for email in extract_emails_from_html(html):
            score = _score_email(email, from_mailto="mailto:" in html.lower())
            candidates[email] = max(candidates.get(email, 0), score)

    html = fetch_html(base)
    time.sleep(REQUEST_DELAY)
    if not html:
        return ""
    add_from_page(base, html)
    visited.add(base.rstrip("/"))

    links = find_relevant_links(base, html)
    for path in CANDIDATE_PATHS:
        if not path:
            continue
        links.append(urljoin(base.rstrip("/") + "/", path.lstrip("/")))

    for link in links:
        key = link.split("#")[0].rstrip("/")
        if key in visited:
            continue
        visited.add(key)
        page_html = fetch_html(link)
        time.sleep(REQUEST_DELAY)
        if not page_html:
            continue
        add_from_page(link, page_html)
        if len(candidates) >= 3:
            break

    if not candidates:
        return ""
    return max(candidates, key=lambda e: (candidates[e], e))


def find_relevant_links(base_url: str, html: str) -> List[str]:
    """Найти на главной ссылки на «О нас» / «Новости» / «Блог»."""
    soup = BeautifulSoup(html, "html.parser")
    keywords = (
        "about", "о нас", "о компании", "company", "news", "новост",
        "blog", "блог", "press", "media", "событ", "event",
    )
    found: List[str] = []
    seen = set()
    base_host = urlparse(base_url).netloc.lower()

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        label = (a.get_text() or "").strip().lower()
        href_l = href.lower()
        if not any(k in label or k in href_l for k in keywords):
            continue
        full = urljoin(base_url, href)
        parsed = urlparse(full)
        if parsed.scheme not in ("http", "https"):
            continue
        if parsed.netloc.lower() != base_host:
            continue
        # отсекаем якоря и файлы
        if parsed.path.endswith((".pdf", ".jpg", ".png", ".zip", ".docx")):
            continue
        key = full.split("#")[0].rstrip("/")
        if key in seen:
            continue
        seen.add(key)
        found.append(full)
        if len(found) >= 6:
            break
    return found


def scrape_company_website(website: str) -> Tuple[str, Optional[str]]:
    """
    Собрать тексты с сайта компании.
    Возвращает (raw_text, error_reason).
    error_reason заполняется, если сайт недоступен / пустой.
    """
    base = normalize_url(website)
    if not base:
        return "", "website пустой"

    chunks: List[str] = []
    visited = set()

    # 1) главная
    html = fetch_html(base)
    time.sleep(REQUEST_DELAY)
    if not html:
        return "", f"сайт недоступен: {base}"

    main_text = html_to_text(html)[:MAX_PAGE_CHARS]
    if main_text:
        chunks.append(f"[Главная {base}]\n{main_text}")
    visited.add(base.rstrip("/"))

    # 2) ссылки с главной + типовые пути
    links = find_relevant_links(base, html)
    for path in CANDIDATE_PATHS:
        if not path:
            continue
        links.append(urljoin(base.rstrip("/") + "/", path.lstrip("/")))

    for link in links:
        key = link.split("#")[0].rstrip("/")
        if key in visited:
            continue
        visited.add(key)
        page_html = fetch_html(link)
        time.sleep(REQUEST_DELAY)
        if not page_html:
            continue
        page_text = html_to_text(page_html)[:MAX_PAGE_CHARS]
        if len(page_text) < 80:
            continue
        chunks.append(f"[Страница {link}]\n{page_text}")
        if len(chunks) >= 4:  # главная + до 3 доп. страниц
            break

    raw = "\n\n".join(chunks).strip()
    if not raw:
        return "", f"на сайте нет полезного текста: {base}"
    return raw[:MAX_TEXT_CHARS], None


# ---------------------------------------------------------------------------
# Поиск DuckDuckGo
# ---------------------------------------------------------------------------

def search_company_news(company_name: str, max_results: int = 5) -> Tuple[str, Optional[str]]:
    """
    Поиск новостей о компании через DuckDuckGo.
    Возвращает (raw_text, error_reason).
    """
    query = f"{company_name} новости"
    results: List[Dict[str, Any]] = []
    try:
        with DDGS() as ddgs:
            for item in ddgs.text(query, region="ru-ru", max_results=max_results):
                results.append(item)
        time.sleep(SEARCH_DELAY)
    except Exception as exc:
        log.warning("DuckDuckGo ошибка для «%s»: %s", company_name, exc)
        return "", f"ошибка поиска: {exc}"

    if not results:
        # второй шанс с другим запросом
        query2 = f"{company_name} события"
        try:
            with DDGS() as ddgs:
                for item in ddgs.text(query2, region="ru-ru", max_results=max_results):
                    results.append(item)
            time.sleep(SEARCH_DELAY)
        except Exception as exc:
            return "", f"ошибка поиска: {exc}"

    if not results:
        return "", "поиск не дал результатов"

    lines: List[str] = []
    for i, item in enumerate(results[:max_results], 1):
        title = (item.get("title") or "").strip()
        body = (item.get("body") or item.get("snippet") or "").strip()
        href = (item.get("href") or item.get("link") or "").strip()
        lines.append(f"{i}. {title}\n   {body}\n   URL: {href}")

    return "\n".join(lines)[:MAX_TEXT_CHARS], None


# ---------------------------------------------------------------------------
# LLM (provod.ai)
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """Ты помощник для B2B cold outreach.
По сырым данным о компании сформулируй ОДИН конкретный проверяемый факт
для персонализации холодного письма.

Правила:
- Деловой стиль, ровно 1–2 предложения.
- Конкретика из данных: продукты, даты, награды, партнёры, мероприятия.
- Не выдумывай. Если дата неизвестна — не придумывай её.
- Ответ — только текст факта, без кавычек и без преамбулы.
- Если конкретного факта нет — ответь ровно: Факт не найден
"""


def _clean_llm_text(text: Optional[str]) -> str:
    """Убрать обёртку кавычек и пустые ответы вроде \"\"."""
    if not text:
        return ""
    text = text.strip()
    # модель иногда возвращает литеральные пустые кавычки
    if text in ('""', "''", "«»", "“”"):
        return ""
    # снимаем одну пару внешних кавычек
    if len(text) >= 2:
        pairs = [('"', '"'), ("'", "'"), ("«", "»"), ("“", "”")]
        for left, right in pairs:
            if text.startswith(left) and text.endswith(right):
                text = text[len(left) : -len(right)].strip()
                break
    return text.strip()


def generate_personalization(
    client: OpenAI,
    model: str,
    company_name: str,
    raw_data: str,
) -> str:
    """Сгенерировать персонализированный факт через LLM."""
    user_msg = (
        f"Компания: {company_name}\n"
        f"Сегодня: {datetime.now().strftime('%Y-%m-%d')}\n\n"
        f"Сырые данные:\n{raw_data}"
    )
    try:
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_msg},
            ],
            temperature=0.3,
            # deepseek-v4 и похожие модели сначала пишут reasoning —
            # при малом max_tokens ответ обрезается до пустых ""
            max_tokens=MAX_COMPLETION_TOKENS,
        )
        choice = resp.choices[0]
        text = _clean_llm_text(choice.message.content)
        time.sleep(API_DELAY)

        if not text:
            log.warning(
                "  Пустой content от LLM (finish_reason=%s)",
                choice.finish_reason,
            )
            return FACT_NOT_FOUND
        if "факт не найден" in text.lower():
            return FACT_NOT_FOUND
        return text
    except Exception as exc:
        log.error("Ошибка API для «%s»: %s", company_name, exc)
        time.sleep(API_DELAY)
        return ""


# ---------------------------------------------------------------------------
# CSV helpers
# ---------------------------------------------------------------------------

def get_company_name(row: Dict[str, str]) -> str:
    return (row.get("company_name") or row.get("name") or "").strip()


def get_website(row: Dict[str, str]) -> str:
    return (row.get("website") or "").strip()


def get_email(row: Dict[str, str]) -> str:
    return (row.get("contact_email") or row.get("email") or "").strip().lower()


def ensure_email(row: Dict[str, str], website: str) -> str:
    """Вернуть email из CSV или найти на сайте компании."""
    email = get_email(row)
    if email:
        return email
    if not website:
        return ""
    log.info("  Email не указан, ищем на сайте…")
    found = find_email_on_website(website)
    if found:
        log.info("  Найден email: %s", found)
    return found


def collect_raw_for_company(company_name: str, website: str) -> Tuple[str, str]:
    """
    Собрать сырые данные. Возвращает (raw_text, source_note).
    source_note — для логов (откуда взяли / почему пусто).
    """
    raw = ""
    note = ""

    if website:
        raw, err = scrape_company_website(website)
        if raw:
            note = f"сайт: {website}"
            return raw, note
        note = err or "сайт без данных"
        log.info("  Сайт не подошёл (%s), ищем в DuckDuckGo…", note)
    else:
        note = "website пустой"
        log.info("  Сайта нет, ищем в DuckDuckGo…")

    search_raw, search_err = search_company_news(company_name)
    if search_raw:
        return search_raw, f"поиск DDG (после: {note})"

    return "", search_err or note


def process_companies(
    rows: List[Dict[str, str]],
    client: OpenAI,
    model: str,
    limit: Optional[int] = None,
) -> List[Dict[str, str]]:
    total = len(rows) if limit is None else min(limit, len(rows))
    output: List[Dict[str, str]] = []

    for idx, row in enumerate(rows[:total], 1):
        company = get_company_name(row)
        website = get_website(row)
        log.info("[%d/%d] %s", idx, total, company or "(без названия)")

        result_row = dict(row)
        result_row["personalization"] = ""
        result_row["contact_email"] = ensure_email(row, website)

        if not company:
            log.warning("  Пропуск: нет названия компании")
            output.append(result_row)
            continue

        if not result_row["contact_email"]:
            log.warning("  Пропуск: нет email для рассылки")
            output.append(result_row)
            continue

        raw, source = collect_raw_for_company(company, website)
        if not raw:
            log.warning("  Факт не найден (%s)", source)
            result_row["personalization"] = ""
            # по ТЗ при отсутствии данных оставляем пустым и логируем причину
            output.append(result_row)
            continue

        log.info("  Данные собраны (%s), генерация факта…", source)
        fact = generate_personalization(client, model, company, raw)
        if not fact or fact == FACT_NOT_FOUND:
            log.warning("  LLM не нашёл конкретный факт")
            result_row["personalization"] = ""
        else:
            log.info("  OK: %s", fact[:120] + ("…" if len(fact) > 120 else ""))
            result_row["personalization"] = fact

        output.append(result_row)

    return output


def read_csv(path: str) -> Tuple[List[str], List[Dict[str, str]]]:
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = [dict(r) for r in reader]
    return fieldnames, rows


def write_csv(path: str, fieldnames: List[str], rows: List[Dict[str, str]]) -> None:
    cols = list(fieldnames)
    for extra in ("contact_email", "personalization"):
        if extra not in cols:
            cols.append(extra)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            out = {c: row.get(c, "") for c in cols}
            # единое поле для рассылки
            if not out.get("contact_email") and row.get("email"):
                out["contact_email"] = row["email"]
            writer.writerow(out)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Сбор персонализированных фактов о компаниях (provod.ai + парсинг сайтов)"
    )
    p.add_argument("-i", "--input", default=DEFAULT_INPUT, help="Входной CSV")
    p.add_argument("-o", "--output", default=DEFAULT_OUTPUT, help="Выходной CSV")
    p.add_argument(
        "--api-key",
        default=PROVOD_API_KEY,
        help="API-ключ provod.ai (или env PROVOD_API_KEY)",
    )
    p.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help="Base URL OpenAI-совместимого API",
    )
    p.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help="Модель (по умолчанию openai/gpt-5.4-nano)",
    )
    p.add_argument(
        "--limit",
        type=int,
        default=PERSONALIZATION_LIMIT,
        help=f"Максимум компаний в выходном CSV (по умолчанию {PERSONALIZATION_LIMIT})",
    )
    return p.parse_args()


def main() -> None:
    args = parse_args()

    if not args.api_key:
        raise SystemExit(
            "Укажите API-ключ: set PROVOD_API_KEY=... или --api-key ВАШ_КЛЮЧ"
        )

    if not os.path.isfile(args.input):
        raise SystemExit(f"Файл не найден: {args.input}")

    fieldnames, rows = read_csv(args.input)
    log.info("Загружено компаний: %d из %s", len(rows), args.input)

    client = OpenAI(api_key=args.api_key, base_url=args.base_url)
    log.info("LLM: model=%s base_url=%s", args.model, args.base_url)

    results = process_companies(rows, client, args.model, limit=args.limit)
    write_csv(args.output, fieldnames, results)

    filled = sum(1 for r in results if (r.get("personalization") or "").strip())
    with_email = sum(1 for r in results if (r.get("contact_email") or r.get("email") or "").strip())
    log.info(
        "Готово → %s (email: %d / %d, с фактами: %d / %d)",
        args.output,
        with_email,
        len(results),
        filled,
        len(results),
    )


if __name__ == "__main__":
    main()
