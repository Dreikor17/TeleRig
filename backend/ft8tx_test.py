"""FT8 sending's server side — run: python -m backend.ft8tx_test

One FT8 slot is one ptt claim that names FT8 ({"action": "ptt", "tx": true, "ft8": true}, from
frontend/ft8-tx.js):
  1. ft8tx.on_air_ok / cap_s: USB or DATA-USB only, the dial and its audio inside an amateur band of the
     radio's profile; a slot is held 16.5 s at most, never past the radio's longest keying;
  2. the policy: a strict value (true only, on a claim only, never with sstv), the band and mode check
     (out_of_band, nothing claimed), the split TX frequency counted, roles, a radio without PTT;
  3. the TX arbiter: the slot's hold goes to set_ptt, the session ends at it (tx_revoked names ft8),
     another connection is busy meanwhile, the page's own release unkeys once.

Fakes only: no server, radio, socket, sound card or file.
"""
from types import SimpleNamespace

from backend import ft8tx, policy, profiles, txarb
from backend.hub import Conn

_ok = True


def C(label, got, want):
    global _ok
    good = got == want
    _ok = _ok and good
    print(("PASS" if good else "FAIL"), label, "->", repr(got), "" if good else f"(want {want!r})")


P = profiles.PROFILES

# -- 1. on_air_ok / cap_s ----------------------------------------------------------------------------------
C("14.074 USB on the FT-991A", ft8tx.on_air_ok(P["ft991a"], 14_074_000, "USB"), True)
C("7.074 DATA-USB", ft8tx.on_air_ok(P["ft991a"], 7_074_000, "DATA-USB"), True)
C("50.313 on the IC-7300MK2", ft8tx.on_air_ok(P["ic7300mk2"], 50_313_000, "USB"), True)
C("144.174 on the IC-9700", ft8tx.on_air_ok(P["ic9700"], 144_174_000, "USB"), True)
for label, f, m in (("LSB", 7_074_000, "LSB"), ("FM", 146_520_000, "FM"), ("CW-USB", 14_074_000, "CW-USB"),
                    ("54.005 MHz", 54_005_000, "USB"), ("13.5 MHz", 13_500_000, "USB"),
                    ("14.348: its audio past the band", 14_348_000, "USB"), ("6.999", 6_999_000, "USB"),
                    ("no frequency", None, "USB"), ("a bool", True, "USB"), ("a float", 14_074_000.0, "USB"),
                    ("zero", 0, "USB")):
    C(f"not in {label}", ft8tx.on_air_ok(P["ft991a"], f, m), False)
C("no profile: never", ft8tx.on_air_ok(None, 14_074_000, "USB"), False)
C("a slot's limit: 16.5 s", ft8tx.cap_s(177), 16.5)
C("... never past the radio's longest keying", ft8tx.cap_s(10), 10.0)


# -- 2. the policy -------------------------------------------------------------------------------------------
class PConn:
    def __init__(self, cid, role, user=None):
        self.id, self.role, self.user = cid, role, user or f"U{cid}"


class Arb:
    def __init__(self, owner=None, user=None, claims=()):
        self.owner, self.owner_user, self.claims = owner, user, set(claims)


class PRadio:
    def __init__(self, pid="ft991a", **state):
        self.profile = P[pid]
        self.state = {"connected": True, "radio": pid, "mode_name": "USB", "freq": 14_074_000, **state}

    def menu_item(self, num):
        return None


def ev(conn, cmd, radio=None, arb=None):
    c = SimpleNamespace(arb=arb or Arb(), radio=radio or PRadio(), transition=False)
    return policy.evaluate(policy.WS_POLICY[cmd["action"]], conn, cmd, c)


OP, V = PConn(1, "operator", "OP1"), PConn(4, "viewer", "V1")
K = {"action": "ptt", "tx": True, "ft8": True}
v = ev(OP, dict(K, seq=5))
C("ptt + ft8 at 14.074 USB -> claim ptt with args {ft8}", (v.kind, v.extra.get("claim"), v.extra.get("args"), v.extra.get("seq")),
  ("claim", "ptt", {"ft8": True}, 5))
