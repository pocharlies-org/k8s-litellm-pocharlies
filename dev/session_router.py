# INFRA-208 (21-09-2026): sticky routing por sesión + rechazo instantáneo REAL.
#
# NO ES UN SEGUNDO CALLBACK (veredicto del arquitecto, mandato 2): este módulo
# lo IMPORTA litellm_strip_params.py y lo llama desde su async_pre_call_hook,
# justo después de la RED FINAL de visión y antes del sampling por familia. Ahí
# data["model"] ya está resuelto (tooling/qwen38-off -> deepseek-v41-flash), los
# gates uncensored/openrouter ya pasaron, y el rewrite —si lo hay— llega ANTES
# del sello, del template strict-system, de la admisión compute-mode y del
# tracker de peticiones activas, que ven todos el modelo final.
#
# QUÉ POSEE Y QUÉ NO (mandato 1):
#   - Valkey dedicado (litellm-valkey): el mapa sticky sid -> "local" |
#     "alibaba", los pines sid -> backend del residente `resident_backend_pin:v1`
#     (DGX-852, 2+1: una conversacion se sirve siempre en el mismo vLLM porque
#     las cachés de prefijo NO se comparten entre motores) y el HASH de sesiones
#     `session-router:sessions` (sid ->
#     json{t,ts}: prompt estimado y última actividad de las peticiones
#     servidas por el residente — válvula de presupuesto KV, 27-09-2026) y
#     las claves de nacimiento `session-router:albind:<sid>` (SETNX, TTL 24 h:
#     desde cuándo la sesión está ligada a Alibaba — regla de retorno).
#     En la misma Valkey viven las concesiones de los topes de Orca
#     (`orca-limites:*`, SC-7587), pero son de orca_limits.py: aquí solo se
#     sanea su campo de config (_sanitize_orca_limites).
#     Prohibido INCR/DECR/ZSET: no hay contador aquí. RELAJACIÓN DEL MANDATO
#     (27-09-2026, lo pidió Dani): el HASH NO es un contador — cada entrada
#     la ESCRIBE el propio pod que enruta (HSET, idempotente por sid, con su
#     marca de tiempo) y el total se saca LEYENDO (HGETALL en un sondeo en
#     background + poda por HDEL de las entradas muertas). No existe ningún
#     acumulador repartido entre pods: si Valkey se vacía, el presupuesto se
#     reconstruye solo con las siguientes peticiones. Justificación: el tope
#     local_slots cuenta peticiones EN VUELO; las sesiones ociosas con un
#     prefijo de 150k en la KV cache no cuentan y vLLM las expulsa del LRU
#     igualmente — al volver re-prefrían frías (decenas de segundos, decode
#     1-3 tok/s) y montan un bucle de thrash. Quién ocupa la cache lo sabe
#     solo quien enruta, así que se anota al enrutar.
#   - Peticiones en vuelo al residente: la fuente es el ActiveRequestTracker
#     que YA existe (in-process en este pod, exacto, sin el throttle de 0,25 s
#     del fichero) + el sidecar :4001 para las OTRAS réplicas, deduplicando por
#     request_id para no contar dos veces las filas locales que el sidecar
#     agrega desde su fichero.
#   - Cooldown (mandato 5): nunca se enruta ni se pega una sesión a un backend
#     en cooldown. Se consulta la API pública del Router en proceso
#     (get_model_ids + cooldown_cache.get_active_cooldowns), nunca claves de
#     cache a mano. Si la consulta falla -> degradar: sin stick y sin rewrite
#     (la petición encola = comportamiento actual).
#
# PRECEDENCIA EXPLÍCITA (mandato 6):
#   1. sellado (disable_fallbacks) y uncensored -> no-op (mandato 4).
#   2. admisión compute-mode -> vive en strip_params (marcador, mandato 3).
#   3. plan EXPLÍCITO del panel (session_plans[sid]): local -> residente y
#      ENCOLA si está lleno, NUNCA rechazo instantáneo (es decisión del
#      usuario); alibaba -> alibaba; claude -> claude-* con su beta y su tope
#      solo si la key tiene cuentas en claude_accounts; si no, residente.
#   4. sticky (solo sesiones de plan default): binding en Valkey; destino solo
#      si está sano (residente: compute-mode listo y, con la válvula activa,
#      hueco < local_slots; alibaba: sin cooldown); si hay hueco se re-vincula.
#   4b. VÁLVULA DE PRESUPUESTO KV (27-09-2026): una sesión NUEVA (sin binding)
#      que pediría el residente se liga a Alibaba si su prompt estimado + la
#      suma de los prompts de las sesiones locales VIVAS (actividad en los
#      últimos session_idle_s) supera kv_budget_pct de la capacidad KV total
#      del motor. La capacidad se descubre en runtime (vllm:cache_config_info:
#      la etiqueta kv_cache_size_tokens — en el híbrido el producto
#      num_gpu_blocks × block_size sobreestima ~14 %, el estado Mamba come
#      cache —, en el MISMO sondeo de /metrics que ya lee
#      la cola; último-bueno, nunca un número fijo — al cambiar el residente
#      cambia la cache). En llm-ds suma el anillo NVMe (INFRA-2344).
#      Sin capacidad conocida o sin lectura fresca del HASH
#      la válvula está APAGADA (fail-open = comportamiento actual). Una sesión
#      YA ligada a local NUNCA la expulsa esta válvula: desalojar un prefijo
#      caliente paga el re-prefrío de quien se va y el de quien vuelve. Las
#      sesiones BOT (clase company o key alias en bot_keys: hermes-batch,
#      aurora-rca) solo se admiten bajo el umbral más bajo bot_budget_pct:
#      el interactivo (claude-cli, opencode, open-webui) va primero.
#   4c. INFRA-2386: local-flash automático vuelve en la primera plaza utilizable,
#      incluso durante la espera de la misma petición. Para el resto (27-09-2026), vuelve
#      al residente SOLO si (a) su prompt actual es pequeño (<=
#      return_max_tokens, o sea compactó) y cabe en el presupuesto, o (c)
#      nació en Alibaba hace >= alibaba_return_after_s y cabe. El TTL sticky
#      de Alibaba subió de 300 s a 3600 s para que una pausa corta no devuelva
#      fría a una sesión de 150k a mitad de conversación. Nunca vuelve con el
#      residente no Ready, sin plaza libre (DGX-2418), con default_plan=alibaba o con un plan EXPLÍCITO
#      del operador (ni pasa por aquí: sale antes por precedencia 3).
#   5. default con instant_reject: al llegar a local_slots + QUEUE_SLOTS en
#      vuelo, reescribe al instante a Alibaba. SOLO sesiones de plan default.
#   El sticky en Valkey se escribe ÚNICAMENTE para sesiones de plan default.
#   El HASH de sesiones y las claves albind se escriben TAMBIÉN solo para
#   sesiones de plan default, salvo la anotación de consumo de una plan
#   EXPLÍCITO local (ocupa cache igual que cualquier sesión y debe contar en
#   la suma; su binding no se toca).
#
# REESCRIBIR, NO EXCEPCIÓN (respuesta D del arquitecto): las excepciones de un
# pre_call hook llegan al cliente tal cual; el fallback vive aguas abajo en
# async_function_with_fallbacks. Precedentes: capability chains y desvío de
# visión. Todo rewrite residente -> alibaba marca metadata
# `_session_routing_rerouted` y la admisión compute-mode de strip_params lo
# respeta (`not session_rerouted`), igual que `not vision_diverted`: si no, el
# instant_reject hacia alibaba recibiría un 503 de admisión vía proxy_model
# justo cuando el cómputo local está apagado, que es cuando más falta hace.
#
# FAIL-OPEN TOTAL: cualquier fallo (panel, Valkey, sidecar, cooldown) devuelve
# False sin tocar data. Presupuesto por operación:
# (config TTL 5 s stale-while-revalidate: el camino de la petición NO hace I/O,
# refresca en background con último-bueno; Valkey con timeout duro de 0,9 s,
# INFRA-2214). Valkey caído => LiteLLM sigue EXACTAMENTE como hoy.
import asyncio
import copy
import gc
import hashlib
import json
import logging
import math
import os
import random
import re
import sys
import threading
import time
import uuid
from functools import lru_cache
from urllib.parse import quote, urlsplit, urlunsplit

import httpx

log = logging.getLogger("session_router")

# DGX-1189: el proxy filtra `anthropic-beta` contra la lista de litellm
# (anthropic_beta_headers_manager) justo antes de enviar a Anthropic: lo que no
# está en la lista se descarta (medido 20-10: `claude-code-20250219` no llegaba).
# Son las betas que manda Claude Code y litellm aún no conoce; sin ellas, las
# funciones que activan (modo Claude Code, thinking por tokens, herramientas
# inline) no llegan a Anthropic. Se amplía la config cargada IN PROCESO; el hook
# de reload es porque el endpoint /reload/anthropic_beta_headers (y el repaso
# periódico del proxy) vacía la caché y volvería a dejarlas fuera.
# CONTRACT: dgx.litellm.claude-official-headers.v1
CLAUDE_OFFICIAL_BETAS = (
    "claude-code-20250219",
    "thinking-token-count-2026-05-13",
    "inline-tools-2026-09-15",
)


def _extend_anthropic_beta_allowlist():
    try:
        from litellm import anthropic_beta_headers_manager as _m

        mapping = _m._load_beta_headers_config().setdefault("anthropic", {})
        mapping.update({beta: beta for beta in CLAUDE_OFFICIAL_BETAS})
    except Exception as exc:  # fail-open: sin extensión no llegan las betas, nada más
        log.warning("session_router: no se pudo ampliar la lista de betas (%s)", exc)


try:
    from litellm import anthropic_beta_headers_manager as _beta_manager

    _orig_reload_beta_headers = _beta_manager.reload_beta_headers_config

    def _reload_beta_headers_and_extend():
        result = _orig_reload_beta_headers()
        _extend_anthropic_beta_allowlist()
        return result

    _beta_manager.reload_beta_headers_config = _reload_beta_headers_and_extend
except Exception as _exc:
    log.warning("session_router: no se pudo enganchar el reload de betas (%s)", _exc)
_extend_anthropic_beta_allowlist()

RESIDENT_MODEL = os.environ.get("SESSION_ROUTER_RESIDENT_MODEL", "deepseek-v41-flash")
OVERFLOW_MODEL = os.environ.get("SESSION_ROUTER_OVERFLOW_MODEL", "alibaba-ds41f1214")
# DGX-2254 (15-12-2026, Dani): cada residente local desborda al gemelo de Alibaba DE SU MODELO; el de DeepSeek
# es el mismo snapshot 1214 en el Token Plan. Plan, sticky, re-bind y, desde DGX-2264 C10, la válvula de
# capacidad y el presupuesto KV (VALVE_PROFILES). Las variantes `-uncensored` no desbordan nunca (Mandato 4b en _apply).
RESIDENT_TWINS = {
    RESIDENT_MODEL: OVERFLOW_MODEL,
    "deepseek-v41-flash": "alibaba-ds41f1214",
    "deepseek-v41-flash-exl3": "alibaba-ds41f1214",
}
# Los nombres sobre los que este módulo decide: residentes, desborde y rutas abliteradas (estas solo para
# que el guard de Mandato 4b las deje pasar sin reescribir). Todo lo demás (tooling sin resolver, or-*,
# claude-*, 27b, alibaba-ds41f1214 pedido por su nombre...) pasa de largo.
ROUTED_MODELS = frozenset(RESIDENT_TWINS) | {
    f"{RESIDENT_MODEL}-uncensored",
    "deepseek-v41-flash-uncensored",
    "deepseek-v41-flash-exl3-uncensored",
} | {OVERFLOW_MODEL}

# INFRA-2287 (Dani 28-12): cuando `local-flash` desborda, el panel elige a qué proveedor y modelo. Cuándo desborda no
# cambia. Sin elección (o sin permiso para ella) se queda en el gemelo de Alibaba de siempre.
# CONTRACT: dgx.model-routing.local-flash-destino.v1
FLASH_FAMILIAS = ("claude", "chatgpt", "alibaba")
# `2`: los pines de 7 días que queden en Valkey no se leen (INFRA-2345).
FLASH_PIN_PREFIX = "session-router:flashdest2:"
FLASH_PIN_TTL_SECONDS = 3600  # desde la primera elección; no se renueva
_flash_pins = {}
# DGX-2678: el pin solo guarda el destino. Al lado, ADITIVA y con el mismo TTL que el pin, va la ficha del
# desvío (JSON: v, id, sid, key_alias, origen, razon, ts) para que «Tráfico por sesión» pueda enseñar de qué
# sesión es, de dónde viene y cancelarlo con seguridad. Un pin sin ficha (anterior a esto) sigue valiendo.
# CONTRACT: dgx.session-router.local-flash-pin-meta.v1
FLASH_META_PREFIX = "session-router:flashdest2meta:"

REDIS_URL = os.environ.get(
    "SESSION_ROUTER_REDIS_URL",
    "redis://litellm-valkey.litellm.svc.cluster.local:6379/0",
)
# CONTRACT: dgx.model-routing.config.v1
CONFIG_URL = os.environ.get(
    "MODEL_ROUTING_CONFIG_URL",
    "http://dgx-api.control-nexus.svc.cluster.local:9002/api/model-routing/config",   # DGX-2741: las rutas de mandos las sirve dgx-api
)
SIDECAR_URL = os.environ.get(
    "SESSION_ROUTER_SIDECAR_URL",
    "http://127.0.0.1:4001/internal/active-requests",
)

CONFIG_TTL_SECONDS = 5.0
# DGX-1099 (19-10-2026): la config llega EMPUJADA por el stream SSE del dashboard
# (`event: config` con el cuerpo de /config al conectar y en cada cambio; latido cada
# 15 s). Con el stream vivo no hay GET; caído, el GET con TTL de arriba hasta que
# reconecta. MODEL_ROUTING_CONFIG_STREAM=off vuelve al sondeo (vuelta atrás).
# CONTRACT: dgx.model-routing.config.stream.v1 — GET /api/model-routing/config/stream
# Junto a CONFIG_URL: quien la redirige (tests de integración) redirige también el stream.
CONFIG_STREAM_URL = os.environ.get("MODEL_ROUTING_CONFIG_STREAM_URL", CONFIG_URL.rstrip("/") + "/stream")
CONFIG_STREAM_ON = os.environ.get("MODEL_ROUTING_CONFIG_STREAM", "on") != "off"
CONFIG_STREAM_READ_SECONDS = 45.0  # tres latidos sin nada = conexión muerta
# ≤100 ms por operación en el camino de la petición (mandato 10). La config ya
# NO está en el camino de la petición (stale-while-revalidate, ver _config);
# el tope sigue aquí como contrato y para cualquier uso síncrono futuro.
CONFIG_TIMEOUT_SECONDS = 0.1
# Timeout del refrescador EN BACKGROUND: fuera del camino de la petición, nunca
# bloquea un request, así que no compite con el presupuesto de 100 ms. Medido en
# el pod (21-09): /api/model-routing/config tarda 130-300 ms SIEMPRE porque el
# backend paga un subprocess kubectl por lectura — un fetch síncrono con tope de
# 100 ms timeoutearía en cada intento y el panel no propagaría nunca (C8).
CONFIG_REFRESH_TIMEOUT_SECONDS = 2.0
# DGX-2741: última config buena que este proceso vio de /api/model-routing/config,
# guardada en litellm-valkey. Un LiteLLM que arranca con dgx-api caído siembra la
# caché con esto en vez de los DEFAULT_CONFIG; fail-open si Valkey tampoco contesta.
# CONTRACT: dgx.session-router.config-last.v1
CONFIG_LAST_KEY = "session-router:config:last"
# INFRA-2214: Valkey está en sauvage, a ~33 ms de ubuntu (GET p99 75 ms, máx 274 ms medidos el 27-12): con 100 ms
# la lectura de pines caducaba con la Valkey sana. Y el bucle del proxy se para 0,5-0,9 s (CPU propia): el plazo
# vence aunque la respuesta ya haya llegado, así que va por encima de esas paradas.
REDIS_OP_TIMEOUT_SECONDS = 0.9
# Timeout de la ESCRITURA sticky, que va en background (fire-and-forget, fix del
# defecto 1 del QA live 21-09: con 100 ms en el camino de la petición ~99% de los
# sticky_set morían bajo carga y el binding no aterrizaba nunca). Fuera del
# camino de la petición => no compite con el presupuesto del mandato 10.
STICKY_WRITE_TIMEOUT_SECONDS = 2.0
# PING de keepalive del pool de redis: mantiene la conexión caliente y evita
# pagar DNS+TCP+AUTH en la siguiente operación (que sí va en camino de petición).
REDIS_HEALTH_CHECK_INTERVAL = 30
# 25-09-2026: el recuento de las OTRAS réplicas sale del camino de la petición.
# Medido en producción: el agregado del sidecar tarda ~160 ms (resuelve por DNS el
# Service headless de pares y CoreDNS vive en ks5-cp-2/3, que desde el x86 van por
# el relay DERP de Tailscale). Con el tope síncrono de 100 ms fallaba SIEMPRE, cada
# pod solo se contaba a sí mismo y el tope real era local_slots × réplicas. Ahora lo
# refresca un sondeo en background (mismo patrón que el de la cola de vLLM) y la
# válvula lee la última lectura buena: 0 ms en el camino de la petición.
SIDECAR_LOCAL_URL = os.environ.get(
    "SESSION_ROUTER_SIDECAR_LOCAL_URL",
    "http://127.0.0.1:4001/internal/active-requests/local",
)
SIDECAR_POLL_SECONDS = 0.5
SIDECAR_POLL_TIMEOUT_SECONDS = 2.0
# Sin lectura buena en este tiempo el dato de pares no vale: solo cuenta este pod.
SIDECAR_STALE_SECONDS = 3.0
# 23-09-2026 (Dani): TTL DE INACTIVIDAD. El vínculo se RENUEVA en cada petición
# de la sesión: mientras la sesión trabaja se queda donde está su caché; cuando
# caduca, la siguiente petición vuelve a decidirse.
# 26-09-2026 (Dani): distinto por destino (antes 10 min para los dos).
#   local   30 min: la caché de prefijo del vLLM es gratis; una sesión local
#           sigue en local tras una pausa.
#   alibaba 60 min (27-09-2026; antes 5 min): con la válvula de presupuesto
#           KV (precedencia 4b) una sesión de 150k que pausaba 5 min volvía al
#           local FRÍA a mitad de conversación y pagaba el re-prefill expulsando
#           a otra. El retorno desde Alibaba es ahora una REGLA (compactó y
#           cabe, o nació hace >= alibaba_return_after_s y cabe), no el
#           vencimiento del TTL. La caché implícita de Alibaba no aguanta
#           pausas largas de todas formas; sin pausa se renueva y no se mueve.
STICKY_TTL_LOCAL_SECONDS = int(os.environ.get("SESSION_ROUTER_STICKY_TTL_LOCAL_S", "1800"))
STICKY_TTL_ALIBABA_SECONDS = int(os.environ.get("SESSION_ROUTER_STICKY_TTL_ALIBABA_S", "3600"))
# CONTRACT: dgx.session-router.sticky-key.v1
STICKY_KEY_PREFIX = "session-router:sticky:"
DEFAULT_LOCAL_SLOTS = 8
LOCAL_SLOTS_CAP = 64
# DGX-2418 (22-12-2026, Dani): al llenarse el residente se admiten hasta 4
# peticiones en cola antes de desbordar a Alibaba; la cola de vLLM atascada
# solo desvía si ya hay 4 esperando. El número lo manda el panel (`queue_slots`,
# 30-12-2026, Dani); la variable solo vale mientras el panel no lo diga.
QUEUE_SLOTS = max(0, int(os.environ.get("SESSION_ROUTER_QUEUE_SLOTS", "4")))
PLANES = ("local", "alibaba", "claude")

# ── Válvula de presupuesto KV por sesión (27-09-2026, precedencia 4b/4c) ────
# local_slots cuenta peticiones EN VUELO; una sesión ociosa con su prefijo de
# 150k en la KV cache no cuenta y vLLM la expulsa del LRU cuando entran más de
# las que caben (27-09: 2.775.211 tokens en el residente TP=2). Al volver
# re-prefría fría. Esta válvula presupuesta la cache por SESIÓN: cada
# petición servida por el residente anota su prompt estimado en el HASH
# `session-router:sessions` (sid -> json{t,ts}); un sondeo en background lo
# suma (solo las activas en session_idle_s) y una sesión NUEVA que no quepa en
# kv_budget_pct de la capacidad nace en Alibaba. La capacidad llega de
# vllm:cache_config_info (la etiqueta exacta kv_cache_size_tokens; el producto
# num_gpu_blocks × block_size solo como fallback de vLLM viejos), leída en el MISMO
# sondeo de /metrics que ya mira la cola: el presupuesto es un PORCENTAJE,
# nunca un número fijo de tokens, porque al cambiar el residente cambia la
# cache. Sin capacidad conocida o sin lectura fresca del HASH => válvula
# APAGADA (fail-open = comportamiento actual). Los sondeos viven fuera del
# camino de la petición (0 ms); la decisión lee solo cachés en memoria.
# CONTRACT: dgx.session-router.sessions-hash.v1
SESSIONS_HASH_KEY = "session-router:sessions"
# Nacimiento de la sesión en Alibaba (regla de retorno 4c): SETNX — el primer
# vínculo manda y se renueva el TTL; se BORRA al volver a local. Medido desde
# el nacimiento, no desde la última actividad.
ALBIND_KEY_PREFIX = "session-router:albind:"
ALBIND_TTL_SECONDS = 86400
KV_POLL_SECONDS = float(os.environ.get("SESSION_ROUTER_KV_POLL_S", "1"))
KV_POLL_TIMEOUT_SECONDS = 2.0
# Sin lectura buena del HASH en este tiempo la válvula no actúa (como la cola).
KV_STALE_SECONDS = 5.0
DEFAULT_KV_BUDGET_PCT = 85
DEFAULT_BOT_BUDGET_PCT = 60
DEFAULT_SESSION_IDLE_S = 600
DEFAULT_RETURN_MAX_TOKENS = 30000
DEFAULT_ALIBABA_RETURN_AFTER_S = 600
# Bots por alias de virtual key (medido en SpendLogs; los interactivos —
# claude-x86 SIN clase company, opencode-*, open-webui — NO están). La
# identificación es fiable para los listados: cada bot usa su key. Una key
# nueva sin listar se trata como interactiva (fail-open hacia local).
DEFAULT_BOT_KEYS = ("hermes-batch", "aurora-rca", "brain")
# Punto de partida del estimador; el tracker aprende el real por modelo
# (active_request_tracking.py: chars_per_token arranca en 3,5).
FALLBACK_CHARS_PER_TOKEN = 3.5
# Estado en memoria: lo escriben los sondeos en background, el camino de la
# petición SOLO lee. tokens=None => capacidad desconocida => válvula apagada.
_kv_capacity = {"tokens": None, "read_at": None}
_kv_sessions = {"total": None, "n": None, "read_at": None}
_kv_poller = None
_kv_no_capacity_logged = False


def _cfg_int(config, key, default):
    """Entero de la config saneada, con default si falta o tiene otra forma
    (los cfg de los tests no traen los campos nuevos: misma segunda red que
    _sanitize, pero en el lector)."""
    value = config.get(key, default)
    return value if isinstance(value, int) and not isinstance(value, bool) else default

# Mandato 4b: los alias abliterados no caen a Alibaba (ver _apply).
# Sello de #101, que se estampa en strip_params DESPUÉS de este punto de inserción — por eso la
# comprobación por NOMBRE aquí es obligatoria, el sello aún no existe.
UNCENSORED_ALIASES = frozenset({
    "tooling-uncensored",
})
UNCENSORED_SUFFIX = "-uncensored"

# INFRA-208 (22-09): clase de sesión. El wrapper de la compañía (x86-
# host-runtime) estampa x-claude-class: company; con ese valor la válvula
# instant_reject NO aplica — la sesión sigue a la admisión de strip_params,
# que ENCOLA (decisión de Dani 21-09: la compañía nunca salta a Alibaba).
# Sin cabecera u otro valor, comportamiento actual. Superficie de contrato:
# CONTRACTS.yaml dgx.claude.class-header.v1 (publisher: el wrapper x86;
# consumer: este hook).
CLASS_HEADER = "x-claude-class"
ALIBABA_SIEMPRE = frozenset({"cto"})   # perfiles de Hermes a los que el interruptor de la compañía no corta Alibaba
# SC-6212 (Dani, 21-11): roles de la compañía (cabecera x-company-rol, la estampa company_env del x86) a los que el
# interruptor tampoco corta Alibaba: una Request de IT no espera, y sin plaza en el local su sesión va a Alibaba.
COMPANY_ROL_SIEMPRE = frozenset({"it"})
COMPANY_CLASS = "company"

# Interruptor «Fallback Alibaba» de la compañía (23-09-2026). El panel Settings de
# /claude-sessions lo guarda en control-nexus/company-control y el dashboard lo sirve
# en el campo ADITIVO `company` de /api/model-routing/config (contrato
# dgx.model-routing.config.v1). Con `company.alibaba = false`, una petición de clase
# company (a) se SELLA con disable_fallbacks — el Router no cae a alibaba-q38-flash y
# este mismo módulo la ve "sellada" y no la reescribe por sticky, plan ni re-bind — y
# (b) si pide un `alibaba-*` explícito se rechaza con 403. Solo la compañía: el resto de
# consumidores conserva su fallback.
ALIBABA_PREFIX = "alibaba-"
DEFAULT_COMPANY = {"alibaba": True}

# Interruptores «Fallbacks a Alibaba» (25-09-2026, Dani: poder dejar de usar Alibaba sin
# PR). Los guarda el panel /inferencia (tarjeta ALIBABA · TOKEN PLAN) en el campo ADITIVO
# `alibaba` de /api/model-routing/config. Uno por cada camino por el que el tráfico acaba
# en Alibaba sin pedirlo por nombre:
#   router_fallback  — las aristas del Router a `alibaba-*` (desde DGX-2205 solo las del
#                      clasificador: correo-clasificador -> alibaba-q38-flash y, DGX-2264,
#                      correo-clasificador-ds -> alibaba-ds41f1214; strip_params estampa por
#                      petición los fallbacks sin destinos alibaba-*)
#   tooling_fallback — TOOLING_FALLBACKS de strip_params (tooling sin residente Ready)
#   demos_fallback   — KEY_TOOLING_FALLBACKS de strip_params (key `demos`)
#   overflow         — TODA reescritura residente -> Alibaba de ESTE módulo (sticky,
#                      válvulas de capacidad, planes alibaba por defecto o por sesión)
# Solo un false bool apaga; ausente, null o basura = encendido (= antes del 25-09).
DEFAULT_ALIBABA = {
    "router_fallback": True, "tooling_fallback": True,
    "demos_fallback": True, "overflow": True,
}

