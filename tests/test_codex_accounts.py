import asyncio
import base64
import json
import time
from types import SimpleNamespace

import pytest

from test_chatgpt_oauth_contract import ALIASES, _as_secret, _config, _keeper, _record
from test_chatgpt_quota_contract import HEADERS, _module
from test_claude_account_filter import FakeValkey, _kw, _pod


MODEL = 'gpt-6.3-astra'
PROFILES = {'personal': 'auth.json', 'cloudblue': 'cloudblue.json'}
BOTH = [{'id': 'personal', 'salto_5h': 29}, {'id': 'cloudblue', 'salto_7d': 65}]


def test_two_deployments_per_text_alias_and_no_other_profile():
    _, config = _config()
    ids = set()
    for model in ALIASES:
        deployments = [entry for entry in config['model_list'] if entry['model_name'] == model]
        assert len(deployments) == 2
        for profile, filename in PROFILES.items():
            model_id = f'gpt-acct-{profile}-{model[4:]}'
            [entry] = [dep for dep in deployments if dep['model_info']['id'] == model_id]
            assert model_id not in ids
            ids.add(model_id)
            assert entry['litellm_params'] == {'model': f'chatgpt/{model}',
                                               'chatgpt_auth_file': f'/var/run/chatgpt-oauth/{filename}'}
            assert entry['model_info']['disable_background_health_check']


@pytest.fixture
def pool(tmp_path, monkeypatch):
    monkeypatch.setenv('CHATGPT_TOKEN_DIR', str(tmp_path))
    for name in PROFILES.values():
        (tmp_path / name).write_text(json.dumps(_record(24)))
    store = FakeValkey()
    module = _pod(store)
    module._config_cache['config'] = module._sanitize({'codex_accounts': BOTH})
    return module, store


def pick(module, sid='thread', alias='claude-atlantic-compania'):
    deployments = [{'model_info': {'id': f'gpt-acct-{name}-{MODEL[4:]}'}} for name in PROFILES]
    result = asyncio.run(module.codex_account_filter(MODEL, deployments, _kw(alias=alias, sid=sid)))
    return [module.codex_account(dep['model_info']['id']) for dep in result]


def test_sticky_thresholds_reset_and_separate_claude_pin(pool):
    module, store = pool
    assert pick(module) == ['personal']
    now = time.time()
    weekly = {'used_percent': 20, 'window_minutes': 10080, 'reset_at': now + 3600}
    store.data['chatgpt:quota:cloudblue'] = json.dumps({'primary': weekly})
    assert pick(module) == ['personal']
    assert pick(module, 'other') == ['cloudblue']
    brief = {'window_minutes': 300, 'used_percent': 29, 'reset_at': now + 3600}
    store.data['chatgpt:quota'] = json.dumps({'primary': brief})
    assert pick(module) == ['cloudblue']
    store.data['chatgpt:quota:cloudblue'] = json.dumps({'primary': {**weekly, 'used_percent': 65}})
    assert pick(module) == []
    store.data['chatgpt:quota'] = json.dumps({'primary': {**brief, 'reset_at': now - 1}})
    assert pick(module) == ['personal']
    assert not any(key.startswith('claude') for key in store.data)
    assert module.CLAUDE_ACCOUNT_STATS['moves'] == 0


def test_pinned_account_never_overrides_selection_or_expiry(pool, tmp_path):
    module, store = pool
    assert pick(module) == ['personal']
    module._config_cache['config'] = module._sanitize({'codex_accounts': [BOTH[1]]})
    assert pick(module) == ['cloudblue']
    (tmp_path / 'cloudblue.json').write_text(json.dumps(_record(-1)))
    assert pick(module) == []
    (tmp_path / 'cloudblue.json').unlink()
    assert pick(module) == []
    module._config_cache['config'] = module._sanitize({})
    assert pick(module) == ['personal']
    for policy in ([], None, [{'id': 'third'}]):
        module._config_cache['config'] = module._sanitize({'codex_accounts': policy})
        assert pick(module) == []


def test_429_without_headers_preserves_account_and_moves_pin(pool):
    module, store = pool
    callback = _module(store).proxy_handler_instance
    params = {'standard_logging_object': {'model_id': 'gpt-acct-cloudblue-6.3-astra'}}
    headers = {**HEADERS, 'x-codex-secondary-reset-at': str(int(time.time()) + 600)}
    asyncio.run(callback.async_log_success_event({**params, 'response_headers': headers}, None, None, None))
    assert pick(module) == ['cloudblue']
    asyncio.run(callback.async_log_failure_event({**params, 'exception': SimpleNamespace(status_code=429)}, None, None, None))
    assert pick(module) == ['personal']
    assert 'chatgpt:quota' not in store.data
    assert json.loads(store.data['chatgpt:quota:cloudblue'])['secondary']['used_percent'] == 3
    asyncio.run(callback._publish_profiles())
    assert json.loads(store.data['chatgpt:profiles']) == list(PROFILES)


