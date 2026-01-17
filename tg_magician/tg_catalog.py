from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from telethon import TelegramClient
from telethon.tl.functions.messages import GetDialogFiltersRequest

from . import db
from .pipelines import DEFAULT_PIPELINE_KEY, PIPELINES, pipeline_title
from .qdrant import collection_for_flow


def _now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat()

def _json_default(o: Any) -> Any:
    """Сериализация для raw_json: Telethon иногда кладёт сюда datetime и другие объекты.

    Нам важно: (1) никогда не падать на json.dumps, (2) сохранить хоть какую-то диагностическую ценность.
    """
    if isinstance(o, datetime):
        return o.isoformat()
    # Telethon-объекты часто имеют to_dict()
    to_dict = getattr(o, "to_dict", None)
    if callable(to_dict):
        try:
            return to_dict()
        except Exception:
            pass
    return str(o)


@dataclass(frozen=True)
class CatalogSyncStats:
    dialogs_upserted: int
    folders_upserted: int
    folder_links_upserted: int
    cancelled: bool = False


def _entity_type(entity: Any) -> str:
    return type(entity).__name__

def _photo_id(entity: Any) -> int | None:
    """Стабильный ключ аватарки для кэша (меняется, когда меняется фото профиля)."""
    try:
        p = getattr(entity, "photo", None)
        pid = getattr(p, "photo_id", None)
        if pid is None:
            return None
        pid = int(pid)
        return pid if pid != 0 else None
    except Exception:
        return None

ProgressFn = Callable[[dict[str, Any]], None]


def _emit(progress: ProgressFn | None, payload: dict[str, Any]) -> None:
    if progress is None:
        return
    try:
        progress(payload)
    except Exception:
        # Никогда не валим синк из‑за проблем с прогрессом
        pass


