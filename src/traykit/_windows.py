"""Shell_NotifyIconW through ctypes, the backend for Windows.

`start()` starts a traykit thread. It is a daemon thread, so a program that
exits without calling `stop()` doesn't hang on its message loop. The thread
registers a window class, creates a hidden top-level window and runs a
`GetMessageW` loop. It is not a message-only window, because those don't
receive broadcast messages, and Explorer broadcasts `TaskbarCreated` when it
restarts. The window is never shown, so it has no taskbar button.

The icon is identified by window handle and `uID`, not by GUID. Windows binds
a GUID icon to the executable's path, and `python.exe` differs per virtual
environment.

The thread adds the icon with `NIM_ADD`, then calls `NIM_SETVERSION` with
`NOTIFYICON_VERSION_4`. `NIN_SELECT` and `NIN_KEYSELECT` run the default item,
or open the menu when there is none. `WM_CONTEXTMENU` opens the menu.

The menu is a `CreatePopupMenu` built from the menu when it opens. Disabled
items get `MF_GRAYED`, and the default item gets `SetMenuDefaultItem`, which
Windows draws in bold. Labels double their ampersands, since Windows reads a
single one as an access key marker. The thread calls `SetForegroundWindow`
before `TrackPopupMenuEx` and posts `WM_NULL` after it. Without them, the menu
stays open when the user clicks elsewhere. The chosen item goes to the tray's
event loop through `call_soon_threadsafe`.

The `HICON` comes from `CreateIcon` with 32-bit BGRA pixels and an AND mask,
at `SM_CXSMICON` for the window's DPI. `CreateIcon` takes the bytes in one
call, so there is no DIB section or mask bitmap to create and delete. The
thread sets its own DPI awareness to per-monitor v2 with
`SetThreadDpiAwarenessContext` and leaves the process's setting to the caller.
The old icon is destroyed after `NIM_MODIFY`.

The tooltip is `szTip` with `NIF_SHOWTIP`, cut to 127 UTF-16 code units
without splitting a surrogate pair. An emoji counts as two.

A change of the icon or the title from any thread posts a private `WM_APP`
message to the window, which reads the new value from the tray. A change of
the menu needs no message, because the menu is built when it opens.

On `TaskbarCreated`, the thread adds the icon again with the same `NIM_ADD`
and `NIM_SETVERSION` calls as at start. The new Explorer doesn't know the old
icon's version. The window allows that message through UIPI, so an elevated
program gets it too. If `NIM_ADD` fails at start because Explorer isn't
running, the backend logs at INFO and adds the icon on the next
`TaskbarCreated`.

`stop()` posts `WM_CLOSE`. The window procedure deletes the icon, destroys the
`HICON` and the window, and calls `PostQuitMessage`. The tray's loop awaits
the thread's end without blocking. `start()` raises `TrayUnavailable` only
when the thread cannot create its window.

Every ctypes function declares `argtypes` and `restype`, so 64-bit handles
aren't cut to a C `int`. The backend needs Windows 10 version 1607 or later,
for the per-DPI functions. Nothing here loads a Windows DLL until `start()`,
so the module imports on every platform.
"""

import asyncio
import ctypes
import functools
import itertools
import logging
import sys
import threading
from _ctypes import CFuncPtr
from collections.abc import Callable
from ctypes import POINTER, byref, sizeof, wintypes
from typing import TYPE_CHECKING

from PIL import Image

from traykit._backend import Backend, TrayState, TrayUnavailable
from traykit._image import fit_square, to_bgra_and_mask
from traykit._menu import MenuItem, default_item

if TYPE_CHECKING:
    from _ctypes import _CDataType

log = logging.getLogger(__name__)

_WM_NULL = 0x0000
_WM_DESTROY = 0x0002
_WM_CLOSE = 0x0010
_WM_CONTEXTMENU = 0x007B
_WM_USER = 0x0400
_WM_APP = 0x8000
# The icon's callback message, and the message that says the icon or the title
# changed. Its wParam is _UPDATE_ICON or _UPDATE_TITLE.
_WM_TRAY = _WM_APP + 1
_WM_UPDATE = _WM_APP + 2
_UPDATE_ICON = 1
_UPDATE_TITLE = 2

_NIN_SELECT = _WM_USER
_NIN_KEYSELECT = _WM_USER + 1
_NIM_ADD = 0
_NIM_MODIFY = 1
_NIM_DELETE = 2
_NIM_SETVERSION = 4
_NIF_MESSAGE = 0x01
_NIF_ICON = 0x02
_NIF_TIP = 0x04
_NIF_SHOWTIP = 0x80
_NOTIFYICON_VERSION_4 = 4
_ICON_ID = 1

