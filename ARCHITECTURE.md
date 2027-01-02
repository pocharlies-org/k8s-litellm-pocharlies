# ARCHITECTURE.md — k8s-litellm-pocharlies

> LiteLLM: el router/pasarela de modelos de la compañía (namespace `litellm`, BD en Postgres compartido). Su **lista de
> modelos** (`k8s/manifest.yaml`, ~53 `model_name:`) es la fuente de verdad del routing; hay una constitución de contratos
> propia. No es el gateway MCP (ese es AgentGateway). Escrito por `architect` (SC-1426).

## 1. Clientes y versiones

| cliente | repositorio / ruta | versión desplegada | cómo se despliega |
|---|---|---|---|
| Proxy LiteLLM | `k8s/manifest.yaml` | `harbor.lan.e-dani.com/homelab/litellm` (v1.116.0 + Codex, fork `pocharlies-org/litellm`) | ArgoCD app `litellm` (path `k8s`, `main`) |
| Redis (`redis:7-alpine`), CronJobs (watchdog, spendlogs index/retention; `python:3.12-slim`, `postgres:16-alpine`) | `k8s/litellm-watchdog-cron.yaml`, `spendlogs-*.yaml` | tags | ídem |
| `plan-gateway` (Deployment propio, 2 réplicas, mismo digest que el proxy) | `k8s/manifest.yaml` (`plan-gateway-config` → `plan_gateway.py`) | ídem imagen | ArgoCD app `litellm`, mismo path |
| Celda OVH (INFRA-1746, sin proxy desde INFRA-2046): `plan-gateway-ovh`, `litellm-valkey-ovh` (la Valkey que usa todo LiteLLM; `topology In [ovh, remote]` + `workload=cpu`, una réplica en atlantic y otra en sauvage) y `squid-ovh` (salida a Internet: padre `casa-egress` = IP de casa; si cae, directa por atlantic; una réplica en atlantic y `squid-ovh-respaldo` fuera, que encadena casa → atlantic → directa, INFRA-1939) | `k8s/manifest.yaml` (bloque final) | misma imagen y mismo ConfigMap que casa | ídem |
| Reserva y conmutación (INFRA-2046): `litellm-reserva` (espejo de casa más la salida por `squid-ovh`, en `ks5-cp-1/2/3`) y `litellm-failover` (nginx con `backup`, patrón de `llm/bge-failover`) | `k8s/manifest.yaml` (bloque final) | misma imagen y mismo ConfigMap que casa; nginx por digest | ídem |
| Canario de `gate-imagen` (INFRA-1783): `litellm-canary` (1 réplica, Recreate, sin `litellm-proxy` → sin tráfico real; base `litellm_canary`) | plantilla `k8s-canary/canary.yaml`; lo renderiza `gate/render_canary.py` | la imagen y el `litellm-config` del PR que se prueba, o los de `main` a demanda | ArgoCD app `litellm-canary` (k8s-gitops) desde la rama `gate/canary`, que escribe solo la CI (job `gate-imagen` y `gate-canary.yml`) |

**Activo y reserva** (INFRA-2046). Los Services `litellm` y sus alias apuntan a `litellm-failover` (nginx, DaemonSet en
`ubuntu` y los tres masters, `PreferSameNode`). Primario: `litellm-casa` (2 copias en `ubuntu`). `backup`:
`litellm-reserva` (1 copia por master), solo si casa no acepta conexión o no responde; un POST ya enviado no se repite y
un 5xx de casa no conmuta. Todas las celdas comparten la Valkey `litellm-valkey` (`litellm-valkey-ovh`, fuera de casa).
La reserva es solo para cortes cortos de x86 y sale por `squid-ovh`; casa sale directa. Un corte en toda la casa es un
riesgo aceptado (Dani, 25-12). `plan-gateway` sigue en OVH con `PreferSameZone`.

**Relevo de casa** (INFRA-2127): `maxSurge 0` / `maxUnavailable 1` y PriorityClass `litellm-casa` (valor de
`inferencia-critica`, `preemptionPolicy: Never`), porque `ubuntu` no tiene hueco y un surge desalojaba pods ajenos. La
copia nueva espera Pending a que la vieja termine de drenar. Cuesta: casa con 1 de 2 copias hasta unos 12 min por paso
(la reserva solo entra si casa no contesta), y LiteLLM no puede desalojar a otros para volver a un `ubuntu` lleno.
| CronJob `chatgpt-token-keeper` (`python:3.12-slim`, stdlib) + semilla `litellm-chatgpt-oauth` | `k8s/chatgpt-token-keeper.yaml` | tag | ídem |
| Scrape de métricas | `k8s/vmservicescrape.yaml` | — | ídem |

Los clientes del router (Claude CLI del x86, OpenClaw, document-intake, auto-reply…) usan `https://litellm…`/`litellm.litellm.svc:4000`.

**Bots de Orca** (DGX-2093): cada bot pide con su key (alias = nombre del bot) y los casos y agentes sueltos con
`orca-atlantic`. Las políticas por alias de los bots (prioridad, puerta uncensored, `claude_accounts` en dgx-infra)
copian las de `orca-atlantic`; alta y siembra en `doc/claves-bots-orca.md`, contrato `dgx.litellm.virtual-key.orca-bots.v1`.

