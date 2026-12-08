"""TeleRig Phase 1 test harness: stdlib only, plus the `websockets` client the app already uses.

Run the tests with tests/run_phase1.py; this module only provides the building blocks.

Safety interlocks (do not weaken them):
  * Ports: free_port() / check_port() never hand out 8700 or 8722 (the user's real instances).
  * Server(): always runs run.py with --sim-only --no-autoconnect --no-browser on 127.0.0.1, with a
    scratch TELERIG_CONFIG, a scratch HOME/USERPROFILE and RADIO_WEBOP_CONFIG removed. It refuses a
    config that would resolve inside the real ~/.telerig or ~/.radio-webop (or the real home itself).
  * TX: every TX-capable WS send (ptt, cw_tx, tune_atu, rx_func vox, mic, binary audio) calls
    assert_sim() first, every time. GET /api/status must report sim_only:true and
    transport_kind=="sim"; otherwise Refusing is raised and the WHOLE run aborts with
    "REFUSING: non-simulator transport".

Importing this module does no file I/O and never imports the backend (I12): code that needs the
backend runs in a child process with scratch_env().
"""
from __future__ import annotations

import asyncio
import base64
import getpass
import http.client
import http.cookiejar
import json
import os
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

REPO = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent
FORBIDDEN_PORTS = frozenset({8700, 8722})          # the user's real TeleRig instances
REAL_CONFIG_DIRS = (".telerig", ".radio-webop")
TX_ACTIONS = frozenset({"ptt", "cw_tx", "tune_atu", "mic"})
DEFAULT_WAIT = 15.0                                # seconds to wait for /login after spawning


class Refusing(BaseException):
    """A safety interlock tripped. BaseException on purpose: no test's `except Exception` can
    swallow it, and the runner aborts the whole run when it escapes a test."""


class HarnessError(Exception):
    """The harness could not do what was asked (server did not start, bad arguments, ...)."""


class TestFailure(AssertionError):
    """A check failed (raised by check()/eq(); works under python -O, unlike assert)."""


def check(cond: Any, msg: str = "check failed") -> None:
    if not cond:
        raise TestFailure(msg)


def eq(got: Any, want: Any, msg: str = "") -> None:
    if got != want:
        raise TestFailure(f"{msg + ': ' if msg else ''}got {got!r}, want {want!r}")


# -- test registry (used by run_phase1.py) --------------------------------------------------
KNOWN_GROUPS = ("unit", "smoke", "store", "auth", "ws", "tx", "admin", "layout", "bridge")
REGISTRY: list = []                                # [(group, name, fn)]


def test(group: str, name: Optional[str] = None) -> Callable:
    """Decorator: register fn(ctx) as a test in `group`."""
    if group not in KNOWN_GROUPS:
        raise HarnessError(f"unknown test group {group!r}; known: {', '.join(KNOWN_GROUPS)}")

    def deco(fn: Callable) -> Callable:
        REGISTRY.append((group, name or fn.__name__, fn))
        return fn
    return deco


# -- ports --------------------------------------------------------------------------------
def check_port(port: Any) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise Refusing(f"REFUSING: invalid port {port!r}")
    if port in FORBIDDEN_PORTS:
        raise Refusing(f"REFUSING: port {port} belongs to a real TeleRig instance (8700/8722 are never used by tests)")
    return port


def free_port() -> int:
    """A free loopback TCP port, never 8700 or 8722."""
    for _ in range(50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        if port not in FORBIDDEN_PORTS:
            return check_port(port)
    raise HarnessError("could not find a free port")


# -- the real home and its config folders (captured at import, before any test touches env) --
def _norm(p: Any) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(os.fspath(p))))


def _real_homes() -> tuple:
    cands = []
    for get in (lambda: str(Path.home()), lambda: os.path.expanduser("~"),
                lambda: os.environ.get("USERPROFILE"), lambda: os.environ.get("HOME"),
                lambda: (os.environ.get("HOMEDRIVE") or "") + (os.environ.get("HOMEPATH") or "")):
        try:
            v = get()
        except Exception:
            v = None
        if v:
            cands.append(v)
    if sys.platform == "win32":
        try:
            cands.append(os.path.join((os.environ.get("SystemDrive") or "C:") + os.sep, "Users", getpass.getuser()))
        except Exception:
            pass
    else:
        try:
            import pwd
            cands.append(pwd.getpwuid(os.getuid()).pw_dir)
        except Exception:
            pass
    out = []
    for c in cands:
        try:
            n = _norm(c)
        except Exception:
            continue
        if n not in out and os.path.isabs(n) and os.path.dirname(n) != n:   # never a bare drive/root
            out.append(n)
    return tuple(out)


REAL_HOMES = _real_homes()


