import ctypes
import os
import socket
import struct
import subprocess
import time
import threading
import signal
import logging
import re
import sys
from PIL import Image, ImageDraw, ImageFont
from waveshare_epd import epd2in13_V4

# Optional: site-survey data for the web UI. If it's missing or fails to load,
# the screens work exactly as before.
try:
    import piscout_survey
except Exception:
    piscout_survey = None

# ============================================================
# -------------------- CONFIGURATION -------------------------
# ============================================================

# Physical resolution of the Waveshare 2.13" e-Paper HAT+ (V4) panel.
DISPLAY_WIDTH = 250
DISPLAY_HEIGHT = 122

# Layout margins for text placement.
LEFT_MARGIN = 10
TOP_MARGIN = 4

# Font sizing rules.
# Five lines must fit vertically, so the base size is intentionally smaller.
BASE_FONT_SIZE = 16
MIN_FONT_SIZE = 10
LINE_SPACING = 2  # Extra pixels between lines.

# Boot splash, shown for SPLASH_SECONDS before the Loading screen.
# Discovery runs in the background meanwhile.
SPLASH_TEXT = "HAVE YOU TRIED TURNING IT OFF AND ON AGAIN?"
SPLASH_SECONDS = 5
SPLASH_MAX_FONT_SIZE = 28

# Shown when the unit is rebooted or powered off from the web UI, so the
# e-paper doesn't keep showing stale data. (The unit is always safe to unplug.)
POWER_ACTION_FILE = "/run/piscout-av/power-action"
POWEROFF_TEXT = "POWERED OFF"
REBOOT_TEXT = "REBOOTING..."

# Path to system font used for rendering text.
FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

# The only wired interface on the PiScout-AV.
IFACE = "eth0"

# -------------------- Polling / Timing ----------------------

# Background polling frequency for LLDP/CDP updates.
POLL_INTERVAL_SECONDS = 1

# Timeout for subprocess calls to prevent hanging indefinitely.
SUBPROCESS_TIMEOUT_SECONDS = 3

# Maximum time to remain on "Loading" before displaying a "NO NEIGHBOR" screen.
# This accounts for slow CDP environments (e.g., 45–90 seconds observed).
NO_NEIGHBOR_TIMEOUT_SECONDS = 180

# Minimum time between display refreshes once monitoring VLAN changes.
# This protects the e-paper panel if VLAN rapidly flaps.
MIN_DISPLAY_UPDATE_INTERVAL_SECONDS = 10

# How long each screen is shown during rotation (seconds).
SCREEN_ROTATION_INTERVAL_SECONDS = 20

# How often the diagnostics thread re-runs pings/DNS (seconds).
DIAG_POLL_INTERVAL_SECONDS = 60

# -------------------- Multicast Screen ----------------------

# PTP multicast group (PTPv1 used by Dante; PTPv2 default for AES67/Q-LAN).
# The unit sends one standard IGMP join for it, so snooping switches forward PTP here.
PTP_GROUP = "224.0.1.129"

# A PTP leader is shown while it was heard in the last PTP_STALE_SECONDS.
PTP_STALE_SECONDS = 15

# A PTP follower (a device sending multicast Delay_Req) is counted while it was
# heard in the last PTP_FOLLOWER_STALE_SECONDS. Delay_Req is sent less often than
# Sync, so this window is longer.
PTP_FOLLOWER_STALE_SECONDS = 120

# IGMP querier is shown while a query was heard in the last QUERIER_STALE_SECONDS.
# Default query interval is 125 s, so allow two intervals plus margin.
QUERIER_STALE_SECONDS = 300

# Show "listening..." instead of "NONE" until this long after start.
QUERIER_WAIT_SECONDS = 130

# Unrequested multicast is counted over this window (seconds).
MCAST_SAMPLE_SECONDS = 10

# Above this many unrequested multicast packets per second, show FLOOD.
MCAST_FLOOD_PPS = 50

# -------------------- E-Paper Hygiene -----------------------

# After this many partial refreshes, force a full refresh to prevent ghosting.
# A full refresh is the black/white flash, so keep this fairly high.
# At one screen change every 20 s, 45 partials is roughly one flash per 15 minutes.
PARTIAL_REFRESH_LIMIT = 45

# Interval between loading-animation frames. These frames are not counted
# toward PARTIAL_REFRESH_LIMIT; a full refresh happens when the first neighbor appears.
DOT_INTERVAL_SECONDS = 0.75

# ============================================================
# -------------------- LOGGING -------------------------------
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)
log = logging.getLogger("piscout-av")

# ============================================================
# -------------------- FONT PRELOAD / CACHE ------------------
# ============================================================

# Preload all font sizes once at startup to avoid disk I/O on each render.
FONT_CACHE = {
    s: ImageFont.truetype(FONT_PATH, s)
    for s in range(MIN_FONT_SIZE, BASE_FONT_SIZE + 1)
}

# ============================================================
# -------------------- SHARED STATE --------------------------
# ============================================================

# Shared tuple containing the most recently collected data.
# Format: (switch_name, switch_ip, port_name, vlan_id, voice_vlan_id)
current_data = ("Loading", "...", "...", "...", "...", "...", "...")

# Lock protects access to current_data between threads.
data_lock = threading.Lock()

# Event used to notify the display loop when new data is available.
data_event = threading.Event()

# Event used to signal clean shutdown.
shutdown_event = threading.Event()

# -------------------- Diagnostics State ---------------------

# Shared tuple for diagnostics screen.
# Format: (switch_mac, pi_ip, gw_ip, gw_ping_ok, net_ok, dns_ok, dhcp_server, dns_server)
# None values mean "not yet collected".
current_diag = None

# Lock protects access to current_diag between threads.
diag_lock = threading.Lock()

# Event used to wake the diagnostics thread early (neighbor changed or shutdown).
diag_wakeup = threading.Event()

# -------------------- Multicast State -----------------------

