"""SC-7587: topes de concurrencia de Orca (por mesa, total y por modelo de pago).

El panel publica `orca_limites` en /api/model-routing/config (campo aditivo de
dgx.model-routing.config.v2), session_router lo sanea y orca_limits.py lo hace cumplir con
concesiones en el Valkey del router. La mesa sale de la key de mesa
(dgx.litellm.virtual-key.orca-bots.v1) o de la cabecera x-orca-mesa (dgx.orca.mesa-header.v1).

Aqui, los modulos TAL CUAL los embebe el ConfigMap contra una Valkey de pega que imita los tres
Lua (adquirir, soltar, renovar). Los Lua de verdad, el pub/sub y la caducidad contra una Valkey
real van en tests/integration/orca_limits_valkey.py (job de integracion del CI).
"""
import ast
import asyncio
import logging
import os
import sys
import time
import types

import pytest
import yaml

from manifest_docs import MANIFEST, config_data, named
from test_alibaba_account_affinity import _pod as _router_pod

ORCA_SRC = config_data()["orca_limits.py"]
STRIP_SRC = config_data()["litellm_strip_params.py"]
MESA_KEYS = "pm,plataforma,ops,Supervisor,it,security,cto,comercial,messages,analista,publisher,soporte-skirmshop,Sauvage,designer,ux,secretaria"
OPUS = "claude-opus-5-5"


class FakePubSub:
    def __init__(self, valkey):
        self.valkey = valkey
        self.queue = asyncio.Queue()

    async def subscribe(self, channel):
        self.valkey.subs.append(self)

    async def get_message(self, ignore_subscribe_messages=True, timeout=None):
        try:
            async with asyncio.timeout(timeout):
                return await self.queue.get()
        except asyncio.TimeoutError:
            return None

    async def aclose(self):
        if self in self.valkey.subs:
            self.valkey.subs.remove(self)


class FakeValkey:
    """Los tres Lua de orca_limits en Python, sobre conjuntos {miembro: caducidad en ms}."""

    def __init__(self, mod):
        self.lua = {mod.LUA_ADQUIRIR: self._adquirir, mod.LUA_SOLTAR: self._soltar,
                    mod.LUA_RENOVAR: self._renovar}
        self.z = {}
        self.subs = []
        self.calls = 0
        self.down = False
        self.sordas = 0  # tantas eval se aplican en el servidor pero la respuesta no llega
        self.offset_ms = 0

    def now(self):
        return int(time.time() * 1000) + self.offset_ms

    async def eval(self, script, numkeys, *args):
        self.calls += 1
        if self.down:
            raise ConnectionError("valkey caida")
        res = self.lua[script](list(args[:numkeys]), list(args[numkeys:]))
        if self.sordas:
            self.sordas -= 1
            raise asyncio.TimeoutError
        return res

    def pubsub(self):
        return FakePubSub(self)

    def _adquirir(self, keys, argv):
        ahora, rid, ms = self.now(), argv[0], int(argv[1])
        for i, k in enumerate(keys):
            z = self.z.setdefault(k, {})
            for m in [m for m, s in z.items() if s <= ahora]:
                del z[m]
            tope = int(argv[i + 2])
            vistos = argv[len(keys) + 2:] if i == len(keys) - 1 else []
            n = len(z.keys() - set(vistos))
            if tope > 0 and rid not in z and n >= tope:
                return [i + 1, n, min(z.values()) - ahora]
        for k in keys:
            self.z[k][rid] = ahora + ms
        return [0, 0, 0]

    def _soltar(self, keys, argv):
        n = sum(1 for k in keys if self.z.get(k, {}).pop(argv[0], None) is not None)
        if n:
            for s in self.subs:
                s.queue.put_nowait({"type": "message", "data": argv[0]})
        return n

    def _renovar(self, keys, argv):
        ahora, ms = self.now(), int(argv[0])
        for i, k in enumerate(keys):
            if argv[i + 1] in self.z.get(k, {}):
                self.z[k][argv[i + 1]] = ahora + ms
        return len(keys)

    def miembros(self, key):
        ahora = self.now()
        return {m for m, s in self.z.get(key, {}).items() if s > ahora}


def _router():
    """session_router tal cual el ConfigMap (el harness de la afinidad, compartido a proposito)."""
    return _router_pod(None)


