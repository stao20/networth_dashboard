"""Drop Node headers and npm files the hosted function does not run.

The identity helper only needs the node binary. The C headers and the
bundled npm tree are what push the Python function over the host size limit.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path


def _venv_roots() -> list[Path]:
    roots: list[Path] = []
    for key in ("VERCEL_PYTHON_VENV_PATH", "VIRTUAL_ENV"):
        value = os.environ.get(key, "").strip()
        if value:
            roots.append(Path(value))
    roots.append(Path.cwd() / ".venv")
    seen: set[Path] = set()
    unique: list[Path] = []
    for root in roots:
        resolved = root.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        unique.append(root)
    return unique


def _node_packages(root: Path) -> list[Path]:
    lib = root / "lib"
    if not lib.is_dir():
        return []
    return [
        path
        for path in lib.glob("python*/site-packages/nodejs_wheel")
        if path.is_dir()
    ]


def slim(root: Path) -> None:
    for package in _node_packages(root):
        for name in ("include", "lib", "share"):
            target = package / name
            if target.exists():
                shutil.rmtree(target)
        binary = package / "bin" / "node"
        if binary.is_file():
            try:
                subprocess.run(
                    ["strip", "--strip-unneeded", str(binary)],
                    check=False,
                    capture_output=True,
                )
            except OSError:
                pass


def main() -> None:
    for root in _venv_roots():
        if root.is_dir():
            slim(root)


if __name__ == "__main__":
    main()
