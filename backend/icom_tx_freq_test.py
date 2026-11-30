"""Where an Icom transmits (state["tx_freq"], CI-V 1C 03) — run: python -m backend.icom_tx_freq_test

The VFO shows where a transmission goes when it isn't the dial: under the digits, and in them while the
radio transmits (frontend/app.js fillBand / setCtx). An Icom says so itself: CI-V 1C 03, "read the transmit
frequency" (IC-9700 CI-V guide p. 11, IC-7300MK2 p. 14; the frequency's 5-byte BCD, p. 13 / p. 16), on the
radios whose profile has civ_tx_freq:

  1. the simulator (SimTransport) answers 1C 03 as the radio: the dial on simplex, the dial - / + the offset
     on DUP- / DUP+, the other VFO while split (07 00 / 01 select VFO A / B, A0 equalizes, an IC-7300MK2's B0
     exchanges them), the MAIN band's on the IC-9700 whichever band operates; a 1C 03 with data is refused;
  2. the profiles: the IC-9700 and the IC-7300MK2 read it; the IC-728 and the Yaesus don't;
  3. the IC-9700 handler on the simulator: connect reads 1C 03; the frequency poll reads it right after the
     dial (03); DUP- / DUP+ give the dial - / + the offset, simplex 0 (on the dial); a set split / duplex /
     offset / VFO reads it again at once (03 then 1C 03, a pair); the shift follows a tune with no new read;
     split gives the other VFO, which a tune of the dial doesn't move, and A=B puts on the dial (0); a state
     frame carries it; while SUB operates (the IC-9700 transmits from MAIN) it is not known (None) and not
     polled, and on MAIN again it is read again;
  4. the IC-7300MK2: split after SWAP (B0) gives the other VFO;
  5. the handler alone (no transport: nothing can be written): the shift is taken against the dial the
     radio last answered, so an answer to a read sent before a tune doesn't move it; while the radio
     transmits, a frequency answer (03, or a 00 transceive frame) that is where the transmission goes is
     not taken as the dial, any other is the dial turned, and on receive every answer is the dial;
  6. the IC-728 (no 1C 03, a legacy CI-V radio) never sends it and keeps no tx_freq, a 1C 03 frame fed to it
     changes nothing.

Only the built-in Icom simulator is ever connected, in this process; no serial port, socket, sound card or
file is touched. NOTHING is keyed: no set_ptt, no tune, no VOX, no CW; the radio's TX status is set by
hand on a handler with no transport (section 5), and every frame written to a simulator is checked: no
1C 00 with data (a key or an unkey), no 1C 01 02 (tune), no 16 46 01 (VOX), no 17 (CW), ever.
"""
import time

from backend import civ, profiles
from backend.radio import Radio
from backend.transport import SimTransport

_ok = True


def C(label, got, want):
    global _ok
    good = got == want
    _ok = _ok and good
    print(("PASS" if good else "FAIL"), label, "->", repr(got)[:200], "" if good else f"(want {want!r})")


def wait(fn, timeout=2.0, step=0.02):
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return True
        time.sleep(step)
    return bool(fn())


P = profiles.PROFILES
IC9700, IC7300, IC728 = P["ic9700"], P["ic7300mk2"], P["ic728"]
READ_TX = (0x1C, 0x03, b"")         # 1C 03: read the transmit frequency
READ_F = (0x03, None, b"")          # 03: read the (operating) frequency


class Spy(SimTransport):
    """The Icom simulator with every frame TeleRig writes kept in order, as (cmd, sub, data); its scope
    stream off (nothing here looks at it)."""

    def __init__(self, prof):
        super().__init__(prof)
        self.sent = []

    def write(self, data):
        for fr in civ.FrameReader().feed(data):
            self.sent.append((fr.cmd, fr.sub, bytes(fr.data)))
        super().write(data)

    def _emit_scope(self, center, span):
        return


