#!/usr/bin/env python3
"""Run the pipeline from 2GIS collection to email generation without sending."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

from polza_pipeline.config import (
    COMPANIES_CSV,
    DGIS_API_KEY,
    DGIS_ENRICH_CONTACTS,
    DGIS_MAX_PAGES,
    DGIS_REQUEST_DELAY,
    DGIS_TOTAL_LIMIT,
    EMAIL_GENERATION_LIMIT,
    EMAILS_CSV,
    FOLDER_NAME,
    GOOGLE_CREDENTIALS_FILE,
    GOOGLE_TOKEN_FILE,
    PERSONALIZATION_LIMIT,
    PERSONALIZED_COMPANIES_CSV,
    PROVOD_API_KEY,
    PROVOD_BASE_URL,
    PROVOD_MODEL,
    SPREADSHEET_NAME,
)
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)


def run_pipeline(
    companies_csv: Path,
    personalized_csv: Path,
    emails_csv: Path,
    scrape_limit: int,
    personalization_limit: int,
    email_limit: int | None,
    skip_scrape: bool,
    skip_personalization: bool,
    no_enrich: bool,
    upload_gsheet: bool,
) -> None:
    """Run collection, personalization, and email generation steps."""
    if not skip_scrape:
        from polza_pipeline.steps.scrape_2gis import TwoGisClient, collect, save_csv

        if not DGIS_API_KEY:
            raise SystemExit("Укажите DGIS_API_KEY в .env для сбора данных из 2GIS.")

        logger.info("Шаг 1/3: сбор компаний из 2GIS")
        client = TwoGisClient(api_key=DGIS_API_KEY, delay=DGIS_REQUEST_DELAY)
        rows = collect(
            client,
            max_pages=DGIS_MAX_PAGES,
            enrich=not no_enrich,
            limit=scrape_limit,
        )
        if not rows:
            raise SystemExit("2GIS не вернул компаний. Проверьте ключ, категории и лимиты.")
        save_csv(rows, str(companies_csv))
    else:
        logger.info("Шаг 1/3 пропущен: используем существующий файл %s", companies_csv)

    if not skip_personalization:
        from openai import OpenAI

        from polza_pipeline.steps.personalize_companies import (
            process_companies,
            read_csv,
            write_csv,
        )

        if not PROVOD_API_KEY:
            raise SystemExit("Укажите PROVOD_API_KEY в .env для персонализации и генерации писем.")
        if not companies_csv.exists():
            raise SystemExit(f"Файл компаний не найден: {companies_csv}")

        logger.info("Шаг 2/3: поиск email и генерация фактов")
        fieldnames, rows = read_csv(str(companies_csv))
        llm_client = OpenAI(api_key=PROVOD_API_KEY, base_url=PROVOD_BASE_URL)
        results = process_companies(
            rows,
            llm_client,
            PROVOD_MODEL,
            limit=personalization_limit,
        )
        write_csv(str(personalized_csv), fieldnames, results)
    else:
        logger.info("Шаг 2/3 пропущен: используем существующий файл %s", personalized_csv)

    if not personalized_csv.exists():
        raise SystemExit(f"Файл с персонализацией не найден: {personalized_csv}")

    logger.info("Шаг 3/3: генерация цепочек писем")
    from polza_pipeline.steps.generate_emails import generate_for_companies

    generate_for_companies(
        personalized_csv,
        emails_csv,
        limit=email_limit,
        api_key=PROVOD_API_KEY,
    )
    logger.info("Pipeline завершён. Файл писем: %s", emails_csv)

    if upload_gsheet:
        from upload_csv_to_gsheet import (
            parse_csv_mapping,
            setup_logging,
            upload_configured_csvs,
        )
        from polza_pipeline.config import CSV_MAPPING, GOOGLE_UPLOAD_LOG

        logger.info("Шаг 4/4: загрузка CSV в Google Таблицу")
        setup_logging(GOOGLE_UPLOAD_LOG)
        mapping = parse_csv_mapping(CSV_MAPPING)
        upload_configured_csvs(
            folder_name=FOLDER_NAME,
            spreadsheet_name=SPREADSHEET_NAME,
            csv_mapping=mapping,
            credentials_file=GOOGLE_CREDENTIALS_FILE,
            token_file=GOOGLE_TOKEN_FILE,
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Pipeline: 2GIS → факты → email-цепочки")
    parser.add_argument("--companies-csv", default=COMPANIES_CSV)
    parser.add_argument("--personalized-csv", default=PERSONALIZED_COMPANIES_CSV)
    parser.add_argument("--emails-csv", default=EMAILS_CSV)
    parser.add_argument("--scrape-limit", type=int, default=DGIS_TOTAL_LIMIT)
    parser.add_argument("--personalization-limit", type=int, default=PERSONALIZATION_LIMIT)
    parser.add_argument("--email-limit", type=int, default=EMAIL_GENERATION_LIMIT)
    parser.add_argument("--skip-scrape", action="store_true")
    parser.add_argument("--skip-personalization", action="store_true")
    parser.add_argument("--no-enrich", action="store_true", default=not DGIS_ENRICH_CONTACTS)
    parser.add_argument(
        "--upload-gsheet",
        action="store_true",
        help="После генерации писем загрузить CSV в Google Таблицу",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    run_pipeline(
        companies_csv=Path(args.companies_csv),
        personalized_csv=Path(args.personalized_csv),
        emails_csv=Path(args.emails_csv),
        scrape_limit=args.scrape_limit,
        personalization_limit=args.personalization_limit,
        email_limit=args.email_limit,
        skip_scrape=args.skip_scrape,
        skip_personalization=args.skip_personalization,
        no_enrich=args.no_enrich,
        upload_gsheet=args.upload_gsheet,
    )


if __name__ == "__main__":
    main()
