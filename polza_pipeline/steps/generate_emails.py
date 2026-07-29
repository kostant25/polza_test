#!/usr/bin/env python3
"""
Генерация цепочек из трёх персонализированных писем для каждой компании.

Читает companies.csv, вызывает LLM (provod.ai) и сохраняет результат в emails.csv.
Уже сгенерированные компании пропускаются (перезапуск безопасен).

Запуск:
  python generate_emails.py
  python generate_emails.py --input companies_personalized.csv --limit 5
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd
from openai import OpenAI

from polza_pipeline.config import (
    COMPANIES_CSV,
    EMAILS_CSV,
    LLM_API_DELAY,
    LLM_MAX_RETRIES,
    LLM_MODEL,
    LLM_RETRY_DELAY,
    LLM_TEMPERATURE,
    LLM_TIMEOUT,
    OFFER_DESCRIPTION,
    PROVOD_API_KEY,
    PROVOD_BASE_URL,
)

# Пауза между запросами к API (сек)
API_DELAY = LLM_API_DELAY

# Колонки выходного CSV
OUTPUT_COLUMNS = [
    "company_name",
    "contact_email",
    "email_1_subject",
    "email_1_body",
    "email_2_subject",
    "email_2_body",
    "email_3_subject",
    "email_3_body",
]

NO_FACT_MARKERS = ("факт не найден", "персонализация отсутствует")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger(__name__)


def normalize_company_row(row: pd.Series) -> Dict[str, str]:
    """
    Нормализует строку CSV: поддерживает колонки name/company_name,
    contact_name, contact_email, personalization, website, category.
    """
    company_name = str(
        row.get("company_name") or row.get("name") or ""
    ).strip()
    contact_name = str(row.get("contact_name") or "").strip()
    contact_email = str(row.get("contact_email") or "").strip()
    personalization = str(row.get("personalization") or "").strip()
    website = str(row.get("website") or "").strip()
    category = str(row.get("category") or "").strip()

    return {
        "company_name": company_name,
        "contact_name": contact_name,
        "contact_email": contact_email,
        "personalization": personalization,
        "website": website,
        "category": category,
    }


def has_meaningful_personalization(personalization: str) -> bool:
    """Проверяет, есть ли содержательный факт для персонализации."""
    if not personalization:
        return False
    lower = personalization.lower().strip()
    return lower not in NO_FACT_MARKERS and lower != "nan"


def build_prompt(company: Dict[str, str]) -> str:
    """Формирует промпт для генерации трёх писем в одном запросе."""
    contact_line = (
        f"Имя контакта: {company['contact_name']}"
        if company["contact_name"]
        else "Имя контакта: не указано (используй общее приветствие)"
    )

    if has_meaningful_personalization(company["personalization"]):
        fact_line = f"Персонализированный факт: {company['personalization']}"
        personalization_instruction = (
            "Используй персонализированный факт в первом письме (и при необходимости "
            "в follow-up), чтобы показать, что вы изучили компанию."
        )
    else:
        fact_line = "Персонализация: персонализация отсутствует"
        extra_context = []
        if company["category"]:
            extra_context.append(f"Сфера: {company['category']}")
        if company["website"]:
            extra_context.append(f"Сайт: {company['website']}")
        context = ", ".join(extra_context) if extra_context else "доп. данные не указаны"
        fact_line += f". Дополнительный контекст: {context}"
        personalization_instruction = (
            "Персонализация отсутствует — напиши универсальное, но вовлекающее письмо "
            "с упоминанием названия компании. Адаптируй тон под сферу, если она известна."
        )

    return f"""Ты — опытный B2B-копирайтер. Создай цепочку из трёх cold email писем на русском языке.

Компания: {company['company_name']}
{contact_line}
{fact_line}

Мы предлагаем: {OFFER_DESCRIPTION}

{personalization_instruction}

Структура цепочки:
1. Письмо 1 — первое обращение: короткое представление, ценность, мягкий CTA.
2. Письмо 2 — follow-up через несколько дней: напоминание, дополнительная ценность, другой угол.
3. Письмо 3 — финальное: короткое, уважительное закрытие цепочки, последний CTA.

Требования к каждому письму:
- Деловой, дружелюбный стиль, без излишнего пафоса.
- До 120 слов в теле письма.
- Тема письма — короткая, конкретная, без CAPS и спам-триггеров.
- Не используй шаблонные «Уважаемый господин» — если имя неизвестно, «Здравствуйте».
- Не выдумывай факты о компании, которых нет в данных.

