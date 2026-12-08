"""AI writing: provider client (real SDKs against a local stub), reply merging,
manual mode (prompt + import), rewrite-now, and feedback-driven regeneration.
"""

from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app.agents.newsletter_writer import ai_writer
from app.agents.newsletter_writer.brand import load_brand
from app.agents.newsletter_writer.exceptions import DraftLockedError
from app.agents.newsletter_writer.writer_agent import NewsletterWriterAgent
from app.core.config import settings
from app.models.collected_article import CollectedArticle
from app.models.content_source import ContentSource
from app.models.enums import ArticleStatus, CollectionMethod, NewsletterStatus, SourceType, VerificationStatus
from app.models.enums import NewsletterSection as NS
from app.models.newsletter import Newsletter
from app.services import llm_client


# --------------------------------------------------------------------------- #
# Local stub of the Anthropic / OpenAI HTTP APIs
# --------------------------------------------------------------------------- #
class _Stub:
    def __init__(self, responder):
        self.requests: list[dict] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # noqa: D401 - silence
                pass

            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                stub.requests.append({"path": self.path, "headers": dict(self.headers), "body": body})
                status, payload = responder(self.path, body, len(stub.requests))
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


def _claude_message(model: str, blocks: list[dict], stop_reason: str = "end_turn") -> dict:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": blocks,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 10},
    }


@pytest.fixture
def claude_stub(monkeypatch):
    state = {"stop_reason": "end_turn"}

    def responder(path, body, n):
        blocks = [
            {"type": "thinking", "thinking": "", "signature": "sig"},  # current models think first
            {"type": "text", "text": '{"keywords": ["agents"], "topics": ["QA"]}'},
        ]
        return 200, _claude_message(body["model"], blocks, state["stop_reason"])

    stub = _Stub(responder)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", stub.url)
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(settings, "LLM_PROVIDER", "anthropic")
    stub.state = state
    yield stub
    stub.close()


async def test_anthropic_reads_text_after_thinking_block(claude_stub, monkeypatch) -> None:
    monkeypatch.setattr(settings, "LLM_MODEL", "claude-opus-5-5")
    schema = {"type": "object", "properties": {"keywords": {"type": "array", "items": {"type": "string"}}}}
    text = await llm_client.complete_text("sys", "classify", json_schema=schema)
    assert llm_client.extract_json(text) == {"keywords": ["agents"], "topics": ["QA"]}

    sent = claude_stub.requests[-1]
    assert sent["body"]["output_config"] == {"format": {"type": "json_schema", "schema": schema}}
    assert sent["body"]["fallbacks"] == "default"  # server-side refusal fallback opted in
    assert "server-side-fallback-2026-07-01" in sent["headers"].get("anthropic-beta", "")
    assert sent["body"]["system"] == "sys" and sent["body"]["max_tokens"] == settings.LLM_MAX_OUTPUT_TOKENS
    assert "temperature" not in sent["body"]


async def test_anthropic_older_model_skips_unsupported_params(claude_stub, monkeypatch) -> None:
    monkeypatch.setattr(settings, "LLM_MODEL", "claude-3-7-sonnet-latest")
    await llm_client.complete_text(None, "x", json_schema={"type": "object"})
    body = claude_stub.requests[-1]["body"]
    assert "output_config" not in body and "fallbacks" not in body and "system" not in body


@pytest.mark.parametrize("stop", ["refusal", "max_tokens"])
async def test_anthropic_refusal_or_truncation_is_an_error(claude_stub, monkeypatch, stop) -> None:
    monkeypatch.setattr(settings, "LLM_MODEL", "claude-haiku-5-5")
    claude_stub.state["stop_reason"] = stop
    with pytest.raises(llm_client.LLMError):
        await llm_client.complete_text(None, "x")


async def test_openai_compatible_base_url_and_json_mode(monkeypatch) -> None:
    def responder(path, body, n):
        if n == 1:  # first call: pretend the server rejects response_format
            return 400, {"error": {"message": "response_format not supported", "type": "invalid_request_error"}}
        msg = {"role": "assistant", "content": '{"ok": true}'}
        return 200, {
            "id": "c",
            "object": "chat.completion",
            "created": 0,
            "model": body["model"],
            "choices": [{"index": 0, "finish_reason": "stop", "message": msg}],
        }

    stub = _Stub(responder)
    try:
        monkeypatch.setattr(settings, "LLM_PROVIDER", "openai")
        monkeypatch.setattr(settings, "LLM_MODEL", "llama3.1")
        monkeypatch.setattr(settings, "OPENAI_API_KEY", None)  # Ollama needs no key
        monkeypatch.setattr(settings, "OPENAI_BASE_URL", f"{stub.url}/v1")
        assert llm_client.is_configured()
        text = await llm_client.complete_text("sys", "hi", json_schema={"type": "object"})
        assert llm_client.extract_json(text) == {"ok": True}
        first, second = stub.requests
        assert first["path"] == "/v1/chat/completions"
        assert first["body"]["response_format"] == {"type": "json_object"}
        assert "response_format" not in second["body"]  # retried without JSON mode
        assert second["body"]["messages"][0] == {"role": "system", "content": "sys"}
    finally:
        stub.close()


