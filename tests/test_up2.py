"""UP2 uses fake archives, subprocesses and synthesis. The bundled previews are real assets."""
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from cbs import engines, tts, tts_download as download
from cbs.config import TTSConfig, VoiceStyle, load_config
from cbs.tts import SpeechServer, TTSError, VoiceConfig, speech_payload
from test_bootstrap import minimal_input, package_data
from test_m10_tts import FakeServer, FakeSpeech, wav
from test_up1 import install
from test_web_bootstrap import app_for, finish


@pytest.fixture
def speech_cli(monkeypatch):
    settings = SimpleNamespace(device='cpu', models=[], commands=[])

    class Process:
        code = None

        def poll(self): return self.code
        def terminate(self): self.code = 0
        def wait(self, **kwargs): return self.code

    def run(command, **kwargs):
        settings.commands.append(command)
        match command[1]:
            case 'devices':
                return SimpleNamespace(stdout=f'Device0 {settings.device} Fake\nCPU cpu Fake'.encode())
            case 'models':
                return SimpleNamespace(stdout=json.dumps({'models': settings.models}).encode())
            case 'voice':
                Path(command[-1]).write_bytes(b'encoded voice')
            case _:
                pytest.fail(f'Unexpected CLI {command[1:]}')

    def popen(command, **kwargs):
        settings.commands.append(command)
        process = Process()
        if command[1] == 'pull':
            name, quant = command[2].split(':')
            model = next(m for m in settings.models if m['name'] == name)
            file = next(f for f in model['files'] if f['type'] == quant)
            Path(file['path']).write_bytes(b'fake model')
            file['fetched'] = True
            process.code = 0
        else:
            assert command[1] == 'serve'
        return process

    class Health:
        def __enter__(self): return self
        def __exit__(self, *args): pass

        def get(self, url):
            assert url.endswith('/health') and url.startswith('http://127.0.0.1:')
            return SimpleNamespace(is_success=True)

    monkeypatch.setattr(tts.subprocess, 'run', run)
    monkeypatch.setattr(tts.subprocess, 'Popen', popen)
    monkeypatch.setattr(tts.httpx, 'Client', lambda **kwargs: Health())
    return settings


def model(name, path, quant='q8_0', *, fetched=True):
    if fetched:
        path.write_bytes(b'fake model')
    return {'name': name, 'files': [dict(type=quant, path=str(path), size=123, fetched=fetched)]}


def test_pinned_release_and_default_config(tmp_path):
    assert tts.SPEECH_VERSION == '0.18.0'
    assert tts.RELEASE.endswith('/releases/download/v0.18.0')
    assert tts.ASSET == 'speech-0.18.0-windows-x64-vulkan.zip'
    config = load_config(data_dir=tmp_path).tts
    assert config.duration_scale == TTSConfig().duration_scale == 1.0
    assert config.styles['speech.cpp'] == TTSConfig().styles['speech.cpp']
    assert len(config.styles['speech.cpp'].values) == 8


def test_partial_settings_toml_with_legacy_emoji_mode(tmp_path):
    (tmp_path / 'settings.toml').write_text(
        '[tts]\nduration_scale = 0.8\n[tts.styles."speech.cpp"]\nmode = "emoji"\n'
        '[tts.styles."speech.cpp".values]\nsmile = "🙂"\n', encoding='utf-8')
    config = load_config(data_dir=tmp_path).tts
    assert config.duration_scale == .8
    assert config.styles['speech.cpp'].mode == 'emoji'
    assert config.styles['speech.cpp'].values['smile'] == '🙂'
    old = speech_payload('また会えたね。', 'sad', config, VoiceConfig(), model_name=download.LEGACY_TTS_MODEL)
    new = speech_payload('また会えたね。', 'sad', config, VoiceConfig())
    assert old['input'] == '😢 また会えたね。'
    assert new['input'] == 'また会えたね。' and new['instructions'] == TTSConfig().styles['speech.cpp'].values['sad']
    assert old['duration_scale'] == 0.8 and 'duration_scale' not in new and config.duration_scale == 0.8


