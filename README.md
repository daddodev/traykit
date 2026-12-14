# traykit

A system tray icon for asyncio programs on Linux, Windows and macOS. MIT
licensed.

Status: design. Nothing below is implemented yet. Once the code exists, the
backend details move into module docstrings, and this README keeps the API,
the threading model and what each platform needs.

## API

```python
import asyncio

from PIL import Image

import traykit


def open_window() -> None: ...


async def quit_app() -> None: ...


async def main() -> None:
    tray = traykit.Tray(
        "myapp",
        Image.open("icon.png"),
        title="My app",
        menu=[
            traykit.MenuItem("Open", open_window, default=True),
            traykit.MenuItem("Quit", quit_app),
        ],
    )
    async with tray:
        ...
        tray.icon = Image.open("icon-busy.png")
        tray.title = "My app (busy)"


asyncio.run(main())
```

- `Tray(name, icon, *, title=None, menu=())`. `name` is a stable application
  id. `title` is the title and the tooltip, and defaults to `name`. `icon` is
  any Pillow image, converted to RGBA. A large image such as 256 px is fine.
  On Windows traykit scales it to the icon size. On Linux the tray host scales
  it, and on macOS AppKit does.
- `await tray.start()` and `await tray.stop()`, or `async with tray`. `stop()`
  does nothing on a tray that is not running. A tray starts once; create a new
  one to show it again.
- `tray.icon`, `tray.title` and `tray.menu` are read-write properties. Setting
  one before `start()` changes what the tray starts with. Setting one while it
  runs updates the icon in the host.
- `MenuItem(label, action, *, enabled=True, default=False)` is a frozen
  dataclass. `action` is a function or an async function that takes no
  arguments. To enable or disable an item, set `tray.menu` to a new list. A
  menu with more than one default item raises `ValueError`.
- Left click runs the default item's action if the item is enabled. Without a
  default item, left click opens the menu where the host allows it. Right click
  opens the menu.
- `start()` raises `TrayUnavailable` when the machine cannot show a tray at
  all. On Linux that means traykit can't connect to the D-Bus session bus. On
  macOS it means the helper process exits before it is ready. Windows has no
  such case, because traykit waits for Explorer. A program that treats the
  tray as optional catches the exception and runs without one. A missing tray
  host is not an error; see the Linux backend.
- traykit logs to the `traykit` logger and adds no handlers. Routine events go
  to DEBUG, waiting for a tray host to INFO, and WARNING is kept for failures
  traykit does not recover from by itself.

Out of scope: separators, submenus, checkable items, item icons,
notifications, attention state, scroll events and a blocking `run()` for
programs without asyncio. Those programs can call `asyncio.run`.

## Threading model

- Call `start()` and `stop()` from a running asyncio event loop. That loop is
  the tray's loop.
- Set `icon`, `title` and `menu` from any thread. The setter stores an
  immutable snapshot: an RGBA copy of the image, the string, or a tuple of the
  menu items. Assigning one attribute is atomic, so traykit needs no lock.
  While the tray runs, the setter then notifies the backend with
  `call_soon_threadsafe` on Linux and macOS, or with a posted `WM_APP` message
  on Windows.
- Actions run on the tray's loop thread on every backend, so they must not
  block. When an action returns an awaitable, as an async function does,
  traykit runs it as a task on that loop and keeps a reference to the task
  until it finishes. traykit logs an exception from an action or its task and
  keeps the tray running.

| Backend | Runs on | Threads it adds to the caller's process |
| ------- | ------- | --------------------------------------- |
| Linux | the tray's loop | none |
| Windows | a traykit thread with a Win32 message loop | one |
| macOS | a helper process, which the tray's loop talks to over pipes | one, asyncio's `waitpid` thread for the helper |

## Backends

traykit picks the backend from `sys.platform`. `win32` and `darwin` get their
own backends. Every other platform gets StatusNotifierItem, which also covers
BSD desktops with a session bus.

### Linux: StatusNotifierItem over D-Bus

The D-Bus library is dbus-fast (MIT). It runs on the caller's asyncio loop,
exports objects with introspection, the Properties interface and signals, and
ships type hints. Its `Annotated` D-Bus signatures pass strict mypy. jeepney
(MIT) is smaller, a 49 kB pure-Python wheel against dbus-fast's 0.9 MB with
optional compiled code, but it has no type hints, and traykit would have to
write method dispatch, introspection XML and the Properties interface itself.
dbus-fast 5 needs Python 3.11, as do Pillow 13 and PyObjC 13, so 3.11 is
traykit's floor.

