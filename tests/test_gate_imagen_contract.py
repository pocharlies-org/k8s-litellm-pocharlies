"""gate-imagen (INFRA-1783): el canario corre el par imagen+config del arbol y nunca recibe trafico real.

Si el render se equivoca de imagen o de config, la puerta mide otra cosa que lo que va a produccion
y su verde no vale nada. Si el canario lleva `litellm-proxy`, entra en el Service `litellm` y los
clientes reales caen en el candidato.
"""
import importlib.util
import pathlib

import yaml

from manifest_docs import config_data, named

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "gate" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


render_canary = _load("render_canary")
run_gate = _load("run_gate")


def _rendered(tmp_path):
    render_canary.render(ROOT, tmp_path)
    out = tmp_path / "k8s-canary"
    docs = [d for d in yaml.safe_load_all((out / "canary.yaml").read_text()) if d]
    deploy = next(d for d in docs if d["kind"] == "Deployment")
    return deploy, yaml.safe_load((out / "configmap.yaml").read_text())


def test_the_canary_runs_the_production_image_and_config_of_the_tree(tmp_path):
    deploy, configmap = _rendered(tmp_path)
    prod = named("Deployment", "litellm")["spec"]["template"]["spec"]["containers"]
    canary = deploy["spec"]["template"]["spec"]["containers"]
    image = lambda cs: next(c["image"] for c in cs if c["name"] == "litellm")
    assert image(canary) == image(prod)
    assert configmap["metadata"]["name"] == "litellm-canary-config"
    assert configmap["data"] == config_data()
    volumes = {v["name"]: v for v in deploy["spec"]["template"]["spec"]["volumes"]}
    assert volumes["config"]["configMap"]["name"] == "litellm-canary-config"


def test_the_canary_never_joins_the_production_service(tmp_path):
    deploy, _ = _rendered(tmp_path)
    assert "litellm-proxy" not in deploy["spec"]["template"]["metadata"]["labels"]
    assert deploy["spec"]["strategy"]["type"] == "Recreate"


def test_the_render_id_follows_image_config_and_template(tmp_path):
    deploy, _ = _rendered(tmp_path)
    rid = deploy["spec"]["template"]["metadata"]["annotations"][render_canary.RENDER_ANNOTATION]
    image, config = render_canary.production((ROOT / "k8s/manifest.yaml").read_text())
    template = render_canary._docs((ROOT / "k8s-canary/canary.yaml").read_text())
    assert rid == render_canary.render_id(image, config, template)
    assert rid != render_canary.render_id(image, {**config, "config.yaml": config["config.yaml"] + "\n"}, template)
    # Solo la plantilla cambia (#454): el id tambien, o la espera pasa con el pod viejo.
    deploy_t = render_canary._named(template, "Deployment", "litellm-canary")
    deploy_t["spec"]["template"]["spec"]["terminationGracePeriodSeconds"] = 31
    assert rid != render_canary.render_id(image, config, template)


def test_the_render_id_holds_when_the_pr_changes_the_image(tmp_path):
    # El gate existe para los PR que cambian la imagen (#451): el id no puede depender de
    # que la imagen de la plantilla coincida con la de produccion.
    repo = tmp_path / "repo"
    (repo / "k8s").mkdir(parents=True)
    (repo / "k8s-canary").mkdir()
    image, config = render_canary.production((ROOT / "k8s/manifest.yaml").read_text())
    new = "harbor.lan.e-dani.com/homelab/litellm@sha256:" + "0" * 64
    (repo / "k8s/manifest.yaml").write_text((ROOT / "k8s/manifest.yaml").read_text().replace(image, new))
    (repo / "k8s-canary/canary.yaml").write_text((ROOT / "k8s-canary/canary.yaml").read_text())
    got_image, rid = render_canary.render(repo, tmp_path / "out")
    template = render_canary._docs((ROOT / "k8s-canary/canary.yaml").read_text())
    assert got_image == new
    assert rid == render_canary.render_id(new, config, template)


def test_a_regression_is_only_what_production_passes_and_the_candidate_fails():
    case = run_gate.Case("claude", "qwen38-flash-next", "esfuerzo_high", "p", "PONG")
    r = lambda target, ok: run_gate.Result(case, target, ok, "" if ok else "400", 1.0)
    assert run_gate.verdict(r("produccion", True), r("candidato", False)) == "REGRESION"
    assert run_gate.verdict(r("produccion", False), r("candidato", False)) == "falla en los dos"
    assert run_gate.verdict(r("produccion", False), r("candidato", True)) == "arregla"
    busy = run_gate.Result(case, "candidato", False, "API Error (429) No deployments available", 1.0)
    assert run_gate.verdict(r("produccion", True), busy).startswith("indeterminado"), (
        "sin cupo upstream no es culpa de la imagen: no puede bloquear el PR")
    text, regressions = run_gate.report([r("produccion", True), r("candidato", False)])
    assert regressions and "REGRESION" in text


