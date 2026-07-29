#!/usr/bin/env python3
"""
Тестовая отправка одного письма для проверки SMTP-настроек.

По умолчанию отправляет на goduskospan@gmail.com.

Запуск:
  python test_send_email.py
  python test_send_email.py --to another@example.com
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime

from polza_pipeline.config import SMTP_FROM, SMTP_HOST, SMTP_PORT, SMTP_USE_SSL, SMTP_USER
from polza_pipeline.steps.send_emails import send_email

DEFAULT_TEST_RECIPIENT = "goduskospan@gmail.com"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger(__name__)


def build_test_message() -> tuple[str, str]:
    """Тема и текст тестового письма."""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    subject = "Тест рассылки polza_test — SMTP OK"
    body = (
        f"Это тестовое письмо из скрипта test_send_email.py.\n\n"
        f"Время отправки: {now}\n"
        f"SMTP: {SMTP_HOST}:{SMTP_PORT} "
        f"({'SSL' if SMTP_USE_SSL else 'STARTTLS'})\n"
        f"От: {SMTP_FROM}\n\n"
        "Если вы получили это письмо — настройки SMTP работают корректно."
    )
    return subject, body


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Тестовая отправка одного письма через SMTP"
    )
    parser.add_argument(
        "--to",
        default=DEFAULT_TEST_RECIPIENT,
        help=f"Адрес получателя (по умолчанию: {DEFAULT_TEST_RECIPIENT})",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    recipient = args.to.strip()

    if not SMTP_USER:
        raise SystemExit(
            "SMTP_USER не задан. Скопируйте .env.example в .env и укажите SMTP-настройки."
        )

    logger.info("Проверка SMTP:")
    logger.info("  Сервер: %s:%s (%s)", SMTP_HOST, SMTP_PORT,
                "SSL" if SMTP_USE_SSL else "STARTTLS")
    logger.info("  От: %s", SMTP_FROM)
    logger.info("  Кому: %s", recipient)

    subject, body = build_test_message()

    try:
        send_email(recipient, subject, body, dry_run=False)
        logger.info("Тест успешен. Проверьте почту: %s", recipient)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Ошибка отправки: %s", exc)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