# ── Sin esperas en el residente (23-09-2026, Dani: "no quiero que nunca se espere") ──
# Medido ese día: el semáforo de LiteLLM casi no espera (p99 0,25 s); la espera es la
# COLA DE vLLM (p50 8 s, p95 94 s en 6 h), y con 3-5 peticiones en marcha también: el
# prefill de un contexto largo frío va de uno en uno (4096 tokens/paso, T=0) y todo lo
# nuevo espera detrás. Por eso la válvula no mira solo cuántas hay en vuelo, sino si la
# cola de vLLM lleva WAIT_TOLERANCE_SECONDS sin vaciarse: entonces lo nuevo sale a
# Alibaba. La lee un sondeo en BACKGROUND de /metrics del residente (el camino de la
# petición no hace I/O); dato viejo o sondeo caído => sin desvío (fail-open).
#
# Un solo presupuesto para el residente: todos los nombres que acaban en el mismo vLLM
# (el directo y su gemelo abliterado; tooling/qwen38-off se reescriben antes a estos)
# cuentan juntos contra local_slots.
RESIDENT_FAMILY = frozenset(
    n.strip() for n in (
        os.environ.get("SESSION_ROUTER_RESIDENT_FAMILY")
        or f"{RESIDENT_MODEL},{RESIDENT_MODEL}-uncensored"
    ).split(",") if n.strip()
)
# Lista separada por comas (DGX-852): la válvula decide sobre el POOL. Un URL que no
# contesta se salta (fail-open como hoy); la capacidad suma solo los que
# contestan, o sea que se APRIETA cuando un backend deja de publicar /metrics,
# que es la direccion segura: a un motor que no dice nada no le mandas contexto
# nuevo.
VLLM_METRICS_URLS = tuple(
    u.strip() for u in os.environ.get(
        "SESSION_ROUTER_VLLM_METRICS_URL",
        "http://deepseek-v41-flash.llm.svc.cluster.local:8000/metrics",
    ).split(",") if u.strip()
)
VLLM_MODEL_NAME = os.environ.get("SESSION_ROUTER_VLLM_MODEL_NAME", "deepseek-v4.1-flash")
WAIT_TOLERANCE_SECONDS = float(os.environ.get("SESSION_ROUTER_WAIT_TOLERANCE_S", "5"))
VLLM_POLL_SECONDS = 1.0
VLLM_POLL_TIMEOUT_SECONDS = 0.8
# Sin lectura buena en este tiempo el dato no vale: la válvula de cola no actúa.
VLLM_STALE_SECONDS = 5.0
_vllm_queue = {"waiting": None, "running": None, "since": None, "read_at": None}
# DGX-897 (14-10-2026, Dani): el desborde a Alibaba salta a la SUMA del tope de los servidores que contestan su
# /metrics, en el MISMO orden que SESSION_ROUTER_VLLM_METRICS_URL. Cada tope es el `--max-num-seqs` de su motor.
# El `local_slots` del panel queda como techo global (manda el menor) y, sin ninguna lectura fresca, manda solo él.


def _parse_slots(raw):
    try:
        return tuple(int(s) for s in str(raw).split(",") if s.strip())
    except ValueError:
        return ()


VLLM_SLOTS = _parse_slots(os.environ.get("SESSION_ROUTER_VLLM_SLOTS", "16"))
# DGX-2264 C10 (16-12-2026, Dani): la válvula de hueco/cola y el presupuesto KV siguen al PERFIL del árbitro,
# leído de la MISMA lectura de /api/compute/mode que el hook (_compute_mode_state, `effective_mode`). Cada perfil
# es (familia que cuenta, /metrics que sondea, model_name de sus gauges, topes).
# llm-ds (los valores de arriba, por env): el Service `deepseek-v41-flash` (su rango 0); medido el 16-12, el motor
# spark-ds41f publica los mismos gauges de vLLM con `model_name="deepseek-v4.1-flash"` y `kv_cache_size_tokens`
# en cache_config_info. Tope 16 = el `--max-num-seqs` del motor (INFRA-2294; el proxy deja pasar 8 x 2 copias de
# casa = 16): la válvula desborda antes de que la petición espere en el semáforo. Lo desbordado va al gemelo de
# su modelo (RESIDENT_TWINS).
VALVE_PROFILES = {
    "llm-ds": (RESIDENT_FAMILY, VLLM_METRICS_URLS, VLLM_MODEL_NAME, VLLM_SLOTS),
    # INFRA-2075: el EXL3 admite 4 a la vez. TensorFold publica sus gauges con otro nombre y sin capacidad KV
    # (el presupuesto KV queda apagado); model_name vacío = todas las series.
    "creative": (frozenset({"deepseek-v41-flash-exl3", "deepseek-v41-flash-exl3-uncensored"}),
                 ("http://deepseek-v41-flash-exl3.llm.svc.cluster.local:8000/metrics",), "", (4,)),
}
_valve_profile = {"name": "llm-ds"}


def use_valve_profile(state):
    """Pone la válvula en el perfil efectivo del árbitro. Sin lectura o con un perfil sin
    válvula se queda en el que estaba. Al cambiar, las lecturas del motor viejo
    se tiran: no valen para el nuevo, y sin dato la válvula no actúa (fail-open)."""
    global RESIDENT_FAMILY, VLLM_METRICS_URLS, VLLM_MODEL_NAME, VLLM_SLOTS
    perfil = state.get("effective_mode") if isinstance(state, dict) else None
    if perfil not in VALVE_PROFILES or perfil == _valve_profile["name"]:
        return
    _valve_profile["name"] = perfil
    RESIDENT_FAMILY, VLLM_METRICS_URLS, VLLM_MODEL_NAME, VLLM_SLOTS = VALVE_PROFILES[perfil]
    _vllm_queue.update(waiting=None, running=None, since=None, read_at=None)
    _kv_capacity.update(tokens=None, read_at=None)
    for lecturas in (_vllm_up, _vllm_by_url, _claims_since_read):
        lecturas.clear()
    log.warning("session_router: válvula en el perfil %s (%s)", perfil, ",".join(VLLM_METRICS_URLS))
_vllm_up = {}  # url -> time.monotonic() de su ultima lectura buena de /metrics
# DGX-974: la ultima lectura de CADA motor, url -> (waiting, running, read_at), y
# cuantas peticiones nuevas le ha dado ESTE pod desde esa lectura: el reparto de
# las conversaciones nuevas mira la carga de cada uno, no la suma del pool.
_vllm_by_url = {}
_claims_since_read = {}
_vllm_poller = None
# Filas en vuelo de las OTRAS réplicas (agregado del sidecar menos las de este pod,
# leídas en el mismo ciclo) y cuándo se leyeron.
_sidecar_remote = {"rows": None, "read_at": None}
_sidecar_poller = None

# ── Exentos del desborde (26-09-2026, Dani: "eximir a la compañía del desborde") ──
# Medido el 26-09: el 57 % de las peticiones de 24 h acabaron en Alibaba y el grueso
# lo ponían los roles autónomos de la compañía (company-architect/cto, 1.300-1.700
# peticiones/día cada uno). La válvula los mudaba a Alibaba y el sticky (TTL renovado
# en cada petición) no los devolvía nunca, con el residente ya libre. Un rol que corre
# en segundo plano puede esperar en la cola del Spark; quien no debe esperar es el
# operador interactivo. Campo ADITIVO `overflow_exempt` de /api/model-routing/config:
#   classes — valores de x-claude-class (hoy solo `company`)
#   keys    — alias de virtual key de LiteLLM (claude-x86, hermes, ...)
# Una petición exenta (a) no pasa por la válvula (ni instant_reject ni la de la
# compañía): encola en el residente; y (b) si trae un binding sticky a Alibaba que no
# es una orden del operador (plan explícito o default_plan=alibaba), se re-vincula al
# residente — así se sueltan las sesiones ya capturadas. NO toca el camino de avería
# (residente no Ready -> rebind_alibaba) ni los fallbacks del Router: exento = no
# desborda por capacidad, no = sin red. Ausente o no-dict = DEFAULT (la compañía
# exenta); una lista vacía guardada desde el panel = nadie exento (= antes del 26-09).
DEFAULT_OVERFLOW_EXEMPT = {"classes": ["company"], "keys": []}


def _sanitize_exempt(raw):
    if not isinstance(raw, dict):
        return {k: list(v) for k, v in DEFAULT_OVERFLOW_EXEMPT.items()}
    out = {}
    for k in DEFAULT_OVERFLOW_EXEMPT:
        v = raw.get(k)
        if isinstance(v, list):
            out[k] = sorted({str(x).strip().lower() for x in v if isinstance(x, str) and x.strip()})
        else:
            out[k] = list(DEFAULT_OVERFLOW_EXEMPT[k])
    return out


# SC-7587 (08-12-2026, Dani): topes de concurrencia de Orca, campo ADITIVO `orca_limites` de
# dgx.model-routing.config.v2 = {por_mesa, orca_total, modelos_pago: {model_name: n},
# modelos: {modelo_final: n}, proveedores: {proveedor: n}}. Enteros >= 0
# (un bool no es entero); 0, ausente o inválido = sin tope, y ausente entero = todo sin tope. Aquí
# solo se sanea; los hace cumplir orca_limits.py (Valkey con concesiones, espera de turno).
def _orca_tope(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


# SC-7607 (09-12-2026, Dani): y un tope por proveedor del modelo final, `proveedores` = {local, alibaba, claude,
# chatgpt: n}; solo lleva los que tienen tope. El proveedor lo pone orca_limits.proveedor_de.
ORCA_PROVEEDORES = ("local", "alibaba", "claude", "chatgpt")

# DGX-2149 (09-12-2026, Dani): y un tope por MODELO FINAL de cualquier proveedor (local incluido), `modelos` =
# {modelo_final: n}. A diferencia de `modelos_pago` (que indexa por el alias pedido), la clave es el modelo que
# sirve (el `litellm_params.model` del deployment, sin prefijo de proveedor), así que los alias de un mismo
# backend (qwen38-flash-next y qwen38-flash-next-uncensored -> qwen38-flash-next) cuentan juntos. Lo resuelve orca_limits.modelo_final_de.
# DGX-2501: `modelos` admite además local-flash / local-flash-uncensored, que cuentan por el nombre pedido.
def _sanitize_orca_limites(raw):
    raw = raw if isinstance(raw, dict) else {}
    pago = raw.get("modelos_pago") if isinstance(raw.get("modelos_pago"), dict) else {}
    modelos = raw.get("modelos") if isinstance(raw.get("modelos"), dict) else {}
    prov = raw.get("proveedores") if isinstance(raw.get("proveedores"), dict) else {}
    return {
        "por_mesa": _orca_tope(raw.get("por_mesa")),
        "orca_total": _orca_tope(raw.get("orca_total")),
        "modelos_pago": {k.strip(): _orca_tope(v) for k, v in pago.items()
                         if isinstance(k, str) and k.strip() and _orca_tope(v)},
        "modelos": {k.strip(): _orca_tope(v) for k, v in modelos.items()
                    if isinstance(k, str) and k.strip() and _orca_tope(v)},
        "proveedores": {k: _orca_tope(prov.get(k)) for k in ORCA_PROVEEDORES if _orca_tope(prov.get(k))},
        "alibaba_descuento": _orca_tope(raw.get("alibaba_descuento")),  # DGX-2443: el de Alibaba en horas de descuento
    }


def _key_alias(data):
    """Alias de la virtual key que hizo la petición (metadata o litellm_metadata,
    según la ruta — mismo criterio que _claude_class). None si no hay."""
    for meta in (data.get("metadata"), data.get("litellm_metadata")):
        if isinstance(meta, dict) and meta.get("user_api_key_alias"):
            return str(meta["user_api_key_alias"]).strip().lower() or None
    return None


def _claude_plan_allowed(config, data):
    return bool((config.get("claude_accounts") or {}).get(_key_alias(data)))


def _overflow_exempt(config, claude_class, key_alias):
    ex = config.get("overflow_exempt")
    if not isinstance(ex, dict):
        ex = DEFAULT_OVERFLOW_EXEMPT
    return bool(
        (claude_class and claude_class in (ex.get("classes") or ()))
        or (key_alias and key_alias in (ex.get("keys") or ()))
    )


# Ambos flags off (default, y estado mientras el panel no exista o no esté
# alcanzable): los mecanismos AUTOMÁTICOS duermen y llamar a
# apply_session_routing es un no-op exacto del comportamiento anterior. Un plan
# EXPLÍCITO por sesión sí aplica con los flags off: es una orden directa del
# operador, no un mecanismo automático.
DEFAULT_CONFIG = {
    "sticky": False,
    "instant_reject": False,
    "local_slots": DEFAULT_LOCAL_SLOTS,
    "default_plan": "local",
    "session_plans": {},
    "company": dict(DEFAULT_COMPANY),
    "alibaba": dict(DEFAULT_ALIBABA),
    "overflow_exempt": {k: list(v) for k, v in DEFAULT_OVERFLOW_EXEMPT.items()},
    # Presupuesto KV (27-09-2026, ADITIVOS): con el panel viejo estos defaults
    # ya valen; la válvula además necesita capacidad descubierta y HASH fresco
    # para actuar, así que estrenar el código no cambia el routing de nadie.
    "kv_budget_pct": DEFAULT_KV_BUDGET_PCT,
    "bot_budget_pct": DEFAULT_BOT_BUDGET_PCT,
    "session_idle_s": DEFAULT_SESSION_IDLE_S,
    "return_max_tokens": DEFAULT_RETURN_MAX_TOKENS,
    "alibaba_return_after_s": DEFAULT_ALIBABA_RETURN_AFTER_S,
    "bot_keys": list(DEFAULT_BOT_KEYS),
    "claude_accounts": {},
    "orca_limites": _sanitize_orca_limites(None),
    "priority_by_alias": {},
    "subagentes_familias": {},
    "local_flash_respaldo": None,
    "local_flash_modelo": None,
}

_config_cache = {"config": dict(DEFAULT_CONFIG), "expires": 0.0}
_config_loaded = False
_config_last_written = [None]
_config_seed_task = None
_config_seed_failed = [False]
_config_refresh_task = None
_config_client = None
_config_stream_task = None
_config_stream_live = [False]
_redis_client = None
_redis_lock = asyncio.Lock()
_bg_tasks = set()
_warn_state = {}


def _schedule(coro):
    """Lanza una tarea en background sin perder la referencia (un task sin
    referencia puede ser recolectado a medias por el GC de asyncio)."""
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


def _warn_throttled(key, mensaje):
    """Warning como mucho 1/min por clave con cuenta acumulada: un fallo
    sistemático (p.ej. valkey saturado bajo carga) no puede inundar el log —
    930 líneas en 40 min midió el QA live del 21-09."""
    now = time.monotonic()
    prev = _warn_state.get(key)
    if prev is None or now - prev[0] >= 60.0:
        log.warning("session_router: %s (x%d)", mensaje, (prev[1] if prev else 0) + 1)
        _warn_state[key] = (now, 0)
    else:
        _warn_state[key] = (prev[0], prev[1] + 1)


# INFRA-1988: los «Valkey no responde» salen con la Valkey sana: el proceso del proxy se para y vencen los
# plazos. El vigía mide cada pausa del bucle asyncio y dónde estaba. Solo mide: de la pila, fichero, línea y función.
LOOP_BEAT_S = 0.1
LOOP_STALL_S = 0.5
LOOP_STACK_EVERY_S = 30.0
LOOP_REPORT_EVERY_S = 60.0
LOOP_OTHER_THREADS = 10
# Cima de pila de un hilo que solo espera trabajo.
_IDLE_TOPS = frozenset({("threading.py", "wait"), ("thread.py", "_worker"), ("queue.py", "get"),
                        ("selectors.py", "select"), ("threading.py", "_wait_for_tstate_lock")})
_loop_watch = None            # (hilo, Event de parada)
_gc_pause = [0.0, 0.0]        # inicio de la recogida en curso, mayor pausa desde el último latido


def _gc_timer(phase, _info):
    if phase == "start":
        _gc_pause[0] = time.perf_counter()
    else:
        _gc_pause[1] = max(_gc_pause[1], time.perf_counter() - _gc_pause[0])


def _frames(frame, depth=12):
    out = []
    while frame is not None and len(out) < depth:
        out.append(f"{frame.f_code.co_filename}:{frame.f_lineno} {frame.f_code.co_name}")
        frame = frame.f_back
    return " < ".join(out)


def _stall_stacks(loop_ident):
    """Pila del hilo del bucle y de hasta LOOP_OTHER_THREADS que no estén esperando trabajo."""
    frames = sys._current_frames()
    out = [f"bucle: {_frames(frames.pop(loop_ident, None))}"]
    frames.pop(threading.get_ident(), None)
    for frame in frames.values():
        if len(out) > LOOP_OTHER_THREADS:
            break
        if (os.path.basename(frame.f_code.co_filename), frame.f_code.co_name) not in _IDLE_TOPS:
            out.append(f"hilo: {_frames(frame)}")
    return " || ".join(out)


def _watch_loop(loop, loop_ident, stop):
    """Hilo demonio. Cada LOOP_BEAT_S pide un latido al bucle; si tarda LOOP_STALL_S o más, lo cuenta con la
    CPU que gastó el hilo del bucle (alta = Python ocupado; baja = espera de IO o de lock), el retraso del
    propio vigía (alto = se paró el proceso entero) y la mayor pausa de GC."""
    cpu_clock = time.pthread_getcpuclockid(loop_ident)
    lags, next_stack = [], 0.0
    report_at, report_cpu = time.monotonic() + LOOP_REPORT_EVERY_S, time.clock_gettime(cpu_clock)
    while True:
        slept = time.monotonic()
        if stop.wait(LOOP_BEAT_S):
            return
        t0 = time.monotonic()
        own_delay = t0 - slept - LOOP_BEAT_S
        cpu0, _gc_pause[1] = time.clock_gettime(cpu_clock), 0.0
        beat = threading.Event()
        try:
            loop.call_soon_threadsafe(beat.set)
        except RuntimeError:  # bucle cerrado
            return
        stacks = None
        if not beat.wait(LOOP_STALL_S):
            own_delay = max(own_delay, time.monotonic() - t0 - LOOP_STALL_S)
            if t0 >= next_stack:
                next_stack = t0 + LOOP_STACK_EVERY_S
                stacks = _stall_stacks(loop_ident)
            while not beat.wait(LOOP_BEAT_S):
                if stop.is_set() or loop.is_closed():
                    return
        now = time.monotonic()
        lags.append(now - t0)
        if lags[-1] >= LOOP_STALL_S:
            log.warning("session_router: bucle parado %.2f s (cpu del hilo %.2f s, retraso del vigía %.2f s, "
                        "GC máx %.2f s)", lags[-1], time.clock_gettime(cpu_clock) - cpu0, own_delay, _gc_pause[1])
        if stacks:
            log.warning("session_router: bucle parado, pilas: %s", stacks)
        if now >= report_at:
            lags.sort()
            cpu = time.clock_gettime(cpu_clock)
            log.warning("session_router: bucle en %.0f s: retraso máx %.3f s, p99 %.3f s, cpu del hilo %.1f s, "
                        "%d hilos", LOOP_REPORT_EVERY_S, lags[-1], lags[int(len(lags) * 0.99)], cpu - report_cpu,
                        threading.active_count())
            lags, report_at, report_cpu = [], now + LOOP_REPORT_EVERY_S, cpu


def vigilar_bucle():
    """Arranca el vigía una vez. Lo llama el hook del proxy desde su bucle, nunca el import."""
    global _loop_watch
    if _loop_watch is not None and _loop_watch[0].is_alive():
        return
    if _gc_timer not in gc.callbacks:
        gc.callbacks.append(_gc_timer)
    stop = threading.Event()
    thread = threading.Thread(target=_watch_loop, name="vigia-bucle", daemon=True,
                              args=(asyncio.get_running_loop(), threading.get_ident(), stop))
    thread.start()
    _loop_watch = (thread, stop)


def _is_uncensored(name):
    name = str(name or "")
    return name.endswith(UNCENSORED_SUFFIX) or name in UNCENSORED_ALIASES


def _session_id(data):
    """El sid de la sesión cliente, con las mismas fuentes que
    litellm_pre_call_utils usa para litellm_trace_id (x-claude-code-session-id
    nativo del CLI 2.1.x, x-litellm-session-id, metadata.user_id
    `_session_<uuid>`). Verificado en el pod: add_litellm_data_to_request corre
    ANTES del pre_call_hook, así que data["litellm_trace_id"] ya existe.
    Codex (Responses) no manda ninguna de esas y LiteLLM le inventa un
    litellm_trace_id por petición (DGX-2403: 1.369 turnos, 1.369 sids); su
    conversación va en `x-codex-window-id` (`<id>:<ventana de compactación>`)."""
    headers = (data.get("proxy_server_request") or {}).get("headers") or {}
    window = headers.get("x-codex-window-id")
    if window:
        return str(window).split(":", 1)[0]
    sid = data.get("litellm_trace_id")
    if sid:
        return str(sid)
    md = data.get("metadata") or {}
    sid = md.get("litellm_trace_id")
    if sid:
        return str(sid)
    for source in (data.get("headers"), md.get("headers")):
        headers = source or {}
        for header in ("x-claude-code-session-id", "x-litellm-session-id"):
            value = headers.get(header)
            if value:
                return str(value)
    user_id = md.get("user_id") or ""
    if isinstance(user_id, str) and user_id.startswith("_session_"):
        return user_id
    return None


# Llave de afinidad para clientes SIN id de sesión (23-09-2026). Medido ese día:
# opencode manda 22 peticiones con 22 session_id distintos en 10 min (y hermes igual):
# sin id estable no hay sticky, cada petición se decide suelta y la conversación salta
# entre el local y Alibaba llegando fría a los dos. El sistema y el primer mensaje de
# usuario NO cambian en toda la conversación: su hash (con el cliente) la identifica.
# Las marcas cache_control se ignoran (los clientes las mueven entre turnos).
AFFINITY_CHARS = 20000


def _sin_cache_control(obj):
    if isinstance(obj, dict):
        return {k: _sin_cache_control(v) for k, v in obj.items() if k != "cache_control"}
    if isinstance(obj, list):
        return [_sin_cache_control(v) for v in obj]
    return obj


def _prefix_affinity_key(data):
    """`pfx-<hash>` estable para toda una conversación sin id, o None."""
    try:
        msgs = data.get("messages")
        if not isinstance(msgs, list) or not msgs:
            return None
        metas = [data.get("metadata"), data.get("litellm_metadata")]
        alias = next((m.get("user_api_key_alias") or m.get("user_api_key_hash")
                      for m in metas if isinstance(m, dict)
                      and (m.get("user_api_key_alias") or m.get("user_api_key_hash"))), "")

        def trozo(x):
            x = _sin_cache_control(x)
            texto = x if isinstance(x, str) else json.dumps(x, ensure_ascii=False, sort_keys=True, default=str)
            return texto[:AFFINITY_CHARS]

        partes = [str(alias), trozo(data.get("system") or "")]
        for m in msgs:
            if not isinstance(m, dict):
                continue
            partes.append(f"{m.get('role')}:{trozo(m.get('content'))}")
            if m.get("role") == "user":
                break
        return "pfx-" + hashlib.sha1("\x1f".join(partes).encode("utf-8", "replace")).hexdigest()[:24]
    except Exception:
        return None


def _claude_class(data):
    """La clase de sesión que estampa el wrapper (x-claude-class). Vía real
    verificada contra litellm v1.100.0 (la pineada) y sonda en vivo el 22-09
    — ver plans/company-class-instant-reject-plan.md:
    add_litellm_data_to_request asigna INCONDICIONALMENTE todas las cabeceras
    del request (salvo credenciales, enmascaradas) a data["metadata"]
    ["headers"], y clean_headers guarda las claves con la CAJA DEL CABLE
    (itera sin normalizar): por eso la comparación es case-insensitive por
    clave y el valor se normaliza a minúsculas. data["headers"] (raíz) solo
    existe con forward_client_headers_to_llm_api (apagado en este
    despliegue) y llega remapeada con prefijo x-litellm-; se lee también por
    robustez, igual que en _session_id.

    OJO (23-09-2026, medido en vivo): en las rutas de LITELLM_METADATA_ROUTES
    — `/v1/messages` entre ellas, que es por donde entra TODO Claude Code — el
    mismo add_litellm_data_to_request escribe en data["litellm_metadata"]
    ["headers"], no en data["metadata"]. Sin leer ahí, una sesión de la
    compañía por /v1/messages salía sin clase: ni la exención de la válvula ni
    el interruptor «Fallback Alibaba» la reconocían. Se leen las tres fuentes.

    Fail-open: cualquier forma rara (no-dict, items() roto, None) => None =>
    comportamiento actual; no lanza nunca. La cabecera es falsificable por
    cualquier cliente con key: el único efecto es ENCOLAR en vez de saltar a
    Alibaba bajo saturación (auto-perjuicio), sin escalar privilegios — no
    toca sellado, admisión ni planes explícitos."""
    # CONTRACT: dgx.claude.class-header.v1
    try:
        sources = [
            data.get("headers"),
            (data.get("metadata") or {}).get("headers"),
            (data.get("litellm_metadata") or {}).get("headers"),
        ]
    except AttributeError:
        return None
    for source in sources:
        if not isinstance(source, dict):
            continue
        try:
            for key, value in source.items():
                if isinstance(key, str) and key.lower() == CLASS_HEADER and value:
                    return str(value).strip().lower() or None
        except (AttributeError, TypeError):
            continue
    return None


# CONTRACT: dgx.hermes.profile-header.v1 — desde SC-2504 decide una admisión (ALIBABA_SIEMPRE), no solo etiqueta.
def _hermes_profile(data):
    """El perfil de Hermes de x-hermes-profile (SC-2504), leído de las mismas tres fuentes que _claude_class; None si
    falta o la forma es rara. Falsificable como la clase: solo sirve para la excepción del interruptor de Alibaba."""
    try:
        sources = [data.get("headers"), (data.get("metadata") or {}).get("headers"),
                   (data.get("litellm_metadata") or {}).get("headers")]
    except AttributeError:
        return None
    for source in sources:
        if not isinstance(source, dict):
            continue
        try:
            for key, value in source.items():
                if isinstance(key, str) and key.lower() == "x-hermes-profile" and value:
                    return str(value).strip().lower() or None
        except (AttributeError, TypeError):
            continue
    return None


def _company_rol(data):
    """El rol de la sesión de la compañía de x-company-rol (SC-6212), de las mismas tres fuentes que _hermes_profile; None
    si falta. Falsificable como la clase: solo sirve para la excepción del interruptor de Alibaba."""
    try:
        sources = [data.get("headers"), (data.get("metadata") or {}).get("headers"),
                   (data.get("litellm_metadata") or {}).get("headers")]
    except AttributeError:
        return None
    for source in sources:
        if not isinstance(source, dict):
            continue
        try:
            for key, value in source.items():
                if isinstance(key, str) and key.lower() == "x-company-rol" and value:
                    return str(value).strip().lower() or None
        except (AttributeError, TypeError):
            continue
    return None


def _sanitize_account_weights(raw):
    """`alibaba_account_weights` (29-09-2026, ADITIVO): {"k1": peso, "k2": peso} con pesos
    finitos >= 0. Cualquier otra forma => {} (= reparto uniforme de siempre)."""
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, v in raw.items():
        if not (isinstance(k, str) and _ACCOUNT_KEY_RE.fullmatch(k)):
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
            return {}
        out[k] = float(v)
    return out if sum(out.values()) > 0 else {}


def _sanitize_priority(raw):
    """DGX-2502: `priority_by_alias` de /config, lo cambiado en el panel: alias -> solo los niveles
    `default`/`company` que sean enteros (un 0 vale: devuelve esa key al default de vLLM)."""
    out = {}
    for alias, levels in (raw.items() if isinstance(raw, dict) else ()):
        if not isinstance(levels, dict):
            continue
        ok = {k: levels[k] for k in ("default", "company")
              if isinstance(levels.get(k), int) and not isinstance(levels.get(k), bool)}
        if ok:
            out[str(alias).strip().lower()] = ok
    return out


def _sanitize(raw):
    """El panel manda el deseado; nada de confiar en tipos. Campo inválido =>
    default, nunca excepción (el panel ya proyecta estricto, esto es la segunda
    red del consumidor fail-open)."""
    plans = raw.get("session_plans")
    config = {
        "sticky": bool(raw.get("sticky", DEFAULT_CONFIG["sticky"])),
        "instant_reject": bool(raw.get("instant_reject", DEFAULT_CONFIG["instant_reject"])),
        "local_slots": DEFAULT_LOCAL_SLOTS,
        "default_plan": raw.get("default_plan") if raw.get("default_plan") in PLANES else "local",
        "session_plans": (
            {str(k): v for k, v in plans.items() if v in PLANES}
            if isinstance(plans, dict)
            else {}
        ),
    }
    # Solo un false bool apaga un interruptor de la compañía: ausente, null o basura = hoy.
    company = raw.get("company") if isinstance(raw.get("company"), dict) else {}
    config["company"] = {k: company.get(k) is not False for k in DEFAULT_COMPANY}
    alibaba = raw.get("alibaba") if isinstance(raw.get("alibaba"), dict) else {}
    config["alibaba"] = {k: alibaba.get(k) is not False for k in DEFAULT_ALIBABA}
    config["overflow_exempt"] = _sanitize_exempt(raw.get("overflow_exempt"))
    slots = raw.get("local_slots")
    if isinstance(slots, int) and not isinstance(slots, bool) and 0 <= slots <= LOCAL_SLOTS_CAP:
        config["local_slots"] = slots
    cola = raw.get("queue_slots")
    config["queue_slots"] = cola if type(cola) is int and 0 <= cola <= LOCAL_SLOTS_CAP else QUEUE_SLOTS
    # Presupuesto KV (27-09-2026, ADITIVOS): campo inválido o ausente => default,
    # nunca excepción (segunda red del consumidor fail-open, como el resto).
    for key, default, lo, hi in (
        ("kv_budget_pct", DEFAULT_KV_BUDGET_PCT, 1, 100),
        ("bot_budget_pct", DEFAULT_BOT_BUDGET_PCT, 1, 100),
        ("session_idle_s", DEFAULT_SESSION_IDLE_S, 30, 86400),
        ("return_max_tokens", DEFAULT_RETURN_MAX_TOKENS, 1000, 1000000),
        ("alibaba_return_after_s", DEFAULT_ALIBABA_RETURN_AFTER_S, 60, 86400),
    ):
        value = raw.get(key)
        config[key] = (
            value if isinstance(value, int) and not isinstance(value, bool) and lo <= value <= hi
            else default
        )
    config["alibaba_account_weights"] = _sanitize_account_weights(raw.get("alibaba_account_weights"))
    bots = raw.get("bot_keys")
    config["bot_keys"] = (
        sorted({str(x).strip().lower() for x in bots if isinstance(x, str) and x.strip()})
        if isinstance(bots, list) else list(DEFAULT_BOT_KEYS)
    )
    config["claude_accounts"] = _sanitize_claude_accounts(raw.get("claude_accounts"))
    codex = raw.get("codex_accounts", [{"id": "personal"}])
    config["codex_accounts"] = _sanitize_claude_accounts({"codex": codex}).get("codex", [])
    scoped = raw.get("codex_accounts_by_key", {})
    policies = _sanitize_claude_accounts(scoped)
    config["codex_accounts_by_key"] = {
        alias: policies.get(alias, []) for alias in ("orca-atlantic", "claude-cloudblue", "hindsight")
        if not isinstance(scoped, dict) or alias in scoped
    }
    config["orca_limites"] = _sanitize_orca_limites(raw.get("orca_limites"))
    config["priority_by_alias"] = _sanitize_priority(raw.get("priority_by_alias"))
    familias = raw.get("subagentes_familias") if isinstance(raw.get("subagentes_familias"), dict) else {}
    config["subagentes_familias"] = {  # de la tabla del panel solo se usa el `sonnet` de cada familia
        k: v["sonnet"].strip() for k, v in familias.items()
        if isinstance(v, dict) and isinstance(v.get("sonnet"), str) and v["sonnet"].strip()
    }
    respaldo, modelo = raw.get("local_flash_respaldo"), raw.get("local_flash_modelo")
    config["local_flash_respaldo"] = respaldo if respaldo in FLASH_FAMILIAS else None
    config["local_flash_modelo"] = modelo.strip() if isinstance(modelo, str) and modelo.strip() else None
    return config


def _remember_config(raw):
    """Caché + persistencia de la última config buena (DGX-2741). Guarda en
    Valkey solo cuando el JSON saneado cambia; la escritura es fire-and-forget."""
    global _config_loaded
    config = _sanitize(raw)
    _config_cache["config"] = config
    _config_cache["expires"] = time.monotonic() + CONFIG_TTL_SECONDS
    _config_loaded = True
    payload = json.dumps(config, sort_keys=True, separators=(",", ":"))
    if payload != _config_last_written[0]:
        _config_last_written[0] = payload
        _schedule(_persist_config(payload))


async def _persist_config(payload):
    try:
        client = await _redis()
        if client is None:
            _config_last_written[0] = None
            return
        await asyncio.wait_for(client.set(CONFIG_LAST_KEY, payload),
                                timeout=STICKY_WRITE_TIMEOUT_SECONDS)
    except Exception as exc:
        _config_last_written[0] = None
        _warn_throttled("config-last", f"session_router: no se pudo guardar la última config ({exc!r})")


async def _seed_config_from_redis():
    """Siembra la caché con la última config guardada. Devuelve True si la aplicó."""
    global _config_loaded
    try:
        client = await _redis()
        if client is None:
            return False
        raw = await asyncio.wait_for(client.get(CONFIG_LAST_KEY), timeout=STICKY_WRITE_TIMEOUT_SECONDS)
    except Exception as exc:
        _warn_throttled("config-last", f"session_router: no se pudo leer la última config ({exc!r})")
        return False
    if not raw or _config_loaded:
        return _config_loaded
    try:
        candidate = json.loads(raw)
    except ValueError:
        candidate = None
    if not isinstance(candidate, dict):
        return False
    config = _sanitize(candidate)
    _config_cache["config"] = config
    _config_cache["expires"] = 0.0  # el GET/stream fresco sigue teniendo prioridad
    _config_loaded = True
    _config_last_written[0] = json.dumps(config, sort_keys=True, separators=(",", ":"))
    return True


async def _config_guardada():
    """Un solo intento de siembra al arrancar, acotado al timeout del refresco.
    Si Valkey no contesta se sigue con los defaults (fail-open) sin repetir la espera."""
    global _config_seed_task
    if _config_loaded or _config_seed_failed[0]:
        return
    if _config_seed_task is None:
        _config_seed_task = asyncio.create_task(_seed_config_from_redis())
    elif _config_seed_task.done():
        if not _config_loaded:
            _config_seed_failed[0] = True
        return
    try:
        await asyncio.wait_for(asyncio.shield(_config_seed_task), timeout=CONFIG_REFRESH_TIMEOUT_SECONDS)
    except Exception:
        pass
    if not _config_loaded:
        _config_seed_failed[0] = True


def _config_seed_sync():
    """Siembra la última config guardada en un hilo al importar el módulo
    (DGX-2741). El import ocurre antes de aceptar tráfico, así que la primera
    petición ya ve la config guardada aunque dgx-api esté caído, sin I/O en el
    camino de la petición. Fail-open: si Valkey no contesta, defaults."""
    global _config_loaded
    if _config_loaded:
        return
    try:
        import redis as redis_sync
        client = redis_sync.Redis.from_url(
            _redis_url(),
            socket_timeout=STICKY_WRITE_TIMEOUT_SECONDS,
            socket_connect_timeout=STICKY_WRITE_TIMEOUT_SECONDS,
            decode_responses=True,
        )
        try:
            raw = client.get(CONFIG_LAST_KEY)
        finally:
            client.close()
    except Exception as exc:
        _warn_throttled("config-last", f"session_router: no se pudo leer la última config ({exc!r})")
        return
    if not raw or _config_loaded:
        return
    try:
        candidate = json.loads(raw)
    except ValueError:
        candidate = None
    if not isinstance(candidate, dict):
        return
    config = _sanitize(candidate)
    if _config_loaded:
        return
    _config_cache["config"] = config
    _config_cache["expires"] = 0.0
    _config_loaded = True
    _config_last_written[0] = json.dumps(config, sort_keys=True, separators=(",", ":"))


async def _config_ready():
    """Alias async de `_config` para el hook y las esperas. La siembra de
    arranque (DGX-2741) la hace `_config_seed_sync` en un hilo al importar y
    `warm_config()` en el lifespan; aquí no hay I/O."""
    return await _config()


async def _config():
    """Stale-while-revalidate: el camino de la petición NO hace NINGUNA I/O de
    config — devuelve la caché al instante (defaults seguros en frío) y, si está
    vencida, lanza el refresco en background single-flight. Propagación de un
    cambio del panel: al instante por el stream de config; sin stream, TTL 5 s
    + ~0.3 s del refresco (C8 ≤10 s sigue holgado).
    El patrón anterior (fetch síncrono con tope de 100 ms) era correcto en
    presupuesto pero ciego en la práctica: el backend tarda 130-300 ms por el
    subprocess kubectl y TODO fetch moría en ReadTimeout — el fail-open tapaba
    el panel entero."""
    global _config_refresh_task, _config_stream_task
    if CONFIG_STREAM_ON and (_config_stream_task is None or _config_stream_task.done()):
        _config_stream_task = asyncio.create_task(_config_stream())
    if not _config_stream_live[0] and time.monotonic() >= _config_cache["expires"]:
        if _config_refresh_task is None or _config_refresh_task.done():
            _config_refresh_task = asyncio.create_task(_refresh_config())
    return _config_cache["config"]


def _config_http():
    """El cliente persistente (keep-alive) del GET y del stream de config, uno por proceso."""
    global _config_client
    if _config_client is None or _config_client.is_closed:
        _config_client = httpx.AsyncClient(timeout=httpx.Timeout(CONFIG_REFRESH_TIMEOUT_SECONDS))
    return _config_client


async def _refresh_config():
    """Refresco en background: un task a la vez (single-flight por task.done()),
    cliente persistente con keep-alive, NUNCA lanza (un task muerto no debe
    arrastrar el hook). Renueva el TTL incluso en fallo: sin eso, cada petición
    relanzaría el intento y habría una tormenta de tasks contra el backend."""
    try:
        response = await _config_http().get(CONFIG_URL, timeout=CONFIG_REFRESH_TIMEOUT_SECONDS)
        response.raise_for_status()
        candidate = response.json()
        if isinstance(candidate, dict):
            _remember_config(candidate)
        # candidato no-dict: se conserva el último bueno (segunda red de _sanitize)
    except Exception as exc:
        log.warning(
            "session_router: config de routing no alcanzable (%s); sigo con el último conocido",
            exc,
        )
        if not _config_loaded:
            await _config_guardada()
    _config_cache["expires"] = time.monotonic() + CONFIG_TTL_SECONDS


async def _sse_configs(lines):
    """Los `data` de los eventos `config` de un stream SSE (los latidos `:` se ignoran)."""
    event, data = "message", []
    async for line in lines:
        if not line:
            if event == "config" and data:
                yield "\n".join(data)
            event, data = "message", []
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))


