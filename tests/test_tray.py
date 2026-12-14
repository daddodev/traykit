import asyncio
import logging
import threading
from collections.abc import Callable, Iterator
from typing import ClassVar

import pytest
from PIL import Image

import traykit
from traykit import _tray
from traykit._backend import Backend, TrayState
from traykit._menu import MenuItem


class FakeBackend(Backend):
    instances: ClassVar[list["FakeBackend"]] = []
    fail_start: ClassVar[BaseException | None] = None

    def __init__(self, state: TrayState, activate: Callable[[MenuItem], None]):
        super().__init__(state, activate)
        self.calls: list[str] = []
        FakeBackend.instances.append(self)

    async def start(self) -> None:
        self.calls.append("start")
        if FakeBackend.fail_start is not None:
            raise FakeBackend.fail_start

    async def stop(self) -> None:
        self.calls.append("stop")

    def update_icon(self) -> None:
        self.calls.append("icon")

    def update_title(self) -> None:
        self.calls.append("title")

    def update_menu(self) -> None:
        self.calls.append("menu")


@pytest.fixture(autouse=True)
def fake_backend(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    FakeBackend.instances = []
    FakeBackend.fail_start = None
    monkeypatch.setattr(_tray, "_backend_class", lambda: FakeBackend)
    yield


def image(color: str = "red", mode: str = "RGB") -> Image.Image:
    return Image.new(mode, (4, 4), color)


def noop() -> None:
    pass


def test_defaults() -> None:
    tray = traykit.Tray("app", image())
    assert tray.name == "app"
    assert tray.title == "app"
    assert tray.menu == ()
    assert tray.icon.mode == "RGBA"


def test_icon_is_a_copy() -> None:
    source = image("blue", "P")
    tray = traykit.Tray("app", source)
    source.putpixel((0, 0), 0)
    icon = tray.icon
    icon.putpixel((0, 0), (0, 0, 0, 0))
    assert tray.icon.getpixel((0, 0)) == (0, 0, 255, 255)


def test_menu_is_a_tuple() -> None:
    items = [MenuItem("a", noop), MenuItem("b", noop)]
    tray = traykit.Tray("app", image(), menu=items)
    items.clear()
    assert [item.label for item in tray.menu] == ["a", "b"]


def test_two_defaults_raise() -> None:
    items = [MenuItem("a", noop, default=True), MenuItem("b", noop, default=True)]
    with pytest.raises(ValueError):
        traykit.Tray("app", image(), menu=items)
    tray = traykit.Tray("app", image())
    with pytest.raises(ValueError):
        tray.menu = items
    assert tray.menu == ()


async def test_changes_before_start_reach_nothing() -> None:
    tray = traykit.Tray("app", image())
    tray.title = "new"
    tray.icon = image("green")
    tray.menu = [MenuItem("a", noop)]
    assert FakeBackend.instances == []
    async with tray:
        backend = FakeBackend.instances[0]
        assert backend.state is tray
        assert backend.state.title == "new"


async def test_changes_while_running_notify_the_backend() -> None:
    tray = traykit.Tray("app", image())
    async with tray:
        tray.icon = image("green")
        tray.title = "new"
        tray.menu = [MenuItem("a", noop)]
        thread = threading.Thread(target=setattr, args=(tray, "title", "thread"))
        thread.start()
        thread.join()
    backend = FakeBackend.instances[0]
    assert backend.calls == ["start", "icon", "title", "menu", "title", "stop"]
    tray.title = "after"
    assert backend.calls[-1] == "stop"


async def test_starts_once() -> None:
    tray = traykit.Tray("app", image())
    await tray.start()
    with pytest.raises(RuntimeError):
        await tray.start()
    await tray.stop()
    with pytest.raises(RuntimeError):
        await tray.start()


async def test_stop_without_start_does_nothing() -> None:
    tray = traykit.Tray("app", image())
    await tray.stop()
    await tray.stop()
    assert FakeBackend.instances == []


async def test_failed_start_can_be_retried() -> None:
    tray = traykit.Tray("app", image())
    FakeBackend.fail_start = traykit.TrayUnavailable("no bus")
    with pytest.raises(traykit.TrayUnavailable):
        await tray.start()
    tray.title = "ignored"
    assert FakeBackend.instances[0].calls == ["start"]
    FakeBackend.fail_start = None
    await tray.start()
    await tray.stop()
    assert FakeBackend.instances[1].calls == ["start", "stop"]


async def test_stop_during_start_waits_for_it(monkeypatch: pytest.MonkeyPatch) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class SlowBackend(FakeBackend):
        async def start(self) -> None:
            started.set()
            await release.wait()
            await super().start()

    tray = traykit.Tray("app", image())
    monkeypatch.setattr(_tray, "_backend_class", lambda: SlowBackend)
    start = asyncio.create_task(tray.start())
    await started.wait()
    stop = asyncio.create_task(tray.stop())
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(start, stop)
    assert FakeBackend.instances[0].calls == ["start", "stop"]


async def test_actions_run_sync_and_async() -> None:
    ran: list[str] = []
    done = asyncio.Event()

    async def async_action() -> None:
        await asyncio.sleep(0)
        ran.append("async")
        done.set()

    items = [
        MenuItem("sync", lambda: ran.append("sync")),
        MenuItem("async", async_action),
        MenuItem("off", lambda: ran.append("off"), enabled=False),
    ]
    async with traykit.Tray("app", image(), menu=items) as tray:
        backend = FakeBackend.instances[0]
        for item in tray.menu:
            backend.activate(item)
        await done.wait()
    assert ran == ["sync", "async"]


async def test_failing_actions_are_logged(caplog: pytest.LogCaptureFixture) -> None:
    done = asyncio.Event()

    def bad_sync() -> None:
        raise OSError("sync boom")

    async def bad_async() -> None:
        done.set()
        raise OSError("async boom")

    items = [MenuItem("sync", bad_sync), MenuItem("async", bad_async)]
    with caplog.at_level(logging.ERROR, logger="traykit"):
        async with traykit.Tray("app", image(), menu=items) as tray:
            backend = FakeBackend.instances[0]
            for item in tray.menu:
                backend.activate(item)
            await done.wait()
            await asyncio.sleep(0)
    messages = [
        (r.getMessage(), str(r.exc_info and r.exc_info[1])) for r in caplog.records
    ]
    assert messages == [
        ("the action of menu item 'sync' failed", "sync boom"),
        ("the action of menu item 'async' failed", "async boom"),
    ]


def test_empty_icons_raise() -> None:
    with pytest.raises(ValueError):
        traykit.Tray("app", Image.new("RGBA", (0, 1)))
    tray = traykit.Tray("app", image())
    with pytest.raises(ValueError):
        tray.icon = Image.new("RGBA", (1, 0))


async def test_cancelled_stop_still_cleans_up(monkeypatch: pytest.MonkeyPatch) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    class SlowStop(FakeBackend):
        async def stop(self) -> None:
            entered.set()
            await release.wait()
            await super().stop()

    monkeypatch.setattr(_tray, "_backend_class", lambda: SlowStop)
    tray = traykit.Tray("app", image())
    await tray.start()
    first = asyncio.create_task(tray.stop())
    await entered.wait()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    second = asyncio.create_task(tray.stop())
    await asyncio.sleep(0.01)
    assert not second.done()
    release.set()
    await asyncio.wait_for(second, 1)
    assert FakeBackend.instances[0].calls == ["start", "stop"]
