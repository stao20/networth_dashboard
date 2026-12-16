"""Signed-in viewer for dashboard writes.

On the hosted app the stored user id is the Grok Build viewer's sub.
Streamlit Google login is not used.
"""

from __future__ import annotations

import streamlit as st

from utils.viewer import (
    hosted_runtime,
    storage_session,
    verify_identity_headers,
    viewer_from_injected_headers,
)


def _request_headers() -> dict[str, str]:
    try:
        raw = st.context.headers
        return {str(key).lower(): str(value) for key, value in raw.items()}
    except Exception:
        return {}


def current_session() -> dict:
    """Return the viewer id to store, or no id when the viewer is not a person.

    Injected viewer headers count only when this process sealed them. A client
    that opens Streamlit directly cannot choose the id.
    """
    headers = _request_headers()
    if headers.get("x-networth-viewer-sub"):
        session = storage_session(viewer_from_injected_headers(headers))
        if session["user_id"] is not None or hosted_runtime():
            return session
    if hosted_runtime():
        return storage_session({"verified": False, "reason": "missing_header"})
    return storage_session(verify_identity_headers({}))


def signed_out_message(session: dict) -> str:
    if session.get("reason") == "preview":
        return "This preview does not use the live dashboard data."
    if session.get("reason") == "not_person":
        return "Open this dashboard in the browser while signed in."
    return "Sign in with Grok Build to use this dashboard."


def display_name(session: dict) -> str:
    name = session.get("name") if isinstance(session.get("name"), str) else ""
    name = name.strip()
    return name or "Signed-in user"
