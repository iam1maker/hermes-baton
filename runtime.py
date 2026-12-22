"""Supervisor + client for the baton Node daemon.

One long-lived Node process (`sidecar/server.mjs`) owns the CoreBluetooth link,
the ATVV/ADPCM front-end and the local SenseVoice model. This module is the only
door the Python side uses: it starts the daemon on demand, self-heals a stale
token, and exposes typed helpers over its loopback HTTP API.

Why not start it from `__init__.py` at import time: the gateway imports every
enabled plugin on every launch, and spawning a BLE scanner for a user who never
touches the remote is worse than paying ~120 ms on the first request. Every
entry point calls `ensure_running()`.
"""

from __future__ import annotations

import atexit
import http.client
import json
import os
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

PLUGIN_DIR = Path(__file__).resolve().parent
SIDECAR_DIR = PLUGIN_DIR / "sidecar"
SERVER_JS = SIDECAR_DIR / "server.mjs"
BRIDGE_BIN = SIDECAR_DIR / "bin" / "atvv-link"

STATE_DIR = Path(
    os.environ.get("BATON_STATE_DIR")
    or os.environ.get("REMOTE_MIC_STATE_DIR")
    or (Path.home() / ".hermes" / "baton")
)
PORT = int(os.environ.get("BATON_PORT") or os.environ.get("REMOTE_MIC_PORT") or 8791)
BASE = f"http://127.0.0.1:{PORT}"

_SPAWNED: subprocess.Popen | None = None
_LAST_ERROR: str | None = None
_SELF_HEALED = False
_ENSURE_LOCK = threading.Lock()
_READY = False
_CACHED_TOKEN: str | None = None
_THREAD_LOCAL = threading.local()


# ── process plumbing ─────────────────────────────────────────────────────────


def _node_binary() -> str | None:
    for candidate in (
        os.environ.get("BATON_NODE"),
        os.environ.get("REMOTE_MIC_NODE"),
        shutil.which("node"),
        str(Path.home() / ".local" / "bin" / "node"),
        "/opt/homebrew/bin/node",
        "/usr/local/bin/node",
        "/usr/bin/node",
    ):
        if candidate and Path(candidate).exists():
            return str(candidate)
    return None


def _token(refresh: bool = False) -> str | None:
    global _CACHED_TOKEN
    if not refresh and _CACHED_TOKEN is not None:
        return _CACHED_TOKEN or None
    try:
        value = (STATE_DIR / "token").read_text(encoding="utf-8").strip()
    except OSError:
        _CACHED_TOKEN = None
        return None
    _CACHED_TOKEN = value or ""
    return value or None


def _conn(timeout: float) -> http.client.HTTPConnection:
    conn = getattr(_THREAD_LOCAL, "conn", None)
    if conn is None or conn.port != PORT:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=timeout)
        _THREAD_LOCAL.conn = conn
    elif conn.sock is not None:
        try:
            conn.sock.settimeout(timeout)
        except OSError:
            _reset_conn()
            conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=timeout)
            _THREAD_LOCAL.conn = conn
    else:
        conn.timeout = timeout
    return conn


