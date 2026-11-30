"""Where a Yaesu transmits (state["tx_freq"]) and its VFO-B (state["freq_b"]) — run: python -m backend.tx_freq_test

The VFO shows where a transmission goes when it isn't the dial: under the digits, and in them while the
radio transmits (frontend/app.js fillBand / setCtx; the operator, 2026-11-30, on a repeater). For a Yaesu the
server works it out (yaesu.py _tx_of) and the page only shows it:

  1. VFO-B: read on connect and with the panel round-robin (FB), every freq/mode/PTT poll while split (it
     transmits there), and at once after A=B, SWAP, SPLIT on and QUICK SPL;
  2. tx_freq: in an FM mode with a + or - shift, the dial with the band's repeater offset (once its RPT SHIFT
     item has answered); while split, VFO-B; 0 when it transmits on the dial (simplex, USB, split with B on
     the dial, an offset not known yet);
  3. while the radio transmits (its own PTT: TX2, polled), the dial stays the receive frequency: the FA poll
     goes on, and an FA answer that is where the transmission goes (should a radio answer so) is not taken
     as the dial; any other answer is the dial turned; on receive, every answer is the dial;
  4. the FT-891 (the same code): FB read on connect.

Only the built-in simulators are ever connected, in this process; no serial port, socket, sound card or
file is touched. Nothing is keyed: the simulator's TX answer is set by hand (a number, as when the
operator presses the radio's own PTT), and no TX1; is ever written.
"""
import time

from backend import profiles
from backend.transport import YaesuSimTransport
from backend.yaesu import YaesuRadio

_ok = True


def C(label, got, want):
    global _ok
    good = got == want
    _ok = _ok and good
    print(("PASS" if good else "FAIL"), label, "->", repr(got), "" if good else f"(want {want!r})")


def wait(pred, secs=3.0):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


P = profiles.PROFILES
FT991A, FT891 = P["ft991a"], P["ft891"]


class SpySim(YaesuSimTransport):
    """The FT-991A / FT-891 simulator, with every command TeleRig writes kept in order."""

    def __init__(self, profile):
        super().__init__(profile)
        self.sent = []

    def write(self, data: bytes) -> None:
        self.sent.extend(c + ";" for c in data.decode("ascii", "ignore").split(";") if c)
        super().write(data)


def since(sim, n):
    return sim.sent[n:]


