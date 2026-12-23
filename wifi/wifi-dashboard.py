#!/usr/bin/env python3
"""Lokalny panel Wi-Fi dla Raspberry Pi.

Zbiera informacje o wszystkich interfejsach Wi-Fi (iw, ip, nmcli, udevadm,
ethtool, ping, rfkill) i serwuje je jako przejrzystą stronę WWW z panelami,
zakładkami, wykresami sygnału i skanerem pobliskich sieci.

Uruchomienie:
    ./wifi-dashboard.py            # nasłuch na http://127.0.0.1:8080
    ./wifi-dashboard.py --port 9000

Panel jest dostępny tylko lokalnie (127.0.0.1): z samego Pi lub przez tunel SSH:
    ssh -L 8080:127.0.0.1:8080 borys@<ip-pi>
"""

import argparse
import json
import os
import re
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
import subprocess

import airodump
import history
import recorder
from airodump import MONITOR_IFACE, MONITOR_SH

PING_TARGET = "1.1.1.1"
_STATIC = {}  # cache rzeczy, które się nie zmieniają (pasma, firmware)
ROUTER_DIR = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "router"))
IW = "/usr/sbin/iw" if os.path.exists("/usr/sbin/iw") else "iw"
LEASES = "/var/lib/misc/dnsmasq.leases"
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
STATIC_TYPES = {".js": "text/javascript", ".css": "text/css"}
LOG_FILES = {
    "hostapd": os.path.join(ROUTER_DIR, "logs", "hostapd.log"),
    "dnsmasq": os.path.join(ROUTER_DIR, "logs", "dnsmasq.log"),
    "panel-start": os.path.join(ROUTER_DIR, "logs", "panel-start.log"),
    "recorder": os.path.join(history.DATA_DIR, "recorder.log"),
    "hotspot-check": os.path.join(ROUTER_DIR, "logs", "hotspot-check.log"),
}


def run(*cmd, timeout=10):
    """Uruchamia polecenie i zwraca stdout (pusty string przy błędzie)."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def run_full(*cmd, timeout=40):
    """Jak run(), ale zwraca (kod, stdout, stderr) — do akcji sterujących."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)


def have(cmd):
    return bool(run("sh", "-c", f"command -v {cmd}"))


def fmt_bytes(n):
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return (f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}")
        n /= 1024


def read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def first(pattern, text, default="-"):
    m = re.search(pattern, text)
    return m.group(1).strip() if m else default


def wifi_interfaces():
    names = set(re.findall(r"Interface\s+(\S+)", run("iw", "dev")))
    if not names:
        names = set(re.findall(r"^\s*(\w+):", read("/proc/net/wireless")))
    return sorted(names)


def phy_of(iface):
    link = run("readlink", "-f", f"/sys/class/net/{iface}/phy80211").strip()
    return link.rsplit("/", 1)[-1] if link else ""


def device_info(iface):
    props = run("udevadm", "info", "-q", "property", "-p", f"/sys/class/net/{iface}")
    p = dict(line.split("=", 1) for line in props.splitlines() if "=" in line)
    vendor = p.get("ID_VENDOR_FROM_DATABASE") or p.get("ID_VENDOR", "")
    model = p.get("ID_MODEL_FROM_DATABASE") or p.get("ID_MODEL", "")
    name = " ".join(x for x in (vendor, model) if x).strip()
    if not name:
        link = run("readlink", "-f", f"/sys/class/net/{iface}/device")
        name = "Wbudowana karta Raspberry Pi" if "/mmc_host/" in link else "nieznana karta"
    dpath = run("readlink", "-f", f"/sys/class/net/{iface}/device/driver").strip()
    driver = dpath.rsplit("/", 1)[-1] if dpath else "-"
    return name, driver


def static_info(iface, phy):
    """Dane, które się nie zmieniają: pasma, firmware (z cache)."""
    if iface in _STATIC:
        return _STATIC[iface]

    bands = []
    if phy:
        info = run("iw", "phy", phy, "info")
        if "2412 MHz" in info or "2412.0 MHz" in info:
            bands.append("2.4 GHz")
        if "5180 MHz" in info or "5180.0 MHz" in info:
            bands.append("5 GHz")
        if "5955 MHz" in info or "5955.0 MHz" in info:
            bands.append("6 GHz")

    firmware = "-"
    if have("ethtool"):
        firmware = first(r"firmware-version:\s*(.+)", run("ethtool", "-i", iface))

    data = {"bands": ", ".join(bands) or "-", "firmware": firmware}
    _STATIC[iface] = data
    return data


def rfkill_state(phy):
    """Czy karta jest zablokowana programowo/sprzętowo."""
    for entry in run("ls", "/sys/class/rfkill").split():
        base = f"/sys/class/rfkill/{entry}"
        if read(f"{base}/name") == phy:
            return read(f"{base}/soft") == "1", read(f"{base}/hard") == "1"
    return False, False


def dns_servers(iface):
    if not have("nmcli"):
        return []
    out = run("nmcli", "dev", "show", iface)
    return re.findall(r"IP4\.DNS\[\d+\]:\s*(\S+)", out)


def stations(iface):
    """Klienci podłączeni do interfejsu w trybie AP (hotspot)."""
    out = run("iw", "dev", iface, "station", "dump")
    result = []
    mac = None
    cur = {}
    for line in out.splitlines():
        m = re.match(r"Station\s+(\S+)", line)
        if m:
            if mac:
                result.append({"mac": mac, **cur})
            mac, cur = m.group(1), {}
        elif "signal:" in line:
            cur["signal"] = first(r"signal:\s*(-?\d+)", line, "-")
        elif "inactive time:" in line:
            cur["inactive"] = first(r"inactive time:\s*(\d+)", line, "-")
    if mac:
        result.append({"mac": mac, **cur})
    return result


def ping_through(iface):
    """Sprawdza dostęp do internetu przez dany interfejs."""
    out = run("ping", "-I", iface, "-c", "1", "-W", "1", PING_TARGET, timeout=3)
    ms = first(r"time=([\d.]+)\s*ms", out, "")
    return {"ok": bool(ms), "ms": ms}


def interface_data(iface):
    link = run("iw", iface, "link")
    dev = run("iw", "dev", iface, "info")
    ip_a = run("ip", "a", "show", iface)
    name, driver = device_info(iface)
    phy = phy_of(iface)
    stat = static_info(iface, phy)
    soft, hard = rfkill_state(phy)

    signal = first(r"signal:\s*(-?\d+)", link, "")
    try:
        signal_val = int(signal)
    except ValueError:
        signal_val = None

    tx_line = first(r"tx bitrate:\s*(.+)", link, "")
    rx_line = first(r"rx bitrate:\s*(.+)", link, "")
    width = first(r"(\d+)MHz", tx_line, "")
    itype = first(r"type\s+(\S+)", dev)
    gateway = first(rf"default via (\S+).*dev {re.escape(iface)}", run("ip", "route"))

    return {
        "kind": "wifi",
        "iface": iface,
        "card": name,
        "driver": driver,
        "phy": phy,
        "ssid": first(r"SSID:\s*(.+)", link),
        "bssid": first(r"Connected to (\S+)", link, "nie podłączono"),
        "freq": first(r"freq:\s*(\d+)", link),
        "channel": first(r"channel\s+(\d+)", dev),
        "signal": signal,
        "signal_val": signal_val,
        "tx_bitrate": first(r"([\d.]+\s*MBit/s)", tx_line, "-"),
        "rx_bitrate": first(r"([\d.]+\s*MBit/s)", rx_line, "-"),
        "width": width + " MHz" if width else "-",
        "txpower": first(r"txpower\s+([\d.]+)", dev, "-"),
        "type": itype,
        "state": first(r"state\s+(\S+)", ip_a, "nieznany"),
        "mac": first(r"ether\s+(\S+)", ip_a),
        "inet": first(r"inet\s+(\S+)", ip_a),
        "gateway": gateway,
        "dns": dns_servers(iface),
        "bands": stat["bands"],
        "firmware": stat["firmware"],
        "rfkill_soft": soft,
        "rfkill_hard": hard,
        "rx_bytes": int(read(f"/sys/class/net/{iface}/statistics/rx_bytes") or 0),
        "tx_bytes": int(read(f"/sys/class/net/{iface}/statistics/tx_bytes") or 0),
        "rx": first(r"RX:\s*(.+)", link, "0"),
        "tx": first(r"TX:\s*(.+)", link, "0"),
        "stations": stations(iface) if itype == "AP" else [],
    }


def eth_interfaces():
    """Przewodowe interfejsy (ethernet), bez wirtualnych i Wi-Fi."""
    out = []
    try:
        names = sorted(os.listdir("/sys/class/net"))
    except OSError:
        return out
    for name in names:
        base = f"/sys/class/net/{name}"
        if name == "lo":
            continue
        if os.path.isdir(f"{base}/wireless"):
            continue
        if not os.path.exists(f"{base}/device"):  # pomiń wirtualne (bridge, docker…)
            continue
        if read(f"{base}/type") != "1":  # 1 = ethernet
            continue
        out.append(name)
    return out


def eth_data(iface):
    ip_a = run("ip", "a", "show", iface)
    name, driver = device_info(iface)
    base = f"/sys/class/net/{iface}"
    operstate = read(f"{base}/operstate") or "unknown"
    carrier = read(f"{base}/carrier") == "1"
    speed = read(f"{base}/speed")
    if not speed and have("ethtool"):
        speed = first(r"Speed:\s*(\d+)", run("ethtool", iface), "")
    speed_txt = f"{speed} Mb/s" if speed and speed not in ("-1", "") else "-"
    gateway = first(rf"default via (\S+).*dev {re.escape(iface)}", run("ip", "route"))
    rx = int(read(f"{base}/statistics/rx_bytes") or 0)
    tx = int(read(f"{base}/statistics/tx_bytes") or 0)
    return {
        "kind": "eth",
        "iface": iface,
        "card": name,
        "driver": driver,
        "state": operstate.upper() if carrier else "DOWN",
        "link": "podłączony kabel" if carrier else "brak kabla",
        "speed": speed_txt,
        "mac": first(r"ether\s+(\S+)", ip_a),
        "inet": first(r"inet\s+(\S+)", ip_a),
        "gateway": gateway,
        "dns": dns_servers(iface),
        "rx_bytes": rx,
        "tx_bytes": tx,
        "rx": fmt_bytes(rx),
        "tx": fmt_bytes(tx),
    }


# ---- akcje sterujące (zmieniają stan sieci) ----

def _nm_ok(rc, out, err, done):
    msg = (err or out or "").splitlines()
    return {"ok": rc == 0, "message": done if rc == 0 else (msg[0] if msg else "błąd")}


def find_saved_profile(ssid, iface):
    """UUID najlepszego zapisanego profilu dla SSID (wśród wszystkich kart).
    Preferuje profil przypięty do tej karty, potem nieprzypięty do żadnej."""
    best = None  # (priorytet, uuid)
    out = run("nmcli", "--escape", "no", "-t", "-f", "UUID,TYPE", "connection", "show")
    for line in out.splitlines():
        uuid, _, kind = line.partition(":")
        if kind not in ("wifi", "802-11-wireless"):
            continue
        if run("nmcli", "--escape", "no", "-g", "802-11-wireless.ssid",
               "connection", "show", "uuid", uuid).strip() != ssid:
            continue
        ifn = run("nmcli", "--escape", "no", "-g", "connection.interface-name",
                  "connection", "show", "uuid", uuid).strip()
        prio = 2 if ifn == iface else (1 if ifn in ("", "--") else 0)
        if best is None or prio > best[0]:
            best = (prio, uuid)
    return best[1] if best else ""


