#!/bin/bash
# Install, update or remove the PiScout-AV web UI. Run with sudo from anywhere:
#
#   sudo bash /opt/piscout-av/web/install_web.sh           install or update
#   sudo bash /opt/piscout-av/web/install_web.sh remove    remove (the screens keep working)
#
# Safe to re-run. The hotspot name and password are created once and kept.

set -eu
APP=/opt/piscout-av
CONF_DIR=/etc/piscout-av
CONF=$CONF_DIR/hotspot.conf
SUDOERS=/etc/sudoers.d/piscout-web
USER_NAME=piscout-web
UNITS="piscout-net.service piscout-wifi-fallback.service piscout-wifi-fallback.timer piscout-web.service"

[ "$(id -u)" = 0 ] || { echo "Run with sudo."; exit 1; }

if [ "${1:-}" = remove ]; then
    systemctl disable --now piscout-web.service piscout-wifi-fallback.timer piscout-net.service 2>/dev/null || true
    for u in $UNITS; do rm -f "/etc/systemd/system/$u"; done
    systemctl daemon-reload
    nft delete table inet piscout 2>/dev/null || true
    nmcli connection delete id piscout-hotspot >/dev/null 2>&1 || true
    rm -f "$SUDOERS" "$CONF"
    echo "Web UI removed. The screens are unaffected."
    exit 0
fi

missing=""
python3 -c "import flask" 2>/dev/null || missing="$missing python3-flask"
python3 -c "import qrcode" 2>/dev/null || missing="$missing python3-qrcode"
if [ -n "$missing" ]; then
    echo "Installing:$missing"
    apt-get install -y $missing
fi

id "$USER_NAME" >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin "$USER_NAME"

mkdir -p "$CONF_DIR"
if [ ! -s "$CONF" ]; then
    mac=$(cat /sys/class/net/wlan0/address 2>/dev/null || cat /sys/class/net/eth0/address)
    hex=${mac//:/}
    suffix=$(echo "${hex: -4}" | tr 'a-f' 'A-F')
    pw=$(od -An -N8 -tu1 /dev/urandom | tr -s ' ' '\n' | grep -v '^$' | awk '{printf "%d", $1 % 10}')
    printf 'SSID=PiScout-%s\nPASSWORD=%s\n' "$suffix" "$pw" > "$CONF"
    echo "Created hotspot PiScout-$suffix"
fi
chown root:"$USER_NAME" "$CONF"
chmod 640 "$CONF"

echo "$USER_NAME ALL=(root) NOPASSWD: /usr/bin/bash $APP/web/piscout_net.sh *" > "$SUDOERS.tmp"
chmod 440 "$SUDOERS.tmp"
visudo -cf "$SUDOERS.tmp" >/dev/null
mv "$SUDOERS.tmp" "$SUDOERS"

for u in $UNITS; do cp "$APP/web/$u" "/etc/systemd/system/$u"; done
systemctl daemon-reload
systemctl enable piscout-net.service piscout-wifi-fallback.timer piscout-web.service
systemctl restart piscout-net.service
systemctl restart piscout-web.service

echo
echo "Web UI installed. Hotspot: $(sed -n 's/^SSID=//p' "$CONF") (password on the unit's hotspot screen)."
echo "It starts the hotspot at boot when no saved Wi-Fi network is in range."
