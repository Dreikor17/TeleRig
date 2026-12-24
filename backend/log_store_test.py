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
C("an empty log", L.get(U), ({"rev": 0, "total": 0, "found": 0, "qsos": [], "marks": {"qrz": 0}, "qrz_new": 0, "parks": []}, False))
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


# ---- POTA and QRZ (2026-12-08) -------------------------------------------------------------------
C("parks: upper case, comma-joined, each once", L.validate_qso(dict(BASE, my_pota="us-1234; US-5678 us-1234", pota="ve-0012"))
  .get("my_pota"), "US-1234,US-5678")
C("parks: their park", L.validate_qso(dict(BASE, pota="ve-0012"))["pota"], "VE-0012")
C("parks: empty is none", "my_pota" in L.validate_qso(dict(BASE, my_pota=" ")), False)
C("parks: a five-digit reference", L.validate_qso(dict(BASE, my_pota="GB-10001"))["my_pota"], "GB-10001")
C("states: upper case", (L.validate_qso(dict(BASE, my_state="wi", state="on"))["my_state"], L.validate_qso(dict(BASE, state="on"))["state"]), ("WI", "ON"))
for label, q, field in (("a park without its number", dict(BASE, my_pota="US"), "qso.my_pota"),
                        ("a park with a bad prefix", dict(BASE, pota="USA12-1234"), "qso.pota"),
                        ("seven parks", dict(BASE, my_pota=",".join(f"US-{1000 + i}" for i in range(7))), "qso.my_pota"),
                        ("a park not text", dict(BASE, my_pota=1234), "qso.my_pota"),
                        ("a state too long", dict(BASE, my_state="WISCO"), "qso.my_state")):
    C(f"invalid: {label}", bad(q), field)

P = "K9POTA"
D1, D2 = T, T + 86_400                                # two UTC days
L.add(P, dict(BASE, call="K1AAA", on=D1, my_pota="US-1234", my_state="WI", my_call="K9POTA"))
L.add(P, dict(BASE, call="K1BBB", on=D1 + 60, my_pota="US-1234", pota="US-0005,US-0006"))       # P2P with a two-fer
L.add(P, dict(BASE, call="K1CCC", on=D1 + 120, my_pota="US-1234,US-5678", mode="SSB", hz=14_250_000))  # our two-fer
L.add(P, dict(BASE, call="K1DDD", on=D2, my_pota="US-1234"))
L.add(P, dict(BASE, call="K1EEE", on=D2 + 60))                                                    # from home
qs, _ = L.all_qsos(P)
C("pota_parks: per park, per UTC day, newest day first",
  L.pota_parks(qs), [{"park": "US-1234", "day": "20261208", "count": 1}, {"park": "US-1234", "day": "20261207", "count": 3},
                     {"park": "US-5678", "day": "20261207", "count": 1}])
text, name, n = L.pota_adif(qs, "us-1234", "20261207", "0.4.0", station="K9POTA")
C("pota_adif: the file name POTA asks for", name, "K9POTA@US-1234-20261207.adi")
recs = [r for r in text.split("<EOH>\n", 1)[1].split("<EOR>") if r.strip()]
C("pota_adif: one record per contact, one per park of a park-to-park two-fer", (n, len(recs)), (4, 4))
C("pota_adif: every record says MY_SIG POTA / MY_SIG_INFO the park, STATION_CALLSIGN and OPERATOR",
  all("<MY_SIG:4>POTA " in r and "<MY_SIG_INFO:7>US-1234 " in r and "<STATION_CALLSIGN:6>K9POTA " in r and "<OPERATOR:6>K9POTA " in r
      for r in recs), True)
C("pota_adif: park to park: SIG POTA and one SIG_INFO each",
  [re.search(r"<SIG_INFO:\d+>(\S+)", r).group(1) for r in recs if "<CALL:5>K1BBB " in r], ["US-0005", "US-0006"])
