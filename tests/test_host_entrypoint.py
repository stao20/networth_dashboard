"""The host entrypoint is a WSGI app in front of the Streamlit dashboard."""

import ast
import io
import socket
import threading
import time
import tomllib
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


def test_stream_polyfill_pins_requests_to_one_instance():
    from app import _inject_stream_polyfill, _POLYFILL

    script = _POLYFILL.decode("utf-8")
    assert "x-vercel-affinity-id" in script
    assert "sessionStorage" in script
    html = _inject_stream_polyfill(b"<html><head></head></html>", "text/html")
    assert b"x-vercel-affinity-id" in html


def test_stream_polyfill_retries_requests_to_the_bridge():
    from app import _POLYFILL

    script = _POLYFILL.decode("utf-8")
    for action in ("open", "recv", "send"):
        assert f'retryFetch("/_stcore/http-bridge/{action}"' in script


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


def test_upstream_drops_client_viewer_and_identity_token(monkeypatch):
    monkeypatch.setattr(
        "app._viewer_headers_for_scope",
        lambda _scope: [("x-networth-viewer-sub", "user%3A100")],
    )
    scope = {
        "headers": [
            (b"x-cursor-identity", b"raw-token"),
            (b"x-networth-viewer-sub", b"forged"),
            (b"cookie", b"session=1"),
        ]
    }
    stripped = {key.lower(): value for key, value in _forward_headers(scope)}
    assert "x-cursor-identity" not in stripped
    assert "x-networth-viewer-sub" not in stripped
    assert stripped["cookie"] == "session=1"

    forwarded = {
        key.lower(): value for key, value in _forward_headers(scope, include_viewer=True)
    }
    assert forwarded["x-networth-viewer-sub"] == "user%3A100"
    assert "raw-token" not in forwarded.values()
    assert "forged" not in forwarded.values()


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


_GOOGLE_ENV = {
    "STREAMLIT_AUTH_CLIENT_ID": "client-id",
    "STREAMLIT_AUTH_CLIENT_SECRET": 'sec"ret\\value',
    "STREAMLIT_AUTH_REDIRECT_URI": "https://example.test/oauth2callback",
    "STREAMLIT_AUTH_SERVER_METADATA_URL": (
        "https://accounts.google.com/.well-known/openid-configuration"
    ),
    "STREAMLIT_AUTH_COOKIE_SECRET": "cookie-secret",
}


def test_google_login_reads_named_provider_section(tmp_path):
    """st.login(\"google\") requires [auth.google], not only flat [auth] keys."""
    path = materialize_secrets(tmp_path / "app", _GOOGLE_ENV)
    assert path is not None
    parsed = tomllib.loads(path.read_text())
    auth = parsed["auth"]
    google = auth["google"]
    assert auth["redirect_uri"] == _GOOGLE_ENV["STREAMLIT_AUTH_REDIRECT_URI"]
    assert auth["cookie_secret"] == "cookie-secret"
    assert google["client_id"] == "client-id"
    assert google["client_secret"] == 'sec"ret\\value'
    assert google["server_metadata_url"] == _GOOGLE_ENV["STREAMLIT_AUTH_SERVER_METADATA_URL"]
    assert "redirect_uri" not in google
    assert "cookie_secret" not in google
    assert "providers" not in auth


_HOSTED_OAUTH_REDIRECT = "https://networth-dashboard.apps.grok.bot/oauth2callback"


def test_streamlit_cloud_redirect_uses_hosted_callback(tmp_path):
    env = {
        **_GOOGLE_ENV,
        "STREAMLIT_AUTH_REDIRECT_URI": (
            "https://networth-dashboard.streamlit.app/oauth2callback"
        ),
    }
    path = materialize_secrets(tmp_path / "app", env)
    assert path is not None
    parsed = tomllib.loads(path.read_text())
    assert parsed["auth"]["redirect_uri"] == _HOSTED_OAUTH_REDIRECT
    assert "streamlit.app" not in path.read_text()


