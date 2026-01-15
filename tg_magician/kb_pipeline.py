from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

from .openai_compat import OpenAICompatClient


def _now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


@dataclass(frozen=True)
class Chunk:
    chat_id: int
    start_message_id: int
    end_message_id: int
    message_count: int
    text: str


def _iter_messages_for_flow(
    conn,
    *,
    flow_id: int,
    chat_id: int,
    last_message_id: int,
) -> Iterable[dict[str, Any]]:
    sql = """
    SELECT chat_id, message_id, date, sender_id, text
    FROM messages
    WHERE chat_id=?
      AND message_id>?
      AND COALESCE(TRIM(text), '') <> ''
    ORDER BY message_id;
    """
    for r in conn.execute(sql, (chat_id, last_message_id)):
        yield {
            "chat_id": int(r["chat_id"]),
            "message_id": int(r["message_id"]),
            "date": r["date"],
            "sender_id": r["sender_id"],
            "text": r["text"],
        }


def _chunk_messages(
    messages: Iterable[dict[str, Any]],
    *,
    chunk_size: int,
) -> Iterable[Chunk]:
    buf: list[dict[str, Any]] = []
    for m in messages:
        buf.append(m)
        if len(buf) >= chunk_size:
            yield _build_chunk(buf)
            buf = []
    if buf:
        yield _build_chunk(buf)


def _build_chunk(buf: list[dict[str, Any]]) -> Chunk:
    chat_id = int(buf[0]["chat_id"])
    start_message_id = int(buf[0]["message_id"])
    end_message_id = int(buf[-1]["message_id"])
    lines: list[str] = []
    for r in buf:
        lines.append(
            f"[chat_id={r['chat_id']} msg_id={r['message_id']} "
            f"date={r['date']} sender_id={r['sender_id']}] {r['text']}"
        )
    text = "\n".join(lines)
    return Chunk(
        chat_id=chat_id,
        start_message_id=start_message_id,
        end_message_id=end_message_id,
        message_count=len(buf),
        text=text,
    )


def _kb_prompt(chunk_text: str) -> list[dict[str, Any]]:
    system = (
        "Ты извлекаешь знания из переписки. "
        "Верни строго JSON без Markdown и без пояснений. "
        "Схема: {"
        '"summary": string, '
        '"facts": ['
        '{"text": string, "type": string, "entities": [string], "source_message_ids": [int]}'
        "], "
        '"qa": ['
        '{"question": string, "answer": string, "source_message_ids": [int]}'
        "]"
        "}. "
        "Если чего-то нет, верни пустые массивы."
    )
    user = f"Переписка:\n{chunk_text}"
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def _parse_json_payload(text: str) -> dict[str, Any] | None:
    try:
        return json.loads(text)
    except Exception:
        return None