async def _config_stream():
    """Suscripción al stream de config; nunca lanza y reconecta con backoff (1-30 s). Mientras está vivo,
    _config() no hace GET; al caer, el GET con TTL toma el relevo hasta la siguiente config del stream."""
    espera = 1.0
    while True:
        try:
            # El cliente del GET, no uno propio: crear otro monta su contexto TLS y bloquea
            # el loop decenas de ms, lo bastante para que caduquen ops de Valkey (100 ms).
            async with _config_http().stream("GET", CONFIG_STREAM_URL, timeout=httpx.Timeout(
                    CONFIG_REFRESH_TIMEOUT_SECONDS, read=CONFIG_STREAM_READ_SECONDS)) as response:
                response.raise_for_status()
                async for data in _sse_configs(response.aiter_lines()):
                    candidate = json.loads(data)
                    if isinstance(candidate, dict):
                        _remember_config(candidate)
                        _config_stream_live[0] = True
                        espera = 1.0
        except asyncio.CancelledError:
            _config_stream_live[0] = False
            raise
        except Exception as exc:
            _warn_throttled("config-stream", f"session_router: stream de config caído ({exc!r}); GET hasta reconectar")
        _config_stream_live[0] = False
        await asyncio.sleep(espera + random.random())
        espera = min(espera * 2, 30.0)


def _redis_url(url=None):
    """requirepass obligatorio (mandato A): la contraseña llega por
    ExternalSecret -> env SESSION_ROUTER_REDIS_PASSWORD y se inyecta en la URL.
    Nunca se loguea."""
    url = url or REDIS_URL
    password = os.environ.get("SESSION_ROUTER_REDIS_PASSWORD") or ""
    if password:
        parts = urlsplit(url)
        netloc = f":{quote(password, safe='')}@{parts.hostname or 'localhost'}"
        if parts.port:
            netloc += f":{parts.port}"
        url = urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    return url


async def _redis():
    global _redis_client
    if _redis_client is not None:
        return _redis_client
    async with _redis_lock:
        if _redis_client is None:
            try:
                import redis.asyncio as aioredis
                _redis_client = aioredis.from_url(
                    _redis_url(),
                    # Presupuesto de SOCKET holgado (2 s): medido en vivo el 21-09,
                    # DNS=82 ms y conectar+AUTH en frío ≈ 220 ms — con 100 ms de
                    # socket_timeout NINGUNA conexión fría llegaba nunca, ni
                    # siquiera la escritura en background (el wait_for de 2 s no
                    # aplicaba: moría antes en el socket). El presupuesto
                    # del camino de la petición lo impone el
                    # asyncio.wait_for de _sticky_get, no el socket; la operación
                    # en curso se cancela y la conexión se descarta (fail-open).
                    socket_timeout=STICKY_WRITE_TIMEOUT_SECONDS,
                    socket_connect_timeout=STICKY_WRITE_TIMEOUT_SECONDS,
                    health_check_interval=REDIS_HEALTH_CHECK_INTERVAL,
                    decode_responses=True,
                )
                # Warmup en background: la primera conexión (DNS+TCP+AUTH) se paga
                # fuera del camino de la petición; sin esto, el primer GET sticky
                # de cada pod consumía su presupuesto de 100 ms en el handshake.
                _schedule(_redis_warmup(_redis_client))
            except Exception as exc:
                log.warning("session_router: redis no disponible (%s); fail-open", exc)
                return None
    return _redis_client


async def _redis_warmup(client):
    try:
        await asyncio.wait_for(client.ping(), timeout=STICKY_WRITE_TIMEOUT_SECONDS)
    except Exception as exc:
        _warn_throttled("redis_warmup", f"warmup de redis falló ({exc.__class__.__name__})")


async def _sticky_get(sid):
    try:
        client = await _redis()
        if client is None:
            return None
        value = await asyncio.wait_for(
            client.get(f"{STICKY_KEY_PREFIX}{sid}"),
            timeout=REDIS_OP_TIMEOUT_SECONDS,
        )
        return value if value in ("local", "alibaba") else None
    except Exception as exc:
        # Fail-open (sesión tratada como fresca) pero ya no EN SILENCIO: el QA
        # live del 21-09 mostró sesiones ligadas a alibaba re-evaluadas como
        # frescas porque este timeout no dejaba rastro.
        _warn_throttled("sticky_get", f"sticky_get falló ({exc.__class__.__name__}); trato la sesión como fresca")
        return None


async def _sticky_set(sid, plan):
    """Fire-and-forget: programa la escritura en background y devuelve el
    control AL INSTANTE. Fix del defecto 1 del QA live (21-09): con el
    presupuesto de 100 ms en el camino de la petición, ~99% de las escrituras
    morían bajo carga (930+ fallos en 40 min, 6 claves escritas, 0 de plan
    local) — el sticky quedaba inoperativo justo cuando más falta hacía. La
    pérdida puntual se tolera por diseño: la siguiente petición re-intenta el
    vínculo."""
    _schedule(_sticky_set_bg(sid, plan))


def _sticky_ttl(plan):
    """TTL de inactividad del vínculo según su destino (ver STICKY_TTL_*)."""
    return STICKY_TTL_ALIBABA_SECONDS if plan == "alibaba" else STICKY_TTL_LOCAL_SECONDS


