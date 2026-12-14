from collections.abc import Callable, Iterable
from dataclasses import KW_ONLY, dataclass


@dataclass(frozen=True)
class MenuItem:
    """One entry of the tray menu.

    Attributes:
        label: The text of the entry.
        action: A function or an async function that takes no arguments. It
            runs on the tray's event loop, so it must not block.
        enabled: A disabled item is greyed out and its action never runs.
        default: Left click on the icon runs the default item. A menu has at
            most one.
    """

    label: str
    action: Callable[[], object]
    _: KW_ONLY
    enabled: bool = True
    default: bool = False


def check_menu(items: Iterable[MenuItem]) -> tuple[MenuItem, ...]:
    """Freeze a menu into a tuple and reject more than one default item."""
    menu = tuple(items)
    defaults = [item.label for item in menu if item.default]
    if len(defaults) > 1:
        raise ValueError(f"a menu has at most one default item, got {defaults}")
    return menu


def default_item(menu: tuple[MenuItem, ...]) -> MenuItem | None:
    """The menu's default item, or None when it has none."""
    return next((item for item in menu if item.default), None)
