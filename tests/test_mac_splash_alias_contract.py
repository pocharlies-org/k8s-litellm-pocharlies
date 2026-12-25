"""INFRA-1991: `glimmer-1.5MBPRO` es el Splash del MacBook de Dani, sin respaldo ni sondeo.

Dormido el Mac o parado Splash, el error tiene que ser visible: ni fallback a otro modelo, ni sondeo
de fondo (carga ~20 GB en el portatil), ni nombre MagicDNS. El corte de conexion lo pone el hook del
deployment; contra el Router real lo mide tests/integration/mac_splash_connect_timeout.py.
"""
import httpx
import pytest
import yaml

from manifest_docs import config_data, hook_gate

ALIAS = "glimmer-1.5MBPRO"


def _config():
    return yaml.safe_load(config_data()["config.yaml"])


def _entrada():
    (entrada,) = [m for m in _config()["model_list"] if m["model_name"] == ALIAS]
    return entrada


def _bound(kwargs):
    mod = hook_gate({"_bound_connect_timeout"}, set(), {})
    mod.httpx = httpx
    return mod._bound_connect_timeout(kwargs)


def test_va_al_splash_por_ip_literal_sin_clave_ni_sondeo():
    entrada = _entrada()
    params = entrada["litellm_params"]
    assert params["model"] == "openai/meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K"
    assert params["api_base"] == "http://100.82.219.103:8703/v1"
    assert params["api_key"] == "not-used"
    assert params["num_retries"] == 0
    assert entrada["model_info"]["disable_background_health_check"] is True


def test_sin_fallback_de_ida_ni_de_vuelta():
    router = _config()["router_settings"]
    for clave in ("fallbacks", "context_window_fallbacks", "content_policy_fallbacks"):
        for arista in router.get(clave) or []:
            for origen, destinos in arista.items():
                assert origen not in (ALIAS, "*")
                assert ALIAS not in destinos
    assert not router.get("default_fallbacks")
    assert ALIAS not in (router.get("model_group_alias") or {})


def test_el_hook_corta_la_conexion_sin_recortar_la_lectura():
    kwargs = {"model_info": _entrada()["model_info"], "timeout": 600}
    assert _bound(kwargs) is True
    assert kwargs["timeout"] == httpx.Timeout(600, connect=5)
    assert "stream_timeout" not in kwargs


@pytest.mark.parametrize("stream,lectura", [(True, 900), (False, 600)])
def test_stream_timeout_nunca_queda_como_httpx_timeout(stream, lectura):
    """`GenericLiteLLMParams.stream_timeout` solo admite numeros: un httpx.Timeout rompe el stream."""
    kwargs = {"model_info": _entrada()["model_info"], "timeout": 600, "stream_timeout": 900, "stream": stream}
    _bound(kwargs)
    assert kwargs["stream_timeout"] is None
    assert kwargs["timeout"] == httpx.Timeout(lectura, connect=5)


def test_el_resto_de_destinos_no_se_toca():
    kwargs = {"model_info": {"mode": "chat"}, "timeout": 600}
    assert _bound(kwargs) is False
    assert kwargs["timeout"] == 600


def test_todo_corte_de_conexion_configurado_es_un_numero_positivo():
    """El hook hace float() en cada llamada: un valor no numerico en el ConfigMap tumbaria ese destino."""
    for entrada in _config()["model_list"]:
        connect = (entrada.get("model_info") or {}).get("connect_timeout_seconds")
        if connect is not None:
            assert type(connect) in (int, float) and connect > 0, entrada["model_name"]
