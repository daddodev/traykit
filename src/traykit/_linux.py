"""StatusNotifierItem over D-Bus, the backend for Linux and the BSDs.

Each tray opens its own session bus connection with dbus-fast, on the tray's
event loop, and takes the name `org.kde.StatusNotifierItem-<pid>-<n>`. It
exports `org.kde.StatusNotifierItem` at `/StatusNotifierItem` and
`com.canonical.dbusmenu` at `/MenuBar`, then calls
`RegisterStatusNotifierItem` on `org.kde.StatusNotifierWatcher`. Hosts use the
`org.kde` names, not the `org.freedesktop` ones of the spec draft.

The backend watches `NameOwnerChanged` for the watcher and registers again
whenever it gets a new owner. That covers a bar that restarts, and a bar that
starts after the program, as when a systemd user service starts before the
compositor's bar. With no watcher at start, `start()` returns, logs once at
INFO, and the icon appears when a watcher does.

`IconPixmap` carries one ARGB32 pixmap in network byte order, at the image's
own size, and the host scales it. Smaller copies would go unused on waybar,
which keeps only the largest pixmap it gets and shrinks it with gdk-pixbuf's
bilinear filter. That filter averages over the area when it shrinks. Setting
the icon emits `NewIcon`. `Title` and the `ToolTip` title both carry the
title, and setting it emits `NewTitle` and `NewToolTip`.

`ItemIsMenu` is false when the menu has a default item, so hosts call
`Activate` on left click, and true otherwise, so they open the menu. The SNI
spec has no signal for it, so a change also emits `PropertiesChanged`, which
some hosts ignore until the item registers again. `Activate` runs the default
item. `SecondaryActivate`, `Scroll` and `ContextMenu` do nothing.

The menu is dbusmenu version 3: root id 0 with one level of items that carry
`label` and `enabled`. Each new menu gets fresh item ids and a new layout
revision, announced with `LayoutUpdated`, so a click from a menu that the host
opened before the change can't run the wrong action. `Event(id, "clicked")`
runs the action of an enabled item. Labels double their underscores, since
dbusmenu reads a single one as an access key marker.

`stop()` releases the name and closes the connection. The watcher drops the
item when the name goes away. `start()` raises `TrayUnavailable` when
dbus-fast can't find or connect to the session bus.
"""

import asyncio
import itertools
import logging
import os
from collections.abc import Awaitable, Callable
from typing import Annotated

from dbus_fast import (
    BusType,
    DBusError,
    ErrorType,
    Message,
    MessageType,
    NameFlag,
    PropertyAccess,
    RequestNameReply,
    Variant,
)
from dbus_fast.aio import MessageBus
from dbus_fast.annotations import (
    DBusBool,
    DBusDict,
    DBusInt32,
    DBusObjectPath,
    DBusSignature,
    DBusStr,
    DBusUInt32,
    DBusVariant,
)
from dbus_fast.service import (
    ServiceInterface,
    dbus_method,
    dbus_property,
    dbus_signal,
)

from traykit._backend import Backend, TrayState, TrayUnavailable
from traykit._image import to_argb32
from traykit._menu import MenuItem, default_item

log = logging.getLogger(__name__)

WATCHER = "org.kde.StatusNotifierWatcher"
WATCHER_PATH = "/StatusNotifierWatcher"
ITEM_PATH = "/StatusNotifierItem"
MENU_PATH = "/MenuBar"
BUS = "org.freedesktop.DBus"
BUS_PATH = "/org/freedesktop/DBus"
WATCHER_RULE = (
    f"type='signal',sender='{BUS}',interface='{BUS}',"
    f"member='NameOwnerChanged',arg0='{WATCHER}'"
)

PixmapList = list[tuple[int, int, bytes]]
Pixmaps = Annotated[PixmapList, DBusSignature("a(iiay)")]
ToolTip = Annotated[tuple[str, PixmapList, str, str], DBusSignature("(sa(iiay)ss)")]
Node = tuple[int, dict[str, Variant], list[Variant]]
NodeSig = "(ia{sv}av)"
Layout = Annotated[tuple[int, Node], DBusSignature("u" + NodeSig)]
GroupProperties = Annotated[
    list[tuple[int, dict[str, Variant]]], DBusSignature("a(ia{sv})")
]
IdList = Annotated[list[int], DBusSignature("ai")]
StrList = Annotated[list[str], DBusSignature("as")]
Events = Annotated[list[tuple[int, str, Variant, int]], DBusSignature("a(isvu)")]
IdErrors = Annotated[tuple[list[int], list[int]], DBusSignature("aiai")]
LayoutChange = Annotated[tuple[int, int], DBusSignature("ui")]

_bus_names = itertools.count(1)