# Written by multicast_monitor, read by the display loop (under mcast_lock).
mcast_state = {
    "started": None,        # monotonic time the monitor started listening
    "error": None,          # setup error text, if the monitor couldn't start
    "querier": None,        # (ip, igmp_version, last_seen_mono)
    "ptp1": {},             # {leader_ip: last_seen_mono}
    "ptp2": {},             # {leader_ip: (domain, priority1, priority2, last_seen_mono)}
    "followers": {},        # {follower_ip: last_seen_mono} (PTPv1 or v2 Delay_Req senders)
    "macs": {},             # {src_ip: src_mac} for IGMP/PTP senders (for the web UI device list)
    "pps": None,            # unrequested multicast packets/s, None until first sample
}
mcast_lock = threading.Lock()

# ============================================================
# -------------------- UTILITY FUNCTIONS ---------------------
# ============================================================

def run(cmd):
    """
    Execute a subprocess command safely with a timeout.

    Any failure returns an empty string, and errors are logged for diagnostics.
    """
    try:
        return subprocess.check_output(
            cmd,
            stderr=subprocess.DEVNULL,
            timeout=SUBPROCESS_TIMEOUT_SECONDS,
        ).decode("utf-8", errors="ignore").strip()
    except subprocess.TimeoutExpired:
        log.warning("Command timeout: %s", cmd)
        return ""
    except FileNotFoundError:
        log.error("Command not found: %s", cmd)
        return ""
    except subprocess.CalledProcessError:
        log.warning("Command failed: %s", cmd)
        return ""
    except Exception:
        log.exception("Unexpected subprocess error: %s", cmd)
        return ""

def clean_hostname(name):
    """
    Remove domain suffix from a hostname.
    Example: switch.domain.local -> switch
    """
    return name.split(".")[0] if "." in name else name

def shorten_interface(intf):
    """
    Shorten long Cisco-style interface names so they fit cleanly on the display.
    """
    replacements = {
        "GigabitEthernet": "Gi",
        "TenGigabitEthernet": "Te",
        "FastEthernet": "Fa",
    }
    for long, short in replacements.items():
        if intf.startswith(long):
            return intf.replace(long, short)
    return intf

def fit_font(draw, text, max_width):
    """
    Select the largest preloaded font size that fits within max_width.
    """
    for size in range(BASE_FONT_SIZE, MIN_FONT_SIZE - 1, -1):
        font = FONT_CACHE[size]
        if draw.textlength(text, font=font) <= max_width:
            return font
    return FONT_CACHE[MIN_FONT_SIZE]

def _first_value_for_keys(kv, keys):
    """
    Return the first non-empty value found in kv for a list of possible keys.
    """
    for k in keys:
        v = kv.get(k, "")
        if v:
            return v
    return ""

def _find_first_match_value(kv, pattern):
    """
    Return the first value whose key matches the given regex pattern.
    """
    rx = re.compile(pattern)
    for k, v in kv.items():
        if rx.search(k) and v:
            return v
    return ""

def _normalize_vlan(v):
    """
    Normalize VLAN values to a simple numeric string when possible.
    """
    v = (v or "").strip()
    if not v:
        return "N/A"

    # Some outputs may include extra words; pull the first integer.
    m = re.search(r"\b(\d{1,4})\b", v)
    if m:
        return m.group(1)

    return v

# ============================================================
# -------------------- DISCOVERY PARSING ---------------------
# ============================================================

def parse_lldp_keyvalue():
    """
    Query lldpctl in keyvalue format and return a dictionary of key/value pairs.
    """
    kv = {}
    out = run(["lldpctl", "-f", "keyvalue"])
    if not out:
        return kv

    for line in out.splitlines():
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        kv[k.strip()] = v.strip()

    return kv

def extract_switch_hostname(kv):
    sw = kv.get(f"lldp.{IFACE}.chassis.name", "")
    sw = clean_hostname(sw) if sw else "N/A"
    return sw

def extract_switch_ip(kv):
    candidates = [
        f"lldp.{IFACE}.chassis.mgmt-ip",
        f"lldp.{IFACE}.chassis.mgmt-ip.0",
        f"lldp.{IFACE}.chassis.mgmt-ip.1",
    ]
    ip = _first_value_for_keys(kv, candidates)

    if not ip:
        ip = _find_first_match_value(kv, rf"^lldp\.{re.escape(IFACE)}\.chassis\.mgmt-ip(\.|$)")

    ip = (ip or "").strip()
    if not ip:
        return "N/A"
    return ip

def extract_switch_mac(kv):
    """
    Extract the switch chassis MAC address from LLDP ChassisID.
    """
    mac = kv.get(f"lldp.{IFACE}.chassis.mac", "")
    return mac.strip() if mac else "N/A"

def extract_switch_model(kv):
    """
    Extract the switch model from SysDescr.
    Takes the first word/token before a space or comma.
    Example: "M4250-26G4F-PoE+ 26x1G ..." -> "M4250-26G4F-PoE+"
    """
    descr = kv.get(f"lldp.{IFACE}.chassis.descr", "").strip()
    if not descr:
        return "¯\\_(ツ)_/¯"
    # Split on space or comma, take first token.
    model = re.split(r"[ ,]", descr)[0]
    return model if model else "¯\\_(ツ)_/¯"

def extract_port(kv):
    port = kv.get(f"lldp.{IFACE}.port.ifname", "") or kv.get(f"lldp.{IFACE}.port.descr", "")
    port = shorten_interface(port) if port else "N/A"
    return port

def extract_native_vlan(kv):
    vlan = kv.get(f"lldp.{IFACE}.vlan.vlan-id", "") or ""
    return _normalize_vlan(vlan)

