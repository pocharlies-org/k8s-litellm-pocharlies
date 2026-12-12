"""Contract de las cuentas extra de Alibaba con afinidad por sesion (26-09-2026;
tercera cuenta, correo@e-dani.com, 27-11-2026, DGX-1912).

El cache de contexto de Model Studio es POR CUENTA (los planes Team no
comparten prefijo): repartir una conversacion entre cuentas pagaria el
prefijo entero en cada salto. El reparto es por sesion, no por peticion, con el
mecanismo NATIVO del Router (DeploymentAffinityCheck, v1.100.0), y el hook le
alimenta el `session_id` propio (el del cliente no es estable).

Que vigila este contrato:

  1. Forma: cada grupo `alibaba-*` tiene exactamente TRES deployments; el `-k2`
     usa DASHSCOPE_API_KEY_2 y el `-k3` DASHSCOPE_API_KEY_3, y los dos llevan
     `order: 2` (inertes hasta la activacion: failover puro, no reparto); ids
     estables `<grupo>-k1/-k2/-k3`; los flags de capacidad y los precios del
     pack van ESPEJADOS (un twin desincronizado es el riesgo del patron).
  2. router_settings: el session_affinity NATIVO por grupo esta retirado
     (28-09-2026); la afinidad es por cuenta — ver
     tests/test_alibaba_account_affinity.py.
  3. Hook: `stamp_alibaba_session_affinity` estampa el sid del hook SOLO en
     modelos `alibaba-*`, PISANDO el session_id del cliente, con el hash de
     prefijo como red de estabilidad; sin sid no escribe nada.
  4. El tier redis del DualCache se monta una vez por proceso, con timeout
     corto (el claim va en el camino de la peticion).
  5. Cableado: strip_params llama al stamp FUERA del gate de ROUTED_MODELS
     (un `alibaba-*` explicito nunca pasa por apply_session_routing).
  6. Plomada: ExternalSecrets `litellm-alibaba-2` y `litellm-alibaba-3` propios
     (items 1Password `alibaba-model-studio-2`, sembrado el 28-09-2026, y
     `alibaba-model-studio-3`) y env `optional: true` — sin Secret el pod
     arranca y su `-kN` queda inerte.
"""
import ast
import sys
import types
from pathlib import Path

import pytest
import yaml

MANIFEST = Path(__file__).resolve().parents[1] / "k8s" / "manifest.yaml"

from alibaba_groups import GROUPS

# Flags que el twin tiene que repetir SI o SI (riesgo de copia: se pudren).
MIRRORED_LITELLM_PARAMS = ("model", "api_base", "timeout", "num_retries")
MIRRORED_MODEL_INFO = (
    "mode", "backend", "supports_function_calling", "supports_vision",
    "supports_reasoning", "supported_reasoning_efforts", "cooldown_time",
    # Prorrateo del pack (dgx.litellm.alibaba-pack-pricing.v1): un twin sin
    # precios dejaria de facturar las peticiones clavadas en las cuentas 2 y 3.
    "input_cost_per_token", "cache_read_input_token_cost", "output_cost_per_token",
)


@pytest.fixture(scope="module")
def docs():
    return [d for d in yaml.safe_load_all(MANIFEST.read_text()) if d]


@pytest.fixture(scope="module")
def config(docs):
    cm = next(
        d for d in docs
        if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "litellm-config"
    )
    return yaml.safe_load(cm["data"]["config.yaml"])


@pytest.fixture(scope="module")
def deployments_by_group(config):
    out: dict[str, list] = {}
    for m in config["model_list"]:
        out.setdefault(m["model_name"], []).append(m)
    return out


@pytest.fixture(scope="module")
def configmap(docs):
    return next(
        d for d in docs
        if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "litellm-config"
    )


@pytest.fixture(scope="module")
def router_src(configmap):
    return configmap["data"]["session_router.py"]


@pytest.fixture(scope="module")
def strip_src(configmap):
    return configmap["data"]["litellm_strip_params.py"]


