"""Visual generation API endpoints (mounted at /api/visuals)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.visual_generation.asset_storage import get_storage
from app.agents.visual_generation.exceptions import VisualNotFoundError
from app.agents.visual_generation.visual_agent import VisualGenerationAgent
from app.api.deps import get_session, require_reviewer
from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.models.enums import VisualKind
from app.models.generated_visual import GeneratedVisual
from app.schemas.visual import (
    GenerateResponse,
    RegenerateResponse,
    VisualMetadataResponse,
    VisualPreview,
    VisualRead,
)

router = APIRouter(tags=["visuals"])


def _preview(visual: GeneratedVisual) -> VisualPreview:
    storage = get_storage()
    return VisualPreview(
        visual_id=str(visual.id),
        visual_kind=visual.visual_kind,
        title=visual.title,
        generation_method=visual.generation_method,
        slide_number=visual.slide_number,
        file_path=visual.file_path,
        # ?v= busts browser caches when a visual is re-rendered in place.
        preview_url=f"{storage.url_for(visual.file_path)}?v={visual.version}-{int(visual.created_at.timestamp())}"
        if visual.file_path and visual.created_at
        else None,
        width=visual.width,
        height=visual.height,
        version=visual.version,
        created_at=visual.created_at,
    )


# --- generation --- #
@router.post("/generate/{newsletter_id}", response_model=GenerateResponse)
async def generate_all(newsletter_id: uuid.UUID) -> GenerateResponse:
    agent = VisualGenerationAgent(AsyncSessionLocal)
    result = await agent.generate_all_visuals(str(newsletter_id))
    return GenerateResponse(**result)


@router.post("/generate/{newsletter_id}/cover")
async def generate_cover(newsletter_id: uuid.UUID) -> dict:
    agent = VisualGenerationAgent(AsyncSessionLocal)
    return await agent.generate_cover_only(str(newsletter_id))


@router.post("/generate/{newsletter_id}/carousel")
async def generate_carousel(newsletter_id: uuid.UUID) -> dict:
    agent = VisualGenerationAgent(AsyncSessionLocal)
    return await agent.generate_carousel_only(str(newsletter_id))


@router.post("/{newsletter_id}/cover/upload", dependencies=[Depends(require_reviewer)])
async def upload_cover(newsletter_id: uuid.UUID, request: Request) -> dict:
    """Use your own image as the cover. Send the raw file as the body (PNG, JPEG or WebP).

    It is center-cropped to 1200x630. Example::

        curl -X POST --data-binary @cover.png -H "Content-Type: image/png" \\
             http://localhost:8000/api/visuals/<newsletter_id>/cover/upload
    """
    limit = settings.MAX_COVER_UPLOAD_BYTES
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise HTTPException(status_code=413, detail=f"Image exceeds {limit // 1_000_000} MB.")
    if not body:
        raise HTTPException(status_code=422, detail="Empty upload: send the image file as the request body.")
    try:
        return await VisualGenerationAgent(AsyncSessionLocal).upload_cover(str(newsletter_id), bytes(body))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/{newsletter_id}/refresh", response_model=GenerateResponse, dependencies=[Depends(require_reviewer)])
async def refresh_visuals(newsletter_id: uuid.UUID) -> GenerateResponse:
    """Re-render carousel + cards from the current draft, keeping the cover."""
    result = await VisualGenerationAgent(AsyncSessionLocal).generate_all_visuals(
        str(newsletter_id), include_cover=False
    )
    return GenerateResponse(**result)


# --- reads --- #
@router.get("/{newsletter_id}", response_model=list[VisualPreview])
async def list_visuals(newsletter_id: uuid.UUID, session: AsyncSession = Depends(get_session)) -> list[VisualPreview]:
    stmt = select(GeneratedVisual).where(GeneratedVisual.newsletter_id == newsletter_id)
    visuals = (await session.execute(stmt)).scalars().all()
    return [_preview(v) for v in visuals]


@router.get("/{newsletter_id}/cover", response_model=VisualRead)
async def get_cover(newsletter_id: uuid.UUID, session: AsyncSession = Depends(get_session)) -> GeneratedVisual:
    visual = await session.scalar(
        select(GeneratedVisual).where(
            GeneratedVisual.newsletter_id == newsletter_id,
            GeneratedVisual.visual_kind == VisualKind.COVER.value,
        )
    )
    if visual is None:
        raise HTTPException(status_code=404, detail="Cover not found.")
    return visual


@router.get("/{newsletter_id}/carousel", response_model=list[VisualRead])
async def get_carousel(newsletter_id: uuid.UUID, session: AsyncSession = Depends(get_session)) -> list[GeneratedVisual]:
    stmt = (
        select(GeneratedVisual)
        .where(
            GeneratedVisual.newsletter_id == newsletter_id,
            GeneratedVisual.visual_kind == VisualKind.CAROUSEL_SLIDE.value,
        )
        .order_by(GeneratedVisual.slide_number.asc())
    )
    return list((await session.execute(stmt)).scalars().all())


@router.get("/{newsletter_id}/metadata", response_model=VisualMetadataResponse)
async def get_metadata(
    newsletter_id: uuid.UUID, session: AsyncSession = Depends(get_session)
) -> VisualMetadataResponse:
    agent = VisualGenerationAgent(AsyncSessionLocal)
    stmt = select(GeneratedVisual).where(GeneratedVisual.newsletter_id == newsletter_id)
    visuals = (await session.execute(stmt)).scalars().all()
    return VisualMetadataResponse(
        newsletter_id=str(newsletter_id),
        visuals=[agent.create_visual_metadata(v) for v in visuals],
    )


@router.post("/{visual_id}/regenerate", response_model=RegenerateResponse)
async def regenerate(visual_id: uuid.UUID) -> RegenerateResponse:
    agent = VisualGenerationAgent(AsyncSessionLocal)
    try:
        result = await agent.version_visual(str(visual_id))
    except VisualNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Visual not found.") from exc
    return RegenerateResponse(**result)
