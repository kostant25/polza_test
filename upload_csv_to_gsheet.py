#!/usr/bin/env python3
"""Upload local CSV files to a Google Spreadsheet via OAuth 2.0.

The script uses an OAuth Desktop application, not a service account. On the
first run it opens a browser, asks for Drive/Sheets permissions, and stores the
refreshable token in token.json for later runs.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

import pandas as pd
from dotenv import load_dotenv
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.file",
]

DEFAULT_CSV_MAPPING = {
    "companies.csv": "Companies",
    "emails.csv": "Emails",
    "state.csv": "State",
}

DEFAULT_CREDENTIALS_FILE = "credentials.json"
DEFAULT_TOKEN_FILE = "token.json"
DEFAULT_LOG_FILE = "upload.log"

DriveService = Any
SheetsService = Any
T = TypeVar("T")


def setup_logging(log_file: str = DEFAULT_LOG_FILE) -> None:
    """Configure console and file logging."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(log_file, encoding="utf-8"),
        ],
    )


logger = logging.getLogger(__name__)


def with_retry(action: Callable[[], T], description: str, max_attempts: int = 5) -> T:
    """Run a Google API action with exponential backoff."""
    last_error: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return action()
        except HttpError as exc:
            last_error = exc
            status = getattr(exc.resp, "status", None)
            if status not in {429, 500, 502, 503, 504} or attempt == max_attempts:
                raise
        except OSError as exc:
            last_error = exc
            if attempt == max_attempts:
                raise

        delay = min(2 ** attempt, 30)
        logger.warning(
            "%s: ошибка, попытка %s/%s. Повтор через %s сек. Детали: %s",
            description,
            attempt,
            max_attempts,
            delay,
            last_error,
        )
        time.sleep(delay)

    raise RuntimeError(f"Не удалось выполнить действие: {description}") from last_error


def authenticate_google(
    credentials_file: str = DEFAULT_CREDENTIALS_FILE,
    token_file: str = DEFAULT_TOKEN_FILE,
) -> tuple[DriveService, SheetsService]:
    """Authorize via OAuth 2.0 and return Drive and Sheets services.

    credentials_file must be an OAuth Desktop client JSON downloaded from
    Google Cloud Console. token_file is created automatically after the first
    successful login.
    """
    creds: Credentials | None = None
    token_path = Path(token_file)
    credentials_path = Path(credentials_file)

    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            logger.info("Обновляем Google OAuth token: %s", token_path)
            creds.refresh(Request())
        else:
            if not credentials_path.exists():
                raise FileNotFoundError(
                    f"Не найден {credentials_path}. Скачайте OAuth Desktop credentials "
                    "из Google Cloud Console и сохраните файл рядом со скриптом."
                )
            logger.info("Первичная авторизация Google OAuth через браузер")
            flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), SCOPES)
            creds = flow.run_local_server(port=0)

        token_path.write_text(creds.to_json(), encoding="utf-8")
        logger.info("Token сохранён: %s", token_path)

    drive_service = build("drive", "v3", credentials=creds)
    sheets_service = build("sheets", "v4", credentials=creds)
    return drive_service, sheets_service


