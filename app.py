"""Local Pathcore grading website. Run with python app.py."""
import csv
import io
import json
import os
import math
import random
from functools import lru_cache
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import requests
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import Response, JSONResponse, FileResponse
from PIL import Image, ImageDraw, ImageChops
from PathcoreAPI import PathcoreAPI

ROOT = Path(__file__).resolve().parent
DB = Path(os.environ.get('GRADER_DB', ROOT / 'grades.sqlite3'))
DEMO = os.environ.get('GRADER_DEMO') == '1'
BASE = os.environ.get('PATHCORE_URL', 'https://queensu.pathcore.com').rstrip('/')
AUTH = os.environ.get('PATHCORE_AUTH', str(ROOT / 'auth_json.json'))
FOLDER = os.environ.get('PATHCORE_FOLDER', '')
MIN_TISSUE_FRACTION = float(os.environ.get('GRADER_MIN_TISSUE_FRACTION', '0.005'))
if not 0 < MIN_TISSUE_FRACTION <= 1:
    raise ValueError('GRADER_MIN_TISSUE_FRACTION must be between 0 and 1.')
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

def abort(status, message):
    raise HTTPException(status, message)

def jsonify(data=None, **kwargs):
    return JSONResponse(data if data is not None else kwargs)
auth_lock = threading.Lock()
client = None
metadata_cache = {}
allowed = {}
SCHEMES = {'binary': ['LG', 'HG'], 'three-tier': ['G1', 'G2', 'G3']}


def connect():
    global client
    with auth_lock:
        if client is None:
            client = PathcoreAPI(AUTH, 1, BASE)
        return client


def upstream(endpoint, **params):
    global client
    for attempt in range(2):
        current = connect()
        # Separate requests avoid sharing a mutable Session across tile threads.
        r = requests.get(f'{BASE}/api/{endpoint}', params=params,
                         headers={'Authorization': f'Bearer {current.token}'}, timeout=(10, 60))
        if r.status_code == 401 and attempt == 0:
            with auth_lock:
                if client is current:
                    client = None
            continue
        r.raise_for_status()
        return r


def db():
    connection = sqlite3.connect(DB, timeout=15)
    connection.row_factory = sqlite3.Row
    return connection


def init_db():
    with db() as c:
        c.execute('''CREATE TABLE IF NOT EXISTS grades (
            id INTEGER PRIMARY KEY, created_at TEXT NOT NULL,
            server TEXT NOT NULL, image_id TEXT NOT NULL, image_name TEXT NOT NULL,
            image_index INTEGER NOT NULL, scope TEXT NOT NULL, scheme TEXT NOT NULL,
            grade TEXT NOT NULL, x INTEGER, y INTEGER, width INTEGER, height INTEGER,
            image_width INTEGER NOT NULL, image_height INTEGER NOT NULL,
            grader TEXT NOT NULL, notes TEXT NOT NULL)''')
        # Additive migration: leave all existing grades and coordinates intact.
        columns = {r['name'] for r in c.execute('PRAGMA table_info(grades)')}
        for name in ('binary_grade', 'three_tier_grade', 'assessment_id', 'assessment_status', 'workflow', 'sampling_mode'):
            if name not in columns:
                c.execute(f'ALTER TABLE grades ADD COLUMN {name} TEXT')
        c.execute("UPDATE grades SET binary_grade=grade WHERE scheme='binary' AND binary_grade IS NULL")
        c.execute("UPDATE grades SET three_tier_grade=grade WHERE scheme='three-tier' AND three_tier_grade IS NULL")
        c.execute('CREATE UNIQUE INDEX IF NOT EXISTS rapid_assessment_id ON grades(assessment_id)')


@app.exception_handler(requests.RequestException)
async def api_error(request, error):
    status = getattr(error.response, 'status_code', None)
    return JSONResponse({"error": f'Pathcore request failed ({status or "connection error"}). Check credentials, server access and folder permissions.'}, status_code=502)


@app.exception_handler(FileNotFoundError)
async def missing_file(request, error):
    return JSONResponse({"error": "Missing local configuration. Copy your auth_json.json into the application folder."}, status_code=500)


@app.exception_handler(HTTPException)
async def bad(request, error):
    return JSONResponse({"error": error.detail}, status_code=error.status_code)


@app.middleware("http")
async def no_cache(request, call_next):
    response = await call_next(request)
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.get('/')
def index():
    return FileResponse(ROOT / 'static' / 'rapid.html')


@app.get('/manual')
def manual():
    return FileResponse(ROOT / 'static' / 'index.html')


@app.get('/api/config')
def config():
    return jsonify(folder=FOLDER, demo=DEMO)


