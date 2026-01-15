from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable

from telethon import TelegramClient
from telethon.errors import FloodWaitError, PhoneCodeInvalidError, SessionPasswordNeededError
from telethon.tl.functions.auth import SignInRequest
from telethon.tl.types import Channel, Chat, User

from . import db


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _chat_type(entity: Any) -> str:
    if isinstance(entity, User):
        return "user"
    if isinstance(entity, Chat):
        return "chat"
    if isinstance(entity, Channel):
        return "channel"
    return type(entity).__name__


@dataclass(frozen=True)
class IngestStats:
    chats_processed: int
    messages_inserted: int


async def _ensure_user_login(
    client: TelegramClient,
    *,
    login_method: str = "code",  # "code" | "qr"
    force_sms: bool = False,  # deprecated in Telethon, kept for backward-compat
) -> None:
    """
    Явный логин, чтобы:
    - показать тип доставки кода (app/sms/call)
    - явно обработать FLOOD_WAIT / 2FA
    """
    await client.connect()
    if await client.is_user_authorized():
        return

    if login_method == "qr":
        qr = await client.qr_login()
        print("[tg-magician] QR login: откройте Telegram на телефоне → Настройки → Устройства → Подключить устройство.")
        print("[tg-magician] Отсканируйте QR. Если токен протухнет — мы автоматически перевыпустим новый.")
        while True:
            print("[tg-magician] QR URL:")
            print(qr.url)
            try:
                # По умолчанию Telethon может таймаутить довольно быстро из-за TTL токена.
                # timeout=None -> ждать столько, сколько нужно.
                await qr.wait(timeout=None)
                return
            except TimeoutError:
                qr = await qr.recreate()
            except FloodWaitError as e:
                raise RuntimeError(
                    f"Telegram ограничил QR-логин (FLOOD_WAIT). Подождите ~{e.seconds} сек и попробуйте снова."
                ) from e

    phone = ""
    while not phone:
        phone = input("Please enter your phone (or bot token): ").strip()
    try:
        if force_sms:
            # Telethon печатает предупреждение: force_sms deprecated and no longer works.
            pass
        sent = await client.send_code_request(phone, force_sms=force_sms)
    except FloodWaitError as e:
        raise RuntimeError(f"Telegram ограничил отправку кода (FLOOD_WAIT). Подождите ~{e.seconds} сек и попробуйте снова.") from e

    # Важно: у SentCode есть поле .type, обычно SentCodeTypeApp/Sms/Call.
    try:
        code_type = type(sent.type).__name__
    except Exception:
        code_type = "unknown"
    note = " (force_sms=true)" if force_sms else ""
    print(
        f"[tg-magician] Код запрошен. Тип доставки: {code_type}.{note} "
        f"(Если это App — ищите сообщение от 'Telegram' в клиенте.)"
    )

    code = input("Please enter the code you received: ").strip()
    try:
        await client(
            SignInRequest(
                phone_number=phone,
                phone_code_hash=sent.phone_code_hash,
                phone_code=code,
            )
        )
    except PhoneCodeInvalidError as e:
        raise RuntimeError("Неверный код. Попробуйте заново запустить команду, чтобы запросить новый код.") from e
    except SessionPasswordNeededError:
        pwd = input("2FA enabled. Please enter your password: ")
        await client.sign_in(password=pwd)


async def ingest(
    *,
    conn,
    session_path: str,
    api_id: int,
    api_hash: str,
    limit_chats: int | None,
    only_chat_ids: list[int] | None = None,
    per_chat_limit_messages: int | None,
    batch_size: int,
    login_method: str = "code",
    force_sms: bool = False,
) -> IngestStats:
    client = TelegramClient(session_path, api_id, api_hash)
    await _ensure_user_login(client, login_method=login_method, force_sms=force_sms)

    dialogs = await client.get_dialogs(limit=limit_chats)
    if only_chat_ids:
        wanted = set(int(x) for x in only_chat_ids)
        dialogs = [d for d in dialogs if int(getattr(d.entity, "id", 0) or 0) in wanted]
    total_inserted = 0
    processed = 0

    for d in dialogs:
        entity = d.entity
        chat_id = int(getattr(entity, "id", 0))
        if not chat_id:
            continue

        processed += 1
        title = getattr(entity, "title", None)
        username = getattr(entity, "username", None)
        db.upsert_chat(
            conn,
            chat_id=chat_id,
            chat_type=_chat_type(entity),
            title=title,
            username=username,
            last_ingested_message_id=db.get_last_ingested_message_id(conn, chat_id),
        )

        last_id = db.get_last_ingested_message_id(conn, chat_id) or 0
        batch: list[db.MessageRow] = []
        max_seen_id = last_id

        async for m in client.iter_messages(entity, min_id=last_id, limit=per_chat_limit_messages):
            # iter_messages идёт от новых к старым; min_id сохраняет только msg_id > last_id
            mid = int(getattr(m, "id", 0))
            if mid <= 0:
                continue
            if mid > max_seen_id:
                max_seen_id = mid

            sender_id = None
            try:
                sender_id = int(getattr(m, "sender_id", None)) if getattr(m, "sender_id", None) is not None else None
            except Exception:
                sender_id = None

            text = getattr(m, "message", None)

            reply_to = getattr(m, "reply_to_msg_id", None)

            fwd_from_chat_id = None
            fwd_from_message_id = None
            fwd = getattr(m, "fwd_from", None)
            if fwd is not None:
                # В Telethon поля зависят от типа forward; фиксируем что можем.
                saved_peer = getattr(fwd, "saved_from_peer", None)
                saved_msg_id = getattr(fwd, "saved_from_msg_id", None)
                if saved_peer is not None:
                    fwd_from_chat_id = int(getattr(saved_peer, "channel_id", None) or getattr(saved_peer, "chat_id", None) or 0) or None
                if saved_msg_id is not None:
                    try:
                        fwd_from_message_id = int(saved_msg_id)
                    except Exception:
                        fwd_from_message_id = None

            raw = None
            try:
                raw = m.to_dict()
            except Exception:
                raw = None

            batch.append(
                db.MessageRow(
                    chat_id=chat_id,
                    message_id=mid,
                    date=_iso(getattr(m, "date", None)),
                    sender_id=sender_id,
                    text=text,
                    reply_to_message_id=int(reply_to) if reply_to is not None else None,
                    fwd_from_chat_id=fwd_from_chat_id,
                    fwd_from_message_id=fwd_from_message_id,
                    raw_json=raw,
                )
            )

            if len(batch) >= batch_size:
                total_inserted += db.insert_messages(conn, batch)
                conn.commit()
                batch.clear()

        if batch:
            total_inserted += db.insert_messages(conn, batch)
            conn.commit()

        if max_seen_id > last_id:
            db.set_last_ingested_message_id(conn, chat_id, max_seen_id)
            conn.commit()

    await client.disconnect()
    return IngestStats(chats_processed=processed, messages_inserted=total_inserted)

