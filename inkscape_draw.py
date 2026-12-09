"""Paint a planned job into Inkscape with the real mouse pointer, stroke by stroke, layer by layer.

python3 inkpaint/inkscape_draw.py JOB_ID [--from-layer 1] [--to-layer N] [--delay 0.004]

How it works (Wayland, GNOME):
- the pointer is moved through the RemoteDesktop portal (portal.py); GNOME asks once for permission;
- Inkscape runs as its own instance (--app-id-tag=inkpaint) with a private profile in inkpaint/inkscape-profile,
  so your own Inkscape settings are untouched. That profile turns Pencil smoothing off and drag tolerance to 0,
  so every stroke lands where it is drawn;
- colour and width are set through Inkscape's D-Bus actions: each layer holds a small "swatch" stroke off the page;
  it is given the step's colour and width, copied, and pasted as style onto itself, which makes it the style the
  Pencil draws with (this uses the clipboard). Selecting it also makes its layer the one being drawn into;
- one calibration stroke, read back with `inkscape --active-window --actions=query-...`, maps the screen to the page.

Pause: switch to any other window (Alt+Tab); drawing resumes when Inkscape is the active window again.
Stop: the Stop button on the web page, or Ctrl+C here. Progress goes to jobs/ID/draw_status.json.
"""
import argparse, json, os, re, shutil, signal, subprocess, sys, time
import gi
gi.require_version("Atspi", "2.0")
from gi.repository import Gio, GLib, Atspi

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from portal import Pointer, PortalError  # noqa: E402

JOBS = os.path.join(HERE, "jobs")
PROFILE = os.path.join(HERE, "inkscape-profile")
TAG = "inkpaint"
BUS_NAME = f"org.inkscape.Inkscape.{TAG}"
APP_PATH = f"/org/inkscape/Inkscape/{TAG}"
ESC = 0xFF1B


class Stop(Exception):
    pass


class Status:
    def __init__(self, job_dir):
        self.path = os.path.join(job_dir, "draw_status.json")
        self.ctrl = os.path.join(job_dir, "draw_ctrl")
        self.data = dict(state="starting", message="", done=0, total=0, layer=0, step=0, started=time.time(), pid=os.getpid())
        if os.path.exists(self.ctrl):
            os.remove(self.ctrl)

    def set(self, **kw):
        self.data.update(kw, updated=time.time())
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.data, f)
        os.replace(tmp, self.path)
        if "message" in kw and kw["message"]:
            print(kw["message"], flush=True)

    def stop_requested(self):
        return os.path.exists(self.ctrl) and open(self.ctrl).read().strip() == "stop"


# ---------------------------------------------------------------- Inkscape

