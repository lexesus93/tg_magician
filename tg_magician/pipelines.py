from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PipelineSpec:
    key: str
    title: str
    description: str | None = None


PIPELINES: list[PipelineSpec] = [
    PipelineSpec(
        key="kb_split",
        title="Раздел базы знаний",
        description="Сбор, разбиение и индексация знаний для продвинутых LLM-запросов.",
    )
]

DEFAULT_PIPELINE_KEY = PIPELINES[0].key


def get_pipeline(key: str | None) -> PipelineSpec | None:
    if not key:
        return None
    for p in PIPELINES:
        if p.key == key:
            return p
    return None


def pipeline_title(key: str | None) -> str | None:
    p = get_pipeline(key)
    return p.title if p else None

