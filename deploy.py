#!/usr/bin/env python3
"""deploy.py — one tool to run the Leaf Annotation stack.

Owns everything situational (config source, containerization, mode dev/prod, services).
The webapp package knows NOTHING about prod/dev/test/gate — it's a library exposing
`webapp.run(cfg)`; deploy.py + deploy_lib + container_entry.py build the AppConfig for
each mode and hand it to webapp.run.

Runs prod as YOU + a shared group (app_group in the [deploy] section of app.config.toml),
so data + backups are group-owned, never root — no UID typed or hardcoded, and no sudo
needed (works even on a host you don't own, as long as you're in app_group).

Config: sectioned, versioned app.config.toml (create/upgrade via create-config / migrate-config).
deploy_lib.resolve()
flattens each service's slice; secrets never leave the resolved config file (which the
prod path saves under the state dir — deploy_lib.saved_config_path, so it survives a reboot —
and hands to compose as an `app-config` secret, mounted read-only at /run/secrets/app-config —
never via env, which leaks through `docker inspect`). `stop prod` removes the saved file.

  ./deploy.py create-config                    # wizard: asks deployment kind (dev/test/prod) first
  ./deploy.py create-config --kind test --yes  # non-interactive (flags + defaults, no prompts)
  ./deploy.py migrate-config                   # upgrade a legacy/flat config to the current schema
  ./deploy.py start dev                        # in-process dev server (no container)
  ./deploy.py start prod                       # build + run prod (+ backups, if [backup].backup_dir is set)
  ./deploy.py start prod --no-backup           # ...without the backup sidecars, for this start only
  ./deploy.py start prod --admin-password '…'  # set the admin password (creates on a fresh DB; overwrites otherwise)
  ./deploy.py start test --data-mode keep      # resume: reuse whatever's already in the test volume (SAFE default)
  ./deploy.py start test --data-mode reset --admin-password '…'  # WIPE to a fresh volume + seed the admin
  ./deploy.py start test --data-mode restore   # ...against data restored from BACKUP_DIR (admin comes with it)
  ./deploy.py start test --data-mode restore --as-of 7d   # ...from the daily snapshot of 7 days ago
  ./deploy.py start test --data-mode fixture   # ...on the in-repo synthetic dataset (subagents)
  ./deploy.py start test --data-mode reset --branch feat/foo   # build+test a branch
  ./deploy.py stop prod | test                 # stop the container; data volume PERSISTS (never destroyed)
  ./deploy.py restore                          # seed a fresh/wiped prod host FROM an existing backup
  ./deploy.py restore --as-of 2026-12-01       # ...from a daily snapshot instead of the latest replica
  ./deploy.py backups                          # list restore points (read-only)

admin_password is CLI-ONLY (never in the config file): --admin-password SETS the admin password —
it creates the admin on a fresh/empty DB and OVERWRITES an existing one. Omit it to leave the admin
alone (restart / restore-from-backup); a first deployment must provide it, or boot fails loudly.
`config_version` guards against reading a stale config — re-run create-config (or migrate-config)
if deploy.py says your config is out of date.
"""
import argparse
import grp
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import deploy_lib
from webapp.seed import free_port

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "ops"))
import snapshots  # noqa: E402 — ops/snapshots.py, stdlib-only (shared with the snapshot sidecar)

IMAGE = "leaf-annotation:latest"
# Litestream + baked config + ops/restore.sh (Dockerfile.litestream): used by the backup sidecar,
# the prod `restore` service and the test env's --data-mode restore.
LITESTREAM_IMAGE = "leaf-litestream:latest"
BACKUP_BAKE_TARGETS = ("litestream", "lsyncd", "snapshots", "backup-status")
TEST_CT = "leaf-testenv"
TEST_VOL = "leaf-test-data"
CONFIG_FILE = ROOT / "app.config.toml"
# In-repo synthetic dataset for subagent test envs — DISJOINT from prod by construction, never
# sourced from prod's volume or backups. Rebuild/extend: webapp/tests/build_subagent_fixture.py.
FIXTURE_DIR = ROOT / "webapp" / "tests" / "fixtures" / "subagent_dataset"


def die(msg):
    sys.exit(f"deploy.py: {msg}")


def load_master():
    """Load + version-validate the sectioned master config. On a missing/old config_version,
    fail loudly with the migrate-config instruction (never a downstream parse crash)."""
    try:
        master = deploy_lib.load_master(CONFIG_FILE)
    except deploy_lib.ConfigVersionError as e:
        die(str(e))
    if (master.get("app") or {}).get("admin_password"):
        print("deploy.py: WARNING — [app].admin_password is set but IGNORED (admin_password is "
              "CLI-only now; pass --admin-password to seed a fresh admin). Remove it from the config.",
              file=sys.stderr)
    return master


def _inject_admin_password(resolved, admin_password):
    """Put the operator's --admin-password into the resolved app slice for THIS run only. It
    SETS the admin password (creates the admin on an empty DB, overwrites an existing one) —
    explicit operator intent. Omitting the flag leaves the admin untouched. Never written to
    app.config.toml (CLI-only)."""
    if admin_password:
        resolved["app"]["admin_password"] = admin_password


def sh(cmd, **kw):
    print("+", " ".join(cmd))
    subprocess.run(cmd, check=True, **kw)