def _reset_conn() -> None:
    conn = getattr(_THREAD_LOCAL, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
        _THREAD_LOCAL.conn = None


class _HttpStatusError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class _TransportError(RuntimeError):
    pass


def _raw_http(method: str, path: str, body: Any = None, timeout: float = 6.0, auth: bool = True) -> tuple[int, bytes]:
    data = None
    headers: dict[str, str] = {"accept": "application/json", "connection": "keep-alive"}
    if auth:
        token = _token()
        if token:
            headers["authorization"] = f"Bearer {token}"
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["content-type"] = "application/json"

    for attempt in range(2):
        conn = _conn(timeout)
        try:
            conn.request(method, path, body=data, headers=headers)
            response = conn.getresponse()
            payload = response.read()
            return response.status, payload
        except (http.client.HTTPException, ConnectionResetError, BrokenPipeError) as error:
            _reset_conn()
            if attempt == 0 and method in ("GET", "HEAD", "DELETE"):
                continue
            raise _TransportError(f"baton daemon unreachable ({error})") from None
        except TimeoutError:
            _reset_conn()
            raise RuntimeError(f"{method} {path} timed out ({timeout}s)") from None
        except OSError as error:
            _reset_conn()
            raise _TransportError(f"baton daemon unreachable ({error})") from None
    raise _TransportError("baton daemon unreachable")


def _request(method: str, path: str, body: Any = None, timeout: float = 6.0) -> dict:
    """Call the daemon. Raises RuntimeError with an actionable message on failure."""
    status, payload = _raw_http(method, path, body=body, timeout=timeout, auth=True)
    if status >= 400:
        detail = payload.decode("utf-8", "replace")[:400]
        try:
            parsed = json.loads(detail)
            detail = parsed.get("error") or detail
        except Exception:
            pass
        raise _HttpStatusError(status, f"{method} {path} → HTTP {status}: {detail}")
    return json.loads(payload.decode("utf-8")) if payload else {}


def _health() -> dict | None:
    try:
        status, payload = _raw_http("GET", "/health", timeout=1.5, auth=False)
        if status == 200 and payload:
            return json.loads(payload.decode("utf-8"))
        return None
    except Exception:
        return None


def _looks_like_ours(pid: int) -> bool:
    """True when `pid` really is our daemon (never kill a stranger on the port)."""
    try:
        out = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True, text=True, timeout=3,
        ).stdout
    except Exception:
        return False
    return "baton/sidecar/server.mjs" in out or "remote-mic/sidecar/server.mjs" in out or "sidecar/server.mjs" in out


def _secrets() -> dict[str, str]:
    """Credentials this plugin needs, read through Hermes' profile scope (catalog rule 11).

    The key never lives in the plugin's own settings file: the daemon takes it from the
    environment Hermes builds for the profile, so a routed profile cannot read another
    profile's key. ``get_secret_str`` stays fail-closed, hence the narrow guard.
    """
    names = ("BATON_STT_API_KEY",)
    out: dict[str, str] = {}
    for name in names:
        value = ""
        try:
            from agent.secret_scope import get_secret_str
            value = get_secret_str(name, "")
        except Exception:  # no Hermes runtime, or a spawn-site scope bug: fall back to the env
            value = os.environ.get(name, "")
        if value:
            out[name] = value
    return out


