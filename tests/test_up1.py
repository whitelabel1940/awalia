"""UP1 release discovery, offline inventory, cleanup and local API boundaries."""
import hashlib
import io
import json
from types import SimpleNamespace
from zipfile import ZipFile

import httpx
import pytest
from fastapi.testclient import TestClient

from cbs import engines, tts
from cbs.config import load_config
from cbs.embedding_download import EmbeddingInstaller
from cbs.llm.local import MODELS
from cbs.stt import stt_status
from cbs.stt_download import HaasInstaller
from cbs.tts_download import ARCHIVE_BYTES, SpeechInstaller
from cbs.web import create_app
from test_mb2 import REMOTE_URL, approve


def package(version):
    stream = io.BytesIO()
    with ZipFile(stream, 'w') as archive:
        archive.writestr('speech.exe', version.encode())
        archive.writestr('speech.dll', b'dll')
    return stream.getvalue()


def checksums(version, archive):
    return f'{hashlib.sha256(archive).hexdigest()} *{tts.speech_asset(version)}\n'


def install(directory, version, *, root=False, corrupt=False, extract=True):
    dest = directory if root else directory / f'v{version}'
    dest.mkdir(parents=True, exist_ok=True)
    archive = package(version)
    (dest / 'SHA256SUMS').write_text('\ninvalid line\n' + checksums(version, archive), encoding='utf-8')
    (dest / 'speech.zip').write_bytes(b'bad' if corrupt else archive)
    if extract:
        with ZipFile(io.BytesIO(archive)) as source:
            source.extractall(dest / 'bin')
    return dest


@pytest.fixture
def speech_dir(tmp_path):
    root = tmp_path / 'tools' / 'speech'
    yield root
    for exe in root.rglob('speech.exe'):
        exe.unlink()


def no_network(*args, **kwargs):
    pytest.fail('An offline path opened an HTTP client')


