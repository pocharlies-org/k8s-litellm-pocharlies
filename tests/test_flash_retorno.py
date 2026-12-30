"""INFRA-2386. Dos pods y un solo hueco; sin I/O ni llamadas de inferencia."""
import asyncio
import copy
import sys
import time
from contextvars import ContextVar
from types import SimpleNamespace

import pytest

from test_orca_limits_contract import STRIP_SRC, _pod, _req, _soltar_pendientes, _valkey

LOCAL = "deepseek-v41-flash"
CLAUDE = "claude-sonnet-5-6"
ALI = "alibaba-ds41f1214"


def _replica(box, **topes):
    p = _pod(box, {"proveedores": {"local": 16, "claude": 1, "alibaba": 1}, **topes})
    p.proveedor_de = {LOCAL: "local", CLAUDE: "claude", ALI: "alibaba"}.get
    p.modelo_final_de = lambda m: "servido-" + m
    m = p.session_router
    m.use_valve_profile({"effective_mode": "llm-ds"})
    m._ensure_sidecar_poller = m._ensure_vllm_poller = lambda: None
    m._vllm_up[m.VLLM_METRICS_URLS[0]] = time.monotonic()
    m._note_vllm_sample(0, 15)
    m._kv_capacity.update(tokens=1000000, read_at=time.monotonic())
    m._kv_sessions.update(total=100000, read_at=time.monotonic())
    config = m._config

    async def actual():
        return dict(await config(), session_plans={}, local_slots=16, default_plan="local")
    m._config = actual
    p.ready = True
    p.rows = {}
    return p


async def _admitir(p, rid, modelo=ALI, solo=False, plazo=2, alias="orca-atlantic", mesa="it", pin=None):
    async def listo(model):
        assert model == LOCAL
        return p.ready
    info = dict(model=LOCAL, sid="sid", est=150000, alias=alias, solo_local=solo, **{"class": ""})
    if pin is not None:
        info["flash_pin"] = pin
    return await p.adquirir_flash(_req(mesa, modelo), alias, rid, info,
                                   SimpleNamespace(snapshot=p.rows.copy), listo,
                                   asyncio.get_running_loop().time() + plazo)


def _leer_pin(pines):
    async def leer(clave):
        return pines.get(clave)
    return leer


@pytest.mark.parametrize("respaldo", [CLAUDE, ALI])
@pytest.mark.parametrize("gana_local", [False, True])
def test_espera_mismo_turno_resuelve_una_vez(respaldo, gana_local):
    async def run():
        box = _valkey()
        a, b = _replica(box), _replica(box)
        assert await a.adquirir(_req("cto", respaldo), "orca-atlantic", "acompletion", "otro") is None
        b.session_router._note_vllm_sample(1, 15)
        espera = asyncio.create_task(_admitir(b, "yo", respaldo))
        await asyncio.wait_for(b._listo().wait(), 1)
        assert not espera.done() and not b._vivas
        if gana_local:
            b.session_router._note_vllm_sample(0, 15)
        else:
            a.liberar("otro")
        assert await asyncio.wait_for(espera, 1) is gana_local
        modelo = LOCAL if gana_local else respaldo
        claves = b._vivas["yo"]["claves"]
        assert (b.PLAZAS_FLASH in claves) == gana_local
        assert f"orca-limites:final:servido-{modelo}" in claves
        assert "orca-limites:final:local-flash" in claves
        assert [k for k in claves if ":proveedor:" in k] == ["orca-limites:proveedor:" + b.proveedor_de(modelo)]
        b.liberar("yo")
        a.liberar("otro")
        await _soltar_pendientes()
        assert not any(box[0].z.values()) and not b.session_router.esperas_flash
    asyncio.run(run())


def test_cancelar_fallback_suelta_la_espera_sin_ir_al_respaldo_cancelado():
    """DGX-2678: Cancelar fallback borra el pin y despierta la espera; una petición que
    ya esperaba plaza en el respaldo no se envía a ese destino al liberarse."""
    async def run():
        box = _valkey()
        a, b = _replica(box), _replica(box)
        assert await a.adquirir(_req("cto", CLAUDE), "orca-atlantic", "acompletion", "ajeno") is None
        b.session_router._note_vllm_sample(1, 15)
        pines = {"clave-pin": CLAUDE}
        b.session_router._flash_pin = _leer_pin(pines)
        espera = asyncio.create_task(_admitir(b, "yo", CLAUDE, pin=("clave-pin", CLAUDE)))
        await asyncio.wait_for(b._listo().wait(), 1)
        assert not espera.done()
        pines.pop("clave-pin")  # el panel borra el pin en Valkey
        b._despertar()          # y el PUBLISH de orca-limites:libre despierta las esperas
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(espera, 1)
        assert "yo" not in b._vivas
        assert not any("yo" in z for z in box[0].z.values())  # no se reservó el respaldo
        a.liberar("ajeno")
        await _soltar_pendientes()
        assert not any(box[0].z.values()) and not b.session_router.esperas_flash
    asyncio.run(run())


