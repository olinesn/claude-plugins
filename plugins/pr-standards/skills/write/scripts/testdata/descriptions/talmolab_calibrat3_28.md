_🤖 This description was written by [Claude Code](https://claude.com/claude-code)._

---

## Why

"Load session" could accept a session file and then leave the screen showing one calibration while Save session and Export calibration.toml wrote another. There were three ways in, each reproduced on `main` (db86149):

1. **A part of the file in the wrong shape.** The extrinsics written as an object keyed by camera (`{"0": {...}, "1": {...}}`), not a list, restored in full and then threw while the screen was redrawn. The app said "Failed to load session" and kept showing its own calibration (preview fx 801.22), but the state held the file's, so Export wrote fx 1001.53 and the file's translations. Other shapes loaded with no message at all: exclusions written as text became a set of single characters, a reference camera the session does not have, a board whose markers are larger than its squares, intrinsics without the per-frame arrays the redraw reads. Of 31 wrong shapes in the new unit test, 29 loaded on `main` and the other 2 were refused without naming the part.
2. **Frame numbers written as text** (`"frame": "12"`, as a tool that kept frames as JSON object or Python dict keys writes them). The detections were keyed by the text and the exclusions by numbers, so nothing matched. The strip and gallery showed 6 frames excluded and the stage said "6 frame(s) excluded — recompute to apply", but Compute intrinsics fitted every camera on all 21 frames (framesExcluded 0).
3. **A file without results** (only the header, or detections but no calibration). It loaded with no message and emptied the state, but the screen was redrawn only for the parts the file had. It still showed "21 sampled", the intrinsics table, a complete TOML preview and an enabled Save session. Save session then wrote a session with no detections, and Export calibration.toml said "Complete intrinsics and extrinsics first." beside the full preview.

A red-team pass on session loading found these, and a verifier confirmed all three on `main`.

## Change

One commit per problem, each with its test.

- **Every part of a session file is checked before anything is applied.** #27 made the restore decode the file before it assigns anything; now that decode step also checks each part against the shape Save session writes:
  - the board (through the same rules as the board form);
  - the detector settings;
  - the sampled frames and both exclusion lists;
  - the reference camera;
  - the detections (one entry per camera, corners for every id);
  - each camera's intrinsics, with every field the stages, overlays and exports read;
  - the extrinsics (a pose or an error) and the relative poses;
  - the bundle adjustment result.

  A part that fails refuses the whole file with a message naming the part, such as "Failed to load session: extrinsics: not a list (an object)", and changes nothing. A part that passes can be drawn, saved and exported. A file without a board now keeps the open board, as a file without detector settings already kept those.
- **Frame numbers are read as numbers.** We chose to convert, not refuse: a whole number written as text (`"12"`) is read as 12. Anything else (`"12.5"`, `"ten"`, -1, a frame listed twice) refuses the file with a message. This covers the detections, the sampled frames and both exclusion lists, so after a restore every frame number is a number.
- **Every stage is redrawn after a load**, whatever the file holds: the detection results (hidden when there are none), the intrinsics table, both exclusion counts, each stage's status, the Compute buttons, the TOML preview, and the Save session and Export buttons. Stage 5 goes back to "Waiting for calibration" when there is no TOML. A file with only the header is still accepted, and it now reads as a session with nothing computed yet.

## Checks run

These were run on a 14-inch MacBook Pro (Apple M2 Pro, 2023) with macOS 26.7, Node 26.10 and Playwright 1.64's headless Chromium, on 8 December. calibrat3's CI has no test job (only the Pages preview), so all of these were run locally, in one run: the new tests on `main`, the new screen test on the second commit, then everything on this PR's head.

New tests, on `main` and on this PR:

| Test | `main` | This PR |
|---|---|---|
| `tests/test-session-save.mjs` (new): 36 wrong shapes | fails: 34 load with no error, 2 are refused without naming the part; a header-only file empties the board; text frame numbers stay text | passes, 5 of 5 tests |
| `tests/test-detection-store.mjs`: frame numbers as text | fails: frames come back as `"0"`, `"10"`, `"20"` | passes |
| `tests/e2e/damaged-session-changes-nothing.mjs`: 15 damaged files through the real Load session input | fails, 15 of 15: 7 load with no error, 1 changes what Save session writes, 1 breaks Save session, 6 are refused without naming the part | passes, 15 of 15, plus the undamaged control |
| `tests/e2e/restored-session-matches-screen.mjs` (new) section 1: frame numbers as text | fails: 6 frames shown excluded, fitted on every camera (framesExcluded 0) | passes, as text and as numbers |
| Same file, section 2: four files loaded over a calibrated session | fails, 4 of 4 (the whole session too: the old extrinsics exclusion count stayed on screen) | passes, 4 of 4 |

The three red-team reproducers and the verifier's two controls, unchanged:

| Reproducer | `main` | This PR |
|---|---|---|
| Extrinsics as an object | fails: "Failed to load session", preview fx 801.22, export fx 1001.53 | passes: refused, naming extrinsics; export matches the preview (801.22) |
| Frame numbers as text | fails: Compute intrinsics uses all 21 frames on all 4 cameras, framesExcluded 0 | passes: 15 used, 6 excluded on every camera |
| Header-only file | fails: screen shows "21 sampled" and a full TOML; Save session writes 0 frames; Export says "Complete intrinsics and extrinsics first." | passes: Save session is off and the detection results are hidden |
| Control: the same extrinsics as a list | passes (loads, fx 1001.53) | passes |
| Control: detections only | passes | passes |

Each commit was also run with its own tests at that commit. The first commit passes `test-session-save.mjs` and the damaged-session test. The second commit passes its unit tests and section 1 of the screen test. It still fails section 2, 4 of 4, until the third commit.

On this PR's head (452ae07), everything else also passed:
- `node tests/run-mjs-tests.mjs` (unit + command-line tests, ffmpeg): 23 of 23 test files.
- `tests/e2e/smoke-pipeline.mjs`: detection, intrinsics, extrinsics, bundle adjustment, the session round trip and worker resizing.
- `tests/e2e/save-to-folder.mjs`.
- `tests/e2e/workers-after-server-drop.mjs`.

Real saved sessions still load: every `.calibrat3.json` on the test machine, 4 files of 8 to 14 cameras, all with bundle adjustment results, passes this PR's checks and restores. They were loaded in Node with this branch's session reader, after the PR was opened.

Other programs on the machine used up to 4.4 cores during part of the run (36 of 303 checks). That affects timings only; none of these checks depends on time.

## Not checked

- Firefox and Safari. The changes are plain JS on the load path, with nothing browser-specific.
- The command line, which never loads a session file.
- Values are checked for type and shape, not for agreement with each other. A file whose `fx` disagrees with its K matrix, or whose rotation vector disagrees with its rotation matrix, is still applied as written. So is a calibration that is consistent but simply wrong.
- The extrinsics' pair counts, pose chain and reference index are not checked. Nothing reads them after a restore: the pose tables and bundle adjustment run only after Compute extrinsics, which replaces them. Save session writes them back as the file had them.
- When some cameras have extrinsics and others do not, Stage 5's status after a load stays as it was before this change.
- Which exclusion list the X key adds to (the one last clicked) is not reset by a load, as before.

## Docs

- `MODULES.md`: the entries for the detection store, session save/restore, app initialization, the detection stage and the export stage, and the unit test list.
- `tests/e2e/README.md`: the damaged-session entry, and an entry for the new screen test.
- `CLAUDE.md` (Gotchas): a change to the intrinsics or extrinsics results must change the session check in the same commit, since a missing required field refuses saved sessions and an unlisted per-frame array is dropped on load. No README change is needed: it does not describe how a session is restored.

<details><summary>Technical details</summary>

- `import-export/session-save.js` `restoreSession`: every part is decoded and checked in the decode phase, through `part(name, decode)`, which prefixes the part's name to any error. Helpers `object`, `list`, `number`, `numbers`, `matrix3`, `viewIndex`, `perView`, `typedArray`, `intrinsicsRecord` and `extrinsicsRecord` mirror `serializeSession`. `perFrame.frames` must be strictly increasing (the overlays binary-search it), and every per-frame array must have the length its frames imply. The board goes through `normalizeBoard`, and the detector settings must be an object before `normalizeDetectionOptions`, which accepts a string. Only plain assignments follow. `validateSession` reports "session.views: not a list of named views" instead of throwing.
- `calib/detection-store.js`: `fromJSON` checks the view names, each frame's one-entry-per-camera list, each detection's ids/corners pair and its numbers, and refuses a frame listed twice. The new export `frameNumber(v)` is the one rule for frame numbers.
- `calib/initialization.js` `loadSavedSession`: the two `if (state.detections)` / `if (state.intrinsics.some(Boolean))` blocks become one unconditional redraw: `renderDetections`, `detections-changed`, `renderIntrinsics`, `intrinsics-changed`, `exclusions-changed` for both kinds, then each stage's status and the Compute buttons. The existing listeners redraw the extrinsics stage, the TOML preview and the Save/Export buttons. A file without a board leaves the board form alone.
- `ui/stage-detect.js` `renderResults` hides `#detectionResults` when there are no detections. `ui/stage-export.js` `updateTomlPreview` sets Stage 5 back to "Waiting for calibration" when there is no TOML.
- Tests:
  - `tests/test-session-save.mjs` (new, registered in `tests/test-runner.html`): a saved session restores as it was; 36 wrong shapes, each refused with a message starting with its part's name and nothing changed; frame numbers as text; a header-only file; `validateSession` on a bad `session.views`.
  - `tests/test-detection-store.mjs`: frame numbers as text and bad frames.
  - `tests/e2e/damaged-session-changes-nothing.mjs`: 9 new cases through the real Load session input, and each message must name its part.
  - `tests/e2e/restored-session-matches-screen.mjs` (new): section 1 checks exclusions with frame numbers as text; section 2 compares the screen after a load over a calibrated session with the screen after the same load with only the videos open.

</details>

🤖 Generated with [Claude Code](https://claude.com/claude-code)


