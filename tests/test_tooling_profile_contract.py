"""Contract for the single dynamic local capability: ``tooling``.

The capability follows the resident that is operational according to the GPU
arbiter's component readiness. With no Ready resident it degrades to its cloud
twin (``alibaba-q38-flash``, 24-09-2026) unless the key disables fallbacks.
"""
import ast
import types
from pathlib import Path

import pytest
import yaml


MANIFEST = Path(__file__).resolve().parents[1] / "k8s" / "manifest.yaml"
WANT_FN = {
    "_component_is_ready",
    "_ready_tooling_modes",
    "_select_ready_tooling_mode",
    "_tooling_target_for_compute_mode",
    "_tooling_route_for_state",
}
WANT_CONST = {
    "TOOLING_MODE_TARGETS",
    "TOOLING_MODE_COMPONENTS",
    "TOOLING_FALLBACKS",
}


@pytest.fixture(scope="module")
def hook():
    docs = [doc for doc in yaml.safe_load_all(MANIFEST.read_text()) if doc]
    source = next(
        doc["data"]["litellm_strip_params.py"]
        for doc in docs
        if doc.get("kind") == "ConfigMap"
        and doc["metadata"]["name"] == "litellm-config"
    )
    keep = []
    for node in ast.parse(source).body:
        if isinstance(node, ast.FunctionDef) and node.name in WANT_FN:
            keep.append(node)
        elif isinstance(node, ast.Assign) and any(
            getattr(target, "id", "") in WANT_CONST for target in node.targets
        ):
            keep.append(node)
    module = types.ModuleType("tooling_profile")
    exec(compile(ast.Module(body=keep, type_ignores=[]), "<hook>", "exec"), module.__dict__)
    return module


def _state(*, deepseek=False, qwen=False, desired="llm-tp", effective="llm-tp", phase="ready"):
    component = lambda name, ready: {
        "name": name,
        "ready": ready,
        "desired_replicas": 1 if ready else 0,
        "ready_replicas": 1 if ready else 0,
    }
    return {
        "phase": phase,
        "desired_mode": desired,
        "effective_mode": effective,
        "components": {
            "dgx1": [
                component("deepseek-worker", deepseek),
                component("dense-uncensored", qwen),
            ],
            "dgx2": [component("deepseek-head", deepseek)],
        },
    }


def test_tooling_uses_the_tp2_resident_only_when_both_ranks_are_ready(hook):
    # 26-08: el residente llm-tp es qwen38-flash-next. Las keys de componente
    # del fixture (deepseek-head/worker) se quedan: son el contrato del
    # dashboard y hoy apuntan a los deploys qwen38-flash-next-*.
    state = _state(deepseek=True)
    assert hook._tooling_target_for_compute_mode(state) == (
        "qwen38-flash-next",
        None,
    )
    assert hook._tooling_route_for_state(state, lambda name: name == "qwen38-flash-next") == (
        "qwen38-flash-next",
        "primary",
        None,
    )


def test_tooling_uses_qwen_when_qwen_is_the_ready_resident(hook):
    # 26-09-2026: `creative` perdio su destino cuando el 27B salio del
    # model_list. El arbitro puede seguir REPORTANDO el modo (el contrato de
    # COMPONENTS del dashboard vive aparte), pero tooling ya no tiene a quien
    # reescribir ahi: falla en visible y la ruta degrada a la red de nube,
    # nunca a un nombre que ya no existe.
    state = _state(qwen=True, desired="creative", effective="creative")
    assert hook._tooling_target_for_compute_mode(state) == (
        None, "compute_mode_invalid")
    assert hook._tooling_route_for_state(
        state, lambda name: name == "alibaba-q38-flash") == (
        "alibaba-q38-flash", "degraded", "compute_mode_invalid")


def test_transition_keeps_whichever_resident_is_actually_ready(hook):
    state = _state(
        deepseek=True,
        desired="creative",
        effective="llm-tp",
        phase="switching",
    )
    assert hook._tooling_target_for_compute_mode(state) == ("qwen38-flash-next", None)


