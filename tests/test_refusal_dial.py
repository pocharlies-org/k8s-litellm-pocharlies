"""Prueba el bloque del dial EXTRAIDO del ConfigMap, con httpx y router falsos."""
import json, logging, math, os, sys, textwrap, threading, time, types, unittest
from pathlib import Path

import yaml

# El codigo que se prueba VIVE en el ConfigMap: es la copia que corre. Se extrae
# de ahi en vez de duplicarlo en un .py suelto, que es como se acaba probando una
# version que el cluster no ejecuta.
MANIFEST = Path(__file__).resolve().parents[1] / "k8s" / "manifest.yaml"

SRC = None
for d in yaml.safe_load_all(open(MANIFEST)):
    if d and d.get('kind') == 'ConfigMap' and d['metadata']['name'] == 'litellm-config':
        SRC = d['data']['litellm_strip_params.py']
lines = SRC.split('\n')
start = next(i for i, l in enumerate(lines) if l.strip().startswith('REFUSAL_RUNTIMES_DEFAULT = ['))
# Hasta JUSTO ANTES del registro de rutas: eso necesita fastapi y el proxy vivo.
# Todo lo de arriba (registro, cache, resolucion de alias, estado publicado) es
# logica pura y se prueba aqui.
end = next(i for i, l in enumerate(lines) if l.strip() == 'def _register_refusal_routes():')
BLOCK = textwrap.dedent('\n'.join(lines[start:end]))

heads = {}          # admin_url -> body
calls = {"n": 0}

class _Resp:
    def __init__(self, body): self._b = body
    def json(self): return self._b

class _AsyncClient:
    def __init__(self, timeout=None): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def get(self, url):
        calls["n"] += 1
        if url not in heads: raise RuntimeError("connection refused")
        return _Resp(heads[url])

httpx_stub = types.SimpleNamespace(
    AsyncClient=_AsyncClient,
    get=lambda url, timeout=None: (_Resp(heads[url]) if url in heads
                                   else (_ for _ in ()).throw(RuntimeError("refused"))),
)

router = types.SimpleNamespace(model_list=[])
proxy_server = types.ModuleType("litellm.proxy.proxy_server")
proxy_server.llm_router = router
sys.modules.setdefault("litellm", types.ModuleType("litellm"))
sys.modules.setdefault("litellm.proxy", types.ModuleType("litellm.proxy"))
sys.modules["litellm.proxy.proxy_server"] = proxy_server

# El registro REAL de produccion tiene dos runtimes desde DGX-852, los dos del
# MISMO modelo y con la misma lambda (1.0). El mecanismo es N-runtime, y sus
# invariantes --que cada uno sella SU lambda, con su cache y su TTL, sin
# contaminar al otro-- necesitan dos con lambdas distintas para poder fallar.
# Se inyectan por el override de entorno, que es la via soportada. El registro
# de verdad se fija aparte, en
# `test_el_registro_real_de_produccion_es_el_backend_con_capa`, que lee
# REFUSAL_RUNTIMES_DEFAULT sin override.
SYNTH = [
    {"key": "qwen38-27b-nvfp4",
     "label": "Qwen3.8-27B NVFP4 (dense)",
     "admin_url": "http://vllm-qwen38-27b-uncensored.llm.svc.cluster.local:8000"
                  "/admin/refusal_lambda",
     "api_base_match": "vllm-qwen38-27b-uncensored",
     "on_lambda": 1.0},
    {"key": "runtime-b",
     "label": "Segundo runtime (sintetico, solo test)",
     "admin_url": "http://runtime-b.llm.svc.cluster.local:8000"
                  "/admin/refusal_lambda",
     "api_base_match": "runtime-b",
     "on_lambda": 1.5},
]
os.environ["LITELLM_REFUSAL_RUNTIMES"] = json.dumps(SYNTH)

ns = {"os": os, "json": json, "math": math, "time": time, "threading": threading,
      "httpx": httpx_stub, "log": logging.getLogger("t")}