@pytest.fixture(scope="module")
def router_mod(router_src):
    """El modulo completo, con httpx stubbeado (igual que el contrato de
    session_routing)."""
    saved = sys.modules.get("httpx")
    sys.modules["httpx"] = types.ModuleType("httpx")
    try:
        module = types.ModuleType("session_router_affinity_test")
        exec(compile(router_src, "session_router.py", "exec"), module.__dict__)
    finally:
        if saved is not None:
            sys.modules["httpx"] = saved
        else:
            sys.modules.pop("httpx", None)
    return module


# ── 1. forma de los deployments ──────────────────────────────────────────────


# 12-10-2026 (DGX-842): lo que Model Studio publica para sus qwen3.8. `high` y `max`
# se ACEPTAN pero el proveedor los mapea a `xhigh`, y anunciarlos ponia dos opciones
# iguales en todo picker que lee el menu del proxy (opencode, el seed de Hermes, Paseo).
# Doc: alibabacloud.com/help/en/model-studio/qwen-api-via-openai-responses
RECETA_OFICIAL_QWEN38 = ["none", "low", "medium", "xhigh"]


@pytest.mark.parametrize("grupo", ["alibaba-q38-max", "alibaba-q38-flash"])
def test_el_menu_de_effort_de_los_qwen38_es_la_receta_oficial(deployments_by_group, grupo):
    """Ni un nivel mas: la escalera anunciada es la que honra el proveedor (k1, k2 y k3)."""
    for k, dep in enumerate(deployments_by_group[grupo]):
        assert (dep.get("model_info") or {}).get("supported_reasoning_efforts") == \
            RECETA_OFICIAL_QWEN38, f"{grupo}-k{k + 1}"


def test_tres_deployments_por_grupo_y_espejo_exacto(deployments_by_group):
    for g in GROUPS:
        deps = deployments_by_group[g]
        assert len(deps) == 3, f"{g}: se esperan 3 deployments (cuentas 1, 2 y 3), hay {len(deps)}"
        k1, *extra = deps
        for kn in extra:
            for p in MIRRORED_LITELLM_PARAMS:
                assert k1["litellm_params"].get(p) == kn["litellm_params"].get(p), (g, p)
            for f in MIRRORED_MODEL_INFO:
                assert k1["model_info"].get(f) == kn["model_info"].get(f), (g, f)


def test_cada_cuenta_su_key(deployments_by_group):
    for g in GROUPS:
        k1, k2, k3 = deployments_by_group[g]
        assert k1["litellm_params"]["api_key"] == "os.environ/DASHSCOPE_API_KEY", g
        assert k2["litellm_params"]["api_key"] == "os.environ/DASHSCOPE_API_KEY_2", g
        assert k3["litellm_params"]["api_key"] == "os.environ/DASHSCOPE_API_KEY_3", g


def test_k2_inerte_hasta_activacion_order2(deployments_by_group):
    """`order: 2` = failover puro — PERO el minimo se calcula SOLO entre los
    orders DECLARADOS (medido en la v1.100.0 pineada: sin order en el k1 el
    unico order del grupo era el 2 y el reparto se iba 20/20 al -k2). Por eso
    el -k1 declara `order: 1` explicitamente."""
    for g in GROUPS:
        k1, k2, k3 = deployments_by_group[g]
        assert k1["litellm_params"].get("order") == 1, f"{g}: k1 DEBE declarar order: 1 (el minimo solo mira orders declarados)"
        assert k2["litellm_params"].get("order") == 2, f"{g}: k2 debe nacer con order: 2"
        assert k3["litellm_params"].get("order") == 2, f"{g}: k3 debe nacer con order: 2"


def test_ids_de_deployments_estables_y_unicos(deployments_by_group):
    """El pin de afinidad guarda model_id: si el id lo genera litellm y cambia
    al reiniciar, cada pin muere huerfano. Ids explicitos y estables."""
    vistos = set()
    for g in GROUPS:
        deps = deployments_by_group[g]
        assert [d["model_info"]["id"] for d in deps] == [f"{g}-k1", f"{g}-k2", f"{g}-k3"], g
        vistos |= {d["model_info"]["id"] for d in deps}
    assert len(vistos) == 3 * len(GROUPS)


