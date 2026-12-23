"""Zgadywanie typu urządzenia z punktów: producent (OUI), losowy MAC i zachowanie.

To heurystyka, nie pewna odpowiedź. Każda wskazówka dokłada punkty klasom,
a prawdopodobieństwo to softmax z punktów (klasy bez punktów też się liczą,
więc słabe wskazówki dają niski procent).
"""

import math
import re

PHONE, PC, IOT, MEDIA = "Telefon / tablet", "Komputer", "Smart home / IoT", "TV / multimedia"
PRINTER, NET, CONSOLE, CAR, SBC = "Drukarka", "Sprzęt sieciowy", "Konsola", "Samochód", "Mini-komputer"
CLASSES = (PHONE, PC, IOT, MEDIA, PRINTER, NET, CONSOLE, CAR, SBC)
UNKNOWN = "Nieznany"
MAX_PROB = 0.95         # z samych podsłuchanych danych nigdy nie ma pewności

# fragment nazwy producenta (małe litery) -> punkty dla klas; pierwsze dopasowanie wygrywa
VENDORS = [
    ("espressif", {IOT: 4}), ("tuya", {IOT: 4}), ("shelly", {IOT: 4}), ("allterco", {IOT: 4}),
    ("broadlink", {IOT: 4}), ("wiz", {IOT: 3.5}), ("signify", {IOT: 4}), ("roborock", {IOT: 4}),
    ("viomi", {IOT: 4}), ("dreame", {IOT: 4}), ("lumi united", {IOT: 4}), ("yeelight", {IOT: 4}),
    ("itead", {IOT: 4}), ("redpine", {IOT: 2.5}), ("earda", {IOT: 2}),
    ("bilian", {IOT: 2, MEDIA: 1.5}), ("fn-link", {IOT: 2, MEDIA: 2}), ("ampak", {MEDIA: 2, IOT: 1.5}),
    ("gaoshengda", {MEDIA: 2.5, IOT: 1}), ("altobeam", {MEDIA: 2.5}), ("century xinyang", {IOT: 1.5, MEDIA: 1.5}),
    ("lg innotek", {MEDIA: 3}), ("lg electronics", {MEDIA: 2.5, PHONE: 1}),
    ("google", {MEDIA: 3, PHONE: 1}), ("amazon", {MEDIA: 3, IOT: 1.5}),
    ("sonos", {MEDIA: 4}), ("b&w", {MEDIA: 4}), ("onkyo", {MEDIA: 4}), ("frontier silicon", {MEDIA: 4}),
    ("roku", {MEDIA: 4}), ("tcl", {MEDIA: 3}), ("hisense", {MEDIA: 3}), ("vestel", {MEDIA: 3}),
    ("apple", {PHONE: 3, PC: 1.5}), ("samsung", {PHONE: 2.5, MEDIA: 2}),
    ("xiaomi communications", {PHONE: 3, IOT: 1}), ("beijing xiaomi mobile", {PHONE: 2.5, IOT: 1.5}),
    ("xiaomi", {IOT: 2.5, PHONE: 1}), ("motorola", {PHONE: 4}), ("oneplus", {PHONE: 4}),
    ("huawei device", {PHONE: 3.5}), ("oppo", {PHONE: 4}), ("vivo mobile", {PHONE: 4}),
    ("realme", {PHONE: 4}), ("honor device", {PHONE: 4}), ("hmd global", {PHONE: 4}),
    ("intel", {PC: 4}), ("azurewave", {PC: 3, MEDIA: 1}), ("liteon", {PC: 3}),
    ("cloud network technology", {PC: 2.5, MEDIA: 1}), ("hon hai", {PC: 2.5, MEDIA: 1}),
    ("dell", {PC: 4}), ("lenovo", {PC: 3, PHONE: 1}),
    ("canon", {PRINTER: 4}), ("epson", {PRINTER: 4}), ("brother", {PRINTER: 4}),
    ("zebra", {PRINTER: 3.5}), ("hp inc", {PRINTER: 3, PC: 1.5}), ("hewlett", {PRINTER: 3, PC: 1.5}),
    ("tp-link", {NET: 3, IOT: 2}), ("routerboard", {NET: 4}), ("mikrotik", {NET: 4}),
    ("sagemcom", {NET: 3, MEDIA: 1.5}), ("ubiquiti", {NET: 4}), ("netgear", {NET: 3.5}),
    ("technicolor", {NET: 3.5}), ("arcadyan", {NET: 3.5}), ("avm", {NET: 3.5}), ("zte", {NET: 3, PHONE: 1}),
    ("nintendo", {CONSOLE: 4}), ("sony interactive", {CONSOLE: 4}),
    ("tesla", {CAR: 4}), ("alpsalpine", {CAR: 2.5}),
    ("raspberry pi", {SBC: 4}),
]


