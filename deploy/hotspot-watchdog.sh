#!/bin/bash
# Keep the Pi on the demo hotspot (NetworkManager profile CXRA-hotspot, SSID "itteba").
# NetworkManager only picks the hotspot if it is visible at boot, and never leaves another
# network for it later. This checks every 15 s and switches as soon as the hotspot appears.
# Stop it (e.g. to stay on home WiFi while the phone hotspot is on):
#   sudo systemctl stop cxra-hotspot-watchdog      (disable = also off after reboot)
CON=CXRA-hotspot
SSID=$(nmcli -g 802-11-wireless.ssid connection show "$CON")
while true; do
    if ! nmcli -t -f NAME connection show --active | grep -qx "$CON"; then
        if nmcli -t -f SSID device wifi list --rescan yes 2>/dev/null | grep -qx "$SSID"; then
            echo "hotspot $SSID visible, switching to it"
            nmcli connection up "$CON" || echo "connection up failed, will retry"
        fi
    fi
    sleep 15
done
