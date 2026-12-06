#!/usr/bin/env python3
"""Make the architect review's header: a Braille line drawing traced from a photo, with a tagline.

    python3 make_header.py PHOTO [--out ~/.claude/architect-header.txt] [--preview header.png]

Needs: pip install "rembg[cpu]" scikit-image opencv-python pillow numpy (the first run downloads the matting
model, about 1 GB). The photo and the header it makes stay on your machine: neither belongs in this repo.

Steps:
1. Cut the people out of the background (BiRefNet portrait matting).
2. Enlarge each head about its chin (features.json: settings.head_scale, faces[].head), so the faces get enough
   dots for glasses, eyes and a mouth to read.
3. Trace edges (Canny on a smoothed image) plus the cut-out's outline, then clear the traced lines inside each head,
   next to each jaw and over the hands, and draw what features.json holds instead: glasses, pupils, brows, nose,
   mustache, mouth, jaw, hair hatching, collars, ties, suspenders, arms, hands and a desk edge.
4. Sample that drawing at the positions where the Claude desktop app actually draws Braille dots (measured from a
   screenshot: a column is 12 px, a row 25.7 px, the dots of a cell 4.25 px apart; see APP below). Each dot takes
   the share of ink in its own patch of screen. Sampling on the real, uneven dot grid keeps the proportions right
   and lets features land on whole cells.
5. Pack each 2x4 block of dots into one Braille character (blanks are U+2800, not spaces, so one font draws every
   line and the columns stay aligned), and add the tagline, centred for the app's narrower letters.

64 columns fit the app's chat pane, which wraps Braille past about 68.
"""
import argparse, json, os
import cv2
import numpy as np
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
BITS = {(0, 0): 0x01, (1, 0): 0x02, (2, 0): 0x04, (0, 1): 0x08, (1, 1): 0x10, (2, 1): 0x20, (3, 0): 0x40, (3, 1): 0x80}
BLANK = chr(0x2800)
# The Claude desktop app: column width and row height (px), dot offsets in a cell, width of a letter (px).
APP = dict(col=12.0, row=25.7, dx=(0.0, 4.25), dy=(0.0, 4.25, 8.5, 12.75), letter=10.2)


def cutout(photo):
    """The matting model's alpha: 255 where a person is."""
    from rembg import new_session, remove
    return np.array(remove(Image.open(photo).convert("RGB"), session=new_session("birefnet-portrait")))[:, :, 3]


def poly(points, pad):
    return np.array([(x, y + pad) for x, y in points], np.int32)


def enlarge_heads(photo, alpha, faces, k, pad):
    """Pad the photo on top and paste each head back k times larger about its chin.

    Returns the new photo and alpha, and per head its affine matrix and the mask it covers."""
    ph = cv2.copyMakeBorder(photo, pad, 0, 0, 0, cv2.BORDER_CONSTANT, value=(0, 0, 0))
    al = cv2.copyMakeBorder(alpha, pad, 0, 0, 0, cv2.BORDER_CONSTANT, value=0)
    al0, ph0 = al.copy(), ph.copy()
    for f in faces:  # collar tips that would poke up beside the bigger jaw
        for p in f["head"].get("clearbody", []):
            cm = np.zeros_like(al)
            cv2.fillPoly(cm, [poly(p, pad)], 255)
            al[cm > 0] = 0
            ph[cm > 0] = 0
    out_p, out_a, heads = ph.copy(), al.copy(), []
    for f in faces:
        h = f["head"]
        ex, ey, ea, eb = h["ellipse"]
        ax, ay = h["anchor"][0], h["anchor"][1] + pad
        em = np.zeros_like(al)
        cv2.ellipse(em, (ex, ey + pad), (ea, eb), 0, 0, 360, 255, -1)
        jm = np.zeros_like(al)
        cv2.fillPoly(jm, [poly(h["top"] + h["jaw"][::-1] + h["side"], pad)], 255)
        hm = np.minimum(np.minimum(al0, em), jm)
        M = np.float32([[k, 0, ax - k * ax], [0, k, ay - k * ay]])
        size = (ph.shape[1], ph.shape[0])
        wp = cv2.warpAffine(ph0, M, size, flags=cv2.INTER_CUBIC)
        wm = cv2.warpAffine(hm, M, size)
        out_p[wm > 128] = wp[wm > 128]
        out_a = np.maximum(out_a, wm)
        heads.append((M, wm))
    return out_p, out_a, heads


