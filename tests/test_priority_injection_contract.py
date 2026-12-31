"""DGX-453 (2026-09-29): prioridad de cola del residente por alias de clave.

El hook `session_router.apply_priority` (EMBED del ConfigMap `litellm-config`,
fuente de verdad del modulo) inyecta `priority` en `extra_body` SOLO hacia el
residente (`*.llm.svc.cluster.local`) y SOLO para alias con nivel en el mapa
top-level `priority_by_alias` de config.yaml o en el del panel (DGX-2502), que
manda. El mapa vive en CONFIG, no en codigo: reordenar la cola no es editar
este modulo.

Misma tecnica que tests/test_alibaba_account_affinity.py: el modulo se carga
del EMBED del manifest, no de dev/ (dev/ es solo la copia leible).
"""
import os
import sys
import types
from pathlib import Path

import yaml

MANIFEST = Path(__file__).resolve().parents[1] / "k8s" / "manifest.yaml"


def _configmap():
    docs = [d for d in yaml.safe_load_all(MANIFEST.read_text()) if d]
    return next(d for d in docs
                if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "litellm-config")


ROUTER_SRC = _configmap()["data"]["session_router.py"]
STRIP_SRC = _configmap()["data"]["litellm_strip_params.py"]
CONFIG_YAML = yaml.safe_load(_configmap()["data"]["config.yaml"])
# DGX-2093: los bots de Orca con key propia (alias = nombre exacto del bot, doc/claves-bots-orca.md).
# SC-7609: solo las mesas que quedan; la mesa sre pide con la key `it` (su rol).
ORCA_BOTS = ("pm", "Supervisor", "it", "cto", "comercial", "messages", "soporte-skirmshop", "Sauvage",
             "secretaria")


def test_bots_de_orca_pasan_la_puerta_uncensored_como_orca_atlantic():
    # La puerta compara el alias exacto (con mayusculas): Supervisor y Sauvage tal cual.
    docs = [d for d in yaml.safe_load_all(MANIFEST.read_text()) if d]
    dep = next(d for d in docs if d.get("kind") == "Deployment" and d["metadata"]["name"] == "litellm")
    env = {e["name"]: e.get("value") for c in dep["spec"]["template"]["spec"]["containers"] for e in c.get("env", [])}
    allowed = set(env["LITELLM_UNCENSORED_ALLOWED_KEYS"].split(","))
    assert {"orca-atlantic", *ORCA_BOTS} <= allowed


def _router():
    saved = sys.modules.get("httpx")
    sys.modules["httpx"] = types.ModuleType("httpx")
    try:
        mod = types.ModuleType("session_router_priority")
        exec(compile(ROUTER_SRC, "session_router.py", "exec"), mod.__dict__)
    finally:
        if saved is not None:
            sys.modules["httpx"] = saved
        else:
            sys.modules.pop("httpx", None)
    return mod


CFG = """
model_list:
- model_name: qwen38-flash-next
  litellm_params:
    model: openai/qwen
    api_base: http://qwen38-flash-next.llm.svc.cluster.local:8000/v1
- model_name: tooling
  litellm_params:
    model: openai/tool
    api_base: http://tooling.llm.svc.cluster.local:8000/v1
- model_name: alibaba-q38-flash
  litellm_params:
    model: openai/qwen
    api_base: https://dashscope.aliyuncs.com/compatible-mode/v1
- model_name: openrouter-claude
  litellm_params:
    model: anthropic/claude
    api_base: https://openrouter.ai/api/v1
- model_name: qwen38-flash-next-uncensored
  litellm_params:
    model: openai/qwen
    api_base: http://qwen38-flash-next.llm.svc.cluster.local:8000/v1
- model_name: qwen38-nube-uncensored
  litellm_params:
    model: openai/qwen
    api_base: https://dashscope.aliyuncs.com/compatible-mode/v1
- model_name: qwen4-35b-uncensored
  litellm_params:
    model: openai/qwen
    api_base: http://100.82.219.103:8704/v1
    order: 1
- model_name: qwen4-35b-uncensored
  litellm_params:
    model: openai/qwen
    api_base: http://qwen4-35b-a3b.llm.svc.cluster.local:8000/v1
    order: 2
priority_by_alias:
  open-webui-v3: -10
  hermes: -10
  hermes-batch: 10
  neutra: 0
  claude-atlantic-compania:
    default: -5
    company: 5
  roto-por-clase:
    default: no-es-entero
priority_uncensored: -20
"""