def _drive_query_literal(value: str) -> str:
    """Escape a string for Drive API q expressions."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def get_or_create_folder(drive_service: DriveService, folder_name: str) -> str:
    """Return a Drive folder ID, creating the folder when it does not exist."""
    safe_name = _drive_query_literal(folder_name)
    query = (
        "mimeType='application/vnd.google-apps.folder' "
        f"and name='{safe_name}' and trashed=false"
    )

    def find_folder() -> dict[str, Any]:
        return (
            drive_service.files()
            .list(q=query, spaces="drive", fields="files(id, name)", pageSize=10)
            .execute()
        )

    files = with_retry(find_folder, f"поиск папки {folder_name}").get("files", [])
    if files:
        folder_id = files[0]["id"]
        logger.info("Папка найдена: %s (%s)", folder_name, folder_id)
        return folder_id

    metadata = {
        "name": folder_name,
        "mimeType": "application/vnd.google-apps.folder",
    }

    def create_folder() -> dict[str, Any]:
        return drive_service.files().create(body=metadata, fields="id").execute()

    folder_id = with_retry(create_folder, f"создание папки {folder_name}")["id"]
    logger.info("Папка создана: %s (%s)", folder_name, folder_id)
    return folder_id


def get_or_create_spreadsheet(
    drive_service: DriveService,
    sheets_service: SheetsService,
    folder_id: str,
    spreadsheet_name: str,
    sheet_names: list[str],
) -> str:
    """Return spreadsheet ID and ensure all requested sheets exist."""
    safe_name = _drive_query_literal(spreadsheet_name)
    safe_folder = _drive_query_literal(folder_id)
    query = (
        "mimeType='application/vnd.google-apps.spreadsheet' "
        f"and name='{safe_name}' and '{safe_folder}' in parents and trashed=false"
    )

    def find_spreadsheet() -> dict[str, Any]:
        return (
            drive_service.files()
            .list(q=query, spaces="drive", fields="files(id, name)", pageSize=10)
            .execute()
        )

    files = with_retry(find_spreadsheet, f"поиск таблицы {spreadsheet_name}").get("files", [])
    if files:
        spreadsheet_id = files[0]["id"]
        logger.info("Таблица найдена: %s (%s)", spreadsheet_name, spreadsheet_id)
    else:
        metadata = {
            "name": spreadsheet_name,
            "mimeType": "application/vnd.google-apps.spreadsheet",
            "parents": [folder_id],
        }

        def create_spreadsheet() -> dict[str, Any]:
            return drive_service.files().create(body=metadata, fields="id").execute()

        spreadsheet_id = with_retry(
            create_spreadsheet,
            f"создание таблицы {spreadsheet_name}",
        )["id"]
        logger.info("Таблица создана: %s (%s)", spreadsheet_name, spreadsheet_id)

    ensure_sheets_exist(sheets_service, spreadsheet_id, sheet_names)
    return spreadsheet_id


def ensure_sheets_exist(
    sheets_service: SheetsService,
    spreadsheet_id: str,
    sheet_names: list[str],
) -> None:
    """Create missing worksheets in the spreadsheet."""

    def get_metadata() -> dict[str, Any]:
        return sheets_service.spreadsheets().get(spreadsheetId=spreadsheet_id).execute()

    metadata = with_retry(get_metadata, "получение структуры таблицы")
    existing = {
        sheet["properties"]["title"]
        for sheet in metadata.get("sheets", [])
        if "properties" in sheet
    }

    requests = [
        {"addSheet": {"properties": {"title": name}}}
        for name in sheet_names
        if name not in existing
    ]
    if not requests:
        logger.info("Все нужные листы уже существуют")
        return

    def batch_update() -> dict[str, Any]:
        return (
            sheets_service.spreadsheets()
            .batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": requests})
            .execute()
        )

    with_retry(batch_update, "создание недостающих листов")
    logger.info("Созданы листы: %s", ", ".join(req["addSheet"]["properties"]["title"] for req in requests))


def read_csv_as_text_values(csv_path: str) -> list[list[str]]:
    """Read CSV as text values preserving headers and empty cells."""
    path = Path(csv_path)
    if not path.exists():
        raise FileNotFoundError(f"CSV-файл не найден: {path}")
    if not path.is_file():
        raise OSError(f"Путь не является файлом: {path}")

    df = pd.read_csv(path, dtype=str, keep_default_na=False, encoding="utf-8-sig")
    return [df.columns.astype(str).tolist(), *df.astype(str).values.tolist()]


def upload_csv_to_sheet(
    sheets_service: SheetsService,
    spreadsheet_id: str,
    sheet_name: str,
    csv_path: str,
) -> None:
    """Clear a worksheet and upload CSV rows into it."""
    logger.info("Загрузка CSV: %s -> лист %s", csv_path, sheet_name)
    values = read_csv_as_text_values(csv_path)

    def clear_sheet() -> dict[str, Any]:
        return (
            sheets_service.spreadsheets()
            .values()
            .clear(spreadsheetId=spreadsheet_id, range=f"'{sheet_name}'", body={})
            .execute()
        )

    with_retry(clear_sheet, f"очистка листа {sheet_name}")

    def update_values() -> dict[str, Any]:
        return (
            sheets_service.spreadsheets()
            .values()
            .update(
                spreadsheetId=spreadsheet_id,
                range=f"'{sheet_name}'!A1",
                valueInputOption="RAW",
                body={"values": values},
            )
            .execute()
        )

    result = with_retry(update_values, f"запись данных в лист {sheet_name}")
    logger.info(
        "Лист %s обновлён: строк %s, ячеек %s",
        sheet_name,
        len(values),
        result.get("updatedCells", 0),
    )


def parse_csv_mapping(raw: str | None) -> dict[str, str]:
    """Parse CSV_MAPPING JSON from env/CLI or return defaults."""
    if not raw:
        return dict(DEFAULT_CSV_MAPPING)

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("CSV_MAPPING должен быть валидным JSON") from exc

    if isinstance(parsed, dict):
        mapping = {str(path): str(sheet) for path, sheet in parsed.items()}
    elif isinstance(parsed, list):
        mapping = {}
        for item in parsed:
            if isinstance(item, dict):
                csv_path = item.get("csv_path") or item.get("path")
                sheet_name = item.get("sheet_name") or item.get("sheet")
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                csv_path, sheet_name = item
            else:
                raise ValueError("CSV_MAPPING list должен содержать пары или объекты")
            if not csv_path or not sheet_name:
                raise ValueError("В CSV_MAPPING есть элемент без пути CSV или имени листа")
            mapping[str(csv_path)] = str(sheet_name)
    else:
        raise ValueError("CSV_MAPPING должен быть JSON-объектом или списком пар")

    if not mapping:
        raise ValueError("CSV_MAPPING пуст")
    return mapping


def upload_configured_csvs(
    folder_name: str,
    spreadsheet_name: str,
    csv_mapping: dict[str, str],
    credentials_file: str = DEFAULT_CREDENTIALS_FILE,
    token_file: str = DEFAULT_TOKEN_FILE,
) -> str:
    """Upload all configured CSV files and return the spreadsheet ID."""
    missing = [path for path in csv_mapping if not Path(path).is_file()]
    if missing:
        raise FileNotFoundError("Не найдены CSV-файлы: " + ", ".join(missing))

    drive_service, sheets_service = authenticate_google(credentials_file, token_file)
    folder_id = get_or_create_folder(drive_service, folder_name)
    spreadsheet_id = get_or_create_spreadsheet(
        drive_service,
        sheets_service,
        folder_id,
        spreadsheet_name,
        list(csv_mapping.values()),
    )

    for csv_path, sheet_name in csv_mapping.items():
        ensure_sheets_exist(sheets_service, spreadsheet_id, [sheet_name])
        upload_csv_to_sheet(sheets_service, spreadsheet_id, sheet_name, csv_path)

    logger.info("Готово. Spreadsheet ID: %s", spreadsheet_id)
    logger.info("URL: https://docs.google.com/spreadsheets/d/%s", spreadsheet_id)
    return spreadsheet_id


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Upload local CSV files to Google Sheets")
    parser.add_argument("--folder-name", default=os.getenv("FOLDER_NAME", "Polza_Agency_Mailing"))
    parser.add_argument("--spreadsheet-name", default=os.getenv("SPREADSHEET_NAME", "Mailing_Data"))
    parser.add_argument("--csv-mapping", default=os.getenv("CSV_MAPPING", ""))
    parser.add_argument("--credentials-file", default=os.getenv("GOOGLE_CREDENTIALS_FILE", DEFAULT_CREDENTIALS_FILE))
    parser.add_argument("--token-file", default=os.getenv("GOOGLE_TOKEN_FILE", DEFAULT_TOKEN_FILE))
    parser.add_argument("--log-file", default=os.getenv("GOOGLE_UPLOAD_LOG", DEFAULT_LOG_FILE))
    return parser.parse_args()


def main() -> None:
    load_dotenv()
    args = parse_args()
    setup_logging(args.log_file)

    mapping = parse_csv_mapping(args.csv_mapping)
    logger.info("Папка Google Drive: %s", args.folder_name)
    logger.info("Google Таблица: %s", args.spreadsheet_name)
    logger.info("CSV_MAPPING: %s", mapping)

    upload_configured_csvs(
        folder_name=args.folder_name,
        spreadsheet_name=args.spreadsheet_name,
        csv_mapping=mapping,
        credentials_file=args.credentials_file,
        token_file=args.token_file,
    )


if __name__ == "__main__":
    main()
