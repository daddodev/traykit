# traykit

A system tray icon for asyncio programs on Linux, Windows and macOS. It shows
an icon with a title and a menu, and runs your callbacks on your event loop.
It doesn't take over the main thread, so it works next to uvicorn and other
programs that need it.

```sh
pip install traykit
```

On Arch Linux, the AUR has it as `python-traykit`.

traykit needs Python 3.11 or newer. It depends on Pillow everywhere, on
dbus-fast on Linux and the BSDs, and on pyobjc-framework-Cocoa on macOS.
Windows needs nothing more, since traykit calls Win32 through ctypes.

## Example

```python
import asyncio

from PIL import Image

import traykit


def open_window() -> None: ...


async def main() -> None:
    stop = asyncio.Event()

    async def quit_app() -> None:
        stop.set()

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
        tray.icon = Image.open("icon-busy.png")
        tray.title = "My app (busy)"
        await stop.wait()


asyncio.run(main())
```

[examples/demo.py](https://github.com/daddodev/traykit/blob/main/examples/demo.py)
is a complete program. Run it from a checkout with
`uv run python examples/demo.py`.

## API

- `Tray(name, icon, *, title=None, menu=())`. `name` is a stable application
  id. `title` is the title and the tooltip, and defaults to `name`. `icon` is
  any Pillow image, which traykit copies to RGBA. Pass a large image such as
  256 px. On Windows traykit scales it to the icon size, on Linux the tray
  host scales it, and on macOS AppKit draws it 18 pt high.
- `await tray.start()` and `await tray.stop()`, or `async with tray`.
  `stop()` does nothing on a tray that isn't running. A tray starts once.
  Create a new one to show it again. A `start()` that raised can be retried.
- `tray.icon`, `tray.title` and `tray.menu` are read-write properties. Setting
  one before `start()` changes what the tray starts with. Setting one while it
  runs updates the icon in the host. `tray.icon` returns a copy.
- `MenuItem(label, action, *, enabled=True, default=False)` is a frozen
  dataclass. `action` is a function or an async function that takes no
  arguments. To enable or disable an item, set `tray.menu` to a new list. A
  menu with more than one default item raises `ValueError`.
- Left click runs the default item's action if the item is enabled. Without a
  default item, left click opens the menu where the host allows it. Right
  click opens the menu.
- `start()` raises `TrayUnavailable` when the machine can't show a tray at
  all. A program that treats the tray as optional catches it and runs without
  one. A missing tray host is not an error. On Linux the icon appears once a
  host starts.
- traykit logs to the `traykit` logger and adds no handlers. Routine events go
  to DEBUG, waiting for a tray host to INFO, and WARNING is kept for failures
  traykit doesn't recover from by itself.

traykit has no separators, submenus, checkable items, item icons,
notifications, attention state or scroll events. It has no blocking `run()`
either. Programs without asyncio call `asyncio.run`.

## Threading model

- Call `start()` and `stop()` from a running asyncio event loop. That loop is
  the tray's loop.
- Set `icon`, `title` and `menu` from any thread. The setter stores an
  immutable snapshot and tells the backend, which reads the latest value when
  it applies the change.
- Actions run on the tray's loop thread on every platform, so they must not
  block. When an action returns an awaitable, as an async function does,
  traykit runs it as a task on that loop and keeps a reference until it
  finishes. traykit logs an exception from an action and keeps the tray
  running.

| Platform | Runs on | Threads it adds to your process |
| -------- | ------- | ------------------------------- |
| Linux and the BSDs | the tray's loop | none |
| Windows | a traykit thread with a Win32 message loop | one |
| macOS | a helper process, which the tray's loop talks to over pipes | one, asyncio's `waitpid` thread for the helper |

## What each platform needs

traykit picks the backend from `sys.platform`. `win32` and `darwin` get their
own. Every other platform gets StatusNotifierItem over D-Bus.

### Linux and the BSDs

traykit exports a StatusNotifierItem with a dbusmenu on the D-Bus session
bus. `start()` raises `TrayUnavailable` when it can't connect to that bus.

- KDE Plasma, waybar (Hyprland, Sway), quickshell and GNOME with the
  AppIndicator extension show the icon.
- Bars that only speak XEmbed (i3bar, polybar, dwm, awesome, tint2) show
  nothing. Run [snixembed](https://git.sr.ht/~steef/snixembed) on those. It
  shows StatusNotifierItems as XEmbed icons.
- A program that starts before the bar, such as a systemd user service, gets
  its icon when the bar starts. The icon also comes back when the bar
  restarts.

### Windows

traykit uses `Shell_NotifyIconW` from a thread of its own and needs Windows
10 version 1607 or newer. It waits for Explorer when Explorer isn't running
yet, and adds the icon again when Explorer restarts. The tooltip holds 127
UTF-16 code units, and traykit cuts longer titles. `start()` raises
`TrayUnavailable` only when the thread can't create its hidden window.

### macOS

AppKit needs the main thread, which asyncio programs keep for their loop. So
traykit runs the status item in a helper process, `traykit._macos_helper`,
with `sys.executable` and your process's `sys.path`. That has two
consequences.

- `sys.executable` must be a Python interpreter. That holds for pip, uv and
  PyApp installs. PyInstaller-style frozen apps don't work.
- Each tray costs one more Python process that imports AppKit. It exits when
  the tray stops or your program dies.

`start()` raises `TrayUnavailable` when the helper exits before its icon is
ready, as it does when PyObjC is missing.

## Development

```sh
uv sync
uv run pytest
uv run ruff format
uv run ruff check
uv run mypy --platform linux
uv run mypy --platform win32
uv run mypy --platform darwin
```

The Linux tests start a private `dbus-daemon`, which must be on `PATH`. CI
runs the tests on Linux, Windows and macOS. The backend modules' docstrings
describe how each one works.

Releases publish to PyPI from `.github/workflows/release.yaml` when a tag
such as `0.1.0` is pushed. The tag must match the version in
`pyproject.toml`. Add the release notes under a `## 0.1.0` heading in
`CHANGELOG.md` first.

## License

MIT
