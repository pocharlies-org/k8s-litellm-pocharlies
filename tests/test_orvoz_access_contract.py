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
    assert {m["litellm_params"]["model"] for m in voices} == {f"openai/{s}" for s in SLUGS}
    for m in voices:
        # el fork desplegado no tiene TTS en `openrouter/`: va por `openai/` contra su API, sin reintentos
        assert m["litellm_params"]["api_base"] == "https://openrouter.ai/api/v1", m["model_name"]
        assert m["litellm_params"]["max_retries"] == 0, m["model_name"]
    for m in voices:
        price = m["litellm_params"]["input_cost_per_character"]
        # precio 0 = gasto 0 en el ledger y el max_budget de la key no muerde
        assert price > 0 or m["litellm_params"]["model"].endswith(":free"), m["model_name"]
        assert m["model_info"]["disable_background_health_check"] is True
        assert m["litellm_params"]["num_retries"] == 0


def _hook(env=None):
    return _gate_of(
        {"LITELLM_ORVOZ_ALLOWED_KEYS": KEY, "LITELLM_CHATGPT_ALLOWED_KEYS": "hermes",
         "OPENROUTER_ORVOZ_API_KEY": "x", **(env or {})},
        {"_orvoz_sanitize", "_orvoz_deployment_denied", "_orvoz_live_allowed"},
        {"ORVOZ_ALIAS_PREFIX", "ORVOZ_ALLOWED_KEY_ALIASES", "ORVOZ_STRIPPED_FIELDS",
         "ORVOZ_MAX_INPUT_CHARS", "ORVOZ_API_BASE"},
    )


def _sent(info, **extra):
    """Los kwargs de la llamada tal como llegan al hook de deployment."""
    return {"model_info": info, "api_key": "x", "api_base": "https://openrouter.ai/api/v1", **extra}


@pytest.mark.parametrize("override", [
    {"api_key": ""}, {"api_key": None}, {"api_key": "otra"},
    {"api_base": "https://otro.example/v1"}, {"custom_llm_provider": "chatgpt"},
])
def test_no_other_credential_or_destination_gets_through(override):
    """`custom_llm_provider: chatgpt` + `api_key: ""` mandaba el token OAuth a openrouter.ai."""
    info = _voices()[0]["model_info"]
    meta = {"user_api_key_alias": KEY}
    assert not _hook()._orvoz_deployment_denied(_sent(info, metadata=meta))
    assert _hook()._orvoz_deployment_denied(_sent(info, metadata=meta, **override))


def test_the_deployment_is_closed_under_its_real_name_and_id():
    """`model: openrouter/...` o el id del deployment no llevan el prefijo `orvoz-`."""
    gate = _hook()
    for voice in _voices():
        info = voice["model_info"]
        for bucket in ("metadata", "litellm_metadata"):
            assert gate._orvoz_deployment_denied(_sent(info, **{bucket: {"user_api_key_alias": "hermes"}}))
            assert not gate._orvoz_deployment_denied(_sent(info, **{bucket: {"user_api_key_alias": KEY}}))
        assert gate._orvoz_deployment_denied(_sent(info))
    assert not gate._orvoz_deployment_denied({"model_info": {}})


def test_client_fields_that_dodge_the_ledger_are_stripped_and_input_is_capped():
    gate = _hook()
    data = {"model": "orvoz-eleven-v4", "input": "hola", "voice": "george", "timeout": 0.5,
            "extra_body": {"models": ["x"]}, "provider": {}, "num_retries": 9, "fallbacks": ["x"]}
    assert gate._orvoz_sanitize(data) is None
    assert data == {"model": "orvoz-eleven-v4", "input": "hola", "voice": "george", "disable_fallbacks": True}
    assert gate._orvoz_sanitize({"input": "a" * 5000}) is None
    assert gate._orvoz_sanitize({"input": "a" * 4000, "instructions": "b" * 1001})


def test_the_temporary_key_gets_gpt_live_and_no_other_gpt_alias():
    gate = _hook()
    assert gate._orvoz_live_allowed("gpt-live-1-codex", KEY)
    assert not gate._orvoz_live_allowed("gpt-5.6-sol", KEY)
    assert not gate._orvoz_live_allowed("gpt-live-1-codex", "synapse")
    live = next(m for m in _config()[1]["model_list"] if m["model_name"] == "gpt-live-1-codex")
    # la suscripcion, nunca el saldo de OpenRouter: ni coste en el ledger ni su API key
    assert live["litellm_params"]["model"].startswith("chatgpt/")
    assert "openrouter" not in str(live).lower()
    assert KEY not in _chatgpt_env(), "no entra en la lista general"


def _chatgpt_env():
    dep = next(d for d in _docs() if d.get("kind") == "Deployment" and d["metadata"]["name"] == "litellm")
    return next(e["value"] for c in dep["spec"]["template"]["spec"]["containers"]
                for e in c.get("env", []) if e["name"] == "LITELLM_CHATGPT_ALLOWED_KEYS").split(",")


def test_the_voices_only_spend_from_their_own_capped_key():
    for voice in _voices():
        assert voice["litellm_params"]["api_key"] == "os.environ/OPENROUTER_ORVOZ_API_KEY"
    # sin esa key LiteLLM usaria la de la casa, sin limite: cerrado tambien para la key temporal
    closed = _hook({"OPENROUTER_ORVOZ_API_KEY": ""})
    assert closed._orvoz_deployment_denied(
        _sent(_voices()[0]["model_info"], metadata={"user_api_key_alias": KEY}))
    for name in ("litellm", "litellm-ovh"):
        dep = next(d for d in _docs() if d.get("kind") == "Deployment" and d["metadata"]["name"] == name)
        env = next(e for c in dep["spec"]["template"]["spec"]["containers"] if c["name"] == "litellm"
                   for e in c["env"] if e["name"] == "OPENROUTER_ORVOZ_API_KEY")
        assert env["valueFrom"]["secretKeyRef"] == {
            "name": "litellm-orvoz", "key": "OPENROUTER_ORVOZ_API_KEY", "optional": True}, name
