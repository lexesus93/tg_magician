from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

import httpx


@dataclass(frozen=True)
class OpenAICompatClient:
    base_url: str
    api_key: str | None = None
    timeout_s: float = 120.0

    def _headers(self) -> dict[str, str]:
        if not self.api_key:
            return {}
        return {"Authorization": f"Bearer {self.api_key}"}

    def models(self) -> list[dict[str, Any]]:
        # OpenAI-compatible: GET /v1/models
        url = self.base_url.rstrip("/") + "/models"
        with httpx.Client(timeout=self.timeout_s) as client:
            r = client.get(url, headers=self._headers())
            r.raise_for_status()
            data = r.json()
        return data.get("data") or []

    def embeddings(self, *, model: str, inputs: list[str]) -> list[list[float]]:
        # OpenAI-compatible: POST /v1/embeddings
        url = self.base_url.rstrip("/") + "/embeddings"
        payload = {"model": model, "input": inputs}
        with httpx.Client(timeout=self.timeout_s) as client:
            r = client.post(url, headers=self._headers(), json=payload)
            r.raise_for_status()
            data = r.json()
        # data: {data:[{embedding: [...] , index: 0}, ...]}
        items = data.get("data") or []
        items = sorted(items, key=lambda x: x.get("index", 0))
        return [it["embedding"] for it in items]

    def chat_completions(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        temperature: float = 0.1,
        max_tokens: int = 800,
    ) -> str:
        # OpenAI-compatible: POST /v1/chat/completions
        url = self.base_url.rstrip("/") + "/chat/completions"
        payload = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        with httpx.Client(timeout=self.timeout_s) as client:
            r = client.post(url, headers=self._headers(), json=payload)
            r.raise_for_status()
            data = r.json()
        return data["choices"][0]["message"]["content"]

