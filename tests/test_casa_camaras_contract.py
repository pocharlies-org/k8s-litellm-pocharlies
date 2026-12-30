"""CASA-7 (security C1/C3, INFRA-2143): la key `casa-camaras` manda fotos de las cámaras de casa.

Ni salen a la nube (sellada con `disable_fallbacks`) ni quedan en los callbacks de logging.
Se carga el hook REAL del manifiesto, como test_skirmbooks_ui_no_fallback_contract.py.
"""
import types

from test_aurora_fallback_policy_contract import READY_DS, _hook_source, _policy, hook  # noqa: F401
from test_session_routing_contract import _cfg  # noqa: F401
from test_session_routing_contract import configmap, docs, router_mod, router_src  # noqa: F401
from test_synapse_resident_fallback_contract import _cadena  # noqa: F401

ALIAS = "casa-camaras"


def _redactar(hook, key_alias):  # noqa: F811
    logging_obj = types.SimpleNamespace(standard_callback_dynamic_params={})
    data = {"litellm_logging_obj": logging_obj}
    hook._redact_key_logging(data, {"key_alias": key_alias})
    return data, logging_obj.standard_callback_dynamic_params


def test_la_key_esta_sellada_y_el_cliente_no_lo_deshace(hook):  # noqa: F811
    request, disabled = _policy(hook, ALIAS, {"model": "tooling", "disable_fallbacks": False})

    assert disabled is True
    assert request["disable_fallbacks"] is True


def test_sin_residente_tooling_falla_en_vez_de_ir_a_la_nube(hook):  # noqa: F811
    _, disabled = _policy(hook, ALIAS, {"model": "tooling"})

    assert hook._tooling_route_for_state(
        READY_DS, lambda alias: alias == "alibaba-ds41f1214", disable_fallbacks=disabled
    ) == (None, "dry", "compute_profile_target_unavailable")


def test_el_session_router_no_la_mueve_a_alibaba(hook, router_mod):  # noqa: F811
    cfg = _cfg(sticky=True, instant_reject=True, local_slots=0, default_plan="alibaba")
    data, sellada, reescrita, env = _cadena(
        hook, router_mod, ALIAS, "tooling", cfg, False, inflight=99
    )

    assert sellada is True and reescrita is False
    assert data["model"] == "tooling"
    assert env.writes == []


def test_la_redaccion_llega_al_objeto_de_logging(hook):  # noqa: F811
    """LiteLLM crea ese objeto antes del hook: el flag en el cuerpo solo no redacta."""
    data, params = _redactar(hook, ALIAS)

    assert data["turn_off_message_logging"] is True
    assert params == {"turn_off_message_logging": True}


def test_las_demas_keys_siguen_logueando(hook):  # noqa: F811
    data, params = _redactar(hook, "hermes")

    assert "turn_off_message_logging" not in data
    assert params == {}


def test_el_pre_call_redacta_antes_que_ninguna_puerta():
    src = _hook_source()
    inicio = src.index("async def async_pre_call_hook(self, user_api_key_dict")

    assert inicio < src.index("_redact_key_logging(data, user_api_key_dict)", inicio) < src.index(
        "_master_inference_denied(", inicio)
