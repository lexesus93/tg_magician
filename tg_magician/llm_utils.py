from __future__ import annotations

import typer

from .openai_compat import OpenAICompatClient


def resolve_vllm_chat_model(llm: OpenAICompatClient, configured: str | None) -> str:
    if configured:
        return configured
    models = llm.models()
    if not models:
        raise typer.BadParameter("vLLM вернул пустой список моделей по /v1/models. Укажите VLLM_CHAT_MODEL вручную.")
    mid = models[0].get("id")
    if not mid:
        raise typer.BadParameter("Не удалось прочитать id модели из /v1/models. Укажите VLLM_CHAT_MODEL вручную.")
    return str(mid)