def act_connect(iface, ssid, password):
    if not have("nmcli"):
        return {"ok": False, "message": "nmcli niedostępne"}

    uuid = find_saved_profile(ssid, iface)
    if uuid:
        # Sieć znana: zawsze używamy jej jedynego profilu. „dev wifi connect”
        # potrafi w tej sytuacji założyć duplikat („nazwa 1”, „nazwa 2”...).
        con = ("connection", "modify", "uuid", uuid)
        changes = ["connection.interface-name", ""]
        old_psk = ""
        if password:
            old_psk = run("nmcli", "--escape", "no", "--show-secrets",
                          "-g", "802-11-wireless-security.psk",
                          "connection", "show", "uuid", uuid).rstrip("\n")
            changes += ["802-11-wireless-security.key-mgmt",
                        run("nmcli", "-g", "802-11-wireless-security.key-mgmt",
                            "connection", "show", "uuid", uuid).strip() or "wpa-psk",
                        "802-11-wireless-security.psk", password]
        rc, out, err = run_full("nmcli", *con, *changes)
        if rc == 0:
            rc, out, err = run_full("nmcli", "--wait", "25",
                                    "con", "up", "uuid", uuid, "ifname", iface)
            if rc != 0 and old_psk:
                # Nowe hasło nie zadziałało: nie psuj zapisanego
                run_full("nmcli", *con, "802-11-wireless-security.psk", old_psk)
                return {"ok": False, "need_password": True,
                        "message": f"Nie udało się połączyć {iface} z „{ssid}” — sprawdź "
                                   "hasło. Poprzednio zapisane zostało zachowane."}
    else:
        cmd = ["nmcli", "dev", "wifi", "connect", ssid, "ifname", iface]
        if password:
            cmd += ["password", password]
        rc, out, err = run_full(*cmd)
        if rc == 0:
            # nmcli przypina nowy profil do karty; odepnij, by mogła go użyć każda
            uuid = find_saved_profile(ssid, iface)
            if uuid:
                run_full("nmcli", "connection", "modify", "uuid", uuid,
                         "connection.interface-name", "")

    res = _nm_ok(rc, out, err, f"Połączono {iface} z „{ssid}”.")
    if not res["ok"] and re.search(r"secret|key-mgmt|802-11-wireless-security|password",
                                   err or "", re.I):
        res["message"] = ("Ta sieć wymaga hasła, a nie mam poprawnego — "
                          "wpisz je w polu i kliknij „Połącz” ponownie.")
        res["need_password"] = True
    return res


def act_disconnect(iface):
    if not have("nmcli"):
        return {"ok": False, "message": "nmcli niedostępne"}
    rc, out, err = run_full("nmcli", "dev", "disconnect", iface)
    return _nm_ok(rc, out, err, f"Rozłączono {iface}.")


def act_connect_saved(ssid):
    if not have("nmcli"):
        return {"ok": False, "message": "nmcli niedostępne"}
    rc, out, err = run_full("nmcli", "con", "up", "id", ssid)
    return _nm_ok(rc, out, err, f"Włączono profil „{ssid}”.")


def act_forget(ssid):
    if not have("nmcli"):
        return {"ok": False, "message": "nmcli niedostępne"}
    uuids = []
    out = run("nmcli", "--escape", "no", "-t", "-f", "UUID,TYPE", "connection", "show")
    for line in out.splitlines():
        uuid, _, kind = line.partition(":")
        if kind not in ("wifi", "802-11-wireless"):
            continue
        name = run("nmcli", "--escape", "no", "-g", "802-11-wireless.ssid",
                   "connection", "show", "uuid", uuid).strip()
        if name == ssid:
            uuids.append(uuid)
    if not uuids:
        return {"ok": False, "message": f"Nie znaleziono profilu „{ssid}”."}
    rc, out, err = run_full("nmcli", "con", "delete", *uuids)
    return _nm_ok(rc, out, err, f"Usunięto profil „{ssid}”.")


def saved_networks():
    if not have("nmcli"):
        return []

    def nm(*args, secret=False):
        extra = ["--show-secrets"] if secret else []
        return run("nmcli", "--escape", "no", *extra, *args).rstrip("\n")

    def field(uuid, name, secret=False):
        return nm("-g", name, "connection", "show", "uuid", uuid, secret=secret)

    nets = {}
    for line in nm("-t", "-f", "UUID,TYPE", "connection", "show").splitlines():
        uuid, _, kind = line.partition(":")
        if kind not in ("wifi", "802-11-wireless"):
            continue
        ssid = field(uuid, "802-11-wireless.ssid")
        if not ssid:
            continue
        net = nets.setdefault(ssid, {"devices": set(), "passwords": set(), "notes": set()})
        devices = field(uuid, "GENERAL.DEVICES")
        net["devices"].update(
            d.strip() for d in devices.split(",") if d.strip() and d.strip() != "--"
        )
        psk = field(uuid, "802-11-wireless-security.psk", secret=True)
        if psk and psk not in ("--", "<hidden>"):
            net["passwords"].add(psk)
        else:
            sec = field(uuid, "802-11-wireless-security.key-mgmt")
            if sec in ("", "--", "owe"):
                net["notes"].add("brak hasła Wi-Fi")
            elif sec in ("wpa-psk", "sae"):
                net["notes"].add("niedostępne; uruchom panel przez sudo")
            else:
                net["notes"].add("inny typ zabezpieczeń: " + sec)

    out = []
    for ssid, net in sorted(nets.items()):
        passwords = sorted(net["passwords"])
        out.append({
            "ssid": ssid,
            "devices": sorted(net["devices"]),
            "passwords": passwords,
            "note": "; ".join(sorted(net["notes"])) if not passwords else "",
        })
    return out


# ---- router / hotspot ----

def router_clients(iface):
    """Łączy dzierżawy DHCP (dnsmasq) z sygnałem z station dump."""
    leases = {}
    for line in read(LEASES).splitlines():
        p = line.split()
        if len(p) >= 4:
            leases[p[1].lower()] = {"ip": p[2], "host": "" if p[3] == "*" else p[3]}
    sig = {}
    mac = None
    for line in run(IW, "dev", iface, "station", "dump").splitlines():
        m = re.match(r"Station\s+(\S+)", line)
        if m:
            mac = m.group(1).lower()
        elif mac and re.search(r"signal:\s*-?\d", line) and "avg" not in line:
            sig[mac] = first(r"signal:\s*(-?\d+)", line, "-")
    out = []
    for mac in sorted(set(leases) | set(sig)):
        info = leases.get(mac, {})
        out.append({"mac": mac, "ip": info.get("ip", "-"),
                    "host": info.get("host") or "-", "signal": sig.get(mac, "-")})
    return out


def router_status():
    hconf = {}
    try:
        with open(os.path.join(ROUTER_DIR, "hostapd.conf")) as f:
            for line in f:
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    k, _, v = line.partition("=")
                    hconf[k.strip()] = v.strip()
    except OSError:
        pass
    iface = hconf.get("interface", "wlan0")
    running = bool(run("pgrep", "-x", "hostapd"))
    ap_ip = first(r"listen-address=(\S+)", read(os.path.join(ROUTER_DIR, "dnsmasq.conf")), "")
    return {
        "running": running,
        "dnsmasq": bool(run("pgrep", "-x", "dnsmasq")),
        "iface": iface,
        "ssid": hconf.get("ssid", "-"),
        "channel": hconf.get("channel", "-"),
        "passphrase": hconf.get("wpa_passphrase", "-"),
        "ap_ip": ap_ip or "-",
        "clients": router_clients(iface) if running else [],
    }


def act_router(action):
    # start i reset kończą się uruchomieniem hostapd na pierwszym planie,
    # więc puszczamy je w tle (odłączone od panelu).
    if action in ("start", "reset"):
        script = "start-router.sh" if action == "start" else "reset-router.sh"
        logp = os.path.join(ROUTER_DIR, "logs", "panel-start.log")
        try:
            os.makedirs(os.path.dirname(logp), exist_ok=True)
            logf = open(logp, "a")
            subprocess.Popen(["sudo", os.path.join(ROUTER_DIR, script)],
                             stdout=logf, stderr=logf, stdin=subprocess.DEVNULL,
                             start_new_session=True)
        except OSError as e:
            return {"ok": False, "message": str(e)}
        word = "Uruchamianie" if action == "start" else "Resetowanie"
        return {"ok": True, "message": f"{word} hotspota… (odśwież za chwilę)"}
    if action == "stop":
        rc, out, err = run_full("sudo", os.path.join(ROUTER_DIR, "stop-router.sh"), timeout=60)
        return _nm_ok(rc, out, err, "Router zatrzymany; wlan0 wraca do NetworkManagera.")
    return {"ok": False, "message": "nieznana akcja"}


def read_log(name, lines=400):
    path = LOG_FILES.get(name)
    if not path:
        return {"name": name, "exists": False, "text": ""}
    if not os.path.exists(path):
        return {"name": name, "exists": False, "text": ""}
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 256 * 1024))  # ostatnie ~256 KB wystarczą
            data = f.read().decode("utf-8", "replace")
    except PermissionError:
        # Log roota (np. dnsmasq jako nobody:root) — czytamy przez sudo.
        data = run("sudo", "tail", "-c", "262144", path)
    except OSError as e:
        return {"name": name, "exists": True, "text": f"(błąd odczytu: {e})"}
    tail = "\n".join(data.splitlines()[-lines:])
    return {"name": name, "exists": True, "text": tail}


def act_drop(iface, mac):
    if not re.match(r"^([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$", mac or ""):
        return {"ok": False, "message": "nieprawidłowy adres MAC"}
    rc, out, err = run_full("sudo", IW, "dev", iface, "station", "del", mac)
    return _nm_ok(rc, out, err, f"Wyrzucono klienta {mac}.")


# ---- tryb monitor (monitor.sh + airodump-ng w tle) ----

CAPTURE = airodump.Capture()
CAPTURE_LOCK = threading.RLock()  # panel obsługuje żądania w wielu wątkach
MONITOR_BANDS = {"abg": "wszystkie pasma", "bg": "2,4 GHz", "a": "5 GHz"}


def capture_stop():
    with CAPTURE_LOCK:
        CAPTURE.stop()


def capture_start(band, channel):
    if channel:
        if not re.fullmatch(r"[0-9]{1,3}", channel):
            return {"ok": False, "message": "nieprawidłowy kanał"}
        opts, label = ["-c", channel], f"kanał {channel}"
    elif band in MONITOR_BANDS:
        opts, label = ["--band", band], MONITOR_BANDS[band]
    else:
        return {"ok": False, "message": "nieznane pasmo"}
    with CAPTURE_LOCK:
        if recorder.read_state():
            return {"ok": False, "message": "Trwa zapis — najpierw go zakończ."}
        error = CAPTURE.start(opts, label)
    return {"ok": not error, "message": error or f"Nasłuch: {label}."}


def monitor_status():
    mode = airodump.iface_mode()
    rec = recorder.read_state()
    with CAPTURE_LOCK:
        directory = rec["dir"] if rec else CAPTURE.dir if CAPTURE.running() else ""
        label = rec["filter"] if rec else CAPTURE.label
        aps, clients = airodump.read_capture(directory) if directory else ([], [])
    for x in (*aps, *clients):
        x["vendor"], x["random"] = history.vendor(x["mac"])
    return {"iface": MONITOR_IFACE, "mode": mode, "on": mode == "monitor",
            "listening": bool(directory), "filter": label, "aps": aps, "clients": clients,
            # plik stanu bez żywego procesu = zapis przerwany (np. restart Pi)
            "broken": rec is None and os.path.exists(recorder.STATE_FILE),
            "rec": rec and {k: rec[k] for k in ("started", "updated", "error")}}


def recorder_stop():
    """Kończy zapis; zwraca False, gdy proces nie chce się zamknąć."""
    state = recorder.read_state()
    if state:
        os.kill(state["pid"], signal.SIGTERM)
        for _ in range(60):
            if not airodump.cmdline(state["pid"]):
                return True
            time.sleep(0.25)
        return False
    if os.path.exists(recorder.STATE_FILE):
        os.unlink(recorder.STATE_FILE)  # ślad po przerwanym zapisie
    return True


def recorder_start():
    with CAPTURE_LOCK:
        if recorder.read_state():
            return {"ok": True, "message": "Zapis już trwa."}
        CAPTURE.stop()
        if airodump.iface_mode() != "monitor":
            res = run_monitor_sh("start")
            if not res["ok"]:
                return res
        log_path = LOG_FILES["recorder"]
        with open(log_path, "w") as log:
            proc = subprocess.Popen(
                [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "recorder.py")],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        for _ in range(24):
            time.sleep(0.25)
            if proc.poll() is not None:
                return {"ok": False, "message": read(log_path) or "Zapis nie wystartował."}
            state = recorder.read_state()
            if state and (state["error"] or state["dir"]):
                return {"ok": not state["error"], "message": state["error"] or "Zapis włączony."}
    return {"ok": True, "message": "Zapis się uruchamia…"}


def run_monitor_sh(action):
    rc, out, err = run_full(MONITOR_SH, action, timeout=60)
    done = (f"{MONITOR_IFACE}: tryb monitor włączony." if action == "start"
            else f"{MONITOR_IFACE}: przywrócono zwykły tryb.")
    # monitor.sh wypisuje właściwy błąd na końcu, po komunikatach ip/iw
    return _nm_ok(rc, "", (err or out).splitlines()[-1] if err or out else "", done)


