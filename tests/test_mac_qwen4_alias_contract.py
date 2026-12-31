"""Los dos destinos de `qwen4-35b-uncensored`: el Splash del MacBook de Dani (8704) y el Infernix de dgx3.

El Mac va primero (`order: 1`) con los pesos sin censura y sin sello; dgx3 (`order: 2`) lleva su sello `refusal:1.5`.
`qwen4-35b` sigue solo en el Splash del MacBook, sin fallback (INFRA-2030 / INFRA-2040). Con los dos destinos caidos
da error visible y ningun otro modelo contesta. Contra el Router real lo mide tests/integration/qwen4_fallback_chain.py.
"""
import yaml

from manifest_docs import config_data

UNCENSORED = {
    "modelo_mac": "openai/pocharlies/Qwen4-35B-A3B-abliterated-Q4_K_M",
    "id_mac": "qwen4-35b-uncensored-macbook",
    "id_dgx3": "qwen4-35b-uncensored-tp1",
    "sello": "refusal:1.5",
    "efforts": ["none", "low", "medium", "xhigh"],
}


def _config():
    return yaml.safe_load(config_data()["config.yaml"])


def _entrada(alias):
    (entrada,) = [m for m in _config()["model_list"] if m["model_name"] == alias]
    return entrada


def _destinos(alias):
    mac, dgx3 = [m for m in _config()["model_list"] if m["model_name"] == alias]
    return mac, dgx3


def test_va_al_splash_por_ip_literal_sin_sello_ni_reintentos():
    entrada = _entrada("qwen4-35b")
    params, info = entrada["litellm_params"], entrada["model_info"]
    assert params["model"] == "openai/pocharlies/Qwen4-35B-A3B-NVFP4-MLX"
    assert params["api_base"] == "http://100.82.219.103:8704/v1"
    assert params["api_key"] == "not-used"
    assert params["max_parallel_requests"] == 4
    assert params["num_retries"] == 0 and params["max_retries"] == 0
    assert "order" not in params
    assert "extra_body" not in params
    assert info["id"] == "qwen4-35b-macbook"
    assert info["backend"] == "mac-casa"
    assert info["connect_timeout_seconds"] == 5
    assert info["disable_background_health_check"] is True
    assert info["supported_reasoning_efforts"] == ["none", "low", "high", "xhigh"]


def test_el_uncensored_va_primero_al_splash_del_mac_sin_sello_ni_reintentos():
    params, info = (_destinos("qwen4-35b-uncensored")[0][k] for k in ("litellm_params", "model_info"))
    assert params["model"] == UNCENSORED["modelo_mac"]
    assert params["api_base"] == "http://100.82.219.103:8704/v1"
    assert params["api_key"] == "not-used"
    assert params["order"] == 1
    assert params["max_parallel_requests"] == 4
    assert params["num_retries"] == 0 and params["max_retries"] == 0
    assert "extra_body" not in params
    assert info["id"] == UNCENSORED["id_mac"]
    assert info["backend"] == "mac-casa"
    assert info["connect_timeout_seconds"] == 5
    assert info["disable_background_health_check"] is True
    assert info["supported_reasoning_efforts"] == UNCENSORED["efforts"]


def test_el_uncensored_cae_a_dgx3_con_su_sello():
    params, info = (_destinos("qwen4-35b-uncensored")[1][k] for k in ("litellm_params", "model_info"))
    assert params["model"] == "openai/qwen4-35b-a3b"
    assert params["api_base"] == "http://qwen4-35b-a3b.llm.svc.cluster.local:8000/v1"
    assert params["order"] == 2
    assert params["num_retries"] == 0 and params["max_retries"] == 0
    assert params["extra_body"] == {"cache_salt": UNCENSORED["sello"], "cache_prompt": False}
    assert info["id"] == UNCENSORED["id_dgx3"]
    assert info["backend"] == "dgx3"
    assert info["prefix_cache"] is False


def test_los_dos_destinos_del_uncensored_anuncian_lo_mismo():
    """El menu, la vision y los limites no pueden depender de quien conteste."""
    mac, dgx3 = (d["model_info"] for d in _destinos("qwen4-35b-uncensored"))
    propios = {"id", "backend", "connect_timeout_seconds", "prefix_cache"}
    assert {k: v for k, v in mac.items() if k not in propios} == {k: v for k, v in dgx3.items() if k not in propios}


def test_ningun_qwen4_tiene_respaldo_en_otro_modelo():
    router = _config()["router_settings"]
    for clave in ("fallbacks", "context_window_fallbacks", "content_policy_fallbacks"):
        for arista in router.get(clave) or []:
            assert not set(arista) & {"qwen4-35b", "qwen4-35b-uncensored"}, (clave, arista)
    assert not router.get("default_fallbacks")
