from __future__ import annotations

import asyncio
import json
import signal
from typing import Any, Optional

import typer
from psycopg.errors import UniqueViolation
from rich.console import Console
from rich.table import Table

from .config import get_settings
from .db import cleanup_broken_raw_json, connect, init_db
from .embeddings import EmbeddingServerClient
from .index_qdrant import index_kb_items, index_messages, index_threads
from .kb_pipeline import run_kb_pipeline
from .openai_compat import OpenAICompatClient
from .llm_utils import resolve_vllm_chat_model
from .pipelines import DEFAULT_PIPELINE_KEY, get_pipeline
from .qdrant import QdrantFacade, collection_for_flow
from .telegram_ingest import ingest as telegram_ingest
from .telegram_login_demo import run_telegram_login
from .telegram_desktop_import import import_telegram_desktop_export
from .migrate_sqlite_to_postgres import migrate_sqlite_to_postgres
from .tg_catalog import sync_catalog, catalog_snapshot


app = typer.Typer(no_args_is_help=True)
console = Console()


def _ensure_qdrant_collection(
    *,
    flow_name: str,
    settings,
) -> str:
    from qdrant_client import QdrantClient
    from qdrant_client.http import models as qm

    collection = collection_for_flow(flow_name)

    qc = QdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key)
    q = QdrantFacade(client=qc)

    if not qc.collection_exists(collection):
        try:
            emb = EmbeddingServerClient(
                base_url=settings.resolved_embeddings_base_url(),
                api_key=settings.resolved_embeddings_api_key(),
                timeout_s=float(settings.embeddings_timeout_s),
                endpoint=settings.embeddings_endpoint,
                api_key_header=settings.embeddings_api_key_header,
            )
            sample_vec = emb.embed(
                texts=["ping"],
                model=settings.embeddings_model,
                batch_size=settings.embeddings_batch_size,
                normalize_embeddings=settings.embeddings_normalize,
            )[0]
            vector_size = len(sample_vec)
        except Exception:
            if settings.embeddings_vector_size is None:
                raise
            vector_size = int(settings.embeddings_vector_size)
        q.ensure_collection(name=collection, vector_size=vector_size, distance=qm.Distance.COSINE)
    return collection


@app.command("init-db")
def init_db_cmd() -> None:
    """Инициализировать Postgres (схема + мета)."""
    s = get_settings()
    conn = connect(s.postgres_dsn)
    init_db(conn)
    console.print(f"[green]OK[/green] Postgres инициализирован: {s.postgres_dsn}")


@app.command("migrate-sqlite")
def migrate_sqlite_cmd(
    batch_size: int = typer.Option(1000, help="Размер батча при переносе строк."),
) -> None:
    """Разово перенести данные из SQLite в Postgres."""
    s = get_settings()
    stats = migrate_sqlite_to_postgres(
        sqlite_path=s.sqlite_path,
        postgres_dsn=s.postgres_dsn,
        batch_size=batch_size,
    )
    console.print(
        f"[green]OK[/green] миграция завершена: tables={stats.tables_copied} rows={stats.rows_copied}"
    )


@app.command("telegram-login")
def telegram_login_cmd() -> None:
    """Примитивный логин Telethon: создать/обновить файл сессии и выйти."""
    s = get_settings()
    if s.telegram_api_id is None or not s.telegram_api_hash:
        raise typer.BadParameter("Для telegram-login нужны TELEGRAM_API_ID и TELEGRAM_API_HASH в .env")
    run_telegram_login(
        session_path=s.telegram_session_path,
        api_id=s.telegram_api_id,
        api_hash=s.telegram_api_hash,
        phone=s.telegram_api_phone,
    )


@app.command("ingest")
def ingest_cmd(
    limit_chats: Optional[int] = typer.Option(None, help="Сколько диалогов обработать (для отладки)."),
    per_chat_limit_messages: Optional[int] = typer.Option(
        None, help="Ограничить количество сообщений на чат (для отладки)."
    ),
    login: str = typer.Option(
        "code",
        "--login",
        help="Способ логина: code (по коду) или qr (по QR, если SentCodeTypeApp не доставляется).",
    ),
    force_sms: bool = typer.Option(
        False,
        "--force-sms",
        help="(Устарело в Telethon) Попытаться форсировать SMS-код. Скорее всего не сработает; используйте --login qr.",
    ),
) -> None:
    """Выгрузить сообщения из Telegram в Postgres (инкрементально)."""
    s = get_settings()
    if s.telegram_api_id is None or not s.telegram_api_hash:
        raise typer.BadParameter("Для ingest через Telegram API нужны TELEGRAM_API_ID и TELEGRAM_API_HASH в .env")
    conn = connect(s.postgres_dsn)
    init_db(conn)
    per_chat_limit = (
        per_chat_limit_messages if per_chat_limit_messages is not None else s.ingest_per_chat_limit_messages
    )
    auto_cycle = per_chat_limit is not None
    console.print(f"[cyan]Ingest[/cyan] per_chat_limit_messages={per_chat_limit} auto_cycle={auto_cycle}")
    cleaned = cleanup_broken_raw_json(conn, log=lambda msg: print(msg, flush=True))
    if cleaned:
        console.print(f"[yellow]WARN[/yellow] raw_json очищено: {cleaned}")
    def emit(payload: dict[str, Any]) -> None:
        print("@@progress " + json.dumps(payload, ensure_ascii=False), flush=True)

    stats = asyncio.run(
        telegram_ingest(
            conn=conn,
            session_path=s.telegram_session_path,
            api_id=s.telegram_api_id,
            api_hash=s.telegram_api_hash,
            limit_chats=limit_chats,
            only_chat_ids=None,
            per_chat_limit_messages=per_chat_limit,
            batch_size=s.ingest_batch_size,
            login_method=login,
            force_sms=force_sms,
            log=lambda msg: print(msg, flush=True),
            progress=emit,
            auto_cycle=auto_cycle,
        )
    )
    console.print(
        f"[green]OK[/green] Чатов обработано: {stats.chats_processed}, новых сообщений записано: {stats.messages_inserted}"
    )

@app.command("sync-dialogs")
def sync_dialogs_cmd(
    limit_dialogs: Optional[int] = typer.Option(None, help="Сколько диалогов синхронизировать (для отладки)."),
    commit_every: int = typer.Option(50, help="Как часто коммитить Postgres (каждые N диалогов). Нужно для stop/resume."),
    progress_every: int = typer.Option(25, help="Как часто печатать прогресс (каждые N диалогов)."),
) -> None:
    """Синхронизировать каталог Telegram: папки (filters) и список диалогов."""
    s = get_settings()
    if s.telegram_api_id is None or not s.telegram_api_hash:
        raise typer.BadParameter("Для sync-dialogs нужны TELEGRAM_API_ID и TELEGRAM_API_HASH в .env")
    conn = connect(s.postgres_dsn)
    init_db(conn)

    cancelled = {"flag": False}

    def _on_term(signum, frame) -> None:  # noqa: ANN001
        cancelled["flag"] = True

    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)

    def emit(payload: dict[str, Any]) -> None:
        # Машиночитаемый прогресс для UI.
        print("@@progress " + json.dumps(payload, ensure_ascii=False), flush=True)

    stats = asyncio.run(
        sync_catalog(
            conn=conn,
            session_path=s.telegram_session_path,
            api_id=s.telegram_api_id,
            api_hash=s.telegram_api_hash,
            limit_dialogs=limit_dialogs,
            progress=emit,
            should_cancel=lambda: bool(cancelled["flag"]),
            commit_every=commit_every,
            progress_every=progress_every,
        )
    )
    if stats.cancelled:
        console.print(
            f"[yellow]CANCELLED[/yellow] dialogs={stats.dialogs_upserted} folders={stats.folders_upserted} links={stats.folder_links_upserted} (можно просто запустить sync-dialogs снова)"
        )
    else:
        console.print(
            f"[green]OK[/green] dialogs={stats.dialogs_upserted} folders={stats.folders_upserted} links={stats.folder_links_upserted}"
        )


@app.command("catalog-json")
def catalog_json_cmd() -> None:
    """Вывести JSON snapshot каталога (папки/диалоги/каналы) из Postgres."""
    s = get_settings()
    conn = connect(s.postgres_dsn)
    import json as _json
    try:
        snapshot = catalog_snapshot(conn)
    except Exception:
        # Если схема ещё не создана — попробуем инициализировать и повторить.
        init_db(conn)
        snapshot = catalog_snapshot(conn)
    print(_json.dumps(snapshot, ensure_ascii=False))