def extract_voice_vlan(kv):
    v = _find_first_match_value(
        kv,
        rf"^lldp\.{re.escape(IFACE)}\..*med\.policy.*voice.*vlan"
    )
    if not v:
        v = _find_first_match_value(
            kv,
            rf"^lldp\.{re.escape(IFACE)}\..*med\.policy.*application.*voice.*vlan"
        )
    if v:
        return _normalize_vlan(v)

    v = _find_first_match_value(
        kv,
        rf"^lldp\.{re.escape(IFACE)}\..*(cdp).*(voice|aux).*(vlan)"
    )
    if not v:
        v = _find_first_match_value(
            kv,
            rf"^lldp\.{re.escape(IFACE)}\..*(voice|aux).*(vlan)"
        )
    if v:
        return _normalize_vlan(v)

    out = run(["lldpctl"])
    if out:
        patterns = [
            r"Voice\s+VLAN\s*:\s*(\d{1,4})",
            r"Auxiliary\s+VLAN\s*:\s*(\d{1,4})",
            r"\bvoice\b.*\bVLAN\b.*?(\d{1,4})",
        ]
        for p in patterns:
            m = re.search(p, out, flags=re.IGNORECASE)
            if m:
                return _normalize_vlan(m.group(1))

    return "N/A"

def get_switch_info():
    """
    Collect switch hostname, management IP, port, VLAN, voice VLAN, model and chassis MAC.
    Returns: (SW, SW_IP, PORT, VLAN, VOICE_VLAN, MODEL, SW_MAC)
    """
    kv = parse_lldp_keyvalue()

    sw = extract_switch_hostname(kv)
    sw_ip = extract_switch_ip(kv)
    port = extract_port(kv)
    vlan = extract_native_vlan(kv)
    voice = extract_voice_vlan(kv)
    model = extract_switch_model(kv)
    mac = extract_switch_mac(kv)

    return (sw, sw_ip, port, vlan, voice, model, mac)

def is_data_ready(data):
    """
    Determine whether a neighbor has been learned.

    A port is the minimum. Switch name and VLAN are optional because some
    switches (e.g. Netgear M4250 without a system name set) don't advertise them.
    """
    sw, port = data[0], data[2]
    if sw == "Loading":
        return False
    if port in ("...", "N/A", ""):
        return False
    return True

# ============================================================
# -------------------- DIAGNOSTICS ---------------------------
# ============================================================

def get_pi_ip():
    """
    Get the Pi's own IP address and prefix length on eth0 (e.g. "172.30.0.208/24").
    Returns that string or "NO DHCP".
    """
    out = run(["ip", "-4", "addr", "show", IFACE])
    if out:
        m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+/\d+)", out)
        if m:
            return m.group(1)
    return "NO DHCP"

def get_dhcp_server():
    """
    The DHCP server that handed out the address on IFACE (its server
    identifier, from NetworkManager's lease options). Returns IP string or None.
    """
    out = run(["nmcli", "-g", "DHCP4.OPTION", "device", "show", IFACE])
    if out:
        m = re.search(r"dhcp_server_identifier\s*=\s*(\d+\.\d+\.\d+\.\d+)", out)
        if m:
            return m.group(1)
    return None

IPV4_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")

def _nmcli_eth_field(field):
    """
    Read an IP4.* field for IFACE from NetworkManager (what DHCP handed out
    on the LAN). Returns a list of IPv4 strings, possibly empty.
    """
    out = run(["nmcli", "-g", field, "device", "show", IFACE])
    return IPV4_RE.findall(out) if out else []

def get_default_gateway():
    """
    Get the LAN gateway for IFACE (not Wi-Fi), from the DHCP lease first,
    then from a default route on IFACE.
    Returns IP string or None.
    """
    gws = _nmcli_eth_field("IP4.GATEWAY")
    if gws:
        return gws[0]
    out = run(["ip", "route", "show", "default", "dev", IFACE])
    if out:
        m = re.search(r"default via (\d+\.\d+\.\d+\.\d+)", out)
        if m:
            return m.group(1)
    return None

