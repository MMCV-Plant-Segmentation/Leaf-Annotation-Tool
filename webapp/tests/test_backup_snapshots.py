"""Daily DB snapshots with an exponential retention ladder (ops/snapshots.py — stdlib only; shared by
deploy.py on the host and the snapshot sidecar).

Contract:
  keep_set(dates, today) -> set[date]
      Keep every snapshot younger than 1 day, plus, for every k >= 0, the OLDEST snapshot whose age in
      days is in [2^k, 2^(k+1)). No cap. Missing days just mean fewer candidates.
      (OLDEST, not newest: with daily pruning, "newest per bucket" keeps replacing each bucket's copy with
      a younger one, so nothing ever ages past 2 days. Oldest lets history climb the ladder.)
  parse_as_of(text, today) -> date      'YYYY-MM-DD' or '<N>d' (N days before today). Else ValueError.
  pick(dates, as_of) -> date            newest snapshot dated <= as_of; none -> ValueError.
  snapshot_path(dir, d) -> Path          one file per UTC date, inside dir.
  list_snapshots(dir) -> list[date]      dates of the snapshots present, ascending; ignores other files.
  take(db_path, snap_dir, today) -> Path | None
      Consistent copy of a live SQLite DB (backup API, never a raw file copy), verified with
      quick_check, written atomically. Returns the path, or None (and leaves nothing behind) when the
      copy can't be made or doesn't verify. If today's snapshot already exists, keeps it and returns it.
  prune(snap_dir, today) -> list[Path]  deletes snapshots outside keep_set; returns what it removed.

Run: uv run python webapp/tests/test_backup_snapshots.py
"""
import sqlite3
import sys
import tempfile
import threading
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'ops'))
import snapshots as s

T = date(2026, 12, 4)


def _ago(*days):
    return [T - timedelta(days=n) for n in days]


# ── the ladder ────────────────────────────────────────────────────────────────

def test_ladder_keeps_oldest_per_doubling_bucket():
    dates = _ago(*range(0, 20))  # dailies, today back to 19 days ago
    kept = s.keep_set(dates, T)
    # age 0 (<1 day); [1,2)->1; [2,4)->3; [4,8)->7; [8,16)->15; [16,32)->19
    assert kept == set(_ago(0, 1, 3, 7, 15, 19)), sorted((T - d).days for d in kept)


def test_ladder_with_gaps_uses_what_exists():
    dates = _ago(3, 6, 7, 30, 31, 100)
    kept = s.keep_set(dates, T)
    # [2,4)->3; [4,8)->7 (oldest of 6,7); [16,32)->31 (oldest of 30,31); [64,128)->100
    assert kept == set(_ago(3, 7, 31, 100)), sorted((T - d).days for d in kept)


def test_ladder_has_no_cap():
    old = _ago(5000)
    assert s.keep_set(old, T) == set(old), 'the oldest snapshot in its bucket is never dropped'


def test_a_year_of_dailies_keeps_about_nine():
    dates = _ago(*range(0, 366))
    kept = s.keep_set(dates, T)
    assert len(kept) == 10, sorted((T - d).days for d in kept)  # 0,1,2,4,8,16,32,64,128,256


def test_daily_pruning_keeps_climbing_history():
    """What actually happens in prod: one new snapshot a day, prune every day. History must keep
    reaching further back (one copy per doubling), with no doubling-bucket ever left empty."""
    today = T
    dates = {today}
    for _ in range(1000):
        today += timedelta(days=1)
        dates.add(today)
        dates = s.keep_set(dates, today)
        ages = sorted((today - d).days for d in dates)
        for k in range(ages[-1].bit_length()):
            assert any(2 ** k <= a < 2 ** (k + 1) for a in ages), f'bucket [{2**k},{2**(k+1)}) empty: {ages}'
    assert ages[-1] >= 512, f'history must reach back: {ages}'
    assert len(ages) <= 12, f'about one copy per doubling: {ages}'


def test_future_dated_snapshot_is_kept():
    assert s.keep_set([T + timedelta(days=1)], T) == {T + timedelta(days=1)}


# ── choosing a restore point ──────────────────────────────────────────────────

