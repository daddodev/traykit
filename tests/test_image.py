import io

from PIL import Image

from traykit._image import fit_square, to_argb32, to_bgra_and_mask, to_png, to_rgba


def test_to_rgba_copies() -> None:
    source = Image.new("RGBA", (2, 2), (1, 2, 3, 4))
    copy = to_rgba(source)
    assert copy is not source
    assert copy.tobytes() == source.tobytes()
    assert to_rgba(Image.new("L", (1, 1), 7)).getpixel((0, 0)) == (7, 7, 7, 255)


def test_argb32_is_network_order() -> None:
    image = Image.new("RGBA", (2, 1))
    image.putpixel((0, 0), (1, 2, 3, 4))
    image.putpixel((1, 0), (5, 6, 7, 8))
    assert to_argb32(image) == bytes([4, 1, 2, 3, 8, 5, 6, 7])


def test_fit_square_keeps_aspect_and_centers() -> None:
    wide = Image.new("RGBA", (40, 20), (255, 0, 0, 255))
    fitted = fit_square(wide, 16)
    assert fitted.size == (16, 16)
    assert fitted.getpixel((8, 0)) == (0, 0, 0, 0)
    assert fitted.getpixel((8, 8)) == (255, 0, 0, 255)
    assert fitted.getpixel((8, 15)) == (0, 0, 0, 0)


def test_fit_square_same_size_copies() -> None:
    image = Image.new("RGBA", (16, 16), (1, 2, 3, 4))
    fitted = fit_square(image, 16)
    assert fitted is not image
    assert fitted.tobytes() == image.tobytes()


def test_bgra_and_mask() -> None:
    # 18 px wide: 3 packed bytes per row, padded to 4
    image = Image.new("RGBA", (18, 2), (10, 20, 30, 255))
    image.putpixel((0, 0), (0, 0, 0, 0))
    image.putpixel((17, 1), (1, 2, 3, 0))
    image.putpixel((1, 0), (40, 50, 60, 1))
    bgra, mask = to_bgra_and_mask(image)
    assert bgra[:8] == bytes([0, 0, 0, 0, 60, 50, 40, 1])
    assert len(bgra) == 18 * 2 * 4
    assert mask == bytes([0b1000_0000, 0, 0, 0, 0, 0, 0b0100_0000, 0])


def test_png_roundtrip() -> None:
    image = Image.new("RGBA", (3, 3), (9, 8, 7, 6))
    with Image.open(io.BytesIO(to_png(image))) as decoded:
        assert decoded.convert("RGBA").tobytes() == image.tobytes()