def keyed(sent):
    """Every frame that keys (or unkeys) anything: 1C 00 with data, tune 1C 01 02, VOX on 16 46 01, CW 17."""
    return [f for f in sent if (f[0], f[1]) == (0x1C, 0x00) and f[2] or f == (0x1C, 0x01, b"\x02")
            or f == (0x16, 0x46, b"\x01") or f[0] == 0x17]


def frm(cmd, sub, data, prof=IC9700):
    """A frame from the radio to TeleRig (as the simulator sends it)."""
    return civ.build(cmd, sub, data, radio_addr=civ.DEFAULT_CTRL_ADDR, ctrl_addr=prof.civ_addr)


def in_order(frames, *want):
    """`want` (frames, or a command byte for any frame of it) found in `frames` in that order, others between."""
    i = 0
    for f in frames:
        w = want[i]
        if (f[0] == w) if isinstance(w, int) else (f == w):
            i += 1
            if i == len(want):
                return True
    return False


# -- 1. the simulator alone ----------------------------------------------------------------------------------
def sim_alone(prof):
    tp = SimTransport(prof)
    got = []
    tp.start(lambda b: got.extend(civ.FrameReader().feed(b)))

    def ask(cmd, sub=None, data=b""):
        got.clear()
        tp.write(civ.build(cmd, sub, data, radio_addr=prof.civ_addr))
        return [(f.cmd, f.sub, bytes(f.data)) for f in got]

    def tx():
        a = ask(0x1C, 0x03)
        return civ.bcd_to_freq(a[0][2]) if a and a[0][:2] == (0x1C, 0x03) else a

    def dial():
        a = ask(0x03)                                   # its first BCD byte rides in the frame's sub slot
        return civ.bcd_to_freq(bytes([a[0][1]]) + a[0][2]) if a and a[0][0] == 0x03 else a
    return tp, ask, tx, dial


tp, ask, tx, dial = sim_alone(IC9700)
try:
    ask(0x05, None, civ.freq_to_bcd(146_940_000))
    C("sim: simplex, 1C 03 answers the dial", tx(), 146_940_000)
    ask(0x0F, 0x11)
    C("sim: DUP- (600 kHz): the dial - the offset", tx(), 146_340_000)
    ask(0x0F, 0x12)
    C("sim: DUP+: the dial + the offset", tx(), 147_540_000)
    ask(0x0D, None, civ.offset_to_bcd(1_000_000))
    C("sim: ... a 1 MHz offset (0D)", tx(), 147_940_000)
    ask(0x0F, 0x10)
    C("sim: simplex again (0F 10): the dial", tx(), 146_940_000)
    ask(0x07, 0xA0)                                     # A=B
    ask(0x07, 0x01)                                     # VFO B
    ask(0x05, None, civ.freq_to_bcd(146_955_000))
    ask(0x07, 0x00)                                     # back on VFO A
    C("sim: VFO A, B tuned apart: the dial is A's", dial(), 146_940_000)
    ask(0x0F, 0x01)
    C("sim: split: the other VFO (B)", tx(), 146_955_000)
    ask(0x07, 0x01)
    C("sim: ... VFO B selected: the other VFO is A", tx(), 146_940_000)
    ask(0x07, 0x00)
    ask(0x07, 0xA0)
    C("sim: ... A=B: the dial", tx(), 146_940_000)
    ask(0x0F, 0x00)
    ask(0x07, 0xD1)                                     # the SUB band operates
    C("sim: SUB operating: the MAIN band's (it transmits from MAIN)", tx(), 146_940_000)
    ask(0x07, 0xD0)
    C("sim: a 1C 03 with data is refused (read only)", ask(0x1C, 0x03, civ.freq_to_bcd(145_000_000)), [(civ.NG, None, b"")])
    C("sim: ... and changes nothing", tx(), 146_940_000)
    C("sim: the IC-9700's B0 (MAIN/SUB exchange) is not simulated: the dial stays",
      (ask(0x07, 0xB0), dial()), ([(civ.OK, None, b"")], 146_940_000))
