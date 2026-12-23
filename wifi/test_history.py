"""Testy: python3 -m unittest test_history (z katalogu wifi/)."""

import os
import sqlite3
import tempfile
import time
import unittest

import airodump
import devtype
import history

OWN, OTHER = "AA:00:00:00:00:01", "BB:00:00:00:00:02"
PHONE, STRANGER = "10:00:00:00:00:AA", "10:00:00:00:00:BB"
T0 = int(time.mktime((2026, 12, 10, 22, 0, 0, 0, 0, -1)))
GAP = history.VISIT_GAP


def reading(t, mac=PHONE, bssid=OWN, signal=-50, packets=1):
    return {"mac": mac, "bssid": bssid, "last": t, "signal": signal, "packets": packets}


class HistoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "t.db")

    def db(self):
        return history.connect(self.path)

    def device(self, con, now, since=0):
        return history.devices(con, since, now, True)[0]

    def test_visit_threshold(self):
        with self.db() as con:
            history.record(con, [reading(T0), reading(T0 + GAP), reading(T0 + 2 * GAP + 1)])
            rows = [tuple(r) for r in con.execute("SELECT start, end, detections FROM visits")]
        self.assertEqual(rows, [(T0, T0 + GAP, 2), (T0 + 2 * GAP + 1, T0 + 2 * GAP + 1, 1)])

    def test_averages(self):
        with self.db() as con:
            history.mark_listening(con, T0, T0 + 7200)
            for start, length in ((0, 600), (3600, 1200)):
                history.record(con, [reading(T0 + start + s, signal=-40 - s // 60)
                                     for s in range(0, length + 1, 60)])
            d = self.device(con, T0 + 7200)
        self.assertEqual((d["visits"], d["stay_avg"], d["stay_max"]), (2, 900, 1200))
        self.assertEqual((d["gap_avg"], d["gap_max"]), (3000, 3000))
        # słyszane w 3 + 5 z 24 pięciominutówek nasłuchu
        self.assertEqual((d["share"], d["sig_min"], d["sig_max"]), (8 / 24, -60, -40))
        self.assertAlmostEqual(d["rate"], (11 + 21) * 60 / 1800)   # odczyty co minutę

    def test_device_type_guess(self):
        base = {"random": False, "vendor": "", "share": 1.0, "visits": 1, "bssid": OWN,
                "stay_max": 7200, "packets": 400}
        plug = devtype.guess({**base, "vendor": "Espressif Inc."}, 7200)
        passer = devtype.guess({**base, "random": True, "share": 0.0, "bssid": "", "stay_max": 0}, 0)
        nothing = devtype.guess({**base, "share": None, "visits": 5, "packets": 0}, 0)
        self.assertEqual((plug["type"], plug["prob"]), (devtype.IOT, devtype.MAX_PROB))
        self.assertEqual(passer["type"], devtype.PHONE)
        self.assertEqual((nothing["type"], nothing["prob"]), (devtype.UNKNOWN, None))

    def test_network_presence(self):
        def ap(mac, t):
            return {"mac": mac, "ssid": "x", "chan": 6, "security": "WPA2", "last": t, "signal": -60}
        steady, car = "AC:22:05:00:00:01", "AC:22:05:00:00:09"
        with self.db() as con:
            history.mark_listening(con, T0, T0 + 4 * 3600)      # 4 pełne godziny
            history.record_aps(con, [ap(steady, T0 + h * 3600 + 10) for h in range(4)] + [ap(car, T0 + 5)])
            aps = {a["bssid"]: a for a in history.overview(con, 0, T0 + 4 * 3600, False)["aps"]}
        self.assertEqual((aps[steady]["hours"], aps[steady]["share"]), (4, 1))
        self.assertEqual((aps[car]["hours"], aps[car]["share"]), (1, 0.25))

    def test_snapshot_is_full_copy(self):
        with self.db() as con:
            history.record(con, [reading(T0), reading(T0 + 60)])
        data = history.snapshot(self.path)
        copy = os.path.join(self.tmp.name, "copy.db")
        with open(copy, "wb") as f:
            f.write(data)
        con = sqlite3.connect(copy)
        try:
            self.assertEqual(con.execute("SELECT mac, detections FROM visits").fetchall(), [(PHONE, 2)])
        finally:
            con.close()

    def test_router_as_client_is_network_gear(self):
        router = "16:00:00:00:12:6B"          # router nadaje własną sieć...
        uplink = "12:00:00:00:12:6B"          # ...i łączy się z inną siecią z wyprowadzonego adresu
        with self.db() as con:
            history.record_aps(con, [{"mac": router, "ssid": "Router_5G", "chan": 44,
                                      "security": "WPA2", "last": T0, "signal": -12}])
            history.record(con, [reading(T0, mac=uplink), reading(T0 + 60, mac=uplink),
                                 reading(T0 + 30, mac=STRANGER)])
            devs = {d["mac"]: d for d in history.devices(con, 0, T0 + 120, True)}
        self.assertEqual(devs[uplink]["twin"], {"bssid": router, "ssid": "Router_5G"})
        self.assertEqual(devs[uplink]["kind"]["type"], devtype.NET)
        self.assertIsNone(devs[STRANGER]["twin"])
        printer = devtype.guess({"random": False, "vendor": "HP Inc.", "share": 1.0, "visits": 1,
                                 "bssid": OWN, "stay_max": 7200, "packets": 400}, 7200,
                                {"bssid": "30:00:00:00:00:86", "ssid": "DIRECT-00-HP Drukarka"})
        self.assertEqual(printer["type"], devtype.PRINTER)   # Wi-Fi Direct to nie router

    def test_probe_does_not_erase_network(self):
        with self.db() as con:
            history.record(con, [reading(T0), reading(T0 + 60, bssid="")])        # ta sama wizyta
            kept = con.execute("SELECT bssid FROM visits").fetchone()[0]
            history.record(con, [reading(T0 + 3 * GAP, bssid="")])               # nowa wizyta bez sieci
            d = self.device(con, T0 + 3 * GAP)
        self.assertEqual(kept, OWN)
        self.assertEqual(d["bssid"], OWN)        # urządzenie zostaje przy ostatniej znanej sieci

    def test_rate_skips_single_readings(self):
        with self.db() as con:
            history.record(con, [reading(T0)])
            d = self.device(con, T0 + 60)
        self.assertIsNone(d["rate"])

    def test_listening_gap_is_not_absence(self):
        with self.db() as con:
            history.mark_listening(con, T0, T0 + 600)
            history.mark_listening(con, T0 + 8000, T0 + 8600)
            history.record(con, [reading(T0 + 600), reading(T0 + 8000)])
            d = self.device(con, T0 + 8600)
        self.assertEqual(d["visits"], 2)
        self.assertIsNone(d["gap_avg"])

    def test_short_listening_break_is_merged(self):
        with self.db() as con:
            history.mark_listening(con, T0, T0 + 100)
            history.mark_listening(con, T0 + 100 + history.LISTEN_GAP, T0 + 300)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM listening").fetchone()[0], 1)

    def test_grid_across_midnight(self):
        with self.db() as con:
            end = T0 + 4 * 3600                                   # 22:00 -> 02:00
            history.mark_listening(con, T0, end)
            history.record(con, [reading(t) for t in range(T0 + 5400, T0 + 9001, 300)])  # 23:30-00:30
            grid = history.details(con, PHONE, 0, end)["grid"]
        self.assertEqual([g["day"] for g in grid], ["2026-12-10", "2026-12-11"])
        # [słyszany w przedziałach 5-min, przedziały z nasłuchem, odczyty]
        self.assertEqual(grid[0]["hours"][23], [6, 12, 6])         # 23:30–23:55
        self.assertEqual(grid[1]["hours"][0], [7, 12, 7])          # 00:00–00:30
        self.assertEqual(grid[0]["hours"][22], [0, 12, 0])
        self.assertEqual(grid[0]["hours"][12], [0, 0, 0])          # bez nasłuchu

    def test_records_every_network(self):
        with self.db() as con:
            history.record(con, [reading(T0, PHONE, OWN), reading(T0, STRANGER, OTHER)])
            macs = {d["mac"] for d in history.devices(con, 0, T0 + 1, False)}
        self.assertEqual(macs, {PHONE, STRANGER})  # zapisujemy urządzenia z każdej sieci

    def test_surroundings_counts_without_identifiers(self):
        a = {"mac": OTHER, "ssid": "Sasiad", "chan": 6, "signal": -70, "last": T0}
        b = {"mac": OWN, "ssid": "Dom", "chan": 11, "signal": -40, "last": T0}
        clients = [{"mac": STRANGER, "bssid": OTHER, "last": T0}, {"mac": PHONE, "bssid": OWN, "last": T0}]
        with self.db() as con:
            around = history.Surroundings()
            around.add(con, T0, [a, b], clients)
            around.add(con, T0 + 3600, [a, b], clients)  # wpisy sprzed godziny nie liczą się drugi raz
            around.flush(con)
            rows = [tuple(r) for r in con.execute("SELECT * FROM surroundings")]
            dump = "\n".join(con.iterdump())
        self.assertEqual(rows, [(T0, 0, 2, 2, None), (T0, 6, 1, None, -70.0), (T0, 11, 1, None, -40.0)])
        for secret in (OTHER, STRANGER, PHONE, "Sasiad"):
            self.assertNotIn(secret, dump)  # tabela okolicy trzyma same liczby

    def test_aps_without_their_devices(self):
        def ap(mac, ssid, t=T0, signal=-70):
            return {"mac": mac, "ssid": ssid, "chan": 6, "security": "WPA2", "last": t,
                    "signal": signal, "clients": 3}
        router, twin = "AC:22:05:00:00:01", "AC:22:05:00:00:02"
        with self.db() as con:
            history.record_aps(con, [
                ap(router, "Sasiad"), ap(router, "", T0 + 60, -80), ap(twin, "Dom"), ap(OWN, "Dom"),
                ap("DA:00:00:00:00:01", "Anna"), ap("AC:22:05:00:00:03", "iPhone Anny")])
            nets = {n["bssid"]: n for n in history.networks(con, 0)}
            columns = [c[1] for c in con.execute("PRAGMA table_info(aps)")]
        self.assertEqual(set(nets), {router, twin, OWN,          # także hotspoty telefonów
                                     "DA:00:00:00:00:01", "AC:22:05:00:00:03"})
        self.assertEqual((nets[router]["ssid"], nets[router]["signal"]), ("Sasiad", -75))
        self.assertNotIn("clients", columns)

    def test_delete_and_clear(self):
        with self.db() as con:
            history.record(con, [reading(T0)])
            self.assertTrue(history.set_name(con, PHONE, "Telefon"))
            history.delete_device(con, PHONE)
            self.assertNotIn(PHONE, "\n".join(con.iterdump()))
            history.record(con, [reading(T0, STRANGER, OTHER)])
            history.clear(con)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM devices").fetchone()[0], 0)

    def test_parse(self):
        aps, clients = airodump.parse(
            "\r\nBSSID, First time seen, x\r\n"
            f"{OWN}, 2026-12-10 22:00:00, 2026-12-10 22:00:05, 11, 130, WPA2, CCMP, PSK, -63, 3, 0,"
            " 0. 0. 0. 0, 5, a,b,c, \r\n\r\nStation MAC, First time seen, x\r\n"
            f"{PHONE}, 2026-12-10 22:00:00, 2026-12-10 22:00:07, -1, 6, {OWN},\r\n")
        self.assertEqual((aps[0]["ssid"], aps[0]["chan"], aps[0]["clients"]), ("a,b,c", 11, 1))
        self.assertEqual((clients[0]["last"], clients[0]["signal"]), (T0 + 7, None))


if __name__ == "__main__":
    unittest.main()
