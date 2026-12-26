#!/usr/bin/env bash
set -euo pipefail

if ! command -v adb >/dev/null 2>&1; then
  echo "未找到 adb。请先安装: sudo apt-get install -y android-tools-adb" >&2
  exit 1
fi

adb start-server >/dev/null

mapfile -t usb_devices < <(adb devices | awk 'NR > 1 && $2 == "device" && $1 !~ /:/ {print $1}')
if [ "${#usb_devices[@]}" -eq 0 ]; then
  echo "未检测到已授权的 USB 安卓设备。请插入手机并在手机弹窗中允许 USB 调试。" >&2
  adb devices >&2 || true
  exit 1
fi

serial="${1:-${usb_devices[0]}}"
if [ "${#usb_devices[@]}" -gt 1 ] && [ $# -eq 0 ]; then
  echo "检测到多台 USB 设备,默认使用第一台: ${serial}" >&2
  printf '全部设备: %s\n' "${usb_devices[*]}" >&2
fi

echo "使用设备: ${serial}"
model="$(adb -s "${serial}" shell getprop ro.product.model 2>/dev/null | tr -d '\r' || true)"
[ -n "${model}" ] && echo "设备型号: ${model}"

echo "切换到无线 ADB tcpip:5555 ..."
adb -s "${serial}" tcpip 5555
sleep 2

phone_ip="$(
  adb -s "${serial}" shell ip -f inet addr show wlan0 2>/dev/null \
    | sed -n 's/.*inet \([0-9.]*\)\/.*/\1/p' \
    | head -n1 \
    | tr -d '\r' \
    || true
)"
if [ -z "${phone_ip}" ]; then
  phone_ip="$(
    adb -s "${serial}" shell ip route 2>/dev/null \
      | sed -n 's/.*src \([0-9.]*\).*/\1/p' \
      | head -n1 \
      | tr -d '\r' \
      || true
  )"
fi

if [ -z "${phone_ip}" ]; then
  echo "已开启 tcpip,但无法读取手机局域网 IP。请确认手机 Wi-Fi 已连接。" >&2
  exit 1
fi

wireless_serial="${phone_ip}:5555"
echo "测试无线连接: ${wireless_serial}"
adb disconnect "${wireless_serial}" >/dev/null 2>&1 || true
if ! adb connect "${wireless_serial}" | grep -Eq 'connected|already connected'; then
  echo "无线 ADB 连接失败。请确认电脑和手机在同一局域网,且手机未开启隔离。" >&2
  exit 1
fi

project_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
adb_keys_dir="${CLIPFORGE_ADB_KEYS_DIR:-${project_root}/data/adb-keys}"
if ! mkdir -p "${adb_keys_dir}" 2>/dev/null; then
  sudo mkdir -p "${adb_keys_dir}"
fi
if [ ! -w "${adb_keys_dir}" ]; then
  sudo chown -R "$(id -u):$(id -g)" "${adb_keys_dir}"
fi
if [ -f "${HOME}/.android/adbkey" ]; then
  cp "${HOME}/.android/adbkey" "${adb_keys_dir}/"
  if [ -f "${HOME}/.android/adbkey.pub" ]; then
    cp "${HOME}/.android/adbkey.pub" "${adb_keys_dir}/"
  fi
  chmod 600 "${adb_keys_dir}/adbkey"
fi

cat <<EOF

无线 ADB 已就绪。把下面配置复制到 /opt/apps/clipforge/.env:

PUBLISHER_TYPE=adb
ADB_SERIAL=${wireless_serial}
ADB_KEYS_DIR=${adb_keys_dir}
PHONE_SCREEN_URL=http://127.0.0.1:8001

然后重启服务:
cd /opt/apps/clipforge
sudo docker compose --profile phone up -d

提示: 手机重启后无线 ADB 可能关闭,需要重新用 USB 执行本脚本。
EOF
