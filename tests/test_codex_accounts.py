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
PROFILES = {'personal': 'auth.json', 'cloudblue': 'cloudblue.json', 'speedo': 'speedo.json',
            'correo': 'correo.json'}
BOTH = [{'id': 'personal', 'salto_5h': 29}, {'id': 'cloudblue', 'salto_7d': 65}]


def test_one_deployment_per_profile_per_text_alias_and_no_other_profile():
    _, config = _config()
    ids = set()
    for model in ALIASES:
        deployments = [entry for entry in config['model_list'] if entry['model_name'] == model]
        assert len(deployments) == len(PROFILES)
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
    params = {'standard_logging_object': {'model_id': 'gpt-acct-cloudblue-6.3-astra',
                                          'metadata': {'user_api_key_alias': 'claude-atlantic-compania'}}}
    headers = {**HEADERS, 'x-codex-secondary-reset-at': str(int(time.time()) + 600)}
    asyncio.run(callback.async_log_success_event({**params, 'response_headers': headers}, None, None, None))
    assert pick(module) == ['cloudblue']
    asyncio.run(callback.async_log_failure_event({**params, 'exception': SimpleNamespace(status_code=429)}, None, None, None))
    assert pick(module) == ['personal']
    assert 'chatgpt:quota' not in store.data
    assert json.loads(store.data['chatgpt:quota:cloudblue'])['secondary']['used_percent'] == 3
    asyncio.run(callback._publish_profiles())
    assert json.loads(store.data['chatgpt:profiles']) == list(PROFILES)


@pytest.mark.parametrize('filename,owner', [('cloudblue.json', 'devopsai@cloudblue.com'),
                                             ('speedo.json', 'daniel.speedo@cloudblue.com'),
                                             ('correo.json', 'correo@e-dani.com')])
def test_profile_keeper_rejects_wrong_identity_then_patches_only_its_key(tmp_path, filename, owner):
    seed = tmp_path / 'seed'
    mod, calls, _ = _keeper(tmp_path, _as_secret(_record(200)))
    mod.validate = lambda token: True
    other = 'daniel.speedo@cloudblue.com' if owner == 'devopsai@cloudblue.com' else 'devopsai@cloudblue.com'
    for email in ('someone@example.test', other, owner):
        claims = {'email': email, 'https://api.openai.com/auth': {'chatgpt_account_id': 'acc'}}
        encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')
        seed.write_text(json.dumps({**_record(200), 'id_token': f'h.{encoded}.s'}))
        if email != owner:
            with pytest.raises(ValueError):
                mod.maintain(filename, seed)
            assert {name for name, body in calls} == {'GET'}
        else:
            assert mod.maintain(filename, seed) == 0
            assert calls[-1][0] == 'PATCH' and list(calls[-1][1]['data']) == [filename]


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
    # Un 429 reciente de esta key sigue aparcando aunque la lectura sea vieja.
    store.data['chatgpt:park:personal:claude-atlantic-compania'] = str(now + 60)
    assert pick(module, 'parked') == ['cloudblue']


