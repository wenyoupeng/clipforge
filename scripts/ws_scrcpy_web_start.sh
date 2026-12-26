#!/bin/sh
set -eu

if [ -f /opt/clipforge/adb-keys/adbkey ]; then
  mkdir -p /data/home/.android
  cp /opt/clipforge/adb-keys/adbkey /data/home/.android/
  if [ -f /opt/clipforge/adb-keys/adbkey.pub ]; then
    cp /opt/clipforge/adb-keys/adbkey.pub /data/home/.android/
  fi
  chmod 600 /data/home/.android/adbkey
fi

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
