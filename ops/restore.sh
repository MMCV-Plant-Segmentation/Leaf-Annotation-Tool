#!/bin/sh
# restore.sh — one-shot: lay a backup down into /data (a fresh/wiped volume). Baked into
# leaf-litestream (Dockerfile.litestream); run by compose.backup.yaml's `restore` service and by
# `./deploy.py start test --data-mode restore`.
#   DB:    the daily snapshot $LEAF_SNAPSHOT (a file name in $LEAF_BACKUP/snapshots/) if set,
#          else the latest litestream replica. NEVER over an existing /data/app.db (same
#          safety as litestream's -if-db-not-exists).
#   Files: the lsyncd mirror, copied wholesale (it excludes app.db*, so it never touches the DB).
# busybox `cp -an /src/.` is unreliable (no -n; mishandles /.) and `tar xk` aborts on the first
# conflict — so a plain tar pipe.
set -eu
B="${LEAF_BACKUP:?LEAF_BACKUP must be set}"
if [ ! -d "$B" ]; then
  echo "[restore] backup folder not found at $B (not mounted?) — nothing restored" >&2
  exit 1
fi

if [ -e /data/app.db ]; then
  echo "[restore] /data/app.db already exists — leaving the live DB alone"
elif [ -n "${LEAF_SNAPSHOT:-}" ]; then
  src="$B/snapshots/$LEAF_SNAPSHOT"
  if [ ! -f "$src" ]; then
    echo "[restore] snapshot $src not found — nothing restored" >&2
    exit 1
  fi
  cp "$src" /data/app.db.tmp-snapshot
  mv /data/app.db.tmp-snapshot /data/app.db
  echo "[restore] DB <- snapshot $LEAF_SNAPSHOT"
else
  litestream restore -if-db-not-exists -config /etc/litestream.yml /data/app.db
fi

if [ -d "$B/files" ]; then
  (cd "$B/files" && tar cf - . | tar xf - -C /data)
else
  echo "[restore] WARNING: no file mirror at $B/files — DB restored, images/jsons/manifest.json were NOT"
fi
rm -f /data/app.db.tmp-*
echo '[restore] done'
