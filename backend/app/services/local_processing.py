import io
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from PIL import Image, ImageDraw, ImageEnhance, ImageFont, ImageOps, UnidentifiedImageError
from PIL.Image import DecompressionBombError, DecompressionBombWarning


Platform = Literal["tiktok", "instagram"]
ImageFormat = Literal["png", "jpg"]
MAX_IMAGE_PIXELS = 40_000_000
PLATFORM_SIZES: dict[Platform, tuple[int, int]] = {
    "tiktok": (1080, 1920),
    "instagram": (1080, 1350),
}


class LocalProcessingError(ValueError):
    pass


@dataclass(frozen=True)
class ImageOutput:
    content: bytes
    content_type: str
    extension: str
    width: int
    height: int


def _load_rgb(data: bytes) -> Image.Image:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as opened:
                if opened.width * opened.height > MAX_IMAGE_PIXELS:
                    raise LocalProcessingError(
                        f"Image exceeds the {MAX_IMAGE_PIXELS:,}-pixel processing limit."
                    )
                opened.seek(0)
                return ImageOps.exif_transpose(opened).convert("RGB")
    except LocalProcessingError:
        raise
    except (
        DecompressionBombError,
        DecompressionBombWarning,
        UnidentifiedImageError,
        OSError,
    ) as exc:
        raise LocalProcessingError("The uploaded file is not a supported readable image.") from exc


def _load_rgba(data: bytes) -> Image.Image:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as opened:
                if opened.width * opened.height > MAX_IMAGE_PIXELS:
                    raise LocalProcessingError(
                        f"Image exceeds the {MAX_IMAGE_PIXELS:,}-pixel processing limit."
                    )
                opened.seek(0)
                return ImageOps.exif_transpose(opened).convert("RGBA")
    except LocalProcessingError:
        raise
    except (
        DecompressionBombError,
        DecompressionBombWarning,
        UnidentifiedImageError,
        OSError,
    ) as exc:
        raise LocalProcessingError("The uploaded logo is not a supported readable image.") from exc


def _encode_image(image: Image.Image, image_format: ImageFormat) -> ImageOutput:
    output = io.BytesIO()
    if image_format == "png":
        image.save(output, format="PNG", optimize=False, compress_level=6)
        return ImageOutput(
            output.getvalue(),
            "image/png",
            ".png",
            image.width,
            image.height,
        )
    image.save(output, format="JPEG", quality=90, optimize=True, progressive=True)
    return ImageOutput(
        output.getvalue(),
        "image/jpeg",
        ".jpg",
        image.width,
        image.height,
    )


def process_image(
    data: bytes,
    platform: Platform,
    brightness: float,
    contrast: float,
    saturation: float,
    sharpness: float,
    image_format: ImageFormat,
) -> ImageOutput:
    image = _load_rgb(data)
    for enhancer, factor in (
        (ImageEnhance.Brightness, brightness),
        (ImageEnhance.Contrast, contrast),
        (ImageEnhance.Color, saturation),
        (ImageEnhance.Sharpness, sharpness),
    ):
        image = enhancer(image).enhance(factor)
    image = ImageOps.fit(
        image,
        PLATFORM_SIZES[platform],
        method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.5),
    )
    return _encode_image(image, image_format)


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        Path("C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    )
    for candidate in candidates:
        if candidate.is_file():
            try:
                return ImageFont.truetype(str(candidate), size=size)
            except OSError:
                continue
    return ImageFont.load_default(size=size)


def _wrapped_lines(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
    max_lines: int,
) -> list[str]:
    words = text.split()
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if current and draw.textbbox((0, 0), candidate, font=font)[2] > max_width:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines[:max_lines]


def _paste_rounded(
    destination: Image.Image,
    source: Image.Image,
    box: tuple[int, int, int, int],
    radius: int,
) -> None:
    left, top, right, bottom = box
    crop = ImageOps.fit(
        source,
        (right - left, bottom - top),
        method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.5),
    )
    mask = Image.new("L", crop.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, crop.width - 1, crop.height - 1),
        radius=radius,
        fill=255,
    )
    destination.paste(crop, (left, top), mask)