C("pota_adif: MY_STATE kept", "<MY_STATE:2>WI " in recs[0], True)
C("pota_adif: no list fields in a POTA file", "POTA_REF" in text, False)
C("pota_adif: the other park of our two-fer gets its own file",
  L.pota_adif(qs, "US-5678", "", "", station="K9POTA")[1:], ("K9POTA@US-5678-20261207.adi", 1))
C("pota_adif: no day: every day from that park", L.pota_adif(qs, "US-1234", "", "", station="K9POTA")[2], 5)
for label, args, field in (("two parks", ("US-1234,US-5678", ""), "park"), ("no park", ("", ""), "park"),
                           ("a bad day", ("US-1234", "2026-12-07"), "day")):
    try:
        L.pota_adif(qs, *args)
        got = None
    except L.LogInvalid as e:
        got = e.field
    C(f"pota_adif refuses {label}", got, field)
whole = L.adif(qs, "", station="K9POTA")
C("adif: a one-park contact gets MY_SIG / MY_SIG_INFO and MY_POTA_REF", "<MY_POTA_REF:7>US-1234 <MY_SIG:4>POTA <MY_SIG_INFO:7>US-1234 " in whole, True)
C("adif: a two-fer gets the list only", "<MY_POTA_REF:15>US-1234,US-5678 <EOR>" in whole, True)
C("adif: their two-fer: POTA_REF, no SIG_INFO", "<POTA_REF:15>US-0005,US-0006 <EOR>" in whole, True)
C("adif: STATION_CALLSIGN from station= when the contact has none", whole.count("<STATION_CALLSIGN:6>K9POTA "), 5)

g, _ = L.get(P)
C("get: QRZ mark 0, every contact new, the parks", (g["marks"], g["qrz_new"], len(g["parks"])), ({"qrz": 0}, 5, 3))
C("set_mark: up to id 3", L.set_mark(P, "qrz", 3)["marks"], {"qrz": 3})
C("... the same again writes nothing", L.set_mark(P, "qrz", 3)["rev"], L.get(P)[0]["rev"])
C("get: 2 new for QRZ", L.get(P)[0]["qrz_new"], 2)
for label, args, field in (("an unknown export", ("lotw", 1), "mark"), ("an id never given", ("qrz", 6), "upto"),
                           ("a negative id", ("qrz", -1), "upto"), ("a float", ("qrz", 1.0), "upto")):
    try:
        L.set_mark(P, *args)
        got = None
    except L.LogInvalid as e:
        got = e.field
    C(f"set_mark refuses {label}", got, field)
C("a contact added after the mark keeps the mark", (L.add(P, dict(BASE, call="K1FFF", on=D2 + 900))["id"], L.marks(P)), (6, {"qrz": 3}))
C("set_mark on a user with no log: only 0", (L.set_mark("NOLOG1", "qrz", 0)["marks"], L.marks("NOLOG1")), ({"qrz": 0}, {"qrz": 0}))

# ---- corrections (update) --------------------------------------------------------------------------
E = "K9EDIT"
e1 = L.add(E, dict(BASE, call="K1AAA", grid="FN42", note="old", my_call="K9OLD", pwr=50))["id"]
e2 = L.add(E, dict(BASE, call="K1BBB", on=T + 60))["id"]
L.set_mark(E, "qrz", e1)
r0 = L.get(E)[0]["rev"]
u = L.update(E, e1, dict(BASE, call="k1aab", on=T + 120, off=T + 180, my_call="K9OLD", pwr=50, my_pota="US-1234"))
C("update: the id kept, the band worked out, rev up", (u["id"], u["qso"]["band"], u["rev"]), (e1, "20m", r0 + 1))
C("update: the whole contact is replaced (what is left out is gone)", [q for q in L.all_qsos(E)[0] if q["id"] == e1],
  [{"id": e1, "call": "K1AAB", "on": T + 120, "off": T + 180, "hz": 14_075_512, "mode": "FT8", "my_call": "K9OLD", "pwr": 50,
    "my_pota": "US-1234", "band": "20m"}])
