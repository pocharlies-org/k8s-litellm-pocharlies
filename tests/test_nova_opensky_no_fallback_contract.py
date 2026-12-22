"""NOVA-3 (security, 22-12-2026): la key `nova` sellada; con banco de memoria nada sale a Alibaba.

`nova` pedia `local-flash` sin sello y el session router (DGX-2418) lo reescribia a
`alibaba-ds41f1214` por carga o con el residente caido. En `NO_FALLBACK_KEY_ALIASES`, toda
peticion de la key sale sellada: el session router la deja en casa o falla a la vista, y el
Router no sigue fallbacks. La rama explicita de `auto` sin banco a `alibaba-q38-flash` sigue
funcionando: ya es Alibaba y el sello solo apaga desvios automaticos.

NOVA-9 C8: `opensky-mac` tambien entra para que elegir `local-flash` a mano en la app no se
escape a Alibaba por carga. El sello no le quita sus otros modelos permitidos (GPT y Opus
explicitos): solo apaga desvios automaticos, no reescribe ni bloquea el modelo pedido.
"""
import yaml
import pytest

from test_aurora_fallback_policy_contract import READY_TP, _policy, hook  # noqa: F401
from test_session_routing_contract import _cfg  # noqa: F401
from test_session_routing_contract import configmap, docs, router_mod, router_src  # noqa: F401
from test_synapse_resident_fallback_contract import _cadena  # noqa: F401

ALIASES = ("nova", "opensky-mac")
RESIDENTES = ("qwen38-flash-next", "deepseek-v41-flash")  # destinos concretos de `local-flash`
OTROS_OPEN_SKY = ("gpt-6-luna", "gpt-6.3-astra", "claude-opus-5-5")
STT_MODELOS = ("stt", "stt-turbo", "whisper-1", "stt-vivo", "stt-parakeet")
NUBE = "alibaba-q38-flash"


@pytest.mark.parametrize("key_alias", ALIASES)
def test_la_key_esta_sellada_salvo_stt_en_nova(hook, key_alias):  # noqa: F811
    assert key_alias in hook.NO_FALLBACK_KEY_ALIASES

    request, disabled = _policy(
        hook, key_alias, {"model": "local-flash", "disable_fallbacks": False}
    )

    assert disabled is True
    assert request == {"model": "local-flash", "disable_fallbacks": True}


def test_opensky_mac_no_tiene_excepciones(hook):  # noqa: F811
    assert "opensky-mac" not in hook.KEY_DIRECT_FALLBACK_MODELS


def test_nova_solo_excepciona_stt(hook):  # noqa: F811
    assert set(hook.KEY_DIRECT_FALLBACK_MODELS["nova"]) == set(STT_MODELOS)


@pytest.mark.parametrize("modelo", STT_MODELOS)
def test_nova_stt_no_se_sella_y_cae_solo_a_casa(hook, configmap, modelo):  # noqa: F811
    """STT cae a `stt-turbo-mac`; sellarlo dejaria a Nova sorda si cae `stt-vivo`."""
    request, disabled = _policy(hook, "nova", {"model": modelo})

    assert disabled is False
    assert "disable_fallbacks" not in request
    assert "fallbacks" not in request

    config = yaml.safe_load(configmap["data"]["config.yaml"])
    fallbacks = {
        source: destinations
        for edge in config["router_settings"].get("fallbacks") or []
        for source, destinations in edge.items()
    }
    destinos = fallbacks.get(modelo)
    assert destinos
    assert not any(str(destino).startswith("alibaba-") for destino in destinos)


@pytest.mark.parametrize("key_alias", ALIASES)
@pytest.mark.parametrize("modelo", RESIDENTES)
@pytest.mark.parametrize(
    "cfg, resident_ready, entorno",
    [
        (
            dict(sticky=True, instant_reject=True, local_slots=0, default_plan="alibaba"),
            True,
            {"inflight": 99},
        ),
        (dict(sticky=True, instant_reject=True), False, {"bound": "local"}),
    ],
    ids=["residente-lleno", "residente-caido"],
)
def test_local_flash_se_queda_en_casa_o_falla_a_la_vista(  # noqa: F811
    hook, router_mod, key_alias, modelo, cfg, resident_ready, entorno
):
    data, sellada, reescrita, env = _cadena(
        hook, router_mod, key_alias, modelo, _cfg(**cfg), resident_ready, **entorno
    )

    assert sellada is True and data["disable_fallbacks"] is True
    assert reescrita is False and data["model"] == modelo
    assert env.writes == []
    assert "alibaba" not in str(data)


@pytest.mark.parametrize("resident_ready", [True, False], ids=["residente-ready", "residente-caido"])
def test_nova_explicita_alibaba_q38_flash_sigue_funcionando(hook, router_mod, resident_ready):  # noqa: F811
    """Sin banco de memoria, `auto` elige Alibaba explicitamente; el sello no lo impide."""
    cfg = _cfg(sticky=True, instant_reject=True, local_slots=0, default_plan="alibaba")
    data, sellada, reescrita, env = _cadena(
        hook, router_mod, "nova", NUBE, cfg, resident_ready, inflight=99
    )

    assert sellada is True and data["disable_fallbacks"] is True
    assert reescrita is False and data["model"] == NUBE
    assert env.writes == []


@pytest.mark.parametrize("modelo", OTROS_OPEN_SKY)
def test_opensky_mac_conserva_sus_otros_modelos_permitidos(hook, router_mod, configmap, modelo):  # noqa: F811
    """El sello no sustituye ni veta los modelos explicitos de la allowlist de opensky-mac."""
    request, disabled = _policy(hook, "opensky-mac", {"model": modelo})

    assert disabled is True
    assert request == {"model": modelo, "disable_fallbacks": True}

    data, sellada, reescrita, env = _cadena(
        hook,
        router_mod,
        "opensky-mac",
        modelo,
        _cfg(sticky=True, instant_reject=True, local_slots=0, default_plan="alibaba"),
        True,
        inflight=99,
    )

    assert sellada is True and data["disable_fallbacks"] is True
    assert reescrita is False and data["model"] == modelo
    assert env.writes == []

    config = yaml.safe_load(configmap["data"]["config.yaml"])
    fallbacks = config["router_settings"].get("fallbacks") or []
    assert not any(modelo in edge for edge in fallbacks)
    assert config["router_settings"].get("default_fallbacks") is None
