"""The host entrypoint is an ASGI app in front of the Streamlit dashboard."""

import ast
from pathlib import Path

import httpx
import pytest

from app import (
    _forward_headers,
    _response_header_pairs,
    _subprotocols,
    app,
    _port_open,
    materialize_secrets,
)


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
def test_asgi_app_proxies_homepage():
    import anyio

    async def _get():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get("/")

    response = anyio.run(_get)
    assert response.status_code == 200
    assert "streamlit" in response.text.lower()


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
    assert headers["Host"] == "127.0.0.1:8501"
    assert headers["cookie"] == "session=1"


def test_websocket_subprotocol_defaults_to_streamlit():
    assert _subprotocols({"headers": []}) == ["streamlit"]
    assert _subprotocols(
        {"headers": [(b"sec-websocket-protocol", b"streamlit, other")]}
    ) == ["streamlit", "other"]


def test_materialize_secrets_writes_existing_field_names(tmp_path):
    wrote = materialize_secrets(
        tmp_path,
        {"SUPABASE_URL": "https://example.supabase.co", "SUPABASE_JWT_SECRET": "s3cret"},
    )
    assert wrote
    text = (tmp_path / ".streamlit" / "secrets.toml").read_text()
    assert "[supabase]" in text
    assert 'url = "https://example.supabase.co"' in text
    assert 'jwt_secret = "s3cret"' in text
    assert not materialize_secrets(tmp_path, {"SUPABASE_URL": "other"})