finally:
    tp.stop()

tp, ask, tx, dial = sim_alone(IC7300)
try:
    ask(0x05, None, civ.freq_to_bcd(14_200_000))
    ask(0x07, 0xA0)
    ask(0x07, 0x01)
    ask(0x05, None, civ.freq_to_bcd(14_205_000))
    ask(0x07, 0x00)
    ask(0x0F, 0x01)
    C("sim IC-7300MK2: split: VFO B", tx(), 14_205_000)
    ask(0x07, 0xB0)
    C("sim IC-7300MK2: B0 exchanges VFO A and B: the dial 14.205, it transmits on 14.200",
      (dial(), tx()), (14_205_000, 14_200_000))
finally:
    tp.stop()

# -- 2. the profiles -----------------------------------------------------------------------------------------
C("the radios that read 1C 03 (profile civ_tx_freq)", {pid: p.civ_tx_freq for pid, p in P.items()},
  {"ic9700": True, "ic7300mk2": True, "ft991a": False, "ft891": False, "ic728": False})

# -- 3. the IC-9700 handler on the simulator -----------------------------------------------------------------
r = Radio(IC9700)
sim = Spy(IC9700)
frames = []
r.on_state = lambda st: frames.append((st.get("freq"), st.get("tx_freq")))
r.connect(sim, IC9700)
try:
    C("connect reads 1C 03", READ_TX in sim.sent, True)
    C("simplex: tx_freq 0 (on the dial)", wait(lambda: r.state.get("tx_freq") == 0), True)
    n = len(sim.sent)
    time.sleep(1.5)
    seen = sim.sent[n:]
    at = [i for i, f in enumerate(seen) if f == READ_TX]
    C("the poll reads 1C 03 (about every 1.2 s)", len(at) >= 1, True)
    C("... each right after the dial (03)", all(i > 0 and seen[i - 1] == READ_F for i in at), True)

    r.set_mode(0x05)                                    # FM
    r.set_freq(146_940_000)
    n = len(sim.sent)
    r.set_duplex(1)
    C("DUP-: 0F 11, then 03 and 1C 03 at once (in the call)", in_order(sim.sent[n:], (0x0F, 0x11, b""), READ_F, READ_TX), True)
    C("... tx_freq: the dial - 600 kHz", wait(lambda: r.state["tx_freq"] == 146_340_000), True)
    C("... a state frame carries it", wait(lambda: (146_940_000, 146_340_000) in frames), True)
    r.set_duplex(2)
    C("DUP+: the dial + 600 kHz", wait(lambda: r.state["tx_freq"] == 147_540_000), True)
    n = len(sim.sent)
    r.set_freq(146_970_000)
    C("a tune: the shift follows at once (no read needed)", r.state["tx_freq"], 147_570_000)
    C("... and the radio's next answer agrees", wait(lambda: READ_TX in sim.sent[n:], 2.0) and wait(lambda: r.state["tx_freq"] == 147_570_000), True)
    n = len(sim.sent)
    r.set_offset(1_000_000)
    C("set_offset: 0D, then 03 and 1C 03 at once (in the call)", in_order(sim.sent[n:], 0x0D, READ_F, READ_TX), True)
    C("... tx_freq: the dial + 1 MHz", wait(lambda: r.state["tx_freq"] == 147_970_000), True)
    r.set_offset(600_000)
    r.set_duplex(0)
    C("simplex (0F 10): 0", wait(lambda: r.state["tx_freq"] == 0), True)

    # split: VFO B set apart from A, as the radio's manual does it (A/B, tune, A/B, SPLIT)
    r.set_mode(0x01)                                    # USB
    r.set_freq(144_200_000)
    n = len(sim.sent)
    r.select_vfo(0xA0)                                  # A=B
    C("A=B: 07 A0, then 03 and 1C 03 at once (in the call)", in_order(sim.sent[n:], (0x07, 0xA0, b""), READ_F, READ_TX), True)
    r.select_vfo(0x01)                                  # VFO B
    r.set_freq(144_205_000)
    r.select_vfo(0x00)                                  # back on VFO A
    C("VFO A again: the dial is A's (read at once)", wait(lambda: r.state["freq"] == 144_200_000), True)
    C("... not split: 0", r.state["tx_freq"], 0)
    n = len(sim.sent)
    r.set_split(True)
    C("SPLIT on: 0F 01, then 03 and 1C 03 at once (in the call)", in_order(sim.sent[n:], (0x0F, 0x01, b""), READ_F, READ_TX), True)
    C("... tx_freq: the other VFO (B)", wait(lambda: r.state["tx_freq"] == 144_205_000), True)
    r.set_freq(144_210_000)
    C("... a tune of the dial (A) doesn't move it", r.state["tx_freq"], 144_205_000)
    C("... the radio's next answer agrees", wait(lambda: r.state["freq"] == 144_210_000 and r.state["tx_freq"] == 144_205_000), True)
    r.select_vfo(0xA0)
    C("... A=B: it transmits on the dial, 0", wait(lambda: r.state["tx_freq"] == 0), True)
    r.set_split(False)
    C("SPLIT off: 0", wait(lambda: r.state["tx_freq"] == 0), True)

    # the SUB band operating: the IC-9700 transmits from MAIN, so where it transmits from SUB's dial isn't known
    r.set_freq(146_940_000)
    r.set_duplex(1)
    wait(lambda: r.state["tx_freq"] == 146_340_000)
    r.select_band("sub")
    C("SUB operating: tx_freq None at once (not known)", r.state["tx_freq"], None)
    n = len(sim.sent)
    time.sleep(1.5)
    C("... and 1C 03 not polled", READ_TX in sim.sent[n:], False)
    r._on_bytes(frm(0x1C, 0x03, civ.freq_to_bcd(431_500_000)))
    C("... a 1C 03 answer is not taken while SUB operates", r.state["tx_freq"], None)
    r.select_band("main")
    C("MAIN again: not known at once (the read before the switch is not kept)", r.state["tx_freq"], None)
    C("... read with the poll: the dial - 600 kHz", wait(lambda: r.state["tx_freq"] == 146_340_000, 3.0), True)
    r.set_duplex(0)
    C("nothing was keyed: no 1C 00 with data, no tune, no VOX, no CW written, ever", keyed(sim.sent), [])
