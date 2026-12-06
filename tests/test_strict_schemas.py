"""Every structured output sent to a provider must satisfy OpenAI's strict JSON schema rules.

A free-form dict or a nested model without extra='forbid' gets HTTP 400 (invalid_json_schema)
and silently disables that step (HB1 broke Extract this way).
"""
import importlib
import pkgutil

import pytest
from pydantic import BaseModel
from openai.lib._pydantic import to_strict_json_schema

import cbs
from cbs.pipeline import Extract


def output_models():
    seen = {}
    for info in pkgutil.walk_packages(cbs.__path__, 'cbs.'):
        if info.name.startswith('cbs.web'):
            continue
        try:
            module = importlib.import_module(info.name)
        except Exception:
            continue
        for value in vars(module).values():
            if (isinstance(value, type) and issubclass(value, BaseModel) and value.__module__ == module.__name__
                    and 'llm_role' in getattr(value, '__class_vars__', set())):
                seen[f'{value.__module__}.{value.__name__}'] = value
    return seen


def problems(node, path='$'):
    found = []
    if isinstance(node, dict):
        if node.get('type') == 'object' or 'properties' in node:
            if node.get('additionalProperties') is not False:
                found.append(f'{path}: additionalProperties must be false')
            if set(node.get('required', [])) != set(node.get('properties', {})):
                found.append(f'{path}: every property must be required')
        for key, value in node.items():
            found += problems(value, f'{path}.{key}')
    elif isinstance(node, list):
        for i, value in enumerate(node):
            found += problems(value, f'{path}[{i}]')
    return found


MODELS = output_models() | {'cbs.pipeline.Extract': Extract}


def test_extract_situation_update_is_nullable_and_strict():
    from cbs.llm.openai_client import response_schema
    for provider, model in [('openai', 'gpt-6-luna'), ('openrouter', 'openai/gpt-6-luna'),
                            ('openrouter', 'google/gemini-3.8-flash')]:
        schema = response_schema(provider, model, Extract)
        assert problems(schema) == []
        field = schema['properties']['situation_update']
        assert {'$ref': '#/$defs/SituationUpdate'} in field['anyOf']
        assert {'type': 'null'} in field['anyOf']
        assert 'default' not in field
        assert all('default' not in prop for prop in schema['$defs']['SituationUpdate']['properties'].values())


def test_found_output_models():
    assert len(MODELS) >= 20


@pytest.mark.parametrize('name', sorted(MODELS))
def test_strict_schema(name):
    assert problems(to_strict_json_schema(MODELS[name])) == []


def limits(node):
    from cbs.llm.openai_client import VALUE_LIMITS
    if isinstance(node, dict):
        return sum(k in VALUE_LIMITS for k in node) + sum(limits(v) for v in node.values())
    if isinstance(node, list):
        return sum(limits(v) for v in node)
    return 0


@pytest.mark.parametrize('name', sorted(MODELS))
def test_google_on_openrouter_gets_the_schema_without_value_limits(name):
    # Google behind OpenRouter rejects some schemas as "too many states" (EpisodizerOutput, 2026-11-16).
    from cbs.llm.openai_client import response_schema
    sent = response_schema('openrouter', 'google/gemini-3.8-flash', MODELS[name])
    assert limits(sent) == 0 and problems(sent) == []
    # Other models and routes keep the strict schema unchanged.
    assert response_schema('openrouter', 'openai/gpt-6-luna', MODELS[name]) == to_strict_json_schema(MODELS[name])
    assert response_schema('openai', 'google/x', MODELS[name]) == to_strict_json_schema(MODELS[name])


def test_reply_still_validated_against_the_full_schema():
    from pydantic import ValidationError
    from cbs.memory import EpisodizerOutput
    too_many = {'episodes': [{'summary': 's', 'details': 'd', 'importance': .5, 'pinned': False}] * 6, 'user_facts': []}
    with pytest.raises(ValidationError):
        EpisodizerOutput.model_validate(too_many)
