"""Nasłuch airodump-ng w tle (przez monitor.sh) — wspólny dla panelu i rejestratora.

CSV jest tylko plikiem przejściowym: airodump-ng nadpisuje go co 2 s bieżącym
stanem, a po zakończeniu nasłuchu katalog tymczasowy jest usuwany.
"""

import os
import re
import shutil
import subprocess
import tempfile
import time

MONITOR_SH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "monitor.sh")
MONITOR_IFACE = os.environ.get("MONITOR_IFACE") or "wlan1"  # jak w monitor.sh
DIR_PREFIX = "wifi-monitor-"


def iface_mode():
    """Tryb karty do nasłuchu ("monitor", "managed"…); pusty, gdy jej nie ma."""
    try:
        out = subprocess.run(["iw", "dev", MONITOR_IFACE, "info"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""
    m = re.search(r"type\s+(\S+)", out)
    return m.group(1) if m else ""


def cmdline(pid):
    try:
        with open(f"/proc/{int(pid)}/cmdline", "rb") as f:
            return f.read().replace(b"\0", b" ").decode("utf-8", "replace")
    except (OSError, TypeError, ValueError):
        return ""  # nie ma procesu (u zombie plik jest pusty)


def kill_group(pgid, sig):
    # airodump-ng działa jako root, więc całą grupę kończymy przez sudo
    subprocess.run(["sudo", "kill", sig, "--", f"-{pgid}"], capture_output=True, timeout=10)


class Capture:
    def __init__(self):
        self.proc = None
        self.dir = ""
        self.label = ""

    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def start(self, opts, label):
        """Uruchamia nasłuch; zwraca pusty tekst albo opis błędu."""
        self.stop()
        self.dir = tempfile.mkdtemp(prefix=DIR_PREFIX)
        self.label = label
        out_path = os.path.join(self.dir, "out.log")
        try:
            with open(out_path, "w") as out:
                self.proc = subprocess.Popen(
                    [MONITOR_SH, "show", *opts, "--background", "1",
                     "--write-interval", "2", "--output-format", "csv",
                     "-w", os.path.join(self.dir, "cap")],
                    stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                    start_new_session=True)
        except OSError as e:
            self.stop()
            return str(e)
        try:
            self.proc.wait(timeout=1.5)  # zakończył się od razu = błąd
        except subprocess.TimeoutExpired:
            return ""
        with open(out_path, encoding="utf-8", errors="replace") as f:
            text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", f.read()).strip()
        self.stop()
        if "usage:" in text:  # odrzucone opcje: zamiast powodu jest cała pomoc
            return f"airodump-ng odrzucił ustawienie: {label}"
        return text or "airodump-ng nie wystartował"

    def stop(self):
        if self.running():
            for sig in ("-TERM", "-KILL"):
                kill_group(self.proc.pid, sig)
                try:
                    self.proc.wait(timeout=3)
                    break
                except subprocess.TimeoutExpired:
                    continue
        if self.dir:
            shutil.rmtree(self.dir, ignore_errors=True)
        self.proc, self.dir, self.label = None, "", ""


def read_capture(directory):
    """(punkty dostępowe, klienci) z katalogu nasłuchu; puste, zanim powstanie plik."""
    try:
        with open(os.path.join(directory, "cap-01.csv"),
                  encoding="utf-8", errors="replace", newline="") as f:
            return parse(f.read())
    except FileNotFoundError:
        return [], []


def parse(text):
    """CSV z airodump-ng: tabela punktów dostępowych, potem tabela klientów."""
    now = time.time()

    def num(v):
        try:
            return int(v)
        except ValueError:
            return 0

    def common(f, power):
        try:
            last = int(time.mktime(time.strptime(f[2].strip(), "%Y-%m-%d %H:%M:%S")))
        except (ValueError, OverflowError):
            last = None
        pwr = num(f[power])
        return {"mac": f[0].strip(), "last": last,
                "age": None if last is None else max(0, int(now - last)),
                "signal": pwr if pwr < -1 else None}  # -1 = karta nie zna sygnału

    aps, clients, section = [], [], None
    for line in text.split("\n"):
        line = line.rstrip("\r")
        if line.startswith("BSSID,"):
            section = "ap"
        elif line.startswith("Station MAC,"):
            section = "client"
        elif section == "ap":
            f = line.split(",", 13)  # nazwa sieci może zawierać przecinki
            if len(f) < 14:
                continue
            chan = num(f[3])
            aps.append({**common(f, 8), "ssid": f[13].rpartition(",")[0].strip(" \0"),
                        "chan": chan if chan > 0 else None,
                        "security": f[5].strip() or "-",
                        "beacons": num(f[9]), "data": num(f[10])})
        elif section == "client":
            f = line.split(",", 6)
            if len(f) < 7:
                continue
            bssid = f[5].strip()
            clients.append({**common(f, 3), "packets": num(f[4]),
                            "bssid": "" if bssid.startswith("(") else bssid,
                            "probes": f[6].strip()})
    names = {a["mac"]: a["ssid"] for a in aps}
    for c in clients:
        c["ssid"] = names.get(c["bssid"], "")
    for a in aps:
        a["clients"] = sum(c["bssid"] == a["mac"] for c in clients)
    for rows in (aps, clients):
        rows.sort(key=lambda x: -999 if x["signal"] is None else x["signal"], reverse=True)
    return aps, clients