def _mod_with_config(tmp_path, content=CFG, name="config.yaml"):
    p = tmp_path / name
    p.write_text(content)
    mod = _router()
    mod._PRIORITY_CONFIG_PATH = str(p)
    return mod, p


def _data(model, alias="open-webui-v3", cls=None):
    d = {"model": model}
    meta = {}
    if alias is not None:
        meta["user_api_key_alias"] = alias
    if cls is not None:
        # La estampa el wrapper de la compania (x-claude-class); el router la lee
        # de las tres fuentes que documenta _claude_class. Aqui, la de siempre.
        meta["headers"] = {"x-claude-class": cls}
    if meta:
        d["metadata"] = meta
    return d


# ── niveles ───────────────────────────────────────────────────────────────────


def test_alias_de_chat_y_bots_salen_por_delante_con_nivel_negativo(tmp_path):
    mod, _ = _mod_with_config(tmp_path)
    for alias in ("open-webui-v3", "hermes"):
        d = _data("qwen38-flash-next", alias)
        mod.apply_priority(d)
        assert d["extra_body"]["priority"] == -10


def test_alias_de_lote_sale_con_nivel_positivo(tmp_path):
    mod, _ = _mod_with_config(tmp_path)
    d = _data("qwen38-flash-next", "hermes-batch")
    mod.apply_priority(d)
    assert d["extra_body"]["priority"] == 10


def test_prioridad_cero_no_inyecta_nada(tmp_path):
    # 0 es el default de vLLM: anadirlo seria ruido en el request.
    mod, _ = _mod_with_config(tmp_path)
    d = _data("qwen38-flash-next", "neutra")
    mod.apply_priority(d)
    assert "extra_body" not in d


# ── DGX-601: niveles por CLASE de sesion dentro de un alias ──────────────────


def test_alias_por_clase_sin_clave_uso_personal_sale_por_delante(tmp_path):
    # Alias con nivel MAPA por clase: sin clase (la de Dani) sale con el `default`
    # del mapa, por delante del resto.
    mod, _ = _mod_with_config(tmp_path)
    d = _data("qwen38-flash-next", "claude-atlantic-compania")
    mod.apply_priority(d)
    assert d["extra_body"]["priority"] == -5


def test_alias_por_clase_company_sale_un_poco_por_detras_pero_antes_del_lote(tmp_path):
    mod, _ = _mod_with_config(tmp_path)
    d = _data("qwen38-flash-next", "claude-atlantic-compania", cls="company")
    mod.apply_priority(d)
    assert d["extra_body"]["priority"] == 5
    # el lote (hermes-batch: 10) sigue por detras: menor numero = antes
    lote = _data("qwen38-flash-next", "hermes-batch")
    mod.apply_priority(lote)
    assert lote["extra_body"]["priority"] > d["extra_body"]["priority"]


def test_alias_por_clase_con_clase_no_listada_usa_el_default(tmp_path):
    mod, _ = _mod_with_config(tmp_path)
    d = _data("qwen38-flash-next", "claude-atlantic-compania", cls="otra-cosa")
    mod.apply_priority(d)
    assert d["extra_body"]["priority"] == -5


def test_alias_por_clase_compara_sin_importar_mayusculas(tmp_path):
    # El header llega con la caja del cable; _claude_class lo normaliza.
    mod, _ = _mod_with_config(tmp_path)
    d = _data("qwen38-flash-next", "claude-atlantic-compania", cls="COMPANY")
    mod.apply_priority(d)
    assert d["extra_body"]["priority"] == 5


