from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from cbs import backup, clock
from cbs.remote import MAX_DEVICES, RemoteDeviceStore
from cbs.tts import VoiceConfig, write_voice
from cbs.web import create_app
from test_m10_tts import FakeServer, FakeSpeech
from test_mb1 import sse_data
from test_ph1 import picture
from test_vo1 import audio


REMOTE_URL = 'https://awalia.example.ts.net'
COOKIE = 'awalia_remote'
PAIR_ERROR = {'detail': '承認コードが一致しないか、有効期限が切れています。'}
DEVICE_FIELDS = {'id', 'name', 'created_at', 'last_seen_at'}


@pytest.fixture
def clients(pipeline):
    app = create_app(pipeline, resident_token='fixture-desktop-token')
    return app, TestClient(app), TestClient(app, base_url=REMOTE_URL, client=('127.0.0.1', 40000))


def issue(local):
    response = local.post('/api/remote/pair-code')
    assert response.status_code == 200, response.text
    assert response.headers['cache-control'] == 'no-store'
    code = response.json()
    assert code['ttl_seconds'] == 300
    return code['code']


def pair(remote, code, name=''):
    return remote.post('/api/remote/pair', json={'code': code, 'device_name': name})


def approve(local, remote, name=''):
    result = pair(remote, issue(local), name)
    assert result.status_code == 200, result.text
    return result.json()['device']


def test_remote_detection_and_unapproved_allowlist(clients, pipeline):
    app, local, remote = clients
    assert local.get('/api/partner').status_code == 200
    for host, peer in [('127.0.0.1:8765', '127.0.0.1'), ('LOCALHOST:8765', '127.0.0.1'), ('[::1]:8765', '::1')]:
        direct = TestClient(app, client=(peer, 40000))
        assert direct.get('/api/partner', headers={'Host': host}).status_code == 200
    for header in ('X-Forwarded-For', 'X-Forwarded-Host', 'X-Forwarded-Proto', 'Forwarded',
                   'Tailscale-User-Login', 'Tailscale-User-Name', 'X-Awalia-Remote'):
        direct = TestClient(app, base_url='http://127.0.0.1:8765', client=('127.0.0.1', 40000))
        assert direct.get('/api/partner', headers={header: ''}).status_code == 401
        assert 'data-remote-client' in direct.get('/', headers={header: 'remote'}).text
    for host, peer in [('testserver', '127.0.0.1'), ('localhost', '192.0.2.1'), ('[::1]extra', '127.0.0.1')]:
        direct = TestClient(app, client=(peer, 40000))
        assert direct.get('/api/partner', headers={'Host': host}).status_code == 401
    assert TestClient(app, client=None).get('/api/partner', headers={'Host': 'localhost'}).status_code == 401
    resident = {'X-Awalia-Desktop': 'fixture-desktop-token', 'X-Awalia-Remote': '1'}
    assert remote.get('/api/resident/health', headers=resident).json() == {'ready': True}
    assert remote.get('/api/partner', headers={'X-Awalia-Desktop': 'wrong'}).status_code == 401
    assert 'data-remote-client' not in local.get('/').text
    assert 'data-remote-client' in remote.get('/').text
    static_index = remote.get('/static/index.html')
    assert 'data-remote-client' in static_index.text and static_index.headers['cache-control'] == 'no-store'
    assert remote.get('/static/user.js').status_code == 200
    assert remote.get('/api/remote/status').json() == {
        'trial': False, 'remote': True, 'enabled': False, 'approved': False,
        'pairing_open': False, 'device': None,
    }
    for path in ('/api/partner', '/looks/fixture/neutral', '/api/sessions', '/api/remote/client-config'):
        response = remote.get(path)
        assert response.status_code == 401
        assert response.json()['remote_auth_required'] is True
    for path in ('/api/secrets', '/api/settings', '/dev', '/wizard', '/openapi.json', '/api/remote/devices'):
        response = remote.get(path)
        assert response.status_code == 403
        assert response.json()['remote_forbidden'] is True
    assert pair(remote, 'XXXX-XXXX').status_code == 403
    assert not (pipeline.store.path.parent / 'remote_devices.json').exists()