def test_codex_keys_force_separate_accounts_even_with_same_session(pool):
    module, store = pool
    policies = {'orca-atlantic': [BOTH[0]], 'claude-cloudblue': [BOTH[1]], 'hindsight': [BOTH[1]]}
    config = {'codex_accounts': BOTH, 'codex_accounts_by_key': policies}
    module._config_cache['config'] = module._sanitize(config)
    assert pick(module, alias='ORCA-ATLANTIC') == ['personal']
    assert pick(module, alias='claude-cloudblue') == ['cloudblue']
    assert pick(module, alias='hindsight') == ['cloudblue']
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

    def snapshot(used, age=0):
        return json.dumps({'observed_at': now - age, 'primary': {'window_minutes': 10080,
                           'reset_at': now + 86400, 'used_percent': used}})

    policies = {'orca-atlantic': [{'id': 'personal', 'salto_7d': 80}],
                'claude-cloudblue': [{'id': 'personal', 'salto_7d': 95}, BOTH[1]]}
    module._config_cache['config'] = module._sanitize({'codex_accounts_by_key': policies})
    store.data['chatgpt:quota'] = snapshot(1, 90)
    store.data['chatgpt:usage:personal'] = snapshot(80, 20)
    assert pick(module, alias='orca-atlantic') == []
    assert pick(module, alias='claude-cloudblue') == ['personal']
    store.data['chatgpt:quota'] = snapshot(95)
    assert pick(module, alias='claude-cloudblue') == ['cloudblue']
    store.data['chatgpt:quota'] = snapshot(1, 60)
    for alias in ('orca-atlantic', 'claude-cloudblue'):
        store.data[f'chatgpt:park:personal:{alias}'] = str(now + 200)
    store.data['chatgpt:usage:personal'] = snapshot(0)
    assert pick(module, alias='orca-atlantic') == []
    store.data['chatgpt:usage:cloudblue'] = snapshot(65)
    assert pick(module, alias='claude-cloudblue') == []
    del store.data['chatgpt:park:personal:orca-atlantic']
    assert pick(module, alias='orca-atlantic') == ['personal']


def test_429_parks_the_account_only_for_the_key_that_got_it(pool):
    """INFRA-1795: un 429 de Hindsight no deja a Codex sin cuenta; Hindsight 300 s, el resto 30 s."""
    module, store = pool
    module._config_cache['config'] = module._sanitize({'codex_accounts': [BOTH[1]]})
    callback = _module(store).proxy_handler_instance

    def fail(alias):
        slo = {'model_id': 'gpt-acct-cloudblue-6-luna', 'metadata': {'user_api_key_alias': alias}}
        asyncio.run(callback.async_log_failure_event(
            {'standard_logging_object': slo, 'exception': SimpleNamespace(status_code=429)}, None, None, None))

    fail('hindsight')
    assert pick(module, alias='hindsight') == []
    assert pick(module, alias='orca-atlantic') == ['cloudblue']
    assert float(store.data['chatgpt:park:cloudblue:hindsight']) - time.time() == pytest.approx(300, abs=5)
    fail('orca-atlantic')
    assert pick(module, alias='orca-atlantic') == []
    assert float(store.data['chatgpt:park:cloudblue:orca-atlantic']) - time.time() == pytest.approx(30, abs=5)
    # Sin alias en el log, la key `default`: no aparca a nadie con nombre.
    asyncio.run(callback.async_log_failure_event(
        {'standard_logging_object': {'model_id': 'gpt-acct-cloudblue-6-luna'},
         'exception': SimpleNamespace(status_code=429)}, None, None, None))
    assert 'chatgpt:park:cloudblue:default' in store.data
    assert pick(module, alias='claude-cloudblue') == ['cloudblue']
    assert 'cooldown_until' not in json.loads(store.data['chatgpt:quota:cloudblue'])


def test_speedo_profile_is_selected_when_the_policy_names_it(pool):
    module, _ = pool
    module._config_cache['config'] = module._sanitize({'codex_accounts': [{'id': 'speedo'}]})
    assert module.codex_account('gpt-acct-speedo-6.3-astra') == 'speedo'
    assert pick(module) == ['speedo']


def test_correo_profile_is_selected_when_the_policy_names_it(pool):
    module, _ = pool
    module._config_cache['config'] = module._sanitize({'codex_accounts': [{'id': 'correo'}]})
    assert module.codex_account('gpt-acct-correo-6.3-astra') == 'correo'
    assert pick(module) == ['correo']


