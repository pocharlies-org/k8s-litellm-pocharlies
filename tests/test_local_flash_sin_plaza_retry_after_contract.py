"""INFRA-2432: el 429 `local_flash_sin_plaza` del timeout de admisión lleva `Retry-After`.

INFRA-2386 rechaza con HTTPException 429 `local_flash_sin_plaza` cuando se agota
la espera de `adquirir_flash` sin plaza local ni de respaldo. Codex solo reintenta
un 429 si la respuesta trae `Retry-After` (`RetryPolicy::ServerDirected`), así que
ese rechazo reutiliza la misma constante que el 429 de cola de DGX-2372
(`CONCURRENT_REQUESTS_RETRY_AFTER_SECONDS`). LiteLLM convierte la HTTPException en
ProxyException conservando `headers` en la respuesta final de la ruta de Codex
(`/v1/responses`), también en streaming cuando el fallo es anterior al stream.
"""
import ast
import asyncio
import types

import pytest

from manifest_docs import config_data

HOOK_SRC = config_data()["litellm_strip_params.py"]


class FakeHTTPException(Exception):
    """Lo mínimo de fastapi.HTTPException que usa el hook (sin depender de fastapi)."""

    def __init__(self, status_code=500, detail=None, headers=None):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.headers = headers


class FakeOrcaLimits:
    ESPERA_MAX_S = 5

    async def adquirir_flash(self, *args, **kwargs):
        raise TimeoutError


class FakeExc(Exception):
    def __init__(self, rate_limit_type=None, headers=None):
        super().__init__("error")
        self.rate_limit_type = rate_limit_type
        self.headers = headers


def _tree():
    return ast.parse(HOOK_SRC)


def _hook_globals(constante="15"):
    """Ejecuta los helpers del hook (constante + _apply_concurrent_retry_after) aislados."""
    keep = [
        n for n in _tree().body
        if (isinstance(n, ast.FunctionDef) and n.name == "_apply_concurrent_retry_after")
        or (isinstance(n, ast.Assign)
            and any(getattr(t, "id", "") == "CONCURRENT_REQUESTS_RETRY_AFTER_SECONDS" for t in n.targets))
    ]
    assert any(isinstance(n, ast.FunctionDef) for n in keep), "el hook ya no define _apply_concurrent_retry_after"
    mod = types.ModuleType("hookretry2432")
    exec(compile(ast.Module(body=keep, type_ignores=[]), "<hook>", "exec"), mod.__dict__)
    mod.CONCURRENT_REQUESTS_RETRY_AFTER_SECONDS = constante
    return mod


def _admitir_flash(constante="15"):
    """Extrae `admitir_flash` del pre_call_hook y lo ejecuta con dobles del cierre."""
    fn = next(
        n for n in ast.walk(_tree())
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "admitir_flash"
    )
    cuerpo = ast.unparse(fn)
    fuente = (
        "async def _construir(tracking_id, key_alias, request_tracker, _flash_listo, turno,\n"
        "                     orca_limits, HTTPException):\n"
        "    admitida = False\n"
        + "\n".join("    " + linea for linea in cuerpo.splitlines())
        + "\n    return admitir_flash, (lambda: admitida)\n"
    )
    ns = {"asyncio": asyncio, "CONCURRENT_REQUESTS_RETRY_AFTER_SECONDS": constante}
    exec(compile(fuente, "<admitir_flash>", "exec"), ns)
    return ns["_construir"]


def _timeout_exception(constante="15"):
    construir = _admitir_flash(constante)
    admitir, admitida = asyncio.run(
        construir("tid-2432", "orca", types.SimpleNamespace(), None, None, FakeOrcaLimits(), FakeHTTPException)
    )

    async def run():
        with pytest.raises(FakeHTTPException) as excinfo:
            await admitir({"model": "deepseek-v41-flash"}, {})
        return excinfo.value, admitida()

    return asyncio.run(run())


def test_timeout_de_admision_responde_429_local_flash_sin_plaza_con_retry_after():
    exc, admitida = _timeout_exception()
    assert exc.status_code == 429
    assert exc.detail["error"] == "local_flash_sin_plaza"
    assert exc.detail["message"] == "Sin plaza local ni de respaldo dentro del plazo"
    assert exc.headers == {"Retry-After": "15"}
    assert not admitida


def test_reutiliza_la_constante_de_max_parallel_requests_y_no_un_literal():
    hook = _hook_globals()
    assert hook.CONCURRENT_REQUESTS_RETRY_AFTER_SECONDS == "15"
    # Si la constante cambia, la cabecera de local_flash_sin_plaza cambia con ella:
    # la misma constante de max_parallel_requests (DGX-2372).
    exc, _ = _timeout_exception(constante="7")
    assert exc.headers == {"Retry-After": "7"}


def test_conserva_max_parallel_requests_y_no_toca_otros_429_ni_pisa_un_retry_after():
    hook = _hook_globals()
    # El 429 de cola sigue llevando su Retry-After.
    cola = FakeExc("concurrent_requests")
    assert hook._apply_concurrent_retry_after(cola) is True
    assert cola.headers == {"Retry-After": "15"}
    # No pisa uno existente.
    previo = FakeExc("concurrent_requests", {"retry-after": "3"})
    assert hook._apply_concurrent_retry_after(previo) is False
    assert previo.headers == {"retry-after": "3"}
    # Cuota, autenticación u otros 429 sin rate_limit_type concurrent_requests: intactos.
    for tipo in (None, "vendor_rate_limit", "requests", "tokens", "budget"):
        otro = FakeExc(tipo)
        assert hook._apply_concurrent_retry_after(otro) is False
        assert otro.headers is None
    # El rechazo de admisión ya trae su cabecera y no pasa por el 429 de cola.
    exc, _ = _timeout_exception()
    assert hook._apply_concurrent_retry_after(exc) is False
    assert exc.headers == {"Retry-After": "15"}


def test_el_rechazo_por_timeout_es_el_unico_que_pone_la_cabecera():
    # Solo el 429 local_flash_sin_plaza (except TimeoutError de admitir_flash) añade headers.
    assert HOOK_SRC.count('"local_flash_sin_plaza"') == 1
    assert 'headers={"Retry-After": CONCURRENT_REQUESTS_RETRY_AFTER_SECONDS}' in HOOK_SRC
    pre = HOOK_SRC.split("async def async_pre_call_hook", 1)[1]
    i_timeout = pre.index("except TimeoutError:")
    assert "local_flash_sin_plaza" in pre[i_timeout:i_timeout + 400]
    assert 'headers={"Retry-After": CONCURRENT_REQUESTS_RETRY_AFTER_SECONDS}' in pre[i_timeout:i_timeout + 400]
