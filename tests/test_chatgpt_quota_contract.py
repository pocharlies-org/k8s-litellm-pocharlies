"""dgx.litellm.chatgpt-quota.v1: la cuota de la cuenta ChatGPT sale de las cabeceras x-codex-* (DGX-1078).

El dashboard pinta la ventana de 5 h y la semanal de la cuenta ChatGPT Plus a partir de la
ultima lectura que este callback deja en litellm-valkey. Aqui se fija la forma de esa lectura
(la lee otro repo), que un 429 tambien cuenta y que el estado opaco `turn-state` no se guarda.
"""
import asyncio
import json
import sys
import types

from manifest_docs import config_data, named

# Las cabeceras tal cual las devolvio el backend de Codex el 18-10-2026 (gpt-6-luna).
HEADERS = {
    "x-codex-active-limit": "premium",
    "x-codex-credits-balance": "0",
    "x-codex-credits-has-credits": "False",
    "x-codex-credits-unlimited": "False",
    "x-codex-plan-type": "plus",
    "x-codex-primary-reset-at": "1792333183",
    "x-codex-primary-used-percent": "12.5",
    "x-codex-primary-window-minutes": "300",
    "x-codex-secondary-reset-at": "1792885372",
    "x-codex-secondary-used-percent": "3",
    "x-codex-secondary-window-minutes": "10080",
    "x-codex-turn-state": "gAAAAAopaque",
}


class _Valkey:
    def __init__(self):
        self.sets = []

    async def set(self, key, value, ex=None):
        self.sets.append((key, json.loads(value), ex))


def _module(valkey):
    custom_logger = types.ModuleType("litellm.integrations.custom_logger")
    custom_logger.CustomLogger = object

    async def _redis():
        return valkey

    from test_claude_account_filter import _pod
    router = _pod(valkey)
    router.codex_redis = _redis
    stubs = {"litellm": types.ModuleType("litellm"),
             "litellm.integrations": types.ModuleType("litellm.integrations"),
             "litellm.integrations.custom_logger": custom_logger,
             "session_router": router}
    saved = {k: sys.modules.get(k) for k in stubs}
    sys.modules.update(stubs)
    try:
        mod = types.ModuleType("chatgpt_quota")
        exec(compile(config_data()["chatgpt_quota.py"], "<chatgpt_quota>", "exec"), mod.__dict__)  # noqa: S102
        mod.proxy_handler_instance._next_profiles = float("inf")
        return mod
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


def test_la_lectura_tiene_las_dos_ventanas_y_nada_opaco():
    mod = _module(_Valkey())
    reading = mod.quota_from_headers(mod.codex_headers(HEADERS), now=1792316176.0)
    assert reading == {
        "observed_at": 1792316176.0,
        "plan_type": "plus",
        "active_limit": "premium",
        "primary": {"used_percent": 12.5, "window_minutes": 300, "reset_at": 1792333183},
        "secondary": {"used_percent": 3.0, "window_minutes": 10080, "reset_at": 1792885372},
        "credits_unlimited": False,
        "credits_balance": 0.0,
    }
    assert "turn" not in json.dumps(reading)


def test_exito_con_prefijo_de_litellm_se_guarda_en_valkey():
    valkey = _Valkey()
    mod = _module(valkey)
    resp = types.SimpleNamespace(_hidden_params={
        "additional_headers": {"llm_provider-" + k: v for k, v in HEADERS.items()}})
    asyncio.run(mod.proxy_handler_instance.async_log_success_event({}, resp, None, None))
    [(key, reading, ttl)] = valkey.sets
    assert key == "chatgpt:quota" == mod.CHATGPT_QUOTA_KEY
    assert ttl == 8 * 86400
    assert reading["primary"]["used_percent"] == 12.5


