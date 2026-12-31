#!/usr/bin/env bash
# Integracion de la afinidad por cuenta de Alibaba: Router REAL de la imagen
# pineada del proxy + Valkey real + dos procesos como dos pods.
# Uso: tests/integration/run_alibaba_account_affinity.sh   (necesita docker)
set -euo pipefail
cd "$(dirname "$0")/../.."
REPO=$(pwd)
IMAGE=$(grep -E '^ +image: harbor.lan.e-dani.com/homelab/litellm:' k8s/manifest.yaml | head -1 | awk '{print $2}')
NET=affinity-it-$$
docker network create "$NET" >/dev/null
trap 'docker rm -f "$NET-valkey" "$NET-cfg" >/dev/null 2>&1; docker network rm "$NET" >/dev/null 2>&1' EXIT
docker run -d --rm --name "$NET-valkey" --network "$NET" valkey/valkey:8-alpine >/dev/null
# Config de routing ESTATICA servida por el propio harness: sin esto el contenedor,
# corriendo dentro del runner ARC (que esta DENTRO del cluster), resuelve el
# dashboard de PROD y lee alibaba_account_weights VIVOS, que el panel recalcula con
# el cupo consumido y cambian cada pocos segundos. Los dos pods cachean instantaneas
# SWR distintas y preferred_account deja de coincidir entre ellos: rojo en CI el
# 29-09 (run 36583219046, 46 sesiones mezcladas con k1/k2). Un test de CI no debe
# hablar con el panel de produccion, y la determinancia entre pods que este test
# mide exige pesos fijos. Con 1.0/1.0 se ejercita ADEMAS la rama ponderada
# (sanitize -> _account_weights -> tramos) con el reparto 50/50 que el test ya
# conadia; el reparto sesgado lo cubren los unitarios (ver static_routing_config.py).
docker run -d --rm --name "$NET-cfg" --network "$NET" -v "$REPO:/repo:ro" -e LITELLM_LOCAL_MODEL_COST_MAP=True \
  --entrypoint python "$IMAGE" /repo/tests/integration/static_routing_config.py >/dev/null
echo "imagen: $IMAGE"
# LITELLM_LOCAL_MODEL_COST_MAP=True en todo lo que importa litellm: `import litellm` baja el
# mapa de costes remoto y, si esa descarga falla, el aviso que loguea choca con un import
# circular de la imagen (rust_bridge.catalog) y mata la fase. El test no necesita red para eso.
# DGX-621: el plan-gateway corre en ESTA imagen (misma que el proxy): httpx, uvicorn y
# fastapi tienen que estar, y el gateway del manifiesto tiene que importar y contestar.
docker run --rm --entrypoint python "$IMAGE" -c "import httpx, uvicorn, fastapi"
docker run --rm -v "$REPO:/repo:ro" -e REPO=/repo -e LITELLM_LOG=ERROR -e LITELLM_LOCAL_MODEL_COST_MAP=True --entrypoint python "$IMAGE" \
  /repo/tests/integration/plan_gateway_import.py
# DGX-1103: con el Router de esta imagen, un timeout no aparca a un gemelo del residente y un 500 si.
docker run --rm -v "$REPO:/repo:ro" -e REPO=/repo -e LITELLM_LOG=ERROR -e LITELLM_LOCAL_MODEL_COST_MAP=True --entrypoint python "$IMAGE" \
  /repo/tests/integration/resident_twin_cooldown.py
# INFRA-2040: Qwen4 caido falla visible en sus dos alias; ningun otro modelo contesta.
docker run --rm -v "$REPO:/repo:ro" -e REPO=/repo -e LITELLM_LOG=ERROR -e LITELLM_LOCAL_MODEL_COST_MAP=True --entrypoint python "$IMAGE" \
  /repo/tests/integration/qwen4_fallback_chain.py