**«Local primero», retirado** (INFRA-2298): el hook renombra `local-primero-*` a `local-flash` para los chats ya abiertos; no se publica.

**Topes de concurrencia de Orca** (SC-7587): `orca_limits.py` (inline en `litellm-config`, lo importa el hook) hace
cumplir `orca_limites` del panel (`por_mesa`, `orca_total`, `modelos_pago`, `modelos`, `proveedores` y
`alibaba_descuento`, que de 14:00 a 24:00 UTC sustituye al de Alibaba, DGX-2443; campo aditivo de
`dgx.model-routing.config.v2`). Es de Orca la petición con la key de una mesa (`LITELLM_ORCA_MESA_KEYS`) o con la
cabecera `x-orca-mesa` (`dgx.orca.mesa-header.v1`); sin las dos, la key `orca-atlantic` es un chat de Dani o un subagente
suyo y solo cuenta en el tope de Alibaba (INFRA-1907); el resto, ni cuenta ni espera. El bot `jarvis` (voz) no hace cola en ninguno y su key va con prioridad -30, como `nova` (DGX-2518).
Concesiones caducables en
`litellm-valkey` (Lua atómico, renovación por pod, 60 s sin renovar = hueco libre); lleno = espera turno despertada por
pub/sub, a los 240 s 429. Se suelta en éxito, fin de stream y fallo. Si Valkey no contesta, la petición sigue en cola y
reintenta; solo tras 30 s seguidos sin respuesta pasa sin tope (INFRA-1905).
Esos avisos salen con la Valkey sana (INFRA-1988): vence el plazo porque el proceso del proxy se para. La falta de CPU
de `atlantic` no lo explica sola (siguen tras reservar 400m y 250m, y también en `sauvage` sin presión de CPU). Lo que más lo paraba
(medido el 25-12): abrir y renombrar en disco el fichero de peticiones en vuelo desde el propio bucle
(`active_request_tracking._flush_locked`, 144 de 188 pilas, hilo con 7-9 % de CPU). Por eso el volumen `tracking` va en
RAM (`medium: Memory`). Después (25-12) quedó el recorrido
de la petición entera en cada chunk del stream para buscar id y backend (~21 ms de CPU por chunk con 300 mensajes): el
hook del iterador lo hace una vez por stream. El vigía de `session_router` (`vigilar_bucle`) escribe «bucle parado» con la duración, la CPU
del hilo, el GC y las pilas (fichero, línea y función), y un resumen por minuto.

**GPT Realtime, apagado** (INFRA-1990). `gpt-realtime-2.1` es API de pago de OpenAI, no suscripción: puerta propia `LITELLM_REALTIME_ALLOWED_KEYS` (sin la env, nadie), solo `/v1/realtime`, sin credencial (`OPENAI_REALTIME_API_KEY`) ni health check. No activar sin la decisión de Dani: LiteLLM cobra por respuesta ya iniciada y comprueba el presupuesto al conectar, así que no corta de forma estricta una sesión abierta ni varias a la vez.

**Codex por suscripción** (13-12-2026; tercer perfil `speedo`, INFRA-1800, 15-12; cuarto perfil `correo`, INFRA-1824, 16-12). Los alias de texto tienen un deployment por perfil y modelo (personal, cloudblue, speedo, correo), cada uno con su
`chatgpt_auth_file` absoluto (el fork desplegado ya lo admite). Las dos celdas leen `codex_accounts_by_key` del panel para Orca Atlantic (`orca-atlantic`), el Mac CloudBlue
(`claude-cloudblue`) y la memoria (`hindsight`, INFRA-1815), con `codex_accounts` para claves sin política propia. Ambas
comparten cuotas y pines en la Valkey de casa (`CODEX_REDIS_URL`) y reutilizan el selector de Claude: en ambas,
mayor margen semanal por hora, afinidad hasta el tope de 5 h o 7 d o un 429, sin salirse de la selección. Los topes
se comprueban con la lectura más reciente de cabeceras o `chatgpt:usage:<perfil>` (sin borrar el enfriamiento del 429), no son una reserva de consumo; una lectura de más de 10 min
(`CODEX_READING_STALE_SECONDS`) ya no aparca, porque una cuenta aparcada no recibe respuestas que la rehagan ni
OpenAI avisa de un reset manual: la siguiente respuesta la rehace y un 429 la vuelve a aparcar. Por defecto solo personal;
si ninguna es apta no se elige ninguna. La lectura de cuotas (Claude y Codex) se
reintenta con 2 s tras el plazo de 0,5 s (`_quota_mget`, DGX-2424); si Codex sigue sin lectura usa la última buena
de esa key de menos de 60 s (`CODEX_LAST_READ_MAX_SECONDS`) y sin ella no elige ninguna. La key `nova` queda fijada en código a
`personal` para los GPT de texto (`CODEX_CUENTAS_FIJAS`), diga lo que diga `codex_accounts` o `codex_accounts_by_key`;
si `personal` no está disponible o pasa su salto, se queda sin cuenta y no salta a CloudBlue, speedo ni correo.
Un 429 aparca la cuenta solo para la key que lo recibió (`chatgpt:park:<perfil>:<alias>`, INFRA-1795): `hindsight` 300 s,
el resto 30 s; las lecturas de cuota siguen siendo de la cuenta y comunes a todas las keys.
Un salto por petición fuera del pool (la key `hindsight` de `gpt-6-luna` a `anthropic-haiku-5-5`) necesita
`allow_chatgpt_cross_profile_fallback: true` en `router_settings`; sin él el Router de la 1.115 no lo intenta (INFRA-1785).
La caché de prompts de OpenAI va por la cabecera `session_id` que manda el proveedor `chatgpt`: la imagen (base
jibanez-staticduo, INFRA-1781) la saca del id de conversación de Codex (`prompt_cache_key` o su cabecera
`session_id`); sin él cada petición lleva un id nuevo y la caché cae a 0 % (DGX-2228, 13-12). Imagen y voz siguen en la personal.
Un `server_is_overloaded` de OpenAI que llega antes de cualquier salida lo reintenta el propio proxy con la misma cuenta y modelo (`LITELLM_CODEX_CAPACITY_RETRY_ENABLED`, INFRA-1789; doc del fork `.github/fork-support/docs/codex-capacity-retry.md`); el que llega con salida ya enviada pasa a Codex, que sin retry-after no reintenta. Los alias `chatgpt/*` de texto aparcan 30 s (INFRA-1787).

