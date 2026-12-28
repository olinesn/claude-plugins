# architect review header (generator)

`/architect:review` opens with a header of yours where one exists on the machine running the review: a file for each
kind of review, `~/.claude/architect-header-<standard, approach, deep or audit>.txt`, with `architect-header.txt`
for deep reviews and audits that have none of their own. Quick reviews have none. The plugin ships no header: yours
stays on your machine. Keep it at 1,000 characters or more, blanks included, or the app can cut it (one of 420 never
showed): fill a narrow one's lines with blanks (U+2800).

`make_header.py` makes one from a photo: a Braille line drawing of the people in it with a tagline under it, 64
columns wide, so it fits the Claude desktop app's chat pane (which wraps Braille past about 68 columns).

```bash
pip install "rembg[cpu]" scikit-image opencv-python pillow numpy
python3 dev/architect-header/make_header.py <photo> --out ~/.claude/architect-header.txt --preview header.png
```

`--preview` writes a PNG of the header as the app draws it, so you can check a change without pasting it into a
chat. `--mask alpha.png` reuses a saved cut-out instead of running the matting model again.

## How it works

1. **Cut-out:** a matting model (BiRefNet portrait, through rembg) separates the people from the background.
2. **Bigger heads:** each head is pasted back larger about its chin (`head_scale`, 1.7). At true scale a face is
   about 18 dots wide, too few for glasses, eyes and a mouth to read.
3. **Lines:** traced edges and the cut-out's outline, with the traced lines removed where they turn to clutter
   (inside each head, beside each jaw, over the hands). The strokes in `features.json` are drawn instead.
4. **Sampling on the app's dot grid:** the desktop app draws Braille in a fallback font whose dots are unevenly
   spaced. A column is 12 px and a row 25.7 px, but the dots of one character are only 4.25 px apart, so there are
   gaps between characters. `APP` in `make_header.py` holds those measurements. Each dot takes the share of ink in
   its own patch of screen, so proportions come out right. A feature that falls in the gap between two rows splits
   in half: move it a few pixels in `features.json` (or shift the whole picture with `top`) until it lands on one
   row.
5. **Braille and tagline:** blanks are U+2800, not spaces, so one font draws every line and the columns stay
   aligned. The tagline is centred for the app's letters, which are narrower than its Braille characters.

## features.json

Everything drawn by hand, in pixel coordinates of the 1038x576 source photo. It fits one particular photo: for
another photo, redo it (or empty `faces`, `body`, `bodyclear` and `darkfill` to keep only the traced lines).

- `settings`: `cols` (width), `head_scale`, `pad` (blank rows added above the photo for the bigger heads), `top`
  and `bottom` (the crop of the padded photo), `band` (how far beside each jaw the traced lines are cleared),
  `hair_spacing` (the hatching pitch), `threshold` (the share of ink that lights a dot) and `tagline`.
- `faces[].head`: the head to enlarge: an `ellipse` [cx, cy, rx, ry] cut by the `top`, `jaw` and `side` outline,
  the chin `anchor` it grows from, and `clearbody` polygons removed from the body first (collar tips that would
  stick up beside the bigger jaw).
- `faces[]` strokes, in the photo's coordinates (they grow with the head): `clear` [cx, cy, rx, ry] erases;
  `ellipse` [cx, cy, rx, ry, angle, width]; `frame` [x0, y0, x1, y1, width] (glasses); `line` {pts, w}; `fill`
  (a polygon); `dot` [x, y, r] (pupils); `hair` (polygons, hatched where the photo is darker than `hairt`).
- `body`: lines {pts, w, closed} on the bodies (collars, ties, suspenders, arms, hands, the desk edge).
- `bodyclear`: polygons where traced inner lines are removed and only the outline stays (the hands).
- `darkfill` [x0, y0, x1, y1, threshold]: fills what is darker than the threshold in that box (the suspenders).

## Keep the photo and the header out of this repo

They're yours, and the repo is public.