_MF_STRING = 0x0000
_MF_GRAYED = 0x0001
_TPM_LEFTALIGN = 0x0000
_TPM_RIGHTBUTTON = 0x0002
_TPM_RIGHTALIGN = 0x0008
_TPM_NONOTIFY = 0x0080
_TPM_RETURNCMD = 0x0100
_SM_MENUDROPALIGNMENT = 40
_SM_CXSMICON = 49
_USER_DEFAULT_SCREEN_DPI = 96
_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
_MSGFLT_ALLOW = 1

_TOOLTIP_UNITS = 127

_LRESULT = wintypes.LPARAM


class _GUID(ctypes.Structure):
    _fields_ = (
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", wintypes.BYTE * 8),
    )


class _NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = (
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        # A union of uTimeout and uVersion. traykit only sets uVersion.
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", _GUID),
        ("hBalloonIcon", wintypes.HICON),
    )


class _WNDCLASSEXW(ctypes.Structure):
    _fields_ = (
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        # A WNDPROC. WINFUNCTYPE exists only on Windows, so the field takes the
        # callback's address.
        ("lpfnWndProc", ctypes.c_void_p),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    )


def cut_tooltip(title: str) -> str:
    """`title` cut to 127 UTF-16 code units, without splitting a surrogate pair.

    `szTip` holds 128 code units with the terminating NUL.
    """
    units = 0
    for index, char in enumerate(title):
        units += 2 if ord(char) > 0xFFFF else 1
        if units > _TOOLTIP_UNITS:
            return title[:index]
    return title


def menu_label(label: str) -> str:
    """`label` with its ampersands doubled, so Windows shows them as written."""
    return label.replace("&", "&&")


def split_notification(wparam: int, lparam: int) -> tuple[int, int, int]:
    """The event and the anchor point of a `NOTIFYICON_VERSION_4` callback.

    Returns:
        The event in the low word of `lparam`, and the x and y screen
        coordinates in the low and high words of `wparam`, which are signed.
    """

    def signed(word: int) -> int:
        return word - 0x10000 if word & 0x8000 else word

    return lparam & 0xFFFF, signed(wparam & 0xFFFF), signed((wparam >> 16) & 0xFFFF)


def load_dll(name: str) -> ctypes.CDLL:
    """Load a Windows DLL that keeps the last error for `last_error()`."""
    if sys.platform != "win32":
        raise OSError(f"{name}.dll exists only on Windows")
    return ctypes.WinDLL(name, use_last_error=True)


def declare(
    dll: ctypes.CDLL,
    name: str,
    restype: "type[_CDataType] | None",
    *argtypes: "type[_CDataType]",
) -> CFuncPtr:
    """A function of `dll` with its argument and result types set.

    Calling it returns `Any`, as every ctypes function does.
    """
    function = dll[name]
    function.restype = restype
    function.argtypes = argtypes
    return function


def last_error() -> OSError:
    """The error that the last failed Win32 call on this thread left."""
    if sys.platform != "win32":
        return OSError("not on Windows")
    return ctypes.WinError(ctypes.get_last_error())


def _wndproc_type() -> type[CFuncPtr]:
    if sys.platform != "win32":
        raise OSError("window procedures exist only on Windows")
    return ctypes.WINFUNCTYPE(
        _LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
    )


