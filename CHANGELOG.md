# Changelog

## 0.1.1

- macOS: the helper process gets the program's `sys.path`. Under Nix and other
  launchers that set the path at run time, the helper couldn't import traykit,
  and the program ran without a tray.

## 0.1.0

First release.

- `Tray` shows an icon with a title and a menu of `MenuItem`s, for asyncio
  programs. Actions run on the tray's event loop, and the icon, title and menu
  can change from any thread.
- Linux and the BSDs: a StatusNotifierItem with a dbusmenu, over dbus-fast. It
  registers again when the tray host restarts or starts late.
- Windows: `Shell_NotifyIconW` through ctypes, on a thread of its own. The icon
  comes back when Explorer restarts.
- macOS: an `NSStatusItem` in a helper process, so the program keeps its main
  thread.
