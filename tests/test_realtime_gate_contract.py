"""INFRA-1990: GPT Realtime es API de pago. Nadie la usa sin estar en su lista, aunque su alias
empiece por `gpt-` y la key este en LITELLM_CHATGPT_ALLOWED_KEYS.

Las rutas reales de la imagen las prueba tests/integration/realtime_gate.py.
"""
import ast
import types
from pathlib import Path

import pytest
import yaml

MANIFEST = Path(__file__).resolve().parents[1] / "k8s" / "manifest.yaml"
WANT_FN = {"_realtime_access_denied"}
WANT_CONST = {"REALTIME_ALIAS_PREFIX", "REALTIME_ALLOWED_KEY_ALIASES"}


def _data():
    return next(
        d for d in yaml.safe_load_all(MANIFEST.read_text())
        if d and d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "litellm-config"
    )["data"]


def _gate(env):
    keep = [
        n for n in ast.parse(_data()["litellm_strip_params.py"]).body
        if (isinstance(n, ast.FunctionDef) and n.name in WANT_FN)
        or (isinstance(n, ast.Assign) and any(getattr(t, "id", "") in WANT_CONST for t in n.targets))
    ]
    mod = types.ModuleType("realtimegate")
    mod.os = types.SimpleNamespace(environ=env)
    exec(compile(ast.Module(body=keep, type_ignores=[]), "<hook>", "exec"), mod.__dict__)  # noqa: S102
    return mod._realtime_access_denied


@pytest.mark.parametrize("key", ["hermes", "master", "dani-realtime", "", "unknown"])
def test_sin_lista_no_pasa_nadie(key):
    assert _gate({})("gpt-realtime-2.1", key, "_arealtime")[0]


@pytest.mark.parametrize("call_type", ["acreate_realtime_client_secret", "arealtime_calls", "acompletion"])
def test_solo_el_websocket(call_type):
    gate = _gate({"LITELLM_REALTIME_ALLOWED_KEYS": "dani-realtime"})
    assert gate("gpt-realtime-2.1", "dani-realtime", call_type)[0]
    assert not gate("gpt-realtime-2.1", "dani-realtime", "_arealtime")[0]
    assert gate("gpt-realtime-2.1", "hermes", "_arealtime")[0]


def test_entrada_inactiva_y_sin_sondeos():
    config = yaml.safe_load(_data()["config.yaml"])
    entry = next(m for m in config["model_list"] if m["model_name"] == "gpt-realtime-2.1")
    assert entry["litellm_params"] == {
        "model": "openai/gpt-realtime-2.1",
        "api_key": "os.environ/OPENAI_REALTIME_API_KEY",
    }
    assert entry["model_info"]["mode"] == "realtime"
    assert entry["model_info"]["disable_background_health_check"] is True
    # Activar es un PR aparte y con la decision de Dani: hoy ni credencial ni lista.
    text = MANIFEST.read_text()
    assert "name: LITELLM_REALTIME_ALLOWED_KEYS" not in text
    assert "name: OPENAI_REALTIME_API_KEY" not in text
