"""Cambiar sync.py obliga a bumpear la anotacion que reinicia su pod.

POR QUE EXISTE (2026-08-13, ventana RHO backend-sync)
-----------------------------------------------------
El commit 7f8634f retiro cinco alias `qwen36-35b*` del sync. ArgoCD lo aplico y
dijo `Synced / Healthy`. Kubelet refresco el ConfigMap dentro del pod a las 11:08
(se ve en el symlink `/app/..data -> ..2026_08_13_11_08_07...`). Y aun asi los
cinco alias siguieron registrados en LiteLLM DOCE HORAS.

Causa: `main()` del sync es un `while True` + `time.sleep()` sin `importlib.reload`
ni watcher. Python importa el modulo al arrancar y NO lo relee nunca. El fichero
en disco estaba bien; el proceso llevaba desde las 01:37 con el codigo viejo.

`Synced / Healthy` significa "el manifiesto aplicado coincide con git", NO "el
proceso ejecuta ese codigo". La distincion cuesta un dia de depuracion cuando el
sintoma es "el cambio no hace nada" y no hay ningun error en ningun log.

La convencion para forzar el rollout ya existia — la anotacion
`config.k8s.e-dani.com/revision`, con el comentario "The ConfigMap alone does not
restart this pod" al lado — pero dependia de que quien tocara el codigo se
acordara. No sirve: quien hizo el cambio de 7f8634f no se acordo.

Este test lo convierte en mecanico. La anotacion lleva el HASH del contenido del
ConfigMap, asi que cualquier edicion del codigo cambia el hash, cambia la
plantilla del pod, y ArgoCD dispara el rollout solo. Si alguien edita el sync sin
recalcular el hash, esto falla en CI y no en produccion.

Para recalcular tras editar el sync:
    python3 tests/test_configmap_revision_bump_contract.py --fix
"""
import hashlib
import pathlib
import re
import sys

import yaml


MANIFEST = pathlib.Path(__file__).resolve().parents[1] / "k8s" / "manifest.yaml"

# ConfigMap cuyo contenido gobierna un Deployment que NO lo relee en caliente.
#
# 07-09-2026: eran dos. El del sync se fue con `litellm-dgx-backend-sync`, pero el
# mecanismo sigue haciendo falta para `litellm-config`, que monta el hook
# `litellm_strip_params.py` en un proceso que tampoco lo relee.
#
# DGX-621: el Deployment `plan-gateway` importa `session_router.py` de
# `litellm-config` (rueda con el proxy: nunca desfasados) y ademas lleva su propio
# codigo en `plan-gateway-config`. Son TRES parejas (configmap, deployment,
# anotacion, prefijo) y no un dict por configmap: `litellm-config` aparece en dos
# Deployments con la misma anotacion.
# INFRA-1746: las dos celdas montan los MISMO ConfigMaps, asi que las cuatro
# parejas de casa tienen su espejo OVH — editar el hook o el codigo del gateway
# tiene que bumpear tambien los pods de la celda OVH.
VIGILADOS = [
    ("litellm-config", "litellm", "config.k8s.e-dani.com/revision", "config-"),
    ("litellm-config", "plan-gateway", "config.k8s.e-dani.com/revision", "config-"),
    ("plan-gateway-config", "plan-gateway", "plan-gateway/revision", "plan-gateway-"),
    ("litellm-config", "litellm-ovh", "config.k8s.e-dani.com/revision", "config-"),
    ("litellm-config", "plan-gateway-ovh", "config.k8s.e-dani.com/revision", "config-"),
    ("plan-gateway-config", "plan-gateway-ovh", "plan-gateway/revision", "plan-gateway-"),
    # Squid lee su config solo al arrancar (sin `squid -k reconfigure`: pid_filename none).
    ("squid-ovh-conf", "squid-ovh", "config.k8s.e-dani.com/revision", "squid-"),
    ("squid-ovh-conf", "squid-ovh-respaldo", "config.k8s.e-dani.com/revision", "squid-"),
    # INFRA-2046: la reserva es otra celda; el nginx lee su config solo al arrancar.
    ("litellm-config", "litellm-reserva", "config.k8s.e-dani.com/revision", "config-"),
    ("litellm-failover-nginx", "litellm-failover", "config.k8s.e-dani.com/revision", "failover-"),
]