def test_nova_solo_personal_aunque_la_config_sea_empresa_o_incompatible(pool):
    """NOVA-4 (security, 22-12-2026): la key `nova` usa los GPT de texto solo con la cuenta `personal`, sin
    política específica, con configuración global «todas» o solo de empresa, y con política de clave incompatible;
    las demás keys y la voz siguen como estaban."""
    module, store = pool
    for config in (
        {},
        {'codex_accounts': BOTH},
        {'codex_accounts': [BOTH[1]]},
        {'codex_accounts': [{'id': 'speedo'}]},
        {'codex_accounts_by_key': {'nova': [BOTH[1]]}},
        {'codex_accounts': BOTH, 'codex_accounts_by_key': {'nova': []}},
        {'codex_accounts': BOTH, 'codex_accounts_by_key': {'nova': [{'id': 'speedo'}, BOTH[1]]}},
    ):
        module._config_cache['config'] = module._sanitize(config)
        assert pick(module, alias='nova') == ['personal'], config
        assert pick(module, alias='NOVA') == ['personal'], config
    # otras keys conservan su política global o propia
    module._config_cache['config'] = module._sanitize({'codex_accounts': [BOTH[1]],
                                                        'codex_accounts_by_key': {'orca-atlantic': [BOTH[0]]}})
    assert pick(module, alias='hindsight') == ['cloudblue']
    assert pick(module, alias='orca-atlantic') == ['personal']
    # la voz sigue exenta del filtro de cuentas
    deps = [{'model_info': {'id': 'gpt-live-1-codex'}}]
    assert asyncio.run(module.codex_account_filter('gpt-live-1-codex', deps, _kw(alias='nova', sid='x'))) == deps
    assert asyncio.run(module.codex_account_filter('gpt-realtime-2.1', deps, _kw(alias='nova', sid='x'))) == deps


def test_nova_sin_personal_disponible_o_sin_cuota_falla_sin_saltar_de_cuenta(pool, tmp_path):
    """Si `personal` no está o ha pasado su salto, la key `nova` se queda sin cuenta: no salta a cloudblue,
    speedo ni correo aunque la configuración global las ofrezca."""
    module, store = pool
    module._config_cache['config'] = module._sanitize({'codex_accounts': BOTH,
                                                        'codex_accounts_by_key': {'nova': [BOTH[1]]}})
    now = time.time()
    store.data['chatgpt:quota'] = json.dumps({'observed_at': now, 'primary': {
        'window_minutes': 10080, 'reset_at': now + 3600, 'used_percent': 95}})
    assert pick(module, alias='nova') == []
    # un 429 de nova aparca personal solo para nova; ninguna otra cuenta la sustituye
    store.data['chatgpt:park:personal:nova'] = str(now + 200)
    assert pick(module, alias='nova') == []
    del store.data['chatgpt:park:personal:nova']
    store.data['chatgpt:quota'] = json.dumps({'observed_at': now, 'primary': {
        'window_minutes': 10080, 'reset_at': now + 3600, 'used_percent': 10}})
    assert pick(module, alias='nova') == ['personal']
    # sin el perfil personal (no disponible) tampoco cae en otra cuenta
    (tmp_path / PROFILES['personal']).unlink()
    assert pick(module, alias='nova') == []


class ValkeyParada:
    """Envuelve la FakeValkey: el primer `mget` de cada tanda sufre una parada del bucle asyncio."""

    def __init__(self, store, stall):
        self.store, self.stall, self.calls = store, stall, 0

    async def mget(self, keys):
        self.calls += 1
        if self.calls == 1:
            time.sleep(self.stall)  # bloquea el bucle: la respuesta ya no llega dentro del plazo
            await asyncio.sleep(0.05)
        return await self.store.mget(keys)

    def __getattr__(self, name):
        return getattr(self.store, name)


def test_a_stalled_loop_does_not_leave_codex_without_account(pool):
    module, store = pool
    slow = ValkeyParada(store, 0.7)

    async def client():
        return slow

    module.codex_redis = client
    assert pick(module) == ['personal']
    assert slow.calls >= 2


def test_last_good_reading_covers_a_short_outage_only(pool):
    module, store = pool
    assert pick(module) == ['personal']
    store.down = True
    assert pick(module) == ['personal']
    for alias in ('nova', 'opensky-mac'):
        with pytest.raises(ConnectionError):
            pick(module, alias=alias)
    module.CODEX_LAST_READ_MAX_SECONDS = -1
    with pytest.raises(ConnectionError):
        pick(module)


