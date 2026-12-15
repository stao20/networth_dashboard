"""Login tokens are signed JWTs. The anon API key must not be the service role."""

import base64
import hashlib
import hmac
import json
from pathlib import Path

import httpx
import pytest

from utils.db import _current_user_id, anon_api_key, jwt_role, mint_user_jwt
from utils.db import _UserJwtAuth


def _payload(token: str) -> dict:
    part = token.split(".")[1]
    part += "=" * (-len(part) % 4)
    return json.loads(base64.urlsafe_b64decode(part))


def _sign(signing_input: str, secret: str) -> str:
    return base64.urlsafe_b64encode(
        hmac.new(secret.encode(), signing_input.encode(), hashlib.sha256).digest()
    ).rstrip(b"=").decode("ascii")


def test_mint_user_jwt_is_signed_for_authenticated_role():
    secret = "test-jwt-secret"
    token = mint_user_jwt("google-sub-1", secret, now=1_700_000_000)
    header_b64, payload_b64, signature = token.split(".")
    assert _sign(f"{header_b64}.{payload_b64}", secret) == signature
    claims = _payload(token)
    assert claims["sub"] == "google-sub-1"
    assert claims["role"] == "authenticated"
    assert claims["aud"] == "authenticated"
    assert jwt_role(token) == "authenticated"


def test_anon_api_key_rejects_service_role():
    service = mint_user_jwt("ignored", "secret", now=1)
    # Rewrite the role claim without a valid signature; role detection only reads it.
    payload = _payload(service)
    payload["role"] = "service_role"
    part = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    fake = f"hdr.{part}.sig"
    with pytest.raises(ValueError, match="anon key"):
        anon_api_key({"key": fake})


def test_anon_api_key_prefers_anon_key():
    anon = mint_user_jwt("visitor", "secret", now=1)
    assert anon_api_key({"key": "service-looking", "anon_key": anon}) == anon


def test_request_auth_sends_bearer_token_for_current_user():
    secret = "test-jwt-secret"
    token_ctx = _current_user_id.set("google-sub-9")
    try:
        request = httpx.Request("GET", "https://example.supabase.co/rest/v1/accounts")
        sent = next(_UserJwtAuth(secret).auth_flow(request))
    finally:
        _current_user_id.reset(token_ctx)
    authorization = sent.headers["Authorization"]
    assert authorization.startswith("Bearer ")
    assert _payload(authorization.removeprefix("Bearer "))["sub"] == "google-sub-9"
    assert "x-app-user-id" not in {name.lower() for name in sent.headers}


def test_shipped_rls_sql_does_not_trust_an_unsigned_header():
    sql = "\n".join(
        path.read_text()
        for path in Path("supabase/migrations").glob("*.sql")
    )
    assert "x-app-user-id" not in sql
    assert "request.headers" not in sql