exec(compile(BLOCK, "dial", "exec"), ns)
del os.environ["LITELLM_REFUSAL_RUNTIMES"]

DS = "http://runtime-b.llm.svc.cluster.local:8000/admin/refusal_lambda"
QW = "http://vllm-qwen38-27b-uncensored.llm.svc.cluster.local:8000/admin/refusal_lambda"


def run(coro):
    import asyncio
    return asyncio.run(coro)


class DialTest(unittest.TestCase):
    def setUp(self):
        # Se reinstala en CADA test, no una vez al importar: otros tests de esta
        # carpeta meten sus propios stubs de litellm en sys.modules y el que quede
        # el ultimo gana. Aislado pasaba; en la suite entera el bloque veia el
        # router de otro test y la resolucion alias -> runtime salia vacia.
        sys.modules["litellm.proxy.proxy_server"] = proxy_server
        heads.clear(); calls["n"] = 0
        for slot in ns["_refusal_cache"].values():
            slot.update({"ts": 0.0, "value": None, "reason": "never_read", "raw": None})
        ns["_alias_runtime_cache"].update({"ts": 0.0, "map": {}})
        router.model_list = [
            {"model_name": "tooling", "litellm_params": {
                "api_base": "http://vllm-qwen38-27b-uncensored.llm.svc.cluster.local:8000/v1"}},
            {"model_name": "max", "litellm_params": {
                "api_base": "http://runtime-b.llm.svc.cluster.local:8000/v1"}},
            {"model_name": "openai/remote-model", "litellm_params": {
                "api_base": "https://api.example.invalid/v1"}},
        ]

    def test_registro_tiene_on_lambda_distinto_por_runtime(self):
        by = ns["REFUSAL_RUNTIMES_BY_KEY"]
        self.assertEqual(by["runtime-b"]["on_lambda"], 1.5)
        self.assertEqual(by["qwen38-27b-nvfp4"]["on_lambda"], 1.0)

    def test_rango_experimental_llega_hasta_dos_y_medio(self):
        self.assertEqual(ns["REFUSAL_MIN_LAMBDA"], 0.0)
        self.assertEqual(ns["REFUSAL_MAX_LAMBDA"], 2.5)
        rt = ns["REFUSAL_RUNTIMES_BY_KEY"]["runtime-b"]
        self.assertEqual(ns["_refusal_lambda_from_payload"](
            {"lambda": 2.5}, rt), 2.5)
        for invalid in (-0.01, 2.5001, float("nan")):
            with self.assertRaisesRegex(ValueError, "fuera de rango"):
                ns["_refusal_lambda_from_payload"]({"lambda": invalid}, rt)

    def test_enabled_solo_queda_como_compatibilidad_de_rollout(self):
        rt = ns["REFUSAL_RUNTIMES_BY_KEY"]["runtime-b"]
        self.assertEqual(ns["_refusal_lambda_from_payload"](
            {"enabled": True}, rt), 1.5)
        self.assertEqual(ns["_refusal_lambda_from_payload"](
            {"enabled": False}, rt), 0.0)

    def test_cada_runtime_sella_SU_lambda_y_no_la_del_otro(self):
        heads[DS] = {"lambda": 1.5, "consistent": True, "per_rank": [1.5, 1.5]}
        heads[QW] = {"lambda": 0.0, "consistent": True, "per_rank": [0.0]}
        self.assertEqual(run(ns["_refusal_lambda_for_async"]("max", None)),
                         (1.5, "runtime-b"))
        self.assertEqual(run(ns["_refusal_lambda_for_async"]("tooling", None)),
                         (0.0, "qwen38-27b-nvfp4"))

    def test_head_caido_no_apaga_el_sellado_del_otro(self):
        heads[QW] = {"lambda": 1.0, "consistent": True, "per_rank": [1.0]}
        self.assertEqual(run(ns["_refusal_lambda_for_async"]("max", None)),
                         (None, "runtime-b"))
        self.assertEqual(run(ns["_refusal_lambda_for_async"]("tooling", None)),
                         (1.0, "qwen38-27b-nvfp4"))

    def test_alias_ajeno_no_se_sella(self):
        heads[QW] = {"lambda": 1.0}
        self.assertEqual(run(ns["_refusal_lambda_for_async"]("openai/remote-model", None)),
                         (None, None))

    def test_ttl_cachea_por_runtime_sin_mezclar(self):
        heads[DS] = {"lambda": 1.5}; heads[QW] = {"lambda": 0.0}
        run(ns["_refusal_lambda_for_async"]("max", None))
        run(ns["_refusal_lambda_for_async"]("tooling", None))
        n = calls["n"]
        run(ns["_refusal_lambda_for_async"]("max", None))
        run(ns["_refusal_lambda_for_async"]("tooling", None))
        self.assertEqual(calls["n"], n, "dentro del TTL no debe repreguntar")
        self.assertEqual(run(ns["_refusal_lambda_for_async"]("max", None))[0], 1.5)

    def test_tp_inconsistente_no_sella(self):
        heads[DS] = {"lambda": 1.5, "consistent": False, "per_rank": [1.5, 0.0]}
        self.assertEqual(run(ns["_refusal_lambda_for_async"]("max", None))[0], None)

    def test_un_solo_rank_sin_consistent_si_sella(self):
        heads[QW] = {"lambda": 1.0, "consistent": True, "per_rank": [1.0]}
        del heads[QW]["consistent"]
        self.assertEqual(run(ns["_refusal_lambda_for_async"]("tooling", None))[0], 1.0)

    def test_router_vacio_conserva_el_mapa_anterior(self):
        heads[QW] = {"lambda": 1.0}
        run(ns["_refusal_lambda_for_async"]("tooling", None))
        router.model_list = []
        ns["_alias_runtime_cache"]["ts"] = 0.0
        self.assertIsNotNone(ns["_refusal_runtime_for"]("tooling", None))

    def test_api_base_explicito_gana_sin_router(self):
        heads[DS] = {"lambda": 1.5}
        router.model_list = []
        ns["_alias_runtime_cache"].update({"ts": 0.0, "map": {}})
        self.assertEqual(
            run(ns["_refusal_lambda_for_async"](
                "loquesea", "http://runtime-b.llm.svc:8000/v1")),
            (1.5, "runtime-b"))

    def test_env_override_con_json_roto_cae_al_default(self):
        os.environ["LITELLM_REFUSAL_RUNTIMES"] = "{no json"
        try:
            # El default de produccion: dos runtimes desde DGX-852 (el residente
            # es 2 + 1: TP=2 y TP=1, cada uno con su /admin/refusal_lambda).
            self.assertEqual(len(ns["_load_refusal_runtimes"]()), 2)
        finally:
            del os.environ["LITELLM_REFUSAL_RUNTIMES"]

    def test_fleet_name_sale_del_host_del_admin_url(self):
        # Es el ancla con la que el panel casa la chapa contra la fila de la
        # flota. Si deja de derivarse del Service, la chapa desaparece sin ruido.
        by = ns["REFUSAL_RUNTIMES_BY_KEY"]
        self.assertEqual(
            ns["_refusal_fleet_name"](by["runtime-b"]),
            "runtime-b")
        self.assertEqual(
            ns["_refusal_fleet_name"](by["qwen38-27b-nvfp4"]),
            "vllm-qwen38-27b-uncensored")

    def test_dgx980_el_sello_por_peticion_se_lee_como_su_lambda(self):
        # El alias -uncensored lleva `refusal:1.0`; el motor lo aplica por encima
        # del dial, y es lo que hay que sellar. Lo que no es un sello de refusal, nada.
        f = ns["_salt_lambda"]
        self.assertEqual(f("refusal:1.0"), 1.0)
        self.assertEqual(f("refusal:0"), 0.0)
        self.assertIsNone(f(None))
        self.assertIsNone(f("conversacion-42"))
        self.assertIsNone(f("refusal:x"))
        # No finitos: la sal es entrada del cliente y romperia el JSON del panel.
        self.assertIsNone(f("refusal:inf"))
        self.assertIsNone(f("refusal:nan"))
        self.assertIsNone(f("refusal:1e999"))

    def test_estado_publicado_lleva_alias_on_lambda_y_per_rank(self):
        heads[QW] = {"lambda": 1.0, "consistent": True, "per_rank": [1.0]}
        run(ns["_refusal_lambda_for_async"]("tooling", None))
        st = ns["_refusal_runtime_state"](
            ns["REFUSAL_RUNTIMES_BY_KEY"]["qwen38-27b-nvfp4"],
            ns["_refusal_aliases_by_runtime"]())
        self.assertEqual(st["lambda"], 1.0)
        self.assertTrue(st["enabled"])
        self.assertTrue(st["stamping"])
        self.assertEqual(st["on_lambda"], 1.0)
        self.assertEqual(st["min_lambda"], 0.0)
        self.assertEqual(st["max_lambda"], 2.5)
        self.assertEqual(st["per_rank"], [1.0])
        self.assertIn("tooling", st["aliases"])
        self.assertEqual(st["fleet_name"], "vllm-qwen38-27b-uncensored")

    def test_head_caido_publica_sin_lectura_y_no_censurado(self):
        # No poder leer NO es "lambda=0": pintar censurado ahi seria afirmar algo
        # que no se sabe. enabled queda None y stamping False.
        st = ns["_refusal_runtime_state"](
            ns["REFUSAL_RUNTIMES_BY_KEY"]["runtime-b"],
            ns["_refusal_aliases_by_runtime"]())
        self.assertIsNone(st["lambda"])
        self.assertIsNone(st["enabled"])
        self.assertFalse(st["stamping"])

    def test_el_registro_real_de_produccion_es_el_backend_con_capa(self):
        # Sin override: lo que corre en el cluster. La regla NO es "los modelos
        # que nos gustaria abliterar" sino "los que SIRVEN
        # /admin/refusal_lambda": un dial que no puede leer publicaria "no
        # censurado" sobre un backend que nadie ha medido.
        #
        # DeepSeek se retiro el 01-09 y su dial se fue con el. qwen38-flash-next
        # entro el 04-09, cuando dejo de ser cierto que no servia el endpoint:
        # corre la imagen rank1 -g desde el 03-09 (k8s-ai#40) y responde 200.
        # 26-09: `qwen38-27b-nvfp4` sale con el alias del 27B — vivia a 0
        # replicas fuera de `creative` desde el 21-09; registrar el dial de un
        # backend que ya no tiene nombre en el catalog es pintar una fila muerta
        # en el panel.
        real = ns["REFUSAL_RUNTIMES_DEFAULT"]
        # DGX-852 (14-10-2026): dos motores del MISMO modelo, cada uno con su dial.
        self.assertEqual(
            sorted(r["key"] for r in real),
            ["qwen38-flash-next", "qwen38-flash-next-tp1"])
        by = {r["key"]: r for r in real}
        self.assertEqual(by["qwen38-flash-next"]["on_lambda"], 1.0)
        self.assertEqual(by["qwen38-flash-next-tp1"]["on_lambda"], 1.0)
        self.assertNotIn("deepseek", json.dumps(real).lower())
        self.assertNotIn("27b", json.dumps(real).lower())

    def test_el_admin_url_de_flash_next_es_el_del_par_no_el_del_head(self):
        # Existen los DOS Services (`qwen38-flash-next` y
        # `qwen38-flash-next-head`) y los dos contestan. Pero el panel ancla la
        # chapa por igualdad EXACTA contra el nombre que deriva de la fila de la
        # flota, y esa fila es el par TP: tpBase('...-head') -> '...'. Con el
        # Service del head, `_refusal_fleet_name` devolveria
        # `qwen38-flash-next-head` y la chapa no anclaria en ninguna fila —
        # sin un solo error, que es como se pierden estas cosas.
        by = {r["key"]: r for r in ns["REFUSAL_RUNTIMES_DEFAULT"]}
        rt = by["qwen38-flash-next"]
        self.assertNotIn("-head.", rt["admin_url"])
        self.assertEqual(ns["_refusal_fleet_name"](rt), "qwen38-flash-next")
        # DGX-852: igual el TP=1 -- su Service propio, y la chapa con el nombre de
        # ese Service (es la fila que la flota del panel tendra que tener).
        tp1 = by["qwen38-flash-next-tp1"]
        self.assertNotIn("-head.", tp1["admin_url"])
        self.assertEqual(ns["_refusal_fleet_name"](tp1), "qwen38-flash-next-tp1")

    def test_env_override_valido_se_respeta(self):
        os.environ["LITELLM_REFUSAL_RUNTIMES"] = json.dumps([
            {"key": "solo", "admin_url": "http://x/admin", "on_lambda": 0.7,
             "api_base_match": "x"}])
        try:
            rts = ns["_load_refusal_runtimes"]()
            self.assertEqual([r["key"] for r in rts], ["solo"])
            self.assertEqual(rts[0]["on_lambda"], 0.7)
        finally:
            del os.environ["LITELLM_REFUSAL_RUNTIMES"]


