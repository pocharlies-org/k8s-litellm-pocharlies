"""INFRA-1798: `local-flash` / `local-flash-uncensored`, el nombre abstracto del residente local.

Vive en dos sitios que tienen que decir lo mismo: el `model_group_alias` del router (elige el
deployment) y LOCAL_MODEL_ALIASES del hook (reescribe `data["model"]` antes de las puertas).
Si divergen, el trafico abstracto sale con un nombre que el hook no reconoce o esquiva el gate
uncensored.
"""
import ast
from pathlib import Path

import yaml

MANIFEST = Path(__file__).resolve().parents[1] / "k8s" / "manifest.yaml"
ABSTRACT = {"local-flash", "local-flash-uncensored"}


def _configmap():
    for doc in yaml.safe_load_all(MANIFEST.read_text()):
        if doc and doc.get("kind") == "ConfigMap" and "config.yaml" in (doc.get("data") or {}):
            return doc["data"]
    raise AssertionError("litellm-config no encontrado")


def _hook_constant(name):
    tree = ast.parse(_configmap()["litellm_strip_params.py"])
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == name for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} no esta en el hook")


def test_router_and_hook_agree():
    router = yaml.safe_load(_configmap()["config.yaml"])["router_settings"]["model_group_alias"]
    hook = _hook_constant("LOCAL_MODEL_ALIASES")
    assert set(hook) == ABSTRACT
    assert {k: router[k] for k in ABSTRACT} == hook


def test_targets_are_published_and_abstract_names_are_not_deployments():
    cfg = yaml.safe_load(_configmap()["config.yaml"])
    published = {e["model_name"] for e in cfg["model_list"]}
    hook = _hook_constant("LOCAL_MODEL_ALIASES")
    assert set(hook.values()) <= published
    assert ABSTRACT.isdisjoint(published)


def test_uncensored_abstract_lands_on_a_gated_name():
    # El gate mira el nombre YA reescrito: el destino abliterado tiene que estar en la puerta.
    target = _hook_constant("LOCAL_MODEL_ALIASES")["local-flash-uncensored"]
    assert target in _hook_constant("TOOLING_UNCENSORED_MODE_TARGETS").values()


def test_rewrite_runs_before_the_gates():
    src = _configmap()["litellm_strip_params.py"]
    hook = src[src.index("async def async_pre_call_hook(self, user_api_key_dict"):]
    assert hook.index("LOCAL_MODEL_ALIASES[requested_model]") < hook.index("_master_inference_denied(")