def test_target_version_controls_urls_paths_and_both_plans(tmp_path, speech_dir, monkeypatch):
    http_client = httpx.Client
    monkeypatch.setattr(tts, 'SPEECH_VERSION', '0.18.0')
    monkeypatch.setattr(tts.httpx, 'Client', no_network)
    assert tts.speech_release().endswith('/v0.18.0')
    assert tts.speech_asset() == 'speech-0.18.0-windows-x64-vulkan.zip'
    assert [tts.parse_semver(s) for s in ('0.9.4', 'v0.9.4', tts.speech_asset('0.9.4'))] == [(0, 9, 4)] * 3
    assert all(tts.parse_semver(s) is None for s in ('oops', '../v0.9.4', '0.9.4.1', 'v0.09.4'))
    target = speech_dir / 'v0.18.0'
    assert tts.release_directory(speech_dir) == target
    with pytest.raises(tts.TTSError, match=tts.MODEL_MISSING):
        tts.verified_archive(speech_dir, allow_download=False)
    plan = SpeechInstaller(speech_dir).engine_plan()
    assert (plan.binary, plan.update, plan.installed_version, plan.target_version) == (ARCHIVE_BYTES, False, None, '0.18.0')

    legacy = install(speech_dir, '0.8.8', root=True)
    assert tts.release_directory(speech_dir, '0.8.8') == legacy
    assert tts.verified_archive(speech_dir, allow_download=False) == legacy / 'bin' / 'speech.exe'
    recent = install(speech_dir, '0.9.4')
    install(speech_dir, '0.17.2', corrupt=True)
    install(speech_dir, '0.7.1', extract=False)
    assert tts.installed_speech_releases(speech_dir) == [('0.9.4', recent), ('0.8.8', legacy)]
    exe = recent / 'bin' / 'speech.exe'
    assert tts.verified_archive(speech_dir, allow_download=False) == exe
    plan = SpeechInstaller(speech_dir).engine_plan()
    assert (plan.binary, plan.update, plan.installed_version, plan.target_version) == (ARCHIVE_BYTES, True, '0.9.4', '0.18.0')

    cfg = load_config(data_dir=tmp_path)
    cfg.models.stt = 'local/haas-ja'
    model = tmp_path / 'haas.gguf'
    model.write_bytes(b'haas')
    monkeypatch.setattr('cbs.stt_download.catalog', lambda *args: dict(size=4, fetched=True, path=str(model)))
    monkeypatch.setattr('cbs.stt_download.select_device', lambda *args: 'cpu')
    haas = HaasInstaller(speech_dir, cfg)
    for plan in (SpeechInstaller(speech_dir).plan('q4_k'), haas.plan('haas-ja')):
        assert plan['installed_version'] == '0.9.4' and plan['target_version'] == '0.18.0'
        assert plan['engine_update'] and '0.18.0' in plan['reason'] and '0.9.4' not in plan['reason']
    assert stt_status(cfg, installer=haas)['enabled']
    assert haas.verify('haas-ja') == (exe, str(model), 'cpu')

    archive = package('0.18.0')
    requested = []

    def download(request):
        requested.append(str(request.url))
        if request.url.path.endswith('/SHA256SUMS'):
            return httpx.Response(200, text=checksums('0.18.0', archive))
        return httpx.Response(200, content=archive)

    monkeypatch.setattr(tts.httpx, 'Client', lambda **kwargs: http_client(transport=httpx.MockTransport(download)))
    assert tts.verified_archive(speech_dir) == target / 'bin' / 'speech.exe'
    assert requested == [tts.speech_release() + '/' + name for name in ('SHA256SUMS', tts.speech_asset())]
    assert exe.read_bytes() == b'0.9.4'
    assert tts.verified_archive(speech_dir, allow_download=False) == target / 'bin' / 'speech.exe'
    plan = SpeechInstaller(speech_dir).engine_plan()
    assert (plan.binary, plan.update, plan.installed_version, plan.target_version) == (0, False, '0.18.0', '0.18.0')


@pytest.mark.parametrize('version,model,device,status,update_id', [
    ('0.9.4', engines.LEGACY_TTS_MODEL, 'gpu', 'update_available', 'speech'),
    ('0.18.0', engines.LEGACY_TTS_MODEL, 'gpu', 'update_available', 'tts_model'),
    ('0.18.0', engines.LEGACY_TTS_MODEL, 'cpu', 'update_available', 'tts_model'),
    (None, None, 'gpu', 'not_installed', None),
    ('0.18.0', engines.TTS_MODEL, 'cpu', 'ready', None),
    ('0.18.0', engines.TTS_MODEL_CPU, 'gpu', 'ready', None),
])
def test_voice_update_notice(tmp_path, speech_dir, monkeypatch, version, model, device, status, update_id):
    monkeypatch.setattr(tts.httpx, 'Client', no_network)
    cfg = load_config(data_dir=tmp_path)
    cfg.tts.enabled = True
    cfg.tts.device = device
    if version:
        install(speech_dir, version)
    path = tmp_path / 'voice.gguf'
    if model:
        path.write_bytes(b'model')
    monkeypatch.setattr(engines, 'speech_models', lambda exe: [
        dict(name=name, files=[dict(fetched=name == model, path=str(path))])
        for name in (engines.LEGACY_TTS_MODEL, engines.TTS_MODEL, engines.TTS_MODEL_CPU)
    ])

    inventory = engines.engine_inventory(tmp_path, cfg)
    voice_model = next(item for item in inventory['items'] if item['id'] == 'tts_model')
    assert voice_model['status'] == status
    assert voice_model['installed_version'] == model
    if update_id is None:
        assert inventory['updates'] == []
        return
    [update] = inventory['updates']
    assert update['id'] == update_id
    assert update['action_href'] == '#settings/look'
    assert '今の声はそのまま引き継ぎます。' in update['message']
    if update_id == 'speech':
        assert (update['installed_version'], update['target_version']) == (version, '0.18.0')
        assert '新しい音声エンジンと声のモデル（Irodori-TTS v5）' in update['message']
    else:
        assert update['installed_version'] == engines.LEGACY_TTS_MODEL
        assert update['target_version'] == engines.tts_model_for_device(device)
        assert '声のモデルを Irodori-TTS v5 に更新できます。' in update['message']


