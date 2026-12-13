#!/bin/sh
# Started as root: make the mounted folders writable for PUID:PGID, then run the
# app as that user. Started as another user (compose "user:"): just run the app.
set -e

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"

if [ "$(id -u)" = "0" ]; then
    for dir in /data "${TEMP_PATH:-/downloads}"; do
        mkdir -p "$dir"
        chown -R "$PUID:$PGID" "$dir"       # small: database, covers, partial downloads
    done
    lib="${LIBRARY_PATH:-/tv}"
    mkdir -p "$lib"
    chown "$PUID:$PGID" "$lib"              # top folder only; never rewrite a whole media library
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
