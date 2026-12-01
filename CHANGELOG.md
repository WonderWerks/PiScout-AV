# Changelog

Changes in PiScout-AV relative to upstream [RaspberryFluke](https://github.com/MKWB/RaspberryFluke) at commit `d5c78db`.

## 2026-12-01 – Web UI phase 1: pocket site survey (optional)

### Added
- **Optional web UI** (`web/`, installed with `web/install_web.sh`). Its pages: Overview, an **event history**, **devices seen** (CSV), a **job report** (text, CSV, JSON), Wi-Fi management, and Settings.
- `piscout_survey.py`: a background thread in the main service that writes the current status, the event history and the device list to `/run/piscout-av/` (RAM only). It adds no network traffic. Devices come from LLDP/CDP, DHCP, gateway, DNS, the IGMP querier and PTP. MACs come from the frames already captured and from the kernel's ARP table.
- Wi-Fi: at boot the unit joins a saved network if one is in range, otherwise it starts the **PiScout-XXXX** hotspot (WPA2, 8-digit password made at install) at `http://10.42.0.1`. Ported from pi-vtg: scan, join with rollback, forget, back to the hotspot.
- **Screen 4** appears only while the hotspot is on: a Wi-Fi QR code plus the name, password and address. Without `python3-qrcode`, it shows the text only.
- Screen 2 gets a `WEB:` line once the web UI is installed.
- Firewall (nftables table `inet piscout`): the web UI is blocked on eth0 unless allowed in Settings, and forwarding between Wi-Fi and Ethernet is always blocked. Ethernet access is remembered only for the same switch MAC, port and VLAN.
- Set the unit's clock from the browser when it isn't synced.
- Settings: **Restart PiScout service**, **Reboot** and **Power off** buttons. On reboot or power off the e-paper shows `REBOOTING...` or `POWERED OFF`, so the screen doesn't keep showing stale data. (The unit is always safe to unplug; nothing is saved to the card.)
- Saved Wi-Fi networks have separate **Join** and **Forget** buttons.

### Changed
- `piscout_av.py` only gains guarded hooks. If `piscout_survey.py` is missing or fails, the screens behave exactly as before. `piscout-av.service` is unchanged.
- The IGMP/PTP parser remembers each sender's MAC for the device list.

## 2026-12-01 – Screen 2: subnet, DHCP server, DNS server

### Added
- `MY IP:` shows the subnet prefix (`172.30.0.208/24`).
- New `DHCP:` line: the DHCP server that gave out the address (the lease's server identifier, read from NetworkManager). It helps spot a rogue DHCP server.
- `DNS:` moves up, under `DHCP:`, and shows the DNS server it tested (the first one that answered, or else the first one tried) before `PASS`/`FAIL`.
- The `Diag:` log line adds `DHCP=` and `DNS_OK=`, and `DNS=` is now the server.
- No new traffic: all three come from information the Pi already has.

## 2026-12-01 – Switch MAC moved to screen 1

### Changed
- Screen 1's switch IP line is labeled `SW IP:` (was `IP:`), so it isn't confused with the unit's own IP.
- The switch chassis MAC is now on screen 1 (`MAC:`, below `IP:`) instead of screen 2. It's read with the rest of the LLDP data, so it's there on the first draw. Screen 2 starts at `MY IP:`, leaving its top line free for the web UI's connection info.
- The `Data update` log line includes `MAC=`.
- README: e-paper holds its image unpowered, so unplugging keeps the last screen.

## 2026-12-01 – PTP priorities and follower count

### Added
- Screen 3 gets a `P1/P2: <p1>/<p2>  FOL: <n>` line: the PTPv2 leader's priority1/priority2 (from its Announce messages) and the number of devices following a PTP leader, counted from PTPv1/v2 multicast Delay_Req messages (`PTP_FOLLOWER_STALE_SECONDS`, 120 s).
- The log shows each new follower and the PTPv2 leader's priorities, and it logs again if the leader's domain or priorities change.

## 2026-12-01 – Screen 3: multicast health

### Added
- **Screen 3 – Multicast:** IGMP querier (IP and version), PTPv1 and PTPv2 clock leaders (IP, plus the domain for v2, and `+N` if several claim leader), and unrequested multicast per second (`OK`/`FLOOD`).
- The unit joins the PTP group 224.0.1.129 (one standard IGMP membership) so switches with IGMP snooping forward PTP to it.
- Kernel packet filters keep the cost low on the 100 Mbit hub port. Only IGMP and PTP packets reach Python, and flooding is measured with the kernel's per-socket packet counter without reading the packets.

### Changed
- Screens rotate 1 → 2 → 3, 20 s each.
- `piscout-av.service`: `RestrictAddressFamilies` adds `AF_PACKET`, which the multicast monitor needs. **Reinstall the service file when updating.**

## 2026-11-16 – Share-ready README

### Changed
- `GW:` shows `OK`/`FAIL` for the gateway ping, not `PASS`/`FAIL`.
- README: materials list with Waveshare SKUs and links, plus what else you need. The roadmap is now "Future ideas".
- README install reordered to match the first real build. A new step 2, **Get online**, sets the route metric, then checks internet and the clock *before* `apt`. That's the order the first build actually needed. Step 4 now checks that the lldpd file reads back correctly.
- README step 1 says explicitly to enter the Wi-Fi SSID, password and country in Imager. A Maintenance section was added (hobby project; forks welcome).

## 2026-11-03 – Boot splash, voice VLAN and gateway ping on screen

### Added
- Boot splash: **HAVE YOU TRIED TURNING IT OFF AND ON AGAIN?** It's word-wrapped in the largest bold font that fits and shown for 5 s (`SPLASH_TEXT`, `SPLASH_SECONDS`). Discovery runs in the background meanwhile.

### Changed
- Screen 1: the VLAN line now also shows the voice VLAN (`VLAN: 1  VOICE: N/A`).
- Screen 2: the `GW:` line now shows `PASS`/`FAIL` for the gateway ping.

## 2026-11-03 – Diagnostics test the LAN only

### Fixed
- Diagnostics now test the wired LAN (`eth0`) only, so Wi-Fi can't answer for it:
  - `GW:` comes from the DHCP lease on `eth0`, not the system's default route.
  - The WAN and gateway pings use `ping -I eth0`.
  - The DNS check sends one query for google.com to the LAN's own DHCP-assigned DNS server, out of `eth0`. Before, it used the system resolver, which could answer over Wi-Fi.
- README step 4b: Ethernet's route metric is set to 700, so the Pi's own `apt` and `git` traffic prefers Wi-Fi.

## 2026-11-03 – Neighbor detection without a switch name

### Fixed
- A neighbor now counts as found once a **port** is learned. Before, it also needed a switch name and a VLAN, so a switch that doesn't send a System Name TLV (seen on a Netgear M4250) showed `NO NEIGHBOR` even though its port, VLAN, IP and model were all received.
- `SW:` shows `N/A` when no system name is advertised. The MAC stays on the diagnostics screen's `SW MAC:` line.
- `SW MAC` on the diagnostics screen showed `N/A` for up to a minute after boot, because the first diagnostics run happened before the first LLDP packet arrived. Diagnostics now re-run as soon as the neighbor info changes. This also refreshes them right away when you move to another port.
- An M4250 with no system name set was seen briefly advertising its serial number as the name.

## 2026-11-03 – Rename, V4 display driver, no-flash screen changes

### Changed
- Renamed `raspberryfluke.py` → `piscout_av.py`, `raspberryfluke.service` → `piscout-av.service`, and the install path `/opt/raspberryfluke` → `/opt/piscout-av`. "Fluke" now appears only in the credits, which name the upstream project.
- Display driver is now `epd2in13_V4`, matching the 2.13" e-Paper HAT+ (V4) on the unit. The upstream code used `epd2in13_V3`.
- The panel stays awake between updates, and screen changes use partial refresh. Before this, every screen change put the panel to sleep, woke it and did a full refresh, which caused the black/white flash.
- A full refresh now happens on the first neighbor, after 45 partials (`PARTIAL_REFRESH_LIMIT`, about every 15 min), or if a partial refresh fails.
- The loading animation stops once `NO NEIGHBOR` is shown. Before, it kept redrawing over that screen.
- README: install steps for Lite, deploy-key access for a private repo, and an update workflow (push from PC, `git pull` on the Pi).

## 2026-11-03 – Recovered from device and published

The code was recovered from the reference unit's `/opt/raspberryfluke`. The edits were made on the device around April 2026 and had never been committed. The `raspberryfluke.py.bak` file found on the device was byte-identical to the upstream script, so it was not kept.

### Added
- **Switch model** on screen 1 (`MODEL:`), taken from the first word of the LLDP system description.
- **Diagnostics screen** (screen 2): switch MAC, the Pi's IP (or `NO DHCP`), default gateway, WAN ping (8.8.8.8) and DNS (google.com), each shown as PASS/FAIL.
- A background diagnostics thread that refreshes every 60 s (`DIAG_POLL_INTERVAL_SECONDS`).
- **Screen rotation** between switch info and diagnostics every 20 s (`SCREEN_ROTATION_INTERVAL_SECONDS`).
- An **animated loading screen** (`Loading` → `Loading...`) using partial refresh.
- `waveshare_epd/` driver files (`__init__.py`, `epdconfig.py`, `epd2in13_V3.py`) are now included in the repo. Upstream had you clone Waveshare's repo and copy them in.

### Changed
- `raspberryfluke.service`: `RestrictAddressFamilies` now allows `AF_INET AF_INET6`, which the diagnostics pings and DNS lookups need. This edit was made only to the installed copy at `/etc/systemd/system/` and was recovered from there.
- Screen 1 shows `MODEL:` instead of `VOICE:`. The voice VLAN is still collected and still triggers a redraw when it changes.
- The switch-info tuple grew from 5 to 6 fields to hold the model.
- Removed several long explanatory docstrings and comments from the parsing functions.

### Known issues
- Every screen change does a full `init()` and full refresh, which makes the panel flash black/white.
- The gateway ping result is collected but not displayed.