def act_monitor(body):
    action = body.get("action", "")
    if action == "listen":
        return capture_start(str(body.get("band") or ""), str(body.get("channel") or ""))
    if action == "unlisten":
        capture_stop()
        return {"ok": True, "message": "Nasłuch zatrzymany."}
    if action == "record":
        return recorder_start()
    if action == "unrecord":
        ok = recorder_stop()
        return {"ok": ok, "message": "Zapis zakończony." if ok else "Zapis nie chce się zakończyć."}
    if action in ("start", "stop"):
        with CAPTURE_LOCK:
            CAPTURE.stop()
            if action == "stop" and not recorder_stop():
                return {"ok": False, "message": "Zapis nie chce się zakończyć."}
            return run_monitor_sh(action)
    return {"ok": False, "message": "nieznana akcja"}


# ---- historia urządzeń ----

def history_since(query, now):
    days = (query.get("days") or ["7"])[0]
    return now - int(days) * 86400 if re.fullmatch(r"[1-9][0-9]{0,3}", days) else 0


def act_history(body):
    action, mac = body.get("action", ""), str(body.get("mac") or "")
    with history.connect() as con:
        if action == "name":
            ok = history.set_name(con, mac, str(body.get("name") or "").strip()[:60])
            return {"ok": ok, "message": "Zapisano nazwę." if ok else "Nie ma takiego urządzenia."}
        if action == "delete":
            history.delete_device(con, mac)
            return {"ok": True, "message": f"Usunięto historię {mac}."}
        if action == "clear":
            history.clear(con)
            return {"ok": True, "message": "Usunięto całą historię."}
    return {"ok": False, "message": "nieznana akcja"}


def collect():
    wifis = wifi_interfaces()
    eths = eth_interfaces()
    all_ifaces = wifis + eths
    workers = max(1, len(all_ifaces) * 2)
    with ThreadPoolExecutor(max_workers=workers) as ex:
        wdata = list(ex.map(interface_data, wifis))
        edata = list(ex.map(eth_data, eths))
        pings = dict(zip(all_ifaces, ex.map(ping_through, all_ifaces)))
    data = wdata + edata
    for d in data:
        d["internet"] = pings.get(d["iface"], {"ok": False, "ms": ""})
    return {
        "ts": time.time(),
        "reg": first(r"country\s+(\w\w)", run("iw", "reg", "get")),
        "interfaces": data,
        "router": router_status(),
        "monitor": monitor_status(),
        "saved": saved_networks(),
    }


def scan(iface):
    """Skan pobliskich sieci przez nmcli (bez roota, nie zrywa połączenia)."""
    if not have("nmcli"):
        return {"error": "nmcli niedostępne", "networks": []}
    out = run(
        "nmcli", "--escape", "no", "-t",
        "-f", "IN-USE,SSID,CHAN,FREQ,SIGNAL,RATE,SECURITY",
        "dev", "wifi", "list", "ifname", iface, "--rescan", "yes",
        timeout=20,
    )
    nets = []
    for line in out.splitlines():
        parts = line.split(":")
        if len(parts) < 7:
            continue
        inuse, ssid, chan, freq, signal, rate, security = parts[:7]
        try:
            sig = int(signal)
        except ValueError:
            sig = 0
        nets.append({
            "inuse": inuse.strip() == "*",
            "ssid": ssid or "(ukryta)",
            "chan": chan,
            "freq": freq,
            "signal": sig,
            "rate": rate,
            "security": security or "otwarta",
        })
    nets.sort(key=lambda n: n["signal"], reverse=True)
    return {"networks": nets}


