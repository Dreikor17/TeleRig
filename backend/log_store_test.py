"""Logbook store tests — run: python -m backend.log_store_test

One logbook file per user (logbook/<hex>.json). Every field of a contact is validated and nothing is
clamped (the field is named); the band comes from the frequency; ids start at 1 and are never reused;
the same call, band and mode within 10 minutes is one contact (dup); deleting an id that is not there
writes nothing; served newest first; the ADIF export (fields, lengths, ASCII only, oldest first).

Everything happens in the scratch folder of $TELERIG_CONFIG (the runner sets it); the test refuses to
run against a real ~/.telerig or ~/.radio-webop. No server, radio or socket is involved.
"""
import os
import re
from pathlib import Path

_ok = True


def C(label, got, want):
    global _ok
    good = got == want
    _ok = _ok and good
    line = " ".join([("PASS" if good else "FAIL"), label, "->", repr(got), "" if good else f"(want {want!r})"])
    print(line.encode("ascii", "backslashreplace").decode("ascii"))


cfg = os.environ.get("TELERIG_CONFIG", "")
real = [os.path.join(os.path.expanduser("~"), d) for d in (".telerig", ".radio-webop")]
if not cfg or any(os.path.normcase(os.path.abspath(cfg)).startswith(os.path.normcase(r)) for r in real):
    raise SystemExit("REFUSING: log_store_test needs a scratch TELERIG_CONFIG")

from backend import log_store as L  # noqa: E402

T = 1_796_642_130                                   # 2026-12-07 11:15:30 UTC
BASE = {"call": "w9xyz", "on": T, "hz": 14_075_512, "mode": "FT8"}


def bad(q):
    try:
        L.validate_qso(q)
    except L.LogInvalid as e:
        return e.field
    return None


C("validate: upper-cases the call, off defaults to on", L.validate_qso(BASE), {"call": "W9XYZ", "on": T, "off": T, "hz": 14_075_512, "mode": "FT8"})
full = dict(BASE, off=T + 60, submode=None)
del full["submode"]
full.update(sent="-07", rcvd="r-12", grid="en52", my_call="n0call", my_grid="en53AB", name=" Pat ", note="first FT8", pwr=50, radio="ft991a")
C("validate: every field", L.validate_qso(full),
  {"call": "W9XYZ", "on": T, "off": T + 60, "hz": 14_075_512, "mode": "FT8", "sent": "-07", "rcvd": "R-12", "grid": "EN52",
   "my_call": "N0CALL", "my_grid": "EN53AB", "name": "Pat", "note": "first FT8", "pwr": 50, "radio": "ft991a"})
C("validate: SSB / USB", L.validate_qso(dict(BASE, mode="SSB", submode="USB"))["submode"], "USB")
for label, q, field in (
        ("no call", {k: v for k, v in BASE.items() if k != "call"}, "qso.call"),
        ("call too short", dict(BASE, call="W9"), "qso.call"),
        ("call with a space", dict(BASE, call="W9 XYZ"), "qso.call"),
        ("on a float", dict(BASE, on=T + 0.5), "qso.on"),
        ("on a bool", dict(BASE, on=True), "qso.on"),
        ("on in 1999", dict(BASE, on=900_000_000), "qso.on"),
        ("off before on", dict(BASE, off=T - 1), "qso.off"),
        ("hz too low", dict(BASE, hz=99_999), "qso.hz"),
        ("hz a string", dict(BASE, hz="14074000"), "qso.hz"),
        ("unknown mode", dict(BASE, mode="USB"), "qso.mode"),
        ("submode of another mode", dict(BASE, submode="USB"), "qso.submode"),
        ("report too long", dict(BASE, sent="599599599"), "qso.sent"),
        ("report with a space", dict(BASE, rcvd="5 9"), "qso.rcvd"),
        ("grid wrong", dict(BASE, grid="EN5"), "qso.grid"),
        ("grid out of range", dict(BASE, grid="ZZ00"), "qso.grid"),
        ("note too long", dict(BASE, note="x" * 201), "qso.note"),
        ("name with a line break", dict(BASE, name="a\nb"), "qso.name"),
        ("pwr negative", dict(BASE, pwr=-1), "qso.pwr"),
        ("pwr a bool", dict(BASE, pwr=True), "qso.pwr"),
        ("unknown radio", dict(BASE, radio="ft2000"), "qso.radio"),
        ("unknown field", dict(BASE, rst="59"), "qso.rst"),
        ("not an object", ["W9XYZ"], "qso")):
    C(f"invalid: {label}", bad(q), field)
