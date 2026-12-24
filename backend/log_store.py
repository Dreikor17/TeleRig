"""Per-user logbook: the contacts (QSOs) an operator made, kept on this computer, exported as ADIF.

One file per user: <config_dir>/logbook/<hex>.json, <hex> the lowercase hex of the UTF-8 canonical user
name (as memory_store.py and layout_store.py):

    {"v":1, "rev":4, "next":3,
     "qsos":[{"id":1, "call":"W9XYZ", "on":1796642130, "off":1796642190, "hz":14075512, "mode":"FT8",
              "sent":"-07", "rcvd":"-12", "grid":"EN52", "my_call":"N0CALL", "my_grid":"EN53", "radio":"ft991a"}]}

A QSO (validate_qso; every key but call / on / hz / mode is optional):
  call     the station worked: 3..16 of A-Z 0-9 /, stored upper case
  on, off  UTC, whole seconds since 1970 (2000..2100); off >= on (default: on)
  hz       the frequency, Hz (the dial + the audio for FT8): 100 kHz .. 3 GHz; the band is worked out from it
  mode     an ADIF mode (MODES); submode an ADIF submode (SUBMODES), with its mode only
  sent, rcvd   the reports: 1..8 of 0-9 A-Z + - (59, 599, -07, R-12)
  grid, my_grid   Maidenhead locators, 4, 6 or 8 characters
  my_call  the station's own call (STATION_CALLSIGN), as call
  name, note   free text, NAME_MAX / NOTE_MAX characters, no control characters
  pwr      TX power, watts (0..2000)
  radio    the TeleRig radio it was made on (a profile id)
  my_pota  the park(s) this station was in (Parks on the Air), "US-1234" or "US-1234,US-5678" (a two-fer)
  pota     the park(s) the other station was in (park to park), the same form
  my_state, state   the station's / the other station's state or province (ADIF MY_STATE / STATE), 1..4 of A-Z 0-9
Nothing is clamped: a bad value is MemoryInvalid-style LogInvalid (-> 400 {error:"invalid", field}).

add() keeps one QSO; the same call, band and mode logged again within DUP_S of the first's start is the
same contact (FT8's log prompt can come twice): the first is kept and its id answered, `dup` true.
A user holds at most MAX_QSOS (LogFull -> 409). delete() forgets one by id;
update() replaces one, keeping its id. ids are never reused.

adif() writes the whole log as ADIF 3.1 text (ADIF fields are ASCII: any other character is written
as "?"), oldest first; a QSO without my_call is written with the account's callsign (station=).
For QRZ.com's logbook import the page asks for the contacts not sent yet: the file keeps `marks`
({"qrz": the newest id exported}, set_mark). For Parks on the Air, pota_adif() writes one park's file,
as POTA's rules ask (docs.pota.app, read 2026-12-08): MY_SIG POTA + MY_SIG_INFO the park on every
record, STATION_CALLSIGN and OPERATOR, BAND and MODE, one record for each park the other station was
in (SIG POTA + SIG_INFO: POTA counts a park-to-park contact once per park); a two-fer is one file per
park. pota_parks() counts each park's contacts per UTC day (an activation needs 10 in one day).

Files are written atomically under the OS lock (store.JsonStore); an unreadable file is reported
(`log_error`) and moved aside by the user's next save. Standard library only; no file I/O at import.
"""
from __future__ import annotations

import re
import threading
import time
from pathlib import Path
from typing import Any

from .profiles import PROFILES
from .store import JsonStore, StoreCorrupt, console

MAX_QSOS = 20000
SERVE_MAX = 1000                     # the newest this many are served with the page's list
BODY_MAX = 4096
SEARCH_MAX = 100                     # characters in a search
FILE_VERSION = 1
DUP_S = 600                          # the same call / band / mode within 10 minutes: one contact
NAME_MAX, NOTE_MAX = 64, 200
T_MIN, T_MAX = 946_684_800, 4_102_444_800        # 2000-01-01 .. 2100-01-01 UTC
HZ_MIN, HZ_MAX = 100_000, 3_000_000_000
MODES = ("SSB", "CW", "FM", "AM", "FT8", "MFSK", "RTTY", "PSK", "SSTV", "DIGITALVOICE", "JT65", "OLIVIA", "PKT")
SUBMODES = {"SSB": ("USB", "LSB"), "MFSK": ("FT4", "JS8"), "PSK": ("PSK31", "PSK63"),
            "DIGITALVOICE": ("C4FM", "DSTAR", "FREEDV", "M17")}