def _docs():
    return [d for d in yaml.safe_load_all(MANIFEST.read_text()) if d]


def _hash_configmap(nombre: str) -> str:
    for doc in _docs():
        if doc.get("kind") == "ConfigMap" and doc["metadata"]["name"] == nombre:
            payload = "".join(
                f"{k}\n{v}" for k, v in sorted((doc.get("data") or {}).items())
            )
            return hashlib.sha256(payload.encode()).hexdigest()[:12]
    raise AssertionError(f"no encuentro el ConfigMap {nombre}")


def _anotacion(deployment: str, clave: str) -> str | None:
    for doc in _docs():
        if doc.get("kind") in ("Deployment", "DaemonSet") and doc["metadata"]["name"] == deployment:
            anot = (
                doc["spec"]["template"]["metadata"].get("annotations") or {}
            )
            return anot.get(clave)
    raise AssertionError(f"no encuentro el Deployment {deployment}")


def test_la_anotacion_lleva_el_hash_del_configmap_que_monta():
    for cm, deployment, clave, prefijo in VIGILADOS:
        esperado = prefijo + _hash_configmap(cm)
        actual = _anotacion(deployment, clave)
        assert actual == esperado, (
            f"{deployment}: la anotacion {clave} dice {actual!r} y el contenido de {cm} "
            f"exige {esperado!r}.\n"
            "El pod NO relee el ConfigMap en caliente: sin bumpear esto, el "
            "cambio se aplica en git, ArgoCD dice Synced/Healthy y el proceso "
            "sigue con el codigo viejo hasta el proximo reinicio.\n"
            "Arreglalo con: python3 tests/test_configmap_revision_bump_contract.py --fix"
        )


def test_el_proxy_sigue_sin_recargar_en_caliente():
    """Si algun dia el proxy releyera su config, este contrato sobra.

    Se comprueba de forma explicita para que, si alguien anade recarga en
    caliente, este test le recuerde que puede retirar la anotacion en vez de
    dejarla como ceremonia perpetua.
    """
    for doc in _docs():
        if doc.get("kind") == "ConfigMap" and doc["metadata"]["name"] == "litellm-config":
            codigo = "".join((doc.get("data") or {}).values())
            break
    else:
        raise AssertionError("no encuentro el ConfigMap litellm-config")

    recarga = [m for m in ("importlib.reload", "inotify", "watchdog.observers") if m in codigo]
    assert not recarga, (
        f"el proxy ya recarga en caliente ({recarga}): revisa si la anotacion "
        "config.k8s.e-dani.com/revision y este test siguen haciendo falta"
    )


def _fix() -> int:
    texto = MANIFEST.read_text()
    for cm, deployment, clave, prefijo in VIGILADOS:
        esperado = prefijo + _hash_configmap(cm)
        actual = _anotacion(deployment, clave)
        if actual == esperado:
            print(f"  {deployment} {clave}: ya esta en {esperado}")
            continue
        # Dos Deployments comparten el mismo valor viejo: se sustituye dentro del
        # documento del Deployment pedido, no la primera aparicion del fichero.
        inicio = re.search(
            r"^kind: (?:Deployment|DaemonSet)\nmetadata:\n(?:  namespace: \S+\n)?  name: " + re.escape(deployment) + r"\n",
            texto, re.M,
        )
        assert inicio, f"no encuentro el Deployment {deployment} en el texto"
        patron = re.compile(re.escape(clave) + r":\s*" + re.escape(str(actual)))
        m = patron.search(texto, inicio.end())
        assert m, f"no pude sustituir la anotacion {clave} de {deployment}"
        texto = texto[: m.start()] + f"{clave}: {esperado}" + texto[m.end():]
        print(f"  {deployment} {clave}: {actual} -> {esperado}")
    MANIFEST.write_text(texto)
    return 0


if __name__ == "__main__":
    if "--fix" in sys.argv:
        raise SystemExit(_fix())
    print(__doc__)