def _inside(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def check_config_path(config_path: Any, *, homes: Optional[tuple] = None) -> Path:
    """Refuse a TELERIG_CONFIG that resolves inside a real ~/.telerig or ~/.radio-webop, or whose
    folder is the real home itself. Returns the normalised absolute path. Never creates anything."""
    cfg = _norm(config_path)
    for home in (REAL_HOMES if homes is None else tuple(_norm(h) for h in homes)):
        for sub in REAL_CONFIG_DIRS:
            if _inside(cfg, _norm(os.path.join(home, sub))):
                raise Refusing(f"REFUSING: config {cfg} is inside the real {os.path.join(home, sub)}")
        if _norm(os.path.dirname(cfg)) == home:
            raise Refusing(f"REFUSING: config {cfg} would live directly in the real home {home}")
    return Path(cfg)


def check_scratch_home(home: Any, *, homes: Optional[tuple] = None) -> Path:
    """The child's HOME/USERPROFILE must not be (or sit inside the config folders of) a real home."""
    h = _norm(home)
    for real in (REAL_HOMES if homes is None else tuple(_norm(x) for x in homes)):
        if h == real:
            raise Refusing(f"REFUSING: scratch HOME {h} is the real home")
        for sub in REAL_CONFIG_DIRS:
            if _inside(h, _norm(os.path.join(real, sub))):
                raise Refusing(f"REFUSING: scratch HOME {h} is inside the real {os.path.join(real, sub)}")
    return Path(h)


_STRIP_ENV = ("RADIO_WEBOP_CONFIG", "TELERIG_CONFIG", "TELERIG_SIM_ONLY", "TELERIG_NO_AUTOCONNECT", "TELERIG_TEST_USERS", "TELERIG_TEST_KEEP_ADMIN",
              "TELERIG_SSL_CERT", "TELERIG_SSL_KEY", "RADIO_WEBOP_SSL_CERT", "RADIO_WEBOP_SSL_KEY")


def scratch_env(tmp: Any, *, sim_only: bool = True, no_autoconnect: bool = True,
                config_env: bool = True) -> dict:
    """Environment for any child that may import the backend: TELERIG_CONFIG=<tmp>/config.json,
    HOME/USERPROFILE=<tmp>/home, RADIO_WEBOP_CONFIG and TLS variables removed. Validates before
    creating anything; creates only <tmp>/home. config_env=False leaves TELERIG_CONFIG out too, so
    the child resolves ~/.telerig under the SCRATCH home (for the lazy-config-folder tests)."""
    tmp = Path(tmp)
    cfg = check_config_path(tmp / "config.json")
    home = check_scratch_home(tmp / "home")
    home.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_ENV}
    if config_env:
        env["TELERIG_CONFIG"] = str(cfg)
    env["HOME"] = env["USERPROFILE"] = str(home)
    for k in ("HOMEDRIVE", "HOMEPATH"):              # Windows fallbacks for expanduser: never the real home
        env.pop(k, None)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    if sim_only:
        env["TELERIG_SIM_ONLY"] = "1"
        env["TELERIG_TEST_USERS"] = "1"          # the extra accounts the tests make (admin_api.multi_user_tests)
        env["TELERIG_TEST_KEEP_ADMIN"] = "1"     # `admin` keeps its name at the first password change (keep_admin_tests)
    if no_autoconnect:
        env["TELERIG_NO_AUTOCONNECT"] = "1"
    return env


def run_child(args: list, tmp: Any, *, input: Optional[str] = None, timeout: float = 60.0,
              sim_only: bool = True, no_autoconnect: bool = True,
              config_env: bool = True) -> subprocess.CompletedProcess:
    """Run [sys.executable, *args] from the repo root with scratch_env(tmp) (e.g. run.py CLI
    calls, `-m backend.x_test`, `-c <code>`). Never starts a server: use Server for that."""
    env = scratch_env(tmp, sim_only=sim_only, no_autoconnect=no_autoconnect, config_env=config_env)
    return subprocess.run([sys.executable, *[str(a) for a in args]], cwd=str(REPO), env=env,
                          input=input, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout)


# -- HTTP ---------------------------------------------------------------------------------
class Resp:
    def __init__(self, status: int, headers: list, body: bytes):
        self.status = status
        self.header_list = [(k.lower(), v) for k, v in headers]
        self.headers = {}
        for k, v in self.header_list:
            self.headers.setdefault(k, v)
        self.body = body

    def header_all(self, name: str) -> list:
        n = name.lower()
        return [v for k, v in self.header_list if k == n]

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def json(self) -> Any:
        try:
            return json.loads(self.body.decode("utf-8"))
        except Exception:
            return None

    def __repr__(self) -> str:
        return f"<Resp {self.status} {self.text[:160]!r}>"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):           # surface 3xx to the test instead of following
        return None


_DEFAULT = object()
_EMPTY = object()