def _pod(valkey_box, topes, mesa_keys=MESA_KEYS):
    """Una replica: su session_router (config y Valkey de pega) y su orca_limits."""
    router = _router()
    estado = {"topes": topes}

    async def fake_redis():
        return valkey_box[0]

    async def fake_config():
        return {"orca_limites": router._sanitize_orca_limites(estado["topes"])}

    router._redis = fake_redis
    router._config = fake_config
    saved_mod, saved_env = sys.modules.get("session_router"), os.environ.get("LITELLM_ORCA_MESA_KEYS")
    sys.modules["session_router"] = router
    os.environ["LITELLM_ORCA_MESA_KEYS"] = mesa_keys
    try:
        mod = types.ModuleType("orca_limits")
        exec(compile(ORCA_SRC, "orca_limits.py", "exec"), mod.__dict__)  # noqa: S102
    finally:
        if saved_mod is not None:
            sys.modules["session_router"] = saved_mod
        else:
            sys.modules.pop("session_router", None)
        if saved_env is not None:
            os.environ["LITELLM_ORCA_MESA_KEYS"] = saved_env
        else:
            os.environ.pop("LITELLM_ORCA_MESA_KEYS", None)
    mod.estado = estado
    return mod


def _req(mesa=None, model="qwen38-flash-next", fuente="metadata"):
    data = {"model": model, "metadata": {}, "litellm_metadata": {}}
    if mesa is not None:
        headers = {"X-Orca-Mesa": mesa}
        if fuente == "raiz":
            data["headers"] = headers
        else:
            data[fuente]["headers"] = headers
    return data


def _valkey():
    """Caja con la Valkey de pega (se crea con los Lua del modulo)."""
    box = [None]
    probe = _pod(box, {})
    box[0] = FakeValkey(probe)
    return box


async def _soltar_pendientes():
    for _ in range(5):
        await asyncio.sleep(0)


# ── Saneado del campo (session_router) ────────────────────────────────────────


def test_saneado_de_orca_limites():
    router = _router()
    cero = {"por_mesa": 0, "orca_total": 0, "modelos_pago": {}, "modelos": {}, "proveedores": {}, "alibaba_descuento": 0}
    assert router.DEFAULT_CONFIG["orca_limites"] == cero
    assert router._sanitize({})["orca_limites"] == cero  # panel viejo: todo sin tope
    assert router._sanitize({"orca_limites": "4"})["orca_limites"] == cero
    raw = {"por_mesa": 1, "orca_total": 4, "modelos_pago": {OPUS: 2, "gpt-6.1-sol": 1},
           "modelos": {"qwen4-35b-a3b": 4, "qwen38-flash-next": 6},
           "proveedores": {"local": 6, "claude": 3}, "alibaba_descuento": 4}
    assert router._sanitize({"orca_limites": raw})["orca_limites"] == raw
    basura = {"por_mesa": True, "orca_total": -3,
              "modelos_pago": {OPUS: 2.0, "gpt-6.1-sol": "1", "x": 0, 5: 1, " ": 3, " y ": 2},
              "modelos": {"qwen4-35b-a3b": 4, "x": 0, " ": 2, 5: 1, "z": True},
              "proveedores": {"local": True, "alibaba": "2", "claude": 0, "grok": 3, "chatgpt": 1},
              "alibaba_descuento": True}
    assert router._sanitize({"orca_limites": basura})["orca_limites"] == {
        "por_mesa": 0, "orca_total": 0, "modelos_pago": {"y": 2}, "modelos": {"qwen4-35b-a3b": 4},
        "proveedores": {"chatgpt": 1}, "alibaba_descuento": 0}
    assert router._sanitize({"orca_limites": {"modelos_pago": []}})["orca_limites"] == cero


# ── Quien es Orca ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("fuente", ["raiz", "metadata", "litellm_metadata"])
def test_la_cabecera_se_lee_de_las_tres_fuentes(fuente):
    mod = _pod([None], {})
    assert mod.mesa_de(_req(" CTO ", fuente=fuente), "orca-atlantic") == "cto"
    assert mod.mesa_de(_req("worker", fuente=fuente), "orca-atlantic") == "worker"


def test_la_key_de_mesa_manda_sobre_la_cabecera():
    mod = _pod([None], {})
    # Sin cabecera: la key de la mesa basta (no se salta su tope quitandosela).
    assert mod.mesa_de(_req(), "Supervisor") == "supervisor"
    assert mod.mesa_de(_req("worker"), "pm") == "pm"
    # Sin key de mesa, manda la cabecera; sin las dos, la key del pod es un chat de Dani y otra no es Orca.
    assert mod.mesa_de(_req("tech-lead"), "orca-atlantic") == "tech-lead"
    assert mod.mesa_de(_req(), "orca-atlantic") == mod.CHAT
    assert mod.mesa_de(_req(mod.CHAT), "orca-atlantic") == "worker"  # nadie se hace pasar por chat
    assert mod.mesa_de(_req(), "claude-atlantic") is None
    assert mod.mesa_de(_req(""), "claude-atlantic") is None
    # Un valor que no es un nombre es de Orca pero no abre una mesa nueva.
    assert mod.mesa_de(_req("mesa:con espacios"), "orca-atlantic") == "worker"
    assert mod.mesa_de(_req("x" * 65), "orca-atlantic") == "worker"
    # Sin la env, solo la cabecera.
    assert _pod([None], {}, mesa_keys="").mesa_de(_req(), "pm") is None


