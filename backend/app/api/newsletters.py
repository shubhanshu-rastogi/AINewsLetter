"""Newsletter writer API endpoints (mounted at /api/newsletters)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.newsletter_writer.exceptions import DraftLockedError, DraftNotFoundError, UnknownSectionError
from app.agents.newsletter_writer.writer_agent import NewsletterWriterAgent
from app.agents.visual_generation.asset_storage import get_storage
from app.agents.visual_generation.visual_agent import VisualGenerationAgent
from app.api.deps import get_session, require_reviewer
from app.core.secrets import mask_text
from app.db.session import AsyncSessionLocal
from app.models.carousel_outline import CarouselOutline
from app.models.enums import VisualKind
from app.models.generated_visual import GeneratedVisual
from app.models.linkedin_post import LinkedInPost
from app.models.newsletter import Newsletter
from app.models.newsletter_draft import NewsletterDraft
from app.models.newsletter_version import NewsletterVersion
from app.schemas.newsletter import NewsletterRead
from app.schemas.writer import (
    CarouselRead,
    GenerateRequest,
    LinkedInPostRead,
    NewsletterDraftRead,
    NewsletterGenerateResponse,
    NewsletterStats,
    NewsletterVersionRead,
    RegenerateRequest,
)
from app.services import llm_client
from app.services.newsletter_html import PAGE_CSP, render_newsletter_html
from app.services.newsletter_stats import get_newsletter_stats

router = APIRouter(tags=["newsletters"])


@router.post("/generate", response_model=NewsletterGenerateResponse)
async def generate(payload: GenerateRequest | None = None) -> NewsletterGenerateResponse:
    payload = payload or GenerateRequest()
    agent = NewsletterWriterAgent(AsyncSessionLocal)
    result = await agent.generate_newsletter(
        article_ids=payload.article_ids,
        newsletter_id=payload.newsletter_id,
        created_by=payload.created_by,
    )
    return NewsletterGenerateResponse(
        newsletter_id=result["newsletter_id"],
        version=result["version"],
        word_count=result["word_count"],
        reading_time_minutes=result["reading_time_minutes"],
        sections_generated=result["sections_generated"],
        content=result["content"],
    )


@router.get("/statistics", response_model=NewsletterStats)
async def statistics(session: AsyncSession = Depends(get_session)) -> NewsletterStats:
    return await get_newsletter_stats(session)


@router.get("", response_model=list[NewsletterRead])
async def list_newsletters(session: AsyncSession = Depends(get_session)) -> list[Newsletter]:
    stmt = select(Newsletter).order_by(Newsletter.created_at.desc())
    return list((await session.execute(stmt)).scalars().all())


@router.post("/{newsletter_id}/regenerate")
async def regenerate(newsletter_id: uuid.UUID, payload: RegenerateRequest) -> dict:
    agent = NewsletterWriterAgent(AsyncSessionLocal)
    try:
        return await agent.regenerate_section(
            str(newsletter_id),
            payload.section,
            reason=payload.reason,
            changed_by=payload.changed_by,
        )
    except UnknownSectionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AttributeError as exc:  # no draft yet
        raise HTTPException(status_code=404, detail="Newsletter draft not found.") from exc


@router.get("/{newsletter_id}/html", response_class=HTMLResponse)
async def newsletter_html(newsletter_id: uuid.UUID, session: AsyncSession = Depends(get_session)) -> HTMLResponse:
    """Render this issue as a self-contained, shareable HTML web page."""
    nl = await session.get(Newsletter, newsletter_id)
    if nl is None:
        raise HTTPException(status_code=404, detail="Newsletter not found.")
    draft = await session.scalar(select(NewsletterDraft).where(NewsletterDraft.newsletter_id == newsletter_id))
    cover = await session.scalar(
        select(GeneratedVisual).where(
            GeneratedVisual.newsletter_id == newsletter_id,
            GeneratedVisual.visual_kind == VisualKind.COVER.value,
        )
    )
    cover_url = get_storage().url_for(cover.file_path) + f"?v={cover.version}" if cover and cover.file_path else None
    html = render_newsletter_html(nl, draft.content if draft else None, cover_url)
    return HTMLResponse(html, headers={"Content-Security-Policy": PAGE_CSP})


# --------------------------------------------------------------------------- #
# AI drafting on the review screen (API mode + "use your own chat app" mode)
# --------------------------------------------------------------------------- #
class AIDraftImport(BaseModel):
    response: str = Field(..., min_length=2, max_length=500_000, description="The JSON reply from your chat app")


def _writer_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, DraftNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, DraftLockedError):
        return HTTPException(status_code=409, detail=str(exc))
    return HTTPException(status_code=422, detail=mask_text(str(exc)))


async def _refresh_text_visuals(newsletter_id: uuid.UUID) -> bool:
    """Re-render carousel + cards from the new text (keeps the cover)."""
    try:
        await VisualGenerationAgent(AsyncSessionLocal).generate_all_visuals(str(newsletter_id), include_cover=False)
        return True
    except Exception:  # noqa: BLE001 - the text update already succeeded
        return False


@router.get("/{newsletter_id}/ai-prompt", dependencies=[Depends(require_reviewer)])
async def ai_prompt(newsletter_id: uuid.UUID) -> dict:
    """Prompt to paste into ChatGPT / Claude / Gemini to write this issue."""
    try:
        return await NewsletterWriterAgent(AsyncSessionLocal).ai_prompt(str(newsletter_id))
    except DraftNotFoundError as exc:
        raise _writer_http_error(exc) from exc


@router.post("/{newsletter_id}/ai-draft", dependencies=[Depends(require_reviewer)])
async def import_ai_draft(newsletter_id: uuid.UUID, payload: AIDraftImport) -> dict:
    """Merge the reply pasted from your chat app into the draft (new version)."""
    try:
        result = await NewsletterWriterAgent(AsyncSessionLocal).import_ai_draft(str(newsletter_id), payload.response)
    except (DraftNotFoundError, DraftLockedError, llm_client.LLMError) as exc:
        raise _writer_http_error(exc) from exc
    result["visuals_refreshed"] = await _refresh_text_visuals(newsletter_id)
    return result


@router.post("/{newsletter_id}/ai-rewrite", dependencies=[Depends(require_reviewer)])
async def ai_rewrite(newsletter_id: uuid.UUID) -> dict:
    """Rewrite the draft now with the configured LLM provider."""
    agent = NewsletterWriterAgent(AsyncSessionLocal)
    try:
        result = await agent.ai_rewrite_now(str(newsletter_id))
    except (DraftNotFoundError, DraftLockedError) as exc:
        raise _writer_http_error(exc) from exc
    except Exception as exc:  # noqa: BLE001 - provider/auth/network errors
        raise HTTPException(
            status_code=502, detail=f"AI rewrite failed ({llm_client.model_label()}): {mask_text(str(exc))}"
        ) from exc
    result["visuals_refreshed"] = await _refresh_text_visuals(newsletter_id)
    return result


@router.get("/{newsletter_id}", response_model=NewsletterDraftRead)
async def get_newsletter(newsletter_id: uuid.UUID, session: AsyncSession = Depends(get_session)) -> NewsletterDraft:
    draft = await session.scalar(select(NewsletterDraft).where(NewsletterDraft.newsletter_id == newsletter_id))
    if draft is None:
        raise HTTPException(status_code=404, detail="Newsletter draft not found.")
    return draft


@router.get("/{newsletter_id}/versions", response_model=list[NewsletterVersionRead])
async def get_versions(
    newsletter_id: uuid.UUID, session: AsyncSession = Depends(get_session)
) -> list[NewsletterVersion]:
    stmt = (
        select(NewsletterVersion)
        .where(NewsletterVersion.newsletter_id == newsletter_id)
        .order_by(NewsletterVersion.version_number.asc())
    )
    return list((await session.execute(stmt)).scalars().all())


@router.get("/{newsletter_id}/linkedin", response_model=list[LinkedInPostRead])
async def get_linkedin(newsletter_id: uuid.UUID, session: AsyncSession = Depends(get_session)) -> list[LinkedInPost]:
    stmt = select(LinkedInPost).where(LinkedInPost.newsletter_id == newsletter_id)
    return list((await session.execute(stmt)).scalars().all())


@router.get("/{newsletter_id}/carousel", response_model=CarouselRead)
async def get_carousel(newsletter_id: uuid.UUID, session: AsyncSession = Depends(get_session)) -> CarouselOutline:
    carousel = await session.scalar(select(CarouselOutline).where(CarouselOutline.newsletter_id == newsletter_id))
    if carousel is None:
        raise HTTPException(status_code=404, detail="Carousel not found.")
    return carousel


@router.get("/{newsletter_id}/subjects")
async def get_subjects(newsletter_id: uuid.UUID, session: AsyncSession = Depends(get_session)) -> dict:
    draft = await session.scalar(select(NewsletterDraft).where(NewsletterDraft.newsletter_id == newsletter_id))
    if draft is None:
        raise HTTPException(status_code=404, detail="Newsletter draft not found.")
    return {"email_subjects": draft.email_subjects or []}
