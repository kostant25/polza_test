#!/usr/bin/env python3
"""
Отправка email-цепочек с учётом интервалов и отслеживанием состояния в SQLite.

Предназначен для периодического запуска (cron / Task Scheduler, например раз в час).
При каждом запуске обрабатывает только компании, у которых next_send_date <= now.

Запуск:
  python send_emails.py
  python send_emails.py --dry-run   # без реальной отправки
"""

from __future__ import annotations

import argparse
import logging
import sqlite3
import smtplib
import sys
from datetime import datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from polza_pipeline.config import (
    EMAILS_CSV,
    ERROR_RETRY_HOURS,
    INTERVAL_1,
    INTERVAL_2,
    MAILING_DB,
    MAILING_LOG,
    MAX_SEND_ERRORS,
    SMTP_FROM,
    SMTP_HOST,
    SMTP_PASSWORD,
    SMTP_PORT,
    SMTP_USE_SSL,
    SMTP_USER,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(MAILING_LOG, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger(__name__)


def get_db_connection(db_path: Path) -> sqlite3.Connection:
    """Открывает соединение с SQLite и создаёт таблицу state при первом запуске."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS state (
            company_name TEXT PRIMARY KEY,
            contact_email TEXT NOT NULL,
            last_sent_email_number INTEGER NOT NULL DEFAULT 0,
            last_sent_date TIMESTAMP,
            next_send_date TIMESTAMP,
            error_count INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.commit()
    return conn


def sync_emails_to_db(conn: sqlite3.Connection, emails_path: Path) -> int:
    """
    Добавляет в БД компании из emails.csv, которых ещё нет в state.
    Возвращает количество новых записей.
    """
    if not emails_path.exists():
        logger.warning("Файл %s не найден — пропуск синхронизации", emails_path)
        return 0

    df = pd.read_csv(emails_path, dtype=str).fillna("")
    required = {"company_name", "contact_email"}
    if not required.issubset(df.columns):
        logger.error("emails.csv должен содержать колонки: %s", required)
        return 0

    added = 0
    for _, row in df.iterrows():
        company_name = str(row["company_name"]).strip()
        contact_email = str(row["contact_email"]).strip()
        if not company_name or not contact_email:
            continue

        existing = conn.execute(
            "SELECT 1 FROM state WHERE company_name = ?",
            (company_name,),
        ).fetchone()
        if existing:
            continue

        conn.execute(
            """
            INSERT INTO state (
                company_name, contact_email,
                last_sent_email_number, last_sent_date,
                next_send_date, error_count
            ) VALUES (?, ?, 0, NULL, NULL, 0)
            """,
            (company_name, contact_email),
        )
        added += 1
        logger.info("Добавлена в БД: %s <%s>", company_name, contact_email)

    conn.commit()
    return added


def load_email_content(
    emails_path: Path, company_name: str, email_number: int
) -> Tuple[str, str]:
    """Читает тему и текст письма из emails.csv для указанной компании."""
    df = pd.read_csv(emails_path, dtype=str).fillna("")
    match = df[df["company_name"].str.strip() == company_name]
    if match.empty:
        raise ValueError(f"Компания не найдена в emails.csv: {company_name}")

    row = match.iloc[0]
    subject_col = f"email_{email_number}_subject"
    body_col = f"email_{email_number}_body"
    subject = str(row.get(subject_col, "")).strip()
    body = str(row.get(body_col, "")).strip()
    if not subject or not body:
        raise ValueError(
            f"Пустое письмо {email_number} для {company_name}"
        )
    return subject, body


def send_email(to: str, subject: str, body: str, dry_run: bool = False) -> None:
    """
    Отправляет письмо через SMTP.
    dry_run=True — только логирует, без отправки.
    """
    if dry_run:
        logger.info("[DRY-RUN] Отправка к %s | Тема: %s", to, subject)
        return

    if not SMTP_USER or not SMTP_PASSWORD:
        raise RuntimeError(
            "Задайте SMTP_USER и SMTP_PASSWORD в .env"
        )

    msg = MIMEMultipart()
    msg["From"] = SMTP_FROM
    msg["To"] = to
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain", "utf-8"))

    if SMTP_USE_SSL:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30) as server:
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.sendmail(SMTP_FROM, [to], msg.as_string())
    else:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as server:
            server.starttls()
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.sendmail(SMTP_FROM, [to], msg.as_string())

    logger.info("Письмо отправлено: %s", to)


def calc_next_send_date(email_number: int, now: datetime) -> Optional[datetime]:
    """
    Рассчитывает дату следующей отправки после успешной отправки письма N.
    Письмо 3 — цепочка завершена, next_send_date = NULL.
    """
    if email_number == 1:
        return now + timedelta(days=INTERVAL_1)
    if email_number == 2:
        return now + timedelta(days=INTERVAL_2)
    return None  # после письма 3


def get_ready_companies(conn: sqlite3.Connection, now: datetime) -> List[sqlite3.Row]:
    """
    Компании, готовые к отправке:
    - error_count < MAX_SEND_ERRORS
    - last_sent_email_number < 3 (цепочка не завершена)
    - next_send_date IS NULL или next_send_date <= now
    """
    rows = conn.execute(
        """
        SELECT * FROM state
        WHERE error_count < ?
          AND last_sent_email_number < 3
          AND (next_send_date IS NULL OR next_send_date <= ?)
        ORDER BY
            CASE WHEN next_send_date IS NULL THEN 0 ELSE 1 END,
            next_send_date ASC
        """,
        (MAX_SEND_ERRORS, now.isoformat()),
    ).fetchall()
    return list(rows)


def update_success(
    conn: sqlite3.Connection,
    company_name: str,
    email_number: int,
    now: datetime,
) -> None:
    """Обновляет state после успешной отправки."""
    next_date = calc_next_send_date(email_number, now)
    conn.execute(
        """
        UPDATE state SET
            last_sent_email_number = ?,
            last_sent_date = ?,
            next_send_date = ?,
            error_count = 0
        WHERE company_name = ?
        """,
        (
            email_number,
            now.isoformat(),
            next_date.isoformat() if next_date else None,
            company_name,
        ),
    )
    conn.commit()


def update_error(
    conn: sqlite3.Connection,
    company_name: str,
    error_count: int,
    now: datetime,
) -> None:
    """Увеличивает error_count и откладывает отправку на ERROR_RETRY_HOURS."""
    new_count = error_count + 1
    retry_at = now + timedelta(hours=ERROR_RETRY_HOURS)
    conn.execute(
        """
        UPDATE state SET
            error_count = ?,
            next_send_date = ?
        WHERE company_name = ?
        """,
        (new_count, retry_at.isoformat(), company_name),
    )
    conn.commit()

    if new_count >= MAX_SEND_ERRORS:
        logger.error(
            "Компания %s помечена как проблемная (error_count=%d)",
            company_name,
            new_count,
        )


def process_mailing(
    emails_path: Path,
    db_path: Path,
    dry_run: bool = False,
) -> None:
    """Основной цикл: синхронизация БД и отправка готовых писем."""
    now = datetime.now()
    conn = get_db_connection(db_path)

    added = sync_emails_to_db(conn, emails_path)
    if added:
        logger.info("Синхронизация: добавлено %d новых компаний", added)

    ready = get_ready_companies(conn, now)
    if not ready:
        logger.info("Нет компаний для отправки на %s", now.isoformat())
        conn.close()
        return

    logger.info("Готово к отправке: %d компаний", len(ready))

    for row in ready:
        company_name = row["company_name"]
        contact_email = row["contact_email"]
        last_sent = int(row["last_sent_email_number"])
        error_count = int(row["error_count"])

        # Следующее письмо: 0→1, 1→2, 2→3
        email_number = last_sent + 1

        try:
            subject, body = load_email_content(
                emails_path, company_name, email_number
            )
            send_email(contact_email, subject, body, dry_run=dry_run)
            if not dry_run:
                update_success(conn, company_name, email_number, now)
            else:
                logger.info(
                    "[DRY-RUN] Успех: %s, письмо #%d",
                    company_name,
                    email_number,
                )
        except Exception as exc:  # noqa: BLE001 — SMTP и IO
            logger.exception(
                "Ошибка отправки для %s (письмо #%d): %s",
                company_name,
                email_number,
                exc,
            )
            if not dry_run:
                update_error(conn, company_name, error_count, now)

    conn.close()
    logger.info("Завершено.")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Рассылка email-цепочек")
    parser.add_argument(
        "--emails",
        default=EMAILS_CSV,
        help="Путь к emails.csv",
    )
    parser.add_argument(
        "--db",
        default=MAILING_DB,
        help="Путь к SQLite БД",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Не отправлять письма, только логировать",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    process_mailing(
        Path(args.emails),
        Path(args.db),
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    main()
