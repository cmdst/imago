"""Lightweight content probing for result captions (never decodes image pixels)."""
from pathlib import Path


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
