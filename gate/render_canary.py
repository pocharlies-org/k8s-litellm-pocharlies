"""Renderiza el canario de gate-imagen con la imagen y el litellm-config de un arbol del repo.

    python3 gate/render_canary.py --repo . --out /tmp/canary      # escribe k8s-canary/*.yaml
    python3 gate/render_canary.py --repo . --base-ref origin/main --changed   # imprime true|false

La plantilla es k8s-canary/canary.yaml. Salen dos ficheros para la rama `gate/canary`:
el Deployment con la imagen del Deployment `litellm` del arbol y la anotacion
`gate.k8s.e-dani.com/render` (hash de imagen + config + plantilla, la espera de la CI la lee), y el
ConfigMap `litellm-canary-config`, copia exacta de `litellm-config`. Asi el canario corre
el MISMO par imagen+config que el PR quiere llevar a produccion.
"""
import argparse
import hashlib
import json
import pathlib
import subprocess
import sys

import yaml

RENDER_ANNOTATION = "gate.k8s.e-dani.com/render"


def _docs(text):
    return [d for d in yaml.safe_load_all(text) if d]


def _named(docs, kind, name):
    for doc in docs:
        if doc.get("kind") == kind and doc["metadata"]["name"] == name:
            return doc
    raise SystemExit(f"no encuentro {kind}/{name}")


def _container(deploy, name="litellm"):
    for container in deploy["spec"]["template"]["spec"]["containers"]:
        if container["name"] == name:
            return container
    raise SystemExit(f"{deploy['metadata']['name']} sin contenedor {name}")


def production(manifest_text):
    """(imagen del proxy, data de litellm-config) de un k8s/manifest.yaml."""
    docs = _docs(manifest_text)
    image = _container(_named(docs, "Deployment", "litellm"))["image"]
    return image, _named(docs, "ConfigMap", "litellm-config")["data"]


def render_id(image, config, template):
    # La plantilla entra en el hash: si solo cambia ella (#454, 14-12), la espera pasaba con el
    # pod viejo y ArgoCD recreaba el canario a mitad de la matriz.
    blob = json.dumps({"image": image, "config": config, "template": template}, sort_keys=True).encode()
    return hashlib.sha256(blob).hexdigest()[:16]


def render(repo, out):
    repo = pathlib.Path(repo)
    image, config = production((repo / "k8s/manifest.yaml").read_text())
    template = _docs((repo / "k8s-canary/canary.yaml").read_text())
    deploy = _named(template, "Deployment", "litellm-canary")
    rid = render_id(image, config, template)  # antes de tocar la plantilla: la imagen ya va aparte
    _container(deploy)["image"] = image
    deploy["spec"]["template"]["metadata"].setdefault("annotations", {})[RENDER_ANNOTATION] = rid
    configmap = {
        "apiVersion": "v1", "kind": "ConfigMap",
        "metadata": {"name": "litellm-canary-config", "namespace": "litellm-canary", "labels": {"app": "litellm-canary"}},
        "data": config,
    }
    target = pathlib.Path(out) / "k8s-canary"
    target.mkdir(parents=True, exist_ok=True)
    (target / "canary.yaml").write_text(yaml.safe_dump_all(template, sort_keys=False, width=1000))
    (target / "configmap.yaml").write_text(yaml.safe_dump(configmap, sort_keys=False, width=1000))
    return image, rid


def changed(repo, base_ref):
    """True si el PR cambia la imagen del proxy respecto a la rama base."""
    base = subprocess.run(["git", "-C", str(repo), "show", f"{base_ref}:k8s/manifest.yaml"],
                          check=True, capture_output=True, text=True).stdout
    head = (pathlib.Path(repo) / "k8s/manifest.yaml").read_text()
    return production(base)[0] != production(head)[0]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=".")
    ap.add_argument("--out")
    ap.add_argument("--base-ref")
    ap.add_argument("--changed", action="store_true")
    args = ap.parse_args()
    if args.changed:
        print("true" if changed(args.repo, args.base_ref) else "false")
        return
    if not args.out:
        sys.exit("--out o --changed")
    image, rid = render(args.repo, args.out)
    print(f"image={image}")
    print(f"render={rid}")


if __name__ == "__main__":
    main()
