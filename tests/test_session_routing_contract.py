"""Contract de INFRA-208: sticky routing por sesión + rechazo instantáneo.

Codifica los 10 mandatos del veredicto del arquitecto (nota-tech-lead-diseno-
sticky-routing.md en la épica):

  1. Valkey SOLO para el mapa sticky: prohibido INCR/DECR/ZSET; el contador en
     vuelo sale del ActiveRequestTracker + el sidecar (:4001), y el sidecar
     publica counts_by_model como clave aditiva.
  2. session_router.py NO es un segundo callback: lo importa
     litellm_strip_params.py y lo llama desde su async_pre_call_hook, tras la
     red final de visión y antes de _apply_family_sampling.
  3. Todo rewrite residente->alibaba marca _session_routing_rerouted y la
     admisión compute-mode lo respeta (not session_rerouted).
  4. Guardas antes de reescribir: disable_fallbacks y nombres uncensored.
  5. Cooldown por API pública del Router; fallo de la consulta => degradar.
  6. Precedencia: sellado > admisión > plan explícito > sticky > default con
     instant_reject; el plan explícito NUNCA se rechaza; sticky solo se escribe
     para sesiones de plan default.
  7. El comentario de router_settings sobre la afinidad queda actualizado.
  9. La config del panel se cachea con TTL + refresco en background (SWR) + último-bueno.
 10. Este fichero: AST + forma del manifiesto + comportamiento.

Fail-open: timeouts del camino de petición <= 100 ms y redis.asyncio.
"""
import ast
import asyncio
import json
import sys
import time
import types
from pathlib import Path

import pytest
import yaml

MANIFEST = Path(__file__).resolve().parents[1] / "k8s" / "manifest.yaml"
_DOCS = [d for d in yaml.safe_load_all(MANIFEST.read_text()) if d]


def _router_default(nombre):
    """Literal por defecto de la constante `nombre` del hook (session_router.py del
    ConfigMap): `X = os.environ.get("ENV", "<default>")` o `X = frozenset({...})`.
    El residente rota: el test lo lee del manifiesto en runtime, no lo nombra."""
    src = next(
        d for d in _DOCS
        if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "litellm-config"
    )["data"]["session_router.py"]
    for node in ast.parse(src).body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == nombre for t in node.targets):
            return ast.literal_eval(node.value.args[-1])
    raise AssertionError(f"session_router.py ya no define {nombre}")


RESIDENT = _router_default("RESIDENT_MODEL")
OVERFLOW = _router_default("OVERFLOW_MODEL")
UNCENSORED_ALIASES = sorted(_router_default("UNCENSORED_ALIASES"))
SID = "33283bc9-8ac3-4445-990c-c1c86d8add8c"

REDIS_COUNTER_ATTRS = {
    "incr", "decr", "incrby", "incrbyfloat", "decrby",
    "zadd", "zrem", "zcard", "zcount", "zrange", "zrangebyscore",
    "zremrangebyscore", "zincrby", "zscore",
}


@pytest.fixture(scope="module")
def docs():
    return _DOCS


@pytest.fixture(scope="module")
def configmap(docs):
    return next(
        d for d in docs
        if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "litellm-config"
    )


@pytest.fixture(scope="module")
def router_src(configmap):
    return configmap["data"]["session_router.py"]


@pytest.fixture(scope="module")
def strip_src(configmap):
    return configmap["data"]["litellm_strip_params.py"]


@pytest.fixture(scope="module")
def sidecar_src(configmap):
    return configmap["data"]["active_requests_api.py"]


@pytest.fixture(scope="module")
def router_mod(router_src):
    """Ejecuta el módulo con httpx stubbeado (el entorno de tests no necesita
    la dependencia real; las pruebas de comportamiento stubbean las E/S)."""
    saved = sys.modules.get("httpx")
    sys.modules["httpx"] = types.ModuleType("httpx")
    try:
        module = types.ModuleType("session_router_under_test")
        exec(compile(router_src, "session_router.py", "exec"), module.__dict__)
    finally:
        if saved is not None:
            sys.modules["httpx"] = saved
        else:
            sys.modules.pop("httpx", None)
    return module


def test_constantes_derivadas_coinciden_con_el_modulo(router_mod):
    """RESIDENT/OVERFLOW/UNCENSORED_ALIASES salen del default del hook (ast, al
    importar). Si el módulo ejecutado diverge (p. ej. una env fijada), este test
    lo dice antes que decenas de aserciones rotas."""
    assert (router_mod.RESIDENT_MODEL, router_mod.OVERFLOW_MODEL) == (RESIDENT, OVERFLOW)
    assert router_mod.UNCENSORED_ALIASES == frozenset(UNCENSORED_ALIASES)


# ── Mandato 1: Valkey solo mapa sticky; contador = tracker + sidecar ─────────


def test_session_router_no_tiene_contador_redis(router_src):
    tree = ast.parse(router_src)
    usados = {
        node.attr for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr.lower() in REDIS_COUNTER_ATTRS
    }
    assert not usados, f"contador Redis prohibido en el hook: {usados}"
    upper = router_src.upper()
    for palabra in ("ZADD", "ZREM", "INCRBY", "DECRBY", "ZSET"):
        # Los comentarios pueden citar la prohibición; el CÓDIGO no puede usarla.
        lineas_codigo = [
            l for l in router_src.splitlines()
            if palabra in l.upper() and not l.lstrip().startswith("#")
        ]
        assert not lineas_codigo, f"{palabra} en código: {lineas_codigo}"
    assert "INCR" not in upper.replace("INCR/DECR", "")


def test_session_router_usa_tracker_y_sidecar(router_src):
    assert "tracker.snapshot()" in router_src
    assert "request_id" in router_src  # dedupe local vs sidecar
    assert "/internal/active-requests" in router_src


def test_sidecar_publica_counts_by_model(sidecar_src):
    assert "def _counts_by_model" in sidecar_src
    # agregado, endpoint /local y camino degradado
    assert sidecar_src.count('"counts_by_model": _counts_by_model(') == 3


# ── Mandato 2: módulo importado por strip_params, NO callback ────────────────


def test_no_registrado_como_callback(configmap):
    settings = yaml.safe_load(configmap["data"]["config.yaml"])
    callbacks = settings["litellm_settings"]["callbacks"]
    assert not any("session_router" in str(c) for c in callbacks)
    assert "litellm_strip_params.proxy_handler_instance" in callbacks


def test_session_router_no_es_custom_logger(router_src):
    assert "CustomLogger" not in router_src
    assert "proxy_handler_instance" not in router_src


def test_strip_params_importa_session_router_tolerando_falta(strip_src):
    idx = strip_src.index("import session_router")
    window = strip_src[max(0, idx - 200):idx + 300]
    assert "try:" in window and "session_router = None" in window


def test_llamada_entre_vision_final_y_family_sampling(strip_src):
    # call sites (no los def): la llamada de visión lleva data.get, la de
    # sampling va indentada a 12 espacios dentro del hook.
    i_vision = strip_src.index('if _omit_images_for_blind_backends(data, data.get("model", "")):')
    i_call = strip_src.index("session_router.apply_session_routing")
    i_family = strip_src.index("\n        _apply_family_sampling(data, thinking_alias)")
    assert i_vision < i_call < i_family


# ── Mandato 3: marcador de reroute respetado por la admisión ─────────────────


def test_rewrite_marca_session_routing_rerouted(router_src):
    assert '_session_routing_rerouted' in router_src


def test_admision_respeta_el_marcador(strip_src):
    assert (
        "if not vision_diverted and not session_rerouted "
        "and _is_local_vllm_request(model, proxy_model, api_base):" in strip_src
    )
    # la única llamada a la admisión queda bajo ese guard
    assert strip_src.count("await _enforce_compute_mode_admission(") == 1


# ── Mandato 4: guardas disable_fallbacks y uncensored ────────────────────────


def test_guardas_antes_de_reescribir(router_src):
    tree = ast.parse(router_src)
    apply_fn = next(
        n for n in ast.walk(tree)
        if isinstance(n, (ast.AsyncFunctionDef, ast.FunctionDef)) and n.name == "_apply"
    )
    fuente = ast.get_source_segment(router_src, apply_fn)
    i_sellado = fuente.index('data.get("disable_fallbacks") is True')
    i_uncensored = fuente.index("_is_uncensored(requested_model)")
    i_rewrite = fuente.index("_rewrite(")
    assert i_sellado < i_rewrite and i_uncensored < i_rewrite
    assert '"-uncensored"' in router_src or "UNCENSORED_SUFFIX" in router_src


# ── Mandato 5: cooldown por API pública, nunca claves de cache ───────────────


def test_cooldown_por_api_publica(router_src):
    assert "get_model_ids" in router_src
    assert "get_active_cooldowns" in router_src
    assert "cooldown_cache" in router_src
    # nunca construye/parsea claves internas del cooldown
    assert "cooldown_deployment_id" not in router_src
    assert "get_keys" not in router_src


# ── Mandatos 9/10: fail-open, timeouts, redis asyncio ────────────────────────


def test_timeouts_del_camino_de_peticion_hasta_100ms(router_src):
    tree = ast.parse(router_src)
    constantes = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if getattr(target, "id", "").endswith("TIMEOUT_SECONDS"):
                    constantes[target.id] = node.value.value
    assert constantes["CONFIG_TIMEOUT_SECONDS"] <= 0.1
    # INFRA-2214: Valkey vive en sauvage (~33 ms desde ubuntu, máx 274 ms medidos); con 100 ms la lectura de pines
    # caducaba con la Valkey sana. Y por encima de las paradas del bucle del proxy
    # (0,5-0,9 s medidas el 28-12), menos de 1 s para no estirar la petición.
    assert 0.8 <= constantes["REDIS_OP_TIMEOUT_SECONDS"] < 1.0
    # 25-09-2026: el sidecar salió del camino de la petición. Su agregado tarda
    # ~160 ms (DNS de pares vía relay) y con el tope síncrono de 100 ms fallaba
    # SIEMPRE: cada pod solo se contaba a sí mismo. Ahora lo lee un sondeo en
    # background; SIDECAR_POLL_TIMEOUT_SECONDS puede ser holgado SOLO porque
    # _inflight_resident no hace NINGUNA I/O de red (se comprueba abajo).
    assert "SIDECAR_TIMEOUT_SECONDS" not in constantes
    assert 0.1 < constantes["SIDECAR_POLL_TIMEOUT_SECONDS"] <= 5.0
    inflight = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "_inflight_resident"
    )
    inflight_src = ast.get_source_segment(router_src, inflight)
    assert "httpx" not in inflight_src and "SIDECAR_URL" not in inflight_src
    # 21-09 (post-deploy): CONFIG_REFRESH_TIMEOUT_SECONDS puede ser holgado SOLO
    # porque vive fuera del camino de la petición — _config() no hace NINGUNA I/O
    # (stale-while-revalidate). El backend tarda 130-300 ms (subprocess kubectl)
    # y un fetch síncrono con 100 ms timeoutearía siempre: el panel no propagaría.
    assert 0.1 < constantes["CONFIG_REFRESH_TIMEOUT_SECONDS"] <= 5.0
    # 21-09 (fix defecto 1 QA live): STICKY_WRITE_TIMEOUT_SECONDS también puede
    # ser holgado SOLO porque la escritura sticky es fire-and-forget — _sticky_set
    # programa _sticky_set_bg y devuelve el control al instante. Con 100 ms en el
    # camino de la petición ~99% de las escrituras morían bajo carga.
    assert 0.1 < constantes["STICKY_WRITE_TIMEOUT_SECONDS"] <= 5.0
    # 05-11 (DGX-1417): CLAUDE_REDIS_TIMEOUT_SECONDS puede ser holgado SOLO para
    # las tres operaciones por suscripción (Claude y Codex: mget de lecturas, get
    # y set del pin). Medido: Valkey sano (0 evictions) pero su hilo único encola
    # los MGET de cooldown del propio litellm (slowlog 12-60 ms) y una conexión
    # fría paga ~220 ms de handshake — con 100 ms morían 2728/24h y cada muerte
    # perdía el pin de la conversación. Nada más del camino de la petición puede
    # pasarse de 100 ms: la lista de holgados es esta y el filtro los usa los tres.
    assert 0.1 < constantes["CLAUDE_REDIS_TIMEOUT_SECONDS"] <= 1.0
    filters = {node.name: node for node in tree.body if isinstance(node, ast.AsyncFunctionDef)}
    for name in ("claude_account_filter", "codex_account_filter"):
        assert "await _select_subscription(" in ast.get_source_segment(router_src, filters[name])
    assert "await _quota_mget(" in ast.get_source_segment(router_src, filters["codex_account_filter"])
    src_filtro = ast.get_source_segment(router_src, filters["_select_subscription"])
    assert src_filtro.count("CLAUDE_REDIS_TIMEOUT_SECONDS") == 2 and "REDIS_OP_TIMEOUT_SECONDS" not in src_filtro
    lecturas = next(n for n in ast.walk(tree)
                    if isinstance(n, ast.AsyncFunctionDef) and n.name == "_claude_readings")
    assert "await _quota_mget(" in ast.get_source_segment(router_src, lecturas)
    cuotas = next(n for n in tree.body
                  if isinstance(n, ast.AsyncFunctionDef) and n.name == "_quota_mget")
    assert "CLAUDE_REDIS_TIMEOUT_SECONDS" in ast.get_source_segment(router_src, cuotas)
    assert "STICKY_WRITE_TIMEOUT_SECONDS" in ast.get_source_segment(router_src, cuotas)
    sticky_set = next(n for n in tree.body
                      if isinstance(n, ast.AsyncFunctionDef) and n.name == "_sticky_set")
    src_sticky_set = ast.get_source_segment(router_src, sticky_set)
    assert "wait_for" not in src_sticky_set and "_schedule(" in src_sticky_set, \
        "_sticky_set no puede bloquear la petición: fire-and-forget obligatorio"
    fondo = next(n for n in tree.body
                 if isinstance(n, ast.AsyncFunctionDef) and n.name == "_sticky_set_bg")
    assert "STICKY_WRITE_TIMEOUT_SECONDS" in ast.get_source_segment(router_src, fondo)
    fn = next(n for n in tree.body
              if isinstance(n, ast.AsyncFunctionDef) and n.name == "_config")
    src_config = ast.get_source_segment(router_src, fn)
    assert "httpx" not in src_config and ".get(" not in src_config, \
        "_config() no puede bloquearse en I/O de red (solo lecturas de caché)"
    refresco = next(n for n in tree.body
                    if isinstance(n, ast.AsyncFunctionDef) and n.name == "_refresh_config")
    assert "CONFIG_REFRESH_TIMEOUT_SECONDS" in ast.get_source_segment(router_src, refresco)


def test_redis_asyncio(router_src):
    assert "import redis.asyncio" in router_src
    assert "socket_timeout" in router_src


def test_redis_pool_caliente_y_warmup(router_src):
    """Fix defecto 1: el pool mantiene la conexión viva (health_check_interval)
    y la primera (DNS+TCP+AUTH) se paga en background, fuera de la petición."""
    assert "health_check_interval" in router_src
    assert "_redis_warmup" in router_src


