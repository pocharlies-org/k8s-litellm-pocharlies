"""Los dos nombres de Qwen4 tienen dos destinos: el Splash del MacBook de Dani (8704) y el Infernix de dgx3.

El Mac va primero (`order: 1`) y solo tiene los pesos sin censura: contesta con ellos a los dos nombres (Dani,
31-12-2026). dgx3 (`order: 2`) distingue por el sello. Con los dos caidos da error visible y ningun otro modelo
contesta (INFRA-2040). Contra el Router real lo mide tests/integration/qwen4_fallback_chain.py.
"""
import pytest
import yaml

from manifest_docs import config_data

ALIAS = {
    "qwen4-35b": ("openai/pocharlies/Qwen4-35B-A3B-NVFP4-MLX", "qwen4-35b-macbook", "qwen4-35b-tp1", "refusal:0",
                  ["none", "low", "high", "xhigh"]),
    "qwen4-35b-uncensored": ("openai/pocharlies/Qwen4-35B-A3B-abliterated-Q4_K_M", "qwen4-35b-uncensored-macbook",
                             "qwen4-35b-uncensored-tp1", "refusal:1.5", ["none", "low", "medium", "xhigh"]),
}


def _config():
    return yaml.safe_load(config_data()["config.yaml"])


def _destinos(alias):
    mac, dgx3 = [m for m in _config()["model_list"] if m["model_name"] == alias]
    return mac, dgx3


@pytest.mark.parametrize("alias", ALIAS)
def test_primero_el_splash_del_mac_por_ip_literal_y_sin_reintentos(alias):
    modelo, id_mac, _, _, _ = ALIAS[alias]
    params, info = (_destinos(alias)[0][k] for k in ("litellm_params", "model_info"))
    assert params["model"] == modelo
    assert params["api_base"] == "http://100.82.219.103:8704/v1"
    assert params["api_key"] == "not-used"
    assert params["order"] == 1
    assert params["max_parallel_requests"] == 4
    assert params["num_retries"] == 0 and params["max_retries"] == 0
    assert "extra_body" not in params
    assert info["id"] == id_mac
    assert info["backend"] == "mac-casa"
    assert info["connect_timeout_seconds"] == 5


@pytest.mark.parametrize("alias", ALIAS)
def test_despues_dgx3_con_el_sello_de_cada_nombre(alias):
    _, _, id_dgx3, sello, _ = ALIAS[alias]
    params, info = (_destinos(alias)[1][k] for k in ("litellm_params", "model_info"))
    assert params["model"] == "openai/qwen4-35b-a3b"
    assert params["api_base"] == "http://qwen4-35b-a3b.llm.svc.cluster.local:8000/v1"
    assert params["order"] == 2
    assert params["num_retries"] == 0 and params["max_retries"] == 0
    assert params["extra_body"] == {"cache_salt": sello, "cache_prompt": False}
    assert info["id"] == id_dgx3
    assert info["backend"] == "dgx3"
    assert info["prefix_cache"] is False


@pytest.mark.parametrize("alias", ALIAS)
def test_los_dos_destinos_anuncian_lo_mismo(alias):
    """El menu, la vision y los limites no pueden depender de quien conteste."""
    mac, dgx3 = (d["model_info"] for d in _destinos(alias))
    propios = {"id", "backend", "connect_timeout_seconds", "prefix_cache"}
    assert {k: v for k, v in mac.items() if k not in propios} == {k: v for k, v in dgx3.items() if k not in propios}
    assert mac["supported_reasoning_efforts"] == ALIAS[alias][4]
    assert mac["disable_background_health_check"] is True


def test_ningun_qwen4_tiene_respaldo_en_otro_modelo():
    router = _config()["router_settings"]
    for clave in ("fallbacks", "context_window_fallbacks", "content_policy_fallbacks"):
        for arista in router.get(clave) or []:
            assert not set(arista) & set(ALIAS), (clave, arista)
    assert not router.get("default_fallbacks")
