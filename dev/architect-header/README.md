# architect review header (generator)

`/architect:review` opens with a header when `~/.claude/architect-header.txt` exists on the machine running the
review, and with none otherwise. The plugin ships no header: yours stays on your machine.

`make_header.py` makes one from a photo: a Braille line drawing of the people in it, 78 columns wide, so it fits
the Claude desktop app's chat pane (which wraps past about 80).

```bash
pip install "rembg[cpu]" scikit-image opencv-python pillow numpy
python3 dev/architect-header/make_header.py <photo> --out ~/.claude/architect-header.txt
```

- **Proportions:** `--aspect` is a rendered row's height over two columns' width. The default, 1.52, is for the
  desktop app, which draws Braille rows about 3x a column's width. Use about 1.0 for a terminal.
- **Facial features:** `features.json` holds the strokes drawn over the traced faces (glasses, eyes, brows,
  mustache, mouth) in the photo's pixel coordinates. They fit one particular 1038x576 photo: for another photo,
  edit them, or delete the faces to keep only the traced lines.
- **Keep the photo and the header out of this repo:** they're yours, and the repo is public.
