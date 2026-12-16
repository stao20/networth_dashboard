"""Host entrypoint for the Streamlit dashboard.

The pages stay the Streamlit app started from ``src/homepage.py``. This module
exposes the WSGI ``app`` the host loads. Ordinary requests are forwarded to the
local Streamlit server. A browser websocket is bridged on the raw connection
socket the host provides, because that is the handshake the platform tunnels.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import http
import os
import socket
import tempfile
import threading
import time
from collections.abc import Mapping
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = Path(__file__).resolve().parent / "homepage.py"
_HOST = "127.0.0.1"
_PORT = 8501
_START_TIMEOUT_S = 90
_HOP_BY_HOP = {
    b"connection",
    b"keep-alive",
    b"proxy-authenticate",
    b"proxy-authorization",
    b"te",
    b"trailers",
    b"transfer-encoding",
    b"upgrade",
    b"host",
    b"content-length",
    b"content-encoding",
}

_lock = threading.Lock()
_thread: threading.Thread | None = None
_start_error: BaseException | None = None
_servers: list = []


def _port_open(port: int = _PORT) -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.2)
        return sock.connect_ex((_HOST, port)) == 0


def _run_streamlit(secrets_path: Path | None = None, port: int = _PORT) -> None:
    """Run Streamlit in this process so it sees the host's installed packages."""
    global _start_error
    from streamlit.web.bootstrap import (
        _fix_pydeck_mapbox_api_warning,
        _fix_sys_argv,
        _fix_sys_path,
        _fix_tornado_crash,
        load_config_options,
    )
    from streamlit.web.server.server import Server

    home = Path(tempfile.gettempdir()) / "networth-streamlit-home"
    home.mkdir(parents=True, exist_ok=True)
    os.environ["HOME"] = str(home)
    flags: dict = {
        "server_port": port,
        "server_address": _HOST,
        "server_headless": True,
        "browser_gatherUsageStats": False,
        "global_developmentMode": False,
    }
    if secrets_path is not None:
        flags["secrets_files"] = [str(secrets_path)]
    load_config_options(flags)
    script = str(SCRIPT)
    _fix_sys_path(script)
    _fix_tornado_crash()
    _fix_sys_argv(script, [])
    _fix_pydeck_mapbox_api_warning()
    server = Server(script, False)
    _servers.append(server)

    async def _main() -> None:
        await server.start()
        await server.stopped

    try:
        asyncio.run(_main())
    except BaseException as exc:
        _start_error = exc
        raise


def ensure_streamlit() -> None:
    """Start the dashboard if it is not already listening."""
    global _thread, _start_error
    with _lock:
        if _port_open():
            return
        if _thread is not None and _thread.is_alive():
            pass
        else:
            _start_error = None
            secrets_path = materialize_secrets(ROOT, os.environ)
            _thread = threading.Thread(
                target=_run_streamlit,
                args=(secrets_path, _PORT),
                name="streamlit",
                daemon=True,
            )
            _thread.start()
    limit = time.time() + _START_TIMEOUT_S
    while time.time() < limit:
        if _port_open():
            return
        if _start_error is not None:
            raise RuntimeError(
                f"The dashboard failed to start ({type(_start_error).__name__})."
            ) from _start_error
        if _thread is not None and not _thread.is_alive():
            raise RuntimeError("The dashboard stopped before it started listening.")
        time.sleep(0.2)
    raise RuntimeError("The dashboard did not start listening in time.")


def _upstream_url(scope, scheme: str) -> str:
    path = scope.get("path") or "/"
    query = scope.get("query_string") or b""
    url = f"{scheme}://{_HOST}:{_PORT}{path}"
    if query:
        url += "?" + query.decode("latin1")
    return url


def _header_name(key) -> bytes:
    if isinstance(key, str):
        key = key.encode("latin1")
    return key.lower()


def _header_value(value) -> str:
    if isinstance(value, bytes):
        return value.decode("latin1")
    return value


def _forward_headers(scope) -> list[tuple[str, str]]:
    headers = []
    for key, value in scope.get("headers") or []:
        lower = _header_name(key)
        if lower in _HOP_BY_HOP or lower in (b"origin", b"host"):
            continue
        if lower.startswith(b"sec-websocket"):
            continue
        headers.append((_header_value(key), _header_value(value)))
    # The browser Origin is the public site. Streamlit compares it with Host,
    # which on this hop is the loopback server, so send a matching loopback origin.
    # Do not set Host. httpx and websockets already send the loopback host,
    # and a second Host header makes the websocket handshake fail.
    headers.append(("Origin", f"http://{_HOST}:{_PORT}"))
    return headers


