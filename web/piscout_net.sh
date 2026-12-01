#!/bin/bash
# PiScout-AV network helper. Runs as root (via sudo from the web UI, or from systemd).
#
#   piscout_net.sh boot                  firewall closed, hotspot profile up to date (at boot)
#   piscout_net.sh fallback              join a saved network in range, else start the hotspot
#   piscout_net.sh firewall open|closed  web UI (port 80) on eth0 allowed / blocked
#   piscout_net.sh scan                  list nearby networks (nmcli -t SSID:SIGNAL:SECURITY)
#   piscout_net.sh connect <ssid>        password on stdin (empty = open network)
#   piscout_net.sh forget <name>         delete a saved network
#   piscout_net.sh hotspot               switch to the hotspot now
#   piscout_net.sh settime <epoch>       set the clock (from the browser, when NTP isn't reachable)
#   piscout_net.sh power restart|reboot|poweroff   restart the display service, reboot, or shut down
#
# The firewall always blocks forwarding between wlan0 and eth0, so hotspot
# clients can never reach the wired network the unit is plugged into.

set -u
CONF=/etc/piscout-av/hotspot.conf
SETTINGS=/var/lib/piscout-av/settings.json
HOTSPOT=piscout-hotspot
WLAN=wlan0
ETH=eth0
RESULT=/run/piscout-net-result
SCAN_CACHE=/run/piscout-wifi-scan.txt

die() { echo "piscout_net: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "must run as root"
[ -r "$CONF" ] || die "missing $CONF (run web/install_web.sh)"
SSID=$(sed -n 's/^SSID=//p' "$CONF")
PASSWORD=$(sed -n 's/^PASSWORD=//p' "$CONF")

active_con() { nmcli -t -f NAME,DEVICE connection show --active | awk -F: -v d="$WLAN" '$2==d {print $1}'; }
profile_exists() { nmcli -g NAME connection show | grep -Fxq "$1"; }
result() { echo "$(date +%s) $*" > "$RESULT"; chmod 644 "$RESULT"; }
ssid_of() { local s; s=$(nmcli --escape no -g 802-11-wireless.ssid connection show "$1" 2>/dev/null); echo "${s:-$1}"; }
hotspot_fallback_enabled() { ! grep -q '"hotspot_fallback": *false' "$SETTINGS" 2>/dev/null; }

firewall() {
    local eth_rule='iifname "'$ETH'" tcp dport 80 drop'
    [ "$1" = open ] && eth_rule=""
    nft -f - <<EOF
add table inet piscout
delete table inet piscout
table inet piscout {
    chain input {
        type filter hook input priority filter - 1; policy accept;
        $eth_rule
    }
    chain forward {
        type filter hook forward priority filter - 1; policy accept;
        iifname "$WLAN" oifname "$ETH" drop
        iifname "$ETH" oifname "$WLAN" drop
    }
}
EOF
}

hotspot_profile() {
    local args=(connection.interface-name "$WLAN" 802-11-wireless.ssid "$SSID"
        connection.autoconnect no 802-11-wireless.mode ap 802-11-wireless.band bg
        ipv4.method shared ipv4.addresses 10.42.0.1/24 ipv6.method disabled
        wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$PASSWORD")
    if profile_exists "$HOTSPOT"; then
        nmcli connection modify "$HOTSPOT" "${args[@]}"
    else
        nmcli connection add type wifi con-name "$HOTSPOT" "${args[@]}" >/dev/null
    fi
}

case "${1:-}" in
boot)
    firewall closed || die "firewall failed"
    hotspot_profile || die "hotspot profile failed"
    echo "firewall closed, hotspot profile ready"
    ;;

fallback)
    nmcli -t -f GENERAL.STATE device show "$WLAN" | grep -q connecting && nmcli device disconnect "$WLAN"
    [ -n "$(active_con)" ] && exit 0
    nmcli device wifi rescan ifname "$WLAN" >/dev/null 2>&1 && sleep 4
    nmcli -t -f SSID,SIGNAL,SECURITY device wifi list ifname "$WLAN" > "$SCAN_CACHE" 2>/dev/null
    chmod 644 "$SCAN_CACHE"
    in_range=$(cut -d: -f1 "$SCAN_CACHE" | sort -u)
    while IFS= read -r name; do
        { [ -z "$name" ] || [ "$name" = "$HOTSPOT" ]; } && continue
        s=$(nmcli --escape no -g 802-11-wireless.ssid connection show "$name" 2>/dev/null)
        [ -n "$s" ] && grep -Fxq "$s" <<< "$in_range" || continue
        timeout 20 nmcli connection up "$name" >/dev/null 2>&1 && exit 0
    done < <(nmcli -t -f NAME,TYPE connection show | awk -F: '$2=="802-11-wireless" {print $1}')
    if hotspot_fallback_enabled; then
        nmcli connection up "$HOTSPOT" >/dev/null 2>&1 && echo "hotspot $SSID on"
    else
        echo "no saved network in range; hotspot disabled in settings"
    fi
    ;;