async def test_openai_without_key_or_base_url_is_not_configured(monkeypatch) -> None:
    monkeypatch.setattr(settings, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", None)
    monkeypatch.setattr(settings, "OPENAI_BASE_URL", None)
    assert not llm_client.is_configured()
    with pytest.raises(llm_client.LLMError):
        await llm_client.complete_text(None, "x")


# --------------------------------------------------------------------------- #
# Merge rules
# --------------------------------------------------------------------------- #
def _content() -> dict:
    cit = {"source_url": "https://src/a", "title": "A", "source_name": "S", "publication_date": None}
    return {
        "cover": {"title": "N", "issue_number": 1},
        "executive_summary": "template summary",
        "top_stories": [
            {"headline": "H1", "what_happened": "t", "key_takeaway": "k", "confidence": 90, "citation": dict(cit)},
            {"headline": "H2", "what_happened": "t", "key_takeaway": "k", "confidence": 80, "citation": dict(cit)},
        ],
        "tools": [{"name": "T", "use_cases": ["u"], "citation": dict(cit)}],
        "testing": {"title": "X", "insight": "i", "citation": dict(cit)},
        "enterprise": None,
        "research": None,
        "benchmark": None,
        "trends": [],
        "final_takeaways": ["old"],
    }


def test_merge_only_touches_prose_fields() -> None:
    reply = {
        "executive_summary": "  new   summary  ",
        "top_stories": [
            {"headline": "New H1", "what_happened": "x" * 5000, "citation": {"source_url": "https://evil"}},
            {"headline": 42, "key_takeaway": ""},  # wrong type / empty -> ignored
            {"headline": "extra item"},  # more items than the draft -> ignored
        ],
        "tools": [{"use_cases": ["a", 3, "b"] + ["c"] * 10}],
        "testing": "not an object",
        "enterprise": {"summary": "section absent in draft -> ignored"},
        "final_takeaways": ["t1", "t2"],
        "confidence": 1,
    }
    out, applied = ai_writer.merge(_content(), reply)
    assert out["executive_summary"] == "new summary"
    first, second = out["top_stories"]
    assert first["headline"] == "New H1" and len(first["what_happened"]) == 1500  # capped
    assert first["citation"]["source_url"] == "https://src/a" and first["confidence"] == 90  # never from the model
    assert second["headline"] == "H2" and second["key_takeaway"] == "k"
    assert len(out["top_stories"]) == 2
    assert out["tools"][0]["use_cases"] == ["a", "b", "c", "c", "c", "c"]  # strings only, max 6
    assert out["testing"]["insight"] == "i" and out["enterprise"] is None
    assert out["final_takeaways"] == ["t1", "t2"]
    assert applied == 5
    assert out["cover"]["word_count"] > 0


def test_merge_rejects_non_object_and_respects_section_filter() -> None:
    with pytest.raises(llm_client.LLMError):
        ai_writer.merge(_content(), ["not", "an", "object"])
    out, applied = ai_writer.merge(
        _content(), {"executive_summary": "S", "final_takeaways": ["x"]}, sections=["final_takeaways"]
    )
    assert out["executive_summary"] == "template summary" and out["final_takeaways"] == ["x"] and applied == 1


def test_schema_and_prompt_cover_only_present_sections() -> None:
    article = CollectedArticle(
        id=uuid.uuid4(), source_id=uuid.uuid4(), title="A", url="https://src/a", summary="Fact one. Fact two."
    )
    system, user, schema = ai_writer.build_prompt(_content(), [article], load_brand(), feedback="More QA angle")
    assert set(schema["properties"]) == {"executive_summary", "top_stories", "tools", "testing", "final_takeaways"}
    assert schema["additionalProperties"] is False
    assert schema["properties"]["top_stories"]["items"]["additionalProperties"] is False
    assert "Do not invent" in system
    assert user.startswith("Reviewer feedback to apply in this revision: More QA angle")
    assert "Fact one. Fact two." in user
    manual = ai_writer.manual_prompt(system, user)
    assert manual.startswith(system) and "JSON object only" in manual


# --------------------------------------------------------------------------- #
# Writer operations on a stored draft
# --------------------------------------------------------------------------- #
async def _seed_and_generate(session_factory) -> str:
    async with session_factory() as s:
        src = ContentSource(
            source_name="Vendor",
            source_type=SourceType.DOCUMENTATION,
            source_url="https://vendor.example",
            priority=1,
            credibility_score=0.9,
            freshness_score=0.9,
            relevance_score=0.9,
            preferred_collection_method=CollectionMethod.DOCUMENTATION,
            category="AI",
        )
        s.add(src)
        await s.flush()
        for i, (title, section) in enumerate(
            [("Agents SDK ships", NS.AGENTIC_AI_ENGINEERING), ("AI test generation", NS.AI_TOOLS_WATCH)]
        ):
            s.add(
                CollectedArticle(
                    source_id=src.id,
                    title=title,
                    url=f"https://vendor.example/{i}",
                    summary=f"{title}: concrete detail number {i}.",
                    raw_content=f"{title}: concrete detail number {i}.",
                    status=ArticleStatus.PROCESSED,
                    is_selected=True,
                    newsletter_section=section,
                    overall_confidence_score=95,
                    verification_status=VerificationStatus.VERIFIED.value,
                    published_date=datetime.now(timezone.utc),
                )
            )
        await s.commit()
    return (await NewsletterWriterAgent(session_factory).generate_newsletter())["newsletter_id"]


async def test_manual_prompt_and_import(session_factory) -> None:
    agent = NewsletterWriterAgent(session_factory)
    nid = await _seed_and_generate(session_factory)

    prompt = await agent.ai_prompt(nid)
    assert prompt["source_articles"] == 2
    assert "concrete detail number 0" in prompt["prompt"] and "top_stories" in prompt["sections"]

    reply = (
        'Here is the JSON:\n```json\n{"executive_summary": "Pasted summary.", "top_stories": [{"headline": "P"}]}\n```'
    )
    result = await agent.import_ai_draft(nid, reply)
    assert result["version"] == 2 and result["fields_applied"] == 2

    from sqlalchemy import select

    from app.models.newsletter_draft import NewsletterDraft

    async with session_factory() as s:
        draft = await s.scalar(select(NewsletterDraft).where(NewsletterDraft.newsletter_id == uuid.UUID(nid)))
    assert draft.content["executive_summary"] == "Pasted summary."
    assert draft.content["cover"]["ai"]["written_by"].startswith("manual")
    assert draft.current_version == 2

    with pytest.raises(llm_client.LLMError):
        await agent.import_ai_draft(nid, '{"unrelated": 1}')


async def test_locked_draft_cannot_be_rewritten(session_factory) -> None:
    agent = NewsletterWriterAgent(session_factory)
    nid = await _seed_and_generate(session_factory)
    async with session_factory() as s:
        (await s.get(Newsletter, uuid.UUID(nid))).status = NewsletterStatus.PUBLISHED
        await s.commit()
    with pytest.raises(DraftLockedError):
        await agent.import_ai_draft(nid, '{"executive_summary": "x"}')
    with pytest.raises(DraftLockedError):
        await agent.ai_rewrite_now(nid)


async def test_rewrite_now_and_feedback_regeneration_use_the_llm(session_factory, monkeypatch) -> None:
    calls = []

    async def fake_complete(system, user, *, json_schema=None, **kw):
        calls.append((user, list(json_schema["properties"])))
        reply = {"executive_summary": "LLM summary", "final_takeaways": ["LLM takeaway"]}
        if "top_stories" in json_schema["properties"]:
            reply["top_stories"] = [{"what_happened": "LLM story"}]
        return json.dumps(reply)

    monkeypatch.setattr(llm_client, "complete_text", fake_complete)
    agent = NewsletterWriterAgent(session_factory)
    nid = await _seed_and_generate(session_factory)  # ENABLE_LLM_WRITER off -> template

    result = await agent.ai_rewrite_now(nid)
    assert result["fields_applied"] >= 3 and result["version"] == 2

    # "Request changes" with AI on: the regenerated section is rewritten with the feedback.
    monkeypatch.setattr(settings, "ENABLE_LLM_WRITER", True)
    await agent.regenerate_section(nid, "top_stories", reason="Add a stronger QA angle")
    user, sections = calls[-1]
    assert "Reviewer feedback to apply in this revision: Add a stronger QA angle" in user
    assert set(sections) == {"top_stories", "final_takeaways", "executive_summary"}


async def test_rewrite_now_surfaces_provider_errors(session_factory, monkeypatch) -> None:
    async def down(*a, **kw):
        raise llm_client.LLMError("bad key")

    monkeypatch.setattr(llm_client, "complete_text", down)
    nid = await _seed_and_generate(session_factory)
    with pytest.raises(llm_client.LLMError):
        await NewsletterWriterAgent(session_factory).ai_rewrite_now(nid)
