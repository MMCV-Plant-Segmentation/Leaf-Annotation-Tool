"""Prod backups are ON by default once a backup folder is configured; never required.

Contract (deploy layer):
  deploy_lib.backup_plan(master, with_backup) -> (enabled: bool, message: str)
      with_backup: None (flag absent) | True (--with-backup / --with-backup=yes) | False (=no)
      no backup_dir, None              -> (False, message saying backups are OFF)
      no backup_dir, True              -> ValueError (explicitly asked for, nothing to back up to)
      backup_dir set, None or True     -> (True, ...)
      backup_dir set, False            -> (False, message naming --with-backup=no)
  CLI (Christian, 2026-12-04): `start prod --with-backup[=yes|no]`; bare --with-backup means yes; the
       default (absent) is yes whenever a backup folder is configured. There is no --no-backup.
       `restore` and `start test` take `--as-of <when>`. `backups` lists restore points.
  deploy.start_prod(master, with_backup, branch, admin_password=None):
      composes compose.backup.yaml iff backups are enabled; prints the plan's message; a configured
      but missing/unreachable backup folder still starts (with the sidecars) and warns loudly.
  deploy.restore(master, as_of=None): with as_of, restores the snapshot ops/snapshots.pick() chooses.
  compose.backup.yaml mounts nothing from ./ops (sidecar configs are baked in, so the checkout's
  location can't break a boot).

Run: uv run python webapp/tests/test_backup_default.py
"""
import contextlib
import io
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'ops'))
import deploy_lib as d
import deploy
import snapshots

V = d.CURRENT_CONFIG_VERSION


def _master(backup_dir=None):
    m = {'config_version': V,
         'app': {'port': 5123, 'secret_key': 'sk-backup-test'},
         'deploy': {'app_group': 'somegroup', 'compose_project_name': 'leaf-bk'}}
    if backup_dir is not None:
        m['backup'] = {'backup_dir': str(backup_dir)}
    return m


# ── the decision ──────────────────────────────────────────────────────────────

def test_backup_plan():
    on, msg = d.backup_plan(_master(), with_backup=None)
    assert on is False and 'OFF' in msg, msg
    on, msg = d.backup_plan(_master('/srv/bk'), with_backup=None)
    assert on is True, msg
    on, msg = d.backup_plan(_master('/srv/bk'), with_backup=True)
    assert on is True, msg
    on, msg = d.backup_plan(_master('/srv/bk'), with_backup=False)
    assert on is False and '--with-backup=no' in msg, msg
    on, msg = d.backup_plan(_master(), with_backup=False)
    assert on is False
    try:
        d.backup_plan(_master(), with_backup=True)
    except ValueError as e:
        assert 'backup_dir' in str(e), e
    else:
        raise AssertionError('--with-backup=yes with no backup folder must fail loudly')


# ── CLI ───────────────────────────────────────────────────────────────────────

class _Called(Exception):
    pass


def _run_main(argv, master=None, **stubs):
    """Run deploy.main() with argv; stub load_master + the named entry points. Returns
    (exit_message_or_None, stdout, stderr)."""
    saved = {'load_master': deploy.load_master, **{k: getattr(deploy, k) for k in stubs}}
    deploy.load_master = lambda *a, **k: master if master is not None else _master('/srv/bk')
    for k, v in stubs.items():
        setattr(deploy, k, v)
    old_argv = sys.argv
    sys.argv = ['deploy.py', *argv]
    out, err = io.StringIO(), io.StringIO()
    exit_msg = None
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                deploy.main()
            except SystemExit as e:
                exit_msg = str(e.code) if e.code not in (None, 0) else None
    finally:
        sys.argv = old_argv
        for k, v in saved.items():
            setattr(deploy, k, v)
    return exit_msg, out.getvalue(), err.getvalue()


