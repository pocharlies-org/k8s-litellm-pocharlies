"""INFRA-2074: alias `local-primero-*`. Residente si hay plaza, si no el `sonnet` de su familia; la conversación no se mueve."""
import asyncio
import types

from test_orca_limits_contract import _pod, _valkey

FAMILIAS = {f: {"sonnet": f"sonnet-{f}"} for f in ("claude", "chatgpt", "alibaba")}
ALIAS = "local-primero-chatgpt"


def _data(texto, sid="s1", turnos=()):
    return {"model": ALIAS, "litellm_trace_id": sid, "metadata": {},
            "messages": [{"role": "user", "content": texto}, *turnos]}


def _montaje(topes):
    box = _valkey()
    orca = _pod(box, topes)
    router = orca.session_router
    config = router._sanitize({"subagentes_familias": FAMILIAS, "orca_limites": topes})

    async def fake_config():
        return config

    async def sin_redis():
        return None  # los pines viven en la memoria del pod

    orca.session_router = types.SimpleNamespace(
        _redis=router._redis, _config=fake_config, _warn_throttled=router._warn_throttled, _schedule=router._schedule)
    orca.proveedor_de = lambda modelo: "local"  # en el proxy lo dice el llm_router
    router._config, router._redis = fake_config, sin_redis

    async def elegir(data, rid, listo=True):
        async def intentar():
            return await orca.adquirir({**data, "model": "residente"}, None, "anthropic_messages", rid,
                                       "local-flash", siempre=True, esperar=False)

        return await router.local_first(data, ALIAS, listo, intentar)

    elegir.config = config
    return elegir


def test_una_plaza_dos_conversaciones_y_cada_una_se_queda():
    async def run():
        elegir = _montaje({"proveedores": {"local": 1}})
        uno, dos = await asyncio.gather(elegir(_data("a"), "r1"), elegir(_data("b"), "r2"))
        assert sorted([uno, dos], key=str) == [None, "sonnet-chatgpt"]
        turnos = ({"role": "assistant", "content": "x"}, {"role": "user", "content": "sigue"})
        assert await elegir(_data("a", turnos=turnos), "r3") == uno
        assert await elegir(_data("b", turnos=turnos), "r4") == dos

    asyncio.run(run())


def test_el_subagente_con_el_id_del_padre_decide_solo_y_sin_residente_va_al_respaldo():
    async def run():
        elegir = _montaje({"proveedores": {"local": 1}})
        assert await elegir(_data("padre"), "r1") is None
        assert await elegir(_data("tarea del subagente"), "r2") == "sonnet-chatgpt"
        assert await elegir(_data("otra", sid="s2"), "r3", listo=False) == "sonnet-chatgpt"

    asyncio.run(run())


def test_una_conversacion_en_el_respaldo_no_vuelve_a_local_sin_tabla_del_panel():
    async def run():
        elegir = _montaje({"proveedores": {"local": 1}})
        assert await elegir(_data("a"), "r1", listo=False) == "sonnet-chatgpt"
        elegir.config["subagentes_familias"] = {}
        bloques = _data("a")
        bloques["messages"][0]["content"] = [{"type": "text", "text": "a", "cache_control": {"type": "ephemeral"}}]
        assert await elegir(bloques, "r2") == "sonnet-chatgpt"

    asyncio.run(run())
