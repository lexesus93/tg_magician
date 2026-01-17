from __future__ import annotations

import signal
import time

from .config import get_settings
from .db import connect
from .index_qdrant import index_kb_items, index_messages, index_threads
from .qdrant import collection_for_flow


def _log(msg: str) -> None:
    print(f"[index-worker] {msg}", flush=True)


def main() -> None:
    settings = get_settings()
    conn = connect(settings.postgres_dsn)

    stop = {"flag": False}

    def _stop(*_args) -> None:
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    while not stop["flag"]:
        try:
            rows = conn.execute("SELECT flow_id, name FROM flows ORDER BY flow_id;").fetchall()
            if not rows:
                _log("нет потоков для индексации")
            for r in rows:
                if stop["flag"]:
                    break
                fid = int(r["flow_id"])
                name = str(r["name"])
                coll = collection_for_flow(name)
                _log(f"index messages: flow={name} coll={coll}")
                index_messages(
                    conn=conn,
                    qdrant_url=settings.qdrant_url,
                    qdrant_api_key=settings.qdrant_api_key,
                    collection=coll,
                    flow_id=fid,
                    flow_name=name,
                    embeddings_base_url=settings.resolved_embeddings_base_url(),
                    embeddings_api_key=settings.resolved_embeddings_api_key(),
                    embeddings_model=settings.embeddings_model,
                    embeddings_endpoint=settings.embeddings_endpoint,
                    embeddings_api_key_header=settings.embeddings_api_key_header,
                    embeddings_batch_size=settings.embeddings_batch_size,
                    embeddings_normalize=settings.embeddings_normalize,
                    upsert_batch_size=settings.qdrant_upsert_batch_size,
                    limit=None,
                    force=False,
                )

                if settings.index_threads:
                    _log(f"index threads: flow={name} coll={coll}")
                    index_threads(
                        conn=conn,
                        qdrant_url=settings.qdrant_url,
                        qdrant_api_key=settings.qdrant_api_key,
                        collection=coll,
                        flow_id=fid,
                        flow_name=name,
                        embeddings_base_url=settings.resolved_embeddings_base_url(),
                        embeddings_api_key=settings.resolved_embeddings_api_key(),
                        embeddings_model=settings.embeddings_model,
                        embeddings_endpoint=settings.embeddings_endpoint,
                        embeddings_api_key_header=settings.embeddings_api_key_header,
                        embeddings_batch_size=settings.embeddings_batch_size,
                        embeddings_normalize=settings.embeddings_normalize,
                        upsert_batch_size=settings.qdrant_upsert_batch_size,
                        limit=None,
                        force=False,
                    )

                if settings.index_kb:
                    _log(f"index kb: flow={name} coll={coll}")
                    index_kb_items(
                        conn=conn,
                        qdrant_url=settings.qdrant_url,
                        qdrant_api_key=settings.qdrant_api_key,
                        collection=coll,
                        flow_id=fid,
                        flow_name=name,
                        embeddings_base_url=settings.resolved_embeddings_base_url(),
                        embeddings_api_key=settings.resolved_embeddings_api_key(),
                        embeddings_model=settings.embeddings_model,
                        embeddings_endpoint=settings.embeddings_endpoint,
                        embeddings_api_key_header=settings.embeddings_api_key_header,
                        embeddings_batch_size=settings.embeddings_batch_size,
                        embeddings_normalize=settings.embeddings_normalize,
                        upsert_batch_size=settings.qdrant_upsert_batch_size,
                        limit=None,
                        force=False,
                    )
        except Exception as e:
            _log(f"ошибка цикла: {e}")

        if stop["flag"]:
            break
        time.sleep(max(1, int(settings.index_worker_interval_s)))

    _log("stopped")
    conn.close()


if __name__ == "__main__":
    main()
