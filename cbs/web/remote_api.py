"""Default-deny access for browsers connecting to the PC remotely."""
import re
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from starlette.concurrency import run_in_threadpool
from starlette._utils import get_route_path

from cbs.remote import RemoteDeviceStore, RemoteDisabled
from cbs.web.resident import is_resident
from cbs.web.settings_api import public_photo_settings

COOKIE = 'awalia_remote'
FORBIDDEN = 'この操作は PC の Awalia から行ってください。'
AUTH_REQUIRED = 'この端末は承認されていません。'
DISABLED = 'PC 側でスマホからの接続がオフになっています。'
FORWARDED_HEADERS = {
    'x-forwarded-for', 'x-forwarded-host', 'x-forwarded-proto', 'forwarded',
    'tailscale-user-login', 'tailscale-user-name', 'x-awalia-remote',
}
WRITES = {'POST', 'PUT', 'PATCH', 'DELETE'}
PUBLIC = {
    ('GET', '/'), ('GET', '/api/remote/status'),
    ('POST', '/api/remote/pair'), ('POST', '/api/remote/logout'),
}
APPROVED = {
    'GET': (
        r'/api/partner', r'/api/look', r'/looks/[^/]+/[^/]+', r'/api/remote/client-config',
        r'/api/sessions', r'/api/sessions/[^/]+/turns', r'/api/sessions/[^/]+/requests/[^/]+',
        r'/api/llm/failures', r'/api/photos/[^/]+', r'/api/stt/status',
        r'/api/note', r'/api/note/activities', r'/api/note/timeline',
    ),
    'POST': (
        r'/api/sessions', r'/api/sessions/[^/]+/messages', r'/api/sessions/[^/]+/messages/stream',
        r'/api/photos/notice', r'/api/turns/[^/]+/audio', r'/api/turns/[^/]+/audio/stream',
        r'/api/stt/transcribe', r'/api/stt/notice',
    ),
    'PUT': (r'/api/note/diaries/[^/]+/comment',),
    'DELETE': (r'/api/photos/[^/]+',),
}
APPROVED_PATTERNS = {method: re.compile('|'.join(paths)) for method, paths in APPROVED.items()}
LOCAL_ADMIN = re.compile(r'/api/remote/(?:enabled|pair-code|devices(?:/[^/]+)?)')


def _authority(value):
    if not re.fullmatch(r'(?:\[[0-9a-fA-F:.]+\]|[a-zA-Z0-9.-]+)(?::[0-9]+)?', value):
        return None
    try:
        parsed = urlsplit('//' + value)
        if parsed.hostname:
            return parsed.hostname, parsed.port
    except ValueError:
        pass
    return None


def is_remote_request(request: Request):
    if request.headers.get('x-awalia-desktop', '').isascii() and is_resident(request):
        return False
    if request.client is None or request.client.host not in {'127.0.0.1', '::1', 'testclient'}:
        return True
    hosts = request.headers.getlist('host')
    authority = _authority(hosts[0]) if len(hosts) == 1 else None
    local_hosts = {'127.0.0.1', 'localhost', '::1'}
    if request.client.host == 'testclient':
        local_hosts.add('testserver')
    return (authority is None or authority[0] not in local_hosts
            or any(header in request.headers for header in FORWARDED_HEADERS))


def _remote_origin_matches(request, origin):
    if not re.fullmatch(r'https?://[^/\\?#]+', origin, flags=re.IGNORECASE):
        return False
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    source = _authority(parsed.netloc)
    host = request.headers.get('x-forwarded-host', request.headers.get('host', '')).split(',')[0].strip()
    target = _authority(host)
    default_port = 443 if parsed.scheme == 'https' else 80
    return bool(source and target and source[0] == target[0]
                and (default_port if source[1] is None else source[1])
                == (default_port if target[1] is None else target[1]))


class PairInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    code: str = Field(max_length=128)
    device_name: str = Field(default='', max_length=512)


class RemoteEnabledInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: StrictBool