KEYS = ("call", "on", "off", "hz", "mode", "submode", "sent", "rcvd", "grid", "my_call", "my_grid",
        "name", "note", "pwr", "radio", "my_pota", "pota", "my_state", "state")
MARKS = ("qrz",)                     # the exports that remember how far they got (set_mark)
PARKS_MAX = 6                        # park references in one QSO's my_pota / pota
ACTIVATION = 10                      # POTA: an activation is 10 contacts from one park in one UTC day
# ADIF bands (ADIF 3.1 Band enumeration), the ones a TeleRig radio can reach: (name, lo Hz, hi Hz)
BANDS = (("160m", 1_800_000, 2_000_000), ("80m", 3_500_000, 4_000_000), ("60m", 5_060_000, 5_450_000),
         ("40m", 7_000_000, 7_300_000), ("30m", 10_100_000, 10_150_000), ("20m", 14_000_000, 14_350_000),
         ("17m", 18_068_000, 18_168_000), ("15m", 21_000_000, 21_450_000), ("12m", 24_890_000, 24_990_000),
         ("10m", 28_000_000, 29_700_000), ("6m", 50_000_000, 54_000_000), ("4m", 70_000_000, 71_000_000),
         ("2m", 144_000_000, 148_000_000), ("1.25m", 222_000_000, 225_000_000), ("70cm", 420_000_000, 450_000_000),
         ("33cm", 902_000_000, 928_000_000), ("23cm", 1_240_000_000, 1_300_000_000))
CALL_RE = re.compile(r"^[A-Z0-9/]{3,16}$")
RPT_RE = re.compile(r"^[0-9A-Z+\-]{1,8}$")
GRID_RE = re.compile(r"^[A-R]{2}[0-9]{2}([A-X]{2}([0-9]{2})?)?$")
PARK_RE = re.compile(r"^[A-Z0-9]{1,4}-[0-9]{4,6}$")      # a POTA reference: US-1234, VE-0012, GB-10001
STATE_RE = re.compile(r"^[A-Z0-9]{1,4}$")


class LogInvalid(ValueError):
    """A shape, type or range error (-> 400 {error:"invalid", field}); `message` is for the user."""

    def __init__(self, field: str, message: str = ""):
        super().__init__(message or f"invalid {field}")
        self.field = field
        self.message = message or f"Invalid QSO: {field}."


class LogFull(Exception):
    message = f"The log holds {MAX_QSOS} contacts, its most. Export it and delete old ones to log more."

    def __init__(self):
        super().__init__(self.message)


class _Unchanged(Exception):
    pass


def _is_int(v: Any) -> bool:
    return type(v) is int


def key_name(k: Any) -> str:
    s = str(k)
    return s if len(s) <= 40 else s[:40] + "…"


def band_of(hz: int) -> str:
    """The ADIF band of `hz`, or "" outside every band TeleRig knows."""
    for name, lo, hi in BANDS:
        if lo <= hz <= hi:
            return name
    return ""


def _text(v: Any, field: str, most: int) -> str:
    if not isinstance(v, str):
        raise LogInvalid(field, f"{field} must be text.")
    v = v.strip()
    if len(v) > most:
        raise LogInvalid(field, f"{field} can be {most} characters at most.")
    if any(ord(c) < 32 or ord(c) == 127 for c in v):
        raise LogInvalid(field, f"{field} can't hold line breaks or other control characters.")
    try:
        v.encode("utf-8")
    except UnicodeEncodeError:
        raise LogInvalid(field, f"{field} contains characters that can't be used.") from None
    return v


def _call(v: Any, field: str) -> str:
    if not isinstance(v, str) or not CALL_RE.match(v.strip().upper()):
        raise LogInvalid(field, "A callsign is 3 to 16 letters, digits or /.")
    return v.strip().upper()