def _render_text_layer(
    size: tuple[int, int],
    headline: str,
    subheadline: str,
    text_color: str,
    accent_color: str,
    top: int,
) -> Image.Image:
    width, height = size
    layer = Image.new("RGBA", size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    font_size = max(34, min(76, width // 14))
    headline_font = _font(font_size, bold=True)
    lines = _wrapped_lines(draw, headline, headline_font, width - 144, 3)
    line_height = int(font_size * 1.18)
    for index, line in enumerate(lines):
        bounds = draw.textbbox((0, 0), line, font=headline_font, stroke_width=1)
        x = (width - (bounds[2] - bounds[0])) // 2
        draw.text(
            (x, top + index * line_height),
            line,
            font=headline_font,
            fill=text_color,
            stroke_width=1,
            stroke_fill="#00000055",
        )

    subtitle_font = _font(max(24, font_size // 2))
    subtitle_top = top + max(1, len(lines)) * line_height + 16
    subtitle_lines = _wrapped_lines(
        draw,
        subheadline,
        subtitle_font,
        width - 160,
        2,
    )
    for index, line in enumerate(subtitle_lines):
        bounds = draw.textbbox((0, 0), line, font=subtitle_font)
        x = (width - (bounds[2] - bounds[0])) // 2
        draw.text(
            (x, subtitle_top + index * int(font_size * 0.72)),
            line,
            font=subtitle_font,
            fill=text_color,
        )

    draw.rounded_rectangle(
        (width // 2 - 42, height - 90, width // 2 + 42, height - 78),
        radius=6,
        fill=accent_color,
    )
    return layer


def render_poster(
    product_data: bytes,
    logo_data: bytes | None,
    platform: Platform,
    headline: str,
    subheadline: str,
    background_color: str,
    text_color: str,
    accent_color: str,
) -> ImageOutput:
    product = _load_rgb(product_data)
    width, height = PLATFORM_SIZES[platform]
    canvas = Image.new("RGB", (width, height), background_color)
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((0, 0, width, 18), fill=accent_color)

    font_size = max(34, min(76, width // 14))
    headline_font = _font(font_size, bold=True)
    lines = _wrapped_lines(draw, headline, headline_font, width - 144, 3)
    line_height = int(font_size * 1.18)
    title_top = 92
    for index, line in enumerate(lines):
        bounds = draw.textbbox((0, 0), line, font=headline_font)
        x = (width - (bounds[2] - bounds[0])) // 2
        draw.text((x, title_top + index * line_height), line, font=headline_font, fill=text_color)

    subtitle_font = _font(max(24, font_size // 2))
    subtitle_lines = _wrapped_lines(
        draw,
        subheadline,
        subtitle_font,
        width - 160,
        2,
    )
    subtitle_top = title_top + max(1, len(lines)) * line_height + 12
    for index, line in enumerate(subtitle_lines):
        bounds = draw.textbbox((0, 0), line, font=subtitle_font)
        x = (width - (bounds[2] - bounds[0])) // 2
        draw.text(
            (x, subtitle_top + index * int(font_size * 0.72)),
            line,
            font=subtitle_font,
            fill=text_color,
        )

    image_top = min(height - 360, max(390, int(height * 0.39)))
    image_bottom = height - 250
    draw.rounded_rectangle(
        (48, image_top - 8, width - 48, image_bottom + 8),
        radius=38,
        fill=accent_color,
    )
    _paste_rounded(
        canvas,
        product,
        (58, image_top, width - 58, image_bottom),
        30,
    )

    footer_font = _font(24)
    draw.text((64, height - 142), "DIBUAT DENGAN CREATIVE STUDIO", font=footer_font, fill=text_color)
    if logo_data:
        logo = _load_rgba(logo_data)
        logo.thumbnail((150, 100), Image.Resampling.LANCZOS)
        canvas.paste(logo, (width - logo.width - 64, height - logo.height - 126))
    return _encode_image(canvas, "png")


def create_animation_text_overlay(
    platform: Platform,
    headline: str,
    subheadline: str,
    text_color: str,
    accent_color: str,
    size: tuple[int, int] | None = None,
) -> bytes:
    size = size or PLATFORM_SIZES[platform]
    layer = _render_text_layer(
        size,
        headline,
        subheadline,
        text_color,
        accent_color,
        int(size[1] * 0.62),
    )
    output = io.BytesIO()
    layer.save(output, format="PNG", optimize=False, compress_level=6)
    return output.getvalue()
