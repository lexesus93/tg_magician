from __future__ import annotations

import asyncio

from telethon import TelegramClient
from telethon.errors import FloodWaitError, PhoneCodeInvalidError, SessionPasswordNeededError
from telethon.tl.functions.auth import SignInRequest


async def telegram_login(
    *,
    session_path: str,
    api_id: int,
    api_hash: str,
    phone: str | None,
) -> None:
    """
    Примитивный логин в Telegram (user account) для первичной инициализации сессии.
    Создаёт/обновляет файл сессии Telethon и завершается.
    """
    client = TelegramClient(session_path, api_id, api_hash)
    await client.connect()
    try:
        if await client.is_user_authorized():
            print("Уже авторизован")
            return

        while not phone:
            phone = input("Phone (+7...): ").strip()

        try:
            sent = await client.send_code_request(phone)
        except FloodWaitError as e:
            raise RuntimeError(f"FLOOD_WAIT: подождите ~{e.seconds} сек и попробуйте снова.") from e

        print("SentCode type:", type(sent.type).__name__)
        code = input("Code: ").strip()

        try:
            await client(
                SignInRequest(
                    phone_number=phone,
                    phone_code_hash=sent.phone_code_hash,
                    phone_code=code,
                )
            )
        except PhoneCodeInvalidError as e:
            raise RuntimeError("Неверный код.") from e
        except SessionPasswordNeededError:
            pwd = input("2FA password: ")
            await client.sign_in(password=pwd)

        print("OK")
    finally:
        await client.disconnect()


def run_telegram_login(*, session_path: str, api_id: int, api_hash: str, phone: str | None) -> None:
    asyncio.run(telegram_login(session_path=session_path, api_id=api_id, api_hash=api_hash, phone=phone))

