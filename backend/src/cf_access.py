"""Origin-side RS256 JWT verification for Cloudflare Access."""
from __future__ import annotations

import base64
import hmac
import json
import os
import threading
import time
import urllib.request
from typing import Callable, Optional
from urllib.parse import urlparse

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

DEFAULT_JWKS_CACHE_TTL_SECONDS = 3600.0
DEFAULT_REFRESH_COOLDOWN_SECONDS = 30.0
DEFAULT_CLOCK_SKEW_SECONDS = 60.0
DEFAULT_JWKS_TIMEOUT_SECONDS = 5.0
MAX_JWKS_RESPONSE_BYTES = 256 * 1024


class CloudflareAccessError(Exception):
    """Raised when a Cloudflare Access JWT is missing or invalid."""


def _b64url_decode(segment: str) -> bytes:
    pad = '=' * (-len(segment) % 4)
    try:
        return base64.urlsafe_b64decode(segment + pad)
    except Exception as exc:
        raise CloudflareAccessError('malformed base64url segment') from exc


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _rsa_public_key_from_jwk(jwk: dict) -> Optional[rsa.RSAPublicKey]:
    if jwk.get('kty') != 'RSA':
        return None
    n_raw = jwk.get('n')
    e_raw = jwk.get('e')
    if not isinstance(n_raw, str) or not isinstance(e_raw, str):
        return None
    n = int.from_bytes(_b64url_decode(n_raw), 'big')
    e = int.from_bytes(_b64url_decode(e_raw), 'big')
    if n <= 0 or e <= 0:
        return None
    return rsa.RSAPublicNumbers(e, n).public_key()


