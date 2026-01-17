from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Iterable

import psycopg
from psycopg.rows import dict_row


SCHEMA_VERSION = 9


def connect(dsn: str) -> psycopg.Connection:
    conn = psycopg.connect(dsn, row_factory=dict_row)
    conn.execute("SET TIME ZONE 'UTC';")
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
    conn: psycopg.Connection,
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
        sql += " LIMIT %s"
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
                "UPDATE messages SET raw_json=NULL WHERE chat_id=%s AND message_id=%s;",
                (int(r["chat_id"]), int(r["message_id"])),
            )
    if bad:
        conn.commit()
    return bad


def init_db(conn: psycopg.Connection) -> None:
    # Защитим инициализацию схемы от гонок между воркерами.
    lock_key = 2147483647
    conn.execute("SELECT pg_advisory_lock(%s);", (lock_key,))
    try:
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
            conn.execute("INSERT INTO meta(key, value) VALUES('schema_version', '0')")
            current = 0
        else:
            try:
                current = int(str(row["value"]))
            except Exception:
                current = 0

        if current >= SCHEMA_VERSION:
            conn.commit()
            return

        def _has_column(table: str, column: str) -> bool:
            try:
                row = conn.execute(
                    """
                    SELECT 1
                    FROM information_schema.columns
                    WHERE table_schema='public' AND table_name=%s AND column_name=%s
                    LIMIT 1;
                    """,
                    (table, column),
                ).fetchone()
                return row is not None
            except Exception:
                return False

        def _add_column_if_missing(table: str, column: str, ddl: str) -> None:
            if _has_column(table, column):
                return
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl};")

        if current < 2:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS flows (
                    flow_id BIGSERIAL PRIMARY KEY,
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
                    flow_id BIGINT NOT NULL,
                    dialog_id BIGINT NOT NULL,
                    PRIMARY KEY(flow_id, dialog_id)
                );
                """
            )
            conn.execute("UPDATE meta SET value=%s WHERE key='schema_version';", ("2",))
            current = 2

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chats (
                chat_id BIGINT PRIMARY KEY,
                chat_type TEXT,
                title TEXT,
                username TEXT,
                last_ingested_message_id BIGINT
            );
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                last_name TEXT
            );
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                chat_id BIGINT NOT NULL,
                message_id BIGINT NOT NULL,
                date TEXT,
                sender_id BIGINT,
                text TEXT,
                reply_to_message_id BIGINT,
                fwd_from_chat_id BIGINT,
                fwd_from_message_id BIGINT,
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

        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_messages_chat_id
            ON messages(chat_id);
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS qdrant_index (
                chat_id BIGINT NOT NULL,
                message_id BIGINT NOT NULL,
                collection TEXT NOT NULL,
                model TEXT,
                embedded_at TEXT,
                PRIMARY KEY(chat_id, message_id, collection)
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS qdrant_thread_index (
                thread_id BIGINT NOT NULL,
                collection TEXT NOT NULL,
                model TEXT,
                embedded_at TEXT,
                PRIMARY KEY(thread_id, collection)
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS qdrant_kb_index (
                kb_kind TEXT NOT NULL,
                item_id BIGINT NOT NULL,
                collection TEXT NOT NULL,
                model TEXT,
                embedded_at TEXT,
                PRIMARY KEY(kb_kind, item_id, collection)
            );
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tg_dialogs (
                dialog_id BIGINT PRIMARY KEY,
                title TEXT,
                username TEXT,
                dialog_type TEXT,
                is_pinned INTEGER,
                unread_count INTEGER,
                raw_json TEXT,
                photo_id BIGINT
            );
            """
        )
        _add_column_if_missing("tg_dialogs", "photo_id", "photo_id BIGINT")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tg_folders (
                folder_id BIGINT PRIMARY KEY,
                title TEXT,
                raw_json TEXT
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tg_folder_dialogs (
                folder_id BIGINT NOT NULL,
                dialog_id BIGINT NOT NULL,
                PRIMARY KEY(folder_id, dialog_id)
            );
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS flows (
                flow_id BIGSERIAL PRIMARY KEY,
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
                flow_id BIGINT NOT NULL,
                dialog_id BIGINT NOT NULL,
                PRIMARY KEY(flow_id, dialog_id)
            );
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS kb_chunks (
                chunk_id BIGSERIAL PRIMARY KEY,
                flow_id BIGINT NOT NULL,
                chat_id BIGINT NOT NULL,
                start_message_id BIGINT NOT NULL,
                end_message_id BIGINT NOT NULL,
                message_count INTEGER NOT NULL,
                text TEXT NOT NULL,
                created_at TEXT
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS kb_threads (
                thread_id BIGSERIAL PRIMARY KEY,
                flow_id BIGINT NOT NULL,
                chat_id BIGINT NOT NULL,
                thread_type TEXT NOT NULL,
                window_start_message_id BIGINT NOT NULL,
                window_end_message_id BIGINT NOT NULL,
                start_message_id BIGINT NOT NULL,
                end_message_id BIGINT NOT NULL,
                message_count INTEGER NOT NULL,
                text TEXT NOT NULL,
                created_at TEXT
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS kb_thread_messages (
                thread_id BIGINT NOT NULL,
                chat_id BIGINT NOT NULL,
                message_id BIGINT NOT NULL,
                position INTEGER NOT NULL,
                link_type TEXT,
                PRIMARY KEY(thread_id, message_id)
            );
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_kb_thread_messages_thread
            ON kb_thread_messages(thread_id, position);
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS kb_summaries (
                summary_id BIGSERIAL PRIMARY KEY,
                flow_id BIGINT NOT NULL,
                chunk_id BIGINT NOT NULL,
                summary TEXT NOT NULL,
                created_at TEXT
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS kb_facts (
                fact_id BIGSERIAL PRIMARY KEY,
                flow_id BIGINT NOT NULL,
                chunk_id BIGINT NOT NULL,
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
                qa_id BIGSERIAL PRIMARY KEY,
                flow_id BIGINT NOT NULL,
                chunk_id BIGINT NOT NULL,
                question TEXT NOT NULL,
                answer TEXT NOT NULL,
                source_message_ids_json TEXT,
                created_at TEXT
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS kb_thread_summaries (
                summary_id BIGSERIAL PRIMARY KEY,
                flow_id BIGINT NOT NULL,
                thread_id BIGINT NOT NULL,
                summary TEXT NOT NULL,
                created_at TEXT
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS kb_thread_facts (
                fact_id BIGSERIAL PRIMARY KEY,
                flow_id BIGINT NOT NULL,
                thread_id BIGINT NOT NULL,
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
            CREATE TABLE IF NOT EXISTS kb_thread_qa (
                qa_id BIGSERIAL PRIMARY KEY,
                flow_id BIGINT NOT NULL,
                thread_id BIGINT NOT NULL,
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
                flow_id BIGINT NOT NULL,
                chat_id BIGINT NOT NULL,
                last_message_id BIGINT NOT NULL,
                updated_at TEXT,
                PRIMARY KEY(flow_id, chat_id)
            );
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tg_dialog_preview_meta (
                dialog_id BIGINT PRIMARY KEY,
                refreshed_at TEXT
            );
            """
        )

        if current < 3:
            conn.execute("UPDATE meta SET value=%s WHERE key='schema_version';", ("3",))
            current = 3
        if current < 4:
            conn.execute("UPDATE meta SET value=%s WHERE key='schema_version';", ("4",))
            current = 4
        if current < 5:
            from .pipelines import DEFAULT_PIPELINE_KEY

            _add_column_if_missing("flows", "pipeline_key", "pipeline_key TEXT")
            conn.execute(
                "UPDATE flows SET pipeline_key=%s WHERE pipeline_key IS NULL OR TRIM(pipeline_key)='';",
                (DEFAULT_PIPELINE_KEY,),
            )
            conn.execute("UPDATE meta SET value=%s WHERE key='schema_version';", ("5",))
            current = 5
        if current < 6:
            _add_column_if_missing("flows", "collection_id", "collection_id TEXT")
            rows = conn.execute(
                "SELECT flow_id FROM flows WHERE collection_id IS NULL OR TRIM(collection_id)='';"
            ).fetchall()
            for r in rows:
                fid = int(r["flow_id"])
                conn.execute(
                    "UPDATE flows SET collection_id=%s WHERE flow_id=%s;",
                    (str(uuid.uuid4()), fid),
                )
            conn.execute("UPDATE meta SET value=%s WHERE key='schema_version';", ("6",))
            current = 6
        if current < 7:
            conn.execute("UPDATE meta SET value=%s WHERE key='schema_version';", ("7",))
            current = 7
        if current < 8:
            conn.execute("UPDATE meta SET value=%s WHERE key='schema_version';", ("8",))
            current = 8
        if current < 9:
            conn.execute("UPDATE meta SET value=%s WHERE key='schema_version';", ("9",))
            current = 9

        conn.commit()
    finally:
        try:
            conn.execute("SELECT pg_advisory_unlock(%s);", (lock_key,))
        except Exception:
            pass


def upsert_chat(
    conn: psycopg.Connection,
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
        VALUES(%s, %s, %s, %s, %s)
        ON CONFLICT(chat_id) DO UPDATE SET
            chat_type=excluded.chat_type,
            title=excluded.title,
            username=excluded.username,
            last_ingested_message_id=COALESCE(excluded.last_ingested_message_id, chats.last_ingested_message_id);
        """,
        (chat_id, chat_type, title, username, last_ingested_message_id),
    )


def get_last_ingested_message_id(conn: psycopg.Connection, chat_id: int) -> int | None:
    row = conn.execute(
        "SELECT last_ingested_message_id FROM chats WHERE chat_id=%s",
        (chat_id,),
    ).fetchone()
    if row is None:
        return None
    return row["last_ingested_message_id"]


def set_last_ingested_message_id(conn: psycopg.Connection, chat_id: int, message_id: int) -> None:
    conn.execute(
        """
        INSERT INTO chats(chat_id, last_ingested_message_id)
        VALUES(%s, %s)
        ON CONFLICT(chat_id) DO UPDATE SET last_ingested_message_id=excluded.last_ingested_message_id;
        """,
        (chat_id, message_id),
    )


def upsert_user(
    conn: psycopg.Connection,
    *,
    user_id: int,
    username: str | None,
    first_name: str | None,
    last_name: str | None,
) -> None:
    conn.execute(
        """
        INSERT INTO users(user_id, username, first_name, last_name)
        VALUES(%s, %s, %s, %s)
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
    conn: psycopg.Connection,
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
            INSERT INTO messages(
                chat_id, message_id, date, sender_id, text,
                reply_to_message_id, fwd_from_chat_id, fwd_from_message_id, raw_json
            ) VALUES(%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT(chat_id, message_id) DO NOTHING;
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
    conn: psycopg.Connection,
    *,
    collection: str,
    flow_id: int | None = None,
    limit: int | None = None,
    force: bool = False,
) -> Iterable[dict[str, Any]]:
    if flow_id is None:
        if force:
            sql = """
            SELECT m.*
            FROM messages m
            WHERE COALESCE(TRIM(m.text), '') <> ''
            ORDER BY m.chat_id, m.message_id
            """
            base_params = ()
        else:
            sql = """
            SELECT m.*
            FROM messages m
            LEFT JOIN qdrant_index qi
              ON qi.chat_id=m.chat_id AND qi.message_id=m.message_id AND qi.collection=%s
            WHERE qi.chat_id IS NULL
              AND COALESCE(TRIM(m.text), '') <> ''
            ORDER BY m.chat_id, m.message_id
            """
            base_params = (collection,)
    else:
        if force:
            sql = """
            SELECT m.*
            FROM messages m
            JOIN flow_dialogs fd
              ON fd.dialog_id=m.chat_id AND fd.flow_id=%s
            WHERE COALESCE(TRIM(m.text), '') <> ''
            ORDER BY m.chat_id, m.message_id
            """
            base_params = (flow_id,)
        else:
            sql = """
            SELECT m.*
            FROM messages m
            JOIN flow_dialogs fd
              ON fd.dialog_id=m.chat_id AND fd.flow_id=%s
            LEFT JOIN qdrant_index qi
              ON qi.chat_id=m.chat_id AND qi.message_id=m.message_id AND qi.collection=%s
            WHERE qi.chat_id IS NULL
              AND COALESCE(TRIM(m.text), '') <> ''
            ORDER BY m.chat_id, m.message_id
            """
            base_params = (flow_id, collection)
    if limit is not None:
        sql += " LIMIT %s"
        params = (*base_params, limit)
    else:
        params = base_params
    yield from conn.execute(sql, params)


def iter_threads_for_index(
    conn: psycopg.Connection,
    *,
    collection: str,
    flow_id: int | None = None,
    limit: int | None = None,
    force: bool = False,
) -> Iterable[dict[str, Any]]:
    if flow_id is None:
        if force:
            sql = """
            SELECT t.*
            FROM kb_threads t
            ORDER BY t.thread_id
            """
            base_params = ()
        else:
            sql = """
            SELECT t.*
            FROM kb_threads t
            LEFT JOIN qdrant_thread_index qi
              ON qi.thread_id=t.thread_id AND qi.collection=%s
            WHERE qi.thread_id IS NULL
            ORDER BY t.thread_id
            """
            base_params = (collection,)
    else:
        if force:
            sql = """
            SELECT t.*
            FROM kb_threads t
            WHERE t.flow_id=%s
            ORDER BY t.thread_id
            """
            base_params = (flow_id,)
        else:
            sql = """
            SELECT t.*
            FROM kb_threads t
            LEFT JOIN qdrant_thread_index qi
              ON qi.thread_id=t.thread_id AND qi.collection=%s
            WHERE t.flow_id=%s
              AND qi.thread_id IS NULL
            ORDER BY t.thread_id
            """
            base_params = (collection, flow_id)
    if limit is not None:
        sql += " LIMIT %s"
        params = (*base_params, limit)
    else:
        params = base_params
    yield from conn.execute(sql, params)


def mark_indexed(
    conn: psycopg.Connection,
    *,
    chat_id: int,
    message_id: int,
    collection: str,
    model: str | None,
    embedded_at: str | None,
) -> None:
    conn.execute(
        """
        INSERT INTO qdrant_index(chat_id, message_id, collection, model, embedded_at)
        VALUES(%s, %s, %s, %s, %s)
        ON CONFLICT(chat_id, message_id, collection) DO UPDATE SET
            model=excluded.model,
            embedded_at=excluded.embedded_at;
        """,
        (chat_id, message_id, collection, model, embedded_at),
    )


def mark_thread_indexed(
    conn: psycopg.Connection,
    *,
    thread_id: int,
    collection: str,
    model: str | None,
    embedded_at: str | None,
) -> None:
    conn.execute(
        """
        INSERT INTO qdrant_thread_index(thread_id, collection, model, embedded_at)
        VALUES(%s, %s, %s, %s)
        ON CONFLICT(thread_id, collection) DO UPDATE SET
            model=excluded.model,
            embedded_at=excluded.embedded_at;
        """,
        (thread_id, collection, model, embedded_at),
    )


def iter_kb_items_for_index(
    conn: psycopg.Connection,
    *,
    collection: str,
    flow_id: int | None = None,
    limit: int | None = None,
    force: bool = False,
) -> Iterable[dict[str, Any]]:
    params: list[Any] = []
    items: list[dict[str, Any]] = []

    def _load(kind: str, sql: str, base_params: list[Any]) -> None:
        rows = list(conn.execute(sql, base_params))
        for r in rows:
            row = dict(r)
            row["kb_kind"] = kind
            items.append(row)

    if flow_id is None:
        if force:
            params = []
            _load(
                "summary",
                """
                SELECT s.summary_id AS item_id, s.flow_id, s.thread_id, s.summary AS text, s.created_at
                FROM kb_thread_summaries s
                ORDER BY s.summary_id;
                """,
                params,
            )
            _load(
                "fact",
                """
                SELECT f.fact_id AS item_id, f.flow_id, f.thread_id, f.fact_text AS text,
                       f.fact_type, f.entities_json, f.source_message_ids_json, f.created_at
                FROM kb_thread_facts f
                ORDER BY f.fact_id;
                """,
                params,
            )
            _load(
                "qa",
                """
                SELECT q.qa_id AS item_id, q.flow_id, q.thread_id, q.question, q.answer,
                       q.source_message_ids_json, q.created_at
                FROM kb_thread_qa q
                ORDER BY q.qa_id;
                """,
                params,
            )
        else:
            params = [collection]
            _load(
                "summary",
                """
                SELECT s.summary_id AS item_id, s.flow_id, s.thread_id, s.summary AS text, s.created_at
                FROM kb_thread_summaries s
                LEFT JOIN qdrant_kb_index qi
                  ON qi.kb_kind='summary' AND qi.item_id=s.summary_id AND qi.collection=%s
                WHERE qi.item_id IS NULL
                ORDER BY s.summary_id;
                """,
                params,
            )
            _load(
                "fact",
                """
                SELECT f.fact_id AS item_id, f.flow_id, f.thread_id, f.fact_text AS text,
                       f.fact_type, f.entities_json, f.source_message_ids_json, f.created_at
                FROM kb_thread_facts f
                LEFT JOIN qdrant_kb_index qi
                  ON qi.kb_kind='fact' AND qi.item_id=f.fact_id AND qi.collection=%s
                WHERE qi.item_id IS NULL
                ORDER BY f.fact_id;
                """,
                params,
            )
            _load(
                "qa",
                """
                SELECT q.qa_id AS item_id, q.flow_id, q.thread_id, q.question, q.answer,
                       q.source_message_ids_json, q.created_at
                FROM kb_thread_qa q
                LEFT JOIN qdrant_kb_index qi
                  ON qi.kb_kind='qa' AND qi.item_id=q.qa_id AND qi.collection=%s
                WHERE qi.item_id IS NULL
                ORDER BY q.qa_id;
                """,
                params,
            )
    else:
        if force:
            params = [flow_id]
            _load(
                "summary",
                """
                SELECT s.summary_id AS item_id, s.flow_id, s.thread_id, s.summary AS text, s.created_at
                FROM kb_thread_summaries s
                WHERE s.flow_id=%s
                ORDER BY s.summary_id;
                """,
                params,
            )
            _load(
                "fact",
                """
                SELECT f.fact_id AS item_id, f.flow_id, f.thread_id, f.fact_text AS text,
                       f.fact_type, f.entities_json, f.source_message_ids_json, f.created_at
                FROM kb_thread_facts f
                WHERE f.flow_id=%s
                ORDER BY f.fact_id;
                """,
                params,
            )
            _load(
                "qa",
                """
                SELECT q.qa_id AS item_id, q.flow_id, q.thread_id, q.question, q.answer,
                       q.source_message_ids_json, q.created_at
                FROM kb_thread_qa q
                WHERE q.flow_id=%s
                ORDER BY q.qa_id;
                """,
                params,
            )
        else:
            params = [collection, flow_id]
            _load(
                "summary",
                """
                SELECT s.summary_id AS item_id, s.flow_id, s.thread_id, s.summary AS text, s.created_at
                FROM kb_thread_summaries s
                LEFT JOIN qdrant_kb_index qi
                  ON qi.kb_kind='summary' AND qi.item_id=s.summary_id AND qi.collection=%s
                WHERE s.flow_id=%s
                  AND qi.item_id IS NULL
                ORDER BY s.summary_id;
                """,
                params,
            )
            _load(
                "fact",
                """
                SELECT f.fact_id AS item_id, f.flow_id, f.thread_id, f.fact_text AS text,
                       f.fact_type, f.entities_json, f.source_message_ids_json, f.created_at
                FROM kb_thread_facts f
                LEFT JOIN qdrant_kb_index qi
                  ON qi.kb_kind='fact' AND qi.item_id=f.fact_id AND qi.collection=%s
                WHERE f.flow_id=%s
                  AND qi.item_id IS NULL
                ORDER BY f.fact_id;
                """,
                params,
            )
            _load(
                "qa",
                """
                SELECT q.qa_id AS item_id, q.flow_id, q.thread_id, q.question, q.answer,
                       q.source_message_ids_json, q.created_at
                FROM kb_thread_qa q
                LEFT JOIN qdrant_kb_index qi
                  ON qi.kb_kind='qa' AND qi.item_id=q.qa_id AND qi.collection=%s
                WHERE q.flow_id=%s
                  AND qi.item_id IS NULL
                ORDER BY q.qa_id;
                """,
                params,
            )

    if not items:
        return iter([])
    if limit is not None:
        items = items[: int(limit)]
    return iter(items)


def mark_kb_indexed(
    conn: psycopg.Connection,
    *,
    kb_kind: str,
    item_id: int,
    collection: str,
    model: str | None,
    embedded_at: str | None,
) -> None:
    conn.execute(
        """
        INSERT INTO qdrant_kb_index(kb_kind, item_id, collection, model, embedded_at)
        VALUES(%s, %s, %s, %s, %s)
        ON CONFLICT(kb_kind, item_id, collection) DO UPDATE SET
            model=excluded.model,
            embedded_at=excluded.embedded_at;
        """,
        (kb_kind, item_id, collection, model, embedded_at),
    )
