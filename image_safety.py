"""QQ / OneBot image safety normalization helpers.

Ensures every image sent via Comp.Image.fromBytes stays within QQ's hard
dimension, total-pixel, and byte-size bounds without writing temporary files.
"""

from __future__ import annotations

import math
from io import BytesIO

from PIL import Image, UnidentifiedImageError


MAX_IMAGE_DIMENSION = 16_384
MAX_IMAGE_PIXELS = 20_000_000
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MIN_JPEG_QUALITY = 50


def _safe_image_size(width: int, height: int) -> tuple[int, int]:
    """Keep source dimensions unless a hard dimension or pixel cap is hit."""
    if width <= 0 or height <= 0:
        raise ValueError("Image dimensions must be positive")

    scale = min(
        1.0,
        MAX_IMAGE_DIMENSION / max(width, height),
        math.sqrt(MAX_IMAGE_PIXELS / (width * height)),
    )
    return max(1, math.floor(width * scale)), max(1, math.floor(height * scale))


def _to_rgb(source: Image.Image) -> Image.Image:
    """Convert any image mode (including alpha PNG/WEBP) to clean RGB."""
    if source.mode == "RGB":
        return source.copy()
    if source.mode in {"RGBA", "LA"} or (
        source.mode == "P" and "transparency" in source.info
    ):
        rgba = source.convert("RGBA")
        try:
            background = Image.new("RGB", rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.getchannel("A"))
            return background
        finally:
            rgba.close()
    return source.convert("RGB")


def _encode_jpeg(image: Image.Image, quality: int) -> bytes:
    """Encode one JPEG candidate from lossless RGB pixels."""

    def encode(optimize: bool) -> bytes:
        with BytesIO() as output:
            image.save(
                output,
                format="JPEG",
                quality=quality,
                subsampling=0,
                optimize=optimize,
            )
            return output.getvalue()

    try:
        return encode(optimize=True)
    except OSError:
        return encode(optimize=False)


def _highest_quality_jpeg(image: Image.Image) -> tuple[bytes | None, int]:
    """Try quality 100 first, then binary-search the highest fitting quality."""
    encoded = _encode_jpeg(image, 100)
    if len(encoded) <= MAX_IMAGE_BYTES:
        return encoded, 100

    best = _encode_jpeg(image, MIN_JPEG_QUALITY)
    if len(best) > MAX_IMAGE_BYTES:
        best = None

    quality = MIN_JPEG_QUALITY
    failed = {100}
    low = MIN_JPEG_QUALITY + 1
    high = 99 if best is not None else MIN_JPEG_QUALITY
    while low <= high:
        middle = (low + high) // 2
        encoded = _encode_jpeg(image, middle)
        if len(encoded) <= MAX_IMAGE_BYTES:
            best, quality = encoded, middle
            low = middle + 1
        else:
            failed.add(middle)
            high = middle - 1

    for candidate_quality in range(99, quality, -1):
        if candidate_quality in failed:
            continue
        encoded = _encode_jpeg(image, candidate_quality)
        if len(encoded) <= MAX_IMAGE_BYTES:
            return encoded, candidate_quality

    return best, quality


def validate_qq_image(encoded: bytes) -> None:
    """Verify final JPEG/GIF bytes against all QQ dimension, pixel, and size caps."""
    try:
        view = memoryview(encoded)
    except TypeError as exc:
        raise ValueError("Image output must be encoded bytes") from exc

    if view.nbytes > MAX_IMAGE_BYTES:
        raise RuntimeError("图片体积超过 10 MiB 发送限制。")
    encoded_bytes = view.tobytes()

    try:
        with Image.open(BytesIO(encoded_bytes)) as decoded:
            if decoded.format not in {"JPEG", "GIF"}:
                raise ValueError("编码结果不是有效的 JPEG/GIF 图片。")
            width, height = decoded.size
            if width <= 0 or height <= 0:
                raise ValueError("图片尺寸无效。")
            if max(width, height) > MAX_IMAGE_DIMENSION:
                raise RuntimeError("图片边长超过 QQ 发送限制。")
            if width * height > MAX_IMAGE_PIXELS:
                raise RuntimeError("图片总像素超过 QQ 发送限制。")
            decoded.load()
    except (OSError, UnidentifiedImageError) as exc:
        raise ValueError("无法解码目标图片。") from exc


def _has_non_default_orientation(source: Image.Image) -> bool:
    """Return True when EXIF specifies a rotation or flip that needs baking."""
    try:
        exif = source.getexif()
    except Exception:
        return False
    orientation = exif.get(274) if exif else None
    return orientation is not None and orientation != 1


def normalize_image_for_qq(image_bytes: bytes) -> bytes:
    """Normalize downloaded tweet image bytes into a QQ-safe JPEG or animated GIF."""
    raw_bytes = memoryview(image_bytes).tobytes()
    try:
        with Image.open(BytesIO(raw_bytes)) as source:
            # Verify dimensions before full pixel allocation against decompression bombs.
            source_w, source_h = source.size
            if source_w <= 0 or source_h <= 0:
                raise ValueError("图片尺寸无效。")
            within_caps = (
                max(source_w, source_h) <= MAX_IMAGE_DIMENSION
                and source_w * source_h <= MAX_IMAGE_PIXELS
                and len(raw_bytes) <= MAX_IMAGE_BYTES
            )
            if source.format == "GIF" and within_caps:
                source.load()
                validate_qq_image(raw_bytes)
                return raw_bytes
            if (
                source.format == "JPEG"
                and source.mode in {"RGB", "L"}
                and not _has_non_default_orientation(source)
                and within_caps
            ):
                source.load()
                validate_qq_image(raw_bytes)
                return raw_bytes
            image = _to_rgb(source)
    except (OSError, UnidentifiedImageError) as exc:
        raise ValueError("下载内容不是有效的图片格式。") from exc

    try:
        target_size = _safe_image_size(*image.size)
        if target_size != image.size:
            resized = image.resize(target_size, Image.Resampling.LANCZOS)
            image.close()
            image = resized

        normalized, _quality = _highest_quality_jpeg(image)
        if normalized is None:
            width, height = image.size
            longest = max(width, height)
            low, high = 1, longest - 1
            best_size = None
            while low <= high:
                edge = (low + high) // 2
                candidate_size = (
                    max(1, width * edge // longest),
                    max(1, height * edge // longest),
                )
                candidate = image.resize(candidate_size, Image.Resampling.LANCZOS)
                try:
                    encoded = _encode_jpeg(candidate, MIN_JPEG_QUALITY)
                finally:
                    candidate.close()

                if len(encoded) <= MAX_IMAGE_BYTES:
                    best_size = candidate_size
                    low = edge + 1
                else:
                    high = edge - 1

            if best_size is None:
                raise RuntimeError("无法在 10 MiB 限制内压缩图片。")

            resized = image.resize(best_size, Image.Resampling.LANCZOS)
            image.close()
            image = resized
            normalized, _quality = _highest_quality_jpeg(image)

        if normalized is None:
            raise RuntimeError("无法在 10 MiB 限制内压缩图片。")

        final_bytes = memoryview(normalized).tobytes()
        validate_qq_image(final_bytes)
        return final_bytes
    finally:
        image.close()
