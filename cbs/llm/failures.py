"""Provider health shared by foreground/background calls and browser sessions."""
from contextvars import ContextVar
from functools import wraps
from threading import Lock

from cbs.config import SIMPLE_MODELS
from cbs.llm.errors import LLMError, PROVIDERS, failure_notice

_active = ContextVar('llm_failure_observation', default=False)
ROLE_LABELS = {
    'actor': '会話', 'judge': '返事の確認', 'steward': '記憶の整理', 'embedding': '記憶の検索',
    'research': '調べ物', 'vision': '写真を見る', 'stt': '声で入力',
}


def model_roles(config, model):
    return [role for role in ROLE_LABELS if getattr(config.models, role) == model]


def model_suggestions(config, model, provider, roles):
    from cbs.llm import RoutingLLMClient

    route = RoutingLLMClient(config)
    unavailable_route = route._split(model)
    provider = provider or unavailable_route[0]
    defaults = config.simple.models or SIMPLE_MODELS
    candidates = {}
    for role in ('actor', 'judge', 'steward'):
        if role not in roles:
            continue
        choices = getattr(config.simple, role + '_candidates', ())
        excluded = {choice.model for choice in choices if choice.status != 'passed'}
        options = [(choice.model, choice.label) for choice in choices if choice.status == 'passed']
        if role in ('judge', 'steward'):
            options.append((defaults.get(role), None))
        options.extend((getattr(preset.models, role), None) for preset in config.advanced.presets)
        for option, label in options:
            if not option or option in excluded or option in candidates:
                continue
            option_route = route._split(option)
            # A preset can spell the same route with an explicit provider prefix.
            if option != model and option_route != unavailable_route:
                candidates[option] = label or option.removeprefix(option_route[0] + '/')
    ordered = sorted(candidates, key=lambda option: route._split(option)[0] != provider)
    return [{'model': option, 'label': candidates[option]} for option in ordered[:2]]


def _model_error(row):
    return LLMError('', kind='model', model=row['model'], provider=row['provider'], status_code=row['status_code'])


