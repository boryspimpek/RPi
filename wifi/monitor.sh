#!/bin/bash
# Tryb monitor dla karty WiFi: start / stop / show / status
# Pozostale interfejsy dzialaja dalej - NetworkManager puszcza tylko te jedna karte.

IFACE="${MONITOR_IFACE:-wlan1}"

usage() {
    cat <<EOF
Użycie: $(basename "$0") <polecenie>

  start    przełącz $IFACE w tryb monitor (rozłącza ją z siecią)
  show     pokaż ruch w okolicy: punkty dostępowe i klientów (wyjście: q)
  stop     przywróć $IFACE do zwykłego trybu
  status   pokaż obecny tryb

Dodatkowe opcje dla show trafiają do airodump-ng, np.:
  $(basename "$0") show -c 11        tylko kanał 11
  $(basename "$0") show --band bg    tylko 2,4 GHz (szybciej)
EOF
}

die() { echo "Błąd: $*" >&2; exit 1; }

current_type() { iw dev "$IFACE" info 2>/dev/null | awk '$1 == "type" {print $2}'; }

# Karta musi byc wylaczona (down) na czas zmiany trybu
set_type() {
    sudo ip link set "$IFACE" down &&
    sudo iw dev "$IFACE" set type "$1" &&
    sudo ip link set "$IFACE" up
}

# Oddaje karte NetworkManagerowi w zwyklym trybie
restore() {
    set_type managed
    local rc=$?
    sudo nmcli dev set "$IFACE" managed yes 2>/dev/null && return $rc
    # NetworkManager uruchomiony, gdy karta byla w trybie monitor (np. po airmon-ng),
    # pomija ja na stale - zauwazy ja dopiero po restarcie
    echo "NetworkManager nie widzi $IFACE, restartuję go (WiFi na chwilę się rozłączy)..."
    sudo systemctl restart NetworkManager || return 1
    local i
    for i in {1..10}; do
        nmcli -t -f DEVICE dev status 2>/dev/null | grep -qx "$IFACE" && return $rc
        sleep 1
    done
    return 1
}

start() {
    if [ "$(current_type)" = "monitor" ]; then
        echo "$IFACE już jest w trybie monitor."
        return
    fi
    sudo nmcli dev set "$IFACE" managed no || die "NetworkManager nie puścił $IFACE"
    sleep 1
    if ! set_type monitor || [ "$(current_type)" != "monitor" ]; then
        restore
        die "nie udało się włączyć trybu monitor, przywrócono zwykły tryb"
    fi
    echo "$IFACE: tryb monitor włączony. Podgląd: $(basename "$0") show"
}

stop() {
    restore || die "nie udało się przywrócić $IFACE"
    echo "$IFACE: zwykły tryb przywrócony, karta sama połączy się ze znaną siecią."
}

show() {
    command -v airodump-ng >/dev/null || die "brak airodump-ng (sudo apt install aircrack-ng)"
    [ "$(current_type)" = "monitor" ] || die "$IFACE nie jest w trybie monitor, najpierw: $(basename "$0") start"
    [ $# -eq 0 ] && set -- --band abg
    sudo airodump-ng "$@" "$IFACE"
}

case "$1" in
    start|stop|show|status) ;;
    ""|-h|--help|help) usage; exit 0 ;;
    *) usage >&2; exit 1 ;;
esac

[ -e "/sys/class/net/$IFACE" ] || die "nie ma interfejsu $IFACE"

case "$1" in
    status) echo "$IFACE: $(current_type)" ;;
    *) "$@" ;;
esac