def test_socket_del_cliente_no_topa_a_100ms(router_src):
    """Medido en vivo 21-09: DNS=82 ms + conectar+AUTH en frío ≈ 220 ms. Con
    socket_timeout=REDIS_OP_TIMEOUT_SECONDS ninguna conexión fría llegaba jamás,
    ni la de la escritura en background (su wait_for de 2 s no aplicaba: el
    socket moría antes a los 100 ms). El cliente usa el presupuesto holgado;
    el presupuesto del camino de la petición lo impone el wait_for de _sticky_get."""
    redis_fn = next(n for n in ast.parse(router_src).body
                    if isinstance(n, ast.AsyncFunctionDef) and n.name == "_redis")
    src_redis = ast.get_source_segment(router_src, redis_fn)
    assert "socket_timeout=STICKY_WRITE_TIMEOUT_SECONDS" in src_redis
    assert "socket_connect_timeout=STICKY_WRITE_TIMEOUT_SECONDS" in src_redis
    get_fn = next(n for n in ast.parse(router_src).body
                  if isinstance(n, ast.AsyncFunctionDef) and n.name == "_sticky_get")
    src_get = ast.get_source_segment(router_src, get_fn)
    assert "timeout=REDIS_OP_TIMEOUT_SECONDS" in src_get, \
        "el camino de petición mantiene su presupuesto corto vía wait_for"


def test_fallos_de_valkey_dejan_rastro_throttled(router_src):
    """Fix defecto 3 + observabilidad: sticky_get/sticky_set/warmup ya no
    fallan en silencio, y los warnings van throttled (1/min con cuenta) para
    no inundar el log bajo carga (930 líneas en 40 min midió el QA live)."""
    for nombre in ("_sticky_get", "_sticky_set_bg", "_redis_warmup"):
        fn = next(n for n in ast.parse(router_src).body
                  if isinstance(n, ast.AsyncFunctionDef) and n.name == nombre)
        assert "_warn_throttled" in ast.get_source_segment(router_src, fn), nombre
    assert 'def _warn_throttled' in router_src


def test_decision_deja_una_linea_observable(router_src):
    """Fix defecto 2: cada petición con features activos o reescritura produce
    UNA línea INFO con model/sid/bound/plan/cool/inflight/decision — los
    caminos degradados de alibaba ya no son mudos."""
    apply_fn = next(n for n in ast.parse(router_src).body
                    if isinstance(n, ast.AsyncFunctionDef)
                    and n.name == "apply_session_routing")
    src = ast.get_source_segment(router_src, apply_fn)
    assert "session_router decision:" in src
    for campo in ("cool=", "plan=", "bound=", "inflight=", "sid="):
        assert campo in src, campo
    # El proceso proxy filtra los INFO de este logger (medido en vivo 21-09):
    # toda decisión notable (reescritura/degradación) debe salir por WARNING.
    assert "log.warning" in src and "degradado" in src
    rewrite_fn = next(n for n in ast.parse(router_src).body
                      if isinstance(n, ast.FunctionDef) and n.name == "_rewrite")
    assert "log.warning" in ast.get_source_segment(router_src, rewrite_fn)


def test_apply_session_routing_es_fail_open(router_src):
    tree = ast.parse(router_src)
    fn = next(
        n for n in tree.body
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "apply_session_routing"
    )
    # try/except que devuelve False: ningún error puede propagarse al hook
    assert any(isinstance(n, ast.Try) for n in fn.body)
    assert any(
        isinstance(n, ast.Return) and getattr(n.value, "value", None) is False
        for n in ast.walk(fn)
    )


def test_config_stale_while_revalidate(router_src):
    """SWR (21-09): caché con TTL + refresco en background single-flight. El
    camino de la petición devuelve SIEMPRE al instante (caché o defaults); el
    único que hace I/O es _refresh_config, y renueva el TTL incluso en fallo
    para no lanzar una tormenta de tasks contra el backend."""
    assert "CONFIG_TTL_SECONDS" in router_src
    tree = ast.parse(router_src)
    fn = next(n for n in tree.body
              if isinstance(n, ast.AsyncFunctionDef) and n.name == "_config")
    src = ast.get_source_segment(router_src, fn)
    assert "create_task(_refresh_config())" in src  # refresco en background
    assert ".done()" in src                          # single-flight: uno a la vez
    assert "await " not in src.replace("async def _config():", ""), \
        "_config no espera nada: sirve la caché y devuelve el control"
    refresco = next(n for n in tree.body
                    if isinstance(n, ast.AsyncFunctionDef) and n.name == "_refresh_config")
    cuerpo = ast.get_source_segment(router_src, refresco)
    # el rinnovo del TTL va FUERA del try (se ejecuta también cuando el fetch falla)
    assert cuerpo.rstrip().endswith('_config_cache["expires"] = time.monotonic() + CONFIG_TTL_SECONDS')
    assert any(isinstance(n, ast.Try) for n in refresco.body)  # nunca lanza


# ── Mandato 7: comentario de router_settings actualizado ─────────────────────


def test_comentario_afinidad_actualizado():
    texto = MANIFEST.read_text()
    assert "NO hay afinidad por conversacion" not in texto
    assert "INFRA-208" in texto


# ── Forma del manifiesto (mandato 10: valkey + ExternalSecret + Service) ─────


def test_valkey_deployment_con_requirepass(docs):
    dep = next(
        d for d in docs
        if d.get("kind") == "Deployment" and d["metadata"]["name"] == "litellm-valkey"
    )
    container = dep["spec"]["template"]["spec"]["containers"][0]
    args = container["args"]
    i = args.index("--requirepass")
    assert args[i + 1] == "$(VALKEY_PASSWORD)"
    env = {e["name"]: e for e in container["env"]}
    ref = env["VALKEY_PASSWORD"]["valueFrom"]["secretKeyRef"]
    assert ref["name"] == "litellm-valkey-creds" and ref["key"] == "password"
    assert "optional" not in ref  # sin contraseña el valkey NO arranca
    volumes = dep["spec"]["template"]["spec"].get("volumes") or []
    assert not [v for v in volumes if "persistentVolumeClaim" in v]  # efímero


def test_external_secret_valkey(docs):
    eso = next(
        d for d in docs
        if d.get("kind") == "ExternalSecret"
        and d["metadata"]["name"] == "litellm-valkey-creds"
    )
    ref = eso["spec"]["data"][0]["remoteRef"]["key"]
    assert ref == "litellm/VALKEY_PASSWORD"
    assert eso["spec"]["secretStoreRef"]["name"] == "onepassword"


def test_service_valkey(docs):
    svc = next(
        d for d in docs
        if d.get("kind") == "Service" and d["metadata"]["name"] == "litellm-valkey"
    )
    assert svc["spec"]["ports"][0]["port"] == 6379


def test_litellm_env_y_mount_del_hook(docs):
    dep = next(
        d for d in docs
        if d.get("kind") == "Deployment" and d["metadata"]["name"] == "litellm"
    )
    container = dep["spec"]["template"]["spec"]["containers"][0]
    env = {e["name"]: e for e in container["env"]}
    assert "SESSION_ROUTER_REDIS_URL" in env
    assert "MODEL_ROUTING_CONFIG_URL" in env
    pwd = env["SESSION_ROUTER_REDIS_PASSWORD"]["valueFrom"]["secretKeyRef"]
    assert pwd["name"] == "litellm-valkey-creds" and pwd.get("optional") is True
    mounts = container["volumeMounts"]
    assert any(
        m.get("subPath") == "session_router.py"
        and m["mountPath"] == "/app/session_router.py"
        for m in mounts
    )


# ── Mandato 6: precedencia, en comportamiento ────────────────────────────────


def _cfg(**over):
    base = {
        "sticky": False, "instant_reject": False, "local_slots": 8,
        "default_plan": "local", "session_plans": {},
    }
    base.update(over)
    return base


class _Env:
    """Stubbea las E/S del módulo (config, sticky, cooldown, contador, y desde
    el 27-09 el presupuesto KV: HASH de sesiones, albind y cachés de los
    sondeos) y graba lo que se escribe en Valkey.

    Presupuesto KV: por defecto APAGADO (capacidad None, HASH sin lectura),
    que es el fail-open que deja los tests previos exactamente como estaban.
    kv_cap/kv_total activan la válvula; kv_born simula el nacimiento en
    Alibaba (regla de retorno 4c)."""

    def __init__(self, mod, cfg, bound=None, cooldown=False, inflight=0, stuck=False,
                 kv_cap=None, kv_total=None, kv_born=None, up=(), waiting=None):
        self.writes = []
        self.ledger = []
        self.albind_touches = []
        self.albind_clears = []
        self.mod = mod
        mod._ensure_vllm_poller = lambda: None
        mod._ensure_sessions_poller = lambda: None
        mod._queue_stuck = lambda now=None: stuck
        # Cola de vLLM vista por la válvula (DGX-2319: solo desvía si ya hay QUEUE_SLOTS esperando).
        mod._vllm_queue.update(waiting=waiting, running=None, since=None, read_at=None)
        # Servidores con /metrics fresco (DGX-897): reset SIEMPRE, mismo motivo que las cachés de abajo.
        mod._vllm_up.clear()
        mod._vllm_up.update(dict.fromkeys(up, time.monotonic()))
        # Cachés de los sondeos: reset SIEMPRE (el módulo es scope=module y
        # comparte estado entre tests; sin esto un test con capacidad filtraría
        # al siguiente).
        mod._kv_capacity["tokens"] = kv_cap
        mod._kv_capacity["read_at"] = 9e18 if kv_cap else None
        mod._kv_sessions["total"] = kv_total
        mod._kv_sessions["n"] = 0 if kv_total is not None else None
        mod._kv_sessions["read_at"] = 9e18 if kv_total is not None else None

        async def config():
            return cfg

        async def sticky_get(sid):
            return bound

        async def sticky_set(sid, plan):
            self.writes.append((sid, plan))

        def group_in_cooldown(name):
            return cooldown

        async def inflight_resident(tracker):
            return inflight

        async def albind_get(sid):
            return kv_born

        mod._config = config
        mod._sticky_get = sticky_get
        mod._sticky_set = sticky_set
        mod._group_in_cooldown = group_in_cooldown
        mod._inflight_resident = inflight_resident
        mod._sessions_write = lambda sid, tokens: self.ledger.append((sid, tokens))
        mod._albind_touch = lambda sid: self.albind_touches.append(sid)
        mod._albind_clear = lambda sid: self.albind_clears.append(sid)
        mod._albind_get = albind_get

    def run(self, data, requested="tooling", resident_ready=True):
        return asyncio.run(self.mod.apply_session_routing(
            data, requested, tracker=object(), resident_ready=resident_ready,
        ))


def _data(model=RESIDENT, **extra):
    base = {"model": model, "litellm_trace_id": SID, "metadata": {}}
    base.update(extra)
    return base


def test_flags_apagados_noop_exacto(router_mod):
    env = _Env(router_mod, _cfg(), inflight=99)
    data = _data()
    assert env.run(data) is False
    assert data["model"] == RESIDENT and env.writes == []


def test_sellado_gana_a_todo(router_mod):
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=0,
                                default_plan="alibaba"), cooldown=False)
    data = _data(disable_fallbacks=True)
    assert env.run(data) is False
    assert data["model"] == RESIDENT and env.writes == []


@pytest.mark.parametrize("pedido", UNCENSORED_ALIASES)
def test_uncensored_por_nombre_pedido_no_cae_a_alibaba(router_mod, pedido):
    env = _Env(router_mod, _cfg(sticky=True, default_plan="alibaba"))
    data = _data()
    assert env.run(data, requested=pedido) is False
    assert data["model"] == RESIDENT


def test_uncensored_resuelto_pasa_de_largo(router_mod):
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=0))
    data = _data(model=RESIDENT + "-uncensored")
    assert env.run(data) is False
    assert data["model"] == RESIDENT + "-uncensored"


# ── DGX-2254: cada residente censurado desborda al gemelo de Alibaba de SU modelo ───


@pytest.mark.parametrize("residente, gemelo", [
    (RESIDENT, OVERFLOW),
    ("deepseek-v41-flash", "alibaba-ds41f1214"),
])
def test_el_desborde_va_al_gemelo_del_residente(router_mod, residente, gemelo):
    env = _Env(router_mod, _cfg(sticky=True, default_plan="alibaba"))
    data = _data(model=residente)
    assert env.run(data) is True
    assert data["model"] == gemelo
    assert data["metadata"]["_router_original_model"] == residente
    assert data["metadata"]["_router_resolved_model"] == gemelo


def test_el_re_bind_de_deepseek_caido_va_a_su_gemelo(router_mod):
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=False), bound="local")
    data = _data(model="deepseek-v41-flash")
    assert env.run(data, resident_ready=False) is True
    assert data["model"] == "alibaba-ds41f1214"


@pytest.mark.parametrize("residente", [
    RESIDENT + "-uncensored",
    "deepseek-v41-flash-uncensored",
])
def test_uncensored_no_desborda_nunca_a_alibaba(router_mod, residente):
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=0,
                                default_plan="alibaba"), inflight=99)
    data = _data(model=residente)
    assert env.run(data, requested="local-flash-uncensored") is False
    assert data["model"] == residente
    assert env.writes == []


def test_el_nombre_directo_abliterado_sigue_sin_salida(router_mod):
    env = _Env(router_mod, _cfg(sticky=True, default_plan="alibaba"))
    data = _data(model="deepseek-v41-flash-uncensored")
    assert env.run(data, requested="deepseek-v41-flash-uncensored") is False
    assert data["model"] == "deepseek-v41-flash-uncensored"


def test_plan_explicito_local_nunca_se_rechaza(router_mod):
    """Mandato 6: el plan explícito es decisión del usuario — cola, no válvula."""
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=0,
                                session_plans={SID: "local"}), inflight=99)
    data = _data()
    assert env.run(data) is False
    assert data["model"] == RESIDENT
    assert env.writes == []  # sticky no se escribe para planes explícitos


def test_plan_explicito_claude_sin_cuentas_en_la_key_se_queda_en_el_residente(router_mod):
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=0,
                                session_plans={SID: "claude"}), inflight=99)
    data = _data()
    assert env.run(data) is False
    assert data["model"] == RESIDENT


def test_plan_explicito_claude_reescribe_a_claude_con_su_beta_y_tope(router_mod):
    """DGX-1099: la puerta plan=claude vive aqui (antes, en el claude-router del x86)."""
    env = _Env(router_mod, _cfg(session_plans={SID: "claude"},
                                claude_accounts={"claude-atlantic-compania": [{"id": "info"}]}))
    data = _data(max_tokens=128000, metadata={"user_api_key_alias": "claude-atlantic-compania"},
                 extra_headers={"anthropic-beta": "otra-beta"})
    assert env.run(data) is True
    assert data["model"] == router_mod.CLAUDE_PLAN_MODEL
    assert data["max_tokens"] == router_mod.CLAUDE_PLAN_MAX_TOKENS
    assert data["extra_headers"]["anthropic-beta"] == "otra-beta," + router_mod.CLAUDE_PLAN_BETA
    assert data["metadata"]["_session_routing_rerouted"] is True