def _grid(v: Any, field: str) -> str:
    if not isinstance(v, str):
        raise LogInvalid(field, "A locator is text.")
    g = v.strip()
    g = g[:2].upper() + g[2:4] + g[4:6].upper() + g[6:]
    if not GRID_RE.match(g):
        raise LogInvalid(field, "A locator is like EN53, EN53ab or EN53ab12.")
    return g


def parks(v: Any, field: str) -> str:
    """POTA references, "US-1234" or "US-1234, US-5678": upper case, comma-joined, each once, at most
    PARKS_MAX; "" for none. LogInvalid otherwise."""
    if not isinstance(v, str):
        raise LogInvalid(field, "A park is text, like US-1234.")
    out: list = []
    for part in v.replace(";", ",").replace(" ", ",").split(","):
        p = part.strip().upper()
        if not p:
            continue
        if not PARK_RE.match(p):
            raise LogInvalid(field, f"{part.strip()!r} is not a park reference (like US-1234).")
        if p not in out:
            out.append(p)
    if len(out) > PARKS_MAX:
        raise LogInvalid(field, f"{PARKS_MAX} parks at most.")
    return ",".join(out)


def validate_qso(q: Any) -> dict:
    """A QSO as it is stored (the module docstring), or LogInvalid."""
    if not isinstance(q, dict):
        raise LogInvalid("qso", "The QSO must be an object.")
    for k in q:
        if k not in KEYS:
            raise LogInvalid(f"qso.{key_name(k)}", f"Unknown field {key_name(k)!r}.")
    out: dict = {"call": _call(q.get("call"), "qso.call")}
    on = q.get("on")
    if not _is_int(on) or not T_MIN <= on <= T_MAX:
        raise LogInvalid("qso.on", "The start time must be whole seconds of UTC, 2000 to 2100.")
    out["on"] = on
    off = q.get("off", on)
    if not _is_int(off) or not on <= off <= T_MAX:
        raise LogInvalid("qso.off", "The end time must be whole seconds of UTC, not before the start.")
    out["off"] = off
    hz = q.get("hz")
    if not _is_int(hz) or not HZ_MIN <= hz <= HZ_MAX:
        raise LogInvalid("qso.hz", "The frequency must be whole hertz, 100 kHz to 3 GHz.")
    out["hz"] = hz
    mode = q.get("mode")
    if not isinstance(mode, str) or mode not in MODES:
        raise LogInvalid("qso.mode", "Unknown mode.")
    out["mode"] = mode
    if "submode" in q:
        sm = q["submode"]
        if not isinstance(sm, str) or sm not in SUBMODES.get(mode, ()):
            raise LogInvalid("qso.submode", f"Unknown submode for {mode}.")
        out["submode"] = sm
    for k in ("sent", "rcvd"):
        if k in q:
            v = q[k]
            if not isinstance(v, str) or not RPT_RE.match(v.strip().upper()):
                raise LogInvalid(f"qso.{k}", "A report is 1 to 8 of 0-9, A-Z, + or -.")
            out[k] = v.strip().upper()
    if "grid" in q and q["grid"] != "":
        out["grid"] = _grid(q["grid"], "qso.grid")
    if "my_call" in q and q["my_call"] != "":
        out["my_call"] = _call(q["my_call"], "qso.my_call")
    if "my_grid" in q and q["my_grid"] != "":
        out["my_grid"] = _grid(q["my_grid"], "qso.my_grid")
    for k, most in (("name", NAME_MAX), ("note", NOTE_MAX)):
        if k in q:
            v = _text(q[k], f"qso.{k}", most)
            if v:
                out[k] = v
    if "pwr" in q:
        v = q["pwr"]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 2000 or v != v:
            raise LogInvalid("qso.pwr", "The power must be 0 to 2000 W.")
        out["pwr"] = v
    if "radio" in q:
        v = q["radio"]
        if not isinstance(v, str) or v not in PROFILES:
            raise LogInvalid("qso.radio", "Unknown radio.")
        out["radio"] = v
    for k in ("my_pota", "pota"):
        if k in q:
            v = parks(q[k], f"qso.{k}")
            if v:
                out[k] = v
    for k in ("my_state", "state"):
        if k in q and q[k] != "":
            v = q[k]
            if not isinstance(v, str) or not STATE_RE.match(v.strip().upper()):
                raise LogInvalid(f"qso.{k}", "A state or province is its short code, like WI or ON.")
            out[k] = v.strip().upper()
    return out


