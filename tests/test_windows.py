import asyncio
import ctypes
import logging
import sys
import threading
from collections.abc import Callable
from ctypes import wintypes

import pytest
from PIL import Image

import traykit
from traykit import _windows
from traykit._windows import (
    _NIN_KEYSELECT,
    _NIN_SELECT,
    _NOTIFYICONDATAW,
    _WM_CONTEXTMENU,
    _WM_TRAY,
    WindowsBackend,
    cut_tooltip,
    declare,
    load_dll,
    menu_label,
    split_notification,
)

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="needs Windows")

_ICON_ID = _windows._ICON_ID
_WM_KEYDOWN = 0x0100
_VK_RETURN = 0x0D
_VK_DOWN = 0x28


def test_short_tooltip_is_unchanged() -> None:
    assert cut_tooltip("") == ""
    assert cut_tooltip("x" * 127) == "x" * 127


def test_tooltip_is_cut_to_127_units() -> None:
    assert cut_tooltip("x" * 200) == "x" * 127


def test_tooltip_counts_an_emoji_as_two_units() -> None:
    assert cut_tooltip("\N{GRINNING FACE}" * 63 + "x") == "\N{GRINNING FACE}" * 63 + "x"
    assert cut_tooltip("\N{GRINNING FACE}" * 64) == "\N{GRINNING FACE}" * 63


def test_tooltip_does_not_split_a_surrogate_pair() -> None:
    title = "x" * 126 + "\N{GRINNING FACE}"
    assert cut_tooltip(title) == "x" * 126
    assert len(cut_tooltip(title).encode("utf-16-le")) == 126 * 2


def test_menu_label_doubles_ampersands() -> None:
    assert menu_label("Save & quit") == "Save && quit"
    assert menu_label("plain") == "plain"


def test_split_notification() -> None:
    assert split_notification(0x0020_0010, (_ICON_ID << 16) | _NIN_SELECT) == (
        _NIN_SELECT,
        0x10,
        0x20,
    )
    # A monitor left of or above the primary one has negative coordinates.
    assert split_notification(0xFFFE_FFFF, _WM_CONTEXTMENU) == (_WM_CONTEXTMENU, -1, -2)


def test_import_and_updates_need_no_windows_dll() -> None:
    tray = traykit.Tray("app", Image.new("RGBA", (4, 4)))
    backend = WindowsBackend(tray, lambda item: None)
    backend.update_icon()
    backend.update_title()
    backend.update_menu()


def make_wparam(x: int, y: int) -> int:
    return (y & 0xFFFF) << 16 | (x & 0xFFFF)


class User32:
    """What the tests call on the tray window from outside its thread."""

    def __init__(self) -> None:
        user32 = load_dll("user32")
        self.post = declare(
            user32,
            "PostMessageW",
            wintypes.BOOL,
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        )
        self.is_window = declare(user32, "IsWindow", wintypes.BOOL, wintypes.HWND)
        self.find_window = declare(
            user32,
            "FindWindowExW",
            wintypes.HWND,
            wintypes.HWND,
            wintypes.HWND,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
        )
        self.window_thread = declare(
            user32,
            "GetWindowThreadProcessId",
            wintypes.DWORD,
            wintypes.HWND,
            wintypes.LPVOID,
        )

    def click(self, hwnd: int, event: int) -> None:
        assert self.post(hwnd, _WM_TRAY, make_wparam(10, 20), _ICON_ID << 16 | event)

    def menu_window(self, thread_id: int) -> int:
        """The popup menu window that `thread_id` shows, or 0."""
        window = None
        while True:
            window = self.find_window(None, window, "#32768", None)
            if not window:
                return 0
            if self.window_thread(window, None) == thread_id:
                result: int = window
                return result

    async def choose(self, thread_id: int, downs: int) -> bool:
        """Press Down `downs` times and Enter in the menu `thread_id` shows.

        Returns:
            False when no menu showed up within five seconds.
        """
        for _ in range(100):
            window = self.menu_window(thread_id)
            if window:
                break
            await asyncio.sleep(0.05)
        else:
            return False
        for _ in range(downs):
            assert self.post(window, _WM_KEYDOWN, _VK_DOWN, 0)
        assert self.post(window, _WM_KEYDOWN, _VK_RETURN, 0)
        return True


