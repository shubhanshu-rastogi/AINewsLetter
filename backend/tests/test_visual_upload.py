"""Cover images: AI size/crop fix, upload validation, keep-cover refresh, and the
HTTP surface (upload, static serving, HTML page cover + CSP, AI-draft endpoints).
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import uuid

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.agents.visual_generation import image_generator
from app.agents.visual_generation.visual_agent import VisualGenerationAgent
from app.api.deps import get_session
from app.core.config import settings
from app.db.base import Base
from app.main import app
from app.models.enums import VisualKind
from app.models.generated_visual import GeneratedVisual
from app.services import llm_client
from tests.test_ai_writing import _seed_and_generate


def _image_bytes(size=(1600, 900), fmt="PNG", color=(200, 40, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format=fmt)
    return buf.getvalue()


# --------------------------------------------------------------------------- #
# Image helpers
# --------------------------------------------------------------------------- #
def test_api_sizes_are_ones_the_models_accept() -> None:
    assert image_generator.api_size_for("gpt-image-1") == "1536x1024"
    assert image_generator.api_size_for("dall-e-3") == "1792x1024"
    assert image_generator.api_size_for("dall-e-2") == "1024x1024"


def test_fit_to_crops_to_cover_size() -> None:
    out = image_generator.fit_to(_image_bytes((1536, 1024)), (1200, 630))
    with Image.open(io.BytesIO(out)) as img:
        assert img.size == (1200, 630) and img.format == "PNG"


@pytest.mark.parametrize(
    ("data", "message"),
    [(b"not an image", "readable"), (_image_bytes(fmt="GIF"), "Unsupported image format")],
)
def test_validate_upload_rejects_bad_input(data, message) -> None:
    with pytest.raises(ValueError, match=message):
        image_generator.validate_upload(data)


def test_validate_upload_accepts_jpeg() -> None:
    assert image_generator.validate_upload(_image_bytes(fmt="JPEG")) == ("JPEG", (1600, 900))


async def test_ai_cover_requests_supported_size_and_crops(monkeypatch) -> None:
    seen = {}

    class FakeImages:
        async def generate(self, **kwargs):
            seen.update(kwargs)
            b64 = base64.b64encode(_image_bytes((1536, 1024))).decode()
            return type("R", (), {"data": [type("D", (), {"b64_json": b64, "url": None})()]})()

    class FakeClient:
        def __init__(self, **kw):
            seen["client_kwargs"] = kw
            self.images = FakeImages()

    import openai

    monkeypatch.setattr(openai, "AsyncOpenAI", FakeClient)
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(settings, "AI_IMAGE_MODEL", "gpt-image-1")
    png = await image_generator.ai_generate_image("a cover", (1200, 630))
    assert seen["size"] == "1536x1024" and "response_format" not in seen
    with Image.open(io.BytesIO(png)) as img:
        assert img.size == (1200, 630)

    monkeypatch.setattr(settings, "AI_IMAGE_MODEL", "dall-e-3")
    await image_generator.ai_generate_image("a cover", (1200, 630))
    assert seen["size"] == "1792x1024" and seen["response_format"] == "b64_json"

    monkeypatch.setattr(settings, "OPENAI_API_KEY", None)
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
        await image_generator.ai_generate_image("a cover", (1200, 630))


# --------------------------------------------------------------------------- #
# Agent: upload + keep-cover refresh
# --------------------------------------------------------------------------- #
async def _cover(session_factory, nid: str) -> GeneratedVisual | None:
    async with session_factory() as s:
        return await s.scalar(
            select(GeneratedVisual).where(
                GeneratedVisual.newsletter_id == uuid.UUID(nid),
                GeneratedVisual.visual_kind == VisualKind.COVER.value,
            )
        )


async def test_upload_cover_then_refresh_keeps_it(session_factory) -> None:
    nid = await _seed_and_generate(session_factory)
    agent = VisualGenerationAgent(session_factory)

    first = await agent.upload_cover(nid, _image_bytes((800, 800)))  # no cover yet -> created
    assert first["generation_method"] == "uploaded" and (first["width"], first["height"]) == (1200, 630)

    await agent.generate_all_visuals(nid)  # full regenerate replaces it with a drawn cover
    assert (await _cover(session_factory, nid)).generation_method == "programmatic"

    second = await agent.upload_cover(nid, _image_bytes())
    assert second["generation_method"] == "uploaded" and second["version"] == 2

    result = await agent.generate_all_visuals(nid, include_cover=False)
    cover = await _cover(session_factory, nid)
    assert cover.generation_method == "uploaded" and cover.file_path == second["file_path"]
    assert result["carousel_slides"] > 0 and str(cover.id) in result["visual_ids"]

    with pytest.raises(ValueError):
        await agent.upload_cover(nid, b"junk")


# --------------------------------------------------------------------------- #
# HTTP surface
# --------------------------------------------------------------------------- #
@pytest.fixture
def api(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'vis.db'}", poolclass=NullPool)
    sf = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def setup() -> str:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        nid = await _seed_and_generate(sf)
        await VisualGenerationAgent(sf).generate_all_visuals(nid)
        return nid

    nid = asyncio.run(setup())

    async def override():
        async with sf() as session:
            yield session

    import app.api.newsletters as nl_module
    import app.api.visuals as vis_module

    monkeypatch.setattr(nl_module, "AsyncSessionLocal", sf)
    monkeypatch.setattr(vis_module, "AsyncSessionLocal", sf)
    app.dependency_overrides[get_session] = override
    try:
        with TestClient(app) as client:
            client.nid = nid  # type: ignore[attr-defined]
            yield client
    finally:
        app.dependency_overrides.clear()
        asyncio.run(engine.dispose())


def test_visuals_are_served_and_shown_on_the_page(api: TestClient) -> None:
    nid = api.nid  # type: ignore[attr-defined]
    visuals = api.get(f"/api/visuals/{nid}").json()
    cover = next(v for v in visuals if v["visual_kind"] == "cover")
    assert (
        cover["preview_url"].startswith(f"/static/visuals/newsletters/{nid}/cover/") and "?v=" in cover["preview_url"]
    )
    img = api.get(cover["preview_url"])
    assert img.status_code == 200 and img.headers["content-type"] == "image/png"
    slides = [v for v in visuals if v["visual_kind"] == "carousel_slide"]
    assert slides and all(api.get(v["preview_url"]).status_code == 200 for v in slides[:2])

    # Only the visuals folder is exposed.
    assert api.get("/static/workflow_checkpoints.sqlite").status_code == 404
    assert api.get("/static/visuals/../workflow_checkpoints.sqlite").status_code == 404

    page = api.get(f"/api/newsletters/{nid}/html")
    assert "<img class='cover' src='/static/visuals/newsletters/" in page.text
    csp = page.headers["content-security-policy"]
    assert "style-src 'unsafe-inline'" in csp and "script-src" not in csp and "default-src 'none'" in csp


def test_cover_upload_endpoint(api: TestClient, monkeypatch) -> None:
    nid = api.nid  # type: ignore[attr-defined]
    resp = api.post(
        f"/api/visuals/{nid}/cover/upload", content=_image_bytes(fmt="JPEG"), headers={"Content-Type": "image/jpeg"}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["generation_method"] == "uploaded" and "cover_upload_" in body["preview_url"]
    assert api.get(body["preview_url"]).status_code == 200
    assert "cover_upload_" in api.get(f"/api/newsletters/{nid}/html").text

    assert api.post(f"/api/visuals/{nid}/cover/upload", content=b"junk").status_code == 422
    assert api.post(f"/api/visuals/{nid}/cover/upload", content=b"").status_code == 422
    # Bigger than the general 2 MB request cap is fine for covers...
    monkeypatch.setattr(settings, "MAX_REQUEST_BYTES", 10)
    assert api.post(f"/api/visuals/{nid}/cover/upload", content=_image_bytes()).status_code == 200
    # ...but the cover cap still applies.
    monkeypatch.setattr(settings, "MAX_COVER_UPLOAD_BYTES", 100)
    assert api.post(f"/api/visuals/{nid}/cover/upload", content=_image_bytes()).status_code == 413

    refreshed = api.post(f"/api/visuals/{nid}/refresh")
    assert refreshed.status_code == 200 and refreshed.json()["carousel_slides"] > 0


def test_ai_draft_endpoints(api: TestClient, monkeypatch) -> None:
    nid = api.nid  # type: ignore[attr-defined]
    prompt = api.get(f"/api/newsletters/{nid}/ai-prompt")
    assert prompt.status_code == 200 and "source_material" in prompt.json()["prompt"]

    imported = api.post(
        f"/api/newsletters/{nid}/ai-draft", json={"response": json.dumps({"executive_summary": "Pasted."})}
    )
    assert imported.status_code == 200, imported.text
    assert imported.json()["fields_applied"] == 1 and imported.json()["visuals_refreshed"] is True
    assert api.get(f"/api/newsletters/{nid}").json()["content"]["executive_summary"] == "Pasted."

    bad = api.post(f"/api/newsletters/{nid}/ai-draft", json={"response": "no json at all"})
    assert bad.status_code == 422
    missing = api.get(f"/api/newsletters/{uuid.uuid4()}/ai-prompt")
    assert missing.status_code == 404

    async def down(*a, **kw):
        raise llm_client.LLMError("invalid x-api-key sk-ant-api03-SECRETSECRET")

    monkeypatch.setattr(llm_client, "complete_text", down)
    failed = api.post(f"/api/newsletters/{nid}/ai-rewrite")
    assert failed.status_code == 502 and "SECRETSECRET" not in failed.text

    async def ok(system, user, *, json_schema=None, **kw):
        return json.dumps({"executive_summary": "Rewritten by the model."})

    monkeypatch.setattr(llm_client, "complete_text", ok)
    rewritten = api.post(f"/api/newsletters/{nid}/ai-rewrite")
    assert rewritten.status_code == 200 and rewritten.json()["fields_applied"] == 1