@pytest.mark.parametrize("n", [2, 3])
def test_la_key_n_solo_aparece_en_los_kn(config, n):
    for m in config["model_list"]:
        key = m["litellm_params"].get("api_key")
        if key == f"os.environ/DASHSCOPE_API_KEY_{n}":
            assert m["model_info"]["id"].endswith(f"-k{n}"), m["model_info"]["id"]


# ── 2. router_settings ───────────────────────────────────────────────────────


def test_afinidad_nativa_por_grupo_retirada(config):
    """28-09-2026: la afinidad es POR CUENTA (session_router.alibaba_account_filter).
    El session_affinity nativo clavaba por grupo y soltaba la sesion a la otra
    cuenta en un cooldown; activado a la vez que el filtro de cuenta, los dos
    filtrarian con pines distintos. Tiene que seguir fuera."""
    rs = config["router_settings"]
    assert "model_group_affinity_config" not in rs
    assert "deployment_affinity_ttl_seconds" not in rs
    assert "session_affinity" not in (rs.get("optional_pre_call_checks") or [])


# ── 3. comportamiento del stamp ──────────────────────────────────────────────


def _data(model, sid=None, metadata=None):
    data = {"model": model, "messages": [{"role": "user", "content": "hola"}]}
    if sid:
        data["headers"] = {"x-claude-code-session-id": sid}
    if metadata is not None:
        data["metadata"] = metadata
    return data


@pytest.fixture(autouse=True)
def _cuenta2_por_defecto(monkeypatch):
    """Los tests del stamp describen el estado ACTIVADO (dos cuentas)."""
    monkeypatch.setenv("DASHSCOPE_API_KEY_2", "sk-segunda-cuenta")


def test_con_una_sola_cuenta_no_estampa_ni_pinea(router_mod, monkeypatch):
    """Sin keys extra no hay sid: el filtro de afinidad corre ANTES que el de order
    y un pin nacido en un cooldown del -k1 atrapaba la sesion en un -kN."""
    monkeypatch.delenv("DASHSCOPE_API_KEY_2", raising=False)
    monkeypatch.delenv("DASHSCOPE_API_KEY_3", raising=False)
    router_mod.ensure_affinity_redis = lambda: None
    monkeypatch.setattr(router_mod, "ensure_alibaba_accounts_active", lambda: None)
    data = _data("alibaba-q38-flash", sid="sesion-abc")
    assert router_mod.stamp_alibaba_session_affinity(data) is None
    assert "session_id" not in (data.get("metadata") or {})


def test_con_solo_la_cuenta3_tambien_estampa(router_mod, monkeypatch):
    """k1 + k3 sin k2 siguen siendo dos cuentas: la sesion necesita su pin."""
    monkeypatch.delenv("DASHSCOPE_API_KEY_2", raising=False)
    monkeypatch.setenv("DASHSCOPE_API_KEY_3", "sk-tercera-cuenta")
    router_mod.ensure_affinity_redis = lambda: None
    monkeypatch.setattr(router_mod, "ensure_alibaba_accounts_active", lambda: None)
    data = _data("alibaba-q38-flash", sid="sesion-abc")
    assert router_mod.stamp_alibaba_session_affinity(data) == "sesion-abc"


def test_estampa_sid_propio_en_alibaba(router_mod):
    router_mod.ensure_affinity_redis = lambda: None
    data = _data("alibaba-q38-flash", sid="sesion-abc")
    assert router_mod.stamp_alibaba_session_affinity(data) == "sesion-abc"
    assert data["metadata"]["session_id"] == "sesion-abc"


def test_pisa_el_session_id_del_cliente(router_mod):
    """El que manda el cliente no es estable (opencode: 22 por conversacion).
    Se PISA con el sid del hook: ese es el punto del stamp."""
    router_mod.ensure_affinity_redis = lambda: None
    data = _data("alibaba-q38-max", sid="sesion-estable",
                 metadata={"session_id": "cliente-volante"})
    assert router_mod.stamp_alibaba_session_affinity(data) == "sesion-estable"
    assert data["metadata"]["session_id"] == "sesion-estable"


