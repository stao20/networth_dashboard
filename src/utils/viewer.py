"""Map a verified Grok Build viewer to the id stored with Supabase rows.

The signature check lives in ``cursor/identity.js``. This module does not
reimplement it. It also never returns the raw token.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import queue
import secrets
import shutil
import stat
import subprocess
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import quote, unquote

ROOT = Path(__file__).resolve().parents[2]
_WORKER = ROOT / "scripts" / "viewer_worker.mjs"

_VIEWER_SUB = "x-networth-viewer-sub"
_VIEWER_EMAIL = "x-networth-viewer-email"
_VIEWER_NAME = "x-networth-viewer-name"
_VIEWER_KIND = "x-networth-viewer-kind"
_VIEWER_STAGE = "x-networth-viewer-stage"
_VIEWER_MAC = "x-networth-viewer-mac"
_SEAL_FIELDS = (
    _VIEWER_SUB,
    _VIEWER_EMAIL,
    _VIEWER_NAME,
    _VIEWER_KIND,
    _VIEWER_STAGE,
)
# A private directory named for this user. Another account cannot plant the key.
def _same_user(uid: int) -> bool:
    getuid = getattr(os, "getuid", None)
    if getuid is None:
        return True
    return uid == getuid()


def _user_mark() -> str:
    getuid = getattr(os, "getuid", None)
    if getuid is None:
        return "user"
    return str(getuid())


_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _default_seal_path() -> Path:
    directory = Path(tempfile.gettempdir()) / f"networth-viewer-{_user_mark()}"
    return directory / "seal"


_SEAL_PATH = _default_seal_path()


def _owned_private_dir(directory: Path) -> bool:
    try:
        info = directory.lstat()
    except OSError:
        return False
    return (
        stat.S_ISDIR(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and _same_user(info.st_uid)
        and (info.st_mode & 0o077) == 0
    )


def _prepare_seal_dir(path: Path) -> bool:
    directory = path.parent
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
        if not _owned_private_dir(directory):
            return False
        if directory.lstat().st_mode & 0o077:
            os.chmod(directory, 0o700)
    except OSError:
        return False
    return _owned_private_dir(directory)


def _read_owned_seal(path: Path) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or not _same_user(info.st_uid)
            or info.st_mode & 0o077
            or info.st_size != 32
        ):
            return None
        data = os.read(fd, 32)
    finally:
        os.close(fd)
    return data if len(data) == 32 else None


def _read_seal_key() -> bytes:
    """One 32-byte key for this user's processes. A planted file is ignored."""
    path = _SEAL_PATH
    if not _prepare_seal_dir(path):
        return secrets.token_bytes(32)
    existing = _read_owned_seal(path)
    if existing is not None:
        return existing
    key = secrets.token_bytes(32)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        fd = os.open(
            tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _NOFOLLOW, 0o600
        )
        try:
            if os.write(fd, key) != len(key):
                raise OSError("short seal write")
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    settled = _read_owned_seal(path)
    return settled if settled is not None else key


_SEAL_KEY = _read_seal_key()


def hosted_runtime() -> bool:
    """True when the platform, not the local dev viewer, identifies people."""
    app_id = os.environ.get("CURSOR_APP_ID", "").strip()
    vercel = os.environ.get("VERCEL", "").strip()
    return bool(app_id or vercel)


def _bundled_node() -> str | None:
    try:
        from nodejs_wheel.executable import ROOT_DIR
    except ImportError:
        return None
    bin_dir = ROOT_DIR if os.name == "nt" else os.path.join(ROOT_DIR, "bin")
    name = "node.exe" if os.name == "nt" else "node"
    candidate = os.path.join(bin_dir, name)
    return candidate if os.path.isfile(candidate) else None


def node_binary() -> str | None:
    """Node used to run the identity helper. The wheel is the hosted copy."""
    bundled = _bundled_node()
    if bundled:
        return bundled
    return shutil.which("node")


def _public_view(data: object) -> dict:
    if not isinstance(data, dict) or data.get("verified") is not True:
        reason = data.get("reason") if isinstance(data, dict) else None
        return {
            "verified": False,
            "reason": reason if isinstance(reason, str) else "unverified",
        }
    sub = data.get("sub")
    if not isinstance(sub, str) or not sub:
        return {"verified": False, "reason": "unverified"}
    email = data.get("email") if isinstance(data.get("email"), str) else ""
    name = data.get("name") if isinstance(data.get("name"), str) else ""
    kind = data.get("kind") if data.get("kind") in ("person", "key") else ""
    stage = "preview" if data.get("stage") == "preview" else "production"
    return {
        "verified": True,
        "sub": sub,
        "email": email,
        "name": name,
        "kind": kind,
        "stage": stage,
    }


