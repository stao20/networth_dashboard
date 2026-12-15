"""The host entrypoint is an ASGI app in front of the Streamlit dashboard."""

import ast
from pathlib import Path

import httpx
import pytest

from app import app, _port_open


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
