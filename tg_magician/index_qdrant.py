from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from typing import TypeVar

from qdrant_client import QdrantClient
from qdrant_client.http import models as qm

from . import db
from .embeddings import EmbeddingServerClient
from .qdrant import QdrantFacade, point_uuid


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
    embeddings_base_url: str,
    embeddings_api_key: str | None,
    embeddings_model: str | None,
    embeddings_endpoint: str = "/embed",
    embeddings_api_key_header: str = "X-Api-Key",
    embeddings_batch_size: int = 32,
    embeddings_normalize: bool = False,
    upsert_batch_size: int,
    limit: int | None,
) -> int:
    qdrant_client = QdrantClient(url=qdrant_url, api_key=qdrant_api_key)
    q = QdrantFacade(client=qdrant_client)
    emb = EmbeddingServerClient(
        base_url=embeddings_base_url,
        api_key=embeddings_api_key,
        endpoint=embeddings_endpoint,
        api_key_header=embeddings_api_key_header,
    )

    to_index = list(db.iter_messages_for_index(conn, collection=collection, flow_id=flow_id, limit=limit))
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
                    "chat_id": cid,
                    "message_id": mid,
                    "date": r["date"],
                    "sender_id": r["sender_id"],
                    "reply_to_message_id": r["reply_to_message_id"],
                    "fwd_from_chat_id": r["fwd_from_chat_id"],
                    "fwd_from_message_id": r["fwd_from_message_id"],
                    "text": r["text"],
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