r = YaesuRadio(FT991A)
frames = []
r.on_state = lambda st: frames.append((st.get("freq"), st.get("tx_freq"), st.get("ptt")))
sim = SpySim(FT991A)
sim.freq_b = 14_205_000
r.connect(sim, FT991A)
try:
    # -- 1. VFO-B ----------------------------------------------------------------------------------------
    C("connect reads VFO-B (FB)", "FB;" in sim.sent, True)
    C("... its answer is freq_b", wait(lambda: r.state["freq_b"] == 14_205_000), True)
    C("... and it rides the round-robin", "FB;" in r._panel_cmds, True)
    C("receiving, not split: tx_freq 0 (on the dial)", wait(lambda: r.state["tx_freq"] == 0), True)

    # -- 2. the repeater shift -----------------------------------------------------------------------
    wait(lambda: r._rpt_offsets.get(82) == 600_000)        # the simulator's 144 MHz RPT SHIFT: 600 kHz
    r.set_mode("FM")
    r.set_freq(146_940_000)
    r.set_rpt_shift(1)
    C("146.940 FM, + shift, 600 kHz: tx_freq 147.540", r.state["tx_freq"], 147_540_000)
    C("... a full state frame carries it", wait(lambda: (146_940_000, 147_540_000, False) in frames), True)
    r.set_rpt_shift(2)
    C("... - shift: 146.340", r.state["tx_freq"], 146_340_000)
    r.set_rpt_shift(0)
    C("... simplex: 0", r.state["tx_freq"], 0)
    r.set_rpt_shift(1)
    r.set_freq(442_100_000)
    C("442.100 FM, + shift: the 430 MHz item (5 MHz): 447.100", r.state["tx_freq"], 447_100_000)
    r.set_freq(146_940_000)
    r.set_mode("USB")
    r._emit_state()
    C("USB (a shift only works in FM): 0", r.state["tx_freq"], 0)
    for code, mode in (("B", "FM-N"), ("A", "DATA-FM"), ("E", "C4FM")):   # as the radio reports them (MD0)
        sim.mode = code
        C(f"{mode}: the shift too", wait(lambda: (r.state["mode_name"], r.state["tx_freq"]) == (mode, 147_540_000)), True)
    r.set_mode("FM")
    saved = dict(r._rpt_offsets)
    r._rpt_offsets.clear()
    r._sync_offset()
    r._emit_state()
    C("the offset not known yet: 0 (nothing made up)", r.state["tx_freq"], 0)
    r._rpt_offsets.update(saved)
    r._sync_offset()
    r._emit_state()
    C("... known again: 147.540", r.state["tx_freq"], 147_540_000)

    # -- 3. while the radio transmits --------------------------------------------------------------
    del frames[:]
    sim.tx = "2"                                          # the operator's own PTT on the radio (a number here)
    C("the radio's own PTT: the TX poll sees it", wait(lambda: r.state["ptt"] is True), True)
    n = len(sim.sent)
    C("... the FA poll goes on", wait(lambda: "FA;" in since(sim, n)), True)
    C("... the dial stays the receive frequency, tx_freq where it transmits",
      wait(lambda: (r.state["freq"], r.state["tx_freq"]) == (146_940_000, 147_540_000)), True)
    C("... a frame says so while transmitting", wait(lambda: (146_940_000, 147_540_000, True) in frames), True)
    r._parse("FA147540000")                               # a radio that answers with where it transmits
    C("an FA answer that is where it transmits: not taken as the dial", (r.state["freq"], r.state["tx_freq"]),
      (146_940_000, 147_540_000))
    r._parse("IF001147540000+000000400000000")
    C("... nor its IF answer", r.state["freq"], 146_940_000)
    r._parse("FA146945000")
    C("another answer while transmitting: the dial turned", (r.state["freq"], r.state["tx_freq"]), (146_945_000, 147_545_000))
    r.set_freq(146_940_000)
    sim.tx = "0"
    C("back on receive", wait(lambda: r.state["ptt"] is False), True)
    r._parse("FA147540000")
    C("receiving: every FA answer is the dial (it was tuned there)", r.state["freq"], 147_540_000)
    r.set_freq(146_940_000)

    # -- split --------------------------------------------------------------------------------------
    r.set_mode("USB")
    r.set_freq(14_200_000)
    n = len(sim.sent)
    r.set_split(True)
    C("SPLIT on: FT3 and VFO-B read at once", [c for c in since(sim, n) if c in ("FT3;", "FB;")][:2], ["FT3;", "FB;"])
    C("... tx_freq is VFO-B", wait(lambda: r.state["tx_freq"] == 14_205_000), True)
    n = len(sim.sent)
    C("... VFO-B polled with freq / mode / PTT while split",
      wait(lambda: since(sim, n).count("FB;") >= 2 and since(sim, n).count("FA;") >= 2), True)
    sim.freq_b = 14_210_000                               # VFO-B turned on the radio
    C("... VFO-B turned on the radio: tx_freq follows", wait(lambda: r.state["tx_freq"] == 14_210_000), True)
    sim.tx = "2"
    C("... transmitting split: the dial stays VFO-A", wait(lambda: r.state["ptt"] is True) and r.state["freq"], 14_200_000)
    r._parse("FA014210000")                               # a radio that answers with VFO-B while transmitting split
    C("... an FA answer of VFO-B while transmitting: not taken as the dial", r.state["freq"], 14_200_000)
    sim.tx = "0"
    wait(lambda: r.state["ptt"] is False)
    n = len(sim.sent)
    r.select_vfo(0xA0)
    C("A=B: AB, then VFO-B read at once", [c for c in since(sim, n) if c in ("AB;", "FB;")][:2], ["AB;", "FB;"])
    C("... VFO-B is the dial: split transmits on it, tx_freq 0", wait(lambda: r.state["freq_b"] == 14_200_000) and r.state["tx_freq"], 0)
    sim.freq_b = 7_074_000
    wait(lambda: r.state["freq_b"] == 7_074_000)
    n = len(sim.sent)
    r.select_vfo(0xB0)
    C("SWAP: SV, then both read at once", [c for c in since(sim, n) if c in ("SV;", "FA;", "FB;")][:3], ["SV;", "FA;", "FB;"])
    C("... swapped", wait(lambda: (r.state["freq"], r.state["freq_b"]) == (7_074_000, 14_200_000)), True)
    C("... split: tx_freq the new VFO-B", r.state["tx_freq"], 14_200_000)
    r.set_split(False)
    r._emit_state()
    C("SPLIT off: tx_freq 0", r.state["tx_freq"], 0)
    n = len(sim.sent)
    time.sleep(0.6)
    C("... VFO-B no longer polled with the dial (only the round-robin)", since(sim, n).count("FB;") <= 1, True)
    n = len(sim.sent)
    r.set_quick_split()
    C("QUICK SPL: QS, then split and VFO-B read at once", [c for c in since(sim, n) if c in ("QS;", "FT;", "FB;")][:3], ["QS;", "FT;", "FB;"])
    C("nothing was keyed: no TX1; written, ever", [c for c in sim.sent if c.startswith("TX") and c != "TX;"], [])
finally:
    r.disconnect()

# -- 4. the FT-891 --------------------------------------------------------------------------------------
r = YaesuRadio(FT891)
sim = SpySim(FT891)
r.connect(sim, FT891)
try:
    C("FT-891: connect reads VFO-B too", "FB;" in sim.sent, True)
    C("... tx_freq in its state", wait(lambda: r.state.get("tx_freq") == 0 and r.state.get("freq_b", 0) > 0), True)
finally:
    r.disconnect()

print("ALL PASS" if _ok else "SOME FAILED")
raise SystemExit(0 if _ok else 1)
