"""A tray icon to try traykit by hand: `uv run python examples/demo.py`.

Left click changes the icon's color. The menu also adds a counter item, and
Quit stops the program.
"""

import asyncio
import itertools
import logging

from PIL import Image, ImageDraw

import traykit

COLORS = itertools.cycle(["#e74c3c", "#2ecc71", "#3498db", "#f1c40f"])


def circle(color: str) -> Image.Image:
    image = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    ImageDraw.Draw(image).ellipse((16, 16, 240, 240), fill=color)
    return image


async def main() -> None:
    quit_event = asyncio.Event()
    clicks = 0

    def recolor() -> None:
        color = next(COLORS)
        tray.icon = circle(color)
        tray.title = f"traykit demo ({color})"

    def count() -> None:
        nonlocal clicks
        clicks += 1
        tray.menu = menu()

    async def quit_demo() -> None:
        quit_event.set()

    def menu() -> list[traykit.MenuItem]:
        return [
            traykit.MenuItem("Change color", recolor, default=True),
            traykit.MenuItem(f"Clicked {clicks} times", count),
            traykit.MenuItem("Disabled item", count, enabled=False),
            traykit.MenuItem("Quit", quit_demo),
        ]

    tray = traykit.Tray(
        "traykit-demo", circle(next(COLORS)), title="traykit demo", menu=menu()
    )
    async with tray:
        await quit_event.wait()


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    asyncio.run(main())
