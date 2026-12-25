import hashlib
import io
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from PIL import (
    Image,
    ImageDraw,
    ImageEnhance,
    ImageFont,
    ImageOps,
    UnidentifiedImageError,
)
from PIL.Image import DecompressionBombError, DecompressionBombWarning


PosterPlatform = Literal["instagram", "tiktok"]
PLATFORM_SIZES: dict[PosterPlatform, tuple[int, int]] = {
    "instagram": (1080, 1350),
    "tiktok": (1080, 1920),
}
MAX_IMAGE_PIXELS = 40_000_000
LAYOUTS = ("full_bleed_editorial", "photo_top_editorial", "photo_bottom_cover")


class PosterDesignError(ValueError):
    pass


@dataclass(frozen=True)
class PosterDesign:
    content: bytes
    layout: str
    width: int
    height: int


@dataclass(frozen=True)
class _BriefText:
    headline: str
    subheadline: str


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        Path("C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf"),
        Path("C:/Windows/Fonts/segoeuib.ttf" if bold else "C:/Windows/Fonts/segoeui.ttf"),
        Path(
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
            if bold
            else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
        ),
    )
    for candidate in candidates:
        if candidate.is_file():
            try:
                return ImageFont.truetype(str(candidate), size=size)
            except OSError:
                continue
    return ImageFont.load_default(size=size)


def _color(value: str, fallback: tuple[int, int, int]) -> tuple[int, int, int]:
    if len(value) != 7 or not value.startswith("#"):
        return fallback
    try:
        return tuple(int(value[index : index + 2], 16) for index in (1, 3, 5))
    except ValueError:
        return fallback


