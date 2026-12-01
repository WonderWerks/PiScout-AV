"""
PiScout-AV web UI: a pocket site-survey tool.

Reads what piscout_av.py publishes in /run/piscout-av (status.json and
events.jsonl), and adds Wi-Fi management, Ethernet access control and
downloadable reports. Runs as its own service (piscout-web.service) as an
unprivileged user; anything that needs root goes through piscout_net.sh via sudo.

The web UI on eth0 is off by default (firewall). When it's turned on, it's
remembered only for the same switch, port and VLAN; anywhere else it closes
and must be turned on again.
"""

import csv
import io
import json
import logging
import os
import subprocess
import threading
import time
from datetime import datetime

from flask import Flask, Response, jsonify, request

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("piscout-web")

APP_DIR = os.path.dirname(os.path.abspath(__file__))
NET_SCRIPT = os.path.join(APP_DIR, "piscout_net.sh")
STATUS_FILE = "/run/piscout-av/status.json"
EVENTS_FILE = "/run/piscout-av/events.jsonl"
NET_RESULT = "/run/piscout-net-result"
STATE_DIR = os.environ.get("STATE_DIRECTORY", "/var/lib/piscout-av")
SETTINGS_FILE = os.path.join(STATE_DIR, "settings.json")
RUNTIME_DIR = os.environ.get("RUNTIME_DIRECTORY", "/run/piscout-web")
WEB_STATE_FILE = os.path.join(RUNTIME_DIR, "state.json")
HOTSPOT_CONF = "/etc/piscout-av/hotspot.conf"
PORT = int(os.environ.get("PISCOUT_WEB_PORT", "80"))
ETH_GUARD_SECONDS = 5

app = Flask(__name__)
lock = threading.Lock()
eth_open = False
web_events = []          # events from this service (Ethernet access changes)
started = time.monotonic()


# ---------------- Helpers ----------------

def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def net(*args, stdin=None, timeout=30):
    """Run piscout_net.sh as root. Returns (ok, output)."""
    try:
        p = subprocess.run(["sudo", "-n", "/usr/bin/bash", NET_SCRIPT, *args], input=stdin,
                           capture_output=True, text=True, timeout=timeout)
        return p.returncode == 0, (p.stdout + p.stderr).strip()
    except Exception as e:
        return False, str(e)


def net_background(*args, stdin=None):
    def go():
        ok, out = net(*args, stdin=stdin, timeout=120)
        log.info("piscout_net %s: %s %s", args[0], "ok" if ok else "failed", out)
    threading.Thread(target=go, daemon=True).start()


def load_settings():
    s = read_json(SETTINGS_FILE, {}) or {}
    s.setdefault("eth_web", False)
    s.setdefault("eth_fingerprint", None)
    s.setdefault("hotspot_fallback", True)
    return s


def save_settings(s):
    write_json(SETTINGS_FILE, s)


def hotspot_conf():
    conf = {}
    try:
        with open(HOTSPOT_CONF) as f:
            for line in f:
                if "=" in line:
                    k, v = line.strip().split("=", 1)
                    conf[k] = v
    except Exception:
        pass
    return conf


def web_event(text):
    web_events.append({"t": round(time.time(), 1), "up": None, "kind": "web", "text": text})
    log.info("Event: %s", text)


def fingerprint(status):
    sw = (status or {}).get("switch")
    if not sw or not (status.get("link") or {}).get("up"):
        return None
    return {"switch_mac": sw.get("mac"), "switch": sw.get("name"), "port": sw.get("port"), "vlan": sw.get("vlan")}


def same_connection(a, b):
    keys = ("switch_mac", "port", "vlan")
    return bool(a and b) and all(a.get(k) == b.get(k) for k in keys)


def set_eth(open_it, reason):
    global eth_open
    ok, out = net("firewall", "open" if open_it else "closed")
    if ok:
        eth_open = open_it
        write_json(WEB_STATE_FILE, {"eth_web": eth_open, "pid": os.getpid()})
        web_event(f"Ethernet web access {'on' if open_it else 'off'} ({reason})")
    else:
        log.warning("firewall %s failed: %s", open_it, out)
    return ok


