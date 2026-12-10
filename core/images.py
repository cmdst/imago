"""Shared image inspection for captions and dashboard raster validation."""
from io import BytesIO
from pathlib import Path


_RASTER_FORMATS = {
    "PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp", "GIF": "image/gif",
    "BMP": "image/bmp", "AVIF": "image/avif",
}
MAX_DASHBOARD_IMAGE_PIXELS = 32 * 1024 * 1024


def raster_mime(data: bytes, *, max_pixels: int = MAX_DASHBOARD_IMAGE_PIXELS) -> str:
    """Check bounded dimensions, then decode the first frame before exposing the bytes."""
    from PIL import Image

    try:
        with Image.open(BytesIO(data), formats=list(_RASTER_FORMATS)) as image:
            width, height = image.size
            if width <= 0 or height <= 0 or width * height > max_pixels:
                raise OverflowError("image pixel limit exceeded")
            result = _RASTER_FORMATS[image.format]
            image.load()
            return result
    except Image.DecompressionBombError:
        raise OverflowError("image pixel limit exceeded") from None
    except (OSError, ValueError, SyntaxError, EOFError, KeyError):
        raise ValueError("invalid raster image") from None


def caption_media(paths: list[Path]) -> str:
    """Return animated, still, or unknown for delivered file-backed images."""
    try:
        from PIL import Image
    except ImportError:
        return "unknown"
    unknown = False
    for path in paths:
        try:
            with Image.open(path) as image:
                if getattr(image, "is_animated", False):
                    return "animated"
        except (OSError, ValueError, Image.DecompressionBombError):
            unknown = True
    return "unknown" if unknown or not paths else "still"
