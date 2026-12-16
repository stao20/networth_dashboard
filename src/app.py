"""Host entrypoint for the Streamlit dashboard.

The pages stay the Streamlit app started from ``src/homepage.py``. This module
only exposes the ASGI ``app`` the host loads, and forwards each request to that
local Streamlit server.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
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


def _scope_header(scope, name: str) -> str:
    target = name.encode("latin1")
    for key, value in scope.get("headers") or []:
        if _header_name(key) == target:
            return _header_value(value)
    return ""


def _is_websocket_upgrade(scope) -> bool:
    if scope.get("type") == "websocket":
        return True
    upgrade = _scope_header(scope, "upgrade").lower()
    connection = _scope_header(scope, "connection").lower()
    return "websocket" in upgrade and "upgrade" in connection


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


async def _lifespan(receive, send) -> None:
    while True:
        message = await receive()
        kind = message["type"]
        if kind == "lifespan.startup":
            await asyncio.to_thread(ensure_streamlit)
            await send({"type": "lifespan.startup.complete"})
        elif kind == "lifespan.shutdown":
            await send({"type": "lifespan.shutdown.complete"})
            return


async def _http(scope, receive, send) -> None:
    await asyncio.to_thread(ensure_streamlit)
    body = b""
    while True:
        message = await receive()
        if message["type"] != "http.request":
            return
        body += message.get("body", b"")
        if not message.get("more_body", False):
            break
    async with httpx.AsyncClient(timeout=60) as client:
        response = await client.request(
            scope["method"],
            _upstream_url(scope, "http"),
            content=body,
            headers=_forward_headers(scope),
        )
    payload = response.content
    response_headers = _response_header_pairs(response)
    response_headers.append((b"content-length", str(len(payload)).encode()))
    await send(
        {
            "type": "http.response.start",
            "status": response.status_code,
            "headers": response_headers,
        }
    )
    await send({"type": "http.response.body", "body": payload})


async def _websocket(scope, receive, send) -> None:
    import websockets

    await asyncio.to_thread(ensure_streamlit)
    message = await receive()
    if message["type"] != "websocket.connect":
        return
    try:
        async with websockets.connect(
            _upstream_url(scope, "ws"),
            additional_headers=_forward_headers(scope),
            subprotocols=_subprotocols(scope),
            max_size=None,
        ) as upstream:
            accept: dict = {"type": "websocket.accept"}
            if upstream.subprotocol:
                accept["subprotocol"] = upstream.subprotocol
            await send(accept)

            async def client_to_upstream() -> None:
                while True:
                    incoming = await receive()
                    if incoming["type"] == "websocket.disconnect":
                        await upstream.close()
                        return
                    if incoming["type"] != "websocket.receive":
                        continue
                    if "text" in incoming and incoming["text"] is not None:
                        await upstream.send(incoming["text"])
                    elif "bytes" in incoming and incoming["bytes"] is not None:
                        await upstream.send(incoming["bytes"])

            async def upstream_to_client() -> None:
                async for data in upstream:
                    if isinstance(data, str):
                        await send({"type": "websocket.send", "text": data})
                    else:
                        await send({"type": "websocket.send", "bytes": data})

            done, pending = await asyncio.wait(
                [
                    asyncio.create_task(client_to_upstream()),
                    asyncio.create_task(upstream_to_client()),
                ],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            for task in done:
                task.result()
    except Exception:
        await send({"type": "websocket.close", "code": 1011})


async def app(scope, receive, send):
    kind = scope["type"]
    if kind == "lifespan":
        await _lifespan(receive, send)
    elif kind == "http":
        await _http(scope, receive, send)
    elif kind == "websocket":
        await _websocket(scope, receive, send)