@pytest.mark.parametrize('detected,device,name,quant', [
    ('gpu', 'gpu', download.TTS_MODEL, 'q8_0'),
    ('igpu', 'gpu', download.TTS_MODEL, 'q8_0'),
    ('cpu', 'cpu', download.TTS_MODEL_CPU, 'q4_k'),
])
def test_device_choice_capabilities_and_download(tmp_path, speech_cli, detected, device, name, quant):
    tools = tmp_path / 'tools' / 'speech'
    config = TTSConfig()
    assert tts.voice_capabilities(tmp_path, config) == {'design': True, 'device': 'unknown', 'model': download.TTS_MODEL}
    install(tools, tts.SPEECH_VERSION)
    speech_cli.device = detected
    speech_cli.models = [model(name, tmp_path / 'model.gguf', quant, fetched=False)]

    installer = download.SpeechInstaller(tools)
    plan = installer.plan('auto')
    assert (plan['engine_bytes'], plan['download_bytes'], plan['model'], plan['ready']) == (0, 123, quant, False)
    assert ('v5-MF / q4' if device == 'cpu' else 'v5 / q8') in plan['reason']
    assert tts.voice_capabilities(tmp_path, config) == {'design': device == 'gpu', 'device': device, 'model': name}
    assert tts.voice_capabilities(tmp_path, TTSConfig(device='cpu'))['model'] == download.TTS_MODEL_CPU
    assert tts.voice_capabilities(tmp_path, TTSConfig(engine='external'))['device'] == device
    finished = []
    assert installer.acquire('auto', threading.Event(), lambda *args: finished.append(args)) == (quant, plan['reason'])
    assert ('model', 123, 123) in finished
    assert any(command[1:] == ['pull', f'{name}:{quant}'] for command in speech_cli.commands)
    assert installer.plan('auto')['ready']


@pytest.mark.parametrize('version,name,steps', [
    (tts.SPEECH_VERSION, download.TTS_MODEL_CPU, False),
    (tts.SPEECH_VERSION, download.TTS_MODEL, True),
    ('0.9.4', download.LEGACY_TTS_MODEL, True),
])
def test_preset_server_cpu_steps_and_combining(tmp_path, speech_cli, version, name, steps):
    tools = tmp_path / 'tools' / 'speech'
    release = install(tools, version)
    path = tmp_path / 'installed.gguf'
    # CPU auto prefers q4, but the previously downloaded q8 still works offline.
    speech_cli.models = [model(name, path)]
    config, voice = TTSConfig(), VoiceConfig(mode='preset', preset='f4')
    server = SpeechServer(tools)
    (tmp_path / 'voice').mkdir()
    try:
        server.start(config, voice, tmp_path)
        assert server.model_name == name
        command = speech_cli.commands[-1]
        assert command[:3] == [str(release / 'bin' / 'speech.exe'), 'serve', str(path)]
        assert command[command.index('--device') + 1] == 'cpu'
        assert ('--steps' in command) == steps
        if steps:
            assert command[command.index('--steps') + 1] == '16'
        assert command[-2:] == ['--add-voice', f'partner={tts.preset_voice_path("f4")}']
        (tmp_path / 'voice' / 'sample.wav').write_bytes(wav())
        clone = server.combine(config, tmp_path, ['sample.wav'])
        assert (tmp_path / 'voice' / clone).is_file()
        assert speech_cli.commands[-1][:3] == command[:1] + ['voice', str(path)]
        if version == '0.9.4':
            before = len(speech_cli.commands)
            plan = download.SpeechInstaller(tools).plan('auto')
            assert plan['engine_update'] and not plan['ready'] and plan['model_bytes'] == download.MODEL_BYTES['q8_0']
            assert len(speech_cli.commands) == before
            assets = engines.engine_inventory(tmp_path, load_config(data_dir=tmp_path))
            assert assets['updates'][0]['target_version'] == '0.18.0'
            voice_model = next(item for item in assets['items'] if item['id'] == 'tts_model')
            assert voice_model['installed_version'] == name and voice_model['size_bytes'] == path.stat().st_size
            assert voice_model['update_available']
    finally:
        server.stop()
    assert server.model_name is None


def test_installed_model_prefers_requested_quant_then_falls_back(tmp_path, speech_cli):
    preferred = model(download.TTS_MODEL_CPU, tmp_path / 'default.gguf', 'q4_k')
    alternate = model(download.TTS_MODEL_CPU, tmp_path / 'alternate.gguf')
    legacy = model(download.LEGACY_TTS_MODEL, tmp_path / 'old.gguf')
    preferred['files'] = alternate['files'] + preferred['files']
    speech_cli.models = [legacy, preferred]
    assert download.installed_model_info('fake', 'q4_k', 'cpu') == (str(tmp_path / 'default.gguf'), download.TTS_MODEL_CPU)
    assert download.installed_model('fake', 'q8_0') == str(tmp_path / 'alternate.gguf')
    (tmp_path / 'default.gguf').unlink()
    assert download.installed_model_info('fake', 'q4_k', 'cpu')[0] == str(tmp_path / 'alternate.gguf')
    (tmp_path / 'alternate.gguf').unlink()
    assert download.installed_model('fake', 'q4_k') == str(tmp_path / 'old.gguf')
    (tmp_path / 'old.gguf').unlink()
    with pytest.raises(TTSError, match=tts.MODEL_MISSING):
        download.installed_model('fake', 'q4_k')