def _stored(it: Any):
    if not isinstance(it, dict) or not _is_int(it.get("id")) or it["id"] < 1:
        return None
    try:
        q = validate_qso({k: v for k, v in it.items() if k != "id"})
    except LogInvalid:
        return None
    return {"id": it["id"], **q, "band": band_of(q["hz"])}


def _items(lst: Any) -> list:
    """What is served of the stored list: the QSOs that validate, oldest first (by start, then id)."""
    out: dict = {}
    for it in (lst if isinstance(lst, list) else ()):
        ok = _stored(it)
        if ok is not None:
            out.setdefault(ok["id"], ok)
    return sorted(out.values(), key=lambda q: (q["on"], q["id"]))


def _validate_file(d: dict) -> None:
    if d.get("v", FILE_VERSION) != FILE_VERSION:
        raise ValueError("unknown logbook file version")
    rev = d.get("rev", 0)
    if not _is_int(rev) or rev < 0:
        raise ValueError("rev must be an int >= 0")
    nxt = d.get("next", 1)
    if not _is_int(nxt) or nxt < 1:
        raise ValueError("next must be an int >= 1")
    if not isinstance(d.get("marks", {}), dict):
        raise ValueError("marks must be an object")
    if not isinstance(d.get("qsos", []), list):
        raise ValueError("qsos must be a list")


_mu = threading.Lock()
_stores: dict = {}


def uid(user: str) -> str:
    return user.encode("utf-8").hex()


def log_dir() -> Path:
    from .auth import config_dir
    return config_dir() / "logbook"


def path_for(user: str) -> Path:
    return log_dir() / f"{uid(user)}.json"


def _store(user: str) -> JsonStore:
    p = path_for(user)
    with _mu:
        st = _stores.get(p)
        if st is None:
            st = _stores[p] = JsonStore(p, validate=_validate_file, indent=None)
        return st


def _reset_for_tests() -> None:
    with _mu:
        _stores.clear()


def _rev(d: dict) -> int:
    return d["rev"] if _is_int(d.get("rev")) else 0


def _list(d: dict) -> list:
    return d["qsos"] if isinstance(d.get("qsos"), list) else []


def _next_id(d: dict) -> int:
    nxt = d["next"] if _is_int(d.get("next")) and d["next"] >= 1 else 1
    for it in _list(d):
        if isinstance(it, dict) and _is_int(it.get("id")) and it["id"] >= nxt:
            nxt = it["id"] + 1
    return nxt


def all_qsos(user: str) -> tuple:
    """(the QSOs oldest first, log_error)."""
    try:
        st = _store(user)
        if st.status() == "missing":
            return [], False
        d = st.load()
    except (StoreCorrupt, OSError, ValueError) as e:
        console(f"TeleRig: the logbook of {user} cannot be read: {e}")
        return [], True
    return _items(_list(d)), False


def _marks(d: dict) -> dict:
    m = d.get("marks") if isinstance(d.get("marks"), dict) else {}
    return {k: (m[k] if _is_int(m.get(k)) and m[k] >= 0 else 0) for k in MARKS}


def marks(user: str) -> dict:
    """{"qrz": the newest id the QRZ export has sent} (0: none yet)."""
    try:
        st = _store(user)
        return _marks({} if st.status() == "missing" else st.load())
    except (StoreCorrupt, OSError, ValueError):
        return _marks({})


_MODE_WORDS = {m.lower(): m for m in (*MODES, *(s for subs in SUBMODES.values() for s in subs))}
_MODE_WORDS["d-star"] = "DSTAR"
_BAND_WORDS = {b[0].lower(): b[0] for b in BANDS}


