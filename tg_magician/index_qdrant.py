from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any
from typing import TypeVar

from qdrant_client import QdrantClient
from qdrant_client.http import models as qm

from . import db
from .embeddings import EmbeddingServerClient
from .qdrant import QdrantFacade, point_uuid, point_uuid_thread


def _now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


T = TypeVar("T")


def _chunks(items: list[T], size: int) -> list[list[T]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def index_messages(
    *,
    conn,
    qdrant_url: str,
    qdrant_api_key: str | None,
    collection: str,
    flow_id: int | None = None,
    flow_name: str | None = None,
    embeddings_base_url: str,
    embeddings_api_key: str | None,
    embeddings_model: str | None,
    embeddings_endpoint: str = "/embed",
    embeddings_api_key_header: str = "X-Api-Key",
    embeddings_batch_size: int = 32,
    embeddings_normalize: bool = False,
    upsert_batch_size: int,
    limit: int | None,
    force: bool = False,
) -> int:
    qdrant_client = QdrantClient(url=qdrant_url, api_key=qdrant_api_key)
    q = QdrantFacade(client=qdrant_client)
    emb = EmbeddingServerClient(
        base_url=embeddings_base_url,
        api_key=embeddings_api_key,
        endpoint=embeddings_endpoint,
        api_key_header=embeddings_api_key_header,
    )

    to_index = list(
        db.iter_messages_for_index(
            conn,
            collection=collection,
            flow_id=flow_id,
            limit=limit,
            force=force,
        )
    )
    if not to_index:
        return 0

    # Определим размерность вектора по первому батчу.
    sample_text = to_index[0]["text"]
    sample_vec = emb.embed(
        texts=[sample_text],
        model=embeddings_model,
        batch_size=embeddings_batch_size,
        normalize_embeddings=embeddings_normalize,
    )[0]
    q.ensure_collection(name=collection, vector_size=len(sample_vec), distance=qm.Distance.COSINE)

    indexed = 0
    for batch in _chunks(to_index, upsert_batch_size):
        texts = [r["text"] for r in batch]
        vecs = emb.embed(
            texts=texts,
            model=embeddings_model,
            batch_size=embeddings_batch_size,
            normalize_embeddings=embeddings_normalize,
        )

        ids: list[str] = []
        payloads: list[dict[str, Any]] = []
        for r in batch:
            cid = int(r["chat_id"])
            mid = int(r["message_id"])
            ids.append(point_uuid(cid, mid))
            payloads.append(
                {
                    "kind": "message",
                    "flow_id": flow_id,
                    "flow_name": flow_name,
                    "chat_id": cid,
                    "message_id": mid,
                    "date": r["date"],
                    "sender_id": r["sender_id"],
                    "reply_to_message_id": r["reply_to_message_id"],
                    "fwd_from_chat_id": r["fwd_from_chat_id"],
                    "fwd_from_message_id": r["fwd_from_message_id"],
                    "text": r["text"],
                    "content": r["text"],
                }
            )

        q.upsert_points(collection=collection, ids=ids, vectors=vecs, payloads=payloads)

        ts = _now_iso()
        for r in batch:
            db.mark_indexed(
                conn,
                chat_id=int(r["chat_id"]),
                message_id=int(r["message_id"]),
                collection=collection,
                model=embeddings_model,
                embedded_at=ts,
            )
        conn.commit()
        indexed += len(batch)

    return indexed


def index_threads(
    *,
    conn,
    qdrant_url: str,
    qdrant_api_key: str | None,
    collection: str,
    flow_id: int | None = None,
    flow_name: str | None = None,
    embeddings_base_url: str,
    embeddings_api_key: str | None,
    embeddings_model: str | None,
    embeddings_endpoint: str = "/embed",
    embeddings_api_key_header: str = "X-Api-Key",
    embeddings_batch_size: int = 32,
    embeddings_normalize: bool = False,
    upsert_batch_size: int,
    limit: int | None,
    force: bool = False,
) -> int:
    qdrant_client = QdrantClient(url=qdrant_url, api_key=qdrant_api_key)
    q = QdrantFacade(client=qdrant_client)
    emb = EmbeddingServerClient(
        base_url=embeddings_base_url,
        api_key=embeddings_api_key,
        endpoint=embeddings_endpoint,
        api_key_header=embeddings_api_key_header,
    )

    to_index = list(
        db.iter_threads_for_index(
            conn,
            collection=collection,
            flow_id=flow_id,
            limit=limit,
            force=force,
        )
    )
    if not to_index:
        return 0

    sample_text = to_index[0]["text"]
    sample_vec = emb.embed(
        texts=[sample_text],
        model=embeddings_model,
        batch_size=embeddings_batch_size,
        normalize_embeddings=embeddings_normalize,
    )[0]
    q.ensure_collection(name=collection, vector_size=len(sample_vec), distance=qm.Distance.COSINE)

    indexed = 0
    for batch in _chunks(to_index, upsert_batch_size):
        texts = [r["text"] for r in batch]
        vecs = emb.embed(
            texts=texts,
            model=embeddings_model,
            batch_size=embeddings_batch_size,
            normalize_embeddings=embeddings_normalize,
        )

        ids: list[str] = []
        payloads: list[dict[str, Any]] = []
        for r in batch:
            tid = int(r["thread_id"])
            ids.append(point_uuid_thread(tid))
            payloads.append(
                {
                    "kind": "thread",
                    "flow_id": int(r["flow_id"]),
                    "flow_name": flow_name,
                    "thread_id": tid,
                    "chat_id": int(r["chat_id"]),
                    "thread_type": r["thread_type"],
                    "window_start_message_id": int(r["window_start_message_id"]),
                    "window_end_message_id": int(r["window_end_message_id"]),
                    "start_message_id": int(r["start_message_id"]),
                    "end_message_id": int(r["end_message_id"]),
                    "message_count": int(r["message_count"]),
                    "created_at": r["created_at"],
                    "text": r["text"],
                    "content": r["text"],
                }
            )

        q.upsert_points(collection=collection, ids=ids, vectors=vecs, payloads=payloads)

        ts = _now_iso()
        for r in batch:
            db.mark_thread_indexed(
                conn,
                thread_id=int(r["thread_id"]),
                collection=collection,
                model=embeddings_model,
                embedded_at=ts,
            )
        conn.commit()
        indexed += len(batch)

    return indexed


def index_kb_items(
    *,
    conn,
    qdrant_url: str,
    qdrant_api_key: str | None,
    collection: str,
    flow_id: int | None = None,
    flow_name: str | None = None,
    embeddings_base_url: str,
    embeddings_api_key: str | None,
    embeddings_model: str | None,
    embeddings_endpoint: str = "/embed",
    embeddings_api_key_header: str = "X-Api-Key",
    embeddings_batch_size: int = 32,
    embeddings_normalize: bool = False,
    upsert_batch_size: int,
    limit: int | None,
    force: bool = False,
) -> int:
    qdrant_client = QdrantClient(url=qdrant_url, api_key=qdrant_api_key)
    q = QdrantFacade(client=qdrant_client)
    emb = EmbeddingServerClient(
        base_url=embeddings_base_url,
        api_key=embeddings_api_key,
        endpoint=embeddings_endpoint,
        api_key_header=embeddings_api_key_header,
    )

    to_index = list(
        db.iter_kb_items_for_index(
            conn,
            collection=collection,
            flow_id=flow_id,
            limit=limit,
            force=force,
        )
    )
    if not to_index:
        return 0

    def _kb_text(item: dict[str, Any]) -> str:
        kind = str(item.get("kb_kind") or "")
        if kind == "qa":
            q = str(item.get("question") or "").strip()
            a = str(item.get("answer") or "").strip()
            return f"Q: {q}\nA: {a}".strip()
        return str(item.get("text") or "")

    def _parse_json_list(raw: Any) -> list[Any]:
        if raw is None:
            return []
        if isinstance(raw, list):
            return raw
        try:
            data = json.loads(str(raw))
        except Exception:
            return []
        return data if isinstance(data, list) else []

    sample_text = _kb_text(to_index[0])
    sample_vec = emb.embed(
        texts=[sample_text],
        model=embeddings_model,
        batch_size=embeddings_batch_size,
        normalize_embeddings=embeddings_normalize,
    )[0]
    q.ensure_collection(name=collection, vector_size=len(sample_vec), distance=qm.Distance.COSINE)

    indexed = 0
    for batch in _chunks(to_index, upsert_batch_size):
        texts = [_kb_text(r) for r in batch]
        vecs = emb.embed(
            texts=texts,
            model=embeddings_model,
            batch_size=embeddings_batch_size,
            normalize_embeddings=embeddings_normalize,
        )

        ids: list[str] = []
        payloads: list[dict[str, Any]] = []
        for r in batch:
            kind = str(r.get("kb_kind") or "")
            item_id = int(r.get("item_id") or 0)
            ids.append(point_uuid_thread(item_id, prefix=f"kb-{kind}"))
            payload = {
                "kind": f"kb_{kind}",
                "item_id": item_id,
                "flow_id": int(r.get("flow_id") or 0),
                "flow_name": flow_name,
                "thread_id": int(r.get("thread_id") or 0),
                "created_at": r.get("created_at"),
                "text": _kb_text(r),
                "content": _kb_text(r),
            }
            if kind == "fact":
                payload["fact_type"] = r.get("fact_type")
                payload["entities_json"] = r.get("entities_json")
                payload["source_message_ids_json"] = r.get("source_message_ids_json")
                payload["entities"] = _parse_json_list(r.get("entities_json"))
                payload["source_message_ids"] = _parse_json_list(r.get("source_message_ids_json"))
            if kind == "qa":
                payload["question"] = r.get("question")
                payload["answer"] = r.get("answer")
                payload["source_message_ids_json"] = r.get("source_message_ids_json")
                payload["source_message_ids"] = _parse_json_list(r.get("source_message_ids_json"))
            payloads.append(payload)

        q.upsert_points(collection=collection, ids=ids, vectors=vecs, payloads=payloads)

        ts = _now_iso()
        for r in batch:
            db.mark_kb_indexed(
                conn,
                kb_kind=str(r.get("kb_kind") or ""),
                item_id=int(r.get("item_id") or 0),
                collection=collection,
                model=embeddings_model,
                embedded_at=ts,
            )
        conn.commit()
        indexed += len(batch)

    return indexed

