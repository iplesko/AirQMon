"""Shared validation helpers for Web Push endpoints and subscription keys."""
from __future__ import annotations

import base64
import ipaddress
import os
import re
from typing import Optional
from urllib.parse import urlparse

MAX_PUSH_ENDPOINT_LEN = 2048
MAX_PUSH_KEY_LEN = 512
DEFAULT_MAX_PUSH_SUBSCRIPTIONS = 20
DEFAULT_PUSH_ALLOWED_HOSTS = (
    'fcm.googleapis.com',
    'android.googleapis.com',
    'push.services.mozilla.com',
    'push.apple.com',
    'notify.windows.com',
)

_DNS_HOSTNAME_RE = re.compile(
    r'^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$'
)
_BASE64URL_RE = re.compile(r'^[A-Za-z0-9_-]+={0,2}$')


def get_allowed_push_hosts() -> tuple[str, ...]:
    raw = os.getenv('AIRQMON_PUSH_ALLOWED_HOSTS', '').strip()
    if not raw:
        return DEFAULT_PUSH_ALLOWED_HOSTS
    hosts = tuple(
        host.strip().lstrip('.').rstrip('.').lower()
        for host in raw.split(',')
        if host.strip().lstrip('.').rstrip('.')
    )
    return hosts or DEFAULT_PUSH_ALLOWED_HOSTS


def get_max_push_subscriptions() -> int:
    raw = os.getenv('AIRQMON_MAX_PUSH_SUBSCRIPTIONS', '').strip()
    if not raw:
        return DEFAULT_MAX_PUSH_SUBSCRIPTIONS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_PUSH_SUBSCRIPTIONS
    return max(1, value)


def _is_ip_literal(hostname: str) -> bool:
    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        return False


def is_valid_dns_hostname(hostname: str) -> bool:
    if not hostname or len(hostname) > 253:
        return False
    if _is_ip_literal(hostname):
        return False
    return _DNS_HOSTNAME_RE.fullmatch(hostname) is not None


def validate_push_endpoint_url(
    endpoint: str,
    allowed_hosts: Optional[tuple[str, ...]] = None,
) -> None:
    if len(endpoint) > MAX_PUSH_ENDPOINT_LEN:
        raise ValueError('endpoint is too long')
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) >= 127 or ch == '\\' for ch in endpoint):
        raise ValueError('endpoint contains invalid characters')

    parsed = urlparse(endpoint)
    if parsed.scheme != 'https':
        raise ValueError('endpoint must use https')
    if parsed.username is not None or parsed.password is not None:
        raise ValueError('endpoint must not include credentials')

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError('endpoint has an invalid port') from exc
    if port not in (None, 443):
        raise ValueError('endpoint must use the default https port')

    hostname = (parsed.hostname or '').rstrip('.').lower()
    if not is_valid_dns_hostname(hostname):
        raise ValueError('endpoint host is not an allowed push service')

    permitted = get_allowed_push_hosts() if allowed_hosts is None else allowed_hosts
    if not any(hostname == allowed or hostname.endswith(f'.{allowed}') for allowed in permitted):
        raise ValueError('endpoint host is not an allowed push service')

    if not parsed.path or parsed.path == '/':
        raise ValueError('endpoint must include a path')


def validate_push_key(value: str) -> None:
    if len(value) > MAX_PUSH_KEY_LEN:
        raise ValueError('push subscription keys are too long')
    if not _BASE64URL_RE.fullmatch(value):
        raise ValueError('push subscription keys must be valid base64url')

    unpadded = value.rstrip('=')
    pad_len = len(value) - len(unpadded)
    if not unpadded or len(unpadded) % 4 == 1:
        raise ValueError('push subscription keys must be valid base64url')
    if pad_len and (len(value) % 4 != 0 or pad_len != (-len(unpadded) % 4)):
        raise ValueError('push subscription keys must be valid base64url')

    try:
        decoded = base64.urlsafe_b64decode(unpadded + '=' * (-len(unpadded) % 4))
    except Exception as exc:
        raise ValueError('push subscription keys must be valid base64url') from exc
    if not decoded:
        raise ValueError('push subscription keys must be valid base64url')