class _StatusNotifierItem(ServiceInterface):
    def __init__(self, backend: "SniBackend") -> None:
        super().__init__("org.kde.StatusNotifierItem")
        self._backend = backend

    @dbus_property(PropertyAccess.READ, name="Category")
    def category(self) -> DBusStr:
        return "ApplicationStatus"

    @dbus_property(PropertyAccess.READ, name="Id")
    def id(self) -> DBusStr:
        return self._backend.state.name

    @dbus_property(PropertyAccess.READ, name="Title")
    def title(self) -> DBusStr:
        return self._backend.title

    @dbus_property(PropertyAccess.READ, name="Status")
    def status(self) -> DBusStr:
        return "Active"

    @dbus_property(PropertyAccess.READ, name="WindowId")
    def window_id(self) -> DBusInt32:
        return 0

    @dbus_property(PropertyAccess.READ, name="IconName")
    def icon_name(self) -> DBusStr:
        return ""

    @dbus_property(PropertyAccess.READ, name="IconPixmap")
    def icon_pixmap(self) -> Pixmaps:
        return self._backend.pixmaps

    @dbus_property(PropertyAccess.READ, name="OverlayIconName")
    def overlay_icon_name(self) -> DBusStr:
        return ""

    @dbus_property(PropertyAccess.READ, name="OverlayIconPixmap")
    def overlay_icon_pixmap(self) -> Pixmaps:
        return []

    @dbus_property(PropertyAccess.READ, name="AttentionIconName")
    def attention_icon_name(self) -> DBusStr:
        return ""

    @dbus_property(PropertyAccess.READ, name="AttentionIconPixmap")
    def attention_icon_pixmap(self) -> Pixmaps:
        return []

    @dbus_property(PropertyAccess.READ, name="AttentionMovieName")
    def attention_movie_name(self) -> DBusStr:
        return ""

    @dbus_property(PropertyAccess.READ, name="IconThemePath")
    def icon_theme_path(self) -> DBusStr:
        return ""

    @dbus_property(PropertyAccess.READ, name="ToolTip")
    def tool_tip(self) -> ToolTip:
        return ("", [], self._backend.title, "")

    @dbus_property(PropertyAccess.READ, name="ItemIsMenu")
    def item_is_menu(self) -> DBusBool:
        return self._backend.item_is_menu

    @dbus_property(PropertyAccess.READ, name="Menu")
    def menu(self) -> DBusObjectPath:
        return MENU_PATH

    @dbus_method(name="Activate")
    def activate(self, x: DBusInt32, y: DBusInt32) -> None:
        self._backend.activate_default()

    @dbus_method(name="SecondaryActivate")
    def secondary_activate(self, x: DBusInt32, y: DBusInt32) -> None:
        pass

    @dbus_method(name="ContextMenu")
    def context_menu(self, x: DBusInt32, y: DBusInt32) -> None:
        pass

    @dbus_method(name="Scroll")
    def scroll(self, delta: DBusInt32, orientation: DBusStr) -> None:
        pass

    @dbus_signal(name="NewTitle")
    def new_title(self) -> None:
        pass

    @dbus_signal(name="NewIcon")
    def new_icon(self) -> None:
        pass

    @dbus_signal(name="NewToolTip")
    def new_tool_tip(self) -> None:
        pass


class _DBusMenu(ServiceInterface):
    def __init__(self, backend: "SniBackend") -> None:
        super().__init__("com.canonical.dbusmenu")
        self._backend = backend

    @dbus_property(PropertyAccess.READ, name="Version")
    def version(self) -> DBusUInt32:
        return 3

    @dbus_property(PropertyAccess.READ, name="TextDirection")
    def text_direction(self) -> DBusStr:
        return "ltr"

    @dbus_property(PropertyAccess.READ, name="Status")
    def status(self) -> DBusStr:
        return "normal"

    @dbus_property(PropertyAccess.READ, name="IconThemePath")
    def icon_theme_path(self) -> StrList:
        return []

    @dbus_method(name="GetLayout")
    def get_layout(
        self, parent_id: DBusInt32, recursion_depth: DBusInt32, names: StrList
    ) -> Layout:
        backend = self._backend
        properties = backend.menu_properties(parent_id, names)
        if properties is None:
            raise _unknown_id(parent_id)
        children = []
        if parent_id == 0 and recursion_depth != 0:
            children = [
                Variant(NodeSig, (item_id, _item_properties(item, names), []))
                for item_id, item in backend.items.items()
            ]
        return backend.revision, (parent_id, properties, children)

    @dbus_method(name="GetGroupProperties")
    def get_group_properties(self, ids: IdList, names: StrList) -> GroupProperties:
        backend = self._backend
        # an empty list asks for every item
        requested = ids or [0, *backend.items]
        return [
            (item_id, properties)
            for item_id in requested
            if (properties := backend.menu_properties(item_id, names)) is not None
        ]

    @dbus_method(name="GetProperty")
    def get_property(self, item_id: DBusInt32, name: DBusStr) -> DBusVariant:
        properties = self._backend.menu_properties(item_id, [name])
        if properties is None:
            raise _unknown_id(item_id)
        if name not in properties:
            raise DBusError(ErrorType.INVALID_ARGS, f"no property {name!r}")
        return properties[name]

    @dbus_method(name="Event")
    def event(
        self,
        item_id: DBusInt32,
        event_id: DBusStr,
        data: DBusVariant,
        timestamp: DBusUInt32,
    ) -> None:
        if not self._backend.menu_event(item_id, event_id):
            raise _unknown_id(item_id)

    @dbus_method(name="EventGroup")
    def event_group(self, events: Events) -> IdList:
        return [
            item_id
            for item_id, event_id, _, _ in events
            if not self._backend.menu_event(item_id, event_id)
        ]

    @dbus_method(name="AboutToShow")
    def about_to_show(self, item_id: DBusInt32) -> DBusBool:
        return False

    @dbus_method(name="AboutToShowGroup")
    def about_to_show_group(self, ids: IdList) -> IdErrors:
        items = self._backend.items
        return [], [item_id for item_id in ids if item_id != 0 and item_id not in items]

    @dbus_signal(name="LayoutUpdated")
    def layout_updated(self, revision: int) -> LayoutChange:
        return revision, 0


