"""Un rollout completo de LiteLLM cabe en el connectionLimit del rol `litellm`.

POR QUE EXISTE (INFRA-1783, 14-12-2026). Con la base 1.115 `database_connection_pool_limit`
es el total del pod (Prisma + pool Rust, `litellm/proxy/db/connection_budget.py`). El rol
`litellm` de postgres-shared tiene connectionLimit 100 (k8s-infra
`databases/postgres-shared/cluster.yaml`, SC-6824: protege al resto de tenants en una
saturacion). El 14-12, con el tope a 25 y casa + OVH + canario rodando a la vez, el pod de
surge murio 7 veces en la migracion con «too many connections for role "litellm"» y el
rollout se alargo. Nadie lo vio en el diff porque la cuenta cruza tres Deployments y otro repo.

La cuenta: pods vivos a la vez en el peor momento del rollout (replicas + surge de cada
Deployment que entra con el rol) x tope por pod + lo que ya usa el dashboard de
control-nexus con el mismo rol + margen para la migracion de Prisma al arrancar. Los pods que
drenan no cuentan: sin trafico nuevo sus conexiones ociosas caen a los 60 s
(`DEFAULT_MAX_IDLE_CONNECTION_LIFETIME`).
"""
import math
from pathlib import Path

import yaml

from manifest_docs import config_data

ROOT = Path(__file__).resolve().parents[1]
# k8s-canary/: el canario permanente usa el mismo rol (su BD litellm_canary vive en el mismo cluster).
MANIFESTS = sorted((ROOT / "k8s").glob("*.yaml")) + sorted((ROOT / "k8s-canary").glob("*.yaml"))

# k8s-infra databases/postgres-shared/cluster.yaml, rol `litellm`. Si alli cambia, aqui tambien.
ROLE_CONNECTION_LIMIT = 130  # INFRA-2046: 100 otra vez al retirar litellm-ovh
# dgx-dashboard worker/productor/backend (control-nexus) con el mismo rol: 9 medidas el 14-12.
OTHER_CONSUMERS = 10
# Schema engine de `prisma migrate` en el arranque de cada pod nuevo.
MIGRATION_HEADROOM = 4


def _deployments_with_litellm_role():
    for path in MANIFESTS:
        for doc in yaml.safe_load_all(path.read_text()):
            if not doc or doc.get("kind") != "Deployment":
                continue
            for container in doc["spec"]["template"]["spec"].get("containers", []):
                env = {e["name"]: e for e in container.get("env", [])}
                user = env.get("_DBUSER", {}).get("valueFrom", {}).get("secretKeyRef", {})
                if "DATABASE_URL" in env and user.get("name") == "litellm-postgres-creds":
                    yield doc
                    break


def _peak_pods(deploy):
    spec = deploy["spec"]
    replicas = spec.get("replicas", 1)
    strategy = spec.get("strategy", {"type": "RollingUpdate"})
    if strategy.get("type") == "Recreate":
        return replicas
    surge = strategy.get("rollingUpdate", {}).get("maxSurge", "25%")
    if isinstance(surge, str):
        surge = math.ceil(replicas * int(surge.rstrip("%")) / 100)
    return replicas + surge


def _pool_limit():
    config = yaml.safe_load(config_data()["config.yaml"])
    return int(config["general_settings"]["database_connection_pool_limit"])


def test_the_role_users_are_the_proxy_cells_and_the_canary():
    names = {d["metadata"]["name"] for d in _deployments_with_litellm_role()}
    assert {"litellm", "litellm-ovh", "litellm-reserva", "litellm-canary"} <= names, names


def test_a_full_rollout_fits_the_role_connection_limit():
    deployments = list(_deployments_with_litellm_role())
    peak = sum(_peak_pods(d) for d in deployments)
    pool = _pool_limit()
    budget = peak * pool + OTHER_CONSUMERS + MIGRATION_HEADROOM
    detail = ", ".join(f"{d['metadata']['name']}={_peak_pods(d)}" for d in deployments)
    assert budget <= ROLE_CONNECTION_LIMIT, (
        f"{peak} pods en el pico del rollout ({detail}) x {pool} + {OTHER_CONSUMERS} + "
        f"{MIGRATION_HEADROOM} = {budget} > connectionLimit {ROLE_CONNECTION_LIMIT} del rol litellm: "
        "el pod de surge muere en la migracion con «too many connections». Baja "
        "database_connection_pool_limit, quita surge al canario o sube el limite en k8s-infra")
