"""AI writing for a newsletter issue.

The deterministic builder produces a *skeleton* draft from the selected,
fact-checked articles: section structure, headlines, confidence, and - most
importantly - citations taken straight from the sources. The LLM then writes
the prose for every section from source excerpts only, and the reply is
merged back field by field:

* only known prose fields are replaced (type-checked, length-capped);
* citations, confidence and needs-review flags always come from the sources,
  so the model can never invent a link;
* an item the model skipped keeps its template text.

The same prompt powers "manual mode": copy it into ChatGPT / Claude / Gemini
yourself, paste the reply back, and it is merged exactly the same way.
"""

from __future__ import annotations

import copy
import json
import math
from collections.abc import Iterable, Sequence
from datetime import datetime, timezone
from typing import Any

from app.agents.newsletter_writer.brand import BrandVoice
from app.core.config import settings
from app.core.logging import get_logger
from app.models.collected_article import CollectedArticle
from app.services import llm_client

logger = get_logger("writer.ai")

LIST = "list"  # field holds a list of strings
_STR_CAP = 1_500  # max characters per prose field
_LIST_CAP = 6  # max items per list field

# section -> {field: "str" | LIST}
SECTION_FIELDS: dict[str, dict[str, str]] = {
    "top_stories": {
        "headline": "str",
        "what_happened": "str",
        "why_it_matters": "str",
        "business_impact": "str",
        "engineering_impact": "str",
        "testing_implications": "str",
        "key_takeaway": "str",
    },
    "tools": {
        "name": "str",
        "what_it_does": "str",
        "who_should_care": "str",
        "use_cases": LIST,
        "pros": LIST,
        "limitations": LIST,
    },
    "testing": {"title": "str", "insight": "str", "recommendation": "str"},
    "enterprise": {
        "use_case": "str",
        "summary": "str",
        "challenges": "str",
        "lessons_learned": "str",
        "recommendations": "str",
    },
    "research": {"paper": "str", "problem": "str", "key_findings": "str", "practical_implications": "str"},
    "benchmark": {"title": "str", "what_improved": "str", "limitations": "str", "learnings": "str"},
    "trends": {"signal": "str", "evidence": "str", "why_it_matters": "str", "prediction": "str"},
}
LIST_SECTIONS = ("top_stories", "tools", "trends")
OBJECT_SECTIONS = ("testing", "enterprise", "research", "benchmark")
SUMMARY_FIELDS = ("executive_summary", "final_takeaways")
ALL_KEYS = (*SECTION_FIELDS, *SUMMARY_FIELDS)


# --------------------------------------------------------------------------- #
# Prompt
# --------------------------------------------------------------------------- #
def _system_prompt(brand: BrandVoice) -> str:
    return (
        f"{brand.voice_guidelines()} It is a weekly newsletter.\n\n"
        "Write the newsletter from the source material you are given.\n"
        "- Use only facts that appear in an item's source material. Do not invent numbers, dates, "
        "quotes, names, products, or URLs. If the material is thin, write less and say what is not "
        "yet known rather than filling the gap.\n"
        "- Readers are QA leaders, test managers, engineering leaders and IT professionals: make the "
        "practical engineering and testing consequences concrete.\n"
        "- Plain text only: no markdown, no bullet characters, no emojis.\n"
        "- Keep every section and item in the order given, one output item per input item.\n"
        "- Reply with a single JSON object and nothing else."
    )


def _material(article: CollectedArticle | None, limit: int) -> str:
    if article is None:
        return ""
    parts = [article.summary or "", article.raw_content or ""]
    text = "\n\n".join(p.strip() for p in parts if p and p.strip())
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0] + " [excerpt truncated]"
    return text


def _item_input(item: dict, articles_by_url: dict[str, CollectedArticle], limit: int) -> dict:
    citation = item.get("citation") or {}
    article = articles_by_url.get(citation.get("source_url") or "")
    return {
        "source": {
            "title": citation.get("title"),
            "publisher": citation.get("source_name"),
            "published": citation.get("publication_date"),
            "url": citation.get("source_url"),
        },
        "needs_review": bool(item.get("needs_review")),
        "source_material": _material(article, limit) or "(no excerpt available - use the title only)",
    }


