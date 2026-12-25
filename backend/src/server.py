from dataclasses import asdict
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from typing import Optional
import base64
import os
import sys
import threading
import time

from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, load_pem_public_key

from cf_access import CloudflareAccessError, CloudflareAccessVerifier, build_verifier_from_env

from db import (
    count_push_subscriptions,
    delete_push_subscription,
    get_conn,
    has_push_subscription,
    init_db,
    latest,
    sampled_range_query,
    upsert_push_subscription,
)
from paths import DEFAULT_DB_PATH, FRONTEND_DIST_DIR
from push_validation import (
    DEFAULT_MAX_PUSH_SUBSCRIPTIONS,
    DEFAULT_PUSH_ALLOWED_HOSTS,
    MAX_PUSH_ENDPOINT_LEN,
    MAX_PUSH_KEY_LEN,
    get_allowed_push_hosts,
    get_max_push_subscriptions,
    validate_push_endpoint_url,
    validate_push_key,
)
from runtime_config import RuntimeConfig, persist_runtime_config, read_runtime_config, validate_runtime_config

DEFAULT_POINTS = 500
MAX_POINTS = 10000
MAX_DATA_RANGE_SECONDS = 30 * 24 * 3600
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "worker-src 'self'; "
    "manifest-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)

DB_PATH = os.getenv('AIRQMON_DB_PATH', str(DEFAULT_DB_PATH))


class ConfigPatchRequest(BaseModel):
    co2_high: int
    co2_clear: int
    cooldown_seconds: int
    display_brightness: Optional[int] = None
    night_mode_enabled: Optional[bool] = None


class PushSubscriptionKeys(BaseModel):
    p256dh: str
    auth: str


class PushSubscriptionRequest(BaseModel):
    endpoint: str
    keys: PushSubscriptionKeys


class PushUnsubscribeRequest(BaseModel):
    endpoint: str


def get_vapid_public_key() -> str:
    key_file = os.getenv('AIRQMON_VAPID_PUBLIC_KEY_FILE', '').strip()
    if not key_file:
        raise HTTPException(status_code=503, detail='AIRQMON_VAPID_PUBLIC_KEY_FILE is not configured')
    if not os.path.isfile(key_file):
        raise HTTPException(status_code=503, detail='VAPID public key file not found')

    with open(key_file, 'rb') as f:
        pem = f.read()

    public_key = load_pem_public_key(pem)
    public_bytes = public_key.public_bytes(
        encoding=Encoding.X962,
        format=PublicFormat.UncompressedPoint,
    )
    return base64.urlsafe_b64encode(public_bytes).rstrip(b'=').decode('ascii')


def validate_push_endpoint(endpoint: str, allowed_hosts: Optional[tuple[str, ...]] = None) -> None:
    try:
        validate_push_endpoint_url(endpoint, allowed_hosts=allowed_hosts)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ('1', 'true', 'yes', 'on')


