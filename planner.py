"""Turn any image into layers of brush strokes, coarse to fine.

Each layer compares the target with the canvas painted so far and only paints the cells that are still
wrong, so later layers fix what earlier ones missed. Every layer is split into steps, one per colour,
light colours first so dark detail lands on top. The result is written as an Inkscape SVG: one Inkscape
layer per pass, one sub-layer per colour step.
"""
import io
import numpy as np
from PIL import Image, ImageDraw, ImageFilter

# (fraction of the long side for the grid step, or 0 for a 1 px grid; brush/step ratio; colours;
#  repaint threshold; style; name). The coarse ladder is plan.PASSES (32/16/8/4 px on a 538 px canvas),
#  scaled to the image. The 1 px passes are what make it exact: every pixel that is still off gets painted.
BLOCK = [
    (1 / 16, 1.00, 12, 0, "dab", "Block-in"),
    (1 / 32, 1.25, 20, 22, "dab", "Big shapes"),
    (1 / 64, 1.25, 28, 20, "dab", "Forms"),
    (1 / 128, 1.25, 48, 16, "run", "Detail"),
]
LADDERS = {
    "quick": BLOCK[:3] + [(1 / 128, 1.25, 36, 18, "run", "Detail")],          # + optional ink lines
    "detailed": BLOCK + [(0, 1, 96, 30, "run", "Pixel detail")],
    "exact": BLOCK + [(0, 1, 96, 16, "run", "Pixel detail"), (0, 1, 160, 8, "run", "Final touch")],
}

def load(data, max_side):
    img = Image.open(io.BytesIO(data))
    img = img.convert("RGBA")
    bg = Image.new("RGBA", img.size, "white")  # transparent parts become white paper
    img = Image.alpha_composite(bg, img).convert("RGB")
    s = max_side / max(img.size)
    w, h = max(8, round(img.width * s)), max(8, round(img.height * s))
    return np.asarray(img.resize((w, h), Image.LANCZOS), dtype=np.float32)


def padded(a, step):
    """Pad to a multiple of step by repeating the edge, so the last row/column of cells is not dropped."""
    H, W = a.shape[:2]
    return np.pad(a, ((0, -H % step), (0, -W % step), (0, 0)), mode="edge")


def block_means(a, step):
    a = padded(a, step)
    h, w = a.shape[0] // step, a.shape[1] // step
    return a.reshape(h, step, w, step, a.shape[2]).mean(axis=(1, 3))


def edge_angles(target, step):
    """Per-cell stroke angle that runs along edges (perpendicular to the brightness gradient)."""
    lum = Image.fromarray(target.mean(axis=2).astype(np.uint8)).filter(ImageFilter.GaussianBlur(step / 2))
    gy, gx = np.gradient(np.asarray(lum, dtype=np.float32))
    g = block_means(np.dstack([gx, gy]), step)
    return np.arctan2(g[..., 0], -g[..., 1])


def plan_pass(target, have, step, size, ncol, thr, style, ink_level=None):
    """Steps for one layer: [{"hex", "segments": [[x0, y0, x1, y1], ...]}], light colours first."""
    H, W = target.shape[:2]
    want, got = block_means(target, step), block_means(have, step)
    need = np.linalg.norm(want - got, axis=2) > thr
    if style == "ink":
        need &= want.mean(axis=2) < ink_level
    cells = want[need].round().astype(np.uint8)
    if not len(cells):
        return []
    q = Image.fromarray(cells[None]).quantize(min(ncol, len(cells)), method=Image.Quantize.MEDIANCUT, kmeans=5)
    pal = np.array(q.getpalette()[:ncol * 3]).reshape(-1, 3)
    idx = np.full(need.shape, -1)
    idx[need] = np.asarray(q)[0]
    half, by = (step - 1) // 2, {}  # integer pixel at the cell centre (round() would round halves to even)
    clip = lambda v, lim: int(np.clip(round(v), 0, lim - 1))
    if style == "dab":
        ang, length = edge_angles(target, step), step * 0.7
        for r, c in zip(*np.nonzero(need)):
            x, y = c * step + half, r * step + half
            dx, dy = np.cos(ang[r, c]) * length, np.sin(ang[r, c]) * length
            by.setdefault(int(idx[r, c]), []).append([clip(x - dx, W), clip(y - dy, H), clip(x + dx, W), clip(y + dy, H)])
    else:  # horizontal runs of same-colour cells
        bridge = max(thr, 6) * 0.8  # a run may pass over a cell if its colour would be about right there too
        nc = idx.shape[1]
        for r in range(idx.shape[0]):
            done = np.zeros(nc, bool)
            for c in np.nonzero(need[r])[0]:
                if done[c]:
                    continue
                k, end = idx[r, c], c
                win = slice(c + 1, min(nc, c + 1 + 96))
                close = np.linalg.norm(want[r, win] - pal[k], axis=1) < bridge
                same = need[r, win] & (idx[r, win] == k)
                for j, (s_, ok) in enumerate(zip(same, close), c + 1):
                    if not (s_ or ok):
                        break
                    if s_ or (need[r, j] and ok):
                        end = j  # only end on a cell that needed paint: no tail over already-fine cells
                done[c:end + 1] |= need[r, c:end + 1] & (np.linalg.norm(want[r, c:end + 1] - pal[k], axis=1) < bridge)
                done[c] = True
                y = clip(r * step + half, H)
                by.setdefault(int(k), []).append([clip(c * step + half, W), y, clip(end * step + half, W), y])
    return [{"hex": "%02x%02x%02x" % tuple(pal[k]), "segments": by[k]} for k in sorted(by, key=lambda k: -pal[k].sum())]


