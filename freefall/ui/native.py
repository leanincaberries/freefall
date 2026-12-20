"""Best-effort OS integration for the UI (all optional, all fail soft).

* exclude_from_capture: keep Freefall's own windows out of screenshots so the
  model never sees (or clicks) its own panel/overlay.
  - Windows 10 2004+: SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)
  - macOS: NSWindow.sharingType = none (needs pyobjc-framework-Cocoa)
  - elsewhere: returns False and the app hides its windows during capture
* FocusTracker: remembers the app the user was in before they typed into the
  panel and re-activates it, so keystrokes go to the right place.
* mac_float_everywhere: keep overlay/panel above full-screen apps on macOS.
"""

from __future__ import annotations

import ctypes
import os
import sys


def _nswindow(widget):
    import objc  # type: ignore

    view = objc.objc_object(c_void_p=ctypes.c_void_p(int(widget.winId())))
    return view.window()


def exclude_from_capture(widget) -> bool:
    try:
        if sys.platform == "win32":
            WDA_EXCLUDEFROMCAPTURE = 0x00000011
            hwnd = int(widget.winId())
            return bool(ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE))
        if sys.platform == "darwin":
            win = _nswindow(widget)
            win.setSharingType_(0)  # NSWindowSharingNone
            return True
    except Exception:
        return False
    return False


def mac_float_everywhere(widget, level: int = 25) -> None:
    """NSStatusWindowLevel (25) + visible on all Spaces and over full-screen apps."""
    if sys.platform != "darwin":
        return
    try:
        win = _nswindow(widget)
        win.setLevel_(level)
        win.setHidesOnDeactivate_(False)
        # canJoinAllSpaces (1<<0) | stationary (1<<4) | fullScreenAuxiliary (1<<8)
        win.setCollectionBehavior_((1 << 0) | (1 << 4) | (1 << 8))
    except Exception:
        pass


def translucency_supported() -> bool:
    """On X11 a transparent overlay needs a running compositor, otherwise it paints black."""
    if not sys.platform.startswith("linux"):
        return True
    try:
        from Xlib import X, display  # type: ignore

        d = display.Display()
        atom = d.intern_atom(f"_NET_WM_CM_S{d.get_default_screen()}")
        owner = d.get_selection_owner(atom)
        d.close()
        return owner != X.NONE and owner != 0
    except Exception:
        return False


class FocusTracker:
    """Polls the foreground app/window; call poll() on a timer, restore() to go back."""

    def __init__(self) -> None:
        self.pid = os.getpid()
        self.last = None
        self._x = None
        if sys.platform.startswith("linux"):
            try:
                from Xlib import X, display  # type: ignore

                d = display.Display()
                self._x = {
                    "d": d,
                    "X": X,
                    "root": d.screen().root,
                    "active": d.intern_atom("_NET_ACTIVE_WINDOW"),
                    "pid": d.intern_atom("_NET_WM_PID"),
                }
            except Exception:
                self._x = None

    def poll(self) -> None:
        try:
            if sys.platform == "darwin":
                from AppKit import NSWorkspace  # type: ignore

                app = NSWorkspace.sharedWorkspace().frontmostApplication()
                if app is not None and app.processIdentifier() != self.pid:
                    self.last = app
            elif sys.platform == "win32":
                user32 = ctypes.windll.user32
                hwnd = user32.GetForegroundWindow()
                pid = ctypes.c_ulong()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if hwnd and pid.value != self.pid:
                    self.last = hwnd
            elif self._x:
                x = self._x
                prop = x["root"].get_full_property(x["active"], x["X"].AnyPropertyType)
                if prop and prop.value and prop.value[0]:
                    win = x["d"].create_resource_object("window", prop.value[0])
                    p = win.get_full_property(x["pid"], x["X"].AnyPropertyType)
                    if not p or not p.value or p.value[0] != self.pid:
                        self.last = win
        except Exception:
            pass

    def restore(self) -> bool:
        if self.last is None:
            return False
        try:
            if sys.platform == "darwin":
                self.last.activateWithOptions_(1 << 1)  # NSApplicationActivateIgnoringOtherApps
            elif sys.platform == "win32":
                ctypes.windll.user32.SetForegroundWindow(self.last)
            elif self._x:
                from Xlib import protocol  # type: ignore

                x = self._x
                ev = protocol.event.ClientMessage(
                    window=self.last, client_type=x["active"],
                    data=(32, [2, x["X"].CurrentTime, 0, 0, 0]),
                )
                mask = x["X"].SubstructureRedirectMask | x["X"].SubstructureNotifyMask
                x["root"].send_event(ev, event_mask=mask)
                x["d"].flush()
            return True
        except Exception:
            return False
