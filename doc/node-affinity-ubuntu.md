# Celdas de litellm: casa (`topology=lan`) y OVH (INFRA-1746, 12-12-2026)

## Reparto vigente (INFRA-2046, Dani, 25-12-2026)

| dónde | qué | recibe tráfico |
|---|---|---|
| `ubuntu` (x86) | 2 copias `litellm` | siempre |
| `ks5-cp-1/2/3` | 1 copia `litellm-reserva` cada uno | solo en cortes cortos de x86 |
| `ubuntu` y masters | nginx `litellm-failover` | todo pasa por él |

Dani levanta el 25-12-2026 la exclusión de los masters de SC-381, **solo como reserva**. Condiciones de security: sin
token de la API, sin privilegios, límite de 2 CPU (etcd corre en esos nodos) y toleración solo del taint del plano de
control. Vuelta atrás: revertir el commit que pasa los Services al nginx; casa y OVH siguen detrás de `litellm-proxy`.

Un corte en toda la casa es un riesgo aceptado por Dani (25-12-2026): la entrada por `traefik-lan` se queda como está.

Lo de abajo es el historial de las celdas anteriores.

**Vigente desde el 12-12-2026 (INFRA-1746).** Hay DOS celdas detras del mismo
Service `litellm` (contrato `litellm.litellm.svc:4000`):

- **Celda casa** (`litellm`, `plan-gateway`, `litellm-valkey`): afinidad
  requerida `topology=lan` + `workload=cpu` + `amd64`. Hoy lo cumple un unico
  nodo, `ubuntu`; se declara por etiquetas y no por hostname para que la
  afinidad sobreviva a rebautizar la maquina.
- **Celda OVH** (`litellm-ovh`, `plan-gateway-ovh`, `litellm-valkey-ovh`):
  `topology In [ovh, remote]` + `workload=cpu` y PDB. Los dos proxies llevan un
  topologySpread por hostname que solo cuenta su revision (`matchLabelKeys: pod-template-hash`), surge 1 para
  que el pod nuevo no espere al drenaje del viejo cuando hay hueco, y `maxUnavailable: 1` porque `atlantic`
  va al 99 % de CPU pedida y sin el el rollout no termina (INFRA-1783). En regimen, una
  replica en `atlantic` y otra en `sauvage`. Su salida a Internet pasa por
  `squid-ovh` (una replica en `atlantic`, que encadena `casa-egress` como padre y
  cae a directa, y `squid-ovh-respaldo` fuera de atlantic, que prueba casa, luego
  el Squid de atlantic y luego directa, INFRA-1939): la identidad que ve la nube
  es la IP de casa; con casa caída, la de atlantic (149.202.64.152), y solo sin
  atlantic la del nodo del respaldo.

Los Services de trafico llevan `trafficDistribution: PreferSameZone`, inerte
hasta que existan zonas (`topology.kubernetes.io/zone`, INFRA-1754): hoy
ningun nodo la lleva y **Longhorn v1.13 la usa para repartir replicas**, con lo
que etiquetar el x86 como zona "casa" habria tentado replicas de volumen por la
WAN. Cuando INFRA-1754 las ponga, el reparto deja de cruzar la WAN sin tocar
nada aqui.

Con la celda OVH, el x86 deja de ser punto unico de fallo del proxy LLM. El
historial de por que la celda de casa NO se ensancha a `sauvage` (el failover
del 29-09 fallo en su primer uso real) sigue siendo la razon de que casa sea un
solo nodo — lo que cambia es que ya no estar ahi significa estar caido.

## Por que la celda de casa sigue siendo un solo nodo (SC-404, 2026-09-09)

SC-404 pidio ensanchar la afinidad para que las 2 replicas vivieran en nodos
distintos. Se comprobo con los 7 nodos del cluster y **no hay en casa un segundo
nodo honesto**: el anclaje es decision consciente, no accidente. El motivo
medido sigue abajo; la regla hoy son las etiquetas de arriba y la guarda es
`tests/test_litellm_rollout_shape_contract.py::test_lives_only_on_x86`.

## Nodos considerados (medido el 2026-09-09)

`kubectl top nodes`, `kubectl describe node` (taints) y el arbiter
(`kubectl get cm -n comfyui gpu-arbiter-state`: `effective_mode: llm-tp`,
`phase: ready`, `blockers: []`).

