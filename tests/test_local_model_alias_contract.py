"""INFRA-1798: `local-flash` / `local-flash-uncensored`, el nombre abstracto del residente local.

Vive en dos sitios que tienen que decir lo mismo: el `model_group_alias` del router (elige el
deployment) y LOCAL_MODEL_ALIASES del hook (reescribe `data["model"]` antes de las puertas).
Si divergen, el trafico abstracto sale con un nombre que el hook no reconoce o esquiva el gate
uncensored.
"""
import ast
import asyncio
import json
import logging
import os
import sys
import types
from pathlib import Path

import pytest
import yaml

MANIFEST = Path(__file__).resolve().parents[1] / "k8s" / "manifest.yaml"
ABSTRACT = {"local-flash", "local-flash-uncensored", "correo-clasificador"}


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
PURE = {"_local_model_target", "_profile_model_target", "_select_ready_tooling_mode",
        "_ready_tooling_modes", "_component_is_ready", "_publish_resident_context",
        "_tooling_target_for_compute_mode", "_tooling_uncensored_target",
        "_reasoning_effort_capabilities", "_merge_catalog_reasoning_capabilities",
        "_register_catalog_context_endpoint_wrappers"}
TABLES = {"LOCAL_MODEL_ALIASES", "TOOLING_MODE_TARGETS", "TOOLING_UNCENSORED_MODE_TARGETS",
          "TOOLING_MODE_COMPONENTS", "CORREO_CLASIFICADOR_MODE_TARGETS", "PROFILE_TARGETS",
          "TOOLING_PROFILE_ALIASES", "TOOLING_UNCENSORED_ALIASES",
          "MODEL_INFO_PATHS", "MODEL_LIST_PATHS"}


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

EXL3 = (("dgx2", "ds41f-exl3-rank0"), ("dgx1", "ds41f-exl3-rank1"))


@pytest.mark.parametrize("state, censurado, abliterado", [
    ({"desired_mode": "creative", "effective_mode": "creative", "components": _ready(*EXL3)},
     "deepseek-v41-flash-exl3", "deepseek-v41-flash-exl3-uncensored"),
    ({"desired_mode": "llm-tp", "effective_mode": "llm-tp", "components": _ready(*QWEN)},
     "deepseek-v41-flash", "deepseek-v41-flash-uncensored"),
    ({"desired_mode": "llm-ds", "effective_mode": "llm-ds", "components": _ready(*DS)},
     "deepseek-v41-flash", "deepseek-v41-flash-uncensored"),
    # cambiando a llm-ds con el qwen38 aun Ready: sigue en el qwen38 mientras sirva
    ({"desired_mode": "llm-ds", "effective_mode": "llm-tp", "components": _ready(*QWEN)},
     "deepseek-v41-flash", "deepseek-v41-flash-uncensored"),
    # hueco del cambio (nadie Ready): el que pide el arbitro, para que el desborde vaya a SU gemelo
    ({"desired_mode": "llm-ds", "effective_mode": "llm-tp", "components": {}},
     "deepseek-v41-flash", "deepseek-v41-flash-uncensored"),
    # ventana abierta a mano (DGX-2240): DeepSeek Ready pero el arbitro sigue en llm-tp; los bots no se mueven
    ({"desired_mode": "llm-tp", "effective_mode": "llm-tp", "phase": "sync-paused", "components": _ready(*DS)},
     "deepseek-v41-flash", "deepseek-v41-flash-uncensored"),
    # sin lectura del arbitro: el destino en frio, pareja del router
    (None, "deepseek-v41-flash", "deepseek-v41-flash-uncensored"),
])
def test_el_destino_sigue_al_perfil(state, censurado, abliterado):
    ns = _hook_pure(state)
    assert asyncio.run(ns["_local_model_target"]("local-flash")) == censurado
    assert asyncio.run(ns["_local_model_target"]("local-flash-uncensored")) == abliterado
    # DGX-2264 C9: el clasificador de correo va donde va local-flash.
    clasificador = {"deepseek-v41-flash": "correo-clasificador-ds",
                    "deepseek-v41-flash-exl3": "correo-clasificador-exl3"}.get(censurado, "correo-clasificador-ds")
    assert asyncio.run(ns["_local_model_target"]("correo-clasificador")) == clasificador