def test_forma_por_clase_rota_fail_open(tmp_path):
    # Ningun nivel entero util en el mapa => ese alias no inyecta nada.
    mod, _ = _mod_with_config(tmp_path)
    d = _data("qwen38-flash-next", "roto-por-clase")
    mod.apply_priority(d)
    assert "extra_body" not in d


# ── DGX-601: lo uncensored pasa por delante de todo ───────────────────────────


def test_uncensored_manda_sobre_el_mapa_de_alias_con_qualquier_key(tmp_path):
    # El motivo: no tiene proveedor de alternativa, si espera no se sirve en otro
    # sitio. Da igual que la key sea la del lote (10) o la de la compania (5).
    mod, _ = _mod_with_config(tmp_path)
    for alias, cls in (("hermes-batch", None), ("claude-atlantic-compania", "company"),
                       ("claude-atlantic-compania", None), ("sin-mapear", None)):
        d = _data("qwen38-flash-next-uncensored", alias, cls=cls)
        mod.apply_priority(d)
        assert d["extra_body"]["priority"] == -20, (alias, cls)


def test_alias_con_un_destino_fuera_del_residente_no_lleva_priority(tmp_path):
    """INFRA-2030: un alias con el Splash del MacBook (`order: 1`) y dgx3 (`order: 2`) no lleva `priority`: el
    Splash responde 400 "priority must be foreground, normal, or background"."""
    mod, _ = _mod_with_config(tmp_path)
    for alias in ("open-webui-v3", "hermes-batch", None):
        d = _data("qwen4-35b-uncensored", alias)
        mod.apply_priority(d)
        assert "extra_body" not in d, (alias, d)


def test_uncensored_a_destino_cloud_no_inyecta(tmp_path):
    # El gate del residente va primero: un nombre con el sufijo no basta si el
    # api_base resuelto no es del residente.
    mod, _ = _mod_with_config(tmp_path)
    d = _data("qwen38-nube-uncensored", "hermes-batch")
    mod.apply_priority(d)
    assert "extra_body" not in d


def test_uncensored_sin_nivel_configurado_no_inyecta_por_ser_uncensored(tmp_path):
    # `priority_uncensored` ausente => se comporta como antes de DGX-601.
    mod, _ = _mod_with_config(
        tmp_path, content=CFG.replace("priority_uncensored: -20", ""))
    d = _data("qwen38-flash-next-uncensored", "claude-atlantic-compania")
    mod.apply_priority(d)
    assert d["extra_body"]["priority"] == -5   # por alias, no por ser uncensored


# ── sin alias / alias no mappeado ─────────────────────────────────────────────


def test_sin_alias_no_se_anaede_el_campo(tmp_path):
    mod, _ = _mod_with_config(tmp_path)
    d = _data("qwen38-flash-next", None)
    mod.apply_priority(d)
    assert "extra_body" not in d


def test_alias_no_mappeado_no_se_anaede_el_campo(tmp_path):
    mod, _ = _mod_with_config(tmp_path)
    d = _data("qwen38-flash-next", "otra-clave")
    mod.apply_priority(d)
    assert "extra_body" not in d


# ── destino: solo el residente ────────────────────────────────────────────────


def test_destino_cloud_no_inyecta_alibaba_ni_openrouter(tmp_path):
    # Pueden devolver 400: el campo no existe en su API.
    mod, _ = _mod_with_config(tmp_path)
    for model in ("alibaba-q38-flash", "openrouter-claude"):
        d = _data(model, "hermes")
        mod.apply_priority(d)
        assert "extra_body" not in d, model


def test_fallback_a_alibaba_q38_flash_sale_sin_campo(tmp_path):
    # El caso del desvio/overflow: alias de chat, modelo ya resuelto a Alibaba.
    mod, _ = _mod_with_config(tmp_path)
    d = _data("alibaba-q38-flash", "open-webui-v3")
    mod.apply_priority(d)
    assert "extra_body" not in d


