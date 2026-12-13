# QTM — Quantity Takeoff Machine

A local quantity takeoff assistant for reinforced concrete, working from 2D PDF drawings.
It runs fully offline: Python does all the measuring and calculating, and the operator
resolves anything uncertain.

## v0.1 scope (Trial 1: lift core walls, concrete)

| Module | What it does |
|---|---|
| `qtm/pdf_source.py` | Opens PDFs read-only and hashes them. Extracts text spans and vector paths in *sheet coordinates* (points, top-left origin, page rotation applied). |
| `qtm/titleblock.py` | Builds the drawing register from title blocks, using a template for each consultant (Stronghold, Texco). Cross-checks each sheet against its revision schedule and its Regulated Design Record. |
| `qtm/scale.py` | Calibrates scale from four sources: the stated scale, the sheet size, the 0–50 mm print ruler, and written dimensions compared against geometry. |
| `qtm/store.py` | SQLite storage for documents, sheets, text, paths, calibrations (append-only) and exceptions. |
| `qtm/ingest.py` | Ingests a package and re-calibrates a sheet when a written-dimension check is added. |
| `qtm/status.py` | Verified / Provisional / Unresolved. Only Verified results count in verified totals. |
| `qtm/exception_register.py` | Records every conflict or gap. None is ever resolved silently. |
| `qtm/geometry.py` | Finds the hatched wall fills around a shaft on a plan and measures them: inner size, thickness on each side, and tails or extensions. On elevations it finds openings (boxes with an X) and matches the level lines to the written RLs. |
| `qtm/quantities/walls.py` | Wall concrete by lift: plan area × height, minus openings. Each result takes the status of its weakest input. |
| `qtm/trial.py` + `trials/*.json` | Takeoff trials. Every input names its sheet and how it was read. Text inputs are checked against the PDF. |

### Calibration status rules
- **Unresolved** when the sheet is N.T.S., AS SHOWN, states several scales, states no scale, or when any check disagrees. In that case nothing can be measured from the sheet.
- **Provisional** when the stated scale passes the sheet-size and ruler checks but has fewer than 2 written-dimension checks.
- **Verified** when it has at least 2 written-dimension checks and they all agree. The tolerance is 0.5% of the written value, or 0.05 mm on paper if that is larger.

## Usage

```bash
pip install -e .[dev]
qtm --db casula.sqlite ingest "structural.pdf" --geometry S6.02,S4.01
qtm --db casula.sqlite ingest "Archi.pdf" --role architectural
qtm --db casula.sqlite register
qtm --db casula.sqlite exceptions --severity error
qtm --db casula.sqlite trial trials/casula_lift_core.json --out reports
qtm --db casula.sqlite check-dim --sheet S6.02 --written 2500 --p1 678.92,733 --p2 749.72,733 \
    --source text --reference "A1001 200+2100+200"
```

## What the program needs from you

```bash
qtm --db casula.sqlite questions trials/casula_lift_core.json   # list open questions
qtm --db casula.sqlite review trials/casula_lift_core.json      # answer them one by one
```

`questions` and `review` show each input it can't treat as Verified, with the reason, the drawing it came from,
and the sheets to check (`see:`). Those are the sheets named in the trial file, then sheets whose title matches,
then sheets whose PDF text mentions the topic.
Press Enter to confirm the value, type a new value, or add a note after `#`.
Answers are saved to `trials/<trial>.answers.json` with a timestamp, the old value, your note, and the revision and
file fingerprint of the sheet the value comes from. They become Verified, and the report is regenerated.

Safety rules (from the 2026-11-29 audit):

- Values typed into the trial file (kind `operator`) are Provisional until you answer them. Only the answers file
  makes them Verified.
- A `text` value is Verified only if the quoted text is on the sheet and says the same number.
- An answer goes stale, and becomes a question again, when its sheet's revision or file changes, or when the
  trial file's value changes.
- Before measuring, each PDF is checked against the fingerprint taken at ingest. When a newer package is
  ingested, its sheets supersede older revisions. A newer package with an older revision is refused.
- Any error about a wall or lift (missing plan, opening count, negative height and so on) makes that result
  Unresolved, so it can't enter the Verified total.
- Plans are calibrated from the stated scale, sheet size, the printed ruler, any `check-dim` checks you stored, and
  the written core size. Re-ingesting the same PDF keeps those checks and any exceptions you resolved.
- Each wall face is probed at nine points. A thickness that varies, a fill that reaches the search window's edge,
  or a piece past the core that is not wall-thick is an error on that wall and lift.
- Openings on the elevations that can't be placed on a wall and floor are reported (not deducted). Each opening
  in the trial file may give its own `width`/`height`; the default is `door_w` x `door_h`.
- Floor levels: a value of kind `ssl` reads the structural slab level at the core from the `SSL +48,355` tags on
  an architectural setout plan (nearest tag to `ssl_search.near`, within `max_offset_m` of the FFL).
  `levels_ssl` maps each level to its SSL. A tag farther than `near_mm`, or two different tags about as close,
  becomes a question. Levels left at FFL are reported (or listed under `ffl_kept` with the reason), and
  `setdowns` can still lower a level by hand.
- Every report states its run time, code commit, trial and answers files, and each drawing's revision and
  fingerprint. Each run and its exceptions are saved in the database (`trial_runs`, `trial_exceptions`).

## Formwork