def test_claude_readings_retry_once(pool):
    module, store = pool
    store.data[f'{module.CLAUDE_QUOTA_PREFIX}:info'] = '{"a": 1}'
    slow = ValkeyParada(store, 0.7)
    assert asyncio.run(module._claude_readings(slow, ['info'], 'claude-sonnet-5-6')) == {'info': {'a': 1}}
    assert slow.calls == 2


def test_an_image_request_rotates_like_codex_and_charges_the_serving_account(pool):
    """INFRA-2064: imagen con la misma lista y topes que Codex; 429 y cuota van a la cuenta que sirvio."""
    module, store = pool
    callback = _module(store).proxy_handler_instance
    deps = [{'model_info': {'id': f'gpt-acct-{name}-image-2'}} for name in PROFILES]

    def image():
        kwargs = _kw(alias='studio-chatgpt', sid=None)
        result = asyncio.run(module.codex_account_filter('gpt-image-2', deps, kwargs))
        return [module.codex_account(dep['model_info']['id']) for dep in result]

    now = time.time()
    store.data['chatgpt:quota'] = json.dumps({'observed_at': now, 'primary': {
        'window_minutes': 10080, 'reset_at': now + 3600, 'used_percent': 100}})
    assert image() == ['cloudblue']
    asyncio.run(callback.async_log_failure_event(
        {'model': 'chatgpt/gpt-image-2', 'litellm_params': {'model_info': {'id': 'gpt-acct-cloudblue-image-2'}},
         'standard_logging_object': {'metadata': {'user_api_key_alias': 'studio-chatgpt'}},
         'exception': SimpleNamespace(status_code=429)}, None, None, None))
    assert 'chatgpt:park:cloudblue:studio-chatgpt' in store.data
    assert 'chatgpt:quota:cloudblue' in store.data
    with pytest.raises(module.SinCuotaChatGPT, match='Sin cuota de ChatGPT'):
        image()
    module._config_cache['config'] = module._sanitize({'codex_accounts': BOTH + [{'id': 'speedo'}]})
    assert image() == ['speedo']


def test_codex_lectura_con_semana_caducada_sigue_desempatando_como_antes(pool):
    """Margen de Claude con ventana caducada: Codex descarta las lecturas de mas de 10 min, asi que
    una lectura vieja con el reinicio ya pasado sigue empatando y manda el orden de la lista."""
    module, store = pool
    now = time.time()
    week = {'used_percent': 10, 'window_minutes': 10080, 'reset_at': now - 86400}
    store.data['chatgpt:quota:cloudblue'] = json.dumps(
        {'observed_at': now - module.CODEX_READING_STALE_SECONDS - 60, 'primary': week})
    assert pick(module, 'caducada') == ['personal']


def test_wildcard_gpt_deployment_gets_the_selected_accounts_auth_file(pool):
    """DGX-2737: las cuatro entradas gpt-* comparten auth_file (para pasar el validador de
    perfiles); el filtro elige cuenta por id y le pone el fichero real sin mutar la lista."""
    import os

    module, _ = pool
    module._config_cache['config'] = module._sanitize({'codex_accounts': [{'id': 'cloudblue'}]})
    placeholder = '/var/run/chatgpt-oauth/auth.json'
    deps = [{'model_info': {'id': f'gpt-acct-{name}-wild'},
             'litellm_params': {'model': 'chatgpt/gpt-6.4-astra', 'chatgpt_auth_file': placeholder}}
            for name in PROFILES]
    before = json.dumps(deps, sort_keys=True)
    result = asyncio.run(module.codex_account_filter('gpt-6.4-astra', deps, _kw(alias='claude-atlantic-compania', sid='wild')))
    assert len(result) == 1
    assert result[0]['model_info']['id'] == 'gpt-acct-cloudblue-wild'
    assert result[0]['litellm_params']['chatgpt_auth_file'] == os.path.join(
        os.environ['CHATGPT_TOKEN_DIR'], 'cloudblue.json')
    assert json.dumps(deps, sort_keys=True) == before