@app.command("flow-create")
def flow_create_cmd(
    name: str = typer.Argument(..., help="Имя потока (ваша структура)."),
    pipeline: Optional[str] = typer.Option(None, "--pipeline", help="Pipeline для потока."),
) -> None:
    """Создать новый поток (ваша структура для группировки диалогов)."""
    s = get_settings()
    conn = connect(s.postgres_dsn)
    init_db(conn)
    pipeline_key = pipeline
    if pipeline_key is not None and get_pipeline(pipeline_key) is None:
        raise typer.BadParameter(f"Неизвестный pipeline: {pipeline_key}")
    conn.execute(
        "INSERT INTO flows(name, created_at, pipeline_key) VALUES(%s, CURRENT_TIMESTAMP, %s);",
        (name, pipeline_key),
    )
    conn.commit()
    console.print(f"[green]OK[/green] поток создан: {name} (pipeline={pipeline_key})")
    try:
        _ensure_qdrant_collection(flow_name=name, settings=s)
    except Exception as e:
        console.print(f"[yellow]WARN[/yellow] не удалось синхронизировать коллекцию Qdrant: {e}")


@app.command("flow-add")
def flow_add_cmd(
    name: str = typer.Argument(..., help="Имя потока."),
    dialog_id: int = typer.Argument(..., help="dialog_id из catalog-json."),
) -> None:
    """Добавить диалог в поток."""
    s = get_settings()
    conn = connect(s.postgres_dsn)
    init_db(conn)
    row = conn.execute("SELECT flow_id FROM flows WHERE name=%s", (name,)).fetchone()
    if row is None:
        raise typer.BadParameter(f"Поток не найден: {name}")
    fid = int(row["flow_id"])
    conn.execute("INSERT INTO flow_dialogs(flow_id, dialog_id) VALUES(%s, %s) ON CONFLICT DO NOTHING;", (fid, int(dialog_id)))
    conn.commit()
    console.print(f"[green]OK[/green] добавлен диалог {dialog_id} в поток {name}")


@app.command("flow-remove")
def flow_remove_cmd(
    name: str = typer.Argument(..., help="Имя потока."),
    dialog_id: int = typer.Argument(..., help="dialog_id из catalog-json."),
) -> None:
    """Удалить диалог из потока."""
    s = get_settings()
    conn = connect(s.postgres_dsn)
    init_db(conn)
    row = conn.execute("SELECT flow_id FROM flows WHERE name=%s", (name,)).fetchone()
    if row is None:
        raise typer.BadParameter(f"Поток не найден: {name}")
    fid = int(row["flow_id"])
    conn.execute("DELETE FROM flow_dialogs WHERE flow_id=%s AND dialog_id=%s;", (fid, int(dialog_id)))
    conn.commit()
    console.print(f"[green]OK[/green] удалён диалог {dialog_id} из потока {name}")


@app.command("flow-rename-id")
def flow_rename_id_cmd(
    flow_id: int = typer.Argument(..., help="flow_id из catalog-json."),
    name: str = typer.Argument(..., help="Новое имя потока."),
) -> None:
    """Переименовать поток по flow_id."""
    s = get_settings()
    conn = connect(s.postgres_dsn)
    init_db(conn)
    fid = int(flow_id)
    row = conn.execute(
        "SELECT flow_id, name FROM flows WHERE flow_id=%s",
        (fid,),
    ).fetchone()
    if row is None:
        raise typer.BadParameter(f"Поток не найден: flow_id={fid}")
    old_name = str(row["name"])
    new_name = str(name)
    try:
        conn.execute("UPDATE flows SET name=%s WHERE flow_id=%s;", (new_name, fid))
        conn.commit()
    except UniqueViolation:
        raise typer.BadParameter(f"Имя потока уже занято: {new_name}")
    console.print(f"[green]OK[/green] поток переименован: flow_id={fid} → {new_name}")
    if old_name != new_name:
        old_collection = collection_for_flow(old_name)
        conn.execute("DELETE FROM qdrant_index WHERE collection=%s;", (old_collection,))
        conn.commit()
        try:
            _ensure_qdrant_collection(flow_name=new_name, settings=s)
        except Exception as e:
            console.print(f"[yellow]WARN[/yellow] не удалось синхронизировать коллекцию Qdrant: {e}")
        try:
            from qdrant_client import QdrantClient

            qc = QdrantClient(url=s.qdrant_url, api_key=s.qdrant_api_key)
            if qc.collection_exists(old_collection):
                qc.delete_collection(collection_name=old_collection)
        except Exception as e:
            console.print(f"[yellow]WARN[/yellow] не удалось удалить старую коллекцию Qdrant: {e}")
        console.print("[yellow]INFO[/yellow] После переименования нужно запустить index для нового имени коллекции.")


@app.command("flow-set-pipeline-id")
def flow_set_pipeline_id_cmd(
    flow_id: int = typer.Argument(..., help="flow_id из catalog-json."),
    pipeline: str = typer.Argument(..., help="Pipeline для потока."),
) -> None:
    """Назначить pipeline для потока по flow_id."""
    s = get_settings()
    conn = connect(s.postgres_dsn)
    init_db(conn)
    fid = int(flow_id)
    row = conn.execute("SELECT flow_id FROM flows WHERE flow_id=%s", (fid,)).fetchone()
    if row is None:
        raise typer.BadParameter(f"Поток не найден: flow_id={fid}")
    if get_pipeline(pipeline) is None:
        raise typer.BadParameter(f"Неизвестный pipeline: {pipeline}")
    conn.execute("UPDATE flows SET pipeline_key=%s WHERE flow_id=%s;", (pipeline, fid))
    conn.commit()
    console.print(f"[green]OK[/green] pipeline назначен: flow_id={fid} → {pipeline}")


@app.command("flow-clear-pipeline-id")
def flow_clear_pipeline_id_cmd(
    flow_id: int = typer.Argument(..., help="flow_id из catalog-json."),
) -> None:
    """Сбросить pipeline для потока (не определён)."""
    s = get_settings()
    conn = connect(s.postgres_dsn)
    init_db(conn)
    fid = int(flow_id)
    row = conn.execute("SELECT flow_id FROM flows WHERE flow_id=%s", (fid,)).fetchone()
    if row is None:
        raise typer.BadParameter(f"Поток не найден: flow_id={fid}")
    conn.execute("UPDATE flows SET pipeline_key=NULL WHERE flow_id=%s;", (fid,))
    conn.commit()
    console.print(f"[green]OK[/green] pipeline сброшен: flow_id={fid}")


@app.command("flow-sync-qdrant")
def flow_sync_qdrant_cmd(
    flow: Optional[str] = typer.Option(None, "--flow", help="Синхронизировать только один поток по имени."),
) -> None:
    """Синхронизировать потоки с коллекциями Qdrant (создание + актуализация алиасов)."""
    s = get_settings()
    conn = connect(s.postgres_dsn)
    init_db(conn)
    rows = conn.execute("SELECT flow_id, name FROM flows ORDER BY flow_id;").fetchall()
    if flow:
        rows = [r for r in rows if str(r["name"]) == flow]
        if not rows:
            raise typer.BadParameter(f"Поток не найден: {flow}")
    if not rows:
        console.print("[yellow]WARN[/yellow] Нет потоков для синхронизации.")
        return
    ok = 0
    for r in rows:
        name = str(r["name"])
        try:
            collection = _ensure_qdrant_collection(flow_name=name, settings=s)
            ok += 1
            console.print(f"[green]OK[/green] поток '{name}' → {collection}")
        except Exception as e:
            console.print(f"[yellow]WARN[/yellow] поток '{name}': {e}")
    console.print(f"[green]OK[/green] синхронизировано потоков: {ok}/{len(rows)}")


@app.command("flow-delete-id")
def flow_delete_id_cmd(
    flow_id: int = typer.Argument(..., help="flow_id из catalog-json."),
) -> None:
    """Удалить поток по flow_id (вместе со связями flow_dialogs)."""
    s = get_settings()
    conn = connect(s.postgres_dsn)
    init_db(conn)
    fid = int(flow_id)
    row = conn.execute("SELECT flow_id, name FROM flows WHERE flow_id=%s", (fid,)).fetchone()
    if row is None:
        raise typer.BadParameter(f"Поток не найден: flow_id={fid}")
    name = str(row["name"])
    conn.execute("DELETE FROM flow_dialogs WHERE flow_id=%s;", (fid,))
    conn.execute("DELETE FROM flows WHERE flow_id=%s;", (fid,))
    conn.commit()
    console.print(f"[green]OK[/green] поток удалён: flow_id={fid} ({name})")
    try:
        from qdrant_client import QdrantClient

        qc = QdrantClient(url=s.qdrant_url, api_key=s.qdrant_api_key)
        coll = collection_for_flow(name)
        if qc.collection_exists(coll):
            qc.delete_collection(collection_name=coll)
    except Exception as e:
        console.print(f"[yellow]WARN[/yellow] не удалось удалить коллекцию Qdrant: {e}")


