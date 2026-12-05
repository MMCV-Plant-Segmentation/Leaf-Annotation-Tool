"""t179: the canvas batch read must be ONE consistent snapshot.

Flaky e2e root cause (vertex-snap-drag specs, ~1 in 3 runs in isolation): GET /api/batches/<id>
read the annotation list, then each annotation's strokes, as SEPARATE autocommit reads. A stroke
edit commits atomically (delete old mask + create new mask), but if it committed BETWEEN those
reads, the response carried the old (now-deleted) mask with NO strokes — a torn read. The real
canvas loads through the same endpoint, so a page load during someone's edit could do the same.

Contract: every annotation the batch read returns carries its strokes, even when an edit commits
mid-read (the read sees either the whole before-state or the whole after-state).

This test forces the interleaving deterministically: the first per-annotation strokes lookup runs
an edit on a SEPARATE connection (committed) before reading.
"""
import io
import os
import tempfile

os.environ['HT_DATA_DIR'] = tempfile.mkdtemp(prefix='leaf-anno-snapshot-test-')
os.environ['SECRET_KEY'] = 'test-secret'

import numpy as np
from PIL import Image
from webapp import db, app as appmod, projects

db.auto_create_schema()
_c = db.get_db()
_c.execute("INSERT INTO users (id, username) VALUES (2, 'alice')")
_c.commit()
db.close_db(_c)

app = appmod.app
app.secret_key = 'test-secret'
app.testing = True
client = app.test_client()
with client.session_transaction() as s:
    s['user_id'] = 2; s['username'] = 'alice'


def j(r):
    return r.get_json()


def _leaf_png(w=360, h=320) -> bytes:
    arr = np.zeros((h, w), np.uint8)
    arr[10:h - 10, 10:w - 10] = 200
    buf = io.BytesIO()
    Image.fromarray(arr, 'L').save(buf, format='PNG')
    return buf.getvalue()


pid = j(client.post('/api/projects', json={'name': 'Snap', 'tile_size_px': 128}))['id']
client.post(f'/api/projects/{pid}/images/upload',
            data={'files': [(io.BytesIO(_leaf_png()), 'leaf.png', 'image/png')]},
            content_type='multipart/form-data').get_data()
image_id = j(client.get(f'/api/projects/{pid}'))['images'][0]['id']
batch_id = j(client.post(f'/api/projects/{pid}/batches', json={'size': 16}))['id']
t0 = j(client.get(f'/api/batches/{batch_id}?annotator=alice'))['images'][0]['tiles'][0]
tx, ty, tw, th = t0['x'], t0['y'], t0['w'], t0['h']
cx, cy = tx + tw // 2, ty + th // 2

r = client.post(f'/api/projects/{pid}/annotations', json={
    'imageId': image_id, 'annotator': 'alice', 'kind': 'stroke', 'label': 'v',
    'points': [[cx - 30, cy], [cx, cy - 20], [cx + 30, cy]], 'strokeWidth': 14, 'tool': 'polyline',
    'viewport': {'x': tx, 'y': ty, 'w': tw, 'h': th}})
assert r.status_code == 201, j(r)
live = j(client.get(f'/api/batches/{batch_id}?annotator=alice'))['images'][0]['annotations']
assert len(live) == 1 and live[0]['strokes'], live
stroke_id = live[0]['strokes'][0]['id']
old_ann_id = live[0]['id']

_orig = projects._member_strokes_out
_fired = []


def _edit_mid_read(con, annotation_id):
    if not _fired:
        _fired.append(True)
        other = db.get_db()
        try:
            out, status = projects.do_edit_stroke(
                other, pid, stroke_id,
                {'points': [[cx - 30, cy], [cx, cy - 40], [cx + 30, cy]], 'strokeWidth': 14},
                username='alice', user_id=2, is_admin=False)
            assert status in (200, None) or out.get('ok'), out
        finally:
            db.close_db(other)
    return _orig(con, annotation_id)


projects._member_strokes_out = _edit_mid_read
try:
    live = j(client.get(f'/api/batches/{batch_id}?annotator=alice'))['images'][0]['annotations']
finally:
    projects._member_strokes_out = _orig

assert _fired, 'the interleaving hook never ran — test is not exercising the race'
assert live, 'batch read returned no annotations'
for a in live:
    assert a.get('strokes'), (f'TORN READ: annotation {a["id"]} came back with no strokes '
                              f'(old id was {old_ann_id}) — the batch read is not one snapshot')

# Sanity: a fresh read after the edit sees the moved vertex.
after = j(client.get(f'/api/batches/{batch_id}?annotator=alice'))['images'][0]['annotations']
assert round(after[0]['strokes'][0]['points'][1][1]) == cy - 40, after[0]['strokes'][0]['points']
print('PASS test_batch_read_snapshot')
