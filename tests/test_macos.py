"""The macOS backend's parent side against a fake helper, on every OS.

The fake helper, `fake_macos_helper.py`, relays its stdin to the test over TCP
and runs the test's commands, so each test plays the helper. The last test
runs the real helper and needs macOS.
"""

import asyncio
import base64
import gc
import io
import json
import logging
import subprocess
import sys
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import pytest
from PIL import Image

import traykit
from traykit import _macos, _tray
from traykit._menu import MenuItem

FAKE_HELPER = Path(__file__).with_name("fake_macos_helper.py")
TIMEOUT = 10.0


class FakeHelper:
    """The test's end of one fake helper process."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer

    async def receive(self) -> dict[str, object]:
        """The next message the backend wrote to the helper's stdin."""
        line = await asyncio.wait_for(self.reader.readline(), TIMEOUT)
        assert line, "the backend closed the helper's stdin"
        message: object = json.loads(line)
        assert isinstance(message, dict)
        return message

    async def stdin_closed(self) -> bool:
        return await asyncio.wait_for(self.reader.readline(), TIMEOUT) == b""

    def send(self, **command: object) -> None:
        self.writer.write(json.dumps(command).encode() + b"\n")

    def reply(self, **message: object) -> None:
        self.send(stdout=json.dumps(message))


Connect = Callable[[], Awaitable[FakeHelper]]


@pytest.fixture
async def connect(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Connect]:
    """Make the backend run the fake helper. Await the result for its connection."""
    helpers: asyncio.Queue[FakeHelper] = asyncio.Queue()
    writers: list[asyncio.StreamWriter] = []

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writers.append(writer)
        helpers.put_nowait(FakeHelper(reader, writer))

    server = await asyncio.start_server(accept, "127.0.0.1", 0)
    port: int = server.sockets[0].getsockname()[1]
    argv = (sys.executable, str(FAKE_HELPER), str(port))
    monkeypatch.setattr(_macos, "_helper_argv", lambda: argv)
    monkeypatch.setattr(_tray, "_backend_class", lambda: _macos.MacBackend)

    async def next_helper() -> FakeHelper:
        return await asyncio.wait_for(helpers.get(), TIMEOUT)

    yield next_helper
    for writer in writers:
        writer.close()
    server.close()
    await server.wait_closed()


def image(color: str, size: tuple[int, int] = (4, 2)) -> Image.Image:
    return Image.new("RGBA", size, color)


def noop() -> None:
    pass


def icon_of(message: dict[str, object]) -> Image.Image:
    icon = message["icon"]
    assert isinstance(icon, str)
    with Image.open(io.BytesIO(base64.b64decode(icon))) as decoded:
        return decoded.convert("RGBA")


def menu_of(message: dict[str, object]) -> list[dict[str, object]]:
    menu = message["menu"]
    assert isinstance(menu, list)
    return menu


def ids_of(message: dict[str, object]) -> list[int]:
    ids = []
    for entry in menu_of(message):
        item_id = entry["id"]
        assert isinstance(item_id, int)
        ids.append(item_id)
    return ids


def backend_of(tray: traykit.Tray) -> _macos.MacBackend:
    backend = tray._backend
    assert isinstance(backend, _macos.MacBackend)
    return backend


async def start(
    tray: traykit.Tray, connect: Connect
) -> tuple[FakeHelper, dict[str, object]]:
    """Start the tray. Return its helper and the first state it received."""
    started = asyncio.create_task(tray.start())
    helper = await connect()
    state = await helper.receive()
    helper.reply(type="ready")
    await asyncio.wait_for(started, TIMEOUT)
    return helper, state