def search(items: list, text: str) -> list:
    """The QSOs (as _items gives them) that match every word of `text`, any case. A band ("20m") or a mode
    or submode ("ft8", "usb") is matched as such; any other word is looked for inside the call, the UTC
    date (2026-12-24, so 2026-12 is a month), the grid, the name, the note, the states and the parks."""
    words = text.lower().split()

    def hit(q: dict) -> bool:
        hay = None
        for w in words:
            if w in _BAND_WORDS:
                if q["band"] != _BAND_WORDS[w]:
                    return False
            elif w in _MODE_WORDS:
                if _MODE_WORDS[w] not in (q["mode"], q.get("submode")):
                    return False
            else:
                if hay is None:
                    hay = "\n".join([time.strftime("%Y-%m-%d", time.gmtime(q["on"])),
                                     *(q.get(k, "") for k in ("call", "grid", "name", "note", "state", "my_state",
                                                              "pota", "my_pota"))]).lower()
                if w not in hay:
                    return False
        return True
    return [q for q in items if hit(q)] if words else items


def get(user: str, text: str = "") -> tuple:
    """({"rev", "total", "found", "qsos", "marks", "qrz_new", "parks"}, log_error): the newest SERVE_MAX QSOs
    that match `text` (search; "": every one), newest first, how many match (`found`), how many the whole
    log holds, how many the QRZ export has not sent, and the POTA days (pota_parks)."""
    try:
        st = _store(user)
        d = {} if st.status() == "missing" else st.load()
        rev = _rev(d)
    except (StoreCorrupt, OSError, ValueError):
        d, rev = {}, 0
    items, bad = all_qsos(user)
    mk = _marks(d)
    hits = search(items, text)
    return {"rev": rev, "total": len(items), "found": len(hits), "qsos": list(reversed(hits[-SERVE_MAX:])), "marks": mk,
            "qrz_new": sum(1 for q in items if q["id"] > mk["qrz"]), "parks": pota_parks(items)}, bad


def set_mark(user: str, name: str, upto: int) -> dict:
    """The export `name` (MARKS) has sent every QSO up to id `upto`. Returns {rev, marks}. LogInvalid for an
    unknown export or an id that was never given out."""
    if name not in MARKS:
        raise LogInvalid("mark", "Unknown export.")
    if not _is_int(upto) or upto < 0:
        raise LogInvalid("upto", "upto must be a whole number.")
    got: dict = {}

    def fn(d: dict) -> None:
        if upto >= _next_id(d):
            raise LogInvalid("upto", "No contact has that id yet.")
        mk = _marks(d)
        if mk[name] == upto:
            got.update(rev=_rev(d), marks=mk)
            raise _Unchanged()
        mk[name] = upto
        d.update(v=FILE_VERSION, rev=_rev(d) + 1, marks=mk)
        d.setdefault("qsos", _list(d))
        d.setdefault("next", _next_id(d))
    try:
        new = _store(user).mutate(fn, create=True, move_corrupt=True)
    except _Unchanged:
        return got
    return {"rev": new["rev"], "marks": _marks(new)}


def add(user: str, qso: Any) -> dict:
    """Keep one more QSO. Returns {rev, id, dup, qso}: `dup` True when the same call, band and mode was
    logged within DUP_S of its start (that one's id and the file as it was). LogInvalid / LogFull leave
    the file as it is; an unreadable file is moved aside. StoreBusy/OSError propagate."""
    q = validate_qso(qso)
    band = band_of(q["hz"])
    got: dict = {}

    def fn(d: dict) -> None:
        items = _items(_list(d))
        for it in items:
            if (it["call"] == q["call"] and it["band"] == band and it["mode"] == q["mode"]
                    and abs(it["on"] - q["on"]) <= DUP_S):
                got.update(rev=_rev(d), id=it["id"], dup=True, qso=it)
                raise _Unchanged()
        if len(items) >= MAX_QSOS:
            raise LogFull()
        got["id"] = _next_id(d)
        lst = _list(d)
        lst.append({"id": got["id"], **q})
        d.update(v=FILE_VERSION, rev=_rev(d) + 1, next=got["id"] + 1, qsos=lst)
    try:
        new = _store(user).mutate(fn, create=True, move_corrupt=True)
    except _Unchanged:
        return {"rev": got["rev"], "id": got["id"], "dup": True, "qso": got["qso"]}
    return {"rev": new["rev"], "id": got["id"], "dup": False, "qso": {"id": got["id"], **q, "band": band}}