def build_prompt(
    content: dict,
    articles: Iterable[CollectedArticle],
    brand: BrandVoice,
    *,
    sections: Sequence[str] | None = None,
    feedback: str | None = None,
) -> tuple[str, str, dict]:
    """Return (system, user, json_schema) for rewriting ``sections`` of ``content``."""
    wanted = [k for k in (sections or ALL_KEYS) if k in ALL_KEYS]
    by_url = {a.url: a for a in articles if a.url}
    limit = settings.LLM_SOURCE_CHARS_PER_ARTICLE

    inputs: dict[str, Any] = {}
    for key in wanted:
        value = content.get(key)
        if key in LIST_SECTIONS and value:
            inputs[key] = [_item_input(item, by_url, limit) for item in value]
        elif key in OBJECT_SECTIONS and value:
            inputs[key] = _item_input(value, by_url, limit)
    schema = response_schema(content, wanted)

    cover = content.get("cover", {})
    request = {
        "newsletter": {
            "name": brand.name,
            "tagline": brand.tagline,
            "issue_number": cover.get("issue_number"),
            "date": cover.get("publication_date"),
        },
        "sections_to_write": list(schema["properties"]),
        "items": inputs,
        "current_draft": {k: content.get(k) for k in SUMMARY_FIELDS if k in wanted},
    }
    guidance = [
        "Write the newsletter sections listed in sections_to_write, using the items' source_material.",
        "Field guide: what_happened = 2-3 factual sentences; why_it_matters / impacts / implications = "
        "1-2 specific sentences each; key_takeaway = one actionable sentence; executive_summary = "
        "80-140 words covering the issue's main themes; final_takeaways = 3-5 short actionable sentences.",
        "For items marked needs_review, phrase claims cautiously (for example 'reportedly').",
        "Return exactly this JSON shape (field names and nesting), one entry per input item:",
        json.dumps(_example_shape(schema), indent=2),
    ]
    if feedback:
        guidance.insert(0, f"Reviewer feedback to apply in this revision: {feedback.strip()}")
    user = "\n\n".join([*guidance, "INPUT:", json.dumps(request, indent=2, ensure_ascii=False)])
    return _system_prompt(brand), user, schema


def manual_prompt(system: str, user: str) -> str:
    """One block of text to paste into a chat app (ChatGPT / Claude / Gemini)."""
    return (
        f"{system}\n\n{user}\n\n"
        "Reply with the JSON object only (no explanation, no code fences needed). "
        "I will paste your reply back into my newsletter tool."
    )


def response_schema(content: dict, wanted: Sequence[str]) -> dict:
    """JSON schema for the reply, covering only sections the draft actually has."""
    props: dict[str, Any] = {}
    for key in wanted:
        if key == "executive_summary":
            props[key] = {"type": "string"}
        elif key == "final_takeaways":
            props[key] = {"type": "array", "items": {"type": "string"}}
        elif key in SECTION_FIELDS and content.get(key):
            item = _object_schema(SECTION_FIELDS[key])
            props[key] = {"type": "array", "items": item} if key in LIST_SECTIONS else item
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


def _object_schema(fields: dict[str, str]) -> dict:
    return {
        "type": "object",
        "properties": {
            name: ({"type": "array", "items": {"type": "string"}} if kind == LIST else {"type": "string"})
            for name, kind in fields.items()
        },
        "required": list(fields),
        "additionalProperties": False,
    }


def _example_shape(schema: dict) -> dict:
    def shape(node: dict):
        if node["type"] == "object":
            return {k: shape(v) for k, v in node["properties"].items()}
        if node["type"] == "array":
            return [shape(node["items"])]
        return "..."

    return shape(schema)


# --------------------------------------------------------------------------- #
# Merge
# --------------------------------------------------------------------------- #
def _clean_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = " ".join(value.split())
    return value[:_STR_CAP] if value else None