def eth_guard():
    """Keep eth0 access matched to the saved switch/port/VLAN."""
    while True:
        try:
            with lock:
                s = load_settings()
                fp = fingerprint(read_json(STATUS_FILE))
                saved = s.get("eth_fingerprint")
                if s["eth_web"] and fp:
                    if same_connection(fp, saved):
                        if not eth_open:
                            set_eth(True, f"same port {fp['port']} on {fp['switch']}")
                    else:
                        if eth_open:
                            set_eth(False, "moved to a different switch/port/VLAN")
                        s["eth_web"], s["eth_fingerprint"] = False, None
                        save_settings(s)
                        web_event(f"Ethernet web access cleared: now on port {fp['port']} of {fp['switch']}, "
                                  f"not the saved port. Turn it on again in Settings if needed.")
                elif eth_open and (not s["eth_web"] or fp is None):
                    set_eth(False, "link down" if s["eth_web"] else "turned off")
        except Exception:
            log.warning("eth guard error", exc_info=True)
        time.sleep(ETH_GUARD_SECONDS)


def all_events():
    events = []
    try:
        with open(EVENTS_FILE) as f:
            for line in f:
                try:
                    events.append(json.loads(line))
                except ValueError:
                    pass
    except FileNotFoundError:
        pass
    events.extend(web_events)
    events.sort(key=lambda e: e.get("t", 0))
    return events


def fmt_time(t):
    try:
        return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return "?"


def fmt_dur(s):
    if s is None:
        return "?"
    s = int(s)
    return f"{s // 86400}d {s % 86400 // 3600}h {s % 3600 // 60}m" if s >= 86400 else f"{s // 3600}h {s % 3600 // 60}m {s % 60}s"


def file_stamp(status):
    host = ((status or {}).get("unit") or {}).get("hostname", "piscout")
    return f"{host}_{datetime.now().strftime('%Y-%m-%d_%H%M')}"


def download(body, name, mimetype):
    return Response(body, mimetype=mimetype, headers={"Content-Disposition": f'attachment; filename="{name}"'})


# ---------------- API ----------------

@app.route("/api/status")
def api_status():
    status = read_json(STATUS_FILE)
    s = load_settings()
    conf = hotspot_conf()
    return jsonify({
        "status": status,
        "web": {"eth_web": s["eth_web"], "eth_open": eth_open, "eth_fingerprint": s["eth_fingerprint"],
                "hotspot_fallback": s["hotspot_fallback"], "hotspot_ssid": conf.get("SSID"),
                "hotspot_password": conf.get("PASSWORD"),
                "current_fingerprint": fingerprint(status)},
    })


@app.route("/api/events")
def api_events():
    return jsonify(all_events())


@app.route("/api/settings", methods=["POST"])
def api_settings():
    data = request.get_json(silent=True) or {}
    with lock:
        s = load_settings()
        if "hotspot_fallback" in data:
            s["hotspot_fallback"] = bool(data["hotspot_fallback"])
        if "eth_web" in data:
            if data["eth_web"]:
                fp = fingerprint(read_json(STATUS_FILE))
                if not fp:
                    return jsonify({"ok": False, "message": "No switch heard on Ethernet yet, so there's no port to remember."}), 400
                s["eth_web"], s["eth_fingerprint"] = True, fp
                save_settings(s)
                set_eth(True, f"turned on for port {fp['port']} on {fp['switch']}")
            else:
                s["eth_web"], s["eth_fingerprint"] = False, None
                save_settings(s)
                if eth_open:
                    set_eth(False, "turned off")
        save_settings(s)
    return jsonify({"ok": True})


@app.route("/api/clock", methods=["POST"])
def api_clock():
    data = request.get_json(silent=True) or {}
    try:
        epoch = int(data["epoch"])
    except Exception:
        return jsonify({"ok": False, "message": "bad time"}), 400
    ok, out = net("settime", str(epoch))
    if ok:
        web_event("Unit clock set from browser")
    return jsonify({"ok": ok, "message": out})


@app.route("/api/power", methods=["POST"])
def api_power():
    action = (request.get_json(silent=True) or {}).get("action")
    if action not in ("restart", "reboot", "poweroff"):
        return jsonify({"ok": False, "message": "unknown action"}), 400
    web_event({"restart": "PiScout service restart", "reboot": "Reboot", "poweroff": "Power off"}[action]
              + " requested from the web UI")

    def go():
        time.sleep(1)  # let this response reach the browser first
        ok, out = net("power", action, timeout=60)
        log.info("power %s: %s %s", action, "ok" if ok else "failed", out)
    threading.Thread(target=go, daemon=True).start()
    return jsonify({"ok": True})


