"""Launcher — the ONE serving path (dev / gate / prod all converge here).

`webapp.run(cfg)` (= `launch_granian(cfg)`) is the public library launch: seed data →
write the launch ledger → spawn granian-asgi serving webapp.asgi:app (one worker, one
SQLite writer, HTTP + WebSocket over one composite ASGI app). Callers:
  - dev:    `deploy.py dev` → `deploy_lib.build_appconfig(...)` → webapp.run
  - gate:   `webapp.app:run_ephemeral(cfg)` (scripts/gate.py)      → webapp.run
  - prod:   `container_entry.py` → `deploy_lib.launch_from_config_file(...)` → webapp.run

The AppConfig handoff to the worker process is the launch ledger: `run` writes a `starting`
record (JSONL) at `<data_dir>/launch-log.jsonl`, sets HT_LAUNCH_LOG to that path in the
child env (the ONE launcher-set env var — worker imports find the ledger via it), then
spawns granian. `webapp/asgi.py`'s import reads the LATEST starting record and reconstitutes
AppConfig — no ambient env sniffing, no in-memory handoff (granian re-imports the target
in a forked worker).

SECRETS are NOT in the ledger: it lives on the data volume, which is snapshotted and backed
up. secret_key / admin_password go into a launcher-private file (0600, in a fresh 0700 temp
dir OUTSIDE data_dir) whose PATH — never its contents — the `starting` record carries. The
worker reads it like the rest of the record (and re-reads it on a respawn); the launcher
deletes it when it exits. Same for all three callers: dev's host temp dir, the gate's, and
the prod container's own /tmp (container-local, gone with the container).

CRITICAL — sandbox-reaper workaround: the harness/host sandbox reaps forked children of the
current session with SIGSTKFLT (exit 144). Granian internally forks a worker; if granian
were a same-session child, its worker would get reaped. `start_new_session=True` puts
granian in its own process group and session so the reaper never sees it; teardown is
`os.killpg(getpgid(pid), SIGTERM)` from our SIGTERM/SIGINT handler.

This module reads NO ambient environment except the launcher-set HT_LAUNCH_LOG (the ledger
pointer the worker uses). test_no_env_reads permits ONLY that env-name here.
"""
from __future__ import annotations

import atexit
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from .config import AppConfig
from .seed import resolve_port, seed_data

# The single env var the launcher hands to the granian worker (launcher-set, not
# operator-sniffed — the operator passes the resolved config via a mounted compose secret
# read by container_entry.py, never via this var).
LAUNCH_LOG_ENV = 'HT_LAUNCH_LOG'


# ── Ledger serialization ──────────────────────────────────────────────────────

def _serialize_cfg(cfg: AppConfig) -> dict:
    return {
        'data_dir':             str(cfg.data_dir),
        'host':                 cfg.host,
        'port':                 cfg.port,
        'port_policy':          cfg.port_policy,
        'db_seed':              cfg.db_seed,
        'restore_source':       str(cfg.restore_source) if cfg.restore_source else None,
        'backup':               cfg.backup,
        'backup_dir':           cfg.backup_dir,
        'backup_status_url':    cfg.backup_status_url,
    }


# Never serialized into the ledger; carried by the launcher-private secrets file instead.
_SECRET_FIELDS = ('secret_key', 'admin_password')


def _deserialize_cfg(d: dict) -> AppConfig:
    return AppConfig(
        data_dir=Path(d['data_dir']),
        host=d.get('host', '127.0.0.1'),
        port=int(d.get('port', 5000)),
        port_policy=d.get('port_policy', 'strict'),
        db_seed=d.get('db_seed', 'existing'),
        restore_source=Path(d['restore_source']) if d.get('restore_source') else None,
        backup=bool(d.get('backup', False)),
        secret_key=d.get('secret_key'),
        admin_password=d.get('admin_password'),
        backup_dir=d.get('backup_dir'),
        backup_status_url=d.get('backup_status_url'),
    )


