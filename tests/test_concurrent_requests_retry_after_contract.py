"""DGX-2372: el 429 de cola por `max_parallel_requests` lleva `Retry-After`.

Codex 0.177 solo reintenta un 429 si la respuesta trae `Retry-After`
(`RetryPolicy::ServerDirected`); sin cabecera muere en el acto. LiteLLM levanta
ese 429 desde `MaxParallelRequestsLimit.acquire` sin cabeceras. El failure hook
del proxy se la pone SOLO a los 429 de cola (`rate_limit_type
concurrent_requests`); una cuota o un cooldown no se arreglan reintentando.
"""
import ast
import types
from pathlib import Path

import yaml

MANIFEST = Path(__file__).resolve().parents[1] / "k8s" / "manifest.yaml"

WANT_FN = {"_apply_concurrent_retry_after"}
WANT_CONST = {"CONCURRENT_REQUESTS_RETRY_AFTER_SECONDS"}


def _hook_source():
    docs = [d for d in yaml.safe_load_all(MANIFEST.read_text()) if d]
    return next(
        d["data"]["litellm_strip_params.py"]
        for d in docs
        if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "litellm-config"
    )


def _hook():
    tree = ast.parse(_hook_source())
    keep = [
        n for n in tree.body
        if (isinstance(n, ast.FunctionDef) and n.name in WANT_FN)
        or (isinstance(n, ast.Assign)
            and any(getattr(t, "id", "") in WANT_CONST for t in n.targets))
    ]
    missing = WANT_FN - {n.name for n in keep if isinstance(n, ast.FunctionDef)}
    assert not missing, f"el hook ya no define: {sorted(missing)}"
    mod = types.ModuleType("hookretry")
    exec(compile(ast.Module(body=keep, type_ignores=[]), "<hook>", "exec"), mod.__dict__)
    return mod


class FakeExc(Exception):
    def __init__(self, rate_limit_type=None, headers=None):
        super().__init__("Deployment has all max_parallel_requests slots in use")
        self.rate_limit_type = rate_limit_type
        self.headers = headers


def test_pone_retry_after_al_429_de_cola():
    hook = _hook()
    exc = FakeExc("concurrent_requests")
    assert hook._apply_concurrent_retry_after(exc) is True
    assert exc.headers["Retry-After"] == hook.CONCURRENT_REQUESTS_RETRY_AFTER_SECONDS
    assert int(hook.CONCURRENT_REQUESTS_RETRY_AFTER_SECONDS) >= 1


def test_conserva_cabeceras_y_no_pisa_un_retry_after_existente():
    hook = _hook()
    exc = FakeExc("concurrent_requests", {"X-Otra": "1"})
    hook._apply_concurrent_retry_after(exc)
    assert exc.headers["X-Otra"] == "1"
    exc2 = FakeExc("concurrent_requests", {"retry-after": "3"})
    assert hook._apply_concurrent_retry_after(exc2) is False
    assert exc2.headers == {"retry-after": "3"}


def test_no_toca_otros_429_ni_basura():
    hook = _hook()
    for tipo in (None, "vendor_rate_limit", "requests", "tokens", "budget"):
        exc = FakeExc(tipo)
        assert hook._apply_concurrent_retry_after(exc) is False
        assert exc.headers is None
    assert hook._apply_concurrent_retry_after(object()) is False
    assert hook._apply_concurrent_retry_after(None) is False


def test_el_failure_hook_la_llama():
    src = _hook_source()
    hook_body = src.split("async def async_post_call_failure_hook", 1)[1]
    assert "_apply_concurrent_retry_after(original_exception)" in hook_body[:4000]
