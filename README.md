<p align="center"><img src="assets/piscout-1.jpeg" width="32%"> <img src="assets/piscout-2.jpeg" width="32%"> <img src="assets/piscout-3.jpeg" width="32%"></p>

# PiScout-AV

A pocket port identifier for AV/IT technicians. Plug it into a wall jack or switch port and the e-paper screen shows which switch and port you're on, the VLAN, and whether that network can reach the internet. Useful when trying to enumerate a network or troubleshoot an existing system.

It runs on a Raspberry Pi Zero 2 W with a Waveshare 2.13" e-paper display and is powered by PoE or a USB power bank.

> **Fork notice:** PiScout-AV is a modified version of **[RaspberryFluke](https://github.com/MKWB/RaspberryFluke)** by MKWB, which is MIT-licensed. The same author's newer project is **[PiScout](https://github.com/MKWB/PiScout)**. The original commit history is kept in this repo. See [Credits & licenses](#credits--licenses).

---

## Features

**Screen 1 – Switch info**, learned from LLDP or CDP:

| Line | Shows |
|---|---|
| `SW:` | Switch name. Shows `N/A` if the switch has no system name set. |
| `SW IP:` | Switch management IP |
| `MAC:` | Switch chassis MAC |
| `PORT:` | Switch port, shortened (`GigabitEthernet1/0/24` → `Gi1/0/24`) |
| `VLAN:` / `VOICE:` | Access (native) VLAN and voice VLAN (`N/A` if the switch doesn't advertise one) |
| `MODEL:` | Switch model, taken from the switch's system description |

**Screen 2 – Diagnostics**, refreshed every 60 s and immediately when the switch info changes:

| Line | Shows |
|---|---|
| `MY IP:` | The unit's address and subnet prefix on the wired port (e.g. `172.30.0.208/24`), or `NO DHCP` |
| `DHCP:` | The DHCP server that gave out that address. If it isn't the one you expect, look for a rogue DHCP server (a stray router, or a laptop sharing its connection). |
| `GW:` | The wired network's gateway, with `OK`/`FAIL` for a ping to it |
| `WAN:` | `PASS`/`FAIL`: ping to 8.8.8.8 |
| `DNS:` | The wired network's DNS server (from DHCP) and `PASS`/`FAIL` for resolving google.com with it. If there are several servers, it shows the first one that answered. |

**Screen 3 – Multicast**, for Dante, AES67 and other AV-over-IP networks:

| Line | Shows |
|---|---|
| `QUERIER:` | The IGMP querier's IP and IGMP version (e.g. `10.0.0.1 v2`), or `NONE`. Without a querier, IGMP snooping stops working and multicast audio/video drops out or floods. Queries usually repeat every 60–125 s, so allow about 2 minutes after plugging in. |
| `PTPv1:` | IP of the PTPv1 clock leader (Dante), or `NONE`. `+1` etc. means more than one device is claiming leader. |
| `PTPv2:` | IP and domain of the PTPv2 clock leader (AES67, Q-SYS Q-LAN, SMPTE 2110), or `NONE` |
| `P1/P2:` `FOL:` | Priority1/priority2 of that PTPv2 leader (lower wins the election; `--` if there's no v2 leader), and how many devices are following a PTP leader (v1 or v2). Followers are counted from their multicast delay requests, so devices in PTPv2 unicast/hybrid mode aren't counted. |
| `MCAST:` | Multicast arriving that the unit never asked for, in packets per second. `OK` below 50/s, `FLOOD` above. Flooding usually means IGMP snooping is off on that VLAN or isn't working. |

**Everything on the screen describes the wired port.** Even when the unit is also on Wi-Fi, the checks are forced out of `eth0`, so Wi-Fi can never make a dead port look healthy.

**Behavior:**
- Boot splash screen for 5 s. Then an animated `Loading...` screen while it waits for the switch. It shows `NO NEIGHBOR` if nothing is heard within 3 minutes.
- Cycles through the three screens, 20 s each. Screen changes don't flash; a full refresh happens about every 15 minutes to clear ghosting.
- **To keep what's on screen, just unplug it.** E-paper holds its image with no power, so the last screen stays readable for your notes or a photo. Wait until a screen change has finished before you pull the cable.
- **Listen-only:** it never sends LLDP/CDP. The only traffic it creates is normal DHCP, ping and DNS, plus one standard IGMP join for the PTP group (224.0.1.129), the same join every Dante device sends. The join is needed so a switch with IGMP snooping forwards PTP to the unit.
- Starts at boot as a hardened systemd service.

---

## Materials

| Qty | Part | Source / SKU | Notes |
|---|---|---|---|
| 1 | Raspberry Pi Zero 2 W **with 40-pin header** | Any Raspberry Pi reseller | The display plugs into the GPIO header. Buy a version with the header already soldered on, or solder a 2×20 male header yourself. |
| 1 | Waveshare **2.13" e-Paper HAT+** (250×122) | [Waveshare SKU 27467](https://www.waveshare.com/2.13inch-e-paper-hat-plus.htm) | Uses the V4 driver; the version sticker is on the back. |
| 1 | Waveshare **PoE Ethernet / USB HUB BOX** | [Waveshare SKU 20895](https://www.waveshare.com/product/raspberry-pi/boards-kits/raspberry-pi-zero-2-w-cat/poe-eth-usb-hub-box.htm) | ABS case plus a hub board that connects to the Pi by pogo pins. Adds 802.3af PoE, Ethernet and 3× USB. Pi not included. The stock lid doesn't fit over the display. |
| 1 | microSD card, 8 GB or larger | Any | |

**You'll also need:**
- A PC with [Raspberry Pi Imager](https://www.raspberrypi.com/software/) and a microSD card reader.
- An **802.3af PoE** switch port or PoE injector. For bench use, a USB power supply into the Pi works instead.
- A 2.4 GHz Wi-Fi network or phone hotspot with internet access during setup.



---

## Install

You need **Raspberry Pi OS Lite (64-bit)**, based on Debian 13 "trixie", and internet access on the Pi during setup.

### 1. Flash the card

In **Raspberry Pi Imager**, choose *Raspberry Pi Zero 2 W* → *Raspberry Pi OS Lite (64-bit)*, then open the customisation settings and set:
- **Hostname:** `piscout-av`
- **Username and password**
- **Enable SSH**
- **Wi-Fi: enter your network name (SSID), its password, and your Wi-Fi country.** Don't skip this. The Pi downloads packages and code during setup, and Wi-Fi is how it gets online. It's also handy later for managing the unit while the wired port is in use.

> The Pi Zero 2 W is **2.4 GHz only**. If you use a phone hotspot, set it to 2.4 GHz. On an iPhone, turn on *Maximize Compatibility*.

Boot the Pi and connect:

```bash
ssh <user>@piscout-av.local
```

If `.local` doesn't resolve, use the Pi's IP address. Forgot Wi-Fi? See [Troubleshooting](#troubleshooting).

### 2. Get online

If the wired port is plugged into a network without internet, the Pi tries to reach the internet through it and fails, even with Wi-Fi connected. This tells the Pi to prefer Wi-Fi for its own traffic (updates, downloads). The on-screen checks only test the wired port.

```bash
sudo nmcli connection modify "$(nmcli -g GENERAL.CONNECTION device show eth0)" ipv4.route-metric 700 ipv6.route-metric 700
```

```bash
sudo reboot
```

Reconnect, then check the Pi can reach the internet and that its clock is correct:

```bash
ping -c 2 deb.debian.org; timedatectl | grep -E 'Local|synchronized'
```

- If the ping fails, Wi-Fi isn't connected. See [Troubleshooting](#troubleshooting).
- If the date is wrong, fix the clock now (see [Troubleshooting](#troubleshooting)). Otherwise `apt` fails with `Not live until ...`.

### 3. Install packages

```bash
sudo apt update && sudo apt full-upgrade -y
```

```bash
sudo apt install -y git lldpd python3 python3-pil python3-spidev python3-gpiozero python3-lgpio fonts-dejavu-core
```

### 4. Configure the display and lldpd

Enable SPI, which the display needs:

```bash
sudo raspi-config nonint do_spi 0
```

Make lldpd listen-only (`-r`) and accept CDP (`-c`):

```bash
echo 'DAEMON_ARGS="-r -c"' | sudo tee /etc/default/lldpd
```

Check the file reads back as exactly `DAEMON_ARGS="-r -c"`. Without it, the unit transmits LLDP on the network and ignores CDP.

```bash
cat /etc/default/lldpd
```

```bash
sudo reboot
```

### 5. Install PiScout-AV

```bash
sudo mkdir -p /opt/piscout-av && sudo chown $USER: /opt/piscout-av
```

```bash
git clone https://github.com/WonderWerks/PiScout-AV.git /opt/piscout-av
```

```bash
sudo cp /opt/piscout-av/piscout-av.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now piscout-av.service
```

### 6. Check it's running

Plug the wired port into a switch, then watch the log:

```bash
journalctl -u piscout-av.service -f
```

Within about 30 s you should see a `Data update: SW=... PORT=... VLAN=...` line, and the screen switches to the switch info. Press `Ctrl+C` to stop watching; the service keeps running.

---

## Updating

```bash
git -C /opt/piscout-av pull && sudo systemctl restart piscout-av.service
```

If `piscout-av.service` changed in the update, reinstall it first:

```bash
sudo cp /opt/piscout-av/piscout-av.service /etc/systemd/system/ && sudo systemctl daemon-reload
```

---

## Configuration

The settings are at the top of `piscout_av.py`. Restart the service after changing them.

| Setting | Default | Purpose |
|---|---|---|
| `IFACE` | `eth0` | Wired port to test |
| `NO_NEIGHBOR_TIMEOUT_SECONDS` | `180` | Wait before showing `NO NEIGHBOR` |
| `SCREEN_ROTATION_INTERVAL_SECONDS` | `20` | Time on each screen |
| `SPLASH_TEXT`, `SPLASH_SECONDS` | see file, `5` | Boot splash message and how long it shows |
| `DIAG_POLL_INTERVAL_SECONDS` | `60` | How often the diagnostics re-run |
| `MCAST_FLOOD_PPS` | `50` | Unrequested multicast packets/s above which screen 3 shows `FLOOD` |
| `PTP_STALE_SECONDS`, `QUERIER_STALE_SECONDS` | `15`, `300` | How long a PTP leader or querier stays on screen after it was last heard |
| `PTP_FOLLOWER_STALE_SECONDS` | `120` | How long a PTP follower stays in the `FOL:` count after it was last heard |
| `PARTIAL_REFRESH_LIMIT` | `45` | Screen changes between full (flashing) refreshes |

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| Stuck on `Loading...` / `NO NEIGHBOR` | Run `sudo lldpctl`. If it shows nothing, the switch isn't sending LLDP/CDP on that port. If it shows a neighbor, check that `/etc/default/lldpd` contains `DAEMON_ARGS="-r -c"` (step 4). |
| `SW: N/A` but other lines are filled | The switch has no system name set. Name it in the switch's settings. |
| `IP: N/A` on screen 1 | The switch doesn't advertise a management address. |
| `MY IP: NO DHCP` | No DHCP on this port or VLAN, or a bad cable or port. |
| `WAN: FAIL` but `DNS: PASS` | Ping is blocked upstream. |
| `DHCP: N/A` with an IP shown | The address wasn't given out by DHCP (set statically), so there's no DHCP server to show. |
| Screen 3 stuck on `starting...` / `ERROR` | The installed service file is older than the code. Reinstall it (see [Updating](#updating)) and restart. |
| `MCAST: OK` but snooping is known to be off | There's no multicast traffic to flood yet. The check can only see flooding while something on that VLAN is sending multicast. |
| Blank screen | Run `journalctl -u piscout-av.service -n 50`. Check that SPI is on (`ls /dev/spidev0.0`). |
| `apt` / `git pull` fail with Wi-Fi connected | Run the route-metric command in step 2, then reboot. |
| `ssh` says `REMOTE HOST IDENTIFICATION HAS CHANGED` after reflashing | Expected: the new install has a new host key. Run `ssh-keygen -R <host-or-IP>` on your PC, then connect again. |
| Wi-Fi didn't reconnect after a reboot | Phone hotspots often sleep. Wake the hotspot, then run `sudo nmcli connection up "<your-SSID>"`. |

**Add Wi-Fi after flashing.** Change `US` to your country code. The last command asks for the Wi-Fi password.

```bash
sudo raspi-config nonint do_wifi_country US
```

```bash
sudo rfkill unblock wifi; sudo nmcli radio wifi on
```

```bash
sudo nmcli --ask device wifi connect "<your-SSID>"
```

**Fix the clock** (`apt` says `Not live until ...`). The Pi has no clock battery. If it can't reach a time server, set the time from a web server instead:

```bash
sudo date -s "$(curl -sI http://deb.debian.org | grep -i '^date:' | cut -d' ' -f2-)"
```

---

## Project layout

```text
piscout_av.py         main script: LLDP/CDP polling, diagnostics, display
piscout-av.service    systemd unit
waveshare_epd/        Waveshare driver files for the 2.13" HAT+ (V4)
Images/               build photos from the original RaspberryFluke project
CHANGELOG.md          changes relative to upstream RaspberryFluke
```

---

## Future ideas

Not planned on a schedule:
- 3D-printed lid for the PoE-ETH-USB-HUB-BOX that adapts to the display
- Web UI over Wi-Fi and Ethernet: full neighbor details, Pi health, Save-to-log and Reset buttons
- Wi-Fi hotspot fallback when no known Wi-Fi is in range, with an off switch
- Passive listeners: STP root bridge, mDNS/Dante device names, SAP/AES67 streams, link speed

---

## Maintenance

This is a hobby project, maintained in spare time and provided as-is. Issues and pull requests are welcome but may take a while to get a reply. **Forking is encouraged:** if you want to take it in your own direction, go for it.

---

## Credits & licenses

- **RaspberryFluke**, © MKWB (𝕄ᶜᏦ𝘦ɴɴ𝒶), MIT License. This is the original project the fork is based on: <https://github.com/MKWB/RaspberryFluke>
- **PiScout** by the same author is its successor: <https://github.com/MKWB/PiScout>
- **Waveshare e-Paper drivers** (`waveshare_epd/`), © Waveshare, MIT-style license in each file header: <https://github.com/waveshare/e-Paper>
- PiScout-AV modifications © 2026 WonderWerks, released under the same MIT License. See [LICENSE](LICENSE).