def git_sha(root=ROOT):
    """SHA of `root`'s checked-out HEAD — pass the actual build_root (main checkout, or a
    --branch worktree) so the baked-in version identity matches what was ACTUALLY built, not
    always the main checkout's HEAD."""
    try:
        out = subprocess.run(["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True)
        return out.stdout.strip()
    except Exception:
        return ""


def identity(master):
    """(uid, gid) to run prod containers as: your uid + the [deploy].app_group gid.
    No sudo, nothing hardcoded."""
    deploy_section = master.get("deploy") or {}
    group = deploy_section.get("app_group")
    if not group:
        die("[deploy].app_group not set in app.config.toml — run: ./deploy.py create-config")
    try:
        gid = grp.getgrnam(group).gr_gid
    except KeyError:
        die(f"group '{group}' not found on this host (are you a member?)")
    return str(os.getuid()), str(gid)


def compose_project_name(master):
    """[deploy].compose_project_name or the default (deploy_lib owns both). base_compose_env
    lets an operator's $COMPOSE_PROJECT_NAME win, exactly as deploy_lib.saved_config_path does."""
    return deploy_lib.compose_project_name(master)


def base_compose_env(master, root=ROOT):
    """Host-side env for `docker compose` interpolation. NEVER injected into the container
    itself (the container config comes from the mounted `app-config` secret file). Only
    non-secret orchestration values: version identity, project name."""
    e = dict(os.environ)
    e.update(GIT_SHA=git_sha(root), BUILD_TIME=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    e.setdefault("COMPOSE_PROJECT_NAME", compose_project_name(master))
    return e


def prod_compose_env(master, app_config_file, resolved_app):
    """base_compose_env + run-as identity + PORT (for the compose `ports:` interpolation)
    + APP_CONFIG_FILE (for the compose `secrets: file:` reference) + BACKUP_MOUNT/BACKUP_SUBDIR
    (only if a backup folder is set — compose.backup.yaml binds BACKUP_MOUNT, a source that
    can't vanish at boot, and finds the folder at BACKUP_SUBDIR inside it; see
    deploy_lib.backup_bind). Only non-secret values leak into this env; the app's SECRET_KEY /
    ADMIN_PASSWORD ride inside app_config_file, mounted as a compose secret."""
    puid, pgid = identity(master)
    e = base_compose_env(master)
    e["PUID"] = puid
    e["PGID"] = pgid
    e["PORT"] = str(resolved_app.get("port", 5000))
    e["APP_CONFIG_FILE"] = str(app_config_file)
    backup_dir = deploy_lib.backup_dir_of(master)
    if backup_dir:
        source, rel = deploy_lib.backup_bind(backup_dir)
        e["BACKUP_MOUNT"] = str(source)
        e["BACKUP_SUBDIR"] = rel
    return e


def _placeholder_app_config():
    """A tiny empty compose-secret file for maintenance ops (stop/restore) that don't need
    the real app config but must still satisfy compose's `secrets: file:` at parse time.
    Written to an ephemeral /tmp dir (0700) so it's cleaned up by the OS."""
    tmpdir = deploy_lib.make_ephemeral_config_dir()
    dest = tmpdir / "app-config.toml"
    dest.write_text("# placeholder — maintenance op, not the real app config\n")
    dest.chmod(0o600)
    return dest


def resolve_build_root(branch):
    """(build_root, worktree_dir_or_None) for bake(). No --branch: build the current checkout,
    unchanged. With --branch: check out that ref into a throwaway git worktree so the build reads
    that ref's tree without disturbing the user's working tree — --detach so this works even if
    --branch names the branch currently checked out in the main worktree (git normally refuses to
    check out the same branch twice; a detached worktree sidesteps that)."""
    if not branch:
        return ROOT, None
    wt_dir = Path(tempfile.mkdtemp(prefix="leaf-deploy-build-"))
    wt_dir.rmdir()  # git worktree add wants to create this path itself
    sh(["git", "-C", str(ROOT), "worktree", "add", "--detach", str(wt_dir), branch])
    return wt_dir, wt_dir


def cleanup_worktree(wt_dir):
    if wt_dir is None:
        return
    subprocess.run(["git", "-C", str(ROOT), "worktree", "remove", "--force", str(wt_dir)],
                    capture_output=True)
    shutil.rmtree(wt_dir, ignore_errors=True)


def bake(master, root=ROOT, targets=("app",)):
    # -f docker-bake.hcl only: bake otherwise also loads compose.yaml and demands
    # APP_CONFIG_FILE + BACKUP_MOUNT (compose interpolation) even to build just `app`. cwd=root
    # so the "." build context (docker-bake.hcl) resolves against the ref being built.
    sh(["docker", "buildx", "bake", "-f", "docker-bake.hcl", *targets],
       cwd=str(root), env=base_compose_env(master, root))


def _ensure_prod_volume(penv, name):
    """First-boot only: create + chown a prod named volume if it doesn't exist yet, so a
    non-root sidecar (running as PUID:PGID — see prod_compose_env()) can write into it.

    Idempotent + non-destructive: only acts when the volume does NOT already exist. On an
    existing volume (not first boot) this is a no-op — never wipe, never blanket re-chown."""
    project = penv.get("COMPOSE_PROJECT_NAME", deploy_lib.DEFAULT_COMPOSE_PROJECT)
    vol = f"{project}_{name}"
    if subprocess.run(["docker", "volume", "inspect", vol], capture_output=True).returncode == 0:
        return  # already exists — not first boot; never touch (no wipe, no re-chown)
    print(f"prod {name!r} volume {vol!r} doesn't exist yet — creating it (first boot)…")
    sh(["docker", "volume", "create",
        "--label", f"com.docker.compose.project={project}",
        "--label", f"com.docker.compose.volume={name}",
        vol])
    sh(["docker", "run", "--rm", "-v", f"{vol}:/data", "alpine",
        "chown", "-R", f"{penv['PUID']}:{penv['PGID']}", "/data"])


def _saved_config_path(master):
    """deploy_lib.saved_config_path against the real environment, warning (never failing) if
    it lands on a network filesystem — a secret on NFS is readable by other hosts' root, and
    an unavailable mount at boot would leave prod stopped just like the old /tmp bug."""
    path = deploy_lib.saved_config_path(master, dict(os.environ))
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    fstype = deploy_lib.network_fs_type(probe)
    if fstype:
        print(f"deploy.py: WARNING — the prod state dir {path.parent} is on a network filesystem "
              f"({fstype}). Prefer local disk: set [deploy].state_dir in app.config.toml.",
              file=sys.stderr)
    return path


def _apply_admin_password(penv, compose_files, admin_password):
    """--admin-password applies to THIS start only. The saved config never holds it (every boot
    would re-apply it and log the admin out), so instead a one-off container of the app image
    runs the normal startup + admin sync with the password on STDIN — not env/argv (`docker
    inspect`/`ps` leak those), not a file (nothing to clean up, nothing left on a failure) —
    then exits. The app service is stopped first so the one-off is the DB's only writer; the
    `up` that follows starts it again with no password. A failure aborts the deploy loudly."""
    base = ["docker", "compose", *compose_files]
    sh(base + ["stop", "app"], cwd=str(ROOT), env=penv)
    try:
        sh(base + ["run", "--rm", "--no-deps", "-T", "app", "sh", "-c",
                   "umask 002 && exec /app/.venv/bin/python /app/container_entry.py "
                   "--apply-admin-password-from-stdin"],
           cwd=str(ROOT), env=penv, input=admin_password + "\n", text=True)
    except subprocess.CalledProcessError as e:
        die(f"setting the admin password failed (exit {e.returncode}) — prod was NOT started. "
            f"See the output above; nothing with the password was written to disk.")


def start_prod(master, no_backup, branch, admin_password=None):
    """Build image + write the resolved app config to the stable saved-config file + compose up.
    The container reads its config from the mounted /run/secrets/app-config, not from env.
    The saved file outlives a reboot so `restart: unless-stopped` can bring prod back.

    Backups are ON whenever [backup].backup_dir is set (deploy_lib.backup_plan), unless
    --no-backup. A configured folder that isn't reachable right now never blocks prod: the
    sidecars still start, wait for the folder's marker and resume by themselves."""
    with_backup, plan_msg = deploy_lib.backup_plan(master, no_backup)
    print(f"deploy.py: {plan_msg}", file=sys.stdout if with_backup else sys.stderr)
    resolved = deploy_lib.resolve(master, "prod")
    resolved_app = resolved["app"]
    # Required-ness validated AFTER resolve. secret_key is mandatory for the app to boot;
    # fail here with a clear message rather than letting the container crash-loop.
    if not resolved_app.get("secret_key"):
        die("[app].secret_key not set in app.config.toml — prod can't start without it. "
            "Run: ./deploy.py create-config")

    build_root, worktree = resolve_build_root(branch)
    try:
        bake(master, root=build_root, targets=("app", *BACKUP_BAKE_TARGETS) if with_backup else ("app",))
        version = git_sha(build_root) or "dev"
    finally:
        cleanup_worktree(worktree)

    # Write the resolved app slice (no admin_password) to the STABLE saved-config file (0600 in
    # 0700 dirs under the state root, NOT /tmp: compose bind-mounts it as the `app-config`
    # secret, and Docker re-mounts that same source path when it restarts prod after a reboot).
    # container_entry.py reads it back via deploy_lib.launch_from_config_file. Secrets never
    # touch the container's env (docker inspect would leak them) or the CLI (ps would).
    app_config_file = _saved_config_path(master)
    deploy_lib.write_saved_config(resolved_app, app_config_file)

    penv = prod_compose_env(master, app_config_file, resolved_app)
    _ensure_prod_volume(penv, "leaf-data")

    files = ["-f", "compose.yaml"]
    backup_note = "off"
    if with_backup:
        files += ["-f", "compose.backup.yaml"]
        _ensure_prod_volume(penv, "lsyncd-status")
        _ensure_prod_volume(penv, "snapshot-status")
        backup_dir = deploy_lib.backup_dir_of(master)
        ready, warning = deploy_lib.prepare_backup_dir(backup_dir)
        if ready:
            backup_note = f"on → {backup_dir}"
        else:
            backup_note = f"on, WAITING for {backup_dir}"
            print(f"deploy.py: WARNING — {warning}", file=sys.stderr)
    if admin_password:
        _apply_admin_password(penv, files, admin_password)
    # Backups OFF: --remove-orphans also stops sidecars a previous start left running.
    up = ["up", "-d"] if with_backup else ["up", "-d", "--remove-orphans"]
    sh(["docker", "compose", *files, *up], cwd=str(ROOT), env=penv)
    print(f"prod up (version {version}). backup: {backup_note}.")
    print(f"  app-config secret: {app_config_file}  (0600; survives reboots; removed by `stop prod`)")


def start_dev(master, admin_password=None):
    """Dev = in-process, no container. Resolve [app]+[dev] → AppConfig → webapp.run(cfg).
    Same webapp.run path prod uses in-container and the gate uses ephemerally — differ only
    in the config source."""
    resolved = deploy_lib.resolve(master, "dev")
    _inject_admin_password(resolved, admin_password)
    resolved_app = resolved["app"]
    if not resolved_app.get("secret_key"):
        die("[app].secret_key not set in app.config.toml — dev can't start without it. "
            "Run: ./deploy.py create-config")
    cfg = deploy_lib.build_appconfig(resolved_app)
    from webapp.wsgi import run
    print(f"dev up on http://{cfg.host}:{cfg.port}  (in-process, no container)")
    return run(cfg)


def _reset_test_volume(puid, pgid):
    """Fresh, empty test volume. No prod involvement — matches seed.py's _seed_clean semantics
    (wipe-then-empty) but at the Docker-volume level, since the test container boots the prod
    image (db_seed='existing' inside container_entry) and just needs an empty /data to seed
    itself onto. A freshly-created named volume is root-owned; the app container runs as the
    personal puid:pgid (not root), so chown it first or auto_create_schema's sqlite3.connect()
    fails with 'unable to open database file'."""
    subprocess.run(["docker", "volume", "rm", TEST_VOL], capture_output=True)
    sh(["docker", "volume", "create", TEST_VOL])
    sh(["docker", "run", "--rm", "-v", f"{TEST_VOL}:/data", "alpine",
        "chown", "-R", f"{puid}:{pgid}", "/data"])


def _utc_today():
    return datetime.now(timezone.utc).date()


def _pick_snapshot(backup_dir, as_of):
    """File name of the daily snapshot `--as-of` selects (snapshots.pick: newest on/before it).
    Dies with a clear message — before anything is touched — on a bad value, an unreachable
    folder, or a date before the oldest snapshot."""
    try:
        when = snapshots.parse_as_of(as_of, _utc_today())
    except ValueError as e:
        die(str(e))
    snap_dir = Path(backup_dir) / "snapshots"
    if not snap_dir.is_dir():
        die(f"--as-of: no snapshots folder at {snap_dir} (backup folder not mounted, or no daily "
            f"snapshot taken yet). See ./deploy.py backups")
    try:
        chosen = snapshots.pick(snapshots.list_snapshots(snap_dir), when)
    except ValueError as e:
        die(f"--as-of {as_of}: {e} — nothing restored. See ./deploy.py backups")
    print(f"[restore] --as-of {as_of} → snapshot of {chosen}")
    return snapshots.snapshot_path(snap_dir, chosen).name


def _require_backup_dir(master, what):
    backup_dir = deploy_lib.backup_dir_of(master)
    if not backup_dir:
        die(f"{what} needs [backup].backup_dir set in app.config.toml (the host backup root: "
            f"<backup_dir>/db is the litestream replica, <backup_dir>/files the file mirror, "
            f"<backup_dir>/snapshots the daily DB snapshots).")
    if not Path(backup_dir).is_dir():
        die(f"{what}: backup folder {backup_dir} is not reachable (not mounted?) — nothing restored.")
    return backup_dir


def _restore_test_volume(master, puid, pgid, snapshot=None):
    """Populate the test volume from the host BACKUP — the SAME ops/restore.sh the prod `restore`
    service runs (DB from the litestream replica, or from daily `snapshot` if given; files from
    the lsyncd mirror) — never from prod's live volume. The folder is checked first, so it is
    bound directly (read-only) for this one-shot run."""
    backup_dir = _require_backup_dir(master, "--data-mode restore")
    db_backup = Path(backup_dir) / "db"
    if snapshot is None and not db_backup.is_dir():
        die(f"--data-mode restore: no litestream replica at {db_backup}")
    if not (Path(backup_dir) / "files").is_dir():
        print(f"[restore] WARNING: no file backup at {Path(backup_dir) / 'files'} — DB restored, but "
              f"images/jsons/manifest.json will NOT be (nothing to copy from).")
    _reset_test_volume(puid, pgid)  # restore always targets a clean, chowned volume (mirrors webapp/restore.py)
    args = ["-v", f"{TEST_VOL}:/data", "-v", f"{backup_dir}:/backup:ro", "-e", "LEAF_BACKUP=/backup"]
    if snapshot:
        args += ["-e", f"LEAF_SNAPSHOT={snapshot}"]
    sh(["docker", "run", "--rm", *args, "--user", f"{puid}:{pgid}",
        "--entrypoint", "/bin/sh", LITESTREAM_IMAGE, "/usr/local/bin/restore.sh"])


def _fixture_test_volume(puid, pgid):
    """Populate the test volume from the in-repo synthetic FIXTURE (webapp/tests/fixtures/…).
    This is the SUBAGENT data source: disjoint from prod by construction, never prod's volume or
    backups. Copies the fixture dir wholesale into a fresh, chowned volume."""
    if not (FIXTURE_DIR / "app.db").is_file():
        die(f"--data-mode fixture: no fixture at {FIXTURE_DIR} — build it first with "
            f"`uv run python webapp/tests/build_subagent_fixture.py`.")
    _reset_test_volume(puid, pgid)  # fresh, chowned volume to copy onto
    sh(["docker", "run", "--rm", "-v", f"{FIXTURE_DIR}:/src:ro", "-v", f"{TEST_VOL}:/data",
        "alpine", "sh", "-c", f"cp -a /src/. /data/ && chown -R {puid}:{pgid} /data"])


def _test_volume_exists():
    return subprocess.run(["docker", "volume", "inspect", TEST_VOL], capture_output=True).returncode == 0


def _test_volume_has_data():
    """True iff the test volume exists AND holds a non-empty app.db — i.e. wiping it would
    DESTROY real data. Used to gate the destructive data-modes behind a typed confirmation."""
    if not _test_volume_exists():
        return False
    return subprocess.run(
        ["docker", "run", "--rm", "-v", f"{TEST_VOL}:/data", "alpine", "sh", "-c", "test -s /data/app.db"],
        capture_output=True,
    ).returncode == 0


def _confirm_destroy(mode, assume_yes):
    """Guard the destructive data-modes (reset/restore/fixture) that `docker volume rm` the test
    volume: if it currently holds data, require an explicit confirmation (typed volume name, or
    `--yes` for non-interactive callers like subagents). An empty/absent volume needs no confirm."""
    if not _test_volume_has_data():
        return
    if assume_yes:
        print(f"--yes: proceeding to WIPE the existing test volume {TEST_VOL!r} (--data-mode {mode}).")
        return
    print(f"\n⚠️  --data-mode {mode} will DESTROY the existing data in volume {TEST_VOL!r} "
          f"(an app.db with data is present).\n    To resume it instead, use --data-mode keep.")
    if input(f"    Type the volume name ({TEST_VOL}) to confirm the wipe: ").strip() != TEST_VOL:
        die("aborted — test volume left intact.")


def _prep_test_data(mode, master, puid, pgid, snapshot=None):
    if mode == "keep":
        if not _test_volume_exists():
            print("test volume doesn't exist yet — creating it empty (first run)…")
            _reset_test_volume(puid, pgid)
        return
    # reset/restore/fixture all volume-rm; the destructive-wipe confirmation runs earlier in
    # start_test (before teardown) so an abort disturbs nothing.
    if mode == "reset":
        print("resetting test volume to empty…")
        _reset_test_volume(puid, pgid)
    elif mode == "restore":
        print("restoring test volume from backup…")
        _restore_test_volume(master, puid, pgid, snapshot)
    elif mode == "fixture":
        print("loading test volume from the in-repo synthetic fixture (disjoint from prod)…")
        _fixture_test_volume(puid, pgid)
    else:
        raise ValueError(f"unknown data-mode: {mode!r}")


def start_test(master, port, data_mode, branch, admin_password=None, assume_yes=False, as_of=None):
    """Throwaway test container against the SAME image prod would get. Test mounts its own
    resolved-config file at /run/secrets/app-config via a plain bind-mount (no compose here —
    this is a bare `docker run` for concurrency-safety and simpler teardown). Config values
    (SECRET_KEY / ADMIN_PASSWORD / PORT) still ride in that file, not in env.
    `as_of` (restore only) restores a daily snapshot instead of the latest replica."""
    if data_mode is None:
        die("start test requires --data-mode {keep|reset|restore|fixture} (no default — this is a "
            "wipe-guard, since reset/restore/fixture replace the test volume).")
    snapshot = None
    if as_of is not None:
        if data_mode != "restore":
            die("--as-of only applies to --data-mode restore")
        # Pick before anything is wiped or built: a bad/too-old --as-of must leave the env untouched.
        snapshot = _pick_snapshot(_require_backup_dir(master, "--data-mode restore"), as_of)
    # Confirm a destructive wipe BEFORE we tear down the running container / rebuild the image, so
    # an aborted reset/restore/fixture leaves the current env (and its data) completely untouched.
    if data_mode in ("reset", "restore", "fixture"):
        _confirm_destroy(data_mode, assume_yes)
    puid, pgid = str(os.getuid()), str(os.getgid())  # personal identity — test data isn't shared
    build_root, worktree = resolve_build_root(branch)
    try:
        bake(master, root=build_root, targets=("app", "litestream") if data_mode == "restore" else ("app",))
    finally:
        cleanup_worktree(worktree)
    subprocess.run(["docker", "rm", "-f", TEST_CT], capture_output=True)  # release the volume first
    _prep_test_data(data_mode, master, puid, pgid, snapshot)
    if port is None:
        port = free_port()

    # Resolve a "prod-shaped" test app config, then override the transient bits (port,
    # secret_key) for this test run. admin_password is never in the config — it's injected
    # below only if --admin-password was given.
    resolved = deploy_lib.resolve(master, "prod")
    resolved_app = dict(resolved["app"])
    resolved_app["port"] = port
    resolved_app["secret_key"] = f"testenv-{secrets.token_hex(8)}"
    # --admin-password SETS the admin: creates it on a fresh/empty DB (reset/fixture) and would
    # OVERWRITE one on keep/restore — so only pass it when you mean to (re)set the admin. On
    # restore you normally omit it (the backup carries the admin).
    if admin_password:
        resolved_app["admin_password"] = admin_password

    tmpdir = deploy_lib.make_ephemeral_config_dir()
    app_config_file = tmpdir / "app-config.toml"
    deploy_lib.write_service_config(resolved_app, app_config_file)

    sh(["docker", "run", "-d", "--rm", "--name", TEST_CT,
        "-p", f"{port}:{port}",
        "--user", f"{puid}:{pgid}", "-v", f"{TEST_VOL}:/data",
        "-v", f"{app_config_file}:/run/secrets/app-config:ro",
        IMAGE])
    print(f"test up on http://localhost:{port}  (data-mode={data_mode}; prod not required, not touched).")
    print(f"  logs: docker logs -f {TEST_CT}   |   stop: ./deploy.py stop test")


def stop(master, target):
    if target == "prod":
        # -f compose.backup.yaml too, so `down` also removes the backup sidecars if they're up;
        # without it they linger and hold the network. Placeholder APP_CONFIG_FILE + BACKUP_MOUNT
        # satisfy compose's parse-time interpolation guards (down mounts nothing).
        e = base_compose_env(master)
        e.setdefault("BACKUP_MOUNT", "/unused-for-down")
        e.setdefault("APP_CONFIG_FILE", str(_placeholder_app_config()))
        e.setdefault("PORT", str(((master.get("app") or {}).get("port")) or 5000))
        e.setdefault("PUID", str(os.getuid()))
        e.setdefault("PGID", str(os.getgid()))
        sh(["docker", "compose", "-f", "compose.yaml", "-f", "compose.backup.yaml",
            "down", "--remove-orphans"], cwd=str(ROOT), env=e)
        # Prod is deliberately down: drop its saved config (and the secret_key in it) so a
        # stopped deployment leaves no secret behind. The next `start prod` rewrites it.
        saved = deploy_lib.saved_config_path(master, dict(os.environ))
        saved.unlink(missing_ok=True)
        print(f"removed saved prod config {saved}")
    else:
        # STOP ≠ DESTROY: only remove the (--rm) container; the data volume PERSISTS so a
        # later `start test --data-mode keep` resumes the same data. Wiping the test volume is
        # an EXPLICIT act — `start test --data-mode reset` (or restore/fixture). Historically
        # stop also `docker volume rm`'d TEST_VOL, which silently destroyed real annotator data
        # on every stop (see t125) — removed.
        subprocess.run(["docker", "rm", "-f", TEST_CT])


def restore(master, as_of=None):
    """One-shot: seed a fresh/wiped prod volume from the backup (compose.backup.yaml's `restore`
    service → ops/restore.sh). Default DB source is the latest litestream replica; `as_of` picks
    a daily snapshot (snapshots.pick). Never overwrites an existing DB."""
    backup_dir = _require_backup_dir(master, "restore")
    snapshot = _pick_snapshot(backup_dir, as_of) if as_of is not None else None
    # restore lives in compose.backup.yaml (see its header) — always composed with the base.
    # It runs the litestream image (not the app), so it never reads app-config; supply a
    # placeholder so compose's parse-time `secrets: file:` interpolation succeeds.
    bake(master, targets=("litestream",))
    placeholder = _placeholder_app_config()
    resolved_app = deploy_lib.resolve(master, "prod")["app"]
    penv = prod_compose_env(master, placeholder, resolved_app)
    _ensure_prod_volume(penv, "leaf-data")  # first boot: owned by PUID:PGID, so restore can write it
    extra = ["-e", f"LEAF_SNAPSHOT={snapshot}"] if snapshot else []
    sh(["docker", "compose", "-f", "compose.yaml", "-f", "compose.backup.yaml", "run", "--rm", *extra, "restore"],
       cwd=str(ROOT), env=penv)


def _human_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def backups(master):
    """Read-only: list the restore points in the backup folder — daily snapshots newest first
    (with sizes), plus the live litestream replica if present."""
    backup_dir = deploy_lib.backup_dir_of(master)
    if not backup_dir:
        die("no [backup].backup_dir in app.config.toml — backups are OFF, so there are no restore points.")
    root = Path(backup_dir)
    if not root.is_dir():
        die(f"backup folder {root} is not reachable (not mounted?)")
    print(f"restore points in {root}:")
    if (root / "db").is_dir():
        print("  latest      live DB replica (litestream, continuous)   ./deploy.py restore")
    snap_dir = root / "snapshots"
    dates = snapshots.list_snapshots(snap_dir)
    today = _utc_today()
    for d in reversed(dates):
        try:
            size = _human_size(snapshots.snapshot_path(snap_dir, d).stat().st_size)
        except OSError:
            size = "?"
        print(f"  {d}  {size:>9}  {(today - d).days:>4}d old   ./deploy.py restore --as-of {d}")
    if not dates:
        print("  (no daily snapshots yet)")


def create_config(args):
    """Write a versioned, sectioned app.config.toml. Asks the DEPLOYMENT KIND first (dev/test/prod)
    and only prompts for what that kind needs: `app_group` is prod-only; test skips the port (it's
    auto-assigned at `start test`); the test-env setup offer is test-only. Non-destructive: pre-fills
    from any existing config and confirms the overwrite at the END. With `--yes` (+ flags) it runs
    fully NON-INTERACTIVELY for scripting. admin_password is never stored (CLI-only)."""
    existing = deploy_lib.load_master_raw(CONFIG_FILE)              # tolerant — may be flat/legacy
    pre, _ = deploy_lib.migrate_master(existing) if existing else ({}, False)  # reuse routing to pre-fill
    pre_app, pre_backup, pre_deploy = pre.get("app", {}), pre.get("backup", {}), pre.get("deploy", {})
    quiet = args.yes  # non-interactive: take flags/defaults, no prompts, no overwrite ask, no run-offer

    def ask(prompt, default="", flag=None):
        if flag:
            return flag
        if quiet:
            return default
        d = f" [{default}]" if default else ""
        return input(f"{prompt}{d}: ").strip() or default

    print(f"Configuring {CONFIG_FILE}.\n")
    kind = (args.kind or ask("deployment kind — dev / test / prod", "test")).lower()
    if kind not in ("dev", "test", "prod"):
        die(f"unknown deployment kind {kind!r} (expected dev|test|prod)")

    secret_key = args.secret_key or pre_app.get("secret_key") or secrets.token_urlsafe(32)
    # test uses an auto-assigned free port (start_test overrides [app].port), so don't ask for it.
    port = 5000 if kind == "test" else int(
        ask("port", str(pre_app.get("port", 5000)), str(args.port) if args.port else None))
    master = {
        "config_version": deploy_lib.CURRENT_CONFIG_VERSION,
        "app": {"port": int(port), "secret_key": secret_key},
        "dev": {"host": "127.0.0.1"},
    }
    if kind == "prod":
        group = ask("[deploy].app_group (shared unix group that co-owns data + backups)",
                    pre_deploy.get("app_group", ""), args.app_group)
        if not group:
            die("app_group is required for a prod deployment (pass --app-group in non-interactive mode)")
        master["deploy"] = {"app_group": group,
                            "compose_project_name": pre_deploy.get("compose_project_name",
                                                                   deploy_lib.DEFAULT_COMPOSE_PROJECT)}
        if pre_deploy.get("state_dir"):  # optional; never written by default, but kept on a re-run
            master["deploy"]["state_dir"] = pre_deploy["state_dir"]
    # backup_dir is relevant to test (restore) + prod (sidecars/restore); dev never uses it.
    # t70: the [default] convention means Enter keeps the shown path — so to DISABLE backups the
    # user types 'none' (an empty Enter with no default also means none).
    backup = ask("[backup].backup_dir — absolute host path (Enter keeps the shown default; type 'none' to disable)",
                 pre_backup.get("backup_dir", ""), args.backup_dir) if kind in ("test", "prod") else ""
    if backup.lower() == "none":
        backup = ""
    if backup:
        master["backup"] = {"backup_dir": backup}

    text = deploy_lib.dumps_master(master)
    print("\n--- about to write app.config.toml ---")
    print(text)
    if CONFIG_FILE.exists() and not quiet and \
            input(f"{CONFIG_FILE} exists — overwrite it? [y/N] ").strip().lower() != "y":
        die("aborted — existing config left untouched")
    CONFIG_FILE.write_text(text)
    os.chmod(CONFIG_FILE, 0o600)
    print(f"wrote {CONFIG_FILE} (secret_key {'kept' if pre_app.get('secret_key') else 'generated'}).")
    if not quiet:
        _post_create_next_steps(kind, backup, args.admin_password)


def _post_create_next_steps(kind, backup, admin_flag):
    """Kind-specific 'what now': prod/test print the exact command to run next; dev offers to run."""
    if kind == "prod":
        print("\nNext (prod):  ./deploy.py start prod --admin-password '…'   (first boot seeds the admin)")
        if backup:
            print(f"              backups are ON by default → {backup}  (skip them once with --no-backup;")
            print("              list restore points with ./deploy.py backups)")
        else:
            print("              backups are OFF (no backup_dir) — re-run create-config to set one.")
        return
    if kind == "dev":
        if input("\nstart the dev server now? [y/N] ").strip().lower() == "y":
            start_dev(load_master(), admin_flag)
        else:
            print("\nNext:  ./deploy.py start dev   (first run needs --admin-password to seed the admin)")
        return
    # test (t71): don't stand up an env from the wizard — just print the exact command to run.
    print("\nNext (test):  ./deploy.py start test --data-mode reset --admin-password '…'")
    print("              (use --data-mode restore to restore from [backup].backup_dir instead)")
    if not backup:
        print("              restore needs a [backup].backup_dir — re-run create-config to set one.")


def migrate_config():
    """Upgrade a legacy (flat or unversioned) app.config.toml to the current sectioned,
    versioned schema. Lossless except admin_password, which is dropped (CLI-only now). Backs
    up the original first."""
    if not CONFIG_FILE.exists():
        die(f"no {CONFIG_FILE} to migrate — run ./deploy.py create-config for a fresh one.")
    raw = deploy_lib.load_master_raw(CONFIG_FILE)
    if raw.get("config_version") == deploy_lib.CURRENT_CONFIG_VERSION:
        print(f"{CONFIG_FILE} is already config_version {deploy_lib.CURRENT_CONFIG_VERSION} — nothing to do.")
        return
    migrated, dropped = deploy_lib.migrate_master(raw)
    backup = CONFIG_FILE.with_name(CONFIG_FILE.name + ".bak")
    n = 1
    while backup.exists():
        backup = CONFIG_FILE.with_name(f"{CONFIG_FILE.name}.bak{n}")
        n += 1
    shutil.copy2(CONFIG_FILE, backup)
    CONFIG_FILE.write_text(deploy_lib.dumps_master(migrated))
    os.chmod(CONFIG_FILE, 0o600)
    print(f"migrated {CONFIG_FILE} -> config_version {deploy_lib.CURRENT_CONFIG_VERSION}. original backed up: {backup}")
    if dropped:
        print("\nNOTE: admin_password was removed — it is CLI-only now. This does NOT change any\n"
              "existing admin. On a FRESH DB, seed the admin with:\n"
              "  ./deploy.py start test --data-mode reset --admin-password '…'   (or ./deploy.py start prod --admin-password '…')")


class _RemovedWithBackup(argparse.Action):
    """`--with-backup` is gone (backups are on by default now). Fail loudly rather than accept a
    flag that silently does nothing."""

    def __call__(self, parser, namespace, values, option_string=None):
        parser.error("--with-backup was removed: backups are now ON by default whenever "
                     "[backup].backup_dir is set. Drop the flag; use --no-backup to skip them for one start.")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    # admin_password is CLI-only (never in the config file); --admin-password SETS the admin
    # password (creates on an empty DB, overwrites otherwise). Shared by prod/dev/start.
    admin_help = ("set the 'admin' password — creates the admin on a fresh/empty DB and OVERWRITES "
                  "an existing one. Omit it to leave the admin alone (restart/restore); required on "
                  "a first deployment. Not stored in the config.")

    as_of_help = ("restore the daily DB snapshot from WHEN (YYYY-MM-DD or <N>d = N days ago; the "
                  "newest snapshot on/before it) instead of the latest replica. See ./deploy.py backups")

    # Per-target argument sets — shared by `start <target>` and the deprecated top-level aliases.
    def _add_prod_args(p):
        p.add_argument("--no-backup", action="store_true",
                       help="don't run the backup sidecars this start (backups are ON by default "
                            "whenever [backup].backup_dir is set)")
        p.add_argument("--with-backup", nargs=0, action=_RemovedWithBackup, help=argparse.SUPPRESS)
        p.add_argument("--admin-password", default=None, help=admin_help)
        p.add_argument("--branch", default=None,
                       help="git ref to build the image from (via a throwaway worktree), instead of "
                            "the current checkout — e.g. deploy a feature branch without merging it.")

    def _add_dev_args(p):
        p.add_argument("--admin-password", default=None, help=admin_help)

    def _add_test_args(p):
        p.add_argument("--port", type=int, default=None,
                       help="host port (default: auto-assigned free port, so multiple test envs don't collide)")
        p.add_argument("--data-mode", choices=["keep", "reset", "restore", "fixture"], default=None,
                       help="REQUIRED: keep (reuse test data as-is), reset (fresh empty data), "
                            "restore (populate from BACKUP_DIR), fixture (in-repo synthetic dataset, "
                            "disjoint from prod — for subagents). No default (wipe-guard).")
        p.add_argument("--admin-password", default=None, help=admin_help)
        p.add_argument("--branch", default=None,
                       help="git ref to build the image from (via a throwaway worktree).")
        p.add_argument("--yes", action="store_true",
                       help="skip the destructive-wipe confirmation (reset/restore/fixture on a "
                            "non-empty volume) — for non-interactive callers (subagents/CI).")
        p.add_argument("--as-of", default=None, metavar="WHEN", help=as_of_help)

    # `start {dev|test|prod}` — unified launch. dev = in-process (no container); test = throwaway
    # container on the real prod image; prod = compose up.
    ps = sub.add_parser("start", help="launch a target: start {dev|test|prod}")
    ps_t = ps.add_subparsers(dest="target", required=True)
    _add_dev_args(ps_t.add_parser("dev", help="in-process dev server (no container)"))
    _add_test_args(ps_t.add_parser("test", help="throwaway test container (real prod image)"))
    _add_prod_args(ps_t.add_parser("prod", help="build + run prod containers (compose)"))

    # `stop {test|prod}` — stops the CONTAINER; never destroys data. The test volume PERSISTS
    # (resume with `start test --data-mode keep`); wiping it is explicit (`--data-mode reset`).
    # dev is in-process — just Ctrl+C, nothing to stop.
    st = sub.add_parser("stop", help="stop a target: stop {test|prod}")
    st.add_argument("target", choices=["prod", "test"])

    rs = sub.add_parser("restore", help="seed a fresh prod host from an existing backup")
    rs.add_argument("--as-of", default=None, metavar="WHEN", help=as_of_help)
    sub.add_parser("backups", help="list restore points: daily snapshots (newest first) + the live replica")
    cc = sub.add_parser("create-config",
                        help="write app.config.toml (asks deployment kind first; --yes for non-interactive)")
    cc.add_argument("--kind", choices=["dev", "test", "prod"], default=None,
                    help="deployment kind for this clone — tailors which questions are asked")
    cc.add_argument("--port", type=int, default=None, help="app port (dev/prod; test auto-assigns)")
    cc.add_argument("--secret-key", default=None, help="Flask secret_key (default: keep existing or generate)")
    cc.add_argument("--app-group", default=None, help="[deploy].app_group (prod only)")
    cc.add_argument("--backup-dir", default=None, help="[backup].backup_dir (test/prod)")
    cc.add_argument("--admin-password", default=None, help=admin_help)
    cc.add_argument("--yes", action="store_true",
                    help="non-interactive: take flags/defaults, no prompts, no overwrite ask, no run-offer")
    sub.add_parser("migrate-config", help="upgrade a legacy/flat app.config.toml to the current schema")

    a = ap.parse_args()
    if a.cmd == "create-config":
        create_config(a)
        return
    if a.cmd == "migrate-config":
        migrate_config()
        return
    master = load_master()
    cmd, target = a.cmd, getattr(a, "target", None)
    if cmd == "start" and target == "prod":
        start_prod(master, a.no_backup, a.branch, a.admin_password)
    elif cmd == "start" and target == "dev":
        rc = start_dev(master, a.admin_password)
        raise SystemExit(rc or 0)
    elif cmd == "start" and target == "test":
        start_test(master, a.port, a.data_mode, a.branch, a.admin_password, a.yes, as_of=a.as_of)
    elif cmd == "stop":
        stop(master, a.target)
    elif cmd == "restore":
        restore(master, as_of=a.as_of)
    elif cmd == "backups":
        backups(master)


if __name__ == "__main__":
    main()