async def _sticky_set_bg(sid, plan):
    try:
        client = await _redis()
        if client is None:
            return
        await asyncio.wait_for(
            client.set(f"{STICKY_KEY_PREFIX}{sid}", plan, ex=_sticky_ttl(plan)),
            timeout=STICKY_WRITE_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        _warn_throttled("sticky_set", f"sticky_set falló ({exc.__class__.__name__}); fail-open")


def _parse_vllm_gauges(text, model_name=None):
    """(waiting, running) del texto Prometheus de vLLM o TensorFold para `model_name` (vacío: todas),
    sumando las series que haya (una por engine). (None, None) si no aparece ninguna."""
    model_name = VLLM_MODEL_NAME if model_name is None else model_name
    marca = f'model_name="{model_name}"' if model_name else ""
    waiting = running = None
    for line in (text or "").splitlines():
        if line.startswith("#") or marca not in line:
            continue
        nombre = line.split("{", 1)[0].split(" ", 1)[0]
        esperando = nombre in ("vllm:num_requests_waiting", "tensorfold:requests_waiting")
        if not esperando and nombre not in ("vllm:num_requests_running", "tensorfold:requests_running"):
            continue
        try:
            valor = float(line.rsplit(" ", 1)[1])
        except (IndexError, ValueError):
            continue
        if esperando:
            waiting = (waiting or 0.0) + valor
        else:
            running = (running or 0.0) + valor
    return waiting, running


def _parse_cache_capacity(text):
    """Capacidad KV total en TOKENS desde vllm:cache_config_info: un gauge-INFO
    (valor 1.0) cuya capacidad vive en los LABELLES. Medido en el head del
    residente el 28-09: la línea lleva `kv_cache_size_tokens="2775211"` — el
    número EXACTO del log de arranque «GPU KV cache size: 2,775,211 tokens» —
    y ESE manda. El producto num_gpu_blocks × block_size (1895 × 1664 =
    3.15M) SOBREESTIMA ~14 % en el modelo híbrido: el estado Mamba se come una
    parte de la cache, así que el producto queda como fallback para vLLM viejos
    sin la etiqueta. None si la línea no está (motor sin arrancar, vLLM cambió
    el métrico, o num_gpu_blocks="None" antes de la profilaxis): la válvula de
    presupuesto se APAGA (fail-open). Si hubiera varias líneas (varios engines)
    manda la mayor."""
    best = None
    for line in (text or "").splitlines():
        if line.startswith("#") or "vllm:cache_config_info" not in line:
            continue
        m_exact = re.search(r'kv_cache_size_tokens="(\d+)"', line)
        if m_exact:
            tokens = int(m_exact.group(1))
        else:
            # `(?<![a-z_])` porque la línea híbrida trae también
            # mamba_block_size="16": sin el guard, re.search lo pescaría.
            m_blocks = re.search(r'num_gpu_blocks="(\d+)"', line)
            m_size = re.search(r'(?<![a-z_])block_size="(\d+)"', line)
            if not (m_blocks and m_size):
                continue
            try:
                tokens = int(m_blocks.group(1)) * int(m_size.group(1))
            except ValueError:
                continue
        if tokens > 0 and (best is None or tokens > best):
            best = tokens
    if best is None or _valve_profile["name"] != "llm-ds":
        return best
    return best + _nvme_ring_tokens(text)


def _nvme_ring_tokens(text):
    """Tokens que caben además en el anillo NVMe del DeepSeek (INFRA-2344): nvme_num_slots de
    vllm:kv_offload_config_info × effective_attention_block_size de vllm:cache_config_info (256; block_size es
    128 en este híbrido y contaría la mitad). Cada rango guarda su trozo de los
    mismos bloques, así que no se multiplica por rangos. Sin alguna de las dos etiquetas, 0."""
    slots = re.search(r'^vllm:kv_offload_config_info\{.*\bnvme_num_slots="(\d+)"', text or "", re.M)
    size = re.search(r'^vllm:cache_config_info\{.*\beffective_attention_block_size="(\d+)"', text or "", re.M)
    return int(slots.group(1)) * int(size.group(1)) if slots and size else 0


# INFRA-2386: el mismo lector de métricas despierta las esperas del pod,
# incluso si la petición que acabó no contaba para ningún tope de Orca.
esperas_flash = set()


def _note_vllm_sample(waiting, running, now=None):
    """Registra una lectura. `since` = desde cuándo la cola NO se ha vaciado."""
    now = time.monotonic() if now is None else now
    _vllm_queue["waiting"] = waiting
    _vllm_queue["running"] = running
    _vllm_queue["read_at"] = now
    if waiting and waiting > 0:
        if _vllm_queue["since"] is None:
            _vllm_queue["since"] = now
    else:
        _vllm_queue["since"] = None
        for evento in esperas_flash:
            evento.set()


async def _poll_vllm_once(client):
    """Un ciclo sobre TODOS los backends del pool (DGX-852: TP=2 y TP=1).

    Suma cola y capacidad sobre los que contestan: la válvula decide sobre el
    pool, no sobre un motor. Un URL que falla se salta y no invalida a los
    demás (fail-open como con uno solo). Si no contesta NINGUNO no se anota
    nada: último-bueno, la válvula sigue decidiendo con lo que ya sabía."""
    perfil = _valve_profile["name"]
    waiting = running = capacity = None
    completo = True
    for url in VLLM_METRICS_URLS:
        try:
            response = await client.get(url)
            response.raise_for_status()
            if perfil != _valve_profile["name"]:
                return  # no publicar la muestra del perfil anterior tras un cambio
            _vllm_up[url] = time.monotonic()
            w, r = _parse_vllm_gauges(response.text)
            if w is None or r is None:
                completo = False
            if w is not None:
                waiting = (waiting or 0.0) + w
                running = (running or 0.0) + (r or 0.0)
                _vllm_by_url[url] = (w, r or 0.0, time.monotonic())
                _claims_since_read[url] = 0
            # Capacidad KV (27-09): MISMA lectura que la cola, cero I/O extra.
            c = _parse_cache_capacity(response.text)
            if c:
                capacity = (capacity or 0) + c
        except Exception as exc:
            _warn_throttled(f"vllm_poll:{url}",
                            f"sondeo de la cola de vLLM falló en {url} ({exc.__class__.__name__}); "
                            "se suma sin ese backend")
    if perfil != _valve_profile["name"]:
        return
    if waiting is not None:
        _note_vllm_sample(waiting, running if completo else None)
    if capacity:
        _kv_capacity["tokens"] = capacity
        _kv_capacity["read_at"] = time.monotonic()


async def _poll_vllm_forever():
    client = httpx.AsyncClient(timeout=httpx.Timeout(VLLM_POLL_TIMEOUT_SECONDS))
    while True:
        await _poll_vllm_once(client)
        await asyncio.sleep(VLLM_POLL_SECONDS)


def _ensure_vllm_poller():
    """Arranca el sondeo la primera vez que hace falta (y lo rearranca si murió)."""
    global _vllm_poller
    if _vllm_poller is None or _vllm_poller.done():
        _vllm_poller = asyncio.create_task(_poll_vllm_forever())


# ── Presupuesto KV: HASH de sesiones (27-09-2026) ───────────────────────────


def _estimate_prompt_tokens(data, tracker=None, alias=None):
    """Tokens del prompt, ESTIMADOS: caracteres / chars_per_token. El número
    real lo manda vLLM al acabar el prefill — tarde para decidir dónde se
    sirve. Mismo criterio que prompt_chars() del tracker
    (active_request_tracking.py, duplicado a propósito para no acoplar el
    import): recorre el body sin serializarlo, no cuenta el base64 de los
    adjuntos (sus tokens no salen de sus caracteres) e ignora cache_control.
    chars_per_token lo aporta el tracker APRENDIDO de las peticiones reales,
    POR ALIAS (SC-2804); sin tracker o alias sin muestra, 3,5. Un turno de
    Claude Code son ~300 KB: la misma vuelta que el tracker ya da por
    petición, sub-milisegundos, dentro del presupuesto (mandato 10).
    Cualquier forma rara => None => la válvula no bloquea (fail-open)."""
    try:
        if not isinstance(data, dict):
            return None
        total = 0
        stack = [data.get(key) for key in (
            "system", "instructions", "messages", "input", "prompt", "tools")]
        media = frozenset(("image", "image_url", "input_image", "input_audio",
                           "document", "file"))
        while stack:
            node = stack.pop()
            if isinstance(node, str):
                if node.startswith("data:") and len(node) > 1024:
                    continue
                total += len(node)
            elif isinstance(node, dict):
                # Mismo criterio que prompt_chars: un `type` que no es string
                # (una propiedad de un JSON-Schema que se llama `type`) reventaba
                # el recorrido y el try/except de arriba devolvia None -> la
                # valvula KV se quedaba ciega justo con los turnos de Claude Code.
                block_type = node.get("type")
                if isinstance(block_type, str) and block_type in media:
                    continue
                for key, value in node.items():
                    if key == "cache_control":
                        continue
                    total += len(key)
                    stack.append(value)
            elif isinstance(node, (list, tuple)):
                stack.extend(node)
        if total <= 0:
            return None
        cpc_fn = getattr(tracker, "cpc_for", None)
        cpc = cpc_fn(alias) if cpc_fn is not None else FALLBACK_CHARS_PER_TOKEN
        return int(total / float(cpc)) + 1
    except Exception:
        return None


def _sessions_aggregate(raw, now=None, idle_s=None, prune_s=None):
    """De un HGETALL {sid: json{t,ts}}: (suma de las sesiones VIVAS, nº vivas,
    campos a podar). Viva = actividad en los últimos idle_s (precedencia 4b).
    Se poda lo muerto hace más de prune_s — por encima de cualquier TTL
    sticky: la entrada ya no sirve (la sesión que vuelva se re-anota como
    nueva o como fresh). La poda por HDEL es idempotente entre réplicas; la
    carrera (otro pod renueva el campo entre el HGETALL y el HDEL) a lo sumo
    borra una entrada viva que la siguiente petición reescribe: subestima
    brevemente, la dirección fail-open de siempre."""
    now = time.time() if now is None else now
    idle_s = DEFAULT_SESSION_IDLE_S if idle_s is None else idle_s
    if prune_s is None:
        prune_s = max(STICKY_TTL_ALIBABA_SECONDS, STICKY_TTL_LOCAL_SECONDS, idle_s) + 60
    total = 0
    n = 0
    stale = []
    for sid, value in (raw or {}).items():
        try:
            entry = json.loads(value)
            ts = float(entry["ts"])
            tokens = int(entry["t"])
        except (TypeError, ValueError, KeyError):
            stale.append(str(sid))
            continue
        if now - ts > prune_s:
            stale.append(str(sid))
            continue
        if now - ts <= idle_s:
            total += tokens
            n += 1
    return total, n, stale


async def _sessions_write_bg(sid, tokens):
    try:
        client = await _redis()
        if client is None:
            return
        await asyncio.wait_for(
            client.hset(SESSIONS_HASH_KEY, sid,
                        json.dumps({"t": int(tokens), "ts": time.time()})),
            timeout=STICKY_WRITE_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        _warn_throttled("sessions_write", f"registro de sesión en el HASH falló ({exc.__class__.__name__}); fail-open")


def _sessions_write(sid, tokens):
    """Fire-and-forget (como _sticky_set): el camino de la petición no espera
    a Valkey. Solo peticiones servidas por el residente: son las que ocupan
    la KV cache local."""
    if sid and tokens:
        _schedule(_sessions_write_bg(sid, tokens))


async def _poll_sessions_forever():
    while True:
        try:
            client = await _redis()
            if client is not None:
                config = await _config_ready()
                raw = await asyncio.wait_for(
                    client.hgetall(SESSIONS_HASH_KEY),
                    timeout=KV_POLL_TIMEOUT_SECONDS,
                )
                total, n, stale = _sessions_aggregate(
                    raw, idle_s=_cfg_int(config, "session_idle_s", DEFAULT_SESSION_IDLE_S))
                if stale:
                    try:
                        await asyncio.wait_for(
                            client.hdel(SESSIONS_HASH_KEY, *stale),
                            timeout=KV_POLL_TIMEOUT_SECONDS,
                        )
                    except Exception as exc:
                        _warn_throttled("sessions_prune", f"poda del HASH falló ({exc.__class__.__name__}); sigue viva la última suma")
                _kv_sessions["total"] = total
                _kv_sessions["n"] = n
                _kv_sessions["read_at"] = time.monotonic()
        except Exception as exc:
            _warn_throttled("sessions_poll", f"sondeo del HASH de sesiones falló ({exc.__class__.__name__}); válvula KV apagada")
        await asyncio.sleep(KV_POLL_SECONDS)


def _ensure_sessions_poller():
    """Arranca el sondeo del HASH la primera vez que hace falta (y lo rearranca si murió)."""
    global _kv_poller
    if _kv_poller is None or _kv_poller.done():
        _kv_poller = asyncio.create_task(_poll_sessions_forever())


# ── Nacimiento en Alibaba (regla de retorno 4c) ─────────────────────────────


async def _albind_touch_bg(sid):
    try:
        client = await _redis()
        if client is None:
            return

        async def _touch():
            key = f"{ALBIND_KEY_PREFIX}{sid}"
            # SETNX: el primer vínculo manda (se mide DESDE el nacimiento, no
            # desde la última actividad). Si la key ya existe solo se empuja
            # su TTL (EXPIRE, el valor NO se toca): una sesión ligada a
            # Alibaba más de 24 h no puede quedarse sin reloj porque la key
            # venza.
            if not await client.set(key, time.time(), ex=ALBIND_TTL_SECONDS, nx=True):
                await client.expire(key, ALBIND_TTL_SECONDS)

        await asyncio.wait_for(_touch(), timeout=STICKY_WRITE_TIMEOUT_SECONDS)
    except Exception as exc:
        _warn_throttled("albind_touch", f"registro de nacimiento en Alibaba falló ({exc.__class__.__name__}); fail-open")


def _albind_touch(sid):
    if sid:
        _schedule(_albind_touch_bg(sid))


async def _albind_clear_bg(sid):
    try:
        client = await _redis()
        if client is None:
            return
        await asyncio.wait_for(
            client.delete(f"{ALBIND_KEY_PREFIX}{sid}"),
            timeout=STICKY_WRITE_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        _warn_throttled("albind_clear", f"borrado de nacimiento en Alibaba falló ({exc.__class__.__name__}); fail-open")


def _albind_clear(sid):
    """Al volver a local la sesión deja de estar «nacida en Alibaba»: la
    próxima mudanza mide el reloj desde cero."""
    if sid:
        _schedule(_albind_clear_bg(sid))


async def _albind_get(sid):
    """Época de nacimiento en Alibaba o None. Va EN el camino de la petición
    (la regla de retorno decide ahora) con el mismo presupuesto que
    _sticky_get: sin dato, el retorno por tiempo NO actúa y la sesión sigue
    en Alibaba = comportamiento de hoy (fail-open)."""
    try:
        client = await _redis()
        if client is None:
            return None
        value = await asyncio.wait_for(
            client.get(f"{ALBIND_KEY_PREFIX}{sid}"),
            timeout=REDIS_OP_TIMEOUT_SECONDS,
        )
        return float(value) if value else None
    except Exception as exc:
        _warn_throttled("albind_get", f"albind_get falló ({exc.__class__.__name__}); sin retorno por tiempo")
        return None


async def _poll_sidecar_forever():
    headers = {}
    master_key = os.environ.get("LITELLM_MASTER_KEY") or ""
    if master_key:
        headers["Authorization"] = f"Bearer {master_key}"
    client = httpx.AsyncClient(timeout=SIDECAR_POLL_TIMEOUT_SECONDS)
    while True:
        try:
            aggregate = await client.get(SIDECAR_URL, headers=headers)
            aggregate.raise_for_status()
            own = await client.get(SIDECAR_LOCAL_URL, headers=headers)
            own.raise_for_status()
            own_ids = {
                row.get("request_id")
                for row in ((own.json() or {}).get("active") or [])
                if isinstance(row, dict)
            }
            _sidecar_remote["rows"] = [
                row
                for row in ((aggregate.json() or {}).get("active") or [])
                if isinstance(row, dict) and row.get("request_id") not in own_ids
            ]
            _sidecar_remote["read_at"] = time.monotonic()
        except Exception as exc:
            _warn_throttled("sidecar_poll", f"sondeo del sidecar de peticiones en vuelo falló ({exc.__class__.__name__}); solo cuento este pod")
        await asyncio.sleep(SIDECAR_POLL_SECONDS)


def _ensure_sidecar_poller():
    """Arranca el sondeo del sidecar la primera vez que hace falta (y lo rearranca si murió)."""
    global _sidecar_poller
    if _sidecar_poller is None or _sidecar_poller.done():
        _sidecar_poller = asyncio.create_task(_poll_sidecar_forever())


def _queue_stuck(now=None):
    """True si la cola de vLLM lleva >= WAIT_TOLERANCE_SECONDS sin vaciarse; False si
    no; None si no hay lectura fresca (=> la válvula de cola no actúa)."""
    now = time.monotonic() if now is None else now
    read_at = _vllm_queue["read_at"]
    if read_at is None or now - read_at > VLLM_STALE_SECONDS:
        return None
    since = _vllm_queue["since"]
    return since is not None and now - since >= WAIT_TOLERANCE_SECONDS


def _pool_slots(now=None):
    """Suma del tope de los servidores con /metrics fresco (DGX-897). None si no
    se sabe: topes que no casan con los URL o ningun servidor fresco."""
    now = time.monotonic() if now is None else now
    if len(VLLM_SLOTS) != len(VLLM_METRICS_URLS):
        return None
    vivos = [s for url, s in zip(VLLM_METRICS_URLS, VLLM_SLOTS)
             if now - _vllm_up.get(url, float("-inf")) <= VLLM_STALE_SECONDS]
    return sum(vivos) if vivos else None


async def _inflight_resident(tracker, vistos=None):
    """Peticiones en vuelo al residente (mandato 1): este pod por el tracker
    in-process (exacto) + las OTRAS réplicas por la última lectura del sondeo del
    sidecar :4001 (agregado menos /local, ver _poll_sidecar_forever), deduplicando
    por request_id. None => contador
    desconocido => la válvula NO actúa (fail-open hacia admitir local, con el
    semaphore duro de 4 por pod del Router (8 en el TP=2) detrás protegiendo igual)."""
    local_ids = set()
    local_n = 0
    try:
        snapshot = tracker.snapshot() if tracker is not None else {}
        for rid, row in (snapshot or {}).items():
            if isinstance(row, dict) and row.get("model") in RESIDENT_FAMILY:
                local_n += 1
                local_ids.add(rid)
    except Exception as exc:
        log.warning("session_router: tracker snapshot falló (%s); sin válvula", exc)
        return None
    remote_n = 0
    _ensure_sidecar_poller()
    rows = _sidecar_remote["rows"]
    read_at = _sidecar_remote["read_at"]
    if rows is not None and read_at is not None and time.monotonic() - read_at <= SIDECAR_STALE_SECONDS:
        for row in rows:
            if row.get("model") in RESIDENT_FAMILY and row.get("request_id") not in local_ids:
                remote_n += 1
                if row.get("request_id"):
                    local_ids.add(row["request_id"])
    # Sin lectura fresca (sidecar mudo, par caído, recién arrancado): solo lo local,
    # que subestima => admite de más en local, la dirección fail-open. El semaphore
    # 8 por pod sigue topando.
    if vistos is not None:
        vistos.update(local_ids)
    return local_n + remote_n


def _is_bot_session(config, claude_class, key_alias):
    """Prioridad (27-09-2026): el interactivo va primero. Bot = clase company
    (los roles autónomos de la compañía corren en segundo plano) o alias de
    virtual key en bot_keys (hermes-batch, aurora-rca). claude-cli/opencode/
    open-webui NO son bot. Sin key alias o config vieja: no bot (fail-open
    hacia local). La clase es falsificable (dgx.claude.class-header.v1) y el
    alias lo pone la key: el único efecto de mentir es que la sesión se
    admita con el umbral alto en vez del bajo — auto-perjuicio, sin escalar
    privilegios."""
    if claude_class == COMPANY_CLASS:
        return True
    if not key_alias:
        return False
    bots = config.get("bot_keys")
    if not isinstance(bots, (list, tuple, set)):
        bots = DEFAULT_BOT_KEYS
    return key_alias in bots


def _kv_budget_state(config, est, is_bot):
    """(limite_tokens, capacidad, suma_viva) o None si la válvula no puede
    decidir: capacidad desconocida (el residente no expone
    cache_config_info — p.ej. tras un cambio de modelo aún sin sondeo), HASH
    sin lectura fresca, o prompt sin estimar. El camino de la petición NO
    hace I/O: lee los cachés que escriben los sondeos. None = APAGADA =
    comportamiento actual (fail-open). El límite es un PORCENTAJE de la
    capacidad descubierta, nunca un número fijo de tokens: al cambiar el
    residente cambia la cache (27-09: 2.775.211 tokens con qwen38-flash-next
    TP=2)."""
    global _kv_no_capacity_logged
    capacity = _kv_capacity["tokens"]
    if capacity is None:
        if not _kv_no_capacity_logged:
            _kv_no_capacity_logged = True
            log.warning(
                "session_router: capacidad KV desconocida (vllm:cache_config_info no visto); "
                "válvula de presupuesto APAGADA (fail-open)")
        return None
    total = _kv_sessions["total"]
    read_at = _kv_sessions["read_at"]
    if total is None or read_at is None or time.monotonic() - read_at > KV_STALE_SECONDS:
        return None
    if est is None:
        return None
    pct = _cfg_int(
        config, "bot_budget_pct" if is_bot else "kv_budget_pct",
        DEFAULT_BOT_BUDGET_PCT if is_bot else DEFAULT_KV_BUDGET_PCT,
    )
    return capacity * pct / 100.0, capacity, total


def _kv_blocks(config, est, is_bot):
    """No cabe un prefijo nuevo o de retorno; nunca expulsa a una sesión local."""
    state = _kv_budget_state(config, est, is_bot)
    if state is None:
        return False
    limit, _capacity, total = state
    return est + total > limit


async def _may_return_local(config, sid, est, is_bot):
    """Regla de retorno (precedencia 4c) para una sesión ya ligada a Alibaba:
    motivo de retorno o None (sigue en Alibaba). Vuelve si (a) compactó — su
    prompt actual <= return_max_tokens — y cabe, o (c) nació en Alibaba hace
    >= alibaba_return_after_s y cabe. «Cabe» = prompt actual + sesiones
    locales vivas <= umbral; sin datos de presupuesto se admite el retorno
    (fail-open hacia local, la dirección de todo el módulo). El (b) «sesión
    nueva» no vive aquí: una sesión sin binding entra fresh por 4b."""
    state = _kv_budget_state(config, est, is_bot)
    if state is not None and est is not None and est + state[2] > state[0]:
        return None
    return_max = _cfg_int(config, "return_max_tokens", DEFAULT_RETURN_MAX_TOKENS)
    if est is not None and est <= return_max:
        return "compactada"
    after_s = _cfg_int(config, "alibaba_return_after_s", DEFAULT_ALIBABA_RETURN_AFTER_S)
    born = await _albind_get(sid)
    if born is not None and time.time() - born >= after_s:
        return "temporizada"
    return None


def _resident_slots(config):
    """Plazas del residente: el techo del panel o la suma de los servidores vivos, el menor."""
    pool = _pool_slots()
    return config["local_slots"] if pool is None else min(config["local_slots"], pool)


async def plazas_flash(config, info, tracker):
    """Huecos REALES (no de cola) y reservas ya observadas, para el Lua de Orca."""
    vistos = set()
    inflight = await _inflight_resident(tracker, vistos)
    q = _vllm_queue
    if (info["model"] not in RESIDENT_FAMILY or inflight is None or q["waiting"] != 0
            or q["running"] is None or q["read_at"] is None
            or time.monotonic() - q["read_at"] > VLLM_STALE_SECONDS
            or _pool_slots() is None or config["default_plan"] != "local"
            or config["session_plans"].get(info["sid"]) in PLANES
            or _kv_blocks(config, info["est"], _is_bot_session(config, info["class"], info["alias"]))):
        return 0, ()
    return max(0, _resident_slots(config) - max(inflight, int(q["running"]))), vistos


async def _hay_plaza(config, tracker):
    """¿Entraría AHORA sin hacer cola? Contador o lectura desconocidos => sí (fail-open hacia local)."""
    inflight = await _inflight_resident(tracker)
    return not _vllm_queue["waiting"] and (inflight is None or inflight < _resident_slots(config))


def _group_in_cooldown(model_name):
    """True si TODO el grupo está en cooldown; False si queda algún deployment
    utilizable; None si no se pudo saber (=> degradar, mandato 5). API pública
    del Router, en proceso y síncrona; lazy import para no acoplar el arranque."""
    try:
        from litellm.proxy.proxy_server import llm_router
        if llm_router is None:
            # El defecto 2 del QA live (default_plan=alibaba sin reescritura ni
            # rastro) pasó por caminos mudos como este: ahora dicen por qué.
            _warn_throttled("cooldown_router", "llm_router sin inicializar; overflow degradado")
            return None
        model_ids = llm_router.get_model_ids(model_name=model_name)
        if not model_ids:
            _warn_throttled(
                "cooldown_ids_" + str(model_name),
                f"get_model_ids vacío para {model_name!r}; overflow degradado")
            return None
        cooling = llm_router.cooldown_cache.get_active_cooldowns(model_ids, None)
        return len(cooling) >= len(model_ids)
    except Exception as exc:
        log.warning("session_router: consulta de cooldown falló (%s); degrado", exc)
        return None


# Plan «claude» de una sesion (DGX-1099): antes lo aplicaba el claude-router del x86
# (CLAUDE_ROUTER_CLAUDE_PLAN_*), ahora que Claude se sirve aqui (entradas claude-acct-*,
# cuenta elegida por claude_account_filter). El destino trae SU ventana y SU tope.
CLAUDE_PLAN_MODEL = os.environ.get("SESSION_ROUTER_CLAUDE_PLAN_MODEL", "claude-opus-5")
CLAUDE_PLAN_BETA = os.environ.get("SESSION_ROUTER_CLAUDE_PLAN_BETA", "context-1m-2025-08-07")
CLAUDE_PLAN_MAX_TOKENS = int(os.environ.get("SESSION_ROUTER_CLAUDE_PLAN_MAX_TOKENS", "64000"))


def _rewrite_to_claude(data, sid, reason, modelo=None):
    """Residente -> Claude con el modelo, la beta de ventana larga y el tope del plan."""
    original = data.get("model")
    modelo = modelo or CLAUDE_PLAN_MODEL
    data["model"] = modelo
    data.pop("api_base", None)
    data.pop("api_key", None)
    if CLAUDE_PLAN_MAX_TOKENS and isinstance(data.get("max_tokens"), int) \
            and data["max_tokens"] > CLAUDE_PLAN_MAX_TOKENS:
        data["max_tokens"] = CLAUDE_PLAN_MAX_TOKENS
    if CLAUDE_PLAN_BETA:
        headers = data.get("extra_headers") if isinstance(data.get("extra_headers"), dict) else {}
        betas = [b for b in str(headers.get("anthropic-beta") or "").split(",") if b.strip()]
        if CLAUDE_PLAN_BETA not in betas:
            betas.append(CLAUDE_PLAN_BETA)
        data["extra_headers"] = {**headers, "anthropic-beta": ",".join(betas)}
    metadata = data.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
        data["metadata"] = metadata
    metadata["_session_routing_rerouted"] = True
    metadata["_session_routing_reason"] = reason
    metadata["_router_original_model"] = original
    metadata["_router_resolved_model"] = modelo
    log.warning("session_router: %r -> %r (razon=%s, sid=%s)", original, modelo, reason, sid or "-")


def _rewrite(data, sid, reason):
    """Residente -> Alibaba. Espejo del desvío de visión: se limpian api_base/
    api_key (el grupo de Alibaba lleva los suyos en el model_list) y se marcan
    el modelo original/resuelto + el marcador de reroute (mandato 3)."""
    original = data.get("model")
    target = RESIDENT_TWINS.get(original, OVERFLOW_MODEL)
    data["model"] = target
    data.pop("api_base", None)
    data.pop("api_key", None)
    metadata = data.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
        data["metadata"] = metadata
    metadata["_session_routing_rerouted"] = True
    metadata["_session_routing_reason"] = reason
    metadata["_router_original_model"] = original
    metadata["_router_resolved_model"] = target
    # WARNING: el proceso proxy filtra los INFO de este logger (medido 21-09);
    # una reescritura es siempre notable y tiene que verse en el log vivo.
    log.warning(
        "session_router: %r -> %r (razon=%s, sid=%s)",
        original, target, reason, sid or "-",
    )


# ── Afinidad de sesion por CUENTA de Alibaba (26-09-2026, rehecha 28-09) ──
# Cada grupo `alibaba-*` tiene un deployment por cuenta del Token Plan
# (`-k1`, `-k2`). El cache de contexto de Model Studio es POR CUENTA:
# partir una conversacion entre cuentas paga el prefijo entero en cada salto. Desde el 28-09 el filtro es
# PROPIO (alibaba_account_filter, mas abajo: un pin sesion -> cuenta para
# todos los grupos); el session_affinity nativo por grupo quedo retirado.
# Este modulo:
#   (a) estampa metadata["session_id"] con el sid PROPIO del hook en toda
#       peticion que va a un grupo `alibaba-*`. El id que manda el cliente
#       no vale — se PISA deliberadamente (AFFINITY_CHARS: opencode manda
#       22 distintos por conversacion). Es la llave del pin de cuenta.
#   (b) monta una vez la Valkey del namespace sobre el DualCache del
#       Router (cooldowns compartidos entre replicas).
#   (c) activa cada cuenta extra SOLO si existe: ensure_alibaba_accounts_active
#       sube los -k2 de order 2 a 1 en memoria cuando su key
#       (ALIBABA_EXTRA_KEY_ENVS) esta en el entorno. Sin la key RETIRA esos
#       deployments del Router; con una sola cuenta no estampa sid (la
#       afinidad corre antes que el filtro de order: con un -kN sin key
#       cargado, una sesion nacida en un cooldown del -k1 quedaba clavada a
#       un 401). Si este hook no carga (el fallo peor), el order: 2 del YAML
#       sigue siendo la inercia: sembrar + rollout = activado, sin paso manual.
# Fail-open: sin sid no se filtra (shuffle puro); sin Valkey la cuenta de una
# sesion nueva sigue siendo la misma en los dos pods (eleccion determinista).

# CONTRACT: dgx.session-router.deployment-affinity-key.v1 (DEPRECATED 28-09)
# (ancla: deployment_affinity:v1:) Solo se LEE, para sembrar la cuenta de las
# sesiones que ya tenian pin nativo por grupo; nadie las escribe ya.

# Cuenta extra del Token Plan -> env con su key (la cuenta 1, DASHSCOPE_API_KEY,
# es la base y no se retira nunca). k2 = me@e-dani.com (28-09). La k3
# (correo@e-dani.com) se retiro el 27-12-2026 (INFRA-2207).
ALIBABA_EXTRA_KEY_ENVS = {"k2": "DASHSCOPE_API_KEY_2"}
_alibaba_accounts_checked = False
_affinity_redis_tried = False


def ensure_alibaba_accounts_active():
    """Una vez por proceso, por cada cuenta extra de ALIBABA_EXTRA_KEY_ENVS:

    - Con su key en el entorno: sube sus `-kN` de order 2 a order 1 EN
      MEMORIA (el minimo de orders las incluye en el reparto; la afinidad
      por sesion decide cual).
    - Sin ella: RETIRA sus `-kN` del Router (delete_deployment). Motivo,
      verificado en la fuente v1.100.0: el filtro de afinidad corre ANTES
      que el de `order` (router.py async_get_healthy_deployments) y el pin
      se reclama en el pre-call. Una sesion nueva que naciera durante un
      cooldown del -k1 quedaba clavada al -kN SIN key: 401 en cada vuelta,
      y el pin se renovaba solo (keepalive) mientras la sesion viviera.
      Sin ese -kN cargado, un cooldown del -k1 sigue la cadena de fallback
      normal en vez de estrellarse contra un 401 seguro.

    Si este hook no carga, el order: 2 del YAML sigue siendo la inercia.
    La key llega por env del pod: sembrar en 1Password + rollout restart
    = activado, sin tocar git."""
    global _alibaba_accounts_checked
    if _alibaba_accounts_checked:
        return
    _alibaba_accounts_checked = True
    try:
        from litellm.proxy.proxy_server import llm_router
        if llm_router is None:
            _alibaba_accounts_checked = False  # router aun sin montar: reintentar
            return
        por_cuenta = {account: [] for account in ALIBABA_EXTRA_KEY_ENVS}
        for entry in list(getattr(llm_router, "model_list", [])):
            if isinstance(entry, dict):
                info = entry.get("model_info") or {}
                params = entry.get("litellm_params")
            else:
                info = getattr(entry, "model_info", None)
                params = getattr(entry, "litellm_params", None)
            info_id = info.get("id") if isinstance(info, dict) else getattr(info, "id", None)
            m = _ACCOUNT_RE.search(info_id) if isinstance(info_id, str) else None
            if m and m.group(1) in por_cuenta:
                por_cuenta[m.group(1)].append((info_id, params))
        for account, env in ALIBABA_EXTRA_KEY_ENVS.items():
            deps = por_cuenta[account]
            if os.environ.get(env):
                for _, params in deps:
                    if isinstance(params, dict):
                        params["order"] = 1
                    elif params is not None:
                        params.order = 1
                log.warning("session_router: %s presente -> %s deployments -%s en el reparto (order 1)", env, len(deps), account)
            else:
                retirados = sum(1 for info_id, _ in deps if llm_router.delete_deployment(id=info_id) is not None)
                log.warning("session_router: sin %s -> %s deployments -%s retirados del Router", env, retirados, account)
    except Exception as exc:
        _warn_throttled("alibaba_cuentas", f"gestion de cuentas extra fallida ({exc.__class__.__name__}); queda el order 2 del YAML")


def alibaba_varias_cuentas():
    """Hay mas de una cuenta con key (la 1 siempre la tiene)."""
    return any(os.environ.get(env) for env in ALIBABA_EXTRA_KEY_ENVS.values())


def ensure_affinity_redis():
    """Una vez por proceso: si el DualCache del Router no tiene tier de
    redis, montar la Valkey del namespace (misma URL y password que el
    sticky). No se reintenta: el precio de fallar es afinidad por pod, no
    error. `_update_redis_cache` solo escribe si el tier esta vacio, asi
    que dos replicas del hook montando a la vez no se pisan."""
    global _affinity_redis_tried
    if _affinity_redis_tried:
        return
    _affinity_redis_tried = True
    try:
        from litellm.proxy.proxy_server import llm_router
        if llm_router is None or llm_router.cache.redis_cache is not None:
            return
        from litellm.caching.redis_cache import RedisCache
        parts = urlsplit(REDIS_URL)
        cache = RedisCache(
            host=parts.hostname or "localhost",
            port=parts.port or 6379,
            password=os.environ.get("SESSION_ROUTER_REDIS_PASSWORD") or None,
            db=int((parts.path or "/0").lstrip("/") or 0),
            # El claim y la lectura del pin van EN el camino de la peticion
            # (litellm los espera): tope duro, Valkey colgada no
            # puede estirar un chat. 5 s era el default de RedisCache.
            socket_timeout=2.0,
            socket_connect_timeout=2.0,
        )
        llm_router._update_redis_cache(cache=cache)
        log.warning("session_router: tier redis montado en el DualCache del Router (afinidad cross-pod)")
    except Exception as exc:
        _warn_throttled("affinity_redis", f"tier redis no montado ({exc.__class__.__name__}); pines por pod")


def stamp_alibaba_session_affinity(data):
    """metadata["session_id"] = sid del hook para peticiones `alibaba-*`
    (incluida la reescrita residente->Alibaba, que ya ve el nombre final).
    Devuelve el sid estampado o None. Sin sid, o con una sola cuenta, no se toca nada."""
    ensure_alibaba_accounts_active()
    if not str(data.get("model") or "").startswith(ALIBABA_PREFIX):
        return None
    # Con UNA cuenta la afinidad no aporta nada y es la que puede atrapar
    # una sesion en un -kN sin key (ver ensure_alibaba_accounts_active): sin
    # keys extra no hay sid, no hay pin, y manda el filtro de `order`.
    if not alibaba_varias_cuentas():
        return None
    ensure_affinity_redis()
    sid = _session_id(data) or _prefix_affinity_key(data)
    if not sid:
        return None
    metadata = data.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
        data["metadata"] = metadata
    metadata["session_id"] = str(sid)
    return metadata["session_id"]


# ── Afinidad por CUENTA de Alibaba (28-09-2026) ──────────────────────────────
#
# Una sesion vive en UNA cuenta, en TODOS los grupos `alibaba-*`, y no se mezcla.
# Sustituye al session_affinity nativo del Router (DeploymentAffinityCheck), que
# auditado el 28-09 contra la fuente pineada v1.100.0 tenia tres huecos:
#   1. El pin era POR GRUPO (`deployment_affinity:v1:session:<grupo>:...`): la
#      misma conversacion en `alibaba-q38-max` y en `alibaba-q38-flash` podia
#      quedar en cuentas distintas.
#   2. Con el deployment clavado en cooldown, el filtro devolvia TODOS los sanos:
#      esa peticion iba a la otra cuenta, el pin seguia en la primera y la
#      sesion volvia a ella al acabar el cooldown — ida y vuelta, fria las dos.
#   3. TTL de 1 h de inactividad SIN proporcion al cupo: al volver tras el hueco
#      se re-sorteba a ciegas (50/50) y, con el hueco 2, la conversacion saltaba
#      de cuenta pagando el prefijo en cada salto. Lo que hace caro un re-sorteo
#      es que el prefijo AUN este vivo; pasado el hueco ya esta frio en las dos
#      cuentas, asi que mudar sale gratis y repartir bien importa (DGX-592).
#
# Aqui:
#   - Clave `alibaba_account_pin:v1:<api-key-hash>:<sid>` -> "k1" | "k2" en la
#     Valkey del session router (misma URL/password). TTL de inactividad (el del
#     vinculo de plan a Alibaba) renovado por keepalive en cada acierto.
#   - Cuenta de una sesion NUEVA o CADUCADA = hash(api-key-hash, sid, epoca) por
#     tramos de peso, con epoca = floor(ahora / TTL del pin) (DGX-639): las dos
#     replicas eligen LA MISMA sin hablar entre si, asi que ni un corte de
#     Valkey ni una carrera entre pods mezclan una sesion nueva. El SET NX solo
#     guarda la eleccion (y las mudanzas).
#   - Si la cuenta de la sesion no tiene deployment SANO en el grupo pedido
#     (cooldown, retirada), la sesion se MUDA entera a la otra cuenta y el pin
#     se reescribe: no hay ida y vuelta. Es la unica forma de cambiar de cuenta,
#     queda en el log y en `ACCOUNT_AFFINITY_STATS["moves"]`.
#   - Sesiones que ya tenian pin nativo por grupo: se respeta esa cuenta la
#     primera vez (siembra), para que el cambio de mecanismo no mueva a nadie.
#   - Sin sid (ni cabecera ni prefijo) se sortea la cuenta por cupo con
#     `draw_account` (DGX-619, octubre 2026): no hay sesion que clavar, pero el
#     50/50 ciego del Router gastaba la cuenta sin cupo (k1 al 91,5 %). Sin pin,
#     sin Valkey; cualquier excepcion deja intactas las CANDIDATAS (fail-open):
#     con pesos conocidos la cuenta sin cupo no vuelve a entrar (rework DGX-639).
# CONTRACT: dgx.session-router.alibaba-account-pin.v1
# (ancla: alibaba_account_pin:v1:) valor "k1" | "k2", Valkey del session router.
ALIBABA_ACCOUNT_PIN_PREFIX = "alibaba_account_pin:v1"
# TTL DE INACTIVIDAD (se renueva en cada peticion), el MISMO tiempo que el
# vinculo de plan a Alibaba (STICKY_TTL_ALIBABA_SECONDS, DGX-592): lo
# unico que defiende el pin es la caché de prefijo de la cuenta, y esa caché no
# aguanta pausas largas (ver el comentario de STICKY_TTL_*). Los 30 dias de antes
# eran el ciclo del plan, no la vida del prefijo: una sesion nacida en k1 se
# quedaba en k1 aunque su prefijo llevara dias frio, asi que el reparto por cupo
# nunca reasignaba nada (medido: pesos 0,28/0,72 y 51/49 de trafico REAL a favor
# de la cuenta SIN cupo; 0 mudanzas en 4 h). Una sesion viva no muda —el keepalive
# renueva—; una que vuelve tras una hora se re-sortea con los pesos. El coste es
# cero: ese prefill frio ya lo pagaba en la cuenta vieja.
ALIBABA_ACCOUNT_PIN_TTL_SECONDS = int(os.environ.get(
    "ALIBABA_ACCOUNT_PIN_TTL_SECONDS", str(STICKY_TTL_ALIBABA_SECONDS)))
_NATIVE_PIN_PREFIX = "deployment_affinity:v1:session"
_ACCOUNT_RE = re.compile(r"-(k[0-9]+)$")
_ACCOUNT_KEY_RE = re.compile(r"k[0-9]+")
# Pines conocidos por ESTE proceso: si Valkey no contesta a tiempo, una sesion
# que ya se vio aqui sigue en su cuenta (incluida una mudanza reciente). Caduca
# por TIEMPO, al mismo ritmo que el pin de Valkey (DGX-592): sin caducidad local,
# un GET correcto que devuelve None —pin caducado— rebote en la memoria del pod y
# la sesion no se re-sorteo nunca, que es el fallo que este cambio venia a cerrar.
_account_pins_local = {}
# 20000 por FAMILIA de pines: cada store se acota solo (los del residente no
# desalojan a los de Alibaba y viceversa), ver _remember_pin.
_PINS_LOCAL_MAX = 20000


def _remember_pin(key, account, store=None, ttl=None):
    """Memoria local acotada (orden de insercion: se cae lo mas viejo) y con
    caducidad: dura lo que duraria el pin en Valkey desde este acierto.

    `store`/`ttl` por defecto los del pin de cuenta de Alibaba; el filtro del
    residente pasa los suyos — una familia de pines no comparte memoria ni
    caducidad con la otra."""
    store = _account_pins_local if store is None else store
    ttl = ALIBABA_ACCOUNT_PIN_TTL_SECONDS if ttl is None else ttl
    store.pop(key, None)
    store[key] = (account, time.monotonic() + ttl)
    while len(store) > _PINS_LOCAL_MAX:
        store.pop(next(iter(store)))


def _local_pin(key, store=None):
    """Pin recordado por este pod (cuenta de Alibaba o backend del residente),
    solo si aun no caduco (ver _remember_pin)."""
    store = _account_pins_local if store is None else store
    hit = store.get(key)
    if not hit:
        return None
    account, deadline = hit
    if deadline <= time.monotonic():
        store.pop(key, None)
        return None
    return account
ACCOUNT_AFFINITY_STATS = {"hits": 0, "claims": 0, "moves": 0, "seeded": 0, "weighted": 0, "redis_errors": 0}


def _deployment_account(deployment):
    """"k1" / "k2" del id estable del deployment (`<grupo>-kN`), o None."""
    info = deployment.get("model_info") if isinstance(deployment, dict) else None
    model_id = info.get("id") if isinstance(info, dict) else None
    m = _ACCOUNT_RE.search(str(model_id or ""))
    return m.group(1) if m else None


def _affinity_user_key(request_kwargs):
    """Mismo hash de key que el DeploymentAffinityCheck: sha256 salvo que ya lo sea."""
    for name in ("litellm_metadata", "metadata"):
        md = request_kwargs.get(name)
        if isinstance(md, dict) and md.get("user_api_key_hash") is not None:
            raw = str(md["user_api_key_hash"])
            if re.fullmatch(r"[0-9a-fA-F]{64}", raw):
                return raw.lower()
            return hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return "unscoped"


def _affinity_session_id(request_kwargs):
    for name in ("litellm_metadata", "metadata"):
        md = request_kwargs.get(name)
        if isinstance(md, dict) and md.get("session_id") is not None:
            return str(md["session_id"])
    return None


def account_pin_key(user_key, sid):
    return f"{ALIBABA_ACCOUNT_PIN_PREFIX}:{user_key}:{sid}"


def _pin_epoch(now=None, ttl=None):
    """Ventana de re-sorteo (DGX-639): el TTL del pin. Un pin caduca por inactividad
    en t > ultimo_acierto + TTL, asi que el re-sorteo cae SIEMPRE en una ventana
    posterior a la del sorteo anterior: otra entrada del hash, otro punto.

    `ttl` por familia: el del pin de cuenta de Alibaba por defecto, el del
    backend del residente cuando lo llama ese filtro (DGX-852)."""
    now = time.time() if now is None else now
    ttl = ALIBABA_ACCOUNT_PIN_TTL_SECONDS if ttl is None else ttl
    return int(now // max(1, ttl))


def preferred_account(user_key, sid, accounts, weights=None, epoch=0):
    """Cuenta determinista para una sesion nueva o caducada: la misma en todos los pods.

    El hash es sha256(api-key-hash:sid:epoch) (DGX-639): con la epoca de `_pin_epoch`
    el re-sorteo tras caducar el pin es independiente del anterior; sin ella
    (`draw_account`, epoch=0 sobre un uuid aleatorio) ya lo es por construccion.

    Con `weights` (29-09-2026, `alibaba_account_weights` de /api/model-routing/config:
    el cupo diario que le queda a cada cuenta) el hash se lee como un punto en [0, 1) y
    cae en la cuenta cuyo tramo acumulado lo contiene: una cuenta con el doble de cupo
    recibe el doble de sesiones nuevas. Sigue siendo determinista (mismos pesos = misma
    cuenta en los dos pods). Pesos que no cubren todas las cuentas o que suman 0 => el
    reparto uniforme de siempre."""
    ordered = sorted(accounts)
    digest = hashlib.sha256(f"{user_key}:{sid}:{epoch}".encode("utf-8")).digest()
    h = int.from_bytes(digest[:8], "big")
    # UNA sola formula para los dos casos (29-09-2026). Antes el reparto con
    # pesos leia el hash como un punto en [0, total) y el uniforme como
    # `h % len`: dos lecturas DISTINTAS del mismo hash, asi que una sesion
    # nueva caia en una cuenta u otra segun si ESE pod tenia o no la caché de
    # config cargada (pesos => tramos; {} en frio => módulo). Con el panel
    # proyectando pesos desde el 29-09, los pods transitaban {} -> pesos en
    # instantes distintos y el rojo de CI (run 36583219046: 46 sesiones
    # mezcladas) era eso, no el reparto. Sin pesos = pesos IGUALES, que es la
    # misma formula con tramos de 1: determinista entre pods con la caché fria
    # o caliente.
    if weights and all(a in weights for a in ordered):
        tramos = {a: float(weights[a]) for a in ordered}
    else:
        tramos = {a: 1.0 for a in ordered}
    total = sum(tramos[a] for a in ordered)
    if total <= 0:
        tramos = {a: 1.0 for a in ordered}
        total = float(len(ordered))
    point = h / 2 ** 64 * total
    acc = 0.0
    for a in ordered:
        acc += tramos[a]
        if point < acc:
            return a
    return next(a for a in reversed(ordered) if tramos[a] > 0)


def _sin_cupo_cuentas(accounts, weights):
    """Cuentas con peso CONOCIDO <= 0 en `alibaba_account_weights` (rework
    DGX-639): el panel declaro que no les queda cupo y no son candidatas — ni al
    sorteo ponderado ni al fail-open. Un peso ausente o no numerico es
    DESCONOCIDO y no se descarta: el reparto uniforme es solo para pesos
    realmente sin leer. Sin pesos validos (dict vacio) = nada conocido = vacio."""
    if not isinstance(weights, dict) or not weights:
        return set()
    return {a for a in accounts
            if isinstance(weights.get(a), (int, float))
            and not isinstance(weights.get(a), bool)
            and weights[a] <= 0.0}


# Ultimos pesos leidos (rework DGX-639): una cuenta que el panel declaro sin cupo
# no puede volver a ser candidata porque un refresco posterior no conteste.
# Medido 17-10 (criterio 6 de DGX-619): panel publicando k1=0,0 y k1 llevandose el
# 23,1 % del gasto — la excepcion al leer los pesos se tragaba los conocidos.
_pesos_ultimos = {}


async def _account_weights():
    """Pesos por cuenta de la config del panel (caché SWR, sin I/O en el camino).
    {} solo mientras NUNCA se leyo ninguno: si la lectura falla, valen los
    ultimos validos (rework DGX-639, ver `_pesos_ultimos`)."""
    global _pesos_ultimos
    try:
        weights = (await _config_ready()).get("alibaba_account_weights")
    except Exception:
        return _pesos_ultimos
    if isinstance(weights, dict):
        _pesos_ultimos = weights
        return weights
    return _pesos_ultimos


async def draw_account(accounts):
    """SEAM PUBLICO del selector (DGX-619): sorteo ponderado por cupo de una
    peticion SIN sesion — la MISMA formula (`preferred_account` por tramos de
    `alibaba_account_weights`) que una sesion nueva, sobre un id aleatorio.
    No escribe pin ni toca Valkey: no hay sesion que clavar. El gateway de media
    (DGX-621) llama LITERALMENTE esto; prohibido definir fórmula propia.
    Con pesos conocidos, las cuentas con peso <= 0 no son candidatas (rework
    DGX-639); si todas lo estan, la lista se queda intacta (mejor intentarlo que
    sorteo vacio). Sin pesos (config fria) = tramos iguales, la misma formula de
    siempre."""
    weights = await _account_weights()
    candidatos = list(accounts)
    sin_cupo = _sin_cupo_cuentas(candidatos, weights)
    if sin_cupo and len(sin_cupo) < len(candidatos):
        candidatos = [a for a in candidatos if a not in sin_cupo]
    return preferred_account("draw", uuid.uuid4().hex, candidatos, weights)


async def warm_config():
    """Refresca la config del panel ANTES de aceptar trafico (lifespan del
    gateway, DGX-621): un sorteo en frio sin pesos sale 50/50 y gastaria cupo a
    ciegas. Nunca lanza: _refresh_config es fail-open por contrato. DGX-2741:
    si el panel no contesta, siembra primero la última config guardada."""
    await _config_guardada()
    await _refresh_config()


async def _pin_get(client, key, timeout=REDIS_OP_TIMEOUT_SECONDS):
    return await asyncio.wait_for(client.get(key), timeout=timeout)


async def _pin_claim(client, key, account, ttl=None):
    """SET NX: gana el primero. Devuelve el valor que queda guardado (cuenta de
    Alibaba o backend del residente). `ttl` por familia de pines (ver _pin_epoch)."""
    ttl = ALIBABA_ACCOUNT_PIN_TTL_SECONDS if ttl is None else ttl
    ok = await asyncio.wait_for(
        client.set(key, account, nx=True, ex=ttl),
        timeout=REDIS_OP_TIMEOUT_SECONDS,
    )
    if ok:
        return account
    current = await _pin_get(client, key)
    return current or account


async def _pin_keepalive(client, key, ttl=None, stats=None):
    """`stats`: el contador de la familia que renueva (ver _pin_epoch)."""
    try:
        await asyncio.wait_for(client.expire(key, ttl or ALIBABA_ACCOUNT_PIN_TTL_SECONDS),
                               timeout=STICKY_WRITE_TIMEOUT_SECONDS)
    except Exception:
        (stats if stats is not None else ACCOUNT_AFFINITY_STATS)["redis_errors"] += 1


async def _native_pin_account(client, model_group, user_key, sid):
    """Cuenta del pin nativo por grupo (anterior al 28-09), para sembrar sin mover."""
    try:
        raw = await _pin_get(client, f"{_NATIVE_PIN_PREFIX}:{model_group}:{user_key}:{sid}")
    except Exception:
        return None
    if not raw:
        return None
    try:
        value = json.loads(raw)
        model_id = value.get("model_id") if isinstance(value, dict) else value
    except ValueError:
        model_id = raw
    m = _ACCOUNT_RE.search(str(model_id or ""))
    return m.group(1) if m else None


async def alibaba_account_filter(model, healthy_deployments, request_kwargs):
    """Deja en `healthy_deployments` solo los de la cuenta de la sesion.

    Lo llama el Router en CADA eleccion de deployment, reintentos incluidos, a
    traves de StripUnsupportedParams.async_filter_deployments (el callback que
    ya existe: este modulo no es un callback de litellm, mandato 2). Fail-open: cualquier
    cosa que no sea un grupo `alibaba-*` con ids `-kN` pasa intacta. Sin sid no hay
    pin que consultar: se sortea cuenta por cupo con `draw_account` (DGX-619)."""
    if not str(model or "").startswith(ALIBABA_PREFIX) or not healthy_deployments:
        return healthy_deployments
    by_account = {}
    for dep in healthy_deployments:
        account = _deployment_account(dep)
        if account is None:
            return healthy_deployments
        by_account.setdefault(account, []).append(dep)

    # DGX-1036: peso 0 = el panel dice que esa cuenta NO le tiene cupo (lo saca del
    # % restante de la ventana en `pesos_cuentas_alibaba`, no del precio). Se descarta
    # ANTES del pin: honrado el pin primero, la sesion clavada en una cuenta muerta
    # sigue yendo a ella y solo se muda cuando su cooldown de 60 s la deja fuera —
    # un 429 pagado por vuelta mientras la ventana este agotada. Un peso bajo NO
    # mueve a nadie (la afinidad de siempre), y si no queda otra cuenta la lista se
    # queda intacta: mejor intentarlo que dejar el grupo sin deployment.
    weights = await _account_weights()
    sin_cupo = _sin_cupo_cuentas(by_account, weights)
    if sin_cupo and len(sin_cupo) < len(by_account):
        for a in sin_cupo:
            by_account.pop(a)

    request_kwargs = request_kwargs or {}
    sid = _affinity_session_id(request_kwargs)
    if not sid:
        # DGX-619: peticion anonima — no hay sesion que clavar, pero si cupo que
        # respetar. Sorteo ponderado sobre las cuentas con deployment sano con la
        # MISMA formula que una sesion nueva, sin pin ni Valkey. Fail-open (rework
        # DGX-639): cualquier excepcion deja las CANDIDATAS — con pesos conocidos
        # la cuenta sin cupo ya esta fuera de `by_account`; el 50/50 sobre TODAS
        # queda solo para cuando los pesos nunca se leyeron.
        try:
            return by_account[await draw_account(by_account)]
        except Exception:
            return [dep for deps in by_account.values() for dep in deps]
    user_key = _affinity_user_key(request_kwargs)
    key = account_pin_key(user_key, sid)

    client = None
    pinned = None
    leido = False
    try:
        client = await _redis()
        if client is not None:
            pinned = await _pin_get(client, key)
            leido = True
    except Exception:
        ACCOUNT_AFFINITY_STATS["redis_errors"] += 1
        client = None
    if pinned is None and not leido:
        # Red de estabilidad SOLO cuando Valkey no contesto (caida, lenta, sin
        # tier montado). Un GET CORRECTO que devuelve None es un pin CADUCADO,
        # no una lectura fallida: reactivarlo desde la memoria del pod clavaba
        # la sesion en su cuenta de nacimiento para siempre (DGX-592).
        pinned = _local_pin(key)

    if pinned in by_account:
        ACCOUNT_AFFINITY_STATS["hits"] += 1
        _remember_pin(key, pinned)
        if client is not None:
            _schedule(_pin_keepalive(client, key))
        return by_account[pinned]

    if pinned is not None:
        # Su cuenta no tiene deployment sano en este grupo, o no le queda cupo
        # (DGX-1036): mudanza ENTERA.
        target = preferred_account(user_key, sid, by_account, weights, epoch=_pin_epoch())
        ACCOUNT_AFFINITY_STATS["moves"] += 1
        log.warning("session_router: sesion %s muda de cuenta Alibaba %s -> %s (%s %s)",
                    sid[:24], pinned, target, model,
                    "sin cupo" if pinned in sin_cupo else "sin deployment sano")
        _remember_pin(key, target)
        if client is not None:
            try:
                await asyncio.wait_for(
                    client.set(key, target, ex=ALIBABA_ACCOUNT_PIN_TTL_SECONDS),
                    timeout=REDIS_OP_TIMEOUT_SECONDS,
                )
            except Exception:
                ACCOUNT_AFFINITY_STATS["redis_errors"] += 1
        return by_account[target]

    # Sesion sin pin: la cuenta que ya tenia con el pin nativo, o la determinista.
    choice = None
    if client is not None:
        seeded = await _native_pin_account(client, model, user_key, sid)
        if seeded in by_account:
            choice = seeded
            ACCOUNT_AFFINITY_STATS["seeded"] += 1
    if choice is None:
        choice = preferred_account(user_key, sid, by_account, weights, epoch=_pin_epoch())
        if weights:
            ACCOUNT_AFFINITY_STATS["weighted"] += 1
    if client is not None:
        try:
            won = await _pin_claim(client, key, choice)
            if won in by_account:
                choice = won
        except Exception:
            ACCOUNT_AFFINITY_STATS["redis_errors"] += 1
    ACCOUNT_AFFINITY_STATS["claims"] += 1
    _remember_pin(key, choice)
    return by_account[choice]


# ── Cuentas de Claude por virtual key (DGX-1099, 18-10-2026) ─────────────────
#
# El alias autenticado elige la lista; LiteLLM pone el setup-token de la
# cuenta. Hay UNA entrada `claude-*` por cuenta (model_info.id `claude-acct-<id>`,
# api_key = su setup-token sk-ant-oat, que litellm manda como Bearer + beta oauth).
# Que cuentas puede usar cada key, en que orden y con que salto lo decide Dani en
# el panel («Sesiones de Dani · Cuentas de») y llega en `claude_accounts` de
# /api/model-routing/config:  {"<alias>": [{"id", "salto_7d", "salto_5h", "salto_fable"}, ...]}.
# DGX-1535 (10-11): `salto_fable` es el tope de la ventana semanal propia de Fable
# (`seven_day_fable`, cabeceras `7d_oi`); solo cuenta cuando el modelo pedido es Fable.
#
# Reglas (las del panel, que ya regian accountsd):
#   - Conversacion NUEVA -> de las cuentas de la lista por debajo de sus saltos
#     (% de la ventana de 7 d y de 5 h, y la de Fable si el modelo lo es, que ha leido
#     claude_quota.py), la de mas margen por hora hasta su reinicio de 7 d (Dani, 06-11,
#     INFRA-1204: gastar antes lo que se pierde antes). Empate (sin lecturas) -> orden de la lista.
#   - Conversacion EMPEZADA -> se queda en su cuenta (pin) mientras esa cuenta
#     este por debajo de SU salto (90 %, 50 %… el de la lista). Al pasarlo, o si
#     queda rechazada (429 de suscripcion o creditos) o el Router la aparto, se
#     muda a otra por debajo del suyo, elegida igual que una nueva (Dani, 19-10: el salto vale tambien
#     para las abiertas, aunque cambiar a mitad tire la cache de prompts).
#   - Key sin politica, o todas sus cuentas pasadas de salto -> lista vacia: el
#     Router contesta «no deployments» y no se usa NINGUNA cuenta fuera de la
#     lista de la key. Nunca fail-open aqui: abrir seria saltar de empresa.
#   - Valkey caido -> sin lecturas ni pin: todas empatan y va la primera de la lista (determinista,
#     la misma en las dos replicas).
#   - Modelo Mythos (DGX-1713, 19-11): no todas las suscripciones lo tienen. Antes del pin, de los saltos
#     y del margen, las candidatas son las de la lista de la key QUE TIENEN Mythos (env
#     LITELLM_CLAUDE_MYTHOS_ACCOUNTS o `mythos: true` en el Secret claude-cuentas); un pin en una cuenta
#     sin Mythos no vale y la conversacion se re-elige y muda. Sin ninguna, falla cerrado.
CLAUDE_PREFIX = "claude-"
_CLAUDE_ACCOUNT_ID_RE = re.compile(r"^claude-acct-([a-z0-9][a-z0-9-]*)$")


# DGX-1713 (19-11-2026): no todas las suscripciones de Claude tienen Mythos. Sonda GET
# /v1/models/claude-mythos-5-2 y -5-1 con el OAT de cada cuenta (19-11 ~09:20Z): 200 en
# work-personal, works-shared, flash, max y sergio; 404 not_found_error en info, correo y edani
# (control claude-opus-5-5: 200 en las 8). Elegir una de esas tres para un Mythos devolvia el 404 al
# cliente, y el cooldown del Router no corre en estos deployments (DGX-1649), asi que nada lo evitaba.
# LITELLM_CLAUDE_MYTHOS_ACCOUNTS (env del Deployment litellm; ids de cuenta separados por comas) es la
# lista de cuentas del manifiesto CON Mythos. Se lee UNA vez al cargar el modulo, como las demas
# LITELLM_*: cambiarla es un rollout. FALLA CERRADO: sin definir, vacia o sin ids validos, y sin cuentas
# del Secret claude-cuentas con `mythos: true`, ningun Mythos tiene cuenta. Los
# modelos que no son Mythos no la miran nunca. (Mythos no trae las cabeceras 7d_oi de Fable: su ventana
# propia no aplica aqui, ver _claude_over_salto.)
# CONTRACT: dgx.litellm.claude-mythos-accounts.v1
# (ancla: LITELLM_CLAUDE_MYTHOS_ACCOUNTS) ids de cuenta [a-z0-9-] separados por comas, env del Deployment.
def _parse_claude_mythos_accounts(raw):
    """frozenset de ids de cuenta de la env. Lo que no es un id valido se descarta con aviso (solo
    cuantos: no se vuelca el valor al log); sin ningun id valido, vacio => Mythos sin cuenta."""
    ids, malos = set(), 0
    for token in str(raw or "").split(","):
        token = token.strip()
        if not token:
            continue
        if re.fullmatch(r"[a-z0-9][a-z0-9-]*", token):
            ids.add(token)
        else:
            malos += 1
    if malos:
        log.warning("session_router: LITELLM_CLAUDE_MYTHOS_ACCOUNTS: descarto %d entrada(s) que no son ids de "
                    "cuenta ([a-z0-9-])", malos)
    return frozenset(ids)


CLAUDE_MYTHOS_ACCOUNTS = _parse_claude_mythos_accounts(os.environ.get("LITELLM_CLAUDE_MYTHOS_ACCOUNTS"))


def _claude_is_mythos(model):
    return "mythos" in str(model or "").lower()


# Cuentas en caliente (28-12-2026): el dashboard escribe una clave `<id>.json` = {"token", "mythos"} por
# cuenta en el Secret `claude-cuentas`, montado como directorio (optional: sin Secret, vacio). Cada
# peticion `claude-*` mira si cambio y aplica altas, rotaciones y bajas al Router de ESTE proceso. En un id
# del manifiesto el Secret solo cambia la credencial (DGX-2757: el token de un año se renueva desde la web);
# al quitar la clave vuelve la del manifiesto. La politica por key no cambia: sigue en el panel.
# CONTRACT: dgx.litellm.claude-cuentas-secret.v1
# (ancla: CLAUDE_ACCOUNTS_DIR)
CLAUDE_ACCOUNTS_DIR = os.environ.get("CLAUDE_ACCOUNTS_DIR", "/var/run/claude-cuentas")
_CLAUDE_FILE_RE = re.compile(r"^([a-z0-9][a-z0-9-]{0,31})\.json$")
_claude_dir_signature = [()]
_claude_dir_accounts = {}  # id -> (token, mythos) de las cuentas del Secret que ha cargado este proceso
_claude_manifest_entries = {}  # id -> entrada del manifiesto cuya credencial ha cambiado el Secret


def _claude_dir_scan():
    """((id, ruta, inodo, mtime, tamano), ...) de los ficheros de cuenta. kubelet cambia el inodo al
    actualizar el Secret. Sin directorio, ninguno."""
    try:
        names = sorted(os.listdir(CLAUDE_ACCOUNTS_DIR))
    except FileNotFoundError:
        return ()
    found = []
    for name in names:
        match = _CLAUDE_FILE_RE.match(name)
        if not match:
            continue
        path = os.path.join(CLAUDE_ACCOUNTS_DIR, name)
        try:
            stat = os.stat(path)
        except FileNotFoundError:
            continue
        found.append((match.group(1), path, stat.st_ino, stat.st_mtime_ns, stat.st_size))
    return tuple(found)


def _claude_file_account(path):
    """(token, mythos), o None si el fichero no vale. Solo setup-tokens: una API key se factura."""
    try:
        with open(path) as source:
            record = json.load(source)
        token = record["token"].strip()
        if not token.startswith("sk-ant-oat"):
            return None
        return token, record.get("mythos") is True
    except Exception:
        return None


def sync_claude_accounts():
    """Aplica al Router los cambios del directorio de cuentas; sin cambios solo cuesta los `stat`.
    Un fichero que no vale se ignora (si la cuenta ya estaba, sigue como estaba). Nunca lanza."""
    try:
        signature = _claude_dir_scan()
        if signature == _claude_dir_signature[0]:
            return
        from litellm.proxy.proxy_server import llm_router
        if llm_router is None:
            return
        from litellm.router_api import ChangeSet
        from litellm.types.router import Deployment

        actuales = {(d.get("model_info") or {}).get("id"): d for d in llm_router.model_list}
        for account in set(_claude_dir_accounts) - {entry[0] for entry in signature}:
            original = _claude_manifest_entries.get(account)
            llm_router.apply(ChangeSet(upsert=[Deployment(**original)]) if original
                             else ChangeSet(delete=[f"claude-acct-{account}"]))
            del _claude_dir_accounts[account]
            _claude_manifest_entries.pop(account, None)
            log.warning("session_router: cuenta de Claude %s dada de baja", account)
        for account, path, *_ in signature:
            record = _claude_file_account(path)
            if record is None:
                log.warning("session_router: cuenta de Claude %s: fichero sin setup-token valido; lo ignoro",
                            account)
                continue
            if _claude_dir_accounts.get(account) == record:
                continue
            original = _claude_manifest_entries.get(account)
            if original is None and account not in _claude_dir_accounts and f"claude-acct-{account}" in actuales:
                original = copy.deepcopy(dict(actuales[f"claude-acct-{account}"]))
            entrada = original or {
                "model_name": "claude-*",
                "litellm_params": {"model": "anthropic/claude-*", "check_provider_endpoint": True},
                "model_info": {"id": f"claude-acct-{account}", "ui_group": "Claude", "ui_group_order": 35,
                               "ui_order": 12, "input_cost_per_token": 0, "output_cost_per_token": 0,
                               "disable_background_health_check": True}}
            try:
                llm_router.apply(ChangeSet(upsert=[Deployment(
                    **{**entrada, "litellm_params": {**dict(entrada["litellm_params"]), "api_key": record[0]}})]))
            except Exception as exc:  # sin el mensaje: podria llevar el token
                log.warning("session_router: cuenta de Claude %s no cargada (%s)", account, type(exc).__name__)
                continue
            if original:
                _claude_manifest_entries[account] = original
            _claude_dir_accounts[account] = record
            log.warning("session_router: cuenta de Claude %s cargada", account)
        _claude_dir_signature[0] = signature
    except Exception as exc:
        _warn_throttled("claude-cuentas-dir", f"cuentas de Claude del Secret sin aplicar ({type(exc).__name__})")


# CONTRACT: dgx.litellm.claude-quota.v1
# (ancla: claude:quota:) JSON de claude_quota_from_headers por cuenta, Valkey del router.
CLAUDE_QUOTA_PREFIX = "claude:quota"
# Un 429 puntual no invalida otros modelos de la misma suscripción.
CLAUDE_PARK_SECONDS = 60


def claude_park_key(account, model):
    return f"claude:park:{account}:{str(model).removeprefix('anthropic/').lower()}"


# CONTRACT: dgx.session-router.claude-account-pin.v1
# (ancla: claude_account_pin:v1:) valor = id de cuenta, Valkey del session router.
CLAUDE_ACCOUNT_PIN_PREFIX = "claude_account_pin:v1"
# La cache de prompts de Anthropic que usa Claude Code vive 1 h: pasada la hora la
# conversacion ya esta fria en todas las cuentas y re-elegir sale gratis.
CLAUDE_ACCOUNT_PIN_TTL_SECONDS = int(os.environ.get("CLAUDE_ACCOUNT_PIN_TTL_SECONDS", "3600"))
# DGX-1417 (05-11): las operaciones Valkey del filtro de cuentas tienen presupuesto
# propio. Los 100 ms del mandato (REDIS_OP_TIMEOUT_SECONDS) medidos aqui eran falsos
# fallos: Valkey sano (0 evictions, 0 rejected) pero su hilo unico encola los comandos
# del propio litellm (slowlog 04-11: MGET de cooldown de ~48 claves a 12-60 ms) y una
# conexion fria paga ~220 ms de handshake (medido 21-09, ver _redis) — con 100 ms
# morian en rafagas 2728/24h y cada muerte perdia ademas el pin de la conversacion.
# 500 ms siguen siendo despreciables ante la llamada LLM que protegen.
CLAUDE_REDIS_TIMEOUT_SECONDS = 0.5
CLAUDE_ACCOUNT_STATS = {"hits": 0, "claims": 0, "moves": 0, "empty": 0, "redis_errors": 0}


# DGX-1417 (02-11): los contadores a Prometheus. Es un colector de lectura: no toca los `return` del
# filtro, lee el dict en cada scrape, así que nunca se queda desfasado ni hay que acordarse de llamarlo.
# Vale para decidir la solución B: sin histórico no se puede separar «el salto automático no hace falta»
# de «en estas 7 horas nadie tocó el techo» (los contadores morían con el pod).
# CONTRACT: dgx.litellm.claude-account-stats.v1
# (ancla: litellm_claude_account_stats) metrica del /metrics del proxy, consumida por VictoriaMetrics.
def _registra_stats_prometheus():
    """Expone CLAUDE_ACCOUNT_STATS en /metrics. Sin prometheus_client (el lock de contratos de CI es
    mínimo: pytest, PyYAML y httpx) no registra nada y el dict sigue siendo la única fuente."""
    try:
        from prometheus_client import REGISTRY
        from prometheus_client.core import CounterMetricFamily
    except ImportError:
        return None

    class _StatsCuentasClaude:
        def collect(self):
            familia = CounterMetricFamily(
                "litellm_claude_account_stats",
                "Contadores de claude_account_filter: aciertos de pin, reclamaciones, mudanzas de "
                "cuenta, keys sin cuentas y errores de Valkey",
                labels=["contador"],
            )
            for nombre, valor in CLAUDE_ACCOUNT_STATS.items():
                familia.add_metric([nombre], valor)
            yield familia

    colector = _StatsCuentasClaude()
    try:
        REGISTRY.register(colector)
    except ValueError:
        return None          # el módulo se recargó: el primer colector ya está registrado y es válido
    return colector


_claude_stats_prometheus = _registra_stats_prometheus()
_claude_refresh_at = [float("-inf")]
_U = "anthropic-ratelimit-unified-"


def _sanitize_claude_accounts(raw):
    """{"<alias>": [{"id", "salto_7d", "salto_5h", "salto_fable"}]} con alias en
    minusculas, ids `[a-z0-9-]` sin repetir y saltos en [0, 100] (90 si faltan;
    `salto_fable` 100, sin tope propio, DGX-1535). Basura => fuera."""
    if not isinstance(raw, dict):
        return {}
    out = {}
    for alias, entries in raw.items():
        if not isinstance(alias, str) or not alias.strip() or not isinstance(entries, list):
            continue
        if alias.strip().lower() == "compania":  # panel anterior durante el despliegue
            continue
        clean, seen = [], set()
        for e in entries:
            if not isinstance(e, dict):
                continue
            acct = e.get("id")
            if not (isinstance(acct, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]*", acct)) or acct in seen:
                continue
            saltos = {}
            for k, defecto in (("salto_7d", 90.0), ("salto_5h", 90.0), ("salto_fable", 100.0)):
                v = e.get(k, defecto)
                ok = isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and 0 <= v <= 100
                saltos[k] = float(v) if ok else defecto
            seen.add(acct)
            clean.append({"id": acct, **saltos})
        out[alias.strip().lower()] = clean
    return out


def claude_quota_from_headers(headers, now=None):
    """Lectura de cuota de una respuesta de Anthropic (cabeceras unificadas de la
    suscripcion, con o sin el `llm_provider-` de litellm), o None si no trae ninguna
    ventana. utilization en [0, 1]; resets_at en epoch."""
    h = {}
    for k, v in dict(headers or {}).items():
        k = str(k).lower().removeprefix("llm_provider-")
        if k.startswith(_U):
            h[k[len(_U):]] = str(v)

    def window(w):
        try:
            u = float(h[w + "-utilization"])
        except (KeyError, ValueError):
            return None
        try:
            r = int(float(h[w + "-reset"]))
        except (KeyError, ValueError):
            r = None
        return {"utilization": u, "resets_at": r}

    five, seven = window("5h"), window("7d")
    # DGX-1535: la semanal de los modelos «overage-included» (hoy Fable); el CLI la
    # llama seven_day_overage_included y su prefijo de cabecera es `7d_oi`.
    fable = window("7d_oi")
    if five is None and seven is None:
        return None
    try:
        reset = int(float(h.get("reset", "")))
    except ValueError:
        reset = None
    status = h.get("status")
    return {
        "observed_at": round(time.time() if now is None else now, 3),
        "status": status,
        "reset": reset,
        "representative_claim": h.get("representative-claim"),
        "five_hour": five,
        "seven_day": seven,
        "seven_day_fable": fable,
        # Lo que el CLI llama overageInUse: la respuesta se ha servido con creditos
        # de pago. Es dinero: la cuenta cuenta como agotada hasta su reset.
        "overage_in_use": h.get("overage-in-use") == "true"
        or (status == "rejected" and h.get("overage-status") in ("allowed", "allowed_warning")),
    }


def _claude_rejected(reading, now):
    """Rechazada (429 de suscripcion) o tirando de creditos, y su reset aun no llego.
    También respeta cooldown_until de Codex y de las lecturas anteriores al cambio."""
    if not reading:
        return False
    until = reading.get("cooldown_until")
    if isinstance(until, (int, float)) and until > now:
        return True
    if not (reading.get("status") == "rejected" or reading.get("overage_in_use")):
        return False
    # `reset` es el de la ventana que manda (representative-claim). Sin el: 10 min,
    # como el router del x86.
    reset = reading.get("reset")
    if isinstance(reset, (int, float)):
        return reset > now
    return now - float(reading.get("observed_at") or 0) < 600


def _claude_margen_por_hora(reading, entry, now):
    """Puntos de % que le quedan a la cuenta hasta su salto de 7 d, por hora hasta su
    reinicio. Con la ventana ya reiniciada: uso 0 y el primer reinicio posterior a `now`,
    sumando semanas al guardado. Sin lectura o sin `resets_at`: la semana entera."""
    win = (reading or {}).get("seven_day") or {}
    r = win.get("resets_at")
    if not isinstance(r, (int, float)):
        return entry["salto_7d"] / 168.0
    usado = float(win.get("utilization") or 0) * 100
    if r <= now:
        r += ((now - r) // 604800 + 1) * 604800
        usado = 0.0
    return (entry["salto_7d"] - usado) / (max(r - now, 60.0) / 3600.0)


def _claude_over_salto(reading, entry, now, model=None):
    """La cuenta pasa de alguno de sus saltos (ventanas aun vigentes) o esta rechazada.
    Con un modelo Fable cuenta tambien su ventana propia contra `salto_fable` (DGX-1535)."""
    if (reading or {}).get("parked") or _claude_rejected(reading, now):
        return True
    if not reading:
        return False
    ventanas = [("five_hour", "salto_5h"), ("seven_day", "salto_7d")]
    if "fable" in str(model or "").lower():
        ventanas.append(("seven_day_fable", "salto_fable"))
    for w, k in ventanas:
        win = reading.get(w) or {}
        r = win.get("resets_at")
        if isinstance(r, (int, float)) and r <= now:
            continue  # ventana ya reiniciada: la lectura vieja no vale
        if float(win.get("utilization") or 0) >= entry[k] / 100:
            return True
    return False


def _claude_deployment_account(dep):
    info = dep.get("model_info") if isinstance(dep, dict) else None
    m = _CLAUDE_ACCOUNT_ID_RE.match(str((info or {}).get("id") or ""))
    return m.group(1) if m else None


# Una conversacion que paso por el residente arrastra en su historial campos que
# pone litellm en sus respuestas (`provider_specific_fields`); Anthropic los rechaza
# con 400 «Extra inputs are not permitted» (medido el 18-10 con litellm v1.105.1). El
# claude-router del x86 los borraba (CLAUDE_ROUTER_MIXED=strip); ahora, aqui.
CLAUDE_BAD_KEYS = ("provider_specific_fields",)


def _strip_claude_bad_keys(obj):
    if isinstance(obj, dict):
        for k in CLAUDE_BAD_KEYS:
            obj.pop(k, None)
        for v in obj.values():
            _strip_claude_bad_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            _strip_claude_bad_keys(v)


def stamp_claude_request(data):
    """Para peticiones `claude-*`: el sid en metadata (lo lee el filtro de cuenta) y
    sin mensajes en los callbacks de logging (Langfuse): estos prompts, CloudBlue
    incluido, no salian del x86 antes de las cuentas por key y no van a empezar a salir."""
    if not str(data.get("model") or "").startswith(CLAUDE_PREFIX):
        return None
    sync_claude_accounts()
    data["turn_off_message_logging"] = True
    _strip_claude_bad_keys(data.get("messages"))
    sid = _session_id(data)
    if not sid:
        return None
    metadata = data.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
        data["metadata"] = metadata
    metadata["session_id"] = str(sid)
    return metadata["session_id"]


async def _quota_mget(client, keys, stats):
    """`mget` de cuotas con un reintento holgado (DGX-2424): el bucle asyncio del proxy se para más de
    0,5 s con Valkey sana (PING p99 2 ms y /health/liveliness de hasta 2,9 s, medido el 24-12)."""
    try:
        return await asyncio.wait_for(client.mget(keys), timeout=CLAUDE_REDIS_TIMEOUT_SECONDS)
    except Exception:
        stats["redis_errors"] += 1
    try:
        return await asyncio.wait_for(client.mget(keys), timeout=STICKY_WRITE_TIMEOUT_SECONDS)
    except Exception:
        stats["redis_errors"] += 1
        raise


async def _claude_readings(client, ids, model):
    if client is None or not ids:
        return {}
    keys = [f"{CLAUDE_QUOTA_PREFIX}:{i}" for i in ids] + [claude_park_key(i, model) for i in ids]
    try:
        raw = await _quota_mget(client, keys, CLAUDE_ACCOUNT_STATS)
    except Exception:
        return {}
    out = {}
    for i, v, park in zip(ids, raw[:len(ids)], raw[len(ids):]):
        try:
            reading = json.loads(v) if v else None
        except ValueError:
            reading = None
        if not isinstance(reading, dict):
            reading = {}
        if park:
            reading["parked"] = True  # El TTL manda incluso con el marcador antiguo "1".
            try:
                reading["park_until"] = float(park)
            except (TypeError, ValueError):
                pass
        out[i] = reading
    return out


async def claude_account_filter(model, healthy_deployments, request_kwargs):
    """Deja la cuenta de Claude que toca a esta key y esta conversacion (o ninguna).

    Lo llama el Router en cada eleccion, reintentos incluidos (un 429 aparta la
    cuenta para ese modelo y el reintento cae aqui con la siguiente). Los grupos
    sin suscripciones pasan intactos. Una entrada ajena no abre la lista entera.

    Un modelo Mythos (DGX-1713) solo puede ir a las cuentas de la lista de la key que
    tienen Mythos (env LITELLM_CLAUDE_MYTHOS_ACCOUNTS o Secret claude-cuentas), y eso se aplica ANTES del pin, de los saltos y
    del margen: un pin en una cuenta sin Mythos no vale y la conversacion muda."""
    if not str(model or "").startswith(CLAUDE_PREFIX) or not healthy_deployments:
        return healthy_deployments
    by_account = {}
    for dep in healthy_deployments:
        acct = _claude_deployment_account(dep)
        if acct is not None:
            by_account.setdefault(acct, dep)
    if not by_account:
        return healthy_deployments
    request_kwargs = request_kwargs or {}
    alias = _key_alias(request_kwargs)
    policies = (await _config_ready()).get("claude_accounts") or {}
    if alias not in policies and time.monotonic() - _claude_refresh_at[0] >= 1.0:
        # Config fria (pod recien arrancado) o key nueva en el panel: un refresco
        # en el momento antes de negar, como mucho uno por segundo (una key sin
        # politica que insiste no debe martillear al dashboard).
        _claude_refresh_at[0] = time.monotonic()
        await _refresh_config()
        policies = _config_cache["config"].get("claude_accounts") or {}
    order = [e for e in policies.get(alias) or () if e["id"] in by_account]
    if not order:
        # DGX-1417: `empty` tiene que decir «una key con politica se ha quedado sin
        # cuentas». Una peticion sin alias (master key, sonda sin identificar) no es
        # una key: se deniega igual ([]) pero no contamina el contador que mide el
        # salto. El aviso deja que buckets de metadata traia, para identificarla.
        if alias is not None:
            CLAUDE_ACCOUNT_STATS["empty"] += 1
        vistos = [n for n in ("metadata", "litellm_metadata") if isinstance(request_kwargs.get(n), dict)]
        _warn_throttled(f"claude-sin-politica:{alias}",
                        f"claude: la key {alias!r} no tiene cuentas disponibles para {model} "
                        f"(buckets: {', '.join(vistos) or 'ninguno'})")
        return []
    if _claude_is_mythos(model):
        # DGX-1713: solo las cuentas con Mythos; la lista de la key manda (nunca una fuera de ella).
        # Sin contar `empty`: ese contador mide el salto (DGX-1417), no una cuenta sin el modelo.
        mythos = CLAUDE_MYTHOS_ACCOUNTS | {a for a, (_, tiene) in _claude_dir_accounts.items() if tiene}
        con_mythos = [e for e in order if e["id"] in mythos]
        if not con_mythos:
            motivo = ("LITELLM_CLAUDE_MYTHOS_ACCOUNTS vacia, sin definir o sin ids validos (falla cerrado)"
                      if not mythos else
                      "ninguna cuenta sana de su politica tiene Mythos (env LITELLM_CLAUDE_MYTHOS_ACCOUNTS o Secret)")
            _warn_throttled(f"claude-mythos-sin-cuenta:{alias}",
                            f"claude: la key {alias!r} no tiene cuenta con Mythos para {model}: {motivo}")
            return []
        order = con_mythos
    client = None
    try:
        client = await _redis()
    except Exception:
        CLAUDE_ACCOUNT_STATS["redis_errors"] += 1
    now = time.time()
    readings = await _claude_readings(client, [e["id"] for e in order], model)
    return await _select_subscription(model, request_kwargs, alias, by_account, order, client,
                                      readings, now, CLAUDE_ACCOUNT_PIN_PREFIX, CLAUDE_ACCOUNT_STATS)


CODEX_FILES = {"personal": "auth.json", "cloudblue": "cloudblue.json", "speedo": "speedo.json",
               "correo": "correo.json"}
CODEX_QUOTA_KEYS = {"personal": "chatgpt:quota", "cloudblue": "chatgpt:quota:cloudblue",
                    "speedo": "chatgpt:quota:speedo", "correo": "chatgpt:quota:correo"}
CODEX_STATS = dict.fromkeys(CLAUDE_ACCOUNT_STATS, 0)
_codex_client = None


async def codex_redis():
    """Casa y OVH consumen las mismas suscripciones. El panel lee la Valkey de casa."""
    global _codex_client
    url = os.environ.get("CODEX_REDIS_URL", REDIS_URL)
    if url == REDIS_URL:
        return await _redis()
    if _codex_client is None:
        import redis.asyncio as aioredis
        _codex_client = aioredis.from_url(_redis_url(url), decode_responses=True,
                                         socket_timeout=STICKY_WRITE_TIMEOUT_SECONDS,
                                         socket_connect_timeout=STICKY_WRITE_TIMEOUT_SECONDS)
    return _codex_client


def codex_account(model_id):
    match = re.fullmatch(r"gpt-acct-(personal|cloudblue|speedo|correo)-[a-z0-9.-]+", str(model_id or ""))
    return match.group(1) if match else None


@lru_cache(maxsize=4)
def _codex_expires(path, inode, modified):
    with open(path) as source:
        record = json.load(source)
    return float(record["expires_at"]) if record.get("access_token") else 0


def codex_profiles():
    directory = os.environ.get("CHATGPT_TOKEN_DIR", "/var/run/chatgpt-oauth")
    profiles = []
    for account, name in CODEX_FILES.items():
        path = os.path.join(directory, name)
        try:
            stat = os.stat(path)
            if _codex_expires(path, stat.st_ino, stat.st_mtime_ns) > time.time() + 60:
                profiles.append(account)
        except (OSError, KeyError, TypeError, ValueError, AttributeError):
            continue
    return profiles


CODEX_READING_STALE_SECONDS = 600

# INFRA-1795 (Dani, 15-12): un 429 aparca la cuenta solo para la key que lo recibio; antes un
# 429 de Hindsight dejaba a Codex sin cuenta. Hindsight 300 s (frena su rafaga), el resto 30 s.
# Valor = epoch hasta; solo lo escribe chatgpt_quota.py y solo lo lee este filtro.
CODEX_PARK_PREFIX = "chatgpt:park"
CODEX_PARK_SECONDS = {"hindsight": 300}
CODEX_PARK_DEFAULT_SECONDS = 30


def codex_park_key(account, alias):
    return f"{CODEX_PARK_PREFIX}:{account}:{alias}"


def codex_park_seconds(alias):
    return CODEX_PARK_SECONDS.get(alias, CODEX_PARK_DEFAULT_SECONDS)


def codex_log_alias(kwargs):
    """El alias de la key en un callback de logging, con el mismo criterio que el filtro."""
    meta = (kwargs.get("standard_logging_object") or {}).get("metadata") or {}
    return (_key_alias(kwargs) or _key_alias(kwargs.get("litellm_params") or {})
            or str(meta.get("user_api_key_alias") or "").strip().lower() or "default")


def _codex_reading(raw, now, usage_raw=None, park_raw=None):
    reading = json.loads(raw) if raw else {}
    quota = {"cooldown_until": float(park_raw) if park_raw else None}
    usage = json.loads(usage_raw) if usage_raw else {}
    if (usage.get("primary") or usage.get("secondary")) and (usage.get("observed_at") or 0) > (reading.get("observed_at") or 0):
        reading = usage
    if now - float(reading.get("observed_at") or now) > CODEX_READING_STALE_SECONDS:
        return quota
    for window in ("primary", "secondary"):
        value = reading.get(window)
        if value:
            target = "seven_day" if value["window_minutes"] == 10080 else "five_hour"
            quota[target] = {"utilization": value["used_percent"] / 100, "resets_at": value["reset_at"]}
    return quota


# NOVA-4 (security, 22-12-2026): la key `nova` usa los GPT de texto solo con la cuenta `personal`,
# diga lo que diga `codex_accounts` o `codex_accounts_by_key` (aunque sea solo de empresa o
# incompatible); si personal no esta disponible o paso su salto, devuelve [] y no salta de cuenta.
CODEX_CUENTAS_FIJAS = {"nova": "personal"}
CODEX_CUENTA_DEFECTO = {"salto_7d": 90.0, "salto_5h": 90.0, "salto_fable": 100.0}
# DGX-2424: última lectura buena por juego de claves (incluye el alias), solo para cuando Valkey no
# contesta a tiempo. Caduca pronto: pasados 60 s se falla cerrado como sin ella.
CODEX_LAST_READ_MAX_SECONDS = 60
_codex_last_read = {}


class SinCuotaChatGPT(Exception):
    """INFRA-2064: imagen sin cuenta con hueco; el proxy contesta 429 con este mensaje."""
    status_code = 429


async def codex_account_filter(model, deployments, request_kwargs):
    if not deployments or str(model).startswith(("gpt-live-", "gpt-realtime")):
        return deployments
    profiles = codex_profiles()
    by_account = {}
    for dep in deployments:
        account = codex_account((dep.get("model_info") or {}).get("id"))
        if account in profiles:
            by_account[account] = dep
    config = await _config_ready()
    kwargs = request_kwargs or {}
    alias = _key_alias(kwargs) or "default"
    policy = config.get("codex_accounts_by_key", {}).get(alias, config.get("codex_accounts", []))
    if (fija := CODEX_CUENTAS_FIJAS.get(alias)):
        policy = [next((e for e in policy if e["id"] == fija), {"id": fija, **CODEX_CUENTA_DEFECTO})]
    order = [entry for entry in policy if entry["id"] in by_account]
    if not order:
        return []
    client = await codex_redis()
    ids = [entry["id"] for entry in order]
    n = len(ids)
    keys = ([CODEX_QUOTA_KEYS[account] for account in ids] + ["chatgpt:usage:" + account for account in ids]
            + [codex_park_key(account, alias) for account in ids])
    try:
        raw = await _quota_mget(client, keys, CODEX_STATS)
        _codex_last_read[tuple(keys)] = (time.monotonic(), raw)
    except Exception as exc:
        read_at, raw = _codex_last_read.get(tuple(keys), (None, None))
        if read_at is None or time.monotonic() - read_at > CODEX_LAST_READ_MAX_SECONDS:
            _warn_throttled(f"codex-sin-lectura:{alias}", f"cuotas Codex sin lectura reciente "
                            f"({exc.__class__.__name__}); {alias!r} sin cuenta")
            raise
        _warn_throttled(f"codex-cache:{alias}", f"cuotas Codex de {alias!r} servidas desde la "
                        f"última lectura ({exc.__class__.__name__})")
    now = time.time()
    readings = {account: _codex_reading(headers, now, usage, park)
                for account, headers, usage, park in zip(ids, raw[:n], raw[n:2 * n], raw[2 * n:], strict=True)}
    chosen = await _select_subscription(model, kwargs, alias, by_account, order,
                                        client, readings, now, "codex_account_pin:v1", CODEX_STATS)
    if not chosen and str(model).startswith("gpt-image-"):
        raise SinCuotaChatGPT("Sin cuota de ChatGPT: ninguna cuenta de Codex tiene hueco para imágenes")
    return [_codex_real_auth(dep) for dep in chosen]


def _codex_real_auth(dep):
    """El comodin gpt-* lleva el mismo `chatgpt_auth_file` en sus cuatro entradas
    para pasar el validador de perfiles de LiteLLM (un grupo no puede mezclar
    fronteras de auth). codex_account_filter elige la cuenta por `model_info.id`;
    aqui se le pone el fichero real de ESA cuenta en el deployment que va a servir
    la peticion. Con deployments fijos, o en pruebas sin ese campo, no cambia nada."""
    info = dep.get("model_info") if isinstance(dep, dict) else None
    params = dep.get("litellm_params") if isinstance(dep, dict) else None
    account = codex_account(info.get("id")) if isinstance(info, dict) else None
    if not account or not isinstance(params, dict) or "chatgpt_auth_file" not in params:
        return dep
    directory = os.environ.get("CHATGPT_TOKEN_DIR", "/var/run/chatgpt-oauth")
    expected = os.path.join(directory, CODEX_FILES[account])
    if params.get("chatgpt_auth_file") == expected:
        return dep
    return {**dep, "litellm_params": {**params, "chatgpt_auth_file": expected}}


# Orca solo retoma solo un chat cortado por limite de uso si el 429 dice cuando se libera.
# Cuando una key se queda sin ninguna cuenta se apunta aqui la primera hora a la que
# alguna vuelve a tener hueco; la lee el hook de fallo (`usage_limit_reset`).
SIN_CUPO_TTL_SECONDS = 30
_sin_cupo = {}


def _claude_libre_en(reading, entry, now, model):
    """(epoch, minutos de ventana) en que la cuenta deja de estar bloqueada, o None si
    no se sabe. Manda el bloqueo que mas tarde acaba."""
    reading = reading or {}
    hasta = []
    for until in (reading.get("cooldown_until"), reading.get("park_until")):
        if isinstance(until, (int, float)) and until > now:
            hasta.append((until, 300))
    ventanas = [("five_hour", "salto_5h", 300), ("seven_day", "salto_7d", 10080)]
    if "fable" in str(model or "").lower():
        ventanas.append(("seven_day_fable", "salto_fable", 10080))
    for w, k, minutos in ventanas:
        win = reading.get(w) or {}
        r = win.get("resets_at")
        if isinstance(r, (int, float)) and r > now and float(win.get("utilization") or 0) >= entry[k] / 100:
            hasta.append((r, minutos))
    if reading.get("status") == "rejected" or reading.get("overage_in_use"):
        reset = reading.get("reset")
        if not isinstance(reset, (int, float)):
            reset = float(reading.get("observed_at") or 0) + 600
        if reset > now:
            semanal = str(reading.get("representative_claim") or "").startswith("seven_day")
            hasta.append((reset, 10080 if semanal else 300))
    return max(hasta) if hasta else None


def _reset_key(prefix, alias, sid, model):
    # El pin se comparte, pero un 429 de Claude solo aparca ese modelo.
    if prefix == CLAUDE_ACCOUNT_PIN_PREFIX:
        return prefix, alias, sid, str(model).removeprefix("anthropic/").lower()
    return prefix, alias, sid


def usage_limit_reset(request_data):
    """(epoch, minutos de ventana) si la ultima seleccion de cuenta de esta peticion no
    encontro ninguna libre; None en cualquier otro caso."""
    model = str(request_data.get("model") or "")
    if model.startswith("gpt-"):
        prefix, alias = "codex_account_pin:v1", _key_alias(request_data) or "default"
    else:
        prefix, alias = CLAUDE_ACCOUNT_PIN_PREFIX, _key_alias(request_data)
    found = _sin_cupo.get(_reset_key(prefix, alias, _affinity_session_id(request_data), model))
    if not found or time.monotonic() - found[0] > SIN_CUPO_TTL_SECONDS or found[1] <= time.time():
        return None
    return found[1], found[2]


async def _select_subscription(model, request_kwargs, alias, by_account, order, client, readings, now, prefix, stats):
    sid = _affinity_session_id(request_kwargs)
    key = f"{prefix}:{alias}:{sid}" if sid else None
    reset_key = _reset_key(prefix, alias, sid, model)
    _sin_cupo.pop(reset_key, None)
    pinned = None
    if key and client is not None:
        try:
            pinned = await _pin_get(client, key, CLAUDE_REDIS_TIMEOUT_SECONDS)
        except Exception:
            stats["redis_errors"] += 1
    entry = next((e for e in order if e["id"] == pinned), None)
    if pinned in by_account and entry and not _claude_over_salto(readings.get(pinned), entry, now, model):
        stats["hits"] += 1
        _schedule(_pin_keepalive(client, key, CLAUDE_ACCOUNT_PIN_TTL_SECONDS, stats))
        return [by_account[pinned]]
    libres = [e for e in order if not _claude_over_salto(readings.get(e["id"]), e, now, model)]
    # max() se queda con la primera en empate: el orden de la lista desempata.
    choice = max(libres, key=lambda e: _claude_margen_por_hora(readings.get(e["id"]), e, now))["id"] if libres else None
    if choice is None:
        stats["empty"] += 1
        _warn_throttled(f"{prefix}-sin-cupo:{alias}",
                        f"{prefix}: sin cuenta apta para {model} en {alias!r} (cuota, rechazo o espera)")
        libres_en = [f for e in order if (f := _claude_libre_en(readings.get(e["id"]), e, now, model))]
        if libres_en:
            if len(_sin_cupo) >= 1000:
                _sin_cupo.clear()
            _sin_cupo[reset_key] = (time.monotonic(), *min(libres_en))
        return []
    if pinned is not None:
        stats["moves"] += 1
        log.warning("%s: sesion %s de %s muda de cuenta %s -> %s", prefix, str(sid)[:24], alias, pinned, choice)
    else:
        stats["claims"] += 1
    if key and client is not None:
        try:
            await asyncio.wait_for(client.set(key, choice, ex=CLAUDE_ACCOUNT_PIN_TTL_SECONDS),
                                   timeout=CLAUDE_REDIS_TIMEOUT_SECONDS)
        except Exception:
            stats["redis_errors"] += 1
    return [by_account[choice]]


# ── Afinidad por BACKEND del residente (14-10-2026, DGX-852) ─────────────────
#
# Cuando un residente lo sirven varios motores, sus cachés de prefijo NO se comparten:
# si los turnos de una conversacion alternan entre ellos, cada salto
# re-prefría el contexto entero (25-30 s medidos a 64K). Criterio de Dani: UN
# solo pool, cada conversacion clavada a UN backend, y las nuevas repartidas por
# capacidad.
#
# Espejo de `alibaba_account_filter` con estado PROPIO: otra familia de claves,
# otros pesos y otro TTL. No se cruzan nunca — la misma sid puede vivir en la
# cuenta k1 de Alibaba y en el backend tp2 del residente, y los dos pines se
# leen y se escriben por separado:
#   - clave   `resident_backend_pin:v1:<api-key-hash>:<sid>` -> "tpN"
#   - pesos   `SESSION_ROUTER_RESIDENT_WEIGHTS` (env), NO `alibaba_account_weights`
#             (config del panel): aqui el reparto es de capacidad fisica, no de
#             cupo gastado.
#   - TTL     `STICKY_TTL_LOCAL_SECONDS` (30 min): lo que defiende es la caché de
#             prefijo del MOTOR y el vinculo de la sesion a local caduca a la vez.
#   - memoria `_backend_pins_local`, separada de `_account_pins_local`.
#
# Reglas: el backend clavado esta sano -> se queda. No lo esta (el Router lo
# aparcó por `allowed_fails`) -> MUDANZA entera y el pin se reescribe, sin ida y
# vuelta. Una conversacion NUEVA (y una peticion sin sid, sin pin) va al motor con
# mas plazas libres AHORA (`least_loaded_backend`, DGX-974); con empate o sin
# lectura fresca de /metrics, al sorteo ponderado. Sin pin y con UN solo backend en
# la lista -> la lista pasa INTACTA y NO se escribe pin: no hay nada que elegir
# y una sesion que nazca durante una caida no debe heredarse una ligadura que la
# ate a donde no habia eleccion. Cualquier excepcion -> lista intacta.
# CONTRACT: dgx.session-router.resident-backend-pin.v1
# (ancla: resident_backend_pin:v1:) valor "tpN", Valkey del session router.
RESIDENT_BACKEND_PIN_PREFIX = "resident_backend_pin:v1"
RESIDENT_BACKEND_PIN_TTL_SECONDS = int(os.environ.get(
    "RESIDENT_BACKEND_PIN_TTL_SECONDS", str(STICKY_TTL_LOCAL_SECONDS)))
# El peso (3:1, decision de Dani 16-10, DGX-950) solo decide con empate de plazas
# libres o sin lectura fresca de /metrics: una conversacion nueva va al motor con
# mas hueco AHORA (`least_loaded_backend`, DGX-974). Con el 3:1 fijo el sorteo era
# por conversacion y no miraba la carga: el 16-10 a las 07:53Z habia 27
# conversaciones ligadas al TP=2 y 10 al TP=1, las del TP=1 paradas, y el TP=1 a 0
# con el TP=2 lleno y 2 en cola.
RESIDENT_BACKEND_WEIGHTS_DEFAULT = "tp2=3,tp1=1"
_BACKEND_RE = re.compile(r"-(tp[0-9]+)$")
_backend_pins_local = {}
BACKEND_AFFINITY_STATS = {"hits": 0, "claims": 0, "moves": 0, "weighted": 0,
                          "by_load": 0, "redis_errors": 0}


def _resident_backend_weights():
    """`tp2=2,tp1=1` -> {"tp2": 2.0, "tp1": 1.0}. Lo que no tiene esa forma se
    ignora en silencio: tramos que no cubren todos los backends ya son reparto
    uniforme dentro de `preferred_account`, que es la salida correcta para una
    config mal escrita."""
    out = {}
    raw = os.environ.get("SESSION_ROUTER_RESIDENT_WEIGHTS",
                         RESIDENT_BACKEND_WEIGHTS_DEFAULT)
    for par in str(raw).split(","):
        nombre, sep, valor = par.partition("=")
        if not sep:
            continue
        try:
            out[nombre.strip().lower()] = float(valor)
        except ValueError:
            continue
    return out


def _deployment_backend(deployment):
    """"tp2" / "tp1" del id estable del deployment (`<alias>-tpN`), o None."""
    info = deployment.get("model_info") if isinstance(deployment, dict) else None
    model_id = info.get("id") if isinstance(info, dict) else None
    m = _BACKEND_RE.search(str(model_id or ""))
    return m.group(1) if m else None


def backend_pin_key(user_key, sid):
    return f"{RESIDENT_BACKEND_PIN_PREFIX}:{user_key}:{sid}"


def preferred_backend(backends, weights=None):
    """SEAM del selector del residente: sorteo ponderado por capacidad con la
    MISMA formula (`preferred_account` por tramos) que una sesion nueva, sobre un
    id aleatorio. Equivalente a `draw_account` en Alibaba: sin pin, sin Valkey."""
    return preferred_account("draw", uuid.uuid4().hex, backends,
                             _resident_backend_weights() if weights is None else weights)


def _metrics_url(deployment):
    """El /metrics del vLLM de un deployment: su `api_base` sin el `/v1`."""
    params = deployment.get("litellm_params") if isinstance(deployment, dict) else None
    base = str((params or {}).get("api_base") or "").rstrip("/")
    if not base:
        return None
    return (base[:-3] if base.endswith("/v1") else base) + "/metrics"


# DGX-955h (18-10-2026, corte de luz): el TP=2 sin endpoints seguia en el sorteo.
def live_backends(by_backend, now=None):
    """Los backends cuyo /metrics contesto hace menos de VLLM_STALE_SECONDS.
    Un motor que no contesta mientras otro si sale del reparto igual que ya
    sale de la suma de la valvula. Si no contesta ninguno, todos: sin dato no
    se poda nada."""
    now = time.monotonic() if now is None else now
    vivos = {}
    for backend, deps in by_backend.items():
        sample = _vllm_by_url.get(_metrics_url(deps[0]))
        if sample is not None and now - sample[2] <= VLLM_STALE_SECONDS:
            vivos[backend] = deps
    return vivos or by_backend


def least_loaded_backend(by_backend, now=None):
    """DGX-974: el backend con MAS plazas libres ahora: su tope (`VLLM_SLOTS`, el
    `--max-num-seqs` de cada vLLM) menos lo que tiene en marcha y en cola en la
    ultima lectura fresca de SU /metrics, menos lo que este pod ya le ha dado desde
    esa lectura. None si a alguno le falta el dato (sondeo caido o viejo) o si
    empatan: entonces decide el peso, como antes."""
    now = time.monotonic() if now is None else now
    slots = dict(zip(VLLM_METRICS_URLS, VLLM_SLOTS))
    free = {}
    for backend, deps in by_backend.items():
        url = _metrics_url(deps[0])
        sample = _vllm_by_url.get(url)
        if url not in slots or sample is None or now - sample[2] > VLLM_STALE_SECONDS:
            return None
        waiting, running, _ = sample
        free[backend] = slots[url] - running - waiting - _claims_since_read.get(url, 0)
    best = max(free, key=free.get)
    return None if list(free.values()).count(free[best]) > 1 else best


def _note_backend_claim(deps):
    """Una plaza menos en ese motor hasta su lectura siguiente (DGX-974): una
    rafaga de conversaciones nuevas entre dos lecturas no cae entera en el mismo."""
    url = _metrics_url(deps[0]) if deps else None
    if url in _vllm_by_url:
        _claims_since_read[url] = _claims_since_read.get(url, 0) + 1


def stamp_resident_session_affinity(data):
    """metadata["session_id"] = sid del hook para peticiones del residente
    (DGX-852). `resident_backend_filter` corre en `async_filter_deployments`,
    donde solo ve `request_kwargs`: el sid tiene que ir estampado aqui, con el
    MISMO extractor que usa el sticky de sesion (`_session_id`, y el prefijo de
    conversacion de `_prefix_affinity_key` cuando el cliente no manda id
    estable), para que vinculo sesion->plan y ligadura sesion->backend hablen de
    la misma conversacion. El id del cliente se PISA, igual que en Alibaba."""
    if str(data.get("model") or "") not in RESIDENT_FAMILY:
        return None
    sid = _session_id(data) or _prefix_affinity_key(data)
    if not sid:
        return None
    metadata = data.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
        data["metadata"] = metadata
    metadata["session_id"] = str(sid)
    return metadata["session_id"]


async def resident_backend_filter(model, healthy_deployments, request_kwargs):
    """Deja en `healthy_deployments` solo los del backend de la sesion.

    Lo llama el Router en CADA eleccion de deployment (reintentos incluidos) a
    traves de StripUnsupportedParams.async_filter_deployments, junto al filtro de
    cuenta de Alibaba. Fail-open: cualquier cosa que no sea un alias de la
    familia del residente con ids `-tpN` pasa intacta, y tambien un fallo del
    filtro o de Valkey."""
    if str(model or "") not in RESIDENT_FAMILY or not healthy_deployments:
        return healthy_deployments
    by_backend = {}
    for dep in healthy_deployments:
        backend = _deployment_backend(dep)
        if backend is None:
            return healthy_deployments
        by_backend.setdefault(backend, []).append(dep)
    vivos = live_backends(by_backend)
    if len(vivos) < len(by_backend):
        by_backend = vivos
        healthy_deployments = [d for deps in vivos.values() for d in deps]
    request_kwargs = request_kwargs or {}
    sid = _affinity_session_id(request_kwargs)
    weights = _resident_backend_weights()

    if not sid:
        # Peticion anonima: no hay conversacion que clavar, pero si capacidad
        # que respetar (el simple-shuffle del Router ignora la carga).
        if len(by_backend) < 2:
            return healthy_deployments
        try:
            elegido = by_backend[least_loaded_backend(by_backend)
                                 or preferred_backend(by_backend, weights)]
            _note_backend_claim(elegido)
            return elegido
        except Exception:
            return healthy_deployments

    user_key = _affinity_user_key(request_kwargs)
    key = backend_pin_key(user_key, sid)

    client = None
    pinned = None
    leido = False
    try:
        client = await _redis()
        if client is not None:
            pinned = await _pin_get(client, key)
            leido = True
    except Exception:
        BACKEND_AFFINITY_STATS["redis_errors"] += 1
        client = None
    if pinned is None and not leido:
        # Solo cuando Valkey no contesto (ver el mismo criterio en Alibaba,
        # DGX-592): un GET correcto que devuelve None es un pin CADUCADO.
        pinned = _local_pin(key, store=_backend_pins_local)

    if pinned in by_backend:
        BACKEND_AFFINITY_STATS["hits"] += 1
        _remember_pin(key, pinned, store=_backend_pins_local,
                      ttl=RESIDENT_BACKEND_PIN_TTL_SECONDS)
        if client is not None:
            _schedule(_pin_keepalive(client, key,
                                     ttl=RESIDENT_BACKEND_PIN_TTL_SECONDS,
                                     stats=BACKEND_AFFINITY_STATS))
        return by_backend[pinned]

    epoch = _pin_epoch(ttl=RESIDENT_BACKEND_PIN_TTL_SECONDS)
    if pinned is not None:
        # Su backend salio de `live_backends` (/metrics mudo): MUDANZA entera. El Router no aparca al residente.
        target = preferred_account(user_key, sid, by_backend, weights, epoch=epoch)
        BACKEND_AFFINITY_STATS["moves"] += 1
        log.warning("session_router: sesion %s muda de backend del residente %s -> %s (%s)",
                    sid[:24], pinned, target, model)
        _remember_pin(key, target, store=_backend_pins_local,
                      ttl=RESIDENT_BACKEND_PIN_TTL_SECONDS)
        if client is not None:
            try:
                await asyncio.wait_for(
                    client.set(key, target, ex=RESIDENT_BACKEND_PIN_TTL_SECONDS),
                    timeout=REDIS_OP_TIMEOUT_SECONDS,
                )
            except Exception:
                BACKEND_AFFINITY_STATS["redis_errors"] += 1
        return by_backend[target]

    if len(by_backend) < 2:
        # Sesion sin pin y un solo backend sano: no hay eleccion que decidir, y
        # no se le escribe un pin que no eligio nadie (la sesion que nace durante
        # una caida vuelve a sortearse cuando el gemelo vuelve, que es lo que
        # quiere quien aun no tiene cache en ningun lado).
        return healthy_deployments
    # Por carga solo con Valkey: su SET NX hace que las dos replicas coincidan.
    # Sin Valkey, el sorteo determinista, que coincide sin hablarse.
    choice = least_loaded_backend(by_backend) if client is not None else None
    if choice is not None:
        BACKEND_AFFINITY_STATS["by_load"] += 1
    else:
        choice = preferred_account(user_key, sid, by_backend, weights, epoch=epoch)
        if weights:
            BACKEND_AFFINITY_STATS["weighted"] += 1
    if client is not None:
        try:
            won = await _pin_claim(client, key, choice,
                                   ttl=RESIDENT_BACKEND_PIN_TTL_SECONDS)
            if won in by_backend:
                choice = won
        except Exception:
            BACKEND_AFFINITY_STATS["redis_errors"] += 1
    BACKEND_AFFINITY_STATS["claims"] += 1
    _remember_pin(key, choice, store=_backend_pins_local,
                  ttl=RESIDENT_BACKEND_PIN_TTL_SECONDS)
    _note_backend_claim(by_backend[choice])
    return by_backend[choice]


async def alibaba_switches():
    """Los cuatro interruptores «Fallbacks a Alibaba» (DEFAULT_ALIBABA) tal como los
    ve este módulo: caché SWR de la config del panel, sin I/O en el camino de la
    petición. Fail-open: cualquier fallo = todos encendidos (= antes del 25-09)."""
    try:
        config = await _config_ready()
        sw = config.get("alibaba") if isinstance(config.get("alibaba"), dict) else {}
        return {k: sw.get(k) is not False for k in DEFAULT_ALIBABA}
    except Exception as exc:
        _warn_throttled("alibaba_switches", f"alibaba_switches falló ({exc}); fail-open")
        return dict(DEFAULT_ALIBABA)


async def apply_company_policy(data, requested_model):
    """Solo restringe el respaldo de Alibaba; la clase no elige modelo ni cuenta Claude."""
    try:
        if _claude_class(data) != COMPANY_CLASS:
            return False, None
        config = await _config_ready()
        # SC-2504 (Dani, 16-10): el interruptor es para el trabajo de la compañía (historias, épicas, Requests); el
        # supervisor —el CTO de Hermes— y el rol IT (SC-6212) conservan siempre su respaldo de Alibaba.
        if _hermes_profile(data) in ALIBABA_SIEMPRE or _company_rol(data) in COMPANY_ROL_SIEMPRE:
            return False, None
        if (config.get("company") or {}).get("alibaba", True) is not False:
            return False, None
        for name in (requested_model, data.get("model")):
            if str(name or "").lower().startswith(ALIBABA_PREFIX):
                log.warning(
                    "session_router: company pidio %r con el fallback a Alibaba desactivado -> 403",
                    name,
                )
                return True, {
                    "error": "company_alibaba_disabled",
                    "model": str(name),
                    "hint": ("La compañía tiene Alibaba desactivado en dgx.e-dani.com/"
                             "claude-sessions#settings: usa el LLM local."),
                }
        data["disable_fallbacks"] = True
        return False, None
    except Exception as exc:
        _warn_throttled("company_policy", f"apply_company_policy falló ({exc}); fail-open")
        return False, None


async def _flash_pin(clave):
    """El pin vigente o None. Si Valkey CONTESTA None (caducado o cancelado desde el panel, DGX-2678) ese
    None manda: no se resucita desde la memoria del pod, o la réplica que lo creó seguiría desviando la
    sesión después de «Cancelar fallback». La memoria local solo tapa que Valkey no conteste."""
    try:
        client = await _redis()
        if client is not None:
            return await _pin_get(client, clave) or None
    except Exception as exc:
        _warn_throttled("flash_pin_get", f"local-flash: lectura del pin falló ({exc.__class__.__name__})")
    return _local_pin(clave, _flash_pins)


def _flash_guardar(clave, destino, meta):
    _remember_pin(clave, destino, _flash_pins, FLASH_PIN_TTL_SECONDS)

    async def escribir():
        try:
            client = await _redis()
            if client is None:
                return
            ganado = await client.set(clave, destino, ex=FLASH_PIN_TTL_SECONDS, nx=True)
            # La ficha acompaña al pin que de verdad quedó guardado (si otra réplica ganó el SET NX, el suyo).
            real = destino if ganado else await client.get(clave)
            if not real:
                return
            datos = dict(meta)
            datos["destino"] = real
            crudo = json.dumps(datos, ensure_ascii=False, separators=(",", ":"))
            mclave = FLASH_META_PREFIX + clave[len(FLASH_PIN_PREFIX):]
            pttl = await client.pttl(clave)
            if isinstance(pttl, int) and pttl > 0:
                await client.set(mclave, crudo, px=pttl, nx=True)
            else:
                await client.set(mclave, crudo, ex=FLASH_PIN_TTL_SECONDS, nx=True)
        except Exception as exc:
            _warn_throttled("flash_pin_set", f"local-flash: escritura del pin falló ({exc.__class__.__name__})")

    _schedule(escribir())


async def _local_flash_destino(data, sid):
    """Cambia el gemelo de Alibaba al que acaba de desbordar un `local-flash` por el proveedor y modelo del panel.
    La conversación se queda en su primer destino 60 min aunque el panel cambie; luego vuelve a decidir el panel."""
    clave = FLASH_PIN_PREFIX + hashlib.sha1(f"{_key_alias(data)}\x1f{sid}".encode("utf-8", "replace")).hexdigest()[:24]
    config = await _config_ready()
    destino = await _flash_pin(clave) if sid else None
    nuevo = not destino
    if nuevo:
        familia = config.get("local_flash_respaldo") or "alibaba"
        modelo = config.get("local_flash_modelo")
        if not modelo and familia != "alibaba":
            modelo = config.get("subagentes_familias", {}).get(familia)
        destino = modelo or data["model"]
    if destino.startswith(CLAUDE_PREFIX):
        # Las cuentas de Claude solo contestan a Claude Code; a otro cliente le darían 429 (qa, INFRA-2287).
        headers = (data.get("proxy_server_request") or {}).get("headers") or {}
        agente = next((str(v) for k, v in headers.items() if k.lower() == "user-agent"), "")
        if agente.startswith("claude-cli/") and _claude_plan_allowed(config, data):
            _rewrite_to_claude(data, sid, "local_flash_panel", destino)
    elif destino.startswith("gpt-"):
        permitidas = os.environ.get("LITELLM_CHATGPT_ALLOWED_KEYS", "").split(",")
        if _key_alias(data) in {a.strip() for a in permitidas if a.strip()}:
            data["model"] = data["metadata"]["_router_resolved_model"] = destino
    else:
        data["model"] = data["metadata"]["_router_resolved_model"] = destino
    if not sid:
        return None, None, None
    pin_nuevo = None
    if nuevo:
        meta = {
            "v": 1,
            "id": uuid.uuid4().hex[:16],
            "sid": sid,
            "key_alias": _key_alias(data),
            "origen": "local-flash",
            "razon": (data.get("metadata") or {}).get("_session_routing_reason"),
            "ts": round(time.time(), 3),
        }
        pin_nuevo = (clave, data["model"], meta)
    # clave y destino tambien cuando el pin YA existia: la espera de plaza comprueba
    # con ellos que el operador no lo cancelo (DGX-2678).
    return pin_nuevo, clave, destino


async def confirmar_respaldo(sid, pin):
    if sid:
        await _sticky_set(sid, "alibaba")
        _albind_touch(sid)
    if pin:
        _flash_guardar(*pin)


# CONTRACT: dgx.session-router.local-flash-salto-log.v1
def _log_salto(data, origen, sid):
    """Una línea por petición de `local-flash` que salta; la cuenta «Tráfico ahora» (DGX-2628)."""
    destino = data["model"]
    respaldo = "claude" if destino.startswith(CLAUDE_PREFIX) else "chatgpt" if destino.startswith("gpt-") else "alibaba"
    log.warning("session_router: local-flash-salto origen=%s respaldo=%s conv=- sid=%s -> %s (razon=%s)",
                origen, respaldo, "".join(str(sid or "-").split()), destino,
                data["metadata"].get("_session_routing_reason"))


async def apply_session_routing(data, requested_model, tracker=None, resident_ready=True, pedido=None,
                                origen="fuera", admitir=None, solo_local=False):
    """Punto de entrada único (lo llama litellm_strip_params.async_pre_call_hook
    tras la red final de visión y antes del sampling por familia).

    Devuelve True SI Y SOLO SI reescribió la petición residente -> alibaba; el
    llamador usa ese booleano como marcador `_session_routing_rerouted` para que
    la admisión compute-mode no 503-e el desvío (mandato 3).

    `resident_ready` lo aporta el llamador desde su propia cache de compute-mode
    (_compute_mode_state + _compute_mode_allows_local): mandato 9, no montar
    aquí una tercera cache del árbitro.
    """
    info = {
        "model": str(data.get("model") or ""), "sid": None, "bound": None,
        "fresh": None, "plan": None, "cool": None, "inflight": None,
        "class": None, "exempt": None, "est": None, "kv": None,
        "decision": "fail-open", "active": False,
    }
    # _rewrite solo cambia la raíz y metadata. El candidato no toca los mensajes,
    # el muestreo ni las cabeceras del original si termina ganando el residente.
    competir = pedido == "local-flash" and admitir is not None and info["model"] in RESIDENT_TWINS
    candidato = dict(data) if competir else data
    if competir and isinstance(data.get("metadata"), dict):
        candidato["metadata"] = dict(data["metadata"])
    info["competir"] = competir
    info["solo_local"] = solo_local
    try:
        rewrote = await _apply(candidato, requested_model, tracker, bool(resident_ready), info)
    except Exception as exc:
        log.warning("session_router: fallo inesperado (%s); fail-open", exc)
        return False
    if rewrote and pedido == "local-flash":
        if solo_local and not info.get("automatico"):
            return False  # cambió el plan: el hook rechaza la reentrada sin reserva
        pin = None
        pin_clave = pin_destino = None
        if not solo_local:
            try:
                pin, pin_clave, pin_destino = await _local_flash_destino(candidato, info["sid"])
            except Exception as exc:
                log.warning("session_router: destino de local-flash falló (%s); sigue en %r", exc, candidato.get("model"))
        if info.get("automatico"):
            # Espera de plaza de un pin ya guardado: la admision comprueba que sigue
            # vigente para soltarla si el operador pulsa Cancelar fallback (DGX-2678).
            if pin_clave and pin_destino and not pin and candidato.get("model") == pin_destino:
                info["flash_pin"] = (pin_clave, pin_destino)
            # Fuera del fail-open de _apply: ni un 429 ni la cancelación son admisiones.
            local = await admitir(candidato, info)
            sid = info["sid"]
            if local:
                if sid and info["sticky"]:
                    await _sticky_set(sid, "local")
                    _albind_clear(sid)
                    if info["est"] is not None:
                        _sessions_write(sid, info["est"])
                log.warning("session_router: retorno_local_plaza modelo=%s motivo=%s", info["model"], info["decision"])
                return False
            # No sellar afinidad remota si el selector devuelve cero deployments.
            # Un SET en segundo plano de ese intento podría pisar el retorno.
            if "turno" in info:
                info["turno"]["pendiente"] = (sid if info["sticky"] else None, pin)
            else:
                await confirmar_respaldo(sid if info["sticky"] else None, pin)
        elif pin:
            _flash_guardar(*pin)
        if candidato is not data:
            data.clear()
            data.update(candidato)
        _log_salto(data, origen, info["sid"])
    # Una línea por petición cuando el routing de sesión está en juego
    # (defecto 2 del QA live: default_plan=alibaba no reescribía y NO dejaba
    # rastro — la causa real era invisible). Sin features activos, silencio:
    # el tráfico normal no gana ruido de log. IMPORTANTE: en el proceso proxy
    # el logger solo deja pasar WARNING+ (medido en vivo 21-09: las líneas
    # INFO de _rewrite y de decisión no aparecían jamás) — toda decisión
    # NOTABLE (reescritura o degradación) va por WARNING; el resto INFO.
    if info["active"] or rewrote:
        notable = rewrote or "degradado" in str(info["decision"])
        emit = log.warning if notable else log.info
        emit(
            "session_router decision: model=%s sid=%s class=%s exempt=%s bound=%s plan=%s "
            "cool=%s inflight=%s est=%s kv=%s -> %s%s",
            info["model"] or "-", info["sid"] or "-", info["class"] or "-", info["exempt"],
            info["bound"], info["plan"],
            info["cool"], info["inflight"], info["est"], info["kv"], info["decision"],
            " (REESCRITA)" if rewrote else "",
        )
    return rewrote


def _overflow_ok_info(info):
    """¿Puede ir AHORA al gemelo de Alibaba del residente pedido? Solo con respuesta inequívoca:
    cooldown activo o desconocido => False (no enrutar, no pegar). Deja el estado en la decisión."""
    cool = _group_in_cooldown(RESIDENT_TWINS.get(info["model"], OVERFLOW_MODEL))
    info["cool"] = cool
    return cool is False


async def _apply(data, requested_model, tracker, resident_ready, info):
    model = str(data.get("model") or "")
    if model not in ROUTED_MODELS:
        info["decision"] = "no-routed"
        return False
    # Mandato 4a: petición sellada (disable_fallbacks, estampado aguas arriba
    # por strip_params) nunca abandona el backend que pidió.
    if data.get("disable_fallbacks") is True:
        info["decision"] = "sellada"
        return False
    # Mandato 4b: uncensored nunca cae a Alibaba, por nombre pedido o resuelto
    # (`local-flash-uncensored` llega ya resuelto a su modelo concreto).
    # Si el residente falla, el 5xx/429 sube visible y el cliente reintenta; Alibaba no conoce el sello.
    if _is_uncensored(requested_model) or _is_uncensored(model):
        info["decision"] = "uncensored"
        return False

    config = await _config_ready()
    sid = _session_id(data) or _prefix_affinity_key(data)
    info["sid"] = sid
    # La clase se lee aquí (no dentro de la válvula) para que la línea de
    # decisión la lleve también en los caminos que la rodean (sellado, plan
    # explícito...): la precedencia NO la mira, solo la visibilidad.
    claude_class = _claude_class(data)
    info["class"] = claude_class
    company = claude_class == COMPANY_CLASS
    # Interruptor «Fallback Alibaba» de la compañía (23-09-2026): activado, la compañía
    # desborda a Alibaba al llenarse el residente (su propia válvula, abajo); desactivado,
    # ni llega aquí — apply_company_policy la sella antes y la precedencia 1 la deja pasar.
    company_overflow = company and (config.get("company") or {}).get("alibaba", True) is not False
    key_alias = _key_alias(data)
    exempt = _overflow_exempt(config, claude_class, key_alias)
    info["exempt"] = exempt
    info["active"] = bool(
        config["sticky"] or config["instant_reject"]
        or config["default_plan"] != "local" or config["session_plans"]
    )
    # Presupuesto KV (27-09-2026, precedencia 4b/4c): los sondeos que lo
    # alimentan (capacidad en /metrics, suma de sesiones en el HASH) se
    # aseguran aquí; fuera del camino de la petición, duermen si el routing de
    # sesión no está en juego. La estimación del prompt se hace UNA vez por
    # petición residente y solo con sticky activo (sin binding no hay válvula
    # que la use ni retorno que decidir).
    if config["sticky"]:
        _ensure_vllm_poller()
        _ensure_sessions_poller()
    est = None
    if config["sticky"] and sid and model in RESIDENT_FAMILY:
        est = _estimate_prompt_tokens(data, tracker, key_alias)
        info["est"] = est
    is_bot = _is_bot_session(config, claude_class, key_alias)
    # Interruptor global «Desborde del session-router» (25-09-2026): apagado, ninguna
    # reescritura a Alibaba de este módulo — ni plan explícito, ni sticky, ni válvula
    # (tampoco la de la compañía). La petición se queda en el residente y encola.
    if (config.get("alibaba") or {}).get("overflow", True) is False:
        info["decision"] = "desborde_alibaba_apagado"
        return False

    # ── Precedencia 3: plan EXPLÍCITO del panel (decisión del operador) ──
    # Vive ANTES del corte por flags: un plan explícito es una orden directa
    # del operador y aplica aunque sticky/instant_reject estén apagados. Lo que
    # los flags gobiernan son los mecanismos AUTOMÁTICOS (vinculación sticky y
    # válvula de capacidad), no la voluntad explícita del panel.
    explicit = None
    if sid:
        plan_value = config["session_plans"].get(sid)
        if plan_value in PLANES:
            explicit = plan_value
    if explicit == "local":
        # Al residente y ENCOLA si está lleno: nunca rechazo instantáneo.
        info["plan"] = "local(explicito)"
        info["decision"] = "plan_explicito_local"
        if est is not None:
            # Ocupa cache igual que cualquier sesión de plan default: cuenta
            # en la suma del presupuesto (4b). Su binding NO se escribe: el
            # sticky es solo para sesiones de plan default (mandato 6).
            _sessions_write(sid, est)
        return False
    if explicit == "claude":
        info["plan"] = "claude(explicito)"
        # Sin cuentas de Claude para esta key en el panel se queda en el residente,
        # como antes de DGX-1099 (un error seria peor que no desviar).
        if not _claude_plan_allowed(config, data):
            info["decision"] = "plan_explicito_claude_sin_cuentas"
            return False
        info["decision"] = "plan_explicito_claude"
        _rewrite_to_claude(data, sid, "plan_claude")
        return True
    if explicit == "alibaba":
        info["plan"] = "alibaba(explicito)"
        if model in RESIDENT_TWINS and _overflow_ok_info(info):
            info["decision"] = "plan_alibaba"
            _rewrite(data, sid, "plan_alibaba")
            return True
        info["decision"] = (
            "plan_explicito_alibaba_degradado" if info["cool"] is not False
            else "plan_explicito_alibaba_modelo_no_residente")
        return False

    # Las órdenes del operador y las rutas selladas nunca compiten. Tras un
    # 429 de selección, tampoco repetir la válvula ni volver a probar la nube.
    automatico = info["competir"] and config["default_plan"] == "local"
    info.update(automatico=automatico, sticky=config["sticky"], alias=key_alias)
    if automatico and info["solo_local"]:
        info["decision"] = "sin_destinos"
        return True
    if not config["sticky"] and not config["instant_reject"] and not company_overflow:
        info["decision"] = "flags_apagados"
        return False

    # ── Precedencia 4/5: sesiones de plan DEFAULT (sticky > válvula) ──
    bound = None
    if config["sticky"] and sid:
        bound = await _sticky_get(sid)
    fresh = bound is None
    if fresh:
        plan = config["default_plan"] if config["sticky"] else "local"
    else:
        plan = bound
    # Exento (26-09-2026): un binding a Alibaba que NO viene de una orden del
    # operador (default_plan=alibaba) se suelta al residente si está Ready. Sin
    # esto la exención no liberaría a las sesiones ya capturadas por la válvula.
    if (not automatico and exempt and not fresh and plan == "alibaba" and resident_ready
            and config["default_plan"] != "alibaba"):
        # (el binding a local lo escribe el final del camino local, abajo)
        log.warning("session_router: sesion exenta sid=%s class=%s soltada de alibaba -> residente",
                    sid, claude_class or "-")
        plan = "local"
        bound = "local(soltada)"
    info["bound"] = bound
    info["fresh"] = fresh
    info["plan"] = plan
    if plan == "claude":
        if not _claude_plan_allowed(config, data):
            info["decision"] = "plan_claude_sin_cuentas"
            return False
        info["decision"] = "plan_claude"
        _rewrite_to_claude(data, sid, "plan_claude")
        return True

    if plan == "alibaba":
        if automatico:
            info["decision"] = "sticky_alibaba"
            _rewrite(data, sid, "sticky_alibaba")
            return True
        if not _overflow_ok_info(info):
            # Alibaba en cooldown o desconocido: degradar. Si el binding era
            # sticky y el residente admite, se re-vincula (hueco).
            if config["sticky"] and sid and not fresh and resident_ready:
                await _sticky_set(sid, "local")
                _albind_clear(sid)
                if est is not None:
                    _sessions_write(sid, est)
            info["decision"] = "plan_alibaba_degradado_por_cooldown"
            return False
        # Regla de retorno (4c, 27-09-2026): una sesión ligada a Alibaba NO
        # vuelve por vencimiento de TTL (subió de 300 s a 3600 s para que una
        # pausa corta no la traiga fría a mitad de conversación); vuelve solo
        # si compactó (prompt <= return_max_tokens) y cabe, o si nació en
        # Alibaba hace >= alibaba_return_after_s y cabe. default_plan=alibaba
        # es orden del operador y no se deshace (criterio igual que exentos);
        # un plan EXPLÍCITO alibaba ni llega aquí (precedencia 3).
        if (not fresh and config["sticky"] and sid and resident_ready
                and model in RESIDENT_TWINS and config["default_plan"] != "alibaba"):
            motivo = await _may_return_local(config, sid, est, is_bot)
            # DGX-2418: sin plaza libre no vuelve; la válvula la mudaría otra vez y pagaría el contexto en frío dos veces.
            if motivo and await _hay_plaza(config, tracker):
                await _sticky_set(sid, "local")
                _albind_clear(sid)
                if est is not None:
                    _sessions_write(sid, est)
                info["decision"] = "retorno_local_" + motivo
                log.warning(
                    "session_router: retorno a local sid=%s motivo=%s est=%s bot=%s",
                    sid, motivo, est, is_bot,
                )
                return False
        if config["sticky"] and sid:
            # fresh: vincula; ligada: renueva el TTL (afinidad = caché de Alibaba)
            await _sticky_set(sid, "alibaba")
            _albind_touch(sid)
        if model in RESIDENT_TWINS:
            info["decision"] = "sticky_alibaba" if not fresh else "default_alibaba"
            _rewrite(data, sid, "sticky_alibaba" if not fresh else "default_alibaba")
            return True
        info["decision"] = "plan_alibaba_modelo_no_residente"
        return False

    # plan == "local"
    if not resident_ready:
        # Hueco: compute-mode no admite el residente ahora mismo. Re-vincula a
        # Alibaba solo si está utilizable; si no, degrada (la admisión de
        # strip_params decidirá con su propio criterio).
        if _overflow_ok_info(info):
            if not automatico and config["sticky"] and sid:
                await _sticky_set(sid, "alibaba")
                _albind_touch(sid)
            if model in RESIDENT_TWINS:
                info["decision"] = "rebind_alibaba"
                _rewrite(data, sid, "rebind_alibaba")
                return True
        info["decision"] = "residente_no_ready_degradado"
        return False

    # Válvula de capacidad (precedencia 5) — solo plan default. Con sticky
    # activo, el disparo RE-VINCULA la sesión (destino sano = hueco libre);
    # con sticky apagado es una válvula por petición que no escribe nada.
    # Quién pasa por la válvula (23-09-2026, deroga el "la compañía nunca salta"
    # del 21-09/22-09): las sesiones de la compañía (x-claude-class: company) la
    # gobierna SU interruptor «Fallback Alibaba» del panel Settings, no
    # instant_reject — activado, desbordan a Alibaba en cuanto el residente está
    # lleno (medido el 23-09 con MAX_NUM_SEQS=16: cola vLLM p50 ~19 s, p95 ~87 s,
    # TTFT p95 ~142 s, y la compañía sin salida); desactivado, ya vienen selladas.
    # El resto de sesiones, como siempre: solo con instant_reject. Sellado,
    # uncensored, plan explícito, sticky ya ligado y re-bind aplican igual.
    #
    # 23-09-2026 (Dani, "sin esperas"): la válvula salta por dos motivos —
    #   lleno: el presupuesto ÚNICO del residente (todos sus nombres) en local_slots
    #          más QUEUE_SLOTS de cola admitida;
    #   cola:  la cola de vLLM lleva WAIT_TOLERANCE_SECONDS sin vaciarse y ya tiene
    #          QUEUE_SLOTS esperando —
    # y MUDA LA SESIÓN a Alibaba (sticky, renovado en cada petición). Desviar solo la
    # petición (lo que hizo #134 unas horas) fue un error medido: la sesión saltaba
    # petición a petición entre el local y Alibaba y llegaba FRÍA a los dos (Alibaba
    # 22 % de acierto de caché, 198 M tokens en 4 h). Con la sesión quieta la caché
    # funciona en los dos lados — medido el mismo día: Alibaba 19.712/20.553 y
    # 20.480/20.803 tokens cacheados en turnos seguidos; vLLM 22.400/28.046.
    #
    # 22-12-2026 (DGX-2418, Dani; deroga DGX-1066): salta también una conversación ya empezada. Medido en 6 h con
    # más de 100k tokens: primer token en el residente p50 34 s / p95 381 s, en Alibaba p50 3 s / p95 17 s.
    valvula = not exempt and (
        (company and company_overflow) or (not company and config["instant_reject"]))
    if valvula and model in RESIDENT_FAMILY:
        _ensure_vllm_poller()
        inflight = await _inflight_resident(tracker)
        info["inflight"] = inflight
        stuck = _queue_stuck()
        slots = _resident_slots(config)
        info["slots"] = slots
        queue_slots = config.get("queue_slots", QUEUE_SLOTS) if slots > 0 else 0
        waiting = _vllm_queue["waiting"]
        lleno = inflight is not None and inflight >= slots + queue_slots
        cola = bool(stuck) and (queue_slots == 0 or (waiting is not None and waiting >= queue_slots))
        if (lleno or cola) and _overflow_ok_info(info):
            if not automatico and config["sticky"] and sid:
                await _sticky_set(sid, "alibaba")
                _albind_touch(sid)
            razon = "company_overflow" if company else "instant_reject"
            motivo = "lleno" if lleno else "cola"
            info["decision"] = f"{razon}_{motivo}"
            _rewrite(data, sid, razon)
            data["metadata"]["_session_routing_trigger"] = motivo
            log.warning(
                "session_router: %s (%s) sid=%s en_vuelo=%s slots=%s cola_max=%s cola_vllm=%s -> %s",
                razon, motivo, sid or "-", inflight, slots, queue_slots,
                waiting, data["model"],
            )
            return True

    # ── Válvula de presupuesto KV (4b, 27-09-2026) ──
    # SOLO sesiones NUEVAS (fresh): una ya ligada a local sigue en local —
    # expulsar un prefijo caliente paga el re-prefrío de quien se va y el de
    # quien vuelve, que es exactamente el bucle de thrash que esta válvula
    # evita. Exentas: encolan (overflow_exempt = no desborda por CAPACIDAD, y
    # esto es capacidad). Sin capacidad descubierta, sin HASH fresco o sin
    # estimación: apagada (fail-open = comportamiento actual). Va DESPUÉS de
    # la válvula en-vuelo/cola: si esa ya mudó la sesión, esta no decide.
    if fresh and config["sticky"] and sid and not exempt and model in RESIDENT_FAMILY:
        state = _kv_budget_state(config, est, is_bot)
        if state is not None:
            limit, capacity, total = state
            info["kv"] = f"{int(total)}/{int(limit)}"
            if est + total > limit and _overflow_ok_info(info):
                if not automatico:
                    await _sticky_set(sid, "alibaba")
                    _albind_touch(sid)
                info["decision"] = "kv_budget_alibaba"
                _rewrite(data, sid, "kv_budget")
                data["metadata"]["_session_routing_trigger"] = "presupuesto"
                log.warning(
                    "session_router: presupuesto KV (%s) sid=%s est=%s suma_vivas=%s/%s cap=%s n=%s -> %s",
                    "bot" if is_bot else "default", sid, est, int(total), int(limit),
                    capacity, _kv_sessions["n"], data["model"],
                )
                return True

    if config["sticky"] and sid:
        # fresh: vincula; ligada: renueva el TTL (afinidad = caché del local)
        await _sticky_set(sid, "local")
        if not fresh and bound != "local":
            # Volvió de Alibaba (soltada por exención o re-bind): el reloj de
            # nacimiento (4c) empieza de cero en la próxima mudanza.
            _albind_clear(sid)
    if est is not None:
        # Anotación de consumo: esta petición ocupará (o ya ocupa) su prefijo
        # en la KV cache del residente; es la suma que lee 4b/4c.
        _sessions_write(sid, est)
    info["decision"] = "local"
    return False


# DGX-453 (29-09-2026): prioridad de cola del RESIDENTE segun el alias de la
# virtual key. El mapa base vive en /config/config.yaml (`priority_by_alias`,
# top-level) y NO en este modulo, con lo del panel encima (DGX-2502): se
# reordena la cola sin tocar codigo.
# DGX-601 (octubre 2026, Dani): un alias puede valer ENTERO o MAPA por CLASE de
# sesion (`x-claude-class`, con `default` para quien no la trae), y el config
# gana un `priority_uncensored` que manda sobre el mapa entero: lo abliterado no
# tiene proveedor de alternativa, si espera no se sirve en otro sitio.
# Fail-open TOTAL: cualquier fallo (fichero ausente, yaml roto)
# => no se inyecta nada y la peticion sale con la prioridad default de vLLM.
# Solo hacia `*.llm.svc.cluster.local`: Alibaba y OpenRouter no conocen el
# campo y devolverian 400.
# CONTRACTS.yaml: dgx.litellm.priority-field.v1
_PRIORITY_CONFIG_PATH = "/config/config.yaml"
_PRIORITY_RESIDENT_MARKER = ".llm.svc.cluster.local"
_priority_cache = {"mtime": None, "map": None, "model_list": None, "uncensored": None}


def _priority_nivel(v):
    """Entero util de prioridad, o None. None tambien para 0: es el default de
    vLLM, anadirlo al request seria ruido."""
    if isinstance(v, int) and not isinstance(v, bool) and v != 0:
        return v
    return None


def _priority_config():
    """(mapa alias->nivel, model_list, nivel_uncensored) del config, reparseado
    SOLO si el mtime del fichero cambio (esto corre en cada peticion). Un nivel
    es un entero o un mapa {clase: entero, "default": entero}. Devuelve
    (None, None, None) ante cualquier fallo."""
    try:
        mtime = os.path.getmtime(_PRIORITY_CONFIG_PATH)
    except OSError:
        return None, None, None
    if _priority_cache["mtime"] != mtime:
        try:
            import yaml

            with open(_PRIORITY_CONFIG_PATH) as fh:
                cfg = yaml.safe_load(fh) or {}
            raw = cfg.get("priority_by_alias")
            pmap = None
            if isinstance(raw, dict):
                pmap = {}
                for k, v in raw.items():
                    if not isinstance(k, str) or not k.strip():
                        continue
                    nivel = _priority_nivel(v)
                    if nivel is not None:
                        pmap[k.strip().lower()] = nivel
                        continue
                    if isinstance(v, dict):
                        by_cls = {}
                        for ck, cv in v.items():
                            if not isinstance(ck, str) or not ck.strip():
                                continue
                            n = _priority_nivel(cv)
                            if n is not None:
                                by_cls[ck.strip().lower()] = n
                        if by_cls:
                            pmap[k.strip().lower()] = by_cls
            unc = _priority_nivel(cfg.get("priority_uncensored"))
            ml = cfg.get("model_list")
            _priority_cache["map"] = pmap
            _priority_cache["model_list"] = ml if isinstance(ml, list) else None
            _priority_cache["uncensored"] = unc
            _priority_cache["mtime"] = mtime
        except Exception:
            return None, None, None
    return (_priority_cache["map"], _priority_cache["model_list"],
            _priority_cache["uncensored"])


def _priority_targets_resident(model, model_list):
    """El modelo RESUELTO (data["model"], ya elegido por la red final) apunta
    a un deployment del residente y a ninguno de fuera?

    Solo si TODOS los deployments del alias son residentes: un alias con un
    destino fuera del cluster (el Splash del MacBook, `order: 1`) no admite
    `priority` (400 "priority must be foreground, normal, or background")."""
    if not isinstance(model, str) or not isinstance(model_list, list):
        return False
    residentes = []
    for entry in list(model_list):
        try:
            names = str(entry["model_name"]).split(",")
            api_base = entry["litellm_params"]["api_base"]
        except (KeyError, TypeError):
            continue
        if any(n.strip() == model for n in names):
            residentes.append(_PRIORITY_RESIDENT_MARKER in str(api_base))
    return bool(residentes) and all(residentes)


def apply_priority(data):
    """Inyecta `priority` (int) en data["extra_body"], SOLO si el destino
    resuelto es el residente. El nivel sale de `priority_by_alias` (entero, o
    mapa por clase de sesion con `default`), con lo cambiado en el panel
    (`priority_by_alias` de /config, DGX-2502) encima nivel a nivel; `priority_uncensored` manda sobre
    el mapa (DGX-601): lo abliterado no se puede servir en otro proveedor. Sin
    alias, alias no mappeado, nivel 0 o destino cloud => no se añade el campo.
    Nunca lanza. Llamado desde litellm_strip_params.async_pre_call_hook justo
    despues del pin de afinidad, donde data["model"] ya es el destino real."""
    try:
        pmap, model_list, uncensored = _priority_config()
        panel = _config_cache["config"].get("priority_by_alias") or {}
        if not pmap and not panel and uncensored is None:
            return
        if not _priority_targets_resident(data.get("model"), model_list):
            return
        if uncensored is not None and _is_uncensored(data.get("model")):
            prio = uncensored
        else:
            alias = _key_alias(data)
            if not alias:
                return
            prio = (pmap or {}).get(alias)
            if alias in panel:
                base = prio if isinstance(prio, dict) else {} if prio is None else {"default": prio}
                prio = {**base, **panel[alias]}
            if isinstance(prio, dict):
                # Alias con niveles por clase: la que estampa el lanzador de la
                # compania; `default` para el resto (uso personal, claves sin
                # clase y clases no listadas en el mapa).
                cls = _claude_class(data) or ""
                if cls and cls in prio:
                    prio = prio[cls]
                else:
                    prio = prio.get("default")
            if not isinstance(prio, int) or isinstance(prio, bool) or prio == 0:
                return
        body = data.get("extra_body")
        if not isinstance(body, dict):
            body = {}
            data["extra_body"] = body
        body.setdefault("priority", prio)
    except Exception:
        return


# DGX-2741: siembra inicial desde litellm-valkey en los procesos con Valkey
# configurado (litellm, reserva, plan-gateway y canario). En tests sin la
# variable no se lanza el hilo.
if os.environ.get("SESSION_ROUTER_REDIS_URL"):
    threading.Thread(target=_config_seed_sync, name="session-router-config-seed", daemon=True).start()