def ensure_profile():
    """A private Inkscape profile: created by one start of Inkscape, then patched."""
    prefs = os.path.join(PROFILE, "preferences.xml")
    if not os.path.exists(prefs):
        os.makedirs(PROFILE, exist_ok=True)
        env = dict(os.environ, INKSCAPE_PROFILE_DIR=PROFILE)
        p = subprocess.Popen(["inkscape", f"--app-id-tag={TAG}-init"], env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(60):
            time.sleep(0.5)
            if os.path.exists(prefs):
                break
        time.sleep(2)
        p.terminate()
        p.wait(10)
        if not os.path.exists(prefs):
            raise SystemExit("Inkscape did not create its preferences file")
    s = open(prefs).read()
    s = re.sub(r'(<eventcontext id="pencil"[^>]*?)tolerance="[^"]*"', r'\1tolerance="0"', s)        # no smoothing
    s = re.sub(r'(<eventcontext id="pencil"[^>]*?)usecurrent="[^"]*"', r'\1usecurrent="1"', s)      # last used style
    s = re.sub(r'<group id="dragtolerance" value="[^"]*"/>', '<group id="dragtolerance" value="0"/>', s)
    s = re.sub(r'(<group id="boot"[^>]*?)enabled="[^"]*"', r'\1enabled="0"', s)                      # no welcome screen
    with open(prefs, "w") as f:
        f.write(s)


class Inkscape:
    def __init__(self, svg):
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        if self.running():
            raise SystemExit("an InkPaint Inkscape window is already open: close it first")
        env = dict(os.environ, INKSCAPE_PROFILE_DIR=PROFILE)
        self.proc = subprocess.Popen(["inkscape", f"--app-id-tag={TAG}", svg], env=env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        for _ in range(120):
            time.sleep(0.5)
            if self.running() and self.window_exists():
                break
        else:
            raise SystemExit("Inkscape did not start")
        time.sleep(2)  # let the window settle

    def running(self):
        r = self.bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "NameHasOwner",
                               GLib.Variant("(s)", (BUS_NAME,)), None, 0, -1, None)
        return r.unpack()[0]

    def window_exists(self):
        try:
            self.bus.call_sync(BUS_NAME, APP_PATH + "/window/1", "org.gtk.Actions", "List", None, None, 0, 2000, None)
            return True
        except GLib.Error:
            return False

    def act(self, name, arg=None, win=False):
        params = [GLib.Variant("s", arg)] if arg is not None else []
        self.bus.call_sync(BUS_NAME, APP_PATH + ("/window/1" if win else ""), "org.gtk.Actions", "Activate",
                           GLib.Variant("(sava{sv})", (name, params, {})), None, 0, 10000, None)

    def query(self, actions):
        """Run actions in the open window and return what they print (query-x etc.)."""
        r = subprocess.run(["inkscape", f"--app-id-tag={TAG}", "--active-window", f"--actions={actions}"],
                           capture_output=True, text=True, timeout=60, env=dict(os.environ, INKSCAPE_PROFILE_DIR=PROFILE))
        return [l for l in r.stdout.splitlines() if l.strip()]

    def active(self):
        """Is the Inkscape window the focused one? (AT-SPI; True if that cannot be told.)"""
        try:
            d = Atspi.get_desktop(0)
            for i in range(d.get_child_count()):
                app = d.get_child_at_index(i)
                if app is None or app.get_process_id() != self.proc.pid:
                    continue
                for j in range(app.get_child_count()):
                    if app.get_child_at_index(j).get_state_set().contains(Atspi.StateType.ACTIVE):
                        return True
                return False
        except Exception:
            pass
        return True

    def tool(self):
        r = self.bus.call_sync(BUS_NAME, APP_PATH + "/window/1", "org.gtk.Actions", "Describe",
                               GLib.Variant("(s)", ("tool-switch",)), None, 0, 5000, None)
        state = r.unpack()[0][2]
        return state[0] if state else None

    def set_style(self, swatch, hexc, width, cap="round"):
        """Make the Pencil draw with this colour and width, into the swatch's layer."""
        join = "miter" if cap == "butt" else "round"  # a path the Pencil closes then still ends flat
        self.act("select-by-id", swatch)
        self.act("object-set-attribute", f"style,fill:none;stroke:#{hexc};stroke-width:{width:g};"
                                         f"stroke-linecap:{cap};stroke-linejoin:{join}")
        self.act("copy")
        self.act("paste-style")
        self.act("select-clear")


def live_svg(job, layers, path):
    """Blank page with one empty Inkscape layer per paint layer, each with its swatch stroke off the page,
    and an invisible rectangle the view is zoomed to when painting tile by tile."""
    W, H = job["width"], job["height"]
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape" '
           f'xmlns:sodipodi="http://sodipodi.sourceforge.net/DTD/sodipodi-0.dtd" width="{W}px" height="{H}px" '
           f'viewBox="0 0 {W} {H}">',
           f'<sodipodi:namedview pagecolor="#ffffff" inkscape:document-units="px" inkscape:current-layer="layer1"/>',
           f'<g inkscape:groupmode="layer" id="paper" inkscape:label="0 Paper" sodipodi:insensitive="true">'
           f'<rect width="{W}" height="{H}" fill="#ffffff"/></g>']
    for i, L in enumerate(layers, 1):
        out.append(f'<g inkscape:groupmode="layer" id="layer{i}" inkscape:label="{i} {L["name"]} ({L["brush"]:g}px)">'
                   f'<path id="swatch{i}" d="M -40 {8 * i} h 20" style="fill:none;stroke:#888888;stroke-width:2"/></g>')
    out.append(f'<g inkscape:groupmode="layer" id="inkpaint-tools" inkscape:label="InkPaint (delete me)">'
               f'<rect id="zoomrect" x="0" y="0" width="{W}" height="{H}" style="fill:none;stroke:none"/></g>')
    out.append("</svg>")
    with open(path, "w") as f:
        f.write("\n".join(out))