@pytest.mark.parametrize("pedido, destino", [(1, "deepseek-v41-flash-exl3"), (0, "deepseek-v41-flash")])
def test_el_llm_tp_con_el_exl3_pedido_es_creative(pedido, destino):
    componentes = _ready(*EXL3, *QWEN) if not pedido else _ready(*EXL3)
    for c in componentes["dgx2"]:
        if c["name"] == "ds41f-exl3-rank0":
            c["desired_replicas"] = c["ready_replicas"] = pedido
    tree = ast.parse(_configmap()["litellm_strip_params.py"])
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_perfil_exl3")
    ns = {}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "<hook>", "exec"), ns)  # noqa: S102
    state = ns["_perfil_exl3"]({"desired_mode": "llm-tp", "effective_mode": "llm-tp", "components": componentes})
    assert asyncio.run(_hook_pure(state)["_local_model_target"]("local-flash")) == destino


def test_los_destinos_de_cada_perfil_estan_publicados():
    cfg = yaml.safe_load(_configmap()["config.yaml"])
    published = {e["model_name"] for e in cfg["model_list"]}
    for tabla in ("TOOLING_MODE_TARGETS", "TOOLING_UNCENSORED_MODE_TARGETS", "CORREO_CLASIFICADOR_MODE_TARGETS"):
        assert set(_hook_constant(tabla).values()) <= published, tabla


# DGX-2301: el CONTEO de tokens no pasa por async_pre_call_hook; el fork llama al `async_token_count_model_hook`
# del CustomLogger de la casa antes de resolver el alias fijo del Router, y el hook lo manda al destino del chat.
COUNT_FNS = PURE | {"_token_count_target", "_uncensored_access_denied", "_resolve_key_label", "_auth_field"}
COUNT_TABLES = TABLES | {"LEGACY_LOCAL_PREFIX", "TOOLING_UNCENSORED_ALIASES", "UNCENSORED_ALLOWED_KEY_ALIASES",
                         "UNCENSORED_GATED_ALIASES"}
LLM_DS = {"desired_mode": "llm-ds", "effective_mode": "llm-ds", "components": _ready(*DS)}
LLM_TP = {"desired_mode": "llm-tp", "effective_mode": "llm-tp", "components": _ready(*QWEN)}
HERMES = {"key_alias": "hermes"}  # en la lista abliterada por defecto


class _HTTPException(Exception):
    def __init__(self, status_code, detail=None):
        super().__init__(status_code, detail)
        self.status_code = status_code


def _count_target(state, monkeypatch):
    """`_token_count_target` del hook, con el estado del arbitro fijado."""
    monkeypatch.delenv("LITELLM_UNCENSORED_ALLOWED_KEYS", raising=False)
    tree = ast.parse(_configmap()["litellm_strip_params.py"])
    keep = [n for n in tree.body
            if (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in COUNT_FNS)
            or (isinstance(n, ast.Assign) and any(getattr(t, "id", "") in COUNT_TABLES for t in n.targets))]
    ns = {"os": os, "log": logging.getLogger(__name__), "HTTPException": _HTTPException}
    exec(compile(ast.Module(body=keep, type_ignores=[]), "<hook>", "exec"), ns)  # noqa: S102

    async def _compute_mode_state():
        return state

    ns["_compute_mode_state"] = _compute_mode_state
    return ns["_token_count_target"]