def test_cloudblue_keeper_rejects_wrong_identity_then_patches_only_its_key(tmp_path):
    seed = tmp_path / 'seed'
    mod, calls, _ = _keeper(tmp_path, _as_secret(_record(200)))
    mod.validate = lambda token: True
    for email in ('someone@example.test', 'devopsai@cloudblue.com'):
        claims = {'email': email, 'https://api.openai.com/auth': {'chatgpt_account_id': 'acc'}}
        encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')
        seed.write_text(json.dumps({**_record(200), 'id_token': f'h.{encoded}.s'}))
        if email == 'someone@example.test':
            with pytest.raises(ValueError):
                mod.maintain('cloudblue.json', seed)
            assert [name for name, body in calls] == ['GET']
        else:
            assert mod.maintain('cloudblue.json', seed) == 0
            assert calls[-1][0] == 'PATCH' and list(calls[-1][1]['data']) == ['cloudblue.json']


def test_stale_reading_stops_parking_until_a_response_refreshes_it(pool):
    module, store = pool
    now = time.time()
    week = {'used_percent': 98, 'window_minutes': 10080, 'reset_at': now + 5 * 86400}
    old = now - module.CODEX_READING_STALE_SECONDS - 60
    store.data['chatgpt:quota'] = json.dumps({'observed_at': now, 'primary': week})
    assert pick(module, 'fresh') == ['cloudblue']
    # 13-12: reset manual de OpenAI sin trafico; la lectura de 98 % ya no dice nada.
    store.data['chatgpt:quota'] = json.dumps({'observed_at': old, 'primary': week})
    assert pick(module, 'probe') == ['personal']
    # Un 429 reciente sigue aparcando aunque la lectura sea vieja.
    store.data['chatgpt:quota'] = json.dumps({'observed_at': old, 'primary': week, 'cooldown_until': now + 60})
    assert pick(module, 'parked') == ['cloudblue']


def test_codex_keys_force_separate_accounts_even_with_same_session(pool):
    module, store = pool
    policies = {'orca-atlantic': [BOTH[0]], 'claude-cloudblue': [BOTH[1]]}
    config = {'codex_accounts': BOTH, 'codex_accounts_by_key': policies}
    module._config_cache['config'] = module._sanitize(config)
    assert pick(module, alias='ORCA-ATLANTIC') == ['personal']
    assert pick(module, alias='claude-cloudblue') == ['cloudblue']
    assert pick(module, alias='pm') == ['personal']
    policies['orca-atlantic'] = [BOTH[1]]
    module._config_cache['config'] = module._sanitize(config)
    assert pick(module, alias='orca-atlantic') == ['cloudblue']
    for invalid in [[], None, [{'id': 'unknown'}]]:
        policies['claude-cloudblue'] = invalid
        module._config_cache['config'] = module._sanitize(config)
        assert pick(module, alias='claude-cloudblue') == []
        assert pick(module, alias='orca-atlantic') == ['cloudblue']


def test_codex_per_key_weekly_cap_uses_freshest_quota_and_respects_cooldown(pool):
    module, store = pool
    now = time.time()

    def snapshot(used, age=0, **extra):
        return json.dumps({'observed_at': now - age, 'primary': {'window_minutes': 10080,
                           'reset_at': now + 86400, 'used_percent': used}, **extra})

    policies = {'orca-atlantic': [{'id': 'personal', 'salto_7d': 80}],
                'claude-cloudblue': [{'id': 'personal', 'salto_7d': 95}, BOTH[1]]}
    module._config_cache['config'] = module._sanitize({'codex_accounts_by_key': policies})
    store.data['chatgpt:quota'] = snapshot(1, 90)
    store.data['chatgpt:usage:personal'] = snapshot(80, 20)
    assert pick(module, alias='orca-atlantic') == []
    assert pick(module, alias='claude-cloudblue') == ['personal']
    store.data['chatgpt:quota'] = snapshot(95)
    assert pick(module, alias='claude-cloudblue') == ['cloudblue']
    store.data['chatgpt:quota'] = snapshot(1, 60, cooldown_until=now + 200)
    store.data['chatgpt:usage:personal'] = snapshot(0)
    assert pick(module, alias='orca-atlantic') == []
    store.data['chatgpt:usage:cloudblue'] = snapshot(65)
    assert pick(module, alias='claude-cloudblue') == []
    del store.data['chatgpt:quota']
    assert pick(module, alias='orca-atlantic') == ['personal']


def test_codex_conversation_id_reaches_the_upstream_session():
    module, _ = _pod_and_store()
    data = {'model': MODEL, 'prompt_cache_key': 'hilo-1', 'litellm_trace_id': 'hilo-1'}
    assert module.stamp_codex_session(data) == 'hilo-1' and data['litellm_session_id'] == 'hilo-1'
    header = {'model': MODEL, 'proxy_server_request': {'headers': {'Session_ID': 'hilo-2'}}}
    assert module.stamp_codex_session(header) == 'hilo-2'
    kept = {'model': MODEL, 'litellm_session_id': 'propio', 'prompt_cache_key': 'otro'}
    assert module.stamp_codex_session(kept) == 'propio'
    for other in ({'model': 'gpt-image-2', 'prompt_cache_key': 'x'}, {'model': 'claude-opus-5-5', 'prompt_cache_key': 'x'},
                  {'model': MODEL}):
        assert module.stamp_codex_session(other) is None and 'litellm_session_id' not in other


def _pod_and_store():
    store = FakeValkey()
    return _pod(store), store