Ответь СТРОГО в формате JSON без markdown-обёртки:
{{
  "email_1": {{"subject": "Тема 1", "body": "Текст 1"}},
  "email_2": {{"subject": "Тема 2", "body": "Текст 2"}},
  "email_3": {{"subject": "Тема 3", "body": "Текст 3"}}
}}"""


def extract_json_from_response(text: str) -> Dict[str, Any]:
    """Извлекает JSON из ответа LLM (убирает ```json блоки при необходимости)."""
    text = text.strip()
    # Попытка найти JSON в markdown-блоке
    match = re.search(r"```(?:json)?\s*([\{].*[\}])\s*```", text, re.DOTALL)
    if match:
        text = match.group(1)
    else:
        # Ищем первый { ... } в тексте
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1:
            text = text[start : end + 1]

    return json.loads(text)


def call_llm(client: OpenAI, prompt: str) -> Dict[str, Any]:
    """Вызов LLM с повторными попытками при ошибках."""
    last_error: Optional[Exception] = None

    for attempt in range(1, LLM_MAX_RETRIES + 1):
        try:
            response = client.chat.completions.create(
                model=LLM_MODEL,
                messages=[
                    {
                        "role": "system",
                        "content": "Ты помощник, который возвращает только валидный JSON.",
                    },
                    {"role": "user", "content": prompt},
                ],
                temperature=LLM_TEMPERATURE,
                timeout=LLM_TIMEOUT,
            )
            content = response.choices[0].message.content or ""
            return extract_json_from_response(content)
        except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
            last_error = exc
            logger.warning("Попытка %d: не удалось разобрать JSON: %s", attempt, exc)
        except Exception as exc:  # noqa: BLE001 — сетевые и API ошибки
            last_error = exc
            logger.warning("Попытка %d: ошибка API: %s", attempt, exc)

        if attempt < LLM_MAX_RETRIES:
            delay = LLM_RETRY_DELAY * attempt
            logger.info("Повтор через %.1f сек...", delay)
            time.sleep(delay)

    raise RuntimeError(f"LLM не ответил после {LLM_MAX_RETRIES} попыток: {last_error}")


def validate_emails_payload(data: Dict[str, Any]) -> Dict[str, str]:
    """Проверяет структуру JSON и возвращает плоский словарь для CSV."""
    result: Dict[str, str] = {}
    for i in range(1, 4):
        key = f"email_{i}"
        block = data.get(key)
        if not isinstance(block, dict):
            raise ValueError(f"Отсутствует или некорректен блок {key}")
        subject = str(block.get("subject", "")).strip()
        body = str(block.get("body", "")).strip()
        if not subject or not body:
            raise ValueError(f"Пустая тема или текст в {key}")
        result[f"email_{i}_subject"] = subject
        result[f"email_{i}_body"] = body
    return result


def load_existing_emails(path: Path) -> set[str]:
    """Возвращает множество company_name, уже присутствующих в emails.csv."""
    if not path.exists():
        return set()
    df = pd.read_csv(path, dtype=str).fillna("")
    if "company_name" not in df.columns:
        return set()
    return set(df["company_name"].str.strip())


def save_emails_row(path: Path, row: Dict[str, str], is_new_file: bool) -> None:
    """Добавляет одну строку в emails.csv (append или create)."""
    df = pd.DataFrame([row], columns=OUTPUT_COLUMNS)
    if is_new_file or not path.exists():
        df.to_csv(path, index=False, encoding="utf-8-sig")
    else:
        df.to_csv(path, mode="a", header=False, index=False, encoding="utf-8-sig")


def generate_for_companies(
    input_path: Path,
    output_path: Path,
    limit: Optional[int] = None,
    api_key: Optional[str] = None,
) -> None:
    """Основная логика генерации."""
    key = api_key or PROVOD_API_KEY
    if not key:
        raise SystemExit(
            "Укажите PROVOD_API_KEY в .env или переменной окружения."
        )

    if not input_path.exists():
        raise SystemExit(f"Файл не найден: {input_path}")

    companies_df = pd.read_csv(input_path, dtype=str).fillna("")
    existing = load_existing_emails(output_path)
    is_new_output = not output_path.exists()

    client = OpenAI(api_key=key, base_url=PROVOD_BASE_URL)

    processed = 0
    skipped = 0

    for _, row in companies_df.iterrows():
        if limit is not None and processed >= limit:
            break

        company = normalize_company_row(row)
        name = company["company_name"]

        if not name:
            logger.warning("Пропуск строки без названия компании")
            continue

        if name in existing:
            logger.info("Пропуск (уже в emails.csv): %s", name)
            skipped += 1
            continue

        if not company["contact_email"]:
            logger.warning(
                "Пропуск %s: не указан contact_email (добавьте email в CSV)",
                name,
            )
            skipped += 1
            continue

        logger.info("Генерация писем для: %s", name)
        prompt = build_prompt(company)

        try:
            raw = call_llm(client, prompt)
            emails = validate_emails_payload(raw)
        except Exception as exc:  # noqa: BLE001
            logger.error("Ошибка генерации для %s: %s", name, exc)
            continue

        out_row = {
            "company_name": name,
            "contact_email": company["contact_email"],
            **emails,
        }
        save_emails_row(output_path, out_row, is_new_output)
        is_new_output = False
        existing.add(name)
        processed += 1

        logger.info("Сохранено: %s", name)
        time.sleep(API_DELAY)

    logger.info(
        "Готово. Сгенерировано: %d, пропущено: %d. Результат: %s",
        processed,
        skipped,
        output_path,
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Генерация email-цепочек через LLM")
    parser.add_argument(
        "--input",
        "-i",
        default=COMPANIES_CSV,
        help="Путь к companies.csv",
    )
    parser.add_argument(
        "--output",
        "-o",
        default=EMAILS_CSV,
        help="Путь к emails.csv",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Максимум новых компаний для генерации",
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="API-ключ provod.ai (перекрывает .env)",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    generate_for_companies(
        Path(args.input),
        Path(args.output),
        limit=args.limit,
        api_key=args.api_key,
    )


if __name__ == "__main__":
    main()
