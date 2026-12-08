"""One place that talks to LLM providers.

* ``anthropic`` - Claude through the official Anthropic SDK. Reads only the
  ``text`` blocks of the reply (current models return ``thinking`` blocks
  first), uses structured outputs (``output_config.format``) when a JSON
  schema is given and the model supports it, opts into server-side refusal
  fallbacks on the models that take them, and treats ``refusal`` /
  ``max_tokens`` stops as errors instead of returning a partial answer.
* ``openai`` - any OpenAI-compatible Chat Completions API: OpenAI itself,
  Google Gemini's OpenAI endpoint, or a local Ollama (``OPENAI_BASE_URL``).

Callers get plain text back (``complete_text``) and can parse JSON with
``extract_json``, which tolerates code fences and surrounding prose.
"""

from __future__ import annotations

import json
import re
from typing import Any

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger("llm")

# Claude models with structured outputs (JSON schema guaranteed).
_STRUCTURED_PREFIXES = (
    "claude-fable",
    "claude-mythos",
    "claude-opus-5",
    "claude-sonnet-5",
    "claude-haiku-5",
    "claude-opus-4-8",
    "claude-opus-4-7",
    "claude-opus-4-6",
    "claude-opus-4-5",
    "claude-sonnet-4-6",
    "claude-haiku-4-5",
)
# Claude models that take server-side refusal fallbacks (fallbacks="default").
_FALLBACK_MODELS = {"claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}
_FALLBACK_BETA = "server-side-fallback-2026-07-01"


class LLMError(RuntimeError):
    """The provider could not produce a usable answer."""


def provider() -> str:
    return (settings.LLM_PROVIDER or "anthropic").lower()


def model_label() -> str:
    return f"{provider()}:{settings.LLM_MODEL}"


def is_configured() -> bool:
    """Is there enough configuration to attempt a call?"""
    if provider() == "openai":
        return bool(settings.OPENAI_API_KEY or settings.OPENAI_BASE_URL)
    # Anthropic: an explicit key, or credentials the SDK resolves itself
    # (ANTHROPIC_API_KEY env / `ant auth login` profile).
    return True


def supports_structured_output(model: str) -> bool:
    return model.startswith(_STRUCTURED_PREFIXES)


async def complete_text(
    system: str | None,
    user: str,
    *,
    json_schema: dict | None = None,
    max_tokens: int | None = None,
    provider_override: str | None = None,
) -> str:
    """Return the model's text answer (raises ``LLMError`` / SDK errors on failure)."""
    which = (provider_override or provider()).lower()
    max_tokens = max_tokens or settings.LLM_MAX_OUTPUT_TOKENS
    if which == "openai":
        return await _openai(system, user, json_schema=json_schema)
    return await _anthropic(system, user, json_schema=json_schema, max_tokens=max_tokens)


async def _anthropic(system: str | None, user: str, *, json_schema: dict | None, max_tokens: int) -> str:
    from anthropic import AsyncAnthropic

    model = settings.LLM_MODEL
    # api_key=None lets the SDK resolve ANTHROPIC_API_KEY or an `ant auth login` profile.
    client = AsyncAnthropic(api_key=settings.ANTHROPIC_API_KEY or None)
    kwargs: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": user}],
    }
    if system:
        kwargs["system"] = system
    if json_schema is not None and supports_structured_output(model):
        kwargs["output_config"] = {"format": {"type": "json_schema", "schema": json_schema}}

    if model in _FALLBACK_MODELS:
        response = await client.beta.messages.create(betas=[_FALLBACK_BETA], fallbacks="default", **kwargs)
    else:
        response = await client.messages.create(**kwargs)

    if response.stop_reason == "refusal":
        details = getattr(response, "stop_details", None)
        raise LLMError(f"Model declined the request ({getattr(details, 'category', None) or 'refusal'}).")
    if response.stop_reason == "max_tokens":
        raise LLMError(f"Reply was cut off at max_tokens={max_tokens}; raise LLM_MAX_OUTPUT_TOKENS.")
    # Current models put thinking blocks before the answer: read text blocks only.
    text = "".join(block.text for block in response.content if block.type == "text").strip()
    if not text:
        raise LLMError("Model returned no text.")
    return text


async def _openai(system: str | None, user: str, *, json_schema: dict | None) -> str:
    from openai import AsyncOpenAI, BadRequestError

    if not (settings.OPENAI_API_KEY or settings.OPENAI_BASE_URL):
        raise LLMError("OPENAI_API_KEY is not set (or set OPENAI_BASE_URL for a local Ollama).")
    client = AsyncOpenAI(
        api_key=settings.OPENAI_API_KEY or "not-needed",  # Ollama ignores the key
        base_url=settings.OPENAI_BASE_URL or None,
    )
    messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": user}]
    kwargs: dict[str, Any] = {"model": settings.LLM_MODEL, "messages": messages}
    if json_schema is not None:
        try:  # JSON mode where supported (OpenAI, Gemini, Ollama); fall back to prompt-only.
            response = await client.chat.completions.create(response_format={"type": "json_object"}, **kwargs)
        except BadRequestError:
            response = await client.chat.completions.create(**kwargs)
    else:
        response = await client.chat.completions.create(**kwargs)
    choice = response.choices[0]
    if getattr(choice, "finish_reason", None) == "length":
        raise LLMError("Reply was cut off (length limit).")
    text = (choice.message.content or "").strip()
    if not text:
        raise LLMError("Model returned no text.")
    return text


_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.S | re.I)


def extract_json(text: str) -> Any:
    """Parse JSON from a model reply, tolerating ```json fences and prose around it."""
    text = (text or "").strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    fence = _FENCE_RE.search(text)
    if fence:
        try:
            return json.loads(fence.group(1).strip())
        except json.JSONDecodeError:
            pass
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except json.JSONDecodeError as exc:
            raise LLMError(f"Reply is not valid JSON: {exc}") from exc
    raise LLMError("Reply does not contain a JSON object.")
