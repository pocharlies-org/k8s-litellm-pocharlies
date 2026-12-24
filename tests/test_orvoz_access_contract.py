"""INFRA-2005: las voces de pago `orvoz-*` solo las alcanza la key temporal de INFRA-2001."""
import pytest

from test_openrouter_access_contract import _config, _docs, _gate_of

PREFIX = "orvoz-"
KEY = "infra-2001-voz"
SLUGS = {
    "elevenlabs/eleven-v4", "elevenlabs/eleven-v3", "google/gemini-2.5-pro-tts",
    "inworld/inworld-tts-2", "bytedance-seed/seed-tts-3-0", "mistralai/voxtral-mini-tts-3-1",
    "fish-audio/drama-3", "fish-audio/s3-pro", "fish-audio/s3-pro:free",
}


def _gate(env):
    return _gate_of(env, {"_orvoz_access_denied"}, {"ORVOZ_ALIAS_PREFIX", "ORVOZ_ALLOWED_KEY_ALIASES"})


def _voices():
    return [m for m in _config()[1]["model_list"] if m["model_name"].startswith(PREFIX)]


@pytest.mark.parametrize("data", [
    {"model": "orvoz-eleven-v4"},
    {"model": "omnivoice-tts", "fallbacks": ["orvoz-eleven-v4"]},
    {"model": "omnivoice-tts", "fallbacks": [{"model": "orvoz-eleven-v3"}]},
])
def test_only_the_temporary_key_reaches_the_paid_voices(data):
    gate = _gate({"LITELLM_ORVOZ_ALLOWED_KEYS": KEY})
    assert not gate._orvoz_access_denied(data, KEY)[0]
    for other in ("master", "hermes", "synapse", "document-intake", ""):
        assert gate._orvoz_access_denied(data, other)[0], other
    assert _gate({})._orvoz_access_denied(data, KEY)[0], "sin variable, nadie"


def test_other_models_are_not_touched():
    assert not _gate({})._orvoz_access_denied({"model": "or-glm"}, "hermes")[0]


def test_both_cells_ship_the_allowlist():
    for name in ("litellm", "litellm-ovh"):
        dep = next(d for d in _docs() if d.get("kind") == "Deployment" and d["metadata"]["name"] == name)
        env = {e["name"]: e.get("value") for c in dep["spec"]["template"]["spec"]["containers"]
               if c["name"] == "litellm" for e in c["env"]}
        assert env["LITELLM_ORVOZ_ALLOWED_KEYS"] == KEY, name


def test_exactly_the_nine_voices_priced_and_without_probes():
    voices = _voices()
    assert {m["litellm_params"]["model"] for m in voices} == {f"openrouter/{s}" for s in SLUGS}
    for m in voices:
        price = m["litellm_params"]["input_cost_per_character"]
        # precio 0 = gasto 0 en el ledger y el max_budget de la key no muerde
        assert price > 0 or m["litellm_params"]["model"].endswith(":free"), m["model_name"]
        assert m["model_info"]["disable_background_health_check"] is True
        assert m["litellm_params"]["num_retries"] == 0