@app.get('/api/slides')
def slides(folder: str = FOLDER):
    folder = folder.strip()
    if DEMO:
        items = [{'id': 'demo-1', 'name': 'Demo slide (synthetic)'}, {'id': 'demo-2', 'name': 'Demo slide 2 (synthetic)'}]
    else:
        if not folder or '/' in folder:
            abort(400, 'Enter the Pathcore folder ID (not its full URL).')
        items, page, visited = [], 1, set()
        while page not in visited:
            visited.add(page)
            data = upstream(f'folder/{quote(folder, safe="")}/children', per_page=100, page=page).json()
            items.extend({'id': str(i['id']), 'name': i['display_name']} for i in data['items'] if i.get('node_type') == 'image')
            page = data.get('next_page')
            if not page:
                break
    allowed.update({i['id']: i['name'] for i in items})
    return jsonify(sorted(items, key=lambda i: i['name'].lower()))


def infos(image_id):
    if image_id not in allowed:
        abort(404, 'Load the folder before opening this slide.')
    if image_id not in metadata_cache:
        if DEMO:
            metadata = {'dimensions': [[16384, 10240]], 'magnification': 40}
        else:
            metadata = upstream(f'image/{quote(image_id, safe="")}').json()['metadata']
        result = []
        for i, info in enumerate(metadata.get('all_images') or [metadata]):
            w, h = info.get('source_dimensions') or info['dimensions'][0]
            result.append({'index': i, 'width': int(w), 'height': int(h), 'magnification': info.get('magnification'), 'pixel_size': info.get('pixel_size')})
        metadata_cache[image_id] = result
    return metadata_cache[image_id]


def info_at(image_id, index):
    items = infos(image_id)
    if not 0 <= index < len(items):
        abort(400, 'Invalid subimage index.')
    return items[index]


@app.get('/api/slides/{image_id}/metadata')
def metadata(image_id):
    return jsonify(infos(image_id))


@app.get('/api/slides/{image_id}/tile/{index}/{scale}/{col}/{row}')
def tile(image_id: str, index: int, scale: int, col: int, row: int):
    if col < 0 or row < 0:
        abort(400, "Invalid tile coordinates.")
    info = info_at(image_id, index)
    if scale < 1 or scale > 65536 or scale & (scale - 1):
        abort(400, 'Invalid tile scale.')
    step = 512 * scale
    x, y = col * step, row * step
    w, h = min(step, info['width'] - x), min(step, info['height'] - y)
    if min(w, h) <= 0:
        abort(404, 'Tile outside image.')
    ow, oh = (w + scale - 1) // scale, (h + scale - 1) // scale
    if DEMO:
        image = Image.new('RGB', (ow, oh), '#f5d9e9')
        draw = ImageDraw.Draw(image)
        # Synthetic grid; deliberately not diagnostic tissue.
        for yy in range(0, oh, 40):
            for xx in range(0, ow, 40):
                draw.ellipse((xx, yy, xx+18, yy+12), fill='#a572a3')
        draw.text((8, 8), f'DEMO {x},{y} / {scale}', fill='black')
    else:
        r = upstream(f'image/{quote(image_id, safe="")}/region', image=index,
                     area=f'{x},{y},{w},{h}', bounds=f'{ow},{oh}')
        with Image.open(io.BytesIO(r.content)) as src:
            image = src.convert('RGB')
        if image.size != (ow, oh):
            image = image.resize((ow, oh), Image.Resampling.BILINEAR)
    out = io.BytesIO()
    image.save(out, format='JPEG', quality=92)
    return Response(out.getvalue(), media_type='image/jpeg')


# Low-resolution colour screening for H&E-like stained tissue, not tumour detection.
def tissue_mask(image):
    red, green, blue = image.convert('RGB').split()
    bright = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    dark = ImageChops.darker(ImageChops.darker(red, green), blue)
    chroma = ImageChops.subtract(bright, dark)
    coloured = chroma.point(lambda v: 255 if v >= 15 else 0)
    not_black = bright.point(lambda v: 255 if v >= 50 else 0)
    not_white = dark.point(lambda v: 255 if v <= 235 else 0)
    return ImageChops.multiply(ImageChops.multiply(coloured, not_black), not_white)


def tissue_fraction(mask):
    return mask.histogram()[255] / (mask.width * mask.height)