def test_inventory_and_cleanup_protect_live_versions_and_models(tmp_path, speech_dir, monkeypatch):
    monkeypatch.setattr(tts, 'SPEECH_VERSION', '0.18.0')
    monkeypatch.setattr(tts.httpx, 'Client', no_network)
    legacy = install(speech_dir, '0.8.8', root=True)
    legacy_parts = ('bin', 'speech.zip', 'SHA256SUMS', 'speech.zip.part')
    (legacy / 'speech.zip.part').write_bytes(b'old partial')
    old = install(speech_dir, '0.9.4')
    cfg = load_config(data_dir=tmp_path)
    cfg.tts.enabled = True
    cfg.models.stt = 'local/haas-ja'
    choice = 'ruri-v3-30m'
    cfg.models.embedding = f'local/{choice}'
    embed = EmbeddingInstaller(tmp_path / 'models')
    spec = MODELS[choice]
    pinned = embed.directory / spec.repo / spec.revision
    for name, size in embed.sizes(choice).items():
        file = pinned / name
        file.parent.mkdir(parents=True, exist_ok=True)
        with file.open('wb') as stream:
            stream.truncate(size)
    retired = pinned.with_name('prior-revision')
    retired.mkdir()
    (retired / 'old.onnx').write_bytes(b'old embedding')
    cache = tmp_path / 'speech.cpp' / 'models'
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    cache.mkdir(parents=True)
    voice = tmp_path / 'characters' / 'person' / 'voice' / 'ref.gguf'
    voice.parent.mkdir(parents=True)
    voice.write_bytes(b'reference')
    irodori, haas, obsolete = [cache / f'{name}.gguf' for name in ('irodori', 'haas', 'retired')]
    for model in (irodori, haas, obsolete):
        model.write_bytes(b'model')
    local_models = {engines.TTS_MODEL: [irodori], 'haas-ja-v1.0': [haas], 'retired': [obsolete, irodori, voice]}
    def models(command, **kwargs):
        assert command[1:] == ['models', '--json']
        payload = [dict(name=name, files=[dict(fetched=True, path=str(p)) for p in paths])
                   for name, paths in local_models.items()]
        return SimpleNamespace(stdout=json.dumps({'models': payload}).encode())

    monkeypatch.setattr('cbs.tts_download.subprocess.run', models)

    inventory = engines.engine_inventory(tmp_path, cfg)
    items = {item['id']: item for item in inventory['items']}
    assert items['speech']['status'] == 'update_available'
    assert items['speech']['used_by'] == ['声の読み上げ', '声で入力']
    assert items['tts_model']['status'] == items['stt_model']['status'] == 'ready'
    assert items[f'embedding_model:{choice}']['size_bytes'] == sum(embed.sizes(choice).values())
    assert inventory['updates'][0]['installed_version'] == '0.9.4'
    embedding_id = f'embedding:{spec.repo}:{retired.name}'
    assert [item['id'] for item in inventory['reclaimable']['items']] == [embedding_id]
    assert not engines.cleanup_engines(tmp_path, cfg, ['speech:version:0.9.4'])['removed']
    assert old.is_dir()

    latest = install(speech_dir, '0.18.0')
    (latest / 'bin' / 'speech.dll').write_bytes(b'invalid')
    assert [item['id'] for item in engines.engine_inventory(tmp_path, cfg)['reclaimable']['items']] == [embedding_id]
    (latest / 'bin' / 'speech.dll').write_bytes(b'dll')
    monkeypatch.setattr(engines, 'OBSOLETE_SPEECH_MODELS', ('retired', engines.TTS_MODEL, 'haas-ja-v1.0'))
    inventory = engines.engine_inventory(tmp_path, cfg)
    assert not inventory['updates']
    candidates = {item['id']: item['size_bytes'] for item in inventory['reclaimable']['items']}
    assert set(candidates) == {'speech:version:0.9.4', 'speech:legacy:0.8.8', embedding_id, 'speech:model:retired'}
    assert candidates['speech:model:retired'] == obsolete.stat().st_size

    invalid = engines.cleanup_engines(tmp_path, cfg, [embedding_id, '../characters/person/voice', str(voice)])
    assert not invalid['removed'] and retired.exists() and voice.exists()
    called = []
    result = engines.cleanup_engines(tmp_path, cfg, stop_services=lambda: called.append(True))
    assert called == [True]
    assert set(result['removed']) == set(candidates) and not result['skipped']
    assert result['freed_bytes'] == sum(candidates.values())
    assert not result['inventory']['reclaimable']['items']
    assert not old.exists() and not retired.exists() and not obsolete.exists()
    assert all(not (legacy / name).exists() for name in legacy_parts)
    assert all(path.exists() for path in (latest / 'bin' / 'speech.exe', pinned, irodori, haas, voice))


