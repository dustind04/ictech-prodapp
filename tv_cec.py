"""
TV power over HDMI-CEC, for the TV plugged into the Pi.

Wraps `cec-ctl` (v4l-utils, installed in the image). The container
gets the Pi's /dev/cec* adapters from docker-compose.cec.yaml, which
scripts/cec-compose.sh generates on the Pi. Anywhere without an
adapter (the Debian box, a dev laptop) available() is False and the
admin page says so.
"""

from __future__ import annotations

import glob
import os
import shutil
import subprocess


def adapters() -> list[str]:
    env = os.environ.get("CEC_DEV", "").split()
    return env or sorted(glob.glob("/dev/cec[0-9]*"))


def available() -> bool:
    return bool(shutil.which("cec-ctl")) and bool(adapters())


def _ctl(dev: str, *args: str, timeout: float = 8) -> str:
    r = subprocess.run(["cec-ctl", "-d", dev, *args], capture_output=True,
                       text=True, timeout=timeout)
    return r.stdout


def _power_state(dev: str) -> str | None:
    out = _ctl(dev, "--to", "0", "--give-device-power-status")
    for word in ("on", "standby", "to-on", "to-standby"):
        if f"pwr-state: {word} " in out or out.rstrip().endswith(f"pwr-state: {word}"):
            return word
    return None


def _pick(need_answer: bool) -> tuple[str | None, str | None]:
    """(adapter, tv power state). Some TVs go quiet in standby but still
    obey 'on', so on/off fall back to the first adapter."""
    first = None
    for dev in adapters():
        try:
            _ctl(dev, "--playback")          # be a playback device on that port
        except (OSError, subprocess.SubprocessError):
            continue
        first = first or dev
        state = _power_state(dev)
        if state:
            return dev, state
    return (None, None) if need_answer else (first, None)


def power(action: str) -> tuple[bool, str]:
    """action: on | off | status → (ok, human message)."""
    if not available():
        return False, "No HDMI-CEC adapter here (TV control only works on the Pi)."
    try:
        dev, state = _pick(need_answer=(action == "status"))
        if dev is None:
            return False, ("No TV answered over CEC — is CEC turned on in the TV's settings "
                           "(Vizio: CEC · Samsung: Anynet+ · LG: SIMPLINK · Sony: Bravia Sync)?")
        if action == "status":
            return True, f"TV is {state}."
        if action == "on":
            _ctl(dev, "--to", "0", "--image-view-on")
            phys = next((ln.split()[-1] for ln in _ctl(dev).splitlines()
                         if "Physical Address" in ln), None)
            if phys:                          # switch the TV's input to the Pi
                _ctl(dev, "--to", "15", "--active-source", f"phys-addr={phys}")
            return True, "Turned the TV on" + (f" (input {phys})." if phys else ".")
        if action == "off":
            _ctl(dev, "--to", "0", "--standby")
            return True, "Put the TV in standby."
        return False, f"Unknown action {action!r}."
    except subprocess.TimeoutExpired:
        return False, "cec-ctl timed out."
    except OSError as exc:
        return False, f"cec-ctl failed: {exc}"
