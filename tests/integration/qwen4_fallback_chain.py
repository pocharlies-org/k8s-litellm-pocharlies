"""INFRA-2040: Qwen4 no tiene fallback, medido con el Router REAL de la imagen pineada.

`qwen4-35b` es el Splash del MacBook y `qwen4-35b-uncensored` el Infernix de dgx3: dos motores.

model_list, `fallbacks`, `num_retries` y retry policy salen del manifiesto. Solo se cambia el destino de cada
deployment: Qwen4 apunta a un puerto cerrado (motor caido: `Connection refused`) o contesta con `mock_response`
(motor en pie); los demas contestan siempre. Los criterios:
  1. Qwen4 en pie -> responde Qwen4.
  2. Qwen4 caido -> error visible en los dos alias y ningun otro modelo recibe la peticion.
Uso: tests/integration/run_alibaba_account_affinity.sh (necesita docker y la imagen).
"""
import asyncio
import os
import pathlib

import litellm
import yaml
from litellm import Router
from litellm.integrations.custom_logger import CustomLogger

MANIFEST = pathlib.Path(os.environ.get("REPO", ".")) / "k8s" / "manifest.yaml"
QWEN4 = ("qwen4-35b", "qwen4-35b-uncensored")
GRUPOS = QWEN4 + ("qwen38-flash-next", "deepseek-v41-flash", "alibaba-q38-flash")
CAIDO = "http://127.0.0.1:9/v1"  # nadie escucha: Connection refused


def _config():
    for doc in yaml.safe_load_all(MANIFEST.read_text()):
        if doc and doc.get("kind") == "ConfigMap" and doc["metadata"]["name"] == "litellm-config":
            return yaml.safe_load(doc["data"]["config.yaml"])
    raise SystemExit("no encuentro el ConfigMap litellm-config")


class Destinos(CustomLogger):
    def __init__(self):
        super().__init__()
        self.vistos = []

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        self.vistos.append((kwargs.get("metadata") or {}).get("model_group"))
        return None


def _router(qwen4_en_pie):
    config = _config()
    rs = config["router_settings"]
    model_list = []
    for m in config["model_list"]:
        if m["model_name"] not in GRUPOS:
            continue
        m = {"model_name": m["model_name"], "model_info": dict(m["model_info"]),
             "litellm_params": dict(m["litellm_params"])}
        lp = m["litellm_params"]
        lp["api_key"] = "x"
        if m["model_name"] not in QWEN4:
            lp["mock_response"] = "otro"
        elif qwen4_en_pie:
            lp["mock_response"] = "qwen4"
        else:
            lp["api_base"] = CAIDO
        model_list.append(m)
    assert {m["model_name"] for m in model_list} == set(GRUPOS), [m["model_name"] for m in model_list]
    return Router(model_list=model_list, fallbacks=rs["fallbacks"], num_retries=rs.get("num_retries", 0),
                  model_group_retry_policy=rs.get("model_group_retry_policy"),
                  allowed_fails=rs["allowed_fails"], cooldown_time=rs["cooldown_time"])


async def _pide(router, alias):
    try:
        r = await router.acompletion(model=alias, messages=[{"role": "user", "content": "hola"}])
        return r.choices[0].message.content
    except Exception as exc:  # noqa: BLE001 - el criterio espera un error visible
        return f"ERROR {type(exc).__name__}"


async def main():
    destinos = Destinos()
    litellm.callbacks = [destinos]

    router = _router(qwen4_en_pie=True)
    for alias in QWEN4:
        texto = await _pide(router, alias)
        assert texto == "qwen4", (alias, texto)
    print("criterio 1: Qwen4 en pie responde")

    router = _router(qwen4_en_pie=False)
    for alias in QWEN4:
        destinos.vistos.clear()
        texto = await _pide(router, alias)
        assert texto.startswith("ERROR"), (alias, texto)
        assert set(destinos.vistos) == {alias}, destinos.vistos
        print(f"criterio 2: {alias} falla visible sin salto ({texto})")
    print("qwen4_fallback_chain: OK")


asyncio.run(main())