class Client:
    """One browser-like session: its own cookie jar, no system proxy, Origin on every request,
    JSON bodies on non-GET. Redirects are returned, not followed."""

    def __init__(self, port: int, *, host: str = "127.0.0.1", origin: Any = _DEFAULT):
        self.port = check_port(port)
        self.host = host
        self.base = f"http://{host}:{port}"
        self.origin = f"http://{host}:{port}" if origin is _DEFAULT else origin
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                                  urllib.request.HTTPCookieProcessor(self.jar),
                                                  _NoRedirect())

    def request(self, method: str, path: str, body: Any = _EMPTY, *, headers: Optional[dict] = None,
                origin: Any = _DEFAULT, timeout: float = 10.0) -> Resp:
        method = method.upper()
        h = {}
        o = self.origin if origin is _DEFAULT else origin
        if o is not None:
            h["Origin"] = o
        data = None
        if method not in ("GET", "HEAD"):
            if body is _EMPTY:
                body = {}
            if body is not None:
                data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
                h["Content-Type"] = "application/json"
        h.update(headers or {})
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={k: v for k, v in h.items() if v is not None})
        try:
            with self.opener.open(req, timeout=timeout) as r:
                return Resp(r.status, list(r.headers.items()), r.read())
        except urllib.error.HTTPError as e:
            try:
                payload = e.read()
            except Exception:
                payload = b""
            return Resp(e.code, list(e.headers.items()) if e.headers else [], payload)

    def get(self, path: str, **kw) -> Resp:
        return self.request("GET", path, **kw)

    def post(self, path: str, body: Any = _EMPTY, **kw) -> Resp:
        return self.request("POST", path, body, **kw)

    def put(self, path: str, body: Any = _EMPTY, **kw) -> Resp:
        return self.request("PUT", path, body, **kw)

    def patch(self, path: str, body: Any = _EMPTY, **kw) -> Resp:
        return self.request("PATCH", path, body, **kw)

    def delete(self, path: str, body: Any = None, **kw) -> Resp:
        return self.request("DELETE", path, body, **kw)

    def cookie_header(self) -> str:
        return "; ".join(f"{c.name}={c.value}" for c in self.jar)

    def raw(self, method: str, path: str, *, body: Any = None, headers: Optional[dict] = None,
            cookies: bool = True, connect_host: str = "127.0.0.1", timeout: float = 10.0) -> Resp:
        """Exact request via http.client: Host defaults to <host>:<port> (override it in
        `headers`); no Origin unless given; response headers kept as a list (duplicates kept)."""
        h = {"Host": f"{self.host}:{self.port}"}
        if cookies and self.jar:
            h["Cookie"] = self.cookie_header()
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
            h["Content-Type"] = "application/json"
        for k, v in (headers or {}).items():
            for existing in [x for x in h if x.lower() == k.lower()]:
                del h[existing]
            if v is not None:
                h[k] = v
        if data is not None and not any(k.lower() == "content-length" for k in h):
            h["Content-Length"] = str(len(data))
        conn = http.client.HTTPConnection(connect_host, self.port, timeout=timeout)
        try:
            conn.putrequest(method.upper(), path, skip_host=True, skip_accept_encoding=True)
            for k, v in h.items():
                conn.putheader(k, v)
            conn.endheaders(data)
            r = conn.getresponse()
            return Resp(r.status, r.getheaders(), r.read())
        finally:
            conn.close()

    def ws(self, path: str = "/ws", *, origin: Any = _DEFAULT, cookies: bool = True,
           headers: Optional[dict] = None, open_timeout: float = 5.0,
           host_header: Optional[str] = None) -> "WS":
        """websockets.sync.client.connect with this client's Origin and cookies. A handshake the
        server refuses with an HTTP status raises WSRejected(status). host_header sends that Host
        value (e.g. "[::1]:P") while the TCP connection still goes to 127.0.0.1:<port>."""
        hdrs = dict(headers or {})
        if cookies and self.jar:
            hdrs["Cookie"] = self.cookie_header()
        o = self.origin if origin is _DEFAULT else origin
        sock = None
        authority = f"{self.host}:{self.port}"
        if host_header is not None:
            authority = host_header
            sock = socket.create_connection(("127.0.0.1", self.port), timeout=open_timeout)
        conn = ws_connect(f"ws://{authority}{path}", origin=o, headers=hdrs,
                          open_timeout=open_timeout, sock=sock)
        return WS(conn, self)


# -- WebSocket ----------------------------------------------------------------------------
class WSRejected(Exception):
    def __init__(self, status: int):
        super().__init__(f"WebSocket handshake rejected with HTTP {status}")
        self.status = status


class WSClosed(Exception):
    def __init__(self, code: Optional[int], reason: str):
        super().__init__(f"WebSocket closed {code} {reason!r}")
        self.code, self.reason = code, reason


def close_info(exc: BaseException) -> tuple:
    """(code, reason) of the close frame the SERVER sent. Pinned accessor for websockets 16:
    ConnectionClosed.rcvd.code / .rcvd.reason (the .code property is deprecated). No close frame
    received -> (1006, "") like the old property."""
    rcvd = getattr(exc, "rcvd", None)
    if rcvd is None:
        return 1006, ""
    return rcvd.code, rcvd.reason


def ws_connect(uri: str, *, origin: Optional[str], headers: Optional[dict] = None,
               open_timeout: float = 5.0, sock: Optional[socket.socket] = None):
    """sock: an already-connected socket (it overrides the URI's host/port; the URI still sets
    the Host header)."""
    from websockets.exceptions import InvalidStatus
    from websockets.sync.client import connect
    kw = {"sock": sock} if sock is not None else {"proxy": None}
    try:
        # close_timeout bounds close() when this test client has stopped reading (its queue full of
        # scope frames): the closing handshake then waits for the server's reply.
        return connect(uri, origin=origin, additional_headers=headers or None,
                       open_timeout=open_timeout, close_timeout=2, **kw)
    except InvalidStatus as e:
        if sock is not None:
            sock.close()
        raise WSRejected(e.response.status_code) from None


def is_tx_command(obj: Any) -> bool:
    """True for anything that can key the transmitter or feed it audio: ptt, cw_tx, tune_atu,
    mic and rx_func vox (any rx_func whose name is not a plain string counts too: fail closed)."""
    if not isinstance(obj, dict):
        return False
    a = obj.get("action")
    if not isinstance(a, str):
        return False
    a = a.strip().lower()
    if a in TX_ACTIONS:
        return True
    if a == "rx_func":
        n = obj.get("name")
        return not isinstance(n, str) or n.strip().lower() == "vox"
    return False