def twin_ap(mac, aps_by_tail):
    """Sieć nadawana przez ten sam sprzęt co klient `mac` albo None.
    Router w trybie klienta (most, repeater, WISP) łączy się z adresu wyprowadzonego
    z własnego BSSID: inne pierwsze bajty (często z bitem „lokalny”), ta sama końcówka,
    a ostatni bajt najwyżej o kilka różny. aps_by_tail: bajty 4–5 BSSID -> [(bssid, ssid)]."""
    last = int(mac[-2:], 16)
    near = [(abs(int(bssid[-2:], 16) - last), bssid, ssid)
            for bssid, ssid in aps_by_tail.get(mac[6:14], ()) if bssid != mac]
    near = [n for n in near if n[0] <= 2]
    if not near:
        return None
    _, bssid, ssid = min(near)     # najbliższy adres, np. sieć 5G przy kliencie 5G
    return {"bssid": bssid, "ssid": ssid}


def guess(d, stayed, twin=None):
    """Typ urządzenia z wiersza devices() i łącznego czasu wizyt (s); twin = wynik twin_ap.
    Zwraca {"type", "prob", "alt", "why"}: alt = druga możliwość, why = wskazówki."""
    score, why = dict.fromkeys(CLASSES, 0.0), []

    def add(points, reason):
        for k, v in points.items():
            score[k] += v
        why.append(reason)

    direct = twin and twin["ssid"].startswith("DIRECT-")
    if direct:
        # własna sieć Wi-Fi Direct: drukarka albo TV, nie router; dalej liczy się producent
        add({PRINTER: 1, MEDIA: 1}, "nadaje też Wi-Fi Direct (%s): drukarka lub TV" % twin["ssid"])
    if twin and not direct:
        # „losowy” MAC jest tu adresem wyprowadzonym przez router, więc nie wskazuje na telefon
        add({NET: 7}, "ten sam sprzęt co sieć %s (%s): router jako klient, most lub repeater"
            % (twin["ssid"] or "(ukryta)", twin["bssid"]))
    elif d["random"] and not direct:
        add({PHONE: 3, PC: 1.5}, "losowy MAC (telefony, laptopy)")
    elif d["vendor"]:
        low = d["vendor"].lower()
        for key, points in VENDORS:
            if re.search(r"\b" + re.escape(key), low):   # od początku słowa: "avm" nie w "xavm"
                add(points, "producent " + d["vendor"])
                break

    long_enough = stayed >= 3600
    if d["share"] is not None and d["share"] >= 0.8 and d["visits"] <= 3 and long_enough:
        add({IOT: 1.5, NET: 1.5, MEDIA: 1, PRINTER: 1, SBC: 1, PC: 0.5, PHONE: -0.5},
            "stale obecne (%d%% nasłuchu)" % round(d["share"] * 100))
    elif d["visits"] >= 3 and d["share"] is not None and d["share"] < 0.6:
        add({PHONE: 1.5, PC: 0.5}, "pojawia się i znika (%d wizyt)" % d["visits"])
    if not d["bssid"] and d["stay_max"] < 600:
        add({PHONE: 2 if d["random"] else 1}, "tylko przelotnie szuka sieci")

    if stayed >= 600:
        per_hour = d["packets"] * 3600 / stayed
        if per_hour < 300 and long_enough:
            add({IOT: 1, PRINTER: 0.5}, "mały ruch (%d pakietów/h)" % per_hour)
        elif per_hour > 5000:
            add({MEDIA: 1, PC: 1, PHONE: 0.5, IOT: -1}, "duży ruch (%d pakietów/h)" % per_hour)

    exp = {k: math.exp(v) for k, v in score.items()}
    total = sum(exp.values())
    ranked = sorted(CLASSES, key=lambda k: -score[k])
    best, alt = ranked[0], ranked[1]
    if score[best] < 2:
        return {"type": UNKNOWN, "prob": None, "alt": None, "why": why}
    return {"type": best, "prob": min(MAX_PROB, exp[best] / total),
            "alt": [alt, exp[alt] / total] if score[alt] > 0 else None, "why": why}
