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
        async def intentar(plazas):
            return await orca.adquirir({**data, "model": "residente"}, None, "anthropic_messages", rid,
                                       "local-flash", siempre=True, esperar=False, plazas=plazas)

        return await router.local_first(data, ALIAS, listo, intentar)

    elegir.config, elegir.router = config, router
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


def test_c8_solo_entra_la_conversacion_principal_nueva_de_una_mesa_en_sonnet():
    async def run():
        elegir = _montaje({})
        router = elegir.router
        panel = {"subagentes_familias": FAMILIAS, "agentes_modelos": {"modo": "local-primero-alibaba"}}
        elegir.config.update(router._sanitize(panel))

        def mesa(sid, turnos=(), **cabeceras):
            return {**_data("hola", sid=sid, turnos=turnos), "proxy_server_request": {"headers": cabeceras}}

        alias, clave = await router.local_first_mesa(mesa("m1"), "sonnet-claude")
        assert alias == "local-primero-alibaba"
        assert await router.local_first(mesa("m1"), alias, False, None, clave) == "sonnet-alibaba"
        for pedido, data in (
            ("opus", mesa("m2")),
            ("sonnet-claude", mesa("m3", **{"x-claude-code-agent-id": "a1"})),
            ("sonnet-claude", mesa("m4", turnos=({"role": "assistant", "content": "x"},))),
        ):
            assert await router.local_first_mesa(data, pedido) is None
        elegir.config["modos_local_primero"] = {}
        assert await router.local_first_mesa(mesa("m5"), "sonnet-claude") is None
        assert await router.local_first_mesa(mesa("m1"), "sonnet-claude") is not None  # la empezada no se mueve
        elegir.config.update(router._sanitize(panel))
        assert await router.local_first_mesa(mesa("m5"), "sonnet-claude") is None  # ni la que empezó sin el modo

    asyncio.run(run())


def test_umbral_del_panel_por_debajo_en_el_umbral_y_encima():
    async def run():
        elegir = _montaje({"proveedores": {"local": 20}})
        assert elegir.router._sanitize({})["local_primero_plazas"] == 20
        for malo in (0, 65, "2", True, None):
            assert elegir.router._sanitize({"local_primero_plazas": malo})["local_primero_plazas"] == 20
        elegir.config["local_primero_plazas"] = 2
        assert await elegir(_data("a"), "r1") is None
        assert await elegir(_data("b"), "r2") is None
        # wait_for: llena, salta al respaldo sin esperar turno
        assert await asyncio.wait_for(elegir(_data("c"), "r3"), 1) == "sonnet-chatgpt"
        assert await asyncio.wait_for(elegir(_data("d"), "r4"), 1) == "sonnet-chatgpt"
        elegir.config["local_primero_plazas"] = 3
        assert await elegir(_data("e"), "r5") is None

    asyncio.run(run())


def test_el_umbral_no_sube_el_tope_global_de_locales():
    async def run():
        elegir = _montaje({"proveedores": {"local": 1}})
        assert await elegir(_data("a"), "r1") is None
        assert await elegir(_data("b"), "r2") == "sonnet-chatgpt"

    asyncio.run(run())


def test_el_rescate_quita_el_sello_y_manda_a_claude_la_peticion_sin_ajustes_del_local():
    async def run():
        elegir = _montaje({})
        router = elegir.router
        elegir.config["claude_accounts"] = {"orca": [{"id": "1"}]}
        data = {**_data("a"), "temperature": 1, "metadata": {"user_api_key_alias": "orca"}}
        rescate = await router.local_first_rescate(data)
        data.update(disable_fallbacks=True, temperature=0.6, extra_body={"priority": 1})
        data["messages"].append({"role": "system", "content": "ajuste del local"})
        router.local_first_abrir(data, rescate)
        [salto] = data["fallbacks"]
        assert "disable_fallbacks" not in data
        assert (salto["model"], salto["temperature"], salto["extra_body"]) == ("sonnet-claude", 1, None)
        assert salto["messages"] == [{"role": "user", "content": "a"}]
        elegir.config["claude_accounts"] = {}
        assert await router.local_first_rescate(data) is None

    asyncio.run(run())


def test_la_mesa_en_modo_chatgpt_sigue_sin_rescate_y_el_rescate_respeta_el_claude_gate():
    async def run():
        elegir = _montaje({})
        router = elegir.router
        elegir.config.update(router._sanitize(
            {"subagentes_familias": FAMILIAS, "agentes_modelos": {"modo": "local-primero-chatgpt"}}))
        data = {**_data("hola", sid="m1"), "proxy_server_request": {"headers": {}}}
        alias, clave = await router.local_first_mesa(data, "sonnet-claude")
        assert await router.local_first(data, alias, True, lambda plazas: asyncio.sleep(0), clave) is None
        assert (await router.local_first_mesa(data, "sonnet-claude"))[0] == "local-primero-chatgpt"

        elegir.config["subagentes_familias"] = {"claude": "claude-sonnet"}
        elegir.config["claude_accounts"] = {"orca": [{"id": "1"}]}
        elegir.config["company"] = {"claude_gate": {"mode": "block", "allow": [], "target": "", "max_tokens": 0}}
        compania = {**_data("a"), "metadata": {"user_api_key_alias": "orca"},
                    "headers": {"x-claude-class": router.COMPANY_CLASS}}
        assert await router.local_first_rescate(compania) is None
        assert await router.local_first_rescate({**compania, "headers": {}}) is not None

    asyncio.run(run())
