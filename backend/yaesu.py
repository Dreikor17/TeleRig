"""
Yaesu CAT (serial) radio — a COM-only sibling of the Icom CI-V ``Radio`` used
for the FT-991A. Same public surface the server calls, but speaks Yaesu CAT:
2-letter ASCII commands + fixed-width params, each terminated by ';'.

The FT-991A exposes NO band scope / spectrum over CAT (its scope is display
only), so there is no waterfall — the app shows an audio (AF) scope instead.

Command formats below are verified against BOTH the Yaesu FT-991A CAT Operation
Reference and the Hamlib newcat/ft991 sources (digit counts + ranges matter — a
wrong width makes the radio silently ignore the command, which is why the level
sliders, power and DSP toggles did nothing before).

TX SAFETY (same as the Icom path): PTT is operator-driven from the UI (TX1;/TX0;)
and bound by a stuck-TX failsafe — auto-unkey after PTT_TIMEOUT (one SSTV picture: its
own limit, inside the radio's 3-minute TOT), on disconnect, and
on any client drop while keyed. VOX is never armed over CAT (it can auto-key off mic
audio with no explicit PTT). The TX; poll keeps the keyed state in sync.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Optional

from . import civ, menu_engine, profiles
from .radio import (CW_YAESU_CHARS, PTT_TIMEOUT, cw_duration, cw_elements,
                    fresh_state, ptt_hold_s, smeter_label, tx_meter_due)
from .transport import CwKeyPort, find_sibling_port

# Windows quantises time.sleep to ~15 ms unless the multimedia timer resolution is
# raised; CW element timing needs ~1 ms, so bracket the keying loop with timeBeginPeriod.
try:
    import ctypes
    _WINMM = ctypes.WinDLL("winmm")
except Exception:
    _WINMM = None


def _sleep_until(deadline: float, abort) -> None:
    """Sleep until perf_counter() >= deadline, staying responsive to an abort Event."""
    while True:
        rem = deadline - time.perf_counter()
        if rem <= 0 or abort.is_set():
            return
        time.sleep(0.0008 if rem > 0.0008 else rem)

# our mode-button name -> Yaesu MD command code (P2 char). Names match the radio's
# own labels (CW-USB/CW-LSB, RTTY-LSB/RTTY-USB, DATA-LSB/DATA-USB) so the UI mirrors
# the rig. LSB/USB/AM/FM arrive as CI-V codes (via civ.MODES); the rest as the name.
YAESU_MD = {
    "LSB": "1", "USB": "2", "CW-USB": "3", "FM": "4", "AM": "5",
    "RTTY-LSB": "6", "CW-LSB": "7", "DATA-LSB": "8", "RTTY-USB": "9",
    "DATA-FM": "A", "DATA-USB": "C", "C4FM": "E",
}
# MD reply code -> readable name (matches the radio's front-panel mode labels;
# includes FM-N / AM-N, which the rig can report but we don't expose as buttons)
MD_DECODE = {
    "1": "LSB", "2": "USB", "3": "CW-USB", "4": "FM", "5": "AM",
    "6": "RTTY-LSB", "7": "CW-LSB", "8": "DATA-LSB", "9": "RTTY-USB",
    "A": "DATA-FM", "B": "FM-N", "C": "DATA-USB", "D": "AM-N", "E": "C4FM",
}
# GT answer P3 (0-6) -> our AGC button (1 FAST / 2 MID / 3 SLOW). The radio
# reports AUTO as 4/5/6 (auto-fast/mid/slow); fold those onto the base speed.
AGC_READ = {"0": 0, "1": 1, "2": 2, "3": 3, "4": 1, "5": 2, "6": 3}

# our meter-button key -> Yaesu RM (READ METER) P1 selector. S comes from SM0; the rest
# are read via RM (value 0-255). FT-991A RM P1: 3=COMP 4=ALC 5=PO 6=SWR 7=ID 8=VDD.
YAESU_METER = {"PO": "5", "SWR": "6", "ALC": "4", "COMP": "3", "Vd": "8", "Id": "7"}
YAESU_METER_BY_P1 = {p1: key for key, p1 in YAESU_METER.items()}

# the FT-991A's level sliders all arrive 0-255 (CI-V scale, mapped server-side);
# each Yaesu level has its own native range, so we scale on the way out and back.
HF_MAX_W = 100          # 160-6 m (incl. 50 MHz)
VU_MAX_W = 50           # 144 / 430 MHz


def _scale(value: int, hi: int) -> int:
    """0-255 slider -> 0..hi (native Yaesu range)."""
    return round(max(0, min(255, int(value))) / 255 * hi)


def _unscale(value: int, hi: int) -> int:
    """native 0..hi -> 0-255 slider (for read-back)."""
    if hi <= 0:
        return 0
    return min(255, round(max(0, min(hi, int(value))) / hi * 255))


class YaesuRadio:
    def __init__(self, profile=None) -> None:
        self.profile = profile or profiles.PROFILES.get("ft991a")
        self._tp = None
        self._lock = threading.Lock()
        self._poll_thread: Optional[threading.Thread] = None
        self._poll_stop = threading.Event()
        self._ptt_deadline: Optional[float] = None   # stuck-TX failsafe deadline (monotonic)
        self._cw_deadline: Optional[float] = None    # CW-TX auto-stop deadline (monotonic)
        self._cw_abort: Optional[threading.Event] = None   # stops an in-progress CW message
        self._cw_thread: Optional[threading.Thread] = None  # the live keying thread (join + re-entrancy)
        self._key_port: Optional[CwKeyPort] = None   # 2nd (Standard) USB port for DTR CW keying
        self._rxbuf = ""
        self.on_state = None
        self.on_scope = None          # never used (no scope over CAT)
        self.on_meter = None          # fast meter channel (separate from full state)
        self._last_sig = None         # last non-meter state sig (dedup full frames)
        self.on_audio = None
        self.on_menu = None
        self._menu_index = {}     # num -> MenuItem, built on connect
        self._menu_vals = {}      # num -> last decoded menu value (cache)
        self._ex_width = 3        # EX menu-number width (FT-991A NNN=3, FT-891 GGNN=4)
        self._sh_onoff = bool(getattr(self.profile, "sh_onoff", False))   # FT-891 WIDTH form (profiles.sh_onoff)
        self.state = fresh_state(self.profile)
        self.state["dual_watch"] = False
        self.state["freq_b"] = 0      # VFO-B (FB): where a split transmits; 0 = not read yet
        self.state["tx_freq"] = 0     # where a transmission goes when not on the dial (_tx_of); 0 = on it
        # which menu numbering the radio has (profile menu_probe / menu_gone): "old", "new", None = not known yet
        self._menu_layout = None if getattr(self.profile, "menu_probe", 0) else "old"
        self._menu_resend = False     # the poll sends the menu reads held back until the numbering was known
        self._tune_thread: Optional[threading.Thread] = None   # a tune being watched (_watch_tune)
        self._tune_cancel = threading.Event()  # STOP / disconnect: no further tune command is sent
        self._ac_tuning = False       # the radio's AC answer says it is tuning (AC002)
        # TeleRig's own ATAS tune (profile atas_auto). The antenna's position as a fraction of its travel
        # (0 = all the way in, 1 = all the way out), kept by motor time like the radio does; None = not known
        # (after connect, a hand step, a transmission TeleRig didn't key): the next tune drives it all the way
        # in first. _atas_spots: band -> (frequency, position) of its last good tune.
        self._atas_pos: Optional[float] = None
        self._atas_spots: dict = {}
        self._atas_last = None        # (frequency, position) of the last good tune, any band
        self._atas_busy = False       # TeleRig's own ATAS tune is running (its thread keys the radio)
        self._atas_deadline = 0.0     # monotonic: the tune's transmit budget ends
        self._pc_raw: Optional[int] = None   # the radio's PC answer (0-100), to put the power back after a tune
        self._swr_n = 0               # counts SWR answers (RM6), so a tune only reads fresh ones

    # -- lifecycle -----------------------------------------------------------
    def connect(self, transport, profile=None) -> None:
        self.disconnect()
        if profile is not None:
            self.profile = profile
            self.state = fresh_state(profile)
            self.state["dual_watch"] = False
        self._tp = transport
        self._rxbuf = ""
        _menu = getattr(self.profile, "menu", None) or []
        self._menu_index = {it.num: it for it in _menu}
        self._ex_width = max((getattr(it, "ex_width", 3) for it in _menu), default=3)
        self._sh_onoff = bool(getattr(self.profile, "sh_onoff", False))
        self._menu_vals = {}
        self._rpt_offsets = {}    # RPT SHIFT menu number -> offset in Hz, as the radio answered
        self.state["offset"] = 0  # not known until the radio's menu answers
        self.state["freq_b"] = 0  # VFO-B: not known until its FB answer
        self.state["tx_freq"] = 0
        self.state["mnotch_w_ok"] = False   # the notch width keys wait for the radio's IF NOTCH WIDTH answer
        self._menu_layout = None if getattr(self.profile, "menu_probe", 0) else "old"
        self.state["menu_layout"] = self._menu_layout or ""
        self._menu_resend = False
        self.state["mode_b"] = ""     # VFO-B's mode (OI): not known until its answer
        self.state["tuning"] = False  # an antenna-tuner tune under way (_watch_tune)
        self.state["hi_swr"] = False  # the SWR went past the radio's 3:1 mark this transmission (HI-SWR)
        self.state["swr_raw"] = 0
        self._tune_cancel.set()
        self._ac_tuning = False
        # TeleRig's own ATAS tune: the radio may have been off, so where the antenna is isn't known
        self._atas_pos = None
        self._atas_busy = False
        self._pc_raw = None
        self.state["atas_tuning"] = False   # TeleRig's own ATAS tune is running (the TX arbiter watches it)
        self.state["atas_phase"] = ""       # home | sweep | back while it runs
        self.state["atas_result"] = ""      # done | nomatch | stopped | wait | error: the last tune's end
        self.state["atas_best"] = 0         # the lowest SWR reading (RM6) it saw
        self.state["atas_seq"] = 0          # counts results, so the page tells each once
        self.state["atas_wait_until"] = 0.0 # wall clock: no new tune before this (the motor's rest)
        transport.start(self._on_bytes)
        self.state["connected"] = True
        self.state["transport"] = transport.name
        self.state["audio"] = getattr(transport, "supports_audio", False)
        # prime the readout + the whole settings panel so the UI shows the
        # radio's REAL state on connect, not defaults. Append the menu reads that ride the
        # state channel (ATAS TUNER SELECT, CW BFO, CW FREQ DISPLAY — whichever this radio
        # has), so the UI knows when to show ATAS tuning and how to draw CW on the AF scope.
        ex = tuple(c for c in (getattr(self.profile, a, "") for a, _ in self._EX_STATE) if c)
        # ...and the RPT SHIFT items (the repeater offset of each band), so the VFO can show where a
        # shifted transmission goes (_note_rpt_offset)
        rpt = tuple(menu_engine.yaesu_read_cmd(self._menu_index[n])
                    for n, _lo, _hi in getattr(self.profile, "rpt_offset_menus", ()) if n in self._menu_index)
        # ...and the IF NOTCH WIDTH item (the manual notch's width: _note_notch_width)
        nw = getattr(self.profile, "notch_width_menu", 0)
        notch = (menu_engine.yaesu_read_cmd(self._menu_index[nw]),) if nw in self._menu_index else ()
        # ...and the data filter's place (DATA MODE, PSK TONE, OTHER DISP, OTHER SHIFT: _note_data_menu),
        # so the Modem window can say when DATA-USB / DATA-LSB cuts what a mode needs
        data = tuple(menu_engine.yaesu_read_cmd(self._menu_index[n])
                     for n in (getattr(self.profile, "data_menus", None) or {}).values() if n in self._menu_index)
        # ...and the SSB TX BPF item (the TBW keys: _note_tbw)
        tb = getattr(self.profile, "tbw_menu", 0)
        tbw = (menu_engine.yaesu_read_cmd(self._menu_index[tb]),) if tb in self._menu_index else ()
        # ...and, first, the menu item whose answer says which numbering the radio has (_note_menu_layout)
        pr = getattr(self.profile, "menu_probe", 0)
        probe = (f"EX{pr:0{self._ex_width}d};",) if pr else ()
        self._panel_cmds = probe + tuple(c for c in self._SETTINGS + ex + rpt + notch + data + tbw if c not in probe)
        # AF (the radio's own speaker, in the room with the radio) starts at 0 on every connect, before
        # the panel is read back (as in radio.py; the page asks before turning it up)
        self._send("AG0000;")
        self.state["af"] = 0
        for cmd in ("ID;", "IF;", "FA;", "MD0;", "SM0;") + self._panel_cmds:
            self._send(cmd)
        if getattr(self.profile, "tot_cat", ""):            # safety: hardware TX time-out backstop
            self._send(self.profile.tot_cat)
        # CW keying setup. The FT-991A keys CW from the DTR line of its SECOND (Standard)
        # USB port; CAT runs here on the Enhanced port. So: set menu 033 CAT RTS=DISABLE
        # (RTS stays free for CAT, host RTS high), menu 060 PC KEYING=DTR, and open the
        # sibling port DTR-low. When CW is NOT line-keyed, force PC KEYING=OFF so the
        # control lines can never auto-key the rig.
        self.state["cw_tx_ready"] = False
        if getattr(self.profile, "cw_send", "") == "line":
            self._send("EX0330;")                           # menu 033 CAT RTS = DISABLE
            # Open the key port DTR-low FIRST so we own the line low, THEN arm PC KEYING.
            # If the key port can't open, disarm (EX0600) rather than leave the rig armed
            # to key on a line we don't control.
            if self._open_key_port(transport):
                line = getattr(self.profile, "cw_line", "dtr")
                self._send("EX0603;" if line == "dtr" else "EX0602;")   # menu 060 PC KEYING = DTR / RTS
            else:
                self._send("EX0600;")                       # no key port -> PC KEYING = OFF
        else:
            # Not line-keying (e.g. FT-891 over a Digirig): force PC KEYING = OFF as a safety
            # default so no control line can key the rig. The menu number differs per model
            # (FT-991A 060, FT-891 07-12), so the full EX string comes from the profile.
            off = getattr(self.profile, "pc_keying_off_cat", "")
            if off:
                self._send(off)
        self._poll_stop.clear()
        self._poll_thread = threading.Thread(target=self._poll, daemon=True, name="yaesu-poll")
        self._poll_thread.start()
        self._emit_state()

    def _open_key_port(self, transport) -> bool:
        """Open the sibling (Standard) USB port for DTR CW keying — CAT stays on the
        Enhanced port. Best-effort: if the sibling can't be found/opened, CW TX simply
        stays unavailable (cw_tx_ready False) rather than failing the connection.
        Returns True iff the key port is open and ready."""
        dev = getattr(transport, "port", None)
        if not dev:
            return False                                    # sim / LAN: no real serial port
        sib = find_sibling_port(dev)
        if not sib:
            return False                                    # no sibling port -> CW TX unavailable (UI shows it)
        try:
            kp = CwKeyPort(sib)
            kp.open()                                       # opens DTR low (key up)
            self._key_port = kp
            self.state["cw_tx_ready"] = True
            return True
        except Exception:
            self._key_port = None
            return False

    def disconnect(self) -> None:
        self._poll_stop.set()
        self._tune_cancel.set()
        if self._poll_thread:
            self._poll_thread.join(timeout=1.0)
            self._poll_thread = None
        if self._cw_abort:
            self._cw_abort.set()                     # stop any in-progress CW keying
        t = self._cw_thread                          # wait for the keyer to fully exit BEFORE
        if t and t.is_alive():                       # closing the port, so no key() races close()
            t.join(timeout=2.0)
        self._cw_thread = None
        if self._key_port:
            self._key_port.close()                   # DTR low + close the 2nd (keying) port
            self._key_port = None
        if self._tp:
            try:
                if getattr(self.profile, "cw_send", "") == "line":
                    self._send("EX0600;")            # disarm: menu 060 PC KEYING = OFF
                if self.state.get("ptt"):
                    self._tp.write(b"TX0;")          # never leave the radio keyed
            except Exception:
                pass
            try:
                self._tp.stop()
            except Exception:
                pass
            self._tp = None
        self._ptt_deadline = None
        self._cw_deadline = None
        self.state["ptt"] = False
        self.state["ptt_tot"] = PTT_TIMEOUT
        self.state["cw_tx"] = False
        self.state["cw_tx_ready"] = False
        if self.state.get("connected"):
            self.state["connected"] = False
            self.state["transport"] = None
            self._emit_state()

    # -- wire ----------------------------------------------------------------
    def _send(self, cmd: str) -> None:
        cmd = self._ex_out(cmd)
        tp = self._tp
        if tp and cmd:
            try:
                tp.write(cmd.encode("ascii"))
            except Exception:
                pass

    def _on_bytes(self, data: bytes) -> None:
        try:
            self._rxbuf += data.decode("ascii", "ignore")
        except Exception:
            return
        while ";" in self._rxbuf:
            part, self._rxbuf = self._rxbuf.split(";", 1)
            part = part.strip()
            if part:
                self._parse(part)
        if len(self._rxbuf) > 512:        # never let a stray un-terminated reply grow
            self._rxbuf = ""

    # -- the radio's own menu numbers (profile menu_probe / menu_gone) --------------------------------
    def _menu_wire(self, n: int):
        """The radio's own number for the table's item n; None = this radio has no such item, or which
        numbering it has isn't known yet and n is one that moves."""
        gone = getattr(self.profile, "menu_gone", ()) or ()
        if not gone or n < min(gone) or self._menu_layout == "old":
            return n
        if self._menu_layout is None or n in gone:
            return None
        return n - sum(1 for g in gone if g < n)

    def _menu_logical(self, w: int):
        """The table's number for the radio's item w (the inverse of _menu_wire); None = not known yet."""
        gone = getattr(self.profile, "menu_gone", ()) or ()
        if not gone or w < min(gone) or self._menu_layout == "old":
            return w
        if self._menu_layout is None:
            return None
        n = w
        for g in sorted(gone):
            if g <= n:
                n += 1
        return n

    def _ex_out(self, cmd: str) -> str:
        """A command on its way to the radio, its EX items renumbered as the radio numbers them; an item the
        radio doesn't have, or one that moves before the numbering is known, is left out (nothing sent for it).
        The probe's own read goes as it is: its answer says which numbering the radio has."""
        if "EX" not in cmd or not getattr(self.profile, "menu_gone", ()):
            return cmd
        w, probe = self._ex_width, getattr(self.profile, "menu_probe", 0)
        parts, out = cmd.split(";"), []
        tail = parts.pop()                         # what follows the last ';' ("" for a whole command)
        for part in parts:
            if part.startswith("EX") and len(part) >= 2 + w and part[2:2 + w].isdigit():
                n = int(part[2:2 + w])
                if not (self._menu_layout is None and n == probe and len(part) == 2 + w):
                    wn = self._menu_wire(n)
                    if wn is None:
                        continue
                    part = f"EX{wn:0{w}d}{part[2 + w:]}"
            out.append(part + ";")
        return "".join(out) + tail

    def _ex_in(self, m: str):
        """An EX answer from the radio, renumbered as the table numbers it (None: not one to take: an item
        that moves, before the numbering is known). The probe's answer settles the numbering first."""
        gone = getattr(self.profile, "menu_gone", ()) or ()
        w = self._ex_width
        if not gone or len(m) < 2 + w or not m[2:2 + w].isdigit():
            return m
        wn, val = int(m[2:2 + w]), m[2 + w:]
        if self._menu_layout is None and wn == getattr(self.profile, "menu_probe", 0):
            self._note_menu_layout(val)
        n = self._menu_logical(wn)
        if n is None:
            return None
        return f"EX{n:0{w}d}{val}"

    def _note_menu_layout(self, val: str) -> None:
        """The probe answered: a value as wide as the table's item there is the older numbering, one as wide
        as the item the newer numbering has there is the newer (FT-991A 143: TUNER SELECT 1 digit / VOX
        GAIN 3). Then every menu read held back meanwhile goes out, in the radio's own numbers."""
        probe, gone = getattr(self.profile, "menu_probe", 0), getattr(self.profile, "menu_gone", ())
        n_new = probe
        for g in sorted(gone):
            if g <= n_new:
                n_new += 1
        it_old, it_new = self._menu_index.get(probe), self._menu_index.get(n_new)
        if it_old is None or it_new is None or not val.isdigit():
            return
        if len(val) == it_old.digits and len(val) != it_new.digits:
            self._menu_layout = "old"
        elif len(val) == it_new.digits:
            self._menu_layout = "new"
        else:
            return
        self.state["menu_layout"] = self._menu_layout
        self._emit_state()
        self._menu_resend = True      # the poll sends them (not from here: this runs inside the radio's answer)

    def _parse(self, msg: str) -> None:  # noqa: C901 - flat prefix dispatch, kept readable
        m = msg
        if m.startswith("EX") and len(m) >= 6 and m[2:5].isdigit():
            m = self._ex_in(m)                 # the radio's menu numbers -> the table's
            if m is None:
                return
            # A few menu items ride the state channel too (_EX_STATE): TUNER SELECT, so the UI
            # shows the ATAS up/down controls only when ATAS is the selected tuner; CW BFO and CW
            # FREQ DISPLAY, which place CW on the AF scope. `m` has no trailing ';' here
            # (stripped in _on_bytes), so reply = <read prefix><value>, value = index.
            for attr, key in self._EX_STATE:
                rd = getattr(self.profile, attr, "")
                prefix = rd.rstrip(";")                      # e.g. "EX143"
                if prefix and m.startswith(prefix):
                    vs = m[len(prefix):].rstrip(";")
                    if vs.isdigit() and int(vs) != self.state.get(key):
                        self.state[key] = int(vs)
                        self._emit_state()
            self._note_data_menu(m)
            self._handle_ex_reply(m)     # SET-menu reply -> separate menu channel
            return
        changed = True
        meter_changed = False            # SM0 / RM ride the lightweight meter channel
        if m.startswith("FA") and len(m) >= 11 and m[2:11].isdigit():
            changed = self._note_dial(int(m[2:11]))
        elif m.startswith("FB") and len(m) >= 11 and m[2:11].isdigit():
            self.state["freq_b"] = int(m[2:11])                   # VFO-B: where a split transmits
        elif m.startswith("OI") and len(m) >= 22 and m[5:14].isdigit():   # VFO-B's IF: its frequency and mode
            self.state["freq_b"] = int(m[5:14])
            self.state["mode_b"] = MD_DECODE.get(m[21].upper(), self.state.get("mode_b", ""))
        elif m.startswith("MD0") and len(m) >= 4:
            name = MD_DECODE.get(m[3].upper())
            if name:
                self.state["mode_name"] = name
                self.state["main"]["mode_name"] = name
            else:
                changed = False
        elif m.startswith("SM0") and len(m) >= 6 and m[3:6].isdigit():
            self._set_smeter(int(m[3:6])); meter_changed = True; changed = False
        elif m.startswith("RM") and len(m) >= 6 and m[2:6].isdigit():   # READ METER (TX meters)
            key = YAESU_METER_BY_P1.get(m[2])
            if key and self.state.get("meter") == key:
                self.state["meter_val"] = min(255, int(m[3:6])); meter_changed = True
            changed = False
            if key == "SWR":
                changed = self._note_swr(min(255, int(m[3:6])))
        elif m.startswith("PC") and len(m) >= 5 and m[2:5].isdigit():
            self._pc_raw = int(m[2:5])
            self.state["rfpwr"] = _unscale(int(m[2:5]), self._max_watts())
        elif m.startswith("AG0") and len(m) >= 6 and m[3:6].isdigit():
            self.state["af"] = int(m[3:6])
        elif m.startswith("RG0") and len(m) >= 6 and m[3:6].isdigit():
            self.state["rf"] = int(m[3:6])
        elif m.startswith("SQ0") and len(m) >= 6 and m[3:6].isdigit():
            self.state["sql"] = _unscale(int(m[3:6]), 100)
        elif m.startswith("MG") and len(m) >= 5 and m[2:5].isdigit():
            self.state["mic"] = _unscale(int(m[2:5]), 100)
        elif m.startswith("GT0") and len(m) >= 4:
            self.state["agc"] = AGC_READ.get(m[3], self.state.get("agc", 2))
        elif m.startswith("NB0") and len(m) >= 4:
            self.state["nb"] = 1 if m[3] == "1" else 0
        elif m.startswith("NL0") and len(m) >= 6 and m[3:6].isdigit():
            self.state["nb_level"] = _unscale(int(m[3:6]), 10)
        elif m.startswith("NR0") and len(m) >= 4:
            self.state["nr"] = 1 if m[3] == "1" else 0
        elif m.startswith("RL0") and len(m) >= 5 and m[3:5].isdigit():
            self.state["nr_level"] = _unscale(int(m[3:5]), 15)
        elif m.startswith("BC0") and len(m) >= 4:
            self.state["anotch"] = 1 if m[3] == "1" else 0       # DNF (auto notch)
        elif m.startswith("BP00") and len(m) >= 7:
            self.state["mnotch"] = 1 if m[4:7] == "001" else 0
        elif m.startswith("BP01") and len(m) >= 7 and m[4:7].isdigit():
            self.state["mnotch_pos"] = _unscale(int(m[4:7]), 320)
        elif m.startswith("PA0") and len(m) >= 4 and m[3].isdigit():
            self.state["preamp"] = int(m[3])             # 0 IPO / 1 AMP1 / 2 AMP2
        elif m.startswith("RA0") and len(m) >= 4:
            self.state["att"] = 1 if m[3] == "1" else 0
        elif m.startswith("LK") and len(m) >= 3 and m[2] in ("0", "1"):
            self.state["lock"] = (m[2] == "1")
        elif m.startswith("NA0") and len(m) >= 4:                  # narrow/wide -> FIL1/FIL2
            self.state["narrow"] = 1 if m[3] == "1" else 0
            self.state["filter"] = 2 if m[3] == "1" else 1
            self.state["filter_name"] = "FIL2" if m[3] == "1" else "FIL1"
        elif m.startswith("CT0") and len(m) >= 4 and m[3].isdigit():   # CTCSS/DCS mode
            self.state["tone_mode"] = int(m[3])
        elif m.startswith("CN0") and len(m) >= 7 and m[4:7].isdigit():  # CN0<p2><nnn> tone/DCS number
            if m[3] == "0":
                self.state["tone_freq"] = int(m[4:7])
            elif m[3] == "1":
                self.state["dcs_code"] = int(m[4:7])
        elif m.startswith("OS0") and len(m) >= 4 and m[3] in ("0", "1", "2"):  # repeater shift
            self.state["rpt_shift"] = int(m[3])
        elif m.startswith("SH0") and self._sh_onoff and len(m) >= 6 and m[3] in "01" and m[4:6].isdigit():
            self.state["width"] = int(m[4:6]) if m[3] == "1" else 0   # FT-891: WIDTH OFF = the default (00)
        elif m.startswith("SH0") and not self._sh_onoff and len(m) >= 5 and m[3:5].isdigit():   # DSP width code (0-21)
            self.state["width"] = int(m[3:5])
        elif m.startswith("CO0") and len(m) >= 8 and m[4:8].isdigit():   # CONTOUR/APF: CO0<p2><nnnn>
            p2, nnnn = m[3], int(m[4:8])
            if p2 == "0":   self.state["contour"] = 1 if nnnn else 0
            elif p2 == "1": self.state["contour_freq"] = nnnn
            elif p2 == "2": self.state["apf"] = 1 if nnnn else 0
            elif p2 == "3": self.state["apf_freq"] = nnnn
        elif m.startswith("ML0") and len(m) >= 6 and m[3:6].isdigit():   # monitor on/off
            self.state["mon"] = 1 if int(m[3:6]) else 0
        elif m.startswith("ML1") and len(m) >= 6 and m[3:6].isdigit():   # monitor level 0-100
            self.state["mon_level"] = _unscale(int(m[3:6]), 100)
        elif m.startswith("PR0") and len(m) >= 4 and m[3].isdigit():     # speech processor on/off
            self.state["comp"] = 1 if m[3] == "2" else 0
        elif m.startswith("PR1") and len(m) >= 4 and m[3].isdigit():     # parametric mic EQ on/off
            self.state["param_eq"] = 1 if m[3] == "2" else 0
        elif m.startswith("TS") and len(m) >= 3 and m[2] in ("0", "1"):  # TXW
            self.state["txw"] = int(m[2])
        elif m.startswith("BI") and len(m) >= 3 and m[2] in ("0", "1"):  # CW break-in
            self.state["bkin"] = int(m[2])
        elif m.startswith("KR") and len(m) >= 3 and m[2] in ("0", "1"):  # CW keyer on/off
            self.state["keyer"] = int(m[2])
        elif m.startswith("KS") and len(m) >= 5 and m[2:5].isdigit():    # keyer speed (WPM)
            self.state["key_speed"] = int(m[2:5])
        elif m.startswith("KP") and len(m) >= 4 and m[2:4].isdigit():    # CW pitch code (0-75)
            self.state["key_pitch"] = int(m[2:4])
        elif m.startswith("CS") and len(m) >= 3 and m[2] in ("0", "1"):  # CW spot
            self.state["spot"] = int(m[2])
        elif m.startswith("SC") and len(m) >= 3 and m[2] in ("0", "1", "2"):  # scan
            self.state["scan"] = int(m[2])
        elif m.startswith("FS") and len(m) >= 3 and m[2] in ("0", "1"):  # fast tuning step
            self.state["fast"] = int(m[2])
        elif m.startswith("FT") and len(m) >= 3 and m[2] in ("0", "1"):
            self.state["split"] = 1 if m[2] == "1" else 0
        elif m.startswith("RT") and len(m) >= 3 and m[2] in ("0", "1"):
            self.state["rit"] = 1 if m[2] == "1" else 0
        elif m.startswith("AC") and len(m) >= 5 and m[4] in ("0", "1", "2"):
            self.state["tuner"] = 1 if m[4] in ("1", "2") else 0  # AC00X: 0 off, 1 on, 2 tuning
            self._ac_tuning = m[4] == "2"
        elif m.startswith("IF") and len(m) >= 14 and m[5:14].isdigit():
            changed = self._note_dial(int(m[5:14]))               # freq; mode via MD0;
            if len(m) >= 19 and m[14] in "+-" and m[15:19].isdigit():   # ...and the clarifier offset (Hz)
                hz = int(m[15:19]) * (-1 if m[14] == "-" else 1)
                if hz != self.state.get("rit_freq"):
                    self.state["rit_freq"] = hz
                    changed = True
        elif m.startswith("TX") and len(m) >= 3:
            ptt = m[2] in ("1", "2")                              # status only; never keyed here
            if m[2] == "2" and self.state.get("tuner_select") == 3 and not self._atas_busy:
                self._atas_pos = None                             # the radio's own TUNE or mic: it may have moved
            if ptt and not self.state.get("ptt"):
                self.state["hi_swr"] = False                      # a new transmission: its own SWR
            self.state["ptt"] = ptt
        else:
            changed = False
        if changed:
            self._emit_state()
        elif meter_changed:
            self._emit_meter()           # meter-only: tiny frame, no full-state re-serialize

    def _set_freq_state(self, hz: int) -> None:
        if hz != self.state.get("freq"):
            self.state["hi_swr"] = False             # HI-SWR was the last frequency's
        self.state["freq"] = hz
        self.state["main"]["freq"] = hz
        self._sync_offset()                          # another band: its own repeater offset

    def _note_dial(self, hz: int) -> bool:
        """The radio answered its dial frequency (FA, IF). While it transmits, an answer that is where the
        transmission goes (_tx_of) is not taken as the dial: freq stays the receive frequency, so the VFO
        never puts the shift on twice. (On the operator's FT-991A the VFO, FA polled all the while, stayed on
        the receive frequency through a shifted transmission, 2026-11-30: its FA answers the dial. Its CAT
        reference doesn't say, so a radio that answers with its TX frequency is covered too.) Any other
        answer while transmitting is the dial turned. False = nothing changed."""
        cur = int(self.state.get("freq") or 0)
        if self.state.get("ptt") and hz != cur and hz == self._tx_of(cur):
            return False
        self._set_freq_state(hz)
        return True

    _FM_MODES = ("FM", "FM-N", "DATA-FM", "C4FM")    # the modes a repeater shift (OS) works in

    def _tx_of(self, f: int) -> int:
        """Where a transmission goes from the dial frequency f, when that isn't f itself: VFO-B while split
        (FT1, once FB has answered), else f with the band's repeater offset added (OS + shift) or taken
        off (- shift) in an FM mode, once the radio's RPT SHIFT menu item for the band has answered.
        0 = it transmits on f (or where isn't known)."""
        s = self.state
        if (s.get("split") or 0) > 0:
            b = int(s.get("freq_b") or 0)
            return b if b > 0 and b != f else 0
        off, sh = int(s.get("offset") or 0), s.get("rpt_shift") or 0
        if f > 0 and off > 0 and sh in (1, 2) and s.get("mode_name") in self._FM_MODES:
            return f + off if sh == 1 else f - off
        return 0

    def _note_rpt_offset(self, num: int, val) -> bool:
        """An RPT SHIFT menu item answered (kHz): kept for its band. True when the offset of the
        band the radio is on changed (state["offset"])."""
        if not any(n == num for n, _lo, _hi in getattr(self.profile, "rpt_offset_menus", ())):
            return False
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            return False
        self._rpt_offsets[num] = val * 1000
        return self._sync_offset()

    def _note_notch_width(self, num: int, val) -> bool:
        """The IF NOTCH WIDTH item answered (profile.notch_width_menu): NARROW / WIDE -> state mnotch_w 2 / 0
        (the DSP tab's key numbers: 0 WIDE, 1 MID, 2 NAR), and mnotch_w_ok. Any other answer (a number of
        the wrong width, say) means this radio numbers its menu otherwise: the keys then write nothing.
        True when the state changed."""
        if not num or num != getattr(self.profile, "notch_width_menu", 0):
            return False
        ok = val in ("NARROW", "WIDE")
        before = (self.state.get("mnotch_w_ok"), self.state.get("mnotch_w"))
        self.state["mnotch_w_ok"] = ok
        if ok:
            self.state["mnotch_w"] = 2 if val == "NARROW" else 0
        return (self.state["mnotch_w_ok"], self.state.get("mnotch_w")) != before

    def _note_swr(self, raw: int) -> bool:
        """An SWR reading (RM6): while the radio transmits, one at or past its 3:1 mark (profile hi_swr_raw)
        lights HI-SWR, as its screen does; it stays lit after the transmission (a tune that couldn't match)
        until the next one or another frequency. True when HI-SWR changed."""
        self.state["swr_raw"] = raw
        self._swr_n += 1
        lim = getattr(self.profile, "hi_swr_raw", 0)
        if not lim or not self.state.get("ptt") or self.state.get("hi_swr") or raw < lim:
            return False
        self.state["hi_swr"] = True
        return True

    def _note_tbw(self, num: int, val) -> bool:
        """The SSB TX BPF item answered (profile tbw_menu): state tbw = the index of its choice. True when it
        changed."""
        if not num or num != getattr(self.profile, "tbw_menu", 0):
            return False
        it = self._menu_index.get(num)
        if it is None or val not in (it.options or []):
            return False
        i = it.options.index(val)
        if self.state.get("tbw") == i:
            return False
        self.state["tbw"] = i
        return True

    def set_tbw(self, w: int) -> None:
        """The TBW keys: the SSB TX BPF item set to choice w, then read back (set_menu): the lit key follows
        the radio's answer. Nothing when the radio has no such item or w isn't one of its choices."""
        num = getattr(self.profile, "tbw_menu", 0)
        it = self._menu_index.get(num)
        if it is None or not it.options or not 0 <= int(w) < len(it.options):
            return
        self.set_menu(num, it.options[int(w)])

    def set_mnotch_w(self, width: int) -> None:
        """The manual notch's width: a Yaesu has two, its IF NOTCH WIDTH menu item's WIDE (0) and NARROW
        (2); MID (1) it doesn't have. Written only once the radio has answered that item as NARROW / WIDE
        (mnotch_w_ok), then read back (set_menu): the state follows the radio's answer."""
        num = getattr(self.profile, "notch_width_menu", 0)
        if not num or not self.state.get("mnotch_w_ok") or width not in (0, 2):
            return
        self.set_menu(num, "WIDE" if width == 0 else "NARROW")

    def _sync_offset(self) -> bool:
        """state["offset"] = the repeater offset of the band the radio is on, as its menu answered
        (0: not known yet, or a band without one). True when it changed."""
        f = int(self.state.get("freq", 0) or 0)
        off = 0
        for n, lo, hi in getattr(self.profile, "rpt_offset_menus", ()):
            if lo <= f <= hi:
                off = getattr(self, "_rpt_offsets", {}).get(n, 0)
                break
        if self.state.get("offset") == off:
            return False
        self.state["offset"] = off
        return True

    def _max_watts(self) -> int:
        return HF_MAX_W if int(self.state.get("freq", 0)) < 54_000_000 else VU_MAX_W

    def _set_smeter(self, level: int) -> None:
        level = max(0, min(255, level))
        scaled = round(level / 255 * 241)            # 0..255 -> the 0..241 S-scale
        s = smeter_label(scaled)
        self.state["smeter"] = scaled
        self.state["smeter_s"] = s
        self.state["main"]["smeter"] = scaled
        self.state["main"]["smeter_s"] = s
        if self.state.get("meter", "S") == "S":
            self.state["meter_val"] = min(240, round(level / 255 * 240))

    # settings read each panel refresh (also primed on connect) — keep the
    # fast-changing freq/mode/smeter/tx out of here; those poll every cycle.
    _SETTINGS = ("PC;", "AG0;", "RG0;", "SQ0;", "MG;", "GT0;",
                 "NB0;", "NL0;", "NR0;", "RL0;", "BC0;", "BP00;", "BP01;",   # (BP01: the notch frequency)
                 "PA0;", "RA0;", "LK;", "NA0;", "FT;", "FB;", "OI;", "RT;", "AC;",   # (FB: VFO-B, a split's TX; OI its mode)
                 "CT0;", "CN00;", "CN01;", "OS0;",     # FM Tone/DCS mode + tone/DCS number + shift
                 "SH0;", "CO00;", "CO01;", "CO02;", "CO03;",   # width + contour/APF
                 "ML0;", "ML1;", "PR0;", "PR1;", "TS;",        # monitor + processor/param-EQ + TXW
                 "BI;", "KR;", "KS;", "KP;", "CS;",            # CW break-in/keyer/speed/pitch/spot
                 "SC;", "FS;",                                  # scan + fast step
                 "IF;")                                         # the clarifier offset (the radio's screen: CLAR)
    # SET-menu items the UI needs outside the Settings tab: (profile read attribute, state key).
    # Read on connect and with the panel round-robin; a value change emits a full state frame.
    _EX_STATE = (("atas_read", "tuner_select"),   # TUNER SELECT: 3 = ATAS (antenna up/down)
                 ("cw_bfo_read", "cw_bfo"),        # FT-891 07-07 CW BFO: 0 USB / 1 LSB / 2 AUTO
                 ("cw_disp_read", "cw_disp"))      # CW FREQ DISPLAY: 1 = dial shows the zero beat

    _CMD_DT = 0.02                               # inter-command pacing; 0.02 is the FT-991A CAT floor

    def _poll(self) -> None:
        # The FT-991A is CAT-bound: every read is a query/reply round-trip with a small
        # inter-command gap. So poll the METER (SM0 + the selected TX meter) every cycle, send
        # freq/mode/PTT a few times a second, and round-robin ONE panel setting per cycle so a
        # full-panel refresh never blocks the meter for a long burst. ~12 Hz S-meter.
        cyc = 0
        while not self._poll_stop.is_set():
            # stuck-TX failsafe (every cycle): never leave the radio keyed past the time-out.
            if (self._ptt_deadline and time.monotonic() >= self._ptt_deadline
                    and self.state.get("ptt")):
                self.set_ptt(False)
            # CW-TX indicator auto-clear: the rig's keyer plays a bounded message and returns
            # to RX on its own; clear the 'transmitting' flag once it's done.
            if self._cw_deadline and time.monotonic() >= self._cw_deadline:
                self.stop_cw()
            if self._menu_resend:                    # the menu numbering just became known: the reads held back
                self._menu_resend = False
                for c in getattr(self, "_panel_cmds", ()):
                    if c.startswith("EX") and not self._poll_stop.is_set():
                        self._send(c)
                        time.sleep(self._CMD_DT)
            self._send("SM0;")                       # S-meter — every cycle (the fast needle)
            time.sleep(self._CMD_DT)
            mkey = self.state.get("meter", "S")      # selected TX meter (S comes from SM0)
            if mkey in YAESU_METER and tx_meter_due(self.state) and not self._poll_stop.is_set():
                self._send(f"RM{YAESU_METER[mkey]};")
                time.sleep(self._CMD_DT)
            # while it transmits, the SWR too whatever the meter shows (HI-SWR: _note_swr), every other cycle
            if (self.state.get("ptt") and mkey != "SWR" and cyc % 2 == 1 and getattr(self.profile, "hi_swr_raw", 0)
                    and not self._poll_stop.is_set()):
                self._send("RM6;")
                time.sleep(self._CMD_DT)
            if cyc % 4 == 0 and not self._poll_stop.is_set():      # freq / mode / PTT ~3x/s
                split = (self.state.get("split") or 0) > 0           # ...and VFO-B while split: it transmits there
                for cmd in ("FA;", "MD0;", "TX;") + (("FB;",) if split else ()):
                    if self._poll_stop.is_set():
                        break
                    self._send(cmd)
                    time.sleep(self._CMD_DT)
            if not self._poll_stop.is_set():
                self._poll_panel_rr()                # one panel setting per cycle (~2 s full refresh)
            cyc += 1
            self._poll_stop.wait(self._CMD_DT)       # short gap between cycles

    def _poll_panel_rr(self) -> None:
        """Send ONE panel setting per call, round-robin through _SETTINGS, so the full panel
        re-reads gradually without a burst that would stall the meter."""
        cmds = getattr(self, "_panel_cmds", None) or self._SETTINGS
        n = len(cmds)
        i = getattr(self, "_panel_i", 0) % n
        self._panel_i = i + 1
        cmd = cmds[i]
        if cmd == "NA0;" and self.state.get("mode_name") == "C4FM":
            return                                   # FT-991A hangs on NA0; while in C4FM
        self._send(cmd)
        time.sleep(self._CMD_DT)

    # -- commands the server dispatches --------------------------------------
    def set_freq(self, hz: int) -> None:
        hz = max(30_000, min(470_000_000, int(hz)))
        self._set_freq_state(hz)
        self._send(f"FA{hz:09d};")
        self._emit_state()

    def tune(self, delta_hz: int) -> None:
        self.set_freq(int(self.state.get("freq", 0)) + int(delta_hz))

    def set_mode(self, mode, filt: Optional[int] = None) -> None:
        # the server hands us the Icom CI-V code; map code -> name -> Yaesu MD
        name = mode if isinstance(mode, str) else civ.MODES.get(mode)
        md = YAESU_MD.get(name)
        if not md:
            return
        self.state["mode_name"] = name
        self.state["main"]["mode_name"] = name
        self._send(f"MD0{md};")
        if filt is not None:
            self.set_filter(filt)
        self._emit_state()

    def set_data(self, on: bool) -> None:
        pass          # Icom-only switch; on Yaesu, DATA-USB / DATA-LSB / DATA-FM are modes of their own

    def set_filter(self, filt: int) -> None:
        # FT-991A has narrow/wide (NA0), not 3 discrete filters: FIL1 = wide,
        # FIL2/FIL3 = narrow. Reflect the choice and tell the radio.
        narrow = 0 if int(filt) <= 1 else 1
        self.state["filter"] = int(filt)
        self.state["filter_name"] = f"FIL{int(filt)}"
        if self.state.get("mode_name") != "C4FM":     # FT-991A hangs on NA0; in C4FM
            self._send(f"NA0{narrow};")
        self._emit_state()

    def set_band(self, band: str) -> None:
        d = self.profile.band_default(band)
        if d:
            self.set_freq(d)

    select_band = set_band

    def set_meter(self, key: str) -> None:
        self.state["meter"] = key
        # S rides the S-meter (SM0); the others are TX meters read via RM. Reset the bar
        # and kick an immediate read so it doesn't show a stale value from the last meter.
        self.state["meter_val"] = self.state.get("smeter", 0) if key == "S" else 0
        if key in YAESU_METER:
            self._send(f"RM{YAESU_METER[key]};")
        self._emit_state()

    def select_vfo(self, code: int) -> None:
        code = int(code)
        if code == 0xA0:                              # A=B (copy VFO-A -> VFO-B)
            self._send("AB;")
            self._send("FB;")                         # VFO-B read back now, not with the round-robin
            self._send("OI;")                         # ...and its mode
        elif code == 0xB0:                            # swap A/B
            self._send("SV;")
            self._send("FA;")
            self._send("FB;")
            self._send("OI;")
        # 0x00/0x01 (select A/B): the FT-991A has no active-VFO selector — no-op.

    # Memory recall is an IC-728 (legacy CI-V) feature; no-op on Yaesu so the shared dispatch is safe.
    def recall_memory(self, ch: int) -> None: pass
    def memory_to_vfo(self) -> None: pass

    def set_level(self, sub: int, value: int) -> None:
        value = max(0, min(255, int(value)))
        key = None
        cmd = None
        if sub == 0x01:                               # AF gain   AG0 000-255
            key, cmd = "af", f"AG0{value:03d};"
        elif sub == 0x02:                             # RF gain   RG0 000-255
            key, cmd = "rf", f"RG0{value:03d};"
        elif sub == 0x03:                             # squelch   SQ0 000-100
            key, cmd = "sql", f"SQ0{_scale(value, 100):03d};"
        elif sub == 0x0A:                             # RF power  PC 005-100 W (band-capped)
            key, cmd = "rfpwr", f"PC{max(5, _scale(value, self._max_watts())):03d};"
        elif sub == 0x0B:                             # mic gain  MG 000-100
            key, cmd = "mic", f"MG{_scale(value, 100):03d};"
        elif sub == 0x06:                             # DNR level RL0 01-15
            key, cmd = "nr_level", f"RL0{max(1, _scale(value, 15)):02d};"
        elif sub == 0x12:                             # NB level  NL0 000-010
            key, cmd = "nb_level", f"NL0{_scale(value, 10):03d};"
        elif sub == 0x0E:                             # processor PL 000-100
            key, cmd = "comp_level", f"PL{_scale(value, 100):03d};"
        elif sub == 0x0D:                             # manual notch freq BP01 001-320 (x10 Hz)
            key, cmd = "mnotch_pos", f"BP01{max(1, _scale(value, 320)):03d};"
        elif sub == 0x07:                             # twin-PBT inner -> single IF shift
            off = max(-1200, min(1200, round((value - 128) / 127 * 1200 / 20) * 20))
            key, cmd = "pbt1", f"IS0{'+' if off >= 0 else '-'}{abs(off):04d};"
        elif sub == 0x15:                             # monitor level ML1 000-100
            key, cmd = "mon_level", f"ML1{_scale(value, 100):03d};"
        # vox gain: VOX is never armed on a Yaesu, so its key and level are not offered (capabilities
        # tx_funcs); pbt2: one IF SHIFT, which pbt1 drives -> both ignored.
        if cmd is None:
            return
        if key:
            self.state[key] = value
        self._send(cmd)
        self._emit_state()

    def set_rx_func(self, name: str, on: bool) -> None:
        v = 1 if on else 0
        cmd = None
        if name == "nb":
            cmd = f"NB0{v};"
        elif name == "nr":
            cmd = f"NR0{v};"
        elif name == "anotch":
            cmd = f"BC0{v};"                          # DNF (digital/auto notch) on/off
        elif name == "mnotch":
            cmd = f"BP00{v:03d};"                     # IF (manual) notch BP00000; / BP00001;
        elif name == "comp":
            cmd = f"PR0{2 if on else 1};"             # speech processor on/off
        elif name == "mon":
            cmd = f"ML0{1 if on else 0:03d};"         # monitor on/off (ML0 000/001)
        # "vox": arms TX off mic audio -> never toggled here (safety)
        if cmd is None:
            return
        self.state[name] = v
        self._send(cmd)
        self._emit_state()

    def set_agc(self, mode: int) -> None:
        mode = max(1, min(3, int(mode)))             # 1 FAST / 2 MID / 3 SLOW
        self.state["agc"] = mode
        self._send(f"GT0{mode};")
        self._emit_state()

    def set_preamp(self, level) -> None:
        level = max(0, min(2, int(level)))           # 0 = IPO, 1 = AMP1, 2 = AMP2
        self.state["preamp"] = level
        self._send(f"PA0{level};")
        self._emit_state()

    def set_att(self, on: bool) -> None:
        self.state["att"] = 1 if on else 0           # FT-991A ATT is a single 12 dB step
        self._send(f"RA0{1 if on else 0};")
        self._emit_state()

    def set_lock(self, on: bool) -> None:
        self.state["lock"] = bool(on)
        self._send(f"LK{1 if on else 0};")
        self._emit_state()

    def set_split(self, on: bool) -> None:
        self.state["split"] = 1 if on else 0
        self._send("FT3;" if on else "FT2;")         # FT3 = TX on VFO-B (split on)
        if on:
            self._send("FB;")                        # where it now transmits
        self._emit_state()

    def set_rit(self, on: bool) -> None:
        self.state["rit"] = 1 if on else 0
        self._send(f"RT{1 if on else 0};")           # clarifier on/off
        self._emit_state()

    def set_rit_freq(self, hz: int) -> None:
        hz = max(-9999, min(9999, int(hz)))
        self.state["rit_freq"] = hz
        # clear then step to the absolute offset (Hamlib idiom); magnitude is 4 digits.
        self._send(f"RC;RU{hz:04d};" if hz >= 0 else f"RC;RD{-hz:04d};")
        self._emit_state()

    def set_narrow(self, on: bool) -> None:
        # NAR/WIDE — the IF filter narrow toggle (NA), i.e. the front-panel NAR key.
        self.state["narrow"] = 1 if on else 0
        self.state["filter"] = 2 if on else 1
        self.state["filter_name"] = "FIL2" if on else "FIL1"
        if self.state.get("mode_name") != "C4FM":          # NA0 hangs the rig in C4FM
            self._send(f"NA0{1 if on else 0};")
        self._emit_state()

    # -- FM Tone / DCS + repeater shift (FM-family modes) --------------------
    def set_tone_mode(self, v: int) -> None:
        v = max(0, min(4, int(v)))                          # CT P2: 0 OFF/1 TSQL/2 TONE/3 DCS/4 DCS-ENC
        self.state["tone_mode"] = v
        self._send(f"CT0{v};")
        self._emit_state()

    def set_tone_freq(self, idx: int) -> None:
        idx = max(0, min(49, int(idx)))                     # CTCSS tone number (Table 1)
        self.state["tone_freq"] = idx
        self._send(f"CN00{idx:03d};")
        self._emit_state()

    def set_dcs_code(self, idx: int) -> None:
        idx = max(0, min(103, int(idx)))                    # DCS code number (Table 2)
        self.state["dcs_code"] = idx
        self._send(f"CN01{idx:03d};")
        self._emit_state()

    def set_rpt_shift(self, v: int) -> None:
        v = max(0, min(2, int(v)))                          # OS P2: 0 simplex/1 +shift/2 -shift (FM only)
        self.state["rpt_shift"] = v
        if self.state.get("mode_name") in self._FM_MODES:
            self._send(f"OS0{v};")
        self._emit_state()

    def set_offset(self, hz: int) -> None:
        pass          # no CAT command of its own: the offset is a menu item (RPT SHIFT: FT-991A
                      # 080-083, FT-891 09-04 / 09-05)

    # -- DSP filter: WIDTH / CONTOUR / APF ------------------------------------
    def set_width(self, code: int) -> None:
        code = max(0, min(21, int(code)))                   # SH bandwidth code (per-mode table)
        self.state["width"] = code
        # FT-891: the WIDTH function ON with the code, OFF for the default (00); FT-991A: the code alone
        self._send((f"SH0{1 if code else 0}{code:02d};") if self._sh_onoff else f"SH0{code:02d};")
        self._emit_state()

    def set_contour(self, on: bool) -> None:
        self.state["contour"] = 1 if on else 0
        self._send(f"CO000001;" if on else "CO000000;")     # CO P2=0 on/off
        self._emit_state()

    def set_contour_freq(self, hz: int) -> None:
        hz = max(10, min(3200, int(hz)))
        self.state["contour_freq"] = hz
        self._send(f"CO01{hz:04d};")                        # CO P2=1 freq 0010-3200
        self._emit_state()

    def set_apf(self, on: bool) -> None:
        self.state["apf"] = 1 if on else 0
        self._send(f"CO020001;" if on else "CO020000;")     # CO P2=2 APF on/off
        self._emit_state()

    def set_apf_freq(self, v: int) -> None:
        v = max(0, min(50, int(v)))                         # CO P2=3: 0-50 = -250..+250 Hz
        self.state["apf_freq"] = v
        self._send(f"CO03{v:04d};")
        self._emit_state()

    # -- TX ops: TXW / quick-split / parametric mic EQ -----------------------
    def set_txw(self, on: bool) -> None:
        self.state["txw"] = 1 if on else 0                  # listen on the TX freq during split
        self._send(f"TS{1 if on else 0};")
        self._emit_state()

    def set_param_eq(self, on: bool) -> None:
        self.state["param_eq"] = 1 if on else 0
        self._send(f"PR1{2 if on else 1};")                 # PR P1=1 parametric mic EQ (1 off / 2 on)
        self._emit_state()

    def set_quick_split(self) -> None:
        if self.state.get("connected"):
            self._send("QS;")                               # one-touch split (VFO-B = VFO-A + offset)
            self._send("FT;")                               # ...read back now: split, and where it transmits
            self._send("FB;")

    # -- CW operating controls (CW modes) ------------------------------------
    def set_bkin(self, on: bool) -> None:
        self.state["bkin"] = 1 if on else 0
        self._send(f"BI{1 if on else 0};")
        self._emit_state()

    def set_keyer(self, on: bool) -> None:
        self.state["keyer"] = 1 if on else 0
        self._send(f"KR{1 if on else 0};")
        self._emit_state()

    def set_key_speed(self, wpm: int) -> None:
        wpm = max(4, min(60, int(wpm)))
        self.state["key_speed"] = wpm
        self._send(f"KS{wpm:03d};")
        self._emit_state()

    def set_key_pitch(self, code: int) -> None:
        code = max(0, min(75, int(code)))                   # KP 00-75 = 300-1050 Hz (10 Hz)
        self.state["key_pitch"] = code
        self._send(f"KP{code:02d};")
        self._emit_state()

    def set_spot(self, on: bool) -> None:
        self.state["spot"] = 1 if on else 0
        self._send(f"CS{1 if on else 0};")                  # CW spot tone (RX zero-beat aid)
        self._emit_state()

    def set_zero_in(self) -> None:
        if self.state.get("mode_name") in ("CW-USB", "CW-LSB"):
            self._send("ZI;")                               # auto zero-in on the received CW signal

    # -- operating: scan / fast tuning step ----------------------------------
    def set_scan(self, direction: int) -> None:
        direction = max(0, min(2, int(direction)))          # 0 off / 1 up / 2 down
        self.state["scan"] = direction
        self._send(f"SC{direction};")
        self._emit_state()

    def set_fast(self, on: bool) -> None:
        self.state["fast"] = 1 if on else 0
        self._send(f"FS{1 if on else 0};")
        self._emit_state()

    def set_tuner(self, on: bool) -> None:
        # Switch the internal ATU in (AC001) or out of line (AC000). This does NOT transmit.
        self.state["tuner"] = 1 if on else 0
        self._send("AC001;" if on else "AC000;")
        self._emit_state()

    _TUNE_START_S = 3.0          # how long the tune command has to show the radio transmitting
    _TUNE_MAX_S = 60.0           # how long a tune is watched at most (the radio ends it itself)

    def tune_atu(self) -> None:
        """Start an antenna-tuner cycle. Operator-triggered — the radio keys a brief carrier to tune
        (the same TX boundary as PTT). The radio self-limits the cycle, and the hardware TX time-out set on
        connect is the backstop if it ever sticks. The internal tuner: AC002, which also puts it in line;
        state tuning is True until the radio is back on receive (_watch_tune). With TUNER SELECT = ATAS (tuner_select 3) nothing is sent
        where no CAT command starts the ATAS's tune (profile atas_cat_tune: the FT-991A ignored AC002 and
        AC001): the radio's own TUNE key does it, or the operator by hand (atas_step). Nothing is sent while
        the radio is transmitting."""
        if not self.state.get("connected") or self.state.get("ptt"):
            return
        if self._tune_thread and self._tune_thread.is_alive():
            return                                    # one tune at a time
        atas = self.state.get("tuner_select") == 3
        if atas and not getattr(self.profile, "atas_cat_tune", False):
            if self._atas_auto_on():
                self._atas_start()                    # TeleRig's own tune (profile atas_auto, when measured)
            return
        if not atas:
            self.state["tuner"] = 1
        self._tune_cancel = threading.Event()
        self.state["tuning"] = True
        self._emit_state()
        self._tune_thread = threading.Thread(target=self._watch_tune, args=(("AC002;",), self._tune_cancel),
                                             daemon=True, name="yaesu-tune")
        self._tune_thread.start()

    def tune_stop(self) -> None:
        """STOP (the TX arbiter, txarb): the tune isn't watched further. Nothing is sent to the radio: its own
        tune ends on its own (or with its TUNE key). TeleRig's own ATAS tune stops its motor at once and unkeys
        (its thread's finally)."""
        self._tune_cancel.set()

    def tune_cap_s(self) -> Optional[float]:
        """How long the TX arbiter's tune claim may last (txarb._set_cap): TeleRig's own ATAS tune transmits up
        to its budget, so the claim outlives it by a few seconds; None = the arbiter's usual TUNE_CAP."""
        if not self._atas_auto_on():
            return None
        return self._atas_cfg().tx_budget(self._atas_pos is None) + 6.0

    # -- TeleRig's own ATAS tune (profile atas_auto) ------------------------------------------------------
    # The FT-991A refuses every CAT tune command with the ATAS selected (profile atas_cat_tune), so TeleRig does
    # what the radio's own tune does: on the operator's TUNE press it keys a low-power carrier, runs the antenna
    # with the mic UP / DWN emulation (UP; / DN; move it only while the radio transmits; receiving they'd step
    # the VFO), reads the SWR (RM6) as it goes and stops at the dip. The position is kept as motor time, the way
    # the radio keeps it: unknown, it first drives all the way in (homing: the radio does that without
    # transmitting, TeleRig can't). Bounded: one tune transmits at most AtasAuto.tx_budget() (the poll's
    # stuck-TX failsafe is armed past it, the arbiter's claim cap too); STOP, a drop or a disconnect unkeys at
    # once; mode and power are put back. OFF until the operator's measurements are in (AtasAuto.ready()).

    def _atas_cfg(self):
        a = getattr(self.profile, "atas_auto", None)
        return a if (a is not None and a.ready()) else None

    def _atas_auto_on(self) -> bool:
        """TUNE runs TeleRig's own ATAS tune: the ATAS selected, no CAT tune command, atas_auto measured."""
        return (self.state.get("tuner_select") == 3 and not getattr(self.profile, "atas_cat_tune", False)
                and self._atas_cfg() is not None)

    def _atas_report(self, result: str, best=None) -> None:
        self.state["atas_result"] = result
        self.state["atas_best"] = int(best or 0)
        self.state["atas_seq"] = int(self.state.get("atas_seq") or 0) + 1
        self._emit_state()

    def _atas_start(self) -> None:
        if time.time() < float(self.state.get("atas_wait_until") or 0):
            self._atas_report("wait")                # the motor's rest between tunes
            return
        cfg = self._atas_cfg()
        self._tune_cancel = threading.Event()
        self._atas_busy = True
        self.state["tuning"] = True
        self.state["atas_tuning"] = True
        self.state["atas_phase"] = ""
        self._emit_state()
        self._tune_thread = threading.Thread(target=self._atas_run, args=(cfg, self._tune_cancel),
                                             daemon=True, name="yaesu-atas")
        self._tune_thread.start()

    def _atas_band(self, hz: int) -> str:
        for b in getattr(self.profile, "bands", None) or []:
            if b.lo <= hz <= b.hi:
                return b.name
        return str(int(hz) // 1_000_000)

    def _atas_phase(self, phase: str) -> None:
        self.state["atas_phase"] = phase
        self._emit_state()

    def _atas_alive(self, cancel: threading.Event, keyed_at: float) -> bool:
        """Go on: not stopped, still connected, inside the budget, and the radio still transmitting (a TX
        answer that says receive twice in a row, past the first second: the radio, its TOT or the failsafe
        ended it)."""
        if cancel.is_set() or self._tp is None or self._poll_stop.is_set() or not self.state.get("connected"):
            return False
        if time.monotonic() >= self._atas_deadline:
            return False
        if keyed_at and time.monotonic() - keyed_at > 1.0:
            if not self.state.get("ptt"):
                self._atas_rx += 1
                if self._atas_rx >= 2:
                    return False
            else:
                self._atas_rx = 0
        return True

    def _atas_swr(self, cancel: threading.Event, timeout: float = 0.8) -> Optional[int]:
        """Ask for the SWR (RM6;) and wait for a fresh answer."""
        n = self._swr_n
        self._send("RM6;")
        end = time.monotonic() + timeout
        while time.monotonic() < end and not cancel.is_set():
            if self._swr_n != n:
                return int(self.state.get("swr_raw") or 0)
            cancel.wait(0.03)
        return None

    def _atas_move(self, cfg, cancel, keyed_at, lengthen: bool, secs: Optional[float] = None, watch: bool = False):
        """Run the motor one way: a press (UP; or DN;) every cfg.press_s while the radio transmits, the position
        moved by the time it ran. secs = how long (None: to the end of the travel). watch: read the SWR every
        press and stop once past the dip (a reading hysteresis_raw above the best, the best under 2:1).
        Returns (why, best_raw, best_pos): why = dip | done | end | stopped."""
        cmd = "UP;" if bool(lengthen) == bool(cfg.up_lengthens) else "DN;"
        travel = cfg.extend_s if lengthen else cfg.retract_s
        step = cfg.press_s / travel                      # the travel fraction one press moves it
        end = (time.monotonic() + secs) if secs is not None else None
        best, best_pos = None, self._atas_pos
        while True:
            if not self._atas_alive(cancel, keyed_at):
                return ("stopped", best, best_pos)
            if end is not None and time.monotonic() >= end:
                return ("done", best, best_pos)
            pos = self._atas_pos
            if secs is None and pos is not None and (pos >= 1.0 if lengthen else pos <= 0.0):
                return ("end", best, best_pos)
            n = self._swr_n
            self._send(cmd)
            if watch:
                self._send("RM6;")
            cancel.wait(cfg.press_s)
            if pos is not None:
                self._atas_pos = min(1.0, max(0.0, pos + (step if lengthen else -step)))
            if watch and self._swr_n != n:
                raw = int(self.state.get("swr_raw") or 0)
                if best is None or raw < best:
                    best, best_pos = raw, self._atas_pos
                elif best <= cfg.swr_good_raw and raw >= best + cfg.hysteresis_raw:
                    return ("dip", best, best_pos)

    def _atas_back_to(self, cfg, cancel, keyed_at, lengthen_was: bool, best_pos) -> None:
        """After passing the dip, run back to where the SWR was lowest."""
        if best_pos is None or self._atas_pos is None:
            return
        delta = abs(self._atas_pos - best_pos)
        if delta <= 0:
            return
        travel = cfg.retract_s if lengthen_was else cfg.extend_s    # back = the other way
        self._atas_phase("back")
        self._atas_move(cfg, cancel, keyed_at, not lengthen_was, secs=delta * travel)

    def _atas_direction(self, hz: int) -> bool:
        """Which way to run first: True = longer (a lower resonance). At an end, away from it; else toward the
        band's last good spot, else lower than the last tune = longer; else longer."""
        pos = self._atas_pos
        if pos is not None and pos <= 0.0:
            return True
        if pos is not None and pos >= 1.0:
            return False
        spot = self._atas_spots.get(self._atas_band(hz))
        if spot is not None and pos is not None and abs(spot[1] - pos) > 0.01:
            return spot[1] > pos
        if self._atas_last is not None:
            return hz < self._atas_last[0]
        return True

    def _atas_run(self, cfg, cancel: threading.Event) -> None:
        result, best = "error", None
        keyed_at = 0.0
        saved_pc = self._pc_raw
        saved_md = YAESU_MD.get(self.state.get("mode_name") or "")
        hz = int(self.state.get("freq") or 0)
        homing = self._atas_pos is None
        budget = cfg.tx_budget(homing)
        self._atas_rx = 0
        self._atas_deadline = time.monotonic() + budget + 2.0     # (re-set at the key; this covers the setup)
        try:
            if saved_md != cfg.mode:
                self._send(f"MD0{cfg.mode};")                     # a steady carrier (FM)
            self._send(f"PC{cfg.power:03d};")                     # low power
            if cancel.wait(0.4) or not self._atas_alive(cancel, 0.0):
                result = "stopped"
                return
            keyed_at = time.monotonic()
            self._atas_deadline = keyed_at + budget
            self._ptt_deadline = keyed_at + budget + 2.0          # the poll's stuck-TX failsafe, past the budget
            self.state["ptt"] = True
            self.state["ptt_tot"] = int(budget)
            self._send("TX1;")
            self._emit_state()
            cancel.wait(0.5)                                      # the carrier settles before the first reading
            if homing:
                self._atas_phase("home")
                why, _, _ = self._atas_move(cfg, cancel, keyed_at, False, secs=cfg.retract_s * cfg.home_margin)
                if why != "done":
                    result = "stopped"
                    return
                self._atas_pos = 0.0
            first = self._atas_swr(cancel)
            if first is not None and first <= cfg.swr_good_raw:
                result, best = "done", first                      # already matched: the motor stays put
                return
            lengthen = self._atas_direction(hz)
            self._atas_phase("sweep")
            why, best, best_pos = self._atas_move(cfg, cancel, keyed_at, lengthen, watch=True)
            if why == "end" and not (best is not None and best <= cfg.swr_good_raw):
                lengthen = not lengthen                           # nothing that way: the other way, once
                why, b2, p2 = self._atas_move(cfg, cancel, keyed_at, lengthen, watch=True)
                if b2 is not None and (best is None or b2 < best):
                    best, best_pos = b2, p2
            if why == "stopped" and not self._atas_alive(cancel, keyed_at) and time.monotonic() < self._atas_deadline:
                result = "stopped"
                return
            if best is not None and best <= cfg.swr_good_raw:
                if why in ("dip", "end", "stopped"):
                    self._atas_back_to(cfg, cancel, keyed_at, lengthen, best_pos)
                result = "done"
            else:
                result = "nomatch"
        except Exception:
            self._atas_pos = None                                 # where it stopped isn't known
            result = "error"
        finally:
            if keyed_at:
                try:
                    self._send("TX0;")                            # ALWAYS unkey
                except Exception:
                    pass
                self.state["ptt"] = False
                self._ptt_deadline = None
                self.state["ptt_tot"] = PTT_TIMEOUT
                self.state["atas_wait_until"] = time.time() + cfg.cooldown_s
            try:
                if saved_md and saved_md != cfg.mode:
                    self._send(f"MD0{saved_md};")                 # the operator's mode and power back
                if saved_pc is not None:
                    self._send(f"PC{saved_pc:03d};")
            except Exception:
                pass
            if result == "done" and self._atas_pos is not None:
                self._atas_spots[self._atas_band(hz)] = (hz, self._atas_pos)
                self._atas_last = (hz, self._atas_pos)
            if result == "done":
                self.state["hi_swr"] = False             # the sweep lit HI-SWR on the way to the match
            self._atas_busy = False
            self.state["tuning"] = False
            self.state["atas_tuning"] = False
            self.state["atas_phase"] = ""
            self._atas_report(result, best)

    def _tune_started(self) -> bool:
        """The radio is tuning: it transmits (its TX answer) or its AC answer says tuning (AC002). (Not a PO
        reading: what a Yaesu's RM answers on receive isn't documented.)"""
        return bool(self.state.get("ptt")) or self._ac_tuning

    def _watch_tune(self, tries, cancel: threading.Event) -> None:
        started = False
        for cmd in tries:
            if cancel.is_set() or self._tp is None or self._tune_started():
                break
            self._send(cmd)
            end = time.monotonic() + self._TUNE_START_S
            while time.monotonic() < end and not cancel.is_set() and self._tp is not None:
                cancel.wait(0.3)
                self._send("AC;TX;")                   # reads only: is it tuning, is it transmitting
                if self._tune_started():
                    started = True
                    break
            if started:
                break
        if started:
            self._emit_state()
            end = time.monotonic() + self._TUNE_MAX_S
            quiet = 0
            while time.monotonic() < end and self._tp is not None and not self._poll_stop.is_set():
                time.sleep(0.3)
                self._send("AC;TX;")
                quiet = 0 if self._tune_started() else quiet + 1
                if quiet >= 3:                         # about 1 s on receive: the tune is over
                    break
        self.state["tuning"] = False
        self._emit_state()

    def atas_step(self, direction: int) -> None:
        """Manually step the ATAS antenna motor (UP;/DN; = mic UP/DOWN emulation), the way
        'hold PTT + press UP/DWN on the mic' tunes the ATAS. ONLY acts while the operator is
        transmitting — otherwise UP;/DN; would shift the VFO — so this never keys TX itself and
        can't move anything unless the operator has already keyed PTT. The operator watches SWR
        (the UI switches the meter to SWR) and steps to the minimum, exactly as on the radio."""
        if not self.state.get("ptt") or not self.state.get("connected") or self._atas_busy:
            return
        self._atas_pos = None                      # moved by hand: TeleRig's own tune homes it next time
        self._send("UP;" if int(direction) > 0 else "DN;")

    def set_ptt(self, tx: bool, hold: Optional[float] = None) -> None:
        # Operator-driven from the UI (same as the Icom set_ptt). TX1; keys, TX0;
        # unkeys, bound by the stuck-TX failsafe (auto-unkey in _poll, on disconnect,
        # and on client drop): PTT_TIMEOUT, or `hold` for one SSTV picture (ptt_hold_s:
        # never past this radio's ptt_hold_max, inside its own TOT), shown as ptt_tot.
        # The TX; poll keeps state["ptt"] in sync with the radio.
        tx = bool(tx)
        self.state["ptt"] = tx
        secs = ptt_hold_s(self.profile, hold) if tx else 0.0
        self._ptt_deadline = (time.monotonic() + secs) if tx else None
        self.state["ptt_tot"] = int(secs) if tx else PTT_TIMEOUT
        self._send("TX1;" if tx else "TX0;")
        self._emit_state()

    # -- CW message transmit (operator-triggered) ----------------------------
    def send_cw(self, text: str, wpm: int = 18) -> None:
        """Transmit a typed CW message by host-timed keying of the DTR line on the
        sibling (Standard) USB port — the proven FT-991A method (N1MM/fldigi/cwdaemon).
        Operator-triggered, one bounded message per call; the rig shapes the CW envelope."""
        if getattr(self.profile, "cw_send", "") != "line" or not self.state.get("connected"):
            return
        if not (self._key_port and self._key_port.is_open):
            return                                       # CW key port unavailable
        if self.state.get("mode_name") not in ("CW-USB", "CW-LSB"):
            return                                       # only meaningful in CW (the UI guards too)
        if self.state.get("cw_tx") or (self._cw_thread and self._cw_thread.is_alive()):
            return                                       # re-entrancy guard: one message keys at a time
        msg = "".join(c for c in str(text).upper() if c in CW_YAESU_CHARS)[:80]
        if not msg.strip():
            return
        wpm = max(4, min(60, int(wpm)))
        abort = threading.Event()
        self._cw_abort = abort
        self._cw_deadline = time.monotonic() + cw_duration(msg, wpm) + 3.0   # failsafe backstop
        self.state["cw_tx"] = True
        self._emit_state()
        # Key on a thread: timing is host-driven and must not block the asyncio loop.
        t = threading.Thread(target=self._cw_key_seq, args=(msg, wpm, abort),
                             daemon=True, name="yaesu-cw")
        self._cw_thread = t
        t.start()

    def _cw_key_seq(self, msg: str, wpm: int, abort: threading.Event) -> None:
        kp = self._key_port
        seq = cw_elements(msg, wpm)
        if _WINMM:
            try: _WINMM.timeBeginPeriod(1)
            except Exception: pass
        try:
            for down, dur in seq:
                if abort.is_set() or self._poll_stop.is_set() or not self.state.get("connected"):
                    break
                if kp:
                    kp.key(down)                         # DTR: True = key down (element)
                _sleep_until(time.perf_counter() + dur, abort)
        finally:
            if kp:
                kp.key(False)                            # ALWAYS end key-up
            if _WINMM:
                try: _WINMM.timeEndPeriod(1)
                except Exception: pass
            self._cw_deadline = None
            if self.state.get("cw_tx"):
                self.state["cw_tx"] = False
                self._emit_state()

    def _key_up(self) -> None:
        if self._key_port:
            self._key_port.key(False)

    def stop_cw(self) -> None:
        """Stop an in-progress CW message and force the key line up immediately."""
        if self._cw_abort:
            self._cw_abort.set()
        self._key_up()                                   # DTR low (key up)
        self._cw_deadline = None
        if self.state.get("cw_tx"):
            self.state["cw_tx"] = False
            self._emit_state()

    # -- SET menus (Yaesu EX) ------------------------------------------------
    def menu_item(self, num):
        """The connected profile's MenuItem for this menu number, or None."""
        return self._menu_index.get(int(num))

    def get_menu(self, num) -> None:
        it = self._menu_index.get(int(num))
        if it is not None:
            self._send(menu_engine.yaesu_read_cmd(it))

    def read_menu_group(self, group) -> None:
        """Lazily read one menu category (sent spaced on a thread so it never blocks the
        WS loop or floods the fast freq/mode/S-meter poll)."""
        items = [it for it in (getattr(self.profile, "menu", None) or []) if it.group == group]
        if not items:
            return

        def _run():
            for it in items:
                if self._poll_stop.is_set() or self._tp is None:   # bail if disconnected mid-read
                    break
                self._send(menu_engine.yaesu_read_cmd(it))
                time.sleep(0.03)

        threading.Thread(target=_run, daemon=True, name="yaesu-menu-read").start()

    def set_menu(self, num, value) -> None:
        it = self._menu_index.get(int(num))
        if it is None or it.readonly or not self._menu_write_allowed(it):
            return
        try:
            cmd = menu_engine.yaesu_encode(it, value)
        except menu_engine.MenuError:
            return
        self._send(cmd)
        self._send(menu_engine.yaesu_read_cmd(it))    # confirm-read -> UI reflects the radio

    def _menu_write_allowed(self, item) -> bool:
        # The app owns CAT RTS (033) + PC KEYING (060) for CW line-keying; a menu write
        # could leave the rig armed to key on a line we don't control, so block those while
        # we manage keying. They stay readable; the UI marks them app-managed.
        if getattr(self.profile, "cw_send", "") == "line" and item.num in (33, 60):
            return False
        return True

    # profile.data_menus key -> state key: where the data filter sits (waterfall.js Passband.data)
    _DATA_STATE = {"mode": "data_mode", "tone": "psk_tone", "disp": "data_disp", "shift": "data_shift"}

    def _note_data_menu(self, m: str) -> None:
        """A data-filter menu answered (profile.data_menus): DATA MODE as its index (0 PSK, 1 OTHERS),
        PSK TONE in Hz, OTHER DISP / OTHER SHIFT in signed Hz, into the state; a state frame when one
        changed. `m` is an EX reply without its ';'."""
        for k, num in (getattr(self.profile, "data_menus", None) or {}).items():
            it, key = self._menu_index.get(num), self._DATA_STATE.get(k)
            if it is None or key is None:
                continue
            val = menu_engine.yaesu_decode(it, m)
            if val is None:
                continue                                 # not this item's reply
            v = None
            if k == "mode":
                v = it.options.index(val) if val in it.options else None
            elif k == "tone":
                hz = str(val).split()[0] if str(val).split() else ""
                v = int(hz) if hz.isdigit() else None    # "1500 Hz" -> 1500
            elif isinstance(val, int) and not isinstance(val, bool):
                v = val                                  # OTHER DISP / SHIFT: signed Hz
            if v is not None and self.state.get(key) != v:
                self.state[key] = v
                self._emit_state()
            return

    def _handle_ex_reply(self, m: str) -> None:
        w = self._ex_width
        if len(m) < 2 + w or not m[2:2 + w].isdigit():
            return
        it = self._menu_index.get(int(m[2:2 + w]))
        if it is None:
            return
        val = menu_engine.yaesu_decode(it, m)
        if val is None:
            return
        self._menu_vals[it.num] = val
        self._emit_menu({it.num: val})
        rpt = self._note_rpt_offset(it.num, val)   # a repeater offset, the notch width or the TX
        notch = self._note_notch_width(it.num, val)  # bandwidth: they ride the state channel too
        tbw = self._note_tbw(it.num, val)
        if rpt or notch or tbw:
            self._emit_state()

    def _emit_menu(self, values: dict) -> None:
        if self.on_menu:
            try:
                self.on_menu(values)
            except Exception:
                pass

    def write_audio(self, pcm: bytes) -> None:
        return                                        # no USB-audio path here

    # -- not applicable over FT-991A CAT -------------------------------------
    def _noop(self, *a, **k) -> None:
        return

    set_duplex = _noop
    set_span = set_scope_mode = _noop
    set_apf_lvl = set_bkin_lvl = set_filter_shape = _noop   # Icom-only operating controls

    _METER_FIELDS = ("smeter", "smeter_s", "meter_val")

    def _state_sig(self) -> str:
        out = {}
        for k, v in self.state.items():
            if k in self._METER_FIELDS:
                continue
            if isinstance(v, dict):
                v = {kk: vv for kk, vv in v.items() if kk not in self._METER_FIELDS}
            out[k] = v
        return json.dumps(out, sort_keys=True, default=str)

    def _emit_state(self) -> None:
        # where a transmission goes (the VFO shows it under the digits, and in them while transmitting)
        self.state["tx_freq"] = self._tx_of(int(self.state.get("freq") or 0))
        if not self.on_state:
            return
        sig = self._state_sig()                  # skip redundant full frames (panel re-reads)
        if sig == self._last_sig:
            return
        self._last_sig = sig
        try:
            self.on_state(self.state)
        except Exception:
            pass

    def _emit_meter(self) -> None:
        if self.on_meter:
            s = self.state
            try:
                self.on_meter(s.get("meter", "S"), s.get("meter_val", 0),
                              s.get("smeter", 0), s.get("smeter_s", "S0"))
            except Exception:
                pass