def test_cleanup_skips_locked_files(tmp_path, speech_dir, monkeypatch):
    monkeypatch.setattr(engines, 'speech_models', lambda exe: [])
    old = install(speech_dir, '0.8.8')
    install(speech_dir, tts.SPEECH_VERSION)
    cfg = load_config(data_dir=tmp_path)

    def locked(path):
        assert path == old
        raise PermissionError('locked')

    monkeypatch.setattr(engines.shutil, 'rmtree', locked)
    result = engines.cleanup_engines(tmp_path, cfg)
    assert result['removed'] == [] and result['skipped'] == ['speech:version:0.8.8']
    assert result['freed_bytes'] == 0 and result['message'] == engines.LOCKED_MESSAGE
    assert old.exists() and result['inventory']['reclaimable']['items']


def test_cleanup_rechecks_target_after_stopping_services(tmp_path, speech_dir, monkeypatch):
    monkeypatch.setattr(engines, 'speech_models', lambda exe: [])
    old = install(speech_dir, '0.8.8')
    current = install(speech_dir, tts.SPEECH_VERSION)
    cfg = load_config(data_dir=tmp_path)
    result = engines.cleanup_engines(tmp_path, cfg, stop_services=lambda: (current / 'speech.zip').unlink())
    assert not result['removed'] and result['skipped'] == ['speech:version:0.8.8']
    assert old.exists() and not result['inventory']['reclaimable']['items']


def test_cleanup_api_is_local_and_checks_origin_and_trial(pipeline):
    app = create_app(pipeline)
    local = TestClient(app)
    remote = TestClient(app, base_url=REMOTE_URL, client=('127.0.0.1', 40000))
    assert local.put('/api/remote/enabled', json={'enabled': True}).status_code == 200
    approve(local, remote)
    assert remote.get('/api/remote/status').json()['approved'] is True
    assert remote.get('/api/engines').status_code == 403
    assert remote.post('/api/engines/cleanup', json={}).status_code == 403
    assert local.get('/api/engines').status_code == 200
    assert local.post('/api/engines/cleanup', json={}, headers={'Origin': 'https://another.invalid'}).status_code == 403
    clean = local.post('/api/engines/cleanup', json={'ids': []}, headers={'Origin': 'http://testserver'})
    assert clean.status_code == 200 and clean.json()['removed'] == []
    app.state.first_run = True
    assert local.get('/api/engines').json()['trial'] is True
    assert local.post('/api/engines/cleanup', json={}).status_code == 403
