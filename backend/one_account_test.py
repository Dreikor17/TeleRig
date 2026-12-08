"""One-account tests — run: python -m backend.one_account_test

TeleRig has one account, named by the station's callsign (2026-12-08). What reads as a callsign; the
rename (accounts.rename_user: the record moves, every session of the old name ends, the password kept or,
at the first-run setup, set with the default password and the setup code gone); the account's own files
following it (user_files: layout, memories, logbook; never over a file already there, put back when the
record can't move); --reset-admin resetting the one account rather than adding an ADMIN beside it.

Everything happens in the scratch folder of $TELERIG_CONFIG (the runner sets it); the test refuses to
run against a real ~/.telerig or ~/.radio-webop. No server, radio or socket is involved.
"""
import os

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
    raise SystemExit("REFUSING: one_account_test needs a scratch TELERIG_CONFIG")

from backend import accounts, layout_store, log_store, memory_store, user_files  # noqa: E402

# ---- what reads as a callsign ----------------------------------------------------------------------
for c in ("W9TST", "k1abc", "VE3XYZ", "2E0ABC", "3DA0ABC", "W9XYZ/P", "VE3/W9XYZ", "VE3/W9XYZ/P", "JA1ABC", "N0A"):
    C(f"{c} is a callsign", accounts.is_callsign(c), True)
for c in ("ADMIN", "ADMIN2", "OP1", "V1", "12345", "W9", "ABC", "W9TST/", "A/B/C/D", "W9XYZ_P", "", None, 7, "W1ABCDEFGHIJ"):
    C(f"{c!r} is not a callsign", accounts.is_callsign(c), False)

# ---- the store: the first-run ADMIN (default password, setup code) ----------------------------------
accounts.ensure_initialized()
a = accounts.get(accounts.ADMIN)
C("first run: the default ADMIN with a setup code", (a.default_pw, a.must_change, bool(accounts.setup_code())), (True, True, True))
gen0 = a.gen

# its files, as the account would have them
layout_store.put(accounts.ADMIN, "desktop", {"column": 12, "items": [{"id": "vfo", "x": 0, "y": 0, "w": 4, "h": 5}]}, 0.4)
memory_store.add(accounts.ADMIN, "ic9700", {"hz": 145500000, "mode": "FM", "name": "simplex"})
log_store.add(accounts.ADMIN, {"call": "K1ABC", "on": 1_796_642_130, "hz": 14_075_500, "mode": "FT8"})
paths = lambda n: [m.path_for(n).exists() for m in user_files.MODULES]
C("ADMIN has its three files", paths(accounts.ADMIN), [True, True, True])

# ---- the setup: ADMIN takes the station's callsign and its own password ------------------------------
C("nothing in the way of W9TST", user_files.check(accounts.ADMIN, "W9TST"), None)
moved = user_files.move(accounts.ADMIN, "W9TST")
C("the files moved", (sorted(moved), paths(accounts.ADMIN), paths("W9TST")),
  (["backend.layout_store", "backend.log_store", "backend.memory_store"], [False] * 3, [True] * 3))
h = accounts.hash_password("Station#Pw-2026")
u = accounts.rename_user(accounts.ADMIN, "w9tst", new_hash=h)
C("renamed: W9TST, ADMIN gone", (u.name, accounts.get(accounts.ADMIN)), ("W9TST", None))
C("its own password, no default, no setup code, a new gen", (accounts.verify(u.hash, "Station#Pw-2026")[0], u.default_pw,
  u.must_change, accounts.setup_code(), u.gen > gen0), (True, False, False, None, True))
C("its role kept", u.role, "admin")
C("its memories, layout and logbook under the new name",
  (memory_store.get("W9TST")[0]["radios"]["ic9700"][0]["name"], len(log_store.all_qsos("W9TST")[0]), layout_store.get("W9TST")[0] is not None),
  ("simplex", 1, True))

# ---- a later rename: the password stays ----------------------------------------------------------
g1 = u.gen
user_files.move("W9TST", "W9TST/P")
u2 = accounts.rename_user("W9TST", "W9TST/P")
C("W9TST/P: password kept, a new gen (the old sessions end)", (u2.name, accounts.verify(u2.hash, "Station#Pw-2026")[0], u2.gen > g1),
  ("W9TST/P", True, True))
C("an old token no longer names an account", accounts.get("W9TST"), None)
user_files.move("W9TST/P", "W9TST")
accounts.rename_user("W9TST/P", "W9TST")


def code(fn):
    try:
        fn()
    except accounts.AccountError as e:
        return (e.code, e.field)
    return None


C("not a callsign: refused", code(lambda: accounts.rename_user("W9TST", "ADMIN2")), ("invalid", "callsign"))
C("no such account", code(lambda: accounts.rename_user("K0NONE", "K0NEW")), ("not_found", None))
accounts.create_user("K2OTH", "operator", "Other#Pw-2026", must_change=False, created_by="test")
C("a name taken: refused", code(lambda: accounts.rename_user("W9TST", "K2OTH")), ("exists", "callsign"))
accounts.delete_user("K2OTH")

# ---- the files never go over one already there; back() puts them back ------------------------------
log_store.add("K3BUSY", {"call": "K1ABC", "on": 1_796_642_130, "hz": 14_075_500, "mode": "FT8"})
C("a logbook already under K3BUSY is named", bool(user_files.check("W9TST", "K3BUSY")), True)
try:
    user_files.move("W9TST", "K3BUSY")
    raised = False
except FileExistsError:
    raised = True
C("move() refuses to write over it, and moves nothing", (raised, paths("W9TST"), log_store.path_for("K3BUSY").exists()),
  (True, [True] * 3, True))
log_store.path_for("K3BUSY").unlink()
done = user_files.move("W9TST", "K4BACK")
user_files.back("W9TST", "K4BACK", done)
C("back(): the files are where they were", (paths("W9TST"), paths("K4BACK")), ([True] * 3, [False] * 3))

# ---- --reset-admin with the one account named by its callsign ---------------------------------------
C("no other admin to demote", accounts.other_admins(), [])
res = accounts.reset_admin("Reset#Pw-2026")
C("it resets W9TST, adds no ADMIN", (res.get("user"), sorted(accounts.users()), accounts.verify(accounts.get("W9TST").hash, "Reset#Pw-2026")[0]),
  ("W9TST", ["W9TST"], True))

print("\nALL PASS" if _ok else "\nSOME FAILED")
raise SystemExit(0 if _ok else 1)
