import asyncio
import inspect
import logging
import sys
from collections.abc import Iterable
from types import TracebackType
from typing import Self

from PIL import Image

from traykit._backend import Backend
from traykit._image import to_rgba
from traykit._menu import MenuItem, check_menu

log = logging.getLogger(__name__)


def _backend_class() -> type[Backend]:
    if sys.platform == "win32":
        from traykit._windows import WindowsBackend

        return WindowsBackend
    if sys.platform == "darwin":
        from traykit._macos import MacBackend

        return MacBackend
    from traykit._linux import SniBackend

    return SniBackend


class Tray:
    """A tray icon with a title and a menu.

    Args:
        name: A stable application id.
        icon: Any Pillow image that isn't empty. traykit keeps an RGBA copy. A
            large image such as 256 px is fine; the platform scales it to the
            icon size.
        title: The title and the tooltip. Defaults to `name`.
        menu: The menu items, at most one of them the default.

    Call `start()` and `stop()` from a running asyncio event loop, or use the
    tray as an async context manager. Set `icon`, `title` and `menu` from any
    thread, before or while the tray runs.
    """

    def __init__(
        self,
        name: str,
        icon: Image.Image,
        *,
        title: str | None = None,
        menu: Iterable[MenuItem] = (),
    ) -> None:
        self._name = name
        self._icon = to_rgba(icon)
        self._title = name if title is None else title
        self._menu = check_menu(menu)
        self._backend: Backend | None = None
        self._lock = asyncio.Lock()
        self._started = False
        self._stopping: asyncio.Future[None] | None = None
        self._tasks: set[asyncio.Future[object]] = set()

    @property
    def name(self) -> str:
        """The application id given to the constructor."""
        return self._name

    @property
    def icon(self) -> Image.Image:
        """A copy of the icon, in RGBA."""
        return self._icon.copy()

    @icon.setter
    def icon(self, image: Image.Image) -> None:
        self._icon = to_rgba(image)
        backend = self._backend
        if backend is not None:
            backend.update_icon()

    @property
    def title(self) -> str:
        """The title and the tooltip."""
        return self._title

    @title.setter
    def title(self, title: str) -> None:
        self._title = title
        backend = self._backend
        if backend is not None:
            backend.update_title()

    @property
    def menu(self) -> tuple[MenuItem, ...]:
        """The menu items. Set a new list to change them."""
        return self._menu

    @menu.setter
    def menu(self, items: Iterable[MenuItem]) -> None:
        self._menu = check_menu(items)
        backend = self._backend
        if backend is not None:
            backend.update_menu()

    async def start(self) -> None:
        """Show the icon.

        A tray starts once. `start()` can be called again after it raised.

        Raises:
            TrayUnavailable: The machine cannot show a tray at all.
            RuntimeError: The tray was already started.
        """
        async with self._lock:
            if self._started:
                raise RuntimeError("a tray starts once; create a new one")
            backend = _backend_class()(self, self._activate)
            # Assigned before start() so that changes made while it runs reach
            # the backend.
            self._backend = backend
            try:
                await backend.start()
            except BaseException:
                self._backend = None
                raise
            self._started = True

    async def stop(self) -> None:
        """Remove the icon. Does nothing on a tray that is not running.

        Cancelling `stop()` doesn't cancel the cleanup. It finishes on the
        tray's loop, and a later `stop()` waits for it.
        """
        async with self._lock:
            backend = self._backend
            if backend is not None:
                self._backend = None
                self._stopping = asyncio.ensure_future(backend.stop())
        if self._stopping is not None:
            await asyncio.shield(self._stopping)

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.stop()

    def _activate(self, item: MenuItem) -> None:
        """Run an item's action on the tray's loop, and log what it raises."""
        if not item.enabled:
            return
        try:
            result = item.action()
        except Exception:
            log.exception("the action of menu item %r failed", item.label)
            return
        if inspect.isawaitable(result):
            task = asyncio.ensure_future(result)
            self._tasks.add(task)
            task.add_done_callback(lambda task: self._task_done(item, task))

    def _task_done(self, item: MenuItem, task: asyncio.Future[object]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (exc := task.exception()) is not None:
            log.error("the action of menu item %r failed", item.label, exc_info=exc)
