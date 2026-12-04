"""The launch ledger (<data_dir>/launch-log.jsonl) must never hold secrets.

It lives on the data volume, so it rides into every snapshot and backup. It stays the audit trail
and the launcher -> granian-worker handoff for NON-secret config; secret_key / admin_password reach
the worker through a launcher-private handoff that is not under data_dir.

Contract:
  - write_launch_ledger(cfg) then cfg_from_ledger(path) still reconstitutes the FULL AppConfig,
    secrets included (the worker boots with the right secret_key), and can be re-read (worker respawn).
  - No file under data_dir contains the secret values after write_launch_ledger.
  - Boot scrubs older secret-bearing records out of an existing ledger, keeping everything else.

Run: uv run python webapp/tests/test_launch_ledger_secrets.py
"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from webapp.config import AppConfig
from webapp.wsgi import cfg_from_ledger, write_launch_ledger

SK = 'sk-ledger-test-5f2c9a'
PW = 'pw-ledger-test-81d0e4'


def _cfg(data_dir: Path) -> AppConfig:
    return AppConfig(data_dir=data_dir, port=5321, secret_key=SK, admin_password=PW)


def _files_containing(root: Path, needle: str):
    hits = []
    for p in root.rglob('*'):
        if p.is_file():
            try:
                if needle in p.read_text(errors='ignore'):
                    hits.append(str(p))
            except OSError:
                pass
    return hits


def test_ledger_holds_no_secrets_but_worker_gets_them():
    with tempfile.TemporaryDirectory() as t:
        data = Path(t) / 'data'
        data.mkdir()
        ledger, launch_id = write_launch_ledger(_cfg(data))
        raw = ledger.read_text()
        assert SK not in raw and PW not in raw, 'secrets must not be written to the ledger'
        for needle in (SK, PW):
            hits = _files_containing(data, needle)
            assert not hits, f'secret found on the data volume: {hits}'
        cfg, lid = cfg_from_ledger(ledger)
        assert lid == launch_id
        assert cfg.secret_key == SK, 'the worker must still receive secret_key'
        assert cfg.admin_password == PW, 'the worker must still receive admin_password for this launch'
        assert cfg.port == 5321 and cfg.data_dir == data, 'non-secret config still round-trips'
        cfg2, _ = cfg_from_ledger(ledger)
        assert cfg2.secret_key == SK, 'a respawned worker re-reads the same launch'


def test_no_password_launch_hands_over_none():
    with tempfile.TemporaryDirectory() as t:
        data = Path(t) / 'data'
        data.mkdir()
        ledger, _ = write_launch_ledger(AppConfig(data_dir=data, secret_key=SK))
        cfg, _ = cfg_from_ledger(ledger)
        assert cfg.admin_password is None, 'no password given -> admin must be left untouched'
        assert cfg.secret_key == SK


def test_boot_scrubs_old_secret_bearing_records():
    with tempfile.TemporaryDirectory() as t:
        data = Path(t) / 'data'
        data.mkdir()
        ledger = data / 'launch-log.jsonl'
        old = [
            {'ts': 1.0, 'id': 'old1', 'status': 'starting',
             'config': {'data_dir': str(data), 'port': 5000, 'secret_key': 'old-sk-aaa',
                        'admin_password': 'old-pw-bbb', 'backup': False}},
            {'ts': 2.0, 'id': 'old1', 'event': 'ready'},
            {'ts': 3.0, 'id': 'old2', 'status': 'starting',
             'config': {'data_dir': str(data), 'port': 5001, 'secret_key': 'old-sk-ccc',
                        'admin_password': None}},
        ]
        ledger.write_text(''.join(json.dumps(r) + '\n' for r in old))
        write_launch_ledger(_cfg(data))
        raw = ledger.read_text()
        for s in ('old-sk-aaa', 'old-pw-bbb', 'old-sk-ccc', SK, PW):
            assert s not in raw, f'{s} still in the ledger after boot'
        recs = [json.loads(l) for l in raw.splitlines() if l.strip()]
        by = [(r.get('id'), r.get('status') or r.get('event')) for r in recs]
        assert by[:3] == [('old1', 'starting'), ('old1', 'ready'), ('old2', 'starting')], by
        assert recs[0]['ts'] == 1.0 and recs[0]['config']['port'] == 5000, 'non-secret history kept'
        assert recs[2]['config']['port'] == 5001
        assert len(recs) == 4, 'one new starting record appended'


if __name__ == '__main__':
    tests = [v for k, v in sorted(globals().items()) if k.startswith('test_') and callable(v)]
    for t in tests:
        t()
        print(f'  ✓  {t.__name__}')
    print(f'\n\nALL LAUNCH-LEDGER-SECRETS TESTS PASSED ✓  ({len(tests)} checks)')