def test_no_toca_otros_modelos(router_mod):
    router_mod.ensure_affinity_redis = lambda: None
    data = _data("qwen38-flash-next", sid="sesion-abc")
    assert router_mod.stamp_alibaba_session_affinity(data) is None
    assert "session_id" not in (data.get("metadata") or {})


def test_sin_sid_no_estampa_nada(router_mod):
    router_mod.ensure_affinity_redis = lambda: None
    data = {"model": "alibaba-q38-flash"}  # sin sid, sin messages
    assert router_mod.stamp_alibaba_session_affinity(data) is None
    assert "session_id" not in (data.get("metadata") or {})


def test_red_de_estabilidad_misma_conversacion_mismo_sid(router_mod):
    """Clientes sin id de sesion: el hash del prefijo (system + primer
    mensaje + cliente) identifica la conversacion entre turnos."""
    router_mod.ensure_affinity_redis = lambda: None
    d1 = {"model": "alibaba-q38-flash", "system": "tu eres X",
          "messages": [{"role": "user", "content": "primero"},
                       {"role": "assistant", "content": "respuesta"}]}
    d2 = {"model": "alibaba-q38-flash", "system": "tu eres X",
          "messages": [{"role": "user", "content": "primero"},
                       {"role": "assistant", "content": "respuesta"},
                       {"role": "user", "content": "segundo turno"}]}
    s1 = router_mod.stamp_alibaba_session_affinity(d1)
    s2 = router_mod.stamp_alibaba_session_affinity(d2)
    assert s1 and s1.startswith("pfx-")
    assert s1 == s2, "la misma conversacion tiene que clavar la misma cuenta"


# ── 4. tier redis del DualCache ──────────────────────────────────────────────


def test_tier_redis_se_monta_una_sola_vez(router_src):
    tree = ast.parse(router_src)
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "ensure_affinity_redis")
    body = ast.dump(fn)
    assert "_affinity_redis_tried" in body, "guarda de una-sola-vez"
    assert "_update_redis_cache" in body, "el seam documentado de litellm"
    # El claim y la lectura del pin van EN el camino de la peticion: timeout
    # duro y corto (el default de RedisCache eran 5 s).
    assert "socket_timeout=0.5" in router_src


