# Qdrant коллекция для Cursor

Этот документ описывает, какие сущности хранятся в одной коллекции Qdrant и как Cursor лучше всего работать с ними, когда в коллекции смешаны сообщения, цепочки и Knowledge Base.

## Сущности в коллекции

Все данные лежат в одной коллекции и различаются полем `kind`.

### message (сырые сообщения)

- `kind = "message"`
- Назначение: исходные тексты сообщений Telegram.
- Основной текст: `content` (дублирует `text`)

### thread (цепочки обсуждений)

- `kind = "thread"`
- Назначение: агрегированные цепочки (reply/background).
- Основной текст: `content` (текст цепочки)

### kb_summary (сводки)

- `kind = "kb_summary"`
- Назначение: краткая сводка цепочки.
- Основной текст: `content`

### kb_fact (факты)

- `kind = "kb_fact"`
- Назначение: структурированные факты.
- Основной текст: `content`
- Источники: `source_message_ids`

### kb_qa (вопросы/ответы)

- `kind = "kb_qa"`
- Назначение: Q/A по цепочке.
- Основной текст: `content` (формат `Q: ...\nA: ...`)
- Источники: `source_message_ids`

## Что важно для Cursor

Для работы с Knowledge Base Cursor должен опираться на:

- `kind` — определяет тип сущности.
- `content` — основной текст для retrieval и предпросмотра.
- `flow_name` — чтобы группировать результаты по потоку.
- `source_message_ids` — чтобы связывать факты/QA с исходными сообщениями.

## Поля payload (кратко)

### Общие

- `kind`, `flow_id`, `flow_name`, `text`, `content`

### message

- `chat_id`, `message_id`, `date`, `sender_id`, `reply_to_message_id`, `fwd_from_*`

### thread

- `thread_id`, `chat_id`, `thread_type`, `window_start_message_id`, `window_end_message_id`, `start_message_id`, `end_message_id`, `message_count`, `created_at`

### kb_fact / kb_qa

- `source_message_ids` (массив, уже распарсен)
- `source_message_ids_json` (строка JSON, исходный вид)

## Как фильтровать

Примеры фильтров по `kind`:

- Только KB: `kind in ["kb_summary","kb_fact","kb_qa"]`
- Только факты: `kind == "kb_fact"`
- Только Q/A: `kind == "kb_qa"`
- Только сообщения: `kind == "message"`

## Команды индексации

```bash
# Индекс сообщений
python -m tg_magician index --flow "ИмяПотока"

# Переиндексация сообщений (обновление kind/content)
python -m tg_magician index --flow "ИмяПотока" --reindex

# Индекс цепочек
python -m tg_magician index --flow "ИмяПотока" --threads

# Индекс KB (summary/facts/qa)
python -m tg_magician index --flow "ИмяПотока" --kb
```

## Примечания

- `--reindex` обновляет payload у старых поинтов и добавляет `kind`/`content`.
- KB хранится в той же коллекции, различаясь только `kind`.
