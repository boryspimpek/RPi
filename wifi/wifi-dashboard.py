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
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
import subprocess

PING_TARGET = "1.1.1.1"
_STATIC = {}  # cache rzeczy, które się nie zmieniają (pasma, firmware)
ROUTER_DIR = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "router"))
IW = "/usr/sbin/iw" if os.path.exists("/usr/sbin/iw") else "iw"
LEASES = "/var/lib/misc/dnsmasq.leases"
LOG_FILES = {
    "hostapd": os.path.join(ROUTER_DIR, "logs", "hostapd.log"),
    "dnsmasq": os.path.join(ROUTER_DIR, "logs", "dnsmasq.log"),
    "panel-start": os.path.join(ROUTER_DIR, "logs", "panel-start.log"),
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


def find_saved_psk(ssid):
    """Szuka zapisanego hasła dla danego SSID we WSZYSTKICH profilach
    (na Raspberry każda karta ma własny profil, ale hasło zwykle to samo)."""
    if not have("nmcli"):
        return ""

    def nm(*args, secret=False):
        extra = ["--show-secrets"] if secret else []
        return run("nmcli", "--escape", "no", *extra, *args).rstrip("\n")

    for line in nm("-t", "-f", "UUID,TYPE", "connection", "show").splitlines():
        uuid, _, kind = line.partition(":")
        if kind not in ("wifi", "802-11-wireless"):
            continue
        if nm("-g", "802-11-wireless.ssid", "connection", "show", "uuid", uuid) != ssid:
            continue
        psk = nm("-g", "802-11-wireless-security.psk",
                 "connection", "show", "uuid", uuid, secret=True)
        if psk and psk not in ("--", "<hidden>"):
            return psk
    return ""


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

    typed = bool(password)
    uuid = find_saved_profile(ssid, iface)

    # Sieć znana i bez nowego hasła: aktywuj istniejący profil na tej karcie.
    # (Dodawanie hasła do istniejącego profilu przez „dev wifi connect” wywala
    #  błąd key-mgmt, dlatego tu używamy „con up”.)
    if uuid and not typed:
        rc, out, err = run_full("nmcli", "con", "up", "uuid", uuid, "ifname", iface)
        if rc == 0:
            return {"ok": True, "message": f"Połączono {iface} z „{ssid}” (zapisany profil)."}

    # Nowa sieć (lub podano nowe hasło): utwórz/odśwież połączenie.
    pw = password or find_saved_psk(ssid)
    cmd = ["nmcli", "dev", "wifi", "connect", ssid, "ifname", iface]
    if pw:
        cmd += ["password", pw]
    rc, out, err = run_full(*cmd)
    res = _nm_ok(rc, out, err, f"Połączono {iface} z „{ssid}”.")
    if not res["ok"] and re.search(r"secret|key-mgmt|802-11-wireless-security|password",
                                   err or "", re.I):
        res["message"] = ("Ta sieć wymaga hasła, a nie mam go zapisanego — "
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
  td.sig { font-variant-numeric:tabular-nums; }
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
</style>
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
<div id="toast"></div>
<script>
let active = "overview";
let showPass = false;
let lastData = null;
const history = {};        // iface -> [signal_val, ...]
const rateState = {};      // iface -> {rx, tx, t}
const HIST_MAX = 30;

function esc(s){ return String(s).replace(/[&<>]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;'}[c])); }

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
              ["panel-start","Start z panelu"], ["hotspot-check","Autostart"]];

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
  }
}

function render(data){
  lastData = data;
  document.getElementById("reg").textContent = data.reg && data.reg!=="-" ? "Region: "+data.reg : "";

  const tabs = [{id:"overview", label:"Przegląd"}];
  data.interfaces.forEach(d => tabs.push({id:d.iface, label:d.iface}));
  tabs.push({id:"router", label:"Router" + (data.router && data.router.running ? " ●" : "")});
  tabs.push({id:"scan", label:"Skaner sieci"});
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
  views += `<div class="view ${active==='logs'?'active':''}">${logsPanel()}</div>`;
  views += `<div class="view ${active==='saved'?'active':''}">${savedPanel(data.saved)}</div>`;
  document.getElementById("views").innerHTML = views;

  document.querySelectorAll(".tab").forEach(el =>
    el.onclick = () => { active = el.dataset.tab; render(lastData); });
  const tp = document.getElementById("toggle-pass");
  if (tp) tp.onclick = () => { showPass = !showPass; render(lastData); };
  document.querySelectorAll(".scan-if").forEach(el =>
    el.onclick = () => { scanIface = el.dataset.if; render(lastData); });
  const sg = document.getElementById("scan-go");
  if (sg) sg.onclick = doScan;
  document.querySelectorAll("[data-act]").forEach(el =>
    el.onclick = () => handleAction(el));
  document.querySelectorAll("[data-log]").forEach(el =>
    el.onclick = () => { logName = el.dataset.log; logText = ""; render(lastData); loadLog(); });
  const lr = document.getElementById("log-refresh");
  if (lr) lr.onclick = loadLog;
  if (active === "logs") loadLog();
}

async function refresh(){
  try {
    const r = await fetch("/api/data", {cache:"no-store"});
    const data = await r.json();
    // Na skanerze/logach nie przerysowuj całości (skaner: hasło pod palcami;
    // logi: skok przewijania). Log odświeżamy osobno, bez reset scrolla.
    if (active === "scan") { lastData = data; }
    else if (active === "logs") { lastData = data; loadLog(); }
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

    def _send(self, body, ctype):
        data = body.encode("utf-8")
        try:
            self.send_response(200)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            # Przeglądarka zamknęła połączenie (np. odświeżenie strony) zanim
            # skończyliśmy wysyłać — nieszkodliwe, ignorujemy.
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
        elif parsed.path in ("/", "/index.html"):
            self._send(PAGE, "text/html")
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
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nZatrzymano.")


if __name__ == "__main__":
    main()
