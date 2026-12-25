from __future__ import annotations

import base64
import json
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient

from cf_access import CloudflareAccessError, CloudflareAccessVerifier, build_verifier_from_env
import server


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _int_to_b64url(value: int) -> str:
    length = (value.bit_length() + 7) // 8
    return _b64url(value.to_bytes(length, "big"))


def _make_rsa_keypair(kid: str = "key-1"):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_numbers = private_key.public_key().public_numbers()
    jwk = {
        "kty": "RSA",
        "kid": kid,
        "alg": "RS256",
        "use": "sig",
        "n": _int_to_b64url(pub_numbers.n),
        "e": _int_to_b64url(pub_numbers.e),
    }
    return private_key, jwk


def _sign_jwt(
    private_key: rsa.RSAPrivateKey,
    payload: dict,
    *,
    kid: str = "key-1",
    alg: str = "RS256",
) -> str:
    header_b64 = _b64url(json.dumps({"alg": alg, "typ": "JWT", "kid": kid}).encode("utf-8"))
    payload_b64 = _b64url(json.dumps(payload).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    sig = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{header_b64}.{payload_b64}.{_b64url(sig)}"


def test_build_verifier_from_env_disabled_when_unset(monkeypatch) -> None:
    monkeypatch.delenv("AIRQMON_CF_ACCESS_TEAM_DOMAIN", raising=False)
    monkeypatch.delenv("AIRQMON_CF_ACCESS_AUD", raising=False)

    assert build_verifier_from_env() is None


def test_build_verifier_from_env_fails_closed_on_partial_or_insecure_config(monkeypatch) -> None:
    monkeypatch.setenv("AIRQMON_CF_ACCESS_TEAM_DOMAIN", "https://team.cloudflareaccess.com")
    monkeypatch.delenv("AIRQMON_CF_ACCESS_AUD", raising=False)
    with pytest.raises(RuntimeError):
        build_verifier_from_env()

    monkeypatch.setenv("AIRQMON_CF_ACCESS_TEAM_DOMAIN", "http://team.cloudflareaccess.com")
    monkeypatch.setenv("AIRQMON_CF_ACCESS_AUD", "aud-123")
    with pytest.raises(RuntimeError):
        build_verifier_from_env()


def test_verifier_accepts_valid_rs256_token_and_caches_jwks() -> None:
    private_key, jwk = _make_rsa_keypair("kid-a")
    fetch_calls = 0

    def fake_fetch(url: str) -> dict:
        nonlocal fetch_calls
        fetch_calls += 1
        assert url == "https://team.cloudflareaccess.com/cdn-cgi/access/certs"
        return {"keys": [jwk]}

    verifier = CloudflareAccessVerifier(
        team_domain="https://team.cloudflareaccess.com/",
        audience="aud-xyz",
        fetch_jwks=fake_fetch,
        now_fn=lambda: 1_000.0,
    )
    token = _sign_jwt(
        private_key,
        {
            "iss": "https://team.cloudflareaccess.com",
            "aud": ["aud-xyz"],
            "exp": 1_500,
            "nbf": 900,
            "email": "user@example.com",
        },
        kid="kid-a",
    )

    claims = verifier.verify_token(token)
    assert claims["email"] == "user@example.com"
    assert verifier.verify_token(token)["email"] == "user@example.com"
    assert fetch_calls == 1


def test_verifier_rejects_expired_wrong_aud_wrong_iss_bad_alg_and_tampered_tokens() -> None:
    private_key, jwk = _make_rsa_keypair("kid-a")
    other_key, _ = _make_rsa_keypair("kid-a")
    verifier = CloudflareAccessVerifier(
        team_domain="https://team.cloudflareaccess.com",
        audience="aud-xyz",
        fetch_jwks=lambda _url: {"keys": [jwk]},
        now_fn=lambda: 2_000.0,
    )

    bad_tokens = [
        "not-a-jwt",
        _sign_jwt(
            private_key,
            {"iss": "https://team.cloudflareaccess.com", "aud": ["aud-xyz"], "exp": 1_900},
            kid="kid-a",
        ),
        _sign_jwt(
            private_key,
            {"iss": "https://team.cloudflareaccess.com", "aud": ["aud-xyz"], "exp": 2_500, "nbf": 2_200},
            kid="kid-a",
        ),
        _sign_jwt(
            private_key,
            {"iss": "https://team.cloudflareaccess.com", "aud": ["wrong-aud"], "exp": 2_500},
            kid="kid-a",
        ),
        _sign_jwt(
            private_key,
            {"iss": "https://evil.cloudflareaccess.com", "aud": ["aud-xyz"], "exp": 2_500},
            kid="kid-a",
        ),
        _sign_jwt(
            private_key,
            {"iss": "https://team.cloudflareaccess.com", "aud": ["aud-xyz"], "exp": 2_500},
            kid="kid-a",
            alg="none",
        ),
        _sign_jwt(
            other_key,
            {"iss": "https://team.cloudflareaccess.com", "aud": ["aud-xyz"], "exp": 2_500},
            kid="kid-a",
        ),
    ]

    for token in bad_tokens:
        with pytest.raises(CloudflareAccessError):
            verifier.verify_token(token)


def test_verifier_refreshes_jwks_on_key_rotation_after_cooldown() -> None:
    key1, jwk1 = _make_rsa_keypair("kid-1")
    key2, jwk2 = _make_rsa_keypair("kid-2")
    current_time = [1_000.0]
    jwks_state = [{"keys": [jwk1]}]

    verifier = CloudflareAccessVerifier(
        team_domain="https://team.cloudflareaccess.com",
        audience="aud-xyz",
        fetch_jwks=lambda _url: jwks_state[0],
        now_fn=lambda: current_time[0],
        refresh_cooldown_seconds=30.0,
    )

    t1 = _sign_jwt(key1, {"iss": "https://team.cloudflareaccess.com", "aud": ["aud-xyz"], "exp": 5_000}, kid="kid-1")
    assert verifier.verify_token(t1)["aud"] == ["aud-xyz"]

    # Rotate keys after refresh cooldown elapses
    jwks_state[0] = {"keys": [jwk2]}
    current_time[0] = 1_040.0
    t2 = _sign_jwt(key2, {"iss": "https://team.cloudflareaccess.com", "aud": ["aud-xyz"], "exp": 5_000}, kid="kid-2")
    assert verifier.verify_token(t2)["aud"] == ["aud-xyz"]


def test_server_enforces_cloudflare_access_jwt_when_configured(conn) -> None:
    private_key, jwk = _make_rsa_keypair("kid-live")
    verifier = CloudflareAccessVerifier(
        team_domain="https://team.cloudflareaccess.com",
        audience="aud-live",
        fetch_jwks=lambda _url: {"keys": [jwk]},
        now_fn=lambda: 1_000.0,
    )
    valid_token = _sign_jwt(
        private_key,
        {"iss": "https://team.cloudflareaccess.com", "aud": ["aud-live"], "exp": 2_000},
        kid="kid-live",
    )

    app = server.create_app(conn=conn, frontend_dist_dir=None, cf_access_verifier=verifier)
    with TestClient(app) as client:
        unauth = client.get("/api/config")
        assert unauth.status_code == 401
        assert unauth.headers["X-Content-Type-Options"] == "nosniff"

        bad = client.get("/api/config", headers={"Cf-Access-Jwt-Assertion": "bad.jwt.token"})
        assert bad.status_code == 401

        by_header = client.get("/api/config", headers={"Cf-Access-Jwt-Assertion": valid_token})
        assert by_header.status_code == 200

        client.cookies.set("CF_Authorization", valid_token)
        by_cookie = client.get("/api/config")
        assert by_cookie.status_code == 200