def test_sin_orca_sin_topes_o_sin_ruta_de_generacion_no_toca_valkey():
    async def run():
        box = _valkey()
        topes = {"por_mesa": 1, "orca_total": 1, "modelos_pago": {OPUS: 1}}
        pod = _pod(box, topes)
        # Otra key sin cabecera no es Orca, y un chat de Dani solo entra en el tope de Alibaba.
        pod.proveedor_de = {"qwen38-flash-next": "local", OPUS: "claude", "alibaba-ds41f1214": "alibaba"}.get
        for i, modelo in enumerate(("qwen38-flash-next", OPUS, "alibaba-ds41f1214")):
            assert await pod.adquirir(_req(model=modelo), "claude-atlantic", "anthropic_messages", f"d{i}") is None
            assert await pod.adquirir(_req(model=modelo), "orca-atlantic", "anthropic_messages", f"c{i}") is None
        # Embeddings o el websocket de Responses no tienen hooks por peticion: ni cuentan.
        assert await pod.adquirir(_req("cto"), "orca-atlantic", "aembedding", "e1") is None
        assert await pod.adquirir(_req("cto"), "orca-atlantic", "_aresponses_websocket", "e2") is None
        assert box[0].calls == 0 and not pod._vivas
        # Orca sin ningun tope encendido: tampoco.
        pod.estado["topes"] = {}
        assert await pod.adquirir(_req("cto"), "orca-atlantic", "acompletion", "o1") is None
        assert box[0].calls == 0 and not pod._vivas

    asyncio.run(run())


# ── Conteo ────────────────────────────────────────────────────────────────────


def test_cuenta_por_mesa_total_y_modelo_final():
    async def run():
        box = _valkey()
        pod = _pod(box, {"por_mesa": 1, "orca_total": 4, "modelos_pago": {OPUS: 2}})
        pod.ESPERA_MAX_S = 0.2
        assert await pod.adquirir(_req("cto"), "orca-atlantic", "acompletion", "a") is None
        # Misma mesa: frena por_mesa. Otra mesa y los workers: pasan.
        tope = await pod.adquirir(_req("cto"), "orca-atlantic", "acompletion", "b")
        assert (tope["tope"], tope["mesa"], tope["en_vuelo"], tope["maximo"]) == ("por_mesa", "cto", 1, 1)
        assert await pod.adquirir(_req(), "pm", "acompletion", "c") is None
        assert await pod.adquirir(_req("worker"), "orca-atlantic", "acompletion", "w1") is None
        assert await pod.adquirir(_req("worker"), "orca-atlantic", "acompletion", "w2") is None
        assert box[0].miembros("orca-limites:total") == {"a", "c", "w1", "w2"}
        assert box[0].miembros("orca-limites:mesa:cto") == {"a"}
        assert "orca-limites:mesa:worker" not in box[0].z
        # Orca entera a 4: un worker mas frena por orca_total.
        tope = await pod.adquirir(_req("worker"), "orca-atlantic", "acompletion", "w3")
        assert tope["tope"] == "orca_total" and tope["en_vuelo"] == 4
        for rid in ("a", "c", "w1", "w2"):
            pod.liberar(rid)
        await _soltar_pendientes()
        # El modelo es el FINAL (data["model"] tras session_router): dos de Opus, el tercero espera.
        assert await pod.adquirir(_req("ux", OPUS), "orca-atlantic", "anthropic_messages", "o1") is None
        assert await pod.adquirir(_req("it", OPUS), "orca-atlantic", "anthropic_messages", "o2") is None
        tope = await pod.adquirir(_req("ops", OPUS), "orca-atlantic", "anthropic_messages", "o3")
        assert tope["tope"] == f"modelos_pago[{OPUS}]" and tope["modelo"] == OPUS
        # Otro modelo sin tope propio no lo nota.
        assert await pod.adquirir(_req("ops", "alibaba-q38-flash"), "orca-atlantic", "acompletion", "q") is None

    asyncio.run(run())


def test_cuenta_por_proveedor_del_modelo_final():
    """SC-7607: el tope de un proveedor frena solo a sus modelos; otro proveedor entra."""
    async def run():
        box = _valkey()
        pod = _pod(box, {"proveedores": {"local": 1}})
        pod.ESPERA_MAX_S = 0.2
        pod.proveedor_de = {"qwen38-flash-next": "local", OPUS: "claude"}.get
        assert await pod.adquirir(_req("cto"), "orca-atlantic", "acompletion", "l1") is None
        tope = await pod.adquirir(_req("pm"), "orca-atlantic", "acompletion", "l2")
        assert (tope["tope"], tope["en_vuelo"], tope["maximo"]) == ("proveedores[local]", 1, 1)
        assert await pod.adquirir(_req("pm", OPUS), "orca-atlantic", "anthropic_messages", "c1") is None
        assert box[0].miembros("orca-limites:proveedor:local") == {"l1"}
        assert box[0].miembros("orca-limites:proveedor:claude") == {"c1"}

    asyncio.run(run())


