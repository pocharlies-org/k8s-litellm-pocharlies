"""SC-7517 (Dani 08-12): la visión de Jarvis siempre en el residente, nunca a Alibaba.

Se carga el hook REAL del manifiesto, como test_hindsight_no_fallback_contract.py.
"""
from test_aurora_fallback_policy_contract import _policy, hook  # noqa: F401


def test_la_clave_de_jarvis_esta_sellada(hook):  # noqa: F811
    request, disabled = _policy(hook, "jarvis", {"disable_fallbacks": False})

    assert disabled is True
    assert request == {"disable_fallbacks": True}
    assert "jarvis" in hook.NO_FALLBACK_KEY_ALIASES