class Recorder:
    """Menu actions that record which ran, and on which thread."""

    def __init__(self) -> None:
        self.ran: list[tuple[str, int]] = []
        self.event = asyncio.Event()

    def action(self, name: str) -> Callable[[], None]:
        def run() -> None:
            self.ran.append((name, threading.get_ident()))
            self.event.set()

        return run

    async def next(self) -> str:
        await asyncio.wait_for(self.event.wait(), 5)
        self.event.clear()
        name, thread = self.ran[-1]
        assert thread == threading.get_ident(), "action ran off the tray's loop"
        return name


def backend_of(tray: traykit.Tray) -> WindowsBackend:
    backend = tray._backend
    assert isinstance(backend, WindowsBackend)
    return backend


def problems(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


@windows_only
def test_notifyicondata_size() -> None:
    assert ctypes.sizeof(_NOTIFYICONDATAW) == (976 if sys.maxsize > 2**32 else 956)


@windows_only
async def test_tray_on_windows(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="traykit")
    user32 = User32()
    recorder = Recorder()
    tray = traykit.Tray(
        "traykit-test",
        Image.new("RGBA", (256, 256), "red"),
        title="traykit test",
        menu=[
            traykit.MenuItem("Open", recorder.action("open"), default=True),
            traykit.MenuItem("Off", recorder.action("off"), enabled=False),
        ],
    )
    async with tray:
        backend = backend_of(tray)
        hwnd = backend._hwnd
        assert hwnd and user32.is_window(hwnd)
        if not backend._added:
            pytest.skip("Explorer did not take the icon on this machine")

        user32.click(hwnd, _NIN_SELECT)
        assert await recorder.next() == "open"
        user32.click(hwnd, _NIN_KEYSELECT)
        assert await recorder.next() == "open"

        tray.icon = Image.new("RGBA", (256, 256), "blue")
        tray.title = "\N{GRINNING FACE}" * 100

        def change_from_another_thread() -> None:
            tray.icon = Image.new("RGBA", (16, 16), "green")
            tray.title = "changed"
            tray.menu = [
                traykit.MenuItem("Other", recorder.action("other"), default=True)
            ]

        await asyncio.to_thread(change_from_another_thread)
        # Posted messages arrive in order, so the click also waits for the
        # changes before it.
        user32.click(hwnd, _NIN_SELECT)
        assert await recorder.next() == "other"
        assert backend._hicon
        messages = [r.getMessage() for r in caplog.records]
        # A change while the previous one is still queued shares its message,
        # and the thread applies the latest value.
        icons = [m for m in messages if m.startswith("icon changed")]
        titles = [m for m in messages if m.startswith("title changed")]
        assert 1 <= len(icons) <= 2 and icons[-1] == "icon changed to a 16x16 image"
        assert 1 <= len(titles) <= 2 and titles[-1] == "title changed to 'changed'"

        assert user32.post(hwnd, backend._taskbar_created, 0, 0)
        user32.click(hwnd, _NIN_SELECT)
        assert await recorder.next() == "other"
        assert backend._added
        assert "TaskbarCreated, adding the tray icon again" in [
            r.getMessage() for r in caplog.records
        ]

    assert backend._thread is not None and not backend._thread.is_alive()
    assert not user32.is_window(hwnd)
    assert problems(caplog) == []


@windows_only
async def test_many_changes_do_not_fill_the_queue(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Windows refuses a post once a thread has 10,000 queued messages
    caplog.set_level(logging.DEBUG, logger="traykit")
    tray = traykit.Tray("traykit-test", Image.new("RGBA", (32, 32), "red"))
    await tray.start()
    backend = backend_of(tray)

    def flood() -> None:
        for n in range(20_000):
            tray.title = f"title {n}"
            tray.icon = Image.new("RGBA", (1, 1), "blue")

    await asyncio.to_thread(flood)
    assert len(backend._pending) <= 2
    tray.title = "last"

    def last_title() -> str:
        titles = [m for m in caplog.messages if m.startswith("title changed")]
        return titles[-1] if titles else ""

    async with asyncio.timeout(10):
        while last_title() != "title changed to 'last'":
            await asyncio.sleep(0.01)
    await asyncio.wait_for(tray.stop(), 30)
    assert backend._thread is not None and not backend._thread.is_alive()
    assert problems(caplog) == []


@windows_only
async def test_thread_closes_when_stop_could_not_post() -> None:
    user32 = User32()
    tray = traykit.Tray("traykit-test", Image.new("RGBA", (32, 32), "red"))
    await tray.start()
    backend = backend_of(tray)
    hwnd = backend._hwnd
    thread = backend._thread
    assert thread is not None
    # as if a cancelled stop() found the queue full: _closing is set, and no
    # WM_CLOSE was posted. Any later message wakes the loop.
    with backend._lock:
        backend._closing = True
    assert user32.post(hwnd, 0, 0, 0)
    await asyncio.wait_for(asyncio.to_thread(thread.join), 10)
    assert not user32.is_window(hwnd)
    await asyncio.wait_for(tray.stop(), 10)


@windows_only
async def test_menu_on_windows(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="traykit")
    user32 = User32()
    recorder = Recorder()
    tray = traykit.Tray(
        "traykit-test",
        Image.new("RGBA", (32, 32), "red"),
        menu=[
            traykit.MenuItem("First", recorder.action("first")),
            traykit.MenuItem("Second & last", recorder.action("second")),
        ],
    )
    async with tray:
        backend = backend_of(tray)
        assert backend._thread is not None
        thread_id = backend._thread.native_id
        assert thread_id is not None

        # Left click without a default item opens the menu.
        user32.click(backend._hwnd, _NIN_SELECT)
        if not await user32.choose(thread_id, 2):
            pytest.skip("no popup menu appeared on this machine")
        assert await recorder.next() == "second"

        user32.click(backend._hwnd, _WM_CONTEXTMENU)
        assert await user32.choose(thread_id, 1)
        assert await recorder.next() == "first"

        # stop() while the menu is open closes it.
        user32.click(backend._hwnd, _WM_CONTEXTMENU)
        for _ in range(100):
            if user32.menu_window(thread_id):
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("the menu did not open again")

    assert not backend._thread.is_alive()
    assert recorder.ran[2:] == []
    assert problems(caplog) == []


@windows_only
async def test_two_trays_and_updates_while_starting(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="traykit")
    trays = [
        traykit.Tray(f"traykit-test-{n}", Image.new("RGBA", (16, 16)), title=str(n))
        for n in range(2)
    ]
    done = threading.Event()

    def churn() -> None:
        count = 0
        while not done.is_set():
            for tray in trays:
                tray.title = f"title {count}"
                tray.icon = Image.new("RGBA", (16, 16), (count % 256, 0, 0, 255))
            count += 1

    churner = threading.Thread(target=churn)
    churner.start()
    try:
        for _ in range(3):
            await asyncio.gather(*(tray.start() for tray in trays))
            backends = [backend_of(tray) for tray in trays]
            assert len({backend._hwnd for backend in backends}) == 2
            await asyncio.gather(*(tray.stop() for tray in trays))
            trays = [
                traykit.Tray(f"traykit-test-{n}", Image.new("RGBA", (16, 16)))
                for n in range(2)
            ]
    finally:
        done.set()
        churner.join()
    assert problems(caplog) == []


@windows_only
async def test_cancelled_start_cleans_up(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="traykit")
    tray = traykit.Tray("traykit-test", Image.new("RGBA", (16, 16)))
    task = asyncio.create_task(tray.start())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # Cancelled before the backend existed or while it started; either way no
    # thread is left and the tray can start again.
    assert not [t for t in threading.enumerate() if t.name == "traykit"]
    async with tray:
        assert backend_of(tray)._hwnd
    assert problems(caplog) == []