def test_no_ready_resident_degrades_to_the_cloud_twin(hook):
    state = _state()
    assert hook.TOOLING_FALLBACKS == ("alibaba-q38-flash",)
    assert hook._tooling_route_for_state(state, lambda name: name == "alibaba-q38-flash") == (
        "alibaba-q38-flash",
        "degraded",
        "tooling_resident_not_ready",
    )


def test_no_ready_resident_and_no_cloud_twin_fails_closed(hook):
    assert hook._tooling_route_for_state(_state(), lambda _name: False) == (
        None,
        "dry",
        "tooling_resident_not_ready",
    )


def test_keys_without_fallbacks_fail_closed_even_with_the_twin_live(hook):
    assert hook._tooling_route_for_state(
        _state(), lambda name: name == "alibaba-q38-flash", disable_fallbacks=True
    ) == (None, "dry", "tooling_resident_not_ready")


def test_proxy_fallbacks_never_leave_local_models():
    docs = [doc for doc in yaml.safe_load_all(MANIFEST.read_text()) if doc]
    raw = next(
        doc["data"]["config.yaml"]
        for doc in docs
        if doc.get("kind") == "ConfigMap"
        and doc["metadata"]["name"] == "litellm-config"
    )
    config = yaml.safe_load(raw)
    entries = config.get("router_settings", {}).get("fallbacks") or []
    graph = {
        source: destinations
        for entry in entries
        for source, destinations in entry.items()
    }
    # 24-08-2026: `high` y `max` se retiran del model_list —eran el mismo backend
    # con otro nivel de pensamiento, que hoy se pide con `reasoning_effort`— y con
    # ellos sus dos saltos, que eran los unicos. Un fallback declarado para un
    # alias que ya no existe no se dispara jamas. El grafo quedo VACIO.
    #
    # 20-09-2026: deja de estar vacio, con UNA arista y decidida a proposito por el
    # owner. `graph == {}` era la forma de escribir "un fallback no saca trafico de
    # los modelos locales" cuando NO habia gemelo en la nube al que caer; ahora lo
    # hay (plan Team de Alibaba Model Studio) y el owner pidio ese salto. Lo que el
    # contrato protege sigue siendo lo mismo, pero ahora se escribe explicito: la
    # lista blanca es de UNA entrada y todo lo demas sigue prohibido.
    #
    # OJO A LO QUE IMPLICA LA ARISTA: cuando dispara, el prompt SALE de la maquina
    # a un proveedor de terceros. Por eso la fuente permitida es solo el nombre
    # directo del residente y NO `tooling` (que debe fallar visible: es el perfil
    # global) ni ninguna ruta `-uncensored` (el sello `cache_salt: refusal:N` es una
    # extension de nuestro vLLM; Alibaba la ignora y la ruta perderia su proposito
    # EN SILENCIO). Ampliar esta lista es una decision del owner, no del que pasa.
    #
    # 13-10-2026 (DGX-874): segunda arista, `correo-clasificador` -> el mismo gemelo.
    # Es el residente con `timeout: 6` para el clasificador de correo de Synapse, que
    # corta a los 30 s y no esperaba a los 240 s de la primera. No abre un destino
    # nuevo: el envio a Alibaba de ese prompt es el de la decision de Dani del 12-10
    # (DGX-841); la ampliacion es la del plan de DGX-869 (aprobado por el architect) y
    # security la ratifica antes de que la key `synapse` alcance el alias (paso L1: hasta
    # entonces no mueve trafico).
    #
    # 09-11-2026 (INFRA-1243, pedido de Dani): embedder, reranker y STT caen a mac-casa.
    # Destino local (hardware propio, mismos pesos): no saca nada a terceros.
    #
    # 12-12-2026 (DGX-2205, Dani): fuera la arista del residente. Alibaba va con
    # `timeout: 60` (INFRA-1425) y el residente con 600: un turno largo que caia aqui
    # moria donde el local todavia esperaba, y el rebote pagaba el prefijo dos veces.
    # Vuelve a escribir "un fallback no saca trafico de los modelos locales" para el
    # nombre del residente, como estaba antes del 20-09; `correo-clasificador` se queda
    # porque su cadena entera cabria hasta en un fallback corto (timeout 6, DGX-874).
    #
    # 16-12-2026 (DGX-2264 C9, Dani): el clasificador sigue al perfil; con llm-ds es `correo-clasificador-ds`
    # (DeepSeek de casa, mismo timeout 6) y cae al gemelo DeepSeek de Alibaba. El mismo prompt al mismo proveedor.
    PERMITIDAS = {
        "correo-clasificador": ["alibaba-q38-flash"],
        "correo-clasificador-ds": ["alibaba-ds41f1214"],
        "bge-m3": ["bge-m3-mac"],
        "bge-m3-embedding": ["bge-m3-mac"],
        "bge-reranker": ["bge-reranker-mac"],
        "bge-reranker-v2-m3": ["bge-reranker-mac"],
        # DGX-2023: las dos puertas STT (`stt`, `stt-vivo`) y sus alias caen al Whisper
        # de mac-casa (hardware propio; para `stt-vivo` es un último recurso, no un
        # gemelo). Misma clase de arista que las de INFRA-1243.
        "stt": ["stt-turbo-mac"],
        "stt-turbo": ["stt-turbo-mac"],
        "whisper-1": ["stt-turbo-mac"],
        "stt-vivo": ["stt-turbo-mac"],
        "stt-parakeet": ["stt-turbo-mac"],
        # DGX-2158 (09-12-2026, Dani): Qwen4 de dgx3 cae al residente LOCAL. Destino en casa; desde
        # DGX-2205 ya no encadena a Alibaba: la arista del residente fuera, y el Router para aqui.
        "qwen4-35b": ["qwen38-flash-next"],
        "qwen4-35b-uncensored": ["qwen38-flash-next-uncensored"],
    }
    assert graph == PERMITIDAS, (
        "el grafo de fallbacks solo admite las aristas aprobadas (20-09-2026, "
        f"13-10-2026, 09-11-2026, 09-12-2026 y 16-12-2026); encontrado: {graph}"
    )

    # Una ruta sellada solo cae a otra ruta sellada LOCAL (DGX-2158): con cualquier otro destino
    # perderia el sello sin avisar. Y el destino sellado no sigue a ninguna parte.
    for src in (s for s in graph if s.endswith("-uncensored")):
        assert all(t.endswith("-uncensored") and t not in graph for t in graph[src]), src

    # El destino tiene que EXISTIR en el model_list; un fallback a un alias que no
    # se publica no se dispara jamas y es peor que no tenerlo (ver el caso de
    # `high`/`max` de arriba).
    publicados = {m["model_name"] for m in config["model_list"]}
    for source, targets in graph.items():
        assert source in publicados, source
        for target in targets:
            assert target in publicados, target
            # `model_name`, nunca `proveedor/modelo`: el Router resuelve por alias.
            assert "/" not in target, target


