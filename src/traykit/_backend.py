from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Protocol

from PIL import Image

from traykit._menu import MenuItem


class TrayUnavailable(Exception):
    """The machine cannot show a tray icon at all.

    Raised by `Tray.start()`. A program that treats the tray as optional
    catches it and runs without one.
    """


class TrayState(Protocol):
    """What a backend reads from the tray. Each read returns a fresh snapshot."""

    @property
    def name(self) -> str: ...

    @property
    def icon(self) -> Image.Image: ...

    @property
    def title(self) -> str: ...

    @property
    def menu(self) -> tuple[MenuItem, ...]: ...


class Backend(ABC):
    """One platform's tray icon.

    `Tray` creates a backend for each `start()` and calls `start()` and
    `stop()` on the tray's event loop. It assigns the backend before it awaits
    `start()`, so the `update_*` methods can arrive from any thread at any time
    between construction and the end of `stop()`, including while `start()`
    runs and after `stop()` began. Each one only says that a value changed: the
    backend reads the current value from `state` when it applies the change.

    `activate(item)` runs an item's action. Call it on the tray's event loop.
    It ignores disabled items, and logs what the action raises.
    """

    def __init__(self, state: TrayState, activate: Callable[[MenuItem], None]):
        self.state = state
        self.activate = activate

    @abstractmethod
    async def start(self) -> None:
        """Show the icon. Clean up and raise `TrayUnavailable` when it can't."""

    @abstractmethod
    async def stop(self) -> None:
        """Remove the icon and release everything `start()` took."""

    @abstractmethod
    def update_icon(self) -> None:
        """`state.icon` changed. Called from any thread."""

    @abstractmethod
    def update_title(self) -> None:
        """`state.title` changed. Called from any thread."""

    @abstractmethod
    def update_menu(self) -> None:
        """`state.menu` changed. Called from any thread."""
