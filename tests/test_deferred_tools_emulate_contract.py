"""DGX-2390, DGX-2445 y DGX-2447: el DeepSeek residente y todo Alibaba emulan las herramientas diferidas de Claude Code.

Claude Code mete cada herramienta que carga ToolSearch en `tools` (con `defer_loading: true`) y la
plantilla de DeepSeek pinta `tools` en el system, al principio del prompt: cada ToolSearch cambiaba el
comienzo del prompt y el turno siguiente recalculaba la conversación entera (83 % de fallos de caché,
medido el 20-12). Qwen y GLM en Alibaba hacen lo mismo (0 en caché tras cargar, medido el 22-12).
Con `model_info.deferred_tools: emulate`, LiteLLM deja `tools` fijo (las diferidas fuera y una
`CallLoadedTool` al final) y pone el esquema de la cargada en su `tool_result`.
"""
from pathlib import Path

import yaml

from alibaba_groups import GROUPS

MANIFEST = Path(__file__).resolve().parents[1] / "k8s" / "manifest.yaml"
EMULAN = {"deepseek-v41-flash", "deepseek-v41-flash-uncensored", "correo-clasificador-ds", *GROUPS}


def _model_list():
    cm = next(
        doc for doc in yaml.safe_load_all(MANIFEST.read_text())
        if doc and doc.get("kind") == "ConfigMap" and doc["metadata"]["name"] == "litellm-config"
    )
    return yaml.safe_load(cm["data"]["config.yaml"])["model_list"]


def test_emulan_las_herramientas_diferidas():
    entradas = [e for e in _model_list() if e["model_name"] in EMULAN]
    assert {e["model_name"] for e in entradas} == EMULAN
    for entrada in entradas:
        assert entrada["model_info"].get("deferred_tools") == "emulate", entrada["model_info"]["id"]
