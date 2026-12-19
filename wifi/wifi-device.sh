# Funkcje pomocnicze do rozpoznawania kart Wi-Fi (dołączane przez "source").

# Wypisuje producenta i model karty, np. "TP-Link Archer T2U PLUS [RTL8821AU]"
wifi_device_name() {
    local iface="$1" props vendor model
    local dev="/sys/class/net/$iface"

    props=$(udevadm info -q property -p "$dev" 2>/dev/null)
    # Baza systemowa jest dokładniejsza niż to, co karta podaje sama o sobie
    vendor=$(sed -n 's/^ID_VENDOR_FROM_DATABASE=//p' <<< "$props")
    model=$(sed -n 's/^ID_MODEL_FROM_DATABASE=//p' <<< "$props")
    vendor=${vendor:-$(sed -n 's/^ID_VENDOR=//p' <<< "$props")}
    model=${model:-$(sed -n 's/^ID_MODEL=//p' <<< "$props")}

    if [ -n "$vendor$model" ]; then
        echo "${vendor:+$vendor }$model"
    elif [[ $(readlink -f "$dev/device") == */mmc_host/* ]]; then
        echo "Wbudowana karta Raspberry Pi"
    else
        echo "nieznana karta"
    fi
}

# Wypisuje nazwę sterownika, np. "rtw_8821au"
wifi_device_driver() {
    local driver
    driver=$(readlink -f "/sys/class/net/$1/device/driver") && [ -n "$driver" ] \
        && basename "$driver" || echo "-"
}
