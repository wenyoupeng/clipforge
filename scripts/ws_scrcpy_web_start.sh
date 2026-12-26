#!/bin/sh
set -eu

connect_wireless_adb() {
  if [ -n "${ADB_SERIAL:-}" ] && [ -x /data/dependencies/adb/adb ]; then
    /data/dependencies/adb/adb connect "${ADB_SERIAL}" >/dev/null 2>&1 || true
  fi
}

(
  while :; do
    connect_wireless_adb
    sleep 15
  done
) &

exec /app/start.sh
