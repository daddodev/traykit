"""macOS backend, the parent side: an NSStatusItem in a helper process.

AppKit runs only on the main thread, under a running `NSApplication`, and
`NSApplication.run()` blocks that thread. asyncio programs keep the main thread
for their loop, and some of them need it: uvicorn installs signal handlers
there, and Python allows `signal.signal` only on the main thread. So traykit
runs the status item in a helper process, `traykit._macos_helper`, and the
tray's loop talks to it over pipes. This process never imports AppKit.

- `start()` runs `traykit._macos_helper` with `sys.executable` and
  `asyncio.create_subprocess_exec`, with pipes on stdin, stdout and stderr. On
  macOS, asyncio watches each child process with a thread that blocks in
  `waitpid`. That is the one thread this backend adds.
- The helper gets this process's `sys.path`. Nix wrappers and other launchers
  set it at run time, and a child interpreter wouldn't inherit it, so the
  helper couldn't import traykit.
- The helper starts in its own process group, so Ctrl+C in a terminal reaches
  only this process. Otherwise SIGINT would kill the helper, and the icon with
  it, while this process is still shutting down.
- The protocol is one JSON object per line. This side sends the full state on
  start and on each change: the icon as base64 PNG, the title, and the menu
  with item ids. The helper sends `ready` once the item shows, and `click`
  with an item id.
- Each new menu gets fresh item ids. A click from a menu that was open before
  the change then names an id that no longer exists, and does nothing.
- traykit reads the helper's stderr for as long as the helper runs, so a full
  pipe never blocks the helper. Each line goes to DEBUG, and traykit keeps the
  last 50. If the helper exits while the tray runs, traykit logs the exit code
  and those lines at WARNING. It doesn't restart the helper. Later changes go
  nowhere, and `stop()` still works.
- `start()` raises `TrayUnavailable` when the helper exits before `ready`,
  which covers a missing PyObjC too. The error includes the kept stderr lines.
- `stop()` closes the helper's stdin, which ends it, waits two seconds, then
  kills it.
- The cost is one more Python process that imports AppKit. `sys.executable`
  must be a Python interpreter. That holds for pip, uv and PyApp installs, not
  for PyInstaller-style frozen apps.
"""

import asyncio
import base64
import collections
import contextlib
import itertools
import json
import logging
import sys
from collections.abc import AsyncIterator, Callable

from traykit._backend import Backend, TrayState, TrayUnavailable
from traykit._image import to_png
from traykit._menu import MenuItem

log = logging.getLogger(__name__)

# The tests replace the stop wait with a shorter one.
_STOP_TIMEOUT = 2.0

_STDERR_LINES = 50


def module_argv(module: str) -> list[str]:
    """The command that runs `module` as a script, with this process's imports.

    `-P` keeps the working directory off the child's path.
    """
    paths = [path for path in sys.path if path]
    bootstrap = (
        f"import runpy, sys; sys.path[:0] = {paths!r}; "
        f"runpy.run_module({module!r}, run_name='__main__', alter_sys=True)"
    )
    return [sys.executable, "-P", "-c", bootstrap]


def _helper_argv() -> list[str]:
    """The helper's command. The tests replace it with a fake helper's."""
    return module_argv("traykit._macos_helper")


