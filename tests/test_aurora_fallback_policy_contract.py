"""Aurora keeps the local tooling resident and fails closed without it.

There are two independent failure paths to cover:

* missing local alias: the pre-call hook must not invent another route;
* registered but unhealthy local deployment: LiteLLM's Router otherwise follows
  ``router_settings.fallbacks`` after the hook returns.

The first is controlled while resolving the tooling profile. The second is the
top-level ``disable_fallbacks`` kwarg consumed by LiteLLM v1.96.0's Router. Other
keys retain the shared, availability-oriented fallback graph.
"""
import ast
import copy
import types
from pathlib import Path

import pytest
import yaml


MANIFEST = Path(__file__).resolve().parents[1] / "k8s" / "manifest.yaml"

WANT_FN = {
    "_apply_key_fallback_policy",
    "_key_tooling_fallbacks",
    "_auth_field",
    "_component_is_ready",
    "_compute_mode_allows_local",
    "_ready_tooling_modes",
    "_resolve_key_label",
    "_select_ready_tooling_mode",
    "_solo_texto",
    "_tooling_mode_for_model",
    "_tooling_route_for_state",
    "_tooling_target_for_compute_mode",
}
WANT_CONST = {
    "KEY_DIRECT_FALLBACK_MODELS",
    "KEY_TOOLING_FALLBACKS",
    "MEDIA_KEYS",
    "MEDIA_PART_TYPES",
    "NO_FALLBACK_KEY_ALIASES",
    "TOOLING_FALLBACKS",
    "TOOLING_MODE_COMPONENTS",
    "TOOLING_MODE_TARGETS",
    "TOOLING_PROFILE_ALIASES",
    "TOOLING_UNCENSORED_ALIASES",
    "TOOLING_UNCENSORED_MODE_TARGETS",
}


def _hook_source():
    return next(
        doc["data"]["litellm_strip_params.py"]
        for doc in yaml.safe_load_all(MANIFEST.read_text())
        if doc
        and doc.get("kind") == "ConfigMap"
        and doc["metadata"]["name"] == "litellm-config"
    )


@pytest.fixture(scope="module")
def hook():
    tree = ast.parse(_hook_source())
    keep = [
        node
        for node in tree.body
        if (isinstance(node, ast.FunctionDef) and node.name in WANT_FN)
        or (
            isinstance(node, ast.Assign)
            and any(getattr(target, "id", "") in WANT_CONST for target in node.targets)
        )
    ]
    missing = WANT_FN - {
        node.name for node in keep if isinstance(node, ast.FunctionDef)
    }
    assert not missing, f"el hook ya no define: {sorted(missing)}"
    module = types.ModuleType("aurora_fallback_policy")
    module.copy = copy  # import del hook que usa _apply_key_fallback_policy
    exec(
        compile(ast.Module(body=keep, type_ignores=[]), "<hook>", "exec"),
        module.__dict__,
    )
    return module


READY_TP = {
    "phase": "ready",
    "desired_mode": "llm-tp",
    "effective_mode": "llm-tp",
    "components": {
        "dgx1": [{"name": "deepseek-worker", "ready": True,
                  "desired_replicas": 1, "ready_replicas": 1}],
        "dgx2": [{"name": "deepseek-head", "ready": True,
                  "desired_replicas": 1, "ready_replicas": 1}],
    },
}


def _policy(hook, key_alias, data=None):
    request = {} if data is None else data
    disabled = hook._apply_key_fallback_policy(
        request, {"key_alias": key_alias}
    )
    return request, disabled


def test_aurora_uses_the_healthy_local_resident(hook):
    request, disabled = _policy(hook, "aurora-rca")
    live = lambda alias: alias == "qwen38-flash-next"

    assert disabled is True
    assert request["disable_fallbacks"] is True
    assert hook._tooling_route_for_state(
        READY_TP, live, disable_fallbacks=disabled
    ) == ("qwen38-flash-next", "primary", None)


def test_aurora_falla_cerrado_si_el_alias_local_no_esta(hook):
    _, disabled = _policy(hook, "aurora-rca")
    nada_vivo = lambda alias: False

    assert hook._tooling_route_for_state(
        READY_TP, nada_vivo, disable_fallbacks=disabled
    ) == (None, "dry", "compute_profile_target_unavailable")


def test_registered_but_unhealthy_keeps_the_router_kill_switch(hook):
    """The hook sees registration, not backend health; the Router sees health.

    Returning the local alias together with the top-level flag is therefore the
    exact hand-off needed for LiteLLM to raise the local error instead of following
    any global fallback edge.
    """
    request, disabled = _policy(
        hook, "aurora-rca", {"disable_fallbacks": False}
    )
    registered_but_unhealthy = lambda alias: alias == "qwen38-flash-next"

    assert hook._tooling_route_for_state(
        READY_TP, registered_but_unhealthy, disable_fallbacks=disabled
    ) == ("qwen38-flash-next", "primary", None)
    assert request == {"disable_fallbacks": True}