def test_parse_as_of():
    assert s.parse_as_of('2026-12-01', T) == date(2026, 12, 1)
    assert s.parse_as_of('4d', T) == T - timedelta(days=4)
    assert s.parse_as_of('0d', T) == T
    for bad in ('', 'yesterday', '4', '-3d', '2026-13-01', '4w'):
        try:
            s.parse_as_of(bad, T)
        except ValueError:
            continue
        raise AssertionError(f'{bad!r} should be rejected')


def test_pick_newest_at_or_before():
    dates = _ago(1, 2, 4, 8, 16)
    assert s.pick(dates, T - timedelta(days=3)) == T - timedelta(days=4)
    assert s.pick(dates, T - timedelta(days=4)) == T - timedelta(days=4)
    assert s.pick(dates, T) == T - timedelta(days=1)
    try:
        s.pick(dates, T - timedelta(days=17))
    except ValueError as e:
        assert 'oldest' in str(e).lower() or str(T - timedelta(days=16)) in str(e), e
    else:
        raise AssertionError('before the oldest snapshot must be a clear error')


# ── taking + pruning real files ───────────────────────────────────────────────

def _db(path: Path, rows=100):
    con = sqlite3.connect(path)
    con.execute('PRAGMA journal_mode=WAL')
    con.execute('CREATE TABLE stroke (id INTEGER PRIMARY KEY, v TEXT)')
    con.executemany('INSERT INTO stroke (v) VALUES (?)', [('x' * 50,)] * rows)
    con.commit()
    return con


def test_take_makes_a_verified_consistent_copy_under_writes():
    with tempfile.TemporaryDirectory() as t:
        db = Path(t) / 'app.db'
        con = _db(db, rows=2000)
        stop = threading.Event()

        def writer():
            w = sqlite3.connect(db)
            while not stop.is_set():
                w.execute('INSERT INTO stroke (v) VALUES (?)', ('y' * 50,))
                w.commit()
            w.close()

        th = threading.Thread(target=writer)
        th.start()
        try:
            out = s.take(db, Path(t) / 'snaps', T)
        finally:
            stop.set()
            th.join()
        assert out is not None and out == s.snapshot_path(Path(t) / 'snaps', T), out
        c = sqlite3.connect(out)
        assert c.execute('pragma quick_check').fetchone()[0] == 'ok'
        assert c.execute('select count(*) from stroke').fetchone()[0] >= 2000
        assert s.list_snapshots(Path(t) / 'snaps') == [T]
        con.close()


def test_take_is_idempotent_per_day():
    with tempfile.TemporaryDirectory() as t:
        db = Path(t) / 'app.db'
        _db(db).close()
        a = s.take(db, Path(t) / 'snaps', T)
        mtime = a.stat().st_mtime_ns
        b = s.take(db, Path(t) / 'snaps', T)
        assert a == b and b.stat().st_mtime_ns == mtime, "today's snapshot is kept, not retaken"


def test_take_discards_an_unusable_copy():
    with tempfile.TemporaryDirectory() as t:
        bad = Path(t) / 'app.db'
        bad.write_bytes(b'this is not a sqlite database' * 100)
        snaps = Path(t) / 'snaps'
        assert s.take(bad, snaps, T) is None
        assert not snaps.exists() or not any(snaps.iterdir()), list(snaps.iterdir())


def test_list_ignores_foreign_files_and_prune_follows_the_ladder():
    with tempfile.TemporaryDirectory() as t:
        snaps = Path(t)
        for d in _ago(*range(0, 10)):
            s.snapshot_path(snaps, d).write_bytes(b'x')
        (snaps / 'README.txt').write_text('not a snapshot')
        assert s.list_snapshots(snaps) == sorted(_ago(*range(0, 10)))
        removed = s.prune(snaps, T)
        assert sorted(s.list_snapshots(snaps)) == sorted(_ago(0, 1, 3, 7, 9))
        assert len(removed) == 5 and all(not p.exists() for p in removed)
        assert (snaps / 'README.txt').exists(), 'prune only ever touches snapshot files'


if __name__ == '__main__':
    tests = [v for k, v in sorted(globals().items()) if k.startswith('test_') and callable(v)]
    for t in tests:
        t()
        print(f'  ✓  {t.__name__}')
    print(f'\n\nALL BACKUP-SNAPSHOT TESTS PASSED ✓  ({len(tests)} checks)')