- Each tray opens its own session bus connection and takes the name
  `org.kde.StatusNotifierItem-<pid>-<n>`. It exports `org.kde.StatusNotifierItem`
  at `/StatusNotifierItem` and `com.canonical.dbusmenu` at `/MenuBar`, then
  calls `RegisterStatusNotifierItem` on `org.kde.StatusNotifierWatcher`. Hosts
  use the `org.kde` names, not the `org.freedesktop` ones in the spec draft.
- traykit watches `NameOwnerChanged` for `org.kde.StatusNotifierWatcher` and
  registers again whenever the watcher gets a new owner. That covers a bar that
  restarts, and a bar that starts after the program, as when a systemd user
  service starts before the compositor's bar. With no watcher at start,
  `start()` returns, logs once at INFO, and the icon appears when a watcher
  does.
- `IconPixmap` carries one ARGB32 pixmap in network byte order, at the image's
  own size, and the host scales it. Smaller copies would go unused on waybar,
  which keeps only the largest pixmap it gets and shrinks it with gdk-pixbuf's
  bilinear filter. That filter averages over the area when it shrinks. Setting
  `icon` emits `NewIcon`.
- `Title` and the `ToolTip` title both carry `title`. Setting it emits
  `NewTitle` and `NewToolTip`.
- `ItemIsMenu` is false when the menu has a default item, so hosts call
  `Activate` on left click, and true otherwise, so they open the menu.
  `Activate` runs the default item. `SecondaryActivate`, `Scroll` and
  `ContextMenu` do nothing.
