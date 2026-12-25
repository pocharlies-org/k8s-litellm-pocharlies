"""INFRA-1746: la celda OVH es un espejo de la de casa, no un segundo producto.

POR QUE EXISTE. El contrato es `litellm.litellm.svc:4000` y lo consumen Orca,
Hermes y media compañía. La celda OVH (`litellm-ovh`, `plan-gateway-ovh`,
`litellm-valkey-ovh`) nace detras del MISMO Service, con la MISMA imagen y el
MISMO ConfigMap. Dos Deployment copiados a mano divergen en cuanto alguien
arregla uno: el proxy de casa recibe el fix y el de OVH sigue con el bug, y
eso solo se ve cuando el trafico cae en la celda olvidada. Este test cierra la
deriva: cualquier diferencia de entorno entre celdas tiene que estar declarada
aqui, y lo demas tiene que ser identico.

Las etiquetas son las que el clúster pone en vivo (`topology`=lan|ovh|remote,
`workload`=cpu|gpu|core), NO `topology.kubernetes.io/zone`: Longhorn v1.13 usa
esa etiqueta para repartir replicas y meter al x86 en una "zona casa" habria
tentado replicas de volumen por la WAN. Las zonas llegan con INFRA-1754; los
Services ya llevan `trafficDistribution: PreferSameZone`, que hoy es inerte
(no hay zonas) y entonces empieza a decidir.
"""
import pytest

from manifest_docs import docs, named


DOCS = docs()


def _spec(name):
    return named("Deployment", name)["spec"]["template"]["spec"]


def _terms(name):
    return (_spec(name)["affinity"]["nodeAffinity"]
            ["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"])


OVH_TERMS = [{"matchExpressions": [
    {"key": "topology", "operator": "In", "values": ["ovh", "remote"]},
    {"key": "workload", "operator": "In", "values": ["cpu"]},
]}]

CASA_TERMS = [{"matchExpressions": [
    {"key": "topology", "operator": "In", "values": ["lan"]},
    {"key": "workload", "operator": "In", "values": ["cpu"]},
    {"key": "kubernetes.io/arch", "operator": "In", "values": ["amd64"]},
]}]

# Services que enrutan trafico de inferencia/gateway: cada uno lleva a las dos
# celdas por etiqueta comun y prefiere la zona del cliente (inerte hasta
# INFRA-1754). Un Service solo admite selectores de igualdad
# (spec.selector = map[string]string: matchExpressions lo rechaza el API
# server, medido en CI con kubeconform), de ahi la etiqueta de celda en las
# plantillas de pod.
CELL_LABEL = {"litellm": "litellm-proxy", "plan-gateway": "plan-gateway-proxy"}
ROUTED = ["litellm", "litellm-openrouter", "litellm-alibaba", "litellm-chatgpt",
          "plan-gateway"]


def test_plan_gateway_cubre_las_dos_celdas_y_prefiere_zona():
    spec = named("Service", "plan-gateway")["spec"]
    assert spec["selector"] == {CELL_LABEL["plan-gateway"]: "true"}
    assert spec["trafficDistribution"] == "PreferSameZone"


@pytest.mark.parametrize("svc", [s for s in ROUTED if s != "plan-gateway"])
def test_las_entradas_de_litellm_van_al_nginx(svc):
    """INFRA-2046: ningun Service de entrada elige pods LiteLLM; si no, los masters recibirian trafico con x86 sano."""
    spec = named("Service", svc)["spec"]
    assert spec["selector"] == {"app": "litellm-failover"}
    assert spec["trafficDistribution"] == "PreferSameNode"


@pytest.mark.parametrize("dep,label", [("litellm", "litellm-proxy"),
                                       ("litellm-ovh", "litellm-proxy"),
                                       ("plan-gateway", "plan-gateway-proxy"),
                                       ("plan-gateway-ovh", "plan-gateway-proxy")])
