"""The StatusNotifierItem backend against a private dbus-daemon.

A fake StatusNotifierWatcher records registrations, and a fake host reads
properties, listens to signals and clicks, all with dbus-fast.
"""

import asyncio
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from PIL import Image

pytestmark = pytest.mark.skipif(
    sys.platform in ("win32", "darwin"), reason="the D-Bus backend runs elsewhere"
)
pytest.importorskip("dbus_fast", reason="dbus-fast installs on Linux and the BSDs")

from dbus_fast import Message, MessageType, Variant
from dbus_fast.aio import MessageBus
from dbus_fast.annotations import DBusStr
from dbus_fast.service import ServiceInterface, dbus_method

import traykit
from traykit import _tray
from traykit._linux import SniBackend

ITEM = "org.kde.StatusNotifierItem"
MENU = "com.canonical.dbusmenu"
PROPERTIES = "org.freedesktop.DBus.Properties"
WATCHER = "org.kde.StatusNotifierWatcher"

BUS_CONFIG = """<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <listen>unix:dir={dir}</listen>
  <auth>EXTERNAL</auth>
  <policy context="default">
    <allow send_destination="*" eavesdrop="true"/>
    <allow eavesdrop="true"/>
    <allow own="*"/>
  </policy>
</busconfig>
"""


