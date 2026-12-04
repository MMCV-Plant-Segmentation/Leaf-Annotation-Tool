"""Daily SQLite snapshots with an exponential retention ladder — stdlib only.

Shared by deploy.py on the host (list / pick a restore point) and the `snapshots` sidecar
(Dockerfile.snapshots: `python3 snapshots.py run`), so the ladder and the file naming can't drift.

Retention: keep everything younger than 1 day, plus the OLDEST snapshot in each age bucket
[2^k, 2^(k+1)) days. Oldest, not newest: pruning daily with "newest per bucket" keeps swapping a
bucket's copy for a younger one, so history never climbs past 2 days. No cap — a year of dailies
keeps ~10 files.

Snapshots are `<dir>/app-YYYY-MM-DD.db` (one per UTC date), made with SQLite's backup API (a
consistent copy of a live WAL DB — never a raw file copy), verified with quick_check, and renamed
into place atomically. Anything else in the folder is ignored and never touched.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

_NAME_RE = re.compile(r'^app-(\d{4}-\d{2}-\d{2})\.db$')
_AGO_RE = re.compile(r'^(\d+)d$')
_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')

# The marker deploy.py writes into a ready backup folder; the sidecars never write without it
# (an unmounted mount point is an empty dir on the wrong disk).
MARKER = '.leaf-backup'


# ── the ladder ────────────────────────────────────────────────────────────────

def keep_set(dates, today: date) -> set[date]:
    """Snapshots to keep: age < 1 day (incl. future-dated), plus the oldest per [2^k, 2^(k+1))."""
    keep: set[date] = set()
    oldest_in_bucket: dict[int, date] = {}
    for d in set(dates):
        age = (today - d).days
        if age < 1:
            keep.add(d)
            continue
        k = age.bit_length() - 1  # 2^k <= age < 2^(k+1)
        if k not in oldest_in_bucket or d < oldest_in_bucket[k]:
            oldest_in_bucket[k] = d
    return keep | set(oldest_in_bucket.values())


# ── choosing a restore point ──────────────────────────────────────────────────

def parse_as_of(text: str, today: date) -> date:
    """'YYYY-MM-DD' or '<N>d' (N days before today)."""
    text = (text or '').strip()
    m = _AGO_RE.match(text)
    if m:
        return today - timedelta(days=int(m.group(1)))
    if _DATE_RE.match(text):
        return date.fromisoformat(text)  # ValueError on e.g. month 13
    raise ValueError(f'--as-of {text!r}: expected YYYY-MM-DD or <N>d (e.g. 7d)')


def pick(dates, as_of: date) -> date:
    """The newest snapshot dated on/before `as_of`."""
    dates = sorted(dates)
    if not dates:
        raise ValueError('no snapshots exist yet')
    eligible = [d for d in dates if d <= as_of]
    if not eligible:
        raise ValueError(f'{as_of} is before the oldest snapshot ({dates[0]})')
    return eligible[-1]


# ── files ─────────────────────────────────────────────────────────────────────

def snapshot_path(snap_dir, d: date) -> Path:
    return Path(snap_dir) / f'app-{d.isoformat()}.db'


def list_snapshots(snap_dir) -> list[date]:
    """Dates of the snapshot files in `snap_dir`, ascending (missing dir -> [])."""
    out = []
    try:
        names = os.listdir(snap_dir)
    except OSError:
        return []
    for name in names:
        m = _NAME_RE.match(name)
        if not m:
            continue
        try:
            out.append(date.fromisoformat(m.group(1)))
        except ValueError:
            continue
    return sorted(out)


def take(db_path, snap_dir, today: date) -> Path | None:
    """Today's snapshot of the live DB at `db_path` (kept if it already exists). None — leaving
    nothing behind — when the DB can't be read or the copy doesn't verify."""
    dest = snapshot_path(snap_dir, today)
    if dest.exists():
        return dest
    db_path = Path(db_path)
    if not db_path.is_file():
        return None
    Path(snap_dir).mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.app-', suffix='.tmp', dir=snap_dir)
    os.close(fd)
    try:
        # mode=ro: never create or write the live DB; the backup API copies a consistent
        # point-in-time view even while the app keeps writing.
        src = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
            # A standalone file: no -wal/-shm beside the snapshot when someone opens it later.
            dst.execute('PRAGMA journal_mode=DELETE')
            ok = dst.execute('PRAGMA quick_check').fetchone()[0] == 'ok'
        finally:
            dst.close()
            src.close()
        if not ok:
            raise sqlite3.DatabaseError('quick_check failed')
        with open(tmp, 'rb') as fh:
            os.fsync(fh.fileno())
        os.replace(tmp, dest)
        _fsync_dir(snap_dir)
        return dest
    except (sqlite3.Error, OSError):
        for p in (tmp, tmp + '-journal', tmp + '-wal', tmp + '-shm'):
            try:
                os.unlink(p)
            except FileNotFoundError:
                pass
        return None


def prune(snap_dir, today: date) -> list[Path]:
    """Delete the snapshots outside keep_set; returns the removed paths."""
    dates = list_snapshots(snap_dir)
    keep = keep_set(dates, today)
    removed = []
    for d in dates:
        if d not in keep:
            p = snapshot_path(snap_dir, d)
            p.unlink(missing_ok=True)
            removed.append(p)
    return removed


def _fsync_dir(d) -> None:
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


# ── the sidecar loop ──────────────────────────────────────────────────────────

def _write_status(path: Path, status: dict) -> None:
    """Atomic tiny JSON status for backup-status (shared via the snapshot-status volume)."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + '.tmp')
        tmp.write_text(json.dumps(status))
        os.replace(tmp, path)
    except OSError as e:
        print(f'[snapshots] cannot write status {path}: {e}', flush=True)