def _default_fetch_jwks(
    certs_url: str,
    timeout: float = DEFAULT_JWKS_TIMEOUT_SECONDS,
    max_bytes: int = MAX_JWKS_RESPONSE_BYTES,
) -> dict:
    req = urllib.request.Request(
        certs_url,
        headers={'Accept': 'application/json', 'User-Agent': 'AirQMon/1.0'},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise CloudflareAccessError('Cloudflare Access JWKS response too large')
    return json.loads(raw.decode('utf-8'))


class CloudflareAccessVerifier:
    def __init__(
        self,
        *,
        team_domain: str,
        audience: str,
        fetch_jwks: Optional[Callable[[str], dict]] = None,
        cache_ttl_seconds: float = DEFAULT_JWKS_CACHE_TTL_SECONDS,
        refresh_cooldown_seconds: float = DEFAULT_REFRESH_COOLDOWN_SECONDS,
        clock_skew_seconds: float = DEFAULT_CLOCK_SKEW_SECONDS,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        normalized_domain = team_domain.strip().rstrip('/')
        parsed_domain = urlparse(normalized_domain)
        if (
            parsed_domain.scheme != 'https'
            or not parsed_domain.hostname
            or parsed_domain.username is not None
            or parsed_domain.password is not None
            or parsed_domain.path
            or parsed_domain.params
            or parsed_domain.query
            or parsed_domain.fragment
        ):
            raise RuntimeError('AIRQMON_CF_ACCESS_TEAM_DOMAIN must be an https:// origin URL')
        normalized_aud = audience.strip()
        if not normalized_aud:
            raise RuntimeError('AIRQMON_CF_ACCESS_AUD must not be empty')

        self.team_domain = normalized_domain
        self.audience = normalized_aud
        self.certs_url = f'{self.team_domain}/cdn-cgi/access/certs'
        self._fetch_jwks = fetch_jwks or _default_fetch_jwks
        self._cache_ttl = cache_ttl_seconds
        self._refresh_cooldown = refresh_cooldown_seconds
        self._clock_skew = clock_skew_seconds
        self._now = now_fn

        self._lock = threading.Lock()
        self._keys: dict[str, rsa.RSAPublicKey] = {}
        self._last_fetch_ts: Optional[float] = None
        self._last_attempt_ts: Optional[float] = None

    def _can_attempt_refresh_locked(self, now: float) -> bool:
        if self._last_attempt_ts is None:
            return True
        return (now - self._last_attempt_ts) >= self._refresh_cooldown

    def _refresh_keys_locked(self, now: float) -> None:
        self._last_attempt_ts = now
        try:
            jwks = self._fetch_jwks(self.certs_url)
        except CloudflareAccessError:
            raise
        except Exception as exc:
            raise CloudflareAccessError('failed to fetch Cloudflare Access JWKS') from exc

        raw_keys = jwks.get('keys') if isinstance(jwks, dict) else None
        if not isinstance(raw_keys, list):
            raise CloudflareAccessError('invalid Cloudflare Access JWKS payload')

        parsed: dict[str, rsa.RSAPublicKey] = {}
        for item in raw_keys:
            if not isinstance(item, dict):
                continue
            kid = item.get('kid')
            if not isinstance(kid, str) or not kid:
                continue
            try:
                key = _rsa_public_key_from_jwk(item)
            except (CloudflareAccessError, ValueError):
                continue
            if key is not None:
                parsed[kid] = key

        if not parsed:
            raise CloudflareAccessError('no usable RSA keys in Cloudflare Access JWKS')

        self._keys = parsed
        self._last_fetch_ts = now

    def _get_key(self, kid: str) -> rsa.RSAPublicKey:
        now = self._now()
        with self._lock:
            if not self._keys:
                if not self._can_attempt_refresh_locked(now):
                    raise CloudflareAccessError('Cloudflare Access JWKS refresh throttled')
                self._refresh_keys_locked(now)
            elif self._last_fetch_ts is None or (now - self._last_fetch_ts) >= self._cache_ttl:
                if self._can_attempt_refresh_locked(now):
                    try:
                        self._refresh_keys_locked(now)
                    except CloudflareAccessError:
                        # Fall back to cached keys on transient JWKS fetch failures.
                        pass

            key = self._keys.get(kid)
            if key is not None:
                return key

            # Unknown kid may indicate a recent key rotation; allow a rate-limited refresh.
            if self._can_attempt_refresh_locked(now):
                self._refresh_keys_locked(now)
                key = self._keys.get(kid)
                if key is not None:
                    return key

        raise CloudflareAccessError('unknown signing key id')

    def verify_token(self, token: str) -> dict:
        token = token.strip()
        parts = token.split('.')
        if len(parts) != 3 or any(not p for p in parts):
            raise CloudflareAccessError('malformed JWT structure')

        header_b64, payload_b64, sig_b64 = parts
        try:
            header = json.loads(_b64url_decode(header_b64).decode('utf-8'))
            payload = json.loads(_b64url_decode(payload_b64).decode('utf-8'))
        except CloudflareAccessError:
            raise
        except Exception as exc:
            raise CloudflareAccessError('malformed JWT JSON') from exc

        if not isinstance(header, dict) or not isinstance(payload, dict):
            raise CloudflareAccessError('JWT header and payload must be JSON objects')

        if header.get('alg') != 'RS256':
            raise CloudflareAccessError('unsupported JWT algorithm')

        kid = header.get('kid')
        if not isinstance(kid, str) or not kid:
            raise CloudflareAccessError('missing JWT kid')

        public_key = self._get_key(kid)
        signature = _b64url_decode(sig_b64)
        signing_input = f'{header_b64}.{payload_b64}'.encode('ascii')

        try:
            public_key.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
        except InvalidSignature as exc:
            raise CloudflareAccessError('invalid JWT signature') from exc

        iss = payload.get('iss')
        if not isinstance(iss, str) or not hmac.compare_digest(iss.rstrip('/'), self.team_domain):
            raise CloudflareAccessError('invalid JWT issuer')

        aud = payload.get('aud')
        if isinstance(aud, str):
            aud_match = hmac.compare_digest(aud, self.audience)
        elif isinstance(aud, list):
            aud_match = any(isinstance(a, str) and hmac.compare_digest(a, self.audience) for a in aud)
        else:
            aud_match = False
        if not aud_match:
            raise CloudflareAccessError('invalid JWT audience')

        now = self._now()
        exp = payload.get('exp')
        if not _is_number(exp) or now > float(exp) + self._clock_skew:
            raise CloudflareAccessError('JWT has expired')

        nbf = payload.get('nbf')
        if nbf is not None:
            if not _is_number(nbf) or now + self._clock_skew < float(nbf):
                raise CloudflareAccessError('JWT is not yet valid')

        return payload


def build_verifier_from_env() -> Optional[CloudflareAccessVerifier]:
    team_domain = os.getenv('AIRQMON_CF_ACCESS_TEAM_DOMAIN', '').strip()
    audience = os.getenv('AIRQMON_CF_ACCESS_AUD', '').strip()

    if not team_domain and not audience:
        return None
    if not team_domain or not audience:
        raise RuntimeError(
            'Both AIRQMON_CF_ACCESS_TEAM_DOMAIN and AIRQMON_CF_ACCESS_AUD must be set '
            'to enable Cloudflare Access JWT verification'
        )
    return CloudflareAccessVerifier(team_domain=team_domain, audience=audience)
