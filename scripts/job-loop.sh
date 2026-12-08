#!/usr/bin/env bash
# Entrypoint for the protonmail-jobs container: run the maintenance on a
# schedule, forever. Waits until the bridge actually answers IMAP (a plain TCP
# connect succeeds as soon as socat listens, before the daemon serves).
#
# Schedule (env):
#   PMB_RUN_INTERVAL_SECONDS  seconds between runs        (default: 3600)
#   PMB_RUN_ALIGN             "1" to align runs to the interval boundary on the
#                             wall clock (default), "0" to run every interval
#                             measured from the previous run.
# The first run happens immediately on start.
set -u

host="${PMB_IMAP_HOST:-protonmail-bridge}"
port="${PMB_IMAP_PORT:-143}"
interval="${PMB_RUN_INTERVAL_SECONDS:-3600}"
align="${PMB_RUN_ALIGN:-1}"

if ! [[ "$interval" =~ ^[0-9]+$ ]] || [ "$interval" -lt 1 ]; then
    echo "invalid PMB_RUN_INTERVAL_SECONDS=${interval}; using 3600"
    interval=3600
fi

imap_ready() {
    python3 - "$host" "$port" <<'PY'
import socket, sys
host, port = sys.argv[1], int(sys.argv[2])
try:
    s = socket.create_connection((host, port), 5)
    s.settimeout(5)
    greeting = s.recv(64)
    s.close()
except OSError:
    sys.exit(1)
sys.exit(0 if greeting.startswith(b"* OK") else 1)
PY
}

echo "waiting for bridge IMAP at ${host}:${port} ..."
until imap_ready; do sleep 5; done
echo "bridge IMAP ready"

while :; do
    /app/scripts/run_hourly.sh || echo "run_hourly.sh exited $?"
    if [ "$align" = "1" ]; then
        now="$(date +%s)"
        sleep $(( interval - now % interval ))
    else
        sleep "$interval"
    fi
done
