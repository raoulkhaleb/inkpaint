"""InkPaint: upload any image, get it planned as layers of brush strokes and an Inkscape file.

python3 inkpaint/server.py [--port 8000]      then open http://localhost:8000
Only needs numpy and Pillow. Inkscape is optional: if it is installed, the page can open the result in it
and render each layer with Inkscape itself.
"""
import argparse, json, os, re, shutil, subprocess, threading, time, uuid
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from PIL import Image
import planner

HERE = os.path.dirname(os.path.abspath(__file__))
JOBS = os.path.join(HERE, "jobs")
STATIC = os.path.join(HERE, "static")
MAX_UPLOAD = 40 * 1024 * 1024
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css", ".png": "image/png",
         ".svg": "image/svg+xml", ".json": "application/json", ".txt": "text/plain; charset=utf-8"}
LOCK = threading.Lock()  # one plan at a time: planning is CPU-bound
DRAW = {"proc": None, "job": None}  # the one Inkscape drawing run (it owns the mouse)


def draw_status(jid):
    p = os.path.join(JOBS, jid, "draw_status.json")
    st = json.load(open(p)) if os.path.exists(p) else {"state": "idle"}
    proc = DRAW["proc"]
    running = proc is not None and proc.poll() is None and DRAW["job"] == jid
    if st.get("state") in ("starting", "drawing", "paused") and not running:
        st["state"], st["message"] = "stopped", "the drawing process ended: " + st.get("message", "")
    st["running"] = running
    st["other"] = DRAW["job"] if proc is not None and proc.poll() is None and DRAW["job"] != jid else None
    return st


def inkscape():
    return shutil.which("inkscape")


def safe_name(s):
    return re.sub(r"[^A-Za-z0-9_-]+", "-", os.path.splitext(s)[0]).strip("-")[:40] or "painting"


