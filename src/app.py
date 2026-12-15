"""Host entrypoint for the Streamlit dashboard.

The pages stay the Streamlit app started from ``src/homepage.py``. This module
only exposes the ASGI ``app`` the host loads, and forwards each request to that
local Streamlit server.
"""

from __future__ import annotations

import asyncio
import socket
import subprocess
import sys
import threading
import time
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
_process: subprocess.Popen | None = None


def _port_open() -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.2)
        return sock.connect_ex((_HOST, _PORT)) == 0


def ensure_streamlit() -> None:
    """Start the dashboard if it is not already listening."""
    global _process
    with _lock:
        if _port_open():
            return
        if _process is not None and _process.poll() is None:
            pass
        else:
            _process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "streamlit",
                    "run",
                    str(SCRIPT),
                    "--server.address",
                    _HOST,
                    "--server.port",
                    str(_PORT),
                    "--server.headless",
                    "true",
                    "--browser.gatherUsageStats",
                    "false",
                ],
                cwd=str(ROOT),
            )
    limit = time.time() + _START_TIMEOUT_S
    while time.time() < limit:
        if _port_open():
            return
        if _process is not None and _process.poll() is not None:
            raise RuntimeError("The dashboard process exited before it started listening.")
        time.sleep(0.2)
    raise RuntimeError("The dashboard did not start listening in time.")


def _upstream_url(scope, scheme: str) -> str:
    path = scope.get("path") or "/"
    query = scope.get("query_string") or b""
    url = f"{scheme}://{_HOST}:{_PORT}{path}"
    if query:
        url += "?" + query.decode("latin1")
    return url


def _forward_headers(scope) -> list[tuple[str, str]]:
    headers = []
    for key, value in scope.get("headers") or []:
        if key.lower() in _HOP_BY_HOP or key.lower().startswith(b"sec-websocket"):
            continue
        headers.append((key.decode("latin1"), value.decode("latin1")))
    return headers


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
    response_headers = [
        (key.encode("latin1"), value.encode("latin1"))
        for key, value in response.headers.items()
        if key.lower().encode("latin1") not in _HOP_BY_HOP
    ]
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
            max_size=None,
        ) as upstream:
            await send({"type": "websocket.accept"})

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