def region_preview(image_id, index, x, y, w, h, max_side):
    scale = min(1, max_side / max(w, h))
    ow, oh = max(1, round(w * scale)), max(1, round(h * scale))
    if DEMO:
        return Image.new('RGB', (ow, oh), '#f5d9e9')
    r = upstream(f'image/{quote(image_id, safe="")}/region', image=index,
                 area=f'{x},{y},{w},{h}', bounds=f'{ow},{oh}')
    with Image.open(io.BytesIO(r.content)) as src:
        # Composite transparency onto white, rather than treating it as tissue.
        rgba = src.convert('RGBA')
        background = Image.new('RGBA', rgba.size, 'white')
        image = Image.alpha_composite(background, rgba).convert('RGB')
    if image.size != (ow, oh):
        image = image.resize((ow, oh), Image.Resampling.BILINEAR)
    return image


@lru_cache(maxsize=24)
def slide_tissue_mask(image_id, index, w, h):
    # Cached small overview: cheap screening before requesting individual crops.
    return tissue_mask(region_preview(image_id, index, 0, 0, w, h, 1024))


def random_tissue_region(image_id, index):
    info = info_at(image_id, index)
    w, h = info['width'], info['height']
    max_side = max(1, min(8192, min(w, h) // 2))
    min_side = min(512, max_side)
    # Keep the original log-uniform size distribution; retry positions first.
    side = min(max_side, max(min_side, round(math.exp(random.uniform(math.log(min_side), math.log(max_side))))))
    mask = slide_tissue_mask(image_id, index, w, h)
    sx, sy = mask.width / w, mask.height / h
    checked = set()
    previews = 0
    for attempt in range(192):
        x, y = random.randint(0, w-side), random.randint(0, h-side)
        if (x, y) in checked:
            continue
        # Permit any coloured overview pixel; verify the exact crop separately.
        box = (math.floor(x*sx), math.floor(y*sy),
               min(mask.width, math.ceil((x+side)*sx)),
               min(mask.height, math.ceil((y+side)*sy)))
        # Reserve the last 3 preview requests for unbiased candidates, in case
        # the coarse overview missed faint or tiny tissue.
        if attempt < 189 and (previews >= 5 or not mask.crop(box).getbbox()):
            continue
        checked.add((x, y))
        previews += 1
        fraction = tissue_fraction(tissue_mask(region_preview(image_id, index, x, y, side, side, 256)))
        if fraction >= MIN_TISSUE_FRACTION:
            return dict(x=x, y=y, width=side, height=side, tissue_fraction=fraction)
        if previews >= 8:
            break
    return None


@app.get('/api/slides/{image_id}/random-region/{index}')
def sample_region(image_id: str, index: int):
    # No DB writes: only accepted assessments are presented for human grading.
    return jsonify(dict(region=random_tissue_region(image_id, index),
                        minimum_tissue_fraction=MIN_TISSUE_FRACTION))


@app.get('/api/grades')
def grades(image_id: str = ''):
    with db() as c:
        rows = c.execute("SELECT * FROM grades WHERE server=? AND image_id=? AND COALESCE(assessment_status,'graded')!='skipped' ORDER BY id DESC", ('demo' if DEMO else BASE, image_id)).fetchall()
    return jsonify([dict(r) for r in rows])


@app.post('/api/grades')
async def save_grade(request: Request):
    if request.headers.get('content-type', '').split(';')[0] != 'application/json':
        abort(400, 'Expected JSON.')
    raw = await request.body()
    if len(raw) > 16384:
        abort(400, 'Request too large.')
    try:
        data = json.loads(raw)
    except ValueError:
        abort(400, 'Invalid JSON.')
    if not isinstance(data, dict):
        abort(400, 'Expected a JSON object.')
    image_id = str(data.get('image_id', ''))
    index = data.get('image_index')
    if type(index) is not int:
        abort(400, 'Invalid image index.')
    info = info_at(image_id, index)
    scope, scheme, grade = (data.get(k) for k in ('scope', 'scheme', 'grade'))
    if scheme not in SCHEMES or grade not in SCHEMES[scheme] or scope not in ('whole_image', 'region'):
        abort(400, 'Select a valid scope and grade.')
    coords = [None]*4
    if scope == 'region':
        coords = [data.get(k) for k in ('x', 'y', 'width', 'height')]
        if not all(type(v) is int for v in coords):
            abort(400, 'Draw a region first.')
        x, y, w, h = coords
        if x < 0 or y < 0 or w <= 0 or h <= 0 or x+w > info['width'] or y+h > info['height']:
            abort(400, 'Region lies outside the source image.')
    grader = str(data.get('grader', '')).strip()[:120]
    if not grader:
        abort(400, 'Enter grader initials or a pseudonym.')
    values = [datetime.now(timezone.utc).isoformat(), 'demo' if DEMO else BASE, image_id, allowed[image_id], index, scope, scheme, grade, *coords, info['width'], info['height'], grader, str(data.get('notes', ''))[:2000]]
    with db() as c:
        cur = c.execute('''INSERT INTO grades (created_at,server,image_id,image_name,image_index,scope,scheme,grade,x,y,width,height,image_width,image_height,grader,notes,binary_grade,three_tier_grade) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''', values + [grade if scheme=='binary' else None, grade if scheme=='three-tier' else None])
        row = c.execute('SELECT * FROM grades WHERE id=?', (cur.lastrowid,)).fetchone()
    return JSONResponse(dict(row), status_code=201)


@app.post('/api/rapid/grades')
def save_rapid(data: dict):
    """Save one randomized assessment atomically; retries reuse the same ID."""
    try:
        assessment_id = str(uuid.UUID(str(data.get('assessment_id'))))
    except (ValueError, AttributeError, TypeError):
        abort(400, 'Invalid assessment ID.')
    image_id = str(data.get('image_id', ''))
    index = data.get('image_index')
    if type(index) is not int:
        abort(400, 'Invalid subimage index.')
    info = info_at(image_id, index)
    scope = data.get('scope')
    sampling_mode = data.get('sampling_mode')
    if scope not in ('whole_image', 'region') or sampling_mode not in ('mixed','whole','region'):
        abort(400, 'Invalid sampling mode or scope.')
    if (sampling_mode == 'whole' and scope != 'whole_image') or (sampling_mode == 'region' and scope != 'region'):
        abort(400, 'Scope does not match sampling mode.')
    coords = [None] * 4
    if scope == 'region':
        coords = [data.get(k) for k in ('x','y','width','height')]
        if not all(type(v) is int for v in coords):
            abort(400, 'Invalid region coordinates.')
        x,y,w,h = coords
        if x < 0 or y < 0 or w <= 0 or h <= 0 or x+w > info['width'] or y+h > info['height']:
            abort(400, 'Region lies outside the source image.')
    binary, three = data.get('binary_grade'), data.get('three_tier_grade')
    state = data.get('assessment_status')
    if state not in ('graded','skipped') or binary not in (None,*SCHEMES['binary']) or three not in (None,*SCHEMES['three-tier']):
        abort(400, 'Invalid grade or status.')
    if state == 'graded' and not (binary or three):
        abort(400, 'Select at least one grade.')
    if state == 'skipped' and (binary or three):
        abort(400, 'Skipped assessments cannot have grades.')
    grader = str(data.get('grader','')).strip()[:120]
    if not grader:
        abort(400, 'Enter grader initials or a pseudonym.')
    grade = 'SKIP' if state == 'skipped' else ' / '.join(g for g in (binary,three) if g)
    values = [datetime.now(timezone.utc).isoformat(), 'demo' if DEMO else BASE, image_id,
              allowed[image_id], index, scope, 'rapid', grade, *coords, info['width'],
              info['height'], grader, str(data.get('notes',''))[:2000], binary, three,
              assessment_id, state, 'rapid', sampling_mode]
    fields = ('created_at,server,image_id,image_name,image_index,scope,scheme,grade,x,y,width,height,'
              'image_width,image_height,grader,notes,binary_grade,three_tier_grade,assessment_id,assessment_status,workflow,sampling_mode')
    with db() as c:
        c.execute(f"INSERT INTO grades ({fields}) VALUES ({','.join('?' for _ in values)}) ON CONFLICT(assessment_id) DO NOTHING", values)
        row = c.execute('SELECT * FROM grades WHERE assessment_id=?', (assessment_id,)).fetchone()
        # Do not silently accept reuse of the same ID for a different assessment.
        if any(row[key] != val for key,val in zip(fields.split(',')[1:],values[1:])):
            abort(409, 'Assessment already saved with different values.')
    return JSONResponse(dict(row), status_code=201)


@app.get('/api/export.csv')
def export():
    with db() as c:
        cur = c.execute('SELECT * FROM grades WHERE server=? ORDER BY id', ('demo' if DEMO else BASE,))
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow([d[0] for d in cur.description])
        for row in cur:
            # Protect spreadsheet applications against formula injection in text fields.
            writer.writerow(["'"+v if isinstance(v, str) and v.lstrip().startswith(('=', '+', '-', '@')) else v for v in row])
    return Response(out.getvalue(), media_type='text/csv', headers={'Content-Disposition': 'attachment; filename=pathcore_grades.csv'})


init_db()
if __name__ == '__main__':
    import uvicorn
    uvicorn.run(app, host='127.0.0.1', port=5000)
