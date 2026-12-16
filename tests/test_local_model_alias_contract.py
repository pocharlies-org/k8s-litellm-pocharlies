"""INFRA-1798: `local-flash` / `local-flash-uncensored`, el nombre abstracto del residente local.

Vive en dos sitios que tienen que decir lo mismo: el `model_group_alias` del router (elige el
deployment) y LOCAL_MODEL_ALIASES del hook (reescribe `data["model"]` antes de las puertas).
Si divergen, el trafico abstracto sale con un nombre que el hook no reconoce o esquiva el gate
uncensored.
"""
import ast
import asyncio
from pathlib import Path

import pytest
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
    assert hook.index("_local_model_target(local_abstract)") < hook.index("_master_inference_denied(")


# DGX-2254: el destino sigue al perfil del arbitro (llm-tp -> qwen38, llm-ds -> DeepSeek).
PURE = {"_local_model_target", "_select_ready_tooling_mode", "_ready_tooling_modes", "_component_is_ready"}
TABLES = {"LOCAL_MODEL_ALIASES", "TOOLING_MODE_TARGETS", "TOOLING_UNCENSORED_MODE_TARGETS",
          "TOOLING_MODE_COMPONENTS", "CORREO_CLASIFICADOR_MODE_TARGETS", "PROFILE_TARGETS"}


def _hook_pure(state):
    tree = ast.parse(_configmap()["litellm_strip_params.py"])
    keep = [n for n in tree.body
            if (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in PURE)
            or (isinstance(n, ast.Assign) and any(getattr(t, "id", "") in TABLES for t in n.targets))]
    ns = {}
    exec(compile(ast.Module(body=keep, type_ignores=[]), "<hook>", "exec"), ns)  # noqa: S102

    async def _compute_mode_state():
        return state

    ns["_compute_mode_state"] = _compute_mode_state
    return ns


def _ready(*componentes):
    nodos = {}
    for nodo, nombre in componentes:
        nodos.setdefault(nodo, []).append(
            {"name": nombre, "ready": True, "desired_replicas": 1, "ready_replicas": 1})
    return nodos


QWEN = (("dgx1", "deepseek-worker"), ("dgx2", "deepseek-head"))
DS = (("dgx2", "ds41f-rank0"), ("dgx1", "ds41f-rank1"), ("dgx3", "ds41f-rank2"))


@pytest.mark.parametrize("state, censurado, abliterado", [
    ({"desired_mode": "llm-tp", "effective_mode": "llm-tp", "components": _ready(*QWEN)},
     "qwen38-flash-next", "qwen38-flash-next-uncensored"),
    ({"desired_mode": "llm-ds", "effective_mode": "llm-ds", "components": _ready(*DS)},
     "deepseek-v41-flash", "deepseek-v41-flash-uncensored"),
    # cambiando a llm-ds con el qwen38 aun Ready: sigue en el qwen38 mientras sirva
    ({"desired_mode": "llm-ds", "effective_mode": "llm-tp", "components": _ready(*QWEN)},
     "qwen38-flash-next", "qwen38-flash-next-uncensored"),
    # hueco del cambio (nadie Ready): el que pide el arbitro, para que el desborde vaya a SU gemelo
    ({"desired_mode": "llm-ds", "effective_mode": "llm-tp", "components": {}},
     "deepseek-v41-flash", "deepseek-v41-flash-uncensored"),
    # ventana abierta a mano (DGX-2240): DeepSeek Ready pero el arbitro sigue en llm-tp; los bots no se mueven
    ({"desired_mode": "llm-tp", "effective_mode": "llm-tp", "phase": "sync-paused", "components": _ready(*DS)},
     "qwen38-flash-next", "qwen38-flash-next-uncensored"),
    # sin lectura del arbitro: el destino en frio, pareja del router
    (None, "qwen38-flash-next", "qwen38-flash-next-uncensored"),
])
def test_el_destino_sigue_al_perfil(state, censurado, abliterado):
    ns = _hook_pure(state)
    assert asyncio.run(ns["_local_model_target"]("local-flash")) == censurado
    assert asyncio.run(ns["_local_model_target"]("local-flash-uncensored")) == abliterado
    # DGX-2264 C9: el clasificador de correo va donde va local-flash.
    clasificador = "correo-clasificador-ds" if censurado == "deepseek-v41-flash" else "correo-clasificador"
    assert asyncio.run(ns["_local_model_target"]("correo-clasificador")) == clasificador


def test_los_destinos_de_cada_perfil_estan_publicados():
    cfg = yaml.safe_load(_configmap()["config.yaml"])
    published = {e["model_name"] for e in cfg["model_list"]}
    for tabla in ("TOOLING_MODE_TARGETS", "TOOLING_UNCENSORED_MODE_TARGETS", "CORREO_CLASIFICADOR_MODE_TARGETS"):
        assert set(_hook_constant(tabla).values()) <= published, tabla
