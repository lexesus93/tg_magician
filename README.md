# tg-magician

Локальный индексатор переписок Telegram для построения базы знаний:

- **Сбор данных**: Telegram (Telethon) → Postgres
- **Семантический слой**: эмбеддинги (отдельный сервис `POST /embed`) + поиск в **Qdrant** (удалённо)
- **Ответы/агрегации**: **vLLM** (удалённо, OpenAI-compatible)

## Что это даёт

- Цепочки обсуждений **внутри чатов**: `reply_to`, темы (topics), пересылки
- Склейка обсуждений **между чатами**: через семантические связи (Qdrant) + эвристики (время/участники/сущности)
- “Продвинутые LLM-запросы” через RAG: ответ + ссылки на исходные сообщения

## Требования

- Python 3.11+ (рекомендуется 3.12)
- Postgres 14+
- Доступ к вашим сервисам:
  - Qdrant: `QDRANT_URL` (+ `QDRANT_API_KEY` если нужен)
  - vLLM (OpenAI API совместимый): `VLLM_BASE_URL`, `VLLM_CHAT_MODEL` (+ `VLLM_API_KEY` если нужен)
  - Embeddings-сервис (как в `embedding_server/app.py`): `EMBEDDINGS_BASE_URL`, `EMBEDDINGS_ENDPOINT=/embed`, `EMBEDDINGS_API_KEY_HEADER=X-Api-Key` (+ `EMBEDDINGS_API_KEY` если нужен). `EMBEDDINGS_MODEL` можно не задавать — сервис возьмёт дефолт.
- Telegram API credentials (`TELEGRAM_API_ID`, `TELEGRAM_API_HASH`) нужны **только** если вы используете ingest через Telegram API. Для импорта Telegram Desktop экспорта они не нужны.

## Быстрый старт (локально)

1) Создайте виртуальное окружение и установите зависимости:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

2) Скопируйте и заполните конфиг:

```bash
cp env.example .env
```

3) Инициализируйте Postgres:

```bash
python -m tg_magician init-db
```

4) Если у вас есть старая база SQLite — перенесите её один раз:

```bash
python -m tg_magician migrate-sqlite
```

5) Выгрузите сообщения:

```bash
python -m tg_magician ingest --limit-chats 10
```

Если код логина не приходит в Telegram (SentCodeTypeApp), используйте QR-логин:

```bash
python -m tg_magician ingest --limit-chats 10 --login qr
```

Либо (временный/быстрый путь) импортируйте экспорт Telegram Desktop (JSON):

- В Telegram Desktop: **Settings → Advanced → Export Telegram data**
- Выберите **Machine-readable JSON** (или JSON), отметьте нужные чаты/каналы
- Экспортируйте в папку, затем:

```bash
python -m tg_magician import-desktop "/path/to/telegram-export"
```

6) Проиндексируйте в Qdrant:

```bash
python -m tg_magician index
```

7) Задайте вопрос:

```bash
python -m tg_magician ask "О чём мы договаривались по проекту X в январе?"
```

## API-контроллер (для UI)

UI теперь работает через отдельный API-контроллер, а не через прямой запуск CLI.

Запуск локально:

```bash
python -m tg_magician.api_server
```

Проверка:

```bash
curl http://127.0.0.1:8088/health
```

Важно: авторизация Telegram хранится в файле сессии Telethon. В Docker это `.local/*.session`,
поэтому при первом запуске нужно залогиниться внутри контейнера:

```bash
docker compose exec -it tg-magician-telegram python -m tg_magician telegram-login
```

Для UI (API‑контроллера) используется отдельный файл сессии, чтобы не было блокировок:
`/app/.local/telethon-api.session`.

## Docker-сервисы (постоянные воркеры)

Воркеры выполняют регулярные операции, которые раньше запускались из карточки потока в UI:

- `tg-magician-api` — API‑контроллер для UI
- `tg-magician-telegram` — синк каталога и ingest новых сообщений
- `tg-magician-kb` — KB pipeline (`kb_split`)
- `tg-magician-index` — индексатор в Qdrant

Запуск:

```bash
docker compose up -d
```

Основные параметры через `.env`:

- `POSTGRES_DSN`
- `TELEGRAM_WATCH_INTERVAL_S`, `CATALOG_SYNC_INTERVAL_S`
- `KB_WORKER_INTERVAL_S`
- `INDEX_WORKER_INTERVAL_S`, `INDEX_THREADS`, `INDEX_KB`

## macOS UI (SwiftUI)

Если CLI неудобен, есть простой нативный UI-оркестратор (SwiftUI), который:

- редактирует `.env`
- вызывает API‑контроллер (`http://127.0.0.1:8088` по умолчанию)
- показывает вывод и умеет отображать QR (`tg://login?token=...`) для логина

Как запустить:

- Откройте `macos-ui/Package.swift` в Xcode
- Нажмите Run (⌘R)
- В Settings внутри UI укажите `Project path` на папку `tg-magician` и `API base URL`

Посмотреть, какие модели отдаёт vLLM:

```bash
python -m tg_magician models
```

Если vLLM ещё не поднят, можно проверить только retrieval:

```bash
python -m tg_magician retrieve "проект X январь договорились"
```

## Важно про приватность

Сообщения будут отправляться по сети в **Qdrant** (payload + вектора) и в **vLLM** (контекст для ответа).
Если это критично — используйте VPN/SSH-туннель и/или разворачивайте сервисы локально.
