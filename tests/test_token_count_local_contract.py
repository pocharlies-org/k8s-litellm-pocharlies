"""DGX-2277: los residentes locales cuentan tokens con el estimado local del fork.

El contador OpenAI del fork llama a `POST {api_base}/v1/responses/input_tokens` para toda entrada `openai/`, y vLLM
no tiene esa ruta (405, medido 16-12 contra deepseek-v41-flash, vLLM 0.35). El hook envuelve
`proxy_server._get_provider_token_counter` para que una entrada `openai/` servida desde el ns `llm` no tenga contador
de proveedor: el fork cae a su estimado local, como con los Claude.
"""
import ast
import logging
import sys
import types
from pathlib import Path
from urllib.parse import urlparse

import pytest
import yaml

MANIFEST = Path(__file__).resolve().parents[1] / "k8s" / "manifest.yaml"
FNS = {"_counts_with_local_estimate", "_register_local_backends_count_locally"}
OPENAI = ("contador-openai", "deepseek-v4.1-flash", "openai")


def _configmap():
    for doc in yaml.safe_load_all(MANIFEST.read_text()):
        if doc and doc.get("kind") == "ConfigMap" and "config.yaml" in (doc.get("data") or {}):
            return doc["data"]
    raise AssertionError("litellm-config no encontrado")


def _hook_constant(name):
    for node in ast.parse(_configmap()["litellm_strip_params.py"]).body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == name for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} no esta en el hook")


def _hook(monkeypatch, original):
    proxy_server = types.ModuleType("litellm.proxy.proxy_server")
    proxy_server._get_provider_token_counter = original
    proxy = types.ModuleType("litellm.proxy")
    proxy.proxy_server = proxy_server
    monkeypatch.setitem(sys.modules, "litellm", types.ModuleType("litellm"))
    monkeypatch.setitem(sys.modules, "litellm.proxy", proxy)
    monkeypatch.setitem(sys.modules, "litellm.proxy.proxy_server", proxy_server)
    tree = ast.parse(_configmap()["litellm_strip_params.py"])
    keep = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in FNS]
    ns = {"urlparse": urlparse, "log": logging.getLogger(__name__)}
    exec(compile(ast.Module(body=keep, type_ignores=[]), "<hook>", "exec"), ns)  # noqa: S102
    ns["_register_local_backends_count_locally"]()
    return proxy_server, ns


def _original(deployment, model_to_use):
    return OPENAI


def _deployment(model, api_base):
    return {"litellm_params": {"model": model, "api_base": api_base}}


def test_un_residente_local_cuenta_con_el_estimado(monkeypatch):
    proxy_server, _ = _hook(monkeypatch, _original)
    local = _deployment("openai/deepseek-v4.1-flash", "http://deepseek-v41-flash.llm.svc.cluster.local:8000/v1")
    assert proxy_server._get_provider_token_counter(local, "x") == (None, *OPENAI[1:])


@pytest.mark.parametrize("deployment", [
    _deployment("openai/gpt-x", "https://api.openai.com/v1"),
    _deployment("openai/deepseek-v4.1-flash-1214",
                "https://token-plan.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1"),
    _deployment("anthropic/claude-haiku-5-5", None),
    None,
])
def test_lo_demas_conserva_el_contador_del_proveedor(deployment, monkeypatch):
    proxy_server, _ = _hook(monkeypatch, _original)
    assert proxy_server._get_provider_token_counter(deployment, "x") == OPENAI


def test_sin_deployment_el_fork_devuelve_none_y_se_respeta(monkeypatch):
    proxy_server, _ = _hook(monkeypatch, lambda deployment, model_to_use: None)
    assert proxy_server._get_provider_token_counter(None, "x") is None


def test_no_se_envuelve_dos_veces(monkeypatch):
    proxy_server, ns = _hook(monkeypatch, _original)
    envuelto = proxy_server._get_provider_token_counter
    ns["_register_local_backends_count_locally"]()
    assert proxy_server._get_provider_token_counter is envuelto


def test_si_el_fork_cambia_la_firma_no_se_toca(monkeypatch):
    def otra(deployment):
        return OPENAI

    proxy_server, _ = _hook(monkeypatch, otra)
    assert proxy_server._get_provider_token_counter is otra


def test_todos_los_residentes_de_cada_perfil_cuentan_en_local(monkeypatch):
    # Un motor local nuevo detras de local-flash no puede quedarse con el contador OpenAI (405).
    _, ns = _hook(monkeypatch, _original)
    residentes = set(_hook_constant("TOOLING_MODE_TARGETS").values()) | set(
        _hook_constant("TOOLING_UNCENSORED_MODE_TARGETS").values())
    entradas = [e for e in yaml.safe_load(_configmap()["config.yaml"])["model_list"]
                if e["model_name"] in residentes]
    assert {e["model_name"] for e in entradas} == residentes
    assert all(ns["_counts_with_local_estimate"](e) for e in entradas)


def test_el_hook_lo_registra_al_importar():
    assert "\ntry:\n    _register_local_backends_count_locally()\n" in _configmap()["litellm_strip_params.py"]
