"""The host entrypoint is a WSGI app in front of the Streamlit dashboard."""

import ast
import io
import socket
import threading
import time
from pathlib import Path

import httpx
import pytest

from app import (
    _forward_headers,
    _response_header_pairs,
    _same_site_request,
    _subprotocols,
    _upstream_headers,
    app,
    _port_open,
    materialize_secrets,
)


def test_inprocess_dashboard_answers_health():
    import threading
    import urllib.request

    from app import _run_streamlit, _servers

    port = 8516
    thread = threading.Thread(
        target=_run_streamlit, kwargs={"port": port}, daemon=True
    )
    thread.start()
    deadline = time.time() + 30
    body = b""
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/_stcore/health", timeout=1
            ) as response:
                body = response.read()
                status = response.status
            break
        except Exception:
            time.sleep(0.2)
    else:
        raise AssertionError("in-process dashboard did not answer")
    assert status == 200
    assert body.strip() == b"ok"
    if _servers:
        _servers[-1].stop()


def test_module_exports_top_level_app():
    source = Path("src/app.py").read_text()
    tree = ast.parse(source)
    names = {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert "app" in names


@pytest.mark.skipif(not _port_open(), reason="dashboard is not listening")
def test_wsgi_app_proxies_homepage():
    transport = httpx.WSGITransport(app=app)
    with httpx.Client(transport=transport, base_url="http://test") as client:
        response = client.get("/")
    assert response.status_code == 200
    assert "streamlit" in response.text.lower()
    assert "/_stcore/http-bridge/open" in response.text


def _bridge_call(path, body=b"", headers=None):
    captured = {}

    def start_response(status, response_headers):
        captured["status"] = status
        captured["headers"] = response_headers

    environ = {
        "PATH_INFO": path,
        "QUERY_STRING": "",
        "REQUEST_METHOD": "POST",
        "CONTENT_LENGTH": str(len(body)),
        "wsgi.input": io.BytesIO(body),
    }
    for name, value in (headers or {}).items():
        environ["HTTP_" + name.upper().replace("-", "_")] = value
    payload = b"".join(app(environ, start_response))
    return captured["status"], payload


def test_bridge_refuses_another_site_and_keeps_login_cookie():
    status, _ = _bridge_call(
        "/_stcore/http-bridge/open",
        b"streamlit",
        headers={"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"},
    )
    assert status.startswith("403")
    headers = _upstream_headers("session=1")
    assert headers["Cookie"] == "session=1"
    assert headers["Origin"].startswith("http://127.0.0.1:")
    assert _same_site_request({"HTTP_SEC_FETCH_SITE": "same-origin"})
    assert not _same_site_request({"HTTP_SEC_FETCH_SITE": "cross-site"})


@pytest.mark.skipif(not _port_open(), reason="dashboard is not listening")
def test_http_bridge_opens_upstream_websocket():
    status, payload = _bridge_call(
        "/_stcore/http-bridge/open",
        b"streamlit",
        headers={"Sec-Fetch-Site": "same-origin"},
    )
    assert status.startswith("200"), status
    bridge_id = payload.decode().strip()
    assert bridge_id
    closed, _ = _bridge_call(
        "/_stcore/http-bridge/close",
        headers={"X-Bridge-Id": bridge_id, "Sec-Fetch-Site": "same-origin"},
    )
    assert closed.startswith("204")


@pytest.mark.skipif(not _port_open(), reason="dashboard is not listening")
def test_wsgi_websocket_bridge_returns_switching_protocols():
    client, server = socket.socketpair()
    client.settimeout(8)
    environ = {
        "PATH_INFO": "/_stcore/stream",
        "QUERY_STRING": "",
        "REQUEST_METHOD": "GET",
        "HTTP_UPGRADE": "websocket",
        "HTTP_CONNECTION": "Upgrade",
        "HTTP_SEC_WEBSOCKET_KEY": "dGhlIHNhbXBsZSBub25jZQ==",
        "HTTP_SEC_WEBSOCKET_VERSION": "13",
        "HTTP_SEC_WEBSOCKET_PROTOCOL": "streamlit",
        "wsgi.input": None,
        "werkzeug.socket": server,
    }

    def _start_response(status, headers):
        raise AssertionError(f"websocket bridge used HTTP {status}")

    worker = threading.Thread(target=lambda: app(environ, _start_response), daemon=True)
    worker.start()
    data = b""
    try:
        while b"\r\n\r\n" not in data:
            data += client.recv(4096)
    finally:
        client.close()
    worker.join(timeout=8)
    status_line = data.split(b"\r\n", 1)[0]
    assert status_line.startswith(b"HTTP/1.1 101")
    assert b"streamlit" in data.lower()


def test_response_headers_keep_every_set_cookie():
    class Headers:
        raw = [
            (b"set-cookie", b"a=1"),
            (b"set-cookie", b"b=2"),
            (b"content-type", b"text/html"),
            (b"transfer-encoding", b"chunked"),
        ]

    pairs = _response_header_pairs(type("R", (), {"headers": Headers})())
    assert pairs == [
        (b"set-cookie", b"a=1"),
        (b"set-cookie", b"b=2"),
        (b"content-type", b"text/html"),
    ]


def test_upstream_origin_matches_loopback_host():
    scope = {
        "headers": [
            (b"origin", b"https://example.com"),
            (b"host", b"example.com"),
            (b"cookie", b"session=1"),
        ]
    }
    headers = dict(_forward_headers(scope))
    assert headers["Origin"] == "http://127.0.0.1:8501"
    assert "Host" not in headers
    assert "host" not in headers
    assert headers["cookie"] == "session=1"


def test_websocket_subprotocol_defaults_to_streamlit():
    assert _subprotocols({"headers": []}) == ["streamlit"]
    assert _subprotocols(
        {"headers": [(b"sec-websocket-protocol", b"streamlit, other")]}
    ) == ["streamlit", "other"]


def test_materialize_secrets_writes_existing_field_names(tmp_path):
    root = tmp_path / "app"
    root.mkdir()
    path = materialize_secrets(
        root,
        {"SUPABASE_URL": "https://example.supabase.co", "SUPABASE_JWT_SECRET": "s3cret"},
    )
    assert path == root / ".streamlit" / "secrets.toml"
    text = path.read_text()
    assert "[supabase]" in text
    assert 'url = "https://example.supabase.co"' in text
    assert 'jwt_secret = "s3cret"' in text
    assert materialize_secrets(root, {"SUPABASE_URL": "other"}) is None


def test_cookie_secret_is_stable_across_instances(tmp_path):
    env = {
        "STREAMLIT_AUTH_CLIENT_ID": "client",
        "STREAMLIT_AUTH_CLIENT_SECRET": "client-secret",
    }
    first = materialize_secrets(tmp_path / "a", env, fallback_dir=tmp_path / "fa")
    second = materialize_secrets(tmp_path / "b", env, fallback_dir=tmp_path / "fb")
    assert first is not None and second is not None
    assert "cookie_secret" in first.read_text()
    assert first.read_text() == second.read_text()


def test_secrets_use_fallback_dir_when_project_dir_is_not_writable(tmp_path):
    root = tmp_path / "app"
    locked = root / ".streamlit"
    locked.mkdir(parents=True)
    locked.chmod(0o555)
    fallback = tmp_path / "fallback"
    path = materialize_secrets(
        root,
        {"SUPABASE_URL": "https://example.supabase.co"},
        fallback_dir=fallback,
    )
    assert path is not None
    assert path.is_relative_to(fallback)
    assert "[supabase]" in path.read_text()