def ping_host(host):
    """
    Ping a host once out of IFACE only, with a 2-second timeout.
    Binding to IFACE keeps Wi-Fi from answering for the LAN.
    Returns True if reachable, False otherwise.
    """
    try:
        result = subprocess.run(
            ["ping", "-I", IFACE, "-c", "1", "-W", "2", host],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        return result.returncode == 0
    except Exception:
        return False

def _dns_query_a(server, name, timeout=3):
    """
    Send one DNS A-record query for name to server, out of IFACE only.
    Returns True if the server answers with at least one record.
    """
    qid = os.urandom(2)
    # Header: id, flags (recursion desired), 1 question, 0 answer/authority/additional.
    header = qid + bytes([0x01, 0x00, 0x00, 0x01, 0, 0, 0, 0, 0, 0])
    qname = b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + bytes([0])
    packet = header + qname + bytes([0x00, 0x01, 0x00, 0x01])  # type A, class IN

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_BINDTODEVICE", 25), IFACE.encode())
        sock.settimeout(timeout)
        sock.sendto(packet, (server, 53))
        resp, _ = sock.recvfrom(512)

    if len(resp) < 12 or resp[:2] != qid:
        return False
    rcode = resp[3] & 0x0F
    answers = int.from_bytes(resp[6:8], "big")
    return rcode == 0 and answers > 0

def check_dns():
    """
    Resolve google.com using the LAN's own DNS servers (from DHCP on IFACE),
    sent out of IFACE only. The system resolver is not used because it may
    answer over Wi-Fi.
    Returns (server, ok): the first server that resolved it, or the first
    server tried if none did (None if DHCP gave no DNS servers).
    """
    servers = _nmcli_eth_field("IP4.DNS")
    for server in servers:
        try:
            if _dns_query_a(server, "google.com"):
                return server, True
        except Exception:
            continue
    return (servers[0] if servers else None), False

def collect_diagnostics(switch_mac):
    """
    Run all diagnostic checks and return a diag tuple.
    Format: (switch_mac, pi_ip, gw_ip, gw_ping_ok, net_ok, dns_ok, dhcp_server, dns_server)
    switch_mac is passed in from LLDP data already collected.
    """
    pi_ip = get_pi_ip()
    gw_ip = get_default_gateway()

    gw_ping_ok = ping_host(gw_ip) if gw_ip else False
    net_ok = ping_host("8.8.8.8")
    dns_server, dns_ok = check_dns()
    dhcp_server = get_dhcp_server()

    log.info(
        "Diag: MAC=%s IP=%s DHCP=%s GW=%s GW_PING=%s NET=%s DNS=%s DNS_OK=%s",
        switch_mac, pi_ip, dhcp_server, gw_ip, gw_ping_ok, net_ok, dns_server, dns_ok
    )

    return (switch_mac, pi_ip, gw_ip or "N/A", gw_ping_ok, net_ok, dns_ok,
            dhcp_server or "N/A", dns_server or "N/A")

# ============================================================
# -------------------- MULTICAST MONITOR ---------------------
# ============================================================
#
# Two AF_PACKET sockets on IFACE, each with a kernel (classic BPF) filter so
# Python only sees what it needs:
#   1. IGMP + PTP socket: IGMP packets and UDP to ports 319/320. Read normally.
#   2. Flood counter: IPv4 multicast frames for groups nobody asked for
#      (everything except 224.0.0.x link-local and the PTP group). Never read;
#      the kernel's per-socket packet counter (PACKET_STATISTICS) gives the
#      rate, so a flooded 100 Mbit port costs almost no CPU.
# The flood socket also puts the NIC in all-multicast mode (receive-only) for
# as long as it is open, so it sees groups the unit didn't join.

ETH_P_IP = 0x0800
SOL_PACKET = 263
PACKET_ADD_MEMBERSHIP = 1
PACKET_MR_ALLMULTI = 2
PACKET_STATISTICS = 6
PACKET_OUTGOING = 4
SO_ATTACH_FILTER = 26

# Classic BPF opcodes.
_LD_W_ABS, _LD_H_ABS, _LD_B_ABS = 0x20, 0x28, 0x30
_LD_H_IND, _LDX_B_MSH = 0x48, 0xB1
_JEQ, _JSET, _RET = 0x15, 0x45, 0x06

def _bpf(program):
    """
    Assemble a classic BPF program. Each item is (opcode, k) or
    (opcode, k, true_label, false_label); a ("label", name) item marks a target.
    Returns the packed sock_filter array.
    """
    labels, code = {}, []
    for item in program:
        if item[0] == "label":
            labels[item[1]] = len(code)
        else:
            code.append(item)
    out = b""
    for i, ins in enumerate(code):
        op, k = ins[0], ins[1]
        jt = labels[ins[2]] - i - 1 if len(ins) > 2 and ins[2] else 0
        jf = labels[ins[3]] - i - 1 if len(ins) > 3 and ins[3] else 0
        out += struct.pack("HBBI", op, jt, jf, k)
    return out, len(code)

def _attach_filter(sock, program):
    raw, count = _bpf(program)
    buf = ctypes.create_string_buffer(raw)
    fprog = struct.pack("HL", count, ctypes.addressof(buf))
    sock.setsockopt(socket.SOL_SOCKET, SO_ATTACH_FILTER, fprog)

# IPv4, and either IGMP, or unfragmented UDP to port 319/320 (PTP).
IGMP_PTP_FILTER = [
    (_LD_H_ABS, 12), (_JEQ, ETH_P_IP, None, "drop"),
    (_LD_B_ABS, 23), (_JEQ, 2, "accept", None),
    (_JEQ, 17, None, "drop"),
    (_LD_H_ABS, 20), (_JSET, 0x1FFF, "drop", None),
    (_LDX_B_MSH, 14),
    (_LD_H_IND, 16), (_JEQ, 319, "accept", None),
    (_JEQ, 320, "accept", "drop"),
    ("label", "accept"), (_RET, 0x40000),
    ("label", "drop"), (_RET, 0),
]

# IPv4 multicast MAC (01:00:5e), excluding 224.0.0.x (always flooded, by design)
# and the PTP group's MAC (01:00:5e:00:01:81, which this unit joins).
FLOOD_FILTER = [
    (_LD_H_ABS, 0), (_JEQ, 0x0100, None, "drop"),
    (_LD_B_ABS, 2), (_JEQ, 0x5E, None, "drop"),
    (_LD_H_ABS, 3), (_JEQ, 0x0000, "drop", None),
    (_LD_W_ABS, 2), (_JEQ, 0x5E000181, "drop", "accept"),
    ("label", "accept"), (_RET, 1),
    ("label", "drop"), (_RET, 0),
]

def _packet_socket(program):
    sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_IP))
    _attach_filter(sock, program)
    sock.bind((IFACE, ETH_P_IP))
    return sock