def test_plan_explicito_alibaba_reescribe_y_marca(router_mod):
    env = _Env(router_mod, _cfg(sticky=False, instant_reject=False,
                                session_plans={SID: "alibaba"}))
    data = _data()
    assert env.run(data) is True
    assert data["model"] == OVERFLOW
    assert data["metadata"]["_session_routing_rerouted"] is True
    assert data["metadata"]["_router_original_model"] == RESIDENT
    assert "api_base" not in data and "api_key" not in data


def test_plan_explicito_alibaba_con_cooldown_degrada(router_mod):
    env = _Env(router_mod, _cfg(session_plans={SID: "alibaba"}), cooldown=True)
    data = _data()
    assert env.run(data) is False
    assert data["model"] == RESIDENT


def test_sticky_default_alibaba_vincula_y_reescribe(router_mod):
    env = _Env(router_mod, _cfg(sticky=True, default_plan="alibaba"))
    data = _data()
    assert env.run(data) is True
    assert data["model"] == OVERFLOW
    assert env.writes == [(SID, "alibaba")]


def test_sticky_binding_local_conserva_residente(router_mod):
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=False), bound="local")
    data = _data()
    assert env.run(data) is False
    # 23-09: el vínculo se RENUEVA en cada petición (TTL = inactividad)
    assert data["model"] == RESIDENT and env.writes == [(SID, "local")]


def test_sticky_alibaba_ligada_renueva_el_vinculo(router_mod):
    env = _Env(router_mod, _cfg(sticky=True), bound="alibaba")
    data = _data()
    assert env.run(data) is True
    assert data["model"] == OVERFLOW
    assert env.writes == [(SID, "alibaba")]


def test_ttl_de_inactividad_por_destino(router_mod):
    """26-09-2026 (Dani): local 30 min, alibaba 5 min (antes 10 min los dos).
    27-09-2026: alibaba 5 min -> 60 min — con la válvula de presupuesto KV el
    retorno desde Alibaba es una REGLA (compactó y cabe / nació hace
    alibaba_return_after_s y cabe), no el vencimiento del TTL: una pausa de
    5 min no debe traer fría a una sesión de 150k a mitad de conversación."""
    assert router_mod.STICKY_TTL_LOCAL_SECONDS == 1800
    assert router_mod.STICKY_TTL_ALIBABA_SECONDS == 3600
    assert router_mod._sticky_ttl("local") == 1800
    assert router_mod._sticky_ttl("alibaba") == 3600


def test_escritura_sticky_usa_el_ttl_de_su_destino(fresh_mod, monkeypatch):
    m = fresh_mod
    escritas = []

    class Cli:
        async def set(self, key, value, ex=None):
            escritas.append((key, value, ex))

    async def redis():
        return Cli()

    monkeypatch.setattr(m, "_redis", redis)
    asyncio.run(m._sticky_set_bg("s1", "local"))
    asyncio.run(m._sticky_set_bg("s2", "alibaba"))
    assert escritas == [
        (m.STICKY_KEY_PREFIX + "s1", "local", 1800),
        (m.STICKY_KEY_PREFIX + "s2", "alibaba", 3600),
    ]


def test_sticky_local_con_hueco_se_revincula_a_alibaba(router_mod):
    """compute-mode no admite residente => rebind al destino sano."""
    env = _Env(router_mod, _cfg(sticky=True), bound="local")
    data = _data()
    assert env.run(data, resident_ready=False) is True
    assert data["model"] == OVERFLOW
    assert env.writes == [(SID, "alibaba")]


def test_sticky_alibaba_en_cooldown_se_revincula_a_local(router_mod):
    env = _Env(router_mod, _cfg(sticky=True), bound="alibaba", cooldown=True)
    data = _data()
    assert env.run(data) is False
    assert data["model"] == RESIDENT
    assert env.writes == [(SID, "local")]


def test_valvula_sin_sticky_reescribe_al_instante(router_mod):
    env = _Env(router_mod, _cfg(sticky=False, instant_reject=True, local_slots=2),
               inflight=6)
    data = _data()
    assert env.run(data) is True
    assert data["model"] == OVERFLOW
    assert data["metadata"]["_session_routing_reason"] == "instant_reject"
    assert env.writes == []  # sin sticky no se escribe binding


def test_valvula_por_debajo_de_slots_no_actua(router_mod):
    env = _Env(router_mod, _cfg(instant_reject=True, local_slots=8), inflight=7)
    data = _data()
    assert env.run(data) is False
    assert data["model"] == RESIDENT


def test_valvula_admite_cola_de_hasta_queue_slots(router_mod):
    """DGX-2418: entre local_slots y local_slots+4 la peticion encola en el residente."""
    for inflight in (8, 11):
        env = _Env(router_mod, _cfg(instant_reject=True, local_slots=8), inflight=inflight)
        data = _data()
        assert env.run(data) is False and data["model"] == RESIDENT
    env = _Env(router_mod, _cfg(instant_reject=True, local_slots=8), inflight=12)
    data = _data()
    assert env.run(data) is True and data["model"] == OVERFLOW


def test_cola_atascada_solo_desvia_si_ya_hay_queue_slots_esperando(router_mod):
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=False, local_slots=16,
                                overflow_exempt=NADIE_EXENTO),
               inflight=3, stuck=True, bound="local", waiting=3)
    data = _company_data()
    assert env.run(data) is False and data["model"] == RESIDENT
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=False, local_slots=16,
                                overflow_exempt=NADIE_EXENTO),
               inflight=3, stuck=True, bound="local", waiting=4)
    data = _company_data()
    assert env.run(data) is True and data["model"] == OVERFLOW


def test_local_slots_cero_no_admite_cola(router_mod):
    """local_slots=0 sigue siendo apagado: no se encolan peticiones por detras."""
    env = _Env(router_mod, _cfg(instant_reject=True, local_slots=0), inflight=1)
    data = _data()
    assert env.run(data) is True and data["model"] == OVERFLOW


@pytest.mark.parametrize("cola, inflight, waiting, stuck, desvia", [
    (0, 7, 0, False, False), (0, 8, 0, False, True), (0, 3, 1, True, True),       # 0: con el local lleno, salta ya
    (20, 27, 0, False, False), (20, 28, 0, False, True),                          # lleno: 8 plazas + 20 de cola
    (20, 8, 19, True, False), (20, 8, 20, True, True),                            # cola atascada
])
def test_la_cola_admitida_la_manda_el_panel(router_mod, cola, inflight, waiting, stuck, desvia):
    cfg = _cfg(instant_reject=True, local_slots=8, queue_slots=cola)
    env = _Env(router_mod, cfg, inflight=inflight, waiting=waiting, stuck=stuck)
    assert env.run(_data()) is desvia


@pytest.mark.parametrize("valor", [None, -1, 65, True, "8", 8.0])
def test_sin_cola_valida_del_panel_vale_la_variable(router_mod, valor):
    assert router_mod._sanitize({"queue_slots": valor})["queue_slots"] == router_mod.QUEUE_SLOTS
    assert router_mod._sanitize({})["queue_slots"] == router_mod.QUEUE_SLOTS
    assert router_mod._sanitize({"queue_slots": 0})["queue_slots"] == 0
    assert router_mod._sanitize({"queue_slots": 64})["queue_slots"] == 64


@pytest.mark.parametrize("stuck, inflight", [(False, 99), (True, 0)])
@pytest.mark.parametrize("company", [False, True])
def test_valvula_muda_tambien_una_conversacion_con_contexto(router_mod, stuck, inflight, company):
    """DGX-2418 (deroga DGX-1066): con turnos previos del asistente desborda igual, por lleno y por cola."""
    cfg = _cfg(sticky=True, instant_reject=True, local_slots=8, overflow_exempt=NADIE_EXENTO)
    headers = {"x-claude-class": router_mod.COMPANY_CLASS} if company else {}
    env = _Env(router_mod, cfg, inflight=inflight, stuck=stuck, waiting=4 if stuck else None, bound="local")
    data = _data(messages=[{"role": "user", "content": "hola"}, {"role": "assistant", "content": "dime"},
                           {"role": "user", "content": "sigue"}], metadata={"headers": headers})
    assert env.run(data) is True
    assert data["model"] == OVERFLOW and env.writes == [(SID, "alibaba")]


@pytest.mark.parametrize("inflight, waiting, vuelve", [(7, None, True), (8, None, False), (0, 1, False)])
def test_retorno_solo_con_plaza_libre(router_mod, inflight, waiting, vuelve):
    """DGX-2418: una sesión mudada no vuelve a un residente lleno o con cola."""
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=8), bound="alibaba",
               inflight=inflight, waiting=waiting, kv_born=time.time() - 3700)
    data = _data()
    assert env.run(data) is not vuelve
    assert env.writes == [(SID, "local" if vuelve else "alibaba")]


@pytest.mark.parametrize("vivos, umbral", [((0, 1), 19), ((0,), 14), ((1,), 9)])
def test_desborde_a_la_suma_de_los_servidores_vivos(router_mod, vivos, umbral):
    """DGX-897: con el panel de techo a 24, Alibaba entra a la suma de los `--max-num-seqs`
    de los servidores que contestan: DGX-1291 (25-10) 15 con los dos (10+5), 10 solo el
    TP=2 y 5 solo el TP=1 (antes 13 / 8 / 5, DGX-955h). DGX-2319 suma cola admitida (4 desde DGX-2418)."""
    up = [router_mod.VLLM_METRICS_URLS[i] for i in vivos]
    for inflight, desborda in ((umbral - 1, False), (umbral, True)):
        env = _Env(router_mod, _cfg(instant_reject=True, local_slots=24), inflight=inflight, up=up)
        assert env.run(_data()) is desborda, (vivos, inflight)


def test_el_panel_es_techo_y_sin_lectura_manda_solo(router_mod):
    env = _Env(router_mod, _cfg(instant_reject=True, local_slots=10), inflight=14,
               up=router_mod.VLLM_METRICS_URLS)
    assert env.run(_data()) is True  # 10 < 15: manda el panel
    env = _Env(router_mod, _cfg(instant_reject=True, local_slots=24), inflight=27)
    assert env.run(_data()) is False  # sondeo sin dato: el panel, como antes


def test_valvula_con_cooldown_desconocido_degrada(router_mod):
    """Mandato 5: cooldown None (no se pudo saber) => ni rewrite ni stick a
    Alibaba. El binding al destino LOCAL sano sí se escribe (no depende del
    cooldown de Alibaba)."""
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=0),
               cooldown=None, inflight=99)
    data = _data()
    assert env.run(data) is False
    assert data["model"] == RESIDENT
    assert env.writes == [(SID, "local")]


def test_peticion_al_grupo_alibaba_no_se_toca(router_mod):
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=0),
               inflight=99)
    data = _data(model=OVERFLOW)
    assert env.run(data) is False
    assert data["model"] == OVERFLOW


def test_modelos_ajenos_pasan_de_largo(router_mod):
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=0),
               inflight=99)
    for modelo in ("claude-opus-4", "or-gpt5", "modelo-ajeno", "tooling"):
        data = _data(model=modelo)
        assert env.run(data) is False
        assert data["model"] == modelo


def test_sin_sid_no_hay_sticky_pero_la_valvula_actua(router_mod):
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=1),
               inflight=13)
    data = {"model": RESIDENT, "metadata": {}}
    assert env.run(data) is True
    assert data["model"] == OVERFLOW
    assert env.writes == []  # sin sid no se puede vincular


def test_fallo_interno_devuelve_false_sin_tocar_data(router_mod):
    async def boom():
        raise RuntimeError("config caída")

    anterior = router_mod._config
    router_mod._config = boom  # apply envuelve TODO en try/except
    try:
        data = _data()
        assert asyncio.run(router_mod.apply_session_routing(
            data, "tooling", tracker=None, resident_ready=True)) is False
        assert data["model"] == RESIDENT
    finally:
        router_mod._config = anterior


# ── INFRA-208 (22-09): clase de sesión x-claude-class (C1-C4) ───────────────
# Decisión de Dani 21-09: las sesiones de la compañía (cabecera que estampa el
# wrapper de x86, publisher en x86-host-runtime — PR aparte) NUNCA saltan a
# Alibaba por la válvula: deciden `local` y la admisión de strip_params encola.
# Las demás sesiones siguen saltando igual que hoy. Plan y vía real verificada:
# plans/company-class-instant-reject-plan.md.


# 26-09-2026: la compañía está EXENTA del desborde por defecto (overflow_exempt).
# Los tests del interruptor company.alibaba (válvula propia de la compañía) fijan
# la exención vacía = el comportamiento del 23-09 al 26-09, que sigue disponible
# desde el panel.
NADIE_EXENTO = {"classes": [], "keys": []}


def _company_data(**extra):
    """data como la que entrega add_litellm_data_to_request en litellm
    v1.100.0: las cabeceras del request, con la caja del cable, viven en
    data["metadata"]["headers"] (asignación incondicional; verificado contra
    la versión pineada y con sonda en vivo el 22-09)."""
    return _data(metadata={"headers": {"x-claude-class": "company"}}, **extra)


# C1: company + saturado + instant_reject=true => encola, cero reescrituras,
# cero re-bind sticky a alibaba.


def test_c1_company_con_alibaba_desactivado_encola_sin_reescribir(router_mod):
    """Interruptor «Fallback Alibaba» desactivado: la compañía no desborda aunque la
    válvula general esté encendida y el residente lleno (en producción además viene
    sellada por apply_company_policy; aquí se prueba la válvula sola)."""
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=2,
                                company={"claude": True, "alibaba": False}), inflight=99)
    data = _company_data()
    assert env.run(data) is False
    assert data["model"] == RESIDENT
    assert "_session_routing_rerouted" not in data["metadata"]
    assert env.writes == [(SID, "local")]


def test_c1_company_con_alibaba_activado_desborda_aunque_instant_reject_este_apagado(router_mod):
    """23-09-2026 (deroga el "la compañía nunca salta" del 21-09): con su interruptor
    activado, la compañía desborda a Alibaba al llenarse el residente, gobernada por
    SU interruptor y no por instant_reject (que sigue siendo el del resto)."""
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=False, local_slots=2,
                                company={"claude": True, "alibaba": True},
                                overflow_exempt=NADIE_EXENTO), inflight=14)
    data = _company_data()
    assert env.run(data) is True
    assert data["model"] == OVERFLOW
    assert data["metadata"]["_session_routing_reason"] == "company_overflow"
    assert env.writes == [(SID, "alibaba")]  # la sesión se muda (afinidad de caché)


def test_c1_company_sin_campo_company_es_activado(router_mod):
    """Config sin el campo `company` (dashboard viejo): el interruptor cuenta como activado."""
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=False, local_slots=2,
                                overflow_exempt=NADIE_EXENTO), inflight=14)
    data = _company_data()
    assert env.run(data) is True
    assert data["model"] == OVERFLOW


def test_c1_company_con_hueco_se_queda_en_local(router_mod):
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=False, local_slots=16), inflight=15)
    data = _company_data()
    assert env.run(data) is False
    assert data["model"] == RESIDENT
    assert env.writes == [(SID, "local")]


