"""DGX-2737: descubrimiento vivo de versiones nuevas en LiteLLM (Claude y GPT).

Claude `claude-*` pide el catalogo a Anthropic (`check_provider_endpoint: true`).
GPT `gpt-*` usa un comodin por cuenta y `chatgpt_quota.py` refresca
`litellm.models_by_provider["chatgpt"]` desde `/backend-api/codex/models`.
"""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "k8s" / "manifest.yaml"
CANARY = ROOT / "k8s-canary" / "canary.yaml"


def _docs(path=MANIFEST):
    return [d for d in yaml.safe_load_all(path.read_text()) if d]


def _config():
    cm = next(d for d in _docs() if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "litellm-config")
    return cm, yaml.safe_load(cm["data"]["config.yaml"])


def test_claude_comodin_consulta_el_catalogo_vivo_de_anthropic():
    _, cfg = _config()
    entries = [m for m in cfg["model_list"] if m["model_name"] == "claude-*"]
    assert entries
    assert all(m["litellm_params"].get("check_provider_endpoint") is True for m in entries)


def test_gpt_comodin_tiene_una_entrada_por_cuenta_y_mismo_auth_placeholder():
    _, cfg = _config()
    entries = [m for m in cfg["model_list"] if m["model_name"] == "gpt-*"]
    assert {m["model_info"]["id"] for m in entries} == {
        "gpt-acct-personal-wild", "gpt-acct-cloudblue-wild",
        "gpt-acct-speedo-wild", "gpt-acct-correo-wild"}
    assert len(entries) == 4
    for entry in entries:
        assert entry["litellm_params"]["model"] == "chatgpt/gpt-*"
        assert entry["litellm_params"]["chatgpt_auth_file"] == "/var/run/chatgpt-oauth/auth.json"
        assert entry["model_info"]["input_cost_per_token"] == 0
        assert entry["model_info"]["output_cost_per_token"] == 0
        assert entry["model_info"]["disable_background_health_check"] is True


def test_familias_probe_esta_en_la_puerta_gpt_y_sin_fallback_local():
    cm, _ = _config()
    assert '"familias-probe"' in cm["data"]["litellm_strip_params.py"]
    for path in (MANIFEST, CANARY):
        text = path.read_text()
        assert "familias-probe" in text


def test_chatgpt_quota_refresca_catalogo_y_arranca_hilo_en_litellm_real():
    cm, _ = _config()
    code = cm["data"]["chatgpt_quota.py"]
    assert "refresh_chatgpt_catalog" in code
    assert 'target["chatgpt"] = names' in code
    assert "threading.Thread" in code
