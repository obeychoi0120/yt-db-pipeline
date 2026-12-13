from __future__ import annotations

from pathlib import Path

from PIL import Image


def centre_cut(image: Image.Image, size: tuple[int, int]) -> Image.Image:
    """Cut the middle ``size`` (width, height) out of an image; never resize."""
    width, height = size
    if image.width < width or image.height < height:
        raise ValueError(f"a {image.width}x{image.height} image does not cut to {width}x{height}")
    left, top = (image.width - width) // 2, (image.height - height) // 2
    return image.crop((left, top, left + width, top + height))


def verified_image_size(path: str | Path) -> tuple[int, int] | None:
    """Return dimensions only when Pillow verifies the complete image payload."""

    target = Path(path)
    if not target.is_file():
        return None
    try:
        with Image.open(target) as image:
            size = image.size
            image.verify()
    except (OSError, SyntaxError, ValueError):
        return None
    return size
