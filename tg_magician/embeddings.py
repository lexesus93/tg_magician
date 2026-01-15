from __future__ import annotations

from dataclasses import dataclass

import httpx


@dataclass(frozen=True)
class EmbeddingServerClient:
    """
    Клиент под сервис из qdrant-experiments/embedding_server/app.py:
    - POST /embed
    - заголовок: X-Api-Key (если ключ задан)
    - тело: {texts: [...], model?: str, batch_size: int, normalize_embeddings: bool}
    """

    base_url: str
    api_key: str | None = None
    timeout_s: float = 120.0
    endpoint: str = "/embed"
    api_key_header: str = "X-Api-Key"

    def _headers(self) -> dict[str, str]:
        if not self.api_key:
            return {}
        return {self.api_key_header: self.api_key}

    def embed(
        self,
        *,
        texts: list[str],
        model: str | None = None,
        batch_size: int = 32,
        normalize_embeddings: bool = False,
    ) -> list[list[float]]:
        url = self.base_url.rstrip("/") + self.endpoint
        payload = {
            "texts": texts,
            "model": model,
            "batch_size": int(batch_size),
            "normalize_embeddings": bool(normalize_embeddings),
        }
        with httpx.Client(timeout=self.timeout_s) as client:
            r = client.post(url, headers=self._headers(), json=payload)
            r.raise_for_status()
            data = r.json()
        return data["embeddings"]