C("update: sorted by its new time", [q["id"] for q in L.all_qsos(E)[0]], [e2, e1])
C("update: in an earlier QRZ file; no twin", (u["sent"], u["twin"]), (True, 0))
C("update: the park's day count follows", L.get(E)[0]["parks"], [{"park": "US-1234", "day": "20261207", "count": 1}])
same = L.update(E, e1, {k: v for k, v in u["qso"].items() if k not in ("id", "band")})
C("update: the same values write nothing", (same["rev"], L.get(E)[0]["rev"]), (r0 + 1, r0 + 1))
u2 = L.update(E, e2, dict(BASE, call="K1AAB", on=T + 60))
C("update: a twin is named, the correction kept; not sent yet", (u2["twin"], u2["sent"], L.get(E)[0]["total"]), (e1, False, 2))
C("update: an id not there", (L.update(E, 99, BASE), L.get(E)[0]["rev"]), (None, r0 + 2))
C("update: a user with no log", (L.update("NOLOG2", 1, BASE), L.path_for("NOLOG2").exists()), (None, False))
try:
    L.update(E, e1, dict(BASE, call="K"))
    got = None
except L.LogInvalid as e:
    got = e.field
C("update: a bad value changes nothing", (got, L.get(E)[0]["rev"]), ("qso.call", r0 + 2))
C("update: the next contact's id is still new", L.add(E, dict(BASE, call="K1CCC"))["id"], 3)

# ---- search ----------------------------------------------------------------------------------------
Q = "K9FIND"
for c in (dict(BASE, call="K9CWX", name="Pam", grid="EN53"), dict(BASE, call="W1AW", mode="CW", hz=24_900_000, note="First Zo\u00eb"),
          dict(BASE, call="VE3XYZ/P", hz=144_200_000, mode="SSB", submode="USB", state="ON", pota="CA-0008", on=T - 40 * 86_400),
          dict(BASE, call="K9DST", hz=432_000_000, mode="DIGITALVOICE", submode="DSTAR", my_pota="US-1234", on=T + 86_400)):
    L.add(Q, c)


def find(text):
    return [q["call"] for q in L.get(Q, text)[0]["qsos"]]


C("search: no words: everything, newest first", find("  "), ["K9DST", "W1AW", "K9CWX", "VE3XYZ/P"])
C("search: part of a call, any case", (find("k9"), find("xyz/p")), (["K9DST", "K9CWX"], ["VE3XYZ/P"]))
C("search: a mode is the mode, not letters in a call", find("cw"), ["W1AW"])
C("search: a band is that band (2m is not 12m)", (find("2m"), find("12M")), (["VE3XYZ/P"], ["W1AW"]))
C("search: a submode; D-STAR as it is written", (find("usb"), find("d-star"), find("dstar")), (["VE3XYZ/P"], ["K9DST"], ["K9DST"]))
C("search: a day, a month", (find("2026-12-07"), find("2026-10")), (["W1AW", "K9CWX"], ["VE3XYZ/P"]))
C("search: grid, name, note (accents too), parks", (find("en53"), find("pam"), find("ZO\u00cb"), find("ca-0008"), find("us-1234")),
  (["K9CWX"], ["K9CWX"], ["W1AW"], ["VE3XYZ/P"], ["K9DST"]))
C("search: every word must match", (find("k9 ft8"), find("k9 cw")), (["K9CWX"], []))
g = L.get(Q, "k9")[0]
C("search: found, the whole log's total, QRZ count and parks unchanged", (g["found"], g["total"], g["qrz_new"], len(g["parks"])), (2, 4, 4, 1))
_sm = L.SERVE_MAX
L.SERVE_MAX = 2
C("search: finds a contact older than the list shows", (find(""), find("ve3"), L.get(Q)[0]["found"]), (["K9DST", "W1AW"], ["VE3XYZ/P"], 4))
L.SERVE_MAX = _sm

print("\nALL PASS" if _ok else "\nSOME FAILED")
raise SystemExit(0 if _ok else 1)