def test_with_backup_values_reach_start_prod():
    got = []

    def fake(master, with_backup, branch, admin_password=None):
        got.append(with_backup)
    for argv, want in ((['start', 'prod'], None),
                       (['start', 'prod', '--with-backup'], True),
                       (['start', 'prod', '--with-backup=yes'], True),
                       (['start', 'prod', '--with-backup=no'], False)):
        got.clear()
        msg, out, err = _run_main(argv, start_prod=fake)
        assert msg is None and got == [want], (argv, got, msg, err)


def test_bad_backup_flags_fail_loudly():
    def boom(*a, **k):
        raise AssertionError('must not start anything')
    for argv in (['start', 'prod', '--with-backup=maybe'], ['start', 'prod', '--no-backup']):
        msg, out, err = _run_main(argv, start_prod=boom)
        assert msg is not None, f'{argv} must exit non-zero'


def test_as_of_reaches_restore_and_test_restore():
    got = {}
    _run_main(['restore', '--as-of', '4d'], restore=lambda master, as_of=None: got.update(r=as_of))
    assert got.get('r') == '4d', got

    def fake_test(*a, as_of=None, **k):
        got.update(t=as_of)
    _run_main(['start', 'test', '--data-mode', 'restore', '--as-of', '2026-12-01'], start_test=fake_test)
    assert got.get('t') == '2026-12-01', got


# ── start_prod wiring (docker + build stubbed) ────────────────────────────────

class _Rec:
    def __init__(self):
        self.calls = []

    def __call__(self, cmd, *a, **kw):
        self.calls.append([str(c) for c in cmd])

        class R:
            returncode = 0
            stdout = ''
            stderr = ''
        return R()


@contextlib.contextmanager
def _stubbed(tmp_home):
    rec = _Rec()
    names = ('sh', 'bake', 'resolve_build_root', 'cleanup_worktree', '_ensure_prod_volume', 'identity')
    saved = {k: getattr(deploy, k) for k in names}
    old_env = {k: os.environ.get(k) for k in ('HOME', 'XDG_STATE_HOME', 'COMPOSE_PROJECT_NAME')}
    os.environ['HOME'] = tmp_home
    os.environ.pop('XDG_STATE_HOME', None)
    os.environ.pop('COMPOSE_PROJECT_NAME', None)
    deploy.sh = rec
    deploy.bake = lambda *a, **k: None
    deploy.resolve_build_root = lambda branch: (deploy.ROOT, None)
    deploy.cleanup_worktree = lambda wt: None
    deploy._ensure_prod_volume = lambda *a, **k: None
    deploy.identity = lambda master: ('1234', '5678')
    try:
        yield rec
    finally:
        for k, v in saved.items():
            setattr(deploy, k, v)
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _up_uses_backup(rec):
    ups = [c for c in rec.calls if c[:2] == ['docker', 'compose'] and 'up' in c]
    assert ups, f'no compose up: {rec.calls}'
    return 'compose.backup.yaml' in ups[-1]


def _start(master, with_backup):
    err, out = io.StringIO(), io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
        deploy.start_prod(master, with_backup=with_backup, branch=None)
    return out.getvalue() + err.getvalue()


def test_start_prod_defaults_on_when_configured():
    with tempfile.TemporaryDirectory() as t:
        bk = Path(t) / 'backup'
        bk.mkdir()
        with _stubbed(t) as rec:
            _start(_master(bk), with_backup=None)
            assert _up_uses_backup(rec), 'configured backup folder -> sidecars on by default'


def test_start_prod_with_backup_no_opts_out():
    with tempfile.TemporaryDirectory() as t:
        bk = Path(t) / 'backup'
        bk.mkdir()
        with _stubbed(t) as rec:
            text = _start(_master(bk), with_backup=False)
            assert not _up_uses_backup(rec)
            assert '--with-backup=no' in text, text


def test_start_prod_with_backup_yes_but_no_folder_refuses():
    with tempfile.TemporaryDirectory() as t:
        with _stubbed(t) as rec:
            try:
                _start(_master(), with_backup=True)
            except SystemExit as e:
                assert e.code not in (None, 0)
            else:
                raise AssertionError('explicit --with-backup with no backup folder must fail')
            assert not [c for c in rec.calls if 'up' in c], 'nothing started'