def test_un_429_tambien_cuenta():
    valkey = _Valkey()
    mod = _module(valkey)
    exc = Exception("rate limited")
    exc.litellm_response_headers = dict(HEADERS, **{"x-codex-primary-used-percent": "100"})
    asyncio.run(mod.proxy_handler_instance.async_log_failure_event({"exception": exc}, None, None, None))
    assert valkey.sets[0][1]["primary"]["used_percent"] == 100.0


def test_otro_proveedor_no_escribe():
    valkey = _Valkey()
    mod = _module(valkey)
    resp = types.SimpleNamespace(_hidden_params={"additional_headers": {"llm_provider-x-ratelimit-remaining-tokens": "9"}})
    asyncio.run(mod.proxy_handler_instance.async_log_success_event({"response_headers": None}, resp, None, None))
    assert valkey.sets == []


def test_valkey_caido_no_rompe():
    class Roto:
        async def set(self, *a, **k):
            raise ConnectionError("down")

    mod = _module(Roto())
    asyncio.run(mod.proxy_handler_instance.async_log_success_event({"response_headers": HEADERS}, None, None, None))


def test_metadatos_solo_del_id_token_sin_credenciales(tmp_path, monkeypatch):
    import base64

    def jwt(payload):
        return "header." + base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=") + ".signature"

    claims = {"email": "cuenta@example.test", "https://api.openai.com/auth": {
        "chatgpt_account_id": "cuenta-a", "chatgpt_plan_type": "prolite",
        "chatgpt_subscription_active_until": "2026-11-17T16:53:49Z",
        "chatgpt_subscription_last_checked": "2026-11-12T07:00:00Z",
        "private_field": "no-publicar",
    }}
    (tmp_path / "auth.json").write_text(json.dumps({"id_token": jwt(claims),
        "access_token": "no-publicar-access", "refresh_token": "no-publicar-refresh", "expires_at": 9999999999}))
    monkeypatch.setenv("CHATGPT_TOKEN_DIR", str(tmp_path))
    valkey = _Valkey()
    mod = _module(valkey)
    asyncio.run(mod.proxy_handler_instance.async_log_success_event({"response_headers": HEADERS}, None, None, None))
    [account] = valkey.sets[0][1]["accounts"]
    assert account["id"] == "cuenta-a" and account["email"] == "cuenta@example.test"
    assert account["subscription_active_until"] == "2026-11-17T16:53:49Z"
    assert account["subscription_last_checked"] == "2026-11-12T07:00:00Z"
    assert account["primary"]["used_percent"] == 12.5
    assert "no-publicar" not in json.dumps(account) and "expires_at" not in account


def test_token_ausente_o_roto_no_impide_guardar_cuota(tmp_path, monkeypatch):
    monkeypatch.setenv("CHATGPT_TOKEN_DIR", str(tmp_path))
    mod = _module(_Valkey())
    assert mod.account_metadata() is None
    (tmp_path / "auth.json").write_text('{"id_token":"invalido"}')
    assert mod.account_metadata() is None


def test_cableado_en_el_proxy():
    import yaml
    cfg = yaml.safe_load(config_data()["config.yaml"])
    assert "chatgpt_quota.proxy_handler_instance" in cfg["litellm_settings"]["callbacks"]
    pod = named("Deployment", "litellm")["spec"]["template"]["spec"]
    litellm = next(c for c in pod["containers"] if c["name"] == "litellm")
    assert {"name": "config", "mountPath": "/app/chatgpt_quota.py", "subPath": "chatgpt_quota.py",
            "readOnly": True} in litellm["volumeMounts"]


