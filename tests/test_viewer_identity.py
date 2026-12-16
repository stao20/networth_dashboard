"""The stored Supabase id is the verified Grok Build viewer sub."""

import os
from pathlib import Path

from utils.auth import current_session
from utils.db import is_email_conflict, stored_profile
from utils.viewer import (
    close_verifier,
    encode_viewer_headers,
    node_binary,
    storage_session,
    verify_identity_headers,
    viewer_from_injected_headers,
)


def _person(sub: str = "user:100", *, stage: str = "production", kind: str = "person") -> dict:
    return {
        "verified": True,
        "kind": kind,
        "stage": stage,
        "sub": sub,
        "email": "person@example.com",
        "name": "Person",
    }


def test_stored_id_is_the_viewer_sub():
    session = storage_session(_person())
    assert session["reason"] == "ok"
    assert session["user_id"] == "user:100"
    assert session["email"] == "person@example.com"
    assert session["name"] == "Person"


def test_api_key_and_preview_are_not_stored():
    assert storage_session(_person(kind="key"))["user_id"] is None
    assert storage_session(_person(kind="key"))["reason"] == "not_person"
    assert storage_session(_person(stage="preview"))["user_id"] is None
    assert storage_session(_person(stage="preview"))["reason"] == "preview"
    assert storage_session({"verified": False, "reason": "missing_header"})["user_id"] is None


def test_injected_headers_round_trip_without_a_token():
    headers = dict(encode_viewer_headers(_person("user:100")))
    assert "token" not in headers
    assert all("eyJ" not in value for value in headers.values())
    restored = viewer_from_injected_headers(headers)
    assert storage_session(restored)["user_id"] == "user:100"


def test_empty_email_placeholder_does_not_contain_the_id():
    email, name = stored_profile("user:100", "  ", "  ")
    assert "user:100" not in email
    assert email.endswith("@users.invalid")
    assert name == "Signed-in user"
    assert stored_profile("user:100", "person@example.com", "Person") == (
        "person@example.com",
        "Person",
    )


def test_email_conflict_detector_ignores_other_errors():
    class Duplicate(Exception):
        def __init__(self):
            self.code = "23505"
            self.message = "duplicate key value"
            self.details = "Key (email) already exists."

    assert is_email_conflict(Duplicate())
    assert not is_email_conflict(RuntimeError("23505 users_pkey"))


def test_hosted_session_uses_sealed_viewer_only(monkeypatch):
    monkeypatch.setenv("CURSOR_APP_ID", "app-test")
    sealed = dict(encode_viewer_headers(_person()))
    monkeypatch.setattr("utils.auth._request_headers", lambda: sealed)

    def boom(_headers):
        raise AssertionError("injected viewer must not be verified again")

    monkeypatch.setattr("utils.auth.verify_identity_headers", boom)
    session = current_session()
    assert session["user_id"] == "user:100"
    assert session["name"] == "Person"


def test_unsigned_viewer_header_cannot_choose_an_id(monkeypatch):
    monkeypatch.delenv("CURSOR_APP_ID", raising=False)
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.setattr(
        "utils.auth._request_headers",
        lambda: {
            "x-networth-viewer-sub": "user%3A999",
            "x-networth-viewer-kind": "person",
            "x-networth-viewer-stage": "production",
        },
    )
    monkeypatch.setattr(
        "utils.auth.verify_identity_headers",
        lambda _headers: _person("user:100"),
    )
    assert current_session()["user_id"] == "user:100"


def test_unsigned_viewer_header_stays_signed_out_when_hosted(monkeypatch):
    monkeypatch.setenv("CURSOR_APP_ID", "app-test")
    monkeypatch.setattr(
        "utils.auth._request_headers",
        lambda: {"x-networth-viewer-sub": "user%3A999", "x-networth-viewer-kind": "person"},
    )

    def boom(_headers):
        raise AssertionError("a forged header must not be verified as a token")

    monkeypatch.setattr("utils.auth.verify_identity_headers", boom)
    assert current_session()["user_id"] is None


def test_non_ascii_seal_does_not_crash(monkeypatch):
    monkeypatch.setenv("CURSOR_APP_ID", "app-test")
    monkeypatch.setattr(
        "utils.auth._request_headers",
        lambda: {
            "x-networth-viewer-sub": "user%3A100",
            "x-networth-viewer-mac": "not-ascii-\u00e9",
        },
    )
    assert current_session()["user_id"] is None
    assert viewer_from_injected_headers(
        {"x-networth-viewer-sub": "user%3A100", "x-networth-viewer-mac": "not-ascii-\u00e9"}
    ) == {"verified": False, "reason": "bad_seal"}


def test_seal_key_is_reused_from_a_private_file(tmp_path, monkeypatch):
    from utils import viewer

    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    path = directory / "seal"
    monkeypatch.setattr(viewer, "_SEAL_PATH", path)
    first = viewer._read_seal_key()
    second = viewer._read_seal_key()
    assert first == second
    assert len(first) == 32
    assert path.stat().st_mode & 0o777 == 0o600


def test_short_seal_file_is_replaced_with_one_shared_key(tmp_path, monkeypatch):
    from utils import viewer

    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    path = directory / "seal"
    path.write_bytes(b"short")
    os.chmod(path, 0o600)
    monkeypatch.setattr(viewer, "_SEAL_PATH", path)
    first = viewer._read_seal_key()
    second = viewer._read_seal_key()
    assert first == second == path.read_bytes()
    assert len(first) == 32


def test_node_runtime_is_packaged():
    import nodejs_wheel.executable  # noqa: F401

    assert node_binary()


def test_hosted_without_header_does_not_invent_a_viewer(monkeypatch):
    monkeypatch.setenv("CURSOR_APP_ID", "app-test")
    monkeypatch.setattr("utils.auth._request_headers", lambda: {})

    def boom(_headers):
        raise AssertionError("hosted app must not invent a viewer")

    monkeypatch.setattr("utils.auth.verify_identity_headers", boom)
    assert current_session()["user_id"] is None


def test_helper_maps_local_viewer_without_returning_a_token(monkeypatch):
    monkeypatch.delenv("CURSOR_APP_ID", raising=False)
    monkeypatch.delenv("VERCEL", raising=False)
    close_verifier()
    viewer = verify_identity_headers({})
    assert viewer["verified"] is True
    assert viewer["kind"] == "person"
    assert viewer["sub"] == "user:dev"
    assert "token" not in viewer
    assert "claims" not in viewer
    assert storage_session(viewer)["user_id"] == viewer["sub"]
    close_verifier()


def test_dashboard_does_not_start_streamlit_google_auth():
    text = "\n".join(path.read_text() for path in Path("src").rglob("*.py"))
    assert "st.login" not in text
    assert "st.logout" not in text
    assert "Login with Google" not in text