def clip(p0, p1, box):
    """Liang-Barsky: the part of segment p0-p1 inside box (x0, y0, x1, y1), or None."""
    (x0, y0), (x1, y1) = p0, p1
    dx, dy, t0, t1 = x1 - x0, y1 - y0, 0.0, 1.0
    for p, q in ((-dx, x0 - box[0]), (dx, box[2] - x0), (-dy, y0 - box[1]), (dy, box[3] - y0)):
        if p == 0:
            if q < 0:
                return None
        else:
            t = q / p
            if p < 0:
                t0 = max(t0, t)
            else:
                t1 = min(t1, t)
    if t0 > t1 or (t0 == t1 and (dx or dy)):
        return None
    return (x0 + dx * t0, y0 + dy * t0), (x0 + dx * t1, y0 + dy * t1)


def geometry(seg, w):
    """Where the Pencil has to go for one planned stroke, in page coordinates, and the line cap to use.
    Thin brushes are drawn with flat (butt) ends stretched by half the width, which covers exactly the same
    pixels as the planned square caps but never makes a path shorter than 1 px (the Pencil closes those)."""
    x0, y0, x1, y1 = seg
    if w <= 1.5:
        cx0, cy0, cx1, cy1 = x0 + 0.5, y0 + 0.5, x1 + 0.5, y1 + 0.5
        L = ((cx1 - cx0) ** 2 + (cy1 - cy0) ** 2) ** 0.5
        ux, uy = ((cx1 - cx0) / L, (cy1 - cy0) / L) if L else (1.0, 0.0)
        h = w / 2
        return (cx0 - ux * h, cy0 - uy * h), (cx1 + ux * h, cy1 + uy * h), "butt"
    return (x0, y0), (x1, y1), "round"


# ---------------------------------------------------------------- drawing