def _subprotocols(scope) -> list[str]:
    protocols: list[str] = []
    for key, value in scope.get("headers") or []:
        if key.lower() != b"sec-websocket-protocol":
            continue
        protocols.extend(
            part.strip() for part in value.decode("latin1").split(",") if part.strip()
        )
    return protocols or ["streamlit"]


def _response_header_pairs(response) -> list[tuple[bytes, bytes]]:
    """Keep repeated headers, including every Set-Cookie."""
    pairs = [
        (key, value)
        for key, value in response.headers.raw
        if key.lower() not in _HOP_BY_HOP
    ]
    return pairs


# Host env names for the same secrets.toml fields the app already reads.
_SECRET_ENV = {
    ("supabase", "url"): "SUPABASE_URL",
    ("supabase", "key"): "SUPABASE_KEY",
    ("supabase", "anon_key"): "SUPABASE_ANON_KEY",
    ("supabase", "jwt_secret"): "SUPABASE_JWT_SECRET",
    ("auth", "cookie_secret"): "STREAMLIT_AUTH_COOKIE_SECRET",
    ("auth", "client_id"): "STREAMLIT_AUTH_CLIENT_ID",
    ("auth", "client_secret"): "STREAMLIT_AUTH_CLIENT_SECRET",
    ("auth", "redirect_uri"): "STREAMLIT_AUTH_REDIRECT_URI",
    ("auth", "server_metadata_url"): "STREAMLIT_AUTH_SERVER_METADATA_URL",
}


def _toml_string(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )
    return f'"{escaped}"'


def _stable_cookie_secret(env: Mapping[str, str]) -> str | None:
    """Same cookie secret on every instance that shares the Google or Supabase secret."""
    explicit = env.get("STREAMLIT_AUTH_COOKIE_SECRET")
    if explicit:
        return explicit
    material = env.get("STREAMLIT_AUTH_CLIENT_SECRET") or env.get("SUPABASE_JWT_SECRET")
    if not material:
        return None
    return hmac.new(
        material.encode(),
        b"networth-streamlit-cookie-v1",
        hashlib.sha256,
    ).hexdigest()


def _secrets_write_path(root: Path, fallback_dir: Path | None = None) -> Path | None:
    """Where to put secrets.toml. None when the project file is already present."""
    project = root / ".streamlit" / "secrets.toml"
    if project.is_file():
        return None
    project_dir = root / ".streamlit"
    try:
        project_dir.mkdir(parents=True, exist_ok=True)
        probe = project_dir / ".write-probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return project
    except OSError:
        dest_dir = (fallback_dir or Path(tempfile.gettempdir())) / "networth-streamlit"
        dest_dir.mkdir(parents=True, exist_ok=True)
        return dest_dir / "secrets.toml"


def materialize_secrets(
    root: Path,
    env: Mapping[str, str],
    *,
    fallback_dir: Path | None = None,
) -> Path | None:
    """Write secrets.toml from host env when the project file is absent.

    Returns the file Streamlit should load, or None to keep Streamlit's default
    search. The project directory is used when it is writable; otherwise a temp
    directory is used. Values are not logged.
    """
    path = _secrets_write_path(root, fallback_dir)
    if path is None:
        return None
    sections: dict[str, dict[str, str]] = {}
    for (section, key), env_name in _SECRET_ENV.items():
        value = env.get(env_name)
        if not value:
            continue
        sections.setdefault(section, {})[key] = value
    auth = sections.get("auth")
    if auth is not None and "cookie_secret" not in auth:
        cookie_secret = _stable_cookie_secret(env)
        if cookie_secret:
            auth["cookie_secret"] = cookie_secret
    if not sections:
        return None
    lines: list[str] = []
    for section, values in sections.items():
        lines.append(f"[{section}]")
        for key, value in values.items():
            lines.append(f"{key} = {_toml_string(value)}")
        if section == "auth" and "client_id" in values:
            lines.append('providers = ["google"]')
        lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def _scope_from_environ(environ) -> dict:
    headers = []
    for key, value in environ.items():
        if not key.startswith("HTTP_"):
            continue
        name = key[len("HTTP_") :].replace("_", "-").lower().encode("latin1")
        headers.append((name, str(value).encode("latin1")))
    if environ.get("CONTENT_TYPE"):
        headers.append((b"content-type", str(environ["CONTENT_TYPE"]).encode("latin1")))
    return {
        "method": environ.get("REQUEST_METHOD", "GET"),
        "path": environ.get("PATH_INFO") or "/",
        "query_string": str(environ.get("QUERY_STRING") or "").encode("latin1"),
        "headers": headers,
    }