def test_code_attempts_expiry_replacement_and_persistence(clients, pipeline):
    app, local, remote = clients
    assert local.post('/api/remote/pair-code').status_code == 403
    assert local.put('/api/remote/enabled', json={'enabled': True}).json() == {'enabled': True}
    with clock.at('2026-12-14T11:00:00+09:00'):
        code = issue(local)
        assert len(code) == 9 and code[4] == '-'
        assert set(code.replace('-', '')) <= set('23456789ABCDEFGHJKLMNPQRSTUVWXYZ')
        status = remote.get('/api/remote/status').json()
        assert status['pairing_open'] and not status['approved'] and status['device'] is None
        assert code not in local.get('/api/remote/devices').text
        for _ in range(5):
            response = pair(remote, '🙂 0')
            assert (response.status_code, response.json()) == (401, PAIR_ERROR)
        assert remote.get('/api/remote/status').json()['pairing_open'] is False
        assert pair(remote, code).json() == PAIR_ERROR
        expired = issue(local)
    with clock.at('2026-12-14T11:05:01+09:00'):
        assert pair(remote, expired).json() == PAIR_ERROR
        replaced = issue(local)
        code = issue(local)
        assert pair(remote, replaced).json() == PAIR_ERROR
        # Model the HTTPS URL forwarded by Serve to the app over HTTP.
        forwarded = TestClient(app, base_url='http://127.0.0.1', headers={'X-Forwarded-Proto': 'https, http'})
        response = pair(forwarded, '  '+code.lower().replace('-', ' ')+' ', ' 端末\x00名\n'+'あ'*50)
        assert response.status_code == 200
        cookie = response.headers['set-cookie'].lower()
        assert all(attr in cookie for attr in ('httponly', 'secure', 'samesite=lax', 'path=/', 'max-age=15552000'))
        device = response.json()['device']
        assert device['name'] == ('端末名'+'あ'*50)[:40]
        assert set(device) == DEVICE_FIELDS - {'last_seen_at'}
        assert pair(remote, code).json() == PAIR_ERROR
        token = forwarded.cookies.get(COOKIE)
        path = pipeline.store.path.parent / 'remote_devices.json'
        raw = path.read_text(encoding='utf-8')
        assert token not in raw and token not in response.text
        stored, = json.loads(raw)['devices']
        assert stored['token_hash'] == sha256(token.encode()).hexdigest()
        assert set(local.get('/api/remote/devices').json()['devices'][0]) == DEVICE_FIELDS
        restarted = RemoteDeviceStore(path.parent)
        assert restarted.authenticate(token)['id'] == device['id']
        assert restarted.status() == (True, None)
        assert restarted.authenticate('wrong') is None
    with clock.at('2026-12-14T11:05:30+09:00'):
        restarted.authenticate(token)
        assert path.read_text(encoding='utf-8') == raw
    with clock.at('2026-12-14T11:06:01+09:00'):
        assert clock.parse(restarted.authenticate(token)['last_seen_at']) == clock.now()
        assert path.read_text(encoding='utf-8') != raw
    assert not path.with_suffix('.json.tmp').exists()