def update(user: str, qso_id: int, qso: Any) -> dict | None:
    """Replace QSO `qso_id` with `qso` (whole: a key left out is gone), its id kept. Returns {rev, id, qso,
    twin, sent}: `twin` the id of another contact with the same call, band and mode within DUP_S (0: none;
    a correction is kept either way), `sent` True when the QRZ mark is past it (an earlier QRZ file has the
    old version). None when no such contact is there; the same values again write nothing. LogInvalid
    leaves the file as it is."""
    q = validate_qso(qso)
    band = band_of(q["hz"])
    got: dict = {}

    def fn(d: dict) -> None:
        lst = _list(d)
        at = next((i for i, it in enumerate(lst) if isinstance(it, dict) and it.get("id") == qso_id), None)
        got["rev"] = _rev(d)
        if at is None:
            raise _Unchanged()
        got.update(found=True, sent=qso_id <= _marks(d)["qrz"], twin=next(
            (it["id"] for it in _items(lst) if it["id"] != qso_id and it["call"] == q["call"] and it["band"] == band
             and it["mode"] == q["mode"] and abs(it["on"] - q["on"]) <= DUP_S), 0))
        if lst[at] == {"id": qso_id, **q}:
            raise _Unchanged()
        got["rev"] += 1
        d.update(v=FILE_VERSION, rev=got["rev"], qsos=lst[:at] + [{"id": qso_id, **q}] + lst[at + 1:])
    if _store(user).status() == "missing":
        return None
    try:
        _store(user).mutate(fn)
    except _Unchanged:
        if not got.get("found"):
            return None
    return {"rev": got["rev"], "id": qso_id, "twin": got["twin"], "sent": got["sent"],
            "qso": {"id": qso_id, **q, "band": band}}


def delete(user: str, qso_id: int) -> dict:
    """Forget QSO `qso_id`. Returns {rev, deleted}: an id that is not there writes nothing."""
    got: dict = {}

    def fn(d: dict) -> None:
        lst = _list(d)
        keep = [it for it in lst if not (isinstance(it, dict) and it.get("id") == qso_id)]
        if len(keep) == len(lst):
            got["rev"] = _rev(d)
            raise _Unchanged()
        d.update(v=FILE_VERSION, rev=_rev(d) + 1, qsos=keep)
    try:
        if _store(user).status() == "missing":
            return {"rev": 0, "deleted": False}
        new = _store(user).mutate(fn)
    except _Unchanged:
        return {"rev": got["rev"], "deleted": False}
    return {"rev": new["rev"], "deleted": True}


# -- ADIF -------------------------------------------------------------------------------------------
def _f(name: str, v: Any) -> str:
    s = "".join(c if 32 <= ord(c) < 127 else "?" for c in str(v))
    return f"<{name}:{len(s)}>{s} "


def _head(program_version: str, title: str) -> list:
    now = time.gmtime()
    return [title + "\n",
            _f("ADIF_VER", "3.1.4"), _f("PROGRAMID", "TeleRig"),
            *([_f("PROGRAMVERSION", program_version)] if program_version else []),
            _f("CREATED_TIMESTAMP", time.strftime("%Y%m%d %H%M%S", now)), "<EOH>\n"]


def adif(qsos: list, program_version: str = "", *, station: str = "", title: str = "TeleRig logbook export") -> str:
    """The QSOs as ADIF 3.1 text (oldest first as given). `station`: the call written as STATION_CALLSIGN
    where a QSO has no my_call. A QSO's parks are written as ADIF's POTA fields (MY_POTA_REF / POTA_REF,
    a list) and, for one park, MY_SIG / MY_SIG_INFO (SIG / SIG_INFO)."""
    out = _head(program_version, title)
    for q in qsos:
        out.append(_record(q, station=station))
    return "".join(out)