@pytest.mark.parametrize("key_alias", ["hermes", "open-webui", "keep", "unknown"])
def test_las_demas_keys_caen_al_gemelo_cloud(hook, key_alias):
    """24-09-2026: sin residente vivo, el resto de keys (Hermes, Open WebUI, ...)
    cae a `alibaba-q38-flash`; Aurora y Synapse no (tests de arriba y de abajo)."""
    request, disabled = _policy(hook, key_alias)
    solo_cloud = lambda alias: alias == "alibaba-q38-flash"

    assert disabled is False
    assert "disable_fallbacks" not in request
    assert hook._tooling_route_for_state(
        READY_TP, solo_cloud, disable_fallbacks=disabled
    ) == ("alibaba-q38-flash", "degraded", "compute_profile_target_unavailable")


@pytest.mark.parametrize("key_alias", ["aurora-rca", "synapse"])
def test_aurora_y_synapse_no_caen_a_la_nube(hook, key_alias):
    _, disabled = _policy(hook, key_alias)
    solo_cloud = lambda alias: alias == "alibaba-q38-flash"

    assert disabled is True
    assert hook._tooling_route_for_state(
        READY_TP, solo_cloud, disable_fallbacks=disabled
    ) == (None, "dry", "compute_profile_target_unavailable")


@pytest.mark.parametrize("key_alias,sale", [("aurora-rca", True), ("jarvis", True), ("hindsight", False),
                                            ("brain", False)])
def test_local_flash_pedido_por_su_nombre(hook, key_alias, sale):
    """INFRA-2262: el sello se mira con el nombre pedido; el del perfil, pedido directo, sigue sellado."""
    data = {"model": "qwen38-flash-next", "messages": [{"role": "user", "content": "hola"}]}
    assert hook._apply_key_fallback_policy(dict(data), {"key_alias": key_alias}, "local-flash") is not sale
    assert hook._apply_key_fallback_policy(dict(data), {"key_alias": key_alias}) is True


def test_policy_is_wired_before_tooling_resolution():
    source = _hook_source()
    tree = ast.parse(source)
    method = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "async_pre_call_hook"
    )
    policy_call = next(
        node
        for node in ast.walk(method)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_apply_key_fallback_policy"
    )
    resolution_calls = [
        node
        for node in ast.walk(method)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_resolve_tooling_profile"
    ]

    assert len(resolution_calls) == 1
    for call in resolution_calls:
        keyword = next(
            (item for item in call.keywords if item.arg == "disable_fallbacks"),
            None,
        )
        assert keyword is not None
        assert isinstance(keyword.value, ast.Name)
        assert keyword.value.id == "fallbacks_disabled"
        assert policy_call.lineno < call.lineno


def test_global_tooling_fallback_remains_for_every_other_key():
    config = next(
        yaml.safe_load(doc["data"]["config.yaml"])
        for doc in yaml.safe_load_all(MANIFEST.read_text())
        if doc
        and doc.get("kind") == "ConfigMap"
        and doc["metadata"]["name"] == "litellm-config"
    )
    # 24-08-2026: la clave `fallbacks` ya no existe. Sus dos unicas entradas eran
    # `high` y `max`, que se retiran del model_list por no ser modelos. La regla
    # que este test protege no cambia y ahora se cumple de la forma mas fuerte
    # posible: si no hay grafo, `tooling` no puede tener salto.
    graph = {
        source: destinations
        for edge in config["router_settings"].get("fallbacks") or []
        for source, destinations in edge.items()
    }

    assert "tooling" not in graph, "tooling debe fallar si no hay residente local"


def test_la_key_demos_cae_a_alibaba_y_solo_ella(hook):
    """24-09-2026: las webs de propuesta (key `demos`) no se quedan mudas delante de un
    cliente. Sin residente vivo, `tooling` degrada a Alibaba SOLO para esa key."""
    solo_alibaba = lambda alias: alias == "alibaba-q38-flash"
    demos = {"key_alias": "demos"}
    extra = hook._key_tooling_fallbacks(demos)
    assert extra == ("alibaba-q38-flash",)
    assert hook._tooling_route_for_state(
        READY_TP, solo_alibaba, disable_fallbacks=False, extra_fallbacks=extra
    ) == ("alibaba-q38-flash", "degraded", "compute_profile_target_unavailable")
    # Ninguna otra key tiene fallbacks POR KEY. Desde DGX-366 (mismo 24-09) el caso
    # «sin residente» lo cubre TOOLING_FALLBACKS para todas las keys salvo las de
    # NO_FALLBACK_KEY_ALIASES (aurora-rca, synapse), que llegan con disable_fallbacks.
    for alias in ("keep", "openclaw", "aurora-rca"):
        assert hook._key_tooling_fallbacks({"key_alias": alias}) == ()
    assert hook._tooling_route_for_state(
        READY_TP, solo_alibaba, disable_fallbacks=False
    ) == ("alibaba-q38-flash", "degraded", "compute_profile_target_unavailable")
    assert hook._tooling_route_for_state(
        READY_TP, solo_alibaba, disable_fallbacks=True
    ) == (None, "dry", "compute_profile_target_unavailable")


def test_demos_respeta_el_interruptor_de_fallbacks(hook):
    solo_alibaba = lambda alias: alias == "alibaba-q38-flash"
    extra = hook._key_tooling_fallbacks({"key_alias": "demos"})
    assert hook._tooling_route_for_state(
        READY_TP, solo_alibaba, disable_fallbacks=True, extra_fallbacks=extra
    ) == (None, "dry", "compute_profile_target_unavailable")
