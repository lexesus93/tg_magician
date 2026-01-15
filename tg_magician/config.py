from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name, default) or "").strip()


def _env_int(name: str, default: int | None = None) -> int | None:
    v = _env(name, "")
    if v == "":
        return default
    try:
        return int(v)
    except ValueError:
        raise ValueError(f"Переменная окружения {name} должна быть int, получено: {v!r}")


def _env_bool(name: str, default: bool = False) -> bool:
    v = _env(name, "")
    if v == "":
        return default
    return v.lower() in {"1", "true", "yes", "y", "on"}


@dataclass(frozen=True)
class Settings:
    telegram_api_id: int | None = None
    telegram_api_hash: str | None = None
    telegram_api_phone: str | None = None
    telegram_session_path: str = ".local/telethon.session"

    sqlite_path: str = ".local/tg_magician.sqlite3"

    qdrant_url: str = "http://127.0.0.1:6333"
    qdrant_api_key: str | None = None

    vllm_base_url: str = "http://127.0.0.1:8000/v1"
    vllm_api_key: str | None = None
    vllm_chat_model: str | None = None

    embeddings_base_url: str | None = None
    embeddings_api_key: str | None = None
    embeddings_model: str | None = None
    embeddings_vector_size: int | None = None
    embeddings_endpoint: str = "/embed"
    embeddings_api_key_header: str = "X-Api-Key"
    embeddings_batch_size: int = 32
    embeddings_normalize: bool = False

    ingest_batch_size: int = 500
    ingest_per_chat_limit_messages: int | None = None
    qdrant_upsert_batch_size: int = 256
    rag_top_k: int = 20

    def resolved_embeddings_base_url(self) -> str:
        return self.embeddings_base_url or self.vllm_base_url

    def resolved_embeddings_api_key(self) -> str | None:
        return self.embeddings_api_key or self.vllm_api_key


def get_settings() -> Settings:
    load_dotenv(".env")

    api_id = _env_int("TELEGRAM_API_ID")
    api_hash = _env("TELEGRAM_API_HASH")
    api_hash = api_hash or None
    if api_hash and (api_hash.startswith("+") or api_hash.isdigit()):
        raise ValueError(
            "TELEGRAM_API_HASH выглядит как номер телефона. "
            "Проверьте .env: TELEGRAM_API_HASH должен быть api_hash из https://my.telegram.org → API development tools, "
            "а телефон нужно писать в TELEGRAM_API_PHONE."
        )

    return Settings(
        telegram_api_id=api_id,
        telegram_api_hash=api_hash,
        telegram_api_phone=_env("TELEGRAM_API_PHONE", "") or None,
        telegram_session_path=_env("TELEGRAM_SESSION_PATH", ".local/telethon.session"),
        sqlite_path=_env("SQLITE_PATH", ".local/tg_magician.sqlite3"),
        qdrant_url=_env("QDRANT_URL", "http://127.0.0.1:6333"),
        qdrant_api_key=_env("QDRANT_API_KEY", "") or None,
        vllm_base_url=_env("VLLM_BASE_URL", "http://127.0.0.1:8000/v1"),
        vllm_api_key=_env("VLLM_API_KEY", "") or None,
        vllm_chat_model=_env("VLLM_CHAT_MODEL", "") or None,
        embeddings_base_url=_env("EMBEDDINGS_BASE_URL", "") or None,
        embeddings_api_key=_env("EMBEDDINGS_API_KEY", "") or None,
        embeddings_model=_env("EMBEDDINGS_MODEL", "") or None,
        embeddings_vector_size=_env_int("EMBEDDINGS_VECTOR_SIZE"),
        embeddings_endpoint=_env("EMBEDDINGS_ENDPOINT", "/embed"),
        embeddings_api_key_header=_env("EMBEDDINGS_API_KEY_HEADER", "X-Api-Key"),
        embeddings_batch_size=int(_env_int("EMBEDDINGS_BATCH_SIZE", 32) or 32),
        embeddings_normalize=_env_bool("EMBEDDINGS_NORMALIZE", False),
        ingest_batch_size=int(_env_int("INGEST_BATCH_SIZE", 500) or 500),
        ingest_per_chat_limit_messages=_env_int("INGEST_PER_CHAT_LIMIT_MESSAGES"),
        qdrant_upsert_batch_size=int(_env_int("QDRANT_UPSERT_BATCH_SIZE", 256) or 256),
        rag_top_k=int(_env_int("RAG_TOP_K", 20) or 20),
    )

