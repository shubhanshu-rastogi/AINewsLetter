"""Cover image generation: AI image (optional/mockable) or programmatic fallback."""

from __future__ import annotations

import base64
import io

from PIL import Image, ImageDraw, ImageOps

from app.agents.visual_generation import layout_engine as le
from app.agents.visual_generation.brand_config import BrandConfig
from app.core.config import settings
from app.core.logging import get_logger
from app.models.enums import GenerationMethod

logger = get_logger("visuals.image")


def programmatic_cover(brand: BrandConfig, content: dict) -> Image.Image:
    """Render an original cover image with Pillow (no external API)."""
    size = brand.dim("newsletter_cover").as_tuple()
    width, height = size
    margin = brand.safe_margin
    img = le.gradient_background(size, brand.bg_color, brand.bg_accent_color)
    draw = ImageDraw.Draw(img)

    cover = content.get("cover", {})
    issue = cover.get("issue_number")

    draw.text((margin, margin), brand.logo_text, font=le.get_font(34, bold=True), fill=brand.inverse_text_color)

    y = height // 2 - 80
    le.accent_bar(draw, (margin, y - 30), 140, brand.accent_color)
    le.draw_paragraph(
        draw,
        (margin, y),
        "Weekly AI & Quality Engineering Briefing",
        le.get_font(60, bold=True),
        brand.inverse_text_color,
        width - 2 * margin,
        line_spacing=8,
    )

    draw.text((margin, height - margin - 70), brand.tagline[:80], font=le.get_font(24), fill=brand.surface_color)
    le.draw_footer(
        draw, size, brand, f"Issue {issue}" if issue else "Weekly Edition", le.utcstamp(), fill=brand.accent_color
    )
    return img


def api_size_for(model: str) -> str:
    """A landscape size the image model accepts (they only take fixed sizes)."""
    if model.startswith("dall-e-3"):
        return "1792x1024"
    if model.startswith("dall-e-2"):
        return "1024x1024"
    return "1536x1024"  # gpt-image-* models


_UPLOAD_FORMATS = {"PNG", "JPEG", "WEBP"}
_MAX_UPLOAD_PIXELS = 40_000_000  # ~8K x 5K; rejects decompression bombs early


def validate_upload(data: bytes) -> tuple[str, tuple[int, int]]:
    """Check an uploaded image; return (format, (width, height)) or raise ValueError."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            fmt, size = img.format, img.size
            if fmt not in _UPLOAD_FORMATS:
                raise ValueError(f"Unsupported image format {fmt!r}; use PNG, JPEG or WebP.")
            if size[0] * size[1] > _MAX_UPLOAD_PIXELS:
                raise ValueError("Image is too large (max ~40 megapixels).")
            img.verify()  # structural check without decoding the whole image
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001 - PIL raises many types for bad input
        raise ValueError("Not a readable image file.") from exc
    return fmt, size


def fit_to(data: bytes, size: tuple[int, int]) -> bytes:
    """Center-crop and resize any image to exactly ``size``; return PNG bytes."""
    with Image.open(io.BytesIO(data)) as img:
        img = ImageOps.exif_transpose(img).convert("RGB")
        fitted = ImageOps.fit(img, size, method=Image.Resampling.LANCZOS)
        out = io.BytesIO()
        fitted.save(out, format="PNG", optimize=True)
        return out.getvalue()


async def ai_generate_image(prompt: str, size: tuple[int, int]) -> bytes:
    """Generate a cover with the OpenAI Images API, cropped to ``size``. Mocked in tests.

    Image models accept only a few fixed sizes, so we request a supported
    landscape size and crop to the cover's 1200x630.
    """
    import httpx
    from openai import AsyncOpenAI

    if not settings.OPENAI_API_KEY:
        raise RuntimeError("OPENAI_API_KEY is not set (AI covers use OpenAI's image API).")
    model = settings.AI_IMAGE_MODEL
    client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY)  # always api.openai.com for images
    kwargs = {"model": model, "prompt": prompt, "size": api_size_for(model)}
    if model.startswith("dall-e"):
        kwargs["response_format"] = "b64_json"  # dall-e returns URLs by default
    result = await client.images.generate(**kwargs)
    image = result.data[0]
    if getattr(image, "b64_json", None):
        raw = base64.b64decode(image.b64_json)
    elif getattr(image, "url", None):
        async with httpx.AsyncClient(timeout=60.0) as http:
            resp = await http.get(image.url)
            resp.raise_for_status()
            raw = resp.content
    else:
        raise RuntimeError("Image API returned no image data.")
    return fit_to(raw, size)


async def generate_cover(
    brand: BrandConfig, content: dict, prompt: str
) -> tuple[bytes, GenerationMethod, tuple[int, int]]:
    """Return (png_bytes, method, (w,h)). Falls back to programmatic on AI failure."""
    size = brand.dim("newsletter_cover").as_tuple()
    if settings.ENABLE_AI_IMAGES:
        try:
            data = await ai_generate_image(prompt, size)
            logger.info("cover_generated", method="ai_image")
            return data, GenerationMethod.AI_IMAGE, size
        except Exception as exc:  # noqa: BLE001 - fall back, never block the pipeline
            logger.warning("ai_image_failed_fallback", error=str(exc))
    image = programmatic_cover(brand, content)
    logger.info("cover_generated", method="programmatic")
    return le.to_png_bytes(image), GenerationMethod.PROGRAMMATIC, size