def make_job(data, q):
    max_side = min(1200, max(64, int(q.get("max", ["600"])[0])))
    detail = q.get("detail", ["detailed"])[0]
    ink = q.get("ink", ["1"])[0] == "1"
    colours = min(2.0, max(0.25, float(q.get("colours", ["1"])[0])))
    name = safe_name(q.get("name", ["painting"])[0])
    t0 = time.time()
    with LOCK:
        target, layers, shots = planner.plan(data, max_side, detail, ink, colours)
    H, W = target.shape[:2]
    jid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    d = os.path.join(JOBS, jid)
    os.makedirs(d)
    Image.fromarray(target.astype("uint8")).save(os.path.join(d, "target.png"))
    for i, im in enumerate(shots, 1):
        im.save(os.path.join(d, f"layer{i}.png"))
    with open(os.path.join(d, f"{name}.svg"), "w") as f:
        f.write(planner.to_svg(W, H, layers, name))
    with open(os.path.join(d, "strokes.json"), "w") as f:
        json.dump(layers, f, separators=(",", ":"))
    summary = dict(id=jid, name=name, width=W, height=H, svg=f"{name}.svg", seconds=round(time.time() - t0, 1),
                   inkscape=bool(inkscape()),
                   layers=[dict({k: v for k, v in L.items() if k != "steps"},
                                help=planner.STYLE_HELP[L["style"]],
                                steps=[dict(hex=s["hex"], count=len(s["segments"])) for s in L["steps"]])
                           for L in layers])
    with open(os.path.join(d, "summary.json"), "w") as f:
        json.dump(summary, f)
    return summary


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        if not self.path.startswith("/jobs/"):
            print(f"{self.address_string()} {fmt % args}", flush=True)

    def send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def file(self, path, download=False):
        root = os.path.realpath(HERE)
        path = os.path.realpath(path)
        if not path.startswith(root + os.sep) or not os.path.isfile(path):
            return self.send(404, {"error": "not found"})
        extra = {"Content-Disposition": f'attachment; filename="{os.path.basename(path)}"'} if download else {}
        with open(path, "rb") as f:
            self.send(200, f.read(), TYPES.get(os.path.splitext(path)[1], "application/octet-stream"), extra)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path in ("/", "/index.html"):
            return self.file(os.path.join(STATIC, "index.html"))
        if u.path == "/api/status":
            return self.send(200, {"inkscape": bool(inkscape())})
        if u.path == "/api/jobs":
            out = []
            for j in sorted(os.listdir(JOBS), reverse=True)[:30] if os.path.isdir(JOBS) else []:
                p = os.path.join(JOBS, j, "summary.json")
                if os.path.exists(p):
                    s = json.load(open(p))
                    out.append(dict(id=s["id"], name=s["name"], width=s["width"], height=s["height"]))
            return self.send(200, out)
        m = re.fullmatch(r"/api/draw/([\w-]+)", u.path)
        if m:
            return self.send(200, draw_status(m[1]))
        m = re.fullmatch(r"/jobs/([\w-]+)/([\w.-]+)", u.path)
        if m:
            return self.file(os.path.join(JOBS, m[1], m[2]), download="download" in parse_qs(u.query))
        self.send(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/api/plan":
            n = int(self.headers.get("Content-Length", 0))
            if not 0 < n <= MAX_UPLOAD:
                return self.send(400, {"error": "send an image of at most 40 MB"})
            try:
                return self.send(200, make_job(self.rfile.read(n), q))
            except Exception as e:  # PIL raises UnidentifiedImageError etc. for non-images
                return self.send(400, {"error": f"could not plan this image: {e}"})
        m = re.fullmatch(r"/api/open/([\w-]+)", u.path)
        if m:
            exe = inkscape()
            p = os.path.join(JOBS, m[1], "summary.json")
            if not exe:
                return self.send(400, {"error": "Inkscape is not installed: sudo apt install inkscape"})
            if not os.path.exists(p):
                return self.send(404, {"error": "no such painting"})
            svg = os.path.join(JOBS, m[1], json.load(open(p))["svg"])
            subprocess.Popen([exe, svg], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return self.send(200, {"ok": True})
        m = re.fullmatch(r"/api/draw/([\w-]+)/(start|stop)", u.path)
        if m:
            jid, what = m[1], m[2]
            if not os.path.exists(os.path.join(JOBS, jid, "summary.json")):
                return self.send(404, {"error": "no such painting"})
            proc = DRAW["proc"]
            busy = proc is not None and proc.poll() is None
            if what == "stop":
                if busy and DRAW["job"] == jid:
                    with open(os.path.join(JOBS, jid, "draw_ctrl"), "w") as f:
                        f.write("stop")
                return self.send(200, {"ok": True})
            if busy:
                return self.send(409, {"error": "Inkscape is already drawing a painting: stop it first"})
            if not inkscape():
                return self.send(400, {"error": "Inkscape is not installed: sudo apt install inkscape"})
            args = ["python3", "-u", os.path.join(HERE, "inkscape_draw.py"), jid,
                    "--from-layer", str(int(q.get("from", ["1"])[0])), "--to-layer", str(int(q.get("to", ["0"])[0])),
                    "--delay", str(min(0.05, max(0.002, float(q.get("delay", ["0.004"])[0]))))]
            log = open(os.path.join(JOBS, jid, "draw.log"), "w")
            DRAW.update(proc=subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT), job=jid)
            return self.send(200, {"ok": True})
        m = re.fullmatch(r"/api/render/([\w-]+)", u.path)
        if m:  # let Inkscape itself render the finished SVG, to check it looks like the plan
            exe = inkscape()
            p = os.path.join(JOBS, m[1], "summary.json")
            if not exe or not os.path.exists(p):
                return self.send(400, {"error": "Inkscape is not installed" if not exe else "no such painting"})
            d = os.path.join(JOBS, m[1])
            svg = os.path.join(d, json.load(open(p))["svg"])
            r = subprocess.run([exe, svg, "--export-type=png", f"--export-filename={d}/inkscape.png",
                                "--export-background=white"], capture_output=True, text=True, timeout=300)
            if r.returncode:
                return self.send(500, {"error": r.stderr[-500:]})
            return self.send(200, {"png": f"/jobs/{m[1]}/inkscape.png?t={time.time():.0f}"})
        self.send(404, {"error": "not found"})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--host", default="127.0.0.1")
    a = ap.parse_args()
    os.makedirs(JOBS, exist_ok=True)
    print(f"InkPaint on http://localhost:{a.port}  (Inkscape: {inkscape() or 'not installed'})", flush=True)
    ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