def test_c1_company_sin_sticky_desborda_por_peticion_sin_escribir(router_mod):
    """Con sticky apagado e instant_reject apagado la compañía sigue teniendo su válvula:
    por petición, sin binding."""
    env = _Env(router_mod, _cfg(sticky=False, instant_reject=False, local_slots=2,
                                overflow_exempt=NADIE_EXENTO), inflight=99)
    data = _company_data()
    assert env.run(data) is True
    assert data["model"] == OVERFLOW
    assert env.writes == []


def test_c1_company_con_alibaba_en_cooldown_encola(router_mod):
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=False, local_slots=2),
               inflight=99, cooldown=True)
    data = _company_data()
    assert env.run(data) is False
    assert data["model"] == RESIDENT


@pytest.mark.parametrize("clave,valor", [
    ("X-Claude-Class", "company"),   # caja del cable sobre HTTP/1.1
    ("x-CLAUDE-class", "Company"),   # SDKs que canonizan mayúsculas intermedias
    ("X-CLAUDE-CLASS", " COMPANY "), # recorte del valor también
])
def test_c1_company_case_insensitive_por_clave_y_valor(router_mod, clave, valor):
    """clean_headers (v1.100.0) guarda las claves con la caja del cable: un
    get() a pelo por la minúscula sería el bug. La lectura es case-insensitive.
    Con instant_reject apagado solo la compañía desborda: si salta, se reconoció."""
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=False, local_slots=2,
                                overflow_exempt=NADIE_EXENTO), inflight=99)
    data = _data(metadata={"headers": {clave: valor}})
    assert env.run(data) is True
    assert data["model"] == OVERFLOW


def test_c1_sin_clase_e_instant_reject_apagado_no_desborda(router_mod):
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=False, local_slots=2), inflight=99)
    data = _data()
    assert env.run(data) is False
    assert data["model"] == RESIDENT


# C2: sin cabecera (o con otra clase) => comportamiento idéntico al actual.


def test_c2_sin_cabecera_la_valvula_sigue_saltando_y_rebinde(router_mod):
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=2),
               inflight=99)
    data = _data()
    assert env.run(data) is True
    assert data["model"] == OVERFLOW
    assert env.writes == [(SID, "alibaba")]  # la sesión se muda (afinidad de caché)
    assert data["metadata"]["_session_routing_rerouted"] is True


@pytest.mark.parametrize("otro_valor", ["interactive", "compania", "", "   "])
def test_c2_otras_clases_comportamiento_actual(router_mod, otro_valor):
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=2),
               inflight=99)
    data = _data(metadata={"headers": {"x-claude-class": otro_valor}})
    assert env.run(data) is True
    assert data["model"] == OVERFLOW
    assert env.writes == [(SID, "alibaba")]  # la sesión se muda (afinidad de caché)


# C3: la cabecera no esquiva sellado, uncensored, plan explícito, sticky ya
# ligado a alibaba ni el re-bind por residente no-ready — solo desactiva la
# válvula; y no salta cola (la supresión devuelve el control a la admisión).


def test_c3_company_no_esquiva_el_sellado(router_mod):
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=0,
                                default_plan="alibaba"), inflight=99)
    data = _company_data(disable_fallbacks=True)
    assert env.run(data) is False
    assert data["model"] == RESIDENT
    assert env.writes == []


def test_c3_company_no_esquiva_uncensored(router_mod):
    env = _Env(router_mod, _cfg(sticky=True, default_plan="alibaba"), inflight=99)
    data = _company_data()
    assert env.run(data, requested="tooling-uncensored") is False
    assert data["model"] == RESIDENT


def test_c3_plan_exPLICITO_alibaba_gana_a_la_clase(router_mod):
    """Orden del operador > clase: el plan explícito sigue reescribiendo."""
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=0,
                                session_plans={SID: "alibaba"}), inflight=99)
    data = _company_data()
    assert env.run(data) is True
    assert data["model"] == OVERFLOW


def test_c3_sticky_ya_ligado_a_alibaba_sigue_ligado_sin_exencion(router_mod):
    """Sin exención (lista vacía desde el panel): company solo gobierna la
    VALVULA, no deshace destinos."""
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=0,
                                overflow_exempt=NADIE_EXENTO),
               bound="alibaba", inflight=99)
    data = _company_data()
    assert env.run(data) is True
    assert data["model"] == OVERFLOW


# ── Exentos del desborde (26-09-2026): overflow_exempt {classes, keys} ─────────


def test_ex_company_exenta_por_defecto_encola(router_mod):
    """Sin campo overflow_exempt (dashboard viejo): la compañía está exenta y
    encola en el residente aunque esté lleno y su interruptor Alibaba activado."""
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=2,
                                company={"claude": True, "alibaba": True}), inflight=99)
    data = _company_data()
    assert env.run(data) is False
    assert data["model"] == RESIDENT
    assert env.writes == [(SID, "local")]


def test_ex_company_exenta_suelta_el_binding_alibaba(router_mod):
    """La trampa del sticky: una sesión capturada por la válvula se devuelve al
    residente en su siguiente petición."""
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=2),
               bound="alibaba", inflight=0)
    data = _company_data()
    assert env.run(data) is False
    assert data["model"] == RESIDENT
    assert env.writes == [(SID, "local")]


def test_ex_default_plan_alibaba_no_se_suelta(router_mod):
    """default_plan=alibaba es orden del operador: la exención no la deshace."""
    env = _Env(router_mod, _cfg(sticky=True, default_plan="alibaba"),
               bound="alibaba", inflight=0)
    data = _company_data()
    assert env.run(data) is True
    assert data["model"] == OVERFLOW


def test_ex_plan_explicito_alibaba_gana_a_la_exencion(router_mod):
    env = _Env(router_mod, _cfg(sticky=True, session_plans={SID: "alibaba"}), inflight=0)
    data = _company_data()
    assert env.run(data) is True
    assert data["model"] == OVERFLOW


def test_ex_residente_no_ready_sigue_rebindeando(router_mod):
    """Exento = no desborda por CAPACIDAD; sin residente sigue habiendo red."""
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True), bound="local", inflight=0)
    data = _company_data()
    assert env.run(data, resident_ready=False) is True
    assert data["model"] == OVERFLOW


@pytest.mark.parametrize("meta_key", ["metadata", "litellm_metadata"])
def test_ex_por_alias_de_key(router_mod, meta_key):
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=2,
                                overflow_exempt={"classes": [], "keys": ["opencode-20260630-local"]}),
               inflight=99)
    data = _data(**{meta_key: {"user_api_key_alias": "OpenCode-20260630-local"}})
    if meta_key == "litellm_metadata":
        data["metadata"] = {}
    assert env.run(data) is False
    assert data["model"] == RESIDENT


def test_ex_key_no_listada_sigue_desbordando(router_mod):
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=2,
                                overflow_exempt={"classes": ["company"], "keys": ["hermes"]}),
               inflight=99)
    data = _data(metadata={"user_api_key_alias": "claude-atlantic-compania"})
    assert env.run(data) is True
    assert data["model"] == OVERFLOW


@pytest.mark.parametrize("raw,esperado", [
    (None, {"classes": ["company"], "keys": []}),
    ("basura", {"classes": ["company"], "keys": []}),
    ({"classes": [], "keys": []}, {"classes": [], "keys": []}),
    ({"classes": ["Company", 3, " "], "keys": "x"}, {"classes": ["company"], "keys": []}),
    ({"keys": ["Hermes", "hermes"]}, {"classes": ["company"], "keys": ["hermes"]}),
])
def test_ex_sanitize(router_mod, raw, esperado):
    assert router_mod._sanitize({"overflow_exempt": raw})["overflow_exempt"] == esperado


def test_c3_residente_no_ready_sigue_rebindeando(router_mod):
    """No es saturación, es que el residente no está: encolar sería un 503
    seguro. La ruta de disponibilidad (compute-mode) aplica igual a company."""
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=0),
               bound="local", inflight=99)
    data = _company_data()
    assert env.run(data, resident_ready=False) is True
    assert data["model"] == OVERFLOW
    assert env.writes == [(SID, "alibaba")]


# C4: fail-open — cualquier forma rara de la cabecera/metadata = sin clase =
# comportamiento actual, sin excepción.


@pytest.mark.parametrize("cabeceras", ["no-dict", 42, None,
                                       ["x-claude-class", "company"]])
def test_c4_cabeceras_con_forma_rara_fail_open(router_mod, cabeceras):
    env = _Env(router_mod, _cfg(sticky=False, instant_reject=True, local_slots=2),
               inflight=99)
    data = _data(metadata={"headers": cabeceras})
    assert env.run(data) is True  # sin excepción y saltando como hoy
    assert data["model"] == OVERFLOW


def test_c4_metadata_no_dict_comportamiento_identico(router_mod):
    """metadata corrupta (ni dict): el helper no lanza y la petición se
    comporta EXACTAMENTE igual con y sin cabecera."""
    for with_class in (False, True):
        env = _Env(router_mod, _cfg(sticky=False, instant_reject=True,
                                    local_slots=2), inflight=99)
        data = {"model": RESIDENT, "litellm_trace_id": SID, "metadata": "no-dict"}
        if with_class:
            data["headers"] = {"x-claude-class": "company"}
        assert env.run(data) is True
        assert data["model"] == OVERFLOW


def test_c4_metadata_lista_no_dict_fail_open(router_mod):
    """metadata lista (ni dict): el helper y _rewrite la toleran; el sid sale
    del trace_id y la válvula actúa EXACTAMENTE como sin cabecera."""
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=2),
               inflight=99)
    data = {"model": RESIDENT, "litellm_trace_id": SID, "metadata": ["headers"]}
    assert env.run(data) is True  # sin clase => comportamiento actual
    assert data["model"] == OVERFLOW
    assert data["metadata"]["_session_routing_rerouted"] is True  # _rewrite la reemplazó


# Observabilidad y forma: la supresión es grepeable y el gate no se ensancha.


def test_class_aparece_en_la_linea_de_decision(router_mod, caplog):
    import logging

    env = _Env(router_mod, _cfg(sticky=True, instant_reject=False, local_slots=2,
                                company={"claude": True, "alibaba": True},
                                overflow_exempt=NADIE_EXENTO), inflight=99)
    data = _company_data()
    with caplog.at_level(logging.INFO, logger="session_router"):
        assert env.run(data) is True
    lineas = [r.getMessage() for r in caplog.records
              if "session_router decision:" in r.getMessage()]
    # el desborde de la compañía es grepeable: class=company y la razón propia.
    assert any("class=company" in l and "company_overflow" in l for l in lineas), lineas


def test_sin_cabecera_class_sale_como_guion(router_mod, caplog):
    import logging

    env = _Env(router_mod, _cfg(sticky=True, instant_reject=False), inflight=0)
    data = _data()
    with caplog.at_level(logging.INFO, logger="session_router"):
        assert env.run(data) is False
    lineas = [r.getMessage() for r in caplog.records
              if "session_router decision:" in r.getMessage()]
    assert any("class=-" in l for l in lineas), lineas


def test_gate_de_valvula_exacto_y_helper_robusto(router_src):
    """La válvula: la compañía por SU interruptor, el resto por instant_reject, y
    siempre solo sobre el residente qwen38 (no se ensancha a otras rutas: DGX-2254 solo le
    suma su nombre abliterado, el mismo vLLM, que llega por `local-flash-uncensored`). La lectura
    de la clase es case-insensitive por clave y el marcador de contrato está en el sitio."""
    assert ('valvula = not exempt and (\n'
            '        (company and company_overflow) or (not company and config["instant_reject"]))'
            in router_src)
    assert "if valvula and model in RESIDENT_FAMILY:" in router_src
    tree = ast.parse(router_src)
    cls_fn = next(n for n in tree.body
                  if isinstance(n, ast.FunctionDef) and n.name == "_claude_class")
    src = ast.get_source_segment(router_src, cls_fn)
    assert "key.lower() == CLASS_HEADER" in src
    assert "isinstance(source, dict)" in src  # formas raras => None, sin lanza
    apply_fn = next(n for n in tree.body
                    if isinstance(n, ast.AsyncFunctionDef) and n.name == "_apply")
    src_apply = ast.get_source_segment(router_src, apply_fn)
    # company solo decide la válvula (y el corte de flags apagados): ninguna otra ruta lo mira
    assert src_apply.count("not company and") == 1, "company no debe colarse en más caminos"
    # definición, corte de flags apagados, válvula y razón del log: nada más
    assert src_apply.count("company_overflow") == 4
    assert "# CONTRACT: dgx.claude.class-header.v1" in router_src


# ── Interruptor «Fallback Alibaba» de la compañía (23-09-2026) ────────────────
# El panel Settings de dgx.e-dani.com/claude-sessions guarda el interruptor en
# control-nexus/company-control; el dashboard lo sirve en el campo ADITIVO
# `company` de /api/model-routing/config. Con alibaba=false una petición de la
# compañía se sella (nada la lleva a Alibaba) y un `alibaba-*` explícito es 403.
# El resto de clientes no cambia.


def _policy(mod, cfg, data, requested="tooling"):
    async def config():
        return cfg
    mod._config = config
    return asyncio.run(mod.apply_company_policy(data, requested))


def _sin_gate(mod, raw):
    """company saneado sin claude_gate (DGX-1099), que se prueba en test_claude_account_filter."""
    out = dict(mod._sanitize(raw)["company"])
    assert out.pop("claude_gate") == mod.CLAUDE_GATE_OFF
    return out


def test_company_sanitize_solo_un_false_bool_apaga(router_mod):
    assert _sin_gate(router_mod, {}) == {
        "claude": True, "alibaba": True}
    assert _sin_gate(router_mod, {"company": {"alibaba": "false", "claude": 0}}) == {
        "claude": True, "alibaba": True}
    assert _sin_gate(router_mod, {"company": {"alibaba": False}}) == {
        "claude": True, "alibaba": False}
    assert _sin_gate(router_mod, {"company": ["basura"]}) == {
        "claude": True, "alibaba": True}
    assert _sin_gate(router_mod, {"company": {"bots_alibaba": True}}) == {
        "claude": True, "alibaba": True}
    assert router_mod.DEFAULT_CONFIG["company"] == {
        "claude": True, "alibaba": True}


def test_company_con_alibaba_permitido_no_toca_nada(router_mod):
    data = _company_data()
    assert _policy(router_mod, _cfg(company={"claude": True, "alibaba": True}), data) == (False, None)
    assert "disable_fallbacks" not in data
    # config vieja sin el campo: igual (fail-open al comportamiento anterior)
    data = _company_data()
    assert _policy(router_mod, _cfg(), data) == (False, None)
    assert "disable_fallbacks" not in data


def test_company_sin_alibaba_sella_la_peticion(router_mod):
    data = _company_data()
    assert _policy(router_mod, _cfg(company={"claude": True, "alibaba": False}), data) == (False, None)
    assert data["disable_fallbacks"] is True


def test_company_sin_alibaba_rechaza_un_alibaba_explicito(router_mod):
    for pedido in ("alibaba-explicito-a", "alibaba-explicito-b", "ALIBABA-explicito-c"):
        data = _company_data(model=pedido)
        denegada, detalle = _policy(router_mod, _cfg(company={"alibaba": False}), data, requested=pedido)
        assert denegada is True
        assert detalle["error"] == "company_alibaba_disabled"
        assert "disable_fallbacks" not in data


