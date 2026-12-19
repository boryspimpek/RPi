#!/bin/bash
# Karta włączona i gotowa, ale bez automatycznego łączenia z siecią.
# Wywoływane przez wifi-manual@<karta>.service.
IFACE="${1:?Użycie: $0 <interfejs>}"

for _ in {1..60}; do
    # Najpierw autoconnect, dopiero potem oddanie karty NetworkManagerowi
    if nmcli device set "$IFACE" autoconnect no 2>/dev/null; then
        exec nmcli device set "$IFACE" managed yes
    fi
    sleep 0.5
done
echo "NetworkManager nie widzi $IFACE" >&2
exit 1