def _filter(properties: DBusDict, names: list[str]) -> DBusDict:
    if not names:
        return properties
    return {name: value for name, value in properties.items() if name in names}


def _root_properties(names: list[str]) -> DBusDict:
    return _filter({"children-display": Variant("s", "submenu")}, names)


def _item_properties(item: MenuItem, names: list[str]) -> DBusDict:
    properties = {
        "label": Variant("s", item.label.replace("_", "__")),
        "enabled": Variant("b", item.enabled),
    }
    return _filter(properties, names)


def _unknown_id(item_id: int) -> DBusError:
    return DBusError(ErrorType.INVALID_ARGS, f"unknown menu item id {item_id}")


class SniBackend(Backend):
    """A StatusNotifierItem with a dbusmenu, on its own session bus connection."""

    def __init__(self, state: TrayState, activate: Callable[[MenuItem], None]):
        super().__init__(state, activate)
        self.bus_name = f"org.kde.StatusNotifierItem-{os.getpid()}-{next(_bus_names)}"
        self.title = ""
        self.pixmaps: PixmapList = []
        self.items: dict[int, MenuItem] = {}
        self.item_is_menu = True
        self.revision = 0
        self._next_item_id = 1
        self._loop: asyncio.AbstractEventLoop | None = None
        self._bus: MessageBus | None = None
        self._item = _StatusNotifierItem(self)
        self._menu = _DBusMenu(self)
        self._tasks: set[asyncio.Task[None]] = set()

    async def start(self) -> None:
        # The loop goes first: a change that lands before it is set is read
        # by the loads below, and one that lands after it is scheduled.
        self._loop = asyncio.get_running_loop()
        self._load_title()
        self._load_icon()
        self._load_menu()
        try:
            # dbus-fast 4 connects here, dbus-fast 5 in connect()
            bus = MessageBus(bus_type=BusType.SESSION)
        except Exception as exc:
            raise TrayUnavailable(
                f"cannot connect to the D-Bus session bus: {exc}"
            ) from exc
        try:
            await bus.connect()
        except BaseException as exc:
            # dbus-fast 4 leaves the socket open when connect() fails or is
            # cancelled
            bus.disconnect()
            if isinstance(exc, Exception):
                raise TrayUnavailable(
                    f"cannot connect to the D-Bus session bus: {exc}"
                ) from exc
            raise
        try:
            bus.export(ITEM_PATH, self._item)
            bus.export(MENU_PATH, self._menu)
            reply = await bus.request_name(self.bus_name, NameFlag.DO_NOT_QUEUE)
            if reply != RequestNameReply.PRIMARY_OWNER:
                raise TrayUnavailable(f"cannot own {self.bus_name}: {reply.name}")
            bus.add_message_handler(self._on_message)
            await _call(bus, BUS, BUS_PATH, BUS, "AddMatch", "s", [WATCHER_RULE])
            self._bus = bus
            has_owner = await _call(
                bus, BUS, BUS_PATH, BUS, "NameHasOwner", "s", [WATCHER]
            )
            if has_owner[0]:
                await self._register()
            else:
                log.info(
                    "no StatusNotifierWatcher on the session bus, "
                    "the icon appears when a tray host starts"
                )
        except BaseException as exc:
            self._bus = None
            bus.disconnect()
            if isinstance(exc, DBusError):
                raise TrayUnavailable(
                    f"the session bus refused the tray: {exc}"
                ) from exc
            raise
        log.debug("started %s", self.bus_name)

    async def stop(self) -> None:
        bus = self._bus
        if bus is None:
            return
        self._bus = None
        for task in self._tasks:
            task.cancel()
        try:
            await bus.release_name(self.bus_name)
        except (DBusError, OSError, EOFError) as exc:
            log.debug("cannot release %s: %s", self.bus_name, exc)
        bus.disconnect()
        # dbus-fast leaves wait_for_disconnect unannotated; it returns None
        wait_for_disconnect: Callable[[], Awaitable[None]] = bus.wait_for_disconnect
        try:
            await wait_for_disconnect()
        except (OSError, EOFError) as exc:
            log.debug("session bus connection closed with %r", exc)
        log.debug("stopped %s", self.bus_name)

    def update_icon(self) -> None:
        self._call_soon(self._apply_icon)

    def update_title(self) -> None:
        self._call_soon(self._apply_title)

    def update_menu(self) -> None:
        self._call_soon(self._apply_menu)

    def activate_default(self) -> None:
        """Run the default item of the menu the host knows about."""
        item = default_item(tuple(self.items.values()))
        if item is not None:
            self.activate(item)

    def menu_properties(self, item_id: int, names: list[str]) -> DBusDict | None:
        """The dbusmenu properties of the root (0) or an item. None when unknown."""
        if item_id == 0:
            return _root_properties(names)
        item = self.items.get(item_id)
        return None if item is None else _item_properties(item, names)

    def menu_event(self, item_id: int, event_id: str) -> bool:
        """Handle a dbusmenu event. False when the id is unknown."""
        if item_id == 0:
            return True
        item = self.items.get(item_id)
        if item is None:
            log.debug("menu event %r for unknown item id %d", event_id, item_id)
            return False
        if event_id == "clicked":
            self.activate(item)
        return True

    def _call_soon(self, callback: Callable[[], None]) -> None:
        loop = self._loop
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(callback)
        except RuntimeError:
            # the loop is closed, so the tray is gone
            pass

    def _load_title(self) -> None:
        self.title = self.state.title

    def _load_icon(self) -> None:
        icon = self.state.icon
        self.pixmaps = [(icon.width, icon.height, to_argb32(icon))]

    def _load_menu(self) -> None:
        menu = self.state.menu
        first = self._next_item_id
        self._next_item_id += len(menu)
        self.items = dict(zip(range(first, self._next_item_id), menu, strict=True))
        self.item_is_menu = default_item(menu) is None
        self.revision += 1

    def _apply_title(self) -> None:
        self._load_title()
        if self._bus is not None:
            self._item.new_title()
            self._item.new_tool_tip()

    def _apply_icon(self) -> None:
        self._load_icon()
        if self._bus is not None:
            self._item.new_icon()

    def _apply_menu(self) -> None:
        was_menu = self.item_is_menu
        self._load_menu()
        if self._bus is not None:
            self._menu.layout_updated(self.revision)
            if self.item_is_menu != was_menu:
                self._item.emit_properties_changed({"ItemIsMenu": self.item_is_menu})

    def _on_message(self, message: Message) -> None:
        if (
            message.message_type == MessageType.SIGNAL
            and message.sender == BUS
            and message.member == "NameOwnerChanged"
            and message.body[0] == WATCHER
        ):
            if message.body[2]:
                log.debug("StatusNotifierWatcher appeared, registering")
                task = asyncio.ensure_future(self._register())
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            else:
                log.debug("StatusNotifierWatcher went away")

    async def _register(self) -> None:
        bus = self._bus
        if bus is None:
            return
        try:
            await _call(
                bus,
                WATCHER,
                WATCHER_PATH,
                WATCHER,
                "RegisterStatusNotifierItem",
                "s",
                [self.bus_name],
            )
        except DBusError as exc:
            log.warning(
                "the StatusNotifierWatcher refused %s, the icon stays hidden "
                "until a tray host starts again: %s",
                self.bus_name,
                exc,
            )
            return
        log.debug("registered %s", self.bus_name)


async def _call(
    bus: MessageBus,
    destination: str,
    path: str,
    interface: str,
    member: str,
    signature: str,
    body: list[object],
) -> list[object]:
    """Call a method and return the reply's body. Raises DBusError on an error reply."""
    reply = await bus.call(
        Message(
            destination=destination,
            path=path,
            interface=interface,
            member=member,
            signature=signature,
            body=body,
        )
    )
    if reply is None:
        return []
    if reply.message_type == MessageType.ERROR:
        text = str(reply.body[0]) if reply.body else ""
        raise DBusError(reply.error_name or ErrorType.FAILED, text, reply=reply)
    body_out: list[object] = reply.body
    return body_out