firewall)
    case "${2:-}" in open|closed) firewall "$2" && echo "eth0 web $2" ;; *) die "firewall open|closed" ;; esac
    ;;

scan)
    nmcli device wifi rescan ifname "$WLAN" >/dev/null 2>&1 && sleep 3
    out=$(nmcli -t -f SSID,SIGNAL,SECURITY device wifi list ifname "$WLAN" 2>/dev/null)
    if [ -z "$(echo "$out" | grep -v '^:')" ] && [ -s "$SCAN_CACHE" ]; then
        out=$(cat "$SCAN_CACHE")
    fi
    echo "$out"
    ;;

connect)
    TARGET="${2:-}"; HIDDEN="${3:-}"
    [ -n "$TARGET" ] || die "connect: no SSID"
    [ "$TARGET" != "$HOTSPOT" ] && [ "$TARGET" != "$SSID" ] || die "connect: that is the unit's own hotspot"
    IFS= read -r PW || true
    PRIOR=$(active_con)
    PROFILE="$TARGET"
    if ! profile_exists "$PROFILE"; then
        while IFS= read -r c; do
            [ "$c" != "$HOTSPOT" ] || continue
            if [ "$(nmcli --escape no -g 802-11-wireless.ssid connection show "$c" 2>/dev/null)" = "$TARGET" ]; then
                PROFILE="$c"; break
            fi
        done < <(nmcli --escape no -g NAME connection show)
    fi
    SHOW=$(ssid_of "$PROFILE")
    result "connecting $SHOW"
    OLD_PSK=""; EXISTED=0
    if profile_exists "$PROFILE"; then
        EXISTED=1
        OLD_PSK=$(nmcli --escape no -s -g 802-11-wireless-security.psk connection show "$PROFILE" 2>/dev/null)
        [ -n "$PW" ] && nmcli connection modify "$PROFILE" wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$PW"
        timeout 45 nmcli --wait 30 connection up "$PROFILE" >/dev/null 2>&1; ok=$?
    else
        args=(device wifi connect "$TARGET" ifname "$WLAN" name "$PROFILE")
        [ -n "$PW" ] && args+=(password "$PW")
        [ "$HIDDEN" = hidden ] && args+=(hidden yes)
        timeout 45 nmcli --wait 30 "${args[@]}" >/dev/null 2>&1; ok=$?
    fi
    if [ $ok = 0 ]; then
        nmcli connection modify "$PROFILE" connection.autoconnect yes
        ip=$(ip -4 -o addr show "$WLAN" | awk '{print $4}' | cut -d/ -f1)
        result "ok connected to $(ssid_of "$PROFILE") at $ip"
        exit 0
    fi
    if [ $EXISTED = 1 ]; then
        [ -n "$PW" ] && [ -n "$OLD_PSK" ] && nmcli connection modify "$PROFILE" wifi-sec.psk "$OLD_PSK"
    else
        profile_exists "$PROFILE" && nmcli connection delete id "$PROFILE" >/dev/null 2>&1
    fi
    if [ -n "$PRIOR" ] && [ "$PRIOR" != "$PROFILE" ] && timeout 45 nmcli --wait 30 connection up "$PRIOR" >/dev/null 2>&1; then
        result "failed to join $SHOW (wrong password or out of range); back on $(ssid_of "$PRIOR")"
    else
        nmcli connection up "$HOTSPOT" >/dev/null 2>&1
        result "failed to join $SHOW (wrong password or out of range); hotspot $SSID is back on"
    fi
    exit 1
    ;;

forget)
    NAME="${2:-}"
    [ -n "$NAME" ] || die "forget: no name"
    [ "$NAME" != "$HOTSPOT" ] || die "forget: refusing to delete the hotspot"
    profile_exists "$NAME" || die "forget: no saved network named $NAME"
    was_active=$([ "$(active_con)" = "$NAME" ] && echo 1 || echo 0)
    nmcli connection delete id "$NAME" >/dev/null || die "forget: delete failed"
    [ "$was_active" = 1 ] && nmcli connection up "$HOTSPOT" >/dev/null 2>&1
    echo "forgot $NAME"
    ;;

hotspot)
    nmcli connection up "$HOTSPOT" >/dev/null || die "could not start hotspot"
    echo "hotspot $SSID on"
    ;;

power)
    case "${2:-}" in
    restart)  systemctl restart piscout-av.service && echo "piscout-av.service restarted" ;;
    reboot|poweroff)
        # The display service reads this as it stops and shows REBOOTING... / POWERED OFF.
        mkdir -p /run/piscout-av && echo "$2" > /run/piscout-av/power-action
        systemctl "$2" ;;
    *) die "power restart|reboot|poweroff" ;;
    esac
    ;;

settime)
    [[ "${2:-}" =~ ^[0-9]{10}$ ]] || die "settime <unix epoch seconds>"
    date -s "@$2" >/dev/null && echo "clock set to $(date)"
    ;;

*)
    sed -n '2,15p' "$0"; exit 1 ;;
esac
