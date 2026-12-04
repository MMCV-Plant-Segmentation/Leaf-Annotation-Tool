"""deploy_lib — the ONE shared "resolve sectioned config → AppConfig → launch" path.

Deploy-side library (NOT inside `webapp`): imported by both `deploy.py` (host, drives compose
+ dev) and `container_entry.py` (in-container, thin Dockerfile CMD). Sharing this module is
what keeps the host and the container's launch semantics from drifting.

Two responsibilities:

  resolve(master_cfg, mode) → {service_name: flat_config_dict}
      Read the sectioned master (app.config.toml sections [app] / [backup] / [deploy] / [dev]),
      expand shared values ONCE, and return a flat per-service slice ready to hand to
      build_appconfig() or to write out as a compose-secret file. `mode` is 'prod' or 'dev' —
      the ONLY situational knob the deploy layer owns. The app never sees the sections.

  launch_from_config_file(path) → int
      Read a resolved (flat) service config file → build_appconfig() → webapp.run(cfg). Called
      by container_entry.py; the mounted compose secret at /run/secrets/app-config is that file.

Secrets never touch env or the CLI (both leak via `docker inspect`/`ps`) — they ride inside the
resolved config file, mounted as a compose secret. deploy.py's prod path writes the resolved app
slice to a STABLE per-user, per-project file (saved_config_path: 0600 in 0700 dirs under the
state root), points the compose `secrets: file:` at it, and lets Compose mount it read-only at
/run/secrets/<name>. It must outlive a host reboot: `restart: unless-stopped` re-mounts the same
source path at boot, and a vanished source (the old /tmp location) leaves the container stopped.
The saved file never holds admin_password (see write_saved_config).
"""
from __future__ import annotations

import os
import tempfile
import tomllib
from pathlib import Path
from typing import Any


# ── Master config loading + versioning ────────────────────────────────────────

# Bump when the sectioned schema changes incompatibly. A config without a matching
# `config_version` is rejected loudly (never parsed on a best-effort guess) — the operator
# runs `./deploy.py migrate-config`, which regroups losslessly. This is the guard against a
# new deploy.py silently mis-reading (or crashing on) an old flat/legacy config.
CURRENT_CONFIG_VERSION = 1

# Where each flat/legacy key belongs in the sectioned schema. Anything not listed stays in
# [app] (that's where most app values live). `admin_password` is DROPPED on migration — it's
# CLI-only now (`--admin-password`), never persisted in the config file.
_BACKUP_KEYS = {'backup_dir'}
_DEPLOY_KEYS = {'app_group', 'compose_project_name', 'state_dir'}
_DROP_KEYS = {'admin_password'}
_SECTIONS = ('app', 'backup', 'deploy', 'dev')


class ConfigVersionError(Exception):
    """Raised when app.config.toml is missing/old `config_version` — the caller reports it
    with the migrate-config instruction rather than crashing on a parse error downstream."""


def load_master_raw(path: Path) -> dict[str, Any]:
    """Load the config file with NO version validation (returns {} if missing). Used by
    migrate-config / the wizard, which must read old/legacy files to upgrade or pre-fill."""
    path = Path(path)
    if not path.exists():
        return {}
    with path.open('rb') as fh:
        return tomllib.load(fh)


def validate_master_version(master: dict[str, Any], path: Path | str = 'app.config.toml') -> None:
    """Raise ConfigVersionError unless `master` is the current schema version. An empty
    master (no file) is fine — required-value checks happen later, per command."""
    if not master:
        return
    version = master.get('config_version')
    if version == CURRENT_CONFIG_VERSION:
        return
    if version is None:
        raise ConfigVersionError(
            f'{path} has no `config_version` — it looks like a pre-{CURRENT_CONFIG_VERSION} '
            f'(legacy/flat) config. Re-run  ./deploy.py create-config  (it pre-fills from your '
            f'existing values), or  ./deploy.py migrate-config  to upgrade it in place.')
    raise ConfigVersionError(
        f'{path} is config_version {version}, but this deploy.py expects '
        f'{CURRENT_CONFIG_VERSION}. Re-run  ./deploy.py create-config  (pre-fills from your '
        f'existing values), or  ./deploy.py migrate-config  to upgrade it in place.')


def load_master(path: Path) -> dict[str, Any]:
    """Load the sectioned master config file (app.config.toml), validating its version.
    Raises ConfigVersionError on a missing/old `config_version`."""
    master = load_master_raw(path)
    validate_master_version(master, path)
    return master