def _spawn() -> subprocess.Popen:
    node = _node_binary()
    if node is None:
        raise RuntimeError("node not found (Node.js >= 22 required; or point BATON_NODE at it)")
    if not SERVER_JS.exists():
        raise RuntimeError(f"daemon script missing: {SERVER_JS}")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    log_path = STATE_DIR / "daemon.out"
    env = os.environ.copy()
    env["REMOTE_MIC_STATE_DIR"] = str(STATE_DIR)
    env["REMOTE_MIC_PORT"] = str(PORT)
    env["REMOTE_MIC_PARENT_PID"] = str(os.getpid())
    env.update(_secrets())
    # The daemon is a child of the gateway: die with it, never outlive a restart.
    process = subprocess.Popen(  # noqa: S603 — fixed argv, no shell
        [node, str(SERVER_JS)],
        cwd=str(SIDECAR_DIR),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=open(log_path, "ab"),
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    return process


def ensure_running(timeout: float = 12.0) -> tuple[bool, str | None]:
    """Start the daemon if it is not already answering. Returns (ok, error)."""
    global _SPAWNED, _LAST_ERROR, _SELF_HEALED, _READY

    with _ENSURE_LOCK:
        _token(refresh=True)
        if _health() is not None:
            # Port is live. Verify we can actually authenticate against it.
            try:
                _request("GET", "/state", timeout=3)
                _READY = True
                return True, None
            except RuntimeError as error:
                if "HTTP 401" not in str(error) or _SELF_HEALED:
                    _READY = False
                    return False, str(error)
                # A daemon from an older state dir holds the port with another token.
                health = _health() or {}
                pid = int(health.get("pid") or 0)
                if not pid or not _looks_like_ours(pid):
                    _READY = False
                    return False, "the port is held by another process that is not the baton daemon"
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError as kill_error:
                    _READY = False
                    return False, f"cannot stop the old daemon {pid}: {kill_error}"
                _SELF_HEALED = True
                deadline = time.time() + 5
                while time.time() < deadline and _health() is not None:
                    time.sleep(0.2)

        if _SPAWNED is not None and _SPAWNED.poll() is not None:
            code = _SPAWNED.returncode
            _SPAWNED = None
            _LAST_ERROR = f"daemon exited (code={code}); see {STATE_DIR / 'daemon.out'}"

        if _SPAWNED is None:
            try:
                _SPAWNED = _spawn()
            except RuntimeError as error:
                _LAST_ERROR = str(error)
                _READY = False
                return False, _LAST_ERROR

        deadline = time.time() + timeout
        while time.time() < deadline:
            if _health() is not None:
                try:
                    _token(refresh=True)
                    _request("GET", "/state", timeout=3)
                    _LAST_ERROR = None
                    _READY = True
                    return True, None
                except RuntimeError as error:
                    _LAST_ERROR = str(error)
                    _READY = False
                    return False, _LAST_ERROR
            if _SPAWNED.poll() is not None:
                _LAST_ERROR = (
                    f"daemon failed to start (code={_SPAWNED.returncode}); see {STATE_DIR / 'daemon.out'}"
                )
                _SPAWNED = None
                _READY = False
                return False, _LAST_ERROR
            time.sleep(0.15)
        _LAST_ERROR = f"daemon not ready within {timeout:.0f}s; see {STATE_DIR / 'daemon.out'}"
        _READY = False
        return False, _LAST_ERROR


def call(method: str, path: str, body: Any = None, timeout: float = 15.0) -> dict:
    """Fast-path direct Keep-Alive call; falls back to locked ensure_running() on transport/401 error."""
    global _READY
    if _READY:
        try:
            return _request(method, path, body, timeout=timeout)
        except (_TransportError, _HttpStatusError) as error:
            if isinstance(error, _HttpStatusError) and error.status != 401:
                raise
            _READY = False
            _reset_conn()

    ok, error = ensure_running()
    if not ok:
        raise RuntimeError(error or "baton daemon is not running")
    return _request(method, path, body, timeout=timeout)


def raw_get(path: str, timeout: float = 6.0) -> tuple[int, bytes]:
    """Fetch raw bytes over the shared Keep-Alive connection with fast-path recovery."""
    global _READY
    if _READY:
        try:
            return _raw_http("GET", path, timeout=timeout, auth=True)
        except _TransportError:
            _READY = False
            _reset_conn()

    ok, error = ensure_running()
    if not ok:
        raise RuntimeError(error or "baton daemon is not running")
    return _raw_http("GET", path, timeout=timeout, auth=True)


# ── typed helpers ────────────────────────────────────────────────────────────


def state() -> dict:
    return call("GET", "/state")


def events(since: int | str = "head", wait_ms: int = 0) -> dict:
    wait = max(0, min(25000, int(wait_ms)))
    suffix = f"&waitMs={wait}" if wait > 0 else ""
    timeout = (wait / 1000.0) + 8.0 if wait > 0 else 15.0
    return call("GET", f"/events?since={since}{suffix}", timeout=timeout)


def list_devices(seconds: int = 4) -> dict:
    """List candidate ATVV remotes (system-connected + advertising).

    The daemon shells out to the bridge's `--list` mode, so this blocks for
    roughly `seconds`; the timeout must stay above the scan window.
    """
    window = max(2, min(10, int(seconds)))
    return call("GET", f"/devices?seconds={window}", timeout=window + 16)


def consume() -> dict:
    return call("POST", "/consume", {})


def restart() -> dict:
    return call("POST", "/restart", {}, timeout=30)


def reload_devices() -> dict:
    """Hot-reload the device-model registry (built-in + user directory).

    Adding a remote model means dropping a JSON file into <state dir>/devices/ and
    calling this — no daemon restart; if the current model or bridge arguments
    changed, the daemon restarts the link itself.
    """
    return call("POST", "/devices/reload", {}, timeout=30)


def start() -> dict:
    return call("POST", "/start", {}, timeout=20)


def stop() -> dict:
    return call("POST", "/stop", {}, timeout=20)


def inject_key(code: str, down: bool = True) -> dict:
    return call("POST", "/key", {"code": code, "down": down})


def get_config() -> dict:
    return call("GET", "/config")


def patch_config(patch: dict) -> dict:
    return call("POST", "/config", {"patch": patch}, timeout=30)


def reset_config() -> dict:
    return call("POST", "/config", {"reset": True}, timeout=30)


def history(limit: int = 50) -> dict:
    return call("GET", f"/history?limit={max(1, min(500, int(limit)))}")


def clear_history() -> dict:
    return call("DELETE", "/history")


def mock_transcript(text: str) -> dict:
    """Inject a transcript-shaped event — verifies the composer hand-off with no remote."""
    return call("POST", "/mock/transcript", {"text": text}, timeout=20)


def capture(wait_ms: int = 12000) -> dict:
    """Wait for the next real utterance (press the voice key during the window)."""
    return call("POST", "/capture", {"waitMs": int(wait_ms)}, timeout=(max(1500, min(30000, int(wait_ms))) / 1000) + 15)


def open_settings(pane: str = "bluetooth") -> dict:
    """Open a macOS privacy pane (the Bluetooth grant the bridge needs)."""
    return call("POST", "/open/settings", {"pane": pane}, timeout=15)


def selftest() -> dict:
    return call("POST", "/selftest", {}, timeout=120)


def stt() -> dict:
    """Speech-recognition status: local models, native engine, external service, install job."""
    return call("GET", "/stt")


def install_stt(what: str = "all", fp32: bool = False) -> dict:
    """Start the background install job (models and/or the sherpa engine).

    Returns as soon as the job is spawned (hence the 30 s cap — it never waits
    for the download); poll stt_install_job() / GET /stt for progress.
    """
    return call("POST", "/stt/install", {"what": what, "fp32": bool(fp32)}, timeout=30)


def stt_install_job() -> dict:
    """The current or most recent install job ({'job': …}; job is None until one runs)."""
    return call("GET", "/stt/install")


def daemon_logs(lines: int = 80) -> dict:
    return call("GET", f"/logs?lines={max(1, min(400, int(lines)))}")


def diagnostics_bundle() -> dict:
    """Everything a bug report needs, in one dict (never raises)."""
    info: dict[str, Any] = {
        "state_dir": str(STATE_DIR),
        "port": PORT,
        "server": str(SERVER_JS),
        "bridge": str(BRIDGE_BIN),
        "bridge_exists": BRIDGE_BIN.exists(),
        "node": _node_binary(),
        "last_error": _LAST_ERROR,
    }
    try:
        snapshot = state()
        info.update(
            {
                "ok": True,
                "daemon_pid": snapshot.get("pid"),
                "uptime_ms": snapshot.get("uptimeMs"),
                "service": snapshot.get("state"),
                "detail": snapshot.get("detail"),
                "device": snapshot.get("device"),
                "transcriber": snapshot.get("transcriber"),
                "diagnostics": snapshot.get("diagnostics"),
            }
        )
    except Exception as error:  # noqa: BLE001 — a diagnostic bundle must not raise
        info.update({"ok": False, "error": str(error)})
    return info


def _shutdown() -> None:
    """Kill the daemon we spawned when the gateway exits (never a stranger's)."""
    global _SPAWNED
    process = _SPAWNED
    _SPAWNED = None
    if process is None or process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=3)
    except Exception:
        try:
            process.kill()
        except Exception:
            pass


atexit.register(_shutdown)