@pytest.mark.parametrize("state, pedido, rutado", [
    (LLM_DS, "local-flash", "deepseek-v41-flash"),
    (LLM_DS, "local-flash-uncensored", "deepseek-v41-flash-uncensored"),
    (LLM_TP, "local-flash", "deepseek-v41-flash"),
    (LLM_TP, "local-flash-uncensored", "deepseek-v41-flash-uncensored"),
    (LLM_DS, "correo-clasificador", "correo-clasificador-ds"),
    (LLM_TP, "correo-clasificador", "correo-clasificador-ds"),
    (LLM_DS, "deepseek-v41-flash", None),
    (LLM_DS, "claude-haiku-5-5", None),
])
def test_el_conteo_va_al_destino_del_chat(state, pedido, rutado, monkeypatch):
    assert asyncio.run(_count_target(state, monkeypatch)(pedido, HERMES)) == rutado


def test_el_conteo_abliterado_pasa_por_la_puerta_de_keys(monkeypatch):
    with pytest.raises(_HTTPException) as err:
        asyncio.run(_count_target(LLM_DS, monkeypatch)("local-flash-uncensored", {"key_alias": "bot-sin-ablacion"}))
    assert err.value.status_code == 403


def test_el_customlogger_de_la_casa_implementa_el_hook_de_conteo_del_fork():
    # El fork (pocharlies-org/litellm#19) busca este nombre y esta firma en cada CustomLogger registrado.
    tree = ast.parse(_configmap()["litellm_strip_params.py"])
    clase = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "StripUnsupportedParams")
    hook = next(n for n in clase.body
                if isinstance(n, ast.AsyncFunctionDef) and n.name == "async_token_count_model_hook")
    assert [a.arg for a in hook.args.args] == ["self", "model", "user_api_key_dict", "request_routing"]
    assert "_token_count_target(model, user_api_key_dict)" in ast.unparse(hook)


@pytest.mark.parametrize("state, window", [(LLM_DS, 1048576), (LLM_TP, 262144), (None, 262144),
    ({"desired_mode": "llm-ds", "effective_mode": "llm-tp", "components": {}}, 262144)])
def test_catalogue_context_follows_serving_profile(state, window):
    patch = _hook_pure(state)["_publish_resident_context"]
    models = yaml.safe_load(_configmap()["config.yaml"])["model_list"]
    openai = {"id": "local-flash", "max_input_tokens": 262144, "max_output_tokens": 16384}
    anthropic = {"type": "model", "id": "local-flash-uncensored", "max_input_tokens": 262144, "max_tokens": 16384}
    codex = {"slug": "local-flash", "context_window": 262144}
    tooling = {"id": "tooling", "max_input_tokens": 262144}
    other = {"id": "alibaba-ds41f1214", "max_input_tokens": 262144}
    info = {"model_name": "local-flash", "model_info": {}}
    single = {"data": {"id": "local-flash", "max_input_tokens": 262144}}
    for payload in ({"data": [openai, other, tooling]}, {"models": [codex]}, anthropic,
                    {"data": [info]}, single):
        asyncio.run(patch(payload, models))
    assert codex["context_window"] == window
    assert openai.get("max_model_len", 262144) == anthropic.get("max_model_len", 262144) == window
    assert tooling.get("max_model_len", 262144) == window
    assert single["data"].get("max_model_len", 262144) == window
    expected_input = window - 16384 if window > 262144 else 262144
    assert openai["max_input_tokens"] == anthropic["max_input_tokens"] == expected_input
    assert info["model_info"].get("max_input_tokens", 262144) == expected_input
    assert info["model_info"].get("max_model_len", 262144) == window
    assert openai["max_output_tokens"] == anthropic["max_tokens"] == 16384
    assert other == {"id": "alibaba-ds41f1214", "max_input_tokens": 262144}


def test_deepseek_direct_budget_includes_output_reservation():
    models = yaml.safe_load(_configmap()["config.yaml"])["model_list"]
    budgets = {m["model_name"]: m["model_info"] for m in models}
    for name in ("deepseek-v41-flash", "deepseek-v41-flash-uncensored", "correo-clasificador-ds"):
        assert budgets[name]["max_input_tokens"] == 1032192
        assert budgets[name]["max_output_tokens"] == 16384