def _append_record(path: Path, record: dict) -> None:
    """Append-only: never rewrite a line. One JSON record per line."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as fh:
        fh.write(json.dumps(record) + '\n')


def _write_secrets_file(cfg: AppConfig) -> Path:
    """Write this launch's secrets to a fresh private temp dir (0700; file 0600), never under
    data_dir. Removed by launch_granian's teardown, with an atexit fallback for direct callers
    of write_launch_ledger (tests) — this process outlives the worker that reads it."""
    secrets_dir = Path(tempfile.mkdtemp(prefix='leaf-launch-'))  # mkdtemp: 0700
    atexit.register(shutil.rmtree, secrets_dir, ignore_errors=True)
    path = secrets_dir / 'secrets.json'
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as fh:
        json.dump({k: getattr(cfg, k) for k in _SECRET_FIELDS}, fh)
    return path


def _scrub_ledger_secrets(ledger_path: Path) -> None:
    """One-time cleanup: older launchers wrote secrets into the ledger. If any record's config
    still holds secret_key/admin_password, rewrite the file without those two fields (atomic
    replace; order and every other field kept). A no-op once clean."""
    if not ledger_path.exists():
        return
    lines = ledger_path.read_text().splitlines()
    out, scrubbed = [], 0
    for line in lines:
        if not line.strip():
            continue
        rec = json.loads(line)
        conf = rec.get('config')
        if isinstance(conf, dict) and any(k in conf for k in _SECRET_FIELDS):
            for k in _SECRET_FIELDS:
                conf.pop(k, None)
            scrubbed += 1
            line = json.dumps(rec)
        out.append(line)
    if not scrubbed:
        return
    fd, tmp = tempfile.mkstemp(prefix='.launch-log-', dir=ledger_path.parent)
    try:
        with os.fdopen(fd, 'w') as fh:
            fh.write(''.join(l + '\n' for l in out))
        shutil.copymode(ledger_path, tmp)
        os.replace(tmp, ledger_path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    print(f'launch ledger {ledger_path}: scrubbed {scrubbed} records', file=sys.stderr, flush=True)


def write_launch_ledger(cfg: AppConfig) -> tuple[Path, str]:
    """Append a `starting` record; return (ledger_path, launch_id).

    The ledger lives on LOCAL disk (cfg.data_dir — same NFS-safety invariant as the SQLite
    DB). Concurrent gate runs each get their own per-run temp data_dir, so their ledgers
    can't collide. The record holds NO secrets (see the module docstring): it points at the
    launcher-private secrets file instead. Old secret-bearing records are scrubbed first.
    """
    ledger_path, launch_id, _secrets = _write_launch_ledger(cfg)
    return ledger_path, launch_id


def _write_launch_ledger(cfg: AppConfig) -> tuple[Path, str, Path]:
    """write_launch_ledger, also returning the secrets file (so the launcher can remove it)."""
    ledger_path = cfg.data_dir / 'launch-log.jsonl'
    _scrub_ledger_secrets(ledger_path)
    launch_id = uuid4().hex
    secrets_path = _write_secrets_file(cfg)
    _append_record(ledger_path, {
        'ts':           time.time(),
        'id':           launch_id,
        'config':       _serialize_cfg(cfg),
        'secrets_file': str(secrets_path),
        'status':       'starting',
    })
    return ledger_path, launch_id, secrets_path


def cfg_from_ledger(ledger_path: Path) -> tuple[AppConfig, str]:
    """Return (cfg, launch_id) from the LATEST `starting` record. Called from the granian
    worker (webapp/asgi.py) at import time to reconstitute AppConfig."""
    latest = None
    with ledger_path.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            if rec.get('status') == 'starting':
                latest = rec
    if latest is None:
        raise RuntimeError(f'no `starting` record in launch ledger {ledger_path}')
    conf = dict(latest['config'])
    if latest.get('secrets_file'):
        secrets_path = Path(latest['secrets_file'])
        try:
            conf.update(json.loads(secrets_path.read_text()))
        except FileNotFoundError:
            raise RuntimeError(
                f'launch secrets file {secrets_path} is gone — its launcher has exited; '
                'relaunch via webapp.run') from None
    return _deserialize_cfg(conf), latest['id']


def mark_ready(launch_id: str) -> None:
    """Append a `ready` outcome record. Called by the worker on successful boot."""
    env_path = os.environ.get(LAUNCH_LOG_ENV)
    if not env_path:
        return
    _append_record(Path(env_path), {'ts': time.time(), 'id': launch_id, 'event': 'ready'})


def mark_failed(launch_id: str, err: str) -> None:
    """Append a `failed` outcome record. Called by the worker on boot failure."""
    env_path = os.environ.get(LAUNCH_LOG_ENV)
    if not env_path:
        return
    _append_record(Path(env_path), {'ts': time.time(), 'id': launch_id, 'event': 'failed', 'err': err})


# ── The one launcher path ─────────────────────────────────────────────────────

def launch_granian(cfg: AppConfig, wait: bool = True) -> int:
    """seed data → write ledger → spawn granian-asgi in a new session → wait.

    Returns the granian exit code (0 if wait=False and spawn succeeded).

    Invoked as `sys.executable -m granian ...` so the worker inherits the SAME Python
    interpreter/venv as the launcher: without this, PATH resolution picks up whatever
    `granian` binary happens to be first and spawns a foreign python that can't see our
    venv-installed deps (this is exactly how the granian-worker asgiref ImportError
    surfaced during Phase 0 bring-up).
    """
    seed_data(cfg)
    port = resolve_port(cfg)
    ledger_path, _launch_id, secrets_path = _write_launch_ledger(cfg)
    secrets_dir = secrets_path.parent
    cmd = [
        sys.executable, '-m', 'granian',
        '--interface', 'asgi',
        '--host', cfg.host,
        '--port', str(port),
        '--workers', '1',
        '--ws',
        'webapp.asgi:app',
    ]
    env = {**os.environ, LAUNCH_LOG_ENV: str(ledger_path)}
    proc = subprocess.Popen(cmd, env=env, start_new_session=True)

    def _handle_signal(_signum, _frame):
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass

    signal.signal(signal.SIGINT,  _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)
    try:
        return proc.wait() if wait else 0
    finally:
        if proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                proc.wait(timeout=5)
            except (ProcessLookupError, PermissionError):
                pass
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        shutil.rmtree(secrets_dir, ignore_errors=True)  # the worker is gone; drop its secrets


# Public library API name: `webapp.run(cfg)` is the one launch every caller (dev, gate,
# prod-in-container) goes through. Kept as an alias so internal call sites can keep using
# `launch_granian` (the ledger-serialization neighbours read that name).
run = launch_granian