def test_cancelar_fallback_con_plaza_local_sirve_la_misma_peticion():
    """Si al cancelar hay plaza local, la petición que esperaba no se pierde: se sirve en el residente."""
    async def run():
        box = _valkey()
        a, b = _replica(box), _replica(box)
        assert await a.adquirir(_req("cto", CLAUDE), "orca-atlantic", "acompletion", "ajeno") is None
        b.session_router._note_vllm_sample(1, 15)
        pines = {"clave-pin": CLAUDE}
        b.session_router._flash_pin = _leer_pin(pines)
        espera = asyncio.create_task(_admitir(b, "yo", CLAUDE, pin=("clave-pin", CLAUDE)))
        await asyncio.wait_for(b._listo().wait(), 1)
        pines.pop("clave-pin")
        b.session_router._note_vllm_sample(0, 15)  # se abre una plaza local: también despierta
        assert await asyncio.wait_for(espera, 1) is True
        claves = b._vivas["yo"]["claves"]
        assert b.PLAZAS_FLASH in claves and "orca-limites:proveedor:local" in claves
        b.liberar("yo")
        a.liberar("ajeno")
        await _soltar_pendientes()
        assert not any(box[0].z.values()) and not b.session_router.esperas_flash
    asyncio.run(run())


def test_pin_vigente_sigue_admitiendo_al_respaldo():
    """Sin cancelar, el pin sigue valiendo: cuando se libera el respaldo, entra allí como siempre."""
    async def run():
        box = _valkey()
        a, b = _replica(box), _replica(box)
        assert await a.adquirir(_req("cto", CLAUDE), "orca-atlantic", "acompletion", "ajeno") is None
        b.session_router._note_vllm_sample(1, 15)
        pines = {"clave-pin": CLAUDE}
        b.session_router._flash_pin = _leer_pin(pines)
        espera = asyncio.create_task(_admitir(b, "yo", CLAUDE, pin=("clave-pin", CLAUDE)))
        await asyncio.wait_for(b._listo().wait(), 1)
        assert not espera.done()
        a.liberar("ajeno")
        assert await asyncio.wait_for(espera, 1) is False
        assert "orca-limites:proveedor:claude" in b._vivas["yo"]["claves"]
        b.liberar("yo")
        await _soltar_pendientes()
        assert not any(box[0].z.values()) and not b.session_router.esperas_flash
    asyncio.run(run())


def test_un_hueco_dos_replicas_no_duplica_ni_cuenta_dos_veces():
    async def run():
        box = _valkey()
        a, b = _replica(box), _replica(box)
        for p in (a, b):
            p.rows = {str(i): {"model": LOCAL} for i in range(15)}
        dos = {asyncio.create_task(_admitir(p, rid, solo=True)): (p, rid) for p, rid in ((a, "a"), (b, "b"))}
        entra, cola = await asyncio.wait(dos, timeout=1, return_when=asyncio.FIRST_COMPLETED)
        assert len(entra) == len(cola) == 1
        dentro, pendiente = entra.pop(), cola.pop()
        primero, rid1 = dos[dentro]
        segundo, rid2 = dos[pendiente]
        assert dentro.result() is True
        await asyncio.wait_for(segundo._listo().wait(), 1)
        assert box[0].miembros(a.PLAZAS_FLASH) == {rid1} and not pendiente.done()
        primero.liberar(rid1)  # solo pub/sub, sin otra lectura de métricas
        assert await asyncio.wait_for(pendiente, 1)
        primero.rows.pop("0")
        primero.rows[rid2] = {"model": LOCAL}
        assert await _admitir(primero, "c", solo=True, alias="externa", mesa=None)
        assert primero._vivas["c"]["claves"] == [a.PLAZAS_FLASH]
        primero.liberar("c")
        segundo.liberar(rid2)
        await _soltar_pendientes()
        assert not any(box[0].z.values())
    asyncio.run(run())