- The menu is dbusmenu version 3: root id 0 with one level of items that carry
  `label` and `enabled`. Each new `menu` gets fresh item ids and a new layout
  revision, announced with `LayoutUpdated`. A click from a menu that the host
  opened before the change then can't run the wrong action. `Event(id,
  "clicked")` runs the action of an enabled item.
- KDE Plasma, waybar (Hyprland, Sway), quickshell and GNOME with the
  AppIndicator extension host SNI items. Bars that only speak XEmbed (i3bar,
  polybar, dwm, awesome, tint2) show nothing. On those, run
  [snixembed](https://git.sr.ht/~steef/snixembed), which shows SNI items as
  XEmbed icons. traykit has no XEmbed backend.
- `stop()` releases the name and closes the connection. The watcher drops the
  item when the name goes away.
- `start()` raises `TrayUnavailable` when dbus-fast can't find or connect to
  the session bus. traykit doesn't check `DBUS_SESSION_BUS_ADDRESS` itself.

### Windows: Shell_NotifyIconW through ctypes

- `start()` starts a traykit thread. It is a daemon thread, so a program that
  exits without calling `stop()` doesn't hang on its message loop. The thread
  registers a window class, creates a hidden top-level window and runs a
  `GetMessageW` loop. It is not a message-only window, because those don't
  receive broadcast messages and Explorer broadcasts `TaskbarCreated` when it
  restarts. The window is never shown, so it has no taskbar button.
- The icon is identified by window handle and `uID`, not by GUID. Windows binds
  a GUID icon to the executable's path, and `python.exe` differs per virtual
  environment.
- `NIM_ADD`, then `NIM_SETVERSION` with `NOTIFYICON_VERSION_4`. `NIN_SELECT`
  and `NIN_KEYSELECT` run the default item, or open the menu when there is
  none. `WM_CONTEXTMENU` opens the menu.
- The menu is a `CreatePopupMenu` with `MF_GRAYED` on disabled items and
  `SetMenuDefaultItem` on the default, which Windows draws in bold. traykit
  calls `SetForegroundWindow` before `TrackPopupMenuEx` and posts `WM_NULL`
  after it. Without them, the menu stays open when the user clicks elsewhere.
  The chosen item goes to the tray's loop through `call_soon_threadsafe`.
- The `HICON` comes from `CreateIcon` with 32-bit BGRA pixels and an AND
  mask, at `SM_CXSMICON` for the window's DPI. `CreateIcon` takes the bytes in
  one call, so there is no DIB section or mask bitmap to create and delete.
  winit and Tauri's tray-icon build alpha icons the same way. The thread sets
  its own DPI awareness to per-monitor v2 with `SetThreadDpiAwarenessContext`
  and leaves the process's setting to the caller. traykit destroys the old
  icon after `NIM_MODIFY`.
- The tooltip is `szTip` with `NIF_SHOWTIP`, cut to 127 UTF-16 code units
  without splitting a surrogate pair. An emoji counts as two.
- A change from any thread stores the new state and posts a private `WM_APP`
  message to the window.
- On `TaskbarCreated`, traykit adds the icon again with the same `NIM_ADD` and
  `NIM_SETVERSION` calls as at start. The new Explorer doesn't know the old
  icon's version. If `NIM_ADD` fails at start because Explorer isn't running,
  traykit logs at INFO and adds the icon on the next `TaskbarCreated`.
- `stop()` posts `WM_CLOSE`. The window procedure deletes the icon, destroys
  the `HICON` and the window, and calls `PostQuitMessage`. The tray's loop
  awaits the thread's end without blocking.
- Every ctypes function declares `argtypes` and `restype`, so 64-bit handles
  aren't cut to a C `int`.

### macOS: NSStatusItem in a helper process

AppKit runs only on the main thread, under a running `NSApplication`, and
`NSApplication.run()` blocks that thread. asyncio programs keep the main
thread for their loop. uvicorn, for one, installs signal handlers there, and
Python allows `signal.signal` only on the main thread. An API that took the
main thread and moved the caller's loop to a worker thread would break those
programs. traykit runs the status item in a helper process instead.

- `start()` runs `sys.executable -m traykit._macos_helper` with
  `asyncio.create_subprocess_exec`, with pipes on stdin, stdout and stderr. The
  caller's process never imports AppKit. On macOS, asyncio watches every child
  process with a thread that blocks in `waitpid`, on each Python version
  traykit supports. That is the one thread in the table.
- The helper starts in its own process group with `process_group=0`, so Ctrl+C
  in a terminal reaches only the parent. Otherwise SIGINT would kill the
  helper, and the icon with it, while the parent is still shutting down.
- The helper's main thread runs `NSApplication` with the accessory activation
  policy, so it has no Dock icon and no menu bar of its own, and one
  `NSStatusItem`. A helper thread reads stdin and hands each message to the
  main thread.
- The protocol is one JSON object per line. The parent sends the full state
  on start and on each change: the icon as base64 PNG, the title, and the menu
  with item ids. The helper sends `ready` once the item exists and `click` with
  an item id. The helper only parses JSON, so it never runs code it receives.
- Left click runs the default item, or opens the menu when there is none.
  Right click opens the menu. The icon is drawn 18 pt high. It isn't a template
  image, because macOS draws template images in one color.
- EOF on stdin ends the helper, so it exits when the parent stops the tray or
  dies. `stop()` closes stdin, waits two seconds, then kills the helper.
- traykit reads the helper's stderr for as long as the helper runs, so a full
  pipe never blocks the helper. Each line goes to DEBUG, and traykit keeps the
  last 50. If the helper exits while the tray runs, traykit logs the exit code
  and those lines at WARNING. It doesn't restart the helper. Later changes to
  the tray go nowhere, and `stop()` still works.
- The cost is one more Python process that imports AppKit. `sys.executable`
  must be a Python interpreter. That holds for pip, uv and PyApp installs, not
  for PyInstaller-style frozen apps.
- `start()` raises `TrayUnavailable` when the helper exits before `ready`,
  which covers a missing PyObjC too. The error includes the stderr lines
  traykit kept.

## Dependencies

- Pillow on every platform.
- dbus-fast everywhere except Windows and macOS.
- pyobjc-framework-Cocoa on macOS.
- Nothing more on Windows, where ctypes is in the standard library.

All are MIT, except Pillow's MIT-CMU.

## Testing

- Linux: pytest against a private `dbus-daemon --session`, with a fake
  StatusNotifierWatcher and a fake host written with dbus-fast. The tests cover
  registration, properties and pixmap bytes, the signal for each change,
  `Activate` and dbusmenu clicks, re-registration after the watcher restarts,
  and registration with a watcher that appears late. A manual check in a real
  bar follows.
- Image conversions and the macOS parent's protocol run on Linux too, the
  parent against a fake helper script. The fake also writes to stderr and
  exits, once before `ready` and once after.
- Windows and macOS: CI jobs on `windows-latest` and `macos-latest` start a
  tray, change the icon, title and menu, and stop it. The first run shows what
  else those runners let the tests check. How the icon looks needs a real
  desktop.
- CI also runs `ruff format --check`, `ruff check` and `mypy` on Linux.

## Development

```sh
uv sync
uv run pytest
uv run ruff format
uv run ruff check
uv run mypy
```