@pytest.mark.parametrize("hora, descuento, maximo", [
    (13, 4, 2), (14, 4, 4), (23, 4, 4), (0, 4, 2),  # los dos cortes: 14:00 y 24:00 UTC
    (14, 0, 2),  # sin tope de descuento rige el de siempre
])
def test_alibaba_tiene_otro_tope_en_horas_de_descuento(monkeypatch, hora, descuento, maximo):
    """DGX-2443: 2 de día y 4 de 14:00 a 24:00 UTC; el resto de topes no cambia."""
    pod = _pod(_valkey(), {})
    monkeypatch.setattr(pod.time, "gmtime", lambda: types.SimpleNamespace(tm_hour=hora))
    topes = {"proveedores": {"alibaba": 2, "local": 6}, "alibaba_descuento": descuento}
    por = {p: {d[0]: d[2] for d in pod._dimensiones(topes, "cto", "m", p)} for p in ("alibaba", "local")}
    assert por["alibaba"]["proveedores[alibaba]"] == maximo
    assert por["local"]["proveedores[local]"] == 6
    if descuento:  # sin tope de día, el de descuento también frena
        solo = pod._dimensiones({"alibaba_descuento": descuento}, "cto", "m", "alibaba")
        assert bool(solo) is (maximo == descuento)


def test_la_voz_de_jarvis_no_hace_cola():
    pod = _pod([None], {})
    topes = {"por_mesa": 1, "orca_total": 1, "proveedores": {"local": 1, "alibaba": 1}}
    assert pod._dimensiones(topes, "jarvis", "m", "local") == []
    assert pod._dimensiones(topes, "cto", "m", "local")


def test_los_chats_de_dani_solo_cuentan_en_el_tope_de_alibaba():
    """INFRA-1907: sus subagentes piden local-flash y, con el local lleno, van a Alibaba."""
    async def run():
        box = _valkey()
        pod = _pod(box, {"por_mesa": 1, "orca_total": 1, "modelos": {"ds": 1}, "alibaba_descuento": 1,
                         "proveedores": {"alibaba": 1, "claude": 1}})
        pod.ESPERA_MAX_S = 0.2
        ali = "alibaba-ds41f1214"
        pod.proveedor_de = {ali: "alibaba", OPUS: "claude"}.get
        pod.modelo_final_de = {ali: "ds"}.get
        assert await pod.adquirir(_req(model=ali), "orca-atlantic", "anthropic_messages", "c1") is None
        assert {k for k in box[0].z if box[0].miembros(k)} == {"orca-limites:proveedor:alibaba"}
        # El tope es uno para todos: frena al siguiente chat y a un worker; Opus no espera.
        for mesa in (None, "worker"):
            tope = await pod.adquirir(_req(mesa, ali), "orca-atlantic", "anthropic_messages", "x")
            assert (tope["tope"], tope["en_vuelo"], tope["maximo"]) == ("proveedores[alibaba]", 1, 1)
        for i in range(3):
            assert await pod.adquirir(_req(model=OPUS), "orca-atlantic", "anthropic_messages", f"o{i}") is None
        pod.liberar("c1")
        await _soltar_pendientes()
        assert await pod.adquirir(_req("worker", ali), "orca-atlantic", "anthropic_messages", "w1") is None

    asyncio.run(run())


def test_cuenta_por_modelo_final_compartido_entre_alias():
    """DGX-2149: `modelos` indexa por el modelo que SIRVE, así que los alias de un mismo backend
    comparten el hueco; otro backend entra."""
    async def run():
        box = _valkey()
        pod = _pod(box, {"modelos": {"qwen4-35b-a3b": 1}})
        pod.ESPERA_MAX_S = 0.2
        pod.proveedor_de = lambda m: None
        pod.modelo_final_de = {"qwen4-35b": "qwen4-35b-a3b",
                               "qwen4-35b-uncensored": "qwen4-35b-a3b",
                               "qwen38-flash-next": "qwen38-flash-next"}.get
        assert await pod.adquirir(_req("cto", "qwen4-35b"), "orca-atlantic", "acompletion", "q1") is None
        # El otro alias del MISMO backend: frena, cuentan juntos (aunque modelos_pago los vería aparte).
        tope = await pod.adquirir(_req("pm", "qwen4-35b-uncensored"), "orca-atlantic", "acompletion", "q2")
        assert (tope["tope"], tope["en_vuelo"], tope["maximo"]) == ("modelos[qwen4-35b-a3b]", 1, 1)
        # Otro backend (qwen38) entra sin rozar el tope de Qwen4.
        assert await pod.adquirir(_req("it", "qwen38-flash-next"), "orca-atlantic", "acompletion", "f1") is None
        assert box[0].miembros("orca-limites:final:qwen4-35b-a3b") == {"q1"}
        assert box[0].miembros("orca-limites:final:qwen38-flash-next") == {"f1"}

    asyncio.run(run())