C("... the canonical command keeps it", ev(OP, K).cmd, K)
C("7.074 DATA-USB -> claim", ev(OP, K, PRadio(freq=7_074_000, mode_name="DATA-USB")).kind, "claim")
for label, st in (("LSB", dict(freq=7_074_000, mode_name="LSB")), ("FM", dict(freq=146_520_000, mode_name="FM")),
                  ("54.005 MHz", dict(freq=54_005_000)), ("14.348", dict(freq=14_348_000)), ("no frequency", dict(freq=None))):
    v = ev(OP, K, PRadio(**st))
    C(f"ptt + ft8 in {label} -> out_of_band", (v.kind, v.reason), ("deny", "out_of_band"))
C("the split TX frequency counts (VFO-B out of band)", ev(OP, K, PRadio(tx_freq=54_005_000)).reason, "out_of_band")
C("... and in band it's fine", ev(OP, K, PRadio(freq=13_000_000, tx_freq=14_074_000)).kind, "claim")
for bad in (1, "yes", False, None, {"x": 1}):
    C(f"ft8 {bad!r} -> invalid", ev(OP, dict(K, ft8=bad)).reason, "invalid")
C("ft8 on a release -> invalid", ev(OP, {"action": "ptt", "tx": False, "ft8": True},
                                    arb=Arb(owner=1, user="OP1", claims={"ptt"})).reason, "invalid")
C("ft8 with sstv -> invalid", ev(OP, dict(K, sstv="r36")).reason, "invalid")
C("a viewer's FT8 -> role", ev(V, K).reason, "role")
C("IC-728 (no PTT) -> unsupported", ev(OP, K, PRadio("ic728")).reason, "unsupported")
C("someone else on the air -> busy", ev(OP, K, arb=Arb(owner=2, user="OP2", claims={"ptt"})).kind, "busy")
C("out_of_band is a deny reason", "out_of_band" in policy.DENY_REASONS, True)


# -- 3. the arbiter ----------------------------------------------------------------------------------------------
class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class ARadio:
    def __init__(self, pid="ft991a"):
        self.profile = P[pid]
        self.state = {"connected": True, "radio": pid, "freq": 14_074_000, "mode_name": "USB", "ptt": False,
                      "cw_tx": False, "vox": 0}
        self.calls = []

    def set_ptt(self, tx, hold=None):
        self.calls.append(("set_ptt", tx) if hold is None else ("set_ptt", tx, hold))
        self.state["ptt"] = bool(tx)


clock, radio, sent, audits = Clock(), ARadio(), [], []
arb = txarb.TxArbiter(lambda: radio, send_to=lambda c, f: sent.append((c.id, f)), broadcast=lambda f: None,
                      audit=lambda e, **kw: audits.append((e, kw)), flush_audio=lambda: None, clock=clock)
a, b = Conn(1, None, user="OP1", role="operator"), Conn(2, None, user="OP2", role="operator")


def hb_until(t):
    while clock.t < t:
        clock.t = min(t, clock.t + 0.5)
        arb.on_tx_hb(a)
        arb.tick(gap=0.5)


t0 = clock.t
C("a slot's claim from IDLE -> started", arb.claim(a, "ptt", args={"ft8": True}, seq=1), "started")
C("... ONE set_ptt(True) held for the slot", radio.calls, [("set_ptt", True, 16.5)])
C("... the session's limit is the slot's", arb.session_max, 16.5)
C("... the audit says FT8", [kw["kind"] for e, kw in audits if e == "tx_start"], ["ft8"])
C("... another connection is busy", (arb.claim(b, "ptt", args={"ft8": True}, seq=1), radio.calls[1:]), ("busy", []))
hb_until(t0 + 16.0)
C("still on the air at 16 s", arb.owner, 1)
radio.calls.clear()
hb_until(t0 + 16.5)
C("at 16.5 s: released for its limit, unkeyed, the owner told it was FT8's",
  (arb.owner, radio.calls, [(f["reason"], f.get("claim")) for cid, f in sent if f.get("type") == "tx_revoked"]),
  (None, [("set_ptt", False)], [("timeout", "ft8")]))
C("... back to a voice over's limit", arb.session_max, txarb.SESSION_MAX)
clock.t += 14
radio.calls.clear()
C("the page releasing at the slot's end -> one unkey", (arb.claim(a, "ptt", args={"ft8": True}), arb.release(a, "ptt"), radio.calls),
  ("started", True, [("set_ptt", True, 16.5), ("set_ptt", False)]))

print("\nALL PASS" if _ok else "\nSOME FAILED")
raise SystemExit(0 if _ok else 1)