class GemelosTest(unittest.TestCase):
    """DGX-852: UN alias servido por DOS motores con dial propio.

    Con el registro de produccion (sin el override sintetico de `DialTest`) y el
    model_list real del residente 2+1. Es lo que se rompe si alguien afloja el
    `api_base_match` del TP=2: `qwen38-flash-next` es subcadena del host del
    gemelo, asi que el primer runtime se comia las peticiones clavadas en TP=1 --
    selladas con la lambda del motor equivocado y sin chapa para el segundo dial.
    """

    def setUp(self):
        sys.modules["litellm.proxy.proxy_server"] = proxy_server
        heads.clear(); calls["n"] = 0
        os.environ.pop("LITELLM_REFUSAL_RUNTIMES", None)
        # Segunda ejecucion del MISMO bloque extraido, sin override: los runtimes
        # y los matches que corren en el cluster.
        real = {"os": os, "json": json, "math": math, "time": time, "threading": threading,
                "httpx": httpx_stub, "log": logging.getLogger("t")}
        exec(compile(BLOCK, "dial-real", "exec"), real)
        real["_alias_runtime_cache"].update({"ts": 0.0, "map": {}})
        self.real = real
        router.model_list = [
            {"model_name": "qwen38-flash-next", "litellm_params": {
                "api_base": "http://qwen38-flash-next.llm.svc.cluster.local:8000/v1"}},
            {"model_name": "qwen38-flash-next", "litellm_params": {
                "api_base": "http://qwen38-flash-next-tp1.llm.svc.cluster.local:8000/v1"}},
        ]

    def test_el_alias_gemelo_queda_apuntado_a_los_dos_runtimes(self):
        self.assertEqual(
            self.real["_alias_runtime_map"]()["qwen38-flash-next"],
            ["qwen38-flash-next", "qwen38-flash-next-tp1"])

    def test_sin_api_base_sella_por_el_primero_declarado(self):
        # El pin del backend se decide DESPUES de este hook: con dos motores y el
        # nombre a secas no se sabe cual va a contestar, y la etiqueta historica
        # toma el del mayor peso (TP=2).
        self.assertEqual(
            self.real["_refusal_runtime_for"]("qwen38-flash-next", None)["key"],
            "qwen38-flash-next")

    def test_el_api_base_del_tp1_sella_SU_dial(self):
        self.assertEqual(
            self.real["_refusal_runtime_for"](
                "qwen38-flash-next",
                "http://qwen38-flash-next-tp1.llm.svc.cluster.local:8000/v1")["key"],
            "qwen38-flash-next-tp1")

    def test_la_chapa_lista_el_alias_en_las_dos_filas(self):
        by = self.real["_refusal_aliases_by_runtime"]()
        self.assertIn("qwen38-flash-next", by["qwen38-flash-next"])
        self.assertIn("qwen38-flash-next", by["qwen38-flash-next-tp1"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
