"""The hosted build keeps the Node binary and drops the unused Node tree."""

import importlib.util
import stat
from pathlib import Path


def _load():
    path = Path("scripts/slim_hosted_python.py")
    spec = importlib.util.spec_from_file_location("slim_hosted_python", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_slim_keeps_node_and_removes_headers(tmp_path):
    package = tmp_path / "lib" / "python3.13" / "site-packages" / "nodejs_wheel"
    binary = package / "bin" / "node"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"#!/bin/sh\n")
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    (package / "include" / "node").mkdir(parents=True)
    (package / "include" / "node" / "v8.h").write_text("header", encoding="utf-8")
    (package / "lib" / "node_modules" / "npm").mkdir(parents=True)
    (package / "lib" / "node_modules" / "npm" / "index.js").write_text(
        "module", encoding="utf-8"
    )
    (package / "share" / "doc").mkdir(parents=True)

    _load().slim(tmp_path)

    assert binary.is_file()
    assert not (package / "include").exists()
    assert not (package / "lib").exists()
    assert not (package / "share").exists()