class Painter:
    MIN_UNITS = 13  # pointer units per page px for thin strokes: the Pencil closes paths shorter than ~10 units

    def __init__(self, ink, ptr, status, delay, W, H):
        self.ink, self.ptr, self.status, self.delay, self.W, self.H = ink, ptr, status, delay, W, H
        self.swatch = "swatch1"
        self.refs, self.zooms = {}, 0  # zoom level -> calibrated mapping of a tile centre

    def wait(self, t=None):
        time.sleep(self.delay if t is None else t)

    def calibrate(self, centre=None):
        """Draw one diagonal stroke and read back where it landed on the page: maps pointer units to page px."""
        sw, sh = self.ptr.size
        cx, cy = centre or (sw / 2, sh / 2)
        a, b = (cx - 120, cy - 90), (cx + 120, cy + 90)
        self.ink.act("select-clear")
        self.ink.set_style(self.swatch, "ff00ff", 0.01)
        self.wait(0.3)
        self.drag(a, b, steps=12, pause=0.02)
        self.wait(0.6)
        out = self.ink.query("query-x;query-y;query-width;query-height")
        nums = [float(v.split(",")[0]) for v in out[-4:]] if len(out) >= 4 else []
        self.ink.act("delete-selection")
        self.ink.act("select-clear")
        if len(nums) != 4 or nums[2] <= 0 or nums[3] <= 0:
            raise SystemExit(f"calibration stroke not found (Inkscape said {out!r}); is the Pencil tool active?")
        x, y, w, h = nums
        self.sx, self.sy = w / (b[0] - a[0]), h / (b[1] - a[1])  # page px per pointer unit
        self.ox, self.oy = x - a[0] * self.sx, y - a[1] * self.sy
        if abs(self.sx / self.sy - 1) > 0.05:
            raise SystemExit(f"calibration looks wrong (x/y scale {self.sx:.3f}/{self.sy:.3f})")
        return 1 / self.sx

    def screen(self, x, y):
        return (x - self.ox) / self.sx, (y - self.oy) / self.sy

    def page(self, u, v):
        return u * self.sx + self.ox, v * self.sy + self.oy

    def fit_page(self):
        """Whole page in view, inside the part of the screen the pointer can reach. Remembers that screen box:
        it is known to be visible canvas, so tiles are later painted only inside it."""
        sw, sh = self.ptr.size
        self.ink.act("canvas-zoom-page", win=True)
        time.sleep(0.5)
        for _ in range(6):
            units = self.calibrate()
            tl, br = self.screen(0, 0), self.screen(self.W, self.H)
            print(f"page view: 1 page px = {units:.2f} pointer units, page at {tl[0]:.0f},{tl[1]:.0f} to {br[0]:.0f},{br[1]:.0f}",
                  flush=True)
            if 2 <= tl[0] and 2 <= tl[1] and br[0] <= sw - 2 and br[1] <= sh - 2:
                self.fit_units, self.safe = units, (tl[0] + 4, tl[1] + 4, br[0] - 4, br[1] - 4)
                return
            self.ink.act("canvas-zoom-out", win=True)
            time.sleep(0.5)
        raise SystemExit("could not fit the page where the pointer can reach: maximise the Inkscape window")

    def zoom_tile(self, box, units):
        """Zoom so that `units` pointer units are one page px, centred on the tile; return the tile's paintable box."""
        k = self.fit_units / units
        cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
        w, h = self.W * k, self.H * k
        self.ink.act("select-by-id", "zoomrect")
        for attr, v in (("x", cx - w / 2), ("y", cy - h / 2), ("width", w), ("height", h)):
            self.ink.act("object-set-attribute", f"{attr},{v:.4f}")
        self.ink.act("canvas-zoom-selection", win=True)
        self.ink.act("select-clear")
        time.sleep(0.4)
        ref = self.refs.get(round(units, 4))
        self.zooms += 1
        if ref and self.zooms % 8:  # same zoom as a calibrated tile: the tile centre lands on the same screen point
            self.sx, self.sy, scx, scy = ref
            self.ox, self.oy = cx - scx * self.sx, cy - scy * self.sy
        else:
            sc = ((self.safe[0] + self.safe[2]) / 2, (self.safe[1] + self.safe[3]) / 2)
            if ref:  # every 8th tile: calibrate anyway and check the prediction
                px, py = cx - ref[2] * ref[0], cy - ref[3] * ref[1]
            self.calibrate(sc)
            scx, scy = self.screen(cx, cy)
            if ref:
                off = max(abs(px - self.ox), abs(py - self.oy))
                print(f"  tile check: predicted view off by {off:.3f} page px", flush=True)
                if off > 0.15:
                    self.refs.pop(round(units, 4), None)  # not reliable: calibrate every tile from now on
                    self.zooms = 0
                    return self._view(box)
            self.refs[round(units, 4)] = (self.sx, self.sy, scx, scy)
        return self._view(box)

    def _view(self, box):
        (px0, py0), (px1, py1) = self.page(self.safe[0], self.safe[1]), self.page(self.safe[2], self.safe[3])
        return max(box[0], px0), max(box[1], py0), min(box[2], px1), min(box[3], py1)

    def drag(self, a, b, steps=2, pause=None):
        p = self.ptr
        p.move(*a); self.wait(pause)
        p.button(True); self.wait(pause)
        for i in range(1, steps + 1):
            t = i / steps
            p.move(a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t); self.wait(pause)
        p.button(False); self.wait(pause)

    def stroke(self, p0, p1):
        a, b = self.screen(*p0), self.screen(*p1)
        if abs(a[0] - b[0]) + abs(a[1] - b[1]) < 1:
            b = (a[0] + 1, a[1])  # a dot: the Pencil needs a little movement to make a path
        self.drag(a, b, steps=2)
        self.ptr.tap(ESC)  # deselect, so the next stroke starts a new path instead of continuing this one
        self.wait()

    def set_style(self, hexc, width, cap):
        time.sleep(0.1)  # let the last stroke finish before the style changes
        self.ink.set_style(self.swatch, hexc, width, cap)
        time.sleep(0.05)

    def check(self):
        if self.status.stop_requested():
            raise Stop()
        if not self.ink.running():
            raise Stop("Inkscape was closed")
        if not self.ink.active():
            self.status.set(state="paused", message="paused: Inkscape is not the active window (click into Inkscape to go on)")
            while not self.ink.active():
                time.sleep(0.5)
                if self.status.stop_requested() or not self.ink.running():
                    raise Stop()
            self.wait(1.0)
            self.status.set(state="drawing", message="resumed")
        if self.ink.tool() != "Pencil":  # e.g. a stray double-click switched tools
            self.ink.act("tool-switch", "Pencil", win=True)
            time.sleep(0.2)