async def sync_catalog(
    *,
    conn,
    session_path: str,
    api_id: int,
    api_hash: str,
    limit_dialogs: int | None = None,
    progress: ProgressFn | None = None,
    should_cancel: Callable[[], bool] | None = None,
    commit_every: int = 50,
    progress_every: int = 25,
) -> CatalogSyncStats:
    def cancelled() -> bool:
        return bool(should_cancel and should_cancel())

    _emit(
        progress,
        {"kind": "stage", "stage": "connect", "status": "start", "msg": "Подключение к Telegram…"},
    )
    client = TelegramClient(session_path, api_id, api_hash)
    await client.connect()
    if not await client.is_user_authorized():
        raise RuntimeError("TelegramClient не авторизован. Сначала выполните telegram-login или ingest с логином.")
    _emit(progress, {"kind": "stage", "stage": "connect", "status": "done"})

    # Диалоги
    dlg_n = 0
    cur = conn.cursor()
    _emit(
        progress,
        {
            "kind": "stage",
            "stage": "dialogs",
            "status": "start",
            "msg": "Синхронизация списка диалогов…",
            "commit_every": commit_every,
            "progress_every": progress_every,
        },
    )
    async for d in client.iter_dialogs(limit=limit_dialogs):
        if cancelled():
            conn.commit()
            await client.disconnect()
            _emit(progress, {"kind": "stage", "stage": "dialogs", "status": "cancelled"})
            return CatalogSyncStats(dialogs_upserted=dlg_n, folders_upserted=0, folder_links_upserted=0, cancelled=True)

        entity = d.entity
        did = int(getattr(entity, "id", 0) or 0)
        if not did:
            continue
        title = getattr(entity, "title", None) or getattr(entity, "first_name", None) or None
        username = getattr(entity, "username", None)
        raw = None
        try:
            raw = d.to_dict()
        except Exception:
            raw = None
        pid = _photo_id(entity)
        cur.execute(
            """
            INSERT INTO tg_dialogs(dialog_id, title, username, dialog_type, is_pinned, unread_count, raw_json, photo_id)
            VALUES(%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT(dialog_id) DO UPDATE SET
                title=excluded.title,
                username=excluded.username,
                dialog_type=excluded.dialog_type,
                is_pinned=excluded.is_pinned,
                unread_count=excluded.unread_count,
                raw_json=excluded.raw_json,
                photo_id=excluded.photo_id;
            """,
            (
                did,
                title,
                username,
                _entity_type(entity),
                1 if bool(getattr(d, "pinned", False)) else 0,
                int(getattr(d, "unread_count", 0) or 0),
                json.dumps(raw, ensure_ascii=False, default=_json_default) if raw is not None else None,
                pid,
            ),
        )
        dlg_n += 1
        if dlg_n % progress_every == 0:
            _emit(
                progress,
                {
                    "kind": "progress",
                    "stage": "dialogs",
                    "done": dlg_n,
                    "total": limit_dialogs,
                    "msg": f"Диалоги обработаны: {dlg_n}",
                },
            )
        if dlg_n % commit_every == 0:
            conn.commit()

    conn.commit()
    _emit(
        progress,
        {
            "kind": "stage",
            "stage": "dialogs",
            "status": "done",
            "done": dlg_n,
            "total": limit_dialogs,
        },
    )

    # Папки (dialog filters) — это то, что Telegram Desktop называет “Папки”
    if cancelled():
        await client.disconnect()
        _emit(progress, {"kind": "stage", "stage": "folders", "status": "cancelled"})
        return CatalogSyncStats(dialogs_upserted=dlg_n, folders_upserted=0, folder_links_upserted=0, cancelled=True)

    _emit(progress, {"kind": "stage", "stage": "folders", "status": "start", "msg": "Синхронизация папок (filters)…"})
    folders_resp = await client(GetDialogFiltersRequest())
    # В разных версиях Telethon это может быть:
    # - messages.DialogFilters(filters=[...])
    # - уже список/итерируемое
    folders = getattr(folders_resp, "filters", None)
    if folders is None:
        folders = folders_resp
    folder_n = 0
    link_n = 0

    # Важно для stop/resume: не убиваем старые связи, пока не построим новые.
    # Собираем в temp-таблицу и только в самом конце атомарно заменяем.
    conn.execute("DROP TABLE IF EXISTS tg_folder_dialogs_stage;")
    conn.execute(
        """
        CREATE TEMP TABLE tg_folder_dialogs_stage(
            folder_id BIGINT NOT NULL,
            dialog_id BIGINT NOT NULL,
            PRIMARY KEY(folder_id, dialog_id)
        );
        """
    )
    for f in folders:
        if cancelled():
            conn.commit()
            await client.disconnect()
            _emit(progress, {"kind": "stage", "stage": "folders", "status": "cancelled"})
            return CatalogSyncStats(
                dialogs_upserted=dlg_n,
                folders_upserted=folder_n,
                folder_links_upserted=link_n,
                cancelled=True,
            )
        if f is None:
            continue
        fid = int(getattr(f, "id", 0) or 0)
        title = getattr(f, "title", None)
        raw = None
        try:
            raw = f.to_dict()
        except Exception:
            raw = None
        conn.execute(
            """
            INSERT INTO tg_folders(folder_id, title, raw_json)
            VALUES(%s, %s, %s)
            ON CONFLICT(folder_id) DO UPDATE SET title=excluded.title, raw_json=excluded.raw_json;
            """,
            (fid, title, json.dumps(raw, ensure_ascii=False, default=_json_default) if raw is not None else None),
        )
        folder_n += 1

        include_peers = getattr(f, "include_peers", None) or []
        for p in include_peers:
            # PeerUser/PeerChat/PeerChannel
            did = int(getattr(p, "user_id", 0) or getattr(p, "chat_id", 0) or getattr(p, "channel_id", 0) or 0)
            if did:
                conn.execute("INSERT INTO tg_folder_dialogs_stage(folder_id, dialog_id) VALUES(%s, %s) ON CONFLICT DO NOTHING;", (fid, did))
                link_n += 1

    # Атомарно заменяем связи
    conn.execute("DELETE FROM tg_folder_dialogs;")
    conn.execute(
        "INSERT INTO tg_folder_dialogs(folder_id, dialog_id) SELECT folder_id, dialog_id FROM tg_folder_dialogs_stage ON CONFLICT DO NOTHING;"
    )
    conn.commit()
    _emit(
        progress,
        {
            "kind": "stage",
            "stage": "folders",
            "status": "done",
            "folders": folder_n,
            "links": link_n,
        },
    )
    await client.disconnect()
    return CatalogSyncStats(dialogs_upserted=dlg_n, folders_upserted=folder_n, folder_links_upserted=link_n)