def test_tope_por_nombre_pedido_no_lo_comparte_con_quien_sirve_el_mismo_modelo():
    """DGX-2501: local-flash y local-flash-uncensored llegan ya reescritos al mismo modelo final; con tope por nombre
    cada uno cuenta aparte y el del modelo final sigue contando a los dos."""
    async def run():
        box = _valkey()
        pod = _pod(box, {"modelos": {"local-flash": 1}})
        pod.ESPERA_MAX_S = 0.2
        pod.proveedor_de = lambda m: None
        pod.modelo_final_de = lambda m: "qwen38-flash-next"

        def adquirir(mesa, rid, pedido):
            return pod.adquirir(_req(mesa), "orca-atlantic", "acompletion", rid, pedido)

        assert await adquirir("cto", "a", "local-flash") is None
        tope = await adquirir("pm", "b", "local-flash")
        assert (tope["tope"], tope["en_vuelo"], tope["maximo"]) == ("modelos[local-flash]", 1, 1)
        assert await adquirir("it", "c", "local-flash-uncensored") is None
        assert await adquirir("ux", "d", None) is None  # pide el modelo concreto
        assert box[0].miembros("orca-limites:final:local-flash") == {"a"}
        assert box[0].miembros("orca-limites:final:qwen38-flash-next") == {"a", "c", "d"}

    asyncio.run(run())


@pytest.mark.parametrize("params, esperado", [
    ({"model": "openai/qwen38-flash-next","api_base": "http://qwen38-flash-next.llm.svc.cluster.local:8000/v1"}, "local"),
    ({"model": "openai/qwen3.8-flash",
      "api_base": "https://token-plan.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1"}, "alibaba"),
    ({"model": "anthropic/claude-*"}, "claude"),
    ({"model": "chatgpt/gpt-6.2-sol"}, "chatgpt"),
    ({"model": "openai/deepseek-v4.1-flash", "api_base": "http://100.125.62.10:8720/v1"}, None),
    ({"model": "xai/grok-4.20"}, None),
])
def test_proveedor_de_sigue_la_regla_del_panel(monkeypatch, params, esperado):
    pod = _pod(_valkey(), {})
    router = types.SimpleNamespace(get_model_list=lambda model_name=None: [{"litellm_params": params}])
    for nombre in ("litellm", "litellm.proxy"):
        monkeypatch.setitem(sys.modules, nombre, types.ModuleType(nombre))
    monkeypatch.setitem(sys.modules, "litellm.proxy.proxy_server", types.SimpleNamespace(llm_router=router))
    assert pod.proveedor_de("x") == esperado


@pytest.mark.parametrize("servido, esperado", [
    ("openai/qwen4-35b-a3b", "qwen4-35b-a3b"),
    ("openai/qwen38-flash-next", "qwen38-flash-next"),
    ("qwen4-35b-a3b", "qwen4-35b-a3b"),  # sin prefijo de proveedor: tal cual
])
def test_modelo_final_de_es_el_servido_sin_prefijo(monkeypatch, servido, esperado):
    """DGX-2149: la clave de `modelos` es el modelo que sirve (litellm_params.model sin prefijo), no el alias,
    para que los alias de un backend caigan en la misma clave."""
    pod = _pod(_valkey(), {})
    router = types.SimpleNamespace(
        get_model_list=lambda model_name=None: [{"litellm_params": {"model": servido}}])
    for nombre in ("litellm", "litellm.proxy"):
        monkeypatch.setitem(sys.modules, nombre, types.ModuleType(nombre))
    monkeypatch.setitem(sys.modules, "litellm.proxy.proxy_server", types.SimpleNamespace(llm_router=router))
    assert pod.modelo_final_de("qwen4-35b") == esperado


def test_modelo_final_de_sin_despliegue_es_none(monkeypatch):
    """Sin deployment que resuelva (router frío o alias desconocido): None, la petición no cuenta en `modelos`."""
    pod = _pod(_valkey(), {})
    router = types.SimpleNamespace(get_model_list=lambda model_name=None: [])
    for nombre in ("litellm", "litellm.proxy"):
        monkeypatch.setitem(sys.modules, nombre, types.ModuleType(nombre))
    monkeypatch.setitem(sys.modules, "litellm.proxy.proxy_server", types.SimpleNamespace(llm_router=router))
    assert pod.modelo_final_de("qwen4-35b") is None
    assert pod.modelo_final_de("") is None