def test_approved_conversation_photos_audio_stt_and_public_note(clients, pipeline, monkeypatch):
    app, local, remote = clients
    monkeypatch.setenv('OPENROUTER_API_KEY', 'fixture-key')
    directory = pipeline.characters_root / 'fixture'
    (directory / 'look').mkdir()
    (directory / 'look' / 'neutral.png').write_bytes(b'\x89PNG\r\n\x1a\n')
    write_voice(directory, VoiceConfig())
    app.state.tts.transport, app.state.tts.server = FakeSpeech(), FakeServer()
    pipeline.config.tts.enabled = True
    pipeline.client.text_responses[:] = ['写真を見せてくれてありがとう。', '今日も会えてうれしい。']
    pipeline.client.json_responses[:] = [{}, {'problems': []}] * 2
    local.put('/api/remote/enabled', json={'enabled': True})
    assert approve(local, remote)['name'] == 'スマートフォン'

    assert remote.get('/api/partner').json()['partner']['id'] == 'fixture'
    assert remote.get('/api/look').json()['expressions'] == ['neutral']
    image = remote.get('/looks/fixture/neutral?v=1')
    assert image.status_code == 200 and image.headers['cache-control'] == 'no-store'
    config = remote.get('/api/remote/client-config').json()
    assert set(config) == {'display', 'tts', 'photos', 'stt_status', 'early', 'inner'}
    assert set(config['display']) == {'split_replies', 'delay_user', 'user_delay_seconds', 'read_seconds', 'typing_seconds'}
    assert set(config['tts']) == {'enabled', 'autoplay', 'autoplay_proactive'}
    assert set(config['stt_status']) == {'enabled', 'reason', 'auto_send', 'max_seconds', 'silence_seconds', 'notice_seen'}
    assert config['photos'] == local.get('/api/settings').json()['photos']
    assert remote.get('/api/stt/status').status_code == 200
    assert remote.get('/api/llm/failures').status_code == 200

    session = remote.post('/api/sessions', json={'title': 'スマホから'})
    assert session.status_code == 201
    sid = session.json()['id']
    assert remote.get('/api/sessions').json()[0]['id'] == sid
    assert remote.post('/api/photos/notice').json() == {'seen': True}
    sent = remote.post(f'/api/sessions/{sid}/messages', json={'content': '写真を見て', 'photos': [picture()]})
    assert sent.status_code == 200, sent.text
    photo = sent.json()['photos'][0]['id']
    image = remote.get(f'/api/photos/{photo}')
    assert image.status_code == 200 and image.headers['content-type'] == 'image/jpeg'
    streamed = remote.post(f'/api/sessions/{sid}/messages/stream', json={'content': 'こんにちは', 'request_id': 'test-send'})
    reply = sse_data(streamed, 'reply')
    assert remote.get(f'/api/sessions/{sid}/requests/test-send').json() == {'status': 'completed', 'turn_id': reply['turn_id']}
    assert remote.get(f'/api/sessions/{sid}/turns').json()[-1]['assistant_text'] == reply['assistant_text']
    turn_id = sent.json()['turn_id']
    wav = remote.post(f'/api/turns/{turn_id}/audio')
    assert wav.status_code == 200 and wav.headers['content-type'] == 'audio/wav'
    assert 'event: audio' in remote.post(f'/api/turns/{turn_id}/audio/stream').text
    assert remote.delete(f'/api/photos/{photo}').json() == {'deleted': True}
    assert remote.get(f'/api/photos/{photo}').status_code == 404
    assert remote.post('/api/stt/transcribe', json={'audio': audio()}).json()['text']
    assert remote.post('/api/stt/notice').json() == {'seen': True}

    with pipeline.store.connect() as db:
        db.execute('INSERT INTO diaries (character_id,day,summary,partner_comment,created_at,trace_json) VALUES (?,?,?,?,?,?)',
                   ('fixture', '2026-12-14', '今日の日記', '明日もね', clock.iso(), '{}'))
    assert remote.put('/api/note/diaries/2026-12-14/comment', json={'comment': 'また明日'}).json() == {'saved': True}
    note = remote.get('/api/note').json()
    assert not note['share_enabled'] and note['diaries'][0]['user_comment'] == 'また明日'
    for path in ('activities', 'timeline'):
        assert remote.get(f'/api/note/{path}?week=2026-12-14').status_code == 200

    blocked = [('GET', path) for path in (
        '/dev', '/wizard', '/api/secrets', '/api/turns/1/trace', '/api/settings', '/api/settings/keys',
        '/api/backup', '/api/restore', '/api/note/private', '/api/note/private-settings', '/api/remote/devices',
        '/api/note/life-details', '/api/note/aspects', '/api/look/fields', '/api/remote/client-config/',
    )]
    blocked += [('POST', path) for path in (
        '/api/resident/shutdown', '/api/external/open', '/api/proactive/opening', '/api/remote/pair-code',
        '/api/note/aspects/draft',
    )]
    blocked += [('PUT', '/api/remote/enabled'), ('DELETE', '/api/remote/devices/example'),
                ('PATCH', '/api/sessions'), ('HEAD', '/api/partner'), ('POST', '/api/partner')]
    for method, path in blocked:
        response = remote.request(method, path, follow_redirects=False)
        assert response.status_code == 403, (method, path, response.text)


