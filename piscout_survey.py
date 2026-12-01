"""
Site-survey data for the PiScout-AV web UI: current status, an event history
and a table of devices seen. Runs as one background thread inside
piscout_av.py and only reads what the unit already collects (plus /sys,
/proc and nmcli), so it adds no network traffic.

Everything here is best-effort. Errors are logged and skipped and are never
raised into the display code; if this module is missing or broken, the
e-paper screens work exactly as before.

Files (all in RAM under /run, so nothing is written to the SD card):
  /run/piscout-av/status.json   current state, rewritten every few seconds
  /run/piscout-av/events.jsonl  event history, one JSON object per line
"""

import collections
import json
import logging
import os
import re
import shutil
import socket
import threading
import time

log = logging.getLogger("piscout-av")

RUN_DIR = "/run/piscout-av"
STATUS_FILE = os.path.join(RUN_DIR, "status.json")
EVENTS_FILE = os.path.join(RUN_DIR, "events.jsonl")

# Written by the web UI service while it runs (removed when it stops).
WEB_STATE_FILE = "/run/piscout-web/state.json"

# Written by web/install_web.sh. Its presence means the web UI is installed.
HOTSPOT_CONF = "/etc/piscout-av/hotspot.conf"
HOTSPOT_CONNECTION = "piscout-hotspot"
HOTSPOT_IP = "10.42.0.1"

WLAN = "wlan0"
EXPORT_INTERVAL_SECONDS = 2
WIFI_POLL_SECONDS = 5
HEALTH_POLL_SECONDS = 10
MAX_EVENTS = 2000


