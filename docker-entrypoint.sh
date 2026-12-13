#!/bin/sh
set -eu

umask 077
if [ "$#" -eq 0 ]; then
    set -- uvicorn travel_ai.main:app --host 0.0.0.0 --port "${PORT:-8000}" \
        --no-proxy-headers
fi

if [ -n "${RAILWAY_ENVIRONMENT_ID:-}" ]; then
    if [ "${RAILWAY_VOLUME_MOUNT_PATH:-}" != /data ]; then
        echo "Mount the Railway demo volume at /data before deploying." >&2
        exit 1
    fi
    # Railway mounts volumes as root. Hand the directory to the app user.
    if [ "$(id -u)" -eq 0 ]; then
        chown demo:demo /data
        exec setpriv --reuid=demo --regid=demo --init-groups --no-new-privs -- "$@"
    fi
fi

exec "$@"