finally:
    r.disconnect()
C("... nor on disconnect", keyed(sim.sent), [])

# -- 4. the IC-7300MK2 ---------------------------------------------------------------------------------------
r = Radio(IC7300)
sim = Spy(IC7300)
r.connect(sim, IC7300)
try:
    C("IC-7300MK2: connect reads 1C 03", READ_TX in sim.sent, True)
    C("... simplex: 0", wait(lambda: r.state.get("tx_freq") == 0), True)
    r.set_freq(14_200_000)
    r.select_vfo(0xA0)
    r.select_vfo(0x01)
    r.set_freq(14_205_000)
    r.select_vfo(0x00)
    wait(lambda: r.state["freq"] == 14_200_000)
    r.set_split(True)
    C("... split: VFO B", wait(lambda: r.state["tx_freq"] == 14_205_000), True)
    r.select_vfo(0xB0)                                  # SWAP: B on the dial, it transmits on A
    C("... SWAP: the dial 14.205, it transmits on 14.200", wait(lambda: (r.state["freq"], r.state["tx_freq"]) == (14_205_000, 14_200_000)), True)
    r.set_split(False)
    C("... nothing was keyed", keyed(sim.sent), [])
finally:
    r.disconnect()

# -- 5. the handler alone: no transport, nothing can be written ------------------------------------------------
r = Radio(IC9700)
r.state["connected"] = True
r._on_bytes(frm(0x03, None, civ.freq_to_bcd(146_940_000)))
C("alone: before any 1C 03 answer, not known", (r.state["freq"], r._tx_of(146_940_000)), (146_940_000, None))
r._on_bytes(frm(0x1C, 0x03, civ.freq_to_bcd(146_340_000)))
C("alone: a 1C 03 answer 600 kHz below the dial", r.state["tx_freq"], 146_340_000)
r.set_freq(146_970_000)                                 # tuned; the radio hasn't answered 03 since
r._on_bytes(frm(0x1C, 0x03, civ.freq_to_bcd(146_340_000)))   # an answer to a read sent before the tune
C("... an answer to a read sent before a tune: taken against the dial the radio had then", r.state["tx_freq"], 146_370_000)
r._on_bytes(frm(0x03, None, civ.freq_to_bcd(146_970_000)))
r._on_bytes(frm(0x1C, 0x03, civ.freq_to_bcd(146_370_000)))
C("... the next pair agrees", r.state["tx_freq"], 146_370_000)
r.state["ptt"] = True                                   # the radio's TX status, set by hand: nothing is keyed
r._on_bytes(frm(0x03, None, civ.freq_to_bcd(146_370_000)))
C("transmitting: a 03 answer that is where it transmits is not taken as the dial", (r.state["freq"], r.state["tx_freq"]),
  (146_970_000, 146_370_000))
