from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable


SCHEMA_VERSION = 7


def _ensure_parent_dir(path: str) -> None:
    Path(path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)


def connect(sqlite_path: str) -> sqlite3.Connection:
    _ensure_parent_dir(sqlite_path)
    conn = sqlite3.connect(sqlite_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def _json_default(o: Any) -> Any:
    if isinstance(o, datetime):
        return o.isoformat()
    if hasattr(o, "isoformat") and callable(getattr(o, "isoformat")):
        try:
            return o.isoformat()
        except Exception:
            pass
    to_dict = getattr(o, "to_dict", None)
    if callable(to_dict):
        try:
            return to_dict()
        except Exception:
            pass
    return str(o)


def cleanup_broken_raw_json(
    conn: sqlite3.Connection,
    *,
    log: Callable[[str], None] | None = None,
    limit: int | None = None,
) -> int:
    def _log(msg: str) -> None:
        if log is not None:
            log(msg)

    sql = (
        "SELECT chat_id, message_id, raw_json FROM messages "
        "WHERE raw_json IS NOT NULL AND raw_json LIKE '%datetime.%'"
    )
    params: tuple[Any, ...] = ()
    if limit is not None:
        sql += " LIMIT ?"
        params = (int(limit),)

    bad = 0
    for r in conn.execute(sql, params):
        raw = r["raw_json"]
        if raw is None:
            continue
        try:
            json.loads(raw)
            continue
        except Exception as e:
            bad += 1
            _log(
                "[db] bad raw_json: chat_id=%s message_id=%s err=%s"
                % (r["chat_id"], r["message_id"], e)
            )
            conn.execute(
                "UPDATE messages SET raw_json=NULL WHERE chat_id=? AND message_id=?;",
                (int(r["chat_id"]), int(r["message_id"])),
            )
    if bad:
        conn.commit()
    return bad


def init_db(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )

    row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    if row is None:
        conn.execute("INSERT INTO meta(key, value) VALUES('schema_version', ?)", (str(SCHEMA_VERSION),))
        current = SCHEMA_VERSION
    else:
        try:
            current = int(str(row["value"]))
        except Exception:
            current = 0

    def _has_column(table: str, column: str) -> bool:
        try:
            cols = [str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table});")]
            return column in cols
        except Exception:
            return False

    def _add_column_if_missing(table: str, column: str, ddl: str) -> None:
        if _has_column(table, column):
            return
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl};")

    # --- миграции схемы ---
    if current < 2:
        # v1 -> v2: переименование нашей структуры "channel" -> "flow/поток"
        # channels -> flows, channel_dialogs -> flow_dialogs
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS flows (
                flow_id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                created_at TEXT,
                pipeline_key TEXT,
                collection_id TEXT
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS flow_dialogs (
                flow_id INTEGER NOT NULL,
                dialog_id INTEGER NOT NULL,
                PRIMARY KEY(flow_id, dialog_id)
            );
            """
        )
        # Перенос данных (если старые таблицы существуют)
        conn.execute(
            """
            INSERT OR IGNORE INTO flows(flow_id, name, created_at)
            SELECT channel_id, name, created_at FROM channels;
            """
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO flow_dialogs(flow_id, dialog_id)
            SELECT channel_id, dialog_id FROM channel_dialogs;
            """
        )
        conn.execute("DROP TABLE IF EXISTS channel_dialogs;")
        conn.execute("DROP TABLE IF EXISTS channels;")
        conn.execute("UPDATE meta SET value=? WHERE key='schema_version';", ("2",))
        current = 2

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS chats (
            chat_id INTEGER PRIMARY KEY,
            chat_type TEXT,
            title TEXT,
            username TEXT,
            last_ingested_message_id INTEGER
        );
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            last_name TEXT
        );
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS messages (
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            date TEXT,
            sender_id INTEGER,
            text TEXT,
            reply_to_message_id INTEGER,
            fwd_from_chat_id INTEGER,
            fwd_from_message_id INTEGER,
            raw_json TEXT,
            PRIMARY KEY(chat_id, message_id)
        );
        """
    )

    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_messages_chat_date
        ON messages(chat_id, date);
        """
    )

    # Для быстрых агрегатов (например, COUNT(*) по chat_id для UI).
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_messages_chat_id
        ON messages(chat_id);
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS qdrant_index (
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            collection TEXT NOT NULL,
            model TEXT,
            embedded_at TEXT,
            PRIMARY KEY(chat_id, message_id, collection)
        );
        """
    )

    # Каталог диалогов (для UI выбора): список диалогов + принадлежность папкам.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS tg_dialogs (
            dialog_id INTEGER PRIMARY KEY,
            title TEXT,
            username TEXT,
            dialog_type TEXT,
            is_pinned INTEGER,
            unread_count INTEGER,
            raw_json TEXT,
            photo_id INTEGER
        );
        """
    )
    # v2 -> v3: добавили photo_id для кэша аватарок (если БД старая — добавим колонку через ALTER TABLE).
    _add_column_if_missing("tg_dialogs", "photo_id", "photo_id INTEGER")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS tg_folders (
            folder_id INTEGER PRIMARY KEY,
            title TEXT,
            raw_json TEXT
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS tg_folder_dialogs (
            folder_id INTEGER NOT NULL,
            dialog_id INTEGER NOT NULL,
            PRIMARY KEY(folder_id, dialog_id)
        );
        """
    )

    # "Потоки" — ваша структура: набор выбранных диалогов.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS flows (
            flow_id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            created_at TEXT,
            pipeline_key TEXT,
            collection_id TEXT
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS flow_dialogs (
            flow_id INTEGER NOT NULL,
            dialog_id INTEGER NOT NULL,
            PRIMARY KEY(flow_id, dialog_id)
        );
        """
    )

    # KB pipeline: чанки, саммари, факты и Q/A
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS kb_chunks (
            chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,
            flow_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            start_message_id INTEGER NOT NULL,
            end_message_id INTEGER NOT NULL,
            message_count INTEGER NOT NULL,
            text TEXT NOT NULL,
            created_at TEXT
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS kb_summaries (
            summary_id INTEGER PRIMARY KEY AUTOINCREMENT,
            flow_id INTEGER NOT NULL,
            chunk_id INTEGER NOT NULL,
            summary TEXT NOT NULL,
            created_at TEXT
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS kb_facts (
            fact_id INTEGER PRIMARY KEY AUTOINCREMENT,
            flow_id INTEGER NOT NULL,
            chunk_id INTEGER NOT NULL,
            fact_text TEXT NOT NULL,
            fact_type TEXT,
            entities_json TEXT,
            source_message_ids_json TEXT,
            created_at TEXT
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS kb_qa (
            qa_id INTEGER PRIMARY KEY AUTOINCREMENT,
            flow_id INTEGER NOT NULL,
            chunk_id INTEGER NOT NULL,
            question TEXT NOT NULL,
            answer TEXT NOT NULL,
            source_message_ids_json TEXT,
            created_at TEXT
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS kb_flow_cursors (
            flow_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            last_message_id INTEGER NOT NULL,
            updated_at TEXT,
            PRIMARY KEY(flow_id, chat_id)
        );
        """
    )

    # Метаданные для превью-обновлений (последняя докачка из Telegram → SQLite)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS tg_dialog_preview_meta (
            dialog_id INTEGER PRIMARY KEY,
            refreshed_at TEXT
        );
        """
    )

    if current < 3:
        conn.execute("UPDATE meta SET value=? WHERE key='schema_version';", ("3",))
        current = 3
    if current < 4:
        conn.execute("UPDATE meta SET value=? WHERE key='schema_version';", ("4",))
        current = 4
    if current < 5:
        from .pipelines import DEFAULT_PIPELINE_KEY

        _add_column_if_missing("flows", "pipeline_key", "pipeline_key TEXT")
        conn.execute(
            "UPDATE flows SET pipeline_key=? WHERE pipeline_key IS NULL OR TRIM(pipeline_key)='';",
            (DEFAULT_PIPELINE_KEY,),
        )
        conn.execute("UPDATE meta SET value=? WHERE key='schema_version';", ("5",))
        current = 5
    if current < 6:
        _add_column_if_missing("flows", "collection_id", "collection_id TEXT")
        rows = conn.execute(
            "SELECT flow_id FROM flows WHERE collection_id IS NULL OR TRIM(collection_id)='';"
        ).fetchall()
        for r in rows:
            fid = int(r["flow_id"])
            conn.execute(
                "UPDATE flows SET collection_id=? WHERE flow_id=?;",
                (str(uuid.uuid4()), fid),
            )
        conn.execute("UPDATE meta SET value=? WHERE key='schema_version';", ("6",))
        current = 6
    if current < 7:
        conn.execute("UPDATE meta SET value=? WHERE key='schema_version';", ("7",))
        current = 7

    conn.commit()


def upsert_chat(
    conn: sqlite3.Connection,
    *,
    chat_id: int,
    chat_type: str | None,
    title: str | None,
    username: str | None,
    last_ingested_message_id: int | None,
) -> None:
    conn.execute(
        """
        INSERT INTO chats(chat_id, chat_type, title, username, last_ingested_message_id)
        VALUES(?, ?, ?, ?, ?)
        ON CONFLICT(chat_id) DO UPDATE SET
            chat_type=excluded.chat_type,
            title=excluded.title,
            username=excluded.username,
            last_ingested_message_id=COALESCE(excluded.last_ingested_message_id, chats.last_ingested_message_id);
        """,
        (chat_id, chat_type, title, username, last_ingested_message_id),
    )


def get_last_ingested_message_id(conn: sqlite3.Connection, chat_id: int) -> int | None:
    row = conn.execute(
        "SELECT last_ingested_message_id FROM chats WHERE chat_id=?",
        (chat_id,),
    ).fetchone()
    if row is None:
        return None
    return row["last_ingested_message_id"]


def set_last_ingested_message_id(conn: sqlite3.Connection, chat_id: int, message_id: int) -> None:
    conn.execute(
        """
        INSERT INTO chats(chat_id, last_ingested_message_id)
        VALUES(?, ?)
        ON CONFLICT(chat_id) DO UPDATE SET last_ingested_message_id=excluded.last_ingested_message_id;
        """,
        (chat_id, message_id),
    )


def upsert_user(
    conn: sqlite3.Connection,
    *,
    user_id: int,
    username: str | None,
    first_name: str | None,
    last_name: str | None,
) -> None:
    conn.execute(
        """
        INSERT INTO users(user_id, username, first_name, last_name)
        VALUES(?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            username=excluded.username,
            first_name=excluded.first_name,
            last_name=excluded.last_name;
        """,
        (user_id, username, first_name, last_name),
    )


@dataclass(frozen=True)
class MessageRow:
    chat_id: int
    message_id: int
    date: str | None
    sender_id: int | None
    text: str | None
    reply_to_message_id: int | None
    fwd_from_chat_id: int | None
    fwd_from_message_id: int | None
    raw_json: dict[str, Any] | None


def insert_messages(
    conn: sqlite3.Connection,
    rows: Iterable[MessageRow],
    *,
    log: Callable[[str], None] | None = None,
) -> int:
    def _log(msg: str) -> None:
        if log is not None:
            log(msg)

    cur = conn.cursor()
    n = 0
    for r in rows:
        raw_json = None
        if r.raw_json is not None:
            try:
                raw_json = json.dumps(r.raw_json, ensure_ascii=False, default=_json_default)
            except Exception as e:
                _log(
                    "[db] raw_json serialize error: chat_id=%s message_id=%s err=%s"
                    % (r.chat_id, r.message_id, e)
                )
                raw_json = None
        cur.execute(
            """
            INSERT OR IGNORE INTO messages(
                chat_id, message_id, date, sender_id, text,
                reply_to_message_id, fwd_from_chat_id, fwd_from_message_id, raw_json
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                r.chat_id,
                r.message_id,
                r.date,
                r.sender_id,
                r.text,
                r.reply_to_message_id,
                r.fwd_from_chat_id,
                r.fwd_from_message_id,
                raw_json,
            ),
        )
        n += cur.rowcount
    return n


def iter_messages_for_index(
    conn: sqlite3.Connection,
    *,
    collection: str,
    flow_id: int | None = None,
    limit: int | None = None,
) -> Iterable[sqlite3.Row]:
    if flow_id is None:
        sql = """
        SELECT m.*
        FROM messages m
        LEFT JOIN qdrant_index qi
          ON qi.chat_id=m.chat_id AND qi.message_id=m.message_id AND qi.collection=?
        WHERE qi.chat_id IS NULL
          AND COALESCE(TRIM(m.text), '') <> ''
        ORDER BY m.chat_id, m.message_id
        """
        base_params: tuple[Any, ...] = (collection,)
    else:
        # Индексация только по выбранному "потоку" (ваша структура):
        # фильтруем сообщения по chat_id ∈ flow_dialogs(dialog_id) для flow_id.
        sql = """
        SELECT m.*
        FROM messages m
        JOIN flow_dialogs fd
          ON fd.dialog_id=m.chat_id AND fd.flow_id=?
        LEFT JOIN qdrant_index qi
          ON qi.chat_id=m.chat_id AND qi.message_id=m.message_id AND qi.collection=?
        WHERE qi.chat_id IS NULL
          AND COALESCE(TRIM(m.text), '') <> ''
        ORDER BY m.chat_id, m.message_id
        """
        base_params = (flow_id, collection)
    if limit is not None:
        sql += " LIMIT ?"
        params = (*base_params, limit)
    else:
        params = base_params
    yield from conn.execute(sql, params)


def mark_indexed(
    conn: sqlite3.Connection,
    *,
    chat_id: int,
    message_id: int,
    collection: str,
    model: str | None,
    embedded_at: str | None,
) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO qdrant_index(chat_id, message_id, collection, model, embedded_at)
        VALUES(?, ?, ?, ?, ?);
        """,
        (chat_id, message_id, collection, model, embedded_at),
    )

