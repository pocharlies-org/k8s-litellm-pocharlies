"""Integracion SC-7587: topes de concurrencia de Orca contra una Valkey REAL.

Lo que los unitarios no pueden medir con su Valkey de pega: los tres Lua de orca_limits.py
(atomicidad de verdad con peticiones a la vez en dos replicas), el aviso por pub/sub entre
replicas, la caducidad de las concesiones de un pod muerto y su renovacion.

Corre DENTRO de la imagen pineada del proxy (su redis-py) con session_router.py y
orca_limits.py tal como van en el ConfigMap. Dos replicas = dos instancias de los modulos en
el mismo proceso, cada una con su cliente de Valkey, sus concesiones y su suscriptor. Lo lanza
tests/integration/run_alibaba_account_affinity.sh con SESSION_ROUTER_REDIS_URL apuntando a la
Valkey del harness. La config de routing se fija aqui: el test no habla con el panel.
"""
import asyncio
import os
import sys
import time
import types

import yaml

REPO = os.environ.get("REPO", "/repo")
OPUS = "claude-opus-5-5"


def _cm():
    docs = [d for d in yaml.safe_load_all(open(f"{REPO}/k8s/manifest.yaml")) if d]
    return next(d for d in docs
                if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "litellm-config")["data"]


CM = _cm()


def _pod(nombre, topes, cliente=None):
    router = types.ModuleType(f"session_router_{nombre}")
    exec(compile(CM["session_router.py"], "session_router.py", "exec"), router.__dict__)  # noqa: S102
    estado = {"topes": topes}

    async def config():
        return {"orca_limites": router._sanitize_orca_limites(estado["topes"])}

    router._config = config
    if cliente is not None:
        async def redis():
            return cliente
        router._redis = redis
    sys.modules["session_router"] = router
    mod = types.ModuleType(f"orca_limits_{nombre}")
    exec(compile(CM["orca_limits.py"], "orca_limits.py", "exec"), mod.__dict__)  # noqa: S102
    mod.estado, mod.router = estado, router
    return mod


def _req(mesa=None, model="deepseek-v41-flash"):
    data = {"model": model, "litellm_metadata": {"headers": {}}}
    if mesa:
        data["litellm_metadata"]["headers"]["x-orca-mesa"] = mesa
    return data


async def _claves(pod):
    client = await pod.router._redis()
    return sorted(await client.keys(pod.PREFIJO + "*"))


async def _limpiar(*pods):
    for pod in pods:
        for t in (pod._suscriptor[0], pod._renovador[0]):
            if t is not None:
                t.cancel()
        pod._vivas.clear()
    client = await pods[0].router._redis()
    claves = await client.keys(pods[0].PREFIJO + "*")
    if claves:
        await client.delete(*claves)


async def sin_orca_no_escribe(nuevo):
    a = _pod("a0", {"por_mesa": 1, "orca_total": 1}, nuevo())
    for i in range(5):
        assert await a.adquirir(_req(), "claude-atlantic", "anthropic_messages", f"d{i}") is None
    assert await _claves(a) == [], await _claves(a)
    await _limpiar(a)


async def despierta_entre_replicas(nuevo):
    topes = {"por_mesa": 1}
    a, b = _pod("a1", topes, nuevo()), _pod("b1", topes, nuevo())
    assert await a.adquirir(_req("cto"), "orca-atlantic", "acompletion", "r1") is None
    espera = asyncio.create_task(b.adquirir(_req("cto"), "orca-atlantic", "acompletion", "r2"))
    await asyncio.sleep(0.5)
    assert not espera.done(), "con el tope lleno la peticion espera turno"
    t0 = time.monotonic()
    a.liberar("r1")
    assert await asyncio.wait_for(espera, 5) is None
    lat = time.monotonic() - t0
    assert lat < 1.5, f"tardo {lat:.2f} s: no desperto por el aviso sino por la red"
    client = await a.router._redis()
    assert await client.zrange(a.PREFIJO + "mesa:cto", 0, -1) == ["r2"]
    print(f"ok despierta_entre_replicas ({lat * 1000:.0f} ms)")
    await _limpiar(a, b)


async def atomico_a_la_vez(nuevo):
    topes = {"orca_total": 3}
    a, b = _pod("a2", topes, nuevo()), _pod("b2", topes, nuevo())
    for pod in (a, b):
        pod.ESPERA_MAX_S = 0.5
    res = await asyncio.gather(*[
        (a if i % 2 else b).adquirir(_req(f"m{i}"), "orca-atlantic", "acompletion", f"c{i}")
        for i in range(24)])
    dentro = [i for i, r in enumerate(res) if r is None]
    assert len(dentro) == 3, f"entraron {len(dentro)} con orca_total=3"
    assert all(r["tope"] == "orca_total" for r in res if r is not None)
    client = await a.router._redis()
    assert await client.zcard(a.PREFIJO + "total") == 3
    print("ok atomico_a_la_vez (24 a la vez, entran 3)")
    await _limpiar(a, b)