def test_the_matrix_covers_both_clients_and_the_four_backends():
    cases = run_gate.cases()
    claude = {c.model for c in cases if c.client == "claude"}
    codex = {c.model for c in cases if c.client == "codex"}
    assert {"local-flash", "alibaba-q38-flash", "gpt-6.2-sol"} <= claude & codex
    assert any(m.startswith("claude-") for m in claude)
    assert not any(m.startswith("claude-") for m in codex)   # Dani 14-12: Codex no usa claude-*
    # El caso del 14-12: Claude CLI con esfuerzo alto sobre el residente.
    assert any(c.client == "claude" and c.model == "local-flash" and c.effort == "high" for c in cases)
    assert any(c.name == "tool_search" and c.max_turn_tokens for c in cases)
    # Lo que trajo el #446: el turno reanudado de Codex sobre ChatGPT sale de la cache.
    assert any(c.client == "codex" and c.name == "cache" and c.model.startswith("gpt-") for c in cases)


def test_the_required_check_name_and_its_fail_closed_shape():
    # El ruleset gate-imagen-required (id 29465460) exige este nombre exacto en main.
    # Renombrarlo deja cada PR esperando un check que no llega.
    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())["jobs"]
    gate = jobs["gate-imagen"]
    assert gate["name"] == "gate-imagen (Claude CLI + Codex, canario vs produccion)"
    # Solo el job pesado toma el grupo del canario: la deteccion no espera a la matriz en curso.
    assert gate["concurrency"]["group"] == "gate-imagen-canario"
    assert "concurrency" not in jobs["gate-imagen-cambio"]
    # Falla cerrado: si la deteccion no termina bien, la puerta corre y sale roja.
    assert gate["needs"] == "gate-imagen-cambio"
    assert "needs.gate-imagen-cambio.result != 'success'" in gate["if"]
    assert gate["steps"][0]["run"].rstrip().endswith("exit 1")
    # El detector se lee de la rama base, no del PR que se juzga.
    detect = next(st for st in jobs["gate-imagen-cambio"]["steps"] if st.get("id") == "diff")["run"]
    assert 'git show "origin/${{ github.base_ref }}:gate/render_canary.py"' in detect


def test_the_canary_does_not_wait_out_a_production_drain():
    # Recreate: el pod nuevo espera a que muera el viejo. Con los 720 s de produccion cada pase de la
    # puerta esperaba 12 min a un pod sin trafico (14-12, #451).
    canary = next(d for d in yaml.safe_load_all((ROOT / "k8s-canary" / "canary.yaml").read_text())
                  if d and d.get("kind") == "Deployment")
    spec = canary["spec"]["template"]["spec"]
    assert spec["terminationGracePeriodSeconds"] <= 60
    env = {e["name"]: e.get("value") for e in spec["containers"][0]["env"]}
    assert int(env["LITELLM_DRAIN_TIMEOUT_SEC"]) < spec["terminationGracePeriodSeconds"]


def test_el_canario_no_monta_los_secretos_de_produccion(tmp_path):
    """INFRA-1922/C3: el Deployment del canario (rama gate/canary, escribible por la CI)
    no puede montar `litellm-secrets` ni `litellm-postgres-creds`; usa sus copias
    `litellm-canary-secrets` y `litellm-canary-postgres-creds` en su propio
    namespace `litellm-canary` (ExternalSecrets declarados en k8s-gitops y
    ClusterPolicy que enumera los secretName permitidos a todos los pods)."""
    docs = [d for d in yaml.safe_load_all((ROOT / "k8s-canary/canary.yaml").read_text()) if d]
    canary = next(d for d in docs if d.get("kind") == "Deployment")
    service = next(d for d in docs if d.get("kind") == "Service")
    assert canary["metadata"]["namespace"] == "litellm-canary"
    assert service["metadata"]["namespace"] == "litellm-canary"
    spec = canary["spec"]["template"]["spec"]
    prohibidos = {"litellm-secrets", "litellm-postgres-creds"}
    usados = set()
    for c in spec.get("containers", []) + spec.get("initContainers", []):
        for e in c.get("envFrom", []):
            if e.get("secretRef"):
                usados.add(e["secretRef"]["name"])
        for e in c.get("env", []):
            ref = (e.get("valueFrom") or {}).get("secretKeyRef") or {}
            if ref.get("name"):
                usados.add(ref["name"])
    for v in spec.get("volumes", []):
        if v.get("secret"):
            usados.add(v["secret"]["secretName"])
    assert not (usados & prohibidos), usados & prohibidos
    assert {"litellm-canary-secrets", "litellm-canary-postgres-creds"} <= usados
    # El ConfigMap renderizado y la URL del gate apuntan al namespace propio del canario.
    _, configmap = _rendered(tmp_path)
    assert configmap["metadata"]["namespace"] == "litellm-canary"
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    assert "namespace: litellm-canary" in ci
    assert "http://litellm-canary.litellm-canary.svc.cluster.local:4000" in ci