**Cuotas y resets de Codex** (DGX-2230): al publicar perfiles, LiteLLM consulta por GET el uso y los créditos
manuales de cada cuenta conectada sin enviar prompts, también si no está seleccionada. Un bloqueo en Valkey
limita la lectura a una por perfil cada 3 min entre ambas celdas. La proyección `chatgpt:usage:<perfil>`
caduca a los 15 min y no pisa las cabeceras ni el cooldown del router. No se canjea ningún crédito.

**`chatgpt-token-keeper`** (DGX-1053) es el único escritor de `litellm-chatgpt-token`, montado en solo lectura.
Cada perfil se siembra una vez y se renueva independientemente con PATCH de su clave; no se borra el Secret entero.
Antes de desplegar, security debe guardar un login dedicado de `devopsai@cloudblue.com` en el campo
`CHATGPT_CLOUDBLUE_OAUTH_AUTH_JSON` del item `litellm` (1Password), distinto de `CHATGPT_OAUTH_AUTH_JSON`.
`speedo.json` (daniel.speedo@cloudblue.com) sale igual del campo `CHATGPT_SPEEDO_OAUTH_AUTH_JSON`, y `correo.json` (correo@e-dani.com) del campo `CHATGPT_CORREO_OAUTH_AUTH_JSON`. El keeper verifica el correo y el id de la cuenta de cada perfil (`EXTRA_PROFILES`) al crearlo y renovarlo. Nunca copiar un login de otro
cliente que también lo renueve. Tras sincronizar los ExternalSecrets y el keeper, comprobar `chatgpt:profiles` en
`/api/chatgpt/quota` antes de seleccionar CloudBlue. Para volver atrás, elegir Personal antes de retirar el perfil.
Contrato `dgx.litellm.chatgpt-oauth.v1` (alias `gpt-*`, también los de imagen `gpt-image-*` de DGX-1077, que desde INFRA-2064 rotan de cuenta como los de texto y sin cuenta con hueco contestan 429 «Sin cuota de ChatGPT»; gate `claude-atlantic,claude-atlantic-compania,hermes,studio-chatgpt,claude-mac,hindsight`; solo selección manual).

**Claude por suscripción** (DGX-1099): cada cuenta es una entrada `claude-acct-<id>` de `k8s/manifest.yaml`
y recibe su credencial del ExternalSecret `litellm-claude-cuentas` (SC-2745). Las cuentas nuevas
y los tokens de un año renovados desde la web entran por el Secret opcional `claude-cuentas` (una clave `<id>.json` por
cuenta, contrato `dgx.litellm.claude-cuentas-secret.v1`), montado como directorio en producción, reserva y canario:
`session_router` los aplica sin reiniciar. En un id del manifiesto, el Secret solo cambia la credencial. Las virtual keys
de máquina (`claude-atlantic` en el x86, `claude-mac` en el MacBook de casa, `claude-cloudblue` en el de CloudBlue) piden el
nombre de Anthropic. El panel publica una lista por key en `claude_accounts` de `/api/model-routing/config`
(Orca y sus bots heredan Atlantic mediante alias); las identidades de servicio de correo y Nova conservan su cuenta
fija. `session_router.claude_account_filter` intersecta la lista del alias autenticado con los deployments disponibles
y sin lista no elige cuenta. Una conversación conserva su pin mientras sea elegible; para una nueva o al cambiar, gana
el mayor margen semanal por hora hasta el reinicio, y el orden desempata. Si la ventana de 7 d guardada ya caducó, se cuenta con uso 0 hasta el primer reinicio semanal posterior (el guardado más las semanas que hagan falta). La clase de tráfico no cambia la lista ni
sustituye el modelo Claude: el proxy ignora la lista histórica `compania` y los antiguos interruptores de Claude, y la
clase sigue sirviendo para prioridad, métricas y respaldo en Alibaba.