async def retorno_flash(nuevo):
    a, b = _pod("ra", {}, nuevo()), _pod("rb", {}, nuevo())
    modelo = "deepseek-v41-flash"
    info = {"model": modelo, "sid": "sesion", "est": 50000, "class": "", "alias": "it", "solo_local": True}

    async def listo(m):
        return m == modelo

    async def config():
        return {"session_plans": {}, "default_plan": "local", "local_slots": 16}

    tareas = []
    for i, pod in enumerate((a, b)):
        m = pod.router
        m._config = config
        m.use_valve_profile({"effective_mode": "llm-ds"})
        m._ensure_vllm_poller = m._ensure_sidecar_poller = lambda: None
        m._vllm_up[m.VLLM_METRICS_URLS[0]] = time.monotonic()
        m._note_vllm_sample(0, 15)
        await pod._asegurar_suscriptor()
        tareas.append(asyncio.create_task(pod.adquirir_flash(
            _req(), "it", str(i), info, None, listo, asyncio.get_running_loop().time() + 5)))
    hechas, pendientes = await asyncio.wait(tareas, return_when=asyncio.FIRST_COMPLETED)
    assert len(hechas) == len(pendientes) == 1 and hechas.pop().result() is True
    i = tareas.index(pendientes.pop())
    client = await a.router._redis()
    assert await client.zrange(a.PLAZAS_FLASH, 0, -1) == [str(1 - i)]
    (a, b)[1 - i].liberar(str(1 - i))
    assert await asyncio.wait_for(tareas[i], 2) is True
    assert await client.zrange(a.PLAZAS_FLASH, 0, -1) == [str(i)]
    # La reserva que ya está en la foto no vuelve a restar una plaza.
    assert await a._intentar("tercera", [("plaza_local", a.PLAZAS_FLASH, 1)], {str(i)}) is None
    assert await client.zcard(a.PLAZAS_FLASH) == 2
    await _limpiar(a, b)
    print("ok retorno_flash: un único ganador, aviso entre pods y deduplicación")


async def modelo_final(nuevo):
    topes = {"modelos_pago": {OPUS: 1}}
    a, b = _pod("a3", topes, nuevo()), _pod("b3", topes, nuevo())
    b.ESPERA_MAX_S = 0.3
    assert await a.adquirir(_req("pm", OPUS), "orca-atlantic", "anthropic_messages", "o1") is None
    tope = await b.adquirir(_req("ux", OPUS), "orca-atlantic", "anthropic_messages", "o2")
    assert tope["tope"] == f"modelos_pago[{OPUS}]", tope
    assert await b.adquirir(_req("ux", "alibaba-q38-flash"), "orca-atlantic", "acompletion", "o3") is None
    print("ok modelo_final")
    await _limpiar(a, b)


async def pod_muerto_caduca(nuevo):
    topes = {"por_mesa": 1}
    a, b = _pod("a4", topes, nuevo()), _pod("b4", topes, nuevo())
    a.CONCESION_S = 1
    assert await a.adquirir(_req("ops"), "orca-atlantic", "acompletion", "l1") is None
    a._renovador[0].cancel()
    a._vivas.clear()  # el pod muere: ni suelta ni renueva
    b.ESPERA_MAX_S = 5
    t0 = time.monotonic()
    assert await b.adquirir(_req("ops"), "orca-atlantic", "acompletion", "l2") is None
    lat = time.monotonic() - t0
    assert 0.5 < lat < 2.5, f"entro a los {lat:.2f} s (la concesion era de 1 s)"
    print(f"ok pod_muerto_caduca ({lat:.1f} s)")
    await _limpiar(a, b)


async def renovacion(nuevo):
    a = _pod("a5", {"por_mesa": 1}, nuevo())
    a.CONCESION_S, a.RENOVAR_S = 1, 0.3
    assert await a.adquirir(_req("it"), "orca-atlantic", "acompletion", "k1") is None
    await asyncio.sleep(2.5)
    client = await a.router._redis()
    assert await client.zscore(a.PREFIJO + "mesa:it", "k1") is not None, "la renovacion no la mantuvo"
    a.liberar("k1")
    await asyncio.sleep(0.3)
    assert await _claves(a) == [], await _claves(a)  # soltar vacia y borra las claves
    print("ok renovacion")
    await _limpiar(a)


async def valkey_inalcanzable_pasa(nuevo):
    a = _pod("a6", {"por_mesa": 1})
    a.router.REDIS_URL = "redis://127.0.0.1:1/0"
    a.CAIDA_S = 0.2
    t0 = time.monotonic()
    for i in range(3):
        assert await a.adquirir(_req("cto"), "orca-atlantic", "acompletion", f"f{i}") is None
    assert not a._vivas and time.monotonic() - t0 < 3 * (a.OP_TIMEOUT_S + 0.5)
    print("ok valkey_inalcanzable_pasa (fail-open)")


async def main(nuevo=None):
    nuevo = nuevo or (lambda: None)  # None = el cliente real de session_router._redis()
    for escenario in (sin_orca_no_escribe, despierta_entre_replicas, atomico_a_la_vez, modelo_final,
                      retorno_flash, pod_muerto_caduca, renovacion, valkey_inalcanzable_pasa):
        await escenario(nuevo)
    print("orca_limits contra Valkey real: OK")


if __name__ == "__main__":
    asyncio.run(main())
