"""INFRA-2030: `qwen4-35b` es el Qwen4 del Splash del MacBook de Dani (8704); el abliterado sigue en dgx3.

Dormido el Mac o parado Splash, cae al residente local y luego a DeepSeek: el corte de conexion a 5 s y la
ausencia de reintentos hacen que el salto sea inmediato. Contra el Router real lo mide
tests/integration/qwen4_fallback_chain.py.
"""
import yaml

from manifest_docs import config_data


def _config():
    return yaml.safe_load(config_data()["config.yaml"])


def _entrada(alias):
    (entrada,) = [m for m in _config()["model_list"] if m["model_name"] == alias]
    return entrada


def test_va_al_splash_por_ip_literal_sin_sello_ni_reintentos():
    entrada = _entrada("qwen4-35b")
    params, info = entrada["litellm_params"], entrada["model_info"]
    assert params["model"] == "openai/pocharlies/Qwen4-35B-A3B-NVFP4-MLX"
    assert params["api_base"] == "http://100.82.219.103:8704/v1"
    assert params["api_key"] == "not-used"
    assert params["max_parallel_requests"] == 4
    assert params["num_retries"] == 0 and params["max_retries"] == 0
    assert "extra_body" not in params
    assert info["id"] == "qwen4-35b-macbook"
    assert info["backend"] == "mac-casa"
    assert info["connect_timeout_seconds"] == 5
    assert info["disable_background_health_check"] is True
    assert info["supported_reasoning_efforts"] == ["none", "low", "high", "xhigh"]


def test_el_abliterado_sigue_en_dgx3_con_su_sello():
    params = _entrada("qwen4-35b-uncensored")["litellm_params"]
    assert params["api_base"] == "http://qwen4-35b-a3b.llm.svc.cluster.local:8000/v1"
    assert params["extra_body"] == {"cache_salt": "refusal:1.5", "cache_prompt": False}


def test_respaldo_en_orden_y_ninguno_para_el_abliterado():
    fallbacks = {k: v for arista in _config()["router_settings"]["fallbacks"] for k, v in arista.items()}
    assert fallbacks["qwen4-35b"] == ["qwen38-flash-next", "deepseek-v41-flash"]
    assert "qwen4-35b-uncensored" not in fallbacks
