"""La cache de keys es compartida: una concesion vale en todas las replicas (DGX-2104).

POR QUE EXISTE (2026-12-07)
---------------------------
La cache de keys vive en memoria de cada pod con TTL 3600 (DGX-1099). Sin capa
compartida, `POST /key/update` solo invalida el pod que atiende la peticion y las
demas replicas sirven la allowlist vieja hasta una hora: ese dia la misma key daba
403 `key_model_access_denied` en una replica y 200 en la otra, 40 min despues del
alta. Con `coordination_redis` + `enable_redis_auth_cache`, la invalidacion llega a
todas. Si alguien quita cualquiera de las dos, el divergencia vuelve en silencio.
"""
import pathlib

import yaml


MANIFEST = pathlib.Path(__file__).resolve().parents[1] / "k8s" / "manifest.yaml"


def _config():
    docs = [d for d in yaml.safe_load_all(MANIFEST.read_text()) if d]
    cm = next(
        d for d in docs
        if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "litellm-config"
    )
    return yaml.safe_load(cm["data"]["config.yaml"])


def test_la_cache_de_keys_comparte_invalidacion_entre_replicas():
    config = _config()
    assert config["litellm_settings"].get("enable_redis_auth_cache") is True
    redis = config["general_settings"]["coordination_redis"]
    assert redis["host"] == "litellm-valkey.litellm.svc.cluster.local"
    assert redis["port"] == 6379
    # El password sale del secret que el pod ya tiene; nunca literal en git.
    assert redis["password"].startswith("os.environ/")


def test_la_ttl_de_la_cache_de_keys_sigue_siendo_la_de_dgx_1099():
    # La capa compartida no cambia el motivo de la TTL larga: autenticar sin DB.
    assert float(_config()["general_settings"]["user_api_key_cache_ttl"]) == 3600