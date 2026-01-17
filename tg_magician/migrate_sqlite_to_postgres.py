from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Iterable

from .db import connect, init_db


@dataclass(frozen=True)
class MigrationStats:
    tables_copied: int
    rows_copied: int


_TABLES: list[tuple[str, list[str]]] = [
    ("meta", ["key", "value"]),
    ("chats", ["chat_id", "chat_type", "title", "username", "last_ingested_message_id"]),
    ("users", ["user_id", "username", "first_name", "last_name"]),
    (
        "messages",
        [
            "chat_id",
            "message_id",
            "date",
            "sender_id",
            "text",
            "reply_to_message_id",
            "fwd_from_chat_id",
            "fwd_from_message_id",
            "raw_json",
        ],
    ),
    ("qdrant_index", ["chat_id", "message_id", "collection", "model", "embedded_at"]),
    ("qdrant_thread_index", ["thread_id", "collection", "model", "embedded_at"]),
    ("qdrant_kb_index", ["kb_kind", "item_id", "collection", "model", "embedded_at"]),
    (
        "tg_dialogs",
        [
            "dialog_id",
            "title",
            "username",
            "dialog_type",
            "is_pinned",
            "unread_count",
            "raw_json",
            "photo_id",
        ],
    ),
    ("tg_folders", ["folder_id", "title", "raw_json"]),
    ("tg_folder_dialogs", ["folder_id", "dialog_id"]),
    ("flows", ["flow_id", "name", "created_at", "pipeline_key", "collection_id"]),
    ("flow_dialogs", ["flow_id", "dialog_id"]),
    (
        "kb_chunks",
        [
            "chunk_id",
            "flow_id",
            "chat_id",
            "start_message_id",
            "end_message_id",
            "message_count",
            "text",
            "created_at",
        ],
    ),
    (
        "kb_threads",
        [
            "thread_id",
            "flow_id",
            "chat_id",
            "thread_type",
            "window_start_message_id",
            "window_end_message_id",
            "start_message_id",
            "end_message_id",
            "message_count",
            "text",
            "created_at",
        ],
    ),
    ("kb_thread_messages", ["thread_id", "chat_id", "message_id", "position", "link_type"]),
    ("kb_summaries", ["summary_id", "flow_id", "chunk_id", "summary", "created_at"]),
    (
        "kb_facts",
        [
            "fact_id",
            "flow_id",
            "chunk_id",
            "fact_text",
            "fact_type",
            "entities_json",
            "source_message_ids_json",
            "created_at",
        ],
    ),
    ("kb_qa", ["qa_id", "flow_id", "chunk_id", "question", "answer", "source_message_ids_json", "created_at"]),
    ("kb_thread_summaries", ["summary_id", "flow_id", "thread_id", "summary", "created_at"]),
    (
        "kb_thread_facts",
        [
            "fact_id",
            "flow_id",
            "thread_id",
            "fact_text",
            "fact_type",
            "entities_json",
            "source_message_ids_json",
            "created_at",
        ],
    ),
    ("kb_thread_qa", ["qa_id", "flow_id", "thread_id", "question", "answer", "source_message_ids_json", "created_at"]),
    ("kb_flow_cursors", ["flow_id", "chat_id", "last_message_id", "updated_at"]),
    ("tg_dialog_preview_meta", ["dialog_id", "refreshed_at"]),
]


_SERIAL_TABLES: list[tuple[str, str]] = [
    ("flows", "flow_id"),
    ("kb_chunks", "chunk_id"),
    ("kb_threads", "thread_id"),
    ("kb_summaries", "summary_id"),
    ("kb_facts", "fact_id"),
    ("kb_qa", "qa_id"),
    ("kb_thread_summaries", "summary_id"),
    ("kb_thread_facts", "fact_id"),
    ("kb_thread_qa", "qa_id"),
]


def _sqlite_has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?;",
        (name,),
    ).fetchone()
    return row is not None


def _sqlite_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table});")}


def _iter_sqlite_rows(
    conn: sqlite3.Connection,
    table: str,
    columns: list[str],
    batch_size: int,
) -> Iterable[list[tuple]]:
    cols = ", ".join(columns)
    cur = conn.execute(f"SELECT {cols} FROM {table};")
    while True:
        batch = cur.fetchmany(batch_size)
        if not batch:
            break
        yield [tuple(r[c] for c in columns) for r in batch]


def migrate_sqlite_to_postgres(
    *,
    sqlite_path: str,
    postgres_dsn: str,
    batch_size: int = 1000,
) -> MigrationStats:
    sqlite_conn = sqlite3.connect(sqlite_path)
    sqlite_conn.row_factory = sqlite3.Row

    pg_conn = connect(postgres_dsn)
    init_db(pg_conn)

    tables_copied = 0
    rows_copied = 0

    for table, columns in _TABLES:
        if not _sqlite_has_table(sqlite_conn, table):
            continue
        sqlite_cols = _sqlite_columns(sqlite_conn, table)
        use_cols = [c for c in columns if c in sqlite_cols]
        if not use_cols:
            continue
        cols = ", ".join(use_cols)
        placeholders = ", ".join(["%s"] * len(use_cols))
        insert_sql = f"INSERT INTO {table}({cols}) VALUES ({placeholders}) ON CONFLICT DO NOTHING;"
        copied = 0
        for batch in _iter_sqlite_rows(sqlite_conn, table, use_cols, batch_size):
            if not batch:
                continue
            with pg_conn.cursor() as cur:
                cur.executemany(insert_sql, batch)
            pg_conn.commit()
            copied += len(batch)
        if copied:
            tables_copied += 1
            rows_copied += copied

    for table, column in _SERIAL_TABLES:
        row = pg_conn.execute(f"SELECT MAX({column}) AS max_id FROM {table};").fetchone()
        max_id = row["max_id"] if row is not None else None
        if max_id is None:
            pg_conn.execute(
                "SELECT setval(pg_get_serial_sequence(%s, %s), 1, false);",
                (table, column),
            )
        else:
            pg_conn.execute(
                "SELECT setval(pg_get_serial_sequence(%s, %s), %s, true);",
                (table, column, int(max_id)),
            )
    pg_conn.commit()

    sqlite_conn.close()
    pg_conn.close()

    return MigrationStats(tables_copied=tables_copied, rows_copied=rows_copied)
