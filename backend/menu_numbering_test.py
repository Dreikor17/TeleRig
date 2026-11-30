"""The FT-991A's menu numbers, its TX bandwidth, VFO-B's mode, HI-SWR and the ATAS tune — run:
python -m backend.menu_numbering_test

The FT-991A's DG-ID firmware took 088 DIGITAL SQL TYPE and 089 DIGITAL SQL CODE out of its menu, so its
items from 090 up are two lower than the 2016 CAT reference the table (menus/ft991a_menu.py) came from:
TUNER SELECT is its 141, not 143 (the operator's radio, 2026-11-30). So TeleRig never saw the ATAS selected.

  1. the numbering: the radio's answer to the probe (143: 1 digit = TUNER SELECT, the older numbering; 3 digits
     = VOX GAIN, the newer) settles it; until then no item from 088 up is read or written; after it, every
     item goes on the wire in the radio's own number (143 -> 141), the radio's answers come back in the
     table's, an item the radio doesn't have (088 / 089) is never sent; the older numbering is unchanged;
  2. TBW: the SSB TX BPF item (the table's 112: the radio's 110) is read with the panel; a key writes the
     choice, then reads it back; state tbw follows the radio's answer; the FT-891's is 11-09;
  3. VFO-B's mode (OI), with the round-robin and after SWAP / A=B;
  4. HI-SWR: while transmitting the SWR is read whatever the meter shows; one at the radio's 3:1 mark
     (profile hi_swr_raw) lights it; it stays lit after the transmission until the next one or another
     frequency;
  5. the ATAS tune (TUNER SELECT = ATAS): AC002, then AC001, then AC002 again, each only when the one before
     didn't start the radio transmitting; atas_cmd says which did; none did -> atas_refused counts up;
     STOP (tune_stop) sends no further command; nothing is sent while the radio transmits; the internal
     tuner: AC002 once; tuning is True until the radio is back on receive.

Only the built-in simulator is ever connected, in this process; no serial port, socket, sound card or file is
touched. Nothing is keyed: no TX1; is ever written. The tune commands go to the in-process simulator, which
only answers its TX read with a number for a moment when a test tells it a command starts a tune.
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
    """The simulator, with every command TeleRig writes kept in order."""

    def __init__(self, profile, layout=None):
        super().__init__(profile)
        if layout:
            self.menu_layout = layout
        self.sent = []

    def write(self, data: bytes) -> None:
        self.sent.extend(c + ";" for c in data.decode("ascii", "ignore").split(";") if c)
        super().write(data)


class Tap:
    """A transport that answers nothing: what TeleRig sends before the radio has said anything."""
    name = "tap"

    def __init__(self):
        self.sent = []

    def start(self, on_bytes):
        pass

    def stop(self):
        pass

    def write(self, b):
        self.sent.extend(c + ";" for c in b.decode("ascii").split(";") if c)


def ex_nums(sent):
    return [int(c[2:5]) for c in sent if c.startswith("EX") and c[2:5].isdigit()]


def keyed(sent):
    return [c for c in sent if c.startswith("TX") and c != "TX;"]


C("profile: probe 143, gone 088 / 089, TBW 112, HI-SWR 121, screen",
  (FT991A.menu_probe, FT991A.menu_gone, FT991A.tbw_menu, FT991A.hi_swr_raw, FT991A.screen),
  (143, (88, 89), 112, 121, "ft991a"))
C("... the TBW choices, as the radio's own menu table names them", FT991A.to_json()["tbw_options"],
  ["100-3000", "100-2900", "200-2800", "300-2700", "400-2600"])
C("FT-891: TBW 11-09, its menu never moved", (FT891.tbw_menu, FT891.menu_probe, FT891.menu_gone), (1109, 0, ()))

# -- 1. the numbering ----------------------------------------------------------------------------------
r = YaesuRadio(FT991A)
tap = Tap()
r.connect(tap, FT991A)
time.sleep(0.4)
try:
    C("before the probe answers: the probe goes first", ex_nums(tap.sent)[:1], [143])
    C("... and no other item from 088 up is sent", [n for n in ex_nums(tap.sent) if n >= 88 and n != 143], [])
    C("... the items below 088 are (033 CAT RTS, 036 TX TOT, the RPT SHIFTs)",
      all(n in ex_nums(tap.sent) for n in (33, 36, 80, 82)), True)
    C("... menu_layout not known", r.state["menu_layout"], "")
    n = len(tap.sent)
    r.get_menu(143)
    r.set_menu(145, 50)
    C("... a Setup-tab read or write of an item that moves: nothing sent", [c for c in tap.sent[n:] if c != "EX143;"], [])
    C("... the table's numbers both ways: unknown", (r._menu_wire(90), r._menu_logical(90), r._menu_wire(87)), (None, None, 87))
finally:
    r.disconnect()

r = YaesuRadio(FT991A)
sim = SpySim(FT991A)                                  # the DG-ID numbering (the simulator's default)
sim._menu_vals[143] = "3"                             # TUNER SELECT = ATAS (the sim keeps the table's numbers)
sim._menu_vals[145] = "050"                           # VOX GAIN 50
r.connect(sim, FT991A)
try:
    C("DG-ID radio: its 143 answers 3 digits (VOX GAIN): the newer numbering", wait(lambda: r.state["menu_layout"] == "new"), True)
    C("... TUNER SELECT read as its 141: ATAS (tuner_select 3)", wait(lambda: r.state.get("tuner_select") == 3) and "EX141;" in sim.sent, True)
    C("... the table <-> the radio", [(n, r._menu_wire(n)) for n in (87, 88, 89, 90, 112, 116, 143, 154)],
      [(87, 87), (88, None), (89, None), (90, 88), (112, 110), (116, 114), (143, 141), (154, 152)])
    C("... and back", [r._menu_logical(w) for w in (87, 88, 110, 141, 152, 153)], [87, 90, 112, 143, 154, 155])
    n = len(sim.sent)
    got = []
    r.on_menu = lambda v: got.append(v)
    r.get_menu(145)
    C("... a Setup-tab read of VOX GAIN (the table's 145) goes as its 143", sim.sent[n:n + 1], ["EX143;"])
    C("... its answer comes back as 145", wait(lambda: {145: 50} in got), True)
    n = len(sim.sent)
    r.set_menu(146, 500)                              # VOX DELAY 500 ms -> its 144
    C("... a write of VOX DELAY goes as its 144, then read back", sim.sent[n:n + 2], ["EX1440500;", "EX144;"])
    n = len(sim.sent)
    r.get_menu(88)
    r.set_menu(89, 5)
    C("... DIGITAL SQL TYPE / CODE (it has none): nothing sent", [c for c in sim.sent[n:] if c.startswith("EX")], [])
    C("... 087 RADIO ID and below: as they are", (r._menu_wire(60), r._menu_wire(33)), (60, 33))
    C("nothing was keyed", keyed(sim.sent), [])
finally:
    r.disconnect()

r = YaesuRadio(FT991A)
sim = SpySim(FT991A, layout="old")
sim._menu_vals[143] = "3"
r.connect(sim, FT991A)
try:
    C("older numbering: its 143 answers 1 digit (TUNER SELECT)", wait(lambda: r.state["menu_layout"] == "old"), True)
    C("... ATAS read from 143", wait(lambda: r.state.get("tuner_select") == 3), True)
    C("... the numbers as they are", [r._menu_wire(n) for n in (88, 112, 143)], [88, 112, 143])
    n = len(sim.sent)
    r.get_menu(88)
    C("... and DIGITAL SQL TYPE is read there", sim.sent[n:n + 1], ["EX088;"])
finally:
    r.disconnect()

# -- 2. TBW -----------------------------------------------------------------------------------------------
r = YaesuRadio(FT991A)
sim = SpySim(FT991A)
sim._menu_vals[112] = "3"                             # 300-2700 (the radio's factory default)
r.connect(sim, FT991A)
try:
    C("TBW: SSB TX BPF read as its 110", wait(lambda: "EX110;" in sim.sent), True)
    C("... tbw = the choice's index (300-2700: 3)", wait(lambda: r.state.get("tbw") == 3), True)
    n = len(sim.sent)
    r.set_tbw(0)
    C("... a key: EX1100, then read back", sim.sent[n:n + 2], ["EX1100;", "EX110;"])
    C("... the state follows the radio's answer", wait(lambda: r.state.get("tbw") == 0), True)
    n = len(sim.sent)
    r.set_tbw(5)
    r.set_tbw(-1)
    C("... a choice it doesn't have: nothing written", [c for c in sim.sent[n:] if c.startswith("EX110")], [])
finally:
    r.disconnect()

r = YaesuRadio(FT891)
sim = SpySim(FT891)
r.connect(sim, FT891)
try:
    C("FT-891 TBW: 11-09 read", wait(lambda: "EX1109;" in sim.sent), True)
    n = len(sim.sent)
    r.set_tbw(4)
    C("... 400-2600: EX11094, read back", sim.sent[n:n + 2], ["EX11094;", "EX1109;"])
    C("... tbw 4", wait(lambda: r.state.get("tbw") == 4), True)
finally:
    r.disconnect()

# -- 3. VFO-B's mode ----------------------------------------------------------------------------------------
r = YaesuRadio(FT991A)
sim = SpySim(FT991A)
sim.freq_b, sim.mode_b = 463_550_000, "4"             # VFO-B FM on 463.550, as on the operator's screen
r.connect(sim, FT991A)
try:
    C("OI: VFO-B's frequency and mode", wait(lambda: (r.state.get("freq_b"), r.state.get("mode_b")) == (463_550_000, "FM"), 5.0), True)
    n = len(sim.sent)
    r.select_vfo(0xB0)
    C("SWAP: OI read at once", "OI;" in sim.sent[n:n + 5], True)
    C("... the modes swapped (VFO-B now USB)", wait(lambda: r.state.get("mode_b") == "USB"), True)
finally:
    r.disconnect()

# -- 4. HI-SWR ------------------------------------------------------------------------------------------------
r = YaesuRadio(FT991A)
sim = SpySim(FT991A)
r.connect(sim, FT991A)
try:
    wait(lambda: r.state.get("meter"))
    r.state["meter"] = "PO"
    sim.tx = "2"                                      # the operator's own PTT (a number here)
    C("transmitting: the SWR is read though the meter shows PO", wait(lambda: r.state.get("ptt")) and wait(lambda: "RM6;" in sim.sent), True)
    r._parse("RM6060")
    C("... SWR below the 3:1 mark: no HI-SWR", r.state["hi_swr"], False)
    r._parse("RM6121")
    C("... at its 3:1 mark: HI-SWR", r.state["hi_swr"], True)
    r._parse("RM6040")
    C("... stays lit through the transmission", r.state["hi_swr"], True)
    sim.tx = "0"
    wait(lambda: not r.state.get("ptt"))
    C("... and after it (a tune that couldn't match)", r.state["hi_swr"], True)
    r._parse("RM6200")
    C("... a reading on receive changes nothing", r.state["hi_swr"], True)
    sim.tx = "2"
    C("the next transmission starts clear", wait(lambda: r.state.get("ptt")) and r.state["hi_swr"], False)
    r._parse("RM6150")
    sim.tx = "0"
    wait(lambda: not r.state.get("ptt"))
    r.set_freq(14_100_000)
    C("another frequency clears it", r.state["hi_swr"], False)
    n = len(sim.sent)
    time.sleep(0.5)
    C("on receive the SWR isn't polled", "RM6;" in sim.sent[n:], False)
    C("nothing was keyed", keyed(sim.sent), [])
finally:
    r.disconnect()

# -- 5. the ATAS tune -------------------------------------------------------------------------------------------
def tune_radio(tuner_select="3", tune_cmds=(), tune_s=1.0):
    r = YaesuRadio(FT991A)
    r._TUNE_START_S = 0.8                             # quicker than the radio's 3 s, for the test
    sim = SpySim(FT991A)
    sim._menu_vals[143] = tuner_select
    sim.tune_cmds = set(tune_cmds)
    sim.tune_s = tune_s
    r.connect(sim, FT991A)
    wait(lambda: r.state.get("tuner_select") == int(tuner_select))
    return r, sim


def tunes(sim, n=0):
    return [c for c in sim.sent[n:] if c in ("AC000;", "AC001;", "AC002;")]


r, sim = tune_radio(tune_cmds={"AC001"})
try:
    n = len(sim.sent)
    r.tune_atu()
    C("ATAS: tuning at once", r.state["tuning"], True)
    C("... AC002 first", wait(lambda: tunes(sim, n)[:1] == ["AC002;"]), True)
    C("... it didn't start the radio: AC001 next", wait(lambda: tunes(sim, n)[:2] == ["AC002;", "AC001;"]), True)
    C("... the radio transmits (the sim's TX2): atas_cmd says which command started it",
      wait(lambda: r.state.get("atas_cmd") == "AC002 AC001"), True)
    C("... no further tune command once it tunes", wait(lambda: not r.state["tuning"], 5.0) and tunes(sim, n), ["AC002;", "AC001;"])
    C("... back on receive: tuning False, not refused", (r.state["tuning"], r.state["atas_refused"]), (False, 0))
    C("... the internal tuner wasn't switched", r.state.get("tuner"), 0)
finally:
    r.disconnect()

r, sim = tune_radio(tune_cmds={"AC002"})
try:
    n = len(sim.sent)
    r.tune_atu()
    C("ATAS, a radio that takes AC002: one command", wait(lambda: r.state.get("atas_cmd") == "AC002") and wait(lambda: not r.state["tuning"], 5.0) and tunes(sim, n), ["AC002;"])
finally:
    r.disconnect()

r, sim = tune_radio()
try:
    n = len(sim.sent)
    r.tune_atu()
    C("ATAS, a radio that takes none: AC002, AC001, AC002", wait(lambda: not r.state["tuning"], 6.0) and tunes(sim, n), ["AC002;", "AC001;", "AC002;"])
    C("... atas_refused counts up (the page says so), atas_cmd empty", (r.state["atas_refused"], r.state["atas_cmd"]), (1, ""))
    n = len(sim.sent)
    r.tune_atu()
    r.tune_stop()
    C("STOP: no further tune command after the first", (wait(lambda: not r.state["tuning"], 3.0), tunes(sim, n)), (True, ["AC002;"]))
    C("... a stopped tune isn't counted as refused", r.state["atas_refused"], 1)
    sim.tx = "2"
    wait(lambda: r.state.get("ptt"))
    n = len(sim.sent)
    r.tune_atu()
    time.sleep(0.3)
    C("while the radio transmits: nothing sent, no tune", (tunes(sim, n), r.state["tuning"]), ([], False))
    sim.tx = "0"
    C("nothing was keyed", keyed(sim.sent), [])
finally:
    r.disconnect()

r, sim = tune_radio(tuner_select="1", tune_cmds={"AC002"})
try:
    n = len(sim.sent)
    r.tune_atu()
    C("the internal tuner: AC002 once, in line", (tunes(sim, n)[:1], r.state["tuner"]), (["AC002;"], 1))
    C("... tuning until the radio is back on receive", wait(lambda: r.state.get("ptt")) and r.state["tuning"], True)
    C("... then done", wait(lambda: not r.state["tuning"], 5.0) and tunes(sim, n), ["AC002;"])
finally:
    r.disconnect()

print("ALL PASS" if _ok else "SOME FAILED")
raise SystemExit(0 if _ok else 1)