def draw(photo, alpha, heads, spec, w=3):
    """The ink: 1.0 where a line or fill goes, in the padded photo's pixels."""
    pad, st = spec["settings"]["pad"], spec["settings"]
    gray = cv2.cvtColor(photo, cv2.COLOR_BGR2GRAY)
    m = (alpha > 128).astype(np.uint8) * 255
    g = cv2.bilateralFilter(cv2.bilateralFilter(gray, 9, 60, 9), 9, 60, 9)
    e = cv2.Canny(g, 60, 150)
    e[cv2.erode(m, np.ones((9, 9), np.uint8)) == 0] = 0
    outline = cv2.morphologyEx(m, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8))
    e = cv2.dilate(np.maximum(e, outline), np.ones((w, w), np.uint8))
    outline = cv2.dilate(outline, np.ones((w, w), np.uint8))
    band = st.get("band", 0)
    for _, hm in heads:
        head = (hm > 128).astype(np.uint8)
        e[cv2.erode(head, np.ones((15, 15), np.uint8)) > 0] = 0  # the face is drawn by hand
        if band:  # beside the lower head: keep only the outline (no collar edges)
            ys = np.where(head)[0]
            ring = cv2.dilate(head, np.ones((band, band), np.uint8)) - head
            ring[: int(ys.min() + 0.6 * (ys.max() - ys.min()))] = 0
            e[ring > 0] = outline[ring > 0]
    for (M, _), f in zip(heads, spec["faces"]):
        k = float(M[0, 0])

        def P(p, M=M):
            return int(round(M[0, 0] * p[0] + M[0, 2])), int(round(M[1, 1] * (p[1] + pad) + M[1, 2]))

        if "clear" in f:
            cx, cy, rx, ry = f["clear"]
            cv2.ellipse(e, P((cx, cy)), (int(rx * k), int(ry * k)), 0, 0, 360, 0, -1)
        for item in f.get("fill", []):
            cv2.fillPoly(e, [np.array([P(p) for p in item], np.int32)], 255)
        for item in f.get("line", []):
            cv2.polylines(e, [np.array([P(p) for p in item["pts"]], np.int32)], False, 255, item.get("w", w + 1))
        for cx, cy, rx, ry, angle, *wd in f.get("ellipse", []):
            cv2.ellipse(e, P((cx, cy)), (int(rx * k), int(ry * k)), angle, 0, 360, 255, wd[0] if wd else w + 1)
        for xa, ya, xb, yb, *wd in f.get("frame", []):
            c = 10
            pts = [(xa + c, ya), (xb - c, ya), (xb, ya + c), (xb, yb - c), (xb - c, yb), (xa + c, yb), (xa, yb - c),
                   (xa, ya + c)]
            cv2.polylines(e, [np.array([P(p) for p in pts], np.int32)], True, 255, wd[0] if wd else w + 1)
        for x, y, *r in f.get("dot", []):
            cv2.circle(e, P((x, y)), int((r[0] if r else 5) * k), 255, -1)
    if spec.get("bodyclear"):
        cm = np.zeros_like(gray)
        for p in spec["bodyclear"]:
            cv2.fillPoly(cm, [poly(p, pad)], 255)
        e[cm > 0] = outline[cm > 0]
    for x0, y0, x1, y1, thr in spec.get("darkfill", []):
        dm = np.zeros_like(gray)
        dm[y0 + pad:y1 + pad, x0:x1] = (gray[y0 + pad:y1 + pad, x0:x1] < thr) * 255
        for _, hm in heads:
            dm[hm > 128] = 0
        dm = cv2.morphologyEx(dm, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
        e = np.maximum(e, cv2.morphologyEx(dm, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8)))
    for item in spec.get("body", []):
        cv2.polylines(e, [poly(item["pts"], pad)], item.get("closed", False), 255, item.get("w", 4))
    hair = np.zeros_like(gray)
    for (M, _), f in zip(heads, spec["faces"]):
        hm = np.zeros_like(gray)
        for p in f.get("hair", []):
            pts = [(int(round(M[0, 0] * x + M[0, 2])), int(round(M[1, 1] * (y + pad) + M[1, 2]))) for x, y in p]
            cv2.fillPoly(hm, [np.array(pts, np.int32)], 255)
        hm[gray > f.get("hairt", 95)] = 0
        hair = np.maximum(hair, hm)
    hair[alpha < 128] = 0
    hatch = np.zeros_like(gray)
    sp = st.get("hair_spacing", 22)
    for c in range(-gray.shape[0], gray.shape[1], sp):
        cv2.line(hatch, (c, gray.shape[0]), (c + gray.shape[0], 0), 255, 4)
    return np.maximum(e, np.minimum(hair, hatch)) / 255.0


