from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

from .embeddings import EmbeddingServerClient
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


@dataclass
class Thread:
    chat_id: int
    thread_type: str
    window_start_message_id: int
    window_end_message_id: int
    start_message_id: int
    end_message_id: int
    message_ids: list[int]
    text: str
    link_types: dict[int, str]


def _iter_messages_for_flow(
    conn,
    *,
    flow_id: int,
    chat_id: int,
    last_message_id: int,
) -> Iterable[dict[str, Any]]:
    sql = """
    SELECT chat_id, message_id, date, sender_id, text, reply_to_message_id
    FROM messages
    WHERE chat_id=%s
      AND message_id>%s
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
            "reply_to_message_id": r["reply_to_message_id"],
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


def _messages_to_text(buf: list[dict[str, Any]]) -> tuple[int, int, str]:
    start_message_id = int(buf[0]["message_id"])
    end_message_id = int(buf[-1]["message_id"])
    lines: list[str] = []
    for r in buf:
        lines.append(
            f"[chat_id={r['chat_id']} msg_id={r['message_id']} "
            f"date={r['date']} sender_id={r['sender_id']}] {r['text']}"
        )
    text = "\n".join(lines)
    return start_message_id, end_message_id, text


def _build_chunk(buf: list[dict[str, Any]]) -> Chunk:
    chat_id = int(buf[0]["chat_id"])
    start_message_id, end_message_id, text = _messages_to_text(buf)
    return Chunk(
        chat_id=chat_id,
        start_message_id=start_message_id,
        end_message_id=end_message_id,
        message_count=len(buf),
        text=text,
    )


def _parse_message_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    s = str(value).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None


def _split_time_windows(messages: list[dict[str, Any]], *, gap_days: int) -> list[list[dict[str, Any]]]:
    if not messages:
        return []
    windows: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    last_dt: datetime | None = None
    gap = timedelta(days=gap_days)
    for m in messages:
        dt = _parse_message_dt(m.get("date"))
        if cur and last_dt is not None and dt is not None and (dt - last_dt) > gap:
            windows.append(cur)
            cur = []
        cur.append(m)
        last_dt = dt or last_dt
    if cur:
        windows.append(cur)
    return windows


def _cosine_sim(a: list[float], b: list[float]) -> float:
    dot = 0.0
    na = 0.0
    nb = 0.0
    for i in range(min(len(a), len(b))):
        av = float(a[i])
        bv = float(b[i])
        dot += av * bv
        na += av * av
        nb += bv * bv
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / math.sqrt(na * nb)


def _run_with_retries(
    *,
    label: str,
    fn: Callable[[], Any],
    attempts: int = 3,
    backoff_s: list[float] | None = None,
    log: Callable[[str], None] | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
    progress_msg: str | None = None,
) -> Any:
    backoff = backoff_s or [2.0, 5.0, 8.0]
    last_err: Exception | None = None
    for i in range(attempts):
        t0 = time.monotonic()
        if progress is not None and progress_msg:
            progress(
                {
                    "kind": "progress",
                    "stage": "kb",
                    "msg": f"{progress_msg} (attempt {i + 1}/{attempts})",
                }
            )
        if log is not None:
            log(f"[kb] {label} start attempt {i + 1}/{attempts}")
        try:
            out = fn()
            dt = time.monotonic() - t0
            if log is not None:
                log(f"[kb] {label} ok {dt:.2f}s")
            return out
        except Exception as e:
            last_err = e
            dt = time.monotonic() - t0
            if log is not None:
                log(f"[kb] {label} fail {dt:.2f}s err={e}")
            if i < attempts - 1:
                time.sleep(backoff[min(i, len(backoff) - 1)])
    if last_err is not None:
        raise last_err
    raise RuntimeError(f"{label} failed")


def _embed_messages(
    *,
    emb: EmbeddingServerClient,
    messages: list[dict[str, Any]],
    model: str | None,
    batch_size: int,
    normalize: bool,
    log: Callable[[str], None] | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
    progress_msg: str | None = None,
) -> dict[int, list[float]]:
    ids = [int(m["message_id"]) for m in messages]
    texts = [str(m.get("text") or "") for m in messages]
    out: dict[int, list[float]] = {}
    if not ids:
        return out
    total = len(texts)
    for i in range(0, len(texts), batch_size):
        t_batch = texts[i : i + batch_size]
        label = f"embeddings batch {i // batch_size + 1}/{(total + batch_size - 1) // batch_size}"
        v_batch = _run_with_retries(
            label=label,
            fn=lambda: emb.embed(
                texts=t_batch,
                model=model,
                batch_size=batch_size,
                normalize_embeddings=normalize,
            ),
            log=log,
            progress=progress,
            progress_msg=progress_msg,
        )
        for j, v in enumerate(v_batch):
            mid = ids[i + j]
            out[mid] = v
    return out


def _build_threads_for_window(
    messages: list[dict[str, Any]],
    *,
    emb: EmbeddingServerClient | None,
    embeddings_model: str | None,
    embeddings_batch_size: int,
    embeddings_normalize: bool,
    semantic_threshold: float,
    semantic_tail_size: int,
    log: Callable[[str], None] | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
    progress_msg: str | None = None,
) -> list[Thread]:
    if not messages:
        return []
    msg_by_id = {int(m["message_id"]): m for m in messages}
    children: dict[int, list[int]] = {}
    parents: dict[int, int] = {}
    for m in messages:
        mid = int(m["message_id"])
        rid = m.get("reply_to_message_id")
        if rid is None:
            continue
        try:
            rid_int = int(rid)
        except Exception:
            continue
        if rid_int in msg_by_id:
            parents[mid] = rid_int
            children.setdefault(rid_int, []).append(mid)

    has_child = set(children.keys())

    def _root_for(mid: int) -> int:
        cur = mid
        seen = set()
        while cur in parents and cur not in seen:
            seen.add(cur)
            cur = parents[cur]
        return cur

    groups: dict[int, list[int]] = {}
    for m in messages:
        mid = int(m["message_id"])
        if mid in parents or mid in has_child:
            root = _root_for(mid)
            groups.setdefault(root, []).append(mid)

    threads: list[Thread] = []
    window_start = int(messages[0]["message_id"])
    window_end = int(messages[-1]["message_id"])

    linked_message_ids: set[int] = set()
    for root, ids in groups.items():
        ordered = sorted(ids)
        linked_message_ids.update(ordered)
        link_types: dict[int, str] = {}
        for mid in ordered:
            link_types[mid] = "reply" if mid in parents else "root"
        buf = [msg_by_id[mid] for mid in ordered]
        start_mid, end_mid, text = _messages_to_text(buf)
        threads.append(
            Thread(
                chat_id=int(messages[0]["chat_id"]),
                thread_type="reply",
                window_start_message_id=window_start,
                window_end_message_id=window_end,
                start_message_id=start_mid,
                end_message_id=end_mid,
                message_ids=ordered,
                text=text,
                link_types=link_types,
            )
        )

    unlinked = [m for m in messages if int(m["message_id"]) not in linked_message_ids]
    unlinked_ids = [int(m["message_id"]) for m in unlinked]

    if emb is not None and unlinked_ids and threads:
        try:
            vec_map = _embed_messages(
                emb=emb,
                messages=messages,
                model=embeddings_model,
                batch_size=embeddings_batch_size,
                normalize=embeddings_normalize,
                log=log,
                progress=progress,
                progress_msg=progress_msg,
            )
        except Exception:
            vec_map = {}

        def _thread_tail_vec(thread: Thread) -> list[float] | None:
            tail_ids = thread.message_ids[-semantic_tail_size:]
            vecs = [vec_map.get(mid) for mid in tail_ids if vec_map.get(mid) is not None]
            if not vecs:
                return None
            size = len(vecs[0])
            acc = [0.0] * size
            for v in vecs:
                for i in range(size):
                    acc[i] += float(v[i])
            return [x / float(len(vecs)) for x in acc]

        thread_tails = [_thread_tail_vec(t) for t in threads]

        for mid in unlinked_ids:
            v = vec_map.get(mid)
            if v is None:
                continue
            best_idx: int | None = None
            best_score = 0.0
            for idx, t in enumerate(threads):
                tv = thread_tails[idx]
                if tv is None:
                    continue
                score = _cosine_sim(v, tv)
                if score > best_score:
                    best_score = score
                    best_idx = idx
            if best_idx is not None and best_score >= semantic_threshold:
                best_thread = threads[best_idx]
                best_thread.message_ids.append(mid)
                best_thread.message_ids.sort()
                best_thread.link_types[mid] = "implicit"
                buf = [msg_by_id[x] for x in best_thread.message_ids]
                start_mid, end_mid, text = _messages_to_text(buf)
                best_thread.start_message_id = start_mid
                best_thread.end_message_id = end_mid
                best_thread.text = text
                thread_tails[best_idx] = _thread_tail_vec(best_thread)
                linked_message_ids.add(mid)

    remaining = [m for m in messages if int(m["message_id"]) not in linked_message_ids]
    if remaining:
        ordered = [int(m["message_id"]) for m in remaining]
        ordered.sort()
        link_types = {mid: "background" for mid in ordered}
        buf = [msg_by_id[mid] for mid in ordered]
        start_mid, end_mid, text = _messages_to_text(buf)
        threads.append(
            Thread(
                chat_id=int(messages[0]["chat_id"]),
                thread_type="background",
                window_start_message_id=window_start,
                window_end_message_id=window_end,
                start_message_id=start_mid,
                end_message_id=end_mid,
                message_ids=ordered,
                text=text,
                link_types=link_types,
            )
        )

    return threads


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
    embeddings: EmbeddingServerClient | None = None,
    embeddings_model: str | None = None,
    embeddings_batch_size: int = 32,
    embeddings_normalize: bool = False,
    chunk_size: int = 30,
    max_chunks: int | None = None,
    use_threads: bool = True,
    window_gap_days: int = 14,
    semantic_threshold: float = 0.75,
    semantic_tail_size: int = 3,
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
            "SELECT dialog_id FROM flow_dialogs WHERE flow_id=%s ORDER BY dialog_id;",
            (flow_id,),
        )
    ]
    mode = "threads" if use_threads else "chunks"
    _log(
        f"[kb] flow='{flow_name}' dialogs={len(chats)} mode={mode} "
        f"chunk_size={chunk_size} window_gap_days={window_gap_days}"
    )
    if not chats:
        return stats

    for chat_id in chats:
        if should_cancel is not None and should_cancel():
            _log("[kb] cancelled")
            return stats
        chat_row = conn.execute(
            "SELECT last_ingested_message_id FROM chats WHERE chat_id=%s;",
            (chat_id,),
        ).fetchone()
        last_ingested_message_id = None
        if chat_row is not None:
            last_ingested_message_id = chat_row["last_ingested_message_id"]
        preview_row = conn.execute(
            "SELECT refreshed_at FROM tg_dialog_preview_meta WHERE dialog_id=%s;",
            (chat_id,),
        ).fetchone()
        row = conn.execute(
            "SELECT last_message_id FROM kb_flow_cursors WHERE flow_id=%s AND chat_id=%s;",
            (flow_id, chat_id),
        ).fetchone()
        last_message_id = int(row["last_message_id"]) if row else 0
        total_row = conn.execute(
            """
            SELECT COUNT(*) AS n, MIN(message_id) AS min_id, MAX(message_id) AS max_id
            FROM messages
            WHERE chat_id=%s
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
            WHERE chat_id=%s
              AND message_id>%s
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
                "[kb] предупреждение: похоже, в Postgres есть только превью "
                "(подтянуто через dialog-preview). Запустите Ingest flow для полной загрузки."
            )
        if msg_count == 0:
            continue

        msgs = list(
            _iter_messages_for_flow(
                conn,
                flow_id=flow_id,
                chat_id=chat_id,
                last_message_id=last_message_id,
            )
        )
        if use_threads:
            windows = _split_time_windows(msgs, gap_days=window_gap_days)
            cursor_message_id = int(last_message_id or 0)
            processed_messages = 0
            total_messages = len(msgs)
            total_windows = len(windows)
            for w_idx, w in enumerate(windows, start=1):
                if should_cancel is not None and should_cancel():
                    _log("[kb] cancelled")
                    return stats
                if progress is not None:
                    progress(
                        {
                            "kind": "progress",
                            "stage": "kb",
                            "done": processed_messages,
                            "total": total_messages,
                            "msg": f"flow={flow_name} chat={chat_id} window={w_idx}/{total_windows}",
                        }
                    )
                _log(
                    f"[kb] thread-window chat={chat_id} window={w_idx}/{total_windows} "
                    f"messages={len(w)} range={int(w[0]['message_id'])}..{int(w[-1]['message_id'])}"
                )
                threads = _build_threads_for_window(
                    w,
                    emb=embeddings,
                    embeddings_model=embeddings_model,
                    embeddings_batch_size=embeddings_batch_size,
                    embeddings_normalize=embeddings_normalize,
                    semantic_threshold=semantic_threshold,
                    semantic_tail_size=semantic_tail_size,
                    log=log,
                    progress=progress,
                    progress_msg=f"embeddings flow={flow_name} chat={chat_id} window={w_idx}/{total_windows}",
                )
                threads.sort(key=lambda t: t.start_message_id)
                for thread in threads:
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
                                "msg": f"flow={flow_name} chat={chat_id} msg={thread.end_message_id}",
                            }
                        )
                    _log(
                        f"[kb] thread chat={chat_id} type={thread.thread_type} "
                        f"messages={len(thread.message_ids)} range={thread.start_message_id}..{thread.end_message_id}"
                    )
                    created_at = _now_iso()
                    cur = conn.execute(
                        """
                        INSERT INTO kb_threads(
                            flow_id, chat_id, thread_type,
                            window_start_message_id, window_end_message_id,
                            start_message_id, end_message_id,
                            message_count, text, created_at
                        ) VALUES(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        RETURNING thread_id;
                        """,
                        (
                            flow_id,
                            thread.chat_id,
                            thread.thread_type,
                            thread.window_start_message_id,
                            thread.window_end_message_id,
                            thread.start_message_id,
                            thread.end_message_id,
                            len(thread.message_ids),
                            thread.text,
                            created_at,
                        ),
                    )
                    row = cur.fetchone()
                    thread_id = int(row["thread_id"]) if row is not None else 0
                    if not thread_id:
                        raise RuntimeError("Не удалось получить thread_id после INSERT")
                    for pos, mid in enumerate(thread.message_ids):
                        conn.execute(
                            """
                            INSERT INTO kb_thread_messages(
                                thread_id, chat_id, message_id, position, link_type
                            ) VALUES(%s, %s, %s, %s, %s);
                            """,
                            (
                                thread_id,
                                thread.chat_id,
                                mid,
                                pos,
                                thread.link_types.get(mid),
                            ),
                        )
                    stats["chunks"] += 1

                    payload_text = _run_with_retries(
                        label=f"llm thread_id={thread_id}",
                        fn=lambda: llm.chat_completions(
                            model=llm_model,
                            messages=_kb_prompt(thread.text),
                            temperature=0.1,
                            max_tokens=900,
                        ),
                        log=log,
                        progress=progress,
                        progress_msg=f"llm flow={flow_name} chat={chat_id} thread={thread_id}",
                    )
                    payload = _parse_json_payload(payload_text)
                    if not payload:
                        payload = {"summary": payload_text, "facts": [], "qa": []}

                    summary = str(payload.get("summary") or "").strip()
                    if summary:
                        conn.execute(
                            """
                            INSERT INTO kb_thread_summaries(flow_id, thread_id, summary, created_at)
                            VALUES(%s, %s, %s, %s);
                            """,
                            (flow_id, thread_id, summary, created_at),
                        )
                        stats["summaries"] += 1

                    for f in payload.get("facts") or []:
                        fact_text = str(f.get("text") or "").strip()
                        if not fact_text:
                            continue
                        conn.execute(
                            """
                            INSERT INTO kb_thread_facts(
                                flow_id, thread_id, fact_text, fact_type,
                                entities_json, source_message_ids_json, created_at
                            ) VALUES(%s, %s, %s, %s, %s, %s, %s);
                            """,
                            (
                                flow_id,
                                thread_id,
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
                            INSERT INTO kb_thread_qa(
                                flow_id, thread_id, question, answer,
                                source_message_ids_json, created_at
                            ) VALUES(%s, %s, %s, %s, %s, %s);
                            """,
                            (
                                flow_id,
                                thread_id,
                                question,
                                answer,
                                json.dumps(qa.get("source_message_ids") or [], ensure_ascii=False),
                                created_at,
                            ),
                        )
                        stats["qa"] += 1

                    cursor_message_id = max(cursor_message_id, thread.end_message_id)
                    processed_messages += len(thread.message_ids)
                    conn.execute(
                        """
                        INSERT INTO kb_flow_cursors(flow_id, chat_id, last_message_id, updated_at)
                        VALUES(%s, %s, %s, %s)
                        ON CONFLICT(flow_id, chat_id) DO UPDATE SET
                            last_message_id=excluded.last_message_id,
                            updated_at=excluded.updated_at;
                        """,
                        (flow_id, chat_id, cursor_message_id, created_at),
                    )
                    conn.commit()
        else:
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
                    ) VALUES(%s, %s, %s, %s, %s, %s, %s)
                    RETURNING chunk_id;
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
                row = cur.fetchone()
                chunk_id = int(row["chunk_id"]) if row is not None else 0
                if not chunk_id:
                    raise RuntimeError("Не удалось получить chunk_id после INSERT")
                stats["chunks"] += 1

                payload_text = _run_with_retries(
                    label=f"llm chunk_id={chunk_id}",
                    fn=lambda: llm.chat_completions(
                        model=llm_model,
                        messages=_kb_prompt(chunk.text),
                        temperature=0.1,
                        max_tokens=900,
                    ),
                    log=log,
                    progress=progress,
                    progress_msg=f"llm flow={flow_name} chat={chat_id} chunk={chunk_id}",
                )
                payload = _parse_json_payload(payload_text)
                if not payload:
                    payload = {"summary": payload_text, "facts": [], "qa": []}

                summary = str(payload.get("summary") or "").strip()
                if summary:
                    conn.execute(
                        """
                        INSERT INTO kb_summaries(flow_id, chunk_id, summary, created_at)
                        VALUES(%s, %s, %s, %s);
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
                        ) VALUES(%s, %s, %s, %s, %s, %s, %s);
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
                        ) VALUES(%s, %s, %s, %s, %s, %s);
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
                    VALUES(%s, %s, %s, %s)
                    ON CONFLICT(flow_id, chat_id) DO UPDATE SET
                        last_message_id=excluded.last_message_id,
                        updated_at=excluded.updated_at;
                    """,
                    (flow_id, chat_id, chunk.end_message_id, created_at),
                )
                conn.commit()

    return stats