C("band_of", [L.band_of(h) for h in (1_840_000, 7_074_000, 14_074_000, 50_313_000, 144_174_000, 432_174_000, 13_000_000)],
  ["160m", "40m", "20m", "6m", "2m", "70cm", ""])

U = "op one"
L._reset_for_tests()
C("an empty log", L.get(U), ({"rev": 0, "total": 0, "qsos": []}, False))
r1 = L.add(U, BASE)
C("add: id 1, rev 1, the band filled in", (r1["id"], r1["rev"], r1["dup"], r1["qso"]["band"]), (1, 1, False, "20m"))
C("the file is logbook/<hex>.json", L.path_for(U), Path(cfg).parent / "logbook" / (U.encode("utf-8").hex() + ".json"))
r2 = L.add(U, dict(BASE, on=T + 300))
C("the same call, band and mode 5 minutes on: dup, the first's id, nothing written", (r2["dup"], r2["id"], r2["rev"]), (True, 1, 1))
r3 = L.add(U, dict(BASE, on=T + 300, hz=7_075_000))
C("... on another band: a new contact", (r3["dup"], r3["id"]), (False, 2))
r4 = L.add(U, dict(BASE, on=T + 700))
C("... 11+ minutes on, the same band: a new contact", (r4["dup"], r4["id"]), (False, 3))
r5 = L.add(U, dict(BASE, call="K1ABC", on=T - 86400, mode="SSB", submode="USB", hz=14_250_000, sent="59", rcvd="57"))
data, err = L.get(U)
C("get: newest first, a total", ([q["id"] for q in data["qsos"]], data["total"], err), ([3, 2, 1, 4], 4, False))
C("delete: gone, rev up", (L.delete(U, 2), [q["id"] for q in L.get(U)[0]["qsos"]]), ({"rev": 5, "deleted": True}, [3, 1, 4]))
C("delete an id not there: nothing written", L.delete(U, 99), {"rev": 5, "deleted": False})
r6 = L.add(U, dict(BASE, call="N0NEW", on=T + 900))
C("ids are never reused", r6["id"], 5)
C("delete from a user with no log", L.delete("nobody", 1), {"rev": 0, "deleted": False})

# ADIF
qsos, _ = L.all_qsos(U)
text = L.adif(qsos, "0.4.0")
C("ADIF: a header with ADIF_VER and PROGRAMID, then <EOH>", bool(re.search(r"<ADIF_VER:5>3\.1\.4 .*<PROGRAMID:7>TeleRig .*<EOH>", text, re.S)), True)
recs = text.split("<EOH>\n", 1)[1].strip().split("<EOR>")
recs = [r for r in recs if r.strip()]
C("ADIF: one record per contact, oldest first", [re.search(r"<CALL:\d+>(\S+)", r).group(1) for r in recs], ["K1ABC", "W9XYZ", "W9XYZ", "N0NEW"])
first = recs[0]
for want in ("<CALL:5>K1ABC ", "<QSO_DATE:8>20261206 ", "<TIME_ON:6>111530 ", "<BAND:3>20m ", "<FREQ:9>14.250000 ",
             "<MODE:3>SSB ", "<SUBMODE:3>USB ", "<RST_SENT:2>59 ", "<RST_RCVD:2>57 "):
    C(f"ADIF: {want.strip()}", want in first, True)
for r in recs:                                       # every length is the value's own
    for name, n, val in re.findall(r"<([A-Z_]+):(\d+)>([^<]*?) (?=<|$)", r):
        if len(val) != int(n):
            C(f"ADIF: {name} length", len(val), int(n))
C("ADIF: a non-ASCII note is written as ?", L.adif([L._stored({"id": 1, **dict(BASE, note="Zoë")})], "")
  .count("<COMMENT:3>Zo? "), 1)

print("\nALL PASS" if _ok else "\nSOME FAILED")
raise SystemExit(0 if _ok else 1)