def test_sin_clase_company_el_interruptor_no_aplica(router_mod):
    for data in (_data(), _data(metadata={"headers": {"x-claude-class": "interactive"}}),
                 _data(model="alibaba-explicito-a")):
        assert _policy(router_mod, _cfg(company={"claude": False, "alibaba": False}), data,
                       requested=data["model"]) == (False, None)
        assert "disable_fallbacks" not in data


def test_company_sellada_no_se_reescribe_a_alibaba(router_mod):
    """El sello es lo que ya respeta el hook (mandato 4a): con alibaba=false, ni el
    plan explícito alibaba, ni un sticky ligado a alibaba, ni el re-bind por
    residente no-ready sacan a la compañía del local."""
    cfg = _cfg(sticky=True, instant_reject=True, local_slots=0, default_plan="alibaba",
               session_plans={SID: "alibaba"}, company={"claude": True, "alibaba": False})
    env = _Env(router_mod, cfg, bound="alibaba", inflight=99)
    data = _company_data()
    _policy(router_mod, cfg, data)
    env = _Env(router_mod, cfg, bound="alibaba", inflight=99)
    assert env.run(data, resident_ready=False) is False
    assert data["model"] == RESIDENT
    assert env.writes == []


def test_el_cto_de_hermes_conserva_alibaba_con_el_interruptor_apagado(router_mod):
    """SC-2504 (Dani, 16-10): el interruptor «Fallback Alibaba» corta el trabajo de la compañía, no al supervisor."""
    cfg = _cfg(company={"alibaba": False})
    cto = _data(model="alibaba-explicito-a", metadata={"headers": {"x-claude-class": "company", "X-Hermes-Profile": "cto"}})
    assert _policy(router_mod, cfg, cto, requested="alibaba-explicito-a") == (False, None)
    assert "disable_fallbacks" not in cto
    for otro in (_data(model="alibaba-explicito-a", metadata={"headers": {"x-claude-class": "company",
                                                                          "x-hermes-profile": "analista"}}),
                 _company_data(model="alibaba-explicito-a")):
        denegada, detalle = _policy(router_mod, cfg, otro, requested="alibaba-explicito-a")
        assert denegada is True and detalle["error"] == "company_alibaba_disabled"


def test_el_rol_it_de_la_compania_conserva_alibaba_con_el_interruptor_apagado(router_mod):
    """SC-6212 (Dani, 21-11): una Request de IT no espera; sin plaza en el local su sesión va a Alibaba aunque el
    interruptor de la compañía esté apagado. El resto de roles sigue rechazado y sellado."""
    cfg = _cfg(company={"alibaba": False})
    assert router_mod.COMPANY_ROL_SIEMPRE == frozenset({"it"})
    it = _data(model="alibaba-explicito-a", metadata={"headers": {"x-claude-class": "company", "X-Company-Rol": "it"}})
    assert _policy(router_mod, cfg, it, requested="alibaba-explicito-a") == (False, None)
    assert "disable_fallbacks" not in it
    it_v1 = {"model": "alibaba-explicito-a", "litellm_metadata": {"headers": {"x-claude-class": "company", "x-company-rol": "it"}}}
    assert _policy(router_mod, cfg, it_v1, requested="alibaba-explicito-a") == (False, None)
    for otro in ("developer", "security", ""):
        data = _data(model="alibaba-explicito-a", metadata={"headers": {"x-claude-class": "company", "x-company-rol": otro}})
        denegada, detalle = _policy(router_mod, cfg, data, requested="alibaba-explicito-a")
        assert denegada is True and detalle["error"] == "company_alibaba_disabled", otro


def test_company_policy_fail_open(router_mod):
    async def revienta():
        raise RuntimeError("panel caído")
    router_mod._config = revienta
    data = _company_data()
    assert asyncio.run(router_mod.apply_company_policy(data, "tooling")) == (False, None)
    assert "disable_fallbacks" not in data


def test_strip_params_llama_a_la_politica_de_la_compania(strip_src):
    """Justo tras la política de fallbacks por key, tolerando un módulo sin la
    función, y con 403 visible para el alibaba explícito."""
    i_key = strip_src.index("fallbacks_disabled = _apply_key_fallback_policy(data, user_api_key_dict)")
    i_pol = strip_src.index('getattr(session_router, "apply_company_policy", None)')
    i_sr = strip_src.index("session_router.apply_session_routing(")
    assert i_key < i_pol < i_sr
    bloque = strip_src[i_pol:i_pol + 600]
    assert "raise HTTPException(status_code=403, detail=_detail)" in bloque


def test_company_por_v1_messages_lee_litellm_metadata(router_mod):
    """23-09-2026, medido en vivo: en /v1/messages (LITELLM_METADATA_ROUTES de
    litellm) las cabeceras van a data["litellm_metadata"]["headers"]. Es la ruta
    de Claude Code entera: sin leerla, la compañía no se reconocía por ahí."""
    data = {"model": RESIDENT, "litellm_trace_id": SID,
            "litellm_metadata": {"headers": {"X-Claude-Class": "company"}}}
    assert router_mod._claude_class(data) == "company"
    assert _policy(router_mod, _cfg(company={"claude": True, "alibaba": False}), data) == (False, None)
    assert data["disable_fallbacks"] is True
    data = {"model": "alibaba-explicito-a", "litellm_metadata": {"headers": {"x-claude-class": "company"}}}
    denegada, detalle = _policy(router_mod, _cfg(company={"alibaba": False}), data, requested="alibaba-explicito-a")
    assert denegada is True and detalle["error"] == "company_alibaba_disabled"



# ── Sin esperas (23-09-2026): presupuesto único + cola de vLLM + desvío por petición ──


def test_cola_de_vllm_atascada_muda_la_sesion(router_mod):
    """Con pocas en vuelo pero la cola de vLLM atascada >= tolerancia, la sesión sale a
    Alibaba y se QUEDA allí (sticky): desviar petición a petición la dejaba fría en los
    dos lados (medido el 23-09: 22 % de acierto en Alibaba)."""
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=False, local_slots=16,
                                overflow_exempt=NADIE_EXENTO),
               inflight=3, stuck=True, bound="local", waiting=4)
    data = _company_data()
    assert env.run(data) is True
    assert data["model"] == OVERFLOW
    assert data["metadata"]["_session_routing_trigger"] == "cola"
    assert env.writes == [(SID, "alibaba")]


def test_cola_sin_dato_fresco_no_desvia(router_mod):
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=False, local_slots=16),
               inflight=3, stuck=None, bound="local")
    data = _company_data()
    assert env.run(data) is False
    assert data["model"] == RESIDENT


def test_lleno_marca_el_motivo(router_mod):
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=4),
               inflight=16, bound="local")
    data = _data()
    assert env.run(data) is True
    assert data["metadata"]["_session_routing_trigger"] == "lleno"
    assert data["metadata"]["_session_routing_reason"] == "instant_reject"


def test_cola_atascada_no_desvia_a_quien_no_tiene_valvula(router_mod):
    """Sin clase company e instant_reject apagado: ni con la cola atascada."""
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=False), inflight=1, stuck=True)
    data = _data()
    assert env.run(data) is False
    assert data["model"] == RESIDENT


def test_parse_vllm_gauges_suma_engines_y_filtra_modelo(router_mod):
    texto = "\n".join([
        "# HELP vllm:num_requests_waiting x",
        f'vllm:num_requests_waiting{{engine="0",model_name="{RESIDENT}"}} 2.0',
        f'vllm:num_requests_waiting{{engine="1",model_name="{RESIDENT}"}} 1.0',
        f'vllm:num_requests_running{{engine="0",model_name="{RESIDENT}"}} 9.0',
        'vllm:num_requests_waiting{engine="0",model_name="otro"} 50.0',
        f'vllm:num_requests_waiting_by_reason{{model_name="{RESIDENT}",reason="capacity"}} 7.0',
    ])
    assert router_mod._parse_vllm_gauges(texto, RESIDENT) == (3.0, 9.0)
    assert router_mod._parse_vllm_gauges("nada", RESIDENT) == (None, None)


@pytest.fixture
def fresh_mod(router_src):
    """Módulo recién cargado: _Env deja stubs en el módulo compartido (scope=module)."""
    saved = sys.modules.get("httpx")
    sys.modules["httpx"] = types.ModuleType("httpx")
    try:
        module = types.ModuleType("session_router_fresh")
        exec(compile(router_src, "session_router.py", "exec"), module.__dict__)
    finally:
        if saved is not None:
            sys.modules["httpx"] = saved
        else:
            sys.modules.pop("httpx", None)
    return module


def test_queue_stuck_cuenta_desde_que_la_cola_no_se_vacia(fresh_mod):
    m = fresh_mod
    tol = m.WAIT_TOLERANCE_SECONDS
    assert tol == 5.0
    assert m._queue_stuck(now=1.0) is None                       # sin lecturas: no actúa
    m._note_vllm_sample(2, 10, now=100.0)
    assert m._queue_stuck(now=100.0 + tol - 0.1) is False
    m._note_vllm_sample(1, 10, now=102.0)                        # sigue sin vaciarse
    assert m._queue_stuck(now=100.0 + tol) is True
    m._note_vllm_sample(0, 10, now=100.0 + tol + 1)              # se vació: se reinicia
    assert m._queue_stuck(now=100.0 + tol + 1) is False
    assert m._queue_stuck(now=100.0 + tol + 1 + m.VLLM_STALE_SECONDS + 1) is None  # dato viejo


def test_presupuesto_unico_cuenta_toda_la_familia_del_residente(fresh_mod):
    """El abliterado va al MISMO vLLM: cuenta contra el mismo presupuesto."""
    m = fresh_mod
    assert m.RESIDENT_FAMILY == frozenset({RESIDENT, RESIDENT + "-uncensored"})

    class T:
        def snapshot(self):
            return {"a": {"model": RESIDENT}, "b": {"model": RESIDENT + "-uncensored"},
                    "c": {"model": OVERFLOW}}

    # 25-09-2026: las otras réplicas salen de la última lectura del sondeo en
    # background (agregado del sidecar menos /local), no de una llamada síncrona.
    m._ensure_sidecar_poller = lambda: None
    m._sidecar_remote["rows"] = [
        {"request_id": "a", "model": RESIDENT},                  # ya contado (este pod)
        {"request_id": "x", "model": RESIDENT + "-uncensored"},  # otra réplica
        {"request_id": "y", "model": OVERFLOW},
    ]
    m._sidecar_remote["read_at"] = m.time.monotonic()
    assert asyncio.run(m._inflight_resident(T())) == 3

    # Lectura vieja => solo este pod (fail-open, como con el sidecar mudo).
    m._sidecar_remote["read_at"] = m.time.monotonic() - m.SIDECAR_STALE_SECONDS - 1
    assert asyncio.run(m._inflight_resident(T())) == 2


def test_sondeo_del_sidecar_resta_las_filas_de_este_pod(fresh_mod, monkeypatch):
    """Una vuelta del sondeo: remoto = agregado menos /local del mismo ciclo."""
    m = fresh_mod

    class Resp:
        def __init__(self, rows):
            self.rows = rows

        def raise_for_status(self):
            return None

        def json(self):
            return {"active": self.rows}

    class Cli:
        def __init__(self, *a, **k):
            pass

        async def get(self, url, **k):
            if url == m.SIDECAR_LOCAL_URL:
                return Resp([{"request_id": "a", "model": RESIDENT}])
            return Resp([
                {"request_id": "a", "model": RESIDENT},
                {"request_id": "x", "model": RESIDENT},
            ])

    class Stop(Exception):
        pass

    async def stop(*a, **k):
        raise Stop()

    monkeypatch.setattr(m.httpx, "AsyncClient", Cli, raising=False)
    monkeypatch.setattr(m.asyncio, "sleep", stop)
    with pytest.raises(Stop):
        asyncio.run(m._poll_sidecar_forever())
    assert [r["request_id"] for r in m._sidecar_remote["rows"]] == ["x"]
    assert m._sidecar_remote["read_at"] is not None




# ── Afinidad sin id de sesión (23-09-2026): opencode/hermes no mandan id estable ──


def _conv(first_user="haz X", extra=0, marca=False):
    sistema = {"type": "text", "text": "eres opencode"}
    if marca:
        sistema["cache_control"] = {"type": "ephemeral"}
    msgs = [{"role": "system", "content": [sistema]}, {"role": "user", "content": first_user}]
    for i in range(extra):
        msgs += [{"role": "assistant", "content": f"paso {i}"}, {"role": "user", "content": f"resultado {i}"}]
    return {"model": RESIDENT, "messages": msgs, "metadata": {"user_api_key_alias": "opencode"}}


def test_llave_de_afinidad_estable_en_toda_la_conversacion(fresh_mod):
    k1 = fresh_mod._prefix_affinity_key(_conv(extra=0))
    k2 = fresh_mod._prefix_affinity_key(_conv(extra=3))
    k3 = fresh_mod._prefix_affinity_key(_conv(extra=3, marca=True))   # cache_control movido
    assert k1 and k1.startswith("pfx-") and k1 == k2 == k3


def test_llave_de_afinidad_distingue_conversaciones_y_clientes(fresh_mod):
    a = fresh_mod._prefix_affinity_key(_conv("tarea A"))
    b = fresh_mod._prefix_affinity_key(_conv("tarea B"))
    c = _conv("tarea A"); c["metadata"] = {"user_api_key_alias": "hermes"}
    assert a != b and a != fresh_mod._prefix_affinity_key(c)


def test_llave_de_afinidad_forma_rara_es_none(fresh_mod):
    assert fresh_mod._prefix_affinity_key({"messages": "x"}) is None
    assert fresh_mod._prefix_affinity_key({}) is None


def test_sin_sid_el_desborde_vincula_por_la_llave_de_afinidad(router_mod):
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=2), inflight=14)
    data = _conv()
    assert env.run(data) is True
    assert len(env.writes) == 1 and env.writes[0][0].startswith("pfx-") and env.writes[0][1] == "alibaba"


def test_con_sid_manda_el_sid(router_mod):
    env = _Env(router_mod, _cfg(sticky=True, instant_reject=True, local_slots=2), inflight=14)
    data = _conv(); data["litellm_trace_id"] = SID
    env.run(data)
    assert env.writes == [(SID, "alibaba")]


# ── Interruptores «Fallbacks a Alibaba» (25-09-2026) ─────────────────────────
# Panel /inferencia (tarjeta ALIBABA · TOKEN PLAN) -> campo aditivo `alibaba` de
# /api/model-routing/config. Este módulo aplica `overflow` y expone los cuatro a
# strip_params por alibaba_switches().

ALIBABA_ON = {"router_fallback": True, "tooling_fallback": True,
              "demos_fallback": True, "overflow": True}


def test_alibaba_sanitize_solo_un_false_bool_apaga(router_mod):
    assert router_mod._sanitize({})["alibaba"] == ALIBABA_ON
    assert router_mod._sanitize({"alibaba": "off"})["alibaba"] == ALIBABA_ON
    assert router_mod._sanitize({"alibaba": {"overflow": 0, "router_fallback": "false"}})["alibaba"] == ALIBABA_ON
    assert router_mod._sanitize({"alibaba": {"overflow": False}})["alibaba"] == {**ALIBABA_ON, "overflow": False}
    assert router_mod.DEFAULT_CONFIG["alibaba"] == ALIBABA_ON


