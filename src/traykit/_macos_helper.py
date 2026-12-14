"""macOS backend, the helper process: one NSStatusItem, driven over stdin.

`traykit._macos` runs this module as `python -m traykit._macos_helper`. Its
main thread runs `NSApplication` with the accessory activation policy, so it
has no Dock icon and no menu bar of its own. A second thread reads stdin and
hands each message to the main thread.

- Each line on stdin is one JSON object, the full state: the icon as base64
  PNG, the title, and the menu with item ids. The helper only parses JSON, so
  it never runs code it receives.
- The first state creates the status item. The helper then writes `ready` to
  stdout. A menu item click writes `click` with the item's id.
- Left click runs the default item, or opens the menu when there is none.
  Right click and Control-click open the menu. Disabled items are greyed.
- The icon is drawn 18 pt high, with the width that keeps its aspect ratio. It
  isn't a template image, because macOS draws template images in one color.
- The title is the tooltip.
- EOF on stdin ends the helper, so it exits when the tray stops or the parent
  dies. An error writes a traceback to stderr and exits with code 1. The
  parent logs those lines.
"""

# PyObjC ships no type hints, so mypy sees AppKit classes as Any. The one
# Objective-C subclass below has to subclass one.
# mypy: allow-subclassing-any

import base64
import json
import logging
import os
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import AppKit
import Foundation
import objc
from PyObjCTools import AppHelper

log = logging.getLogger(__name__)

_ICON_HEIGHT = 18.0


@dataclass(frozen=True)
class _Item:
    id: int
    label: str
    enabled: bool
    default: bool


@dataclass(frozen=True)
class _State:
    icon: bytes
    title: str
    menu: tuple[_Item, ...]


def _parse_state(message: object) -> _State:
    """Check a state message's shape and convert it."""
    if not isinstance(message, dict) or message.get("type") != "state":
        raise TypeError(f"expected a state message, got {message!r}")
    icon, title, menu = message.get("icon"), message.get("title"), message.get("menu")
    if not isinstance(icon, str) or not isinstance(title, str):
        raise TypeError("the icon and the title must be strings")
    if not isinstance(menu, list):
        raise TypeError("the menu must be a list")
    items = []
    for entry in menu:
        if not isinstance(entry, dict):
            raise TypeError(f"a menu item must be an object, got {entry!r}")
        item_id, label = entry.get("id"), entry.get("label")
        enabled, default = entry.get("enabled"), entry.get("default")
        if not (
            isinstance(item_id, int)
            and isinstance(label, str)
            and isinstance(enabled, bool)
            and isinstance(default, bool)
        ):
            raise TypeError(f"malformed menu item {entry!r}")
        items.append(_Item(item_id, label, enabled, default))
    return _State(base64.b64decode(icon, validate=True), title, tuple(items))


def _send(message: dict[str, object]) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def _guard(function: Callable[..., object], *args: object) -> None:
    """Run `function`, and end the helper with code 1 if it raises.

    An exception must not escape into AppKit, which would turn it into an
    Objective-C exception. Exiting makes the parent log the traceback.
    """
    try:
        function(*args)
    except Exception:
        log.exception("the tray helper failed")
        os._exit(1)


def _exit() -> None:
    sys.stdout.flush()
    os._exit(0)


class _Target(AppKit.NSObject):
    """The Objective-C target of the status item button and the menu items."""

    def clicked_(self, sender: Any) -> None:
        _guard(self.tray.clicked)

    def itemClicked_(self, sender: Any) -> None:
        _guard(_send, {"type": "click", "id": int(sender.tag())})


class _Tray:
    """The status item. Every method runs on the main thread."""

    def __init__(self) -> None:
        self.app: Any = AppKit.NSApplication.sharedApplication()
        self.app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
        self.target: Any = _Target.alloc().init()
        self.target.tray = self
        self.item: Any = None
        self.menu: Any = None
        self.default: _Item | None = None

    def apply(self, message: object) -> None:
        state = _parse_state(message)
        first = self.item is None
        if first:
            self.item = AppKit.NSStatusBar.systemStatusBar().statusItemWithLength_(
                AppKit.NSVariableStatusItemLength
            )
            button = self.item.button()
            button.setTarget_(self.target)
            button.setAction_("clicked:")
            button.sendActionOn_(
                AppKit.NSEventMaskLeftMouseUp | AppKit.NSEventMaskRightMouseUp
            )
        button = self.item.button()
        button.setImage_(_image(state.icon))
        button.setToolTip_(state.title)
        self.menu = self._build_menu(state.menu)
        self.default = next((item for item in state.menu if item.default), None)
        if first:
            _send({"type": "ready"})

    def _build_menu(self, items: tuple[_Item, ...]) -> Any:
        menu = AppKit.NSMenu.alloc().init()
        # Without this, AppKit enables every item whose target has the action.
        menu.setAutoenablesItems_(False)
        for item in items:
            entry = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                item.label, "itemClicked:", ""
            )
            entry.setTarget_(self.target)
            entry.setTag_(item.id)
            entry.setEnabled_(item.enabled)
            menu.addItem_(entry)
        return menu

    def clicked(self) -> None:
        event = self.app.currentEvent()
        secondary = event is not None and (
            event.type() == AppKit.NSEventTypeRightMouseUp
            or bool(event.modifierFlags() & AppKit.NSEventModifierFlagControl)
        )
        if not secondary and self.default is not None:
            _send({"type": "click", "id": self.default.id})
        elif self.menu is not None and self.menu.numberOfItems() > 0:
            # The status item shows its menu on a click while it has one. It
            # loses the menu again so that the next click reaches this method.
            self.item.setMenu_(self.menu)
            self.item.button().performClick_(None)
            self.item.setMenu_(None)


def _image(png: bytes) -> Any:
    data = Foundation.NSData.dataWithBytes_length_(png, len(png))
    image = AppKit.NSImage.alloc().initWithData_(data)
    if image is None or not image.representations():
        raise ValueError("the icon is not a PNG image")
    rep = image.representations()[0]
    width, height = rep.pixelsWide(), rep.pixelsHigh()
    image.setSize_(Foundation.NSMakeSize(_ICON_HEIGHT * width / height, _ICON_HEIGHT))
    image.setTemplate_(False)
    return image


def _read_stdin(tray: _Tray) -> None:
    for line in sys.stdin.buffer:
        message: object = json.loads(line)
        with objc.autorelease_pool():
            AppHelper.callAfter(_guard, tray.apply, message)
    # Queued after the messages before it, so the last state still applies.
    with objc.autorelease_pool():
        AppHelper.callAfter(_exit)


def main() -> None:
    # stderr goes to the parent, which logs each line under its own logger.
    logging.basicConfig(format="%(message)s")
    tray = _Tray()
    threading.Thread(target=_guard, args=(_read_stdin, tray), daemon=True).start()
    tray.app.run()


if __name__ == "__main__":
    main()
