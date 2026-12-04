# Setup

> What this app *is* and how it works lives in [`docs/SPEC.md`](docs/SPEC.md). This file is
> just how to stand it up. All commands run from this directory (`code/` — the one with
> `compose.yaml`, `pyproject.toml`, and `deploy.py`).

Everything situational — build, containerization, config source, dev/test/prod — goes through
**`./deploy.py`**. The `webapp` package itself knows nothing about modes or environments: it's a
library that takes an explicit config and runs. `deploy.py` reads one file (`app.config.toml`),
hands each service just its slice, and never runs anything as root.

```
./deploy.py create-config      # write app.config.toml interactively
./deploy.py start dev          # in-process dev server (no container)
./deploy.py start test --data-mode <mode>   # throwaway test container (see below)
./deploy.py start prod [--with-backup=no]  # build + run prod (+ backups when a backup_dir is set)
./deploy.py stop test | prod   # stop the container; the data volume PERSISTS (never destroyed)
./deploy.py restore [--as-of WHEN]          # seed a fresh prod host from a backup
./deploy.py backups            # list restore points (read-only)
# (`./deploy.py dev|prod` still work as deprecated aliases for `start dev|prod`)
```

---

## 1. Configure (`app.config.toml`) — do this once

Each checkout has its **own** `app.config.toml` in its directory (it's **gitignored** and may
hold `secret_key`). Configs are **per-clone** — a separate prod clone and testing clone have
independent configs that never touch each other. The wizard writes only the current directory's
file, prompts before overwriting, and generates the `secret_key` for you:

```sh
./deploy.py create-config
```

It's **sectioned + versioned**:

```toml
config_version = 1

[app]                       # the values the app itself gets
port = 5000
secret_key = "…"            # required; generated for you

[backup]                    # optional
backup_dir = "/path/to/backup"   # one source of truth for the backup path

[deploy]                    # never seen by the app
app_group = "your-group"    # shared Unix group prod runs as (not used by dev/test)
compose_project_name = "leaf-annotation-tool"
# state_dir = "/srv/leaf-state"   # optional: where prod's saved config lives (default ~/.local/state)

[dev]                       # dev-only overrides for [app]
host = "127.0.0.1"
```

- **`admin_password` is NOT in the config** — it's **CLI-only** (`--admin-password`): it **sets**
  the admin password (creates the admin on a fresh DB, overwrites an existing one), is required on a
  first deployment, and is never persisted. Omit it on restarts/restores. See §2/§3.
- **Per-run intent** (`--data-mode`, `--branch`, `--port`, `--admin-password`) is CLI-only, never
  in the file.
- **Upgrading an old config?** If `deploy.py` says your config is out of date (missing/old
  `config_version` — e.g. a pre-sectioned flat file), run **`./deploy.py migrate-config`**: it
  regroups it losslessly into the schema above, drops `admin_password` (now CLI-only), and backs up
  the original first. No more obscure parse failures on a stale config.

> Upgrading from the old flat `app.config.toml` (or a legacy `.env`)? The app no longer reads ambient
> env at all — reformat into the sections above (or just re-run `create-config`). A flat file will
> not resolve.

---

## 2. Deploy the test environment

`./deploy.py start test` runs the **real production image** in a throwaway container (`leaf-testenv`)
on its own volume (`leaf-test-data`) and an **auto-assigned free port** — so container-only issues
(permissions, entrypoint, the compose-secret config path) surface exactly as prod would hit them.
It runs as **you** (personal uid/gid), does **not** require prod to be running, and never reads
prod's live volume.

`--data-mode` is **required** (no default — it's a wipe-guard, since every mode but `keep` replaces
the test volume):

| mode | what it does |
|------|--------------|
| `fixture` | the committed **synthetic dataset** (`webapp/tests/fixtures/subagent_dataset/`) — seeded `admin` / `subagent` logins + a demo project. Disjoint from prod by construction. **Quickest way to a usable env.** |
| `reset` | fresh, empty volume — schema auto-creates on boot. Pass `--admin-password '…'` to seed the `admin` login (there's no data otherwise). |
| `restore` | populate from `[backup].backup_dir` (the same backup source prod restore uses). Real data. |
| `keep` | reuse whatever's already in the test volume from a previous run. |

**To test the current branch** (e.g. `test/integration`), just run it from that checkout:

```sh
./deploy.py start test --data-mode fixture                       # seeded logins, fastest
# real data (admin comes with it):   ./deploy.py start test --data-mode restore
# fresh empty DB, seed your own admin: ./deploy.py start test --data-mode reset --admin-password '…'
```

It prints the URL (`http://localhost:<port>`), the `docker logs -f leaf-testenv` command, and the
stop command. Tear it down with **`./deploy.py stop test`**. (`create-config` can also do this
end-to-end — it offers to stand up the test env right after writing the config.)

Add `--branch <ref>` to build+test a branch you're *not* checked out on (built via a throwaway
worktree, nothing merged). Add `--port <N>` to pin the port instead of auto-assigning.