@pytest.mark.parametrize("cfg,company", [
    (_cfg(sticky=True, instant_reject=True, local_slots=0), False),
    (_cfg(default_plan="alibaba"), False),
    (_cfg(session_plans={SID: "alibaba"}), False),
    (_cfg(sticky=True, local_slots=0, company={"claude": True, "alibaba": True}), True),
])
def test_overflow_apagado_no_reescribe_por_ningun_camino(router_mod, cfg, company):
    env = _Env(router_mod, {**cfg, "alibaba": {**ALIBABA_ON, "overflow": False}}, inflight=99)
    data = _company_data() if company else _data()
    assert env.run(data) is False
    assert data["model"] == RESIDENT
    assert "_session_routing_rerouted" not in data["metadata"]
    assert all(v != "alibaba" for _, v in env.writes)


def test_overflow_encendido_sigue_como_antes(router_mod):
    env = _Env(router_mod, {**_cfg(session_plans={SID: "alibaba"}), "alibaba": ALIBABA_ON}, inflight=0)
    data = _data()
    assert env.run(data) is True
    assert data["model"] == OVERFLOW


def test_alibaba_switches_lee_la_cache_y_hace_fail_open(router_mod):
    async def cfg_off():
        return router_mod._sanitize({"alibaba": {"router_fallback": False}})

    async def boom():
        raise RuntimeError("caída")

    anterior = router_mod._config
    try:
        router_mod._config = cfg_off
        assert asyncio.run(router_mod.alibaba_switches()) == {**ALIBABA_ON, "router_fallback": False}
        router_mod._config = boom
        assert asyncio.run(router_mod.alibaba_switches()) == ALIBABA_ON
    finally:
        router_mod._config = anterior


def test_strip_params_aplica_los_interruptores(strip_src):
    """Los tres de strip_params: demos vacía la lista por key, router estampa
    el grafo sin destinos alibaba-* (sin sellar: el desborde tiene su propio
    interruptor; test_router_fallback_switch_contract) y tooling pasa
    base_fallbacks=() a la resolución del residente."""
    assert 'getattr(session_router, "alibaba_switches", None)' in strip_src
    assert 'not _alibaba_sw["demos_fallback"]' in strip_src
    i = strip_src.index('if not _alibaba_sw["router_fallback"] and "fallbacks" not in data:')
    stamp = strip_src[i:].split("\n")[2].strip()
    assert stamp == 'data["fallbacks"] = _fallbacks_sin_alibaba(getattr(llm_router, "fallbacks", None))'
    assert "disable_fallbacks" not in stamp
    assert 'base_fallbacks=None if _alibaba_sw["tooling_fallback"] else ()' in strip_src


# ── Válvula de presupuesto KV por sesión (27-09-2026, precedencia 4b/4c) ─────
# local_slots cuenta peticiones EN VUELO; las sesiones ociosas con prefijo
# grande no cuentan y vLLM las expulsa del LRU (thrash: al volver re-prefrían
# frías). El presupuesto cuenta TOKENOS por sesión viva contra un PORCENTAJE
# de la capacidad del motor (vllm:cache_config_info, descubierta en runtime).
# Capacity 1.000.000 y pct 85 => límite 850.000 en los tests de abajo.


def _big_msg(tokens):
    """messages cuyo prompt estimado sale ~tokens (chars/3,5 + claves del dict)."""
    return [{"role": "user", "content": "a" * int(tokens * 3.5)}]


def test_kv_nueva_sesion_que_cabe_se_queda_local(router_mod):
    env = _Env(router_mod, _cfg(sticky=True), kv_cap=1_000_000, kv_total=100_000)
    data = _data(messages=_big_msg(50_000))
    assert env.run(data) is False
    assert data["model"] == RESIDENT
    assert env.writes == [(SID, "local")]
    assert len(env.ledger) == 1 and abs(env.ledger[0][1] - 50_000) < 200


def test_kv_nueva_sesion_que_no_cabe_nace_en_alibaba(router_mod):
    env = _Env(router_mod, _cfg(sticky=True), kv_cap=1_000_000, kv_total=820_000)
    data = _data(messages=_big_msg(50_000))
    assert env.run(data) is True
    assert data["model"] == OVERFLOW
    assert data["metadata"]["_session_routing_rerouted"] is True
    assert data["metadata"]["_session_routing_reason"] == "kv_budget"
    assert data["metadata"]["_session_routing_trigger"] == "presupuesto"
    assert env.writes == [(SID, "alibaba")]
    assert env.albind_touches == [SID]


def test_kv_capacidad_desconocida_fail_open(router_mod):
    """Sin vllm:cache_config_info (motor sin arrancar, modelo sin métrico):
    la válvula está APAGADA — con la suma desbordada la sesión sigue local
    (comportamiento anterior, fail-open)."""
    env = _Env(router_mod, _cfg(sticky=True), kv_cap=None, kv_total=999_000)
    data = _data(messages=_big_msg(50_000))
    assert env.run(data) is False
    assert data["model"] == RESIDENT


def test_kv_sin_suma_fresca_no_actua(router_mod):
    """Capacidad conocida pero HASH sin lectura buena (sondeo caído, Valkey
    mudo): válvula apagada, la sesión entra igual."""
    env = _Env(router_mod, _cfg(sticky=True), kv_cap=1_000_000, kv_total=None)
    data = _data(messages=_big_msg(50_000))
    assert env.run(data) is False
    assert data["model"] == RESIDENT


def test_kv_el_porcentaje_manda_no_un_numero_fijo(router_mod):
    """Misma cuenta que el test de desborde, con kv_budget_pct=95: el límite
    sube de 850.000 a 950.000 y la sesión cabe. El presupuesto es un
    PORCENTAJE de la capacidad descubierta: al cambiar el residente cambia
    la cache y el límite se recalcula solo."""
    env = _Env(router_mod, _cfg(sticky=True, kv_budget_pct=95),
               kv_cap=1_000_000, kv_total=820_000)
    data = _data(messages=_big_msg(50_000))
    assert env.run(data) is False
    assert data["model"] == RESIDENT


def test_kv_no_expulsa_una_sesion_ya_ligada_a_local(router_mod):
    """Precedencia 4b: la válvula decide SOLO sesiones nuevas. Una ligada a
    local con el presupuesto desbordado sigue en local (desalojar su prefijo
    caliente es justo el thrash que se quiere evitar; expulsarla la traería
    fría a ella y a quien entre)."""
    env = _Env(router_mod, _cfg(sticky=True), bound="local",
               kv_cap=1_000_000, kv_total=820_000)
    data = _data(messages=_big_msg(50_000))
    assert env.run(data) is False
    assert data["model"] == RESIDENT
    assert env.writes == [(SID, "local")]


def test_kv_bot_umbral_bajo_interactivo_alto(router_mod):
    """Prioridad 3: el interactivo va primero. Suma viva 700.000 de 1.000.000
    (70 %): bajo bot_budget_pct=60 el bot (key hermes-batch) no cabe y nace en
    Alibaba; la sesión interactiva (opencode) cabe bajo kv_budget_pct=85."""
    cfg = _cfg(sticky=True)
    env = _Env(router_mod, cfg, kv_cap=1_000_000, kv_total=700_000)
    data = _data(metadata={"user_api_key_alias": "hermes-batch"}, messages=_big_msg(50_000))
    assert env.run(data) is True
    assert data["model"] == OVERFLOW
    env = _Env(router_mod, cfg, kv_cap=1_000_000, kv_total=700_000)
    data = _data(metadata={"user_api_key_alias": "opencode-20260630-local"},
                 messages=_big_msg(50_000))
    assert env.run(data) is False
    assert data["model"] == RESIDENT


def test_kv_company_es_bot_por_clase(router_mod):
    """Sin exención, la clase company cuenta como bot (umbral bajo) aunque su
    key alias sea claude-atlantic-compania (la clase manda sobre el alias)."""
    env = _Env(router_mod, _cfg(sticky=True, overflow_exempt=NADIE_EXENTO),
               kv_cap=1_000_000, kv_total=700_000)
    data = _company_data(messages=_big_msg(50_000))
    assert env.run(data) is True
    assert data["model"] == OVERFLOW


def test_kv_exenta_no_pasa_por_la_valvula(router_mod):
    """overflow_exempt = no desborda por CAPACIDAD, y el presupuesto ES
    capacidad: la exenta encola en el residente con el presupuesto desbordado."""
    env = _Env(router_mod, _cfg(sticky=True), kv_cap=1_000_000, kv_total=820_000)
    data = _company_data(messages=_big_msg(50_000))
    assert env.run(data) is False
    assert data["model"] == RESIDENT


@pytest.mark.parametrize("respaldo", ["alibaba-ds41f1214", "claude-sonnet-5-6"])
def test_flash_retorna_sin_compactar_ni_esperar_y_sin_contaminar_el_cuerpo(fresh_mod, respaldo):
    m = fresh_mod
    m.use_valve_profile({"effective_mode": "llm-ds"})
    cfg = _cfg(sticky=True, local_flash_modelo=respaldo, local_slots=16,
               claude_accounts={"orca-atlantic": [{"id": "test"}]})
    e = _Env(m, cfg, bound="alibaba", kv_born=time.time(), kv_cap=1_000_000,
             kv_total=100_000, up=(DS_METRICS,), inflight=15)
    m._note_vllm_sample(0, 15)
    m._flash_guardar = lambda *a: pytest.fail("no se ha servido el respaldo")
    data = _data(model=DS, messages=_big_msg(150_000), max_tokens=200000, api_base="local",
                 proxy_server_request={"headers": {"user-agent": "claude-cli/1"}},
                 metadata={"user_api_key_alias": "orca-atlantic"})
    original = dict(data, metadata=dict(data["metadata"]))
    vistos = []

    async def admitir(candidato, info):
        vistos.append(candidato["model"])
        assert info["est"] > 30000 and info["model"] == DS
        assert not e.writes and not e.albind_touches
        return True

    assert not asyncio.run(m.apply_session_routing(data, DS, pedido="local-flash", admitir=admitir))
    assert vistos == [respaldo] and data == original
    assert e.writes == [(SID, "local")] and e.albind_clears == [SID] and len(e.ledger) == 1


@pytest.mark.parametrize("pedido,over,sellada", [
    (None, {}, False), ("local-flash", {"default_plan": "alibaba"}, False),
    ("local-flash", {"session_plans": {SID: "alibaba"}}, False),
    ("local-flash", {"session_plans": {SID: "local"}}, False), ("local-flash", {}, True),
])
def test_flash_no_compite_por_planes_ni_selladas_ni_modelo_directo(fresh_mod, pedido, over, sellada):
    m = fresh_mod
    _Env(m, _cfg(sticky=True, **over), bound="alibaba", kv_born=time.time())
    data = _data(messages=_big_msg(100_000), disable_fallbacks=sellada)
    async def prohibido(*args):
        pytest.fail("no es desvio automatico")
    asyncio.run(m.apply_session_routing(data, RESIDENT, pedido=pedido, admitir=prohibido))
    assert (data["model"] == RESIDENT) == (sellada or bool(over.get("session_plans", {}).get(SID) == "local"))


def test_retorno_local_tras_compactacion(router_mod):
    """4c(a): sesión ligada a Alibaba cuyo prompt actual es pequeño
    (compactó: <= return_max_tokens=30.000) y cabe => vuelve al residente,
    renueva el binding a local, borra el reloj de nacimiento y se anota en
    el HASH."""
    env = _Env(router_mod, _cfg(sticky=True), bound="alibaba",
               kv_cap=1_000_000, kv_total=100_000)
    data = _data(messages=_big_msg(10_000))
    assert env.run(data) is False
    assert data["model"] == RESIDENT
    assert env.writes == [(SID, "local")]
    assert env.albind_clears == [SID]
    assert len(env.ledger) == 1


def test_retorno_bloqueado_por_presupuesto(router_mod):
    """Compactó, pero ya no cabe (845.000 vivos + 10.000 > 850.000): sigue en
    Alibaba. El retorno respeta el mismo presupuesto que la admisión."""
    env = _Env(router_mod, _cfg(sticky=True), bound="alibaba",
               kv_cap=1_000_000, kv_total=845_000)
    data = _data(messages=_big_msg(10_000))
    assert env.run(data) is True
    assert data["model"] == OVERFLOW
    assert env.writes == [(SID, "alibaba")]


def test_retorno_local_por_tiempo(router_mod):
    """4c(c): prompt grande (150.000 > return_max) PERO nació en Alibaba hace
    >= alibaba_return_after_s (3.600 s) y cabe => vuelve. Se mide desde el
    NACIMIENTO (albind), no desde la última actividad."""
    env = _Env(router_mod, _cfg(sticky=True), bound="alibaba",
               kv_cap=1_000_000, kv_total=100_000, kv_born=time.time() - 3700)
    data = _data(messages=_big_msg(150_000))
    assert env.run(data) is False
    assert data["model"] == RESIDENT
    assert env.writes == [(SID, "local")]
    assert env.albind_clears == [SID]


def test_gran_recien_ligada_no_vuelve_a_medio_rollo(router_mod):
    """El caso que motivó el cambio: sesión de 150.000 en Alibaba, pausa de
    2 min, TTL alibaba ya NO la devuelve (antes: 300 s y vuelta a empezar
    fría). Ni compactada ni temporizada => sigue en Alibaba."""
    env = _Env(router_mod, _cfg(sticky=True), bound="alibaba",
               kv_cap=1_000_000, kv_total=100_000, kv_born=time.time() - 120)
    data = _data(messages=_big_msg(150_000))
    assert env.run(data) is True
    assert data["model"] == OVERFLOW
    assert env.writes == [(SID, "alibaba")]
    assert env.albind_touches == [SID]  # renueva el TTL del nacimiento, no el valor


def test_default_plan_alibaba_no_autoretorna(router_mod):
    """default_plan=alibaba es orden del operador: la regla de retorno no la
    deshace (criterio igual que el de exentos)."""
    env = _Env(router_mod, _cfg(sticky=True, default_plan="alibaba"), bound="alibaba",
               kv_cap=1_000_000, kv_total=100_000)
    data = _data(messages=_big_msg(10_000))
    assert env.run(data) is True
    assert data["model"] == OVERFLOW


def test_retorno_respeta_residente_no_ready(router_mod):
    """Sin residente no hay retorno: volver a local sería un 503 seguro; la
    ruta de disponibilidad (rebind_alibaba) manda."""
    env = _Env(router_mod, _cfg(sticky=True), bound="alibaba",
               kv_cap=1_000_000, kv_total=100_000)
    data = _data(messages=_big_msg(10_000))
    assert env.run(data, resident_ready=False) is True
    assert data["model"] == OVERFLOW