def assert_sim(client: Any) -> dict:
    """Interlock: run before EVERY TX command. GET /api/status must report sim_only:true and
    transport_kind=="sim", else Refusing (the whole run aborts)."""
    msg = "REFUSING: non-simulator transport"
    if client is None:
        raise Refusing(msg + " (no client to ask /api/status)")
    check_port(getattr(client, "port", None))
    try:
        r = client.get("/api/status")
    except Exception as e:
        raise Refusing(f"{msg} (/api/status failed: {e})") from None
    j = r.json() if getattr(r, "status", None) == 200 else None
    if not isinstance(j, dict):
        raise Refusing(f"{msg} (/api/status -> HTTP {getattr(r, 'status', '?')})")
    if j.get("sim_only") is not True or j.get("transport_kind") != "sim":
        raise Refusing(f"{msg} (sim_only={j.get('sim_only')!r}, transport_kind={j.get('transport_kind')!r})")
    return j


class WS:
    """A test WebSocket. TX-capable sends always pass through assert_sim(client) first."""

    def __init__(self, conn: Any, client: Any):
        self._c = conn
        self.client = client
        self.close_code: Optional[int] = None
        self.close_reason = ""

    def _guard(self, obj: Any) -> None:
        if is_tx_command(obj):
            assert_sim(self.client)

    def send(self, obj: dict) -> None:
        text = json.dumps(obj)
        self._guard(json.loads(text))              # exactly what the server will parse
        self._c.send(text)

    def send_text(self, text: str) -> None:
        try:
            obj = json.loads(text)
        except Exception:
            obj = None
        self._guard(obj)
        self._c.send(text)

    def send_bytes(self, data: bytes) -> None:
        assert_sim(self.client)                    # binary frames are mic audio -> the TX path
        self._c.send(bytes(data))

    def send_repeated(self, obj: dict, count: int, *, check_every: int = 250,
                      keep_going: Optional[Callable[[], bool]] = None, rate: Optional[float] = None) -> int:
        """Send the same frame `count` times (a burst that the server is expected to refuse, T67).

        A TX-capable frame runs assert_sim(client) before the FIRST send and again before every
        `check_every`-th send (1..500), instead of before each one, so a long burst is not paced
        by thousands of status requests. Because that is a weaker interlock than send(), a TX
        burst must also pass keep_going: it is asked before EVERY send, and False stops the burst
        at once with a TestFailure (e.g. "the expected owner still holds TX", so claims that are
        meant to be refused can never key). `rate` (frames/s) spreads the burst over time on a
        fixed schedule. Returns the number sent."""
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            raise HarnessError(f"send_repeated: bad count {count!r}")
        if not isinstance(check_every, int) or isinstance(check_every, bool) or not 1 <= check_every <= 500:
            raise HarnessError(f"send_repeated: check_every must be 1..500, got {check_every!r}")
        if rate is not None and (isinstance(rate, bool) or not isinstance(rate, (int, float)) or not rate > 0):
            raise HarnessError(f"send_repeated: rate must be > 0 frames/s, got {rate!r}")
        text = json.dumps(obj)
        tx = is_tx_command(json.loads(text))       # exactly what the server will parse
        if tx and keep_going is None:
            raise HarnessError("send_repeated: a TX-capable burst needs keep_going")
        t0 = time.monotonic()
        for i in range(count):
            if rate:
                wait = t0 + i / rate - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
            if keep_going is not None and not keep_going():
                raise TestFailure(f"send_repeated stopped after {i} of {count}: keep_going() is False")
            if tx and i % check_every == 0:
                assert_sim(self.client)
            self._c.send(text)
        return count

    def recv(self, timeout: float = 5.0) -> Any:
        from websockets.exceptions import ConnectionClosed
        try:
            return self._c.recv(timeout=timeout)
        except ConnectionClosed as e:
            self.close_code, self.close_reason = close_info(e)
            raise WSClosed(self.close_code, self.close_reason) from None

    def recv_json(self, timeout: float = 5.0, type: Optional[str] = None) -> dict:
        """Next text frame (optionally of the given "type"), skipping binary frames."""
        end = time.monotonic() + timeout
        while True:
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"no {type or 'text'} frame within {timeout}s")
            m = self.recv(timeout=left)
            if isinstance(m, str):
                obj = json.loads(m)
                if type is None or (isinstance(obj, dict) and obj.get("type") == type):
                    return obj

    def wait_for(self, pred: Callable[[dict], bool], timeout: float = 5.0, type: Optional[str] = None) -> dict:
        end = time.monotonic() + timeout
        while True:
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"condition not met within {timeout}s")
            obj = self.recv_json(timeout=left, type=type)
            if pred(obj):
                return obj

    def wait_closed(self, timeout: float = 5.0) -> tuple:
        """Drain until the server closes; returns (code, reason)."""
        end = time.monotonic() + timeout
        while True:
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"socket still open after {timeout}s")
            try:
                self.recv(timeout=left)
            except WSClosed as e:
                return e.code, e.reason

    def close(self) -> None:
        try:
            self._c.close()
        except Exception:
            pass

    def abort(self) -> None:
        """Drop the TCP connection with no closing handshake (a crashed tab / lost network)."""
        import socket as _socket
        s = getattr(self._c, "socket", None)
        try:
            if s is not None:
                try:
                    s.shutdown(_socket.SHUT_RDWR)
                except OSError:
                    pass
                s.close()
        except Exception:
            pass

    def __enter__(self) -> "WS":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class RawWS:
    """A hand-rolled WebSocket client on a plain socket that does NOT follow the close handshake.
    It never answers the server's close frame and never answers pings, so a test can keep sending
    into a socket the server is closing. Client frames are masked; no extensions are negotiated.
    TX-capable sends go through assert_sim(client) first, every time, exactly like WS."""

    def __init__(self, client: Any, path: str = "/ws", *, origin: Any = _DEFAULT, timeout: float = 5.0):
        self.client = client
        port = check_port(client.port)
        o = client.origin if origin is _DEFAULT else origin
        self._buf = b""
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        lines = [f"GET {path} HTTP/1.1", f"Host: {client.host}:{port}", "Upgrade: websocket",
                 "Connection: Upgrade", f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Version: 13"]
        if o is not None:
            lines.append(f"Origin: {o}")
        if client.jar:
            lines.append(f"Cookie: {client.cookie_header()}")
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        while b"\r\n\r\n" not in self._buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                self.sock.close()
                raise HarnessError("WebSocket handshake: connection closed")
            self._buf += chunk
        head, self._buf = self._buf.split(b"\r\n\r\n", 1)
        status = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status + b" ":
            self.sock.close()
            raise WSRejected(int(status.split()[1]) if len(status.split()) > 1 else 0)

    def _read(self, n: int, deadline: float) -> bytes:
        while len(self._buf) < n:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("no frame in time")
            self.sock.settimeout(left)
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                raise TimeoutError("no frame in time") from None
            if not chunk:
                raise EOFError("the server closed the TCP connection")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def recv_frame(self, timeout: float = 5.0) -> tuple:
        """(opcode, payload) of the next frame from the server (unmasked, unfragmented)."""
        deadline = time.monotonic() + timeout
        h = self._read(2, deadline)
        op, n = h[0] & 0x0F, h[1] & 0x7F
        if n == 126:
            n = struct.unpack(">H", self._read(2, deadline))[0]
        elif n == 127:
            n = struct.unpack(">Q", self._read(8, deadline))[0]
        if h[1] & 0x80:
            mask = self._read(4, deadline)
            data = self._read(n, deadline)
            return op, bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        return op, self._read(n, deadline)

    def recv_json(self, timeout: float = 5.0, type: Optional[str] = None) -> dict:
        end = time.monotonic() + timeout
        while True:
            op, data = self.recv_frame(timeout=max(0.01, end - time.monotonic()))
            if op == 8:
                raise WSClosed(*self._close_payload(data))
            if op == 1:
                obj = json.loads(data.decode("utf-8"))
                if type is None or (isinstance(obj, dict) and obj.get("type") == type):
                    return obj

    @staticmethod
    def _close_payload(data: bytes) -> tuple:
        if len(data) < 2:
            return 1005, ""
        return struct.unpack(">H", data[:2])[0], data[2:].decode("utf-8", "replace")

    def wait_close_frame(self, timeout: float = 5.0) -> tuple:
        """Read until the server's close frame; return (code, reason). It is NOT answered."""
        end = time.monotonic() + timeout
        while True:
            op, data = self.recv_frame(timeout=max(0.01, end - time.monotonic()))
            if op == 8:
                return self._close_payload(data)

    def _send_frame(self, op: int, payload: bytes) -> None:
        n = len(payload)
        if n < 126:
            hdr = bytes([0x80 | op, 0x80 | n])
        elif n < 65536:
            hdr = bytes([0x80 | op, 0x80 | 126]) + struct.pack(">H", n)
        else:
            hdr = bytes([0x80 | op, 0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        self.sock.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def send_text(self, text: str) -> None:
        try:
            obj = json.loads(text)
        except Exception:
            obj = None
        if is_tx_command(obj):
            assert_sim(self.client)
        self._send_frame(0x1, text.encode("utf-8"))

    def send(self, obj: dict) -> None:
        self.send_text(json.dumps(obj))

    def send_bytes(self, data: bytes) -> None:
        assert_sim(self.client)                    # binary frames are mic audio -> the TX path
        self._send_frame(0x2, bytes(data))

    def close(self) -> None:
        """Drop the TCP connection (no close frame)."""
        try:
            self.sock.close()
        except Exception:
            pass

    def __enter__(self) -> "RawWS":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


# -- the server under test ------------------------------------------------------------------
def interpreter() -> tuple:
    """(executable, extra env) that run THIS interpreter as ONE process.

    On Windows a venv's Scripts\\python.exe is a launcher stub: it starts the base interpreter as
    its CHILD (every server shows up as two python.exe processes) and Popen gets the stub. Then
    terminate() + wait() return as soon as the stub is gone, while the real server dies a few ms
    later, possibly in the middle of a store write: t27c unlinked auth.json right after stop() and
    got WinError 32 from that still-running child. So the server is started the way multiprocessing
    starts its workers in a venv (bpo-35797): the base interpreter itself, with __PYVENV_LAUNCHER__
    pointing at the venv's python.exe, which gives the same sys.executable, sys.prefix and
    site-packages (the interpreter consumes the variable; its own children never see it).
    Anywhere else (POSIX, no venv) sys.executable already is the interpreter."""
    base = getattr(sys, "_base_executable", None) or sys.executable
    if sys.platform == "win32" and os.path.normcase(base) != os.path.normcase(sys.executable):
        return base, {"__PYVENV_LAUNCHER__": sys.executable}
    return sys.executable, {}


class Server:
    """run.py on 127.0.0.1:<free port> with --sim-only --no-autoconnect --no-browser and a
    scratch config/home under `tmp`. `env_flags=False` leaves TELERIG_SIM_ONLY/NO_AUTOCONNECT out
    of the environment so only the CLI flags (always passed) enable the guards."""

    def __init__(self, tmp: Any, *, port: Optional[int] = None, env_flags: bool = True,
                 wait: float = DEFAULT_WAIT, extra_env: Optional[dict] = None):
        self.tmp = Path(tmp)
        check_config_path(self.tmp / "config.json")             # before anything is created
        check_scratch_home(self.tmp / "home")
        self._fixed_port = check_port(port) if port is not None else None
        self.env_flags = env_flags
        # Only the server's test knobs (honoured by the server only with TELERIG_SIM_ONLY=1), e.g.
        # TELERIG_TEST_AUDIT_WINDOW / TELERIG_TEST_SUDO_TTL. Nothing else may be injected.
        self.extra_env = dict(extra_env or {})
        bad = [k for k in self.extra_env if not k.startswith("TELERIG_TEST_")]
        if bad:
            raise HarnessError(f"extra_env may only set TELERIG_TEST_* knobs, not {bad}")
        self.wait = min(float(wait), DEFAULT_WAIT)
        self.port: Optional[int] = None
        self.proc: Optional[subprocess.Popen] = None
        self.cmd: list = []
        self.log_path: Optional[Path] = None
        self.ready_status: Optional[int] = None
        self._log_fh = None

    @property
    def config_path(self) -> Path:
        return self.tmp / "config.json"

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> "Server":
        if self.proc is not None:
            raise HarnessError("server already started")
        attempts = 1 if self._fixed_port else 3
        for attempt in range(attempts):
            port = self._fixed_port or free_port()
            if self._spawn(port):
                return self
            if attempt + 1 < attempts and "10048" not in self.log_text() \
                    and "address already in use" not in self.log_text().lower():
                break
        raise HarnessError(f"server did not become ready on port {self.port}:\n{self.log_tail()}")

    def _spawn(self, port: int) -> bool:
        self.port = check_port(port)
        env = scratch_env(self.tmp, sim_only=self.env_flags, no_autoconnect=self.env_flags)
        env.update({k: str(v) for k, v in self.extra_env.items()})
        exe, venv_env = interpreter()                 # proc must be the server itself (see stop())
        env.update(venv_env)
        self.cmd = [exe, str(REPO / "run.py"), "--host", "127.0.0.1", "--port", str(port),
                    "--sim-only", "--no-autoconnect", "--no-browser"]
        self.log_path = self.tmp / f"server-{port}.log"
        self._log_fh = open(self.log_path, "w", encoding="utf-8", errors="replace")
        self.proc = subprocess.Popen(self.cmd, cwd=str(REPO), env=env, stdin=subprocess.DEVNULL,
                                     stdout=self._log_fh, stderr=subprocess.STDOUT)
        end = time.monotonic() + self.wait
        while time.monotonic() < end:
            if self.proc.poll() is not None:
                self._reap()
                return False
            try:
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=1.0)
                c.request("GET", "/login", headers={"Host": f"127.0.0.1:{port}"})
                self.ready_status = c.getresponse().status
                c.close()
                return True
            except (OSError, http.client.HTTPException):
                time.sleep(0.1)
        self.stop()
        return False

    def _reap(self) -> None:
        if self._log_fh:
            try:
                self._log_fh.close()
            except Exception:
                pass
            self._log_fh = None
        self.proc = None

    def stop(self) -> None:
        """Terminate the server and wait until it is gone. proc IS the server process (interpreter()),
        and Windows signals a process only after its handle table is closed, so when this returns
        nothing of the server runs any more and its files (auth.json, its lock, the log) are
        released: a test may delete or rewrite them at once."""
        p = self.proc
        if p is not None and p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=5)
        self._reap()

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def log_text(self) -> str:
        try:
            if self._log_fh:
                self._log_fh.flush()
            return self.log_path.read_text("utf-8", "replace") if self.log_path else ""
        except OSError:
            return ""

    def log_tail(self, n: int = 40) -> str:
        return "\n".join(self.log_text().splitlines()[-n:])

    def client(self, **kw) -> Client:
        if self.port is None:
            raise HarnessError("server not started")
        return Client(self.port, **kw)

    def __enter__(self) -> "Server":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()


# -- accounts (A3: written in-process against the SCRATCH store; A5+ may use the admin API) -----
ADMIN_PW = "Harness#Admin-2026"                    # what ready_admin() sets for ADMIN (scratch only)


def retry_sharing(fn: Callable, tries: int = 40, wait: float = 0.05) -> Any:
    """fn() with a bounded retry on PermissionError, then re-raised. On Windows a file that another
    process has open cannot be deleted or renamed (and cannot be opened while it is being replaced):
    WinError 32 for a moment, e.g. while a running server re-reads a store (it does so without the
    lock) or os.replace()s it. The server side retries the same way (store.REPLACE_TRIES)."""
    for attempt in range(tries):
        try:
            return fn()
        except PermissionError:
            if attempt == tries - 1:
                raise
            time.sleep(wait)
    raise AssertionError("unreachable")


def read_auth(tmp: Any) -> dict:
    """The scratch auth.json (never the real one: tmp passed check_config_path via Server/Ctx)."""
    p = check_config_path(Path(tmp) / "config.json").parent / "auth.json"
    return json.loads(retry_sharing(lambda: p.read_text(encoding="utf-8")))


class store_lock:
    """`with harness.store_lock(tmp):` holds a scratch store's OS lock, the one backend/store.py's
    writers hold for their whole re-read + write (byte 0 of <name>.lock: msvcrt.locking on Windows,
    flock elsewhere; keep it in step with store._lock_fd). Edit, delete or rename a store file of a
    RUNNING server only under it: a write the server has in flight otherwise wins. Example: a
    login's record_login runs AFTER the 200 reached the test; it re-reads auth.json under the lock,
    the test damages the file, and the server's os.replace puts a valid file back (t27b/t27c "did
    not lock on the damaged auth.json"), or brings a deleted one back. Under the lock a server write
    either ended before (the edit lands on the latest file) or starts after and re-reads the test's
    result (a damaged or deleted file then fails that write; nothing is written).

    The server re-reads its stores WITHOUT the lock, so a delete or rename still needs
    retry_sharing(). Waits up to `timeout` s for the lock, then HarnessError."""

    def __init__(self, tmp: Any, name: str = "auth.json", timeout: float = 5.0):
        p = check_config_path(Path(tmp) / "config.json").parent / name
        self.lock_path = p.with_name(p.name + ".lock")
        self.timeout = timeout
        self.fd: Optional[int] = None

    def __enter__(self) -> "store_lock":
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
        end = time.monotonic() + self.timeout
        while True:
            try:
                if sys.platform == "win32":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.fd = fd
                return self
            except OSError:
                if time.monotonic() >= end:
                    os.close(fd)
                    raise HarnessError(f"{self.lock_path.name} stayed locked for {self.timeout:g} s") from None
                time.sleep(0.005)

    def __exit__(self, *exc) -> None:
        fd, self.fd = self.fd, None
        if fd is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def setup_code(tmp: Any) -> Optional[str]:
    return (read_auth(tmp).get("meta") or {}).get("setup_code")


def user_password(name: str) -> str:
    """The password mk_user() gives `name` unless told otherwise."""
    return f"Pw-{name}-2026!"


def login(client: "Client", user: str, password: str, *, setup: Optional[str] = None,
          headers: Optional[dict] = None, nxt: Optional[str] = None) -> Resp:
    body = {"username": user, "password": password}
    if setup is not None:
        body["setup"] = setup
    if nxt is not None:
        body["next"] = nxt
    return client.post("/api/login", body, headers=headers)


def admin_login(client: "Client", tmp: Any, *, password: str = "admin", code: Any = _DEFAULT,
                headers: Optional[dict] = None) -> Resp:
    """admin/<password> with the setup code read from the scratch auth.json (F1)."""
    if code is _DEFAULT:
        code = setup_code(tmp)
    return login(client, "admin", password, setup=code, headers=headers)


def ready_admin(srv: "Server", client: Optional["Client"] = None, password: str = ADMIN_PW) -> "Client":
    """A client signed in as an UNRESTRICTED ADMIN: the first-run login (admin/admin + setup code,
    direct-local) followed by the forced password change. Idempotent per server."""
    c = client or srv.client()
    if getattr(srv, "admin_pw", None):
        r = login(c, "admin", srv.admin_pw)
        check(r.status == 200 and r.json().get("must_change") is False, f"ADMIN login: {r!r}")
        return c
    r = admin_login(c, srv.tmp)
    check(r.status == 200 and r.json().get("must_change") is True, f"first-run ADMIN login: {r!r}")
    r = c.post("/api/me/password", {"current": "admin", "new": password})
    check(r.status == 200, f"forced password change: {r!r}")
    srv.admin_pw = password
    return c


_ACCOUNTS_CHILD = r"""
import json, os, sys
sys.path.insert(0, {repo!r}); sys.path.insert(0, {tests!r})
import harness
harness.check_config_path(os.environ["TELERIG_CONFIG"])        # scratch store only
from backend import accounts
accounts.ensure_initialized(reconcile_mode="skip")
result = None
{body}
print("RESULT " + json.dumps(result))
"""


def accounts_child(tmp: Any, body: str, *, timeout: float = 60.0) -> Any:
    """Run `body` (Python; sets `result`) in a child with `accounts` imported, against the scratch
    store of `tmp` (the same one a Server on `tmp` uses: the OS lock coordinates them)."""
    code = _ACCOUNTS_CHILD.format(repo=str(REPO), tests=str(TESTS), body=body)
    r = run_child(["-c", code], tmp, timeout=timeout)
    line = next((ln for ln in (r.stdout or "").splitlines() if ln.startswith("RESULT ")), None)
    if r.returncode != 0 or line is None:
        raise HarnessError(f"accounts child failed ({r.returncode}):\n{r.stdout}\n{r.stderr}")
    return json.loads(line[len("RESULT "):])


STORE_PICKUP = 0.7     # a running server re-stats auth.json every 0.5 s: wait this long after a write


def mk_user(tmp: Any, name: str, role: str = "operator", password: Optional[str] = None,
            must_change: bool = False) -> str:
    """Create a user in the scratch store (A3 helper) and give a running server time to see it.
    Returns its password."""
    pw = password or user_password(name)
    accounts_child(tmp, f"result = accounts.create_user({name!r}, {role!r}, {pw!r}, "
                        f"must_change={must_change!r}, created_by='harness')[0]")
    time.sleep(STORE_PICKUP)
    return pw


def mk_users(tmp: Any, specs: list) -> dict:
    """Create several users [(name, role), ...] in ONE child (faster than mk_user per user).
    Returns {name: password}."""
    pws = {name: user_password(name) for name, _ in specs}
    body = "\n".join(f"accounts.create_user({n!r}, {r!r}, {pws[n]!r}, must_change=False, created_by='harness')"
                     for n, r in specs)
    accounts_child(tmp, body)
    time.sleep(STORE_PICKUP)
    return pws


def del_user(tmp: Any, name: str) -> None:
    accounts_child(tmp, f"accounts.delete_user({name!r})")
    time.sleep(STORE_PICKUP)


def uid(name: str) -> str:
    """The admin API's {uid} for a canonical user name (lowercase hex of its UTF-8)."""
    return name.upper().encode("utf-8").hex()


def api_mk_user(admin: "Client", name: str, role: str = "operator", password: Optional[str] = None,
                must_change: bool = False) -> str:
    """Create a user through the admin API (A5+): POST /api/admin/users with an admin client whose
    sudo window is open. Returns the password (the given one, or the generated temp password)."""
    body = {"user": name, "role": role, "must_change": must_change}
    if password is not None or not must_change:
        body["password"] = password or user_password(name)
    r = admin.post("/api/admin/users", body)
    check(r.status == 200 and r.json().get("ok"), f"create {name} via the admin API: {r!r}")
    return body.get("password") or r.json()["temp_password"]


class Heartbeat:
    """Sends {"action":"tx_hb"} on a WS every `interval` s from a background thread (the §2.13
    heartbeat contract) until stop(). tx_hb never keys anything; it is not a TX command."""

    def __init__(self, ws: Any, interval: float = 1.5):
        import threading
        self.ws, self.interval = ws, interval
        self._stop = threading.Event()
        self.sent = 0
        self._t = threading.Thread(target=self._run, daemon=True, name="tr-test-hb")
        self._t.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.ws.send({"action": "tx_hb"})
                self.sent += 1
            except Exception:
                return
            self._stop.wait(self.interval)

    def stop(self) -> None:
        self._stop.set()
        self._t.join(timeout=3)


class Drain:
    """Reads a WS on a background thread until stop(), so a test socket that only sends (or idles)
    keeps its receive queue empty. Without a reader, the websockets client stops reading once its
    queue is full, keepalive pongs go unanswered, and the socket dies mid-test with 1011
    "keepalive ping timeout" (T67 under machine load). on_frame(obj) is called for every JSON text
    frame; `frames` counts everything read; `closed` is (code, reason) once the socket closed.
    Never start a Drain on a socket another thread is reading."""

    def __init__(self, ws: "WS", on_frame: Optional[Callable[[dict], None]] = None):
        import threading
        self.ws, self.on_frame = ws, on_frame
        self.frames = 0
        self.closed: Optional[tuple] = None
        self.error: Optional[BaseException] = None
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True, name="tr-test-drain")
        self._t.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                m = self.ws.recv(timeout=0.2)
            except TimeoutError:
                continue
            except WSClosed as e:
                self.closed = (e.code, e.reason)
                return
            except Exception as e:                  # pragma: no cover - reported by the test
                self.error = e
                return
            self.frames += 1
            if isinstance(m, str) and self.on_frame is not None:
                try:
                    obj = json.loads(m)
                except ValueError:
                    continue
                try:
                    self.on_frame(obj)
                except Exception:
                    pass

    def stop(self) -> None:
        self._stop.set()
        self._t.join(timeout=3)