# INFRA-1991: con el Mac dormido la peticion a `glimmer-1.5MBPRO` falla pronto; un turno lento no se corta.
docker run --rm -v "$REPO:/repo:ro" -e REPO=/repo -e LITELLM_LOG=ERROR -e LITELLM_LOCAL_MODEL_COST_MAP=True --entrypoint python "$IMAGE" \
  /repo/tests/integration/mac_splash_connect_timeout.py
# INFRA-1990: rutas Realtime del proxy de esta imagen contra un OpenAI falso. Sin red: no puede gastar.
docker run --rm --network none -v "$REPO:/repo:ro" -e REPO=/repo -e LITELLM_LOG=ERROR -e MODEL_ROUTING_CONFIG_STREAM=off \
  --entrypoint python "$IMAGE" /repo/tests/integration/realtime_gate.py
# SC-7587: topes de concurrencia de Orca contra la Valkey REAL: los Lua a la vez en dos replicas,
# el aviso por pub/sub entre ellas, la caducidad de un pod muerto y la renovacion.
docker run --rm --network "$NET" -v "$REPO:/repo:ro" -e REPO=/repo \
  -e SESSION_ROUTER_REDIS_URL="redis://$NET-valkey:6379/0" -e MODEL_ROUTING_CONFIG_STREAM=off \
  -e MODEL_ROUTING_CONFIG_URL="http://$NET-cfg:9002/api/model-routing/config" \
  -e LITELLM_LOG=ERROR -e LITELLM_LOCAL_MODEL_COST_MAP=True --entrypoint python "$IMAGE" \
  /repo/tests/integration/orca_limits_valkey.py
# INFRA-2386: un solo POST al proxy ASGI, con la Valkey aislada y solo deployments mock.
docker run --rm --network "$NET" -v "$REPO:/repo:ro" -e REPO=/repo \
  -e SESSION_ROUTER_REDIS_URL="redis://$NET-valkey:6379/0" -e MODEL_ROUTING_CONFIG_STREAM=off \
  -e MODEL_ROUTING_CONFIG_URL="http://$NET-cfg:9002/api/model-routing/config" \
  -e LITELLM_LOG=ERROR -e LITELLM_LOCAL_MODEL_COST_MAP=True --entrypoint python "$IMAGE" \
  /repo/tests/integration/flash_retorno.py
# INFRA-2360: claude-* sin cuenta con hueco cae a local-flash (200 local, sin Alibaba);
# con cuenta disponible sigue yendo a Claude.
docker run --rm --network "$NET" -v "$REPO:/repo:ro" -e REPO=/repo \
  -e SESSION_ROUTER_REDIS_URL="redis://$NET-valkey:6379/0" -e MODEL_ROUTING_CONFIG_STREAM=off \
  -e MODEL_ROUTING_CONFIG_URL="http://$NET-cfg:9002/api/model-routing/config" \
  -e LITELLM_LOG=ERROR -e LITELLM_LOCAL_MODEL_COST_MAP=True --entrypoint python "$IMAGE" \
  /repo/tests/integration/claude_local_fallback.py
# INFRA-1204: mapa de costes local. Si el fetch remoto falla, el aviso de litellm
# (v1.105.1) revienta en un import circular de rust_bridge y tumba el contenedor (06-11).
OUTDIR=$(mktemp -d -p "${RUNNER_TEMP:-/tmp}")
chmod 777 "$OUTDIR"

run() {
  docker run --rm --network "$NET" -v "$REPO:/repo:ro" -v "$OUTDIR:/out" \
    -e REPO=/repo -e OUT=/out/obs.jsonl -e REDIS_URL="redis://$NET-valkey:6379/0" \
    -e MODEL_ROUTING_CONFIG_URL="http://$NET-cfg:9002/api/model-routing/config" \
    -e LITELLM_LOG=ERROR -e LITELLM_LOCAL_MODEL_COST_MAP=True --entrypoint python "$IMAGE" \
    /repo/tests/integration/alibaba_account_affinity_router.py "$@"
}

run mix pod-a & A=$!
run mix pod-b & B=$!
wait $A; wait $B
run move pod-a
run after pod-b
run mix pod-b
run check