def _join_ptp_group(ifindex):
    """
    Join PTP_GROUP on IFACE (standard IGMP membership, as any Dante device does).
    Returns the socket that holds the membership; closing it leaves the group.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    mreqn = struct.pack("4s4si", socket.inet_aton(PTP_GROUP), socket.inet_aton("0.0.0.0"), ifindex)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreqn)
    return sock

def _handle_igmp_ptp(frame, now):
    """
    Parse one frame from the IGMP/PTP socket and update mcast_state.
    """
    if len(frame) < 34:
        return
    ihl = (frame[14] & 0x0F) * 4
    total_len = int.from_bytes(frame[16:18], "big")
    proto = frame[23]
    src_ip = socket.inet_ntoa(frame[26:30])
    l4 = 14 + ihl

    with mcast_lock:
        macs = mcast_state["macs"]
        if len(macs) > 4096:
            macs.clear()
        macs[src_ip] = ":".join(f"{b:02x}" for b in frame[6:12])

    if proto == 2:
        igmp = frame[l4:14 + total_len]
        if len(igmp) < 8 or igmp[0] != 0x11:
            return  # only Membership Queries identify the querier
        if len(igmp) >= 12:
            version = 3
        elif igmp[1] == 0:
            version = 1
        else:
            version = 2
        with mcast_lock:
            prev = mcast_state["querier"]
            mcast_state["querier"] = (src_ip, version, now)
        if not prev or prev[:2] != (src_ip, version):
            log.info("Multicast: IGMP querier %s (v%d)", src_ip, version)
        return

    ptp = frame[l4 + 8:]
    if len(ptp) < 34:
        return
    ptp_version = ptp[1] & 0x0F

    if ptp_version == 1 and len(ptp) >= 40 and ptp[32] == 0:
        # PTPv1 Sync: only the clock leader sends it.
        with mcast_lock:
            is_new = src_ip not in mcast_state["ptp1"]
            mcast_state["ptp1"][src_ip] = now
        if is_new:
            uuid = ":".join(f"{b:02x}" for b in ptp[22:28])
            log.info("Multicast: PTPv1 leader %s (uuid %s)", src_ip, uuid)

    elif ptp_version == 1 and len(ptp) >= 40 and ptp[32] == 1:
        # PTPv1 Delay_Req: sent by followers to measure path delay.
        _note_follower(src_ip, 1, now)

    elif ptp_version == 2 and (ptp[0] & 0x0F) == 0x01:
        # PTPv2 Delay_Req (end-to-end, multicast). Unicast/hybrid-mode
        # Delay_Req goes straight to the leader and isn't seen here.
        _note_follower(src_ip, 2, now)

    elif ptp_version == 2 and (ptp[0] & 0x0F) == 0x0B and len(ptp) >= 61:
        # PTPv2 Announce: sent by the current leader (best master).
        # Body: priority1 at 47, clockClass 48, priority2 52, GM identity 53-60.
        domain, p1, p2 = ptp[4], ptp[47], ptp[52]
        with mcast_lock:
            prev = mcast_state["ptp2"].get(src_ip)
            mcast_state["ptp2"][src_ip] = (domain, p1, p2, now)
        if not prev or prev[:3] != (domain, p1, p2):
            gm = ptp[53:61].hex()
            log.info("Multicast: PTPv2 leader %s domain %d (GM %s, class %d, priority1 %d, priority2 %d)",
                     src_ip, domain, gm, ptp[48], p1, p2)

def _note_follower(src_ip, version, now):
    with mcast_lock:
        is_new = src_ip not in mcast_state["followers"]
        mcast_state["followers"][src_ip] = now
    if is_new:
        log.info("Multicast: PTPv%d follower %s", version, src_ip)

def multicast_monitor():
    """
    Listen for IGMP queries and PTP leaders, and measure unrequested multicast.
    Retries setup until IFACE exists (the USB Ethernet can appear late at boot).
    """
    while not shutdown_event.is_set():
        try:
            ifindex = socket.if_nametoindex(IFACE)
            listen = _packet_socket(IGMP_PTP_FILTER)
            listen.settimeout(1.0)
            flood = _packet_socket(FLOOD_FILTER)
            flood.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1)
            flood.setsockopt(SOL_PACKET, PACKET_ADD_MEMBERSHIP,
                             struct.pack("iHH8s", ifindex, PACKET_MR_ALLMULTI, 0, b""))
            break
        except Exception as e:
            with mcast_lock:
                mcast_state["error"] = str(e)
            log.warning("Multicast monitor setup failed (%s); retrying.", e)
            shutdown_event.wait(5)
    else:
        return

    with mcast_lock:
        mcast_state["error"] = None
        mcast_state["started"] = time.monotonic()
    log.info("Multicast monitor listening on %s.", IFACE)

    join_sock = None
    flood.getsockopt(SOL_PACKET, PACKET_STATISTICS, 8)  # reset the counter
    sample_start = time.monotonic()
    last_flood_state = None

    while not shutdown_event.is_set():
        if join_sock is None:
            try:
                join_sock = _join_ptp_group(ifindex)
                log.info("Multicast: joined %s for PTP.", PTP_GROUP)
            except OSError:
                pass  # e.g. link not up yet; retried next loop

        try:
            frame, addr = listen.recvfrom(2048)
            if addr[2] != PACKET_OUTGOING:
                _handle_igmp_ptp(frame, time.monotonic())
        except socket.timeout:
            pass
        except Exception:
            log.warning("Multicast monitor read error.", exc_info=True)
            shutdown_event.wait(1)

        now = time.monotonic()
        if now - sample_start >= MCAST_SAMPLE_SECONDS:
            packets, _drops = struct.unpack("II", flood.getsockopt(SOL_PACKET, PACKET_STATISTICS, 8))
            pps = int(round(packets / (now - sample_start)))
            sample_start = now
            with mcast_lock:
                mcast_state["pps"] = pps
            flood_state = pps > MCAST_FLOOD_PPS
            if flood_state != last_flood_state:
                log.info("Multicast: unrequested multicast %d pkt/s (%s)", pps, "FLOOD" if flood_state else "OK")
                last_flood_state = flood_state

    for s in (listen, flood, join_sock):
        try:
            if s:
                s.close()
        except Exception:
            pass

def mcast_lines():
    """
    Build the five text lines for screen 3 from mcast_state.
    """
    now = time.monotonic()
    with mcast_lock:
        st = {k: (dict(v) if isinstance(v, dict) else v) for k, v in mcast_state.items()}

    if st["started"] is None:
        detail = "ERROR" if st["error"] else "starting..."
        return [f"QUERIER: {detail}", f"PTPv1: {detail}", f"PTPv2: {detail}", f"P1/P2: {detail}", f"MCAST: {detail}"]

    uptime = now - st["started"]

    q = st["querier"]
    if q and now - q[2] <= QUERIER_STALE_SECONDS:
        querier = f"QUERIER: {q[0]} v{q[1]}"
    elif uptime < QUERIER_WAIT_SECONDS:
        querier = "QUERIER: listening..."
    else:
        querier = "QUERIER: NONE"

    def leaders(entries, label):
        if not entries:
            return f"{label}: {'listening...' if uptime < PTP_STALE_SECONDS else 'NONE'}"
        ordered = sorted(entries, key=lambda e: e[1], reverse=True)
        text = f"{label}: {ordered[0][0]}"
        if len(ordered) > 1:
            text += f" +{len(ordered) - 1}"
        return text

    v1 = [(ip, seen) for ip, seen in st["ptp1"].items() if now - seen <= PTP_STALE_SECONDS]
    v2_live = sorted(((ip, v) for ip, v in st["ptp2"].items() if now - v[3] <= PTP_STALE_SECONDS),
                     key=lambda e: e[1][3], reverse=True)
    v2 = [(f"{ip} d{v[0]}", v[3]) for ip, v in v2_live]

    # Priorities of the PTPv2 leader shown above; follower count across v1 and v2.
    prio = f"{v2_live[0][1][1]}/{v2_live[0][1][2]}" if v2_live else "--"
    leader_ips = {ip for ip, seen in v1} | {ip for ip, _ in v2_live}
    followers = sum(1 for ip, seen in st["followers"].items()
                    if now - seen <= PTP_FOLLOWER_STALE_SECONDS and ip not in leader_ips)
    prio_line = f"P1/P2: {prio}  FOL: {followers}"

    pps = st["pps"]
    if pps is None:
        mcast = "MCAST: measuring..."
    elif pps > MCAST_FLOOD_PPS:
        mcast = f"MCAST: FLOOD {pps}/s"
    else:
        mcast = f"MCAST: OK {pps}/s"

    return [querier, leaders(v1, "PTPv1"), leaders(v2, "PTPv2"), prio_line, mcast]

# ============================================================
# -------------------- BACKGROUND THREADS --------------------
# ============================================================

def data_collector():
    """
    Continuously poll for updated LLDP/CDP information.
    When data changes, update shared state and signal the display loop.
    """
    global current_data
    last = None

    while not shutdown_event.is_set():
        new_data = get_switch_info()

        with data_lock:
            if new_data != current_data:
                current_data = new_data
                data_event.set()
                # Re-run diagnostics now so SW MAC etc. match the new neighbor.
                diag_wakeup.set()

        if last != new_data:
            log.info("Data update: SW=%s SWIP=%s PORT=%s VLAN=%s VOICE=%s MODEL=%s MAC=%s", *new_data)
            last = new_data

        time.sleep(POLL_INTERVAL_SECONDS)

def diagnostics_collector():
    """
    Periodically collect diagnostic data (pings, DNS, IP).
    Runs every DIAG_POLL_INTERVAL_SECONDS, and immediately whenever the
    LLDP collector sees the neighbor change (so the switch MAC isn't stale
    from a run that happened before the first LLDP packet arrived).
    """
    global current_diag

    while not shutdown_event.is_set():
        kv = parse_lldp_keyvalue()
        switch_mac = extract_switch_mac(kv)

        diag = collect_diagnostics(switch_mac)

        with diag_lock:
            current_diag = diag

        # Signal display loop that diag data changed.
        data_event.set()

        # Wait for next poll cycle, or an early wake-up from the LLDP collector.
        diag_wakeup.wait(timeout=DIAG_POLL_INTERVAL_SECONDS)
        diag_wakeup.clear()

# ============================================================
# -------------------- WEB UI HOOKS (OPTIONAL) ---------------
# ============================================================

# Set in main() if piscout_survey loaded. Every call goes through survey_call,
# so a web UI problem can never break the screens.
survey = None

def survey_call(name, default=None):
    if survey is None:
        return default
    try:
        return getattr(survey, name)()
    except Exception:
        log.warning("Survey %s failed", name, exc_info=True)
        return default

# ============================================================
# -------------------- DISPLAY RENDERING ---------------------
# ============================================================

def render_image(data):
    """
    Render screen 1: LLDP switch info.
    """
    image = Image.new("1", (DISPLAY_WIDTH, DISPLAY_HEIGHT), 255)
    draw = ImageDraw.Draw(image)

    lines = [
        f"SW: {data[0]}",
        f"SW IP: {data[1]}",
        f"MAC: {data[6]}",
        f"PORT: {data[2]}",
        f"VLAN: {data[3]}  VOICE: {data[4]}",
        f"MODEL: {data[5]}",
    ]

    y = TOP_MARGIN
    max_width = DISPLAY_WIDTH - (LEFT_MARGIN * 2)

    for line in lines:
        font = fit_font(draw, line, max_width)
        draw.text((LEFT_MARGIN, y), line, font=font, fill=0)
        y += font.size + LINE_SPACING

    return image.rotate(180)

def render_splash(text=SPLASH_TEXT):
    """
    Render the boot splash: text word-wrapped and centred, in the largest
    font size that fits the panel.
    """
    image = Image.new("1", (DISPLAY_WIDTH, DISPLAY_HEIGHT), 255)
    draw = ImageDraw.Draw(image)
    max_width = DISPLAY_WIDTH - (LEFT_MARGIN * 2)
    max_height = DISPLAY_HEIGHT - (TOP_MARGIN * 2)
    words = text.split()

    for size in range(SPLASH_MAX_FONT_SIZE, MIN_FONT_SIZE - 1, -1):
        font = ImageFont.truetype(FONT_PATH, size)
        lines = []
        for word in words:
            candidate = f"{lines[-1]} {word}" if lines else word
            if lines and draw.textlength(candidate, font=font) <= max_width:
                lines[-1] = candidate
            else:
                lines.append(word)
        line_height = size + LINE_SPACING
        too_wide = any(draw.textlength(l, font=font) > max_width for l in lines)
        if not too_wide and line_height * len(lines) <= max_height:
            break

    y = (DISPLAY_HEIGHT - line_height * len(lines)) // 2
    for line in lines:
        x = (DISPLAY_WIDTH - draw.textlength(line, font=font)) // 2
        draw.text((x, y), line, font=font, fill=0)
        y += line_height

    return image.rotate(180)

def render_loading(dot_count):
    """
    Render the loading screen with animated dots (0-3).
    dot_count cycles 0,1,2,3 -> "Loading", "Loading.", "Loading..", "Loading..."
    """
    dots = "." * dot_count
    loading_data = (f"Loading{dots}", "...", "...", "...", "...", "...", "...")
    return render_image(loading_data)

def render_diag(diag):
    """
    Render screen 2: diagnostics.
    Format: (switch_mac, pi_ip, gw_ip, gw_ping_ok, net_ok, dns_ok, dhcp_server, dns_server)
    """
    image = Image.new("1", (DISPLAY_WIDTH, DISPLAY_HEIGHT), 255)
    draw = ImageDraw.Draw(image)

    switch_mac, pi_ip, gw_ip, gw_ping_ok, net_ok, dns_ok, dhcp_server, dns_server = diag

    if gw_ip == "N/A":
        gw_label = "GW: N/A"
    else:
        gw_label = f"GW: {gw_ip} {'OK' if gw_ping_ok else 'FAIL'}"

    # The switch MAC is on screen 1.
    lines = [
        f"MY IP: {pi_ip}",
        f"DHCP: {dhcp_server}",
        f"DNS: {dns_server} {'PASS' if dns_ok else 'FAIL'}",
        gw_label,
        f"WAN: {'PASS' if net_ok else 'FAIL'}",
    ]
    web = survey_call("web_line")
    if web:
        lines.append(web)

    y = TOP_MARGIN
    max_width = DISPLAY_WIDTH - (LEFT_MARGIN * 2)

    for line in lines:
        font = fit_font(draw, line, max_width)
        draw.text((LEFT_MARGIN, y), line, font=font, fill=0)
        y += font.size + LINE_SPACING

    return image.rotate(180)

def render_diag_pending():
    """
    Render screen 2 placeholder while diagnostics haven't run yet.
    """
    image = Image.new("1", (DISPLAY_WIDTH, DISPLAY_HEIGHT), 255)
    draw = ImageDraw.Draw(image)

    lines = [
        "MY IP: ...",
        "DHCP: ...",
        "DNS: ...",
        "GW: checking...",
        "WAN: ...",
    ]

    y = TOP_MARGIN
    max_width = DISPLAY_WIDTH - (LEFT_MARGIN * 2)

    for line in lines:
        font = fit_font(draw, line, max_width)
        draw.text((LEFT_MARGIN, y), line, font=font, fill=0)
        y += font.size + LINE_SPACING

    return image.rotate(180)

def render_mcast():
    """
    Render screen 3: multicast health (IGMP querier, PTP leaders, flooding).
    """
    image = Image.new("1", (DISPLAY_WIDTH, DISPLAY_HEIGHT), 255)
    draw = ImageDraw.Draw(image)

    y = TOP_MARGIN
    max_width = DISPLAY_WIDTH - (LEFT_MARGIN * 2)

    for line in mcast_lines():
        font = fit_font(draw, line, max_width)
        draw.text((LEFT_MARGIN, y), line, font=font, fill=0)
        y += font.size + LINE_SPACING

    return image.rotate(180)

def _qr_escape(text):
    return "".join("\\" + c if c in '\\;,:"' else c for c in text)

def render_hotspot(info):
    """
    Render screen 4 (only while the Wi-Fi hotspot is on): a QR code that joins
    the hotspot, plus the network name, password and web address as text.
    The QR code needs python3-qrcode; without it, only the text is shown.
    """
    ssid, password, url = info
    image = Image.new("1", (DISPLAY_WIDTH, DISPLAY_HEIGHT), 255)
    draw = ImageDraw.Draw(image)

    text_x = LEFT_MARGIN
    try:
        import qrcode
        qr = qrcode.QRCode(border=1, box_size=1, error_correction=qrcode.constants.ERROR_CORRECT_L)
        qr.add_data(f"WIFI:T:WPA;S:{_qr_escape(ssid)};P:{_qr_escape(password)};;")
        qr.make(fit=True)
        matrix = qr.get_matrix()
        n = len(matrix)
        box = max(1, (DISPLAY_HEIGHT - 2) // n)
        size = n * box
        ox, oy = 2, (DISPLAY_HEIGHT - size) // 2
        for y, row in enumerate(matrix):
            for x, dark in enumerate(row):
                if dark:
                    draw.rectangle([ox + x * box, oy + y * box,
                                    ox + x * box + box - 1, oy + y * box + box - 1], fill=0)
        text_x = ox + size + 6
    except Exception:
        log.debug("No QR code on hotspot screen", exc_info=True)

    lines = ["WI-FI:", ssid, "PASSWORD:", password, url.replace("http://", "")]
    y = TOP_MARGIN
    max_width = DISPLAY_WIDTH - text_x - 4
    for line in lines:
        font = fit_font(draw, line, max_width)
        draw.text((text_x, y), line, font=font, fill=0)
        y += font.size + LINE_SPACING + 4

    return image.rotate(180)

def render_no_neighbor():
    return render_image(("NO NEIGHBOR", "N/A", "N/A", "N/A", "N/A", "N/A", "N/A"))

# ============================================================
# -------------------- SIGNAL HANDLING -----------------------
# ============================================================

def handle_shutdown(signum, frame):
    log.info("Shutdown requested (signal %s)", signum)
    shutdown_event.set()
    data_event.set()
    diag_wakeup.set()

# ============================================================
# -------------------- E-PAPER PANEL -------------------------
# ============================================================

class Panel:
    """
    Keeps the e-paper panel awake between updates so screen changes can use
    partial refresh (no flash). A full refresh (flash) only happens on first
    draw, after PARTIAL_REFRESH_LIMIT partials, or if a partial fails.
    """

    def __init__(self):
        self.epd = epd2in13_V4.EPD()
        self.awake = False
        self.partial_count = 0

    def full(self, image):
        if not self.awake:
            self.epd.init()
            self.awake = True
        # Writes both controller RAM banks so later partials have a correct base.
        self.epd.displayPartBaseImage(self.epd.getbuffer(image))
        self.partial_count = 0

    def show(self, image, count=True):
        if not self.awake or self.partial_count >= PARTIAL_REFRESH_LIMIT:
            self.full(image)
            log.info("Display: full refresh.")
            return
        try:
            self.epd.displayPartial(self.epd.getbuffer(image))
            if count:
                self.partial_count += 1
        except Exception:
            log.warning("Partial refresh failed; using full refresh.", exc_info=True)
            self.awake = False
            self.full(image)

    def sleep(self):
        if self.awake:
            self.epd.sleep()
            self.awake = False

# ============================================================
# -------------------- MAIN SERVICE LOOP ---------------------
# ============================================================

def main():
    signal.signal(signal.SIGTERM, handle_shutdown)
    signal.signal(signal.SIGINT, handle_shutdown)

    panel = Panel()

    first_ready_displayed = False
    no_neighbor_displayed = False
    boot_start_mono = time.monotonic()
    last_display_update_mono = 0.0
    last_displayed_vlan = None
    last_displayed_voice_vlan = None

    # Screen rotation state (only active after first neighbor is displayed).
    current_screen = 0          # 0 = switch info, 1 = diagnostics, 2 = multicast, 3 = hotspot (only while on)
    last_rotation_mono = 0.0

    # Loading animation state.
    loading_dot_count = 0
    last_dot_update_mono = time.monotonic()

    try:
        panel.full(render_splash())
        splash_until_mono = time.monotonic() + SPLASH_SECONDS
        log.info("Displayed boot splash")

        threading.Thread(target=data_collector, daemon=True).start()
        threading.Thread(target=diagnostics_collector, daemon=True).start()
        threading.Thread(target=multicast_monitor, daemon=True).start()

        global survey
        if piscout_survey is not None:
            try:
                survey = piscout_survey.start(sys.modules[__name__])
            except Exception:
                log.warning("Site survey (web UI data) not started.", exc_info=True)

        while not shutdown_event.is_set():
            data_event.wait(timeout=0.5)
            data_event.clear()

            with data_lock:
                snap = current_data

            with diag_lock:
                diag_snap = current_diag

            now_mono = time.monotonic()

            # ---- LOADING PHASE ----
            if not first_ready_displayed:

                # Hold the splash for its full time, even if a neighbor shows up early.
                if now_mono < splash_until_mono:
                    continue

                if is_data_ready(snap):
                    # One deliberate full refresh: a clean screen that also signals "found".
                    panel.full(render_image(snap))

                    first_ready_displayed = True
                    no_neighbor_displayed = False
                    last_displayed_vlan = snap[3]
                    last_displayed_voice_vlan = snap[4]
                    last_display_update_mono = now_mono
                    last_rotation_mono = now_mono
                    current_screen = 0

                    log.info("First neighbor displayed. Starting rotation.")
                    continue

                if (not no_neighbor_displayed) and ((now_mono - boot_start_mono) >= NO_NEIGHBOR_TIMEOUT_SECONDS):
                    panel.show(render_no_neighbor())
                    no_neighbor_displayed = True
                    last_display_update_mono = now_mono
                    log.warning("No neighbor after %ss; displayed NO NEIGHBOR screen.", NO_NEIGHBOR_TIMEOUT_SECONDS)
                    continue

                # Animate loading dots until a neighbor appears or we give up.
                if (not no_neighbor_displayed) and (now_mono - last_dot_update_mono) >= DOT_INTERVAL_SECONDS:
                    loading_dot_count = (loading_dot_count + 1) % 4
                    last_dot_update_mono = now_mono
                    panel.show(render_loading(loading_dot_count), count=False)

                continue

            # ---- ROTATION PHASE (post first-neighbor) ----

            time_to_rotate = (now_mono - last_rotation_mono) >= SCREEN_ROTATION_INTERVAL_SECONDS

            current_vlan = snap[3]
            current_voice = snap[4]
            vlan_changed = (last_displayed_vlan is not None and current_vlan != last_displayed_vlan)
            voice_changed = (last_displayed_voice_vlan is not None and current_voice != last_displayed_voice_vlan)
            vlan_or_voice_changed = (vlan_changed or voice_changed) and is_data_ready(snap)

            if vlan_or_voice_changed:
                # VLAN/VOICE change: jump to screen 0 immediately, respecting min interval.
                if (now_mono - last_display_update_mono) >= MIN_DISPLAY_UPDATE_INTERVAL_SECONDS:
                    panel.show(render_image(snap))
                    log.info("VLAN/VOICE change: display updated.")
                    last_displayed_vlan = current_vlan
                    last_displayed_voice_vlan = current_voice
                    last_display_update_mono = now_mono
                    current_screen = 0
                    last_rotation_mono = now_mono

            elif time_to_rotate:
                hotspot = survey_call("hotspot_info")
                current_screen = (current_screen + 1) % (4 if hotspot else 3)
                last_rotation_mono = now_mono

                if current_screen == 3:
                    try:
                        img = render_hotspot(hotspot)
                        log.info("Rotation: showing hotspot screen.")
                    except Exception:
                        log.warning("Hotspot screen failed; showing switch info.", exc_info=True)
                        current_screen = 0
                        img = render_image(snap)
                elif current_screen == 0:
                    img = render_image(snap)
                    log.info("Rotation: showing switch info screen.")
                elif current_screen == 2:
                    img = render_mcast()
                    log.info("Rotation: showing multicast screen.")
                elif diag_snap is not None:
                    img = render_diag(diag_snap)
                    log.info("Rotation: showing diagnostics screen.")
                else:
                    img = render_diag_pending()
                    log.info("Rotation: showing diagnostics pending screen.")

                panel.show(img)
                last_display_update_mono = now_mono

        log.info("Exited cleanly.")

    finally:
        # Reboot/power off from the web UI: say so on the screen, which keeps
        # the image with no power. A plain service restart leaves no marker.
        try:
            with open(POWER_ACTION_FILE) as f:
                action = f.read().strip()
            os.remove(POWER_ACTION_FILE)
            text = {"poweroff": POWEROFF_TEXT, "reboot": REBOOT_TEXT}.get(action)
            if text:
                panel.full(render_splash(text))
                log.info("Displayed %s screen.", action)
        except FileNotFoundError:
            pass
        except Exception:
            log.warning("Power-off screen failed.", exc_info=True)
        try:
            panel.sleep()
        except Exception:
            pass

if __name__ == "__main__":
    main()
