# tg-magician

Локальный индексатор переписок Telegram для построения базы знаний:

- **Сбор данных**: Telegram (Telethon) → локальная SQLite
- **Семантический слой**: эмбеддинги (отдельный сервис `POST /embed`) + поиск в **Qdrant** (удалённо)
- **Ответы/агрегации**: **vLLM** (удалённо, OpenAI-compatible)

## Что это даёт

- Цепочки обсуждений **внутри чатов**: `reply_to`, темы (topics), пересылки
- Склейка обсуждений **между чатами**: через семантические связи (Qdrant) + эвристики (время/участники/сущности)
- “Продвинутые LLM-запросы” через RAG: ответ + ссылки на исходные сообщения

## Требования

- Python 3.11+ (рекомендуется 3.12)
- Доступ к вашим сервисам:
  - Qdrant: `QDRANT_URL` (+ `QDRANT_API_KEY` если нужен)
  - vLLM (OpenAI API совместимый): `VLLM_BASE_URL`, `VLLM_CHAT_MODEL` (+ `VLLM_API_KEY` если нужен)
  - Embeddings-сервис (как в `embedding_server/app.py`): `EMBEDDINGS_BASE_URL`, `EMBEDDINGS_ENDPOINT=/embed`, `EMBEDDINGS_API_KEY_HEADER=X-Api-Key` (+ `EMBEDDINGS_API_KEY` если нужен). `EMBEDDINGS_MODEL` можно не задавать — сервис возьмёт дефолт.
- Telegram API credentials (`TELEGRAM_API_ID`, `TELEGRAM_API_HASH`) нужны **только** если вы используете ingest через Telegram API. Для импорта Telegram Desktop экспорта они не нужны.

## Быстрый старт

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

3) Инициализируйте локальную базу:

```bash
python -m tg_magician init-db
```

4) Выгрузите сообщения:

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

5) Проиндексируйте в Qdrant:

```bash
python -m tg_magician index
```

6) Задайте вопрос:

```bash
python -m tg_magician ask "О чём мы договаривались по проекту X в январе?"
```

## macOS UI (SwiftUI)

Если CLI неудобен, есть простой нативный UI-оркестратор (SwiftUI), который:

- редактирует `.env`
- запускает команды `python -m tg_magician ...`
- показывает вывод и умеет отображать QR (`tg://login?token=...`) для логина

Как запустить:

- Откройте `macos-ui/Package.swift` в Xcode
- Нажмите Run (⌘R)
- В Settings внутри UI укажите `Project path` на папку `tg-magician` и путь к `.venv/bin/activate`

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

