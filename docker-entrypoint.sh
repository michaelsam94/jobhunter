#!/bin/sh
# Make the bind-mounted ./data writable for the unprivileged user, then drop root.
set -e
mkdir -p /data/cv /data/output /data/browser /data/sessions
chown -R app:app /data
# Chromium leaves a lock file behind if the container is killed; stale locks block relaunch.
find /data/browser -maxdepth 2 -name 'Singleton*' -delete 2>/dev/null || true
exec gosu app "$@"