def sample(ink, crop, cols):
    """Each dot's share of ink, over its own patch of the screen where the app draws it."""
    x0, y0, x1, y1 = crop
    s = cols * APP["col"] / (x1 - x0)  # screen px per photo px
    rows = int((y1 - y0) * s / APP["row"])
    y1 = y0 + int(round(rows * APP["row"] / s))
    xs = np.array([c * APP["col"] + o + 2 for c in range(cols) for o in APP["dx"]])
    ys = np.array([r * APP["row"] + o + 4 for r in range(rows) for o in APP["dy"]])

    def bounds(p):
        return np.concatenate([[p[0] - 3], (p[1:] + p[:-1]) / 2, [p[-1] + 3]])

    bx, by = bounds(xs), bounds(ys)
    up = 3
    big = cv2.resize(ink[y0:y1, x0:x1].astype(np.float32), (int(cols * APP["col"] * up), int(rows * APP["row"] * up)),
                     interpolation=cv2.INTER_AREA if s * up < 1 else cv2.INTER_LINEAR)
    out = np.zeros((len(ys), len(xs)), np.float32)
    for i in range(len(ys)):
        a, b = int(max(0, by[i]) * up), int(min(rows * APP["row"], by[i + 1]) * up)
        band = big[a:max(b, a + 1)]
        for j in range(len(xs)):
            c, d = int(max(0, bx[j]) * up), int(min(cols * APP["col"], bx[j + 1]) * up)
            out[i, j] = band[:, c:max(d, c + 1)].mean()
    return out


def braille(dots):
    rows = ["".join(chr(0x2800 + sum(bit for (dy, dx), bit in BITS.items() if dots[r * 4 + dy, c * 2 + dx]))
                    for c in range(dots.shape[1] // 2)) for r in range(dots.shape[0] // 4)]
    while rows and not rows[0].strip(BLANK):
        rows.pop(0)
    while rows and not rows[-1].strip(BLANK):
        rows.pop()
    left = min(len(r) - len(r.lstrip(BLANK)) for r in rows)
    return [r[left:].rstrip(BLANK) for r in rows]


def preview(lines, path, scale=2):
    """A PNG of the header as the app draws it: light dots on the dark theme, at the measured spacing."""
    from PIL import ImageDraw
    cols = max(map(len, lines))
    im = Image.new("RGB", (int((cols * APP["col"] + 24) * scale), int((len(lines) * APP["row"] + 24) * scale)),
                   (24, 24, 24))
    dr = ImageDraw.Draw(im)
    for r, line in enumerate(lines):
        for c, ch in enumerate(line):
            v = ord(ch) - 0x2800
            if not 0 <= v < 256:
                continue
            for (dy, dx), bit in BITS.items():
                if v & bit:
                    x = (12 + c * APP["col"] + 2 + APP["dx"][dx]) * scale
                    y = (12 + r * APP["row"] + 6 + APP["dy"][dy]) * scale
                    dr.ellipse([x - 1.05 * scale, y - 1.05 * scale, x + 1.05 * scale, y + 1.05 * scale],
                               fill=(215, 215, 215))
    im.save(path)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("photo")
    ap.add_argument("--out", default=os.path.expanduser("~/.claude/architect-header.txt"))
    ap.add_argument("--features", default=os.path.join(HERE, "features.json"))
    ap.add_argument("--mask", help="a saved cutout alpha (PNG), to skip the matting model")
    ap.add_argument("--preview", help="also write a PNG of how the app draws it")
    a = ap.parse_args()
    spec = json.load(open(a.features))
    st = spec["settings"]
    photo = cv2.cvtColor(np.array(Image.open(a.photo).convert("RGB")), cv2.COLOR_RGB2BGR)
    alpha = cv2.imread(a.mask, 0) if a.mask else cutout(a.photo)
    big_photo, big_alpha, heads = enlarge_heads(photo, alpha, spec["faces"], st["head_scale"], st["pad"])
    ink = draw(big_photo, big_alpha, heads, spec)
    crop = (0, st["top"], photo.shape[1], st["pad"] + st["bottom"])
    rows = braille(sample(ink, crop, st["cols"]) > st["threshold"])
    if st.get("tagline"):
        width = max(map(len, rows)) * APP["col"] / APP["letter"]
        rows += ["", " " * int(round((width - len(st["tagline"])) / 2)) + st["tagline"]]
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    with open(a.out, "w", encoding="utf-8") as f:
        f.write("\n".join(rows) + "\n")
    if a.preview:
        preview(rows, a.preview)
    print(f"{a.out}: {len(rows)} rows x {max(map(len, rows))} columns")


if __name__ == "__main__":
    main()
