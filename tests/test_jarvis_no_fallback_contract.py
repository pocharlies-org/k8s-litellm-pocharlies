"""SC-7517 (Dani 08-12): la visión de Jarvis siempre en el residente, nunca a Alibaba.

Se carga el hook REAL del manifiesto, como test_hindsight_no_fallback_contract.py.
"""
from test_aurora_fallback_policy_contract import _policy, hook  # noqa: F401


def test_la_clave_de_jarvis_esta_sellada(hook):  # noqa: F811
    request, disabled = _policy(hook, "jarvis", {"disable_fallbacks": False})

    assert disabled is True
    assert request == {"disable_fallbacks": True}
    assert "jarvis" in hook.NO_FALLBACK_KEY_ALIASES


def test_local_flash_de_jarvis_solo_sale_si_es_texto(hook):  # noqa: F811
    """INFRA-2262, condición de security: imagen en el turno, en el historial o en un tool_result = en casa."""
    imagen = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}
    texto = {"role": "user", "content": [{"type": "text", "text": "hola"}]}
    casos = (
        ({"messages": [texto]}, False),
        ({"input": "hola"}, False),
        ({"messages": [{"role": "user", "content": [imagen]}]}, True),
        ({"messages": [{"role": "user", "content": [imagen]}, texto]}, True),
        ({"messages": [{"role": "user", "content": [{"type": "tool_result", "content": [imagen]}]}]}, True),
        ({"input": [{"type": "function_call_output", "output": [{"type": "input_image", "file_id": "f"}]}]}, True),
        ({"messages": [{"role": "user", "content": object()}]}, True),
    )
    for data, sellada in casos:
        request = {"model": "qwen38-flash-next", **data}
        assert hook._apply_key_fallback_policy(request, {"key_alias": "jarvis"}, "local-flash") is sellada, data