def test_start_prod_without_backup_folder_still_starts_and_warns():
    with tempfile.TemporaryDirectory() as t:
        with _stubbed(t) as rec:
            text = _start(_master(), with_backup=None)
            assert not _up_uses_backup(rec), 'no backup folder configured -> no sidecars'
            assert 'OFF' in text, f'loud "backups are OFF": {text!r}'


def test_start_prod_with_unreachable_backup_folder_still_starts_and_warns():
    with tempfile.TemporaryDirectory() as t:
        missing = Path(t) / 'not-mounted-yet' / 'backup'
        with _stubbed(t) as rec:
            text = _start(_master(missing), with_backup=None)
            assert _up_uses_backup(rec), 'sidecars still start; they wait for the folder'
            assert 'WARNING' in text.upper() and str(missing) in text, text


# ── restore --as-of ───────────────────────────────────────────────────────────

def test_restore_as_of_uses_the_picked_snapshot():
    today = datetime.now(timezone.utc).date()
    with tempfile.TemporaryDirectory() as t:
        bk = Path(t) / 'backup'
        sd = bk / 'snapshots'
        sd.mkdir(parents=True)
        days = [1, 3, 7, 15]
        for n in days:
            snapshots.snapshot_path(sd, today - timedelta(days=n)).write_bytes(b'x')
        want = snapshots.snapshot_path(sd, today - timedelta(days=7)).name  # newest at/before 4 days ago
        with _stubbed(t) as rec:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                deploy.restore(_master(bk), as_of='4d')
            flat = ' '.join(' '.join(c) for c in rec.calls)
            assert want in flat, f'restore must use {want}: {rec.calls}'
            for other in (1, 3, 15):
                assert snapshots.snapshot_path(sd, today - timedelta(days=other)).name not in flat


def test_restore_as_of_before_oldest_fails_clearly():
    today = datetime.now(timezone.utc).date()
    with tempfile.TemporaryDirectory() as t:
        bk = Path(t) / 'backup'
        sd = bk / 'snapshots'
        sd.mkdir(parents=True)
        snapshots.snapshot_path(sd, today - timedelta(days=2)).write_bytes(b'x')
        with _stubbed(t) as rec:
            try:
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    deploy.restore(_master(bk), as_of='30d')
            except SystemExit as e:
                assert e.code not in (None, 0)
            else:
                raise AssertionError('as-of before the oldest snapshot must fail')
            assert not [c for c in rec.calls if 'run' in c], 'nothing restored'


# ── listing ───────────────────────────────────────────────────────────────────

def test_backups_lists_snapshots_newest_first():
    today = datetime.now(timezone.utc).date()
    with tempfile.TemporaryDirectory() as t:
        bk = Path(t) / 'backup'
        sd = bk / 'snapshots'
        sd.mkdir(parents=True)
        ds = [today - timedelta(days=n) for n in (1, 3, 7)]
        for x in ds:
            snapshots.snapshot_path(sd, x).write_bytes(b'x' * 10)
        msg, out, err = _run_main(['backups'], master=_master(bk))
        assert msg is None, msg
        pos = [out.find(str(x)) for x in ds]
        assert all(p >= 0 for p in pos), out
        assert pos == sorted(pos), f'newest first: {out}'


# ── sidecars can't be broken by the checkout's location ──────────────────────

def test_backup_compose_mounts_nothing_from_the_checkout():
    text = (ROOT / 'compose.backup.yaml').read_text()
    lines = [l for l in text.splitlines() if not l.lstrip().startswith('#')]
    bad = [l.strip() for l in lines if './ops/' in l]
    assert not bad, f'sidecar configs must be baked into images, not mounted from the checkout: {bad}'


if __name__ == '__main__':
    tests = [v for k, v in sorted(globals().items()) if k.startswith('test_') and callable(v)]
    for t in tests:
        t()
        print(f'  ✓  {t.__name__}')
    print(f'\n\nALL BACKUP-DEFAULT TESTS PASSED ✓  ({len(tests)} checks)')