def test_stamp_llama_al_tier_antes_de_estampar(router_src):
    tree = ast.parse(router_src)
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "stamp_alibaba_session_affinity")
    llamados = {n.func.id for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    assert "ensure_affinity_redis" in llamados


# ── 4b. activacion automatica de las cuentas 2 y 3 (solo si su key existe) ──


class _RouterFalso:
    def __init__(self):
        self.model_list = [
            {"model_name": "alibaba-q36-flash",
             "litellm_params": {"model": "openai/qwen3.6-flash", "order": 1},
             "model_info": {"id": "alibaba-q36-flash-k1"}},
            {"model_name": "alibaba-q36-flash",
             "litellm_params": {"model": "openai/qwen3.6-flash", "order": 2},
             "model_info": {"id": "alibaba-q36-flash-k2"}},
            {"model_name": "alibaba-q36-flash",
             "litellm_params": {"model": "openai/qwen3.6-flash", "order": 2},
             "model_info": {"id": "alibaba-q36-flash-k3"}},
        ]

    def delete_deployment(self, id):
        for i, d in enumerate(self.model_list):
            if d["model_info"]["id"] == id:
                return self.model_list.pop(i)
        return None


def _con_router_falso(monkeypatch, router):
    import types as _t
    raiz = _t.ModuleType("litellm")
    proxy = _t.ModuleType("litellm.proxy")
    servidor = _t.ModuleType("litellm.proxy.proxy_server")
    servidor.llm_router = router
    raiz.proxy = proxy
    proxy.proxy_server = servidor
    for nombre, modulo in (("litellm", raiz), ("litellm.proxy", proxy),
                           ("litellm.proxy.proxy_server", servidor)):
        monkeypatch.setitem(sys.modules, nombre, modulo)


def test_sin_keys_los_kn_se_retiran_del_router(router_mod, monkeypatch):
    router = _RouterFalso()
    _con_router_falso(monkeypatch, router)
    monkeypatch.delenv("DASHSCOPE_API_KEY_2", raising=False)
    monkeypatch.delenv("DASHSCOPE_API_KEY_3", raising=False)
    router_mod._alibaba_accounts_checked = False
    router_mod.ensure_alibaba_accounts_active()
    ids = [d["model_info"]["id"] for d in router.model_list]
    assert ids == ["alibaba-q36-flash-k1"], "sin key, un -kN no puede quedar cargado (trampa de afinidad -> 401)"


def test_cada_cuenta_se_activa_solo_con_su_key(router_mod, monkeypatch):
    router = _RouterFalso()
    _con_router_falso(monkeypatch, router)
    monkeypatch.setenv("DASHSCOPE_API_KEY_2", "sk-segunda-cuenta")
    monkeypatch.delenv("DASHSCOPE_API_KEY_3", raising=False)
    router_mod._alibaba_accounts_checked = False
    router_mod.ensure_alibaba_accounts_active()
    ids = [d["model_info"]["id"] for d in router.model_list]
    assert ids == ["alibaba-q36-flash-k1", "alibaba-q36-flash-k2"], "sin key 3, el -k3 se retira y el -k2 se queda"
    assert router.model_list[1]["litellm_params"]["order"] == 1, "con key, el -k2 entra al reparto"


def test_con_las_dos_keys_el_hook_activa_k2_y_k3(router_mod, monkeypatch):
    router = _RouterFalso()
    _con_router_falso(monkeypatch, router)
    monkeypatch.setenv("DASHSCOPE_API_KEY_2", "sk-segunda-cuenta")
    monkeypatch.setenv("DASHSCOPE_API_KEY_3", "sk-tercera-cuenta")
    router_mod._alibaba_accounts_checked = False
    router_mod.ensure_alibaba_accounts_active()
    assert [d["litellm_params"]["order"] for d in router.model_list] == [1, 1, 1], \
        "con key, -k2 y -k3 entran al reparto y el -k1 no se toca"
    # una-sola-vez: una segunda llamada no vuelve a iterar (ni a loggear)
    router.model_list[2]["litellm_params"]["order"] = 99
    router_mod.ensure_alibaba_accounts_active()
    assert router.model_list[2]["litellm_params"]["order"] == 99, "la guarda de una-sola-vez no re-ejecuta"


def test_tier_afinidad_anclado_al_mismo_nodo_que_litellm(docs):
    """El claim de afinidad se paga por peticion: con la Valkey en otro
    nodo el RTT del overlay (Tailscale) salio medido p50 27 ms — un
    impuesto sobre cada peticion alibaba. La prueba exige que el Deployment
    litellm-valkey lleve la misma afinidad y tolerancias que el proxy
    (celda de casa: topology=lan + workload=cpu + amd64, DGX-1090), para que
    vivan juntos. Desde INFRA-1746 la misma regla aplica dentro de la celda
    OVH: `litellm-valkey-ovh` comparte afinidad con `litellm-ovh`."""
    for valkey, proxy in (("litellm-valkey", "litellm"),
                         ("litellm-valkey-ovh", "litellm-ovh")):
        vk = next(d for d in docs
                  if d.get("kind") == "Deployment" and d["metadata"]["name"] == valkey)
        lite = next(d for d in docs
                    if d.get("kind") == "Deployment" and d["metadata"]["name"] == proxy)
        vsp, lsp = vk["spec"]["template"]["spec"], lite["spec"]["template"]["spec"]
        # nodeAffinity, no el bloque affinity entero: la celda OVH añade al
        # proxy antiafinidad por hostname (2 replicas) y la Valkey es 1 replica
        # y no la lleva (INFRA-1746).
        assert vsp["affinity"]["nodeAffinity"] == lsp["affinity"]["nodeAffinity"], (
            f"{valkey} con otra afinidad que {proxy}: acabarian en nodos distintos y "
            "cada peticion alibaba pagaria el RTT del overlay")
        assert vsp.get("tolerations") == lsp["tolerations"], (
            f"sin las mismas tolerancias {valkey} puede acabar en otro nodo que {proxy}")


def test_stamp_activa_antes_de_cualquier_cosa(router_src):
    tree = ast.parse(router_src)
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "stamp_alibaba_session_affinity")
    cuerpo = fn.body
    if cuerpo and isinstance(cuerpo[0], ast.Expr) and isinstance(cuerpo[0].value, ast.Constant) \
            and isinstance(cuerpo[0].value.value, str):
        cuerpo = cuerpo[1:]  # saltar el docstring
    primero = cuerpo[0]
    assert isinstance(primero, ast.Expr) and isinstance(primero.value, ast.Call) \
        and isinstance(primero.value.func, ast.Name) \
        and primero.value.func.id == "ensure_alibaba_accounts_active", \
        "la activacion debe ser la PRIMERA linea del stamp (se llama en toda peticion)"