def audit_records(tmp: Any, name: str = "audit-tx.log") -> list:
    """Parsed JSON lines of a scratch audit file (empty when missing)."""
    p = check_config_path(Path(tmp) / "config.json").parent / name
    try:
        text = p.read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def session_cookie(client: "Client") -> Optional[str]:
    """This client's tr_session_<P> value."""
    for c in client.jar:
        if c.name == f"tr_session_{client.port}":
            return c.value
    return None


# -- in-process ASGI calls (for child processes that import the backend) ---------------------
def asgi_request(app: Any, method: str, path: str, *, body: Any = None, headers: Optional[dict] = None,
                 client: tuple = ("127.0.0.1", 50000), server: tuple = ("127.0.0.1", 8790),
                 scheme: str = "http", query: bytes = b"") -> Resp:
    """Call an ASGI app directly (no socket, no server): Host + same-origin Origin are filled in;
    `headers` overrides them (None removes one). Only for child processes run with scratch_env()."""
    method = method.upper()
    raw = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode("utf-8"))
    hosthdr = f"{server[0]}:{server[1]}"
    h = {"host": hosthdr}
    if method not in ("GET", "HEAD"):
        h["origin"] = f"{scheme}://{hosthdr}"
    if body is not None and not isinstance(body, bytes):
        h["content-type"] = "application/json"
    if raw:
        h["content-length"] = str(len(raw))
    for k, v in (headers or {}).items():
        if v is None:
            h.pop(k.lower(), None)
        else:
            h[k.lower()] = v
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
             "method": method, "scheme": scheme, "path": path, "raw_path": path.encode("utf-8"),
             "query_string": query, "root_path": "",
             "headers": [(k.encode("latin-1"), v.encode("latin-1")) for k, v in h.items()],
             "client": client, "server": server, "state": {}}

    async def run() -> Resp:
        out = {"status": 500, "headers": [], "body": b""}
        done = asyncio.Event()
        sent_body = False

        async def receive():
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": raw, "more_body": False}
            await done.wait()
            return {"type": "http.disconnect"}

        async def send(msg):
            if msg["type"] == "http.response.start":
                out["status"] = msg["status"]
                out["headers"] = [(k.decode("latin-1"), v.decode("latin-1")) for k, v in msg.get("headers", [])]
            elif msg["type"] == "http.response.body":
                out["body"] += msg.get("body", b"")
                if not msg.get("more_body"):
                    done.set()

        await app(scope, receive, send)
        done.set()
        return Resp(out["status"], out["headers"], out["body"])

    return asyncio.run(run())
