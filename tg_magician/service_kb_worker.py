from __future__ import annotations

import signal
import time

from .config import get_settings
from .db import connect
from .embeddings import EmbeddingServerClient
from .kb_pipeline import run_kb_pipeline
from .llm_utils import resolve_vllm_chat_model
from .openai_compat import OpenAICompatClient


def _log(msg: str) -> None:
    print(f"[kb-worker] {msg}", flush=True)


def main() -> None:
    settings = get_settings()
    conn = connect(settings.postgres_dsn)

    stop = {"flag": False}

    def _stop(*_args) -> None:
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    llm = OpenAICompatClient(
        base_url=settings.vllm_base_url,
        api_key=settings.vllm_api_key,
        timeout_s=float(settings.vllm_timeout_s),
    )
    if not settings.vllm_chat_model:
        _log("VLLM_CHAT_MODEL не задан — беру первую модель из /v1/models")
    llm_model = resolve_vllm_chat_model(llm, settings.vllm_chat_model)
    if settings.vllm_warmup:
        _log("LLM warmup: start")
        t0 = time.monotonic()
        try:
            _ = llm.chat_completions(
                model=llm_model,
                messages=[{"role": "user", "content": settings.vllm_warmup_prompt}],
                temperature=0.0,
                max_tokens=max(1, int(settings.vllm_warmup_max_tokens)),
            )
            _log(f"LLM warmup: ok in {time.monotonic() - t0:.2f}s")
        except Exception as e:
            _log(f"LLM warmup: failed in {time.monotonic() - t0:.2f}s err={e}")
    emb = EmbeddingServerClient(
        base_url=settings.resolved_embeddings_base_url(),
        api_key=settings.resolved_embeddings_api_key(),
        timeout_s=float(settings.embeddings_timeout_s),
        endpoint=settings.embeddings_endpoint,
        api_key_header=settings.embeddings_api_key_header,
    )

    while not stop["flag"]:
        try:
            rows = conn.execute(
                "SELECT flow_id, name FROM flows WHERE pipeline_key=%s ORDER BY flow_id;",
                ("kb_split",),
            ).fetchall()
            if not rows:
                _log("нет потоков для kb_split")
            for r in rows:
                if stop["flag"]:
                    break
                fid = int(r["flow_id"])
                name = str(r["name"])
                _log(f"run pipeline: flow={name}")
                cursor_row = conn.execute(
                    "SELECT COUNT(*) AS n FROM kb_flow_cursors WHERE flow_id=%s;",
                    (fid,),
                ).fetchone()
                cursor_count = int(cursor_row["n"] or 0) if cursor_row is not None else 0
                if cursor_count == 0:
                    _log(f"CursorEmpty: flow_id={fid} ({name}) → full reprocess")
                run_kb_pipeline(
                    conn=conn,
                    flow_id=fid,
                    flow_name=name,
                    llm=llm,
                    llm_model=llm_model,
                    embeddings=emb,
                    embeddings_model=settings.embeddings_model,
                    embeddings_batch_size=settings.embeddings_batch_size,
                    embeddings_normalize=settings.embeddings_normalize,
                    chunk_size=30,
                    max_chunks=None,
                    use_threads=True,
                    progress=None,
                    log=lambda msg: _log(msg),
                    should_cancel=lambda: bool(stop["flag"]),
                )
        except Exception as e:
            _log(f"ошибка цикла: {e}")

        if stop["flag"]:
            break
        time.sleep(max(1, int(settings.kb_worker_interval_s)))

    _log("stopped")
    conn.close()


if __name__ == "__main__":
    main()