@pytest.fixture
def session_bus(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A private session bus, set as DBUS_SESSION_BUS_ADDRESS."""
    executable = shutil.which("dbus-daemon")
    if executable is None:
        pytest.fail("the Linux tests need dbus-daemon on PATH")
    # unix socket paths are limited to 108 bytes, too short for tmp_path
    directory = Path("/tmp") / f"traykit-test-{os.getpid()}-{id(monkeypatch)}"
    directory.mkdir()
    config = directory / "bus.conf"
    config.write_text(BUS_CONFIG.format(dir=directory))
    daemon = subprocess.Popen(
        [executable, f"--config-file={config}", "--nofork", "--print-address=1"],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert daemon.stdout is not None
    address = daemon.stdout.readline().strip()
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", address)
    try:
        yield address
    finally:
        daemon.terminate()
        daemon.wait()
        daemon.stdout.close()
        shutil.rmtree(directory)


class Watcher:
    """A fake org.kde.StatusNotifierWatcher on its own connection."""

    def __init__(self) -> None:
        self.registered: asyncio.Queue[str] = asyncio.Queue()
        self.bus: MessageBus | None = None

    async def start(self) -> None:
        registered = self.registered

        class Interface(ServiceInterface):
            def __init__(self) -> None:
                super().__init__(WATCHER)

            @dbus_method(name="RegisterStatusNotifierItem")
            def register(self, service: DBusStr) -> None:
                registered.put_nowait(service)

        self.bus = await MessageBus().connect()
        self.bus.export("/StatusNotifierWatcher", Interface())
        await self.bus.request_name(WATCHER)

    async def stop(self) -> None:
        assert self.bus is not None
        self.bus.disconnect()
        await disconnected(self.bus)


async def disconnected(bus: "MessageBus") -> None:
    while bus.connected:
        await asyncio.sleep(0.01)


class Host:
    """A fake tray host: reads properties, collects signals and clicks."""

    def __init__(self, bus: "MessageBus", service: str) -> None:
        self.bus = bus
        self.service = service
        self.signals: asyncio.Queue[Message] = asyncio.Queue()
        bus.add_message_handler(self._on_message)

    @classmethod
    async def connect(cls, service: str) -> "Host":
        bus = await MessageBus().connect()
        host = cls(bus, service)
        await host.call(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "AddMatch",
            "s",
            [f"type='signal',sender='{service}'"],
        )
        return host

    def _on_message(self, message: "Message") -> None:
        if message.message_type == MessageType.SIGNAL:
            self.signals.put_nowait(message)

    async def call(
        self,
        destination: str,
        path: str,
        interface: str,
        member: str,
        signature: str = "",
        body: list[object] | None = None,
    ) -> "Message":
        reply = await self.bus.call(
            Message(
                destination=destination,
                path=path,
                interface=interface,
                member=member,
                signature=signature,
                body=body or [],
            )
        )
        assert reply is not None
        return reply

    async def item(self, member: str, signature: str = "", *body: object) -> "Message":
        return await self.call(
            self.service, "/StatusNotifierItem", ITEM, member, signature, list(body)
        )

    async def menu(self, member: str, signature: str = "", *body: object) -> "Message":
        return await self.call(
            self.service, "/MenuBar", MENU, member, signature, list(body)
        )

    async def get(self, name: str, interface: str = ITEM) -> object:
        path = "/StatusNotifierItem" if interface == ITEM else "/MenuBar"
        reply = await self.call(
            self.service, path, PROPERTIES, "Get", "ss", [interface, name]
        )
        assert reply.message_type == MessageType.METHOD_RETURN, reply.body
        variant = reply.body[0]
        assert isinstance(variant, Variant)
        return variant.value

    async def layout(self) -> list[tuple[int, dict[str, object]]]:
        reply = await self.menu("GetLayout", "iias", 0, -1, [])
        _, (root_id, _, children) = reply.body
        assert root_id == 0
        return [
            (child.value[0], {k: v.value for k, v in child.value[1].items()})
            for child in children
        ]

    async def signal(self, member: str) -> "Message":
        while True:
            message = await asyncio.wait_for(self.signals.get(), 5)
            if message.member == member:
                return message

    async def close(self) -> None:
        self.bus.disconnect()
        await disconnected(self.bus)


def red_icon() -> Image.Image:
    image = Image.new("RGBA", (3, 2), (255, 0, 0, 255))
    image.putpixel((0, 0), (1, 2, 3, 4))
    return image


@pytest.fixture
async def watcher(session_bus: str) -> AsyncIterator[Watcher]:
    watcher = Watcher()
    await watcher.start()
    yield watcher
    if watcher.bus is not None and watcher.bus.connected:
        await watcher.stop()


class Clicks:
    def __init__(self) -> None:
        self.labels: list[str] = []
        self.event = asyncio.Event()
        self.threads: list[int] = []

    def action(self, label: str) -> "traykit.MenuItem":
        def run() -> None:
            self.labels.append(label)
            self.threads.append(threading.get_ident())
            self.event.set()

        return traykit.MenuItem(label, run)

    async def wait(self) -> None:
        await asyncio.wait_for(self.event.wait(), 5)
        self.event.clear()


async def started(tray: "traykit.Tray", watcher: Watcher) -> tuple[Host, str]:
    await tray.start()
    service = await asyncio.wait_for(watcher.registered.get(), 5)
    return await Host.connect(service), service


async def test_registers_and_exports_properties(watcher: Watcher) -> None:
    tray = traykit.Tray("myapp", red_icon(), title="My app")
    host, service = await started(tray, watcher)
    assert re.fullmatch(rf"org\.kde\.StatusNotifierItem-{os.getpid()}-\d+", service)
    assert await host.get("Id") == "myapp"
    assert await host.get("Title") == "My app"
    assert await host.get("Category") == "ApplicationStatus"
    assert await host.get("Status") == "Active"
    assert await host.get("Menu") == "/MenuBar"
    assert await host.get("ItemIsMenu") is True
    assert await host.get("ToolTip") == ("", [], "My app", "")
    pixmaps = await host.get("IconPixmap")
    assert pixmaps == [(3, 2, bytes([4, 1, 2, 3]) + bytes([255, 255, 0, 0]) * 5)]
    assert await host.get("Version", MENU) == 3
    await host.close()
    await tray.stop()


async def test_changes_emit_signals(watcher: Watcher) -> None:
    clicks = Clicks()
    tray = traykit.Tray("myapp", red_icon(), menu=[clicks.action("a")])
    host, _ = await started(tray, watcher)

    tray.icon = Image.new("RGBA", (1, 1), (0, 255, 0, 128))
    await host.signal("NewIcon")
    assert await host.get("IconPixmap") == [(1, 1, bytes([128, 0, 255, 0]))]

    tray.title = "busy"
    await host.signal("NewTitle")
    await host.signal("NewToolTip")
    assert await host.get("Title") == "busy"
    assert (await host.get("ToolTip")) == ("", [], "busy", "")

    first = await host.layout()
    tray.menu = [clicks.action("b"), traykit.MenuItem("c", print, default=True)]
    (revision, parent) = (await host.signal("LayoutUpdated")).body
    assert parent == 0
    changed = await host.signal("PropertiesChanged")
    assert changed.body[0] == ITEM
    assert changed.body[1]["ItemIsMenu"].value is False
    second = await host.layout()
    assert [labels["label"] for _, labels in second] == ["b", "c"]
    assert {item_id for item_id, _ in first}.isdisjoint(i for i, _ in second)
    reply = await host.menu("GetLayout", "iias", 0, 0, [])
    assert reply.body[0] == revision

    thread = threading.Thread(target=setattr, args=(tray, "title", "from thread"))
    thread.start()
    thread.join()
    await host.signal("NewTitle")
    assert await host.get("Title") == "from thread"

    await host.close()
    await tray.stop()


async def test_activate_runs_the_default_item(watcher: Watcher) -> None:
    clicks = Clicks()
    default = clicks.action("open")
    items = [
        clicks.action("other"),
        traykit.MenuItem(default.label, default.action, default=True),
    ]
    tray = traykit.Tray("myapp", red_icon(), menu=items)
    host, _ = await started(tray, watcher)
    assert await host.get("ItemIsMenu") is False
    await host.item("Activate", "ii", 0, 0)
    await clicks.wait()
    assert clicks.labels == ["open"]
    assert clicks.threads == [threading.get_ident()]

    disabled = traykit.MenuItem("off", default.action, default=True, enabled=False)
    tray.menu = [disabled]
    await host.signal("LayoutUpdated")
    reply = await host.item("Activate", "ii", 0, 0)
    assert reply.message_type == MessageType.METHOD_RETURN
    tray.menu = [clicks.action("plain")]
    await host.signal("LayoutUpdated")
    await host.item("Activate", "ii", 0, 0)
    assert clicks.labels == ["open"]
    await host.close()
    await tray.stop()


async def test_menu_clicks(watcher: Watcher) -> None:
    clicks = Clicks()
    done = asyncio.Event()

    async def async_action() -> None:
        await asyncio.sleep(0)
        done.set()

    items = [
        clicks.action("first_item"),
        traykit.MenuItem("disabled", print, enabled=False),
        traykit.MenuItem("async", async_action),
    ]
    tray = traykit.Tray("myapp", red_icon(), menu=items)
    host, _ = await started(tray, watcher)
    layout = await host.layout()
    assert [properties for _, properties in layout] == [
        {"label": "first__item", "enabled": True},
        {"label": "disabled", "enabled": False},
        {"label": "async", "enabled": True},
    ]
    first, disabled, async_id = (item_id for item_id, _ in layout)

    click = Variant("s", "")
    await host.menu("Event", "isvu", first, "clicked", click, 0)
    await clicks.wait()
    assert clicks.labels == ["first_item"]

    await host.menu("Event", "isvu", disabled, "clicked", click, 0)
    reply = await host.menu("EventGroup", "a(isvu)", [[async_id, "clicked", click, 0]])
    assert reply.body == [[]]
    await asyncio.wait_for(done.wait(), 5)

    reply = await host.menu("GetGroupProperties", "aias", [first, 999], ["label"])
    assert reply.body[0] == [(first, {"label": Variant("s", "first__item")})]
    # an empty list asks for every item, the root included
    reply = await host.menu("GetGroupProperties", "aias", [], ["label"])
    assert [item_id for item_id, _ in reply.body[0]] == [0, first, disabled, async_id]
    reply = await host.menu("GetGroupProperties", "aias", [0], [])
    assert reply.body[0] == [(0, {"children-display": Variant("s", "submenu")})]
    reply = await host.menu("GetProperty", "is", 0, "children-display")
    assert reply.body[0] == Variant("s", "submenu")

    tray.menu = [clicks.action("replacement")]
    await host.signal("LayoutUpdated")
    stale = await host.menu("Event", "isvu", first, "clicked", click, 0)
    assert stale.message_type == MessageType.ERROR
    reply = await host.menu("EventGroup", "a(isvu)", [[first, "clicked", click, 0]])
    assert reply.body == [[first]]
    await asyncio.sleep(0.05)
    assert clicks.labels == ["first_item"]
    await host.close()
    await tray.stop()


async def test_registers_again_when_the_watcher_restarts(watcher: Watcher) -> None:
    tray = traykit.Tray("myapp", red_icon())
    _, service = await started(tray, watcher)
    await watcher.stop()
    restarted = Watcher()
    await restarted.start()
    assert await asyncio.wait_for(restarted.registered.get(), 5) == service
    await restarted.stop()
    await tray.stop()


async def test_late_watcher(session_bus: str, caplog: pytest.LogCaptureFixture) -> None:
    tray = traykit.Tray("myapp", red_icon())
    with caplog.at_level(logging.DEBUG, logger="traykit"):
        await tray.start()
    assert [r.levelno for r in caplog.records if r.levelno >= logging.INFO] == [
        logging.INFO
    ]
    watcher = Watcher()
    await watcher.start()
    service = await asyncio.wait_for(watcher.registered.get(), 5)
    assert service.startswith("org.kde.StatusNotifierItem-")
    await watcher.stop()
    await tray.stop()


async def test_stop_releases_the_name(watcher: Watcher) -> None:
    tray = traykit.Tray("myapp", red_icon())
    host, service = await started(tray, watcher)
    await tray.stop()
    reply = await host.call(
        "org.freedesktop.DBus",
        "/org/freedesktop/DBus",
        "org.freedesktop.DBus",
        "NameHasOwner",
        "s",
        [service],
    )
    assert reply.body == [False]
    tray.icon = red_icon()
    tray.title = "after stop"
    await asyncio.sleep(0.05)
    await host.close()


async def test_two_trays_get_two_names(watcher: Watcher) -> None:
    first = traykit.Tray("one", red_icon())
    second = traykit.Tray("two", red_icon())
    async with first, second:
        names = {
            await asyncio.wait_for(watcher.registered.get(), 5),
            await asyncio.wait_for(watcher.registered.get(), 5),
        }
    assert len(names) == 2


async def test_no_session_bus(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", f"unix:path={tmp_path}/missing")
    tray = traykit.Tray("myapp", red_icon())
    with pytest.raises(traykit.TrayUnavailable):
        await tray.start()


def test_linux_backend_is_selected() -> None:
    assert _tray._backend_class() is SniBackend


async def test_stop_cancelled_by_loop_shutdown_still_disconnects(
    watcher: Watcher,
) -> None:
    tray = traykit.Tray("myapp", red_icon())
    host, _ = await started(tray, watcher)
    backend = tray._backend
    assert isinstance(backend, SniBackend)
    bus = backend._bus
    assert bus is not None
    stopping = asyncio.create_task(tray.stop())
    # backend.stop() clears _bus, then waits for the bus to release the name
    while backend._bus is not None:
        await asyncio.sleep(0)
    assert tray._stopping is not None
    # what asyncio.run() does to the tasks left when it ends
    tray._stopping.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopping
    await asyncio.wait_for(disconnected(bus), 5)
    await host.close()