@app.route("/api/wifi")
def api_wifi():
    out = subprocess.run(["nmcli", "-t", "-f", "NAME,TYPE,DEVICE", "connection", "show"],
                         capture_output=True, text=True, timeout=10).stdout
    saved, active = [], None
    for line in out.splitlines():
        parts = line.replace("\\:", "\x00").split(":")
        parts = [p.replace("\x00", ":") for p in parts]
        if len(parts) == 3 and parts[1] == "802-11-wireless" and parts[0] != "piscout-hotspot":
            saved.append(parts[0])
            if parts[2] == "wlan0":
                active = parts[0]
    result = ""
    try:
        with open(NET_RESULT) as f:
            result = f.read().split(" ", 1)[1].strip()
    except Exception:
        pass
    return jsonify({"saved": saved, "active": active, "last_result": result})


@app.route("/api/wifi/scan")
def api_wifi_scan():
    ok, out = net("scan", timeout=30)
    nets = {}
    for line in out.splitlines():
        parts = line.replace("\\:", "\x00").split(":")
        if len(parts) >= 3 and parts[0]:
            ssid = parts[0].replace("\x00", ":")
            sig = int(parts[1]) if parts[1].isdigit() else 0
            if ssid not in nets or nets[ssid]["signal"] < sig:
                nets[ssid] = {"ssid": ssid, "signal": sig, "security": parts[2] or "open"}
    return jsonify({"ok": ok, "networks": sorted(nets.values(), key=lambda n: -n["signal"])})


@app.route("/api/wifi/connect", methods=["POST"])
def api_wifi_connect():
    data = request.get_json(silent=True) or {}
    ssid = (data.get("ssid") or "").strip()
    password = data.get("password") or ""
    if not ssid:
        return jsonify({"ok": False, "message": "Pick a network"}), 400
    if password and not 8 <= len(password) <= 63:
        return jsonify({"ok": False, "message": "Wi-Fi passwords are 8 to 63 characters"}), 400
    args = ["connect", ssid] + (["hidden"] if data.get("hidden") else [])
    net_background(*args, stdin=password + "\n")
    return jsonify({"ok": True, "message": f"Joining {ssid}. If you're on the hotspot, this page will "
                                           f"disconnect; find the new address on screen 2 (WEB:)."})


@app.route("/api/wifi/forget", methods=["POST"])
def api_wifi_forget():
    name = ((request.get_json(silent=True) or {}).get("name") or "").strip()
    ok, out = net("forget", name)
    return jsonify({"ok": ok, "message": out})


@app.route("/api/wifi/hotspot", methods=["POST"])
def api_wifi_hotspot():
    net_background("hotspot")
    return jsonify({"ok": True, "message": "Switching to the hotspot. Join it to continue."})


# ---------------- Reports ----------------