def catalog_snapshot(conn) -> dict[str, Any]:
    folders = []
    for r in conn.execute("SELECT folder_id, title FROM tg_folders ORDER BY folder_id;"):
        folders.append({"folder_id": int(r["folder_id"]), "title": r["title"]})

    folder_map: dict[int, list[int]] = {}
    for r in conn.execute("SELECT folder_id, dialog_id FROM tg_folder_dialogs;"):
        folder_map.setdefault(int(r["folder_id"]), []).append(int(r["dialog_id"]))

    # Быстрый подсчёт сообщений по chat_id из локальной Postgres.
    # Если таблица messages очень большая, ограничим время запроса и тихо пропустим счётчики.
    msg_counts: dict[int, int] = {}
    try:
        try:
            conn.execute("SET statement_timeout = '2s';")
        except Exception:
            pass
        for r in conn.execute("SELECT chat_id, COUNT(*) AS n FROM messages GROUP BY chat_id;"):
            msg_counts[int(r["chat_id"])] = int(r["n"] or 0)
    except Exception:
        # Если таблицы messages ещё нет / БД неинициализирована — просто не показываем счётчики.
        msg_counts = {}
    finally:
        try:
            conn.execute("SET statement_timeout = '0';")
        except Exception:
            pass

    dialogs = []
    for r in conn.execute(
        "SELECT dialog_id, title, username, dialog_type, is_pinned, unread_count, photo_id FROM tg_dialogs ORDER BY title;"
    ):
        did = int(r["dialog_id"])
        dialogs.append(
            {
                "dialog_id": did,
                "title": r["title"],
                "username": r["username"],
                "dialog_type": r["dialog_type"],
                "is_pinned": bool(r["is_pinned"]),
                "unread_count": int(r["unread_count"] or 0),
                "message_count": int(msg_counts.get(did, 0)),
                "photo_id": int(r["photo_id"]) if r["photo_id"] is not None else None,
            }
        )

    flows = []
    for f in conn.execute(
        "SELECT flow_id, name, created_at, pipeline_key FROM flows ORDER BY flow_id;"
    ):
        fid = int(f["flow_id"])
        pkey = f["pipeline_key"]
        ds = [int(r["dialog_id"]) for r in conn.execute("SELECT dialog_id FROM flow_dialogs WHERE flow_id=%s", (fid,))]
        flows.append(
            {
                "flow_id": fid,
                "name": f["name"],
                "created_at": f["created_at"],
                "pipeline_key": pkey,
                "pipeline_title": pipeline_title(str(pkey)) if pkey else None,
                "collection": collection_for_flow(str(f["name"])),
                "dialog_ids": ds,
            }
        )

    pipelines = [
        {"key": p.key, "title": p.title, "description": p.description} for p in PIPELINES
    ]
    return {
        "generated_at": _now_iso(),
        "folders": [{**f, "dialog_ids": folder_map.get(f["folder_id"], [])} for f in folders],
        "dialogs": dialogs,
        "flows": flows,
        "pipelines": pipelines,
        "default_pipeline_key": DEFAULT_PIPELINE_KEY,
    }