@pytest.mark.parametrize("raw,esperado", [
    ({}, {"kv_budget_pct": 85, "bot_budget_pct": 60, "session_idle_s": 600,
          "return_max_tokens": 30000, "alibaba_return_after_s": 600,
          "bot_keys": ["hermes-batch", "aurora-rca", "brain"]}),
    ({"kv_budget_pct": "85"}, {"kv_budget_pct": 85}),   # string => default
    ({"kv_budget_pct": True}, {"kv_budget_pct": 85}),   # bool => default
    ({"kv_budget_pct": 0}, {"kv_budget_pct": 85}),      # fuera de rango
    ({"kv_budget_pct": 95, "bot_budget_pct": 40}, {"kv_budget_pct": 95, "bot_budget_pct": 40}),
    ({"session_idle_s": 3600}, {"session_idle_s": 3600}),
    ({"session_idle_s": 10**9}, {"session_idle_s": 600}),
    ({"bot_keys": ["Hermes", " aurora-rca ", 5]}, {"bot_keys": ["aurora-rca", "hermes"]}),
    # no-lista => default (los bots conocidos), NUNCA vacía: vacía significaría
    # "nadie es bot" guardado a propósito desde el panel.
    ({"bot_keys": "hermes"}, {"bot_keys": ["hermes-batch", "aurora-rca", "brain"]}),
    ({"bot_keys": []}, {"bot_keys": []}),               # lista vacía legítima
])
def test_kv_sanitize_formas(router_mod, raw, esperado):
    cfg = router_mod._sanitize(raw)
    for key, value in esperado.items():
        assert cfg[key] == value, (key, cfg[key], value)


def test_kv_sanitize_defaults_explicitos(router_mod):
    cfg = router_mod._sanitize({})
    assert cfg["kv_budget_pct"] == router_mod.DEFAULT_KV_BUDGET_PCT == 85
    assert cfg["bot_budget_pct"] == router_mod.DEFAULT_BOT_BUDGET_PCT == 60
    assert cfg["session_idle_s"] == router_mod.DEFAULT_SESSION_IDLE_S == 600
    assert cfg["return_max_tokens"] == router_mod.DEFAULT_RETURN_MAX_TOKENS == 30000
    assert cfg["alibaba_return_after_s"] == router_mod.DEFAULT_ALIBABA_RETURN_AFTER_S == 600
    assert cfg["bot_keys"] == list(router_mod.DEFAULT_BOT_KEYS)
    assert router_mod.DEFAULT_CONFIG["kv_budget_pct"] == 85


def test_parse_cache_capacity_desde_metrics(fresh_mod):
    """vllm:cache_config_info es un gauge-INFO: el valor es 1.0 y la capacidad
    vive en los LABELS (num_gpu_blocks × block_size). Formato verificado contra
    el head del residente (27-09)."""
    texto = "\n".join([
        "# HELP vllm:cache_config_info Information of the LLMEngine CacheConfig",
        "# TYPE vllm:cache_config_info gauge",
        'vllm:cache_config_info{block_size="16",cache_dtype="auto",gpu_memory_cache_size_bytes="0",'
        'num_cpu_blocks="0",num_gpu_blocks="173451",some_other="x"} 1.0',
        f'vllm:num_requests_waiting{{model_name="{RESIDENT}"}} 2.0',
    ])
    assert fresh_mod._parse_cache_capacity(texto) == 173451 * 16
    assert fresh_mod._parse_cache_capacity("") is None
    assert fresh_mod._parse_cache_capacity('vllm:cache_config_info{num_gpu_blocks="None",block_size="16"} 1.0') is None
    # varias líneas (varios engines): la mayor
    doble = texto + "\n" + 'vllm:cache_config_info{block_size="16",num_gpu_blocks="1000"} 1.0'
    assert fresh_mod._parse_cache_capacity(doble) == 173451 * 16


def test_parse_cache_capacity_etiqueta_exacta_manda_sobre_el_producto(fresh_mod):
    """Línea REAL del head híbrido (28-09): kv_cache_size_tokens="2775211" es el
    número del log de arranque; num_gpu_blocks × block_size daría 1895 × 1664 =
    3,153,280 (+14 %: el estado Mamba come cache). La etiqueta exacta manda, y
    el guard `(?<![a-z_])block_size` no puede pescar mamba_block_size="16"."""
    linea = ('vllm:cache_config_info{_block_size_resolved="True",block_size="1664",'
             'cache_dtype="fp8_e4m3",kv_cache_size_tokens="2775211",'
             'mamba_block_size="16",num_cpu_blocks="None",num_gpu_blocks="1895",'
             'num_gpu_blocks_override="None",user_specified_block_size="False"} 1.0')
    assert fresh_mod._parse_cache_capacity(linea) == 2775211
    # sin la etiqueta (vLLM viejo), el producto sigue valiendo y mamba no engaña
    vieja = ('vllm:cache_config_info{block_size="1664",mamba_block_size="16",'
             'num_gpu_blocks="1895"} 1.0')
    assert fresh_mod._parse_cache_capacity(vieja) == 1895 * 1664


def test_sondeo_de_vllm_alimenta_la_capacidad(router_src):
    """La capacidad se descubre en el MISMO sondeo de /metrics que lee la cola
    (cero I/O extra) y con último-bueno: sin sondeo nuevo la válvula sigue
    decidiendo con el último valor conocido."""
    assert "_parse_cache_capacity(response.text)" in router_src
    assert '_kv_capacity["tokens"] = capacity' in router_src


def test_el_sondeo_suma_cola_y_capacidad_sobre_los_dos_backends(fresh_mod):
    """DGX-852: el residente es 2 + 1 y la valvula decide sobre el POOL.

    Un ciclo con las DOS URL contestando = suma de colas y suma de KV. Con una
    caida se suma SIN esa y el ciclo sigue (un motor muerto no puede apagar el
    sondeo del otro); sin ninguna no se anota nada (ultimo-bueno), que es lo que
    impide que un rollout desvie trafico a Alibaba por falta de datos. Que la
    capacidad baje a la del motor que contesta es la direccion segura: a un
    backend que no publica /metrics no le mandas contexto nuevo.
    """
    m = fresh_mod
    assert len(m.VLLM_METRICS_URLS) == 2, m.VLLM_METRICS_URLS
    tp2, tp1 = m.VLLM_METRICS_URLS

    def cuerpo(waiting, running, kv):
        return (
            f'vllm:num_requests_waiting{{model_name="{m.VLLM_MODEL_NAME}"}} {waiting}\n'
            f'vllm:num_requests_running{{model_name="{m.VLLM_MODEL_NAME}"}} {running}\n'
            f'vllm:cache_config_info{{kv_cache_size_tokens="{kv}"}} 1.0\n'
        )

    class Resp:
        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            pass

    class Cliente:
        def __init__(self, paginas):
            self.paginas = paginas

        async def get(self, url):
            if url not in self.paginas:
                raise ConnectionError("backend caido")
            return Resp(self.paginas[url])

    asyncio.run(m._poll_vllm_once(
        Cliente({tp2: cuerpo(4, 10, 3200000), tp1: cuerpo(1, 5, 1000000)})))
    assert m._vllm_queue["waiting"] == 5.0
    assert m._vllm_queue["running"] == 15.0
    assert m._kv_capacity["tokens"] == 4200000
    # DGX-974: ademas de la suma, la lectura de CADA motor (cola, en marcha).
    assert m._vllm_by_url[tp2][:2] == (4.0, 10.0)
    assert m._vllm_by_url[tp1][:2] == (1.0, 5.0)

    asyncio.run(m._poll_vllm_once(Cliente({tp2: cuerpo(2, 8, 3200000)})))
    assert m._vllm_queue["waiting"] == 2.0
    assert m._kv_capacity["tokens"] == 3200000

    antes = m._vllm_queue["waiting"]
    asyncio.run(m._poll_vllm_once(Cliente({})))
    assert m._vllm_queue["waiting"] == antes == 2.0
    assert m._kv_capacity["tokens"] == 3200000


def test_estimacion_prompt_tokens(fresh_mod):
    m = fresh_mod
    data = {"messages": [{"role": "user", "content": "x" * 3500}]}
    assert abs(m._estimate_prompt_tokens(data) - 1000) <= 20
    assert m._estimate_prompt_tokens({"model": RESIDENT}) is None       # sin body
    assert m._estimate_prompt_tokens("no-dict") is None
    # adjuntos base64: no cuentan sus caracteres (sus tokens no salen de ahí)
    con_media = {"messages": [{"role": "user", "content": [
        {"type": "text", "text": "hola"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 5000}},
    ]}]}
    assert m._estimate_prompt_tokens(con_media) < 50
    # chars_per_token aprendido del tracker (por alias): 7 chars/token => la mitad
    class Tracker:
        def cpc_for(self, alias):
            return 7.0
    assert abs(m._estimate_prompt_tokens(data, Tracker()) - 500) <= 15


def test_sessions_aggregate_suma_vivas_y_poda(fresh_mod):
    m = fresh_mod
    now = 1_000_000.0
    raw = {
        "viva1": json.dumps({"t": 100, "ts": now - 10}),
        "viva2": json.dumps({"t": 200, "ts": now - 590}),
        "ociosa": json.dumps({"t": 999, "ts": now - 601}),   # fuera de idle: no suma, no poda
        "muerta": json.dumps({"t": 50, "ts": now - 4000}),   # fuera de prune: poda
        "rota": "no-es-json",                                # basura: poda
    }
    total, n, stale = m._sessions_aggregate(raw, now=now, idle_s=600)
    assert total == 300 and n == 2
    assert sorted(stale) == ["muerta", "rota"]
    assert m._sessions_aggregate({}, now=now) == (0, 0, [])


def test_albind_setnx_conserva_el_nacimiento(fresh_mod, monkeypatch):
    """SETNX: la primera ligada escribe el nacimiento; las siguientes solo
    empujan el TTL (EXPIRE) — el valor NO se toca (se mide desde el
    nacimiento, no desde la última petición)."""
    m = fresh_mod
    llamadas = []

    creadas = set()

    class Cli:
        async def set(self, key, value, ex=None, nx=None):
            llamadas.append(("set", key, value, ex, nx))
            # semántica SETNX real: la primera crea, luego existe => False
            if key in creadas:
                return False
            creadas.add(key)
            return True

        async def expire(self, key, seconds):
            llamadas.append(("expire", key, seconds))

        async def delete(self, key):
            llamadas.append(("delete", key))

        async def get(self, key):
            llamadas.append(("get", key))
            return "123.5"

    async def redis():
        return Cli()

    monkeypatch.setattr(m, "_redis", redis)
    asyncio.run(m._albind_touch_bg("s1"))          # crea (SETNX)
    asyncio.run(m._albind_touch_bg("s1"))          # existe => solo EXPIRE
    asyncio.run(m._albind_clear_bg("s1"))
    assert asyncio.run(m._albind_get("s1")) == 123.5
    clave = m.ALBIND_KEY_PREFIX + "s1"
    assert llamadas[0][:1] == llamadas[1][:1] == ("set",) and llamadas[0][1] == clave
    assert llamadas[0][3] == llamadas[1][3] == m.ALBIND_TTL_SECONDS and llamadas[0][4] is True
    # el nacimiento NO se sobreescribe: la segunda pasada empuja TTL con EXPIRE
    assert llamadas[2] == ("expire", clave, m.ALBIND_TTL_SECONDS)
    assert llamadas[3] == ("delete", clave)
    assert llamadas[4] == ("get", clave)


def test_escritura_del_hash_de_sesiones(fresh_mod, monkeypatch):
    """La anotación de consumo es un HSET al HASH con {t, ts} (sin contadores:
    mandato 1 relajado a HASH con poda por lectura, ver cabecera)."""
    m = fresh_mod
    escritas = []

    class Cli:
        async def hset(self, key, field, value):
            escritas.append((key, field, json.loads(value)))

    async def redis():
        return Cli()

    monkeypatch.setattr(m, "_redis", redis)
    asyncio.run(m._sessions_write_bg("s9", 12345))
    assert escritas[0][0] == m.SESSIONS_HASH_KEY == "session-router:sessions"
    assert escritas[0][1] == "s9"
    assert escritas[0][2]["t"] == 12345 and escritas[0][2]["ts"] > 0


def test_anotada_la_plan_local_exlicita(router_mod):
    """Un plan EXPLÍCITO local ocupa cache igual que cualquier sesión: se
    anota en el HASH (su binding sticky NO se escribe)."""
    env = _Env(router_mod, _cfg(sticky=True, session_plans={SID: "local"}),
               kv_cap=1_000_000, kv_total=100_000)
    data = _data(messages=_big_msg(50_000))
    assert env.run(data) is False
    assert data["model"] == RESIDENT
    assert env.writes == []            # sticky solo para sesiones de plan default
    assert len(env.ledger) == 1        # pero el consumo se anota


# DGX-2264 C10 (16-12-2026, Dani): la válvula de hueco/cola y el presupuesto KV siguen al perfil del árbitro.
DS = "deepseek-v41-flash"
DS_METRICS = "http://deepseek-v41-flash.llm.svc.cluster.local:8000/metrics"


@pytest.mark.parametrize("deployment", ["litellm", "litellm-reserva"])
def test_cola_desplegada_llm_ds(docs, deployment, monkeypatch, request):
    dep = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == deployment)
    proxy = next(c for c in dep["spec"]["template"]["spec"]["containers"] if c["name"] == "litellm")
    env = {e["name"]: e.get("value") for e in proxy["env"]}
    for key in ("SESSION_ROUTER_QUEUE_SLOTS", "SESSION_ROUTER_WAIT_TOLERANCE_S"):
        monkeypatch.setenv(key, env[key])
    # El hook lee las variables al importar, igual que al arrancar el pod.
    m = request.getfixturevalue("fresh_mod")
    m.use_valve_profile({"effective_mode": "llm-ds"})
    assert (m.QUEUE_SLOTS, m.WAIT_TOLERANCE_SECONDS) == (8, 20)
    cfg = _cfg(instant_reject=True, local_slots=16)
    for inflight, waiting, stuck, desvia in (
        (23, 0, False, False), (24, 0, False, True),
        (16, 7, True, False), (16, 8, True, True), (16, 8, False, False),
    ):
        router = _Env(m, cfg, inflight=inflight, waiting=waiting, stuck=stuck, up=(DS_METRICS,))
        assert router.run(_data(model=DS)) is desvia, (inflight, waiting, stuck)