# ── 5. cableado en strip_params ──────────────────────────────────────────────


def test_strip_llama_el_stamp_fuera_del_gate_routed(strip_src):
    """El stamp debe verse en TODA peticion `alibaba-*`, incluida la pedida
    explicitamente, que no entra en ROUTED_MODELS ni pasa por
    apply_session_routing."""
    assert "session_router.stamp_alibaba_session_affinity(data)" in strip_src
    # Fuera del gate: la llamada NO puede estar dentro del `if` de
    # ROUTED_MODELS — se verifica que tras la llamada a apply_session_routing
    # hay un bloque propio que la invoca.
    idx_apply = strip_src.index("session_rerouted = await session_router.apply_session_routing")
    idx_stamp = strip_src.index("stamp_alibaba_session_affinity(data)", idx_apply)
    entre = strip_src[idx_apply:idx_stamp]
    assert "if session_router is not None:" in entre, "la llamada debe ser incondicional"


# ── 6. plomada de secretos ───────────────────────────────────────────────────


def test_externalsecret_y_env_optional(docs):
    """28-09-2026: item 1Password `alibaba-model-studio-2` sembrado (cuenta 2,
    me@e-dani.com) y gate DGX-444 retirado. El ES es recurso propio y aislado,
    y el env del Deployment sigue `optional: true` (si el Secret faltara el pod
    arranca y el `-k2` queda inerte, nunca toca la key 1)."""
    es = next(d for d in docs
              if d.get("kind") == "ExternalSecret"
              and d["metadata"]["name"] == "litellm-alibaba-2")
    assert es["spec"]["data"] == [
        {"secretKey": "DASHSCOPE_API_KEY_2",
         "remoteRef": {"key": "alibaba-model-studio-2/password"}}], \
        "recurso propio y aislado: un campo que falte no puede romper la key 1"
    dep = next(d for d in docs if d.get("kind") == "Deployment" and d["metadata"]["name"] == "litellm")
    envs = {e["name"]: e for e in dep["spec"]["template"]["spec"]["containers"][0]["env"]}
    ref = envs["DASHSCOPE_API_KEY_2"]["valueFrom"]["secretKeyRef"]
    assert ref == {"name": "litellm-alibaba-2", "key": "DASHSCOPE_API_KEY_2", "optional": True}, \
        "sin Secret el env no existe y el -k2 queda inerte/401, nunca toca la key 1"
    es3 = next(d for d in docs
               if d.get("kind") == "ExternalSecret"
               and d["metadata"]["name"] == "litellm-alibaba-3")
    assert es3["spec"]["secretStoreRef"]["name"] == "onepassword-connect"
    assert [x["secretKey"] for x in es3["spec"]["data"]] == ["DASHSCOPE_API_KEY_3"], \
        "recurso propio y aislado: un campo que falte no puede romper las keys 1 y 2"
    ref3 = envs["DASHSCOPE_API_KEY_3"]["valueFrom"]["secretKeyRef"]
    assert ref3 == {"name": "litellm-alibaba-3", "key": "DASHSCOPE_API_KEY_3", "optional": True}
