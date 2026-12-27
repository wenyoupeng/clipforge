#!/bin/sh
set -eu

mkdir -p /data/home/.android
if [ -f /opt/clipforge/adb-keys/adbkey ]; then
  cp /opt/clipforge/adb-keys/adbkey /data/home/.android/adbkey
  if [ -f /opt/clipforge/adb-keys/adbkey.pub ]; then
    cp /opt/clipforge/adb-keys/adbkey.pub /data/home/.android/adbkey.pub
  fi
fi
chown -R 1000:1000 /data/home/.android
chmod 700 /data/home/.android
if [ -f /data/home/.android/adbkey ]; then
  chmod 600 /data/home/.android/adbkey
fi

exec /usr/local/bin/entrypoint.sh /bin/sh /opt/clipforge/ws_scrcpy_web_start.sh
