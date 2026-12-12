"""DGX-2158: la cadena de fallback de Qwen4 con el Router REAL de la imagen pineada.

model_list, `fallbacks`, `num_retries` y retry policy salen del manifiesto. Solo se cambia el destino de cada
deployment: Qwen4 apunta a un puerto cerrado (motor caido: `Connection refused`, como un Service sin endpoints) o
contesta con `mock_response` (motor en pie); el residente contesta o lanza el `RateLimitError` de su semaforo lleno;
Alibaba contesta. Los tres criterios de DGX-2158:
  1. Qwen4 caido -> el residente local responde, en segundos (los dos alias, cada uno a su gemelo).
  2. Qwen4 caido y residente saturado -> falla en casa, los dos alias. Desde DGX-2205 el residente ya no
     tiene arista a Alibaba, asi que el salto qwen4 -> residente -> alibaba que hacia DGX-2158 ya no existe:
     un turno de Qwen4 no acaba en un motor cuyo `timeout` (60 s de silencio) es mas corto que el del local.
  3. Qwen4 en pie -> responde Qwen4, sin salto.
Y que el salto llega al `async_pre_call_deployment_hook` con el grupo de origen y el de destino, que es lo que
lee `_resample_on_fallback_hop` para rehacer el muestreo.
Uso: tests/integration/run_alibaba_account_affinity.sh (necesita docker y la imagen).
"""
import asyncio
import os
import pathlib
import time

import litellm
import yaml
from litellm import Router
from litellm.integrations.custom_logger import CustomLogger

MANIFEST = pathlib.Path(os.environ.get("REPO", ".")) / "k8s" / "manifest.yaml"
GRUPOS = ("qwen4-35b", "qwen4-35b-uncensored", "qwen38-flash-next", "qwen38-flash-next-uncensored",
          "alibaba-q38-flash")
CAIDO = "http://127.0.0.1:9/v1"  # nadie escucha: Connection refused, como un Service sin endpoints


def _config():
    for doc in yaml.safe_load_all(MANIFEST.read_text()):
        if doc and doc.get("kind") == "ConfigMap" and doc["metadata"]["name"] == "litellm-config":
            return yaml.safe_load(doc["data"]["config.yaml"])
    raise SystemExit("no encuentro el ConfigMap litellm-config")


class Saltos(CustomLogger):
    def __init__(self):
        super().__init__()
        self.vistos = []

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        meta = kwargs.get("metadata") or {}
        self.vistos.append((meta.get("original_model_group"), meta.get("model_group")))
        return None


def _router(qwen4_en_pie, residente_saturado):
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
        if m["model_name"].startswith("qwen4"):
            if qwen4_en_pie:
                lp["mock_response"] = "qwen4"
            else:
                lp["api_base"] = CAIDO
        elif m["model_name"].startswith("qwen38"):
            lp["mock_response"] = "litellm.RateLimitError" if residente_saturado else "residente"
        else:
            lp["mock_response"] = "alibaba"
        model_list.append(m)
    assert {m["model_name"] for m in model_list} == set(GRUPOS), [m["model_name"] for m in model_list]
    return Router(model_list=model_list, fallbacks=rs["fallbacks"], num_retries=rs.get("num_retries", 0),
                  model_group_retry_policy=rs.get("model_group_retry_policy"),
                  allowed_fails=rs["allowed_fails"], cooldown_time=rs["cooldown_time"])


# Lo que estampa `_apply_uncensored_fallback_policy` en la ruta abliterada: su unico salto, por peticion.
POR_PETICION = {"qwen4-35b-uncensored": {"fallbacks": [{"qwen4-35b-uncensored": ["qwen38-flash-next-uncensored"]}]}}


async def _pide(router, alias):
    t = time.monotonic()
    try:
        r = await router.acompletion(model=alias, messages=[{"role": "user", "content": "hola"}],
                                     **POR_PETICION.get(alias, {}))
        return r.choices[0].message.content, time.monotonic() - t
    except Exception as exc:  # noqa: BLE001 - el criterio 2 abliterado espera un error
        return f"ERROR {type(exc).__name__}", time.monotonic() - t


async def main():
    saltos = Saltos()
    litellm.callbacks = [saltos]

    # 3. Qwen4 en pie: lo sirve Qwen4, sin salto.
    router = _router(qwen4_en_pie=True, residente_saturado=False)
    for alias in ("qwen4-35b", "qwen4-35b-uncensored"):
        texto, _ = await _pide(router, alias)
        assert texto == "qwen4", (alias, texto)
    # Sin salto, el Router estampa original_model_group == model_group: `_resample_on_fallback_hop` no toca nada.
    assert all(origen in (None, destino) for origen, destino in saltos.vistos), saltos.vistos
    print("criterio 3: Qwen4 en pie responde sin salto")

    # 1. Qwen4 caido: el residente local, cada alias a su gemelo, en segundos.
    saltos.vistos.clear()
    router = _router(qwen4_en_pie=False, residente_saturado=False)
    for alias, gemelo in (("qwen4-35b", "qwen38-flash-next"),
                          ("qwen4-35b-uncensored", "qwen38-flash-next-uncensored")):
        texto, segundos = await _pide(router, alias)
        assert texto == "residente", (alias, texto)
        assert segundos < 10, (alias, segundos)
        assert (alias, gemelo) in saltos.vistos, saltos.vistos
        print(f"criterio 1: {alias} -> {gemelo} en {segundos:.2f} s")

    # 2. Qwen4 caido y residente saturado: los dos alias fallan en casa (DGX-2205 quito la arista del residente).
    saltos.vistos.clear()
    router = _router(qwen4_en_pie=False, residente_saturado=True)
    for alias in ("qwen4-35b", "qwen4-35b-uncensored"):
        texto, _ = await _pide(router, alias)
        # El fallo del residente llega al cliente (el Router lo envuelve en InternalServerError al agotar la
        # cadena, medido en CI): lo que fija el criterio es que NINGUN alias acaba en Alibaba.
        assert texto.startswith("ERROR"), (alias, texto)
        assert (alias, "alibaba-q38-flash") not in saltos.vistos, saltos.vistos
        print(f"criterio 2: {alias} con el gemelo saturado falla en casa, sin Alibaba ({texto})")
    print("qwen4_fallback_chain: OK")


asyncio.run(main())