def test_la_valvula_sigue_al_perfil_del_arbitro(fresh_mod):
    m = fresh_mod
    qwen = (m.RESIDENT_FAMILY, m.VLLM_METRICS_URLS, m.VLLM_MODEL_NAME, m.VLLM_SLOTS)
    assert m.RESIDENT_FAMILY == frozenset({RESIDENT, RESIDENT + "-uncensored"})

    m._note_vllm_sample(3, 10, now=100.0)
    m._kv_capacity.update(tokens=2775211, read_at=100.0)
    m.use_valve_profile({"effective_mode": "llm-ds", "desired_mode": "llm-ds", "phase": "ready"})
    assert m.RESIDENT_FAMILY == frozenset({DS, DS + "-uncensored"})
    assert m.VLLM_METRICS_URLS == (DS_METRICS,)
    assert m.VLLM_MODEL_NAME == "deepseek-v4.1-flash"
    assert m.VLLM_SLOTS == (16,)
    # las lecturas del qwen38 no valen para DeepSeek: sin dato la válvula no actúa
    assert m._queue_stuck(now=100.0) is None
    assert m._kv_capacity["tokens"] is None
    # cada gemelo es el de su modelo
    assert m.RESIDENT_TWINS[DS] == "alibaba-ds41f1214"

    # sin lectura del árbitro o con un perfil sin válvula: se queda donde estaba
    m.use_valve_profile(None)
    assert m.VLLM_METRICS_URLS == (DS_METRICS,)

    # INFRA-2075: el EXL3 tiene 4 plazas, gauges de TensorFold y su gemelo DeepSeek; el abliterado sin gemelo.
    m.use_valve_profile({"effective_mode": "creative"})
    assert m.RESIDENT_FAMILY == frozenset({"deepseek-v41-flash-exl3", "deepseek-v41-flash-exl3-uncensored"})
    assert m.VLLM_SLOTS == (4,)
    cuerpo = "tensorfold:requests_running 4.0\ntensorfold:requests_waiting 1.0\n"
    assert m._parse_vllm_gauges(cuerpo) == (1.0, 4.0)
    assert m.RESIDENT_TWINS["deepseek-v41-flash-exl3"] == "alibaba-ds41f1214"
    assert "deepseek-v41-flash-exl3-uncensored" not in m.RESIDENT_TWINS

    m.use_valve_profile({"effective_mode": "llm-tp"})
    assert (m.RESIDENT_FAMILY, m.VLLM_METRICS_URLS, m.VLLM_MODEL_NAME, m.VLLM_SLOTS) == qwen


def test_con_llm_ds_el_sondeo_lee_el_metrics_de_deepseek(fresh_mod):
    """Cuerpo con la forma del /metrics del motor spark-ds41f medido el 16-12 (engine, model_name servido)."""
    m = fresh_mod
    m.use_valve_profile({"effective_mode": "llm-ds"})
    cuerpo = (
        'vllm:num_requests_running{engine="0",model_name="deepseek-v4.1-flash"} 7.0\n'
        'vllm:num_requests_waiting{engine="0",model_name="deepseek-v4.1-flash"} 2.0\n'
        'vllm:num_requests_waiting_by_reason{engine="0",model_name="deepseek-v4.1-flash",reason="capacity"} 2.0\n'
        'vllm:cache_config_info{block_size="128",engine="0",kv_cache_size_tokens="5485052"} 1.0\n'
    )
    pedidas = []

    class Resp:
        text = cuerpo

        def raise_for_status(self):
            pass

    class Cliente:
        async def get(self, url):
            pedidas.append(url)
            return Resp()

    asyncio.run(m._poll_vllm_once(Cliente()))
    assert pedidas == [DS_METRICS]
    assert (m._vllm_queue["waiting"], m._vllm_queue["running"]) == (2.0, 7.0)
    assert m._kv_capacity["tokens"] == 5485052
    assert m._pool_slots() == 16


def test_el_hook_pone_el_perfil_antes_de_enrutar(strip_src):
    bloque = strip_src[strip_src.index("_sr_state = await _compute_mode_state()"):]
    assert bloque.index("session_router.use_valve_profile(_sr_state)") < bloque.index("apply_session_routing(")


def test_codex_se_liga_por_su_ventana(router_mod):
    # DGX-2403: Codex (Responses) no manda id de sesión y LiteLLM le inventa un litellm_trace_id por petición;
    # su conversación va en x-codex-window-id y su contexto en `input`, no en `messages`.
    data = {"litellm_trace_id": "aleatorio-por-peticion",
            "proxy_server_request": {"headers": {"x-codex-window-id": "01a288c4-b41b-7123-b5de-4a5ada72cc35:3"}},
            "input": [{"type": "message", "role": "user", "content": "hola"},
                      {"type": "function_call", "name": "shell", "arguments": "{}"},
                      {"type": "function_call_output", "output": "ok"}]}
    assert router_mod._session_id(data) == "01a288c4-b41b-7123-b5de-4a5ada72cc35"
    # Lo de siempre no cambia: sin la cabecera manda el trace id.
    assert router_mod._session_id({"litellm_trace_id": SID}) == SID


CLAUDE_CODE = {"headers": {"user-agent": "claude-cli/2.1.0 (external, cli)"}}


# ── INFRA-2287: el panel elige proveedor y modelo del desborde de local-flash ───


@pytest.mark.parametrize("cfg, pedido, esperado", [
    ({}, "local-flash", OVERFLOW),
    ({"local_flash_respaldo": "claude", "local_flash_modelo": "claude-sonnet-5-6"}, "local-flash", "claude-sonnet-5-6"),
    ({"local_flash_respaldo": "chatgpt", "local_flash_modelo": "gpt-6.2-sol"}, "local-flash", "gpt-6.2-sol"),
    ({"local_flash_respaldo": "chatgpt", "subagentes_familias": {"chatgpt": "gpt-6-luna"}}, "local-flash", "gpt-6-luna"),
    ({"local_flash_respaldo": "alibaba", "local_flash_modelo": "alibaba-glm-54"}, "local-flash", "alibaba-glm-54"),
    ({"local_flash_respaldo": "claude", "local_flash_modelo": "claude-sonnet-5-6"}, None, OVERFLOW),
])
def test_local_flash_desborda_al_destino_del_panel(router_mod, monkeypatch, cfg, pedido, esperado):
    monkeypatch.setenv("LITELLM_CHATGPT_ALLOWED_KEYS", "orca")
    router_mod._flash_pins.clear()
    _Env(router_mod, _cfg(sticky=True, default_plan="alibaba", claude_accounts={"orca": [{"id": "a"}]}, **cfg))
    data = _data(metadata={"user_api_key_alias": "orca"}, proxy_server_request=CLAUDE_CODE)
    assert asyncio.run(router_mod.apply_session_routing(data, RESIDENT, resident_ready=True, pedido=pedido)) is True
    assert data["model"] == esperado == data["metadata"]["_router_resolved_model"]


@pytest.mark.parametrize("familia, modelo", [("claude", "claude-sonnet-5-6"), ("chatgpt", "gpt-6.2-sol")])
def test_local_flash_sin_permiso_para_el_destino_va_a_alibaba(router_mod, monkeypatch, familia, modelo):
    monkeypatch.setenv("LITELLM_CHATGPT_ALLOWED_KEYS", "otra")
    router_mod._flash_pins.clear()
    _Env(router_mod, _cfg(sticky=True, default_plan="alibaba", local_flash_respaldo=familia, local_flash_modelo=modelo))
    data = _data(metadata={"user_api_key_alias": "sin-cuentas"})
    assert asyncio.run(router_mod.apply_session_routing(data, RESIDENT, pedido="local-flash")) is True
    assert data["model"] == OVERFLOW


def test_local_flash_la_conversacion_no_cambia_de_destino(router_mod, monkeypatch):
    monkeypatch.setenv("LITELLM_CHATGPT_ALLOWED_KEYS", "orca")
    router_mod._flash_pins.clear()
    vistos = []
    for modelo in ("gpt-6.2-sol", "gpt-6-luna"):
        _Env(router_mod, _cfg(sticky=True, default_plan="alibaba", local_flash_respaldo="chatgpt",
                              local_flash_modelo=modelo))
        data = _data(metadata={"user_api_key_alias": "orca"})
        asyncio.run(router_mod.apply_session_routing(data, RESIDENT, pedido="local-flash"))
        vistos.append(data["model"])
    assert vistos == ["gpt-6.2-sol", "gpt-6.2-sol"]


def test_local_flash_el_destino_caduca_a_los_60_min_del_primero(router_mod, monkeypatch):
    monkeypatch.setenv("LITELLM_CHATGPT_ALLOWED_KEYS", "orca")
    router_mod._flash_pins.clear()

    def pide(modelo):
        _Env(router_mod, _cfg(sticky=True, default_plan="alibaba", local_flash_respaldo="chatgpt",
                              local_flash_modelo=modelo))
        data = _data(metadata={"user_api_key_alias": "orca"})
        asyncio.run(router_mod.apply_session_routing(data, RESIDENT, pedido="local-flash"))
        return data["model"]

    assert router_mod.FLASH_PIN_TTL_SECONDS == 3600
    assert pide("gpt-6.2-sol") == "gpt-6.2-sol"
    (clave, (destino, caduca)), = router_mod._flash_pins.items()
    assert pide("gpt-6-luna") == "gpt-6.2-sol"
    assert router_mod._flash_pins[clave] == (destino, caduca)  # sin renovar
    router_mod._flash_pins[clave] = (destino, 0)  # pasaron los 60 min
    assert pide("gpt-6-luna") == "gpt-6-luna"


def test_local_flash_a_claude_solo_para_claude_code(router_mod):
    router_mod._flash_pins.clear()
    _Env(router_mod, _cfg(sticky=True, default_plan="alibaba", claude_accounts={"orca": [{"id": "a"}]},
                          local_flash_respaldo="claude", local_flash_modelo="claude-sonnet-5-6"))
    data = _data(metadata={"user_api_key_alias": "orca"},
                 proxy_server_request={"headers": {"user-agent": "codex_cli_rs/1.0"}})
    assert asyncio.run(router_mod.apply_session_routing(data, RESIDENT, pedido="local-flash")) is True
    assert data["model"] == OVERFLOW


class _ValkeyFalso:
    """Valkey mínimo para el pin de local-flash: GET/SET(nx, ex|px)/PTTL/DEL en memoria."""

    def __init__(self):
        self.datos = {}
        self.ttl = {}

    async def get(self, k):
        return self.datos.get(k)

    async def set(self, k, v, nx=False, ex=None, px=None):
        if nx and k in self.datos:
            return False
        self.datos[k] = v
        if px is not None:
            self.ttl[k] = px
        elif ex is not None:
            self.ttl[k] = ex * 1000
        return True

    async def pttl(self, k):
        return self.ttl.get(k, -2)

    async def delete(self, *ks):
        for k in ks:
            self.datos.pop(k, None)


def test_local_flash_guarda_la_ficha_del_pin_y_no_lo_resucita_al_cancelarlo(router_mod, monkeypatch):
    """DGX-2678: la ficha (session-router:flashdest2meta:<hash>) lleva sesión, key, origen y destino; y
    tras borrar el pin en Valkey (Cancelar fallback) ninguna réplica lo resucita desde su memoria local."""
    monkeypatch.setenv("LITELLM_CHATGPT_ALLOWED_KEYS", "orca")
    router_mod._flash_pins.clear()
    valkey = _ValkeyFalso()

    async def redis():
        return valkey

    monkeypatch.setattr(router_mod, "_redis", redis)

    async def pide(modelo):
        _Env(router_mod, _cfg(sticky=True, default_plan="alibaba", local_flash_respaldo="chatgpt",
                              local_flash_modelo=modelo))
        data = _data(metadata={"user_api_key_alias": "orca"})
        assert await router_mod.apply_session_routing(data, RESIDENT, pedido="local-flash") is True
        await asyncio.sleep(0.02)
        return data["model"]

    assert asyncio.run(pide("gpt-6.2-sol")) == "gpt-6.2-sol"
    (clave,) = [k for k in valkey.datos if k.startswith(router_mod.FLASH_PIN_PREFIX)]
    ficha = json.loads(valkey.datos[router_mod.FLASH_META_PREFIX + clave[len(router_mod.FLASH_PIN_PREFIX):]])
    assert ficha["sid"] == SID and ficha["key_alias"] == "orca" and ficha["origen"] == "local-flash"
    assert ficha["destino"] == "gpt-6.2-sol" == valkey.datos[clave]
    assert ficha["id"] and ficha["razon"] == "default_alibaba" and isinstance(ficha["ts"], (int, float))
    assert router_mod._flash_pins  # el pod que lo creó lo tiene en memoria
    # Cancelar fallback = borrar las dos claves en Valkey. La memoria local NO lo resucita.
    asyncio.run(valkey.delete(clave, router_mod.FLASH_META_PREFIX + clave[len(router_mod.FLASH_PIN_PREFIX):]))
    assert asyncio.run(router_mod._flash_pin(clave)) is None
    # La petición siguiente re-decide con el panel de ahora, sin heredar el pin viejo.
    assert asyncio.run(pide("gpt-6-luna")) == "gpt-6-luna"


def test_el_hook_pasa_la_sesion_al_tracker(strip_src):
    tree = ast.parse(strip_src)
    starts = [n for n in ast.walk(tree)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
              and n.func.attr == "start" and getattr(n.func.value, "id", "") == "request_tracker"]
    assert starts and all("session_id" in {k.arg for k in c.keywords} for c in starts)


def test_en_llm_ds_la_capacidad_suma_el_anillo_nvme(fresh_mod):
    """INFRA-2344. Las dos líneas son las REALES del motor (29-12): block_size=128, pero el anillo guarda
    bloques de 256 (effective_attention_block_size)."""
    m = fresh_mod
    gpu = ('vllm:cache_config_info{_block_size_resolved="True",_extensible_kv_cache_resolved="True",block_si'
           'ze="128",cache_dtype="auto",cache_hit_alignment_tokens="None",effective_attention_block_size="25'
           '6",enable_extensible_kv_cache="False",enable_mamba_shared_prefix_checkpoint="False",enable_prefi'
           'x_caching="True",engine="0",gpu_memory_utilization="0.82",hash_block_size="None",is_attention_fr'
           'ee="False",kv_cache_dtype_skip_layers="[]",kv_cache_layout="None",kv_cache_max_concurrency="3.39'
           '00558943568377",kv_cache_memory_bytes="4026531840",kv_cache_size_tokens="3554731",kv_offloading_'
           'backend="native",kv_offloading_size="None",kv_sharing_fast_prefill="False",mamba_block_size="Non'
           'e",mamba_cache_dtype="auto",mamba_page_size_padded="None",mamba_ssm_cache_dtype="auto",num_cpu_b'
           'locks="None",num_gpu_blocks="17672",num_gpu_blocks_override="None",prefix_cache_retention_interv'
           'al="512",prefix_caching_hash_algo="sha256",prefix_match_unit="None",replayssm_buffer_len="16",sk'
           'ip_page_size_padded="None",sliding_window="128",swa_block_size="None",swa_bounded_replay="True",'
           'use_kda_recoverssm="False",use_replayssm="False",user_specified_block_size="True"} 1.0')
    nvme = ('vllm:kv_offload_config_info{engine="0",model_name="deepseek-v4.1-flash",'
            'nvme_capacity_bytes="68719476736",nvme_num_slots="299593",'
            'nvme_ring_dir="/cache/runtime/ds41_kv_nvme"} 1.0')
    texto = gpu + "\n" + nvme
    assert m._parse_cache_capacity(texto) == 3554731          # llm-tp: solo GPU
    m.use_valve_profile({"effective_mode": "llm-ds"})
    assert m._parse_cache_capacity(gpu) == 3554731            # sin la métrica: como antes
    assert m._parse_cache_capacity(nvme) is None              # sin GPU la válvula sigue apagada
    capacidad = m._parse_cache_capacity(texto)
    assert capacidad == 80250539
    m._kv_capacity["tokens"] = capacidad
    m._kv_sessions.update(total=3080000, n=20, read_at=time.monotonic())
    assert round(m._kv_budget_state(m.DEFAULT_CONFIG, 1, False)[0]) == 68212958
    assert m._kv_blocks(m.DEFAULT_CONFIG, 150000, False) is False
