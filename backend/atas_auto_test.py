"""TeleRig's own ATAS tune (profiles.AtasAuto, yaesu.py _atas_run) — run: python -m backend.atas_auto_test

The FT-991A refuses every CAT tune command with TUNER SELECT = ATAS (the operator's AC000..AC999 sweep,
2026-11-30), so TeleRig can do what the radio's own tune does: on the operator's TUNE press, key a low-power
FM carrier, run the antenna with the mic UP / DWN emulation (UP; / DN;), read the SWR (RM6) and stop at the
dip. It ships OFF until it is measured on the operator's radio (AtasAuto.ready()).

  1. off (the FT-991A's own profile): TUNE with the ATAS sends nothing, keys nothing; tune_cap_s None;
  2. measured and on, the position unknown: homes (all the way in, keyed, DN only), then sweeps out to the
     dip; ends under 2:1; unkeyed; the operator's mode and power back; no press while receiving; inside the
     budget; the arbiter's claim cap = the budget + 6 s;
  3. a retune on the same band: no homing; another band lower down: runs longer, finds it;
  4. the motor's rest: a second tune at once is refused (result wait), nothing keyed;
  5. STOP in the middle: unkeyed at once, mode and power back, result stopped;
  6. a hand step (ATAS up / down keys): the position is unknown again -> the next tune homes;
  7. no match anywhere (a dip that never gets under 2:1): one sweep each way, then nomatch, unkeyed;
  8. the radio stops transmitting under it (its own TOT, the failsafe): the tune ends, unkeyed.

Only the built-in simulator is ever connected, in this process; no serial port, socket, sound card or file is
touched. TX1; goes to the in-process simulator only, which turns it into a number; nothing is ever keyed.
"""
import dataclasses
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


FT991A = profiles.PROFILES["ft991a"]
CFG = profiles.AtasAuto(enabled=True, retract_s=4.0, extend_s=4.0, press_s=0.05, up_lengthens=True,
                        swr_good_raw=40, cooldown_s=0.0)
AUTO = dataclasses.replace(FT991A, atas_auto=CFG)


class SpySim(YaesuSimTransport):
    """The simulator with a simulated ATAS, every command kept with its time."""

    def __init__(self, profile):
        super().__init__(profile)
        self.sent = []
        self.atas_on = True
        self.atas_extend_s = CFG.extend_s
        self.atas_retract_s = CFG.retract_s

    def write(self, data: bytes) -> None:
        now = time.monotonic()
        for c in data.decode("ascii", "ignore").split(";"):
            if c:
                self.sent.append((now, c + ";"))
        super().write(data)

    def cmds(self, n=0):
        return [c for _, c in self.sent[n:]]


def radio(profile=AUTO, pos=1.0, hz=14_074_000):
    r = YaesuRadio(profile)
    sim = SpySim(profile)
    sim._menu_vals[143] = "3"                      # TUNER SELECT = ATAS
    sim.atas_pos = pos
    sim.freq = hz
    r.connect(sim, profile)
    wait(lambda: r.state.get("tuner_select") == 3 and r._pc_raw is not None and r.state.get("mode_name"))
    return r, sim


def tune(r, secs=30.0):
    seq = r.state.get("atas_seq", 0)
    t0 = time.monotonic()
    r.tune_atu()
    wait(lambda: r.state.get("atas_seq", 0) != seq, secs)
    return r.state.get("atas_result"), time.monotonic() - t0


def keyed_spans(sim, n=0):
    """[(t_key, t_unkey)] of the TX1; / TX0; the radio was sent."""
    spans, on = [], None
    for t, c in sim.sent[n:]:
        if c == "TX1;" and on is None:
            on = t
        elif c == "TX0;" and on is not None:
            spans.append((on, t))
            on = None
    return spans, on


def presses_while(sim, n, lo, hi):
    return [c for t, c in sim.sent[n:] if c in ("UP;", "DN;") and not (lo <= t <= hi)]


# -- 1. off ------------------------------------------------------------------------------------------------
C("the FT-991A's own profile: off until measured", FT991A.atas_auto.ready(), False)
r, sim = radio(FT991A)
try:
    n = len(sim.sent)
    r.tune_atu()
    time.sleep(0.6)
    C("off: TUNE with the ATAS sends nothing that keys or moves anything",
      [c for c in sim.cmds(n) if c in ("TX1;", "UP;", "DN;") or c.startswith("PC0")], [])
    C("off: tune_cap_s -> None (the arbiter's usual TUNE_CAP)", r.tune_cap_s(), None)
finally:
    r.disconnect()

