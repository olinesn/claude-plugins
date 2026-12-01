#!/usr/bin/env python3
"""Make the architect review's header: a Braille line drawing traced from a photo.

    python3 make_header.py PHOTO [--out ~/.claude/architect-header.txt] [--cols 78] [--aspect 1.52]

Needs: pip install "rembg[cpu]" scikit-image opencv-python pillow numpy (the first run downloads the matting
model, about 1 GB). The photo and the header it makes stay on your machine: neither belongs in this repo.

Steps: cut the people out of the background (BiRefNet portrait matting), trace their edges, thin the lines to one
dot, draw the facial features from features.json (photo coordinates), and pack each 2x4 block of dots into one
Braille character. Blanks are U+2800, not spaces, so one font draws every line and the columns stay aligned.
--aspect is a rendered row's height over two columns' width: about 1.52 in the Claude desktop app, which draws
Braille rows about 3x a column's width; about 1.0 in most terminals.
"""
import argparse, json, os
import cv2
import numpy as np
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
BITS = [(0, 0, 0x01), (1, 0, 0x02), (2, 0, 0x04), (0, 1, 0x08), (1, 1, 0x10), (2, 1, 0x20), (3, 0, 0x40), (3, 1, 0x80)]
BLANK = chr(0x2800)


def cutout(photo):
    """255 where a person is, from a matting model."""
    from rembg import new_session, remove
    alpha = np.array(remove(Image.open(photo).convert("RGB"), session=new_session("birefnet-portrait")))[:, :, 3]
    return ((alpha > 128) * 255).astype(np.uint8)


def trace(gray, mask, cols, aspect, lo=70, hi=170, k=6):
    """The people's outlines and inner edges as a dot grid, cols*2 dots wide, lines one dot thick."""
    from skimage.morphology import skeletonize
    dw = cols * 2
    s = dw * k / gray.shape[1]
    g = cv2.resize(gray, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
    mk = cv2.resize(mask, (g.shape[1], g.shape[0]), interpolation=cv2.INTER_NEAREST)
    g = cv2.bilateralFilter(cv2.bilateralFilter(g, 9, 60, 9), 9, 60, 9)  # flatten texture, keep edges
    e = cv2.Canny(g, lo, hi)
    e[cv2.erode(mk, np.ones((7, 7), np.uint8)) == 0] = 0  # no background edges
    e = np.maximum(e, cv2.morphologyEx(mk, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8)))  # the silhouette
    e = cv2.dilate(e, np.ones((3, 3), np.uint8))
    dh_full = int(g.shape[0] * dw / g.shape[1] / aspect)
    small = cv2.resize(e.astype(np.float32) / 255, (dw, dh_full), interpolation=cv2.INTER_AREA)[:dh_full // 4 * 4]
    return skeletonize(small > 0.12).astype(np.uint8)


def draw_features(dots, features, photo_w, aspect):
    sx = dots.shape[1] / photo_w
    sy = sx / aspect
    P = lambda x, y: (int(round(x * sx)), int(round(y * sy)))
    rx = lambda r: max(1, int(round(r * sx)))
    ry = lambda r: max(1, int(round(r * sy)))
    for f in features["faces"]:
        cx, cy, ax, ay = f["clear"]
        cv2.ellipse(dots, P(cx, cy), (rx(ax), ry(ay)), 0, 0, 360, 0, -1)
        for cx, cy, ax, ay, ang in f.get("ellipse", []):
            cv2.ellipse(dots, P(cx, cy), (rx(ax), ry(ay)), ang, 0, 360, 1, 1)
        for xa, ya, xb, yb in f.get("frame", []):
            c = 8
            pts = [(xa + c, ya), (xb - c, ya), (xb, ya + c), (xb, yb - c), (xb - c, yb), (xa + c, yb), (xa, yb - c), (xa, ya + c)]
            cv2.polylines(dots, [np.array([P(*p) for p in pts], np.int32)], True, 1, 1)
        for pts in f.get("line", []):
            cv2.polylines(dots, [np.array([P(*p) for p in pts], np.int32)], False, 1, 1)
        for x, y in f.get("dot", []):
            cv2.circle(dots, P(x, y), 0, 1, -1)
    return dots


def braille(dots):
    rows = []
    for r in range(dots.shape[0] // 4):
        rows.append("".join(chr(0x2800 + sum(bit for dy, dx, bit in BITS if dots[r * 4 + dy, c * 2 + dx]))
                            for c in range(dots.shape[1] // 2)))
    while rows and not rows[0].strip(BLANK):
        rows.pop(0)
    while rows and not rows[-1].strip(BLANK):
        rows.pop()
    left = min(len(r) - len(r.lstrip(BLANK)) for r in rows)
    return [r[left:].rstrip(BLANK) for r in rows]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("photo")
    ap.add_argument("--out", default=os.path.expanduser("~/.claude/architect-header.txt"))
    ap.add_argument("--cols", type=int, default=78, help="width in characters (the desktop app wraps past about 80)")
    ap.add_argument("--aspect", type=float, default=1.52)
    ap.add_argument("--features", default=os.path.join(HERE, "features.json"))
    ap.add_argument("--mask", help="a saved cutout mask (PNG), to skip the matting model")
    a = ap.parse_args()
    gray = np.array(Image.open(a.photo).convert("L"))
    mask = cv2.imread(a.mask, 0) if a.mask else cutout(a.photo)
    dots = trace(gray, mask, a.cols, a.aspect)
    dots = draw_features(dots, json.load(open(a.features)), gray.shape[1], a.aspect)
    rows = braille(dots)
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    with open(a.out, "w", encoding="utf-8") as f:
        f.write("\n".join(rows) + "\n")
    print(f"{a.out}: {len(rows)} rows x {max(map(len, rows))} columns")


if __name__ == "__main__":
    main()