def run_once(db_path: Path, backup: Path, status: dict) -> None:
    """One check: wait-state if the backup folder isn't ready; else take today's snapshot if
    missing, then prune. Updates `status` in place."""
    status['updatedEpoch'] = time.time()
    if not (backup / MARKER).exists():
        status['lastError'] = f'waiting for backup folder {backup} (no {MARKER} marker)'
        print(f'[snapshots] {status["lastError"]}', flush=True)
        return
    snap_dir = backup / 'snapshots'
    today = datetime.now(timezone.utc).date()
    had_today = snapshot_path(snap_dir, today).exists()
    out = take(db_path, snap_dir, today)
    if out is None:
        status['lastError'] = f'snapshot of {db_path} failed (missing, unreadable, or did not verify)'
        print(f'[snapshots] {status["lastError"]}', flush=True)
    else:
        status['lastError'] = None
        if not had_today:
            print(f'[snapshots] took {out}', flush=True)
        for p in prune(snap_dir, today):
            print(f'[snapshots] pruned {p.name}', flush=True)
    dates = list_snapshots(snap_dir)
    status['count'] = len(dates)
    if dates:
        try:
            status['lastSnapshotEpoch'] = snapshot_path(snap_dir, dates[-1]).stat().st_mtime
        except OSError:
            pass


def main(argv=None) -> int:
    """`run`: loop forever (the sidecar). Env: LEAF_BACKUP (backup folder), SNAPSHOT_DB,
    SNAPSHOT_STATUS_FILE, SNAPSHOT_INTERVAL_S (check period, default hourly)."""
    argv = sys.argv[1:] if argv is None else argv
    if argv != ['run']:
        print('usage: snapshots.py run', file=sys.stderr)
        return 2
    backup = Path(os.environ.get('LEAF_BACKUP', '/backup'))
    db_path = Path(os.environ.get('SNAPSHOT_DB', '/data/app.db'))
    status_file = Path(os.environ.get('SNAPSHOT_STATUS_FILE', '/var/run/leaf-snapshots/status.json'))
    interval = int(os.environ.get('SNAPSHOT_INTERVAL_S', '3600'))
    status: dict = {'lastSnapshotEpoch': None, 'count': 0, 'lastError': None}
    while True:
        try:
            run_once(db_path, backup, status)
        except Exception as e:  # noqa: BLE001 — a sidecar must keep looping, never die on one bad pass
            status['lastError'] = f'{type(e).__name__}: {e}'
            print(f'[snapshots] {status["lastError"]}', flush=True)
        _write_status(status_file, status)
        # Re-check sooner while waiting, so backups resume promptly once the folder appears.
        time.sleep(min(interval, 60) if status['lastError'] else interval)


if __name__ == '__main__':
    raise SystemExit(main())
