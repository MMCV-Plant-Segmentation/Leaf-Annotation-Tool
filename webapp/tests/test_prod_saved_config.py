"""Prod must survive a host reboot: its app config lives in a STABLE, private, per-deployment file,
not in a /tmp dir that boot wipes (a missing bind-mount source leaves the container stopped).

Contract (deploy layer):
  deploy_lib.state_root(master, environ) -> Path
      [deploy].state_dir if set, else $XDG_STATE_HOME/leaf-annotation, else $HOME/.local/state/leaf-annotation.
      Derived ONLY from the given master + environ: no user, host, home or path is baked in.
  deploy_lib.saved_config_path(master, environ) -> Path
      <state_root>/<compose project>/prod/app-config.toml, where the compose project is
      $COMPOSE_PROJECT_NAME if set, else [deploy].compose_project_name, else the default.
  deploy_lib.write_saved_config(resolved_app, path)
      Atomic write; parent dirs created 0700, file 0600; NEVER contains admin_password.
  deploy.start_prod points the compose `app-config` secret at saved_config_path (not /tmp).
  deploy.stop(master, 'prod') removes that saved file.

Run: uv run python webapp/tests/test_prod_saved_config.py
"""
import os
import stat
import sys
import tempfile
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # repo root
import deploy_lib as d
import deploy

V = d.CURRENT_CONFIG_VERSION


def _master(project=None, state_dir=None):
    m = {'config_version': V,
         'app': {'port': 5123, 'secret_key': 'sk-saved-config-test'},
         'deploy': {'app_group': 'somegroup'}}
    if project:
        m['deploy']['compose_project_name'] = project
    if state_dir:
        m['deploy']['state_dir'] = state_dir
    return m


def _mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


# ── where the saved config lives ──────────────────────────────────────────────

def test_state_root_precedence():
    env_both = {'HOME': '/h/alice', 'XDG_STATE_HOME': '/x/alice-state'}
    env_home = {'HOME': '/h/alice'}
    assert d.state_root(_master(), env_home) == Path('/h/alice/.local/state/leaf-annotation')
    assert d.state_root(_master(), env_both) == Path('/x/alice-state/leaf-annotation')
    assert d.state_root(_master(state_dir='/srv/leaf-state'), env_both) == Path('/srv/leaf-state'), \
        '[deploy].state_dir overrides the XDG/HOME default'


def test_saved_config_path_is_per_user_and_per_project():
    a = d.saved_config_path(_master(project='leaf-a'), {'HOME': '/h/alice'})
    b = d.saved_config_path(_master(project='leaf-b'), {'HOME': '/h/alice'})
    c = d.saved_config_path(_master(project='leaf-a'), {'HOME': '/h/bob'})
    assert a == Path('/h/alice/.local/state/leaf-annotation/leaf-a/prod/app-config.toml'), a
    assert len({a, b, c}) == 3, 'two projects on one host, or two users, must never share a file'
    assert str(c).startswith('/h/bob/'), c


def test_saved_config_path_follows_compose_project_env_override():
    p = d.saved_config_path(_master(project='leaf-a'),
                            {'HOME': '/h/alice', 'COMPOSE_PROJECT_NAME': 'leaf-override'})
    assert p.parts[-3] == 'leaf-override', p


def test_saved_config_path_has_a_default_project():
    p = d.saved_config_path(_master(), {'HOME': '/h/alice'})
    assert p.parts[-3] and p.name == 'app-config.toml', p


def test_saved_config_lives_under_the_given_home():
    p = d.saved_config_path(_master(), {'HOME': '/h/carol'})
    assert str(p).startswith('/h/carol/'), p
    assert not str(p).startswith(tempfile.gettempdir()), 'boot wipes the temp dir'


# ── what the saved file holds ─────────────────────────────────────────────────

