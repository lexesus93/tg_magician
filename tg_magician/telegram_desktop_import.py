from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from . import db


def _stable_negative_int_id(key: str) -> int:
    # Детерминированный отрицательный int64, чтобы не конфликтовать с реальными chat_id из API.
    b = uuid.uuid5(uuid.NAMESPACE_URL, key).bytes
    n = int.from_bytes(b[:8], "big", signed=False) & ((1 << 63) - 1)
    if n == 0:
        n = 1
    return -int(n)


def _coerce_int(v: Any) -> int | None:
    if v is None:
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str):
        s = v.strip()
        if s.isdigit():
            try:
                return int(s)
            except Exception:
                return None
    return None


def _extract_text(text_field: Any) -> str:
    # В JSON экспорте Telegram Desktop поле text бывает строкой или списком сегментов.
    if text_field is None:
        return ""
    if isinstance(text_field, str):
        return text_field
    if isinstance(text_field, list):
        parts: list[str] = []
        for x in text_field:
            if isinstance(x, str):
                parts.append(x)
            elif isinstance(x, dict):
                # Обычно {"type": "...", "text": "..."} либо {"type": "link", "text": "..."}.
                t = x.get("text")
                if isinstance(t, str):
                    parts.append(t)
        return "".join(parts)
    return str(text_field)


def _sender_id_from_from_id(from_id: Any) -> int | None:
    # from_id бывает int, либо строкой вида "user123456", "channel123".
    if from_id is None:
        return None
    if isinstance(from_id, int):
        return from_id
    if isinstance(from_id, str):
        s = from_id.strip()
        digits = "".join(ch for ch in s if ch.isdigit())
        return _coerce_int(digits)
    return None


@dataclass(frozen=True)
class DesktopImportStats:
    chats_imported: int
    messages_inserted: int


def _iter_json_files(export_dir: Path) -> list[Path]:
    # Ищем типовые файлы JSON экспорта.
    candidates = []
    for p in export_dir.rglob("*.json"):
        # игнорируем большие служебные файлы, если они не про чаты
        candidates.append(p)
    # Стабильный порядок: result.json сначала
    candidates.sort(key=lambda p: (0 if p.name == "result.json" else 1, str(p)))
    return candidates


def _load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def _iter_chat_objects_from_json(obj: Any, base_dir: Path) -> Iterable[dict[str, Any]]:
    """
    Поддерживаем несколько распространённых структур:
    - chat.json с полями {id%s, name/title%s, type%s, messages:[...]}
    - result.json где chats.list содержит чаты (иногда с file path)
    """
    if not isinstance(obj, dict):
        return

    # Вариант A: один чат в файле
    if isinstance(obj.get("messages"), list):
        yield obj
        return

    # Вариант B: result.json
    chats = obj.get("chats")
    if isinstance(chats, dict) and isinstance(chats.get("list"), list):
        for c in chats["list"]:
            if not isinstance(c, dict):
                continue
            # Если чат в отдельном файле
            f = c.get("file") or c.get("path") or c.get("messages_file")
            if isinstance(f, str) and f.endswith(".json"):
                p = (base_dir / f).resolve()
                if p.exists():
                    cobj = _load_json(p)
                    if isinstance(cobj, dict):
                        yield cobj
                        continue
            yield c


def import_telegram_desktop_export(
    *,
    conn,
    export_path: str,
    limit_chats: int | None = None,
    per_chat_limit_messages: int | None = None,
    batch_size: int = 500,
) -> DesktopImportStats:
    export_dir = Path(export_path).expanduser().resolve()
    if not export_dir.exists() or not export_dir.is_dir():
        raise ValueError(f"Путь экспорта не найден или не директория: {export_dir}")

    json_files = _iter_json_files(export_dir)
    chats_imported = 0
    inserted = 0

    seen_chat_keys: set[str] = set()

    for jf in json_files:
        obj = _load_json(jf)
        for chat in _iter_chat_objects_from_json(obj, export_dir):
            title = chat.get("name") or chat.get("title") or chat.get("chat_name") or None
            ctype = chat.get("type") or chat.get("chat_type") or None
            username = chat.get("username") or None

            raw_id = chat.get("id") or chat.get("chat_id") or None
            chat_id = _coerce_int(raw_id)
            if chat_id is None:
                key = f"desktop:{ctype}:{username}:{title}:{jf}"
                chat_id = _stable_negative_int_id(key)

            # Дедуп по (тип+юзернейм+тайтл+chat_id) на случай, если result.json перечисляет одно и то же
            ckey = f"{chat_id}:{ctype}:{username}:{title}"
            if ckey in seen_chat_keys:
                continue
            seen_chat_keys.add(ckey)

            db.upsert_chat(
                conn,
                chat_id=chat_id,
                chat_type=str(ctype) if ctype is not None else None,
                title=str(title) if title is not None else None,
                username=str(username) if username is not None else None,
                last_ingested_message_id=db.get_last_ingested_message_id(conn, chat_id),
            )
            conn.commit()
            chats_imported += 1
            if limit_chats is not None and chats_imported >= limit_chats:
                return DesktopImportStats(chats_imported=chats_imported, messages_inserted=inserted)

            messages = chat.get("messages")
            if not isinstance(messages, list):
                continue

            batch: list[db.MessageRow] = []
            max_mid = db.get_last_ingested_message_id(conn, chat_id) or 0
            n_messages = 0

            for m in messages:
                if not isinstance(m, dict):
                    continue
                mid = _coerce_int(m.get("id")) or 0
                if mid <= 0:
                    # если id нет — генерим по порядку (стабильность в пределах файла)
                    mid = max_mid + 1

                if mid > max_mid:
                    max_mid = mid

                text = _extract_text(m.get("text"))
                # date обычно строка уже в ISO-ish виде
                date = m.get("date") if isinstance(m.get("date"), str) else None

                reply_to = _coerce_int(m.get("reply_to_message_id") or m.get("reply_to_id"))
                sender_id = _sender_id_from_from_id(m.get("from_id") or m.get("sender_id"))

                batch.append(
                    db.MessageRow(
                        chat_id=chat_id,
                        message_id=mid,
                        date=date,
                        sender_id=sender_id,
                        text=text,
                        reply_to_message_id=reply_to,
                        fwd_from_chat_id=None,
                        fwd_from_message_id=None,
                        raw_json=m,
                    )
                )

                if len(batch) >= batch_size:
                    inserted += db.insert_messages(conn, batch)
                    conn.commit()
                    batch.clear()

                n_messages += 1
                if per_chat_limit_messages is not None and n_messages >= per_chat_limit_messages:
                    break

            if batch:
                inserted += db.insert_messages(conn, batch)
                conn.commit()

            if max_mid > (db.get_last_ingested_message_id(conn, chat_id) or 0):
                db.set_last_ingested_message_id(conn, chat_id, max_mid)
                conn.commit()

    return DesktopImportStats(chats_imported=chats_imported, messages_inserted=inserted)