def _read(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except Exception:
        return default


def _atomic_write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def read_hotspot_conf():
    """Return {"SSID": ..., "PASSWORD": ...} from HOTSPOT_CONF, or {} if not installed."""
    conf = {}
    for line in _read(HOTSPOT_CONF).splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            conf[k.strip()] = v.strip().strip('"').strip("'")
    return conf


def _git_version(repo_dir):
    """Short commit of the install, read from .git without running git."""
    try:
        head = _read(os.path.join(repo_dir, ".git", "HEAD"))
        if head.startswith("ref:"):
            ref = head.split(" ", 1)[1].strip()
            branch = ref.rsplit("/", 1)[-1]
            sha = _read(os.path.join(repo_dir, ".git", ref))
            if not sha:
                for line in _read(os.path.join(repo_dir, ".git", "packed-refs")).splitlines():
                    if line.endswith(" " + ref):
                        sha = line.split(" ", 1)[0]
            return f"{branch}@{sha[:7]}" if sha else branch
        return head[:7]
    except Exception:
        return "unknown"


THROTTLE_BITS = {
    0x1: "under-voltage now",
    0x2: "CPU speed capped now",
    0x4: "throttled now",
    0x8: "temperature limit now",
    0x10000: "under-voltage since boot",
    0x20000: "CPU speed capped since boot",
    0x40000: "throttled since boot",
    0x80000: "temperature limit since boot",
}


class Survey:
    def __init__(self, core):
        self.core = core
        self.start_mono = time.monotonic()
        self.lock = threading.Lock()
        self.events = collections.deque(maxlen=MAX_EVENTS)
        self.events_written = 0
        self.prev = {}
        self.devices = {}          # ip -> device dict
        self.wifi = {"connection": None, "ssid": None, "ip": None, "hotspot": False}
        self.health = {}
        self.last_wifi_poll = 0.0
        self.last_health_poll = 0.0
        self.unit = {
            "hostname": socket.gethostname(),
            "eth_mac": _read(f"/sys/class/net/{core.IFACE}/address"),
            "version": _git_version(os.path.dirname(os.path.abspath(core.__file__))),
        }

    # ---------------- Events ----------------

    def event(self, kind, text, **data):
        ev = {"t": round(time.time(), 1), "up": round(time.monotonic() - self.start_mono, 1),
              "kind": kind, "text": text}
        ev.update(data)
        with self.lock:
            self.events.append(ev)
            try:
                if self.events_written >= MAX_EVENTS * 2:
                    _atomic_write(EVENTS_FILE, "".join(json.dumps(e) + "\n" for e in self.events))
                    self.events_written = len(self.events)
                else:
                    with open(EVENTS_FILE, "a") as f:
                        f.write(json.dumps(ev) + "\n")
                    self.events_written += 1
            except Exception:
                log.debug("Survey: event write failed", exc_info=True)
        log.info("Event: %s", text)

    def _changed(self, key, value):
        """True (and remembers value) if value differs from the last one seen for key."""
        if key in self.prev and self.prev[key] == value:
            return False
        first = key not in self.prev
        self.prev[key] = value
        return not first or value not in (None, False, "", ())

    # ---------------- Devices ----------------

    def _device(self, ip, role, name="", details="", mac=""):
        if not ip or ip in ("N/A", "...", "NO DHCP"):
            return
        ip = ip.split("/")[0]
        now = time.time()
        d = self.devices.get(ip)
        if d is None:
            d = self.devices[ip] = {"ip": ip, "mac": "", "roles": [], "name": "", "details": {},
                                    "first_seen": now, "last_seen": now}
        d["last_seen"] = now
        if role not in d["roles"]:
            d["roles"].append(role)
        if name:
            d["name"] = name
        if details:
            d["details"][role] = details
        if mac and mac not in ("N/A", "..."):
            d["mac"] = mac

    def _arp_macs(self):
        """IP -> MAC from the kernel's neighbor table (filled by the unit's own traffic)."""
        macs = {}
        for line in _read("/proc/net/arp").splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 6 and parts[5] == self.core.IFACE and parts[3] != "00:00:00:00:00:00":
                macs[parts[0]] = parts[3]
        return macs

    # ---------------- Collectors ----------------

    def _link(self):
        iface = self.core.IFACE
        carrier = _read(f"/sys/class/net/{iface}/carrier", "0") == "1"
        speed = _read(f"/sys/class/net/{iface}/speed", "") if carrier else ""
        duplex = _read(f"/sys/class/net/{iface}/duplex", "") if carrier else ""
        link = {"up": carrier, "speed_mbps": int(speed) if speed.lstrip("-").isdigit() and int(speed) > 0 else None,
                "duplex": duplex or None}
        if self._changed("link", (carrier, link["speed_mbps"], link["duplex"])):
            if carrier:
                self.event("link", f"Link up {link['speed_mbps'] or '?'}M {link['duplex'] or ''}".strip())
            else:
                self.event("link", "Link down")
        return link

    def _switch(self):
        core = self.core
        with core.data_lock:
            data = core.current_data
        if not core.is_data_ready(data):
            return None
        sw = {"name": data[0], "ip": data[1], "port": data[2], "vlan": data[3],
              "voice_vlan": data[4], "model": data[5], "mac": data[6]}
        if self._changed("switch", (sw["name"], sw["mac"], sw["port"])):
            self.event("switch", f"Switch {sw['name']} port {sw['port']} (MAC {sw['mac']})",
                       switch=sw["name"], port=sw["port"], mac=sw["mac"])
        if self._changed("vlan", (sw["vlan"], sw["voice_vlan"])):
            self.event("vlan", f"VLAN {sw['vlan']}, voice VLAN {sw['voice_vlan']}")
        self._device(sw["ip"], "Switch (LLDP/CDP)", name=sw["name"],
                     details=f"port {sw['port']}, VLAN {sw['vlan']}, model {sw['model']}", mac=sw["mac"])
        return sw

    def _diag(self):
        core = self.core
        with core.diag_lock:
            diag = core.current_diag
        if diag is None:
            return None
        _mac, pi_ip, gw, gw_ok, net_ok, dns_ok, dhcp, dns = diag
        d = {"ip": pi_ip, "dhcp_server": dhcp, "gateway": gw, "gateway_ping": gw_ok,
             "wan_ping": net_ok, "dns_server": dns, "dns_ok": dns_ok}
        if self._changed("ip", pi_ip):
            self.event("ip", f"Unit IP {pi_ip}")
        if self._changed("dhcp", dhcp):
            self.event("dhcp", f"DHCP server {dhcp}")
        if self._changed("gw", (gw, gw_ok)):
            self.event("gateway", f"Gateway {gw} {'OK' if gw_ok else 'FAIL'}")
        if self._changed("wan", net_ok):
            self.event("wan", f"WAN ping {'PASS' if net_ok else 'FAIL'}")
        if self._changed("dns", (dns, dns_ok)):
            self.event("dns", f"DNS {dns} {'PASS' if dns_ok else 'FAIL'}")
        self._device(gw, "Gateway")
        self._device(dhcp, "DHCP server")
        self._device(dns, "DNS server")
        return d

    def _mcast(self):
        core = self.core
        now = time.monotonic()
        with core.mcast_lock:
            st = {k: (dict(v) if isinstance(v, dict) else v) for k, v in core.mcast_state.items()}
        macs = st.get("macs", {})

        q = st["querier"]
        querier = (q[0], q[1]) if q and now - q[2] <= core.QUERIER_STALE_SECONDS else None
        v1 = sorted(ip for ip, seen in st["ptp1"].items() if now - seen <= core.PTP_STALE_SECONDS)
        v2 = {ip: v for ip, v in st["ptp2"].items() if now - v[3] <= core.PTP_STALE_SECONDS}
        followers = sorted(ip for ip, seen in st["followers"].items()
                           if now - seen <= core.PTP_FOLLOWER_STALE_SECONDS and ip not in v1 and ip not in v2)
        pps = st["pps"]
        flooding = None if pps is None else pps > core.MCAST_FLOOD_PPS

        if st["started"] is not None:
            if self._changed("querier", querier):
                self.event("querier", f"IGMP querier {querier[0]} (v{querier[1]})" if querier else "IGMP querier lost")
            for label, leaders in (("PTPv1", tuple(v1)), ("PTPv2", tuple(sorted(v2)))):
                if self._changed(label, leaders):
                    if not leaders:
                        self.event("ptp", f"{label} leader lost")
                    elif len(leaders) == 1:
                        self.event("ptp", f"{label} leader {leaders[0]}")
                    else:
                        self.event("ptp", f"{label}: {len(leaders)} devices claim leader ({', '.join(leaders)})")
            if flooding is not None and self._changed("flood", flooding):
                self.event("flood", f"Multicast flooding started ({pps} pkt/s)" if flooding
                           else f"Multicast flooding stopped ({pps} pkt/s)")

        if querier:
            self._device(querier[0], "IGMP querier", details=f"IGMPv{querier[1]}", mac=macs.get(querier[0], ""))
        for ip in v1:
            self._device(ip, "PTPv1 leader", mac=macs.get(ip, ""))
        for ip, (dom, p1, p2, _seen) in v2.items():
            self._device(ip, "PTPv2 leader", details=f"domain {dom}, priority1 {p1}, priority2 {p2}",
                         mac=macs.get(ip, ""))
        for ip in followers:
            self._device(ip, "PTP follower", mac=macs.get(ip, ""))

        return {"started": st["started"] is not None, "error": st["error"],
                "querier": {"ip": querier[0], "version": querier[1]} if querier else None,
                "ptp1_leaders": v1,
                "ptp2_leaders": [{"ip": ip, "domain": v[0], "priority1": v[1], "priority2": v[2]}
                                 for ip, v in sorted(v2.items())],
                "followers": followers, "unrequested_pps": pps, "flooding": flooding,
                "flood_threshold_pps": core.MCAST_FLOOD_PPS}

    def _poll_wifi(self):
        run = self.core.run
        conn = run(["nmcli", "-g", "GENERAL.CONNECTION", "device", "show", WLAN]) or None
        ssid = None
        for line in (run(["nmcli", "-t", "-f", "ACTIVE,SSID", "device", "wifi", "list", "--rescan", "no"]) or "").splitlines():
            if line.startswith("yes:"):
                ssid = line[4:].replace("\\:", ":")
                break
        m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", run(["ip", "-4", "addr", "show", WLAN]) or "")
        hotspot = conn == HOTSPOT_CONNECTION
        if hotspot:
            ssid = read_hotspot_conf().get("SSID", ssid)
        self.wifi = {"connection": conn, "ssid": ssid, "ip": m.group(1) if m else None, "hotspot": hotspot}
        if self._changed("wifi", (conn, self.wifi["ip"])):
            if hotspot:
                self.event("wifi", f"Wi-Fi hotspot on ({ssid})")
            elif conn:
                self.event("wifi", f"Wi-Fi joined {ssid or conn} ({self.wifi['ip'] or 'no IP'})")
            else:
                self.event("wifi", "Wi-Fi not connected")

    def _poll_health(self):
        run = self.core.run
        h = {}
        t = _read("/sys/class/thermal/thermal_zone0/temp")
        h["cpu_temp_c"] = round(int(t) / 1000, 1) if t.isdigit() else None
        m = re.search(r"0x([0-9a-fA-F]+)", run(["vcgencmd", "get_throttled"]) or "")
        if m:
            bits = int(m.group(1), 16)
            h["throttled"] = hex(bits)
            h["power"] = [text for bit, text in THROTTLE_BITS.items() if bits & bit] or ["OK"]
        up = _read("/proc/uptime").split()
        h["uptime_s"] = int(float(up[0])) if up else None
        h["clock_synced"] = (run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"]) == "yes")
        mem = dict(re.findall(r"^(\w+):\s+(\d+)", _read("/proc/meminfo"), re.M))
        if "MemTotal" in mem:
            h["mem_used_pct"] = round(100 * (1 - int(mem.get("MemAvailable", 0)) / int(mem["MemTotal"])))
        try:
            du = shutil.disk_usage("/")
            h["disk_free_gb"] = round(du.free / 1e9, 1)
        except Exception:
            pass
        h["load"] = _read("/proc/loadavg").split()[:3]
        if h.get("power") and self._changed("power", tuple(p for p in h["power"] if p.endswith("now"))):
            now_flags = [p for p in h["power"] if p.endswith("now")]
            self.event("power", "Power/temperature: " + (", ".join(now_flags) if now_flags else "OK"))
        self.health = h

    # ---------------- Display helpers (called from the display loop) ----------------

    def web_state(self):
        try:
            with open(WEB_STATE_FILE) as f:
                return json.load(f)
        except Exception:
            return None

    def hotspot_info(self):
        """(ssid, password, url) while the hotspot is on, else None."""
        if not self.wifi.get("hotspot"):
            return None
        conf = read_hotspot_conf()
        if not conf.get("SSID") or not conf.get("PASSWORD"):
            return None
        return conf["SSID"], conf["PASSWORD"], f"http://{HOTSPOT_IP}"

    def web_line(self):
        """Text for screen 2's WEB: line, or None if the web UI isn't installed."""
        if not os.path.exists(HOTSPOT_CONF):
            return None
        web = self.web_state()
        if web is None:
            return "WEB: off"
        eth = " +ETH" if web.get("eth_web") else ""
        if self.wifi.get("hotspot"):
            return f"WEB: {HOTSPOT_IP} HOTSPOT{eth}"
        if self.wifi.get("ip"):
            return f"WEB: {self.wifi['ip']}{eth}"
        if eth:
            return "WEB: ETH only"
        return "WEB: no Wi-Fi"

    # ---------------- Main loop ----------------

    def tick(self):
        now = time.monotonic()
        if now - self.last_wifi_poll >= WIFI_POLL_SECONDS:
            self.last_wifi_poll = now
            self._poll_wifi()
        if now - self.last_health_poll >= HEALTH_POLL_SECONDS:
            self.last_health_poll = now
            self._poll_health()

        status = {"generated": round(time.time(), 1), "uptime_s": round(now - self.start_mono, 1),
                  "unit": self.unit}
        for name, fn in (("link", self._link), ("switch", self._switch), ("network", self._diag),
                         ("multicast", self._mcast)):
            try:
                status[name] = fn()
            except Exception:
                log.warning("Survey: %s failed", name, exc_info=True)
                status[name] = None

        arp = self._arp_macs()
        for ip, d in self.devices.items():
            if not d["mac"] and ip in arp:
                d["mac"] = arp[ip]
        status["wifi"] = self.wifi
        status["health"] = self.health
        status["devices"] = sorted(self.devices.values(), key=lambda d: tuple(int(p) for p in d["ip"].split(".")))
        status["events_count"] = len(self.events)
        _atomic_write(STATUS_FILE, json.dumps(status))

    def run_forever(self):
        os.makedirs(RUN_DIR, mode=0o755, exist_ok=True)
        try:
            os.remove(EVENTS_FILE)  # history is per run
        except FileNotFoundError:
            pass
        self.event("start", f"PiScout-AV started ({self.unit['version']})")
        while not self.core.shutdown_event.is_set():
            try:
                self.tick()
            except Exception:
                log.warning("Survey tick failed", exc_info=True)
            self.core.shutdown_event.wait(EXPORT_INTERVAL_SECONDS)


def start(core):
    survey = Survey(core)
    threading.Thread(target=survey.run_forever, daemon=True, name="survey").start()
    return survey