@app.command("kb-build")
def kb_build_cmd(
    flow: Optional[str] = typer.Option(None, "--flow", help="Обработать только один поток по имени."),
    chunk_size: int = typer.Option(30, help="Размер чанка (сообщений) для ETL."),
    max_chunks: Optional[int] = typer.Option(None, help="Ограничить количество чанков (отладка)."),
    threads: bool = typer.Option(
        True,
        "--threads/--no-threads",
        help="Использовать цепочки обсуждений (иначе простые чанки).",
    ),
) -> None:
    """Запустить pipeline 'Раздел базы знаний' (ETL/summary/facts/QA)."""
    s = get_settings()
    print(f"[kb] open postgres: {s.postgres_dsn}", flush=True)
    conn = connect(s.postgres_dsn)
    init_db(conn)
    print(f"[kb] init db ok", flush=True)
    print(f"[kb] llm base_url={s.vllm_base_url}", flush=True)
    if not s.vllm_chat_model:
        print("[kb] VLLM_CHAT_MODEL not set → GET /v1/models", flush=True)
    llm = OpenAICompatClient(
        base_url=s.vllm_base_url,
        api_key=s.vllm_api_key,
        timeout_s=float(s.vllm_timeout_s),
    )
    llm_model = resolve_vllm_chat_model(llm, s.vllm_chat_model)
    print(f"[kb] llm model={llm_model}", flush=True)
    emb = EmbeddingServerClient(
        base_url=s.resolved_embeddings_base_url(),
        api_key=s.resolved_embeddings_api_key(),
        timeout_s=float(s.embeddings_timeout_s),
        endpoint=s.embeddings_endpoint,
        api_key_header=s.embeddings_api_key_header,
    )

    cancelled = {"flag": False}

    def _on_term(signum, frame) -> None:  # noqa: ANN001
        cancelled["flag"] = True

    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)

    def log(msg: str) -> None:
        print(msg, flush=True)

    rows = conn.execute(
        "SELECT flow_id, name, pipeline_key FROM flows ORDER BY flow_id;"
    ).fetchall()
    if flow:
        rows = [r for r in rows if str(r["name"]) == flow]
        if not rows:
            raise typer.BadParameter(f"Поток не найден: {flow}")
    else:
        rows = [r for r in rows if str(r["pipeline_key"] or "") == "kb_split"]

    if not rows:
        console.print("[yellow]WARN[/yellow] Нет потоков для обработки (pipeline=kb_split).")
        return

    def emit(payload: dict[str, Any]) -> None:
        print("@@progress " + json.dumps(payload, ensure_ascii=False), flush=True)

    total = {"chunks": 0, "summaries": 0, "facts": 0, "qa": 0}
    for r in rows:
        if cancelled["flag"]:
            log("[kb] cancelled")
            break
        fid = int(r["flow_id"])
        name = str(r["name"])
        emit({"kind": "stage", "stage": "kb", "status": "start", "msg": f"flow={name}"})
        console.print(f"[cyan]KB[/cyan] поток='{name}'")
        stats = run_kb_pipeline(
            conn=conn,
            flow_id=fid,
            flow_name=name,
            llm=llm,
            llm_model=llm_model,
            embeddings=emb,
            embeddings_model=s.embeddings_model,
            embeddings_batch_size=s.embeddings_batch_size,
            embeddings_normalize=s.embeddings_normalize,
            chunk_size=chunk_size,
            max_chunks=max_chunks,
            use_threads=threads,
            progress=emit,
            log=log,
            should_cancel=lambda: bool(cancelled["flag"]),
        )
        for k in total:
            total[k] += int(stats.get(k, 0))
        console.print(
            f"  chunks={stats['chunks']} summaries={stats['summaries']} facts={stats['facts']} qa={stats['qa']}"
        )
        emit({"kind": "stage", "stage": "kb", "status": "done", "msg": f"flow={name}"})
        if cancelled["flag"]:
            log("[kb] cancelled")
            break
    console.print(
        f"[green]OK[/green] всего: chunks={total['chunks']} summaries={total['summaries']} facts={total['facts']} qa={total['qa']}"
    )


@app.command("kb-report-json")
def kb_report_json_cmd(
    flow: str = typer.Option(..., "--flow", help="Имя потока."),
) -> None:
    """Показать мини-отчёт по KB (JSON)."""
    s = get_settings()
    conn = connect(s.postgres_dsn)
    init_db(conn)
    row = conn.execute("SELECT flow_id, name FROM flows WHERE name=%s", (flow,)).fetchone()
    if row is None:
        raise typer.BadParameter(f"Поток не найден: {flow}")
    fid = int(row["flow_id"])
    counts = {
        "chunks": 0,
        "summaries": 0,
        "facts": 0,
        "qa": 0,
        "threads": 0,
        "thread_summaries": 0,
        "thread_facts": 0,
        "thread_qa": 0,
    }
    counts["chunks"] = int(
        conn.execute("SELECT COUNT(*) AS n FROM kb_chunks WHERE flow_id=%s", (fid,)).fetchone()["n"]
    )
    counts["summaries"] = int(
        conn.execute("SELECT COUNT(*) AS n FROM kb_summaries WHERE flow_id=%s", (fid,)).fetchone()["n"]
    )
    counts["facts"] = int(
        conn.execute("SELECT COUNT(*) AS n FROM kb_facts WHERE flow_id=%s", (fid,)).fetchone()["n"]
    )
    counts["qa"] = int(
        conn.execute("SELECT COUNT(*) AS n FROM kb_qa WHERE flow_id=%s", (fid,)).fetchone()["n"]
    )
    counts["threads"] = int(
        conn.execute("SELECT COUNT(*) AS n FROM kb_threads WHERE flow_id=%s", (fid,)).fetchone()["n"]
    )
    counts["thread_summaries"] = int(
        conn.execute("SELECT COUNT(*) AS n FROM kb_thread_summaries WHERE flow_id=%s", (fid,)).fetchone()["n"]
    )
    counts["thread_facts"] = int(
        conn.execute("SELECT COUNT(*) AS n FROM kb_thread_facts WHERE flow_id=%s", (fid,)).fetchone()["n"]
    )
    counts["thread_qa"] = int(
        conn.execute("SELECT COUNT(*) AS n FROM kb_thread_qa WHERE flow_id=%s", (fid,)).fetchone()["n"]
    )
    payload = {"flow_id": fid, "name": str(row["name"]), **counts}
    print(json.dumps(payload, ensure_ascii=False))


@app.command("kb-chunks-json")
def kb_chunks_json_cmd(
    flow: str = typer.Option(..., "--flow", help="Имя потока."),
    limit: int = typer.Option(20, "--limit", help="Сколько чанков вернуть."),
    offset: int = typer.Option(0, "--offset", help="Смещение (пагинация)."),
) -> None:
    """Показать чанки KB с summary/facts/qa (JSON)."""
    s = get_settings()
    conn = connect(s.postgres_dsn)
    init_db(conn)
    row = conn.execute("SELECT flow_id, name FROM flows WHERE name=%s", (flow,)).fetchone()
    if row is None:
        raise typer.BadParameter(f"Поток не найден: {flow}")
    fid = int(row["flow_id"])
    lim = max(1, min(200, int(limit)))
    off = max(0, int(offset))

    chunks_rows = conn.execute(
        """
        SELECT chunk_id, chat_id, start_message_id, end_message_id,
               message_count, text, created_at
        FROM kb_chunks
        WHERE flow_id=%s
        ORDER BY chunk_id DESC
        LIMIT %s OFFSET %s;
        """,
        (fid, lim, off),
    ).fetchall()

    chunks: list[dict[str, Any]] = []
    chunks_by_id: dict[int, dict[str, Any]] = {}
    for r in chunks_rows:
        cid = int(r["chunk_id"])
        item = {
            "chunk_id": cid,
            "chat_id": int(r["chat_id"]),
            "start_message_id": int(r["start_message_id"]),
            "end_message_id": int(r["end_message_id"]),
            "message_count": int(r["message_count"]),
            "created_at": r["created_at"],
            "text": r["text"] or "",
            "summary": "",
            "facts": [],
            "qa": [],
        }
        chunks.append(item)
        chunks_by_id[cid] = item

    def _parse_json_list(v: Any) -> list[Any]:
        if v is None:
            return []
        try:
            data = json.loads(v)
        except Exception:
            return []
        return data if isinstance(data, list) else []

    if chunks_by_id:
        ids = list(chunks_by_id.keys())
        placeholders = ",".join(["%s"] * len(ids))
        base_params: tuple[Any, ...] = (fid, *ids)

        for r in conn.execute(
            f"""
            SELECT chunk_id, summary
            FROM kb_summaries
            WHERE flow_id=%s AND chunk_id IN ({placeholders})
            ORDER BY summary_id;
            """,
            base_params,
        ):
            cid = int(r["chunk_id"])
            cur = chunks_by_id.get(cid)
            if cur is not None:
                cur["summary"] = str(r["summary"] or "").strip()

        for r in conn.execute(
            f"""
            SELECT fact_id, chunk_id, fact_text, fact_type, entities_json, source_message_ids_json
            FROM kb_facts
            WHERE flow_id=%s AND chunk_id IN ({placeholders})
            ORDER BY fact_id;
            """,
            base_params,
        ):
            cid = int(r["chunk_id"])
            cur = chunks_by_id.get(cid)
            if cur is None:
                continue
            cur["facts"].append(
                {
                    "fact_id": int(r["fact_id"]),
                    "text": str(r["fact_text"] or "").strip(),
                    "type": str(r["fact_type"] or "").strip(),
                    "entities": _parse_json_list(r["entities_json"]),
                    "source_message_ids": _parse_json_list(r["source_message_ids_json"]),
                }
            )

        for r in conn.execute(
            f"""
            SELECT qa_id, chunk_id, question, answer, source_message_ids_json
            FROM kb_qa
            WHERE flow_id=%s AND chunk_id IN ({placeholders})
            ORDER BY qa_id;
            """,
            base_params,
        ):
            cid = int(r["chunk_id"])
            cur = chunks_by_id.get(cid)
            if cur is None:
                continue
            cur["qa"].append(
                {
                    "qa_id": int(r["qa_id"]),
                    "question": str(r["question"] or "").strip(),
                    "answer": str(r["answer"] or "").strip(),
                    "source_message_ids": _parse_json_list(r["source_message_ids_json"]),
                }
            )

    payload = {
        "flow_id": fid,
        "name": str(row["name"]),
        "offset": off,
        "limit": lim,
        "chunks": chunks,
    }
    print(json.dumps(payload, ensure_ascii=False))