def simulate(img, colours, size):
    """Paint the steps onto a PIL image with round brushes, as Inkscape will render them."""
    d = ImageDraw.Draw(img)
    r = size / 2
    for col in colours:
        fill = "#" + col["hex"]
        for x0, y0, x1, y1 in col["segments"]:
            if (x0, y0) != (x1, y1):
                d.line([(x0, y0), (x1, y1)], fill=fill, width=max(1, round(size)))
            for x, y in ((x0, y0), (x1, y1)):
                if size <= 1.5:
                    d.point((x, y), fill=fill)
                else:
                    d.ellipse([x - r, y - r, x + r, y + r], fill=fill)


def plan(data, max_side=600, detail="detailed", ink=True, colours=1.0, progress=None):
    """Plan the whole painting. Returns (target RGB array, layers, list of PIL images after each layer)."""
    target = load(data, max_side)
    H, W = target.shape[:2]
    S = max(H, W)
    ladder = LADDERS.get(detail, LADDERS["detailed"])
    specs = []
    for frac, ratio, ncol, thr, style, name in ladder:
        step = max(1, round(S * frac)) if frac else 1
        if specs and step > specs[-1]["step"] or (frac and specs and step == specs[-1]["step"]):
            continue  # tiny images: skip coarse passes that would not be finer than the last one
        specs.append(dict(step=step, size=max(1.0, round(step * ratio, 1)), ncol=max(2, min(256, round(ncol * colours))),
                          thr=thr, style=style, name=name))
    if ink and specs[-1]["step"] > 1:  # no pixel passes: at least put the dark line work in, 1 px
        lum = target.mean(axis=2)
        level = float(np.clip(np.percentile(lum, 8) + 10, 35, 90))
        specs.append(dict(step=1, size=1.0, ncol=max(2, round(4 * colours)), thr=45, style="ink",
                          name="Ink lines", ink_level=level))
    sim = Image.new("RGB", (W, H), "white")
    layers, shots = [], []
    for i, s in enumerate(specs):
        if progress:
            progress(i, len(specs), s["name"])
        cols = plan_pass(target, np.asarray(sim, dtype=np.float32), s["step"], s["size"], s["ncol"], s["thr"],
                         s["style"], s.get("ink_level"))
        simulate(sim, cols, s["size"])
        err = float(np.abs(np.asarray(sim, dtype=np.float32) - target).mean())
        layers.append(dict(name=s["name"], style=s["style"], brush=s["size"], grid=s["step"],
                           error=round(err, 1), steps=cols))
        shots.append(sim.copy())
    return target, layers, shots


STYLE_HELP = {
    "dab": "short strokes that follow the edges of shapes",
    "run": "horizontal strokes along each row; a stroke runs on while its colour still fits",
    "ink": "1 px dark lines and dots",
}


def to_svg(W, H, layers, title="painting"):
    """Inkscape SVG: one layer per pass (bottom = first), one sub-layer per colour step."""
    out = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape" '
        f'xmlns:sodipodi="http://sodipodi.sourceforge.net/DTD/sodipodi-0.dtd" '
        f'width="{W}px" height="{H}px" viewBox="0 0 {W} {H}">',
        f'<title>{title}</title>',
        '<sodipodi:namedview pagecolor="#ffffff" inkscape:document-units="px"/>',
        f'<g inkscape:groupmode="layer" inkscape:label="0 Paper" sodipodi:insensitive="true">'
        f'<rect width="{W}" height="{H}" fill="#ffffff"/></g>',
    ]
    n = 0
    for li, L in enumerate(layers, 1):
        out.append(f'<g inkscape:groupmode="layer" id="layer{li}" '
                   f'inkscape:label="{li} {L["name"]} ({L["brush"]:g}px)">')
        for st in L["steps"]:
            n += 1
            w = L["brush"]
            d = []
            for x0, y0, x1, y1 in st["segments"]:
                # +0.5 puts a 1 px line on the pixel centre; a zero-length line with round caps is a dot
                ox = 0.5 if w <= 1.5 else 0
                d.append(f"M{x0 + ox:g} {y0 + ox:g}L{x1 + ox:g} {y1 + ox:g}" if (x0, y0) != (x1, y1)
                         else f"M{x0 + ox:g} {y0 + ox:g}h0.01")
            cap = "square" if w <= 1.5 else "round"
            out.append(f'<g inkscape:groupmode="layer" id="step{n}" inkscape:label="Step {n}: #{st["hex"]}">'
                       f'<path fill="none" stroke="#{st["hex"]}" stroke-width="{w:g}" stroke-linecap="{cap}" '
                       f'stroke-linejoin="round" d="{"".join(d)}"/></g>')
        out.append("</g>")
    out.append("</svg>")
    return "\n".join(out)
