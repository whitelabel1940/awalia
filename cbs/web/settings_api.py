"""Validated settings overlay and provider credentials (never returned)."""
import json
import os
import re
import time
import tomllib
from contextlib import ExitStack
from pathlib import Path
from threading import RLock
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request
from cbs.config import Config, PersonaConfig, overlay, key_env, key_set, embedding_model, read_secrets, apply_llm_mode, research_ready, research_provider
from cbs.character import effective_persona, write_persona
from cbs.llm import FakeLLMClient, RoutingLLMClient
from cbs.llm.failures import FailureState

SETTINGS_LOCK = RLock()

ALLOWED = {
    'research': {'enabled', 'shadow'},
    'display': {'split_replies', 'delay_user', 'read_seconds', 'typing_seconds', 'user_delay_seconds', 'bubble_max_seconds', 'split_min_chars', 'split_three_chars'},
    'costs': {'monthly_guide_usd', 'pause_autonomy'},
    'stt': {'auto_send', 'max_seconds', 'silence_seconds', 'silence_rms', 'device'},
    "early": {"notify"},
    "tts": {"enabled", "autoplay", "autoplay_proactive", "engine", "base_url", "model", "local_model", "device", "duration_scale", "cache_days", "styles"},
    "inner": {"show_monologue"},
    "autonomy": {"inner_life", "inner_life_interval_hours", "research", "research_daily_max", "activities_daily_max", "tools", "daily_life",
                 "quiet_start_hour", "quiet_end_hour", "opening", "reserved_gap_hours"},
    "pipeline": {"post_check"}, "models": {"actor", "decision", "judge", "steward", "embedding", "research", "vision", "stt"},
    "llm": {"providers", "mode", "zdr_only"},
    "simple": {"actor", "judge", "decision", "stt"},
}


def settings_candidate(cfg, body, data_dir):
    # TOML has no null. Persist a disabled model as an explicit empty string.
    for section in ('models', 'simple'):
        values = body.get(section, {})
        if 'decision' in values and values['decision'] is None:
            values['decision'] = ''
    base = cfg.model_dump()
    if cfg.llm.mode == "simple":
        base["models"] = cfg.llm.advanced_models or base["models"]
    for name, values in body.get("llm", {}).get("providers", {}).items():
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", name) or name in ("gemini", "openai", "openrouter", "anthropic"):
            raise ValueError()
        if set(values) - {"base_url", "api"} or values.get("api", "chat") != "chat":
            raise ValueError()
        url = urlsplit(values.get("base_url", ""))
        if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password or url.query or url.fragment:
            raise ValueError()
        values["api"] = "chat"
    new = apply_llm_mode(Config.model_validate(overlay(base, body), strict=True))
    # The transport credential is deliberately excluded from model_dump().
    new.telemetry = cfg.telemetry
    new._data_dir = data_dir
    for role, value in body.get("models", {}).items():
        if role == 'decision':
            # Models validates both the provider and the supported Decision model.
            continue
        if role in {"vision", "stt"} and value == "":
            continue
        provider, sep, model = value.partition("/")
        providers = {new.llm.provider, "gemini", *new.llm.providers}
        if role == "embedding":
            providers.add("local")
            providers.discard('anthropic')
        if role == 'stt':
            providers.add('local')
        if not sep or not model.strip() or provider not in providers:
            raise ValueError()
    return new


def toml_text(values):
    # A restored settings.toml holds arrays of tables (e.g. simple.actor_candidates). The backup
    # writer emits them as [[...]] and parses its own output, so a save can never leave a file
    # that stops the next start.
    from cbs.backup import toml_bytes
    return toml_bytes(values).decode("utf-8")


def atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    for attempt in range(5):
        try:
            tmp.replace(path)
            return
        except PermissionError as error:
            # Windows readers/scanners can briefly prevent an otherwise valid save.
            # Keep the previous file intact; do not retry other filesystem errors.
            if getattr(error, 'winerror', None) not in {5, 32, 33} or attempt == 4:
                raise
            time.sleep(.02 * 2 ** attempt)


def remember_partner(data_dir, character_id):
    """Keep the current partner in the app's settings, not only in one browser's storage."""
    path = Path(data_dir) / "settings.toml"
    with SETTINGS_LOCK:
        previous = tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        if previous.get("character", {}).get("id") != character_id:
            atomic_write(path, toml_text(overlay(previous, {"character": {"id": character_id}})))


def public_photo_settings(pipeline):
    from cbs.photos import vision_status
    values = vision_status(pipeline.config)
    values['accepted_types'] = ['image/png', 'image/jpeg', 'image/webp']
    with pipeline.store.connect() as db:
        values['notice_seen'] = bool(db.execute('SELECT 1 FROM photo_notice').fetchone())
    return values


