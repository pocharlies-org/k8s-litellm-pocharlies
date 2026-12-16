"""INFRA-940: la memoria de agentes (Hindsight) no degrada a ningun otro modelo, igual que `brain`.

SC-8040 (Dani, 16-12): todo su LLM pide `anthropic-haiku-5-5-sin-thinking` por la API key de pago. El salto
`gpt-6-luna` -> Haiku de DGX-1904 se retiro con Luna, y la key ya no entra a las cuentas ChatGPT.

Se carga el hook REAL del manifiesto, como test_skirmbooks_ui_no_fallback_contract.py.
"""
import pytest

from test_aurora_fallback_policy_contract import _policy, hook  # noqa: F401


def test_la_clave_de_hindsight_esta_sellada(hook):  # noqa: F811
    request, disabled = _policy(hook, "hindsight", {"disable_fallbacks": False})

    assert disabled is True
    assert request == {"disable_fallbacks": True}
    assert "hindsight" in hook.NO_FALLBACK_KEY_ALIASES
    assert "hindsight" not in hook.KEY_DIRECT_FALLBACK_MODELS


@pytest.mark.parametrize("model", ["anthropic-haiku-5-5-sin-thinking", "gpt-6-luna", "qwen38-flash-next", "bge-reranker"])
def test_hindsight_sellada_con_cualquier_modelo(hook, model):  # noqa: F811
    request, disabled = _policy(hook, "hindsight", {"model": model, "fallbacks": ["gpt-6.2-sol"]})

    assert disabled is True
    assert request["disable_fallbacks"] is True
