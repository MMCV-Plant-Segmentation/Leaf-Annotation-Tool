#!/usr/bin/env python3
"""Container app entrypoint — the Dockerfile CMD invokes this.

Reads the resolved app-service config mounted by Docker Compose as a secret at
`/run/secrets/app-config`, and hands off to `deploy_lib.launch_from_config_file` which
builds the AppConfig and calls webapp.run(cfg).

`container_entry.py --apply-admin-password-from-stdin` is the one-shot variant deploy.py runs
(`docker compose run --rm -T app …`) before `up` when --admin-password is given: it reads the
password from stdin (never env/argv/disk), runs the normal startup + admin sync, and exits.

Deploy-owned (lives at the repo root, alongside deploy.py + deploy_lib.py, NOT under
webapp/) — the webapp package knows nothing about compose, secrets, or /run/secrets.
"""
from __future__ import annotations

import sys
from pathlib import Path

CONFIG_PATH = Path('/run/secrets/app-config')


def main() -> int:
    if not CONFIG_PATH.exists():
        sys.stderr.write(
            f'container_entry: no config file at {CONFIG_PATH}. The prod container is meant '
            f'to be started via `./deploy.py start prod`, which writes the resolved app config '
            f'and mounts it as the `app-config` compose secret.\n'
        )
        return 2
    # Imports deferred: keep the "no config" failure above cheap and side-effect-free.
    if sys.argv[1:] == ['--apply-admin-password-from-stdin']:
        from deploy_lib import apply_admin_password_once
        password = sys.stdin.readline().rstrip('\n')
        if not password:
            sys.stderr.write('container_entry: no admin password on stdin.\n')
            return 2
        return apply_admin_password_once(CONFIG_PATH, password)
    from deploy_lib import launch_from_config_file
    return launch_from_config_file(CONFIG_PATH)


if __name__ == '__main__':
    raise SystemExit(main())
