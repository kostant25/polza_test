# Polza 2GIS Outreach Pipeline

Проект собирает компании из 2GIS, дополняет каждую компанию email и одним персонализированным фактом через ИИ, затем генерирует цепочку из трёх писем. Основной pipeline **не отправляет письма** — он только создаёт CSV-файлы.

## Что делает pipeline

1. `2GIS → companies.csv`  
   Собирает компании по категориям и городу через 2GIS Catalog API. При включённом `DGIS_ENRICH_CONTACTS=true` пытается дозаполнить телефон, сайт и email со страниц 2gis.ru.

2. `companies.csv → companies_personalized.csv`  
   Проверяет email, при необходимости ищет его на сайте компании, собирает текст с сайта или из DuckDuckGo и генерирует один проверяемый факт через Provod.ai.

3. `companies_personalized.csv → emails.csv`  
   На основе факта, сферы и описания оффера генерирует три письма для cold outreach.

Отправка находится в отдельном модуле `polza_pipeline.steps.send_emails` и не запускается из `main.py`.

## Структура проекта

```text
main.py                          # основной запуск pipeline
polza_pipeline/
  config.py                      # чтение .env и общие настройки
  pipeline.py                    # orchestration: сбор → факты → письма
  steps/
    scrape_2gis.py               # сбор компаний из 2GIS
    personalize_companies.py     # поиск email и генерация факта
    generate_emails.py           # генерация цепочек писем
    send_emails.py               # отдельная рассылка, не входит в pipeline
    test_send_email.py           # проверка SMTP
requirements.txt
.env.example
```

## Установка

```cmd
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
```

Заполните в `.env` минимум:

- `DGIS_API_KEY` — ключ 2GIS API.
- `PROVOD_API_KEY` — ключ Provod.ai/OpenAI-compatible API.
- `OFFER_DESCRIPTION` — описание вашего продукта для генерации писем.

SMTP-переменные нужны только если вы отдельно запускаете рассылку.

## Запуск полного pipeline без рассылки

```cmd
python main.py
```

После выполнения появятся/обновятся:

- `companies.csv`
- `companies_personalized.csv`
- `emails.csv`

## Полезные варианты запуска

Прогнать на маленьком лимите:

```cmd
python main.py --scrape-limit 5 --personalization-limit 5 --email-limit 5
```

Не собирать заново из 2GIS, а использовать существующий `companies.csv`:

```cmd
python main.py --skip-scrape
```

Использовать уже готовый `companies_personalized.csv` и только сгенерировать письма:

```cmd
python main.py --skip-scrape --skip-personalization
```

Отключить дозаполнение контактов со страниц 2gis.ru:

```cmd
python main.py --no-enrich
```

## Отдельные модули

Их можно запускать отдельно через `python -m`:

```cmd
python -m polza_pipeline.steps.scrape_2gis
python -m polza_pipeline.steps.personalize_companies
python -m polza_pipeline.steps.generate_emails
```

Рассылка отдельно, если она нужна:

```cmd
python -m polza_pipeline.steps.send_emails --dry-run
```

Без `--dry-run` письма будут отправляться через SMTP, если заполнены SMTP-настройки.

## Важные настройки `.env`

- `DGIS_CATEGORIES` — категории через запятую.
- `DGIS_TOTAL_LIMIT` — общий лимит компаний.
- `DGIS_MAX_PAGES` — максимум страниц на категорию.
- `PERSONALIZATION_LIMIT` — сколько компаний персонализировать.
- `EMAIL_GENERATION_LIMIT` — лимит генерации писем; пусто означает без отдельного лимита.
- `COMPANIES_CSV`, `PERSONALIZED_COMPANIES_CSV`, `EMAILS_CSV` — имена выходных файлов.
- `LLM_MODEL`/`PROVOD_MODEL`, `LLM_TEMPERATURE`, `LLM_TIMEOUT` — настройки модели.

## Безопасность

`.env` добавлен в `.gitignore`. Не коммитьте реальные API-ключи, SMTP-пароли и сгенерированные базы рассылки.