@app.command("kb-threads-json")
def kb_threads_json_cmd(
    flow: str = typer.Option(..., "--flow", help="Имя потока."),
    limit: int = typer.Option(20, "--limit", help="Сколько цепочек вернуть."),
    offset: int = typer.Option(0, "--offset", help="Смещение (пагинация)."),
) -> None:
    """Показать цепочки KB с summary/facts/qa (JSON)."""
    s = get_settings()
    conn = connect(s.postgres_dsn)
    init_db(conn)
    row = conn.execute("SELECT flow_id, name FROM flows WHERE name=%s", (flow,)).fetchone()
    if row is None:
        raise typer.BadParameter(f"Поток не найден: {flow}")
    fid = int(row["flow_id"])
    lim = max(1, min(200, int(limit)))
    off = max(0, int(offset))

    threads_rows = conn.execute(
        """
        SELECT thread_id, chat_id, thread_type,
               window_start_message_id, window_end_message_id,
               start_message_id, end_message_id,
               message_count, text, created_at
        FROM kb_threads
        WHERE flow_id=%s
        ORDER BY thread_id DESC
        LIMIT %s OFFSET %s;
        """,
        (fid, lim, off),
    ).fetchall()

    threads: list[dict[str, Any]] = []
    threads_by_id: dict[int, dict[str, Any]] = {}
    for r in threads_rows:
        tid = int(r["thread_id"])
        item = {
            "thread_id": tid,
            "chat_id": int(r["chat_id"]),
            "thread_type": str(r["thread_type"] or ""),
            "window_start_message_id": int(r["window_start_message_id"]),
            "window_end_message_id": int(r["window_end_message_id"]),
            "start_message_id": int(r["start_message_id"]),
            "end_message_id": int(r["end_message_id"]),
            "message_count": int(r["message_count"]),
            "created_at": r["created_at"],
            "text": r["text"] or "",
            "summary": "",
            "facts": [],
            "qa": [],
        }
        threads.append(item)
        threads_by_id[tid] = item

    def _parse_json_list(v: Any) -> list[Any]:
        if v is None:
            return []
        try:
            data = json.loads(v)
        except Exception:
            return []
        return data if isinstance(data, list) else []

    if threads_by_id:
        ids = list(threads_by_id.keys())
        placeholders = ",".join(["%s"] * len(ids))
        base_params: tuple[Any, ...] = (fid, *ids)

        for r in conn.execute(
            f"""
            SELECT thread_id, summary
            FROM kb_thread_summaries
            WHERE flow_id=%s AND thread_id IN ({placeholders})
            ORDER BY summary_id;
            """,
            base_params,
        ):
            tid = int(r["thread_id"])
            cur = threads_by_id.get(tid)
            if cur is not None:
                cur["summary"] = str(r["summary"] or "").strip()

        for r in conn.execute(
            f"""
            SELECT fact_id, thread_id, fact_text, fact_type, entities_json, source_message_ids_json
            FROM kb_thread_facts
            WHERE flow_id=%s AND thread_id IN ({placeholders})
            ORDER BY fact_id;
            """,
            base_params,
        ):
            tid = int(r["thread_id"])
            cur = threads_by_id.get(tid)
            if cur is None:
                continue
            cur["facts"].append(
                {
                    "fact_id": int(r["fact_id"]),
                    "text": str(r["fact_text"] or "").strip(),
                    "type": str(r["fact_type"] or "").strip(),
                    "entities": _parse_json_list(r["entities_json"]),
                    "source_message_ids": _parse_json_list(r["source_message_ids_json"]),
                }
            )

        for r in conn.execute(
            f"""
            SELECT qa_id, thread_id, question, answer, source_message_ids_json
            FROM kb_thread_qa
            WHERE flow_id=%s AND thread_id IN ({placeholders})
            ORDER BY qa_id;
            """,
            base_params,
        ):
            tid = int(r["thread_id"])
            cur = threads_by_id.get(tid)
            if cur is None:
                continue
            cur["qa"].append(
                {
                    "qa_id": int(r["qa_id"]),
                    "question": str(r["question"] or "").strip(),
                    "answer": str(r["answer"] or "").strip(),
                    "source_message_ids": _parse_json_list(r["source_message_ids_json"]),
                }
            )

    payload = {
        "flow_id": fid,
        "name": str(row["name"]),
        "offset": off,
        "limit": lim,
        "threads": threads,
    }
    print(json.dumps(payload, ensure_ascii=False))


@app.command("kb-graph-json")
def kb_graph_json_cmd(
    flow: str = typer.Option(..., "--flow", help="Имя потока."),
) -> None:
    """Показать граф KB для UI (JSON)."""
    s = get_settings()
    conn = connect(s.postgres_dsn)
    init_db(conn)
    row = conn.execute("SELECT flow_id, name FROM flows WHERE name=%s", (flow,)).fetchone()
    if row is None:
        raise typer.BadParameter(f"Поток не найден: {flow}")
    fid = int(row["flow_id"])
    fname = str(row["name"])

    threads_rows = conn.execute(
        """
        SELECT thread_id, chat_id, thread_type,
               window_start_message_id, window_end_message_id,
               start_message_id, end_message_id,
               message_count, created_at
        FROM kb_threads
        WHERE flow_id=%s
        ORDER BY thread_id;
        """,
        (fid,),
    ).fetchall()

    thread_ids = [int(r["thread_id"]) for r in threads_rows]
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []

    def _node_id(prefix: str, nid: int) -> str:
        return f"{prefix}:{nid}"

    def _preview(text: str, max_len: int = 140) -> str:
        t = (text or "").replace("\n", " ").strip()
        if len(t) <= max_len:
            return t
        return t[: max_len - 1] + "…"

    # Thread + message-group nodes
    for r in threads_rows:
        tid = int(r["thread_id"])
        tnode = {
            "id": _node_id("thread", tid),
            "type": "thread",
            "label": f"Thread #{tid} ({r['thread_type']})",
            "thread_id": tid,
            "chat_id": int(r["chat_id"]),
            "thread_type": str(r["thread_type"] or ""),
            "window_start_message_id": int(r["window_start_message_id"]),
            "window_end_message_id": int(r["window_end_message_id"]),
            "start_message_id": int(r["start_message_id"]),
            "end_message_id": int(r["end_message_id"]),
            "message_count": int(r["message_count"]),
            "created_at": r["created_at"],
        }
        nodes.append(tnode)

        mnode = {
            "id": _node_id("thread_messages", tid),
            "type": "message_group",
            "label": f"[+] Messages ({int(r['message_count'])})",
            "thread_id": tid,
            "expandable": True,
            "messages": [],
        }
        nodes.append(mnode)
        edges.append(
            {
                "from": _node_id("thread_messages", tid),
                "to": _node_id("thread", tid),
                "type": "messages_thread",
                "label": "messages",
            }
        )

    # Attach messages to message-group nodes
    if thread_ids:
        placeholders = ",".join(["%s"] * len(thread_ids))
        rows = conn.execute(
            f"""
            SELECT tm.thread_id, tm.message_id, tm.position, tm.link_type,
                   m.date, m.sender_id, m.text, m.reply_to_message_id
            FROM kb_thread_messages tm
            JOIN messages m
              ON m.chat_id=tm.chat_id AND m.message_id=tm.message_id
            WHERE tm.thread_id IN ({placeholders})
            ORDER BY tm.thread_id, tm.position;
            """,
            tuple(thread_ids),
        ).fetchall()
        msg_map: dict[int, list[dict[str, Any]]] = {}
        for r in rows:
            tid = int(r["thread_id"])
            msg_map.setdefault(tid, []).append(
                {
                    "message_id": int(r["message_id"]),
                    "date": r["date"],
                    "sender_id": r["sender_id"],
                    "text": r["text"] or "",
                    "reply_to_message_id": r["reply_to_message_id"],
                    "link_type": r["link_type"],
                }
            )
        for n in nodes:
            if n.get("type") == "message_group":
                tid = int(n.get("thread_id") or 0)
                n["messages"] = msg_map.get(tid, [])

    # KB nodes + edges
    def _parse_json_list(v: Any) -> list[int]:
        if v is None:
            return []
        try:
            data = json.loads(v)
        except Exception:
            return []
        if isinstance(data, list):
            out: list[int] = []
            for x in data:
                try:
                    out.append(int(x))
                except Exception:
                    continue
            return out
        return []

    def _add_kb_node(kind: str, item_id: int, thread_id: int, label: str, text: str) -> str:
        nid = _node_id(f"kb_{kind}", item_id)
        nodes.append(
            {
                "id": nid,
                "type": f"kb_{kind}",
                "label": label,
                "item_id": item_id,
                "thread_id": thread_id,
                "preview": _preview(text),
                "text": text,
            }
        )
        edges.append(
            {
                "from": _node_id("thread", thread_id),
                "to": nid,
                "type": "thread_kb",
                "label": "kb",
            }
        )
        return nid

    for r in conn.execute(
        """
        SELECT summary_id, thread_id, summary
        FROM kb_thread_summaries
        WHERE flow_id=%s
        ORDER BY summary_id;
        """,
        (fid,),
    ):
        tid = int(r["thread_id"])
        _add_kb_node("summary", int(r["summary_id"]), tid, f"Summary #{int(r['summary_id'])}", str(r["summary"] or ""))

    for r in conn.execute(
        """
        SELECT fact_id, thread_id, fact_text, source_message_ids_json
        FROM kb_thread_facts
        WHERE flow_id=%s
        ORDER BY fact_id;
        """,
        (fid,),
    ):
        tid = int(r["thread_id"])
        nid = _add_kb_node("fact", int(r["fact_id"]), tid, f"Fact #{int(r['fact_id'])}", str(r["fact_text"] or ""))
        src_ids = _parse_json_list(r["source_message_ids_json"])
        if src_ids:
            edges.append(
                {
                    "from": nid,
                    "to": _node_id("thread_messages", tid),
                    "type": "kb_source",
                    "label": "source: " + ",".join(str(x) for x in src_ids[:6]),
                    "source_message_ids": src_ids,
                }
            )

    for r in conn.execute(
        """
        SELECT qa_id, thread_id, question, answer, source_message_ids_json
        FROM kb_thread_qa
        WHERE flow_id=%s
        ORDER BY qa_id;
        """,
        (fid,),
    ):
        tid = int(r["thread_id"])
        text = f"Q: {str(r['question'] or '').strip()}\nA: {str(r['answer'] or '').strip()}"
        nid = _add_kb_node("qa", int(r["qa_id"]), tid, f"QA #{int(r['qa_id'])}", text)
        src_ids = _parse_json_list(r["source_message_ids_json"])
        if src_ids:
            edges.append(
                {
                    "from": nid,
                    "to": _node_id("thread_messages", tid),
                    "type": "kb_source",
                    "label": "source: " + ",".join(str(x) for x in src_ids[:6]),
                    "source_message_ids": src_ids,
                }
            )

    payload = {
        "flow_id": fid,
        "name": fname,
        "nodes": nodes,
        "edges": edges,
    }
    print(json.dumps(payload, ensure_ascii=False))