def test_espera_turno_y_despierta_al_soltarse_en_otro_pod():
    async def run():
        box = _valkey()
        topes = {"por_mesa": 1}
        a, b = _pod(box, topes), _pod(box, topes)
        assert await a.adquirir(_req("cto"), "orca-atlantic", "acompletion", "r1") is None
        espera = asyncio.create_task(b.adquirir(_req("cto"), "orca-atlantic", "acompletion", "r2"))
        await asyncio.sleep(0.3)
        assert not espera.done()  # espera turno, no 429
        t0 = time.monotonic()
        a.liberar("r1")
        assert await asyncio.wait_for(espera, 2) is None
        # Despierta por el aviso de soltar, no por la red (la caducidad esta a ~60 s).
        assert time.monotonic() - t0 < 1.0
        assert box[0].miembros("orca-limites:mesa:cto") == {"r2"}

    asyncio.run(run())


def test_429_al_agotar_la_espera_dice_que_tope_la_freno(caplog):
    async def run():
        box = _valkey()
        pod = _pod(box, {"por_mesa": 1})
        pod.ESPERA_MAX_S = 0.3
        assert await pod.adquirir(_req("cto"), "orca-atlantic", "acompletion", "r1") is None
        with caplog.at_level(logging.WARNING, logger="orca_limits"):
            tope = await pod.adquirir(_req("cto"), "orca-atlantic", "acompletion", "r2")
        assert tope["error"] == "orca_tope_concurrencia"
        assert "por_mesa" in tope["message"] and "cto" in tope["message"]
        assert "r2" not in pod._vivas and box[0].miembros("orca-limites:mesa:cto") == {"r1"}
        texto = caplog.text
        assert "espera turno" in texto and "mesa=cto" in texto and "429" in texto

    asyncio.run(run())


def test_un_tope_que_sube_en_el_panel_deja_pasar_a_quien_espera():
    async def run():
        box = _valkey()
        pod = _pod(box, {"orca_total": 1})
        assert await pod.adquirir(_req("cto"), "orca-atlantic", "acompletion", "r1") is None
        espera = asyncio.create_task(pod.adquirir(_req("pm"), "orca-atlantic", "acompletion", "r2"))
        await asyncio.sleep(0.2)
        pod.estado["topes"] = {"orca_total": 2}
        pod._despertar()  # cualquier aviso; la red haria lo mismo a la caducidad
        assert await asyncio.wait_for(espera, 2) is None

    asyncio.run(run())


# ── Liberacion, cancelacion y fugas ───────────────────────────────────────────


def test_soltar_es_idempotente_y_sin_hueco_no_hace_nada():
    async def run():
        box = _valkey()
        pod = _pod(box, {"por_mesa": 1})
        assert await pod.adquirir(_req("cto"), "orca-atlantic", "acompletion", "r1") is None
        pod.liberar("r1")
        pod.liberar("r1")  # exito + fallo + fin de stream pueden llegar los tres
        pod.liberar("no-es-de-orca")
        await _soltar_pendientes()
        assert box[0].miembros("orca-limites:mesa:cto") == set() and not pod._vivas

    asyncio.run(run())


def test_cancelar_mientras_espera_no_deja_hueco():
    async def run():
        box = _valkey()
        pod = _pod(box, {"por_mesa": 1})
        assert await pod.adquirir(_req("cto"), "orca-atlantic", "acompletion", "r1") is None
        espera = asyncio.create_task(pod.adquirir(_req("cto"), "orca-atlantic", "acompletion", "r2"))
        await asyncio.sleep(0.2)
        espera.cancel()
        with pytest.raises(asyncio.CancelledError):
            await espera
        await _soltar_pendientes()
        assert "r2" not in pod._vivas and box[0].miembros("orca-limites:mesa:cto") == {"r1"}

    asyncio.run(run())


def test_un_pod_muerto_no_retiene_huecos_caducan_solos():
    async def run():
        box = _valkey()
        topes = {"por_mesa": 1}
        a, b = _pod(box, topes), _pod(box, topes)
        assert await a.adquirir(_req("cto"), "orca-atlantic", "acompletion", "r1") is None
        a._vivas.clear()  # el pod muere: ni suelta ni renueva
        b.ESPERA_MAX_S = 0.2
        assert (await b.adquirir(_req("cto"), "orca-atlantic", "acompletion", "r2"))["tope"] == "por_mesa"
        box[0].offset_ms += (b.CONCESION_S + 1) * 1000  # pasa la concesion
        assert await b.adquirir(_req("cto"), "orca-atlantic", "acompletion", "r3") is None

    asyncio.run(run())


