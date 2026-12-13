#!/bin/sh
# Started as root: make the mounted folders writable for PUID:PGID, then run the
# app as that user. Started as another user (compose "user:"): just run the app.
set -e

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"

if [ "$(id -u)" = "0" ]; then
    # Network shares (SMB/NFS) often refuse chown; that is fine as long as the
    # share itself is writable, which is checked below.
    for dir in /data "${TEMP_PATH:-/downloads}"; do
        mkdir -p "$dir" 2>/dev/null || true
        chown -R "$PUID:$PGID" "$dir" 2>/dev/null \
            || echo "Note: could not change owner of $dir (network share?)"
    done
    lib="${LIBRARY_PATH:-/tv}"
    mkdir -p "$lib" 2>/dev/null || true
    chown "$PUID:$PGID" "$lib" 2>/dev/null \
        || echo "Note: could not change owner of $lib (network share?)"   # top folder only
    for dir in /data "${TEMP_PATH:-/downloads}" "$lib"; do
        if ! setpriv --reuid="$PUID" --regid="$PGID" --clear-groups sh -c "touch '$dir/.write-test' && rm -f '$dir/.write-test'" 2>/dev/null; then
            echo "WARNING: $dir is not writable for $PUID:$PGID." >&2
            echo "         On an SMB/NFS share, set PUID=0 and PGID=0, or fix the share's permissions." >&2
        fi
    done
    echo "Running as $PUID:$PGID"
    exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups "$@"
fi

if ! touch /data/.write-test 2>/dev/null; then
    echo "ERROR: /data is not writable for user $(id -u):$(id -g)." >&2
    echo "Fix the owner of the host folder mounted on /data (chown $(id -u):$(id -g) <folder>)," >&2
    echo "or remove the 'user:' line and set PUID/PGID instead." >&2
    exit 1
fi
rm -f /data/.write-test
exec "$@"