def test_payload_and_old_settings_fallback():
    config = TTSConfig(styles={'speech.cpp': VoiceStyle(mode='emoji', values={'smile': '😊'})}, duration_scale=.8)
    voice = VoiceConfig(mode='design', description='落ち着いた声。', seed=42)
    text = '今日は一緒にお茶を飲みましょう。'
    payload = speech_payload(text, 'smile', config, voice)
    style = TTSConfig().styles['speech.cpp'].values['smile']
    assert payload == {'input': text, 'voice': 'none', 'response_format': 'wav', 'voice_caption': voice.description,
                       'instructions': style, 'seed': 42}
    old = speech_payload(text, 'smile', config, voice, model_name=download.LEGACY_TTS_MODEL)
    assert old['input'] == f'😊 {text}' and old['instructions'] == voice.description and 'voice_caption' not in old
    assert old['duration_scale'] == 0.8
    preset = voice.model_copy(update={'mode': 'preset', 'preset': 'f2'})
    payload.pop('voice_caption')
    assert speech_payload(text, 'smile', config, preset) == {**payload, 'voice': 'partner'}
    voice.sample_reference = 'sample.wav'
    assert speech_payload(text, 'smile', config, voice, model_name=download.TTS_MODEL_CPU) == {**payload, 'voice': 'partner'}


@pytest.mark.parametrize('scale,legacy', [(0.8, 0.8), (1.0, 0.8), (0.9, 0.9), (1.15, 1.15)])
def test_duration_scale_only_sent_for_legacy_v41(scale, legacy):
    config, voice = TTSConfig(duration_scale=scale), VoiceConfig()
    old = speech_payload('また会えたね。', 'neutral', config, voice, model_name=download.LEGACY_TTS_MODEL)
    assert old['duration_scale'] == legacy
    for model_name in (download.TTS_MODEL, download.TTS_MODEL_CPU):
        payload = speech_payload('また会えたね。', 'neutral', config, voice, model_name=model_name)
        assert 'duration_scale' not in payload
    assert config.duration_scale == scale


def test_cpu_keeps_existing_design_sample_and_rejects_regeneration(pipeline, tmp_path):
    server, transport = FakeServer(), FakeSpeech()
    server.model_name = download.TTS_MODEL_CPU
    service = tts.TTSService(tmp_path, tmp_path, server=server, transport=transport)
    pipeline.config.tts.enabled = True
    directory = tmp_path / 'fixture'
    (directory / 'voice').mkdir(parents=True)
    (directory / 'voice' / 'sample-old.wav').write_bytes(wav())
    tts.write_voice(directory, VoiceConfig(description='以前からの声。', sample_reference='sample-old.wav'))
    assert service.synthesize(pipeline, '今までの声で読み上げます。', directory=directory) == wav()
    assert [body['voice'] for _, body in transport.calls] == ['partner']
    with pytest.raises(TTSError, match='高速モデルでは説明文から声を作れません'):
        service.design_sample(pipeline, directory, regenerate=True)
    assert len(transport.calls) == 1


@pytest.mark.parametrize('prefix', ['/api/voice', '/api/setup/voice'])
def test_preset_api_and_saved_voice(pipeline, tmp_path, prefix):
    app, root = app_for(pipeline, tmp_path)
    service = app.state.tts
    service.transport, service.server = FakeSpeech(), FakeServer()
    directory = (root / 'fixture' if prefix == '/api/voice' else service.audio_dir.parent / 'setup_voice')
    (directory / 'voice').mkdir(parents=True, exist_ok=True)
    (directory / 'voice' / 'old.gguf').write_bytes(b'old reference')
    tts.write_voice(directory, VoiceConfig(mode='clone', reference='old.gguf'))
    with TestClient(app) as client:
        public = client.get(prefix).json()
        assert public['capabilities'] == {'design': True, 'device': 'unknown', 'model': download.TTS_MODEL}
        presets = public['presets']
        assert [p['id'] for p in presets] == [f'{group}{n}' for group in 'fm' for n in range(1, 7)]
        for preset in presets:
            assert preset.keys() == {'id', 'group', 'label', 'preview_url'}
            voice_file = tts.preset_voice_path(preset['id'])
            assert voice_file.suffix == '.gguf' and voice_file.read_bytes().startswith(b'GGUF')
            preview = client.get(preset['preview_url'])
            assert preview.status_code == 200 and preview.headers['Content-Type'] == 'audio/mpeg'
            assert preview.content == tts.preset_preview_path(preset['id']).read_bytes()
        for preset_id in ('unknown', 'f1.mp3', '%2e%2e%2ff1', '%2e%2e%5cf1'):
            assert client.get(f'/api/voice/presets/{preset_id}/preview').status_code == 404
        settings = {**pipeline.config.tts.model_dump(), 'enabled': True}
        for preset_id in ('', 'unknown', '../f1'):
            invalid = {'mode': 'preset', 'preset': preset_id}
            assert client.post(prefix + '/candidate', json={'voice': invalid, 'tts': settings}).status_code == 422
            assert client.put(prefix, json=invalid).status_code == 422
        voice = {'mode': 'preset', 'preset': 'f4'}
        result = client.post(prefix + '/candidate', json={'voice': voice, 'tts': settings})
        assert result.status_code == 200, result.text
        token = result.json()['candidate_id']
        candidate = Path(app.state.voice_candidates.name) / token
        assert not list((candidate / 'voice').iterdir())
        response = client.post(prefix + '/preview', json={'candidate_id': token, 'expression': 'smile'})
        assert response.status_code == 200 and response.headers['Content-Type'] == 'audio/wav'
        assert service.transport.calls[-1][1]['voice'] == 'partner'
        assert 'instructions' in service.transport.calls[-1][1]
        assert 'voice_caption' not in service.transport.calls[-1][1]
        assert client.get(prefix).json()['voice']['mode'] == 'clone'
        assert client.put('/api/settings', json={'tts': settings}).status_code == 200
        saved = client.put(prefix, json={**voice, 'candidate_id': token})
        assert saved.status_code == 200, saved.text
        assert saved.json()['voice']['preset'] == 'f4' and tts.read_voice(directory).mode == 'preset'
        assert list((directory / 'voice').iterdir()) == [directory / 'voice' / 'old.gguf']
        assert client.put(prefix, json={'mode': 'preset', 'preset': 'm6'}).json()['voice']['preset'] == 'm6'