class _FakeResponse:
    def __init__(self, content, status_code=200, headers=None, background=None):
        self.body = content if isinstance(content, bytes) else json.dumps(content).encode()
        self.status_code = status_code
        self.headers = headers or {
            "content-type": "application/json",
            "content-length": str(len(self.body)),
        }
        self.background = background


class _FakeRoute:
    def __init__(self, path, endpoint):
        self.path = path
        self.endpoint = endpoint
        self.dependant = types.SimpleNamespace(call=endpoint)


def test_el_catalogo_envuelve_rutas_y_no_se_envuelve_dos_veces(monkeypatch):
    ns = _hook_pure(LLM_DS)
    ns["json"] = json
    ns["log"] = logging.getLogger(__name__)
    models = yaml.safe_load(_configmap()["config.yaml"])["model_list"]

    async def _models_endpoint():
        return _FakeResponse({"data": [
            {"id": "local-flash", "max_input_tokens": 262144, "max_output_tokens": 16384},
        ]})

    async def _info_endpoint():
        return {"data": [{"model_name": "local-flash", "model_info": {}}]}

    async def _other_endpoint():
        return {"unchanged": "local-flash"}

    routes = [
        _FakeRoute("/v1/models", _models_endpoint),
        _FakeRoute("/model/info", _info_endpoint),
        _FakeRoute("/otra", _other_endpoint),
    ]
    proxy_server = types.ModuleType("litellm.proxy.proxy_server")
    proxy_server.app = types.SimpleNamespace(routes=routes)
    proxy_server.llm_router = types.SimpleNamespace(model_list=models)
    proxy = types.ModuleType("litellm.proxy")
    proxy.proxy_server = proxy_server
    starlette_responses = types.ModuleType("starlette.responses")
    starlette_responses.Response = _FakeResponse
    starlette = types.ModuleType("starlette")
    starlette.responses = starlette_responses
    for name, module in {
        "litellm": types.ModuleType("litellm"),
        "litellm.proxy": proxy,
        "litellm.proxy.proxy_server": proxy_server,
        "starlette": starlette,
        "starlette.responses": starlette_responses,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)

    ns["_register_catalog_context_endpoint_wrappers"]()
    first = routes[0].dependant.call
    ns["_register_catalog_context_endpoint_wrappers"]()
    assert routes[0].dependant.call is first
    assert routes[2].dependant.call is _other_endpoint

    response = asyncio.run(routes[0].dependant.call())
    row = json.loads(response.body)["data"][0]
    assert row["max_input_tokens"] == 1032192
    assert row["max_output_tokens"] == 16384
    assert row["max_model_len"] == 1048576
    assert "content-length" not in response.headers

    # Mismo cuerpo y mismo modo: la segunda respuesta sale de la caché, sin volver a parsear.
    parses = []
    monkeypatch.setattr(ns["json"], "loads", lambda b, _l=json.loads: parses.append(1) or _l(b))
    again = asyncio.run(routes[0].dependant.call())
    assert again.body == response.body and not parses
    monkeypatch.undo()

    info = asyncio.run(routes[1].dependant.call())
    info_row = info["data"][0]
    assert info_row["model_info"]["max_model_len"] == 1048576
    assert info_row["model_info"]["max_input_tokens"] == 1032192


def test_el_nombre_antiguo_local_primero_es_local_flash():
    """INFRA-2298: «local primero» se borró; los chats abiertos con `local-primero-*` siguen como `local-flash`."""
    src = _configmap()["litellm_strip_params.py"]
    hook = src[src.index("async def async_pre_call_hook(self, user_api_key_dict"):]
    assert hook.index("startswith(LEGACY_LOCAL_PREFIX)") < hook.index("local_abstract =")
    alias = yaml.safe_load(_configmap()["config.yaml"])["router_settings"]["model_group_alias"]
    viejos = [v for n, v in alias.items() if n.startswith("local-primero-")]
    assert len(viejos) == 3 and all(v["hidden"] is True for v in viejos)  # autorizan sin publicarse