class FailureState:
    def __init__(self, store):
        self.store = store
        self.lock = Lock()
        with store.connect() as db:
            self.providers = {row[0] for row in db.execute('SELECT provider FROM llm_failures')}
            self.models = {row[0] for row in db.execute('SELECT model FROM llm_model_failures')}

    def record(self, provider, error=None, *, model=None):
        if provider not in PROVIDERS:
            return
        target_model = getattr(error, 'model', None) or model
        with self.lock:
            if error is None:
                clear_provider = provider in self.providers
                clear_model = target_model in self.models
                if not (clear_provider or clear_model):
                    return
                with self.store.connect() as db:
                    if clear_provider:
                        db.execute('DELETE FROM llm_failures WHERE provider=?', (provider,))
                    if clear_model:
                        db.execute('DELETE FROM llm_model_failures WHERE model=?', (target_model,))
                self.providers.discard(provider)
                self.models.discard(target_model)
            elif error.kind in ('balance', 'limit', 'auth'):
                with self.store.connect() as db:
                    db.execute('INSERT INTO llm_failures(provider,kind,status_code) VALUES(?,?,?) '
                               'ON CONFLICT(provider) DO UPDATE SET kind=excluded.kind,status_code=excluded.status_code',
                               (provider, error.kind, error.status_code))
                self.providers.add(provider)
            elif error.kind == 'model' and target_model:
                with self.store.connect() as db:
                    db.execute('INSERT INTO llm_model_failures(model,provider,status_code) VALUES(?,?,?) '
                               'ON CONFLICT(model) DO UPDATE SET provider=excluded.provider,status_code=excluded.status_code',
                               (target_model, provider, error.status_code))
                self.models.add(target_model)

    def forget(self, provider):
        """A new key replaces the one that failed; the next call reports its own health."""
        with self.lock:
            with self.store.connect() as db:
                db.execute('DELETE FROM llm_failures WHERE provider=?', (provider,))
                db.execute('DELETE FROM llm_model_failures WHERE provider=?', (provider,))
                models = {row[0] for row in db.execute('SELECT model FROM llm_model_failures')}
            self.providers.discard(provider)
            self.models = models

    def notices(self, display_name, config=None):
        with self.store.connect() as db:
            rows = db.execute('SELECT provider,kind,status_code FROM llm_failures ORDER BY provider').fetchall()
            model_rows = db.execute('SELECT model,provider,status_code FROM llm_model_failures ORDER BY model').fetchall()
        # A provider the current settings no longer use cannot stop the partner (e.g. Gemini
        # failed before a restored PC was connected to OpenRouter); keep the row, hide the banner.
        used = providers_in_use(config) if config is not None else None
        notices = [failure_notice(LLMError('', provider=r['provider'], kind=r['kind'], status_code=r['status_code']),
                                  display_name, banner=True) for r in rows if used is None or r['provider'] in used]
        blocking = {config.models.actor, config.models.judge} if config is not None else None
        notices.extend(failure_notice(_model_error(row), display_name, banner=True, config=config)
                       for row in model_rows if blocking is None or row['model'] in blocking)
        return notices

    def unavailable_models(self, config):
        with self.store.connect() as db:
            rows = db.execute('SELECT model,provider,status_code FROM llm_model_failures ORDER BY model').fetchall()
        models = []
        defaults = config.simple.models or SIMPLE_MODELS
        for row in rows:
            model, provider = row['model'], row['provider']
            roles = model_roles(config, model)
            if not roles:
                continue
            suggestions = model_suggestions(config, model, provider, roles)
            action_kind = 'wizard'
            if config.llm.mode == 'simple':
                if 'actor' in roles and suggestions:
                    action_kind = 'switch_simple_actor'
                elif {'judge', 'steward'}.intersection(roles):
                    can_reset = any(model != defaults.get(role) for role in roles if role in ('judge', 'steward'))
                    action_kind = 'reset_simple_defaults' if can_reset else 'update_or_wizard'
            models.append({
                'model': model, 'provider': provider, 'status_code': row['status_code'], 'roles': roles,
                'role_labels': [ROLE_LABELS[role] for role in roles],
                'message': failure_notice(_model_error(row))['message'], 'suggestions': suggestions,
                'action_kind': action_kind, 'embedding_reindex_note': 'embedding' in roles,
            })
        return models


def providers_in_use(config):
    from cbs.llm import RoutingLLMClient
    route = RoutingLLMClient(config)
    return {route._split(model)[0] for model in config.models.model_dump().values() if model}


def observed(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        if _active.get():
            return method(self, *args, **kwargs)
        embedding = method.__name__ == 'embed'
        model_arg = 1 if embedding else 0
        model = kwargs.get('model', args[model_arg] if len(args) > model_arg else None)
        token = _active.set(True)
        error = None
        try:
            return method(self, *args, **kwargs)
        except BaseException as exc:
            error = exc
            raise
        finally:
            try:
                if error is None or isinstance(error, LLMError):
                    config = getattr(self, '_cost_config', None)
                    if embedding and not model and config is not None:
                        model = config.models.embedding
                    provider = getattr(error, 'provider', None)
                    if provider is None and config is not None and isinstance(model, str) and model:
                        from cbs.llm import RoutingLLMClient
                        provider = RoutingLLMClient(config)._split(model)[0]
                    if error is not None:
                        if not error.model and isinstance(model, str) and model:
                            error.model = model
                        if error.provider is None and provider in PROVIDERS:
                            error.provider = provider
                        error.trace.update(error.metadata())
                    if hasattr(self, 'failures'):
                        self.failures.record(provider, error, model=getattr(error, 'model', None) or model)
            except Exception:
                # Health persistence must never replace a reply or its original error.
                pass
            finally:
                _active.reset(token)
    return call