@app.command("kb-reset-cursor")
def kb_reset_cursor_cmd(
    flow: str = typer.Option(..., "--flow", help="Имя потока."),
) -> None:
    """Сбросить курсор KB для потока (перечитать всё заново)."""
    s = get_settings()
    conn = connect(s.postgres_dsn)
    init_db(conn)
    row = conn.execute("SELECT flow_id, name FROM flows WHERE name=%s", (flow,)).fetchone()
    if row is None:
        raise typer.BadParameter(f"Поток не найден: {flow}")
    fid = int(row["flow_id"])
    conn.execute("DELETE FROM kb_flow_cursors WHERE flow_id=%s;", (fid,))
    conn.commit()
    console.print(f"[green]OK[/green] сброшен курсор KB: flow_id={fid} ({row['name']})")


@app.command("flow-dialog-add-id")
def flow_dialog_add_id_cmd(
    flow_id: int = typer.Argument(..., help="flow_id из catalog-json."),
    dialog_id: int = typer.Argument(..., help="dialog_id из catalog-json."),
) -> None:
    """Добавить диалог в поток по flow_id (удобно для UI)."""
    s = get_settings()
    conn = connect(s.postgres_dsn)
    init_db(conn)
    fid = int(flow_id)
    did = int(dialog_id)
    row = conn.execute("SELECT flow_id FROM flows WHERE flow_id=%s", (fid,)).fetchone()
    if row is None:
        raise typer.BadParameter(f"Поток не найден: flow_id={fid}")
    conn.execute("INSERT INTO flow_dialogs(flow_id, dialog_id) VALUES(%s, %s) ON CONFLICT DO NOTHING;", (fid, did))
    conn.commit()
    console.print(f"[green]OK[/green] добавлен диалог {did} в поток flow_id={fid}")


@app.command("flow-dialog-remove-id")
def flow_dialog_remove_id_cmd(
    flow_id: int = typer.Argument(..., help="flow_id из catalog-json."),
    dialog_id: int = typer.Argument(..., help="dialog_id из catalog-json."),
) -> None:
    """Удалить диалог из потока по flow_id (удобно для UI)."""
    s = get_settings()
    conn = connect(s.postgres_dsn)
    init_db(conn)
    fid = int(flow_id)
    did = int(dialog_id)
    row = conn.execute("SELECT flow_id FROM flows WHERE flow_id=%s", (fid,)).fetchone()
    if row is None:
        raise typer.BadParameter(f"Поток не найден: flow_id={fid}")
    conn.execute("DELETE FROM flow_dialogs WHERE flow_id=%s AND dialog_id=%s;", (fid, did))
    conn.commit()
    console.print(f"[green]OK[/green] удалён диалог {did} из потока flow_id={fid}")


@app.command("avatar-fetch")
def avatar_fetch_cmd(
    dialog_id: int = typer.Argument(..., help="dialog_id из catalog-json."),
) -> None:
    """Скачать аватарку диалога/канала/юзера в .local/avatars и вывести путь к файлу.

    Кэш: файл именуется dialog_id + photo_id. Если photo_id не задан — выводим пустую строку.
    """
    s = get_settings()
    if s.telegram_api_id is None or not s.telegram_api_hash:
        raise typer.BadParameter("Для avatar-fetch нужны TELEGRAM_API_ID и TELEGRAM_API_HASH в .env")
    conn = connect(s.postgres_dsn)
    init_db(conn)

    did = int(dialog_id)
    row = conn.execute(
        "SELECT dialog_id, dialog_type, photo_id FROM tg_dialogs WHERE dialog_id=%s;",
        (did,),
    ).fetchone()
    if row is None:
        raise typer.BadParameter(f"dialog_id не найден в tg_dialogs: {did} (сначала сделайте sync-dialogs)")
    photo_id = row["photo_id"]
    if photo_id is None:
        print("")
        return

    dtype = str(row["dialog_type"] or "")
    pid = int(photo_id)

    from pathlib import Path

    cache_dir = Path(".local/avatars")
    cache_dir.mkdir(parents=True, exist_ok=True)
    out_path = cache_dir / f"{did}_{pid}.jpg"
    if out_path.exists() and out_path.stat().st_size > 0:
        print(str(out_path.as_posix()))
        return

    from telethon import TelegramClient
    from telethon.tl.types import PeerChannel, PeerChat, PeerUser

    async def _run() -> str:
        client = TelegramClient(s.telegram_session_path, s.telegram_api_id, s.telegram_api_hash)
        await client.connect()
        if not await client.is_user_authorized():
            await client.disconnect()
            raise RuntimeError("TelegramClient не авторизован. Сначала выполните telegram-login или ingest с логином.")

        if dtype == "User":
            peer = PeerUser(did)
        elif dtype == "Chat":
            peer = PeerChat(did)
        else:
            # Channel / другие сущности Telethon — в большинстве случаев это канал.
            peer = PeerChannel(did)

        ent = await client.get_entity(peer)
        saved = await client.download_profile_photo(ent, file=str(out_path))
        await client.disconnect()
        return str(saved or "")

    saved_path = asyncio.run(_run())
    if saved_path:
        try:
            from pathlib import Path

            p = Path(saved_path)
            cwd = Path(".").resolve()
            if p.is_absolute() and p.is_relative_to(cwd):
                print(str(p.relative_to(cwd).as_posix()))
            else:
                print(str(saved_path))
        except Exception:
            print(saved_path)
    else:
        print("")