def run_kb_pipeline(
    *,
    conn,
    flow_id: int,
    flow_name: str,
    llm: OpenAICompatClient,
    llm_model: str,
    chunk_size: int = 30,
    max_chunks: int | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
    log: Callable[[str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> dict[str, int]:
    stats = {"chunks": 0, "summaries": 0, "facts": 0, "qa": 0}

    def _log(msg: str) -> None:
        if log is not None:
            log(msg)

    chats = [
        int(r["dialog_id"])
        for r in conn.execute(
            "SELECT dialog_id FROM flow_dialogs WHERE flow_id=? ORDER BY dialog_id;",
            (flow_id,),
        )
    ]
    _log(f"[kb] flow='{flow_name}' dialogs={len(chats)} chunk_size={chunk_size}")
    if not chats:
        return stats

    for chat_id in chats:
        if should_cancel is not None and should_cancel():
            _log("[kb] cancelled")
            return stats
        chat_row = conn.execute(
            "SELECT last_ingested_message_id FROM chats WHERE chat_id=?;",
            (chat_id,),
        ).fetchone()
        last_ingested_message_id = None
        if chat_row is not None:
            last_ingested_message_id = chat_row["last_ingested_message_id"]
        preview_row = conn.execute(
            "SELECT refreshed_at FROM tg_dialog_preview_meta WHERE dialog_id=?;",
            (chat_id,),
        ).fetchone()
        row = conn.execute(
            "SELECT last_message_id FROM kb_flow_cursors WHERE flow_id=? AND chat_id=?;",
            (flow_id, chat_id),
        ).fetchone()
        last_message_id = int(row["last_message_id"]) if row else 0
        total_row = conn.execute(
            """
            SELECT COUNT(*) AS n, MIN(message_id) AS min_id, MAX(message_id) AS max_id
            FROM messages
            WHERE chat_id=?
              AND COALESCE(TRIM(text), '') <> '';
            """,
            (chat_id,),
        ).fetchone()
        total_messages = int(total_row["n"] or 0)
        min_id = int(total_row["min_id"]) if total_row["min_id"] is not None else None
        max_id = int(total_row["max_id"]) if total_row["max_id"] is not None else None
        msg_count = conn.execute(
            """
            SELECT COUNT(*) AS n
            FROM messages
            WHERE chat_id=?
              AND message_id>?
              AND COALESCE(TRIM(text), '') <> '';
            """,
            (chat_id, last_message_id),
        ).fetchone()["n"]
        _log(
            "[kb] chat=%s last_message_id=%s new_messages=%s total=%s range=%s..%s"
            % (chat_id, last_message_id, msg_count, total_messages, min_id, max_id)
        )
        if (
            total_messages > 0
            and last_ingested_message_id is None
            and preview_row is not None
            and total_messages <= 50
        ):
            _log(
                "[kb] предупреждение: похоже, в SQLite есть только превью "
                "(подтянуто через dialog-preview). Запустите Ingest flow для полной загрузки."
            )
        if msg_count == 0:
            continue

        msgs = _iter_messages_for_flow(
            conn,
            flow_id=flow_id,
            chat_id=chat_id,
            last_message_id=last_message_id,
        )
        for chunk in _chunk_messages(msgs, chunk_size=chunk_size):
            if should_cancel is not None and should_cancel():
                _log("[kb] cancelled")
                return stats
            if max_chunks is not None and stats["chunks"] >= max_chunks:
                return stats
            if progress is not None:
                progress(
                    {
                        "kind": "progress",
                        "stage": "kb",
                        "done": stats["chunks"],
                        "msg": f"flow={flow_name} chat={chat_id} msg={chunk.end_message_id}",
                    }
                )
            _log(
                f"[kb] chunk chat={chat_id} messages={chunk.message_count} "
                f"range={chunk.start_message_id}..{chunk.end_message_id}"
            )
            created_at = _now_iso()
            cur = conn.execute(
                """
                INSERT INTO kb_chunks(
                    flow_id, chat_id, start_message_id, end_message_id,
                    message_count, text, created_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    flow_id,
                    chunk.chat_id,
                    chunk.start_message_id,
                    chunk.end_message_id,
                    chunk.message_count,
                    chunk.text,
                    created_at,
                ),
            )
            chunk_id = int(cur.lastrowid)
            stats["chunks"] += 1

            payload_text = llm.chat_completions(
                model=llm_model,
                messages=_kb_prompt(chunk.text),
                temperature=0.1,
                max_tokens=900,
            )
            payload = _parse_json_payload(payload_text)
            if not payload:
                payload = {"summary": payload_text, "facts": [], "qa": []}

            summary = str(payload.get("summary") or "").strip()
            if summary:
                conn.execute(
                    """
                    INSERT INTO kb_summaries(flow_id, chunk_id, summary, created_at)
                    VALUES(?, ?, ?, ?);
                    """,
                    (flow_id, chunk_id, summary, created_at),
                )
                stats["summaries"] += 1

            for f in payload.get("facts") or []:
                fact_text = str(f.get("text") or "").strip()
                if not fact_text:
                    continue
                conn.execute(
                    """
                    INSERT INTO kb_facts(
                        flow_id, chunk_id, fact_text, fact_type,
                        entities_json, source_message_ids_json, created_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        flow_id,
                        chunk_id,
                        fact_text,
                        str(f.get("type") or ""),
                        json.dumps(f.get("entities") or [], ensure_ascii=False),
                        json.dumps(f.get("source_message_ids") or [], ensure_ascii=False),
                        created_at,
                    ),
                )
                stats["facts"] += 1

            for qa in payload.get("qa") or []:
                question = str(qa.get("question") or "").strip()
                answer = str(qa.get("answer") or "").strip()
                if not question or not answer:
                    continue
                conn.execute(
                    """
                    INSERT INTO kb_qa(
                        flow_id, chunk_id, question, answer,
                        source_message_ids_json, created_at
                    ) VALUES(?, ?, ?, ?, ?, ?);
                    """,
                    (
                        flow_id,
                        chunk_id,
                        question,
                        answer,
                        json.dumps(qa.get("source_message_ids") or [], ensure_ascii=False),
                        created_at,
                    ),
                )
                stats["qa"] += 1

            conn.execute(
                """
                INSERT INTO kb_flow_cursors(flow_id, chat_id, last_message_id, updated_at)
                VALUES(?, ?, ?, ?)
                ON CONFLICT(flow_id, chat_id) DO UPDATE SET
                    last_message_id=excluded.last_message_id,
                    updated_at=excluded.updated_at;
                """,
                (flow_id, chat_id, chunk.end_message_id, created_at),
            )
            conn.commit()

    return stats