@pytest.mark.parametrize("bloqueo", ["kv", "cola", "running", "obsoleta", "perfil", "tope", "tracker", "bot"])
def test_sin_hueco_real_no_hay_retorno_y_vence_el_plazo(bloqueo):
    async def run():
        box = _valkey()
        p = _replica(box, proveedores={"local": 1})
        m = p.session_router
        if bloqueo == "tope":
            await p.adquirir(_req("cto", LOCAL), "orca-atlantic", "acompletion", "ajeno")
        elif bloqueo == "perfil":
            p.ready = False
        elif bloqueo == "kv":
            m._kv_sessions["total"] = 840000
        elif bloqueo == "bot":
            m._kv_sessions["total"] = 700000
            m.DEFAULT_BOT_BUDGET_PCT = 70
        elif bloqueo == "obsoleta":
            m._note_vllm_sample(0, 0, now=time.monotonic() - 10)
        elif bloqueo == "tracker":
            p.rows = {str(i): {"model": LOCAL} for i in range(16)}
        else:
            m._note_vllm_sample(int(bloqueo == "cola"), 16 if bloqueo == "running" else 0)
        with pytest.raises(TimeoutError):
            await _admitir(p, "yo", solo=True, plazo=0.03, alias="hermes-batch" if bloqueo == "bot" else "it")
        assert not m.esperas_flash and "yo" not in p._vivas and not box[0].miembros(p.PLAZAS_FLASH)
        p.liberar("ajeno")
        await _soltar_pendientes()
    asyncio.run(run())


def test_cancelacion_despues_de_eval_sin_respuesta_limpia_todo():
    async def run():
        box = _valkey()
        p = _replica(box)
        box[0].sordas = 1
        t = asyncio.create_task(_admitir(p, "perdida"))
        await _soltar_pendientes()
        assert box[0].miembros(p.PLAZAS_FLASH) == {"perdida"}
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        await _soltar_pendientes()
        assert not p._vivas and not any(box[0].z.values()) and not p.session_router.esperas_flash
    asyncio.run(run())


@pytest.mark.parametrize("caso", ["messages", "chat", "ya_enviado", "contenido", "directo", "otro_modelo"])
def test_solo_recupera_429_tipado_previo_al_envio(monkeypatch, caso):
    class SinDestinos(ValueError):
        model = ALI if caso == "otro_modelo" else CLAUDE
        status_code = 429

    async def read_request_body(request):
        return request.body.copy()
    monkeypatch.setitem(sys.modules, "litellm.proxy.common_utils.http_parsing_utils", SimpleNamespace(
        read_request_body=read_request_body, safe_set_request_parsed_body=lambda r, b: setattr(r, "body", b)))
    monkeypatch.setitem(sys.modules, "litellm.types.router", SimpleNamespace(
        RouterRateLimitError=SinDestinos, RouterRateLimitErrorBasic=SinDestinos))
    ns = dict(ContextVar=ContextVar, copy=copy, orca_limits=SimpleNamespace(liberar=lambda rid: None),
              request_tracker=SimpleNamespace(end=lambda rid: None), session_router=object(),
              _tracking_id_from_payload=lambda data: data["id"])
    exec(STRIP_SRC[STRIP_SRC.index("_turno_flash = ContextVar"):STRIP_SRC.index("class StripUnsupportedParams")], ns)
    turno = ns["_turno_flash"]
    req = SimpleNamespace(body={"model": CLAUDE if caso == "directo" else "local-flash", "messages": [{"x": 1}]})
    llamadas = []

    async def original(request):
        llamadas.append(1)
        ctx = turno.get()
        if ctx is not None and ctx.get("solo_local"):
            assert ctx["limite"] == 123 and request.body["messages"] == [{"x": 1}]
            return 200
        if ctx is not None:
            ctx.update(limite=123, id="a", respaldo=CLAUDE, enviado=caso == "ya_enviado")
        request.body["messages"][0].clear()
        exc = ValueError("DataInspectionFailed") if caso == "contenido" else SinDestinos()
        ns["_flash_fallo"](exc, {"id": "a"})
        if caso == "messages":
            return SimpleNamespace(status_code=429)
        raise exc

    llamada = ns["_flash_endpoint"](original, request=req)
    if caso in ("chat", "messages"):
        assert asyncio.run(llamada) == 200 and len(llamadas) == 2
    else:
        with pytest.raises(ValueError):
            asyncio.run(llamada)
        assert len(llamadas) == 1
    assert turno.get() is None