def _luminance(color: tuple[int, int, int]) -> float:
    channels = [component / 255 for component in color]
    linear = [
        channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4
        for channel in channels
    ]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast_ratio(
    first: tuple[int, int, int],
    second: tuple[int, int, int],
) -> float:
    lighter, darker = sorted((_luminance(first), _luminance(second)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


def _readable_color(
    preferred: tuple[int, int, int],
    background: tuple[int, int, int],
) -> tuple[int, int, int]:
    if _contrast_ratio(preferred, background) >= 4.5:
        return preferred
    light = (248, 247, 244)
    dark = (20, 22, 27)
    return max((light, dark), key=lambda color: _contrast_ratio(color, background))


def _panel_color(
    background: tuple[int, int, int],
    accent: tuple[int, int, int],
) -> tuple[int, int, int]:
    factor = 0.19 if _luminance(background) > 0.48 else 0.82
    accent_factor = 0.08 if factor < 0.5 else 0.04
    return tuple(
        round(background[index] * factor + accent[index] * accent_factor)
        for index in range(3)
    )


def _load_source(data: bytes) -> Image.Image:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as opened:
                if opened.width * opened.height > MAX_IMAGE_PIXELS:
                    raise PosterDesignError(
                        f"Source image exceeds the {MAX_IMAGE_PIXELS:,}-pixel limit."
                    )
                opened.seek(0)
                return ImageOps.exif_transpose(opened).convert("RGB")
    except PosterDesignError:
        raise
    except (
        DecompressionBombError,
        DecompressionBombWarning,
        UnidentifiedImageError,
        OSError,
    ) as exc:
        raise PosterDesignError("The uploaded source could not be decoded as an image.") from exc


def _cover(
    source: Image.Image,
    size: tuple[int, int],
    focus: tuple[float, float],
) -> Image.Image:
    return ImageOps.fit(
        source,
        size,
        method=Image.Resampling.LANCZOS,
        centering=focus,
    )


def _gradient(
    size: tuple[int, int],
    start_y: int,
    color: tuple[int, int, int],
    max_alpha: int,
) -> Image.Image:
    width, height = size
    strip = Image.new("RGBA", (1, height))
    pixels = strip.load()
    span = max(1, height - start_y)
    for y in range(height):
        progress = max(0.0, min(1.0, (y - start_y) / span))
        alpha = round(max_alpha * progress**1.7)
        pixels[0, y] = (*color, alpha)
    return strip.resize((width, height), Image.Resampling.BILINEAR)


def _wrap(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
) -> list[str]:
    words = text.split()
    if not words:
        return []
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if draw.textbbox((0, 0), candidate, font=font)[2] <= max_width:
            current = candidate
            continue
        if current:
            lines.append(current)
            current = ""
        if draw.textbbox((0, 0), word, font=font)[2] <= max_width:
            current = word
            continue
        fragment = ""
        for character in word:
            candidate = fragment + character
            if fragment and draw.textbbox((0, 0), candidate, font=font)[2] > max_width:
                lines.append(fragment)
                fragment = character
            else:
                fragment = candidate
        current = fragment
    if current:
        lines.append(current)
    return lines


def _draw_kicker(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    platform: PosterPlatform,
    accent: tuple[int, int, int],
    color: tuple[int, int, int],
) -> None:
    aspect = "4:5" if platform == "instagram" else "9:16"
    draw.rounded_rectangle((x, y + 4, x + 44, y + 12), radius=4, fill=accent)
    draw.text(
        (x + 60, y - 5),
        f"{platform.upper()} / {aspect}",
        font=_font(23, bold=True),
        fill=color,
    )


def _draw_copy(
    draw: ImageDraw.ImageDraw,
    brief: _BriefText,
    x: int,
    y: int,
    max_width: int,
    title_size: int,
    max_title_lines: int,
    title_color: tuple[int, int, int],
    subtitle_color: tuple[int, int, int],
    accent: tuple[int, int, int],
    *,
    shadow: bool = False,
) -> int:
    draw.rounded_rectangle((x, y, x + 54, y + 8), radius=4, fill=accent)
    y += 30
    title_font = _font(title_size, bold=True)
    title_lines = _wrap(draw, brief.headline.strip(), title_font, max_width)
    while title_size > 50 and len(title_lines) > max_title_lines:
        title_size -= 2
        title_font = _font(title_size, bold=True)
        title_lines = _wrap(draw, brief.headline.strip(), title_font, max_width)
    if len(title_lines) > max_title_lines:
        title_lines = title_lines[:max_title_lines]
        final_line = title_lines[-1]
        while final_line and draw.textbbox(
            (0, 0),
            final_line + "…",
            font=title_font,
        )[2] > max_width:
            final_line = final_line[:-1]
        title_lines[-1] = final_line.rstrip() + "…"

    line_height = round(title_size * 1.13)
    for line in title_lines:
        draw.text(
            (x, y),
            line,
            font=title_font,
            fill=title_color,
            stroke_width=2 if shadow else 0,
            stroke_fill=(10, 12, 16) if shadow else title_color,
        )
        y += line_height

    if brief.subheadline.strip():
        y += 12
        subtitle_font = _font(31)
        subtitle_lines = _wrap(draw, brief.subheadline.strip(), subtitle_font, max_width)
        for line in subtitle_lines[:2]:
            draw.text((x, y), line, font=subtitle_font, fill=subtitle_color)
            y += 42
    return y


def _render_full_bleed(
    source: Image.Image,
    brief: _BriefText,
    platform: PosterPlatform,
    size: tuple[int, int],
    accent: tuple[int, int, int],
) -> Image.Image:
    width, height = size
    photo = _cover(source, size, (0.5, 0.43))
    photo = ImageEnhance.Contrast(photo).enhance(1.06).convert("RGBA")
    photo.alpha_composite(_gradient(size, round(height * 0.32), (7, 10, 16), 235))
    draw = ImageDraw.Draw(photo)
    margin = 82
    draw.rounded_rectangle(
        (margin - 10, 60, margin + 270, 118),
        radius=18,
        fill=(10, 13, 19, 150),
    )
    _draw_kicker(draw, margin, 78, platform, accent, (248, 247, 244))
    copy_top = round(height * 0.60)
    end_y = _draw_copy(
        draw,
        brief,
        margin,
        copy_top,
        width - margin * 2,
        86,
        3,
        (255, 255, 255),
        (235, 234, 232),
        accent,
        shadow=True,
    )
    footer_y = height - 76
    if end_y < footer_y - 40:
        draw.line(
            (margin, footer_y - 24, width - margin, footer_y - 24),
            fill=(255, 255, 255, 110),
            width=2,
        )
        draw.text(
            (margin, footer_y),
            "CREATIVE CAMPAIGN",
            font=_font(20, bold=True),
            fill=(238, 238, 236),
        )
    return photo.convert("RGB")


def _render_photo_top(
    source: Image.Image,
    brief: _BriefText,
    platform: PosterPlatform,
    size: tuple[int, int],
    accent: tuple[int, int, int],
    panel: tuple[int, int, int],
    panel_text: tuple[int, int, int],
) -> Image.Image:
    width, height = size
    photo_height = height - 450
    photo = _cover(source, (width, photo_height), (0.5, 0.42))
    canvas = Image.new("RGB", size, panel)
    canvas.paste(photo, (0, 0))
    draw = ImageDraw.Draw(canvas)
    draw.polygon(
        (
            (0, photo_height - 18),
            (width, photo_height - 72),
            (width, photo_height - 18),
            (0, photo_height + 36),
        ),
        fill=accent,
    )
    copy_top = photo_height + 50
    _draw_kicker(draw, 78, copy_top, platform, accent, panel_text)
    end_y = _draw_copy(
        draw,
        brief,
        78,
        copy_top + 36,
        width - 156,
        68,
        2,
        panel_text,
        panel_text,
        accent,
    )
    footer_y = height - 52
    if end_y < footer_y - 24:
        draw.line((78, footer_y - 18, width - 78, footer_y - 18), fill=accent, width=2)
    return canvas


def _render_photo_bottom(
    source: Image.Image,
    brief: _BriefText,
    platform: PosterPlatform,
    size: tuple[int, int],
    accent: tuple[int, int, int],
    panel: tuple[int, int, int],
    panel_text: tuple[int, int, int],
) -> Image.Image:
    width, height = size
    header_height = 410
    canvas = Image.new("RGB", size, panel)
    photo = _cover(source, (width, height - header_height), (0.5, 0.48))
    canvas.paste(photo, (0, header_height))
    draw = ImageDraw.Draw(canvas)
    draw.polygon(
        (
            (0, header_height - 16),
            (width, header_height - 62),
            (width, header_height - 16),
            (0, header_height + 30),
        ),
        fill=accent,
    )
    _draw_kicker(draw, 78, 54, platform, accent, panel_text)
    _draw_copy(
        draw,
        brief,
        78,
        100,
        width - 156,
        68,
        2,
        panel_text,
        panel_text,
        accent,
    )
    return canvas


def render_poster_design(
    source_data: bytes,
    platform: PosterPlatform,
    headline: str,
    subheadline: str,
    background_color: str,
    text_color: str,
    accent_color: str,
    variation_seed: str,
) -> PosterDesign:
    if platform not in PLATFORM_SIZES:
        raise PosterDesignError("Poster platform must be Instagram or TikTok.")
    if not headline.strip():
        raise PosterDesignError("Poster headline cannot be empty.")

    source = _load_source(source_data)
    size = PLATFORM_SIZES[platform]
    accent = _color(accent_color, (235, 117, 72))
    background = _color(background_color, (22, 25, 32))
    preferred_text = _color(text_color, (248, 247, 244))
    panel = _panel_color(background, accent)
    panel_text = _readable_color(preferred_text, panel)
    key = f"{variation_seed}\0{headline}\0{subheadline}".encode("utf-8")
    layout = LAYOUTS[int.from_bytes(hashlib.sha256(key).digest()[:4], "big") % len(LAYOUTS)]
    brief = _BriefText(headline=headline, subheadline=subheadline)

    if layout == "full_bleed_editorial":
        canvas = _render_full_bleed(source, brief, platform, size, accent)
    elif layout == "photo_top_editorial":
        canvas = _render_photo_top(
            source,
            brief,
            platform,
            size,
            accent,
            panel,
            panel_text,
        )
    else:
        canvas = _render_photo_bottom(
            source,
            brief,
            platform,
            size,
            accent,
            panel,
            panel_text,
        )

    output = io.BytesIO()
    canvas.save(output, format="PNG", optimize=True, compress_level=6)
    width, height = size
    return PosterDesign(output.getvalue(), layout, width, height)
