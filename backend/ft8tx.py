"""FT8 sent from the page (frontend/ft8-tx.js): one 15 s slot is one ptt claim, held for that slot only.

A claim that names FT8 ({"action": "ptt", "tx": true, "ft8": true}) is held for CAP_S, 16.5 s (the 12.64 s
message, the 0.5 s before it that FT8 leaves at the start of a slot, the radio's switch to TX and the
audio's way there), never longer than the radio's longest keying (radio.ptt_hold_max). The page sends
one claim per slot and releases it at the slot's end; a further slot is a further claim (the page's
own rules bound how many follow one operator click: ft8-tx.js).

Only on the air where it is allowed (on_air_ok): the radio in USB or DATA-USB (FT8 is upper sideband),
and the dial and the top of FT8's audio (AUDIO_TOP_HZ above it) both inside one of the radio's
amateur bands (its profile's band edges). A claim anywhere else keys nothing: the policy refuses it.
"""
from __future__ import annotations

from typing import Any

SLOT_S = 15.0
ON_AIR_S = 13.4          # the page's own count: 0.5 s lead, 79 symbols of 0.16 s, 0.26 s tail
CAP_S = 16.5             # one slot's TX limit: claimed 0.3 s early, a grant up to 1.5 s late, 13.4 s sent
AUDIO_TOP_HZ = 3000      # FT8's audio stays under this, above the dial
MODES = ("USB", "DATA-USB")


def cap_s(hold_max: float) -> float:
    """One slot's TX limit, in seconds: CAP_S, at most the radio's longest keying."""
    return min(CAP_S, float(hold_max))


def on_air_ok(profile: Any, freq: Any, mode: Any) -> bool:
    """True when FT8 may be sent with the radio on `freq` (the dial, Hz) in `mode`: USB or DATA-USB, and
    the dial and the dial + AUDIO_TOP_HZ inside one of the profile's bands. False for anything unknown."""
    if mode not in MODES or isinstance(freq, bool) or not isinstance(freq, int) or freq <= 0:
        return False
    for b in getattr(profile, "bands", None) or ():
        lo, hi = getattr(b, "lo", None), getattr(b, "hi", None)
        if isinstance(lo, int) and isinstance(hi, int) and lo <= freq and freq + AUDIO_TOP_HZ <= hi:
            return True
    return False