def test_existing_streamlit_cloud_redirect_is_rewritten(tmp_path):
    root = tmp_path / "app"
    secrets = root / ".streamlit" / "secrets.toml"
    secrets.parent.mkdir(parents=True)
    secrets.write_text(
        "\n".join(
            [
                "[auth]",
                'redirect_uri = "https://networth-dashboard.streamlit.app/oauth2callback"',
                'cookie_secret = "already-set"',
                'client_id = "flat-id"',
                "",
                "[supabase]",
                'url = "https://example.supabase.co"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    assert materialize_secrets(root, _GOOGLE_ENV) is None
    parsed = tomllib.loads(secrets.read_text())
    assert parsed["auth"]["redirect_uri"] == _HOSTED_OAUTH_REDIRECT
    assert parsed["auth"]["cookie_secret"] == "already-set"
    assert parsed["auth"]["client_id"] == "flat-id"
    assert parsed["supabase"]["url"] == "https://example.supabase.co"
    assert "streamlit.app" not in secrets.read_text()


def test_existing_flat_auth_gains_google_provider_once(tmp_path):
    root = tmp_path / "app"
    secrets = root / ".streamlit" / "secrets.toml"
    secrets.parent.mkdir(parents=True)
    secrets.write_text(
        "\n".join(
            [
                "[supabase]",
                'url = "https://example.supabase.co"',
                "",
                "[auth]",
                'redirect_uri = "https://example.test/oauth2callback"',
                'cookie_secret = "already-set"',
                'client_id = "flat-id"',
                'client_secret = "flat-secret"',
                (
                    "server_metadata_url = "
                    '"https://accounts.google.com/.well-known/openid-configuration"'
                ),
                "",
            ]
        ),
        encoding="utf-8",
    )
    assert materialize_secrets(root, _GOOGLE_ENV) is None
    assert materialize_secrets(root, _GOOGLE_ENV) is None
    parsed = tomllib.loads(secrets.read_text())
    assert parsed["supabase"]["url"] == "https://example.supabase.co"
    assert parsed["auth"]["client_id"] == "flat-id"
    assert parsed["auth"]["cookie_secret"] == "already-set"
    assert parsed["auth"]["google"]["client_id"] == "client-id"
    assert secrets.read_text().count("[auth.google]") == 1


def test_unreadable_secrets_file_is_left_unchanged(tmp_path):
    root = tmp_path / "app"
    secrets = root / ".streamlit" / "secrets.toml"
    secrets.parent.mkdir(parents=True)
    original = "this is not toml [\n"
    secrets.write_text(original, encoding="utf-8")
    assert materialize_secrets(root, _GOOGLE_ENV) is None
    assert secrets.read_text(encoding="utf-8") == original


def test_existing_google_provider_is_not_replaced(tmp_path):
    root = tmp_path / "app"
    secrets = root / ".streamlit" / "secrets.toml"
    secrets.parent.mkdir(parents=True)
    original = "\n".join(
        [
            "[auth]",
            'redirect_uri = "https://example.test/oauth2callback"',
            'cookie_secret = "cookie"',
            "",
            "[auth.google]",
            'client_id = "file-id"',
            'client_secret = "file-secret"',
            (
                "server_metadata_url = "
                '"https://accounts.google.com/.well-known/openid-configuration"'
            ),
            "",
        ]
    )
    secrets.write_text(original, encoding="utf-8")
    assert materialize_secrets(root, _GOOGLE_ENV) is None
    assert secrets.read_text() == original


def test_streamlit_accepts_materialized_google_provider(tmp_path):
    pytest.importorskip("streamlit")
    from streamlit import config
    from streamlit.auth_util import validate_auth_credentials
    from streamlit.runtime.secrets import secrets_singleton

    path = materialize_secrets(tmp_path / "app", _GOOGLE_ENV)
    assert path is not None
    previous = config.get_option("secrets.files")
    secrets_singleton._reset()
    config.set_option("secrets.files", [str(path)])
    try:
        validate_auth_credentials("google")
        validate_auth_credentials("default")
    finally:
        secrets_singleton._reset()
        config.set_option("secrets.files", previous)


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
