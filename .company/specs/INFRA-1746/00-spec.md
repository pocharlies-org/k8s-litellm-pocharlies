Rol: devops · Fecha: 2026-12-12 · Sesión: orca_session_id:e0fb4f49-0948-47bf-b73d-f934a1c76afa · Estado: LISTO

# INFRA-1746 · LiteLLM con respaldo en OVH (parte A)

## Contexto

Hoy litellm (2 réplicas), plan-gateway (2) y litellm-valkey (1) están fijados al nodo
`ubuntu`, el x86 de casa. Si cae el x86 cae LiteLLM y con él Orca, Hermes y todo lo que
lo usa desde OVH. Postgres compartido ya está en OVH. Esta parte A crea la celda OVH en
activo-activo detrás del mismo Service `litellm` (contrato `litellm.litellm.svc:4000`
sin cambio de nombre ni puerto) y la salida a Internet de la celda OVH por casa-egress
con respaldo directo.

## Diseño (dictamen cto, ajustado 12-12 por el coordinador)

1. Dos celdas detrás del mismo Service:
   - Celda casa (`litellm`, `plan-gateway`, `litellm-valkey`): afinidad requerida a
     `topology=lan` + `workload=cpu` + `kubernetes.io/arch=amd64` (hoy solo cumple
     `ubuntu`; nunca Sparks ni plano de control). Deja de fijarse por nombre de host.
   - Celda OVH (`litellm-ovh`, `plan-gateway-ovh`, `litellm-valkey-ovh`): misma imagen y
     mismo ConfigMap; afinidad requerida a `topology In [ovh, remote]` + `workload=cpu`
     (atlantic=ovh, sauvage=remote; los ks5 quedan fuera por `workload=core`),
     antiafinidad por hostname (una réplica en sauvage, otra en atlantic) y PDB.
   - Sin `topology.kubernetes.io/zone`: Longhorn v1.13 (replica-auto-balance
     best-effort) usa esa etiqueta para repartir réplicas y llevaría réplicas al x86
     por la WAN. Las zonas pasan a **INFRA-1754**.
2. Services `litellm` (+ alias `litellm-openrouter`, `litellm-alibaba`,
   `litellm-chatgpt`) y `plan-gateway` con `trafficDistribution: PreferSameZone`
   (GA desde v1.31; clúster v1.36.2+k3s1). **Hoy es inerte** (no hay zonas): el tráfico
   se reparte entre las dos celdas y empezará a preferir la zona del cliente solo
   cuando INFRA-1754 ponga las etiquetas, sin tocar nada más. Selector de los Services
   pasa a selector de igualdad sobre la etiqueta comun de celda
   (`litellm-proxy: "true"`, y `plan-gateway-proxy: "true"` en el gateway) — un
   Service solo admite igualdad (map[string]string; matchExpressions lo rechaza el
   API server, medido en CI con kubeconform). Las plantillas de pod de las dos
   celdas llevan la etiqueta; los Deployments mantienen selectores disjuntos por
   `app`. Los Services que cambian de selector llevan
   `argocd.argoproj.io/sync-wave: "1"` para que ArgoCD los aplique cuando los
   Deployments (ola 0) ya rodaron con la etiqueta y no queden sin endpoints.
3. Una Valkey por celda (caché de afinidad, TTL 1 h, no se comparte entre celdas).
4. Salida a Internet de la celda OVH: Squid `squid-ovh` en el namespace `litellm`, en
   nodos ovh (2 réplicas, antiafinidad), con `cache_peer casa-egress.casa-egress parent
   3128 0 no-query default` (Squid usa el padre primero y cae a directa si el padre
   falla; `prefer_direct` queda off y no hay `never_direct`) y `connect_timeout 10
   seconds` para que una casa inalcanzable no haga esperar 30 s por petición.
   `litellm-ovh` y `plan-gateway-ovh` usan HTTP_PROXY/HTTPS_PROXY hacia él con NO_PROXY
   para lo interno (`.svc`, `cluster.local`, 10.42.0.0/16, 10.43.0.0/16) y la
   tailnet (100.82.219.103, 100.64.0.0/10: los respaldos del Mac salen directos;
   medido: httpx respeta la IP literal, no interpreta las CIDR).
   NetworkPolicy: solo el namespace `litellm` alcanza `squid-ovh:3128`. No se toca
   casa-egress.