def test_revocation_switch_trial_and_csrf(clients):
    app, local, remote = clients
    bad = {'Origin': 'https://foreign.example.net'}
    good = {'Origin': 'http://testserver'}
    body = {'enabled': True}
    assert local.put('/api/remote/enabled', json=body, headers=bad).status_code == 403
    assert local.put('/api/remote/enabled', json=body, headers=good).status_code == 200
    assert local.post('/api/remote/pair-code', headers=bad).status_code == 403
    code = local.post('/api/remote/pair-code', headers=good).json()['code']
    assert local.delete('/api/remote/pair-code', headers=bad).status_code == 403
    forwarded = {'X-Forwarded-Host': 'awalia.example.ts.net, localhost', 'Origin': REMOTE_URL}
    gateway = TestClient(app, base_url='http://127.0.0.1', headers=forwarded)
    assert gateway.post('/api/remote/pair', json={'code': code}, headers=bad).status_code == 403
    assert gateway.post('/api/remote/pair', json={'code': code}, headers={'Origin': REMOTE_URL + ':8443'}).status_code == 403
    assert gateway.post('/api/remote/pair', json={'code': code}).status_code == 200
    assert gateway.post('/api/sessions', json={}, headers=bad).status_code == 403
    assert gateway.post('/api/remote/logout', headers=bad).status_code == 403
    assert gateway.get('/api/partner').status_code == 200
    assert gateway.post('/api/remote/logout').json() == {'logged_out': True}
    assert gateway.get('/api/partner').status_code == 401
    device = approve(local, remote)
    assert local.delete('/api/remote/devices/'+device['id'], headers=bad).status_code == 403
    assert local.delete('/api/remote/devices/'+device['id']).status_code == 200
    assert remote.get('/api/partner').status_code == 401
    approve(local, remote)
    pending = issue(local)
    assert local.delete('/api/remote/devices').status_code == 200
    assert remote.get('/api/partner').status_code == 401
    assert pair(remote, pending).json() == PAIR_ERROR
    approve(local, remote)
    pending = issue(local)
    assert local.put('/api/remote/enabled', json={'enabled': False}).status_code == 200
    assert remote.get('/api/partner').status_code == 401
    # Logout revokes while the master switch is off as well.
    assert remote.post('/api/remote/logout').status_code == 200
    assert local.get('/api/remote/devices').json()['devices'] == []
    local.put('/api/remote/enabled', json=body)
    assert pair(remote, pending).json() == PAIR_ERROR
    pending = issue(local)
    assert local.delete('/api/remote/pair-code').status_code == 200
    assert pair(remote, pending).json() == PAIR_ERROR
    approve(local, remote)
    pending = issue(local)
    app.state.first_run = True
    assert local.put('/api/remote/enabled', json=body).status_code == 403
    assert local.post('/api/remote/pair-code').status_code == 403
    assert pair(remote, pending).status_code == 403
    assert remote.get('/api/partner').status_code == 401
    assert remote.get('/api/remote/status').json() == {
        'remote': True, 'trial': True, 'enabled': False, 'approved': False, 'pairing_open': False, 'device': None,
    }


def test_broken_store_device_limit_and_atomic_code_consumption(tmp_path):
    path = tmp_path / 'remote_devices.json'
    for content in (b'\xff', b'[]', b'{"version":1,"enabled":true,"devices":[{}]}', b'{"version":2,"enabled":true,"devices":[]}'):
        path.write_bytes(content)
        assert RemoteDeviceStore(tmp_path).devices() == {
            'enabled': False, 'devices': [], 'pairing': {'active': False, 'expires_at': None},
        }
    store = RemoteDeviceStore(tmp_path)
    store.set_enabled(True)
    code = store.make_code()['code']
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: store.pair(code, ''), range(4)))
    assert sum(result is not None for result in results) == 1
    for _ in range(MAX_DEVICES-1):
        assert store.pair(store.make_code()['code'], '')
    code = store.make_code()['code']
    with pytest.raises(OverflowError):
        store.pair(code, '')
    assert len(store.devices()['devices']) == MAX_DEVICES


def test_backup_excludes_approved_devices(clients, pipeline, tmp_path):
    _, local, remote = clients
    local.put('/api/remote/enabled', json={'enabled': True})
    approve(local, remote)
    data = pipeline.store.path.parent
    destination = tmp_path / 'mb2.zip'
    backup.build_export(pipeline.store.path, pipeline.characters_root, data, 'fixture', destination)
    with ZipFile(destination) as archive:
        assert all('remote_devices' not in name for name in archive.namelist())
        assert json.loads(archive.read('manifest.json'))['schema_version'] == 12