def _clean_list(value: Any) -> list[str] | None:
    if not isinstance(value, list):
        return None
    items = [s for s in (_clean_str(v) for v in value) if s]
    return items[:_LIST_CAP] or None


def _merge_item(target: dict, source: Any, fields: dict[str, str]) -> int:
    if not isinstance(source, dict):
        return 0
    applied = 0
    for name, kind in fields.items():
        clean = _clean_list(source.get(name)) if kind == LIST else _clean_str(source.get(name))
        if clean:
            target[name] = clean
            applied += 1
    return applied


def merge(content: dict, reply: Any, *, sections: Sequence[str] | None = None) -> tuple[dict, int]:
    """Merge an AI reply into a copy of ``content``; return (new_content, fields_applied).

    Never touches citations, confidence, needs_review, or the cover.
    """
    if not isinstance(reply, dict):
        raise llm_client.LLMError("Reply must be a JSON object.")
    wanted = set(sections or ALL_KEYS)
    out = copy.deepcopy(content)
    applied = 0
    for key in LIST_SECTIONS:
        if key in wanted and isinstance(out.get(key), list) and isinstance(reply.get(key), list):
            for target, source in zip(out[key], reply[key], strict=False):
                applied += _merge_item(target, source, SECTION_FIELDS[key])
    for key in OBJECT_SECTIONS:
        if key in wanted and isinstance(out.get(key), dict):
            applied += _merge_item(out[key], reply.get(key), SECTION_FIELDS[key])
    if "executive_summary" in wanted and (summary := _clean_str(reply.get("executive_summary"))):
        out["executive_summary"] = summary
        applied += 1
    if "final_takeaways" in wanted and (takeaways := _clean_list(reply.get("final_takeaways"))):
        out["final_takeaways"] = takeaways
        applied += 1
    refresh_counts(out)
    return out, applied


def refresh_counts(content: dict) -> None:
    def words(obj) -> int:
        if isinstance(obj, str):
            return len(obj.split())
        if isinstance(obj, dict):
            return sum(words(v) for v in obj.values())
        if isinstance(obj, list):
            return sum(words(v) for v in obj)
        return 0

    total = sum(words(v) for k, v in content.items() if k != "cover")
    cover = content.setdefault("cover", {})
    cover["word_count"] = total
    cover["estimated_reading_time_minutes"] = max(1, math.ceil(total / 200))


def mark_written_by(content: dict, how: str, fields: int) -> None:
    content.setdefault("cover", {})["ai"] = {
        "written_by": how,
        "fields_applied": fields,
        "at": datetime.now(timezone.utc).isoformat(),
    }


# --------------------------------------------------------------------------- #
# API mode
# --------------------------------------------------------------------------- #
async def rewrite(
    content: dict,
    articles: Iterable[CollectedArticle],
    brand: BrandVoice,
    *,
    sections: Sequence[str] | None = None,
    feedback: str | None = None,
    raise_errors: bool = False,
) -> tuple[dict, int]:
    """Have the configured LLM write ``sections``; on failure keep ``content`` unchanged."""
    system, user, schema = build_prompt(content, articles, brand, sections=sections, feedback=feedback)
    if not schema["properties"]:
        return content, 0
    logger.info("ai_writing_started", model=llm_client.model_label(), sections=list(schema["properties"]))
    try:
        text = await llm_client.complete_text(system, user, json_schema=schema)
        new_content, applied = merge(content, llm_client.extract_json(text), sections=sections)
    except Exception as exc:  # noqa: BLE001 - the template draft is always a valid fallback
        logger.warning("ai_writing_failed_using_template", model=llm_client.model_label(), error=str(exc))
        if raise_errors:
            raise
        return content, 0
    if applied == 0:
        logger.warning("ai_writing_applied_nothing", model=llm_client.model_label())
        return content, 0
    mark_written_by(new_content, llm_client.model_label(), applied)
    logger.info("ai_writing_completed", model=llm_client.model_label(), fields_applied=applied)
    return new_content, applied