A trial with a `formwork` section also writes `lift_core_formwork.md` and `.csv`: the contact area per wall
per lift. It covers the shaft face, the outer face, stop-ends of tails and extensions, and the strip a tail
or extension covers on the wall it runs into (`abuts`). Openings are deducted and reveals added. Four rules
are your decisions and are asked in `review`: shaft face floor to floor, deduct openings, add reveals, and
whether the outside of the pit is formed. The faces must add up to the wall outlines measured on each plan,
or that lift is Unresolved (`FW_PERIMETER_DIFFERS`).

## Tests

```bash
pytest                                     # synthetic drawings only
QTM_SAMPLE_DIR=/path/to/pdfs pytest        # also the Casula regression tests
```

Drawings are client documents and are never committed (see `.gitignore`).

## Reading the drawings without a trial file

`qtm read-drawings` writes the lift core trial file from the drawings alone:

- slab plans and their levels from the sheet titles; the lift core on each plan from the wall fill;
- the mark of each wall from the tags beside it. Structural text is drawn as line strokes, so the
  program learns each letter shape once (Tesseract on the shape alone, offline) and keeps the
  alphabet in `alphabets/` for review. A shape it cannot settle reads as `?`, never guessed;
- the wall elevation sheet and each wall's elevation from the elevation titles, and the openings on it;
- written sizes and levels (shaft, wall thickness, floor RLs, pit RL, roof to lid) from the
  architectural lift details sheet; tails and extensions matched to written dimensions around the
  core on the concrete setout plans; slab thickness from each plan's general note.

Anything it cannot read for certain is written as a question with the sheets to look at, and
`qtm review` asks them. On the Casula set the generated file gives the same quantities, wall by wall
and lift by lift, as the hand-written one (once the same questions are answered the same way).

## Live app: watch QTM work and correct it as it goes

```bash
qtm --db casula.sqlite app --drawings /folder/with/pdfs --work trials
```

On a Mac, double-click `mac/Start QTM.command` instead (first start sets everything up; drawings go in
`~/QTM/drawings`). The app runs on this computer only (`127.0.0.1`) and opens in the browser.

It runs the drawing read step by step and draws each result over the sheet it came from:
register, lift core on each slab plan, wall names, written sizes and levels, tails and
extensions, doors on the elevations, then the quantities. With "stop after each step" on, it waits
for you at each step. What you correct there is used by the rest of the run:

- pick another core, or rename a wall (the later steps use the new name);
- type a value or a length (measure it on the plan with "Measure a line"): saved as your answer,
  stamped with the sheet's revision, like `qtm review`;
- click a door on the elevation to remove it, or draw a door it missed. The door count is then
  yours: the difference from the drawing stays in the exception register as a warning with your
  reason, instead of making the walls Unresolved.

After the run, the questions still open can be answered on the same page and the quantities
update.

### Measuring on the drawing

In the live app, Line, Polyline and Area measure on any plan or elevation at the sheet's scale.
Points snap to drawn corners (square), middles of lines (triangle) and lines (circle); letters of
wall tags and hatch dots are ignored. Hold Shift for a straight line. In Polyline and Area, Arc
(key A) makes the next edge a three-point arc: click a point on the curve, then its end. An area
can have cut-outs. Drag a point to move it. "Check scale" measures a written dimension; two that
agree make the sheet's scale Verified (stored like `qtm check-dim`). Python measures every saved
shape again from its points (qtm/takeoff_measure.py). A measurement can be used as the value of an
input: it is saved as an answer with the sheet, revision and points, and a newer answer replaces a
correction saved earlier with a step. Measurements are kept in work/measurements.json.


## Phase 1 workbench: take off any element on any sheet

```bash
qtm --db casula.sqlite workbench --drawings /folder/with/pdfs --work work
```

On the Mac, double-click `mac/Start QTM workbench.command`. It opens http://127.0.0.1:8766.

- Sheets: every sheet of every set, searchable, with a scale badge (Verified / Provisional / Unresolved).
  Click the badge to see the checks; **Check scale** adds a written dimension; a wrong check can be removed.
- Select: click a fill (the whole fill, joined from its touching pieces; Alt+click for one piece), a line or a
  text. Drag a box to select an area. **Select similar** picks everything drawn the same way, leaving out legend
  samples and the title block.
- Name and type: QTM proposes the mark (CW1), type, level (from the sheet title) and wall thickness (from the
  fill's width), all Provisional until accepted. Sub-types and their own fields can be added at any time and are
  kept for the next job (`work/library.json`).
- Measure: line, polyline with arcs (Alt+click a point on the curve), area with cut-outs, count (a second click
  on the same item is refused). Snapping skips the letters of tags; Shift locks 0/90°; type a length in mm and
  Enter while drawing. A line can carry the written dimension it should match; a disagreement is a question.
- Groups: Form, Reo and Pour plus your own; an element can be in several; show one group only on the drawing.
- List: every element with its quantities, status and source sheet/revision, subtotals by level, type, grade,
  zone or status. Click a row to open its sheet on it.
- Every change is saved at once in `work/workbench_job.sqlite`, can be undone and redone, and is logged
  (History tab; the corrections log downloads as CSV). The drawings are only read.
- Export to Excel: BOQ in the Casula bill layout (Verified quantities only in the Quantity column, live
  formulas on the Detail tab), Reo Detail, Detail, a tab per group, Questions and Rules.