def test_la_familia_residente_nunca_aparca_y_el_fallback_sigue_corto():
    """19-10-2026: el residente no aparca nunca (Dani). Un 500 del vLLM aparcaba 15 min y
    todo el perfil daba 429 con /health en 200; el fallback a Alibaba no es un respaldo
    real. Un motor caido sale de la rotacion por `live_backends`, no por cooldown.

    El fallback (Alibaba) sigue aparcando corto: es de pago y el Router rota por cooldown.
    Lo que NO puede pasar es que alguien vuelva a poner un cooldown largo en el residente.
    """
    docs = [doc for doc in yaml.safe_load_all(MANIFEST.read_text()) if doc]
    raw = next(
        doc["data"]["config.yaml"]
        for doc in docs
        if doc.get("kind") == "ConfigMap"
        and doc["metadata"]["name"] == "litellm-config"
    )
    config = yaml.safe_load(raw)
    por_nombre = {m["model_name"]: m for m in config["model_list"]}

    residente = (por_nombre["qwen38-flash-next"].get("model_info") or {}).get("cooldown_time")
    fallback = (por_nombre["alibaba-q38-flash"].get("model_info") or {}).get("cooldown_time")

    assert residente == 0, f"el residente no aparca nunca: cooldown_time {residente}"
    assert fallback is not None and fallback < config["router_settings"]["cooldown_time"], (
        "el fallback de pago sigue aparcando corto, por debajo del default del router"
    )

    # `litellm_params` se copia ENTERO en los kwargs de la llamada al proveedor
    # (docstring de `_get_deployment_cooldown_policy`), asi que cooldown_time ahi
    # se filtraria a la peticion de salida. `_first_present` mira `model_info`
    # primero: ese es su sitio.
    for nombre in ("qwen38-flash-next", "alibaba-q38-flash"):
        assert "cooldown_time" not in por_nombre[nombre]["litellm_params"], (
            f"{nombre}: cooldown_time va en model_info, no en litellm_params"
        )


