"""INFRA-2360: un `claude-*` sin cuenta con hueco cae a `local-flash`, nunca a un proveedor de pago.

Dani (31-12-2026, INFRA-2129 4511): cuando ninguna cuenta Claude tiene hueco, el turno
lo atiende un modelo local y al volver la cuota `claude-*` vuelve a Claude. El salto es
POR PETICION (`data["fallbacks"] = ["local-flash"]`), no una arista de
`router_settings.fallbacks`; el destino es un alias local con `model_group_alias` al
residente y sin salida a Alibaba/OpenRouter/otro proveedor de pago.
"""
import ast, copy, types
from pathlib import Path

import pytest, yaml


RAIZ = Path(__file__).resolve().parents[1]
MANIFEST = RAIZ / "k8s" / "manifest.yaml"
DOCS = [d for d in yaml.safe_load_all(MANIFEST.read_text()) if d]
CM = next(d for d in DOCS if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "litellm-config")
CFG = yaml.safe_load(CM["data"]["config.yaml"])

WANT_FN = {
    "_apply_key_fallback_policy",
    "_auth_field",
    "_claude_local_fallback",
    "_resolve_key_label",
}
WANT_CONST = {
    "CLAUDE_LOCAL_FALLBACK",
    "KEY_DIRECT_FALLBACK_MODELS",
    "NO_FALLBACK_KEY_ALIASES",
}


def _hook_source():
    return CM["data"]["litellm_strip_params.py"]


def _cargar_hook():
    """Extrae del hook embebido solo las funciones y constantes de este contrato."""
    arbol = ast.parse(_hook_source())
    nodos = []
    for n in arbol.body:
        if isinstance(n, ast.FunctionDef) and n.name in WANT_FN:
            nodos.append(n)
        elif isinstance(n, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id in WANT_CONST for t in n.targets
        ):
            nodos.append(n)
    faltan = WANT_FN - {n.name for n in nodos if isinstance(n, ast.FunctionDef)}
    assert not faltan, f"el hook ya no define: {sorted(faltan)}"
    modulo = types.ModuleType("respaldo_local_claude")
    modulo.copy = copy
    exec(compile(ast.Module(body=nodos, type_ignores=[]), "<hook>", "exec"), modulo.__dict__)
    return modulo


@pytest.fixture(scope="module")
def hook():
    return _cargar_hook()


def _key(alias):
    return {"key_alias": alias}


def test_el_destino_es_local_flash_y_no_un_proveedor_de_pago(hook):
    assert hook.CLAUDE_LOCAL_FALLBACK == "local-flash"
    alias = CFG["router_settings"]["model_group_alias"]
    assert alias["local-flash"] == "deepseek-v41-flash"
    target = alias["local-flash"]
    deployments = [m for m in CFG["model_list"] if m["model_name"] == target]
    assert deployments, f"sin deployments para el respaldo local {target!r}"
    for dep in deployments:
        params = dep["litellm_params"]
        assert params["api_base"].endswith(".llm.svc.cluster.local:8000/v1"), params
        assert str(params["model"]).startswith("openai/deepseek-"), params


def test_sin_arista_claude_en_el_grafo_del_router():
    for edge in CFG["router_settings"].get("fallbacks") or ():
        for group in edge:
            assert not str(group).startswith("claude-"), edge
    local = CFG["router_settings"]["model_group_alias"]["local-flash"]
    assert local not in {str(g) for edge in (CFG["router_settings"].get("fallbacks") or ()) for g in edge}


def test_claude_sin_hueco_estampa_salto_local_por_peticion(hook):
    data = {"model": "claude-sonnet-5-6"}
    disabled, used = hook._claude_local_fallback(data, _key("orca-atlantic"))
    assert (disabled, used) == (False, True)
    assert data == {"model": "claude-sonnet-5-6", "fallbacks": ["local-flash"]}


def test_el_sello_de_compania_se_levanta_solo_para_el_salto_local(hook):
    data = {"model": "claude-sonnet-5-6", "disable_fallbacks": True}
    disabled, used = hook._claude_local_fallback(
        data, _key("orca-atlantic"), fallbacks_disabled=True, company_sealed=True
    )
    assert (disabled, used) == (False, True)
    assert "disable_fallbacks" not in data
    assert data["fallbacks"] == ["local-flash"]


def test_un_sello_del_cliente_o_de_la_key_se_respeta(hook):
    cliente = {"model": "claude-sonnet-5-6", "disable_fallbacks": True}
    disabled, used = hook._claude_local_fallback(
        cliente, _key("orca-atlantic"), fallbacks_disabled=True, company_sealed=False
    )
    assert (disabled, used) == (True, False)
    assert cliente == {"model": "claude-sonnet-5-6", "disable_fallbacks": True}

    for alias in ("claude-cloudblue", "nova", "hindsight"):
        data = {"model": "claude-sonnet-5-6"}
        disabled = hook._apply_key_fallback_policy(data, _key(alias))
        disabled, used = hook._claude_local_fallback(
            data, _key(alias), fallbacks_disabled=disabled, company_sealed=False
        )
        assert disabled is True and used is False, alias
        assert data["disable_fallbacks"] is True and "fallbacks" not in data, alias


def test_otro_modelo_no_recibe_el_salto(hook):
    data = {"model": "qwen38-flash-next"}
    disabled, used = hook._claude_local_fallback(data, _key("orca-atlantic"))
    assert (disabled, used) == (False, False)
    assert "fallbacks" not in data

    # El gate de compania puede reescribir un claude-* al residente: ya no es claude-*.
    data = {"model": "qwen38-flash-next"}
    disabled, used = hook._claude_local_fallback(data, _key("orca-atlantic"), company_sealed=True)
    assert (disabled, used) == (False, False)
    assert "fallbacks" not in data


def test_el_hook_aplica_el_salto_tras_la_politica_de_compania():
    src = _hook_source()
    i_company = src.index('getattr(session_router, "apply_company_policy", None)')
    i_claude = src.index("fallbacks_disabled, _claude_fb = _claude_local_fallback(")
    i_session = src.index("session_rerouted = await session_router.apply_session_routing(")
    assert i_company < i_claude < i_session