def test_write_saved_config_perms_and_no_admin_password():
    with tempfile.TemporaryDirectory() as t:
        path = Path(t) / 'state' / 'proj' / 'prod' / 'app-config.toml'
        d.write_saved_config({'port': 5123, 'secret_key': 'sk-1', 'admin_password': 'pw-never-on-disk'}, path)
        assert path.is_file()
        assert _mode(path) == 0o600, oct(_mode(path))
        assert _mode(path.parent) == 0o700, oct(_mode(path.parent))
        raw = path.read_text()
        assert 'pw-never-on-disk' not in raw and 'admin_password' not in raw, \
            'admin_password must never be persisted: a restart would re-apply it'
        assert tomllib.loads(raw)['secret_key'] == 'sk-1'


def test_write_saved_config_overwrites_atomically():
    with tempfile.TemporaryDirectory() as t:
        path = Path(t) / 'p' / 'prod' / 'app-config.toml'
        d.write_saved_config({'secret_key': 'old'}, path)
        d.write_saved_config({'secret_key': 'new'}, path)
        assert tomllib.loads(path.read_text())['secret_key'] == 'new'
        assert _mode(path) == 0o600
        leftovers = [x.name for x in path.parent.iterdir() if x.name != path.name]
        assert leftovers == [], f'temp files left behind: {leftovers}'


# ── deploy.py wiring (docker + build stubbed out) ─────────────────────────────

class _Rec:
    def __init__(self):
        self.calls = []

    def __call__(self, cmd, *a, **kw):
        self.calls.append((list(cmd), kw.get('env')))

        class R:
            returncode = 0
            stdout = ''
            stderr = ''
        return R()


def _stub_deploy(rec):
    saved = {k: getattr(deploy, k) for k in
             ('sh', 'bake', 'resolve_build_root', 'cleanup_worktree', '_ensure_prod_volume', 'identity')}
    deploy.sh = rec
    deploy.bake = lambda *a, **k: None
    deploy.resolve_build_root = lambda branch: (deploy.ROOT, None)
    deploy.cleanup_worktree = lambda wt: None
    deploy._ensure_prod_volume = lambda *a, **k: None
    deploy.identity = lambda master: ('1234', '5678')
    return saved


def _restore(saved):
    for k, v in saved.items():
        setattr(deploy, k, v)


def _with_env(**kv):
    old = {k: os.environ.get(k) for k in kv}
    for k, v in kv.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    return old


def test_start_prod_mounts_the_saved_config_not_tmp():
    with tempfile.TemporaryDirectory() as t:
        old = _with_env(HOME=t, XDG_STATE_HOME=None, COMPOSE_PROJECT_NAME=None)
        rec = _Rec()
        saved = _stub_deploy(rec)
        try:
            master = _master(project='leaf-ut')
            deploy.start_prod(master, with_backup=False, branch=None)
            expected = d.saved_config_path(master, dict(os.environ))
            ups = [(c, e) for c, e in rec.calls if c[:2] == ['docker', 'compose'] and 'up' in c]
            assert ups, f'no compose up issued: {rec.calls}'
            env = ups[-1][1]
            assert env and env.get('APP_CONFIG_FILE') == str(expected), \
                f"compose secret must point at the saved config {expected}, got {env and env.get('APP_CONFIG_FILE')}"
            assert expected.is_file() and _mode(expected) == 0o600
            assert tomllib.loads(expected.read_text())['secret_key'] == 'sk-saved-config-test'
        finally:
            _restore(saved)
            _with_env(**old)


def test_stop_prod_removes_the_saved_config():
    with tempfile.TemporaryDirectory() as t:
        old = _with_env(HOME=t, XDG_STATE_HOME=None, COMPOSE_PROJECT_NAME=None)
        rec = _Rec()
        saved = _stub_deploy(rec)
        try:
            master = _master(project='leaf-ut')
            path = d.saved_config_path(master, dict(os.environ))
            d.write_saved_config({'secret_key': 'x'}, path)
            deploy.stop(master, 'prod')
            assert not path.exists(), 'stop prod must remove the saved config'
        finally:
            _restore(saved)
            _with_env(**old)


if __name__ == '__main__':
    tests = [v for k, v in sorted(globals().items()) if k.startswith('test_') and callable(v)]
    for t in tests:
        t()
        print(f'  ✓  {t.__name__}')
    print(f'\n\nALL PROD-SAVED-CONFIG TESTS PASSED ✓  ({len(tests)} checks)')