def install_remote(app, data_dir, selected):
    store = RemoteDeviceStore(data_dir)

    @app.middleware('http')
    async def remote_access(request, call_next):
        method, path = request.method, get_route_path(request.scope)
        remote = request.state.remote = is_remote_request(request)
        request.state.remote_device = None
        origins = request.headers.getlist('origin') if method in WRITES else []
        if remote:
            public = (method, path) in PUBLIC or (method == 'GET' and path.startswith('/static/'))
            pattern = APPROVED_PATTERNS.get(method)
            if not public and (not pattern or not pattern.fullmatch(path)):
                return JSONResponse({'detail': FORBIDDEN, 'remote_forbidden': True}, status_code=403)
            if origins and (len(origins) != 1 or not _remote_origin_matches(request, origins[0])):
                return JSONResponse({'detail': FORBIDDEN, 'remote_forbidden': True}, status_code=403)
            if (not public or path == '/api/remote/status') and not app.state.first_run:
                request.state.remote_device = await run_in_threadpool(store.authenticate, request.cookies.get(COOKIE))
            if not public and request.state.remote_device is None:
                return JSONResponse({'detail': AUTH_REQUIRED, 'remote_auth_required': True},
                                    status_code=401, headers={'Cache-Control': 'no-store'})
        elif LOCAL_ADMIN.fullmatch(path) and origins:
            if origins != [str(request.base_url).rstrip('/')]:
                return JSONResponse({'detail': 'PC の Awalia の画面から操作してください。'}, status_code=403)
        response = await call_next(request)
        if path.startswith('/api/remote/') or (remote and (not path.startswith('/static/') or path == '/static/index.html')):
            response.headers['Cache-Control'] = 'no-store'
        return response

    @app.get('/api/remote/status')
    def status(request: Request):
        trial = app.state.first_run
        enabled, expires = store.status()
        device = request.state.remote_device if enabled and not trial else None
        return {
            'remote': request.state.remote, 'trial': trial, 'enabled': enabled and not trial,
            'approved': device is not None, 'pairing_open': bool(expires) and not trial,
            'device': {key: device[key] for key in ('id', 'name')} if device else None,
        }

    @app.post('/api/remote/pair')
    def pair(body: PairInput, request: Request, response: Response):
        if app.state.first_run:
            raise HTTPException(403, DISABLED)
        try:
            result = store.pair(body.code, body.device_name)
        except RemoteDisabled:
            raise HTTPException(403, DISABLED) from None
        except OverflowError:
            raise HTTPException(409, '承認済みの端末が上限に達しています。PC 側で使っていない端末を解除してください。') from None
        if result is None:
            raise HTTPException(401, '承認コードが一致しないか、有効期限が切れています。')
        token, device = result
        secure = (request.url.scheme == 'https'
                  or request.headers.get('x-forwarded-proto', '').split(',')[0].strip().lower() == 'https')
        response.set_cookie(COOKIE, token, max_age=180 * 24 * 60 * 60, path='/', httponly=True,
                            samesite='lax', secure=secure)
        return {'approved': True, 'device': {key: device[key] for key in ('id', 'name', 'created_at')}}

    @app.post('/api/remote/logout')
    def logout(request: Request, response: Response):
        store.revoke_token(request.cookies.get(COOKIE))
        response.delete_cookie(COOKIE, path='/')
        return {'logged_out': True}

    @app.get('/api/remote/client-config')
    def client_config(pipeline=Depends(selected)):
        from cbs.stt import stt_status
        cfg = pipeline.config
        stt = stt_status(cfg, installer=app.state.stt_installer)
        return {
            'display': cfg.display.model_dump(include={
                'split_replies', 'delay_user', 'user_delay_seconds', 'read_seconds', 'typing_seconds'}),
            'tts': cfg.tts.model_dump(include={'enabled', 'autoplay', 'autoplay_proactive'}),
            'photos': public_photo_settings(pipeline),
            'stt_status': {**{key: stt[key] for key in ('enabled', 'reason', 'auto_send', 'max_seconds',
                                                       'silence_seconds') if key in stt},
                           'notice_seen': app.state.stt_notice},
            'early': {'notify': cfg.early.notify},
            'inner': {'show_monologue': cfg.inner.show_monologue},
        }

    @app.get('/api/remote/devices')
    def devices():
        trial = app.state.first_run
        state = store.devices()
        return {**state, 'trial': trial, 'enabled': state['enabled'] and not trial}

    @app.put('/api/remote/enabled')
    def enabled(body: RemoteEnabledInput):
        if app.state.first_run and body.enabled:
            raise HTTPException(403, DISABLED)
        store.set_enabled(body.enabled)
        return {'enabled': body.enabled}

    @app.post('/api/remote/pair-code')
    def make_code():
        if app.state.first_run:
            raise HTTPException(403, DISABLED)
        try:
            return store.make_code()
        except RemoteDisabled:
            raise HTTPException(403, DISABLED) from None

    @app.delete('/api/remote/pair-code')
    def cancel_code():
        store.cancel_code()
        return {'cancelled': True}

    @app.delete('/api/remote/devices/{device_id}')
    def revoke(device_id: str):
        if not store.revoke(device_id):
            raise HTTPException(404, '端末が見つかりません。')
        return {'revoked': True}

    @app.delete('/api/remote/devices')
    def revoke_all():
        store.revoke_all()
        return {'revoked': True}
