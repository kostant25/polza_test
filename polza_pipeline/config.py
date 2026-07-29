"""Общая конфигурация проекта.

Переменные читаются из .env в корне проекта или из окружения.
"""

import os
from pathlib import Path

from dotenv import load_dotenv

# Загружаем .env из корня проекта
PROJECT_DIR = Path(__file__).resolve().parent.parent
BASE_DIR = PROJECT_DIR
load_dotenv(PROJECT_DIR / ".env")


def _get_bool(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).lower() in ("1", "true", "yes", "y", "on")

# --- Provod.ai / LLM ---
PROVOD_API_KEY = os.getenv("PROVOD_API_KEY", "")
PROVOD_BASE_URL = os.getenv("PROVOD_BASE_URL", "https://api.provod.ai/v1")
LLM_MODEL = os.getenv("LLM_MODEL", "deepseek/deepseek-v4-flash")
PROVOD_MODEL = os.getenv("PROVOD_MODEL", LLM_MODEL)
LLM_TEMPERATURE = float(os.getenv("LLM_TEMPERATURE", "0.7"))
LLM_MAX_RETRIES = int(os.getenv("LLM_MAX_RETRIES", "3"))
LLM_RETRY_DELAY = float(os.getenv("LLM_RETRY_DELAY", "2.0"))
LLM_TIMEOUT = int(os.getenv("LLM_TIMEOUT", "120"))
LLM_API_DELAY = float(os.getenv("LLM_API_DELAY", "1.0"))
LLM_MAX_COMPLETION_TOKENS = int(os.getenv("LLM_MAX_COMPLETION_TOKENS", "1500"))

# Описание продукта/услуги для промптов (настройте под ваш оффер)
OFFER_DESCRIPTION = os.getenv(
    "OFFER_DESCRIPTION",
    "платформу автоматизации маркетинга и персонализированных email-кампаний "
    "для B2B-компаний",
)

# --- Файлы ---
COMPANIES_CSV = os.getenv("COMPANIES_CSV", str(BASE_DIR / "companies.csv"))
PERSONALIZED_COMPANIES_CSV = os.getenv(
    "PERSONALIZED_COMPANIES_CSV",
    str(BASE_DIR / "companies_personalized.csv"),
)
EMAILS_CSV = os.getenv("EMAILS_CSV", str(BASE_DIR / "emails.csv"))
MAILING_DB = os.getenv("MAILING_DB", str(BASE_DIR / "mailing_state.db"))
MAILING_LOG = os.getenv("MAILING_LOG", str(BASE_DIR / "mailing.log"))

# --- Google Sheets upload ---
FOLDER_NAME = os.getenv("FOLDER_NAME", "Polza_Agency_Mailing")
SPREADSHEET_NAME = os.getenv("SPREADSHEET_NAME", "Mailing_Data")
CSV_MAPPING = os.getenv(
    "CSV_MAPPING",
    '{"companies.csv": "Companies", "emails.csv": "Emails", "state.csv": "State"}',
)
GOOGLE_CREDENTIALS_FILE = os.getenv("GOOGLE_CREDENTIALS_FILE", str(BASE_DIR / "credentials.json"))
GOOGLE_TOKEN_FILE = os.getenv("GOOGLE_TOKEN_FILE", str(BASE_DIR / "token.json"))
GOOGLE_UPLOAD_LOG = os.getenv("GOOGLE_UPLOAD_LOG", str(BASE_DIR / "upload.log"))

# --- 2GIS ---
DGIS_API_KEY = os.getenv("DGIS_API_KEY", "")
DGIS_BASE_URL = os.getenv("DGIS_BASE_URL", "https://catalog.api.2gis.com")
DGIS_CITY = os.getenv("DGIS_CITY", "Москва")
DGIS_LOCATION = os.getenv("DGIS_LOCATION", "37.617635,55.755814")
DGIS_CATEGORIES = tuple(
    category.strip()
    for category in os.getenv(
        "DGIS_CATEGORIES",
        "Маркетинговые услуги,IT-услуги,Консалтинг",
    ).split(",")
    if category.strip()
)
DGIS_PAGE_SIZE = int(os.getenv("DGIS_PAGE_SIZE", "10"))
DGIS_MAX_PAGES = int(os.getenv("DGIS_MAX_PAGES", "5"))
DGIS_TOTAL_LIMIT = int(os.getenv("DGIS_TOTAL_LIMIT", "50"))
DGIS_REQUEST_TIMEOUT = int(os.getenv("DGIS_REQUEST_TIMEOUT", "30"))
DGIS_REQUEST_DELAY = float(os.getenv("DGIS_REQUEST_DELAY", "1.2"))
DGIS_MAX_RETRIES = int(os.getenv("DGIS_MAX_RETRIES", "3"))
DGIS_ENRICH_CONTACTS = _get_bool("DGIS_ENRICH_CONTACTS", "true")

# --- Персонализация ---
PERSONALIZATION_LIMIT = int(os.getenv("PERSONALIZATION_LIMIT", str(DGIS_TOTAL_LIMIT)))
PERSONALIZATION_REQUEST_TIMEOUT = int(os.getenv("PERSONALIZATION_REQUEST_TIMEOUT", "15"))
PERSONALIZATION_REQUEST_DELAY = float(os.getenv("PERSONALIZATION_REQUEST_DELAY", "1.5"))
PERSONALIZATION_SEARCH_DELAY = float(os.getenv("PERSONALIZATION_SEARCH_DELAY", "2.0"))
PERSONALIZATION_MAX_TEXT_CHARS = int(os.getenv("PERSONALIZATION_MAX_TEXT_CHARS", "6000"))
PERSONALIZATION_MAX_PAGE_CHARS = int(os.getenv("PERSONALIZATION_MAX_PAGE_CHARS", "4000"))

# --- Генерация писем ---
EMAIL_GENERATION_LIMIT = os.getenv("EMAIL_GENERATION_LIMIT", "").strip()
EMAIL_GENERATION_LIMIT = int(EMAIL_GENERATION_LIMIT) if EMAIL_GENERATION_LIMIT else None

# --- Интервалы рассылки (в днях) ---
INTERVAL_1 = int(os.getenv("INTERVAL_1", "3"))   # после письма 1
INTERVAL_2 = int(os.getenv("INTERVAL_2", "5"))   # после письма 2

# Пауза перед повторной попыткой при ошибке SMTP (в часах)
ERROR_RETRY_HOURS = int(os.getenv("ERROR_RETRY_HOURS", "1"))
MAX_SEND_ERRORS = int(os.getenv("MAX_SEND_ERRORS", "3"))

# --- SMTP ---
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.yandex.ru")
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
SMTP_FROM = os.getenv("SMTP_FROM", SMTP_USER)
# true — SSL (порт 465), false — STARTTLS (обычно порт 587)
SMTP_USE_SSL = _get_bool("SMTP_USE_SSL", "true")
