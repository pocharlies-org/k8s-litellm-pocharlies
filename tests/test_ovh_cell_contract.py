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

# Services que enrutan trafico de inferencia/gateway: los dos llevan a las dos
# celdas y prefieren la zona del cliente (inerte hasta INFRA-1754).
ROUTED = ["litellm", "litellm-openrouter", "litellm-alibaba", "litellm-chatgpt",
          "plan-gateway"]


@pytest.mark.parametrize("svc", ROUTED)
def test_services_cubren_las_dos_celdas_y_prefieren_zona(svc):
    spec = named("Service", svc)["spec"]
    values = spec["selector"]["matchExpressions"][0]["values"]
    assert set(values) in ({"litellm", "litellm-ovh"},
                           {"plan-gateway", "plan-gateway-ovh"})
    assert spec["trafficDistribution"] == "PreferSameZone", (
        "sin PreferSameZone, cuando INFRA-1754 ponga zonas el reparto seguiria "
        "cruzando la WAN; con el manifest.yaml ya preparado, no hay que tocar "
        "nada mas para activarlo")


def test_el_headless_de_pares_no_prefiere_zona():
    # La vista de peticiones activas se agrega de TODAS las celdas: preferir
    # zona aqui ocultaria las peticiones de la otra celda al rate-limit.
    spec = named("Service", "litellm-active-peers")["spec"]
    assert "trafficDistribution" not in spec


def test_celda_ovh_al_nodo_cpu_y_repartida():
    for dep in ("litellm-ovh", "plan-gateway-ovh", "squid-ovh"):
        assert _terms(dep) == OVH_TERMS, (
            f"{dep}: la celda OVH va a topology=ovh|remote + workload=cpu; los "
            "ks5 (workload=core) y los Sparks no son elegibles")
        anti = _spec(dep)["affinity"]["podAntiAffinity"][
            "requiredDuringSchedulingIgnoredDuringExecution"]
        assert anti[0]["topologyKey"] == "kubernetes.io/hostname"
        assert named("Deployment", dep)["spec"]["replicas"] == 2


def test_la_celda_de_casa_sigue_sin_pinar_por_host():
    # El pin `kubernetes.io/hostname: ubuntu` murio con INFRA-1746: casa se
    # declara por etiquetas (hoy solo ubuntu cumple topology=lan+cpu+amd64).
    for dep in ("litellm", "plan-gateway", "litellm-valkey"):
        assert _terms(dep) == CASA_TERMS
    # squid-ovh no es casa: sale por su nodo.
    assert _terms("squid-ovh") == OVH_TERMS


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


def test_pdb_de_la_celda_ovh():
    for pdb in ("litellm-ovh", "plan-gateway-ovh"):
        spec = named("PodDisruptionBudget", pdb)["spec"]
        assert "minAvailable" not in spec
        assert spec["maxUnavailable"] == 1


def test_squid_ovh_es_padre_con_respaldo_directo():
    conf = named("ConfigMap", "squid-ovh-conf")["data"]["squid.conf"]
    assert "cache_peer casa-egress.casa-egress parent 3128 0 no-query default" in conf, (
        "sin el padre `default` la salida de la celda OVH no pasa por casa (C4)")
    assert "never_direct" not in conf, (
        "never_direct mataria el respaldo: con casa caída la celda OVH se "
        "quedaria sin salida (C4 pide que funcione con la IP de OVH)")
    assert "prefer_direct" not in conf, (
        "prefer_direct invertiria la prioridad: saldria directa y la identidad "
        "seria la IP de OVH aunque casa este viva")
    assert "connect_timeout" in conf, (
        "sin timeout corto, una casa inalcanzable (no rechazada) hace esperar "
        "los 30 s por defecto en cada peticion")


def test_squid_ovh_solo_alcanzable_desde_litellm():
    np = named("NetworkPolicy", "squid-ovh")["spec"]
    assert np["podSelector"] == {"matchLabels": {"app": "squid-ovh"}}
    [rule] = np["ingress"]
    assert rule["from"] == [{"namespaceSelector": {
        "matchLabels": {"kubernetes.io/metadata.name": "litellm"}}}]