`claude_quota.py` guarda la cuota de cada respuesta en `claude:quota:<id>`. Un 429 con modelo identificado crea
`claude:park:<id>:<modelo>` con el plazo de `Retry-After` en segundos (60 por defecto); no inhabilita otros modelos.
Contratos `dgx.litellm.claude-quota.v1` y `dgx.session-router.claude-account-pin.v1`. Un modelo Mythos solo va a las
cuentas de su lista que tengan Mythos: env `LITELLM_CLAUDE_MYTHOS_ACCOUNTS` (DGX-1713, contrato
`dgx.litellm.claude-mythos-accounts.v1`) o `mythos: true` en el Secret `claude-cuentas`; sin ninguna, no tiene cuenta. Sin arista en `router_settings.fallbacks` y sin
mensajes en Langfuse (`turn_off_message_logging`). Desde INFRA-2360 (Dani, 31-12-2026), si ninguna cuenta tiene hueco el
hook `litellm_strip_params` estampa por petición `fallbacks: ["local-flash"]` (alias local al residente
`deepseek-v41-flash`, sin proveedor de pago en la cadena; contrato `dgx.litellm.claude-local-fallback.v1`) y el turno lo
contesta el residente; con cuota disponible el Router sigue contestando con Claude. Las keys de
`NO_FALLBACK_KEY_ALIASES` y un `disable_fallbacks` del cliente conservan su sello; el sello de compañía por Alibaba
desactivado se levanta solo para este salto local.