class _Verifier:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._lines: queue.Queue = queue.Queue()

    def _stop(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            proc.kill()
        except OSError:
            pass

    def _ensure(self) -> subprocess.Popen | None:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._stop()
        node = node_binary()
        if node is None or not _WORKER.is_file():
            return None
        lines: queue.Queue = queue.Queue()
        proc = subprocess.Popen(
            [node, str(_WORKER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=str(ROOT),
            text=True,
            bufsize=1,
        )
        threading.Thread(target=_read_stdout, args=(proc, lines), daemon=True).start()
        self._proc = proc
        self._lines = lines
        return proc

    def request(self, headers: Mapping[str, str]) -> dict:
        with self._lock:
            proc = self._ensure()
            if proc is None or proc.stdin is None:
                return {"verified": False, "reason": "verifier_unavailable"}
            try:
                proc.stdin.write(json.dumps(dict(headers)) + "\n")
                proc.stdin.flush()
                line = self._lines.get(timeout=20)
            except Exception:
                self._stop()
                return {"verified": False, "reason": "verifier_failed"}
            if not line:
                self._stop()
                return {"verified": False, "reason": "verifier_failed"}
            try:
                return _public_view(json.loads(line))
            except json.JSONDecodeError:
                self._stop()
                return {"verified": False, "reason": "verifier_failed"}


def _read_stdout(proc: subprocess.Popen, lines: queue.Queue) -> None:
    try:
        if proc.stdout is None:
            return
        for line in proc.stdout:
            lines.put(line)
    finally:
        lines.put(None)


_verifier = _Verifier()


def close_verifier() -> None:
    """Stop the helper process so the next call sees the current environment."""
    with _verifier._lock:
        _verifier._stop()


def _identity_headers(headers: Mapping[str, str]) -> dict[str, str]:
    allowed: dict[str, str] = {}
    for key, value in headers.items():
        lower = str(key).lower()
        if lower in ("x-cursor-identity", "x-cursor-identity-v2") and isinstance(value, str) and value:
            allowed[lower] = value
    return allowed


def verify_identity_headers(headers: Mapping[str, str]) -> dict:
    """Verify identity headers with the generated helper. No token is returned."""
    allowed = _identity_headers(headers)
    if not allowed and hosted_runtime():
        return {"verified": False, "reason": "missing_header"}
    return _verifier.request(allowed)


def storage_session(viewer: Mapping) -> dict:
    """The id written to Supabase is the viewer's sub, for a signed-in person.

    Preview traffic and API keys are not stored against production rows.
    """
    empty = {"user_id": None, "email": "", "name": "", "reason": "unverified"}
    if not viewer or viewer.get("verified") is not True:
        return empty
    if viewer.get("kind") != "person":
        return {**empty, "reason": "not_person"}
    if viewer.get("stage") == "preview":
        return {**empty, "reason": "preview"}
    sub = viewer.get("sub")
    if not isinstance(sub, str) or not sub:
        return empty
    email = viewer.get("email") if isinstance(viewer.get("email"), str) else ""
    name = viewer.get("name") if isinstance(viewer.get("name"), str) else ""
    return {"user_id": sub, "email": email, "name": name, "reason": "ok"}


def _seal(pairs: list[tuple[str, str]]) -> str:
    payload = "\n".join(f"{key}={value}" for key, value in pairs).encode()
    return hmac.new(_SEAL_KEY, payload, hashlib.sha256).hexdigest()


def encode_viewer_headers(viewer: Mapping) -> list[tuple[str, str]]:
    """Loopback-only headers. Values are quoted, sealed, and omit the token."""
    if not viewer or viewer.get("verified") is not True:
        return []
    sub = viewer.get("sub")
    if not isinstance(sub, str) or not sub:
        return []
    email = viewer.get("email") if isinstance(viewer.get("email"), str) else ""
    name = viewer.get("name") if isinstance(viewer.get("name"), str) else ""
    kind = viewer.get("kind") if isinstance(viewer.get("kind"), str) else ""
    stage = "preview" if viewer.get("stage") == "preview" else "production"
    pairs = [
        (_VIEWER_SUB, quote(sub, safe="")),
        (_VIEWER_EMAIL, quote(email, safe="")),
        (_VIEWER_NAME, quote(name, safe="")),
        (_VIEWER_KIND, quote(kind, safe="")),
        (_VIEWER_STAGE, stage),
    ]
    return [*pairs, (_VIEWER_MAC, _seal(pairs))]


def _seals_match(given: str, expected: str) -> bool:
    try:
        return hmac.compare_digest(given.encode("ascii"), expected.encode("ascii"))
    except (UnicodeEncodeError, TypeError):
        return False


def viewer_from_injected_headers(headers: Mapping[str, str]) -> dict:
    """Accept viewer headers only when they carry this app's seal."""
    lowered = {str(key).lower(): str(value) for key, value in headers.items()}
    pairs = [(name, lowered.get(name, "")) for name in _SEAL_FIELDS]
    given = lowered.get(_VIEWER_MAC, "")
    if not given or not _seals_match(given, _seal(pairs)):
        return {"verified": False, "reason": "bad_seal"}
    sub = unquote(lowered.get(_VIEWER_SUB, ""))
    if not sub:
        return {"verified": False, "reason": "missing_header"}
    return {
        "verified": True,
        "sub": sub,
        "email": unquote(lowered.get(_VIEWER_EMAIL, "")),
        "name": unquote(lowered.get(_VIEWER_NAME, "")),
        "kind": unquote(lowered.get(_VIEWER_KIND, "")),
        "stage": "preview" if lowered.get(_VIEWER_STAGE) == "preview" else "production",
    }


def upstream_viewer_headers(headers: Mapping[str, str]) -> list[tuple[str, str]]:
    return encode_viewer_headers(verify_identity_headers(headers))