> The `fixture` dataset is committed and ready. If you ever need to rebuild/extend it:
> `uv run python webapp/tests/build_subagent_fixture.py`.

---

## 3. Production (Docker)

**Prerequisites:** Docker with `buildx` + `compose`, and membership in the `[deploy].app_group`
shared group that co-owns the data + backups. `deploy.py` runs the stack as *you* + that group
(never root, no sudo), computes the build version, and builds when needed.

```sh
./deploy.py restore                 # ONLY when seeding a fresh/wiped host from a backup — lay data down first
./deploy.py prod                    # build (if needed) + run the app
./deploy.py prod --with-backup=no    # this start only: skip the backup sidecars
./deploy.py backups                 # list restore points: daily snapshots (newest first) + the live replica
./deploy.py restore --as-of 7d      # seed from the daily snapshot of 7 days ago (or --as-of YYYY-MM-DD)
./deploy.py stop prod
```

Config rides into the container as a **compose secret** (mounted at `/run/secrets/app-config`) — no
env block, no secrets on the command line. **A first deployment must set the admin password:**
`./deploy.py prod --admin-password '…'` — it creates the `admin` user (and would overwrite an
existing one, so omit it on later restarts/restores to leave the admin alone). Open
`http://<host>:<port>`, log in as **`admin`**, then use the **Admin** panel to invite collaborators.

Prod **survives host reboots** (Docker's `restart: unless-stopped` brings it back): the resolved
config is saved at `~/.local/state/leaf-annotation/<compose project>/prod/app-config.toml` (or under
`$XDG_STATE_HOME`; override the root with `[deploy].state_dir`), mode 0600, and `stop prod` removes
it. It never holds the admin password — `--admin-password` is applied once, by a one-off container,
before the app starts, so later restarts leave the admin alone.

### Backups

Backups are **on by default whenever `[backup].backup_dir` is set** — every `start prod` runs the
sidecars: litestream (continuous DB replica → `<backup_dir>/db`), lsyncd (file mirror →
`<backup_dir>/files`) and a daily DB snapshot (`<backup_dir>/snapshots`). `--with-backup=no` skips them for
one start. No `backup_dir` is fine too: prod starts and says loudly that backups are OFF; data still
persists in the `leaf-data` Docker volume. Only **one** host should back up to a given `backup_dir`.

A backup folder that isn't reachable yet (e.g. a network mount that comes up after boot) never stops
prod: `start prod` warns, and the sidecars wait until `<backup_dir>/.leaf-backup` (a marker
`start prod` writes once the folder is reachable) appears, then resume by themselves.

Snapshots follow an exponential ladder with no cap: everything from the last day, plus the oldest
snapshot aged 1, 2–3, 4–7, 8–15, … days, so a year of dailies keeps about ten. Restore one with
`./deploy.py restore --as-of <YYYY-MM-DD | Nd>` (or `start test --data-mode restore --as-of …`): it
picks the newest snapshot on or before that date; without `--as-of` you get the latest replica.
Neither ever overwrites an existing DB. The admin panel's sync-status card shows the last snapshot.

---

## 4. Native dev (no container)

For fast local iteration, `./deploy.py dev` runs the app **in-process** (resolves `[app]` + `[dev]`
→ an `AppConfig` → the same `webapp.run()` prod uses in-container). First-time setup:

1. **Python deps:** `uv sync`
2. **Frontend bundle** (gitignored — build it at least once; rebuild after FE changes, or run
   `npm run build:watch` in a second terminal):
   ```sh
   cd webapp/frontend && npm install && npm run build && cd ../..
   ```
3. **Run it:**
   ```sh
   ./deploy.py dev            # serves on [app].port (default 5000), bound to [dev].host (127.0.0.1)
   ```
   Data lives in the `[dev].data_dir` if set, else the NFS-safe local XDG dir
   (`~/.local/share/leaf-annotation`).

> `uv run leaf-annotation` still works but is now **flag-driven with no env fallback** (e.g.
> `--secret-key … --admin-password …`); `./deploy.py dev` is the easy path.