async def eventually(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(TIMEOUT):
        while not condition():
            await asyncio.sleep(0.01)


def warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


async def test_start_sends_state_and_waits_for_ready(
    connect: Connect, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="traykit")
    menu = [
        MenuItem("Open", noop, default=True),
        MenuItem("Off", noop, enabled=False),
    ]
    tray = traykit.Tray("app", image("red"), title="Title", menu=menu)
    started = asyncio.create_task(tray.start())
    helper = await connect()
    state = await helper.receive()
    assert state["type"] == "state"
    assert state["title"] == "Title"
    assert icon_of(state).tobytes() == image("red").tobytes()
    ids = ids_of(state)
    assert len(set(ids)) == 2
    assert menu_of(state) == [
        {"id": ids[0], "label": "Open", "enabled": True, "default": True},
        {"id": ids[1], "label": "Off", "enabled": False, "default": False},
    ]

    await asyncio.sleep(0.1)
    assert not started.done()
    helper.reply(type="ready")
    await asyncio.wait_for(started, TIMEOUT)

    backend = backend_of(tray)
    await tray.stop()
    assert await helper.stdin_closed()
    assert backend._process is not None
    assert backend._process.returncode == 0
    assert warnings(caplog) == []


async def test_each_change_sends_the_state(
    connect: Connect, caplog: pytest.LogCaptureFixture
) -> None:
    tray = traykit.Tray("app", image("red"), menu=[MenuItem("a", noop)])
    helper, state = await start(tray, connect)
    first_ids = ids_of(state)

    tray.icon = image("blue", (8, 8))
    state = await helper.receive()
    assert icon_of(state).tobytes() == image("blue", (8, 8)).tobytes()
    assert state["title"] == "app"
    assert ids_of(state) == first_ids

    tray.title = "new"
    state = await helper.receive()
    assert state["title"] == "new"
    assert ids_of(state) == first_ids

    tray.menu = [MenuItem("b", noop), MenuItem("c", noop, default=True)]
    state = await helper.receive()
    assert [entry["label"] for entry in menu_of(state)] == ["b", "c"]
    assert set(ids_of(state)).isdisjoint(first_ids)

    thread = threading.Thread(target=setattr, args=(tray, "title", "thread"))
    thread.start()
    thread.join()
    state = await helper.receive()
    assert state["title"] == "thread"

    await tray.stop()
    assert await helper.stdin_closed()
    assert warnings(caplog) == []


async def test_changes_during_start(connect: Connect) -> None:
    tray = traykit.Tray("app", image("red"))
    started = asyncio.create_task(tray.start())
    await asyncio.sleep(0)
    assert tray._backend is not None
    # The backend exists, but the helper may not run yet.
    tray.title = "early"
    helper = await connect()
    state = await helper.receive()
    assert state["title"] == "early"

    # The helper runs, but it isn't ready.
    thread = threading.Thread(target=setattr, args=(tray, "title", "during"))
    thread.start()
    thread.join()
    state = await helper.receive()
    assert state["title"] == "during"

    helper.reply(type="ready")
    await asyncio.wait_for(started, TIMEOUT)
    await tray.stop()


async def test_clicks_run_actions_on_the_loop(connect: Connect) -> None:
    threads: list[int] = []
    done = asyncio.Event()

    async def async_action() -> None:
        threads.append(threading.get_ident())
        done.set()

    menu = [
        MenuItem("off", lambda: threads.append(0), enabled=False),
        MenuItem("sync", lambda: threads.append(threading.get_ident())),
        MenuItem("async", async_action),
    ]
    tray = traykit.Tray("app", image("red"), menu=menu)
    helper, state = await start(tray, connect)
    for item_id in ids_of(state):
        helper.reply(type="click", id=item_id)
    await asyncio.wait_for(done.wait(), TIMEOUT)
    assert threads == [threading.get_ident()] * 2
    await tray.stop()


async def test_click_from_an_old_menu_does_nothing(connect: Connect) -> None:
    ran: list[str] = []
    done = asyncio.Event()

    def new_action() -> None:
        ran.append("new")
        done.set()

    tray = traykit.Tray("app", image("red"), menu=[MenuItem("old", noop)])
    helper, state = await start(tray, connect)
    old_ids = ids_of(state)
    tray.menu = [MenuItem("new", new_action)]
    state = await helper.receive()
    new_ids = ids_of(state)

    helper.reply(type="click", id=old_ids[0])
    helper.reply(type="click", id=new_ids[0])
    await asyncio.wait_for(done.wait(), TIMEOUT)
    assert ran == ["new"]
    await tray.stop()


async def test_helper_exits_before_ready(connect: Connect) -> None:
    tray = traykit.Tray("app", image("red"))
    started = asyncio.create_task(tray.start())
    helper = await connect()
    await helper.receive()
    for n in range(60):
        helper.send(stderr=f"line {n}")
    helper.send(exit=3)
    with pytest.raises(traykit.TrayUnavailable) as raised:
        await asyncio.wait_for(started, TIMEOUT)
    lines = str(raised.value).splitlines()
    assert "code 3" in lines[0]
    assert lines[1:] == [f"line {n}" for n in range(10, 60)]
    assert tray._backend is None


async def test_start_stops_the_helper_when_the_first_state_fails(
    connect: Connect, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(image: Image.Image) -> bytes:
        raise ValueError("cannot encode the icon")

    monkeypatch.setattr(_macos, "to_png", broken)
    loop_errors: list[dict[str, object]] = []
    asyncio.get_running_loop().set_exception_handler(
        lambda _, context: loop_errors.append(context)
    )
    tray = traykit.Tray("app", image("red"))
    with pytest.raises(ValueError):
        await asyncio.wait_for(tray.start(), TIMEOUT)
    assert tray._backend is None
    helper = await connect()
    assert await helper.stdin_closed()
    # no "Future exception was never retrieved" for the readiness future
    gc.collect()
    assert loop_errors == []


async def test_stop_cancelled_by_loop_shutdown_kills_the_helper(
    connect: Connect,
) -> None:
    tray = traykit.Tray("app", image("red"))
    helper, _ = await start(tray, connect)
    helper.send(ignore_eof=True)
    backend = backend_of(tray)
    process = backend._process
    assert process is not None
    stopping = asyncio.create_task(tray.stop())
    assert await helper.stdin_closed()
    assert tray._stopping is not None
    # what asyncio.run() does to the tasks left when it ends
    tray._stopping.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopping
    await asyncio.wait_for(process.wait(), TIMEOUT)


def test_the_helper_command_passes_on_the_import_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Nix wrappers set sys.path in the running interpreter, not in PYTHONPATH
    probe = tmp_path / "traykit_probe_module.py"
    probe.write_text("if __name__ == '__main__':\n    print('probe ran')\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delenv("PYTHONPATH", raising=False)
    result = subprocess.run(
        _macos.module_argv("traykit_probe_module"),
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
        check=False,
    )
    assert result.stdout == "probe ran\n", result.stderr
    assert _macos._helper_argv() == _macos.module_argv("traykit._macos_helper")


async def test_helper_that_does_not_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(_macos, "_helper_argv", lambda: [str(tmp_path / "missing")])
    monkeypatch.setattr(_tray, "_backend_class", lambda: _macos.MacBackend)
    with pytest.raises(traykit.TrayUnavailable):
        await traykit.Tray("app", image("red")).start()


async def test_helper_exits_while_running(
    connect: Connect, caplog: pytest.LogCaptureFixture
) -> None:
    tray = traykit.Tray("app", image("red"))
    helper, _ = await start(tray, connect)
    helper.send(stderr="dying")
    helper.send(exit=4)
    await eventually(lambda: bool(warnings(caplog)))
    [warning] = warnings(caplog)
    assert "code 4" in warning
    assert warning.endswith("\ndying")

    tray.title = "nowhere"
    await asyncio.sleep(0.1)
    await tray.stop()
    assert len(warnings(caplog)) == 1


async def test_stop_kills_a_helper_that_ignores_eof(
    connect: Connect, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="traykit")
    monkeypatch.setattr(_macos, "_STOP_TIMEOUT", 0.2)
    tray = traykit.Tray("app", image("red"))
    helper, _ = await start(tray, connect)
    helper.send(ignore_eof=True)
    helper.send(stderr="holding on")
    await eventually(lambda: "tray helper: holding on" in caplog.messages)
    backend = backend_of(tray)
    await asyncio.wait_for(tray.stop(), TIMEOUT)
    assert backend._process is not None
    assert backend._process.returncode not in (None, 0)
    [warning] = warnings(caplog)
    assert "killing it" in warning
    assert warning.endswith("\nholding on")


def test_change_after_the_loop_closed() -> None:
    tray = traykit.Tray("app", image("red"))

    async def create() -> _macos.MacBackend:
        return _macos.MacBackend(tray, lambda item: None)

    loop = asyncio.new_event_loop()
    backend = loop.run_until_complete(create())
    loop.close()
    backend.update_title()


@pytest.mark.skipif(sys.platform != "darwin", reason="needs macOS")
async def test_real_helper(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="traykit")
    menu = [
        MenuItem("Open", noop, default=True),
        MenuItem("Off", noop, enabled=False),
    ]
    tray = traykit.Tray("traykit-test", image("red", (64, 32)), menu=menu)
    await asyncio.wait_for(tray.start(), TIMEOUT)
    backend = backend_of(tray)
    tray.icon = image("blue", (256, 256))
    tray.title = "traykit test"
    tray.menu = [MenuItem("Quit", noop)]
    await asyncio.sleep(0.5)
    await tray.stop()
    assert backend._process is not None
    assert backend._process.returncode == 0
    assert warnings(caplog) == []