def test_las_plantillas_llevan_la_etiqueta_comun(dep, label):
    """El selector de igualdad del Service solo ve pods con la etiqueta.

    Si una plantilla la pierde, sus pods desaparecen del Service en silencio:
    la celda sigue Ready y el Service no la enruta.
    """
    labels = named("Deployment", dep)["spec"]["template"]["metadata"]["labels"]
    assert labels.get(label) == "true"
    # y el selector del Deployment sigue siendo disjunto (por app, no por la
    # etiqueta comun: dos Deployments con selectores solapados se disputan pods)
    assert named("Deployment", dep)["spec"]["selector"]["matchLabels"] == {"app": dep}


@pytest.mark.parametrize("svc", ROUTED + ["litellm-active-peers"])
def test_services_que_cambian_de_selector_van_en_sync_wave_uno(svc):
    """Ola 1: ArgoCD los aplica cuando los Deployments (ola 0) ya rodaron con
    la etiqueta comun. Si el Service cambiara de selector antes, se quedaria
    sin endpoints mientras se renuevan los pods de casa."""
    ann = named("Service", svc)["metadata"].get("annotations") or {}
    assert ann.get("argocd.argoproj.io/sync-wave") == "1"


def test_los_pares_son_todas_las_celdas():
    assert named("Service", "litellm-active-peers")["spec"]["selector"] == {"litellm-celda": "true"}
    for dep in ("litellm", "litellm-ovh", "litellm-reserva"):
        assert named("Deployment", dep)["spec"]["template"]["metadata"]["labels"]["litellm-celda"] == "true"


def test_el_headless_de_pares_no_prefiere_zona():
    # La vista de peticiones activas se agrega de TODAS las celdas: preferir
    # zona aqui ocultaria las peticiones de la otra celda al rate-limit.
    spec = named("Service", "litellm-active-peers")["spec"]
    assert "trafficDistribution" not in spec


def test_celda_ovh_al_nodo_cpu_y_repartida():
    for dep in ("litellm-ovh", "plan-gateway-ovh"):
        assert _terms(dep) == OVH_TERMS, (
            f"{dep}: la celda OVH va a topology=ovh|remote + workload=cpu; los "
            "ks5 (workload=core) y los Sparks no son elegibles")
        spread = _spec(dep)["topologySpreadConstraints"]
        assert [s["topologyKey"] for s in spread] == ["kubernetes.io/hostname"]
    # INFRA-2046: 2 mientras convive con casa (4 procesos entre las dos).
    assert named("Deployment", "litellm-ovh")["spec"]["replicas"] == 2
    assert named("Deployment", "plan-gateway-ovh")["spec"]["replicas"] == 2


def test_casa_enciende_antes_de_que_ovh_baje():
    """INFRA-2046: casa (ola 2) esta Ready antes de que litellm-ovh (ola 3) baje de 4 a 2. El resto de la
    casa sigue apagado y la Valkey `litellm-valkey`, contrato para router y paneles, la sirve la de OVH."""
    wave = lambda d: named("Deployment", d)["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"]
    assert named("Deployment", "litellm")["spec"]["replicas"] == 2
    assert (wave("litellm"), wave("litellm-ovh")) == ("2", "3")
    for dep in ("plan-gateway", "litellm-valkey"):
        assert named("Deployment", dep)["spec"]["replicas"] == 0
    svc = named("Service", "litellm-valkey")
    assert svc["spec"]["selector"] == {"app": "litellm-valkey-ovh"}
    assert svc["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"] == "1"


def test_la_celda_de_casa_sigue_sin_pinar_por_host():
    # El pin `kubernetes.io/hostname: ubuntu` murio con INFRA-1746: casa se
    # declara por etiquetas (hoy solo ubuntu cumple topology=lan+cpu+amd64).
    for dep in ("litellm", "plan-gateway", "litellm-valkey"):
        assert _terms(dep) == CASA_TERMS