def test_la_renovacion_mantiene_la_concesion_viva_y_se_acota():
    async def run():
        box = _valkey()
        a = _pod(box, {"por_mesa": 1})
        a.CONCESION_S, a.RENOVAR_S = 1, 0.1
        assert await a.adquirir(_req("cto"), "orca-atlantic", "acompletion", "r1") is None
        await asyncio.sleep(1.5)  # mas que la concesion: solo sigue viva si se renueva
        assert box[0].miembros("orca-limites:mesa:cto") == {"r1"}
        # Una que nadie suelta deja de renovarse a los RETENCION_MAX_S y caduca sola.
        a.RETENCION_MAX_S = 0.5
        await asyncio.sleep(0.3)
        assert "r1" not in a._vivas
        await asyncio.sleep(1.2)
        assert box[0].miembros("orca-limites:mesa:cto") == set()

    asyncio.run(run())


# ── Fail-open ─────────────────────────────────────────────────────────────────


def test_un_fallo_suelto_de_valkey_no_cuela_a_las_que_esperan(caplog):
    """INFRA-1905: antes, un timeout dejaba pasar sin contar a todas las que esperaban turno."""
    async def run():
        box = _valkey()
        pod = _pod(box, {"orca_total": 1})
        pod.REINTENTO_S = 0.02
        assert await pod.adquirir(_req("worker"), "orca-atlantic", "acompletion", "r1") is None
        esperas = [asyncio.create_task(pod.adquirir(_req("worker"), "orca-atlantic", "acompletion", f"e{i}"))
                   for i in range(3)]
        await asyncio.sleep(0.1)
        box[0].down = True
        pod._despertar()  # las tres reintentan a la vez y Valkey no contesta
        await asyncio.sleep(0.2)
        assert not any(e.done() for e in esperas)
        box[0].down = False
        await asyncio.sleep(0.3)
        assert not any(e.done() for e in esperas), "sigue lleno: nadie pasa"
        for _ in esperas:  # al soltarse el hueco entran de una en una, contadas
            pod.liberar(next(iter(pod._vivas)))
            await asyncio.sleep(0.1)
            assert len(box[0].miembros("orca-limites:total")) == 1
        assert [await e for e in esperas] == [None] * 3
        assert "fail-open" not in caplog.text

    asyncio.run(run())


def test_un_intento_apuntado_sin_respuesta_no_deja_hueco_doble_ni_huerfano():
    async def run():
        box = _valkey()
        pod = _pod(box, {"orca_total": 1})
        pod.REINTENTO_S = 0.02
        box[0].sordas = 1
        assert await pod.adquirir(_req("worker"), "orca-atlantic", "acompletion", "r1") is None
        await _soltar_pendientes()
        assert "r1" in pod._vivas and box[0].miembros("orca-limites:total") == {"r1"}
        box[0].sordas = 2  # soltar tambien reintenta: el hueco no espera a caducar
        pod.liberar("r1")
        await _soltar_pendientes()
        assert box[0].miembros("orca-limites:total") == set()
        # Cancelada entre reintentos, con el intento ya apuntado en el servidor.
        pod.REINTENTO_S, box[0].sordas = 5, 1
        espera = asyncio.create_task(pod.adquirir(_req("worker"), "orca-atlantic", "acompletion", "r2"))
        await asyncio.sleep(0.05)
        assert box[0].miembros("orca-limites:total") == {"r2"}
        espera.cancel()
        with pytest.raises(asyncio.CancelledError):
            await espera
        await _soltar_pendientes()
        assert box[0].miembros("orca-limites:total") == set()

    asyncio.run(run())


def test_valkey_caida_de_verdad_o_ausente_pasa_sin_tope_con_aviso(caplog):
    async def run():
        box = _valkey()
        pod = _pod(box, {"por_mesa": 1, "orca_total": 1})
        pod.CAIDA_S, pod.REINTENTO_S = 0.1, 0.15  # aun con la pausa mas larga que el margen, termina
        box[0].down = True
        with caplog.at_level(logging.WARNING, logger="session_router"):
            t0 = time.monotonic()
            assert await asyncio.wait_for(
                pod.adquirir(_req("cto"), "orca-atlantic", "acompletion", "r0"), 5) is None
            assert time.monotonic() - t0 >= 0.1
            t0 = time.monotonic()  # ya se sabe caida: las siguientes no vuelven a esperar
            for i in range(1, 4):
                assert await pod.adquirir(_req("cto"), "orca-atlantic", "acompletion", f"r{i}") is None
            assert time.monotonic() - t0 < 0.1
        assert not pod._vivas
        assert "fail-open" in caplog.text
        valkey, box[0] = box[0], None  # sin cliente
        assert await pod.adquirir(_req("cto"), "orca-atlantic", "acompletion", "s") is None
        valkey.down, box[0] = False, valkey  # vuelve: vuelve a contar
        assert await pod.adquirir(_req("cto"), "orca-atlantic", "acompletion", "v") is None
        assert set(pod._vivas) == {"v"}

    asyncio.run(run())


# ── Cableado en el hook y en el Deployment ────────────────────────────────────


