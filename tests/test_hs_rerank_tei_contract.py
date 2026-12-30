"""El alias de rerank de la casa habla TEI con hs-rerank-1 y devuelve el logit (30-12-2026)."""
import ast
import json
import textwrap
import uuid
from pathlib import Path
from types import SimpleNamespace

import yaml

MANIFEST = Path(__file__).resolve().parents[1] / "k8s" / "manifest.yaml"
FUNCIONES = {"_tei_transform_rerank_request", "_tei_transform_rerank_response"}


def _parche():
    texto = MANIFEST.read_text()
    ini = texto.index("    _original_transform_request = InfinityRerankConfig")
    fin = texto.index("    InfinityRerankConfig.transform_rerank_request = _tei")
    ns = {
        "InfinityRerankConfig": SimpleNamespace(transform_rerank_request=lambda self, model, params, headers, **kw: dict(params)),
        "uuid": uuid,
        **{n: (lambda **kw: SimpleNamespace(**kw)) for n in (
            "RerankResponse", "RerankResponseMeta", "RerankBilledUnits", "RerankTokens", "RerankResponseResult")},
    }
    arbol = ast.parse(textwrap.dedent(texto[ini:fin]))
    assert FUNCIONES <= {n.name for n in arbol.body if isinstance(n, ast.FunctionDef)}
    exec(compile(arbol, "parche", "exec"), ns)
    return ns


def test_hs_rerank_manda_texts_con_logit_y_recorta_top_n():
    ns = _parche()
    params = {"query": "q", "documents": ["a", {"text": "b"}, "c"], "top_n": 2}
    body = ns["_tei_transform_rerank_request"](None, "hs-rerank-1", params, {})
    assert body == {"query": "q", "texts": ["a", "b", "c"], "raw_scores": True, "truncate": True, "top_n": 2}

    crudo = [{"index": 1, "score": 0.3}, {"index": 0, "score": -4.0}, {"index": 2, "score": -9.0}]
    r = ns["_tei_transform_rerank_response"](
        None, "hs-rerank-1", SimpleNamespace(json=lambda: json.loads(json.dumps(crudo))), None, None, request_data=body)
    assert [(x.index, x.relevance_score) for x in r.results] == [(1, 0.3), (0, -4.0)]


def test_el_respaldo_del_mac_sigue_en_formato_infinity():
    params = {"query": "q", "documents": ["a"], "top_n": 1}
    assert _parche()["_tei_transform_rerank_request"](None, "bge-reranker", params, {}) == params


def _modelos(modo):
    for doc in yaml.safe_load_all(MANIFEST.read_text()):
        if doc and doc.get("kind") == "ConfigMap" and doc["metadata"]["name"] == "litellm-config":
            lista = yaml.safe_load(doc["data"]["config.yaml"])["model_list"]
    return {m["model_name"]: m["litellm_params"] for m in lista if m.get("model_info", {}).get("mode") == modo}


def test_todos_los_alias_de_embedding_apuntan_a_hs_embed():
    destinos = _modelos("embedding")
    assert {"hs-embed-1", "bge-m3", "bge-m3-embedding"} <= set(destinos)
    for alias, p in destinos.items():          # ninguno puede servir otro modelo: los vectores no son comparables
        assert p["model"] == "openai/hs-embed-1", alias
        assert p["api_base"] == "http://hindsight-embed.hindsight.svc.cluster.local:8000/v1", alias


def test_los_alias_de_rerank_apuntan_a_hs_rerank():
    destinos = _modelos("rerank")
    for alias in ("hs-rerank-1", "bge-reranker", "bge-reranker-v2-m3"):
        assert destinos[alias]["model"] == "infinity/hs-rerank-1", alias
        assert destinos[alias]["api_base"] == "http://hindsight-rerank.hindsight.svc.cluster.local:8000", alias
