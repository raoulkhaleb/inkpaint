"""Move the real mouse pointer on a Wayland desktop through the xdg-desktop-portal RemoteDesktop API.

GNOME shows a one-time "Allow remote interaction?" dialog; the answer is remembered with a restore token
(saved next to this file), so later runs start without asking. Absolute pointer positions are given in the
screen-cast stream's coordinates, which is why a monitor stream is selected too (nothing is recorded).
"""
import os, random, string
import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.path.join(HERE, ".portal_token")
DEST, PATH = "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop"
RD, SC = "org.freedesktop.portal.RemoteDesktop", "org.freedesktop.portal.ScreenCast"
BTN_LEFT = 0x110
KEYBOARD, POINTER = 1, 2


class PortalError(RuntimeError):
    pass


class Pointer:
    def __init__(self, timeout=120):
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.sender = self.bus.get_unique_name()[1:].replace(".", "_")
        self.timeout = timeout
        res = self._request(RD, "CreateSession", lambda o: GLib.Variant("(a{sv})", (o,)),
                            {"session_handle_token": GLib.Variant("s", self._tok())})
        self.session = res["session_handle"]
        opts = {"types": GLib.Variant("u", KEYBOARD | POINTER), "persist_mode": GLib.Variant("u", 2)}
        if os.path.exists(TOKEN_FILE):
            opts["restore_token"] = GLib.Variant("s", open(TOKEN_FILE).read().strip())
        self._request(RD, "SelectDevices", lambda o: GLib.Variant("(oa{sv})", (self.session, o)), opts)
        self._request(SC, "SelectSources", lambda o: GLib.Variant("(oa{sv})", (self.session, o)),
                      {"types": GLib.Variant("u", 1), "multiple": GLib.Variant("b", False)})
        res = self._request(RD, "Start", lambda o: GLib.Variant("(osa{sv})", (self.session, "", o)), {})
        if res.get("restore_token"):
            with open(TOKEN_FILE, "w") as f:
                f.write(res["restore_token"])
        streams = res.get("streams") or []
        if not streams:
            raise PortalError("the portal gave no screen stream, so absolute pointer moves are impossible")
        self.node, props = streams[0]
        self.size = tuple(props.get("size", (0, 0)))  # stream size: the coordinate space for moves

    def _tok(self):
        return "inkpaint_" + "".join(random.choices(string.ascii_lowercase, k=8))

    def _request(self, iface, method, args, opts):
        """Portal calls answer through a Response signal on a Request object; wait for it."""
        tok = self._tok()
        opts = dict(opts, handle_token=GLib.Variant("s", tok))
        path = f"/org/freedesktop/portal/desktop/request/{self.sender}/{tok}"
        loop, out = GLib.MainLoop(), {}

        def on_response(_c, _s, _p, _i, _sig, params):
            out["code"], out["results"] = params.unpack()
            loop.quit()
        sub = self.bus.signal_subscribe(DEST, "org.freedesktop.portal.Request", "Response", path, None,
                                        Gio.DBusSignalFlags.NO_MATCH_RULE, on_response)
        try:
            self.bus.call_sync(DEST, PATH, iface, method, args(opts), None, Gio.DBusCallFlags.NONE, -1, None)
            GLib.timeout_add_seconds(self.timeout, loop.quit)
            loop.run()
        finally:
            self.bus.signal_unsubscribe(sub)
        if "code" not in out:
            raise PortalError(f"no answer to {method} within {self.timeout}s (was the permission dialog left open?)")
        if out["code"] != 0:
            if method == "Start" and os.path.exists(TOKEN_FILE):
                os.remove(TOKEN_FILE)  # a stale token: ask again next time
            raise PortalError(f"{method} was refused (code {out['code']}): allow remote interaction to use the cursor")
        return out["results"]

    def _call(self, method, sig, *args):
        self.bus.call_sync(DEST, PATH, RD, method, GLib.Variant(sig, (self.session, {}) + args),
                           None, Gio.DBusCallFlags.NONE, -1, None)

    def move(self, x, y):
        if not (0 <= x < self.size[0] and 0 <= y < self.size[1]):
            raise PortalError(f"pointer position {x:.0f},{y:.0f} is outside the reachable area {self.size}")
        self._call("NotifyPointerMotionAbsolute", "(oa{sv}udd)", self.node, float(x), float(y))

    def button(self, down, button=BTN_LEFT):
        self._call("NotifyPointerButton", "(oa{sv}iu)", button, 1 if down else 0)

    def key(self, keysym, down):
        self._call("NotifyKeyboardKeysym", "(oa{sv}iu)", keysym, 1 if down else 0)

    def tap(self, keysym):
        self.key(keysym, True)
        self.key(keysym, False)

    def close(self):
        try:
            self.bus.call_sync(DEST, self.session, "org.freedesktop.portal.Session", "Close", None, None,
                               Gio.DBusCallFlags.NONE, -1, None)
        except GLib.Error:
            pass


if __name__ == "__main__":  # quick test: draws a small square path with the pointer
    import time
    p = Pointer()
    print("stream size", p.size)
    cx, cy = p.size[0] / 2, p.size[1] / 2
    for x, y in [(cx - 100, cy - 100), (cx + 100, cy - 100), (cx + 100, cy + 100), (cx - 100, cy + 100), (cx, cy)]:
        p.move(x, y)
        time.sleep(0.3)
    p.close()
