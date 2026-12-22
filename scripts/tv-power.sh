#!/usr/bin/env bash
# Turn the TV plugged into this Pi on or off over HDMI-CEC.
#
#   bash scripts/tv-power.sh on       # wake the TV and switch it to the Pi
#   bash scripts/tv-power.sh off      # put the TV in standby
#   bash scripts/tv-power.sh status   # ask the TV whether it's on
#
# CEC is the control channel inside the HDMI cable; the TV must have it
# turned on (Vizio: CEC; Samsung: Anynet+; LG: SIMPLINK; Sony: Bravia
# Sync). Needs cec-ctl: sudo apt install -y v4l-utils. Schedules live in
# Admin → TV power (the app sends these same commands itself).
# CEC_DEV=/dev/cec1 overrides which HDMI port is used.
set -euo pipefail
ACTION="${1:-status}"
command -v cec-ctl >/dev/null || { echo "cec-ctl missing: sudo apt install -y v4l-utils"; exit 1; }

# Find the HDMI port with a TV on it: register as a playback device on
# each CEC adapter and ask TV (logical address 0) for its power status.
# Some TVs stop answering in standby but still obey "on", so fall back
# to the first adapter for on/off.
pick_dev() {
    local first=""
    for d in ${CEC_DEV:-/dev/cec0 /dev/cec1}; do
        [ -e "$d" ] || continue
        cec-ctl -d "$d" --playback >/dev/null 2>&1 || continue
        first=${first:-$d}
        if cec-ctl -d "$d" --to 0 --give-device-power-status 2>/dev/null | grep -q "pwr-state"; then
            echo "$d"; return 0
        fi
    done
    [ -n "$first" ] && [ "$ACTION" != "status" ] && { echo "$first"; return 0; }
    return 1
}
DEV=$(pick_dev) || { echo "No TV answered over CEC (is CEC enabled on the TV? cable in the Pi's HDMI 0?)"; exit 1; }

case "$ACTION" in
    on)
        cec-ctl -d "$DEV" --to 0 --image-view-on >/dev/null
        sleep 3
        # Switch the TV's input to the Pi.
        PA=$(cec-ctl -d "$DEV" | awk '/Physical Address/ {print $NF; exit}')
        [ -n "$PA" ] && cec-ctl -d "$DEV" --to 15 --active-source "phys-addr=$PA" >/dev/null
        echo "$(date '+%F %T') TV on ($DEV, input $PA)" ;;
    off)
        cec-ctl -d "$DEV" --to 0 --standby >/dev/null
        echo "$(date '+%F %T') TV standby ($DEV)" ;;
    status)
        cec-ctl -d "$DEV" --to 0 --give-device-power-status | grep -o "pwr-state: [a-z-]*" || true ;;
    *)
        echo "usage: $0 on|off|status"; exit 1 ;;
esac