def _record(q: dict, *, station: str = "", park: str = "", their: str = "", operator: bool = False) -> str:
    """One ADIF record. With `park`, a POTA upload's record: MY_SIG POTA / MY_SIG_INFO park, `their` the other
    station's one park (SIG / SIG_INFO), OPERATOR as well as STATION_CALLSIGN."""
    on, off = time.gmtime(q["on"]), time.gmtime(q.get("off", q["on"]))
    r = [_f("CALL", q["call"]),
         _f("QSO_DATE", time.strftime("%Y%m%d", on)), _f("TIME_ON", time.strftime("%H%M%S", on)),
         _f("QSO_DATE_OFF", time.strftime("%Y%m%d", off)), _f("TIME_OFF", time.strftime("%H%M%S", off))]
    band = q.get("band") or band_of(q["hz"])
    if band:
        r.append(_f("BAND", band))
    r.append(_f("FREQ", f"{q['hz'] / 1e6:.6f}"))
    r.append(_f("MODE", q["mode"]))
    if q.get("submode"):
        r.append(_f("SUBMODE", q["submode"]))
    me = q.get("my_call") or station
    for k, name in (("sent", "RST_SENT"), ("rcvd", "RST_RCVD"), ("grid", "GRIDSQUARE"), ("state", "STATE"),
                    ("my_grid", "MY_GRIDSQUARE"), ("my_state", "MY_STATE"), ("name", "NAME"),
                    ("note", "COMMENT"), ("pwr", "TX_PWR")):
        if q.get(k) not in (None, ""):
            r.append(_f(name, q[k]))
    if me:
        r.append(_f("STATION_CALLSIGN", me))
        if operator:
            r.append(_f("OPERATOR", me))
    if park:
        r += [_f("MY_SIG", "POTA"), _f("MY_SIG_INFO", park)]
        if their:
            r += [_f("SIG", "POTA"), _f("SIG_INFO", their)]
    else:
        mine, theirs = (q.get("my_pota") or ""), (q.get("pota") or "")
        if mine:
            r.append(_f("MY_POTA_REF", mine))
            if "," not in mine:
                r += [_f("MY_SIG", "POTA"), _f("MY_SIG_INFO", mine)]
        if theirs:
            r.append(_f("POTA_REF", theirs))
            if "," not in theirs:
                r += [_f("SIG", "POTA"), _f("SIG_INFO", theirs)]
    r.append("<EOR>\n")
    return "".join(r)


def _day(t: int) -> str:
    return time.strftime("%Y%m%d", time.gmtime(t))


def pota_parks(qsos: list) -> list:
    """[{park, day "YYYYMMDD", count}] for each park this station logged from, per UTC day, newest day
    first: `count` the different calls, bands and modes worked (POTA's own count may still drop a dupe)."""
    seen: dict = {}
    for q in qsos:
        for p in (q.get("my_pota") or "").split(","):
            if p:
                seen.setdefault((p, _day(q["on"])), set()).add((q["call"], q.get("band") or band_of(q["hz"]), q["mode"]))
    return [{"park": p, "day": d, "count": len(s)} for (p, d), s in sorted(seen.items(), key=lambda x: (-int(x[0][1]), x[0][0]))]


def pota_adif(qsos: list, park: str, day: str = "", program_version: str = "", *, station: str = "") -> tuple:
    """(ADIF text, file name, records) for one park's POTA upload: the QSOs logged from `park` (on UTC day
    `day`, YYYYMMDD, if given). File name as POTA asks for emailed logs: CALL@PARK-YYYYMMDD.adi (the
    first contact's day; "/" in the call written as "_")."""
    park = parks(park, "park")
    if not park or "," in park:
        raise LogInvalid("park", "Pick one park, like US-1234.")
    if day and not re.match(r"^20[0-9]{6}$", day):
        raise LogInvalid("day", "The day is YYYYMMDD.")
    pick = [q for q in qsos if park in (q.get("my_pota") or "").split(",") and (not day or _day(q["on"]) == day)]
    out = _head(program_version, f"TeleRig POTA log, {park}")
    n = 0
    for q in pick:
        for their in ((q.get("pota") or "").split(",") if q.get("pota") else [""]):
            out.append(_record(q, station=station, park=park, their=their, operator=True))
            n += 1
    me = (pick[0].get("my_call") if pick else "") or station or "LOG"
    name = f"{me.replace('/', '_')}@{park}-{day or (_day(pick[0]['on']) if pick else time.strftime('%Y%m%d', time.gmtime()))}.adi"
    return "".join(out), name, n