def test_resuelve_por_el_modelo_resuelto_no_por_el_pedido(tmp_path):
    # data["model"] es lo que mira el hook (tras la red final): cualquier
    # deployment del residente vale, aqui `tooling`.
    mod, _ = _mod_with_config(tmp_path)
    d = _data("tooling", "hermes")
    mod.apply_priority(d)
    assert d["extra_body"]["priority"] == -10


def test_extra_body_preexistente_se_conserva_y_no_se_pisa_un_priority_puesto(tmp_path):
    mod, _ = _mod_with_config(tmp_path)
    d = _data("qwen38-flash-next", "hermes")
    d["extra_body"] = {"cache_salt": "refusal:0", "priority": 5}
    mod.apply_priority(d)
    assert d["extra_body"] == {"cache_salt": "refusal:0", "priority": 5}


# ── fail-open total ───────────────────────────────────────────────────────────


def test_config_ausente_fail_open(tmp_path):
    mod = _router()
    mod._PRIORITY_CONFIG_PATH = str(tmp_path / "no-existe.yaml")
    d = _data("qwen38-flash-next", "hermes")
    mod.apply_priority(d)  # no lanza
    assert "extra_body" not in d


def test_config_corrupta_fail_open(tmp_path):
    mod, _ = _mod_with_config(tmp_path, content="{{{roto ::")
    d = _data("qwen38-flash-next", "hermes")
    mod.apply_priority(d)  # no lanza
    assert "extra_body" not in d


def test_mapa_con_forma_rara_fail_open(tmp_path):
    mod, _ = _mod_with_config(
        tmp_path, content="priority_by_alias: [no, soy, un, mapa]\nmodel_list: []\n")
    d = _data("qwen38-flash-next", "hermes")
    mod.apply_priority(d)
    assert "extra_body" not in d


def test_cache_no_reparsea_sin_cambio_de_mtime(tmp_path):
    # El config cambia en disco pero el mtime no se mueve: el hook sigue con el
    # mapa viejo (es el precio de la cache; el reload real es por mtime).
    mod, p = _mod_with_config(tmp_path)
    d = _data("qwen38-flash-next", "hermes")
    mod.apply_priority(d)
    assert d["extra_body"]["priority"] == -10
    st = os.stat(p)
    p.write_text(CFG.replace("hermes: -10", "hermes: -99"))
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    d = _data("qwen38-flash-next", "hermes")
    mod.apply_priority(d)
    assert d["extra_body"]["priority"] == -10
    # y con mtime nuevo, reparsea:
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 10 ** 9))
    d = _data("qwen38-flash-next", "hermes")
    mod.apply_priority(d)
    assert d["extra_body"]["priority"] == -99


# ── el mapa vive en config, no hardcodeado en el modulo ───────────────────────


def test_el_mapa_vive_en_config_yaml():
    assert CONFIG_YAML["priority_by_alias"] == {
        "open-webui-v3": -10, "hermes": -10, "hermes-batch": 10, "brain": 20,
        "hindsight": 20,  # INFRA-940: sustituye al brain, misma prioridad
        "analisis": 20,  # INFRA-988: extraccion y resumen de CDM, misma prioridad
        "skirmbooks": -10, "skirmbooks-ui": -10,  # SKIRM-400: facturas, a la par que el chat
        "synapse": -5,  # SKIRM-400 (Dani): adapters de Synapse, detras del chat y de las facturas
        "nova": -30,  # INFRA-1251 (Dani): Nova con key propia, voz en tiempo real
        "voz-duplex": -30,  # SC-5043 (Dani): voz en tiempo real, la primera de todas
        "jarvis": -30,  # DGX-2518 (Dani): Jarvis, voz en tiempo real
        # DGX-601 (Dani): las keys de maquina de Dani son la misma key para la compania y
        # para el uso personal, asi que su nivel va MAPA por clase, no entero.
        "claude-mac": -5,  # DGX-1099: el MacBook de casa con su propia key
        "codex-mac": -5,  # DGX-1942: el Codex del MacBook de casa (Orca), uso personal
        # 31-10-2026 (Dani): el servidor de atlantic con key propia; personal + compania.
        "claude-atlantic": {"default": -5, "company": 5},
        # 02-11-2026 (DGX-1395): la compania asincrona con key propia, renombrada desde
        # un alias retirado (mismo token, mismo mapa). La key fue renombrada via
        # /key/update y ninguna key lleva ya ese alias viejo (medido en la BD).
        "claude-atlantic-compania": {"default": -5, "company": 5},
        # INFRA-1633: el segundo servidor Orca (Claude Code sobre el PVC `paseo-home`), mismo mapa.
        "orca-atlantic": {"default": -5, "company": 5},
        # DGX-2093: una key por bot de Orca, mismo mapa que orca-atlantic.
        **{b: {"default": -5, "company": 5} for b in ORCA_BOTS},
    }
    # DGX-601: lo uncensored no tiene alternativa -> nivel propio, por delante.
    assert CONFIG_YAML["priority_uncensored"] == -20