def _environ_is_websocket(environ) -> bool:
    upgrade = str(environ.get("HTTP_UPGRADE", "")).lower()
    connection = str(environ.get("HTTP_CONNECTION", "")).lower()
    return "websocket" in upgrade and "upgrade" in connection


def _connection_socket(environ):
    return environ.get("werkzeug.socket") or environ.get("gunicorn.socket")


def _pump(src, dst) -> None:
    try:
        while True:
            chunk = src.recv(65536)
            if not chunk:
                break
            dst.sendall(chunk)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _bridge_websocket(environ, client) -> bool:
    """Speak Streamlit's handshake on the host socket. True when 101 was sent."""
    ensure_streamlit()
    scope = _scope_from_environ(environ)
    path = scope["path"]
    query = scope["query_string"].decode("latin1")
    target = path + (("?" + query) if query else "")
    lines = [
        f"GET {target} HTTP/1.1",
        f"Host: {_HOST}:{_PORT}",
        "Upgrade: websocket",
        "Connection: Upgrade",
        f"Origin: http://{_HOST}:{_PORT}",
    ]
    for key, value in scope["headers"]:
        if key in (b"host", b"origin", b"upgrade", b"connection"):
            continue
        if key.startswith(b"sec-websocket") or key in (b"cookie",):
            lines.append(f"{key.decode('latin1')}: {value.decode('latin1')}")
    upstream = socket.create_connection((_HOST, _PORT), timeout=30)
    try:
        upstream.settimeout(30)
        upstream.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin1"))
        buffered = b""
        while b"\r\n\r\n" not in buffered:
            chunk = upstream.recv(4096)
            if not chunk:
                return False
            buffered += chunk
            if len(buffered) > 65536:
                return False
        head, _, rest = buffered.partition(b"\r\n\r\n")
        status = head.split(b"\r\n", 1)[0]
        if not status.startswith((b"HTTP/1.1 101", b"HTTP/1.0 101")):
            return False
        upstream.settimeout(None)
        try:
            client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        client.sendall(head + b"\r\n\r\n" + rest)
        left = threading.Thread(target=_pump, args=(client, upstream), daemon=True)
        right = threading.Thread(target=_pump, args=(upstream, client), daemon=True)
        left.start()
        right.start()
        left.join()
        right.join()
        return True
    finally:
        try:
            upstream.close()
        except OSError:
            pass


def _http(environ, start_response):
    ensure_streamlit()
    scope = _scope_from_environ(environ)
    length_raw = environ.get("CONTENT_LENGTH") or "0"
    try:
        length = int(length_raw)
    except ValueError:
        length = 0
    body = environ["wsgi.input"].read(length) if length else b""
    with httpx.Client(timeout=60) as client:
        response = client.request(
            scope["method"],
            _upstream_url(scope, "http"),
            content=body,
            headers=_forward_headers(scope),
        )
    payload = response.content
    try:
        phrase = http.HTTPStatus(response.status_code).phrase
    except ValueError:
        phrase = "OK" if response.status_code == 200 else "Error"
    headers = [
        (key.decode("latin1"), value.decode("latin1"))
        for key, value in _response_header_pairs(response)
    ]
    headers.append(("content-length", str(len(payload))))
    start_response(f"{response.status_code} {phrase}", headers)
    return [payload]


def app(environ, start_response):
    """WSGI entrypoint. The host tunnels a websocket once 101 is written."""
    if _environ_is_websocket(environ):
        client = _connection_socket(environ)
        if client is not None and _bridge_websocket(environ, client):
            return []
        start_response(
            "400 Bad Request",
            [("content-type", "text/plain; charset=utf-8"), ("content-length", "0")],
        )
        return [b""]
    return _http(environ, start_response)
