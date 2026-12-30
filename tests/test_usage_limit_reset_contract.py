"""El 429 de «ninguna cuenta libre» dice cuando se libera, en el formato que lee Orca.

Claude CLI: la frase de cupo agotado con «earliest reset at <ISO Z>». Codex: tipo
`usage_limit_reached` y cabeceras `x-codex-*`.
"""
import ast
import asyncio
import json
import re
import time
from types import SimpleNamespace

from test_claude_account_filter import DOCS, FakeValkey, _claude_quota_module, _kw, _pick, _pick_model, _pod, _quota

CM = next(d for d in DOCS if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "litellm-config")
# Las dos expresiones con las que Orca reconoce el limite y su hora.
POOLED_LIMIT = re.compile(r"all available accounts have exhausted a shared session or weekly usage limit", re.I)
POOLED_RESET = re.compile(r"earliest reset at (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?Z)", re.I)


def _apply(router):
    tree = ast.parse(CM["data"]["litellm_strip_params.py"])
    [func] = [n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "_apply_usage_limit_reset"]
    namespace = {"session_router": router, "time": time}
    exec(compile(ast.Module(body=[func], type_ignores=[]), "hook", "exec"), namespace)
    return namespace["_apply_usage_limit_reset"]


def _error(status=429):
    error = ValueError("No deployments available for selected model, Try again in 300 seconds.")
    error.status_code = status
    return error


def _data(model="claude-opus-5-5", **kw):
    return {"model": model, **_kw(**kw)}


def _exhausted():
    valkey = FakeValkey()
    _quota(valkey, "info", u5=0.95, reset_in=7200)
    _quota(valkey, "correo", u5=1.0, status="rejected", reset_in=1800)
    router = _pod(valkey)
    assert _pick(router) == []
    return router, valkey


def test_el_429_de_claude_lleva_la_primera_hora_libre():
    router, valkey = _exhausted()
    error = _error()
    assert _apply(router)(error, _data())
    assert POOLED_LIMIT.search(error.message)
    reset = POOLED_RESET.search(error.message).group(1)
    expected = json.loads(valkey.data["claude:quota:correo"])["reset"] + 1
    assert reset == time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expected))
    assert "No deployments available" in error.message
    assert not hasattr(error, "headers")


def test_espera_de_opus_conserva_la_hora_sin_afectar_a_sonnet_ni_a_otra_key():
    valkey = FakeValkey()
    router = _pod(valkey)
    callback = _claude_quota_module(valkey).proxy_handler_instance
    for account, seconds in (("info", 60), ("correo", 120)):
        kwargs = {"model": "claude-opus-5-5", "exception": SimpleNamespace(status_code=429),
                  "litellm_params": {"model_info": {"id": f"claude-acct-{account}"}},
                  "response_headers": {"Retry-After": str(seconds)}}
        asyncio.run(callback.async_log_failure_event(kwargs, None, 0, 0))
    assert _pick(router) == []
    assert router.usage_limit_reset(_data(alias="claude-cloudblue")) is None
    assert router.usage_limit_reset(_data("claude-sonnet-5-6")) is None
    assert _pick_model(router, "claude-sonnet-5-6", "s1") == ["info"]
    expected = float(valkey.data[router.claude_park_key("info", "claude-opus-5-5")])
    assert router.usage_limit_reset(_data()) == (expected, 300)


def test_el_429_de_codex_lleva_tipo_y_cabeceras():
    router, _ = _exhausted()
    router._sin_cupo[("codex_account_pin:v1", "claude-atlantic", "s1")] = (
        time.monotonic(), time.time() + 600, 10080)
    error = _error()
    assert _apply(router)(error, _data("gpt-6.3-astra"))
    assert error.type == "usage_limit_reached"
    assert error.headers["x-codex-primary-used-percent"] == "100"
    assert error.headers["x-codex-primary-window-minutes"] == "10080"
    assert int(error.headers["x-codex-primary-reset-at"]) > time.time() + 500


def test_otra_conversacion_otro_estado_o_cuenta_libre_no_se_tocan():
    router, valkey = _exhausted()
    apply = _apply(router)
    assert not apply(_error(), _data(sid="otra"))
    assert not apply(_error(500), _data())
    _quota(valkey, "correo")
    assert _pick(router) == ["correo"]
    assert not apply(_error(), _data())


def test_sin_lectura_de_cuota_no_hay_hora():
    router = _pod(FakeValkey())
    assert not _apply(router)(_error(), _data())


def test_el_hook_de_fallo_llama_a_la_funcion():
    source = CM["data"]["litellm_strip_params.py"]
    assert "_apply_usage_limit_reset(original_exception, request_data)" in source