| nodo | arch | uso medido | taint | veredicto |
|---|---|---|---|---|
| `ubuntu` | amd64 | 40% mem (25.9/62.7 GiB), 61% CPU pedida | `pool=dev:PreferNoSchedule` (blando, tolerado) | **elegido** — unico worker general sin taint duro |
| `nvidia-dgx` | arm64 | 7% mem (8.7/119.6 GiB) | `dedicated=llm:NoSchedule` | descartado (abajo) |
| `gx10-ec3d` | arm64 | 11% mem (14.1/119.5 GiB) | `dedicated=llm:NoSchedule` | descartado (abajo) |
| `ks5-cp-1/2/3` | amd64 | 57% / 39% / 25% mem | ninguno | excluidos por la epica SC-381: plano de control + etcd |
| `sauvage` | amd64 | 21% mem | `role=edge:NoSchedule` (duro, no tolerado) | excluido por la epica: OVH, al otro lado de la WAN de los backends vLLM; y el pod de litellm no tolera ese taint |

Los dos hechos que no son evidentes:

- **La arquitectura no es el motivo.** `ghcr.io/berriai/litellm:v1.100.0` esta
  fijado por digest a un OCI index que incluye `linux/arm64` y `linux/amd64`
  (verificado con `docker manifest inspect`). Un Spark podria correr el binario.
- **El taint es el motivo duro.** `dedicated=llm:NoSchedule` en ambos Sparks y
  el pod solo tolera `pool=dev:PreferNoSchedule`. Con el `nodeAffinity` ensanchado
  pero sin `tolerations`, el scheduler sigue eligiendo `ubuntu`: el PR daria un
  manifiesto que promete reparto y un `kubectl get pods -o wide` identico al de
  hoy. Colocar de verdad exige meter al router en el pool dedicado de GPU.

## Por que `nvidia-dgx` no es el segundo nodo, aun con 7% de memoria

1. **Acoplamiento de fallo.** `nvidia-dgx` es el worker del perfil `llm-tp`
   (`qwen38-flash-next-worker`) y el NFS server de los pesos. Es ademas backend
   del propio router: una caida del nodo tumba a la vez una replica del router y
   un trozo del pool al que enruta. La redundancia que se compra queda
   correlacionada con lo que debe cubrir.
2. **Radio del OOM del 19-08.** Los dos Sparks tienen memoria unificada y el
   scheduler solo ve `requests`. El SystemOOM del 19-08 (Job de ~31 GB con
   `limits.memory: 1Gi`) tumbo `gx10-ec3d` entero y con el vLLM del head y
   LiteLLM sin inferencia. La regla de la casa: nunca programar a ciegas en los
   Sparks. Un router con historial de crecer hasta 6Gi no es el primer inquilino
   que entra por ahi.
3. **Es decision de otro.** El taint `dedicated=llm` lo puso el dueno del pool de
   GPU para reservar los Sparks a cargas de inferencia. Cruzarlo desde un PR de
   litellm es tomar esa decision por él.

## Cuando deja de ser un solo nodo en casa

El failover ya existe desde INFRA-1746 y no pasa por ensanchar la celda de
casa: es la celda OVH. Quedan dos casos para tener dos nodos DENTRO de casa:

- Aparece un **segundo worker general en casa** (amd64, `topology=lan`,
  `workload=cpu`, sin taint duro): entra en el conjunto elegible sin tocar el
  manifiesto; habra que montar el reparto (`topologySpreadConstraints` +
  `maxSurge 1` + `ScheduleAnyway`, medida en 134 s) y pasar el test de la
  forma del rollout con la evidencia nueva.
- El owner del pool GPU decide que el router entra en `dedicated=llm` (descartado
  arriba por acoplamiento de fallo y OOM del 19-08): haria falta tambien la
  toleracion y re-medir el reparto y la suma de `/internal/active-requests`.

Lo que NO cambia en ninguno de los dos casos: `limits.memory: 6Gi`, las sondas
sobre `/health/liveliness` (SC-294), `replicas: 2`, el drenaje de 660 s (grace period 720 s) y el PDB
con `maxUnavailable: 1`.