def build_report(status, events):
    st = status or {}
    unit, link, sw, nw, mc = (st.get(k) or {} for k in ("unit", "link", "switch", "network", "multicast"))
    wifi, health = st.get("wifi") or {}, st.get("health") or {}
    L = []
    add = L.append
    add("PiScout-AV site survey report")
    add("=" * 40)
    add(f"Generated:  {fmt_time(time.time())}")
    add(f"Unit:       {unit.get('hostname', '?')}  (software {unit.get('version', '?')}, eth MAC {unit.get('eth_mac', '?')})")
    add(f"Running:    {fmt_dur(st.get('uptime_s'))}")
    if not health.get("clock_synced"):
        add("NOTE: the unit's clock was not synced to a time server; wall-clock times may be off. "
            "The 'Uptime' column is always correct.")
    add("")
    add("SWITCH PORT (LLDP/CDP)")
    if sw:
        for k, label in (("name", "Switch"), ("ip", "Switch IP"), ("mac", "Switch MAC"), ("model", "Model"),
                         ("port", "Port"), ("vlan", "VLAN"), ("voice_vlan", "Voice VLAN")):
            add(f"  {label + ':':12}{sw.get(k)}")
    else:
        add("  No switch heard.")
    add(f"  {'Link:':12}{'up ' + str(link.get('speed_mbps')) + 'M ' + str(link.get('duplex')) if link.get('up') else 'down'}"
        "  (the unit's adapter maxes out at 100M)")
    add("")
    add("NETWORK (wired)")
    if nw:
        add(f"  {'Unit IP:':12}{nw.get('ip')}")
        add(f"  {'DHCP:':12}{nw.get('dhcp_server')}")
        add(f"  {'Gateway:':12}{nw.get('gateway')} {'OK' if nw.get('gateway_ping') else 'FAIL'}")
        add(f"  {'WAN ping:':12}{'PASS' if nw.get('wan_ping') else 'FAIL'}")
        add(f"  {'DNS:':12}{nw.get('dns_server')} {'PASS' if nw.get('dns_ok') else 'FAIL'}")
    else:
        add("  Not checked yet.")
    add("")
    add("MULTICAST")
    if mc:
        q = mc.get("querier")
        add(f"  {'Querier:':12}{q['ip'] + ' (IGMPv' + str(q['version']) + ')' if q else 'NONE'}")
        add(f"  {'PTPv1:':12}{', '.join(mc.get('ptp1_leaders') or []) or 'NONE'}")
        v2 = mc.get("ptp2_leaders") or []
        add(f"  {'PTPv2:':12}" + (", ".join(f"{p['ip']} (domain {p['domain']}, P1 {p['priority1']}, P2 {p['priority2']})" for p in v2) or "NONE"))
        add(f"  {'Followers:':12}{len(mc.get('followers') or [])}")
        pps = mc.get("unrequested_pps")
        add(f"  {'Flooding:':12}{'measuring' if pps is None else ('FLOOD ' if mc.get('flooding') else 'OK ') + str(pps) + ' pkt/s'}")
    add("")
    add("UNIT")
    add(f"  {'Wi-Fi:':12}{'hotspot ' + str(wifi.get('ssid')) if wifi.get('hotspot') else (str(wifi.get('ssid')) + ' ' + str(wifi.get('ip'))) if wifi.get('connection') else 'not connected'}")
    add(f"  {'CPU temp:':12}{health.get('cpu_temp_c')} C")
    add(f"  {'Power:':12}{', '.join(health.get('power') or ['?'])}")
    add("")
    add("DEVICES SEEN")
    devs = st.get("devices") or []
    if devs:
        for d in devs:
            add(f"  {d['ip']:16}{d.get('mac') or '':19}{', '.join(d.get('roles') or [])}"
                + (f"  [{d['name']}]" if d.get("name") else ""))
            for role, det in (d.get("details") or {}).items():
                add(f"  {'':35}{role}: {det}")
    else:
        add("  None yet.")
    add("")
    add("EVENTS")
    for e in events:
        up = e.get("up")
        add(f"  {fmt_time(e.get('t', 0))}  {('+' + fmt_dur(up)) if up is not None else '':>14}  {e.get('text')}")
    return "\n".join(L) + "\n"


@app.route("/report.txt")
def report_txt():
    status = read_json(STATUS_FILE)
    return download(build_report(status, all_events()), file_stamp(status) + "_report.txt", "text/plain")


@app.route("/report.json")
def report_json():
    status = read_json(STATUS_FILE)
    body = json.dumps({"status": status, "events": all_events()}, indent=2)
    return download(body, file_stamp(status) + "_report.json", "application/json")


@app.route("/devices.csv")
def devices_csv():
    status = read_json(STATUS_FILE) or {}
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["IP", "MAC", "Roles", "Name", "Details", "First seen", "Last seen"])
    for d in status.get("devices") or []:
        w.writerow([d["ip"], d.get("mac", ""), "; ".join(d.get("roles") or []), d.get("name", ""),
                    "; ".join(f"{k}: {v}" for k, v in (d.get("details") or {}).items()),
                    fmt_time(d.get("first_seen", 0)), fmt_time(d.get("last_seen", 0))])
    return download(buf.getvalue(), file_stamp(status) + "_devices.csv", "text/csv")


@app.route("/events.csv")
def events_csv():
    status = read_json(STATUS_FILE)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Time", "Uptime (s)", "Type", "Event"])
    for e in all_events():
        w.writerow([fmt_time(e.get("t", 0)), e.get("up", ""), e.get("kind", ""), e.get("text", "")])
    return download(buf.getvalue(), file_stamp(status) + "_events.csv", "text/csv")


@app.route("/")
def index():
    with open(os.path.join(APP_DIR, "index.html"), encoding="utf-8") as f:
        return Response(f.read(), mimetype="text/html")


def main():
    os.makedirs(RUNTIME_DIR, exist_ok=True)
    set_eth(False, "web UI started")
    threading.Thread(target=eth_guard, daemon=True).start()
    app.run(host="0.0.0.0", port=PORT, threaded=True)


if __name__ == "__main__":
    main()