def create_app(
    *,
    conn=None,
    frontend_dist_dir: Optional[Path] = FRONTEND_DIST_DIR,
    enable_docs: Optional[bool] = None,
    cf_access_verifier: Optional[CloudflareAccessVerifier] = None,
) -> FastAPI:
    docs_enabled = _env_flag('AIRQMON_ENABLE_DOCS', False) if enable_docs is None else enable_docs
    verifier = cf_access_verifier if cf_access_verifier is not None else build_verifier_from_env()
    app = FastAPI(
        docs_url='/docs' if docs_enabled else None,
        redoc_url='/redoc' if docs_enabled else None,
        openapi_url='/openapi.json' if docs_enabled else None,
    )
    db_conn = conn if conn is not None else get_conn(DB_PATH)
    db_lock = threading.Lock()
    with db_lock:
        init_db(db_conn)
    app.state.db_conn = db_conn
    app.state.db_lock = db_lock

    if verifier is not None:
        @app.middleware('http')
        async def enforce_cloudflare_access(request: Request, call_next):
            token = (
                request.headers.get('Cf-Access-Jwt-Assertion')
                or request.cookies.get('CF_Authorization')
                or ''
            )
            try:
                if not token:
                    raise CloudflareAccessError('missing Cloudflare Access JWT')
                await run_in_threadpool(verifier.verify_token, token)
            except CloudflareAccessError as exc:
                print(
                    f'Cloudflare Access verification failed ({request.method} {request.url.path}): {exc}',
                    file=sys.stderr,
                )
                return JSONResponse(status_code=401, content={'detail': 'Unauthorized'})
            return await call_next(request)

    @app.middleware('http')
    async def set_response_headers(request: Request, call_next):
        response = await call_next(request)
        path = request.url.path

        response.headers.setdefault('X-Content-Type-Options', 'nosniff')
        response.headers.setdefault('X-Frame-Options', 'DENY')
        response.headers.setdefault('Referrer-Policy', 'no-referrer')
        response.headers.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
        if not (docs_enabled and path in {'/docs', '/redoc'}):
            response.headers.setdefault('Content-Security-Policy', CONTENT_SECURITY_POLICY)

        if path == '/service-worker.js':
            # Service worker scripts must be revalidated aggressively to pick up updates.
            response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
            response.headers['Pragma'] = 'no-cache'
            response.headers['Expires'] = '0'
        elif path in {'/', '/index.html'}:
            # HTML shell should revalidate so clients discover new asset hashes quickly.
            response.headers['Cache-Control'] = 'no-cache, max-age=0, must-revalidate'
            response.headers['Pragma'] = 'no-cache'
            response.headers['Expires'] = '0'

        return response

    @app.get('/api/latest')
    def api_latest():
        with db_lock:
            row = latest(db_conn)
        if not row:
            raise HTTPException(status_code=404, detail='no data')
        return row

    @app.get('/api/data')
    def api_data(
        start: Optional[int] = None,
        end: Optional[int] = None,
        points: int = Query(DEFAULT_POINTS, ge=1, le=MAX_POINTS),
    ):
        now = int(time.time())
        if end is None:
            end = now
        if start is None:
            # default to last 24 hours
            start = end - 24 * 3600
        if start > end:
            raise HTTPException(status_code=400, detail='start must be <= end')
        if end - start > MAX_DATA_RANGE_SECONDS:
            raise HTTPException(
                status_code=400,
                detail=f'requested range exceeds maximum of {MAX_DATA_RANGE_SECONDS} seconds',
            )

        with db_lock:
            rows = sampled_range_query(db_conn, int(start), int(end), points)
        return {'data': rows}

    @app.get('/api/config')
    def api_config():
        with db_lock:
            return asdict(read_runtime_config(db_conn, persist_defaults=True))

    @app.put('/api/config')
    def api_put_config(payload: ConfigPatchRequest):
        with db_lock:
            current_config = read_runtime_config(db_conn, persist_defaults=True)
            updated_config = RuntimeConfig(
                co2_high=payload.co2_high,
                co2_clear=payload.co2_clear,
                cooldown_seconds=payload.cooldown_seconds,
                display_brightness=current_config.display_brightness if payload.display_brightness is None else payload.display_brightness,
                night_mode_enabled=current_config.night_mode_enabled if payload.night_mode_enabled is None else payload.night_mode_enabled,
            )
            try:
                validate_runtime_config(updated_config)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))

            persist_runtime_config(db_conn, updated_config)
        return asdict(updated_config)

    @app.get('/api/push/public-key')
    def api_push_public_key():
        return {'public_key': get_vapid_public_key()}

    @app.post('/api/push/subscribe')
    def api_push_subscribe(payload: PushSubscriptionRequest):
        endpoint = payload.endpoint.strip()
        p256dh = payload.keys.p256dh.strip()
        auth = payload.keys.auth.strip()

        if not endpoint or not p256dh or not auth:
            raise HTTPException(status_code=400, detail='endpoint and keys must not be empty')

        validate_push_endpoint(endpoint)
        try:
            validate_push_key(p256dh)
            validate_push_key(auth)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        max_subscriptions = get_max_push_subscriptions()
        with db_lock:
            if not has_push_subscription(db_conn, endpoint) and count_push_subscriptions(db_conn) >= max_subscriptions:
                raise HTTPException(status_code=429, detail='maximum number of push subscriptions reached')

            upsert_push_subscription(db_conn, endpoint, p256dh, auth)
        return {'ok': True}

    @app.post('/api/push/unsubscribe')
    def api_push_unsubscribe(payload: PushUnsubscribeRequest):
        endpoint = payload.endpoint.strip()
        if not endpoint:
            raise HTTPException(status_code=400, detail='endpoint must not be empty')
        if len(endpoint) > MAX_PUSH_ENDPOINT_LEN:
            raise HTTPException(status_code=400, detail='endpoint is too long')

        with db_lock:
            deleted = delete_push_subscription(db_conn, endpoint)
        return {'ok': True, 'deleted': deleted > 0}

    frontend_dir = None if frontend_dist_dir is None else Path(frontend_dist_dir)
    # Serve frontend static files from ../frontend/dist (mount after API routes so API works)
    if frontend_dir is not None and frontend_dir.is_dir():
        app.mount('/', StaticFiles(directory=str(frontend_dir), html=True), name='static')

    return app


APP = app = create_app()