def migrate_master(raw: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Upgrade a legacy config (flat OR unversioned-sectioned) to the current sectioned schema.
    Lossless except `admin_password`, which is intentionally dropped (now CLI-only). Returns
    (migrated_master, dropped_admin_password)."""
    dropped = False
    has_sections = any(isinstance(raw.get(s), dict) for s in _SECTIONS)
    if has_sections:
        out: dict[str, Any] = {s: dict(raw[s]) for s in _SECTIONS if isinstance(raw.get(s), dict)}
        out.setdefault('app', {})
    else:
        out = {'app': {}, 'backup': {}, 'deploy': {}, 'dev': {}}
        for key, value in raw.items():
            if key == 'config_version':
                continue
            if key in _DROP_KEYS:
                dropped = True
            elif key in _BACKUP_KEYS:
                out['backup'][key] = value
            elif key in _DEPLOY_KEYS:
                out['deploy'][key] = value
            else:
                out['app'][key] = value  # app values + anything unrecognised
    if out.get('app', {}).pop('admin_password', _MISSING) is not _MISSING:
        dropped = True
    out.setdefault('dev', {}).setdefault('host', '127.0.0.1')
    out = {k: v for k, v in out.items() if v or k == 'app'}  # drop empty sections
    out['config_version'] = CURRENT_CONFIG_VERSION
    return out, dropped


_MISSING = object()


def dumps_master(master: dict[str, Any]) -> str:
    """Serialise a sectioned master dict back to TOML text (config_version first, then the
    sections in canonical order). Shared by create-config and migrate-config so both emit the
    same shape."""
    lines = [
        '# app.config.toml — sectioned config for the Leaf Annotation stack.',
        '# GITIGNORED; may contain secrets (secret_key). Managed by ./deploy.py',
        '# (create-config / migrate-config). admin_password is NOT stored here — it is a',
        '# CLI-only --admin-password flag used to seed the admin on a fresh DB.',
        f'config_version = {master.get("config_version", CURRENT_CONFIG_VERSION)}',
        '',
    ]
    for section in _SECTIONS:
        body = master.get(section)
        if not body:
            continue
        lines.append(f'[{section}]')
        for key, value in body.items():
            if value is None:
                continue
            lines.append(f'{key} = {_toml_literal(value)}')
        lines.append('')
    return '\n'.join(lines).rstrip() + '\n'


# ── Resolve ───────────────────────────────────────────────────────────────────

def resolve(master: dict[str, Any], mode: str) -> dict[str, dict[str, Any]]:
    """Read the sectioned master, apply mode overrides, expand shared values ONCE, and return
    {service_name: flat_config_dict}. Fully mode-agnostic downstream — dev and prod both
    flatten the same [app] slice (plus [dev] overrides for dev). Deploy owns the situational
    mode knob; the app just gets a flat dict.

    Sectioned master schema (config_version = current):
        [app]      data_dir, host, port, secret_key, backup_status_url
        [backup]   backup_dir                 (shared: also folded into [app].backup_dir for
                                               the admin panel's display)
        [deploy]   app_group, compose_project_name, state_dir (optional; see state_root)
        [dev]      dev-only overrides for the app slice (typically host = "127.0.0.1")

    `admin_password` is NOT a schema key — it is supplied per-run via deploy.py's
    --admin-password flag (which SETS the admin: creates on an empty DB, overwrites otherwise)
    and injected into the resolved slice there, never read from the file. Any stray
    `admin_password` in [app] is dropped here so it can't silently affect the admin.

    Shared values live in ONE place — deploy_lib.resolve folds them into the per-service
    slices, so app.config.toml never duplicates.
    """
    if mode not in ('prod', 'dev'):
        raise ValueError(f'unknown mode: {mode!r} (expected prod|dev)')

    app_section    = dict(master.get('app') or {})
    app_section.pop('admin_password', None)  # CLI-only (--admin-password); never sourced from the file
    backup_section = dict(master.get('backup') or {})
    dev_section    = dict(master.get('dev') or {})

    # Shared value: [backup].backup_dir is the single source of truth for the host backup
    # location; the app slice inherits it (for the admin panel display + AppConfig.backup_dir)
    # unless [app] explicitly overrode it.
    if backup_section.get('backup_dir') and 'backup_dir' not in app_section:
        app_section['backup_dir'] = backup_section['backup_dir']

    # Mode overrides: [dev] wins on the app slice for dev; prod uses the app slice verbatim
    # (there is no [prod] section — prod IS the canonical config).
    if mode == 'dev':
        for key, value in dev_section.items():
            app_section[key] = value

    # Mode-specific bind default: prod binds 0.0.0.0 (Docker); dev binds 127.0.0.1 (local).
    # Only applies when neither [app] nor [dev] said otherwise.
    if 'host' not in app_section:
        app_section['host'] = '0.0.0.0' if mode == 'prod' else '127.0.0.1'
    app_section.setdefault('port', 5000)

    # Mode-specific data_dir default: prod runs in-container against the mounted Docker
    # volume at /data; dev falls through to default_data_dir()'s local XDG path (handled
    # by build_appconfig when data_dir stays unset).
    if mode == 'prod':
        app_section.setdefault('data_dir', '/data')

    return {'app': app_section}


# ── AppConfig builder ─────────────────────────────────────────────────────────

def build_appconfig(cfg_dict: dict[str, Any]):
    """Flat resolved dict → AppConfig. Mirrors what the old webapp/wsgi.py:_prod_cfg_from_env
    did, minus any environment sniffing (everything comes from `cfg_dict`)."""
    from webapp.config import AppConfig, default_data_dir

    data_dir_val = cfg_dict.get('data_dir')
    port_val = cfg_dict.get('port', 5000)
    return AppConfig(
        data_dir=Path(data_dir_val) if data_dir_val else default_data_dir(),
        host=cfg_dict.get('host', '127.0.0.1'),
        port=int(port_val),
        port_policy='strict',
        db_seed='existing',
        backup=bool(cfg_dict.get('backup', False)),
        secret_key=cfg_dict.get('secret_key'),
        admin_password=cfg_dict.get('admin_password'),
        backup_dir=cfg_dict.get('backup_dir'),
        backup_status_url=cfg_dict.get('backup_status_url'),
    )


# ── Compose-secret file emission ──────────────────────────────────────────────

def _toml_literal(value: Any) -> str:
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    escaped = str(value).replace('\\', '\\\\').replace('"', '\\"')
    return '"' + escaped + '"'


def write_service_config(config_dict: dict[str, Any], dest: Path) -> None:
    """Write a flat resolved service slice as TOML at `dest`, mode 0600. Compose mounts it
    as a secret (read-only) at /run/secrets/<name> inside the container; container_entry
    reads it back via launch_from_config_file."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(_service_config_text(config_dict))
    os.chmod(dest, 0o600)


def _service_config_text(config_dict: dict[str, Any]) -> str:
    lines = [
        '# Resolved app-service config — written by deploy.py, mounted as the `app-config`',
        '# compose secret. Contains secrets inline; NEVER commit or copy off the host.',
    ]
    for key in sorted(config_dict):
        value = config_dict[key]
        if value is None:
            continue
        lines.append(f'{key} = {_toml_literal(value)}')
    return '\n'.join(lines) + '\n'


def make_ephemeral_config_dir() -> Path:
    """mktemp -d, chmod 0700 — the ephemeral dir into which deploy.py writes resolved
    per-service config files that compose mounts as secrets."""
    tmpdir = Path(tempfile.mkdtemp(prefix='leaf-deploy-config-'))
    os.chmod(tmpdir, 0o700)
    return tmpdir


# ── Prod's saved config (stable across host reboots) ──────────────────────────

# The compose project when neither $COMPOSE_PROJECT_NAME nor [deploy].compose_project_name says
# otherwise. ONE definition: deploy.py's compose env, volume names and create-config all use it.
DEFAULT_COMPOSE_PROJECT = 'leaf-annotation-tool'

_NETWORK_FS_TYPES = ('nfs', 'nfs4', 'cifs', 'smb3', 'smbfs', 'afs', 'ceph', 'glusterfs', 'lustre')


def compose_project_name(master: dict[str, Any], environ: dict[str, str] | None = None) -> str:
    """$COMPOSE_PROJECT_NAME (if given in `environ`) > [deploy].compose_project_name > default.
    Mirrors docker compose's own precedence, so the saved-config path and the running project agree."""
    if environ and environ.get('COMPOSE_PROJECT_NAME'):
        return environ['COMPOSE_PROJECT_NAME']
    return (master.get('deploy') or {}).get('compose_project_name') or DEFAULT_COMPOSE_PROJECT


def state_root(master: dict[str, Any], environ: dict[str, str]) -> Path:
    """Where deploy.py keeps per-deployment state that must survive a reboot (NOT /tmp):
    [deploy].state_dir if set, else $XDG_STATE_HOME/leaf-annotation, else
    $HOME/.local/state/leaf-annotation. Derived only from `master` + the given `environ`, so
    nothing user- or host-specific is baked in and tests can pass a fake environment."""
    configured = (master.get('deploy') or {}).get('state_dir')
    if configured:
        if not Path(configured).is_absolute():
            raise ValueError(f'[deploy].state_dir must be an absolute path, got {configured!r}')
        return Path(configured)
    if environ.get('XDG_STATE_HOME'):
        return Path(environ['XDG_STATE_HOME']) / 'leaf-annotation'
    if not environ.get('HOME'):
        raise ValueError('cannot place the prod state dir: neither $XDG_STATE_HOME nor $HOME is set '
                         '(set [deploy].state_dir in app.config.toml)')
    return Path(environ['HOME']) / '.local' / 'state' / 'leaf-annotation'


def saved_config_path(master: dict[str, Any], environ: dict[str, str]) -> Path:
    """<state_root>/<compose project>/prod/app-config.toml — per user (via the state root) and
    per compose project, so two deployments on one host never share (or delete) one file."""
    return state_root(master, environ) / compose_project_name(master, environ) / 'prod' / 'app-config.toml'


def write_saved_config(resolved_app: dict[str, Any], path: Path) -> None:
    """Atomically write prod's resolved app slice to `path` (0600; missing parents made 0700).

    admin_password is ALWAYS dropped: the app re-applies a given password on every boot (and
    bumps session_epoch, logging the admin out), so persisting it would make every container
    restart reset the admin. deploy.py applies --admin-password once, out of band.
    Atomic (temp file in the same dir + rename) so a crash never leaves a half-written secret
    that the next boot would mount."""
    path = Path(path)
    _mkdirs_private(path.parent)
    cfg = {k: v for k, v in resolved_app.items() if k != 'admin_password'}
    fd, tmp = tempfile.mkstemp(prefix='.app-config-', suffix='.tmp', dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w') as fh:
            fh.write(_service_config_text(cfg))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _mkdirs_private(d: Path) -> None:
    """mkdir -p, creating each MISSING level 0700 (existing dirs, e.g. $HOME, are left alone)."""
    missing = []
    while not d.exists():
        missing.append(d)
        d = d.parent
    for m in reversed(missing):
        m.mkdir(mode=0o700, exist_ok=True)
        os.chmod(m, 0o700)  # mkdir's mode is masked by the umask


def network_fs_type(path: Path, mounts_file: Path = Path('/proc/mounts')) -> str | None:
    """The filesystem type of `path` if it is a network filesystem (nfs/cifs/…), else None.
    Best-effort: the longest mount point in /proc/mounts containing `path` wins; anything
    unreadable/unparseable returns None (callers only warn)."""
    try:
        lines = Path(mounts_file).read_text().splitlines()
    except OSError:
        return None
    p = Path(os.path.abspath(path))
    best, best_type = None, None
    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        mnt = Path(parts[1].replace('\\040', ' '))
        if (p == mnt or mnt in p.parents) and (best is None or len(str(mnt)) > len(str(best))):
            best, best_type = mnt, parts[2]
    if best_type and best_type.split('.')[0] in _NETWORK_FS_TYPES:
        return best_type
    return None


# ── Backups (on by default once a folder is configured; never required) ──────

# The file deploy.py writes into a ready backup folder. The sidecars only write once it exists:
# an unmounted mount point is an empty dir on the WRONG disk, and must never fill up with backups.
# (Same name as ops/snapshots.py's MARKER and ops/wait-for-backup.sh's.)
BACKUP_MARKER = '.leaf-backup'


def backup_dir_of(master: dict[str, Any]) -> str | None:
    return (master.get('backup') or {}).get('backup_dir') or None


def backup_plan(master: dict[str, Any], with_backup: bool | None) -> tuple[bool, str]:
    """(enabled, message) for `start prod --with-backup[=yes|no]`. `with_backup` is None when the
    flag is absent: then backups are ON whenever [backup].backup_dir is set, and a missing folder is
    never an error (just a loud OFF). False (=no) opts this start out. True (bare / =yes) with no
    backup_dir raises ValueError: an explicit request with nothing to back up to must not be ignored."""
    backup_dir = backup_dir_of(master)
    if not backup_dir:
        if with_backup:
            raise ValueError('--with-backup was given but app.config.toml has no [backup].backup_dir '
                             '(set one with ./deploy.py create-config).')
        return False, ('backups are OFF — no [backup].backup_dir in app.config.toml '
                       '(set one with ./deploy.py create-config to turn them on).')
    if with_backup is False:
        return False, (f'backups are OFF for this start (--with-backup=no) — {backup_dir} is '
                       f'configured but its sidecars will not run.')
    return True, f'backups are ON → {backup_dir}  (opt out for one start with --with-backup=no)'


def backup_bind(backup_dir: str | Path, ismount=os.path.ismount) -> tuple[Path, str]:
    """(host bind source, path of backup_dir relative to it) for the backup sidecars.

    Never bind backup_dir itself when it could vanish: a missing bind source makes Docker refuse
    to start the container after a reboot, and it never retries. So bind the nearest existing
    ancestor that is a mount point (not `/`) — or, with none, the nearest existing ancestor — with
    rslave propagation, so a network mount that appears later shows up inside the container."""
    p = Path(os.path.abspath(backup_dir))
    existing = p
    while not existing.exists() and existing != existing.parent:
        existing = existing.parent
    source = existing
    probe = existing
    while probe != probe.parent:
        if ismount(probe):
            source = probe
            break
        probe = probe.parent
    return source, str(p.relative_to(source))


def _fstab_mount_points(fstab: Path = Path('/etc/fstab')) -> set[Path]:
    try:
        lines = Path(fstab).read_text().splitlines()
    except OSError:
        return set()
    out = set()
    for line in lines:
        parts = line.split()
        if len(parts) >= 2 and not parts[0].startswith('#') and parts[1].startswith('/'):
            out.add(Path(parts[1].replace('\\040', ' ')))
    return out


def prepare_backup_dir(backup_dir: str | Path, fstab: Path = Path('/etc/fstab'),
                       ismount=os.path.ismount) -> tuple[bool, str]:
    """Make backup_dir + its marker, but ONLY when backup_dir's parent already exists and no
    fstab mount point on the way is currently unmounted — so this never writes into an empty,
    unmounted mount point. Returns (ready, warning-or-''). Not ready is not fatal: the sidecars
    wait for the marker and resume by themselves."""
    p = Path(os.path.abspath(backup_dir))
    later = ('prod starts anyway; the backup sidecars wait and resume by themselves once '
             f'{p / BACKUP_MARKER} appears (a folder never set up before needs one more '
             '`./deploy.py start prod` once it is reachable).')
    fstab_points = _fstab_mount_points(fstab)
    for q in (p, *p.parents):
        if q != Path('/') and q in fstab_points and not ismount(q):
            return False, f'backup folder {p} is not reachable: {q} is not mounted. {later}'
    if not p.parent.is_dir():
        return False, f'backup folder {p} is not reachable (its parent does not exist — not mounted yet?). {later}'
    try:
        p.mkdir(exist_ok=True)
        marker = p / BACKUP_MARKER
        if not marker.exists():
            marker.write_text('leaf-annotation backup folder: the backup sidecars only write here '
                              'while this file exists. Do not delete.\n')
    except OSError as e:
        return False, f'backup folder {p} is not writable ({e}). {later}'
    return True, ''


# ── Container-side entry (thin wrapper around webapp.run) ─────────────────────

def _load_config_file(path: Path) -> dict[str, Any]:
    with Path(path).open('rb') as fh:
        return tomllib.load(fh)


def apply_admin_password_once(path: Path, admin_password: str) -> int:
    """One-shot (container-side): run the app's normal startup — schema upgrade + admin sync —
    with `admin_password` against the config at `path`, then EXIT without serving.

    This is how `deploy.py start prod --admin-password` sets the admin exactly once: the
    password reaches this process on stdin (never env/argv, never a file), and the long-running
    container's saved config has no password, so its restarts never touch the admin again."""
    if not admin_password:
        raise ValueError('apply_admin_password_once: empty admin password')
    cfg_dict = _load_config_file(path)
    cfg_dict['admin_password'] = admin_password
    cfg = build_appconfig(cfg_dict)
    from webapp.app import create_app
    create_app(cfg)
    return 0


def launch_from_config_file(path: Path) -> int:
    """Read the flat resolved config file at `path` → AppConfig → webapp.run(cfg).

    Called by container_entry.py (Dockerfile CMD). The file at `path` is the compose secret
    mounted at /run/secrets/app-config; it contains no sections and no env — just the flat
    per-service slice `resolve()` produced host-side. This is the ONE place the container
    reads its config from."""
    cfg = build_appconfig(_load_config_file(path))
    from webapp.wsgi import run
    return run(cfg)