class MacBackend(Backend):
    """The tray's side of the helper process.

    Create it on the tray's running event loop. Everything except the
    `update_*` methods runs on that loop.
    """

    def __init__(self, state: TrayState, activate: Callable[[MenuItem], None]):
        super().__init__(state, activate)
        self._loop = asyncio.get_running_loop()
        self._process: asyncio.subprocess.Process | None = None
        self._ready: asyncio.Future[None] = self._loop.create_future()
        self._exited: asyncio.Task[None] | None = None
        self._stopping = False
        self._killed = False
        self._stderr: collections.deque[str] = collections.deque(maxlen=_STDERR_LINES)
        self._ids = itertools.count(1)
        self._menu: tuple[MenuItem, ...] | None = None
        self._items: dict[int, MenuItem] = {}

    async def start(self) -> None:
        try:
            process = await asyncio.create_subprocess_exec(
                *_helper_argv(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                process_group=0,
            )
        except OSError as exc:
            raise TrayUnavailable(f"can't start the tray helper: {exc}") from exc
        self._process = process
        self._exited = asyncio.create_task(self._watch(process))
        try:
            self._send_state()
            await self._ready
        except BaseException:
            await self._shutdown()
            raise

    async def stop(self) -> None:
        await self._shutdown()

    def update_icon(self) -> None:
        self._changed()

    def update_title(self) -> None:
        self._changed()

    def update_menu(self) -> None:
        self._changed()

    def _changed(self) -> None:
        try:
            self._loop.call_soon_threadsafe(self._send_state)
        except RuntimeError:
            # The loop is closed, so nothing runs the helper anymore.
            pass

    def _send_state(self) -> None:
        process = self._process
        if process is None or self._stopping or process.returncode is not None:
            return
        stdin = process.stdin
        assert stdin is not None
        if stdin.is_closing():
            return
        state = self.state
        menu = state.menu
        if menu is not self._menu:
            self._menu = menu
            self._items = {next(self._ids): item for item in menu}
        message = {
            "type": "state",
            "icon": base64.b64encode(to_png(state.icon)).decode("ascii"),
            "title": state.title,
            "menu": [
                {
                    "id": item_id,
                    "label": item.label,
                    "enabled": item.enabled,
                    "default": item.default,
                }
                for item_id, item in self._items.items()
            ],
        }
        stdin.write(json.dumps(message).encode() + b"\n")

    async def _shutdown(self) -> None:
        self._stopping = True
        process = self._process
        if process is None:
            return
        assert process.stdin is not None
        process.stdin.close()
        try:
            async with asyncio.timeout(_STOP_TIMEOUT):
                await process.wait()
        except TimeoutError:
            self._killed = True
            log.warning(
                "the tray helper didn't exit %s s after its stdin closed; killing it%s",
                _STOP_TIMEOUT,
                self._stderr_text(),
            )
            with contextlib.suppress(ProcessLookupError):
                process.kill()
        except asyncio.CancelledError:
            # The loop is shutting down and won't wait for the helper.
            self._killed = True
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            raise
        assert self._exited is not None
        await self._exited

    async def _watch(self, process: asyncio.subprocess.Process) -> None:
        """Read the helper's output until it exits, then report how it ended."""
        assert process.stdout is not None
        assert process.stderr is not None
        await asyncio.gather(
            self._read_stdout(process.stdout), self._read_stderr(process.stderr)
        )
        code = await process.wait()
        if not self._ready.done():
            if self._stopping:
                # start() failed before the helper was ready and raises its
                # own error, so nobody would retrieve this one.
                self._ready.cancel()
            else:
                self._ready.set_exception(
                    TrayUnavailable(
                        f"the tray helper exited with code {code} before it "
                        "was ready" + self._stderr_text()
                    )
                )
        elif self._killed:
            pass
        elif not self._stopping or code != 0:
            log.warning(
                "the tray helper exited with code %s%s", code, self._stderr_text()
            )
        else:
            log.debug("the tray helper exited")

    async def _read_stdout(self, stdout: asyncio.StreamReader) -> None:
        async for line in _lines(stdout):
            try:
                message: object = json.loads(line)
            except ValueError:
                log.debug("ignored a line from the tray helper: %r", line)
                continue
            if not isinstance(message, dict):
                log.debug("ignored a message from the tray helper: %r", message)
            elif message.get("type") == "ready":
                if not self._ready.done():
                    self._ready.set_result(None)
            elif message.get("type") == "click":
                self._click(message.get("id"))
            else:
                log.debug("ignored a message from the tray helper: %r", message)

    def _click(self, item_id: object) -> None:
        if self._stopping:
            return
        item = self._items.get(item_id) if isinstance(item_id, int) else None
        if item is None:
            # The id belongs to a menu that changed after the host opened it.
            log.debug("ignored a click on menu item id %r", item_id)
            return
        self.activate(item)

    async def _read_stderr(self, stderr: asyncio.StreamReader) -> None:
        async for raw in _lines(stderr):
            line = raw.decode(errors="replace").rstrip()
            log.debug("tray helper: %s", line)
            self._stderr.append(line)

    def _stderr_text(self) -> str:
        if not self._stderr:
            return ", with nothing on stderr"
        return ". Its last lines on stderr:\n" + "\n".join(self._stderr)


async def _lines(reader: asyncio.StreamReader) -> AsyncIterator[bytes]:
    """The lines of `reader` until EOF."""
    while True:
        try:
            line = await reader.readline()
        except ValueError:
            # The line was longer than the reader's limit. readline() dropped
            # what it had buffered; the rest of the line comes as a new one.
            continue
        if not line:
            return
        yield line