@app.command("avatar-fetch-batch")
def avatar_fetch_batch_cmd(
    ids: str = typer.Option(..., "--ids", help="dialog_id через запятую/пробел/перевод строки."),
) -> None:
    """Скачать аватарки пачкой и вернуть JSON: {dialog_id: path}."""
    s = get_settings()
    if s.telegram_api_id is None or not s.telegram_api_hash:
        raise typer.BadParameter("Для avatar-fetch-batch нужны TELEGRAM_API_ID и TELEGRAM_API_HASH в .env")
    conn = connect(s.postgres_dsn)
    init_db(conn)

    def _parse_ids(raw: str) -> list[int]:
        cleaned = raw.replace("\n", ",").replace("\t", ",").replace(" ", ",")
        parts = [p.strip() for p in cleaned.split(",") if p.strip()]
        out: list[int] = []
        seen: set[int] = set()
        for p in parts:
            try:
                v = int(p)
            except Exception:
                continue
            if v in seen:
                continue
            seen.add(v)
            out.append(v)
        return out

    dids = _parse_ids(ids)
    if not dids:
        print("{}")
        return

    rows = conn.execute(
        "SELECT dialog_id, dialog_type, photo_id FROM tg_dialogs WHERE dialog_id = ANY(%s);",
        (dids,),
    ).fetchall()
    by_id = {int(r["dialog_id"]): r for r in rows}

    from pathlib import Path

    cache_dir = Path(".local/avatars")
    cache_dir.mkdir(parents=True, exist_ok=True)

    results: dict[str, str] = {}
    to_download: list[tuple[int, str, int, Path]] = []

    for did in dids:
        row = by_id.get(int(did))
        if row is None:
            results[str(did)] = ""
            continue
        photo_id = row["photo_id"]
        if photo_id is None:
            results[str(did)] = ""
            continue
        dtype = str(row["dialog_type"] or "")
        pid = int(photo_id)
        out_path = cache_dir / f"{did}_{pid}.jpg"
        if out_path.exists() and out_path.stat().st_size > 0:
            results[str(did)] = str(out_path.as_posix())
            continue
        to_download.append((did, dtype, pid, out_path))

    if to_download:
        from telethon import TelegramClient
        from telethon.tl.types import PeerChannel, PeerChat, PeerUser

        async def _run_batch() -> None:
            client = TelegramClient(s.telegram_session_path, s.telegram_api_id, s.telegram_api_hash)
            await client.connect()
            if not await client.is_user_authorized():
                await client.disconnect()
                raise RuntimeError("TelegramClient не авторизован. Сначала выполните telegram-login или ingest с логином.")

            for did, dtype, _pid, out_path in to_download:
                try:
                    if dtype == "User":
                        peer = PeerUser(did)
                    elif dtype == "Chat":
                        peer = PeerChat(did)
                    else:
                        peer = PeerChannel(did)
                    ent = await client.get_entity(peer)
                    saved = await client.download_profile_photo(ent, file=str(out_path))
                    if saved:
                        p = Path(str(saved))
                        cwd = Path(".").resolve()
                        if p.is_absolute() and p.is_relative_to(cwd):
                            results[str(did)] = str(p.relative_to(cwd).as_posix())
                        else:
                            results[str(did)] = str(saved)
                    else:
                        results[str(did)] = ""
                except Exception:
                    results[str(did)] = ""

            await client.disconnect()

        asyncio.run(_run_batch())

    print(json.dumps(results, ensure_ascii=False))


