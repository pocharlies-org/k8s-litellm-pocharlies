"""INFRA-1991: `glimmer-1.5MBPRO` es el Splash del MacBook de Dani, sin respaldo ni sondeo.

Dormido el Mac o parado Splash, el error tiene que ser visible: ni fallback a otro modelo, ni sondeo
de fondo (carga ~20 GB en el portatil), ni nombre MagicDNS. El corte de conexion lo pone el hook del
deployment; contra el Router real lo mide tests/integration/mac_splash_connect_timeout.py.

31-12-2026 (Dani, encargo OpenChat / Open WebUI): el par `glimmer-1.5MBPRO-uncensored` es la
variante sin censura del mismo Splash, con los mismos parametros, `ui_order` 120 (junto al 110 del
otro glimmer), puerta de keys `UNCENSORED_GATED_ALIASES` (OpenChat usa `open-webui-v3`) y sin fallback.
"""
import httpx
import pytest
import yaml

from manifest_docs import config_data, hook_gate

ALIAS = "glimmer-1.5MBPRO"
UNCENSORED = "glimmer-1.5MBPRO-uncensored"
MODELOS = {
    ALIAS: "openai/meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K",
    UNCENSORED: "openai/mlx-community/Muse-Glimmer-1.5-30B-Uncensored-MLX-4bit",
}


def _config():
    return yaml.safe_load(config_data()["config.yaml"])


def _entrada(alias=ALIAS):
    (entrada,) = [m for m in _config()["model_list"] if m["model_name"] == alias]
    return entrada


def _bound(kwargs):
    mod = hook_gate({"_bound_connect_timeout"}, set(), {})
    mod.httpx = httpx
    return mod._bound_connect_timeout(kwargs)


@pytest.mark.parametrize("alias", [ALIAS, UNCENSORED])
def test_va_al_splash_por_ip_literal_sin_clave_ni_sondeo(alias):
    entrada = _entrada(alias)
    params = entrada["litellm_params"]
    assert params["model"] == MODELOS[alias]
    assert params["api_base"] == "http://100.82.219.103:8703/v1"
    assert params["api_key"] == "not-used"
    assert params["num_retries"] == 0
    assert params["max_retries"] == 0
    assert params["timeout"] == 600
    info = entrada["model_info"]
    assert info["disable_background_health_check"] is True
    assert info["connect_timeout_seconds"] == 5
    assert info["ui_group"] == "Local · gratis"
    assert info["cooldown_time"] == 0


def test_el_uncensored_es_el_gemelo_del_glimmer():
    """Mismos parametros que `glimmer-1.5MBPRO`; solo cambian modelo, nombre y `ui_order`."""
    censurado, uncensored = _entrada(ALIAS), _entrada(UNCENSORED)
    assert {k: v for k, v in uncensored["litellm_params"].items() if k != "model"} == {
        k: v for k, v in censurado["litellm_params"].items() if k != "model"
    }
    assert {k: v for k, v in uncensored["model_info"].items() if k not in ("name", "ui_order")} == {
        k: v for k, v in censurado["model_info"].items() if k not in ("name", "ui_order")
    }
    assert uncensored["model_info"]["ui_order"] == censurado["model_info"]["ui_order"] + 10


def test_uncensored_entra_en_la_puerta_de_keys_y_sin_fallback():
    mod = hook_gate(
        {"_uncensored_access_denied", "_apply_uncensored_fallback_policy"},
        {"UNCENSORED_GATED_ALIASES", "UNCENSORED_ORDERED_ALIASES", "TOOLING_UNCENSORED_ALIASES",
         "TOOLING_UNCENSORED_MODE_TARGETS", "UNCENSORED_ALLOWED_KEY_ALIASES"},
        {},
    )
    assert UNCENSORED in mod.UNCENSORED_GATED_ALIASES
    assert mod._uncensored_access_denied(UNCENSORED, "open-webui-v3") == (False, None)
    assert mod._uncensored_access_denied(UNCENSORED, "una-key-cualquiera")[0] is True
    data = {"model": UNCENSORED}
    assert mod._apply_uncensored_fallback_policy(data, UNCENSORED, UNCENSORED) is True
    assert data["disable_fallbacks"] is True


def test_sin_fallback_de_ida_ni_de_vuelta():
    router = _config()["router_settings"]
    for alias in (ALIAS, UNCENSORED):
        for clave in ("fallbacks", "context_window_fallbacks", "content_policy_fallbacks"):
            for arista in router.get(clave) or []:
                for origen, destinos in arista.items():
                    assert origen not in (alias, "*")
                    assert alias not in destinos
        assert alias not in (router.get("model_group_alias") or {})
    assert not router.get("default_fallbacks")


@pytest.mark.parametrize("alias", [ALIAS, UNCENSORED])
def test_el_hook_corta_la_conexion_sin_recortar_la_lectura(alias):
    kwargs = {"model_info": _entrada(alias)["model_info"], "timeout": 600}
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