# -- 2. measured, position unknown: home, then sweep -----------------------------------------------------------
r, sim = radio(pos=1.0)
try:
    C("on: the arbiter's tune cap = the budget (homing) + 6 s", r.tune_cap_s(), CFG.tx_budget(True) + 6.0)
    n = len(sim.sent)
    res, took = tune(r)
    spans, open_ = keyed_spans(sim, n)
    C("unknown position: the tune ends done", res, "done")
    C("... one transmission, unkeyed at the end", (len(spans), open_), (1, None))
    lo, hi = spans[0] if spans else (0, 0)
    C("... inside the budget", (hi - lo) <= CFG.tx_budget(True), True)
    pre = [c for t, c in sim.sent[n:] if t < lo]
    C("... FM and 5 W set before keying", ("MD04;" in pre, "PC005;" in pre), (True, True))
    C("... no UP / DN while receiving (they'd step the dial)", (presses_while(sim, n, lo, hi), sim.atas_rx_presses), ([], 0))
    C("... the antenna ends on the dip (sim SWR under 2:1)", sim.atas_swr_raw() <= CFG.swr_good_raw, True)
    C("... the operator's mode (USB) and power (25 W) put back", (sim.mode, sim._levels["PC"]), ("2", "025"))
    first_up = next((i for i, c in enumerate(sim.cmds(n)) if c == "UP;"), None)
    C("... it homed first: DN presses before the first UP", first_up is not None and "DN;" in sim.cmds(n)[:first_up], True)
    C("... the radio's TX and the state back to receive", (sim.tx, r.state["ptt"], r.state["tuning"], r.state["atas_tuning"]),
      ("0", False, False, False))
    C("... the position is known now", r._atas_pos is not None, True)

    # -- 3. same band, then a lower band --------------------------------------------------------------------------
    sim.freq = 14_200_000
    r.state["freq"] = 14_200_000
    wait(lambda: r.state.get("freq") == 14_200_000)
    n = len(sim.sent)
    res, took = tune(r)
    C("a retune on 20 m: done, no homing (no long DN run first)",
      (res, took < CFG.retract_s), ("done", True))
    sim.freq = 7_100_000
    r.state["freq"] = 7_100_000
    n = len(sim.sent)
    res, took = tune(r)
    ups = sim.cmds(n).count("UP;")
    C("40 m from 20 m: done, the antenna run longer (UP: up_lengthens)", (res, ups > 0), ("done", True))
    C("... on the dip", sim.atas_swr_raw() <= CFG.swr_good_raw, True)
finally:
    r.disconnect()

# -- 4. the motor's rest -----------------------------------------------------------------------------------------
REST = dataclasses.replace(FT991A, atas_auto=dataclasses.replace(CFG, cooldown_s=30.0))
r, sim = radio(REST, pos=0.42)
try:
    res, _ = tune(r)
    n = len(sim.sent)
    res2, _ = tune(r, 2.0)
    C("a second tune during the motor's rest: result wait, nothing keyed",
      (res2, [c for c in sim.cmds(n) if c in ("TX1;", "UP;", "DN;")]), ("wait", []))
finally:
    r.disconnect()

# -- 5. STOP in the middle ----------------------------------------------------------------------------------------
r, sim = radio(pos=1.0)
try:
    n = len(sim.sent)
    seq = r.state["atas_seq"]
    r.tune_atu()
    wait(lambda: r.state.get("atas_phase") == "home", 3.0)
    time.sleep(0.5)
    t_stop = time.monotonic()
    r.tune_stop()
    wait(lambda: r.state["atas_seq"] != seq, 3.0)
    spans, open_ = keyed_spans(sim, n)
    C("STOP while homing: result stopped, unkeyed within half a second",
      (r.state["atas_result"], open_, bool(spans) and spans[-1][1] - t_stop < 0.5), ("stopped", None, True))
    C("... mode and power back", (sim.mode, sim._levels["PC"]), ("2", "025"))
finally:
    r.disconnect()

# -- 6. a hand step: position unknown again --------------------------------------------------------------------
r, sim = radio(pos=1.0)
try:
    tune(r)
    C("after a tune the position is known", r._atas_pos is not None, True)
    r.set_ptt(True)
    wait(lambda: r.state.get("ptt"))
    r.atas_step(1)
    r.set_ptt(False)
    C("a hand step (ATAS up key): the position is unknown again", r._atas_pos, None)
    C("... so the next tune's budget includes homing", r.tune_cap_s(), CFG.tx_budget(True) + 6.0)
finally:
    r.disconnect()

# -- 7. no match ----------------------------------------------------------------------------------------------------
NOM = dataclasses.replace(FT991A, atas_auto=dataclasses.replace(CFG, swr_good_raw=5))   # the sim never reads under 10
r, sim = radio(NOM, pos=0.5)
try:
    n = len(sim.sent)
    res, took = tune(r, 40.0)
    spans, open_ = keyed_spans(sim, n)
    C("no match: result nomatch, unkeyed", (res, open_, len(spans)), ("nomatch", None, 1))
    C("... inside the budget", spans and (spans[0][1] - spans[0][0]) <= NOM.atas_auto.tx_budget(True) + 0.5, True)
    C("... both ways were tried (UP and DN after homing)", ("UP;" in sim.cmds(n), "DN;" in sim.cmds(n)), (True, True))
finally:
    r.disconnect()

# -- 8. the radio stops transmitting under it ------------------------------------------------------------------------
r, sim = radio(pos=1.0)
try:
    n = len(sim.sent)
    seq = r.state["atas_seq"]
    r.tune_atu()
    wait(lambda: r.state.get("atas_phase") == "home", 3.0)
    time.sleep(1.5)
    sim.tx = "0"                                   # the radio ended it (its TOT)
    sim._handle = (lambda orig: (lambda cmd: None if cmd == "TX1" else orig(cmd)))(sim._handle)
    wait(lambda: r.state["atas_seq"] != seq, 5.0)
    C("the radio went back to receive: the tune ends (stopped), motor commands stop",
      r.state["atas_result"], "stopped")
    k = len(sim.sent)
    time.sleep(0.5)
    C("... nothing more sent to the motor", [c for c in sim.cmds(k) if c in ("UP;", "DN;")], [])
finally:
    r.disconnect()

print("ALL PASS" if _ok else "SOME FAILED")
raise SystemExit(0 if _ok else 1)