def test_bootstrap_inherits_preset_without_generating_a_design(pipeline, tmp_path):
    app, root = app_for(pipeline, tmp_path)
    app.state.tts.server = FakeServer()
    (tmp_path / 'setup_voice' / 'voice').mkdir(parents=True)
    (tmp_path / 'setup_voice' / 'voice' / 'old.wav').write_bytes(wav())
    with TestClient(app) as client:
        assert client.put('/api/settings', json={'tts': {'enabled': True}}).status_code == 200
        assert client.put('/api/setup/voice', json={'mode': 'preset', 'preset': 'm6'}).status_code == 200
        pipeline.client.json_responses = [package_data(), {'problems': []}, {'introduction': '紹介文', 'open_now': []}]
        data = minimal_input()
        created = finish(client, client.post('/api/bootstrap/create', json=data.model_dump(mode='json', by_alias=True)))
        assert created['status'] == 'done', created
        assert client.post(f"/api/bootstrap/jobs/{created['id']}/confirm").status_code == 200
        directory = root / data.id
        saved = tts.read_voice(directory)
        assert (saved.mode, saved.preset, saved.description) == ('preset', 'm6', '')
        assert not (directory / 'voice' / 'old.wav').exists()


@pytest.mark.parametrize('replacement', [download.TTS_MODEL, download.TTS_MODEL_CPU])
def test_cleanup_requires_verified_target_with_fetched_replacement(tmp_path, monkeypatch, speech_cli, replacement):
    tools = tmp_path / 'tools' / 'speech'
    install(tools, '0.9.4')
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    cache = tmp_path / 'speech.cpp' / 'models'
    cache.mkdir(parents=True)
    old, new = cache / 'old.gguf', cache / 'new.gguf'
    legacy = model(download.LEGACY_TTS_MODEL, old)
    speech_cli.models = [legacy]
    config = load_config(data_dir=tmp_path)
    item_id = f'speech:model:{download.LEGACY_TTS_MODEL}'

    def candidates():
        return {item['id'] for item in engines.engine_inventory(tmp_path, config)['reclaimable']['items']}

    assert item_id not in candidates()
    latest = install(tools, tts.SPEECH_VERSION)
    current = model(replacement, new, fetched=False)
    speech_cli.models = [legacy, current]
    assert item_id not in candidates()
    current['files'][0]['fetched'] = True
    assert item_id not in candidates()  # A stale catalog flag is insufficient.
    new.write_bytes(b'replacement')
    (latest / 'bin' / 'speech.dll').write_bytes(b'tampered')
    assert item_id not in candidates()
    (latest / 'bin' / 'speech.dll').write_bytes(b'dll')
    assert item_id in candidates()
    config.tts.model = download.LEGACY_TTS_MODEL
    assert item_id not in candidates()
    config.tts.model = ''
    assert engines.cleanup_engines(tmp_path, config, [item_id], stop_services=new.unlink)['skipped'] == [item_id]
    assert old.exists()
    new.write_bytes(b'replacement')
    assert engines.cleanup_engines(tmp_path, config, [item_id], stop_services=lambda: None)['removed'] == [item_id]
    assert not old.exists() and new.is_file()
