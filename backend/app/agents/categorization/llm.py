"""Optional LLM-assisted classification refinement.

Disabled by default (``ENABLE_LLM_CLASSIFICATION=false``). When enabled, this
returns extra keywords/topics to merge with the heuristic result. Network calls
are isolated here so tests can mock :func:`llm_classify`.
"""

from __future__ import annotations

from typing import Any

from app.core.config import settings
from app.core.logging import get_logger
from app.models.collected_article import CollectedArticle
from app.services import llm_client

logger = get_logger("categorization.llm")

_PROMPT = (
    "Classify this AI/software-engineering article. Return JSON with keys "
    "'keywords' (list of short tags) and 'topics' (list of topic labels).\n\n"
    "Title: {title}\nSummary: {summary}"
)


async def llm_classify(article: CollectedArticle) -> dict[str, Any] | None:
    """Return optional {'keywords': [...], 'topics': [...]} via an LLM, or None."""
    prompt = _PROMPT.format(title=article.title or "", summary=article.summary or "")
    try:
        if settings.LLM_PROVIDER == "openai":
            text = await _openai_complete(prompt)
        else:
            text = await _anthropic_complete(prompt)
        return llm_client.extract_json(text)
    except Exception as exc:  # noqa: BLE001 - LLM is best-effort enrichment
        logger.warning("llm_classify_failed", error=str(exc))
        return None


_SCHEMA = {
    "type": "object",
    "properties": {
        "keywords": {"type": "array", "items": {"type": "string"}},
        "topics": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["keywords", "topics"],
    "additionalProperties": False,
}


async def _anthropic_complete(prompt: str) -> str:
    # Thinking-aware text extraction + structured output live in llm_client.
    return await llm_client.complete_text(
        None, prompt, json_schema=_SCHEMA, max_tokens=4_000, provider_override="anthropic"
    )


async def _openai_complete(prompt: str) -> str:
    return await llm_client.complete_text(None, prompt, json_schema=_SCHEMA, provider_override="openai")