class _Win32:
    """The Win32 functions the backend calls."""

    def __init__(self) -> None:
        self.WNDPROC = _wndproc_type()

        user32 = load_dll("user32")
        hwnd, uint, wparam, lparam = (
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        )
        bool_ = wintypes.BOOL
        self.RegisterClassExW = declare(
            user32, "RegisterClassExW", wintypes.ATOM, POINTER(_WNDCLASSEXW)
        )
        self.UnregisterClassW = declare(
            user32, "UnregisterClassW", bool_, wintypes.LPCWSTR, wintypes.HINSTANCE
        )
        self.CreateWindowExW = declare(
            user32,
            "CreateWindowExW",
            hwnd,
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            hwnd,
            wintypes.HMENU,
            wintypes.HINSTANCE,
            wintypes.LPVOID,
        )
        self.DestroyWindow = declare(user32, "DestroyWindow", bool_, hwnd)
        self.DefWindowProcW = declare(
            user32, "DefWindowProcW", _LRESULT, hwnd, uint, wparam, lparam
        )
        self.GetMessageW = declare(
            user32, "GetMessageW", bool_, POINTER(wintypes.MSG), hwnd, uint, uint
        )
        self.DispatchMessageW = declare(
            user32, "DispatchMessageW", _LRESULT, POINTER(wintypes.MSG)
        )
        self.PostMessageW = declare(
            user32, "PostMessageW", bool_, hwnd, uint, wparam, lparam
        )
        self.PostQuitMessage = declare(user32, "PostQuitMessage", None, ctypes.c_int)
        self.RegisterWindowMessageW = declare(
            user32, "RegisterWindowMessageW", uint, wintypes.LPCWSTR
        )
        self.ChangeWindowMessageFilterEx = declare(
            user32,
            "ChangeWindowMessageFilterEx",
            bool_,
            hwnd,
            uint,
            wintypes.DWORD,
            wintypes.LPVOID,
        )
        self.CreatePopupMenu = declare(user32, "CreatePopupMenu", wintypes.HMENU)
        self.AppendMenuW = declare(
            user32,
            "AppendMenuW",
            bool_,
            wintypes.HMENU,
            uint,
            wparam,
            wintypes.LPCWSTR,
        )
        self.SetMenuDefaultItem = declare(
            user32, "SetMenuDefaultItem", bool_, wintypes.HMENU, uint, uint
        )
        # With TPM_RETURNCMD the BOOL result is the chosen command id, or 0.
        self.TrackPopupMenuEx = declare(
            user32,
            "TrackPopupMenuEx",
            bool_,
            wintypes.HMENU,
            uint,
            ctypes.c_int,
            ctypes.c_int,
            hwnd,
            wintypes.LPVOID,
        )
        self.DestroyMenu = declare(user32, "DestroyMenu", bool_, wintypes.HMENU)
        self.EndMenu = declare(user32, "EndMenu", bool_)
        self.SetForegroundWindow = declare(user32, "SetForegroundWindow", bool_, hwnd)
        self.GetSystemMetrics = declare(
            user32, "GetSystemMetrics", ctypes.c_int, ctypes.c_int
        )
        self.GetSystemMetricsForDpi = declare(
            user32, "GetSystemMetricsForDpi", ctypes.c_int, ctypes.c_int, uint
        )
        self.GetDpiForWindow = declare(user32, "GetDpiForWindow", uint, hwnd)
        self.SetThreadDpiAwarenessContext = declare(
            user32,
            "SetThreadDpiAwarenessContext",
            wintypes.HANDLE,
            wintypes.HANDLE,
        )
        self.CreateIcon = declare(
            user32,
            "CreateIcon",
            wintypes.HICON,
            wintypes.HINSTANCE,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.BYTE,
            wintypes.BYTE,
            ctypes.c_char_p,
            ctypes.c_char_p,
        )
        self.DestroyIcon = declare(user32, "DestroyIcon", bool_, wintypes.HICON)

        kernel32 = load_dll("kernel32")
        self.GetModuleHandleW = declare(
            kernel32, "GetModuleHandleW", wintypes.HMODULE, wintypes.LPCWSTR
        )

        shell32 = load_dll("shell32")
        self.Shell_NotifyIconW = declare(
            shell32,
            "Shell_NotifyIconW",
            bool_,
            wintypes.DWORD,
            POINTER(_NOTIFYICONDATAW),
        )


@functools.cache
def win32() -> _Win32:
    """The Win32 functions, loaded on first use.

    Raises:
        OSError: Not on Windows, or on a Windows older than 10 version 1607.
    """
    try:
        return _Win32()
    except AttributeError as exc:
        raise OSError(f"traykit needs Windows 10 version 1607 or later: {exc}") from exc


_class_numbers = itertools.count(1)