def install_settings(app, pipeline, pipelines, data_dir, selected):
    from cbs.web.requests_api import install_requests
    install_requests(app, selected)
    from cbs.web.existence_api import install_existence
    install_existence(app, selected)
    from cbs.web.days_api import install_days
    install_days(app, selected)
    data_dir = Path(data_dir)
    app.state.reindex = {"status": "idle", "completed": 0, "total": 0}
    from cbs.web.embedding_api import install_embedding
    install_embedding(app, pipeline, data_dir)
    from cbs.web.backup_api import install_backup
    install_backup(app, pipeline, pipelines, data_dir)
    from cbs.web.research_api import install_research
    install_research(app, pipeline)

    def current():
        cfg = pipeline.config
        providers = {cfg.llm.provider, *cfg.llm.providers.keys()}
        values = {k: cfg.model_dump()[k] for k in ALLOWED if k != "llm"}
        values["llm"] = {"mode": cfg.llm.mode, "zdr_only": cfg.llm.zdr_only, "providers": {name: {"api": p.api, "base_url": p.base_url} for name, p in cfg.llm.providers.items()}}
        values["onboarding"] = cfg.onboarding.model_dump()
        values["advanced_models"] = cfg.llm.advanced_models or cfg.models.model_dump()
        values['advanced_presets'] = [p.model_dump() for p in cfg.advanced.presets]
        values["simple"] = {role: getattr(cfg.simple, role) or cfg.simple.models.get(role) for role in ("actor", "judge", "stt")}
        values['simple']['decision'] = cfg.simple.decision if cfg.simple.decision is not None else cfg.simple.models.get('decision', '')
        values["model_candidates"] = {role: [item.model_dump() for item in getattr(cfg.simple, role + "_candidates") if item.status != "pending"]
                                      for role in ("actor", "judge")}
        failures = getattr(pipeline.store, 'llm_failures', None) or FailureState(pipeline.store)
        values['unavailable_models'] = failures.unavailable_models(cfg)
        values["models"] = {role: (model if "/" in model else cfg.llm.provider + "/" + model)
                            for role, model in values["models"].items() if role in ALLOWED["models"] and model}
        values["advanced_models"] = {role: (model if "/" in model else cfg.llm.provider + "/" + model)
                                     for role, model in values["advanced_models"].items() if model}
        values["keys"] = {p: "set" if key_set(cfg, p) else "unset" for p in providers if key_env(cfg, p)}
        values["ai_ready"] = all(provider == "local" or not key_env(cfg, provider) or key_set(cfg, provider)
                                 for provider in [RoutingLLMClient(cfg)._split(getattr(cfg.models, role))[0] for role in ("actor", "judge", "steward", "embedding")])
        values['photos'] = public_photo_settings(pipeline)
        from cbs.stt import stt_status
        values['stt_status'] = {**stt_status(cfg, installer=app.state.stt_installer), 'notice_seen': app.state.stt_notice}
        values["connection_verified"] = app.state.connection_verified()
        values['voice_setup_done'] = app.state.voice_setup_done()
        values['knowing_available'] = True
        # Release builds (no .git beside the app) do not offer the developer screen.
        from cbs.config import ROOT
        values['developer'] = (ROOT / '.git').exists()
        if values['developer']:
            values['research_status'] = pipeline.store.research.status()
        else:
            values.pop('research', None)
        values['backup'] = cfg.backup.model_dump()
        values['backup_status'] = app.state.backup.status()
        values['costs'] = {k: getattr(cfg.costs, k) for k in ALLOWED['costs']}
        values['cost_summary'] = pipeline.store.costs.summary()
        provider = research_provider(cfg)
        label = {'gemini': 'Gemini', 'openrouter': 'OpenRouter', 'anthropic': 'Claude（Anthropic）', 'openai': 'OpenAI'}.get(provider)
        values["warnings"] = ([f"調べ物に使う {label} の API キーがまだないため、調べ物をしていません。キーを入れると始まります。" if label else
                               "今の調べ物のモデルは、調べ物に使えません。「AI と費用」の詳細設定で調べ物のモデルを確かめてください。"]
                              if cfg.autonomy.research and not research_ready(cfg) else [])
        from cbs.autonomy import shopping_ready
        # Shopping search needs a service that can limit the sites it searches. A supported service
        # still waiting for its key is covered by the research warning above.
        if cfg.autonomy.tools.browse_shopping.enabled and provider not in ('openrouter', 'anthropic', 'openai') and not shopping_ready(pipeline):
            values['warnings'].append('買い物のページを見る活動は、調べ物を OpenRouter・Claude・OpenAI のどれかにした時だけ動きます。今の設定では行いません。')
        try:
            pipeline.store.require_embedding_model(embedding_model(cfg))
            values["reindex_required"] = False
        except ValueError:
            values["reindex_required"] = True
            values["warnings"].append("記憶の検索を停止しています。索引を作り直してください。")
        return values

    from cbs.web.setup_api import install_setup
    install_setup(app, pipeline, data_dir, current, atomic_write)
    from cbs.web.onboarding_api import install_onboarding
    install_onboarding(app, data_dir, atomic_write, pipeline.config.setup_helper)

    @app.get("/api/settings")
    def settings(request: Request):
        from cbs.web.resident import is_resident
        cid = request.query_params.get('character_id')
        current_pipeline = selected(cid) if cid else pipeline
        values = current()
        values['partner_existence_available'] = True
        from cbs.autonomy import autonomy_status
        values['autonomy_status'] = autonomy_status(current_pipeline)
        values['days'] = {**current_pipeline.config.days.model_dump(), 'has_habits': any(h['enabled'] for h in current_pipeline.store.days_state(current_pipeline.config.character.id)['habits']), 'poll_seconds': current_pipeline.config.autonomy.idle_poll_seconds}
        if not is_resident(request):
            values['autonomy'].pop('idle_nudge', None)
            values['autonomy'].pop('idle_poll_seconds', None)
            values['autonomy'].pop('resident_opening_delay_seconds', None)
        return values

    @app.get('/api/persona')
    def persona(current_pipeline=Depends(selected)):
        return effective_persona(current_pipeline.character, current_pipeline.config).model_dump(exclude_none=True)

    @app.post('/api/costs/notice')
    def cost_notice():
        return {'notice': pipeline.store.costs.notice(consume=True)}

    @app.put('/api/persona')
    def update_persona(body: PersonaConfig, current_pipeline=Depends(selected)):
        if 'ai_question' not in body.model_fields_set:
            raise HTTPException(422, '答え方を選んでください。')
        with current_pipeline._lock:
            current_pipeline.wait_for_steward()
            directory = current_pipeline.characters_root / current_pipeline.config.character.id
            if 'open_style' not in body.model_fields_set:
                body = body.model_copy(update={'open_style': effective_persona(current_pipeline.character, current_pipeline.config).open_style})
            write_persona(directory, body)
            current_pipeline.character.persona = body
        return body.model_dump(exclude_none=True)

    @app.put("/api/settings")
    def update_settings(body: dict, request: Request):
        try:
            for section, values in body.items():
                if section == 'research':
                    from cbs.config import ROOT
                    if not (ROOT / '.git').exists():
                        raise ValueError()
                from cbs.web.resident import is_resident
                extra = {'idle_nudge'} if section == 'autonomy' and (is_resident(request) or 'opening' in values) else set()
                if section not in ALLOWED or not isinstance(values, dict) or set(values) - (ALLOWED[section] | extra):
                    raise ValueError()
            autonomy = body.get('autonomy', {})
            if 'opening' in autonomy:
                # One shared switch controls web greetings and desktop idle speech.
                # Legacy idle-only clients still require the desktop owner header.
                if 'idle_nudge' in autonomy and autonomy['idle_nudge'] is not (autonomy['opening'] != 'off'):
                    raise ValueError()
                autonomy['idle_nudge'] = autonomy['opening'] != 'off'
            if 'research_daily_max' in autonomy and autonomy['research_daily_max'] is None:
                raise ValueError()
            if 'daily_max' in autonomy.get('tools', {}).get('research', {}):
                # Keep legacy overlays effective while new tool settings are edited.
                autonomy['research_daily_max'] = autonomy['tools']['research']['daily_max']
            new = settings_candidate(pipeline.config, body, data_dir)
            if "inner_life_interval_hours" in body.get("autonomy", {}) and new.autonomy.inner_life_interval_hours not in (0.5, 1, 2, 4, 8):
                raise ValueError()
            path = data_dir / "settings.toml"
            previous = tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
            with ExitStack() as stack:
                for p in list(pipelines.values()):
                    stack.enter_context(p._lock)
                    p.wait_for_steward()
                saved = overlay(body, {"llm": {"mode": new.llm.mode}})
                with SETTINGS_LOCK:
                    job = app.state.stt_download
                    installer = app.state.stt_installer
                    if installer.device != new.stt.device and job.thread and job.thread.is_alive():
                        raise ValueError('文字起こしモデルの取得中は装置を変更できません。')
                    previous = tomllib.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}
                    # Backup preferences are saved independently while this request waits.
                    from cbs.config import BackupConfig
                    new.backup = BackupConfig.model_validate(previous.get('backup', new.backup.model_dump()))
                    persisted = overlay(previous, saved)
                    if persisted.get('costs', {}).get('monthly_guide_usd', 0) is None:
                        persisted['costs'].pop('monthly_guide_usd')
                    if persisted.get('simple', {}).get('judge', '') is None:
                        # A cleared override follows the bundled default, including after an update.
                        persisted['simple'].pop('judge')
                    atomic_write(path, toml_text(persisted))
                    for p in list(pipelines.values()):
                        own = new.model_copy(deep=True)
                        own.character.id = p.config.character.id
                        p.config = own
                        if not isinstance(p.client, FakeLLMClient):
                            p.client = RoutingLLMClient(own)
                        from cbs.costs import bind
                        bind(p.client, p.store, own)
                        p.store.embedding_model = embedding_model(own)
                        p.store.autonomy_config = own.autonomy
                        p.store.inner_config = own.inner
                    if not pipelines:
                        # Before the first partner, only the bootstrap host is active.
                        pipeline.config = new
                        pipeline.store.embedding_model = embedding_model(new)
                        pipeline.store.autonomy_config = new.autonomy
                        pipeline.store.inner_config = new.inner
                        if not isinstance(pipeline.client, FakeLLMClient):
                            pipeline.client = RoutingLLMClient(new)
                        from cbs.costs import bind
                        bind(pipeline.client, pipeline.store, new)
                    app.state.telemetry.config = pipeline.config
                    installer.config = new
                    job.installer.config = new
                    if installer.device != new.stt.device:
                        installer.device = new.stt.device
                        installer.engine = None
                        job.installer.device = new.stt.device
                        job.installer.engine = None
                        with job.lock:
                            job.quotes.clear()
        except Exception:
            raise HTTPException(422, "設定値を確認してください。") from None
        if 'tts' in body:
            app.state.tts.reconfigure()
            app.state.start_tts(pipeline)
        app.state.prepare_stt()
        pipeline.store.research.start()
        return settings(request)

    def save_key(provider, value):
        name = key_env(pipeline.config, provider)
        if not name or not re.fullmatch(r"[A-Z][A-Z0-9_]*", name) or any(c in value for c in "\n\r\x00") or len(value) > 4096:
            raise ValueError()
        with ExitStack() as stack:
            hosts = list({id(p): p for p in [pipeline, *pipelines.values()]}.values())
            for p in hosts:
                if hasattr(p, "_lock"):
                    stack.enter_context(p._lock)
                    p.wait_for_steward()
            path = data_dir / "secrets.env"
            keys = read_secrets(path)
            if value:
                keys[name] = value
            else:
                # An empty override also disconnects a key inherited from the environment after restart.
                keys[name] = ""
            atomic_write(path, "".join(k + "=" + json.dumps(v) + "\n" for k, v in keys.items()))
            os.environ[name] = value
            failures = getattr(pipeline.store, 'llm_failures', None) or FailureState(pipeline.store)
            failures.forget(provider)
            for p in hosts:
                if not isinstance(p.client, FakeLLMClient):
                    p.client = RoutingLLMClient(p.config)
                from cbs.costs import bind
                bind(p.client, p.store, p.config)

    from cbs.web.openrouter_oauth import install_openrouter_oauth
    install_openrouter_oauth(app, pipeline, save_key)

    @app.put("/api/settings/keys")
    async def update_keys(request: Request):
        # Avoid validation errors echoing credential input into an API response.
        try:
            body = await request.json()
            if set(body) != {"provider", "key"} or not isinstance(body["key"], str):
                raise ValueError()
            save_key(body["provider"], body["key"])
        except Exception:
            raise HTTPException(422, "サービスとキーを確認してください。") from None
        return {"provider": body["provider"], "status": "set" if body["key"] else "unset"}

    @app.get("/api/maintenance/reindex")
    def reindex_status():
        return dict(app.state.reindex)

    @app.post("/api/maintenance/reindex", status_code=202)
    async def start_reindex():
        import asyncio
        if app.state.reindex["status"] == "running":
            return dict(app.state.reindex)
        app.state.reindex = {"status": "running", "completed": 0, "total": 0}
        def rebuild():
            from cbs.reindex import reindex
            from cbs.steward import submit
            try:
                with ExitStack() as stack:
                    for p in list(pipelines.values()):
                        stack.enter_context(p._lock)
                        p.wait_for_steward()
                    def progress(done, total):
                        app.state.reindex.update(completed=done, total=total)
                    submit(pipeline.store, reindex, pipeline.store, pipeline.client, pipeline.config, progress).result()
                    from cbs.shutdown import checkpoint
                    checkpoint()  # A skipped shutdown job must not be reported as completed.
                app.state.reindex["status"] = "completed"
            except Exception:
                app.state.reindex.update(status="failed", error="索引の作り直しに失敗しました。設定を確認して再試行してください。")
        from cbs.shutdown import run_upkeep
        task = asyncio.create_task(asyncio.to_thread(run_upkeep, pipeline.store, rebuild))
        app.state.bootstrap_tasks.add(task)
        task.add_done_callback(app.state.bootstrap_tasks.discard)
        return dict(app.state.reindex)
