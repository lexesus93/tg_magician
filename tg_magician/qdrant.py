from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any

from qdrant_client import QdrantClient
from qdrant_client.http import models as qm


def point_uuid(chat_id: int, message_id: int) -> str:
    # Детерминированный UUID, чтобы upsert был идемпотентным.
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"tg://{chat_id}/{message_id}"))


def point_uuid_thread(thread_id: int, *, prefix: str = "tg-thread") -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{prefix}://{thread_id}"))

_COLL_SAFE_RE = re.compile(r"[\r\n]+")
DEFAULT_COLLECTION_PREFIX = "[TG-MAGICIAN]"


def collection_for_flow(flow_name: str, *, prefix: str = DEFAULT_COLLECTION_PREFIX) -> str:
    """Имя коллекции в Qdrant для потока.

    Формат: "[TG-MAGICIAN] <flow_name>"
    """
    base = (flow_name or "").strip()
    if not base:
        base = "flow"
    base = _COLL_SAFE_RE.sub(" ", base).strip()
    return f"{prefix} {base}"


def legacy_collection_for_flow(flow_name: str, *, prefix: str = DEFAULT_COLLECTION_PREFIX) -> str:
    """Старый формат имени коллекции (slug + hash)."""
    base = (flow_name or "").strip()
    if not base:
        base = "flow"
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", base).strip("_").lower()
    if not slug:
        slug = "flow"
    h = uuid.uuid5(uuid.NAMESPACE_URL, base).hex[:8]
    return f"{prefix}__{slug}__{h}"


# Backward-compat alias (до полного рефакторинга терминов)
def collection_for_channel(channel_name: str, *, prefix: str = "[tgmagician]") -> str:  # pragma: no cover
    return collection_for_flow(channel_name, prefix=prefix)


@dataclass(frozen=True)
class QdrantFacade:
    client: QdrantClient

    def ensure_collection(self, *, name: str, vector_size: int, distance: qm.Distance) -> None:
        exists = self.client.collection_exists(name)
        if exists:
            return
        self.client.create_collection(
            collection_name=name,
            vectors_config=qm.VectorParams(size=vector_size, distance=distance),
            optimizers_config=qm.OptimizersConfigDiff(
                default_segment_number=2,
                indexing_threshold=20000,
            ),
        )

    def upsert_points(
        self,
        *,
        collection: str,
        ids: list[str],
        vectors: list[list[float]],
        payloads: list[dict[str, Any]],
    ) -> None:
        self.client.upsert(
            collection_name=collection,
            points=qm.Batch(
                ids=ids,
                vectors=vectors,
                payloads=payloads,
            ),
        )

    def search(
        self,
        *,
        collection: str,
        vector: list[float],
        limit: int = 20,
        with_payload: bool = True,
    ) -> list[qm.ScoredPoint]:
        return self.client.search(
            collection_name=collection,
            query_vector=vector,
            limit=limit,
            with_payload=with_payload,
        )
