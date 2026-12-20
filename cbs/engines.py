"""Offline inventory and explicit cleanup of Awalia's local engine and model files."""
import os
from pathlib import Path
import shutil
import stat
from subprocess import SubprocessError
from zipfile import BadZipFile

from cbs import tts
from cbs.embedding_download import EmbeddingInstaller
from cbs.llm.local import MODELS
from cbs.tts_download import LEGACY_TTS_MODEL, TTS_MODEL, TTS_MODEL_CPU, speech_models, tts_model_for_device


OBSOLETE_SPEECH_MODELS = (LEGACY_TTS_MODEL,)
LOCKED_MESSAGE = '一部は使用中のため残りました。アプリを再起動してからもう一度お試しください。'


def _children(directory):
    try:
        return sorted(directory.iterdir())
    except OSError:
        return []


def _size(path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError('linked asset')
    if stat.S_ISDIR(info.st_mode):
        return sum(_size(child) for child in path.iterdir())
    if stat.S_ISREG(info.st_mode):
        return info.st_size
    raise OSError('unsupported asset')


def _safe_paths(root, paths):
    """Reject aliases and redirects at every level of an owned asset path."""
    sizes = []
    for path in paths:
        relative = path.absolute().relative_to(root)
        if not relative.parts or '..' in relative.parts or path.resolve() != root / relative:
            raise OSError('asset outside its directory')
        sizes.append(_size(path))
    return sizes


def _catalog(exe):
    try:
        models = speech_models(exe)
        return {m['name']: m['files'] for m in models if isinstance(m, dict)
                and isinstance(m.get('name'), str) and isinstance(m.get('files'), list)}
    except (OSError, SubprocessError, ValueError, TypeError, KeyError):
        return {}


def _verified_exe(data, release):
    try:
        _safe_paths(data, [release.directory / name for name in ('bin', 'speech.zip', 'SHA256SUMS')])
        return tts.verify_speech_release(release.directory, release.version, repair=False)
    except (OSError, ValueError, RuntimeError, BadZipFile):
        return None


def _inventory(data_dir, config, voice_installer=None, stt_installer=None, embedding_installer=None):
    data = Path(data_dir).resolve()
    speech_root = data / 'tools' / 'speech'
    voice_root = Path(getattr(voice_installer, 'directory', speech_root)).absolute()
    stt_root = Path(getattr(stt_installer, 'directory', speech_root)).absolute()
    embedding = embedding_installer or EmbeddingInstaller(data / 'models')
    items, updates, reclaimable, paths_by_id = [], [], [], {}

    def candidate(root, paths, item_id, kind, label):
        if not paths:
            return
        try:
            size = sum(_safe_paths(root, paths))
        except (OSError, ValueError, RuntimeError):
            return
        reclaimable.append(dict(id=item_id, kind=kind, label=label, size_bytes=size))
        paths_by_id[item_id] = (root, paths)

    def item(item_id, label, kind, installed, target, used_by, size, href):
        status = 'not_installed' if not installed else 'ready' if installed == target else 'update_available'
        summary = '未導入' if not installed else f'{installed} を利用中' if used_by else f'{installed} を取得済み'
        entry = dict(id=item_id, label=label, kind=kind, status=status, installed_version=installed,
                     target_version=target, used_by=used_by, size_bytes=size, update_href=href,
                     summary=summary, update_available=status == 'update_available')
        items.append(entry)
        return entry

    target = tts.SPEECH_VERSION
    target_version = tts.parse_semver(target)
    voice_active = config.tts.enabled and config.tts.engine == 'speech.cpp'
    stt_choice = config.models.stt.removeprefix('local/') if (config.models.stt or '').startswith('local/') else None
    stt_catalog = {choice: spec.catalog for choice, spec in config.stt.local_models.items()}
    speech_used = (['声の読み上げ'] if voice_active else []) + (['声で入力'] if stt_choice in stt_catalog else [])
    href = '#settings/screen' if stt_choice in stt_catalog and not voice_active else '#settings/look'
    catalogs = {}
    target_catalogs = []
    active = None
    for root in dict.fromkeys((voice_root, stt_root)):
        directory = tts.release_directory(root, target)
        releases = tts.installed_speech_releases(root)
        current = next((r for r in releases if r.version == target and r.directory == directory), None)
        release = current or next((r for r in releases if tts.parse_semver(r.version) < target_version), None)
        exe = _verified_exe(data, release) if release else None
        if exe:
            catalogs[root] = _catalog(exe)
        if active is None:
            active = release
        if current and exe:
            target_catalogs.append(catalogs[root])
            for child in _children(root):
                version = tts.parse_semver(child.name)
                if child.is_dir() and child.name.startswith('v') and version and version < target_version:
                    candidate(data, [child], f'speech:version:{child.name[1:]}', 'speech_old_version',
                              f'古い音声エンジン（{child.name[1:]}）')
            legacy_versions = [asset.split('-')[1] for asset in tts.speech_checksums(root)
                               if asset.startswith('speech-') and tts.parse_semver(asset)]
            if directory != root and len(legacy_versions) == 1 and tts.parse_semver(legacy_versions[0]) < target_version:
                legacy_files = [root / name for name in ('bin', 'speech.zip', 'speech.zip.part', 'SHA256SUMS')]
                candidate(data, [path for path in legacy_files if os.path.lexists(path)], f'speech:legacy:{legacy_versions[0]}',
                          'speech_old_version', f'古い音声エンジン（{legacy_versions[0]}）')

    label = '音声エンジン（speech.cpp）'
    version = active.version if active else None
    size = 0
    if active:
        try:
            size = sum(_size(active.directory / name) for name in ('bin', 'speech.zip', 'SHA256SUMS'))
        except OSError:
            pass
    item('speech', label, 'engine', version, target, speech_used, size, href)
    if version and version != target:
        updates.append(dict(id='speech', label=label, installed_version=version, target_version=target, action_href=href,
                            message=f'{label}を {version} から {target} に更新できます。今の声やモデルは引き継ぎます。'))

    def fetched_files(files):
        return {path for f in files if isinstance(f, dict) and f.get('fetched') and isinstance(f.get('path'), str)
                and (path := Path(f['path'])).is_file()}

    def model_item(item_id, label, models, model, used_by, href, *, installed_model=None):
        installed_model = installed_model or model
        files = fetched_files(models.get(installed_model, ()))
        size = 0
        for path in files:
            try:
                size += path.stat().st_size
            except OSError:
                pass
        return item(item_id, label, 'model', installed_model if files else None, model, used_by, size, href)

    voice_models = catalogs.get(voice_root, {})
    preferred = tts_model_for_device(config.tts.device)
    current_model = next((name for name in dict.fromkeys((preferred, TTS_MODEL, TTS_MODEL_CPU))
                          if fetched_files(voice_models.get(name, ()))), None)
    voice_model = model_item('tts_model', '声のモデル（Irodori-TTS）', voice_models, current_model or preferred,
                             ['声の読み上げ'] if voice_active else [], '#settings/look',
                             installed_model=current_model or LEGACY_TTS_MODEL)
    if voice_model['update_available']:
        voice_href = voice_model['update_href']
        speech_update = next((u for u in updates if u['id'] == 'speech' and u['action_href'] == voice_href), None)
        if speech_update:
            speech_update['message'] = '新しい音声エンジンと声のモデル（Irodori-TTS v5）に更新できます。今の声はそのまま引き継ぎます。'
        elif version == target:
            updates.append(dict(id='tts_model', label=voice_model['label'], installed_version=LEGACY_TTS_MODEL,
                                target_version=preferred, action_href=voice_href,
                                message='声のモデルを Irodori-TTS v5 に更新できます。今の声はそのまま引き継ぎます。'))
    for choice, model in stt_catalog.items():
        model_item('stt_model' if len(stt_catalog) == 1 else f'stt_model:{choice}', f'音声入力モデル（{model}）',
                   catalogs.get(stt_root, {}), model, ['声で入力'] if stt_choice == choice else [], '#settings/screen')

    # The catalog supplies filenames, but deletion is confined to the CLI's model cache
    # and excludes files also listed under a current or unrecognized model name.
    cache = os.getenv('LOCALAPPDATA')
    replacement_ready = any(fetched_files(catalog.get(model, ())) for catalog in target_catalogs
                            for model in (TTS_MODEL, TTS_MODEL_CPU))
    if cache and OBSOLETE_SPEECH_MODELS and replacement_ready:
        cache_root = Path(cache).resolve()
        models_root = cache_root / 'speech.cpp' / 'models'
        catalog = {}
        for models in catalogs.values():
            for name, files in models.items():
                catalog.setdefault(name, []).extend(files)
        current_models = {TTS_MODEL, TTS_MODEL_CPU, config.tts.model, *stt_catalog.values()}
        obsolete = set(OBSOLETE_SPEECH_MODELS) - current_models
        protected = {p.resolve() for name, files in catalog.items() if name not in obsolete for p in fetched_files(files)}
        for model in sorted(obsolete):
            paths = []
            for path in sorted(fetched_files(catalog.get(model, ()))):
                if path.is_relative_to(models_root) and path.resolve() not in protected:
                    paths.append(path)
                    protected.add(path.resolve())
            candidate(cache_root, paths, f'speech:model:{model}', 'speech_old_model', f'古い音声モデル（{model}）')

    revisions = {}
    for choice, spec in MODELS.items():
        revisions.setdefault(spec.repo, set()).add(spec.revision)
        try:
            plan = embedding.plan(choice)
        except OSError:
            plan = {}
        if plan.get('ready') or config.models.embedding == f'local/{choice}':
            item(f'embedding_model:{choice}', f'記憶検索モデル（{choice}）', 'model',
                 spec.revision if plan.get('ready') else None, spec.revision,
                 ['記憶の検索'] if config.models.embedding == f'local/{choice}' else [], plan.get('completed', 0), '#settings/ai')
    for repo, current in revisions.items():
        for child in _children(Path(getattr(embedding, 'directory', data / 'models')) / repo):
            if child.is_dir() and child.name not in current:
                candidate(data, [child], f'embedding:{repo}:{child.name}', 'embedding_old_revision',
                          f'古い記憶検索モデル（{repo} / {child.name}）')

    return dict(items=items, updates=updates,
                reclaimable=dict(total_bytes=sum(it['size_bytes'] for it in reclaimable), items=reclaimable)), paths_by_id


def engine_inventory(data_dir, config, *, voice_installer=None, stt_installer=None, embedding_installer=None):
    inventory, _ = _inventory(data_dir, config, voice_installer, stt_installer, embedding_installer)
    return inventory


def cleanup_engines(data_dir, config, item_ids=None, *, stop_services=None):
    inventory, candidates = _inventory(data_dir, config)
    requested = list(dict.fromkeys(candidates if item_ids is None else item_ids))
    if any(item not in candidates for item in requested):
        return dict(removed=[], skipped=requested, freed_bytes=0, inventory=inventory,
                    message='整理できる項目が変わりました。内容を確認してください。')
    if not requested:
        return dict(removed=[], skipped=[], freed_bytes=0, inventory=inventory, message='')
    services_stopped = True
    if stop_services and any(item.startswith('speech:') for item in requested):
        try:
            stop_services()
        except (OSError, SubprocessError):
            services_stopped = False
    old_binaries = {item for item in requested if item.startswith(('speech:version:', 'speech:legacy:'))}
    target_ready = True
    if old_binaries:
        data = Path(data_dir).resolve()
        version = tts.SPEECH_VERSION
        directory = tts.release_directory(data / 'tools' / 'speech', version)
        target_ready = _verified_exe(data, tts.SpeechRelease(version, directory)) is not None
    old_models = {item for item in requested if item.startswith('speech:model:')}
    if old_models and stop_services and services_stopped:
        _, current_candidates = _inventory(data_dir, config)
        old_models = {item for item in old_models if current_candidates.get(item) != candidates[item]}
    else:
        old_models = set()
    removed, skipped, freed = [], [], 0
    for item_id in requested:
        root, paths = candidates[item_id]
        try:
            if not services_stopped and item_id.startswith('speech:'):
                raise OSError('speech in use')
            if not target_ready and item_id in old_binaries:
                raise OSError('target release is no longer verified')
            if item_id in old_models:
                raise OSError('replacement model is no longer available')
            sizes = _safe_paths(root, paths)
            for path, size in zip(paths, sizes, strict=True):
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()
                freed += size
            removed.append(item_id)
        except (OSError, ValueError, RuntimeError):
            skipped.append(item_id)
    return dict(removed=removed, skipped=skipped, freed_bytes=freed, inventory=engine_inventory(data_dir, config),
                message=LOCKED_MESSAGE if skipped else '')