@app.command("dialog-preview-json")
def dialog_preview_json_cmd(
    dialog_id: int = typer.Argument(..., help="dialog_id из catalog-json."),
    limit: int = typer.Option(20, "--limit", help="Сколько последних сообщений вернуть."),
) -> None:
    """Вернуть последние сообщения диалога из Postgres в JSON (для UI превью).

    Кэширование делается на стороне UI; команда всегда отдаёт актуальное состояние локальной БД.
    """
    s = get_settings()
    conn = connect(s.postgres_dsn)
    init_db(conn)
    did = int(dialog_id)
    lim = max(1, min(50, int(limit)))
    meta = conn.execute(
        "SELECT refreshed_at FROM tg_dialog_preview_meta WHERE dialog_id=%s;",
        (did,),
    ).fetchone()
    refreshed_at = meta["refreshed_at"] if meta is not None else None

    rows = conn.execute(
        """
        SELECT message_id, date, sender_id, text
        FROM messages
        WHERE chat_id=%s
        ORDER BY message_id DESC
        LIMIT %s;
        """,
        (did, lim),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        out.append(
            {
                "message_id": int(r["message_id"]),
                "date": r["date"],
                "sender_id": int(r["sender_id"]) if r["sender_id"] is not None else None,
                "text": r["text"] or "",
            }
        )
    # UI удобно: пусть порядок будет "снизу-вверх" (старые → новые)
    out.reverse()
    print(json.dumps({"dialog_id": did, "messages": out, "refreshed_at": refreshed_at, "source": "postgres"}, ensure_ascii=False))


@app.command("dialog-preview-refresh")
def dialog_preview_refresh_cmd(
    dialog_id: int = typer.Argument(..., help="dialog_id из catalog-json."),
    limit: int = typer.Option(20, "--limit", help="Сколько последних сообщений подтянуть из Telegram."),
) -> None:
    """Подтянуть последние сообщения из Telegram, записать в Postgres и вернуть JSON для UI превью."""
    s = get_settings()
    if s.telegram_api_id is None or not s.telegram_api_hash:
        raise typer.BadParameter("Для dialog-preview-refresh нужны TELEGRAM_API_ID и TELEGRAM_API_HASH в .env")
    conn = connect(s.postgres_dsn)
    init_db(conn)

    did = int(dialog_id)
    lim = max(1, min(50, int(limit)))

    from datetime import datetime, timezone

    def _now_iso() -> str:
        return datetime.now(tz=timezone.utc).isoformat()

    def _json_default(o: Any) -> Any:
        dt = getattr(o, "isoformat", None)
        if callable(dt):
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

    from telethon import TelegramClient

    async def _run() -> list[dict[str, Any]]:
        client = TelegramClient(s.telegram_session_path, s.telegram_api_id, s.telegram_api_hash)
        await client.connect()
        if not await client.is_user_authorized():
            await client.disconnect()
            raise RuntimeError("TelegramClient не авторизован. Сначала выполните telegram-login или ingest с логином.")

        try:
            ent = await client.get_entity(did)
        except Exception as e:
            await client.disconnect()
            raise RuntimeError(f"Не удалось получить сущность диалога из Telegram (dialog_id={did}): {e}") from e
        msgs = await client.get_messages(ent, limit=lim)
        await client.disconnect()

        out: list[dict[str, Any]] = []
        for m in reversed(list(msgs)):
            mid = int(getattr(m, "id", 0) or 0)
            if not mid:
                continue
            date = getattr(m, "date", None)
            date_s = date.isoformat() if date is not None else None
            sender_id = getattr(m, "sender_id", None)
            text = getattr(m, "message", None) or getattr(m, "text", None) or ""
            try:
                raw = m.to_dict()
            except Exception:
                raw = None
            out.append(
                {
                    "chat_id": did,
                    "message_id": mid,
                    "date": date_s,
                    "sender_id": int(sender_id) if sender_id is not None else None,
                    "text": str(text or ""),
                    "raw_json": json.dumps(raw, ensure_ascii=False, default=_json_default) if raw is not None else None,
                }
            )
        return out

    pulled = asyncio.run(_run())
    # Upsert: messages хранит PK(chat_id, message_id), поэтому используем ON CONFLICT DO NOTHING (новые) и не трогаем старые.
    for m in pulled:
        conn.execute(
            """
            INSERT INTO messages(
                chat_id, message_id, date, sender_id, text,
                reply_to_message_id, fwd_from_chat_id, fwd_from_message_id, raw_json
            ) VALUES(%s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT(chat_id, message_id) DO NOTHING;
            """,
            (
                int(m["chat_id"]),
                int(m["message_id"]),
                m["date"],
                m["sender_id"],
                m["text"],
                None,
                None,
                None,
                m["raw_json"],
            ),
        )
    refreshed_at = _now_iso()
    conn.execute(
        "INSERT INTO tg_dialog_preview_meta(dialog_id, refreshed_at) VALUES(%s, %s) "
        "ON CONFLICT(dialog_id) DO UPDATE SET refreshed_at=excluded.refreshed_at;",
        (did, refreshed_at),
    )
    conn.commit()

    # Возвращаем превью из Postgres (это и есть “признак, что это произошло в Postgres”).
    rows = conn.execute(
        """
        SELECT message_id, date, sender_id, text
        FROM messages
        WHERE chat_id=%s
        ORDER BY message_id DESC
        LIMIT %s;
        """,
        (did, lim),
    ).fetchall()
    out2: list[dict[str, Any]] = []
    for r in rows:
        out2.append(
            {
                "message_id": int(r["message_id"]),
                "date": r["date"],
                "sender_id": int(r["sender_id"]) if r["sender_id"] is not None else None,
                "text": r["text"] or "",
            }
        )
    out2.reverse()
    print(json.dumps({"dialog_id": did, "messages": out2, "refreshed_at": refreshed_at, "source": "telegram"}, ensure_ascii=False))


@app.command("ingest-flow")
def ingest_flow_cmd(
    name: str = typer.Argument(..., help="Имя потока."),
    per_chat_limit_messages: Optional[int] = typer.Option(None, help="Ограничить количество сообщений на чат (для отладки)."),
    login: str = typer.Option("code", "--login", help="code или qr"),
) -> None:
    """Выгрузить сообщения только по диалогам, входящим в выбранный поток."""
    s = get_settings()
    if s.telegram_api_id is None or not s.telegram_api_hash:
        raise typer.BadParameter("Для ingest-channel нужны TELEGRAM_API_ID и TELEGRAM_API_HASH в .env")
    conn = connect(s.postgres_dsn)
    init_db(conn)
    per_chat_limit = (
        per_chat_limit_messages if per_chat_limit_messages is not None else s.ingest_per_chat_limit_messages
    )
    auto_cycle = per_chat_limit is not None
    console.print(f"[cyan]Ingest[/cyan] per_chat_limit_messages={per_chat_limit} auto_cycle={auto_cycle}")
    cleaned = cleanup_broken_raw_json(conn, log=lambda msg: print(msg, flush=True))
    if cleaned:
        console.print(f"[yellow]WARN[/yellow] raw_json очищено: {cleaned}")
    row = conn.execute("SELECT flow_id FROM flows WHERE name=%s", (name,)).fetchone()
    if row is None:
        raise typer.BadParameter(f"Поток не найден: {name}")
    fid = int(row["flow_id"])
    ids = [int(r["dialog_id"]) for r in conn.execute("SELECT dialog_id FROM flow_dialogs WHERE flow_id=%s", (fid,))]
    if not ids:
        raise typer.BadParameter(f"В потоке '{name}' нет диалогов.")
    console.print(f"[cyan]Ingest[/cyan] flow='{name}' dialogs={len(ids)}")
    def emit(payload: dict[str, Any]) -> None:
        print("@@progress " + json.dumps(payload, ensure_ascii=False), flush=True)
    stats = asyncio.run(
        telegram_ingest(
            conn=conn,
            session_path=s.telegram_session_path,
            api_id=s.telegram_api_id,
            api_hash=s.telegram_api_hash,
            limit_chats=None,
            only_chat_ids=ids,
            per_chat_limit_messages=per_chat_limit,
            batch_size=s.ingest_batch_size,
            login_method=login,
            force_sms=False,
            log=lambda msg: print(msg, flush=True),
            progress=emit,
            auto_cycle=auto_cycle,
        )
    )
    console.print(
        f"[green]OK[/green] Поток: {name}. Чатов обработано: {stats.chats_processed}, новых сообщений: {stats.messages_inserted}"
    )


@app.command("ingest-reset-cursor")
def ingest_reset_cursor_cmd(
    flow: str = typer.Option(..., "--flow", help="Имя потока."),
) -> None:
    """Сбросить ingest-курсор для потока (перечитать с начала)."""
    s = get_settings()
    conn = connect(s.postgres_dsn)
    init_db(conn)
    row = conn.execute("SELECT flow_id, name FROM flows WHERE name=%s", (flow,)).fetchone()
    if row is None:
        raise typer.BadParameter(f"Поток не найден: {flow}")
    fid = int(row["flow_id"])
    ids = [
        int(r["dialog_id"])
        for r in conn.execute(
            "SELECT dialog_id FROM flow_dialogs WHERE flow_id=%s;",
            (fid,),
        )
    ]
    if not ids:
        raise typer.BadParameter(f"В потоке '{flow}' нет диалогов.")
    conn.executemany(
        "UPDATE chats SET last_ingested_message_id=NULL WHERE chat_id=%s;",
        [(i,) for i in ids],
    )
    conn.commit()
    console.print(f"[green]OK[/green] ingest-курсор сброшен: поток '{flow}', чатов={len(ids)}")

# --- Deprecated aliases (временная совместимость) ---
@app.command("channel-create", hidden=True)
def channel_create_cmd(name: str = typer.Argument(...)) -> None:
    console.print("[yellow]DEPRECATED[/yellow] Используйте: flow-create")
    flow_create_cmd(name)

@app.command("channel-add", hidden=True)
def channel_add_cmd(name: str = typer.Argument(...), dialog_id: int = typer.Argument(...)) -> None:
    console.print("[yellow]DEPRECATED[/yellow] Используйте: flow-add")
    flow_add_cmd(name, dialog_id)

@app.command("channel-remove", hidden=True)
def channel_remove_cmd(name: str = typer.Argument(...), dialog_id: int = typer.Argument(...)) -> None:
    console.print("[yellow]DEPRECATED[/yellow] Используйте: flow-remove")
    flow_remove_cmd(name, dialog_id)

@app.command("ingest-channel", hidden=True)
def ingest_channel_cmd(name: str = typer.Argument(...), per_chat_limit_messages: Optional[int] = typer.Option(None), login: str = typer.Option("code", "--login")) -> None:
    console.print("[yellow]DEPRECATED[/yellow] Используйте: ingest-flow")
    ingest_flow_cmd(name, per_chat_limit_messages=per_chat_limit_messages, login=login)


@app.command("import-desktop")
def import_desktop_cmd(
    export_path: str = typer.Argument(..., help="Папка экспорта Telegram Desktop (JSON)."),
    limit_chats: Optional[int] = typer.Option(None, help="Сколько чатов импортировать (для отладки)."),
    per_chat_limit_messages: Optional[int] = typer.Option(None, help="Ограничить сообщений на чат (для отладки)."),
) -> None:
    """Импортировать экспорт Telegram Desktop (JSON) в Postgres."""
    s = get_settings()
    conn = connect(s.postgres_dsn)
    init_db(conn)
    stats = import_telegram_desktop_export(
        conn=conn,
        export_path=export_path,
        limit_chats=limit_chats,
        per_chat_limit_messages=per_chat_limit_messages,
        batch_size=s.ingest_batch_size,
    )
    console.print(
        f"[green]OK[/green] Импортировано чатов: {stats.chats_imported}, новых сообщений записано: {stats.messages_inserted}"
    )


@app.command("index")
def index_cmd(
    flow: Optional[str] = typer.Option(None, "--flow", "--channel", help="Индексировать только один поток (ваша структура)."),
    limit: Optional[int] = typer.Option(None, help="Ограничить число сообщений для индексации (для отладки)."),
    threads: bool = typer.Option(False, "--threads", help="Индексировать цепочки обсуждений (kb_threads)."),
    kb: bool = typer.Option(False, "--kb", help="Индексировать базу знаний (summary/facts/qa)."),
    reindex: bool = typer.Option(False, "--reindex", help="Переиндексировать и обновить payload (kind и др.)."),
) -> None:
    """Проиндексировать новые сообщения в Qdrant.

    В новой схеме коллекция = один channel (ваша структура).
    """
    s = get_settings()

    conn = connect(s.postgres_dsn)
    init_db(conn)

    rows = conn.execute("SELECT flow_id, name FROM flows ORDER BY flow_id;").fetchall()
    if not rows:
        raise typer.BadParameter("Нет ни одного потока. Создайте поток и добавьте туда диалоги, затем запустите index.")

    if flow:
        rows = [r for r in rows if str(r["name"]) == flow]
        if not rows:
            raise typer.BadParameter(f"Поток не найден: {flow}")

    total = 0
    for r in rows:
        fid = int(r["flow_id"])
        name = str(r["name"])
        coll = collection_for_flow(name)
        try:
            _ensure_qdrant_collection(flow_name=name, settings=s)
        except Exception as e:
            console.print(f"[yellow]WARN[/yellow] не удалось синхронизировать коллекцию Qdrant: {e}")
        console.print(f"[cyan]Index[/cyan] поток='{name}' → collection={coll}")
        n = (
            index_kb_items(
                conn=conn,
                qdrant_url=s.qdrant_url,
                qdrant_api_key=s.qdrant_api_key,
                collection=coll,
                flow_id=fid,
                flow_name=name,
                embeddings_base_url=s.resolved_embeddings_base_url(),
                embeddings_api_key=s.resolved_embeddings_api_key(),
                embeddings_model=s.embeddings_model,
                embeddings_endpoint=s.embeddings_endpoint,
                embeddings_api_key_header=s.embeddings_api_key_header,
                embeddings_batch_size=s.embeddings_batch_size,
                embeddings_normalize=s.embeddings_normalize,
                upsert_batch_size=s.qdrant_upsert_batch_size,
                limit=limit,
                force=reindex,
            )
            if kb
            else index_threads(
                conn=conn,
                qdrant_url=s.qdrant_url,
                qdrant_api_key=s.qdrant_api_key,
                collection=coll,
                flow_id=fid,
                flow_name=name,
                embeddings_base_url=s.resolved_embeddings_base_url(),
                embeddings_api_key=s.resolved_embeddings_api_key(),
                embeddings_model=s.embeddings_model,
                embeddings_endpoint=s.embeddings_endpoint,
                embeddings_api_key_header=s.embeddings_api_key_header,
                embeddings_batch_size=s.embeddings_batch_size,
                embeddings_normalize=s.embeddings_normalize,
                upsert_batch_size=s.qdrant_upsert_batch_size,
                limit=limit,
                force=reindex,
            )
            if threads
            else index_messages(
                conn=conn,
                qdrant_url=s.qdrant_url,
                qdrant_api_key=s.qdrant_api_key,
                collection=coll,
                flow_id=fid,
                flow_name=name,
                embeddings_base_url=s.resolved_embeddings_base_url(),
                embeddings_api_key=s.resolved_embeddings_api_key(),
                embeddings_model=s.embeddings_model,
                embeddings_endpoint=s.embeddings_endpoint,
                embeddings_api_key_header=s.embeddings_api_key_header,
                embeddings_batch_size=s.embeddings_batch_size,
                embeddings_normalize=s.embeddings_normalize,
                upsert_batch_size=s.qdrant_upsert_batch_size,
                limit=limit,
                force=reindex,
            )
        )
        total += n
        console.print(f"  indexed: {n}")

    console.print(f"[green]OK[/green] Проиндексировано сообщений (в сумме): {total}")


@app.command("retrieve")
def retrieve_cmd(
    query: str = typer.Argument(..., help="Поисковый запрос (семантический)."),
    top_k: Optional[int] = typer.Option(None, help="Сколько результатов вернуть."),
    flow: Optional[str] = typer.Option(None, "--flow", "--channel", help="Искать только в одном потоке (ваша структура)."),
) -> None:
    """Только retrieval: эмбеддинг запроса → поиск в Qdrant → печать top-k (без vLLM).

    По умолчанию ищем по всем channel-коллекциям и мерджим top-k по score.
    """
    s = get_settings()
    k = top_k or s.rag_top_k
    conn = connect(s.postgres_dsn)
    init_db(conn)

    emb = EmbeddingServerClient(
        base_url=s.resolved_embeddings_base_url(),
        api_key=s.resolved_embeddings_api_key(),
        timeout_s=float(s.embeddings_timeout_s),
        endpoint=s.embeddings_endpoint,
        api_key_header=s.embeddings_api_key_header,
    )
    qvec = emb.embed(
        texts=[query],
        model=s.embeddings_model,
        batch_size=s.embeddings_batch_size,
        normalize_embeddings=s.embeddings_normalize,
    )[0]

    from qdrant_client import QdrantClient

    qc = QdrantClient(url=s.qdrant_url, api_key=s.qdrant_api_key)
    q = QdrantFacade(client=qc)

    flows = conn.execute("SELECT flow_id, name FROM flows ORDER BY flow_id;").fetchall()
    if not flows:
        raise typer.BadParameter("Нет ни одного потока. Сначала создайте поток и проиндексируйте его (index).")
    if flow:
        flows = [r for r in flows if str(r["name"]) == flow]
        if not flows:
            raise typer.BadParameter(f"Поток не найден: {flow}")

    merged: dict[tuple[int, int], dict[str, Any]] = {}
    # Важно: Qdrant не умеет искать по нескольким коллекциям одним запросом, поэтому делаем N запросов и мерджим.
    for r in flows:
        name = str(r["name"])
        coll = collection_for_flow(name)
        if not qc.collection_exists(coll):
            continue
        hits = q.search(collection=coll, vector=qvec, limit=k, with_payload=True)
        for h in hits:
            p = h.payload or {}
            try:
                key = (int(p.get("chat_id")), int(p.get("message_id")))
            except Exception:
                continue
            score = float(getattr(h, "score", 0.0))
            cur = merged.get(key)
            if cur is None or score > float(cur.get("score", 0.0)):
                merged[key] = {"score": score, "collection": coll, "payload": p}

    best = sorted(merged.values(), key=lambda x: float(x["score"]), reverse=True)[:k]

    table = Table(title="Результаты поиска (Qdrant)")
    table.add_column("score", justify="right")
    table.add_column("collection")
    table.add_column("chat_id")
    table.add_column("message_id")
    table.add_column("date")
    table.add_column("text", overflow="fold")
    for row in best:
        p = row["payload"] or {}
        txt = (p.get("text") or "").replace("\n", " ").strip()
        if len(txt) > 200:
            txt = txt[:200] + "…"
        table.add_row(
            f"{float(row['score']):.4f}",
            str(row["collection"]),
            str(p.get("chat_id")),
            str(p.get("message_id")),
            str(p.get("date")),
            txt,
        )
    console.print(table)


@app.command("models")
def models_cmd() -> None:
    """Показать модели, которые vLLM отдаёт через /v1/models."""
    s = get_settings()
    llm = OpenAICompatClient(
        base_url=s.vllm_base_url,
        api_key=s.vllm_api_key,
        timeout_s=float(s.vllm_timeout_s),
    )
    data = llm.models()
    table = Table(title="vLLM models (/v1/models)")
    table.add_column("id")
    table.add_column("owned_by")
    for m in data:
        table.add_row(str(m.get("id")), str(m.get("owned_by")))
    console.print(table)


@app.command("ask")
def ask_cmd(
    question: str = typer.Argument(..., help="Вопрос к вашей базе знаний."),
    top_k: Optional[int] = typer.Option(None, help="Сколько фрагментов контекста брать из Qdrant."),
    flow: Optional[str] = typer.Option(None, "--flow", "--channel", help="Брать контекст только из одного потока (ваша структура)."),
) -> None:
    """RAG-запрос: эмбеддинг вопроса → поиск в Qdrant → ответ через vLLM.

    По умолчанию берём контекст из всех channel-коллекций и мерджим по score.
    """
    s = get_settings()

    k = top_k or s.rag_top_k
    conn = connect(s.postgres_dsn)
    init_db(conn)

    emb = EmbeddingServerClient(
        base_url=s.resolved_embeddings_base_url(),
        api_key=s.resolved_embeddings_api_key(),
        timeout_s=float(s.embeddings_timeout_s),
        endpoint=s.embeddings_endpoint,
        api_key_header=s.embeddings_api_key_header,
    )
    qvec = emb.embed(
        texts=[question],
        model=s.embeddings_model,
        batch_size=s.embeddings_batch_size,
        normalize_embeddings=s.embeddings_normalize,
    )[0]

    from qdrant_client import QdrantClient

    qc = QdrantClient(url=s.qdrant_url, api_key=s.qdrant_api_key)
    q = QdrantFacade(client=qc)

    flows = conn.execute("SELECT flow_id, name FROM flows ORDER BY flow_id;").fetchall()
    if not flows:
        raise typer.BadParameter("Нет ни одного потока. Сначала создайте поток и проиндексируйте его (index).")
    if flow:
        flows = [r for r in flows if str(r["name"]) == flow]
        if not flows:
            raise typer.BadParameter(f"Поток не найден: {flow}")

    merged: dict[tuple[int, int], dict[str, Any]] = {}
    for r in flows:
        name = str(r["name"])
        coll = collection_for_flow(name)
        if not qc.collection_exists(coll):
            continue
        hits = q.search(collection=coll, vector=qvec, limit=k, with_payload=True)
        for h in hits:
            p = h.payload or {}
            try:
                key = (int(p.get("chat_id")), int(p.get("message_id")))
            except Exception:
                continue
            score = float(getattr(h, "score", 0.0))
            cur = merged.get(key)
            if cur is None or score > float(cur.get("score", 0.0)):
                merged[key] = {"score": score, "collection": coll, "payload": p}

    best = sorted(merged.values(), key=lambda x: float(x["score"]), reverse=True)[:k]

    contexts: list[str] = []
    sources: list[dict[str, Any]] = []
    for row in best:
        p = row["payload"] or {}
        text = (p.get("text") or "").strip()
        if not text:
            continue
        meta = (
            f"collection={row['collection']} "
            f"chat_id={p.get('chat_id')} message_id={p.get('message_id')} date={p.get('date')}"
        )
        contexts.append(f"[{meta}]\n{text}")
        sources.append(
            {
                "score": float(row["score"]),
                "collection": row["collection"],
                "chat_id": p.get("chat_id"),
                "message_id": p.get("message_id"),
                "date": p.get("date"),
            }
        )

    context_block = "\n\n---\n\n".join(contexts[:k])

    llm = OpenAICompatClient(
        base_url=s.vllm_base_url,
        api_key=s.vllm_api_key,
        timeout_s=float(s.vllm_timeout_s),
    )
    model = resolve_vllm_chat_model(llm, s.vllm_chat_model)
    answer = llm.chat_completions(
        model=model,
        messages=[
            {
                "role": "system",
                "content": (
                    "Ты помощник для анализа переписок Telegram. "
                    "Отвечай кратко и по делу. "
                    "Используй ТОЛЬКО предоставленный контекст. "
                    "Если в контексте нет ответа — так и скажи."
                ),
            },
            {"role": "user", "content": f"Вопрос:\n{question}\n\nКонтекст:\n{context_block}"},
        ],
        temperature=0.1,
        max_tokens=900,
    )

    console.print("\n[bold]Ответ[/bold]\n")
    console.print(answer)

    if sources:
        table = Table(title="Источники (top-k из Qdrant)")
        table.add_column("score", justify="right")
        table.add_column("collection")
        table.add_column("chat_id")
        table.add_column("message_id")
        table.add_column("date")
        for srow in sources[:k]:
            table.add_row(
                f"{srow['score']:.4f}",
                str(srow["collection"]),
                str(srow["chat_id"]),
                str(srow["message_id"]),
                str(srow["date"]),
            )
        console.print()
        console.print(table)


def main() -> None:
    app()


if __name__ == "__main__":
    main()