def test_el_modulo_no_hardcodea_alias_ni_niveles():
    # La decision es CONFIG: si un alias o un nivel aparece literal en el
    # modulo, alguien lo movio a codigo y este test lo para.
    # Excepcion (DGX-454, C7): la valvula KV lista `hermes-batch` como DEFAULT de
    # bot_keys (DEFAULT_BOT_KEYS, contrato dgx.model-routing.config.v2). Es otra
    # decision (umbral de KV de los bots), no el mapa de prioridad: las lineas que
    # hablan de bot_keys no cuentan; cualquier otra aparicion sigue parando aqui.
    # DGX-852: fuera las lineas de comentario. Lo que se prohíbe es el NIVEL en
    # código; en prosa `-10` era un falso positivo permanente (una fecha dd-mm-2026
    # como la del encabezado de la seccion del backend del residente).
    src = "\n".join(l for l in ROUTER_SRC.splitlines()
                    if "bot_keys" not in l.lower()
                    and not l.lstrip().startswith("#"))
    for token in ("open-webui-v3", "hermes-batch", "priority_by_alias: {",
                  "-10", "+10"):
        assert token not in src, f"{token!r} hardcodeado en session_router"
    assert "hermes" not in ROUTER_SRC.split("apply_priority")[1]


# ── el hook llama a apply_priority en la posicion acordada ────────────────────


def test_el_hook_llama_apply_priority_despues_del_pin_de_afinidad():
    src = STRIP_SRC
    call = "session_router.apply_priority(data)"
    assert call in src
    assert src.index("session_router.stamp_alibaba_session_affinity(data)") \
        < src.index(call), "apply_priority debe ir DESPUES del pin de afinidad"
    trozo = src[src.rindex("if session_router is not None:", 0, src.index(call)):]
    assert "session_router is not None" in trozo.split(call)[0], \
        "la llamada va gateada por session_router is not None"


def test_el_panel_manda_sobre_el_mapa_de_git_nivel_a_nivel(tmp_path):
    """DGX-2502: `priority_by_alias` de /config encima del de config.yaml; un 0 quita el campo."""
    mod, _ = _mod_with_config(tmp_path)
    mod._config_cache["config"] = mod._sanitize({"priority_by_alias": {
        "hermes": {"default": -40}, "claude-atlantic-compania": {"company": -15}, "nueva": {"default": 3},
        "hermes-batch": {"default": 0}, "open-webui-v3": {"default": True}}})

    def prio(alias, cls=None):
        d = _data("qwen38-flash-next", alias, cls)
        mod.apply_priority(d)
        return (d.get("extra_body") or {}).get("priority")

    assert prio("hermes") == -40
    assert prio("claude-atlantic-compania") == -5
    assert prio("claude-atlantic-compania", "company") == -15
    assert prio("nueva") == 3
    assert prio("hermes-batch") is None
    assert prio("open-webui-v3") == -10