def test_lectura_por_perfil_solo_get_y_sin_identificadores_de_canje(monkeypatch, tmp_path):
    import base64
    import httpx
    from test_claude_account_filter import FakeValkey

    store = FakeValkey()
    mod = _module(store)
    monkeypatch.setenv('CHATGPT_TOKEN_DIR', str(tmp_path))
    seen = []
    for profile, filename in mod.session_router.CODEX_FILES.items():
        claims = {'https://api.openai.com/auth': {'chatgpt_account_id': profile}}
        payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')
        (tmp_path / filename).write_text(json.dumps({'id_token': f'h.{payload}.s', 'account_id': profile,
                                                     'access_token': 'private-' + profile}))

    def reply(request):
        profile = request.headers['ChatGPT-Account-Id']
        assert request.method == 'GET' and request.url.host == 'chatgpt.com'
        assert request.headers['Authorization'] == 'Bearer private-' + profile
        seen.append((profile, request.url.path))
        if request.url.path == '/backend-api/wham/usage':
            return httpx.Response(200, json={'account_id': profile, 'plan_type': 'prolite', 'user_id': 'private-user',
                'rate_limit': {'primary_window': {'used_percent': 22 if profile == 'personal' else 0,
                               'limit_window_seconds': 604800, 'reset_at': 1797765676}},
                'rate_limit_reset_credits': {'available_count': 0, 'applicable_available_count': 0}})
        assert request.url.path == '/backend-api/wham/rate-limit-reset-credits'
        if profile == 'cloudblue':
            return httpx.Response(503)
        return httpx.Response(200, json={'available_count': 1, 'total_earned_count': 2, 'credits': [
            {'id': 'private-credit', 'status': 'available', 'granted_at': '2026-12-01T04:30:00Z',
             'expires_at': '2026-12-31T04:30:00Z', 'description': 'private-description'}]})

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(reply), **kw))
    for profile in ('personal', 'cloudblue', 'personal'):
        asyncio.run(mod._publish_usage(store, profile))
    assert len(seen) == 4
    personal = json.loads(store.data['chatgpt:usage:personal'])
    cloud = json.loads(store.data['chatgpt:usage:cloudblue'])
    assert personal['primary']['window_minutes'] == 10080 and 'secondary' not in personal
    assert personal['resets']['left'] == 1 and personal['resets']['total'] == 2
    assert personal['resets']['grants'][0]['endsAt'] == '2026-12-31T04:30:00Z'
    assert cloud['primary']['used_percent'] == 0 and cloud['resets']['left'] == 0
    assert cloud['resets']['total'] is None
    assert 'private-' not in json.dumps(store.data)
    assert mod._reset_credits({}, {}) is None
    assert mod._reset_credits({}, {'available_count': 0, 'total_earned_count': 0})['total'] == 0
    assert mod._usage_snapshot({'id': 'personal'}, {'account_id': 'cloudblue'}, {}) is None


def test_catalogo_gpt_sale_del_proveedor_y_no_de_la_lista_fija():
    """DGX-2737: refresh_chatgpt_catalog deja en models_by_provider los slugs visibles
    del endpoint de Codex con prefijo chatgpt/, y un fallo conserva la lista anterior."""
    import types

    mod = _module(_Valkey())
    mod.litellm.models_by_provider = {'chatgpt': ('chatgpt/viejo',)}
    mod._codex_catalog_credentials = lambda: ('token', 'cuenta')
    seen = {}

    class Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {'models': [
                {'slug': 'gpt-6.4-astra', 'visibility': 'list'},
                {'slug': 'gpt-reserve', 'visibility': 'hide'},
                {'slug': 'gpt-6.4-astra', 'visibility': 'list'},
            ]}

    class Client:
        def get(self, url, **kwargs):
            seen.update(url=url, **kwargs)
            return Resp()

    assert mod.refresh_chatgpt_catalog(Client()) is True
    assert mod.litellm.models_by_provider['chatgpt'] == ('chatgpt/gpt-6.4-astra',)
    assert seen['params'] == {'client_version': mod.CHATGPT_CATALOG_CLIENT_VERSION}
    assert seen['headers']['ChatGPT-Account-Id'] == 'cuenta'
    assert seen['headers']['Authorization'] == 'Bearer token'

    class Roto:
        def get(self, url, **kwargs):
            raise OSError('sin red')

    assert mod.refresh_chatgpt_catalog(Roto()) is False
    assert mod.litellm.models_by_provider['chatgpt'] == ('chatgpt/gpt-6.4-astra',)