r._on_bytes(frm(0x00, None, civ.freq_to_bcd(146_370_000)))
C("... nor a 00 transceive frame", r.state["freq"], 146_970_000)
r._on_bytes(frm(0x1C, 0x03, civ.freq_to_bcd(146_370_000)))
C("... a 1C 03 answer while transmitting: the same", r.state["tx_freq"], 146_370_000)
r._on_bytes(frm(0x03, None, civ.freq_to_bcd(146_975_000)))
C("... another answer while transmitting: the dial turned", (r.state["freq"], r.state["tx_freq"]), (146_975_000, 146_375_000))
r.state["ptt"] = False
r._on_bytes(frm(0x03, None, civ.freq_to_bcd(146_375_000)))
C("receiving: every answer is the dial (tuned there)", r.state["freq"], 146_375_000)
r._on_bytes(frm(0x0F, 0x01, b""))                       # split on (the radio's 0F answer)
r._on_bytes(frm(0x1C, 0x03, civ.freq_to_bcd(146_520_000)))
C("split: the other VFO as answered", r.state["tx_freq"], 146_520_000)
r.set_freq(146_400_000)
C("... a tune doesn't move it", r.state["tx_freq"], 146_520_000)
r.state["ptt"] = True
r._on_bytes(frm(0x03, None, civ.freq_to_bcd(146_520_000)))
C("... transmitting split: an answer of the other VFO is not taken as the dial", r.state["freq"], 146_400_000)
r.state["ptt"] = False
r.set_freq(146_520_000)
C("... the dial on the other VFO: 0", r.state["tx_freq"], 0)
C("alone: nothing had a transport to write to", r._tp, None)

# -- 6. the IC-728: no 1C 03 --------------------------------------------------------------------------------
r = Radio(IC728)
sim = Spy(IC728)
r.connect(sim, IC728)
try:
    time.sleep(1.0)
    r.select_vfo(0x01)
    r.select_vfo(0x00)
    C("IC-728: no 1C 03 is ever sent (nor any 1C)", [f for f in sim.sent if f[0] == 0x1C], [])
    C("... no tx_freq in its state", "tx_freq" in r.state, False)
    r._on_bytes(frm(0x1C, 0x03, civ.freq_to_bcd(14_205_000), IC728))
    r._emit_state()
    C("... a 1C 03 frame fed to it changes nothing", ("tx_freq" in r.state, r._tx_read), (False, None))
    C("... nothing keyed", keyed(sim.sent), [])
finally:
    r.disconnect()

print("\nALL PASS" if _ok else "\nSOME FAILED")
raise SystemExit(0 if _ok else 1)