Para añadir o quitar una cuenta, o ver su cuota, sigue «[Añadir una cuenta de Claude](https://github.com/pocharlies-org/dgx-infra/blob/master/services/dashboard/ARCHITECTURE.md#cuentas-de-claude-por-api)» (`dgx-infra`): aquí no se repiten los pasos.

**`plan-gateway`** (`plan-gateway.litellm.svc:4002`, solo dentro del cluster, sin IngressRoute) es el sitio único por el que
pasa la **media** (imagen, vídeo, voz) del Token Plan de Alibaba. Consumidores, uno por token
(`PLAN_GATEWAY_TOKEN_<NOMBRE>`): **Studio** (dgx-infra, `control-nexus`) y **omnivoice** (k8s-ai, ns `llm`); galan no lo
consume (cuelga de omnivoice). Depende de `session_router.draw_account` (selector), del panel (pesos `alibaba_account_weights`
vía `session_router`) y de los Secrets `litellm-alibaba`/`litellm-alibaba-2` (las dos keys del Token Plan desde la retirada de la tercera cuenta, INFRA-2207) y `plan-gateway-tokens`. Contrato
`dgx.alibaba.plan-gateway.v1`. El chat sigue yendo por el proxy :4000, nunca por el gateway.

**`alibaba-qwen4-35b-a3b` y `alibaba-happywan`** (INFRA-2208) van por el proxy :4000. El primero es chat
(`openai/qwen4-35b-a3b`, cuentas 1 y 2; no sale en `GET /models` del plan y contesta); no es `qwen4-35b`, que es local
(MacBook y dgx3) y no tiene fallback. El segundo es vídeo con el proveedor nativo `dashscope` de LiteLLM, **solo cuenta 1** (el
sondeo resuelve al grupo y la tarea es de una cuenta): `POST /v1/videos` (`model`, `prompt`, `seconds`;
`reference_task_type` y `media` en `extra_body`), `GET /v1/videos/{id}` y `/content`. Por ese alias sale siempre 1080P y
no admite `resolution`, vídeo de entrada (edit, extend) ni duración -1: para eso, `plan-gateway` con `model: happywan`.
Probado el 27-12-2026: ciclo entero por el Router (r2v, 2 s) y t2v, i2v y r2v a 480P contra el plan.

## 2. Dependencias, en ambos sentidos

- **Depende de** — `k8s-ai-pocharlies` (modelos vLLM locales en `llm`, pools `tooling`…), Alibaba (dos cuentas del Token Plan, afinidad por
  sesión), OpenRouter y otros proveedores de pago, Postgres compartido, `gpu-arbiter-state` (admisión por compute mode),
  1Password/ExternalSecrets. Langfuse (trazas): **apagado** desde el 27-12-2026 (INFRA-2235, ver §8).
- **Dependen de él** — todo el estate: sesiones de la compañía (router local de Claude), document-intake, auto-reply,
  dashboards. **`CONTRACTS.yaml`** publica ~23 contratos (`dgx.claude.class-header.v1`, `dgx.session-router.*`,
  `dgx.model-routing.config.v1/v2`, `dgx.litellm.active-requests.v1`, `dgx.hermes.profile-header.v1`, `dgx.litellm.virtual-key.*`,
  `litellm.reasoning-effort.v1`…): nunca renombrar, solo `.vN+1` con `Contract-Change:`.
- **ArgoCD** `litellm`: repo `pocharlies-org/k8s-litellm-pocharlies`, path `k8s`, tronco **`main`**.

**MacBook de Dani (mac-casa, tailnet, IP literal 100.82.219.103)**: respaldo de embed/rerank/STT (8700-8702) y
`glimmer-1.5MBPRO` (y su variante sin censura `glimmer-1.5MBPRO-uncensored`, 31-12-2026) en su Splash (8703, INFRA-1991): sin fallback ni sondeo de fondo, y el hook corta la conexión a los
`connect_timeout_seconds` de su `model_info` sin recortar la lectura. Su Qwen4, en el Splash del 8704
(INFRA-2030), es el primer destino (`order: 1`) de `qwen4-35b` y de `qwen4-35b-uncensored`: solo tiene los pesos sin censura y
contesta con ellos a los dos nombres (Dani, 31-12-2026). Si falla, el Router va al Infernix de dgx3 (`order: 2`), que distingue
por el sello (`refusal:0` / `refusal:1.5`). Con los dos caídos da error: ningún otro modelo contesta (INFRA-2040).

## 3. Stack

| pieza | versión | para qué | no se usa en su lugar |
|---|---|---|---|
| LiteLLM | v1.116.0 (digest) | routing multi-proveedor | proxies a medida |
| `plan-gateway` (`plan_gateway.py`, ASGI puro sobre uvicorn + httpx de la imagen del proxy) | DGX-621 | media del Token Plan (imagen, vídeo, voz): LiteLLM no soporta ahí el vídeo asíncrono ni TTS/ASR nativos del plan Team, y `pass_through_endpoints` no reparte ni reintenta ni registra por cuenta. **Excepción razonada** a «proxies a medida»: allowlist de 4 rutas, ~300 líneas, sin estado | un proxy general, un mapa de tareas en Valkey, una fórmula de elección propia |
| Python 3.12 | CI (`.github/requirements/litellm-contracts.txt`, dependencias bloqueadas) | suite de contratos | — |
| `dev/session_router.py` | repo | enrutador de sesión/afinidad (hook del proxy) | lógica en el cliente |
| `orca_limits.py` (inline en `litellm-config`) | SC-7587 | topes de concurrencia de Orca con concesiones en Valkey | `max_parallel_requests` (por pod y por deployment, encola FIFO) |

## 4. Componentes compartidos

| concepto | pieza canónica | ruta | quién la usa |
|---|---|---|---|
| Lista de modelos | bloque `model_name:` | `k8s/manifest.yaml` (**citar, no copiar**) | todo el estate |
| Contratos del router | registry | `CONTRACTS.yaml` | session-router, dashboard |
| Afinidad Alibaba por cuenta | `tests/integration/alibaba_account_affinity_router.py` | ídem | CI |
| **Selector de cuenta Alibaba** (UNA fórmula; la época de ventana = TTL del pin entra en el hash, DGX-639) | `session_router.preferred_account` + el seam `draw_account(accounts)`/`warm_config()` | `dev/session_router.py` = embed de `litellm-config` (`tests/test_session_router_dev_copy_contract.py` los iguala; manda el manifiesto) | chat sin sid (`alibaba_account_filter`) y `plan-gateway`: nadie define otra fórmula (`tests/test_plan_gateway_contract.py`, test AST) |
| Gateway de media del plan | `plan_gateway.py` | `k8s/manifest.yaml`, ConfigMap `plan-gateway-config` (inline, sin copia en `dev/`) | Studio, omnivoice |
| Compatibilidad Anthropic | `doc/anthropic-compat.md` | ídem | Claude CLI |
| Cuota de la cuenta ChatGPT (última lectura de las cabeceras `x-codex-*`, DGX-1078) | `chatgpt_quota.py` (callback CustomLogger) + clave Valkey `chatgpt:quota` en `litellm-valkey`, TTL 8 d (`dgx.litellm.chatgpt-quota.v1`) | `k8s/manifest.yaml`, ConfigMap `litellm-config` (inline, sin copia en `dev/`) | dashboard de dgx-infra (`/api/chatgpt/quota`, `codex_quota` de `/api/activity`, /cuentas) |
| Puertas al proxy por lane (alias del Service `litellm`, mismo selector y puerto) | Services `litellm-openrouter`, `litellm-alibaba` y `litellm-chatgpt` (DGX-1053, `dgx.litellm.service-alias.chatgpt.v1`) | `k8s/manifest.yaml` | Hermes (`extraProviders`) |

## 5. Cómo se construye aquí

**Destino del desborde de `local-flash`** (INFRA-2287): cuándo desborda no cambia; el panel elige a qué proveedor
(`local_flash_respaldo` = `claude`, `chatgpt`, `alibaba`) y modelo (`local_flash_modelo`). Sin elección, sin cuentas de
Claude, sin ser Claude Code (para `claude`) o sin permiso de ChatGPT para la key, va al gemelo de Alibaba. La conversación conserva su primer destino 60 min
sin renovarse (INFRA-2345); después decide de nuevo el panel. Las
keys selladas y `-uncensored` no salen, y con Alibaba caída (cooldown) tampoco salta a otro proveedor. Cada salto deja
la línea `local-flash-salto` (DGX-2628).
DGX-2678: al crear el pin `session-router:flashdest2:<hash>` se escribe la ficha `session-router:flashdest2meta:<hash>`
(sid, key_alias, origen, razon, nonce `id`, ts, destino; mismo TTL), y `_flash_pin` ya no resucita un None de Valkey desde
la memoria del pod (`_flash_pins`), para que «Cancelar fallback» del panel surta efecto en todas las réplicas. La fila en
vuelo de `active_request_tracking` gana `session_id` (kwarg de `request_tracker.start`).

**Retorno automático de `local-flash`** (INFRA-2386): antes de adaptar el cuerpo, cada desvío automático prueba primero
el residente, sin mínimo de tiempo ni máximo de tokens para volver. Si espera un tope de Orca, el mismo turno escucha
`orca-limites:libre` y las muestras existentes de vLLM. Solo vuelve con perfil listo, presupuesto KV, cola vacía y plaza
según motor y tracker. La reserva `orca-limites:retornos` comparte Lua y caducidad con los topes del destino y descuenta
los ids ya visibles. Al volver se conserva el pin de proveedor para desbordes futuros, no el vínculo al plan de pago.
Si la selección real de LiteLLM da 429 sin elegir deployment, el endpoint autenticado admite una única reentrada con el
cuerpo original, solo local, dentro del mismo plazo de 240 s. No se repiten llamadas enviadas, streams ni rechazos de
contenido. Los planes explícitos, rutas selladas y peticiones directas no participan.
Al agotarse la espera sin plaza local ni de respaldo, el 429 `local_flash_sin_plaza` lleva `Retry-After: 15` con la
misma constante que el 429 de cola de `max_parallel_requests` (INFRA-2432), para que Codex reintente; ningún otro 429
recibe esa cabecera.
**El 429 sin cuenta libre dice cuándo se libera**: si ninguna cuenta de Claude o de Codex de la key tiene hueco, el
mensaje lleva «earliest reset at <ISO Z>» con la frase de cupo agotado que Orca reconoce, para que retome el chat solo;
en `gpt-*`, además, `type: usage_limit_reached` y cabeceras `x-codex-primary-*`. El enrutado no cambia, y los 429 de
concurrencia no llevan hora porque no tienen reinicio.
**Cancelar fallback mientras hay una espera de plaza** (DGX-2678): el panel borra el pin y publica en
`orca-limites:libre`; `adquirir_flash` comprueba `_flash_pin` del pin que estaba siguiendo y, si ya no vale, suelta el
respaldo: la misma petición entra al residente si tiene plaza y, si no, responde 429 al momento sin reservar ni enviar
al destino cancelado. Las respuestas ya enviadas no se tocan.

Un modelo nuevo = entrada en `manifest.yaml` + test de contrato en `tests/test_*_contract.py` + entrada en
`CONTRACTS.yaml` si cambia superficie. Un cambio de ConfigMap **debe** rodar el pod (`test_configmap_revision_bump_contract.py`,
tres parejas configmap/deployment/anotación; `python3 tests/test_configmap_revision_bump_contract.py --fix` recalcula los hashes):
un cambio de `session_router.py` rueda también el `plan-gateway`, que lo importa.
Los modelos locales por defecto llevan `enable_thinking: false`: no cambiar sin pedirlo. Los pods Qwen pueden estar a 0/0
réplicas según el perfil de cómputo: un servicio sin endpoints significa «no residente», no «roto».
`local-flash` / `local-flash-uncensored` siguen al perfil del árbitro (DGX-2254): `llm-ds` → `deepseek-v41-flash(-uncensored)` (DeepSeek TP=3), `creative` → `deepseek-v41-flash-exl3(-uncensored)` (EXL3 TP=2
sobre el pack abliterado, 4 plazas, sin `cache_salt`; INFRA-2075), y el desborde del `session_router` del modelo local censurado
va a su gemelo de Alibaba (`RESIDENT_TWINS`: `alibaba-ds41f1214`). `qwen38-flash-next` ya no existe en LiteLLM (INFRA-2075). Ninguna variante `-uncensored`
desborda ni usa fallback alguno —ni a Alibaba (DGX-2311) ni local entre abliterados (DGX-2319)—: el error local sale
visible para que el cliente reintente. La cola admitida por encima de `local_slots` la pone el panel (`queue_slots`,
«Cola antes de Alibaba» en /model-routing, de 0 a 64); sin dato del panel vale `SESSION_ROUTER_QUEUE_SLOTS` (8, INFRA-2294).
Con 16 plazas y 8 de cola se desvía al llegar a 24 en vuelo o si
la cola lleva 20 s sin vaciarse y hay al menos 8 esperando. También afecta a conversaciones empezadas, y una
sesión mudada solo vuelve si hay plaza libre (DGX-2418). El conteo de tokens (`/v1/messages/count_tokens`) no pasa por `async_pre_call_hook`: el hook
implementa `async_token_count_model_hook`, que el fork llama antes de resolver el alias, para que vaya al mismo
destino (DGX-2277, DGX-2301), y como vLLM no sirve `/v1/responses/input_tokens` (405), el fork cuenta los
residentes del ns `llm` con su estimado local. Contrato `dgx.litellm.local-model-alias.v1`.

En `/v1/responses`, vLLM 0.35 (residentes del ns `llm`) rechaza `type: custom` con `format: grammar`
(`check_custom_tool_format` de `entrypoints/openai/responses/protocol.py`: solo acepta custom tools de
texto libre). El deployment que lo rechaza lo declara en su `model_info` con
`supports_custom_tool_grammar: false` (hoy el DeepSeek TP=3: `deepseek-v41-flash`, su `-uncensored` y
`correo-clasificador-ds`), y el hook por deployment manda TODAS las herramientas custom con gramática de
esa petición como `format: text` sin mirar el nombre ni la sintaxis (DGX-2318, generaliza el DGX-2305);
vLLM las devuelve como `custom_tool_call`. Además, vLLM copia tal cual las partes `input_text` de un
`custom_tool_call_output` y el modelo no ve la salida: en esos deployments, la que llega como lista va como
`function_call_output` (INFRA-2160). Las herramientas `function` no se tocan. El desborde a Alibaba
y el resto de residentes que admiten gramática (Splash e Infernix, con `qwen4-35b` y `qwen4-35b-uncensored`) conservan la petición original; el
catálogo sigue anunciando la herramienta nativa, y las herramientas custom sin gramática no cambian.

**Semántica del tope `max_parallel_requests` (SC-2917 + DGX-2381):** el excedente sobre el tope
**encola FIFO** y espera hueco, como con `ghcr.io/berriai/litellm:v1.100.0` (DGX-874, en vivo el 20-09) y
como presuponen los topes 4/3 por pod del residente. Entre el bump DGX-1035 (17-10) y el parche del fork
(DGX-2381, PR `pocharlies-org/litellm#20`, 20-12-2026) `MaxParallelRequestsLimit.acquire` levantaba
`RateLimitError` (429 en el acto, regresión SC-2917 que tumbó al clasificador el 23-10); el fork ahora
devuelve al llamador a una cola `asyncio` FIFO y cancelable (`litellm/router_utils/client_initalization_utils.py`,
llamada con `await` desde `litellm/router_rust/invoke/slots.py`). Está **declarado** ENCOLA en
`tests/integration/semaphore_queue_contract.py` — contrato de caracterización que mide con el Router real de la
imagen pineada en cada PR y deja el CI rojo si un bump cambia la semántica sin declararla (una sola semántica
declarada, no una tabla por tag: DGX-1779).

## 6. Tests y validaciones

```sh
pip install -r .github/requirements/litellm-contracts.txt
python -m pytest tests/ -q                               # suite completa de contratos (la del CI; unittest solo recoge una parte)
bash tests/integration/run_alibaba_account_affinity.sh   # integración de afinidad + import del plan-gateway en la imagen pineada (CI, job aparte)
```

## 7. CI/CD y despliegue

- `ci.yml`: `reusable-ci.yml@main` + job «LiteLLM contracts» (exige runner x86_64) + job «Alibaba account affinity
  (integration)» + job **`gate-imagen`** (INFRA-1783, abajo); `duplicados.yml`, `pr-review.yml`, `release.yml` (dispatch, `reusable-manifest-release.yml@main`).
- Runners (INFRA-2089, repo público): «LiteLLM contracts», `standard` y `duplicados` en `ubuntu-latest`, sin red de
  casa; el resto (integración de Alibaba, `gate-imagen`, avisos, `pr-review`, `release`, `gate-canary`) en ARC.
- De `ci.yml`: Al fusionar no se prueba (INFRA-2316): la suite entera corre cada noche (la lanza `nocturnos.timer` del x86 por `workflow_dispatch`, con el run titulado `nocturno`) y a mano.
- Despliegue: merge a `main` → ArgoCD. **Validación en producción**: pedir una completion a un modelo residente por HTTPS con una
  key real (`http://` da 301 y una key mala da 401 que parece error de routing) y revisar `/active_requests`. Synced ≠ funcionando.
  Pendiente de ejecutar.
- **`gate-imagen`** (INFRA-1783, 14-12-2026): todo PR que cambia la imagen del proxy (también el repin nocturno de
  `litellm-fork-update`) despliega su par imagen + `litellm-config` en el canario (render a la rama `gate/canary`, que sigue
  la app `litellm-canary`), espera con `kubectl wait` (Role `gate-imagen-lectura`, solo lectura en ns `litellm-canary` para los SA de
  los runners) y lanza Claude CLI y Codex reales (`gate/run_gate.py`, versiones fijadas en el job) contra el canario y contra
  producción: básico, lectura de fichero, ToolSearch con 300 herramientas diferidas (tope de tokens por turno), MCP y niveles
  de esfuerzo, con qwen38, Alibaba, `claude-*` y `gpt-*`. **Rojo si algo que pasa en producción falla en el candidato**; la
  matriz queda como comentario en el PR. Un candidato en el canario a la vez (`concurrency: gate-imagen-canario`). La clave
  es `GATE_IMAGEN_KEY` (secreto de Actions, la escribe security). Nació del #446: la 1.115 rompió Claude CLI sobre qwen38
  con la CI en verde.
  - **Check obligatorio**: el ruleset `gate-imagen-required` (id 29465460) exige en `main` el nombre exacto del job,
    «gate-imagen (Claude CLI + Codex, canario vs produccion)», **solo desde GitHub Actions** (`integration_id: 15368`), sin
    bypass. Renombrarlo sin tocar el ruleset bloquea todos los PRs (lo vigila `tests/test_gate_imagen_contract.py`). El
    ruleset exige además revisión de code owner (`pull_request` + `require_code_owner_review`) y `.github/CODEOWNERS` cubre
    `.github/workflows/`: el workflow que emite el check no se puede cambiar desde la rama de la PR sin revisión. Saltado
    cuenta como verde: un PR sin cambio de imagen lo salta, porque `gate-imagen-cambio` detecta el cambio en su propio job,
    sin tomar el grupo del canario. Si la detección falla, la puerta corre y sale roja.
  - **`gate/canary` solo la escribe la CI** (ruleset `gate-canary-integrity`: sin borrado ni force-push; desde
    INFRA-1922 ningún proyecto de `k8s-orca-pocharlies` tiene `gitWriteSecret` de este repo, así que ningún token de sesión
    tiene `contents: write` de `k8s-litellm-pocharlies`). A mano no se empuja: el pre-push de contratos ve el ConfigMap
    renderizado como superficie de contrato. Un cambio de `main` sin cambio de imagen (una cuenta retirada, INFRA-2222) no
    la reescribe: `gh workflow run gate-canary.yml` renderiza `main`. Comparte el grupo `gate-imagen-canario`: no lanzarlo
    con puertas en cola (GitHub cancela la pendiente).
  - **Secretos del canario (INFRA-1922/C3)**: el Deployment del canario corre en su propio namespace
    `litellm-canary` (no en `litellm`), con copias propias de los secretos que necesita declaradas en `k8s-gitops`
    (`cluster/litellm-canary/externalsecrets.yaml`); nunca monta los secretos de producción `litellm-secrets` ni
    `litellm-postgres-creds`, que no existen en su namespace. La ClusterPolicy `litellm-canary-secretos`
    (`cluster/litellm-canary/policy-secretos.yaml` de `k8s-gitops`) enumera los `secretName` permitidos a todos los pods
    del namespace (sin selector de etiqueta; cubre containers, initContainers, ephemeralContainers, `volumes.secret` y
    `volumes.projected.sources[].secret`). Su AppProject `litellm-canary` solo admite este repo, el namespace
    `litellm-canary` y los tipos ConfigMap, Service y Deployment, sin recursos de clúster; el Role `gate-imagen-lectura`
    de los runners está en `cluster/litellm-canary/rbac-gate-imagen.yaml`.
  - **Red**: el `kubectl wait` sale por `kubernetes.default`, que se traduce a los tres endpoints del API server en 6443.
    La NetworkPolicy `arc-k8s-cluster-egress` (k8s-infra) los permite por /32. Si cambia una IP del plano de control, la
    puerta da «connection refused» y, como es obligatoria, bloquea los PRs de imagen hasta actualizar esa allowlist.

## 8. Decisiones y trampas

- `2026-12-29` · INFRA-2143: **`turn_off_message_logging` puesto en el cuerpo desde un `pre_call_hook` no redacta**:
  el proxy crea el objeto de logging antes del hook. Hay que ponerlo también en
  `data["litellm_logging_obj"].standard_callback_dynamic_params` (`_redact_key_logging`, keys de `REDACTED_KEY_ALIASES`).
  El sello de `claude-*` (`stamp_claude_request`) solo pone el del cuerpo: hoy no redacta, sin efecto mientras Langfuse
  siga apagado.
- `2026-12-27` · INFRA-2235 (orden de Dani): **Langfuse apagado.** El proxy (casa, reserva y canario) no lleva el
  callback `langfuse_otel` ni las variables `LANGFUSE_*`; no se guardan trazas y las anteriores se borraron sin
  recuperación. Solo se enciende para depurar algo y se vuelve a apagar: pasos exactos en `ARCHITECTURE.md` §9 de
  `k8s-langfuse-pocharlies`.
- README es de plantilla (k3s v1.32.5); la documentación real está en `doc/` y en los comentarios del manifiesto.
- El manifiesto cambia mucho (varias sesiones a la vez): releer justo antes de escribir.
- `doc/node-affinity-ubuntu.md`: celdas de casa (hoy `ubuntu`, declarado por etiquetas) y OVH; por qué casa sigue siendo
  un nodo y qué falta para que no lo sea.

Última verificación contra el código: 2026-10-06 · 615d3ca (origin/main) + DGX-621