def test_los_alias_de_alibaba_caben_en_un_boton_de_telegram():
    """El id del alias ES la etiqueta del boton: si no cabe, Telegram recorta.

    El picker de Hermes va por teclado inline de DOS columnas (`_rows_of_two` en
    su adapter de Telegram, fijo, sin configuracion) y Hermes no admite etiqueta
    por modelo — `_declared_model_ids` solo lee las claves del mapa `models:` —,
    luego lo unico que se ve es el id. Medido en la captura de Dani (20-09):
    `qwen38-flash-next` (17) se leia entero y `alibaba-qwen38-max` (18) salia
    `alibaba-…38-max`. Por eso el techo aqui es 17.

    No es un capricho estetico: con el recorte Dani no distinguia q37-max de
    q37-plus y acabo eligiendo a ciegas desde el movil.
    """
    import yaml

    docs = [d for d in yaml.safe_load_all(MANIFEST.read_text()) if d]
    cm = next(d for d in docs if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "litellm-config")
    config = yaml.safe_load(cm["data"]["config.yaml"])

    anchos = {
        m["model_name"]: len(m["model_name"])
        for m in config["model_list"]
        if str(m["model_name"]).startswith("alibaba-")
    }
    assert anchos, "se han ido los alias de Alibaba del model_list"
    pasados = {n: w for n, w in anchos.items() if w > 17}
    assert not pasados, f"no caben en un boton de 2 columnas: {pasados}"


def test_el_puente_de_renombrado_no_apunta_a_la_nada():
    """Cada nombre viejo del puente tiene que seguir siendo un grupo publicado.

    `model_group_alias` resuelve ANTES de enrutar, asi que un destino mal escrito
    no da error de config: da un 400 en runtime con el nombre del cliente
    delante — el mismo fallo que este puente vino a curar. Y el puente tampoco
    puede quedarse para siempre: si el destino se renombra otra vez y el puente
    sigue, el nombre viejo apunta a un grupo que ya no existe.
    """
    import yaml

    docs = [d for d in yaml.safe_load_all(MANIFEST.read_text()) if d]
    cm = next(d for d in docs if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "litellm-config")
    config = yaml.safe_load(cm["data"]["config.yaml"])

    puente = (config.get("router_settings") or {}).get("model_group_alias") or {}
    publicados = {m["model_name"] for m in config["model_list"]}

    viejos = {k for k in puente if k.startswith("alibaba-")}
    assert viejos, "el puente del renombrado de Alibaba ha desaparecido sin avisar"
    colgados = {viejo: dest for viejo, dest in puente.items() if dest not in publicados}
    assert not colgados, f"alias viejos apuntando a un grupo inexistente: {colgados}"
    # y el destino corto es el que de verdad se sirve (no un tercer nombre)
    assert all(dest.startswith("alibaba-") for k, dest in puente.items()
               if k.startswith("alibaba-"))


def test_tooling_switch_off_fails_closed_but_keeps_key_fallbacks(hook):
    """Interruptor «tooling sin residente» apagado (25-09-2026): base_fallbacks=()
    quita TOOLING_FALLBACKS; la lista de la key (demos) la gobierna su propio
    interruptor y sigue valiendo si llega."""
    live = lambda name: name == "alibaba-q38-flash"  # noqa: E731
    assert hook._tooling_route_for_state(_state(), live, base_fallbacks=()) == (
        None, "dry", "tooling_resident_not_ready")
    assert hook._tooling_route_for_state(
        _state(), live, base_fallbacks=(), extra_fallbacks=("alibaba-q38-flash",)
    ) == ("alibaba-q38-flash", "degraded", "tooling_resident_not_ready")
