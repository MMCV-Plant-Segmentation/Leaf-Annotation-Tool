#!/bin/sh
# wait-for-backup.sh <tool> [args...] — entrypoint wrapper for the litestream + lsyncd sidecars.
#
# Runs <tool> only while the backup folder ($LEAF_BACKUP) holds deploy.py's .leaf-backup marker:
# an unmounted mount point is an empty dir on the WRONG disk, so never write there. Until the
# marker exists it logs "waiting for backup folder" and polls; if the marker vanishes (folder
# unmounted) or the tool dies, it stops the tool and goes back to waiting. So backups resume by
# themselves once the folder (re)appears — no redeploy. POSIX sh (busybox + dash).
set -u
: "${LEAF_BACKUP:?LEAF_BACKUP must be set}"
marker="$LEAF_BACKUP/.leaf-backup"
poll="${WAIT_POLL_S:-30}"
pid=""

stop_tool() { [ -n "$pid" ] && kill -TERM "$pid" 2>/dev/null && wait "$pid" 2>/dev/null; pid=""; }
trap 'stop_tool; exit 0' TERM INT

nap() { sleep "$poll" & wait $!; }   # interruptible, so `docker stop` is handled promptly

while :; do
  if [ ! -e "$marker" ]; then
    echo "[wait-for-backup] waiting for backup folder $LEAF_BACKUP (no .leaf-backup marker yet)"
    while [ ! -e "$marker" ]; do nap; done
    echo "[wait-for-backup] backup folder is ready — starting $1"
  fi
  "$@" &
  pid=$!
  while kill -0 "$pid" 2>/dev/null; do
    if [ ! -e "$marker" ]; then
      echo "[wait-for-backup] backup folder $LEAF_BACKUP went away — stopping $1"
      stop_tool
      break
    fi
    nap
  done
  if [ -n "$pid" ]; then
    wait "$pid"
    echo "[wait-for-backup] $1 exited (status $?) — retrying"
    pid=""
  fi
  nap
done