class WindowsBackend(Backend):
    """A notification area icon run by a traykit thread with a hidden window."""

    def __init__(self, state: TrayState, activate: Callable[[MenuItem], None]):
        super().__init__(state, activate)
        # _hwnd is the window that other threads post to. It is 0 before the
        # window exists and from the moment it starts to close, so a post never
        # reaches a destroyed window's handle, which Windows may reuse.
        self._lock = threading.Lock()
        self._hwnd = 0
        self._closing = False
        # The _WM_UPDATE kinds posted and not handled yet. One of each is
        # enough, since the thread reads the latest value, and it keeps rapid
        # changes from filling the thread's message queue.
        self._pending: set[int] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._started: asyncio.Future[None] | None = None
        self._finished: asyncio.Future[None] | None = None
        # Owned by the traykit thread.
        self._window = 0
        self._hinstance = 0
        self._hicon = 0
        self._added = False
        self._in_menu = False
        self._close_after_menu = False
        self._start_reported = False
        self._taskbar_created = 0
        self._wndproc: CFuncPtr | None = None

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        self._loop = loop
        self._started = loop.create_future()
        self._finished = loop.create_future()
        self._thread = threading.Thread(target=self._run, name="traykit", daemon=True)
        self._thread.start()
        try:
            await asyncio.shield(self._started)
        except BaseException:
            await self.stop()
            raise

    async def stop(self) -> None:
        with self._lock:
            self._closing = True
        finished = self._finished
        try:
            # PostMessageW fails while the thread's queue is full, so try
            # again until the thread takes the request or ends.
            while not self._request_close():
                assert finished is not None
                if finished.done():
                    break
                await asyncio.wait({finished}, timeout=0.05)
            if finished is not None:
                await asyncio.shield(finished)
        except asyncio.CancelledError:
            # The loop is shutting down and won't wait for the thread. It is a
            # daemon thread, and closes the window once it takes the request.
            self._request_close()
            raise
        if self._thread is not None:
            self._thread.join()

    def _request_close(self) -> bool:
        """Post `WM_CLOSE` to the window, if it is open. False when that failed."""
        with self._lock:
            return not self._hwnd or self._post(self._hwnd, _WM_CLOSE, 0)

    def update_icon(self) -> None:
        self._post_update(_UPDATE_ICON)

    def update_title(self) -> None:
        self._post_update(_UPDATE_TITLE)

    def update_menu(self) -> None:
        """Nothing to do: the menu is built from `state.menu` when it opens."""

    def _post_update(self, what: int) -> None:
        # Before the window exists, the thread reads the current state when it
        # adds the icon. After it closed, there is nothing to update.
        with self._lock:
            if self._hwnd and what not in self._pending:
                if self._post(self._hwnd, _WM_UPDATE, what):
                    self._pending.add(what)
                else:
                    log.warning("cannot tell the tray thread about a change")

    def _post(self, hwnd: int, message: int, wparam: int) -> bool:
        if win32().PostMessageW(hwnd, message, wparam, 0):
            return True
        log.debug("cannot post message %#x: %s", message, last_error())
        return False

    def _settle(
        self, future: asyncio.Future[None], exc: BaseException | None = None
    ) -> None:
        """Finish `future` on the tray's loop. Called from the traykit thread."""

        def settle() -> None:
            if future.done():
                return
            if exc is None:
                future.set_result(None)
            else:
                future.set_exception(exc)

        assert self._loop is not None
        try:
            self._loop.call_soon_threadsafe(settle)
        except RuntimeError:
            # The loop is closed, so nothing awaits the future.
            pass

    def _run(self) -> None:
        assert self._started is not None and self._finished is not None
        try:
            self._run_window()
        except Exception as exc:
            if self._start_reported:
                log.warning("the tray thread failed", exc_info=True)
            elif isinstance(exc, OSError):
                error = TrayUnavailable(f"cannot create the tray window: {exc}")
                error.__cause__ = exc
                self._settle(self._started, error)
            else:
                self._settle(self._started, exc)
        finally:
            log.debug("tray thread ended")
            self._settle(self._finished)

    def _run_window(self) -> None:
        win = win32()
        if not win.SetThreadDpiAwarenessContext(
            _DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
        ):
            log.debug("cannot make the tray thread DPI aware: %s", last_error())
        self._hinstance = win.GetModuleHandleW(None) or 0
        self._wndproc = win.WNDPROC(self._window_proc)
        class_name = f"traykit-{next(_class_numbers)}"
        window_class = _WNDCLASSEXW(
            cbSize=sizeof(_WNDCLASSEXW),
            lpfnWndProc=ctypes.cast(self._wndproc, ctypes.c_void_p),
            hInstance=self._hinstance,
            lpszClassName=class_name,
        )
        if not win.RegisterClassExW(byref(window_class)):
            raise last_error()
        try:
            window = win.CreateWindowExW(
                0,
                class_name,
                self.state.name,
                0,
                0,
                0,
                0,
                0,
                None,
                None,
                self._hinstance,
                None,
            )
            if not window:
                raise last_error()
            try:
                self._window = window
                self._open(window)
                self._message_loop()
            finally:
                self._close()
        finally:
            win.UnregisterClassW(class_name, self._hinstance)

    def _open(self, window: int) -> None:
        win = win32()
        self._taskbar_created = win.RegisterWindowMessageW("TaskbarCreated")
        if not win.ChangeWindowMessageFilterEx(
            window, self._taskbar_created, _MSGFLT_ALLOW, None
        ):
            log.debug("cannot allow TaskbarCreated through UIPI: %s", last_error())
        with self._lock:
            self._hwnd = window
            closing = self._closing
        if closing:
            # stop() came before the window existed. Closing ends the message
            # loop through PostQuitMessage, which needs no room in the queue.
            self._close()
        elif self._add_icon():
            log.debug("added the tray icon")
        else:
            log.info(
                "Explorer is not running; traykit adds the tray icon when it starts"
            )
        assert self._started is not None
        self._settle(self._started)
        self._start_reported = True

    def _message_loop(self) -> None:
        win = win32()
        message = wintypes.MSG()
        while True:
            result = win.GetMessageW(byref(message), None, 0, 0)
            if result == 0:
                return
            if result == -1:
                raise last_error()
            win.DispatchMessageW(byref(message))
            # stop() could not post WM_CLOSE while the queue was full, and a
            # failed post means messages are waiting, so this runs again soon
            with self._lock:
                closing = self._closing
            if closing and self._window:
                self._close()

    def _close(self) -> None:
        """Remove the icon and destroy the window. Does nothing the second time."""
        win = win32()
        with self._lock:
            self._hwnd = 0
        window, self._window = self._window, 0
        if self._added:
            self._added = False
            if not win.Shell_NotifyIconW(_NIM_DELETE, byref(self._data(window, 0))):
                log.debug("cannot delete the tray icon: %s", last_error())
        if self._hicon:
            win.DestroyIcon(self._hicon)
            self._hicon = 0
        if window:
            win.DestroyWindow(window)
            log.debug("removed the tray icon")

    def _window_proc(
        self, hwnd: int | None, message: int, wparam: int, lparam: int
    ) -> int:
        try:
            if message == _WM_TRAY:
                self._on_notification(wparam, lparam)
                return 0
            if message == _WM_UPDATE:
                # Before reading the value, so a change after the read posts
                # again.
                with self._lock:
                    self._pending.discard(wparam)
                if wparam == _UPDATE_ICON:
                    self._apply_icon()
                elif wparam == _UPDATE_TITLE:
                    self._apply_title()
                return 0
            if message == self._taskbar_created and message:
                self._on_taskbar_created()
                return 0
            if message == _WM_CLOSE:
                if self._in_menu:
                    # Close the menu first. _show_menu closes the window once
                    # TrackPopupMenuEx returned.
                    self._close_after_menu = True
                    win32().EndMenu()
                else:
                    self._close()
                return 0
            if message == _WM_DESTROY:
                win32().PostQuitMessage(0)
                return 0
        except Exception:
            log.warning("the tray window failed on message %#x", message, exc_info=True)
            return 0
        result: int = win32().DefWindowProcW(hwnd, message, wparam, lparam)
        return result

    def _data(self, window: int, flags: int) -> _NOTIFYICONDATAW:
        return _NOTIFYICONDATAW(
            cbSize=sizeof(_NOTIFYICONDATAW), hWnd=window, uID=_ICON_ID, uFlags=flags
        )

    def _add_icon(self) -> bool:
        """`NIM_ADD` and `NIM_SETVERSION` with the current state.

        Returns:
            False when Explorer did not take the icon.
        """
        win = win32()
        old_icon, self._hicon = self._hicon, self._create_icon(self.state.icon)
        data = self._data(self._window, _NIF_MESSAGE | _NIF_TIP | _NIF_SHOWTIP)
        data.uCallbackMessage = _WM_TRAY
        data.szTip = cut_tooltip(self.state.title)
        if self._hicon:
            data.uFlags |= _NIF_ICON
            data.hIcon = self._hicon
        added = bool(win.Shell_NotifyIconW(_NIM_ADD, byref(data)))
        if old_icon:
            win.DestroyIcon(old_icon)
        if not added:
            log.debug("NIM_ADD failed: %s", last_error())
            return False
        self._added = True
        data.uVersion = _NOTIFYICON_VERSION_4
        if not win.Shell_NotifyIconW(_NIM_SETVERSION, byref(data)):
            log.warning("cannot set the tray icon's version: %s", last_error())
        return True

    def _create_icon(self, image: Image.Image) -> int:
        """An `HICON` of `image` at the window's small icon size, or 0."""
        win = win32()
        dpi = win.GetDpiForWindow(self._window) or _USER_DEFAULT_SCREEN_DPI
        size = win.GetSystemMetricsForDpi(_SM_CXSMICON, dpi)
        bgra, mask = to_bgra_and_mask(fit_square(image, size))
        icon: int | None = win.CreateIcon(
            self._hinstance, size, size, 1, 32, mask, bgra
        )
        if not icon:
            log.warning("cannot create a %d px icon: %s", size, last_error())
            return 0
        return icon

    def _apply_icon(self) -> None:
        win = win32()
        image = self.state.icon
        icon = self._create_icon(image)
        if not icon:
            return
        old_icon, self._hicon = self._hicon, icon
        log.debug("icon changed to a %dx%d image", image.width, image.height)
        if self._added:
            data = self._data(self._window, _NIF_ICON)
            data.hIcon = icon
            if not win.Shell_NotifyIconW(_NIM_MODIFY, byref(data)):
                # Explorer is gone. TaskbarCreated adds the icon again.
                log.debug("NIM_MODIFY failed: %s", last_error())
        if old_icon:
            win.DestroyIcon(old_icon)

    def _apply_title(self) -> None:
        title = self.state.title
        log.debug("title changed to %r", title)
        if not self._added:
            return
        data = self._data(self._window, _NIF_TIP | _NIF_SHOWTIP)
        data.szTip = cut_tooltip(title)
        if not win32().Shell_NotifyIconW(_NIM_MODIFY, byref(data)):
            log.debug("NIM_MODIFY failed: %s", last_error())

    def _on_taskbar_created(self) -> None:
        log.debug("TaskbarCreated, adding the tray icon again")
        if self._added:
            # Windows also sends TaskbarCreated when the taskbar only changed,
            # with the icon still there.
            self._added = False
            win32().Shell_NotifyIconW(_NIM_DELETE, byref(self._data(self._window, 0)))
        if self._add_icon():
            log.debug("added the tray icon")
        else:
            log.info(
                "Explorer did not take the tray icon; traykit adds it when "
                "Explorer starts again"
            )

    def _on_notification(self, wparam: int, lparam: int) -> None:
        event, x, y = split_notification(wparam, lparam)
        if event in (_NIN_SELECT, _NIN_KEYSELECT):
            menu = self.state.menu
            item = default_item(menu)
            if item is None:
                self._show_menu(menu, x, y)
            else:
                self._activate_soon(item)
        elif event == _WM_CONTEXTMENU:
            self._show_menu(self.state.menu, x, y)

    def _show_menu(self, items: tuple[MenuItem, ...], x: int, y: int) -> None:
        if not items or self._in_menu:
            return
        win = win32()
        menu = win.CreatePopupMenu()
        if not menu:
            log.warning("cannot create the tray menu: %s", last_error())
            return
        try:
            for command, item in enumerate(items, 1):
                flags = _MF_STRING if item.enabled else _MF_STRING | _MF_GRAYED
                win.AppendMenuW(menu, flags, command, menu_label(item.label))
                if item.default:
                    win.SetMenuDefaultItem(menu, command, 0)
            win.SetForegroundWindow(self._window)
            if win.GetSystemMetrics(_SM_MENUDROPALIGNMENT):
                align = _TPM_RIGHTALIGN
            else:
                align = _TPM_LEFTALIGN
            flags = align | _TPM_RIGHTBUTTON | _TPM_NONOTIFY | _TPM_RETURNCMD
            log.debug("opening the tray menu")
            self._in_menu = True
            try:
                command = win.TrackPopupMenuEx(menu, flags, x, y, self._window, None)
            finally:
                self._in_menu = False
            win.PostMessageW(self._window, _WM_NULL, 0, 0)
        finally:
            win.DestroyMenu(menu)
        if self._close_after_menu:
            # stop() came while the menu was open
            self._close()
            return
        if 0 < command <= len(items):
            self._activate_soon(items[command - 1])

    def _activate_soon(self, item: MenuItem) -> None:
        assert self._loop is not None
        try:
            self._loop.call_soon_threadsafe(self.activate, item)
        except RuntimeError:
            log.debug("the tray's event loop is closed, dropping %r", item.label)
