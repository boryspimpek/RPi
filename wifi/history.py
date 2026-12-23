"""Historia urządzeń: baza SQLite, łączenie odczytów w wizyty, statystyki.

Zapisujemy wszystkie słyszane urządzenia i sieci — bez podziału na „moje”
i cudze. Każdy klient ma własną historię wizyt i sygnału; o okolicy trzymamy
dodatkowo zbiorcze liczby na godzinę (same liczby, bez adresów).
Wszystkie czasy to sekundy epoki (UTC); na godziny lokalne przelicza odczyt.
"""

import bisect
import os
import sqlite3
import tempfile
import time
from contextlib import contextmanager

import devtype

DATA_DIR = os.environ.get("WIFI_PANEL_DIR") or os.path.expanduser("~/.local/share/wifi-panel")
VISIT_GAP = int(os.environ.get("WIFI_VISIT_GAP") or 900)  # tyle ciszy kończy wizytę (uśpione telefony milkną na 10–13 min)
LISTEN_GAP = 60           # krótsza przerwa w nasłuchu (restart airodump-ng) się nie liczy
SIGNAL_BUCKET = 300
GRID_DAYS = 31            # najwięcej dni na mapie godzin
OUI_FILE = "/usr/share/ieee-data/oui.txt"

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    mac TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '', first_seen INTEGER, last_seen INTEGER);
CREATE TABLE IF NOT EXISTS visits (
    id INTEGER PRIMARY KEY, mac TEXT NOT NULL, bssid TEXT NOT NULL,
    start INTEGER NOT NULL, end INTEGER NOT NULL,
    detections INTEGER NOT NULL, packets INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS idx_visits ON visits (mac, end);
CREATE TABLE IF NOT EXISTS signal (
    mac TEXT, bucket INTEGER, min INTEGER, max INTEGER, sum INTEGER, n INTEGER,
    PRIMARY KEY (mac, bucket)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS listening (
    id INTEGER PRIMARY KEY, start INTEGER NOT NULL, end INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS aps (
    bssid TEXT PRIMARY KEY, ssid TEXT NOT NULL, channel INTEGER, security TEXT,
    first_seen INTEGER, last_seen INTEGER);
CREATE TABLE IF NOT EXISTS ap_signal (
    bssid TEXT, hour INTEGER, min INTEGER, max INTEGER, sum INTEGER, n INTEGER,
    PRIMARY KEY (bssid, hour)) WITHOUT ROWID;
-- channel 0 = suma urządzeń z całej okolicy (liczba sieci jest przy kanałach)
CREATE TABLE IF NOT EXISTS surroundings (
    hour INTEGER, channel INTEGER, networks INTEGER, devices INTEGER, signal REAL,
    PRIMARY KEY (hour, channel)) WITHOUT ROWID;
"""


@contextmanager
def connect(path=None):
    """Połączenie na czas bloku: zatwierdza przy sukcesie, zawsze zamyka."""
    if path is None:
        os.makedirs(DATA_DIR, mode=0o700, exist_ok=True)
        path = os.path.join(DATA_DIR, "history.db")
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))  # WAL dziedziczy prawa
    con = sqlite3.connect(path, timeout=30)
    try:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")  # oszczędza kartę SD
        con.execute("PRAGMA secure_delete=ON")
        con.executescript(SCHEMA)
        with con:
            yield con
    finally:
        con.close()


def snapshot(path=None):
    """Spójna kopia całej bazy jako bajty (backup SQLite: także to, co jeszcze w pliku WAL)."""
    os.makedirs(DATA_DIR, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(suffix=".db", dir=DATA_DIR)   # 0600, obok bazy
    os.close(fd)
    try:
        with connect(path) as con:
            dst = sqlite3.connect(tmp)
            try:
                con.backup(dst)
            finally:
                dst.close()
        with open(tmp, "rb") as f:
            return f.read()
    finally:
        os.unlink(tmp)


# ---- zapis ----

def mark_listening(con, start, end):
    """Dopisuje czas nasłuchu, przedłużając ostatni okres, jeśli przerwa była krótka."""
    row = con.execute("SELECT id, end FROM listening ORDER BY end DESC LIMIT 1").fetchone()
    if row and start - row["end"] <= LISTEN_GAP:
        con.execute("UPDATE listening SET end = MAX(end, ?) WHERE id = ?", (end, row["id"]))
    else:
        con.execute("INSERT INTO listening (start, end) VALUES (?, ?)", (start, end))


def record(con, readings):
    """Zapisuje odczyty {mac, bssid, last, signal, packets}; packets = przyrost."""
    for r in sorted(readings, key=lambda r: r["last"]):
        mac, t = r["mac"], r["last"]
        con.execute(
            "INSERT INTO devices (mac, first_seen, last_seen) VALUES (?, ?, ?) "
            "ON CONFLICT (mac) DO UPDATE SET last_seen = MAX(last_seen, excluded.last_seen)",
            (mac, t, t))
        visit = con.execute("SELECT id, end FROM visits WHERE mac = ? ORDER BY end DESC LIMIT 1",
                            (mac,)).fetchone()
        if visit and t - visit["end"] <= VISIT_GAP:
            # odczyt bez połączenia (telefon tylko szuka sieci) nie kasuje zapamiętanej sieci
            con.execute("UPDATE visits SET end = MAX(end, ?), bssid = CASE WHEN ? = '' THEN bssid ELSE ? END, "
                        "detections = detections + 1, packets = packets + ? WHERE id = ?",
                        (t, r["bssid"], r["bssid"], r["packets"], visit["id"]))
        else:
            con.execute("INSERT INTO visits (mac, bssid, start, end, detections, packets) "
                        "VALUES (?, ?, ?, ?, 1, ?)", (mac, r["bssid"], t, t, r["packets"]))
        s = r["signal"]
        if s is not None:
            con.execute(
                "INSERT INTO signal VALUES (?, ?, ?, ?, ?, 1) ON CONFLICT (mac, bucket) DO UPDATE SET "
                "min = MIN(min, excluded.min), max = MAX(max, excluded.max), "
                "sum = sum + excluded.sum, n = n + 1",
                (mac, t - t % SIGNAL_BUCKET, s, s, s))


def record_aps(con, aps):
    """Zapisuje odczyty sieci {mac, ssid, chan, security, last, signal}.
    Zapisujemy każdą słyszaną sieć, także hotspoty z telefonów (ich losowy adres
    może tworzyć wiele jednorazowych wpisów)."""
    for a in aps:
        t, s = a["last"], a["signal"]
        con.execute(
            "INSERT INTO aps VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (bssid) DO UPDATE SET "
            "ssid = CASE WHEN excluded.ssid = '' THEN ssid ELSE excluded.ssid END, "
            "channel = COALESCE(excluded.channel, channel), "
            "security = CASE WHEN excluded.security = '-' THEN security ELSE excluded.security END, "
            "last_seen = MAX(last_seen, excluded.last_seen)",
            (a["mac"], a["ssid"], a["chan"], a["security"], t, t))
        if s is not None:
            con.execute(
                "INSERT INTO ap_signal VALUES (?, ?, ?, ?, ?, 1) ON CONFLICT (bssid, hour) DO UPDATE SET "
                "min = MIN(min, excluded.min), max = MAX(max, excluded.max), "
                "sum = sum + excluded.sum, n = n + 1", (a["mac"], t - t % 3600, s, s, s))


class Surroundings:
    """Liczy okolicę w pamięci i po pełnej godzinie oddaje same liczby (bez adresów)."""

    def __init__(self):
        self.hour = None
        self._reset()

    def _reset(self):
        self.devices, self.channels = set(), {}

    def add(self, con, now, aps, clients):
        hour = int(now) - int(now) % 3600
        if hour != self.hour:
            self.flush(con)
            self.hour = hour
        # CSV pamięta też dawno niewidziane — liczymy tylko słyszane w tej godzinie
        aps = [a for a in aps if (a["last"] or 0) >= hour]
        clients = [c for c in clients if (c["last"] or 0) >= hour]
        for a in aps:
            if a["chan"]:
                # najlepszy sygnał każdej sieci, żeby powtórne odczyty nie ważyły więcej
                nets = self.channels.setdefault(a["chan"], {})
                nets[a["mac"]] = max(nets.get(a["mac"], -999), a["signal"] or -999)
        self.devices.update(c["mac"] for c in clients)

    def flush(self, con):
        if self.hour is None or not (self.channels or self.devices):
            return
        rows = [(self.hour, 0, sum(map(len, self.channels.values())), len(self.devices), None)]
        for chan, nets in self.channels.items():
            known = [s for s in nets.values() if s > -999]
            rows.append((self.hour, chan, len(nets), None,
                         sum(known) / len(known) if known else None))
        # po restarcie w tej samej godzinie zostaje pełniejszy z pomiarów
        con.executemany(
            "INSERT INTO surroundings VALUES (?, ?, ?, ?, ?) ON CONFLICT (hour, channel) DO UPDATE SET "
            "networks = MAX(networks, excluded.networks), devices = MAX(devices, excluded.devices), "
            "signal = COALESCE(excluded.signal, signal)", rows)
        self._reset()


def set_name(con, mac, name):
    return con.execute("UPDATE devices SET name = ? WHERE mac = ?", (name, mac)).rowcount > 0


def delete_device(con, mac):
    for table in ("visits", "signal", "devices"):
        con.execute(f"DELETE FROM {table} WHERE mac = ?", (mac,))


def clear(con):
    """Kasuje całą historię i nazwy urządzeń."""
    for table in ("visits", "signal", "devices", "aps", "ap_signal", "listening", "surroundings"):
        con.execute(f"DELETE FROM {table}")


# ---- odczyt ----

class Listening:
    """Ile z danego przedziału faktycznie trwał nasłuch."""

    def __init__(self, con, since, now):
        self.rows = [(max(r["start"], since), min(r["end"], now)) for r in con.execute(
            "SELECT start, end FROM listening WHERE end > ? AND start < ? ORDER BY start", (since, now))]
        self.ends = [e for _, e in self.rows]

    def covered(self, a, b):
        total = 0
        for i in range(bisect.bisect_right(self.ends, a), len(self.rows)):
            start, end = self.rows[i]
            if start >= b:
                break
            total += max(0, min(end, b) - max(start, a))
        return total

    def total(self):
        return sum(e - s for s, e in self.rows)

    def slots(self):
        """Liczba 5-minutowych przedziałów sygnału, w których choć chwilę trwał nasłuch."""
        slots = set()
        for start, end in self.rows:
            slots.update(range(start - start % SIGNAL_BUCKET, max(end, start + 1), SIGNAL_BUCKET))
        return len(slots)

    def hours(self):
        """Liczba pełnych godzin zegarowych, w których choć chwilę trwał nasłuch."""
        hours = set()
        for start, end in self.rows:
            hours.update(range(start - start % 3600, max(end, start + 1), 3600))  # koniec wyłącznie
        return len(hours)

    def days(self):
        """Liczba dni kalendarzowych z nasłuchem."""
        days = set()
        for start, end in self.rows:
            for t in (*range(start, end, 3600), end):
                days.add(time.localtime(t)[:3])
        return len(days)


_VENDORS = None


def vendor(mac):
    """(producent, czy MAC jest losowy). Producent pusty bez pakietu ieee-data."""
    global _VENDORS
    if int(mac[:2], 16) & 2:
        return "", True
    if _VENDORS is None:
        table = {}
        try:
            with open(OUI_FILE, encoding="utf-8", errors="replace") as f:
                for line in f:
                    if "(hex)" in line:
                        prefix, _, name = line.partition("(hex)")
                        table[prefix.strip().replace("-", ":")] = name.strip()
        except OSError:
            pass
        _VENDORS = table
    return _VENDORS.get(mac[:8].upper(), ""), False


def _mean(values):
    return sum(values) / len(values) if values else None


def devices(con, since, now, recording):
    heard = Listening(con, since, now)
    slots, days = heard.slots(), heard.days()
    # slots: w ilu 5-minutówkach słyszano urządzenie; obecność = to / 5-minutówki z nasłuchem
    # (jak mapa „Kiedy jest”, niezależnie od progu wizyty)
    signal = {r["mac"]: r for r in con.execute(
        "SELECT mac, SUM(sum) * 1.0 / SUM(n) AS avg, MIN(min) AS min, MAX(max) AS max, COUNT(*) AS slots "
        "FROM signal WHERE bucket > ? GROUP BY mac", (since - SIGNAL_BUCKET,))}
    ssids = {r["bssid"]: r["ssid"] for r in con.execute("SELECT bssid, ssid FROM aps")}
    tails = {}   # do rozpoznania routera pracującego jako klient innej sieci
    for bssid, ssid in ssids.items():
        tails.setdefault(bssid[6:14], []).append((bssid, ssid))
    visits = {}
    for v in con.execute("SELECT * FROM visits WHERE end >= ? ORDER BY start", (since,)):
        visits.setdefault(v["mac"], []).append(v)

    out = []
    for d in con.execute("SELECT * FROM devices"):
        vs = visits.get(d["mac"])
        if not vs:
            continue
        stays = [v["end"] - v["start"] for v in vs]
        # sieć = ostatnia znana; wizyta bez połączenia (tylko szukał sieci) jej nie zmienia
        bssid = next((v["bssid"] for v in reversed(vs) if v["bssid"]), "")
        # Przerwa liczy się tylko, gdy przez cały ten czas trwał nasłuch.
        gaps = [b["start"] - a["end"] for a, b in zip(vs, vs[1:])
                if heard.covered(a["end"], b["start"]) >= b["start"] - a["end"] - LISTEN_GAP]
        # odczyty na minutę z wizyt trwających co najmniej minutę (jak w szczegółach)
        long = [v for v in vs if v["end"] - v["start"] >= 60]
        rate = (sum(v["detections"] for v in long) * 60 / sum(v["end"] - v["start"] for v in long)
                if long else None)
        sig = signal.get(d["mac"])
        name, random = vendor(d["mac"])
        out.append({
            "mac": d["mac"], "name": d["name"], "vendor": name, "random": random,
            "ssid": ssids.get(bssid, ""), "bssid": bssid,
            "now": recording and now - vs[-1]["end"] <= VISIT_GAP,
            "first": d["first_seen"], "last": d["last_seen"],
            "visits": len(vs), "per_day": len(vs) / days if days else None,
            "stay_avg": _mean(stays), "stay_max": max(stays),
            "gap_avg": _mean(gaps), "gap_max": max(gaps, default=None),
            "share": min(1, sig["slots"] / slots) if slots and sig else (0 if slots else None),
            "packets": sum(v["packets"] for v in vs), "rate": rate,
            "sig_avg": sig and sig["avg"], "sig_min": sig and sig["min"], "sig_max": sig and sig["max"],
        })
        out[-1]["twin"] = devtype.twin_ap(d["mac"], tails)
        out[-1]["kind"] = devtype.guess(out[-1], sum(stays), out[-1]["twin"])
    return out


def networks(con, since):
    """Wszystkie słyszane sieci w okresie. Urządzenia dołącza dopiero widok.
    signal to średni sygnał, signal_max najmocniejszy (lepszy wskaźnik bliskości),
    hours to liczba różnych godzin, w których sieć była słyszana (regularność)."""
    out = []
    for r in con.execute(
            "SELECT a.*, SUM(s.sum) * 1.0 / SUM(s.n) AS signal, MAX(s.max) AS signal_max, "
            "COUNT(s.hour) AS hours FROM aps a "
            "LEFT JOIN ap_signal s ON s.bssid = a.bssid AND s.hour >= ? "
            "WHERE a.last_seen >= ? GROUP BY a.bssid", (since - 3600, since)):
        out.append({**dict(r), "vendor": vendor(r["bssid"])[0]})
    return out


def overview(con, since, now, recording):
    heard = Listening(con, since, now)
    channels = [dict(r) for r in con.execute(
        "SELECT channel, AVG(networks) AS networks, AVG(signal) AS signal FROM surroundings "
        "WHERE hour >= ? AND channel > 0 GROUP BY channel ORDER BY channel", (since,))]
    hours = {}
    for r in con.execute("SELECT hour, devices FROM surroundings WHERE hour >= ? AND channel = 0", (since,)):
        hours.setdefault(time.localtime(r["hour"]).tm_hour, []).append(r["devices"])
    # obecność sieci: w ilu godzinach z nasłuchem była słyszana (sygnał sieci jest godzinowy)
    aps, listened_hours = networks(con, since), heard.hours()
    for a in aps:
        a["share"] = min(1, a["hours"] / listened_hours) if listened_hours else None
    return {"now": now, "listened": heard.total(),
            "devices": devices(con, since, now, recording),
            "channels": channels, "aps": aps,
            "hours": [_mean(hours.get(h, [])) for h in range(24)]}


def details(con, mac, since, now):
    rows = [dict(r) for r in con.execute(
        "SELECT start, end, packets, detections, bssid FROM visits WHERE mac = ? AND end >= ? ORDER BY start",
        (mac, since))]
    heard = Listening(con, since, now)
    # Mapa godzin z 5-minutowych przedziałów sygnału (niezależna od progu wizyty):
    # na godzinę [przedziały, w których słyszano urządzenie, przedziały z nasłuchem, odczyty].
    grid = {}
    if heard.rows:
        begin = max(heard.rows[0][0], now - GRID_DAYS * 86400)
        begin -= begin % SIGNAL_BUCKET
        slots = {r["bucket"]: r["n"] for r in con.execute(
            "SELECT bucket, n FROM signal WHERE mac = ? AND bucket >= ?", (mac, begin))}
        for b in range(begin, now + 1, SIGNAL_BUCKET):
            listened = heard.covered(b, min(b + SIGNAL_BUCKET, now)) > 0
            n = slots.get(b, 0)
            if not listened and not n:
                continue
            t = time.localtime(b)
            day = grid.setdefault(time.strftime("%Y-%m-%d", t), [[0, 0, 0] for _ in range(24)])
            cell = day[t.tm_hour]
            cell[0] += n > 0
            cell[1] += listened or n > 0   # odczyt dowodzi nasłuchu, nawet tuż przed jego zapisem
            cell[2] += n
        grid = dict(sorted(grid.items()))

    ssids = {r["bssid"]: r["ssid"] for r in con.execute("SELECT bssid, ssid FROM aps")}
    for r in rows:
        r["ssid"] = ssids.get(r.pop("bssid"), "")
    return {"mac": mac, "visits": rows[::-1][:50], "visit_count": len(rows),
            "grid": [{"day": d, "hours": h} for d, h in grid.items()]}
