#!/usr/bin/env python3
"""
Сбор B2B-компаний из 2ГИС (Catalog / Places API) по категориям в Москве.

Официальное API: https://docs.2gis.com/en/api/search/places/overview
Ключ: https://platform.2gis.ru/ (демо-ключ бесплатно) 

Запуск:
  set DGIS_API_KEY=your_key
  python scrape_2gis.py

  python scrape_2gis.py --api-key your_key --output companies.csv --delay 1.5
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import random
import sys
import time
from typing import Any
from urllib.parse import unquote

import requests

from polza_pipeline.config import (
    DGIS_API_KEY,
    DGIS_BASE_URL,
    DGIS_CATEGORIES,
    DGIS_CITY,
    DGIS_ENRICH_CONTACTS,
    DGIS_LOCATION,
    DGIS_MAX_PAGES,
    DGIS_MAX_RETRIES,
    DGIS_PAGE_SIZE,
    DGIS_REQUEST_DELAY,
    DGIS_REQUEST_TIMEOUT,
    DGIS_TOTAL_LIMIT,
    COMPANIES_CSV,
)

# --- константы ---

BASE_URL = DGIS_BASE_URL
MOSCOW_LOCATION = DGIS_LOCATION  # lon,lat — центр города
PAGE_SIZE = DGIS_PAGE_SIZE  # лимит демо-ключа; для платного можно 50
# Демо-ключ: page от 1 до 5. Для платного тарифа можно поднять --max-pages.
MAX_PAGES = DGIS_MAX_PAGES
TOTAL_LIMIT = DGIS_TOTAL_LIMIT  # максимум компаний в итоговом CSV
REQUEST_TIMEOUT = DGIS_REQUEST_TIMEOUT
MAX_RETRIES = DGIS_MAX_RETRIES


class TwoGisApiError(RuntimeError):
    """Ошибка ответа 2GIS (meta.code != 200)."""

    def __init__(self, code: int, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"2GIS API meta.code={code}: {message}")

CATEGORIES = DGIS_CATEGORIES

FIELDS = ",".join(
    [
        "items.point",
        "items.address",
        "items.address_name",
        "items.full_address_name",
        "items.contact_groups",
        "items.rubrics",
        "items.org",
    ]
)

CSV_COLUMNS = ("name", "website", "phone", "email", "address", "category", "id_2gis")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)


class TwoGisClient:
    def __init__(self, api_key: str, delay: float = 1.2) -> None:
        self.api_key = api_key
        self.delay = delay
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/json",
                "User-Agent": "polza-2gis-collector/1.0",
            }
        )
        self._last_request_at = 0.0

    def _throttle(self) -> None:
        """Задержка между запросами с небольшим джиттером."""
        elapsed = time.monotonic() - self._last_request_at
        wait = self.delay - elapsed
        if wait > 0:
            time.sleep(wait + random.uniform(0.1, 0.4))
        self._last_request_at = time.monotonic()

    def _get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        params = {**params, "key": self.api_key}
        url = f"{BASE_URL}{path}"

        for attempt in range(1, MAX_RETRIES + 1):
            self._throttle()
            try:
                response = self.session.get(url, params=params, timeout=REQUEST_TIMEOUT)
            except requests.RequestException as exc:
                logger.warning(
                    "Сетевая ошибка (%s/%s) %s: %s",
                    attempt,
                    MAX_RETRIES,
                    path,
                    exc,
                )
                if attempt == MAX_RETRIES:
                    raise
                time.sleep(self.delay * attempt)
                continue

            if response.status_code == 429:
                retry_after = float(response.headers.get("Retry-After", self.delay * 3))
                logger.warning("Rate limit 429, ждём %.1f с", retry_after)
                time.sleep(retry_after)
                continue

            if response.status_code >= 500:
                logger.warning(
                    "HTTP %s (%s/%s) для %s",
                    response.status_code,
                    attempt,
                    MAX_RETRIES,
                    path,
                )
                if attempt == MAX_RETRIES:
                    response.raise_for_status()
                time.sleep(self.delay * attempt)
                continue

            if response.status_code >= 400:
                logger.error(
                    "HTTP %s: %s — %s",
                    response.status_code,
                    path,
                    response.text[:500],
                )
                response.raise_for_status()

            data = response.json()
            meta_code = data.get("meta", {}).get("code")
            if meta_code and meta_code != 200:
                message = str(
                    data.get("meta", {}).get("error", {}).get("message", data)
                )
                raise TwoGisApiError(int(meta_code), message)

            return data

        raise RuntimeError(f"Не удалось выполнить запрос: {path}")

    def find_city_id(self, city_name: str = "Москва") -> str:
        data = self._get(
            "/3.0/items",
            {
                "q": city_name,
                "type": "adm_div.city",
                "page_size": 5,
            },
        )
        for item in data.get("result", {}).get("items", []):
            if item.get("type") == "adm_div" and item.get("subtype") == "city":
                city_id = str(item["id"])
                logger.info("Город %s → city_id=%s", city_name, city_id)
                return city_id
        # fallback из документации 2ГИС
        fallback = "4504222397630173"
        logger.warning("city_id для %s не найден, используем fallback %s", city_name, fallback)
        return fallback

    def find_region_id(self, city_name: str = "Москва") -> int | None:
        data = self._get(
            "/2.0/region/search",
            {"q": city_name, "page_size": 5},
        )
        items = data.get("result", {}).get("items", [])
        if not items:
            logger.warning("region_id для %s не найден", city_name)
            return None
        region_id = int(items[0]["id"])
        logger.info("Регион %s → region_id=%s", city_name, region_id)
        return region_id

    def find_rubric_ids(self, query: str, region_id: int | None) -> list[str]:
        params: dict[str, Any] = {"q": query, "page_size": 10}
        if region_id is not None:
            params["region_id"] = region_id

        data = self._get("/2.0/catalog/rubric/search", params)
        items = data.get("result", {}).get("items", [])
        ids = [str(item["id"]) for item in items if "id" in item]
        if ids:
            names = ", ".join(item.get("name", "?") for item in items[:3])
            logger.info("Рубрики для «%s»: %s (показаны: %s)", query, ids[:5], names)
        else:
            logger.warning("Рубрики для «%s» не найдены — будет текстовый поиск", query)
        return ids

    def search_companies(
        self,
        *,
        city_id: str,
        rubric_ids: list[str] | None = None,
        query: str | None = None,
        max_pages: int = MAX_PAGES,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page = 1

        while page <= max_pages:
            params: dict[str, Any] = {
                "type": "branch",
                "city_id": city_id,
                "location": MOSCOW_LOCATION,
                "page": page,
                "page_size": PAGE_SIZE,
                "fields": FIELDS,
                "locale": "ru_RU",
            }
            if rubric_ids:
                params["rubric_id"] = ",".join(rubric_ids[:5])
            if query:
                params["q"] = query

            try:
                data = self._get("/3.0/items", params)
            except TwoGisApiError as exc:
                # Демо-ключ: page > 5 → meta.code=400 («Length of parameter 'page'...»)
                if page > 1 and (
                    exc.code == 400
                    or "page" in exc.message.lower()
                ):
                    logger.info(
                        "Достигнут лимит страниц API (page=%s): %s. "
                        "Собрано %s записей по текущему запросу.",
                        page,
                        exc.message,
                        len(items),
                    )
                    break
                raise
            except requests.HTTPError as exc:
                if exc.response is not None and exc.response.status_code in (400, 403):
                    logger.warning("Остановка пагинации на page=%s: %s", page, exc)
                    break
                raise

            batch = data.get("result", {}).get("items", [])
            total = data.get("result", {}).get("total")
            if not batch:
                break

            items.extend(batch)
            logger.info(
                "Страница %s: +%s (всего собрано %s%s)",
                page,
                len(batch),
                len(items),
                f", total≈{total}" if total is not None else "",
            )

            if len(batch) < PAGE_SIZE:
                break
            if total is not None and len(items) >= total:
                break
            page += 1

        return items

    def fetch_firm_contacts(self, firm_id: str) -> tuple[str, str, str]:
        """
        Телефон/сайт/email на демо-ключе Catalog API недоступны (contact_groups — платное поле).
        Берём их со публичной карточки фирмы на 2gis.ru.
        """
        url = f"https://2gis.ru/moscow/firm/{firm_id}"
        self._throttle()
        try:
            response = self.session.get(
                url,
                timeout=REQUEST_TIMEOUT,
                headers={
                    "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
                    # Актуальный UA: старые версии Chrome получают «museum»-заглушку без данных
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/138.0.0.0 Safari/537.36"
                    ),
                },
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            logger.warning("Не удалось открыть карточку %s: %s", firm_id, exc)
            return "", "", ""

        html = response.text
        # Иногда 2ГИС сначала отдаёт заглушку «обновите браузер» — проходим по ссылке
        if "contact_groups" not in html and "acceptRiskButton" in html:
            self._throttle()
            try:
                response = self.session.get(url, timeout=REQUEST_TIMEOUT)
                response.raise_for_status()
                html = response.text
            except requests.RequestException as exc:
                logger.warning("Повтор карточки %s не удался: %s", firm_id, exc)
                return "", "", ""

        groups = _parse_contact_groups_from_html(html)
        if not groups:
            logger.debug("contact_groups не найдены на странице %s", firm_id)
            return "", "", ""
        return extract_contacts({"contact_groups": groups})


def _parse_contact_groups_from_html(html: str) -> list[dict[str, Any]]:
    marker = '"contact_groups"'
    start = html.find(marker)
    if start < 0:
        return []

    colon = html.find(":", start + len(marker))
    if colon < 0:
        return []

    payload = html[colon + 1 :].lstrip()
    if not payload.startswith("["):
        return []

    try:
        groups, _ = json.JSONDecoder().raw_decode(payload)
    except json.JSONDecodeError:
        return []

    return groups if isinstance(groups, list) else []


def _normalize_website(contact: dict[str, Any]) -> str:
    """Чистый URL сайта без редиректа link.2gis.ru."""
    candidates = [
        contact.get("url"),
        contact.get("text"),
        contact.get("print_text"),
        contact.get("value"),
    ]
    for raw in candidates:
        if not raw or not isinstance(raw, str):
            continue
        value = raw.strip()
        if not value or value.lower().startswith("перейти"):
            continue
        if "link.2gis.ru" in value and "?" in value:
            real = unquote(value.rsplit("?", 1)[-1]).strip()
            if real.startswith("http"):
                return real
            continue
        if value.startswith(("http://", "https://")):
            return value
        # brandanalytics.ru / dzen.ru/...
        if "." in value and " " not in value and "@" not in value:
            return "https://" + value.lstrip("/")
    return ""


SOCIAL_HOST_MARKERS = (
    "dzen.ru",
    "zen.yandex",
    "vk.com",
    "vkontakte",
    "t.me",
    "telegram",
    "youtube.com",
    "youtu.be",
    "instagram.com",
    "facebook.com",
    "ok.ru",
    "max.ru",
    "wa.me",
    "whatsapp",
)


def _is_social_or_messenger(url: str) -> bool:
    low = url.lower()
    return any(marker in low for marker in SOCIAL_HOST_MARKERS)


def extract_contacts(item: dict[str, Any]) -> tuple[str, str, str]:
    phones: list[str] = []
    websites: list[str] = []
    emails: list[str] = []

    for group in item.get("contact_groups") or []:
        for contact in group.get("contacts") or []:
            ctype = (contact.get("type") or "").lower()
            if ctype == "phone":
                value = (contact.get("value") or contact.get("text") or "").strip()
                if value:
                    phones.append(value)
            elif ctype == "email":
                value = (contact.get("value") or contact.get("text") or "").strip()
                if value and "@" in value:
                    emails.append(value.lower())
            elif ctype in {"website", "site", "url"}:
                site = _normalize_website(contact)
                if site and not _is_social_or_messenger(site):
                    websites.append(site)

    phone = "; ".join(dict.fromkeys(phones))
    unique_sites = list(dict.fromkeys(websites))
    website = unique_sites[0] if unique_sites else ""
    email = emails[0] if emails else ""
    return phone, website, email


def extract_address(item: dict[str, Any]) -> str:
    if item.get("full_address_name"):
        return str(item["full_address_name"])
    if item.get("address_name"):
        return str(item["address_name"])

    address = item.get("address") or {}
    if isinstance(address, dict):
        name = address.get("name") or address.get("building_name")
        if name:
            return str(name)
        components = address.get("components") or []
        parts = [
            c.get("street") or c.get("number") or c.get("name")
            for c in components
            if isinstance(c, dict)
        ]
        parts = [p for p in parts if p]
        if parts:
            return ", ".join(str(p) for p in parts)
    return ""


def parse_company(item: dict[str, Any], category: str) -> dict[str, str]:
    phone, website, email = extract_contacts(item)
    name = item.get("name") or (item.get("org") or {}).get("name") or ""
    return {
        "name": str(name).strip(),
        "website": website,
        "phone": phone,
        "email": email,
        "address": extract_address(item),
        "category": category,
        "id_2gis": str(item.get("id", "")),
    }


def save_csv(rows: list[dict[str, str]], path: str) -> None:
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            out = {col: row.get(col, "") for col in CSV_COLUMNS}
            writer.writerow(out)
    logger.info("Сохранено %s записей → %s", len(rows), path)


def enrich_contacts(client: TwoGisClient, rows: list[dict[str, str]]) -> None:
    """Дозаполняет phone/website/email со страниц 2gis.ru (демо API contact_groups не отдаёт)."""
    targets = [r for r in rows if r.get("id_2gis")]
    if not targets:
        logger.info("Нет id_2gis для обогащения")
        return

    logger.info("Обогащение контактов со страниц 2ГИС: %s компаний", len(targets))
    for i, row in enumerate(targets, start=1):
        firm_id = row["id_2gis"]
        try:
            phone, website, email = client.fetch_firm_contacts(firm_id)
        except Exception as exc:
            logger.warning("Ошибка обогащения %s: %s", firm_id, exc)
            continue

        if phone:
            row["phone"] = phone
        if website:
            row["website"] = website
        if email:
            row["email"] = email

        if i % 10 == 0 or i == len(targets):
            logger.info(
                "Обогащение: %s/%s (телефон: %s, сайт: %s, email: %s)",
                i,
                len(targets),
                sum(1 for r in rows if r.get("phone")),
                sum(1 for r in rows if r.get("website")),
                sum(1 for r in rows if r.get("email")),
            )


def collect(
    client: TwoGisClient,
    categories: tuple[str, ...] = CATEGORIES,
    max_pages: int = MAX_PAGES,
    enrich: bool = True,
    limit: int = TOTAL_LIMIT,
) -> list[dict[str, str]]:
    city_id = client.find_city_id(DGIS_CITY)
    region_id = client.find_region_id(DGIS_CITY)

    seen_ids: set[str] = set()
    rows: list[dict[str, str]] = []
    # Равномерно по категориям: 50 / 3 → по ~17 на рубрику
    per_category = max(1, limit // max(len(categories), 1))

    for category in categories:
        if len(rows) >= limit:
            break

        remaining = limit - len(rows)
        category_cap = min(per_category, remaining)
        # на последней категории добираем остаток лимита
        if category == categories[-1]:
            category_cap = remaining

        logger.info(
            "--- Категория: %s (лимит %s, всего уже %s/%s) ---",
            category,
            category_cap,
            len(rows),
            limit,
        )
        rubric_ids = client.find_rubric_ids(category, region_id)

        try:
            if rubric_ids:
                raw_items = client.search_companies(
                    city_id=city_id,
                    rubric_ids=rubric_ids,
                    max_pages=max_pages,
                )
            else:
                raw_items = client.search_companies(
                    city_id=city_id,
                    query=category,
                    max_pages=max_pages,
                )
        except Exception as exc:
            logger.error("Ошибка при сборе «%s»: %s", category, exc)
            continue

        added = 0
        for item in raw_items:
            if added >= category_cap or len(rows) >= limit:
                break
            company = parse_company(item, category)
            cid = company["id_2gis"]
            if not company["name"] or (cid and cid in seen_ids):
                continue
            if cid:
                seen_ids.add(cid)
            rows.append(company)
            added += 1

        logger.info("Добавлено уникальных компаний по «%s»: %s", category, added)

    if enrich and rows:
        enrich_contacts(client, rows)

    return rows


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Сбор B2B-компаний Москвы из 2ГИС в CSV",
    )
    parser.add_argument(
        "--api-key",
        default=DGIS_API_KEY,
        help="Ключ 2GIS API (или переменная DGIS_API_KEY)",
    )
    parser.add_argument(
        "--output",
        "-o",
        default=COMPANIES_CSV,
        help="Путь к CSV-файлу",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DGIS_REQUEST_DELAY,
        help="Базовая задержка между запросами (сек)",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=MAX_PAGES,
        help="Максимум страниц на категорию (демо-ключ: не больше 5)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=TOTAL_LIMIT,
        help=f"Максимум компаний в CSV (по умолчанию {TOTAL_LIMIT})",
    )
    parser.add_argument(
        "--no-enrich",
        action="store_true",
        default=not DGIS_ENRICH_CONTACTS,
        help="Не добирать телефон/сайт со страниц 2gis.ru",
    )
    parser.add_argument(
        "--enrich-csv",
        default="",
        help="Только обогатить существующий CSV контактами (без нового поиска)",
    )
    return parser.parse_args(argv)


def load_csv(path: str) -> list[dict[str, str]]:
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if args.delay < 0.5:
        logger.warning("Задержка %.2f с слишком мала — риск бана/лимитов", args.delay)

    # Режим: дозаполнить уже собранный CSV
    if args.enrich_csv:
        try:
            rows = load_csv(args.enrich_csv)
        except OSError as exc:
            logger.error("Не удалось прочитать CSV: %s", exc)
            return 1
        client = TwoGisClient(api_key=args.api_key or "unused", delay=args.delay)
        enrich_contacts(client, rows)
        out = args.output if args.output != "companies_2gis_moscow.csv" else args.enrich_csv
        save_csv(rows, out)
        with_phone = sum(1 for r in rows if r.get("phone"))
        with_site = sum(1 for r in rows if r.get("website"))
        with_email = sum(1 for r in rows if r.get("email"))
        logger.info(
            "Готово: %s компаний (телефон: %s, сайт: %s, email: %s)",
            len(rows),
            with_phone,
            with_site,
            with_email,
        )
        return 0

    if not args.api_key:
        logger.error(
            "Не указан API-ключ. Получите демо-ключ на https://platform.2gis.ru/ "
            "и передайте --api-key или DGIS_API_KEY."
        )
        return 1

    client = TwoGisClient(api_key=args.api_key, delay=args.delay)

    try:
        rows = collect(
            client,
            max_pages=args.max_pages,
            enrich=not args.no_enrich,
            limit=args.limit,
        )
    except Exception as exc:
        logger.exception("Критическая ошибка: %s", exc)
        return 1

    if not rows:
        logger.warning("Данных не найдено. Проверьте ключ и лимиты демо-доступа.")
        return 2

    try:
        save_csv(rows, args.output)
    except OSError as exc:
        logger.error("Не удалось записать CSV: %s", exc)
        return 1

    with_phone = sum(1 for r in rows if r["phone"])
    with_site = sum(1 for r in rows if r["website"])
    with_email = sum(1 for r in rows if r.get("email"))
    logger.info(
        "Готово: %s компаний (телефон: %s, сайт: %s, email: %s)",
        len(rows),
        with_phone,
        with_site,
        with_email,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
