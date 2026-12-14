"""Conversions from the tray's RGBA image to what each platform takes."""

import io

from PIL import Image, ImageOps


def to_rgba(image: Image.Image) -> Image.Image:
    """An RGBA copy of `image`. It also loads an image opened lazily from a file.

    Raises:
        ValueError: The image is empty.
    """
    if image.width == 0 or image.height == 0:
        raise ValueError(f"the icon is empty: {image.width}x{image.height}")
    return image.convert("RGBA")


def to_argb32(image: Image.Image) -> bytes:
    """ARGB32 pixels in network byte order, as StatusNotifierItem pixmaps carry."""
    r, g, b, a = image.split()
    return Image.merge("RGBA", (a, r, g, b)).tobytes()


def fit_square(image: Image.Image, size: int) -> Image.Image:
    """Scale `image` to fit a `size` square, centered on a transparent canvas."""
    if image.size == (size, size):
        return image.copy()
    scaled = ImageOps.contain(image, (size, size), Image.Resampling.LANCZOS)
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    canvas.paste(scaled, ((size - scaled.width) // 2, (size - scaled.height) // 2))
    return canvas


def to_bgra_and_mask(image: Image.Image) -> tuple[bytes, bytes]:
    """The color and AND mask bits that Win32 `CreateIcon` takes for 32-bit icons.

    The color bits are BGRA rows, top-down. The mask has one bit per pixel, set
    where the pixel is fully transparent, with each row padded to 16 bits.
    """
    bgra = image.tobytes("raw", "BGRA")
    transparent = image.getchannel("A").point(lambda a: 255 if a == 0 else 0)
    packed = transparent.convert("1", dither=Image.Dither.NONE).tobytes()
    width, height = image.size
    packed_row = (width + 7) // 8
    padding = bytes(-packed_row % 2)
    mask = b"".join(
        packed[row * packed_row : (row + 1) * packed_row] + padding
        for row in range(height)
    )
    return bgra, mask


def to_png(image: Image.Image) -> bytes:
    """The image as PNG bytes."""
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()
