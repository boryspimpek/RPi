#!/usr/bin/env python3
"""Rejestrator historii: proces w tle, uruchamiany przyciskiem „Zapis” w panelu.

Krąży po wszystkich kanałach: zapisuje wszystkie słyszane urządzenia,
routery i liczby o okolicy.
Działa do SIGTERM („Zakończ zapis”), także po zamknięciu panelu.
"""

import fcntl
import json
import os
import signal
import sys
import time
import traceback

import airodump
import history

READ_EVERY = 2
FLUSH_EVERY = 20     # rzadsze zapisy oszczędzają kartę SD
RESTART_EVERY = 3600 # CSV rośnie z każdym widzianym urządzeniem, więc zaczynamy go od nowa
RETRY_EVERY = 10
SILENCE = 30         # moje routery nadają ciągle; cisza = karta nie słucha
STATE_FILE = os.path.join(history.DATA_DIR, "recorder.json")


def read_state():
    """Stan działającego rejestratora albo None."""
    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
    except (OSError, ValueError):
        return None
    return state if "recorder.py" in airodump.cmdline(state.get("pid")) else None


class Recorder:
    def __init__(self):
        self.capture = airodump.Capture()
        self.around = history.Surroundings()
        self.state = {"pid": os.getpid(), "started": int(time.time()), "updated": None,
                      "error": "", "dir": "", "pgid": None, "filter": ""}
        self.stopping = False
        self.pending, self.pending_aps = [], []
        self.known_aps = {}      # bssid -> ostatnio widziany
        self.known = {}          # mac -> (ostatnio widziany, pakiety) w tym nasłuchu
        self.heard_from = self.heard_to = None
        self.started = 0

    def save_state(self, **changes):
        self.state.update(changes)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.state, f)
        os.replace(tmp, STATE_FILE)

    def listen(self):
        label = "wszystkie pasma"
        error = self.capture.start(["--band", "abg"], label)
        self.known_aps = {}
        self.known = {}          # nowy CSV liczy pakiety od zera
        self.save_state(error=error, filter=label, dir=self.capture.dir,
                        pgid=self.capture.proc.pid if self.capture.proc else None)
        self.started = time.time()
        return not error

    def read(self):
        now = int(time.time())
        aps, clients = airodump.read_capture(self.capture.dir)
        newest = max((x["last"] or 0 for x in (*aps, *clients)), default=0)
        if now - max(newest, self.started) > SILENCE:
            self.capture.stop()  # pętla uruchomi nasłuch od nowa albo pokaże błąd
            self.save_state(error="airodump-ng przestał odbierać", dir="", pgid=None)
            return
        if not newest:
            return
        self.heard_from = self.heard_from or now
        self.heard_to = now
        for c in clients:
            old_last, old_packets = self.known.get(c["mac"], (0, 0))
            if c["last"] is None or c["last"] <= old_last:
                continue
            self.known[c["mac"]] = (c["last"], c["packets"])
            self.pending.append({"mac": c["mac"], "bssid": c["bssid"], "last": c["last"],
                                 "signal": c["signal"],
                                 "packets": max(0, c["packets"] - old_packets)})
        for a in aps:
            if a["last"] and a["last"] > self.known_aps.get(a["mac"], 0):
                self.known_aps[a["mac"]] = a["last"]
                self.pending_aps.append(a)
        with history.connect() as con:
            self.around.add(con, now, aps, clients)

    def flush(self):
        if self.heard_to is not None:
            with history.connect() as con:
                history.mark_listening(con, self.heard_from, self.heard_to)
                history.record(con, self.pending)
                history.record_aps(con, self.pending_aps)
            self.pending, self.pending_aps = [], []
            self.save_state(updated=self.heard_to)
            self.heard_from = self.heard_to = None

    def sleep(self, seconds):
        end = time.monotonic() + seconds
        while not self.stopping and time.monotonic() < end:
            time.sleep(0.2)

    def run(self):
        last_flush = time.monotonic()
        while not self.stopping:
            if not self.capture.running() or time.time() - self.started >= RESTART_EVERY:
                if self.capture.running():
                    self.read()
                if not self.listen():
                    self.sleep(RETRY_EVERY)
                    continue
            self.sleep(READ_EVERY)
            self.read()
            if time.monotonic() - last_flush >= FLUSH_EVERY:
                self.flush()
                last_flush = time.monotonic()

    def close(self):
        try:
            self.flush()
            with history.connect() as con:
                self.around.flush(con)
        finally:
            self.capture.stop()


def main():
    os.makedirs(history.DATA_DIR, mode=0o700, exist_ok=True)
    lock = open(os.path.join(history.DATA_DIR, "recorder.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("Zapis już trwa.")

    # Po nagłym ubiciu poprzedniego rejestratora mógł zostać osierocony airodump-ng.
    try:
        with open(STATE_FILE) as f:
            old = json.load(f)
        if old.get("dir") and old["dir"] in airodump.cmdline(old.get("pgid")):
            airodump.kill_group(old["pgid"], "-TERM")
    except (OSError, ValueError):
        pass

    rec = Recorder()

    def on_signal(*_):
        rec.stopping = True

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    rec.save_state()
    failed = False
    try:
        rec.run()
    except Exception:
        traceback.print_exc()
        failed = True
    finally:
        rec.close()
    if failed:
        sys.exit(1)
    os.unlink(STATE_FILE)


if __name__ == "__main__":
    main()