def split(p0, p1, box, minlen=1.5):
    """Cut a stroke into pieces that each fit in a box the size of `box`, none shorter than minlen px."""
    (x0, y0), (x1, y1) = p0, p1
    L = ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5
    side = min(box[2] - box[0], box[3] - box[1]) * 0.9
    n = max(1, int(-(-L // side)))
    if n > 1 and L / n < minlen:
        n = max(1, int(L // minlen))
    return [((x0 + (x1 - x0) * i / n, y0 + (y1 - y0) * i / n), (x0 + (x1 - x0) * (i + 1) / n, y0 + (y1 - y0) * (i + 1) / n))
            for i in range(n)]


def plan_layer(L, pt):
    """Split a layer into tiles at a zoom where its thinnest strokes are long enough on screen.
    Each stroke goes whole to the tile its middle is in; the view is zoomed to that tile plus a margin, so it fits.
    Returns (pointer units per page px or None for the page view, [(tile box, [(hex, [(p0, p1), ...]), ...]), ...])."""
    w = L["brush"]
    pieces = [(st["hex"], [geometry(s, w)[:2] for s in st["segments"]]) for st in L["steps"]]
    if w <= 1.5:
        want = pt.MIN_UNITS
    else:  # wide brushes: dots may close (they are round blobs anyway), but real strokes must stay long enough
        lens = sorted(((p1[0] - p0[0]) ** 2 + (p1[1] - p0[1]) ** 2) ** 0.5 for _, segs in pieces for p0, p1 in segs)
        real = [l for l in lens if l >= 0.5]
        shortest = real[len(real) // 50] if real else w  # ignore the shortest 2%
        want = min(pt.MIN_UNITS, max(pt.MIN_UNITS * 1.2 / max(shortest, 1), 10 / w))
    if want <= pt.fit_units * 1.05:
        return None, [((0, 0, pt.W, pt.H), pieces)]
    sx0, sy0, sx1, sy1 = pt.safe
    view = min(sx1 - sx0, sy1 - sy0) / want  # page px visible at this zoom
    T = max(4, int(view * 0.75))               # tile side; longer strokes are split so they fit the margin
    m = (view - T) / 2 - 0.5                   # how far a stroke may stick out of its tile
    nx, ny = -(-pt.W // T), -(-pt.H // T)
    tiles = {}
    for hexc, segs in pieces:
        for p0, p1 in segs:
            for q0, q1 in split(p0, p1, (0, 0, 2 * m, 2 * m)):
                cx, cy = (q0[0] + q1[0]) / 2, (q0[1] + q1[1]) / 2
                key = (min(ny - 1, max(0, int(cy // T))), min(nx - 1, max(0, int(cx // T))))
                tiles.setdefault(key, {}).setdefault(hexc, []).append((q0, q1))
    out = []
    for (ty, tx) in sorted(tiles):
        box = (tx * T - m, ty * T - m, min(pt.W, (tx + 1) * T) + m, min(pt.H, (ty + 1) * T) + m)
        out.append((box, [(hexc, tiles[(ty, tx)][hexc]) for hexc, _ in pieces if hexc in tiles[(ty, tx)]]))
    return want, out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("job")
    ap.add_argument("--from-layer", type=int, default=1)
    ap.add_argument("--to-layer", type=int, default=0, help="last layer to draw (default: all)")
    ap.add_argument("--delay", type=float, default=0.004, help="pause between mouse events; raise it if strokes go missing")
    a = ap.parse_args()
    d = os.path.join(JOBS, a.job)
    job = json.load(open(os.path.join(d, "summary.json")))
    layers = json.load(open(os.path.join(d, "strokes.json")))
    last = a.to_layer or len(layers)
    todo = [(li, L) for li, L in enumerate(layers, 1) if a.from_layer <= li <= last]
    st = Status(d)
    st.set(state="starting", total=sum(len(s["segments"]) for _, L in todo for s in L["steps"]),
           message="starting Inkscape…")
    if not shutil.which("inkscape"):
        st.set(state="error", message="Inkscape is not installed")
        return 1

    def on_term(*_):
        raise Stop("stopped")
    signal.signal(signal.SIGTERM, on_term)
    ink = ptr = None
    try:
        ensure_profile()
        svg = os.path.join(d, f"{job['name']}-drawn.svg")
        resume = a.from_layer > 1 and os.path.exists(svg) and "zoomrect" in open(svg).read()
        if not resume:  # starting over, or the earlier run finished and removed its tools
            live_svg(job, layers, svg)
        ink = Inkscape(svg)
        st.set(message="asking for pointer control (GNOME may ask you to allow remote interaction)…")
        ptr = Pointer()
        ink.act("tool-switch", "Pencil", win=True)
        time.sleep(0.8)
        pt = Painter(ink, ptr, st, a.delay, job["width"], job["height"])
        pt.fit_page()
        plans = [(li, L) + plan_layer(L, pt) for li, L in todo]
        total = sum(len(c) for *_, tiles in plans for _, here in tiles for _, c in here)
        st.set(state="drawing", total=total, message="drawing")
        done, t0, zoomed = 0, time.time(), False
        for li, L, units, tiles in plans:
            pt.swatch = f"swatch{li}"  # selecting the swatch also makes its layer the one drawn into
            cap = geometry([0, 0, 0, 0], L["brush"])[2]
            if units is None and zoomed:
                pt.fit_page()
                zoomed = False
            for ti, (box, here) in enumerate(tiles):
                pt.check()
                if units:
                    st.set(message=f"layer {li} {L['name']}: zooming to tile {ti + 1}/{len(tiles)}")
                    zoomed = True
                    u = units
                    for _ in range(4):  # Inkscape's zoom margins differ a little: zoom out a bit until the tile fits
                        view = pt.zoom_tile(box, u)
                        if view[2] - view[0] >= box[2] - box[0] - 0.01 and view[3] - view[1] >= box[3] - box[1] - 0.01:
                            break
                        u *= 0.85
                    else:
                        raise SystemExit(f"tile {box} does not fit the zoomed view {view}")
                for si, (hexc, segs) in enumerate(here):
                    pt.set_style(hexc, L["brush"], cap)
                    st.set(layer=li, layer_name=L["name"], step=si + 1, steps=len(here), hex=hexc, brush=L["brush"],
                           tile=ti + 1, tiles=len(tiles),
                           message=f"layer {li} {L['name']}" + (f", tile {ti + 1}/{len(tiles)}" if units else "") +
                                   f": colour {si + 1}/{len(here)} #{hexc}")
                    for k, (p0, p1) in enumerate(segs):
                        pt.stroke(p0, p1)
                        done += 1
                        if k % 25 == 24:
                            pt.check()
                            st.set(done=done, rate=round(done / (time.time() - t0), 1))
                    st.set(done=done, rate=round(done / (time.time() - t0), 1))
        time.sleep(0.5)
        if last == len(layers):  # finished: the swatches and the zoom rectangle were only tools
            for oid in [f"swatch{i}" for i in range(1, len(layers) + 1)] + ["zoomrect"]:
                ink.act("select-by-id", oid)
                ink.act("delete-selection")
        ink.act("select-clear")
        ink.act("canvas-zoom-page", win=True)
        ink.act("document-save", win=True)
        st.set(state="done", done=done, message=f"finished: {done} strokes in {(time.time() - t0) / 60:.1f} min, "
                                                 f"saved {os.path.basename(svg)}")
    except Stop as e:
        if ink:
            ink.act("document-save", win=True)
        st.set(state="stopped", message=(str(e) or "stopped") + "; what is drawn so far is saved")
    except (PortalError, SystemExit) as e:
        st.set(state="error", message=str(e))
        return 1
    except Exception as e:  # report anything else to the page too
        st.set(state="error", message=f"{type(e).__name__}: {e}")
        raise
    finally:
        if ptr:
            try:
                ptr.button(False)
            except Exception:
                pass
            ptr.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
