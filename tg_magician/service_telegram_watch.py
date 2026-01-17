from __future__ import annotations

import asyncio
import signal
import time

from .config import get_settings
from .db import connect
from .telegram_ingest import ingest as telegram_ingest
from .tg_catalog import sync_catalog


def _log(msg: str) -> None:
    print(f"[telegram-worker] {msg}", flush=True)


async def _run_catalog_sync(conn, settings) -> None:
    if settings.telegram_api_id is None or not settings.telegram_api_hash:
        _log("пропуск sync_catalog: TELEGRAM_API_ID/TELEGRAM_API_HASH не заданы")
        return
    await sync_catalog(
        conn=conn,
        session_path=settings.telegram_session_path,
        api_id=settings.telegram_api_id,
        api_hash=settings.telegram_api_hash,
        limit_dialogs=None,
        progress=None,
        should_cancel=None,
    )


async def _run_ingest(conn, settings) -> None:
    if settings.telegram_api_id is None or not settings.telegram_api_hash:
        _log("пропуск ingest: TELEGRAM_API_ID/TELEGRAM_API_HASH не заданы")
        return
    rows = conn.execute(
        "SELECT DISTINCT dialog_id FROM flow_dialogs ORDER BY dialog_id;"
    ).fetchall()
    ids = [int(r["dialog_id"]) for r in rows]
    if not ids:
        _log("нет диалогов в потоках — ingest пропущен")
        return
    per_chat_limit = settings.ingest_per_chat_limit_messages
    auto_cycle = per_chat_limit is not None
    _log(f"ingest start: dialogs={len(ids)} per_chat_limit={per_chat_limit} auto_cycle={auto_cycle}")
    await telegram_ingest(
        conn=conn,
        session_path=settings.telegram_session_path,
        api_id=settings.telegram_api_id,
        api_hash=settings.telegram_api_hash,
        limit_chats=None,
        only_chat_ids=ids,
        per_chat_limit_messages=per_chat_limit,
        batch_size=settings.ingest_batch_size,
        login_method="code",
        force_sms=False,
        log=lambda msg: _log(msg),
        progress=None,
        auto_cycle=auto_cycle,
    )


async def main() -> None:
    settings = get_settings()
    conn = connect(settings.postgres_dsn)

    stop_event = asyncio.Event()

    def _stop() -> None:
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _stop)
        except NotImplementedError:
            signal.signal(sig, lambda *_: _stop())

    last_catalog_ts = 0.0
    while not stop_event.is_set():
        try:
            now = time.time()
            if settings.catalog_sync_interval_s > 0 and now - last_catalog_ts >= settings.catalog_sync_interval_s:
                _log("sync_catalog start")
                await _run_catalog_sync(conn, settings)
                last_catalog_ts = now
                _log("sync_catalog done")

            await _run_ingest(conn, settings)
        except Exception as e:
            _log(f"ошибка цикла: {e}")
            try:
                conn.rollback()
            except Exception:
                pass

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=settings.telegram_watch_interval_s)
        except asyncio.TimeoutError:
            continue

    _log("stopped")
    conn.close()


if __name__ == "__main__":
    asyncio.run(main())
