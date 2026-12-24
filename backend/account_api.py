"""Account routes (spec §2.9-§2.10, §2.16, §3.14): /login, /change-password, /api/login,
/api/logout, /api/auth_status, /api/me, /api/me/password, /api/me/signout_all, /api/me/layout,
/api/me/memories — plus read_json() and the session-cookie helpers the other routes share.

Login verification is READ-ONLY (AR-53): the cookie is issued first; last_login and an scrypt
re-hash are best-effort writes after the response. scrypt always runs in the threadpool under a
semaphore of 2 (R9). Rate limits per §2.15 are checked before the password is verified.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import parse_qs

from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse

from . import accounts, audit, auth, layout_store, log_store, memory_store, user_files
from .policy import requires
from .ratelimit import DIRECT_LOCAL, limiter
from .store import StoreBusy, StoreError, console

FRONTEND = Path(__file__).resolve().parent.parent / "frontend"
BODY_MAX = 65536
PASSWORD_INPUT_MAX = 1024            # longer inputs are never a valid password (8-72 bytes)
NO_STORE = {"Cache-Control": "no-store"}

# server.py binds these (it owns the Hub): close sockets by token fingerprint / by user.
kick_fp: Callable[[str, int, str], int] = lambda fp, code, reason: 0
kick_user: Callable[[str, int, str], int] = lambda user, code, reason: 0

_scrypt_sem: Optional[asyncio.Semaphore] = None


def _sem() -> asyncio.Semaphore:
    global _scrypt_sem
    if _scrypt_sem is None:
        _scrypt_sem = asyncio.Semaphore(2)
    return _scrypt_sem


async def verify_async(stored: Optional[str], pw: str) -> tuple:
    """(ok, needs_rehash), scrypt in the threadpool (never on the loop). An unknown user (stored
    None) or an absurdly long input still costs one dummy verification (no timing oracle)."""
    async with _sem():
        if stored is None or len(pw) > PASSWORD_INPUT_MAX:
            await run_in_threadpool(accounts.verify, accounts.dummy_hash(), pw[:PASSWORD_INPUT_MAX])
            return False, False
        return await run_in_threadpool(accounts.verify, stored, pw)


async def hash_async(pw: str) -> str:
    async with _sem():
        return await run_in_threadpool(accounts.hash_password, pw)


# -- shared helpers -------------------------------------------------------------------------------
def err(status: int, error: str, message: str = "", **extra) -> JSONResponse:
    body = {"ok": False, "error": error}
    if message:
        body["message"] = message
    body.update(extra)
    return JSONResponse(body, status_code=status, headers=NO_STORE)


def parse_json_body(raw: bytes):
    """bytes -> (True, the decoded JSON value), or (False, None) when it is not valid UTF-8 JSON.
    Never raises: a deeply nested body ([[[[...) makes json.loads raise RecursionError, which is a
    bad body too, not a server error (a 500 would also miss the normal headers)."""
    try:
        return True, json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError, MemoryError):
        return False, None


async def read_json(request, max_bytes: int = BODY_MAX):
    """The JSON object body (§2.9): {} when bodiless; 413 too_large above max_bytes; 400
    invalid_json for bad JSON (including a nesting too deep to decode) or a non-object. Returns a
    dict or the error response. Every JSON-body route (account, admin, connect / disconnect /
    tx_stop) reads its body through here."""
    cl = request.headers.get("content-length")
    if cl and cl.strip().isdigit() and int(cl) > max_bytes:
        return err(413, "too_large", f"The request body is larger than {max_bytes} bytes.")
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > max_bytes:
            return err(413, "too_large", f"The request body is larger than {max_bytes} bytes.")
    if not bytes(buf).strip():
        return {}
    ok, obj = parse_json_body(bytes(buf))
    if not ok:
        return err(400, "invalid_json", "The request body must be a JSON object.")
    if not isinstance(obj, dict):
        return err(400, "invalid_json", "The request body must be a JSON object.")
    return obj


def validated_next(value) -> str:
    """A same-site path: starts with "/", not "//" or "/\\", no CR/LF/control chars; else "/"."""
    if not isinstance(value, str) or not value.startswith("/") or value.startswith(("//", "/\\")):
        return "/"
    if any(ord(c) < 32 or ord(c) == 127 for c in value) or len(value) > 2048:
        return "/"
    if value.startswith(("/login", "/change-password")):
        return "/"
    return value


def set_session_cookie(resp, request, token: str, exp: int) -> None:
    import time
    resp.set_cookie(auth.cookie_name(request.scope), token, max_age=max(0, int(exp - time.time())),
                    path="/", httponly=True, samesite="lax", secure=auth.scheme(request.scope) == "https")
    expire_legacy(resp)


def expire_legacy(resp) -> None:
    for name in auth.LEGACY_COOKIES:
        resp.delete_cookie(name, path="/")


def clear_session_cookie(resp, request) -> None:
    resp.delete_cookie(auth.cookie_name(request.scope), path="/", httponly=True, samesite="lax",
                       secure=auth.scheme(request.scope) == "https")
    expire_legacy(resp)


def source(scope) -> tuple:
    """(src, is_direct_local) for the rate limiter (§2.15)."""
    dl = auth.direct_local(scope)
    return (DIRECT_LOCAL if dl else auth.client_ip(scope)), dl


def rate_limited(retry: float) -> JSONResponse:
    s = max(1, int(retry + 0.999))
    return JSONResponse({"ok": False, "error": "rate_limited", "retry_after": s,
                         "message": "Too many attempts. Try again later."},
                        status_code=429, headers={**NO_STORE, "Retry-After": str(s)})


def _record_failure(user: Optional[str], src: str, ip: str, **kw) -> None:
    tripped = limiter.fail(user, src, **kw)
    if tripped:
        audit.log("lockout_tripped", user=user, until=limiter.locked_until(user))


_SPRITES: dict = {}


def sprite(name: str) -> str:
    """The inline Lucide sprite `frontend/vendor/lucide/<name>` (sprite.svg for the app, sprite-auth.svg
    for the sign-in pages; built by tools/build_icons.py), read on first use and cached (§4.4). Pages
    carry their icons inline, so they never need /static (gated) or the network. A missing file only
    costs the icons, never the page."""
    s = _SPRITES.get(name)
    if s is None:
        try:
            s = (FRONTEND / "vendor" / "lucide" / name).read_text(encoding="utf-8")
        except OSError:
            console(f"WARNING: icon sprite frontend/vendor/lucide/{name} is missing - run tools/build_icons.py")
            s = ""
        _SPRITES[name] = s
    return s


def _page(name: str) -> HTMLResponse:
    html = (FRONTEND / name).read_text(encoding="utf-8")
    html = html.replace("<!--TR_AUTH_ICONS-->", sprite("sprite-auth.svg"), 1)
    return HTMLResponse(html, headers=NO_STORE)


# -- pages --------------------------------------------------------------------------------------
@requires(public=True)
async def login_page(request):
    p = getattr(request.state, "principal", None)
    if p is not None:
        if p.restricted:
            return RedirectResponse("/change-password", status_code=303, headers=NO_STORE)
        nxt = parse_qs(request.url.query).get("next", ["/"])[0]
        return RedirectResponse(validated_next(nxt), status_code=303, headers=NO_STORE)
    return _page("login.html")


@requires("viewer", restricted_ok=True)
async def change_password_page(request):
    return _page("change-password.html")


# -- API ----------------------------------------------------------------------------------------
@requires(public=True)
async def api_auth_status(request):
    p = getattr(request.state, "principal", None)
    if p is not None:
        return JSONResponse({"authed": True, "user": p.user, "role": p.role, "must_change": p.restricted,
                             "default_pw": p.default_pw, "migrated_remote": p.migrated_remote,
                             "callsign": p.user if accounts.is_callsign(p.user) else ""},
                            headers=NO_STORE)
    kind = None
    if auth.direct_local(request.scope):
        a = accounts.get(accounts.ADMIN)
        if a is not None:
            kind = "default" if a.default_pw else ("migrated" if a.migrated_v1 else None)
    return JSONResponse({"authed": False, "setup": {"kind": kind},
                         "local_reason": auth.local_reason(request.scope),
                         "port": auth.bound_port(request.scope)}, headers=NO_STORE)


@requires(public=True)
async def api_login(request):
    body = await read_json(request)
    if not isinstance(body, dict):
        return body
    raw_user, pw, setup = body.get("username"), body.get("password"), body.get("setup")
    user = accounts.canonical(raw_user)
    pw = pw if isinstance(pw, str) else ""
    scope = request.scope
    src, dl = source(scope)
    ip = auth.client_ip(scope)

    wait = limiter.check(user, src, direct_local=dl)            # BEFORE verifying (§2.15)
    if wait > 0:
        audit.log("rate_limited", key=src, reason="login", user=user, src=src)
        return rate_limited(wait)

    u = accounts.get(user) if user else None
    ok, rehash = await verify_async(u.hash if u else None, pw)
    if not (u and ok):
        _record_failure(user, src, ip)
        audit.log("login_fail", key=src, src=src, ip=ip, users=[user] if user else [])
        return err(401, "invalid_credentials", "Invalid username or password.")

    if u.default_pw:
        if not dl:                                              # F1: indistinguishable from a wrong password
            _record_failure(user, src, ip)
            audit.log("login_default_remote", user=user, src=src, ip=ip)
            return err(401, "invalid_credentials", "Invalid username or password.")
        if not accounts.setup_matches(setup):
            limiter.fail(user, src, k1=False, k3=False)          # K2 only: the code can't be brute-forced
            audit.log("login_fail", key=src, src=src, ip=ip, users=[user], reason="setup_code")
            return err(403, "setup_code_required",
                       "Enter the setup code shown in the TeleRig window on this PC.")

    limiter.success(user, src)
    token, exp = accounts.make_token(u.name, u.gen)
    p = auth.principal_for(u, token, exp, accounts.token_fp(token), dl)
    nxt = "/change-password" if p.restricted else validated_next(body.get("next"))
    old_hash = u.hash

    async def after():                                          # best-effort; never fails the login
        new_hash = None
        if rehash:
            try:
                new_hash = await hash_async(pw)
            except Exception:
                new_hash = None
        try:
            await run_in_threadpool(accounts.record_login, u.name, old_hash=old_hash, new_hash=new_hash)
        except Exception as e:
            console(f"TeleRig: could not record the sign-in of {u.name}: {e!r}")
            audit.log("store_error", op="record_login", user=u.name, error=type(e).__name__)

    resp = JSONResponse({"ok": True, "must_change": p.restricted, "next": nxt}, headers=NO_STORE,
                        background=BackgroundTask(after))
    set_session_cookie(resp, request, token, exp)               # the cookie first (AR-53)
    if not p.restricted:
        auth.sudo_open(p)                                       # never for migrated-remote (F17)
    audit.log("login_ok", user=u.name, role=p.role, src=src, ip=ip, migrated_remote=p.migrated_remote)
    return resp


@requires("viewer", restricted_ok=True)
async def api_logout(request):
    p = request.state.principal
    try:
        # "listed", or "bumped" when the revocation list is full (only this user's gen moves)
        how = await run_in_threadpool(accounts.revoke, p.token_fp, p.exp, p.user, p.gen)
    except Exception as e:                                      # the cookie is cleared regardless
        how = "failed"
        console(f"TeleRig: could not record the sign-out of {p.user}: {e!r}")
        audit.log("logout_revoke_failed", user=p.user, error=type(e).__name__)
    kick_fp(p.token_fp, 4401, "signed_out")
    auth.sudo_drop(p.token_fp)
    resp = JSONResponse({"ok": True}, headers=NO_STORE)
    clear_session_cookie(resp, request)
    audit.log("logout", user=p.user, ip=auth.client_ip(request.scope), revocation=how)
    return resp


@requires("viewer")
async def api_me(request):
    p = request.state.principal
    return JSONResponse({"user": p.user, "role": p.role, "perms": auth.perms_for(p.role),
                         "migrated_remote": p.migrated_remote,
                         "callsign": p.user if accounts.is_callsign(p.user) else ""}, headers=NO_STORE)


MIGRATED_LOCAL_ONLY = ("Change the shared admin password on the host PC itself, or run "
                       "run.bat --reset-admin (python3 run.py --reset-admin elsewhere).")


def keep_admin_tests() -> bool:
    """The test harness's older tests sign in as `admin` and keep that name through the first-run
    password change (TELERIG_TEST_KEEP_ADMIN=1, counted only with TELERIG_SIM_ONLY=1). Everywhere else
    that change needs the station's callsign, which becomes the account's name."""
    return auth._env_on("TELERIG_TEST_KEEP_ADMIN") and auth._env_on("TELERIG_SIM_ONLY")


@requires("viewer", restricted_ok=True)
async def api_me_password(request):
    p = request.state.principal
    if p.migrated_remote:                                       # F17
        return err(403, "migrated_local_only", MIGRATED_LOCAL_ONLY)
    body = await read_json(request)
    if not isinstance(body, dict):
        return body
    cur, new = body.get("current"), body.get("new")
    cur = cur if isinstance(cur, str) else ""
    call = body.get("callsign")
    if call is None and not accounts.is_callsign(p.user) and not keep_admin_tests():
        return err(400, "invalid", "Enter your callsign: it becomes your sign-in.", field="callsign")
    if call is not None:
        call = accounts.canonical(call) if isinstance(call, str) else None
        if not accounts.is_callsign(call):
            return err(400, "invalid", accounts.CALL_MSG, field="callsign")
    prob = accounts.password_problem(new, user=call or p.user, current=cur)
    if prob:
        return err(400, "invalid", prob, field="new")
    src, dl = source(request.scope)
    wait = limiter.check(p.user, src, direct_local=dl)
    if wait > 0:
        return rate_limited(wait)
    u = accounts.get(p.user)
    ok, _ = await verify_async(u.hash if u else None, cur)
    if not (u and ok):
        _record_failure(p.user, src, auth.client_ip(request.scope))
        audit.log("login_fail", key=src, src=src, users=[p.user], reason="password_change")
        return err(401, "invalid_credentials", "The current password is wrong.", field="current")
    try:
        new_hash = await hash_async(new)
        if call is not None and call != p.user:
            u2 = await run_in_threadpool(_rename, p.user, call, new_hash)
        else:
            u2 = await run_in_threadpool(_store_password, p.user, new_hash)
    except accounts.AccountError as e:
        return err(404 if e.code == "not_found" else 400, e.code, e.message, field=e.field)
    except StoreBusy:
        return err(503, "store_busy", "The account store is busy; try again.")
    except StoreError:
        return err(500, "store_error", "The account store could not be written; nothing changed.")
    limiter.success(p.user, src)
    kick_user(p.user, 4401, "session_revoked")                  # the reload hook does it too
    token, exp = accounts.make_token(u2.name, u2.gen)
    p2 = auth.principal_for(u2, token, exp, accounts.token_fp(token), dl)
    auth.sudo_drop(p.token_fp)
    auth.sudo_open(p2)
    resp = JSONResponse({"ok": True, "next": "/"}, headers=NO_STORE)
    set_session_cookie(resp, request, token, exp)
    if u2.name != p.user:
        audit.log("renamed", user=u2.name, old=p.user, by=p.user, ip=auth.client_ip(request.scope))
    audit.log("pw_changed", user=u2.name, by=u2.name, ip=auth.client_ip(request.scope))
    return resp


def _rename(old: str, new: str, new_hash: Optional[str] = None):
    """The account takes its callsign as its name: its files first (user_files), then the record; the files
    go back when the record can't move."""
    why = user_files.check(old, new)
    if why:
        raise accounts.AccountError("exists", "Files for that callsign are already on this PC: " + why, "callsign")
    if accounts.get(new) is not None and new != old:
        raise accounts.AccountError("exists", "That callsign already has an account.", "callsign")
    moved = user_files.move(old, new)
    try:
        return accounts.rename_user(old, new, new_hash=new_hash)
    except Exception:
        user_files.back(old, new, moved)
        raise


@requires("viewer")
async def api_me_callsign(request):
    """POST {callsign, password} -> {ok, user}: the account's name (its sign-in, the station's call on the
    air) becomes `callsign`. Needs the password; every other session of the account ends (a new cookie
    here). The account's layout, memories and logbook move with it."""
    p = request.state.principal
    if p.migrated_remote:                                       # F17
        return err(403, "migrated_local_only", MIGRATED_LOCAL_ONLY)
    body = await read_json(request)
    if not isinstance(body, dict):
        return body
    call, pw = body.get("callsign"), body.get("password")
    call = accounts.canonical(call) if isinstance(call, str) else None
    pw = pw if isinstance(pw, str) else ""
    if not accounts.is_callsign(call):
        return err(400, "invalid", accounts.CALL_MSG, field="callsign")
    src, dl = source(request.scope)
    wait = limiter.check(p.user, src, direct_local=dl)
    if wait > 0:
        return rate_limited(wait)
    u = accounts.get(p.user)
    ok, _ = await verify_async(u.hash if u else None, pw)
    if not (u and ok):
        _record_failure(p.user, src, auth.client_ip(request.scope))
        audit.log("login_fail", key=src, src=src, users=[p.user], reason="callsign_change")
        return err(401, "invalid_credentials", "The password is wrong.", field="password")
    limiter.success(p.user, src)
    if call == p.user:
        return JSONResponse({"ok": True, "user": p.user}, headers=NO_STORE)
    try:
        u2 = await run_in_threadpool(_rename, p.user, call)
    except accounts.AccountError as e:
        return err(404 if e.code == "not_found" else 409 if e.code == "exists" else 400, e.code, e.message,
                   field=e.field)
    except StoreBusy:
        return err(503, "store_busy", "The account store is busy; try again.")
    except (StoreError, OSError):
        return err(500, "store_error", "The account could not be renamed; nothing changed.")
    kick_user(p.user, 4401, "session_revoked")
    token, exp = accounts.make_token(u2.name, u2.gen)
    p2 = auth.principal_for(u2, token, exp, accounts.token_fp(token), dl)
    auth.sudo_drop(p.token_fp)
    auth.sudo_open(p2)
    resp = JSONResponse({"ok": True, "user": u2.name}, headers=NO_STORE)
    set_session_cookie(resp, request, token, exp)
    audit.log("renamed", user=u2.name, old=p.user, by=p.user, ip=auth.client_ip(request.scope))
    return resp


def _store_password(name: str, new_hash: str):
    """set_password with a precomputed hash (scrypt already ran under the semaphore)."""
    c = accounts.canonical(name)

    def fn(d):
        u = d["users"].get(c)
        if u is None:
            raise accounts.AccountError("not_found", "No such user.")
        u.update(hash=new_hash, must_change=False, default_pw=False, migrated_v1=False,
                 gen=accounts._next_gen(d), pw_changed=accounts.now_iso())
        accounts._clear_setup_if_unused(d)
    accounts.store().mutate(fn)
    return accounts.get(c)


LAYOUT_PUT_KEYS = frozenset({"device", "data", "scope_split", "base_rev"})


@requires("viewer")
async def api_me_layout_get(request):
    """{layout|null, rev, layout_error} for the caller's own layout (§3.14)."""
    p = request.state.principal
    lay, bad = await run_in_threadpool(layout_store.get, p.user)
    return JSONResponse({"layout": lay, "rev": (lay or {}).get("rev", 0), "layout_error": bad}, headers=NO_STORE)


@requires("viewer")
async def api_me_layout_put(request):
    """PUT {device, data, scope_split?, base_rev?} -> {ok, rev, layout, scope_split}: the caller's own
    layout for ONE device. Shape and type errors -> 400 {error:"invalid", field} (the client never
    retries a 400); numbers are clamped and the stored layout is echoed (I22). Only this device's
    split fraction is merged (AR-54). Body > 16 KB -> 413. Last write wins per device."""
    p = request.state.principal
    body = await read_json(request, max_bytes=layout_store.BODY_MAX)
    if not isinstance(body, dict):
        return body
    for k in body:
        if k not in LAYOUT_PUT_KEYS:
            return err(400, "invalid", f"Unknown field {str(k)[:32]!r}.", field=str(k)[:32])
    base = body.get("base_rev")
    if base is not None and (type(base) is not int or base < 0):
        return err(400, "invalid", "base_rev must be a whole number.", field="base_rev")
    try:
        lay = layout_store.validate(body.get("device"), body.get("data"))
        ss = body.get("scope_split")
        split = None if ss is None else layout_store.clamp_split(ss)
    except layout_store.LayoutInvalid as e:
        return err(400, "invalid", e.message, field=e.field)
    res, fail = await _layout_write(layout_store.put, p.user, body["device"], lay, split)
    if fail is not None:
        return fail
    return JSONResponse({"ok": True, **res}, headers=NO_STORE)


async def _layout_write(fn, *a):
    """A layout file write in the threadpool -> (result, None) or (None, 503/500). A layout file is
    the user's own cosmetic data: its errors never lock the server (only auth.json/config.json do)."""
    try:
        return await run_in_threadpool(fn, *a), None
    except StoreBusy:
        return None, err(503, "store_busy", "The layout file is busy; try again.")
    except (StoreError, OSError, ValueError) as e:
        console(f"TeleRig: layout write failed: {e!r}")
        return None, err(500, "store_error", "The layout could not be saved.")


@requires("viewer")
async def api_me_layout_delete(request):
    """DELETE ?device=desktop|phone -> {ok, rev}: back to the defaults for that device (both when
    no device is given)."""
    p = request.state.principal
    dev = request.query_params.get("device") or None
    if dev is not None and dev not in layout_store.DEVICES:
        return err(400, "invalid", "device is desktop or phone.", field="device")
    rev, fail = await _layout_write(layout_store.reset, p.user, dev)
    if fail is not None:
        return fail
    return JSONResponse({"ok": True, "rev": rev}, headers=NO_STORE)


MEMORY_POST_KEYS = frozenset({"radio", "item"})


@requires("operator")
async def api_me_memories_get(request):
    """{rev, radios, seeded, max, memories_error}: the caller's own memories (backend/memory_store.py), a
    list per radio in id order; seeded names the radios that have had their presets. Operators and
    admins: a viewer cannot tune, so has no memories."""
    p = request.state.principal
    data, bad = await run_in_threadpool(memory_store.get, p.user)
    return JSONResponse({"rev": data["rev"], "radios": data["radios"], "seeded": data["seeded"],
                         "max": memory_store.MAX_PER_RADIO, "memories_error": bad}, headers=NO_STORE)


@requires("operator")
async def api_me_memories_presets(request):
    """POST {radio} -> {ok, rev, items, added}: that radio's presets (popular SSB frequencies,
    memory_store.PRESETS) added to the caller's memories, once per radio: a radio that had them already
    gets nothing more, so a preset deleted never comes back. `items` is the radio's whole list. An
    unknown radio or any other field -> 400 {error:"invalid", field}."""
    p = request.state.principal
    body = await read_json(request, max_bytes=memory_store.BODY_MAX)
    if not isinstance(body, dict):
        return body
    for k in body:
        if k != "radio":
            key = memory_store.key_name(k)
            return err(400, "invalid", f"Unknown field {key!r}.", field=key)
    res, fail = await _memory_write(memory_store.seed, p.user, body.get("radio"))
    if fail is not None:
        return fail
    return JSONResponse({"ok": True, **res}, headers=NO_STORE)


@requires("operator")
async def api_me_memories_post(request):
    """POST {radio, item: {hz, mode, name, data?, filter?, narrow?, width?, shift?, offset?, tone?,
    ctcss?, dcs?}} -> {ok, rev, id, items}: one more memory for that radio (its repeater settings only
    where the radio can set them, memory_store.py); `items` is the radio's whole list afterwards. Every
    shape, type and range error -> 400 {error:"invalid", field} (nothing is clamped); a radio that
    already holds memory_store.MAX_PER_RADIO -> 409 {error:"full"}. Body > 2 KB -> 413."""
    p = request.state.principal
    body = await read_json(request, max_bytes=memory_store.BODY_MAX)
    if not isinstance(body, dict):
        return body
    for k in body:
        if k not in MEMORY_POST_KEYS:
            key = memory_store.key_name(k)
            return err(400, "invalid", f"Unknown field {key!r}.", field=key)
    res, fail = await _memory_write(memory_store.add, p.user, body.get("radio"), body.get("item"))
    if fail is not None:
        return fail
    return JSONResponse({"ok": True, **res}, headers=NO_STORE)


async def _memory_write(fn, *a):
    """A memories file write in the threadpool -> (result, None) or (None, 400/409/503/500). The
    store validates before it touches the file. Like a layout, the file is the user's own data: its
    errors never lock the server."""
    try:
        return await run_in_threadpool(fn, *a), None
    except memory_store.MemoryInvalid as e:
        return None, err(400, "invalid", e.message, field=e.field)
    except memory_store.MemoryFull as e:
        return None, err(409, "full", e.message)
    except StoreBusy:
        return None, err(503, "store_busy", "The memories file is busy; try again.")
    except (StoreError, OSError, ValueError) as e:
        console(f"TeleRig: memories write failed: {e!r}")
        return None, err(500, "store_error", "The memories file could not be written; nothing changed.")


@requires("operator")
async def api_me_memories_delete(request):
    """DELETE ?radio=<radio id>&id=<n> -> {ok, rev, items}: forget that memory; `items` is the radio's
    list afterwards. An id that is not there is not an error: the same answer, the rev as it was,
    nothing written. A missing or non-numeric id, or an unknown radio -> 400 {error:"invalid", field}."""
    p = request.state.principal
    raw = request.query_params.get("id") or ""
    if not (raw.isascii() and raw.isdigit()) or len(raw) > 16:      # an id a browser holds exactly: 16 digits at most
        return err(400, "invalid", "id must be a whole number.", field="id")
    res, fail = await _memory_write(memory_store.delete, p.user, request.query_params.get("radio"), int(raw))
    if fail is not None:
        return fail
    return JSONResponse({"ok": True, **res}, headers=NO_STORE)


# -- the logbook (backend/log_store.py) ----------------------------------------------------------------
@requires("operator")
async def api_me_log_get(request):
    """{rev, total, found, qsos, max, log_error}: the caller's own logbook, the newest log_store.SERVE_MAX
    contacts, newest first; ?q=<words> only those that match every word, out of the whole log
    (log_store.search). Operators and admins (a viewer makes no contacts)."""
    p = request.state.principal
    text = request.query_params.get("q") or ""
    if len(text) > log_store.SEARCH_MAX:
        return err(400, "invalid", f"A search can be {log_store.SEARCH_MAX} characters at most.", field="q")
    data, bad = await run_in_threadpool(log_store.get, p.user, text)
    return JSONResponse({**data, "max": log_store.MAX_QSOS, "log_error": bad}, headers=NO_STORE)


@requires("operator")
async def api_me_log_post(request):
    """POST {qso: {call, on, hz, mode, ...}} -> {ok, rev, id, dup, qso}: one more contact (log_store.py);
    the same call, band and mode within 10 minutes answers the one already there (dup). Bad values ->
    400 {error:"invalid", field}; a full log -> 409 {error:"full"}; body > 4 KB -> 413."""
    p = request.state.principal
    body = await read_json(request, max_bytes=log_store.BODY_MAX)
    if not isinstance(body, dict):
        return body
    for k in body:
        if k != "qso":
            key = log_store.key_name(k)
            return err(400, "invalid", f"Unknown field {key!r}.", field=key)
    res, fail = await _log_write(log_store.add, p.user, body.get("qso"))
    if fail is not None:
        return fail
    return JSONResponse({"ok": True, **res}, headers=NO_STORE)


@requires("operator")
async def api_me_log_put(request):
    """PUT ?id=<n> {qso: {...}} -> {ok, rev, id, qso, twin, sent}: correct that contact (log_store.update:
    the whole contact is replaced, its id kept). Not there -> 404; bad values -> 400 {field}."""
    p = request.state.principal
    raw = request.query_params.get("id") or ""
    if not (raw.isascii() and raw.isdigit()) or len(raw) > 16:
        return err(400, "invalid", "id must be a whole number.", field="id")
    body = await read_json(request, max_bytes=log_store.BODY_MAX)
    if not isinstance(body, dict):
        return body
    for k in body:
        if k != "qso":
            key = log_store.key_name(k)
            return err(400, "invalid", f"Unknown field {key!r}.", field=key)
    res, fail = await _log_write(log_store.update, p.user, int(raw), body.get("qso"))
    if fail is not None:
        return fail
    if res is None:
        return err(404, "not_found", "That contact is no longer in the log.")
    return JSONResponse({"ok": True, **res}, headers=NO_STORE)


@requires("operator")
async def api_me_log_delete(request):
    """DELETE ?id=<n> -> {ok, rev, deleted}: forget that contact (an id that is not there: deleted false)."""
    p = request.state.principal
    raw = request.query_params.get("id") or ""
    if not (raw.isascii() and raw.isdigit()) or len(raw) > 16:
        return err(400, "invalid", "id must be a whole number.", field="id")
    res, fail = await _log_write(log_store.delete, p.user, int(raw))
    if fail is not None:
        return fail
    return JSONResponse({"ok": True, **res}, headers=NO_STORE)


@requires("operator")
async def api_me_log_adif(request):
    """GET -> the caller's logbook as an ADIF file (a download). ?for=
         all (the default)  every contact: telerig-log-<UTC>.adi
         qrz                for QRZ.com's logbook import; &new=1: only the contacts after the QRZ mark
                            (X-TeleRig-Upto names the newest id in the file, for POST /api/me/log/mark)
         pota               one park's upload, &park=US-1234 [&day=YYYYMMDD]: CALL@PARK-DAY.adi
    A contact without its own station call is written with the account's name (the station's callsign)."""
    import time as _time
    from . import __version__
    p = request.state.principal
    qp = request.query_params
    kind = qp.get("for") or "all"
    if kind not in ("all", "qrz", "pota"):
        return err(400, "invalid", "for is all, qrz or pota.", field="for")
    station = p.user if accounts.is_callsign(p.user) else ""
    qsos, _bad = await run_in_threadpool(log_store.all_qsos, p.user)
    stamp = _time.strftime("%Y%m%d-%H%M%SZ", _time.gmtime())
    hdr = dict(NO_STORE)
    if kind == "pota":
        try:
            text, name, n = log_store.pota_adif(qsos, qp.get("park") or "", qp.get("day") or "", __version__, station=station)
        except log_store.LogInvalid as e:
            return err(400, "invalid", e.message, field=e.field)
        if not n:
            return err(404, "not_found", "No contacts were logged from that park" + (" that day." if qp.get("day") else "."))
    elif kind == "qrz":
        if qp.get("new") == "1":
            mk = await run_in_threadpool(log_store.marks, p.user)
            qsos = [q for q in qsos if q["id"] > mk["qrz"]]
        if not qsos:
            return err(404, "not_found", "No contacts to send: every one went in an earlier QRZ file.")
        text = log_store.adif(qsos, __version__, station=station, title="TeleRig log for QRZ.com")
        name = "telerig-qrz-" + stamp + ".adi"
        hdr["X-TeleRig-Upto"] = str(max(q["id"] for q in qsos))
    else:
        text = log_store.adif(qsos, __version__, station=station)
        name = "telerig-log-" + stamp + ".adi"
    hdr["Content-Disposition"] = f'attachment; filename="{name}"'
    return PlainTextResponse(text, headers=hdr)


@requires("operator")
async def api_me_log_mark(request):
    """POST {qrz: <id>} -> {ok, rev, marks}: the QRZ export has sent every contact up to that id (the next
    "new contacts" file starts after it)."""
    p = request.state.principal
    body = await read_json(request, max_bytes=256)
    if not isinstance(body, dict):
        return body
    if list(body) != ["qrz"]:
        return err(400, "invalid", "Send {qrz: id}.", field="qrz")
    res, fail = await _log_write(log_store.set_mark, p.user, "qrz", body["qrz"])
    if fail is not None:
        return fail
    return JSONResponse({"ok": True, **res}, headers=NO_STORE)


async def _log_write(fn, *a):
    try:
        return await run_in_threadpool(fn, *a), None
    except log_store.LogInvalid as e:
        return None, err(400, "invalid", e.message, field=e.field)
    except log_store.LogFull as e:
        return None, err(409, "full", e.message)
    except StoreBusy:
        return None, err(503, "store_busy", "The logbook is busy; try again.")
    except (StoreError, OSError, ValueError) as e:
        console(f"TeleRig: logbook write failed: {e!r}")
        return None, err(500, "store_error", "The logbook could not be written; nothing changed.")


@requires("viewer")
async def api_me_signout_all(request):
    p = request.state.principal
    if p.migrated_remote:                                       # F17
        return err(403, "migrated_local_only", MIGRATED_LOCAL_ONLY)
    try:
        await run_in_threadpool(accounts.bump_gen, p.user)
    except StoreBusy:
        return err(503, "store_busy", "The account store is busy; try again.")
    except StoreError:
        return err(500, "store_error", "The account store could not be written; nothing changed.")
    kick_user(p.user, 4401, "session_revoked")
    auth.sudo_drop_user(p.user)
    resp = JSONResponse({"ok": True}, headers=NO_STORE)
    clear_session_cookie(resp, request)
    audit.log("signout_all", user=p.user, by=p.user)
    return resp