PAGE = r"""<!DOCTYPE html>
<html lang="pl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Panel Wi-Fi — Raspberry Pi</title>
<style>
  :root {
    --bg:#0f172a; --panel:#1e293b; --panel2:#273449; --line:#334155;
    --text:#e2e8f0; --muted:#94a3b8; --accent:#38bdf8;
    --good:#4ade80; --warn:#fbbf24; --bad:#f87171;
  }
  * { box-sizing:border-box; }
  body { margin:0; font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
         background:var(--bg); color:var(--text); }
  header { padding:18px 24px; border-bottom:1px solid var(--line);
           display:flex; align-items:center; gap:14px; flex-wrap:wrap; }
  header h1 { font-size:19px; margin:0; font-weight:650; }
  header .reg { font-size:12px; color:var(--muted); border:1px solid var(--line);
                padding:2px 9px; border-radius:20px; }
  .status { margin-left:auto; font-size:13px; color:var(--muted); display:flex;
            align-items:center; gap:8px; }
  .dot { width:9px; height:9px; border-radius:50%; background:var(--good); }
  .dot.stale { background:var(--warn); }
  main { max-width:1100px; margin:0 auto; padding:22px 24px 60px; }
  .tabs { display:flex; gap:6px; flex-wrap:wrap; margin-bottom:22px; }
  .tab { padding:9px 16px; border:1px solid var(--line); background:var(--panel);
         border-radius:9px; cursor:pointer; font-size:14px; color:var(--muted);
         user-select:none; }
  .tab:hover { color:var(--text); }
  .tab.active { background:var(--accent); color:#06283d; border-color:var(--accent);
                font-weight:600; }
  .view { display:none; }
  .view.active { display:block; }
  .grid { display:grid; gap:16px;
          grid-template-columns:repeat(auto-fill,minmax(330px,1fr)); }
  .card { background:var(--panel); border:1px solid var(--line); border-radius:14px;
          padding:18px 20px; }
  .card h2 { margin:0 0 2px; font-size:16px; display:flex; align-items:center; gap:9px;
             flex-wrap:wrap; }
  .hsec { background:var(--panel); border:1px solid var(--line); border-radius:14px;
          padding:0 18px 16px; margin:18px 0; overflow:hidden; }
  .hsec > h3 { font-size:17px; font-weight:650; color:var(--text); margin:0 -18px 14px;
               padding:15px 18px 12px; border-bottom:1px solid var(--panel2);
               display:flex; align-items:center; gap:9px; }
  .hsec > h3 .count { font-size:13px; font-weight:400; color:var(--muted); margin-left:auto; }
  .tscroll { overflow-x:auto; }
  .hsec .tscroll { margin:0 -18px; padding:0 18px; }  /* tabela na pelna szerokosc karty, ze scrollem */
  .card .sub { color:var(--muted); font-size:12.5px; margin-bottom:14px; }
  .badge { font-size:11px; padding:2px 8px; border-radius:20px; border:1px solid var(--line);
           color:var(--muted); font-weight:500; }
  .badge.up { color:var(--good); border-color:#15502f; background:#0c2a1a; }
  .badge.down { color:var(--bad); border-color:#5a1f1f; background:#2a1010; }
  .badge.blk { color:var(--warn); border-color:#5a4a1f; background:#2a2410; }
  .row { display:flex; justify-content:space-between; gap:12px; padding:5px 0;
         font-size:14px; border-top:1px solid var(--panel2); }
  .row:first-of-type { border-top:none; }
  .row .k { color:var(--muted); white-space:nowrap; }
  .row .v { text-align:right; font-variant-numeric:tabular-nums; word-break:break-all; }
  .v.good { color:var(--good); } .v.bad { color:var(--bad); }
  .signal { margin:10px 0 4px; }
  .bar { height:8px; background:var(--panel2); border-radius:6px; overflow:hidden; }
  .bar > div { height:100%; border-radius:6px; transition:width .4s; }
  .sig-label { font-size:12.5px; color:var(--muted); margin-top:5px;
               display:flex; justify-content:space-between; }
  .spark { width:100%; height:40px; margin:8px 0 2px; display:block; }
  .net { background:var(--panel); border:1px solid var(--line); border-radius:12px;
         padding:14px 18px; margin-bottom:12px; }
  .net h3 { margin:0 0 8px; font-size:15px; display:flex; gap:8px; align-items:center; }
  .pass { font-family:ui-monospace,Menlo,Consolas,monospace; background:var(--panel2);
          padding:3px 8px; border-radius:6px; }
  .pass.masked { color:var(--muted); letter-spacing:2px; }
  .toolbar { display:flex; justify-content:flex-end; gap:10px; margin-bottom:14px;
             align-items:center; flex-wrap:wrap; }
  button { background:var(--panel); color:var(--text); border:1px solid var(--line);
          padding:8px 14px; border-radius:9px; font-size:13.5px; cursor:pointer; }
  button:hover { border-color:var(--accent); color:var(--accent); }
  button:disabled { opacity:.5; cursor:default; }
  table { width:100%; border-collapse:collapse; font-size:14px; }
  th, td { text-align:left; padding:8px 10px; border-bottom:1px solid var(--panel2); }
  th { color:var(--muted); font-weight:500; font-size:12.5px; }
  td.sig { font-variant-numeric:tabular-nums; white-space:nowrap; }
  tr.inuse td { color:var(--accent); }
  .empty { color:var(--muted); padding:30px; text-align:center; }
  .logbox { background:#0b1120; border:1px solid var(--line); border-radius:11px;
            padding:14px 16px; margin:0; font-family:ui-monospace,Menlo,Consolas,monospace;
            font-size:12.5px; line-height:1.5; color:#cbd5e1; height:62vh; overflow:auto;
            white-space:pre-wrap; word-break:break-all; }
  .stations { margin-top:12px; }
  .stations .st { font-family:ui-monospace,monospace; font-size:13px; padding:4px 0;
                  display:flex; justify-content:space-between; border-top:1px solid var(--panel2); }
  code { color:var(--accent); }
  .hgrid { display:grid; grid-template-columns:48px repeat(24,1fr); gap:2px; align-items:center; }
  .hg { height:18px; border-radius:3px; background:var(--panel2); }
  .hg.off { background:repeating-linear-gradient(135deg,var(--line) 0 2px,transparent 2px 6px); }
  .hl { font-size:12px; color:var(--muted); } .hh { font-size:11px; color:var(--muted); text-align:center; }
  .muted { color:var(--muted); }
  .cardbar { display:flex; justify-content:flex-end; gap:8px; margin-top:14px;
             padding-top:12px; border-top:1px solid var(--panel2); }
  .btn-sm { padding:6px 12px; font-size:13px; }
  .btn-danger:hover { border-color:var(--bad); color:var(--bad); }
  .scanpass { width:130px; padding:6px 9px; background:var(--panel2); color:var(--text);
              border:1px solid var(--line); border-radius:7px; font-size:13px; }
  td.act { text-align:right; white-space:nowrap; }
  td.act input { margin-right:6px; }
  #toast { position:fixed; left:50%; top:18px; transform:translateX(-50%);
           background:var(--panel); border:1px solid var(--line); color:var(--text);
           padding:13px 22px; border-radius:11px; font-size:14px; max-width:92%;
           box-shadow:0 8px 28px rgba(0,0,0,.5); opacity:0; pointer-events:none;
           transition:opacity .25s; z-index:50; text-align:center;
           white-space:pre-wrap; cursor:pointer; }
  #toast.show { opacity:1; pointer-events:auto; }
  #toast.ok { border-color:#15502f; } #toast.err { border-color:#5a1f1f; }
  #view3d { display:none; height:calc(100vh - 172px); min-height:420px; margin:0 24px 24px;
            border:1px solid var(--line); border-radius:14px; overflow:hidden; }
  #view3d.active { display:block; }
  #view3d:fullscreen { margin:0; border:none; border-radius:0; height:100vh; }
  body.is3d main { padding-bottom:12px; max-width:none; }
  body.ishist main { max-width:1800px; }  /* szeroka tabela urządzeń bez poziomego paska */
  @media (max-width:760px) { #view3d { margin:0 8px 8px; height:calc(100vh - 130px); } }
</style>
<script type="importmap">
{"imports": {"three": "/static/three/three.module.js", "three/addons/": "/static/three/addons/"}}
</script>
</head>
<body>
<header>
  <h1>📡 Panel Wi-Fi</h1>
  <span class="reg" id="reg"></span>
  <div class="status">
    <span class="dot" id="dot"></span>
    <span id="stamp">ładowanie…</span>
  </div>
</header>
<main>
  <div class="tabs" id="tabs"></div>
  <div id="views"></div>
</main>
<div id="view3d"></div>
<div id="toast"></div>
<script>
let active = location.hash.slice(1) || "overview";   // #map3d itp. otwiera od razu zakładkę
let showPass = false;
let lastData = null;
const history = {};        // iface -> [signal_val, ...]
const rateState = {};      // iface -> {rx, tx, t}
const HIST_MAX = 30;

// Także cudzysłowy: nazwy sieci (z eteru, więc niezaufane) trafiają do atrybutów HTML.
function esc(s){
  return String(s).replace(/[&<>"']/g, c =>
    ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function passCell(p){
  return showPass ? `<span class="pass">${esc(p)}</span>`
                  : `<span class="pass masked">••••••••</span>`;
}
function sigColor(v){
  if (v === null) return "var(--muted)";
  if (v >= -55) return "var(--good)";
  if (v >= -70) return "var(--warn)";
  return "var(--bad)";
}
function sigPct(v){ return v === null ? 0 : Math.max(0, Math.min(100, Math.round(2*(v+100)))); }
function sigText(v){
  if (v === null) return "brak sygnału";
  if (v >= -55) return "bardzo dobry";
  if (v >= -67) return "dobry";
  if (v >= -75) return "słaby";
  return "bardzo słaby";
}
function fmtRate(bytesPerSec){
  const b = bytesPerSec * 8;
  if (b >= 1e9) return (b/1e9).toFixed(2) + " Gb/s";
  if (b >= 1e6) return (b/1e6).toFixed(2) + " Mb/s";
  if (b >= 1e3) return (b/1e3).toFixed(1) + " kb/s";
  return Math.round(b) + " b/s";
}
function row(k, v, cls){
  return `<div class="row"><span class="k">${k}</span><span class="v ${cls||''}">${esc(v)}</span></div>`;
}

function sparkline(iface){
  const h = history[iface] || [];
  if (h.length < 2) return "";
  const vals = h.map(v => v === null ? -100 : v);
  const min = -90, max = -20, w = 300, hgt = 40, pad = 3;
  const step = (w - 2*pad) / (HIST_MAX - 1);
  const pts = vals.map((v,i) => {
    const x = pad + i*step;
    const y = pad + (hgt-2*pad) * (1 - (Math.max(min,Math.min(max,v))-min)/(max-min));
    return x.toFixed(1)+","+y.toFixed(1);
  }).join(" ");
  const last = vals[vals.length-1];
  return `<svg class="spark" viewBox="0 0 ${w} ${hgt}" preserveAspectRatio="none">
    <polyline fill="none" stroke="${sigColor(last)}" stroke-width="2"
      stroke-linejoin="round" points="${pts}"/></svg>`;
}

function rate(d){
  const prev = rateState[d.iface];
  const now = {rx:d.rx_bytes, tx:d.tx_bytes, t:lastData.ts};
  rateState[d.iface] = now;
  if (!prev || now.t <= prev.t) return null;
  const dt = now.t - prev.t;
  return {down: (now.rx-prev.rx)/dt, up: (now.tx-prev.tx)/dt};
}

function ethCard(d){
  const up = d.state && d.state.toUpperCase() === "UP";
  const net = d.internet || {};
  const r = rate(d);
  const dns = d.dns && d.dns.length ? d.dns.join(", ") : "-";
  const disc = up ? `<div class="cardbar">
      <button class="btn-sm" data-act="disconnect" data-if="${d.iface}">Rozłącz</button></div>` : "";
  return `<div class="card">
    <h2>🔌 ${esc(d.iface)}
      <span class="badge ${up?'up':'down'}">${up?'UP':esc(d.state)}</span></h2>
    <div class="sub">${esc(d.card)} · <code>${esc(d.driver)}</code></div>
    ${row("Łącze", d.link)}
    ${up ? row("Internet", net.ok ? "✓ "+(net.ms?net.ms+" ms":"dostępny") : "✗ brak",
               net.ok ? "good" : "bad") : ""}
    ${r ? row("Transfer", "↓ "+fmtRate(r.down)+"   ↑ "+fmtRate(r.up)) : ""}
    ${row("Prędkość łącza", d.speed)}
    ${row("Adres IP", d.inet)}
    ${row("Brama", d.gateway)}
    ${row("Serwery DNS", dns)}
    ${row("MAC karty", d.mac)}
    ${row("Odebrano (RX)", d.rx)}
    ${row("Wysłano (TX)", d.tx)}
    ${disc}
  </div>`;
}

function card(d){
  if (d.kind === "eth") return ethCard(d);
  const up = d.state && d.state.toUpperCase() === "UP";
  const connected = d.ssid && d.ssid !== "-";
  const blocked = d.rfkill_soft || d.rfkill_hard;

  // historia sygnału
  if (!history[d.iface]) history[d.iface] = [];
  if (connected) {
    history[d.iface].push(d.signal_val);
    if (history[d.iface].length > HIST_MAX) history[d.iface].shift();
  }
  const r = rate(d);

  let sig = "";
  if (connected) {
    const pct = sigPct(d.signal_val), col = sigColor(d.signal_val);
    sig = `<div class="signal">
      <div class="bar"><div style="width:${pct}%;background:${col}"></div></div>
      <div class="sig-label"><span>${sigText(d.signal_val)}</span>
        <span>${d.signal==="-"?"":esc(d.signal)+" dBm"}</span></div>
      ${sparkline(d.iface)}
    </div>`;
  }

  const net = d.internet || {};
  const netRow = connected
    ? row("Internet", net.ok ? "✓ "+(net.ms?net.ms+" ms":"dostępny") : "✗ brak",
          net.ok ? "good" : "bad")
    : "";

  const dns = d.dns && d.dns.length ? d.dns.join(", ") : "-";

  let stationsHtml = "";
  if (d.type === "AP") {
    stationsHtml = `<div class="stations"><div class="row"><span class="k">Podłączeni klienci</span>
      <span class="v">${d.stations.length}</span></div>` +
      d.stations.map(s => `<div class="st"><span>${esc(s.mac)}</span>
        <span class="muted">${esc(s.signal||'-')} dBm</span></div>`).join("") + `</div>`;
  }

  return `<div class="card">
    <h2>${esc(d.iface)}
      <span class="badge ${up?'up':'down'}">${up?'UP':esc(d.state)}</span>
      ${d.type==="monitor"?'<span class="badge blk">monitor</span>':''}
      ${blocked?'<span class="badge blk">⚠ zablokowana</span>':''}</h2>
    <div class="sub">${esc(d.card)} · <code>${esc(d.driver)}</code></div>
    ${sig}
    ${row("SSID", connected ? d.ssid : "nie podłączono")}
    ${netRow}
    ${r ? row("Transfer", "↓ "+fmtRate(r.down)+"   ↑ "+fmtRate(r.up)) : ""}
    ${connected ? row("Prędkość łącza", "↓ "+d.rx_bitrate+"   ↑ "+d.tx_bitrate) : ""}
    ${row("Tryb", d.type)}
    ${row("Adres IP", d.inet)}
    ${row("Brama", d.gateway)}
    ${row("Serwery DNS", dns)}
    ${row("Kanał / częstotl.", d.channel + (d.freq!=="-" ? "  ("+d.freq+" MHz, "+d.width+")" : ""))}
    ${row("Moc nadawania", d.txpower!=="-" ? d.txpower+" dBm" : "-")}
    ${row("Pasma karty", d.bands)}
    ${row("MAC karty", d.mac)}
    ${row("Punkt dostępu", d.bssid)}
    ${row("Firmware", d.firmware)}
    ${row("Odebrano (RX)", d.rx)}
    ${row("Wysłano (TX)", d.tx)}
    ${stationsHtml}
    ${connected ? `<div class="cardbar">
      <button class="btn-sm" data-act="disconnect" data-if="${d.iface}">Rozłącz</button></div>` : ""}
  </div>`;
}

let logName = "hostapd", logText = "";
const LOGS = [["hostapd","Hostapd (AP)"], ["dnsmasq","dnsmasq (DHCP/DNS)"],
              ["panel-start","Start z panelu"], ["recorder","Zapis historii"], ["hotspot-check","Autostart"]];

function logsPanel(){
  const buttons = LOGS.map(([k,label]) =>
    `<button class="scan-if" data-log="${k}"
      style="${k===logName?'border-color:var(--accent);color:var(--accent)':''}">${esc(label)}</button>`
  ).join("");
  return `<div class="toolbar">${buttons}<button id="log-refresh">↻ Odśwież</button></div>
    <pre id="logbox" class="logbox">${esc(logText) || "ładowanie…"}</pre>`;
}

async function loadLog(){
  if (!logName) return;
  try {
    const r = await fetch("/api/log?name=" + encodeURIComponent(logName) + "&lines=400",
                          {cache:"no-store"});
    const j = await r.json();
    logText = j.exists ? (j.text || "(log pusty)") : "(plik logu jeszcze nie istnieje)";
  } catch(e) { logText = "(błąd odczytu logu)"; }
  const box = document.getElementById("logbox");
  if (box) {
    const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
    box.textContent = logText;
    if (atBottom) box.scrollTop = box.scrollHeight;   // trzymaj się dołu (jak tail -f)
  }
}

function routerPanel(data){
  const r = data.router || {};
  const on = !!r.running;
  const statusCard = `<div class="card">
    <h2>📶 Hotspot
      <span class="badge ${on?'up':'down'}">${on?'DZIAŁA':'wyłączony'}</span></h2>
    <div class="sub">Punkt dostępu na ${esc(r.iface||'-')}</div>
    ${row("SSID", r.ssid)}
    ${row("Hasło", r.passphrase)}
    ${row("Kanał", r.channel)}
    ${row("Adres AP", r.ap_ip)}
    ${row("DHCP/DNS (dnsmasq)", r.dnsmasq ? "działa" : "nie działa", r.dnsmasq?'good':'bad')}
    <div class="cardbar">
      ${on ? `<button class="btn-sm" data-act="router-stop">Zatrzymaj</button>
              <button class="btn-sm" data-act="router-reset">Reset</button>`
           : `<button class="btn-sm" data-act="router-start">Uruchom hotspot</button>`}
    </div></div>`;
  let clients;
  if (!on) clients = `<div class="empty">Hotspot wyłączony — brak klientów.</div>`;
  else if (!r.clients || !r.clients.length) clients = `<div class="empty">Brak podłączonych klientów.</div>`;
  else clients = `<table><thead><tr><th>MAC</th><th>Nazwa</th><th>IP</th>
      <th>Sygnał</th><th></th></tr></thead><tbody>` +
    r.clients.map(c => `<tr><td>${esc(c.mac)}</td><td>${esc(c.host)}</td><td>${esc(c.ip)}</td>
      <td class="sig">${c.signal==='-'?'-':esc(c.signal)+' dBm'}</td>
      <td class="act"><button class="btn-sm btn-danger" data-act="drop"
        data-if="${esc(r.iface)}" data-mac="${esc(c.mac)}">Wyrzuć</button></td></tr>`).join("") +
    `</tbody></table>`;
  return `<div class="grid">${statusCard}</div>
    <h3 style="margin:22px 0 10px;font-size:15px;">Podłączeni klienci</h3>${clients}`;
}

function fmtDur(s){
  if (s === null || s === undefined) return "–";
  s = Math.max(0, Math.round(s));
  if (s < 60) return s + " s";
  const m = Math.round(s/60);
  if (m < 60) return m + " min";
  const h = Math.floor(m/60);
  if (h < 48) return h + " h" + (m%60 ? " " + m%60 + " min" : "");
  return Math.floor(h/24) + " dni" + (h%24 ? " " + h%24 + " h" : "");
}

function monitorPanel(data){
  const m = data.monitor || {}, rec = m.rec, now = data.ts;
  const bands = [["abg","Wszystkie"], ["bg","2,4 GHz"], ["a","5 GHz"]].map(([b,label]) =>
    `<button class="btn-sm" data-act="monitor-listen" data-band="${b}">${label}</button>`).join("");
  const head = `<div class="grid"><div class="card">
    <h2>👂 Tryb monitor
      <span class="badge ${m.on?'up':'down'}">${m.on?'WŁĄCZONY':'wyłączony'}</span></h2>
    <div class="sub">Podgląd ruchu w okolicy na ${esc(m.iface||'-')}</div>
    ${row("Tryb karty", m.mode || "brak karty")}
    ${row("Nasłuch", m.listening ? m.filter : "zatrzymany", m.listening?'good':'')}
    ${rec ? row("Zapis", "● trwa " + fmtDur(now - rec.started), "good") : row("Zapis", "wyłączony")}
    ${rec ? row("Ostatni zapis danych", rec.updated ? fmtDur(now - rec.updated) + " temu" : "czekam na pierwszy odczyt") : ""}
    ${rec && rec.error ? row("Problem", rec.error, "bad") : ""}
    ${m.broken ? row("Uwaga", "poprzedni zapis został przerwany", "bad") : ""}
    <div class="cardbar">
      ${rec ? `<button class="btn-sm" data-act="unrecord">■ Zakończ zapis</button>`
            : `<button class="btn-sm" data-act="record" ${m.mode?'':'disabled'}>● Zapis</button>`}
    </div>
    ${m.on && !rec ? `<div class="cardbar" style="flex-wrap:wrap"><span class="muted">Słuchaj:</span>${bands}</div>` : ""}
    <div class="cardbar">
      ${m.listening && !rec ? `<button class="btn-sm" data-act="monitor-unlisten">Zatrzymaj nasłuch</button>` : ""}
      ${m.on ? `<button class="btn-sm" data-act="monitor-stop">Przywróć zwykły tryb</button>`
             : `<button class="btn-sm" data-act="monitor-start" data-if="${esc(m.iface)}"
                 ${m.mode?'':'disabled'}>Włącz tryb monitor</button>`}
    </div></div></div>`;
  if (!m.listening) return head + `<div class="empty">${m.on
      ? (rec ? "Uruchamiam nasłuch…" : "Wybierz pasmo, aby zacząć nasłuch.") : "Najpierw włącz tryb monitor."}</div>`;

  return head + apTree(m, rec);
}

// Sieci z rozwijaną listą urządzeń (stan na żywo).
let apSort = "clients", apDesc = true, apAll = false;
const apOpen = new Set();
const AP_COLS = [["ssid","Sieć", a => (a.ssid || "\uffff").toLowerCase()], ["clients","Urządzenia", a => a.clients],
  ["signal","Sygnał", a => a.signal === null ? -999 : a.signal], ["chan","Kanał", a => a.chan || 0],
  ["security","Zabezpieczenia", a => a.security], ["data","Dane", a => a.data],
  ["age","Widziano", a => a.age === null ? -1e9 : -a.age]];

function apTree(m, rec){
  const dbm = v => v === null ? "-" : `<span style="color:${sigColor(v)}">${v} dBm</span>`;
  const ago = v => v === null ? "-" : fmtDur(v) + " temu";
  const who = x => `${esc(x.mac)}<span class="muted">${x.random ? " · losowy MAC" : x.vendor ? " · " + esc(x.vendor) : ""}</span>`;
  const key = AP_COLS.find(c => c[0] === apSort)[2];
  const aps = [...m.aps].sort((a,b) => {
    const x = key(a), y = key(b);
    return (x < y ? -1 : x > y ? 1 : 0) * (apDesc ? -1 : 1) || (b.signal||-999) - (a.signal||-999);
  });
  const byAp = {};
  m.clients.forEach(c => (byAp[c.bssid] = byAp[c.bssid] || []).push(c));
  const known = new Set(aps.map(a => a.mac));
  const loose = m.clients.filter(c => !known.has(c.bssid));
  const h3 = t => `<h3 style="margin:22px 0 10px;font-size:15px;">${t}</h3>`;

  const rows = aps.map(a => {
    const list = byAp[a.mac] || [], open = list.length && (apAll || apOpen.has(a.mac));
    return `<tr ${list.length ? `data-ap="${esc(a.mac)}" style="cursor:pointer"` : ""}>
      <td>${list.length ? (open ? "▾ " : "▸ ") : ""}${a.ssid ? esc(a.ssid) : '<span class="muted">(ukryta)</span>'}
        <div style="font-size:12px">${who(a)}</div></td>
      <td>${list.length || ""}</td><td class="sig">${dbm(a.signal)}</td>
      <td>${a.chan && rec ? a.chan : a.chan ? `<button class="btn-sm" data-act="monitor-listen" data-channel="${a.chan}"
        title="Słuchaj tylko tego kanału">${a.chan}</button>` : "-"}</td>
      <td>${esc(a.security)}</td><td>${a.data}</td><td>${ago(a.age)}</td></tr>` +
      (open ? list.map(c => `<tr style="background:var(--panel);font-size:13px"><td colspan="2" style="padding-left:34px">${who(c)}</td>
        <td class="sig">${dbm(c.signal)}</td><td colspan="3" class="muted">${c.packets} pakietów</td>
        <td>${ago(c.age)}</td></tr>`).join("") : "");
  }).join("");

  return `<div class="toolbar" style="margin-top:22px"><b style="margin-right:auto;font-size:15px">Sieci (${aps.length})
      i ich urządzenia (${m.clients.length - loose.length})</b>
      <button data-apall>${apAll ? "Zwiń wszystkie" : "Rozwiń wszystkie"}</button></div>` +
    (aps.length ? `<div style="overflow-x:auto"><table><thead><tr>${AP_COLS.map(c =>
        `<th data-apsort="${c[0]}" style="cursor:pointer;white-space:nowrap" title="Sortuj">${c[1]}${
          c[0] === apSort ? (apDesc ? " ↓" : " ↑") : ""}</th>`).join("")}</tr></thead><tbody>${rows}</tbody></table></div>`
      : `<div class="empty">Zbieram dane…</div>`) +
    (loose.length ? h3(`Urządzenia bez rozpoznanej sieci (${loose.length})`) + `<table><thead><tr><th>Urządzenie</th>
      <th>Sygnał</th><th>Pakiety</th><th>Szuka sieci</th><th>Widziano</th></tr></thead><tbody>` +
      loose.map(c => `<tr><td>${who(c)}</td><td class="sig">${dbm(c.signal)}</td><td>${c.packets}</td>
        <td>${esc(c.probes)}</td><td>${ago(c.age)}</td></tr>`).join("") + `</tbody></table>` : "");
}

// ---- historia ----
let hist = null, histDays = "7", histMac = null, histDev = null,
    histMacIn = "dev",   // gdzie otwarto szczegóły: "dev" (tabela urządzeń) albo "ap" (pod siecią)
    histLoaded = 0, histError = false;
let histVisitsOpen = false;   // czy lista wizyt w szczegółach jest rozwinięta (domyślnie zwinięta)
let histSort = "status", histDesc = true;
const HIST_COLS = [
  ["name","Urządzenie", d => (d.name || "\uffff" + d.mac).toLowerCase()],
  ["kind","Typ", d => d.kind.type, "Zgadywane z producenta, losowego MAC i zachowania; najedź, by zobaczyć dlaczego"],
  ["status","Widziano", d => (d.now ? 1e12 : 0) + d.last],
  ["ssid","Sieć", d => d.ssid.toLowerCase()],
  ["visits","Wizyty", d => d.visits, "Nowa wizyta zaczyna się po 15 min ciszy"],
  ["per_day","Na dzień", d => d.per_day, "Wizyty na dzień, w którym trwał nasłuch"],
  ["stay_avg","Śr. pobyt", d => d.stay_avg],
  ["stay_max","Najdł. pobyt", d => d.stay_max],
  ["gap_avg","Śr. przerwa", d => d.gap_avg, "Tylko przerwy, podczas których cały czas trwał nasłuch"],
  ["gap_max","Najdł. przerwa", d => d.gap_max, "Tylko przerwy, podczas których cały czas trwał nasłuch"],
  ["share","Słyszalność", d => d.share, "W jakiej części 5-minutówek z nasłuchem urządzenie było słyszane (jak mapa „Kiedy jest”); uśpiony telefon w domu ma ok. 50–70%"],
  ["rate","Odczyty/min", d => d.rate, "Jak często urządzenie było słyszane w czasie wizyt; mało = ledwo w zasięgu albo uśpione"],
  ["sig_avg","Śr. sygnał", d => d.sig_avg]];
const fmtTime = t => new Date(t*1000).toLocaleString("pl-PL",
  {day:"2-digit", month:"2-digit", hour:"2-digit", minute:"2-digit"});
const num1 = v => v === null ? "–" : v.toFixed(1).replace(".", ",");
const title3 = t => `<h3 style="margin:22px 0 10px;font-size:15px;">${t}</h3>`;

// Komórki wiersza klienta według klucza kolumny z HIST_COLS.
const HIST_CELLS = {
  name: d => `<td>${d.name ? esc(d.name) : ""}
        <div class="muted" style="font-size:12px">${esc(d.mac)}${
          d.random ? " · losowy MAC" : d.vendor ? " · " + esc(d.vendor) : ""}</div></td>`,
  kind: d => {
    const k = d.kind, pct = p => Math.round(p * 100) + "%";
    const tip = (k.why.length ? "Wskazówki: " + k.why.join("; ") : "Brak wskazówek") +
      (k.alt && k.alt[1] >= 0.1 ? `\nAlbo: ${k.alt[0]} (${pct(k.alt[1])})` : "");
    return `<td style="white-space:nowrap" title="${esc(tip)}">${k.prob === null ? '<span class="muted">nieznany</span>'
      : esc(k.type) + `<div class="muted" style="font-size:12px">${pct(k.prob)}</div>`}</td>`;
  },
  status: d => `<td style="white-space:nowrap">${d.now ? '<span class="badge up">● teraz</span>' : fmtTime(d.last)}</td>`,
  ssid: d => `<td>${esc(d.ssid)}</td>`,
  visits: d => `<td>${d.visits}</td>`,
  per_day: d => `<td>${num1(d.per_day)}</td>`,
  stay_avg: d => `<td>${fmtDur(d.stay_avg)}</td>`,
  stay_max: d => `<td>${fmtDur(d.stay_max)}</td>`,
  gap_avg: d => `<td>${fmtDur(d.gap_avg)}</td>`,
  gap_max: d => `<td>${fmtDur(d.gap_max)}</td>`,
  share: d => `<td>${d.share === null ? "–" : Math.round(d.share*100) + "%"}</td>`,
  rate: d => `<td>${num1(d.rate)}</td>`,
  sig_avg: d => `<td class="sig">${d.sig_avg === null ? "–" : Math.round(d.sig_avg) + " dBm"}</td>`};

// Tabela klientów: główna (where = "dev") albo pod rozwiniętą siecią (where = "ap", bez kolumny Sieć).
function devTable(list, where){
  const cols = HIST_COLS.filter(c => where === "dev" || c[0] !== "ssid");
  const col = HIST_COLS.find(c => c[0] === histSort);
  const cmp = (a,b) => {
    const x = col[2](a), y = col[2](b);
    if (x === null || y === null) return (x === null) - (y === null);   // braki zawsze na końcu
    return (x < y ? -1 : x > y ? 1 : 0) * (histDesc ? -1 : 1);
  };
  // nienazwane (potencjalnie obce) zawsze nad nazwanymi
  const devs = [...list].sort((a,b) => (!!a.name - !!b.name) || cmp(a,b));
  return `<table><thead><tr>` + cols.map(c =>
      `<th data-hsort="${c[0]}" style="cursor:pointer;white-space:nowrap" title="${esc(c[3]||'Sortuj')}">${c[1]}${
        c[0]===histSort ? (histDesc?" ↓":" ↑") : ""}</th>`).join("") + `</tr></thead><tbody>` +
    devs.map(d => {
      const sel = d.mac === histMac && histMacIn === where;
      return `<tr data-hmac="${esc(d.mac)}" data-hin="${where}" style="cursor:pointer;${d.mac===histMac?'background:var(--panel2)':''}">` +
        cols.map(c => HIST_CELLS[c[0]](d)).join("") + `</tr>` +
        (sel ? `<tr><td colspan="${cols.length}" style="padding:12px;background:var(--panel2)">${histDetails()}</td></tr>` : "");
    }).join("") + `</tbody></table>`;
}

function histTable(){
  return `<div class="tscroll">${devTable(histShownDevices(), "dev")}</div>`;
}

// Sieci z historii w układzie podglądu, każdą można rozwinąć na jej urządzenia.
let histAp = null, hapSort = "devs", hapDesc = true;
// Filtry wyświetlania (zapis zostaje pełny): min. najmocniejszy sygnał i min. liczba godzin słyszenia.
let apFilterSig = -100, apFilterHours = 0;
function netVisible(a){
  return (apFilterSig <= -100 || (a.signal_max !== null && a.signal_max >= apFilterSig))
      && a.hours >= apFilterHours;
}
// Gdy filtr sieci jest ustawiony, lista urządzeń pokazuje tylko klientów sieci, które go przeszły
// (urządzenia niepołączone z żadną siecią wtedy znikają).
const netFilterOn = () => apFilterSig > -100 || apFilterHours > 0;
function histShownDevices(){
  if (!netFilterOn()) return hist.devices;
  const nets = new Set(hist.aps.filter(netVisible).map(a => a.bssid));
  return hist.devices.filter(d => nets.has(d.bssid));
}
function updateNetFilterLabels(){
  const sig = document.getElementById("netsiglab");
  if (sig) sig.textContent = apFilterSig <= -100 ? "wszystkie" : "od " + apFilterSig + " dBm";
  const hrs = document.getElementById("nethrslab");
  if (hrs) hrs.textContent = apFilterHours <= 0 ? "wszystkie" : "≥ " + apFilterHours + " godz.";
  const cnt = document.getElementById("netcount");
  if (cnt && hist && hist.aps)
    cnt.textContent = hist.aps.filter(netVisible).length + " z " + hist.aps.length;
}
const HAP_COLS = [["ssid","Sieć", a => (a.ssid || "\uffff").toLowerCase()],
  ["devs","Urządzenia", a => a.devs.length],
  ["signal","Śr. sygnał", a => a.signal === null ? -999 : a.signal],
  ["hours","Słyszana", a => a.hours, "W ilu godzinach sieć była choć raz słyszana; 1 godz. = przelotna (auto, hotspot z telefonu)"],
  ["share","Obecność", a => a.share === null ? -1 : a.share, "Część godzin z nasłuchem, w których sieć była słyszana"],
  ["channel","Kanał", a => a.channel || 0],
  ["security","Zabezpieczenia", a => a.security], ["first_seen","Pierwszy raz", a => a.first_seen],
  ["last_seen","Ostatni raz", a => a.last_seen]];

function histNetworks(){
  if (!hist.aps.length) return "";
  const dbm = v => v === null ? "–" : `<span style="color:${sigColor(v)}">${Math.round(v)} dBm</span>`;
  const all = hist.aps.map(a => ({...a, devs: hist.devices.filter(d => d.bssid === a.bssid)}));
  const hmax = Math.min(48, Math.max(6, ...all.map(a => a.hours)));
  apFilterHours = Math.min(apFilterHours, hmax);   // próg nie może przekraczać zakresu suwaka
  const shown = all.filter(netVisible).length;
  const sigLab = apFilterSig <= -100 ? "wszystkie" : "od " + apFilterSig + " dBm";
  const hrsLab = apFilterHours <= 0 ? "wszystkie" : "≥ " + apFilterHours + " godz.";
  const controls = `<div class="toolbar" style="gap:20px;flex-wrap:wrap;justify-content:flex-start">
    <label class="muted" style="display:flex;align-items:center;gap:8px">Siła sygnału (min.)
      <input type="range" data-netsig min="-100" max="-40" step="5" value="${apFilterSig}">
      <b id="netsiglab" style="min-width:76px;color:var(--text)">${sigLab}</b></label>
    <label class="muted" style="display:flex;align-items:center;gap:8px">Słyszane w godzinach (min.)
      <input type="range" data-nethrs min="0" max="${hmax}" step="1" value="${apFilterHours}">
      <b id="nethrslab" style="min-width:88px;color:var(--text)">${hrsLab}</b></label>
    <span class="muted" id="netcount" style="margin-left:auto">${shown} z ${all.length}</span></div>`;
  return controls + `<div id="histnets">${histNetRows(all, dbm)}</div>`;
}

function histNetRows(all, dbm){
  const key = HAP_COLS.find(c => c[0] === hapSort)[2];
  const aps = all.filter(netVisible)
    .sort((a,b) => { const x = key(a), y = key(b);
      return (x < y ? -1 : x > y ? 1 : 0) * (hapDesc ? -1 : 1) || (b.signal||-999) - (a.signal||-999); });
  if (!aps.length) return `<div class="empty">Żadna sieć nie przechodzi filtra — poluzuj suwaki.</div>`;
  return `<div class="tscroll"><table><thead><tr>` + HAP_COLS.map(c =>
      `<th data-hapsort="${c[0]}" style="cursor:pointer;white-space:nowrap" title="${c[3]||'Sortuj'}">${c[1]}${
        c[0] === hapSort ? (hapDesc ? " ↓" : " ↑") : ""}</th>`).join("") + `</tr></thead><tbody>` +
    aps.map(a => {
      const open = a.bssid === histAp;
      return `<tr data-hap="${esc(a.bssid)}" style="cursor:pointer">
        <td>${open ? "▾" : "▸"} ${a.ssid ? esc(a.ssid) : '<span class="muted">(ukryta)</span>'}
          <div class="muted" style="font-size:12px">${esc(a.bssid)}${a.vendor ? " · " + esc(a.vendor) : ""}</div></td>
        <td>${a.devs.length || ""}</td><td class="sig">${dbm(a.signal)}</td>
        <td style="white-space:nowrap">${a.hours ? a.hours + " godz." : "–"}</td>
        <td>${a.share === null || !a.hours ? "–" : Math.round(a.share*100) + "%"}</td>
        <td>${a.channel || "–"}</td>
        <td>${esc(a.security)}</td><td style="white-space:nowrap">${fmtTime(a.first_seen)}</td>
        <td style="white-space:nowrap">${fmtTime(a.last_seen)}</td></tr>` + (!open ? "" :
        `<tr><td colspan="${HAP_COLS.length}" style="padding:4px 0 14px 28px;background:var(--panel)">${a.devs.length
          ? devTable(a.devs, "ap") : '<div class="empty">Brak zapisanych klientów tej sieci.</div>'}</td></tr>`);
    }).join("") + `</tbody></table></div>`;
}

// Godzina × dzień z 5-minutowych przedziałów: komórka = [słyszany, z nasłuchem, odczyty].
// Kolor: w jakiej części przedziałów z nasłuchem urządzenie było słyszane (od niebieskiego
// do czerwonego, stała skala dla wszystkich urządzeń), kreski = brak nasłuchu.
const heat = p => `hsl(${Math.round(220 * (1 - p))} 80% 52%)`;
function hourGrid(grid){
  const sum = [...Array(24).keys()].map(h => grid.reduce(
    (s,g) => s.map((v,i) => v + g.hours[h][i]), [0,0,0]));
  const cell = ([seen, heard, reads], label) => {
    if (!heard) return `<i class="hg off" title="${label}: bez nasłuchu"></i>`;
    const tip = `${label}: słyszane w ${seen} z ${heard} pięciominutówek, ${reads} odczytów`;
    return `<i class="hg" title="${tip}" style="${seen ? `background:${heat(Math.min(1, seen / heard))}` : ""}"></i>`;
  };
  const rows = grid.map(g => `<span class="hl">${g.day.slice(8)}.${g.day.slice(5,7)}</span>` +
    g.hours.map((c,h) => cell(c, `${g.day}, ${h}:00–${h+1}:00`)).join(""));
  const bar = `<i style="display:inline-block;width:90px;height:10px;border-radius:3px;background:linear-gradient(90deg,${
    [0, .25, .5, .75, 1].map(heat).join(",")})"></i>`;
  return `<div class="hgrid"><span></span>${[...Array(24).keys()].map(h => `<span class="hh">${h}</span>`).join("")}
    ${rows.join("")}<span class="hl"><b>razem</b></span>${sum.map((c,h) => cell(c, `Łącznie ${h}:00–${h+1}:00`)).join("")}</div>
    <div class="muted" style="font-size:12px;margin-top:8px;display:flex;align-items:center;gap:6px;flex-wrap:wrap">
      słyszane rzadko ${bar} w każdej pięciominutówce ·
      <i class="hg" style="display:inline-block;width:14px;vertical-align:middle"></i> niesłyszane ·
      <i class="hg off" style="display:inline-block;width:14px;vertical-align:middle"></i> bez nasłuchu</div>`;
}

// Odczyty według pory dnia: 24 słupki w tych samych kolumnach co mapa „Kiedy jest”.
// Słupek = średnio odczytów na pełną godzinę nasłuchu o tej porze (niepełne godziny przeliczone,
// kilka dni uśrednione); bez nasłuchu o tej porze – zakreskowane.
function activityChart(grid){
  const sum = [...Array(24).keys()].map(h => grid.reduce(
    (s,g) => s.map((v,i) => v + g.hours[h][i]), [0,0,0]));
  const days = h => grid.filter(g => g.hours[h][1]).length;
  const vals = sum.map(([, heard, reads]) => heard ? reads * 12 / heard : null);
  const top = Math.max(1, ...vals.filter(v => v !== null));
  const unit = Math.pow(10, Math.floor(Math.log10(top)));
  const nice = Math.max(1, [.1, .2, .5, 1, 2, 5, 10].map(k => k * unit).find(v => v >= top / 4));
  const yMax = Math.ceil(top / nice) * nice, pct = v => (100 * v / yMax).toFixed(2) + "%";
  const ticks = [];
  for (let v = 0; v <= yMax; v += nice) ticks.push(v);
  const cols = `display:grid;grid-template-columns:48px repeat(24,1fr);gap:2px`;
  const lines = ticks.map(v => `<div style="position:absolute;left:0;right:0;bottom:${pct(v)};border-top:1px solid var(--panel2)"></div>`).join("");
  const labels = ticks.map(v => `<span style="position:absolute;right:6px;bottom:${pct(v)};transform:translateY(50%);font-size:11px" class="muted">${v}</span>`).join("");
  const bars = vals.map((v,h) => {
    const [seen, heard, reads] = sum[h], when = `${h}:00–${h+1}:00`;
    if (v === null) return `<div class="hg off" style="grid-row:1;grid-column:${h+2};height:100%;border-radius:3px" title="${when}: bez nasłuchu"></div>`;
    const tip = `${when}: ${Math.round(v)} odczytów na godzinę` + (grid.length > 1 ? ` (średnio z ${days(h)} dni)` : "") +
      `; razem ${reads} odczytów, słyszane w ${seen} z ${heard} pięciominutówek nasłuchu`;
    return `<div style="grid-row:1;grid-column:${h+2};position:relative;height:100%" title="${tip}">
      ${v ? `<div style="position:absolute;left:0;right:0;bottom:0;height:${pct(v)};background:var(--accent);border-radius:3px 3px 0 0"></div>` : ""}</div>`;
  }).join("");
  return `<div style="${cols};height:150px;margin-top:14px">
      <div style="grid-row:1;grid-column:1;position:relative">${labels}</div>
      <div style="grid-row:1;grid-column:2 / -1;position:relative">${lines}</div>
      ${bars}</div>
    <div style="${cols};margin-top:4px"><span></span>${[...Array(24).keys()].map(h => `<span class="hh">${h}</span>`).join("")}</div>
    <div class="muted" style="font-size:12px;margin-top:6px">Odczyty na pełną godzinę nasłuchu${grid.length > 1 ? ", średnio ze wszystkich dni" : ""} ·
      <i style="display:inline-block;width:14px;height:10px;vertical-align:middle;background:repeating-linear-gradient(135deg,var(--line) 0 2px,transparent 2px 6px)"></i> bez nasłuchu</div>`;
}

function columns(values, labels, tip){
  const max = Math.max(1, ...values.map(v => v || 0));
  return `<div style="display:flex;gap:2px;align-items:flex-end;height:110px">` + values.map((v,i) =>
    `<div title="${esc(tip(v,i))}" style="flex:1;min-width:0;height:100%;display:flex;flex-direction:column;justify-content:flex-end;text-align:center">
      <div style="height:${v ? Math.max(3, 88*v/max) : 0}px;background:var(--accent);border-radius:4px 4px 0 0"></div>
      <div class="muted" style="font-size:11px;border-top:1px solid var(--line)">${esc(labels[i])}</div></div>`).join("") + `</div>`;
}

function histDetails(){
  const d = hist.devices.find(x => x.mac === histMac);
  if (!d) return "";
  const name = `data-mac="${esc(d.mac)}" data-name="${esc(d.name)}"`;
  const head = `<div class="card" style="margin:0"><h2>${esc(d.name || d.mac)}</h2>
    <div class="sub">${esc(d.mac)} · ${d.random ? "losowy MAC: to samo urządzenie może mieć kilka adresów" : esc(d.vendor || "nieznany producent")}
      · pierwszy raz ${fmtTime(d.first)}</div>`;
  const bar = `<div class="cardbar"><button class="btn-sm btn-danger" data-act="hist-delete" ${name}>Usuń historię</button></div></div>`;
  if (!histDev || histDev.mac !== histMac) return head + `<div class="empty">ładowanie…</div>` + bar;
  return head +
    title3("Kiedy jest") + `<div class="sub" style="margin:-6px 0 10px">W ilu pięciominutówkach każdej godziny było słyszane; skala wspólna dla wszystkich urządzeń.</div>` +
    hourGrid(histDev.grid) +
    title3("Kiedy jest aktywne") + `<div class="sub" style="margin:-6px 0 10px">Ile razy urządzenie było słyszane; dużo = coś przesyła, mało = śpi albo ledwo w zasięgu.</div>` +
    activityChart(histDev.grid) +
    `<details id="histvisits" ${histVisitsOpen ? "open" : ""} style="margin-top:16px">
      <summary style="cursor:pointer;font-size:15px;font-weight:600">Wizyty (${histDev.visit_count})</summary>
      <div style="max-height:260px;overflow:auto;margin-top:10px"><table><thead><tr>
      <th>Od</th><th>Do</th><th>Czas</th><th>Sieć</th><th>Pakiety</th>
      <th title="Jak często urządzenie było słyszane; mało = wizyta ledwo się trzymała (zasięg, uśpienie)">Odczyty/min</th></tr></thead><tbody>` +
    histDev.visits.map(v => `<tr><td>${fmtTime(v.start)}</td><td>${fmtTime(v.end)}</td>
      <td>${fmtDur(v.end-v.start)}</td><td>${esc(v.ssid)}</td><td>${v.packets}</td>
      <td>${num1(v.end - v.start >= 60 ? v.detections * 60 / (v.end - v.start) : null)}</td></tr>`).join("") +
    `</tbody></table></div>` +
    (histDev.visit_count > histDev.visits.length ? `<div class="muted" style="font-size:12px">Ostatnie ${histDev.visits.length}; wszystkie są w pobranej bazie.</div>` : "") +
    `</details>` + bar;
}

function historyPanel(){
  const bar = `<div class="toolbar"><span class="muted" style="margin-right:auto">${
      hist ? "Nasłuch w tym okresie: " + fmtDur(hist.listened) : ""}</span>` +
    [["1","Dzień"],["7","7 dni"],["30","30 dni"],["all","Wszystko"]].map(([v,l]) =>
      `<button data-hdays="${v}" style="${v===histDays?'border-color:var(--accent);color:var(--accent)':''}">${l}</button>`).join("") +
    `<a href="/api/history.db" download><button title="Spójna kopia całej bazy SQLite (wszystkie dni, niezależnie od wybranego okresu)">Pobierz bazę</button></a></div>`;
  if (!hist) return bar + `<div class="empty">${histError ? "Nie udało się wczytać historii." : "ładowanie…"}</div>`;
  if (!hist.devices.length && !hist.listened)
    return bar + `<div class="empty">Brak danych z tego okresu. Zapis włączysz w zakładce Monitor.</div>`;
  const ch = hist.channels, heard = hist.hours.some(v => v !== null);
  const nets = histNetworks();
  return bar +
    (nets ? `<section class="hsec"><h3>📡 Sieci w okolicy</h3>${nets}</section>` : "") +
    (hist.devices.length
      ? `<section class="hsec"><h3>📱 Urządzenia<span class="count">${netFilterOn()
          ? `${histShownDevices().length} z ${hist.devices.length} · tylko klienci sieci z filtra` : hist.devices.length}</span></h3>${histTable()}</section>`
      : `<div class="empty">Na razie żadne urządzenie nie nadawało.</div>`) +
    `<div class="grid" style="margin-top:18px">
      <div class="card"><h2>Okolica: urządzenia</h2><div class="sub">Średnia liczba urządzeń w okolicy o danej godzinie</div>
        ${heard ? columns(hist.hours, hist.hours.map((_,h) => h%3 ? "\u00a0" : h),
            (v,h) => `${h}:00–${h+1}:00: ${v === null ? "brak danych" : num1(v)}`)
          : '<div class="empty">Pierwsze liczby po pełnej godzinie.</div>'}</div>
      <div class="card"><h2>Okolica: kanały</h2><div class="sub">Ile sieci słychać na kanale (średnio)</div>
        ${ch.length ? columns(ch.map(c => c.networks), ch.map(c => c.channel),
            (v,i) => `Kanał ${ch[i].channel}: ${num1(v)} sieci` + (ch[i].signal === null ? "" : `, średni sygnał ${Math.round(ch[i].signal)} dBm`))
          : '<div class="empty">Pierwsze liczby po pełnej godzinie.</div>'}</div></div>
    <div class="cardbar"><button class="btn-sm btn-danger" data-act="hist-clear">Usuń całą historię</button></div>`;
}

async function loadHistory(){
  histLoaded = Date.now();
  const days = histDays, mac = histMac;
  try {
    const get = async u => { const r = await fetch(u, {cache:"no-store"}); if (!r.ok) throw r; return r.json(); };
    const [h, d] = await Promise.all([get("/api/history?days=" + days),
      mac ? get("/api/history/device?days=" + days + "&mac=" + encodeURIComponent(mac)) : null]);
    if (days !== histDays || mac !== histMac) return;   // w międzyczasie wybrano co innego
    hist = h; histDev = d; histError = false;
  } catch(e) { histError = true; }
  drawHistory();
}

function drawHistory(){
  const box = document.getElementById("history");
  if (!box) return;
  box.innerHTML = historyPanel();
  bindActions(box);
  box.querySelectorAll("[data-hsort]").forEach(el => el.onclick = () => {
    histDesc = histSort === el.dataset.hsort ? !histDesc : !["name","ssid"].includes(el.dataset.hsort);
    histSort = el.dataset.hsort; drawHistory(); });
  box.querySelectorAll("[data-hapsort]").forEach(el => el.onclick = () => {
    const k = el.dataset.hapsort;
    hapDesc = hapSort === k ? !hapDesc : !["ssid","security","channel"].includes(k);
    hapSort = k; drawHistory(); });
  box.querySelectorAll("[data-hap]").forEach(el => el.onclick = () => {
    histAp = histAp === el.dataset.hap ? null : el.dataset.hap;
    if (histMacIn === "ap") histMac = histDev = null;   // szczegóły spod zamkniętej sieci znikają
    drawHistory(); });
  box.querySelectorAll("[data-hdays]").forEach(el => el.onclick = () => {
    histDays = el.dataset.hdays; histDev = null; drawHistory(); loadHistory(); });
  box.querySelectorAll("[data-hmac]").forEach(el => el.onclick = () => {
    const where = el.dataset.hin || "dev";
    if (histMac === el.dataset.hmac && histMacIn === where) histMac = null;
    else { histMac = el.dataset.hmac; histMacIn = where; }
    histDev = null; drawHistory(); loadHistory(); });
  // suwaki filtra sieci: przeciąganie odświeża liczniki, puszczenie przerysowuje tabelę
  box.querySelectorAll("[data-netsig]").forEach(el => {
    el.oninput = () => { apFilterSig = +el.value; updateNetFilterLabels(); };
    el.onchange = () => { apFilterSig = +el.value; drawHistory(); }; });
  box.querySelectorAll("[data-nethrs]").forEach(el => {
    el.oninput = () => { apFilterHours = +el.value; updateNetFilterLabels(); };
    el.onchange = () => { apFilterHours = +el.value; drawHistory(); }; });
  const vis = box.querySelector("#histvisits");
  if (vis) vis.ontoggle = () => { histVisitsOpen = vis.open; };
}

function bindActions(root){
  root.querySelectorAll("[data-act]").forEach(el => el.onclick = () => handleAction(el));
}

function savedPanel(saved){
  if (!saved.length) return `<div class="empty">Brak zapisanych sieci Wi-Fi.</div>`;
  const hasPass = saved.some(n => n.passwords.length);
  const toggle = hasPass
    ? `<div class="toolbar"><button id="toggle-pass">${showPass?'🙈 Ukryj hasła':'👁 Pokaż hasła'}</button></div>`
    : "";
  const nets = saved.map(n => {
    let pass;
    if (n.passwords.length === 1)
      pass = `<div class="row"><span class="k">Hasło</span><span class="v">${passCell(n.passwords[0])}</span></div>`;
    else if (n.passwords.length > 1)
      pass = `<div class="row"><span class="k">Hasła</span><span class="v">`+
             n.passwords.map(passCell).join("<br>")+`</span></div>`;
    else pass = row("Hasło", n.note || "—");
    return `<div class="net"><h3>${esc(n.ssid)}</h3>
      ${row("Aktywna na", n.devices.join(", ") || "—")}
      ${pass}
      <div class="cardbar">
        <button class="btn-sm" data-act="connect-saved" data-ssid="${esc(n.ssid)}">Połącz</button>
        <button class="btn-sm btn-danger" data-act="forget" data-ssid="${esc(n.ssid)}">Zapomnij</button>
      </div></div>`;
  }).join("");
  return toggle + nets;
}

let scanIface = null, scanBusy = false, scanResult = null;

function scanPanel(data){
  const ifaces = data.interfaces.map(d => d.iface);
  if (!scanIface && ifaces.length) scanIface = ifaces[0];
  const buttons = ifaces.map(i =>
    `<button class="scan-if ${i===scanIface?'':''}" data-if="${i}"
      style="${i===scanIface?'border-color:var(--accent);color:var(--accent)':''}">${esc(i)}</button>`
  ).join("");
  let body;
  if (scanBusy) body = `<div class="empty">Skanowanie przez ${esc(scanIface)}…</div>`;
  else if (!scanResult) body = `<div class="empty">Wybierz kartę i kliknij „Skanuj".</div>`;
  else if (scanResult.error) body = `<div class="empty">${esc(scanResult.error)}</div>`;
  else if (!scanResult.networks.length) body = `<div class="empty">Nie znaleziono sieci.</div>`;
  else body = `<table><thead><tr><th></th><th>SSID</th><th>Kanał</th>
      <th>Sygnał</th><th>Zabezpieczenia</th><th></th></tr></thead><tbody>` +
      scanResult.networks.map((n,i) => {
        const open = !n.security || n.security === "otwarta" || n.security === "--";
        const pw = open ? "" :
          `<input class="scanpass" id="pw-${i}" type="password" placeholder="hasło (jeśli nowa)">`;
        const act = `<td class="act">${pw}<button class="btn-sm" data-act="connect"
            data-if="${esc(scanIface)}" data-ssid="${esc(n.ssid)}" data-pw="pw-${i}"
            data-open="${open?1:0}">Połącz</button></td>`;
        return `<tr class="${n.inuse?'inuse':''}">
          <td>${n.inuse?'●':''}</td><td>${esc(n.ssid)}</td>
          <td>${esc(n.chan)}</td>
          <td class="sig">${n.signal}%</td>
          <td>${esc(n.security)}</td>${act}</tr>`;
      }).join("") +
      `</tbody></table>`;
  return `<div class="toolbar"><span class="muted">Karta:</span>${buttons}
      <button id="scan-go" ${scanBusy?'disabled':''}>🔍 Skanuj</button></div>${body}`;
}

async function doScan(){
  if (!scanIface) return;
  scanBusy = true; render(lastData);
  try {
    const r = await fetch("/api/scan?iface=" + encodeURIComponent(scanIface), {cache:"no-store"});
    scanResult = await r.json();
  } catch(e) { scanResult = {error:"błąd skanowania", networks:[]}; }
  scanBusy = false; render(lastData);
}

let toastTimer = null;
function showToast(msg, ok){
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.className = "show " + (ok ? "ok" : "err");
  t.onclick = () => { t.className = ""; };
  clearTimeout(toastTimer);
  // Błędy zostają dłużej (jest co czytać); sukcesy znikają szybciej.
  toastTimer = setTimeout(() => { t.className = ""; }, ok ? 4000 : 9000);
}

async function post(path, body){
  const r = await fetch(path, {method:"POST",
    headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)});
  return r.json();
}

async function handleAction(btn){
  const act = btn.dataset.act;
  btn.disabled = true;
  try {
    let res;
    if (act === "connect") {
      const field = document.getElementById(btn.dataset.pw);
      const pw = field ? field.value : "";   // puste = backend spróbuje zapisanego hasła
      showToast("Łączenie z „" + btn.dataset.ssid + "”…", true);
      res = await post("/api/connect",
        {iface: btn.dataset.if, ssid: btn.dataset.ssid, password: pw});
    } else if (act === "disconnect") {
      res = await post("/api/disconnect", {iface: btn.dataset.if});
    } else if (act === "connect-saved") {
      showToast("Włączanie profilu „" + btn.dataset.ssid + "”…", true);
      res = await post("/api/connect-saved", {ssid: btn.dataset.ssid});
    } else if (act === "forget") {
      if (!confirm("Usunąć zapisaną sieć „" + btn.dataset.ssid + "”? Hasło trzeba będzie wpisać ponownie.")) return;
      res = await post("/api/forget", {ssid: btn.dataset.ssid});
    } else if (act === "router-start") {
      if (!confirm("Uruchomić hotspot? wlan0 przestanie być klientem Wi-Fi i stanie się punktem dostępu.")) return;
      res = await post("/api/router", {action: "start"});
    } else if (act === "router-stop") {
      res = await post("/api/router", {action: "stop"});
    } else if (act === "router-reset") {
      if (!confirm("Zresetować i ponownie uruchomić hotspot?")) return;
      res = await post("/api/router", {action: "reset"});
    } else if (act === "monitor-start") {
      if (!confirm("Włączyć tryb monitor? " + btn.dataset.if + " rozłączy się z siecią Wi-Fi.")) return;
      res = await post("/api/monitor", {action: "start"});
    } else if (act === "monitor-stop") {
      showToast("Przywracanie zwykłego trybu…", true);
      res = await post("/api/monitor", {action: "stop"});
    } else if (act === "monitor-listen") {
      res = await post("/api/monitor",
        {action: "listen", band: btn.dataset.band, channel: btn.dataset.channel});
    } else if (act === "monitor-unlisten") {
      res = await post("/api/monitor", {action: "unlisten"});
    } else if (act === "record") {
      const m = lastData.monitor;
      if (!m.on && !confirm("Włączyć zapis? " + m.iface + " przejdzie w tryb monitor i rozłączy się z siecią Wi-Fi.")) return;
      showToast("Włączam zapis…", true);
      res = await post("/api/monitor", {action: "record"});
    } else if (act === "unrecord") {
      res = await post("/api/monitor", {action: "unrecord"});
    } else if (act === "hist-delete") {
      if (!confirm("Usunąć całą historię " + (btn.dataset.name || btn.dataset.mac) + "? Tego nie da się cofnąć.")) return;
      res = await post("/api/history", {action: "delete", mac: btn.dataset.mac});
      histMac = null;
    } else if (act === "hist-clear") {
      if (!confirm("Usunąć historię i nazwy wszystkich urządzeń? Tego nie da się cofnąć.")) return;
      res = await post("/api/history", {action: "clear"});
      histMac = null;
    } else if (act === "drop") {
      if (!confirm("Wyrzucić klienta " + btn.dataset.mac + " z hotspota?")) return;
      res = await post("/api/drop", {iface: btn.dataset.if, mac: btn.dataset.mac});
    }
    if (res) showToast(res.message, res.ok);
  } catch(e) {
    showToast("Błąd połączenia z panelem.", false);
  } finally {
    btn.disabled = false;
    refresh();
    if (active === "scan" && !scanBusy) doScan();
    if (active === "history") loadHistory();
  }
}

function render(data){
  lastData = data;
  document.getElementById("reg").textContent = data.reg && data.reg!=="-" ? "Region: "+data.reg : "";

  const tabs = [{id:"overview", label:"Przegląd"}];
  data.interfaces.forEach(d => tabs.push({id:d.iface, label:d.iface}));
  tabs.push({id:"router", label:"Router" + (data.router && data.router.running ? " ●" : "")});
  tabs.push({id:"scan", label:"Skaner sieci"});
  tabs.push({id:"monitor", label:"Monitor" + (data.monitor && data.monitor.listening ? " ●" : "")});
  tabs.push({id:"history", label:"Historia" + (data.monitor && data.monitor.rec ? " ●" : "")});
  tabs.push({id:"map3d", label:"Mapa 3D"});
  tabs.push({id:"logs", label:"Logi"});
  tabs.push({id:"saved", label:"Zapisane sieci"});
  if (!tabs.find(t => t.id === active)) active = "overview";

  document.getElementById("tabs").innerHTML = tabs.map(t =>
    `<div class="tab ${t.id===active?'active':''}" data-tab="${t.id}">${esc(t.label)}</div>`
  ).join("");

  let views = `<div class="view ${active==='overview'?'active':''}">
      <div class="grid">${data.interfaces.map(card).join("") ||
        '<div class="empty">Nie znaleziono interfejsów Wi-Fi.</div>'}</div></div>`;
  data.interfaces.forEach(d => {
    views += `<div class="view ${active===d.iface?'active':''}">
      <div class="grid">${card(d)}</div></div>`;
  });
  views += `<div class="view ${active==='router'?'active':''}">${routerPanel(data)}</div>`;
  views += `<div class="view ${active==='scan'?'active':''}">${scanPanel(data)}</div>`;
  views += `<div class="view ${active==='monitor'?'active':''}">${monitorPanel(data)}</div>`;
  views += `<div class="view ${active==='history'?'active':''}" id="history"></div>`;
  views += `<div class="view ${active==='logs'?'active':''}">${logsPanel()}</div>`;
  views += `<div class="view ${active==='saved'?'active':''}">${savedPanel(data.saved)}</div>`;
  document.getElementById("views").innerHTML = views;

  document.querySelectorAll(".tab").forEach(el =>
    el.onclick = () => { active = el.dataset.tab; window.history.replaceState(null, "", "#" + active); render(lastData); });
  const tp = document.getElementById("toggle-pass");
  if (tp) tp.onclick = () => { showPass = !showPass; render(lastData); };
  document.querySelectorAll(".scan-if").forEach(el =>
    el.onclick = () => { scanIface = el.dataset.if; render(lastData); });
  const sg = document.getElementById("scan-go");
  if (sg) sg.onclick = doScan;
  bindActions(document);
  document.querySelectorAll("[data-apsort]").forEach(el => el.onclick = () => {
    apDesc = apSort === el.dataset.apsort ? !apDesc : !["ssid","security","chan"].includes(el.dataset.apsort);
    apSort = el.dataset.apsort; render(lastData); });
  document.querySelectorAll("[data-ap]").forEach(el => el.onclick = e => {
    if (e.target.closest("button")) return;          // przycisk kanału ma własną akcję
    if (apAll) { apAll = false; lastData.monitor.aps.forEach(a => apOpen.add(a.mac)); }
    apOpen.delete(el.dataset.ap) || apOpen.add(el.dataset.ap); render(lastData); });
  document.querySelectorAll("[data-apall]").forEach(el => el.onclick = () => {
    apAll = !apAll; apOpen.clear(); render(lastData); });
  if (active === "history") { drawHistory(); if (Date.now() - histLoaded > 5000) loadHistory(); }
  show3d(active === "map3d");
  document.body.classList.toggle("ishist", active === "history");
  document.querySelectorAll("[data-log]").forEach(el =>
    el.onclick = () => { logName = el.dataset.log; logText = ""; render(lastData); loadLog(); });
  const lr = document.getElementById("log-refresh");
  if (lr) lr.onclick = loadLog;
  if (active === "logs") loadLog();
}

// Mapa 3D żyje poza #views, bo render() co odświeżenie podmienia całe #views.
// Moduł (Three.js) ładujemy dopiero przy pierwszym wejściu w zakładkę.
let map3d = null, map3dLoading = null;
function show3d(on){
  const box = document.getElementById("view3d");
  box.classList.toggle("active", on);
  document.body.classList.toggle("is3d", on);
  if (!on) { if (map3d) map3d.hide(); return; }
  if (map3d) { map3d.show(box); return; }
  if (!map3dLoading) map3dLoading = import("/static/map3d.js")
    .then(m => { map3d = m; if (active === "map3d") m.show(box); })
    .catch(e => { map3dLoading = null; box.textContent = "Nie udało się wczytać mapy 3D: " + e; });
}

async function refresh(){
  try {
    const r = await fetch("/api/data", {cache:"no-store"});
    const data = await r.json();
    // Na skanerze/logach nie przerysowuj całości (skaner: hasło pod palcami;
    // logi: skok przewijania). Log odświeżamy osobno, bez reset scrolla.
    if (!lastData) render(data);                       // pierwsze wczytanie rysuje zawsze
    else if (active === "scan") { lastData = data; }
    else if (active === "logs") { lastData = data; loadLog(); }
    else if (active === "history") { lastData = data; if (Date.now() - histLoaded > 30000) loadHistory(); }
    else if (active === "map3d") { lastData = data; }   // mapa sama odświeża swoje dane
    else render(data);
    document.getElementById("dot").classList.remove("stale");
    document.getElementById("stamp").textContent =
      "zaktualizowano " + new Date().toLocaleTimeString("pl-PL");
  } catch(e) {
    document.getElementById("dot").classList.add("stale");
    document.getElementById("stamp").textContent = "brak połączenia z panelem…";
  }
}
refresh();
setInterval(refresh, 5000);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
            pass  # klient rozłączył się w trakcie — nic nie logujemy

    def _send(self, body, ctype, headers=None):
        binary = isinstance(body, bytes)
        data = body if binary else body.encode("utf-8")
        try:
            self.send_response(200)
            self.send_header("Content-Type", ctype if binary else ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            # Przeglądarka zamknęła połączenie (np. odświeżenie strony) zanim
            # skończyliśmy wysyłać — nieszkodliwe, ignorujemy.
            pass

    def _send_static(self, rel):
        """Plik z katalogu static/ (Three.js, mapa 3D) — nic spoza niego."""
        path = os.path.realpath(os.path.join(STATIC_DIR, rel))
        ctype = STATIC_TYPES.get(os.path.splitext(path)[1])
        if not path.startswith(os.path.realpath(STATIC_DIR) + os.sep) or not ctype or not os.path.isfile(path):
            self.send_error(404)
            return
        with open(path, "rb") as f:
            data = f.read()
        try:
            self.send_response(200)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            # Three.js ma ~2 MB, a przez hotspot to czuć — niech przeglądarka trzyma go godzinę;
            # własne pliki zawsze świeże, żeby poprawki było widać od razu
            three = path.startswith(os.path.join(os.path.realpath(STATIC_DIR), "three") + os.sep)
            self.send_header("Cache-Control", "max-age=3600" if three else "no-cache")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/data":
            self._send(json.dumps(collect()), "application/json")
        elif parsed.path == "/api/scan":
            q = parse_qs(parsed.query)
            iface = (q.get("iface") or [""])[0]
            if iface not in wifi_interfaces():
                self.send_error(400, "nieznany interfejs")
                return
            self._send(json.dumps(scan(iface)), "application/json")
        elif parsed.path == "/api/log":
            q = parse_qs(parsed.query)
            name = (q.get("name") or [""])[0]
            if name not in LOG_FILES:
                self.send_error(400, "nieznany log")
                return
            self._send(json.dumps(read_log(name)), "application/json")
        elif parsed.path == "/api/history.db":
            name = time.strftime("historia-wifi-%Y-%m-%d.db")
            self._send(history.snapshot(), "application/vnd.sqlite3",
                       {"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})
        elif parsed.path in ("/api/history", "/api/history/device"):
            q, now = parse_qs(parsed.query), int(time.time())
            since = history_since(q, now)
            with history.connect() as con:
                if parsed.path.endswith("device"):
                    data = history.details(con, (q.get("mac") or [""])[0], since, now)
                else:
                    data = history.overview(con, since, now, recorder.read_state() is not None)
            self._send(json.dumps(data), "application/json")
        elif parsed.path in ("/", "/index.html"):
            self._send(PAGE, "text/html")
        elif parsed.path.startswith("/static/"):
            self._send_static(parsed.path[len("/static/"):])
        else:
            self.send_error(404)

    def do_POST(self):
        parsed = urlparse(self.path)
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or "{}")
        except (ValueError, OSError):
            self.send_error(400, "nieprawidłowe dane")
            return

        iface = body.get("iface", "")
        ssid = body.get("ssid", "")
        password = body.get("password", "")

        if parsed.path == "/api/connect":
            if iface not in wifi_interfaces():
                result = {"ok": False, "message": "nieznany interfejs"}
            else:
                result = act_connect(iface, ssid, password)
        elif parsed.path == "/api/disconnect":
            if iface not in (wifi_interfaces() + eth_interfaces()):
                result = {"ok": False, "message": "nieznany interfejs"}
            else:
                result = act_disconnect(iface)
        elif parsed.path == "/api/connect-saved":
            result = act_connect_saved(ssid)
        elif parsed.path == "/api/forget":
            result = act_forget(ssid)
        elif parsed.path == "/api/router":
            result = act_router(body.get("action", ""))
        elif parsed.path == "/api/monitor":
            result = act_monitor(body)
        elif parsed.path == "/api/history":
            result = act_history(body)
        elif parsed.path == "/api/drop":
            result = act_drop(iface or "wlan0", body.get("mac", ""))
        else:
            self.send_error(404)
            return

        self._send(json.dumps(result), "application/json")


def main():
    ap = argparse.ArgumentParser(description="Lokalny panel Wi-Fi dla Raspberry Pi.")
    ap.add_argument("--host", default="127.0.0.1", help="adres nasłuchu (domyślnie 127.0.0.1)")
    ap.add_argument("--port", type=int, default=8080, help="port (domyślnie 8080)")
    args = ap.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Panel Wi-Fi: http://{args.host}:{args.port}  (Ctrl+C aby zatrzymać)")

    def on_signal(*_):
        raise KeyboardInterrupt

    # Także przy kill i zamknięciu terminala trzeba ubić airodump-ng w tle.
    for sig in (signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(sig) != signal.SIG_IGN:
            signal.signal(sig, on_signal)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nZatrzymano.")
    finally:
        capture_stop()


if __name__ == "__main__":
    main()