def _pre_call_src():
    tree = ast.parse(STRIP_SRC)
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.AsyncFunctionDef) and n.name == "async_pre_call_hook")
    return ast.get_source_segment(STRIP_SRC, fn)


def test_el_hook_importa_el_modulo_tolerando_falta():
    idx = STRIP_SRC.index("import orca_limits")
    window = STRIP_SRC[max(0, idx - 200):idx + 200]
    assert "try:" in window and "orca_limits = None" in window


def test_adquiere_con_el_modelo_final_y_antes_del_tracker():
    src = _pre_call_src()
    i_routing = src.index("session_router.apply_session_routing")
    i_tid = src.index('model_call_details["litellm_params"]["metadata"]["_tracking_id"] = tracking_id')
    i_orca = src.index("await orca_limits.adquirir(data, key_alias, call_type, tracking_id, local_abstract)")
    i_tracker = src.index("request_tracker.start(")
    assert i_tid < src.index("await orca_limits.adquirir_flash(") < i_routing
    assert i_routing < src.index("session_router.apply_priority(data)") < i_orca < i_tracker
    assert "if orca_limits is not None and not admitida:" in src
    assert "raise HTTPException(status_code=429, detail=_orca_tope)" in src


@pytest.mark.parametrize("hook,marca", [
    ("async_post_call_success_hook", "_orca_liberar(data)"),
    ("async_post_call_streaming_iterator_hook", "_orca_liberar(request_data)"),
    ("async_post_call_failure_hook", "_orca_liberar(request_data)"),
])
def test_suelta_en_exito_fin_de_stream_y_fallo(hook, marca):
    tree = ast.parse(STRIP_SRC)
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == hook)
    src = ast.get_source_segment(STRIP_SRC, fn)
    assert marca in src, f"{hook} ya no suelta el hueco de Orca"
    if hook == "async_post_call_streaming_iterator_hook":
        # En el finally: corre al acabar el stream y tambien si el cliente corta.
        finally_src = src[src.index("finally:"):]
        assert marca in finally_src


def test_no_suelta_en_hooks_por_intento():
    """Un fallo del primario con fallback (log_failure, deployment hooks) no es el fin de la peticion."""
    tree = ast.parse(STRIP_SRC)
    for hook in ("async_log_failure_event", "async_log_success_event",
                 "async_post_call_success_deployment_hook", "async_post_call_failure_deployment_hook"):
        fn = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == hook)
        assert "_orca_liberar" not in ast.get_source_segment(STRIP_SRC, fn), hook


def test_el_deployment_monta_el_modulo_y_la_lista_de_mesas():
    dep = named("Deployment", "litellm")
    c = next(c for c in dep["spec"]["template"]["spec"]["containers"] if c["name"] == "litellm")
    assert {"name": "config", "mountPath": "/app/orca_limits.py", "subPath": "orca_limits.py",
            "readOnly": True} in c["volumeMounts"]
    env = {e["name"]: e.get("value") for e in c["env"]}
    contratos = yaml.safe_load((MANIFEST.parents[1] / "CONTRACTS.yaml").read_text())["contracts"]
    bots = next(e for e in contratos if e["id"] == "dgx.litellm.virtual-key.orca-bots.v1")
    # Las mesas con key propia son exactamente los bots del contrato, y el Orca de pruebas (INFRA-1951) en las dos celdas.
    assert env["LITELLM_ORCA_MESA_KEYS"].split(",") == bots["value"].split(",") + ["orca-pods-test"]
    reserva = next(c for c in named("Deployment", "litellm-reserva")["spec"]["template"]["spec"]["containers"] if c["name"] == "litellm")
    assert {e["name"]: e.get("value") for e in reserva["env"]}["LITELLM_ORCA_MESA_KEYS"] == env["LITELLM_ORCA_MESA_KEYS"]
    mod = _pod([None], {}, env["LITELLM_ORCA_MESA_KEYS"])
    assert mod.mesa_de(_req(), "orca-pods-test") == "orca-pods-test"
    topes = {"por_mesa": 2, "orca_total": 16, "proveedores": {"alibaba": 1}}
    claves = {d[1] for d in mod._dimensiones(topes, "orca-pods-test", "alibaba-ds41f1214", "alibaba")}
    assert {"orca-limites:total", "orca-limites:mesa:orca-pods-test", "orca-limites:proveedor:alibaba"} <= claves
    cabecera = next(e for e in contratos if e["id"] == "dgx.orca.mesa-header.v1")
    assert cabecera["value"] == "x-orca-mesa" and cabecera["status"] == "active"
    assert 'MESA_HEADER = "x-orca-mesa"' in ORCA_SRC


def test_no_es_un_callback():
    settings = yaml.safe_load(config_data()["config.yaml"])
    assert not any("orca_limits" in str(c) for c in settings["litellm_settings"]["callbacks"])
    assert "CustomLogger" not in ORCA_SRC