def test_squid_ovh_no_depende_de_un_nodo_y_sale_por_atlantic():
    # INFRA-1939: una replica en atlantic y otra fuera. La de fuera encadena
    # casa -> atlantic -> directa, para que con casa caida la IP siga siendo la
    # de atlantic (Dani 13-12) y la suya solo se vea sin atlantic.
    atl, resp = _spec("squid-ovh"), _spec("squid-ovh-respaldo")
    assert atl["nodeSelector"] == {"kubernetes.io/hostname": "atlantic"}
    term, = resp["affinity"]["nodeAffinity"][
        "requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]
    assert {"key": "kubernetes.io/hostname", "operator": "NotIn",
            "values": ["atlantic"]} in term["matchExpressions"]

    labels = lambda d: named("Deployment", d)["spec"]["template"]["metadata"]["labels"]
    front = named("Service", "squid-ovh")["spec"]["selector"].items()
    assert front <= labels("squid-ovh").items() and front <= labels("squid-ovh-respaldo").items()
    peer = named("Service", "squid-ovh-atlantic")["spec"]["selector"].items()
    assert peer <= labels("squid-ovh").items() and not peer <= labels("squid-ovh-respaldo").items()

    assert atl["containers"][0]["command"][-1] == "/etc/squid-conf/squid.conf"
    assert resp["containers"][0]["command"][-1] == "/etc/squid-conf/respaldo.conf"
    assert named("ConfigMap", "squid-ovh-conf")["data"]["respaldo.conf"].splitlines() == [
        "include /etc/squid-conf/squid.conf",
        "cache_peer squid-ovh-atlantic.litellm.svc.cluster.local parent 3128 0 no-query",
    ]
    same = lambda s: {k: v for k, v in s["containers"][0].items() if k != "command"}
    assert same(atl) == same(resp)
    # Sin corte al rotar o perder una replica: la red programa altas y bajas tarde
    # (atlantic: 34 s medidos en una baja), asi que el alta espera y la baja sigue escuchando.
    for spec in (atl, resp):
        c = spec["containers"][0]
        drain = c["lifecycle"]["preStop"]["sleep"]["seconds"]
        assert drain >= 60 and c["readinessProbe"]["initialDelaySeconds"] >= 15
        assert spec["terminationGracePeriodSeconds"] >= drain + 30  # shutdown_lifetime de squid


def test_misma_imagen_en_las_dos_celdas():
    for casa, ovh in (("litellm", "litellm-ovh"), ("plan-gateway", "plan-gateway-ovh")):
        img = lambda d: _spec(d)["containers"][0]["image"]
        assert img(casa) == img(ovh), (
            f"{ovh} con otra imagen que {casa}: dos versiones del proxy "
            "sirviendo el mismo Service es el incidente de coherencia")


# Diferencias de entorno DECLARADAS entre celdas. Todo lo demas tiene que
# coincidir exacto (guarda de deriva).
LITELLM_DIFF_VALUES = {"SESSION_ROUTER_REDIS_URL"}  # cada celda, su Valkey
PROXY_VARS = {"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"}  # salida por squid-ovh


@pytest.mark.parametrize("casa,ovh", [("litellm", "litellm-ovh"),
                                      ("plan-gateway", "plan-gateway-ovh")])
def test_sin_deriva_de_entorno_entre_celdas(casa, ovh):
    def env(name):
        return {e["name"]: e for e in _spec(name)["containers"][0]["env"]}
    c, o = env(casa), env(ovh)
    assert set(o) - set(c) == PROXY_VARS, (
        f"{ovh}: las unicas variables nuevas que admite es la salida por "
        f"squid-ovh ({sorted(PROXY_VARS)})")
    assert set(c) - set(o) == set()
    diff = {k for k in c if k in o and c[k] != o[k]}
    allowed = LITELLM_DIFF_VALUES if casa == "litellm" else set()
    assert diff == allowed, (
        f"{ovh} y {casa} difieren en {sorted(diff - allowed)} sin declararlo "
        "aqui: o es deriva (arreglala) o es una diferencia de celda legitima "
        "(declara el por qué aquí)")
    # Y la de la Valkey apunta de verdad a la Valkey de su celda.
    if casa == "litellm":
        assert "litellm-valkey-ovh" in o["SESSION_ROUTER_REDIS_URL"]["value"]


def test_la_reserva_no_deriva_de_casa():
    """INFRA-2046: la reserva de los masters es la casa mas la salida por squid-ovh; misma imagen, misma Valkey."""
    env = lambda d: {e["name"]: e for e in _spec(d)["containers"][0]["env"]}
    casa, reserva = env("litellm"), env("litellm-reserva")
    assert set(reserva) - set(casa) == PROXY_VARS
    assert {k for k in casa if casa[k] != reserva.get(k)} == set()
    assert [c["image"] for c in _spec("litellm")["containers"]] == [c["image"] for c in _spec("litellm-reserva")["containers"]]


def test_pdb_de_la_celda_ovh():
    for pdb in ("litellm-ovh", "plan-gateway-ovh"):
        spec = named("PodDisruptionBudget", pdb)["spec"]
        assert "minAvailable" not in spec
        assert spec["maxUnavailable"] == 1


def test_squid_ovh_es_padre_con_respaldo_directo():
    conf = named("ConfigMap", "squid-ovh-conf")["data"]["squid.conf"]
    assert ("cache_peer casa-egress.casa-egress.svc.cluster.local parent 3128 0 "
            "no-query default") in conf, (
        "sin el padre `default` la salida de la celda OVH no pasa por casa (C4); "
        "y sin FQDN no resuelve: el resolver de Squid no usa los search domains")
    assert "nonhierarchical_direct off" in conf, (
        "con el default (on) todo CONNECT, o sea todo HTTPS, sale directo y el "
        "padre no se usa nunca")
    assert "minimum_direct_rtt 0" in conf and "minimum_direct_hops 0" in conf, (
        "con los defaults, un fallo del padre deja en netdb el RTT al destino y "
        "desde entonces todo sale directo aunque casa este viva")
    assert "never_direct" not in conf, (
        "never_direct mataria el respaldo: con casa caída la celda OVH se "
        "quedaria sin salida (C4 pide que funcione con la IP de OVH)")
    assert "prefer_direct" not in conf, (
        "prefer_direct invertiria la prioridad: saldria directa y la identidad "
        "seria la IP de OVH aunque casa este viva")
    assert "connect_timeout" in conf, (
        "sin timeout corto, una casa inalcanzable (no rechazada) hace esperar "
        "los 30 s por defecto en cada peticion")


OVH_DEPS = ("litellm-ovh", "plan-gateway-ovh", "litellm-valkey-ovh")


def test_la_celda_ovh_rota_sin_surge():
    # Con 2 replicas, 2 nodos elegibles (atlantic, sauvage) y antiafinidad
    # requerida por hostname no hay nodo libre para el pod de surge: maxSurge 1
    # (o el 25% por defecto, que con 2 replicas redondea a 1) atasca el
    # rollout para siempre — el viejo no se retira y el de mas no cabe
    # (medido en vivo el 2026-12-13: litellm-ovh bloqueado desde las 00:35Z).
    # maxSurge 0 + maxUnavailable 1 libera un nodo y luego programa el nuevo;
    # mientras rota, la celda de casa sigue sirviendo detras del mismo Service.
    for dep in OVH_DEPS:
        spec = named("Deployment", dep)["spec"]
        required = _spec(dep).get("affinity", {}).get("podAntiAffinity", {}).get(
            "requiredDuringSchedulingIgnoredDuringExecution")
        if not required:
            continue
        ru = spec["strategy"]["rollingUpdate"]
        assert ru["maxSurge"] == 0 and ru["maxUnavailable"] == 1, (
            f"{dep}: con antiafinidad requerida por hostname y dos unicos "
            "nodos elegibles, cualquier surge atasca el rollout; la unica "
            "estrategia que avanza es maxSurge 0 / maxUnavailable 1")


@pytest.mark.parametrize("dep", ["litellm-ovh", "plan-gateway-ovh"])
def test_los_proxies_ovh_ruedan_con_surge_y_reparto_por_revision(dep):
    # INFRA-1783 (14-12): con maxSurge 0 el pod nuevo esperaba a que el viejo drenase
    # (720 s en litellm-ovh) porque la antiafinidad cuenta los pods en Terminating; la
    # celda tardo 40+ min y sirvio 1.106 y 1.115 a la vez. El reparto por host va ahora
    # en un topologySpread con matchLabelKeys=pod-template-hash: solo cuenta los pods de
    # la misma revision, asi que el de surge cabe con los dos nodos ocupados por viejos
    # y en regimen sigue habiendo una replica por nodo. Quitar matchLabelKeys revive el
    # candado del 14-08 (surge + DoNotSchedule contando los viejos = rollout muerto).
    spec = _spec(dep)
    assert "podAntiAffinity" not in spec.get("affinity", {}), (
        f"{dep}: la antiafinidad requerida cuenta los pods que drenan y deja el surge Pending")
    (spread,) = spec["topologySpreadConstraints"]
    assert spread["maxSkew"] == 1
    assert spread["whenUnsatisfiable"] == "DoNotSchedule"
    assert spread["labelSelector"] == {"matchLabels": {"app": dep}}
    assert spread["matchLabelKeys"] == ["pod-template-hash"], (
        f"{dep}: sin matchLabelKeys el spread cuenta los pods viejos y el surge no cabe")
    ru = named("Deployment", dep)["spec"]["strategy"]["rollingUpdate"]
    assert ru["maxSurge"] == 1, f"{dep}: sin surge cada replica espera el drenaje de la anterior"
    # atlantic va al 99 % de CPU pedida: el pod nuevo que el reparto le asigna solo cabe
    # cuando se va el viejo. Con maxUnavailable 0 el controlador nunca lo retira (medido
    # 14-12 08:56Z, rollout muerto con los viejos aun con antiafinidad).
    assert ru["maxUnavailable"] == 1, (
        f"{dep}: con maxUnavailable 0 y un nodo sin hueco el rollout no termina nunca")


def test_lo_que_puede_ir_a_salvage_tolera_el_taint_edge():
    # sauvage (topology=remote) lleva el taint role=edge:NoSchedule: lo que
    # puede ir ahi tiene que tolerarlo o su replica se queda Pending eterna
    for dep in (*OVH_DEPS, "squid-ovh-respaldo"):
        values = {v for t in _terms(dep)[0]["matchExpressions"]
                  if t["key"] == "topology" for v in t["values"]}
        if "remote" not in values:
            continue
        tol = {(t.get("key"), t.get("effect")) for t in _spec(dep).get("tolerations", [])}
        assert ("role", "NoSchedule") in tol, (
            f"{dep}: puede ir a sauvage (topology incluye remote) y no "
            "tolera role=edge:NoSchedule; su replica en sauvage no arranca")


def test_squid_ovh_solo_alcanzable_desde_litellm():
    np = named("NetworkPolicy", "squid-ovh")["spec"]
    assert np["podSelector"] == {"matchLabels": {"app": "squid-ovh"}}
    [rule] = np["ingress"]
    assert rule["from"] == [{"namespaceSelector": {
        "matchLabels": {"kubernetes.io/metadata.name": "litellm"}}}]


def test_la_celda_ovh_tiene_cpu_reservada_para_no_quedarse_sin_valkey():
    """INFRA-1988: en un nodo saturado el request es el peso de CPU. Con 150m el proxy y con 50m la
    Valkey no se planificaban a tiempo, los topes de Orca caducaban y pasaban sin contar."""
    proxy = next(c for c in named("Deployment", "litellm-ovh")["spec"]["template"]["spec"]["containers"]
                 if c["name"] == "litellm")
    valkey = named("Deployment", "litellm-valkey-ovh")["spec"]["template"]["spec"]
    assert proxy["resources"]["requests"]["cpu"] == "400m"
    assert valkey["containers"][0]["resources"]["requests"]["cpu"] == "250m"
