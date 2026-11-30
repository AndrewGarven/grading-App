# Pathcore Grader

Local, single-user research prototype for grading Pathcore slides without downloading whole VSI files. Uses your original `PathcoreAPI` class for authentication and the existing Pathcore folder and region endpoints. FastAPI serves a dependency-free browser viewer; SQLite stores grades.

## Start

1. Extract the ZIP and open a terminal in `PathcoreGrader` (the folder containing `app.py`).
2. Install Python 3.10+ and dependencies:

   ```sh
   python -m pip install -r requirements.txt
   ```

3. Copy your own existing `auth_json.json` into this directory, or copy `auth_json.example.json` to `auth_json.json` and fill in your credentials. Never commit it. The default server is `https://queensu.pathcore.com`.
4. Run:

   ```sh
   python app.py
   ```

5. Open http://127.0.0.1:5000 in your browser. Enter the Pathcore folder ID from the folder URL, then click **Load folder**. Click any slide, use the scroll wheel to zoom and drag to pan. Fit resets the view. Select a subimage if there are multiple scans; the largest by pixel area is initially selected (check magnification and tissue identity before grading).
6. Enter grader initials, select binary (LG/HG) or three-tier (G1/G2/G3), choose scope, select a grade and Save grade. For a region, click **Draw region** and drag a rectangle; the viewer then returns to Pan. Saved rectangles are displayed when the associated subimage is open. The saved grades panel can navigate back to a region. Whole image means the selected subimage, not all subimages of a multi-scan file.
7. Click **Export CSV** to download all saved grades for the configured server. Grades persist in `grades.sqlite3`. Each save creates a new independent record; no overwriting or deletion in this version. Back up the database when the app is stopped.

## Test without Pathcore

macOS/Linux:

```sh
GRADER_DEMO=1 python app.py
```

Windows PowerShell:

```powershell
$env:GRADER_DEMO = '1'
python app.py
```

The synthetic test slides are not tissue and must not be interpreted clinically. Demo grades are isolated from real records by server field. To return to live mode, stop the app and unset `GRADER_DEMO` (PowerShell: `Remove-Item Env:GRADER_DEMO`; macOS/Linux: `unset GRADER_DEMO`).

## Coordinates and storage

`image_id` is the Pathcore image ID; `image_index` is the zero-based subimage index. `x`, `y`, `width`, `height` are integer source-resolution pixels relative to the top-left of that subimage (x right, y down). Right/bottom edges are exclusive; no scaling or flipping is applied to the saved rectangle. Whole-image grades have empty coordinates. Image source dimensions are retained for validation. Binary and three-tier grades are separate schemes, not inferred from one another. Records also contain server, filename, timestamp, grader and notes. The coordinates are not global slide-stage coordinates or HALO coordinates; validate the transform before integrating with nuclear measurements. Regions are rectangles only in this release.

## Configuration (optional environment variables)

- `PATHCORE_URL`: server base URL.
- `PATHCORE_AUTH`: path to credentials JSON.
- `PATHCORE_FOLDER`: default folder ID.
- `GRADER_DB`: database filename/path.

## Limitations

The viewer uses the Pathcore `/api/image/{id}/region` endpoint, requesting visible tiles at the necessary resolution. This endpoint matches the previously developed viewer but must be validated against your live Pathcore server. No real credentials or patient slides are included. No annotations are written back to Pathcore. Grader initials are self-reported, not authenticated. The local server listens only on loopback; do not expose it to a shared network or internet. For multi-grader deployment, implement institutional authentication, individual Pathcore authorization, secure hosting, audit controls and approved data storage. Do not include identifiable patient information in notes. Use for research only; the prototype is not a validated diagnostic viewer.