5. La celda de casa sigue saliendo directa.
6. Probes: startup y readiness reales sobre `/health/liveliness`, NO
   `/health/readiness` (hace round-trip a Postgres y sacó el pod del Service 9 h el
   2026-07-20 con la inferencia sana; incidente documentado en el manifiesto y sellado
   por `test_probes_point_at_liveliness_never_health`). El requisito del dictamen —«una
   réplica solo recibe tráfico cuando está lista»— lo cumple la readiness actual.
   Desviación del dictamen señalada al coordinador antes de cambiarlo.
7. Sin descheduler y sin readiness que dependa de la otra celda.

## Dependencias

- ~~Etiquetas de zona~~: **ya no**. Desde el cambio de diseño del 12-12 las afinidades
  usan etiquetas que ya existen en vivo (medido con `kubectl get nodes -L`: ubuntu
  lan/cpu/amd64, atlantic ovh/cpu, sauvage remote/cpu). Esta PR no espera ningún
  cambio de etiquetas.
- **k8s-infra#688** (otro worker, en paralelo): la NetworkPolicy de casa-egress debe
  admitir tráfico desde el namespace `litellm`. Solo lo necesita **C4** (el padre
  squid→casa-egress). Sin ella la celda OVH funciona igual (cae a directa) pero con la
  IP de OVH.

## Criterios de aceptación

- [ ] C1: litellm-ovh y plan-gateway-ovh están Ready, una réplica en sauvage y otra en atlantic; la celda de casa sigue en ubuntu.
- [ ] C2: con la celda de casa sin réplicas listas, una petición desde un pod de atlantic a litellm.litellm.svc:4000 con un alias de nube responde 200.
- [ ] C3: mientras la celda de casa vuelve a estar lista, una serie de peticiones desde atlantic no da ningún error.
- [ ] C4: con casa encendida, la salida de litellm-ovh hacia un servicio de eco de IP devuelve la IP pública de casa; con casa-egress inalcanzable devuelve la de OVH, y la petición funciona.
- [ ] C6: las conexiones a Postgres compartido siguen dentro del presupuesto.

C5 («una petición desde un pod de la zona casa la atiende una réplica de casa») **pasa
a INFRA-1754**: sin etiquetas de zona no hay zona casa que medir, y PreferSameZone es
inerte hasta entonces.

## Precheques medidos (12-12)

- sauvage y atlantic: DiskPressure=False, Ready; litellm-ovh pide 2×(150m CPU, 2Gi) y
  plan-gateway-ovh 2×(50m, 128Mi) — holgado sobre el uso actual (sauvage 16 % CPU,
  atlantic 45 %; memoria 48 %/40 %).
- Postgres compartido: max_connections=500, ~330 usadas; usuario `litellm` 25 (2 pods).
  +2 pods OVH ≈ +25 → ~355/500. Dentro de presupuesto; se remide tras el deploy (C6).
- api_base de los modelos locales (Sparks): todos Services del clúster
  (`*.llm.svc.cluster.local`). Las tres entradas `*-mac` usan la tailnet IP del Mac
  (100.82.219.103:8700-8702): no son Sparks, es el respaldo del portátil, sin Service
  posible; se deja y se documenta.
- Bloque `qwen38-flash-next`: no se toca (rama de DGX-2205 en vuelo); su api_base ya es
  Service del clúster.

## Fuera de alcance (parte A)

Segunda pata de casa (traefik-lan, DNS, casa-egress en un segundo nodo casa), parte B.
Zonas reales y PreferSameZone activo: INFRA-1754.
