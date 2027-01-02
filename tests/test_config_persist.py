"""DGX-2741: la última config buena de /api/model-routing/config se guarda en
litellm-valkey (`session-router:config:last`) y un LiteLLM que arranca con
dgx-api caído siembra la caché con ella en vez de los defaults (C4)."""
import asyncio
import json
import sys
import types

from test_alibaba_account_affinity import ROUTER_SRC, FakeValkey


def _pod(valkey, http_down=True):
    httpx = types.ModuleType("httpx")

    class _Timeout:
        def __init__(self, *a, **kw):
            pass

    class _ClienteCaido:
        is_closed = False

        async def get(self, *a, **kw):
            if http_down:
                raise ConnectionError("dgx-api caido")
            raise AssertionError("no se esperaba GET en este test")

    httpx.AsyncClient = lambda **kw: _ClienteCaido()
    httpx.Timeout = _Timeout
    saved = sys.modules.get("httpx")
    sys.modules["httpx"] = httpx
    try:
        mod = types.ModuleType("session_router_persist")
        exec(compile(ROUTER_SRC, "session_router.py", "exec"), mod.__dict__)
    finally:
        if saved is not None:
            sys.modules["httpx"] = saved
        else:
            sys.modules.pop("httpx", None)
    mod.CONFIG_STREAM_ON = False

    async def fake_redis():
        return valkey

    mod._redis = fake_redis
    return mod


async def _drain(n=6):
    for _ in range(n):
        await asyncio.sleep(0)


def test_recuerda_y_persiste_solo_cuando_cambia():
    valkey = FakeValkey()
    pod = _pod(valkey)

    async def go():
        pod._remember_config({"local_slots": 3, "queue_slots": 2})
        await _drain()
        assert pod._config_cache["config"]["local_slots"] == 3
        guardado = json.loads(valkey.data[pod.CONFIG_LAST_KEY])
        assert guardado["local_slots"] == 3 and guardado["queue_slots"] == 2
        sets = [o for o in valkey.ops if o[0] == "set" and o[1] == pod.CONFIG_LAST_KEY]
        assert len(sets) == 1
        # misma config otra vez (latido del stream / GET periódico): no reescribe
        pod._remember_config({"local_slots": 3, "queue_slots": 2})
        await _drain()
        sets = [o for o in valkey.ops if o[0] == "set" and o[1] == pod.CONFIG_LAST_KEY]
        assert len(sets) == 1
        # cambio real: escribe la nueva
        pod._remember_config({"local_slots": 1, "queue_slots": 0})
        await _drain()
        sets = [o for o in valkey.ops if o[0] == "set" and o[1] == pod.CONFIG_LAST_KEY]
        assert len(sets) == 2
        assert json.loads(valkey.data[pod.CONFIG_LAST_KEY])["local_slots"] == 1

    asyncio.run(go())


def test_arranca_con_dgx_api_caido_y_usa_la_ultima_config_guardada():
    compartida = FakeValkey()
    pod_previo = _pod(compartida)

    async def guardar():
        pod_previo._remember_config({"local_slots": 5, "queue_slots": 2})
        await _drain()
    asyncio.run(guardar())
    assert pod_previo.CONFIG_LAST_KEY in compartida.data
    assert pod_previo.DEFAULT_CONFIG["local_slots"] != 5

    pod = _pod(compartida, http_down=True)

    class _SyncClient:
        def get(self, key):
            return compartida.data.get(key)
        def close(self):
            pass

    class _FakeSyncRedis:
        class Redis:
            @staticmethod
            def from_url(url, **kw):
                return _SyncClient()

    anterior = sys.modules.get("redis")
    sys.modules["redis"] = _FakeSyncRedis
    try:
        pod._config_seed_sync()  # el hilo de importación, en síncrono
    finally:
        if anterior is not None:
            sys.modules["redis"] = anterior
        else:
            sys.modules.pop("redis", None)

    async def arrancar():
        config = await pod._config_ready()
        assert config["local_slots"] == 5, "usa la config guardada, no los defaults"
        assert config["queue_slots"] == 2
        assert pod._config_loaded is True
        if pod._config_refresh_task is not None:
            await pod._config_refresh_task
        # el GET falló (dgx-api caído) y aun así se quedó con la guardada
        assert pod._config_cache["config"]["local_slots"] == 5

    asyncio.run(arrancar())


def test_fail_open_si_tampoco_responde_valkey():
    valkey = FakeValkey()
    valkey.down = True
    pod = _pod(valkey, http_down=True)

    async def arrancar():
        config = await pod._config_ready()
        assert config == pod._config_cache["config"]
        assert config["local_slots"] == pod.DEFAULT_CONFIG["local_slots"]
        assert pod._config_loaded is False
        # el fail-open no encola esperas: otro request devuelve al instante
        ops_antes = len(valkey.ops)
        await pod._config_ready()
        assert len(valkey.ops) == ops_antes

    asyncio.run(arrancar())


def test_refresco_correcto_persiste_la_config():
    valkey = FakeValkey()
    pod = _pod(valkey, http_down=False)
    pod._config_client = None

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"local_slots": 6, "queue_slots": 1}

    class _Cliente:
        is_closed = False

        async def get(self, *a, **kw):
            return _Resp()

    pod._config_http = lambda: _Cliente()

    async def go():
        await pod.warm_config()
        await _drain()
        assert pod._config_cache["config"]["local_slots"] == 6
        assert json.loads(valkey.data[pod.CONFIG_LAST_KEY])["local_slots"] == 6

    asyncio.run(go())
