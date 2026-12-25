"""DGX-2319: la cadena de fallback de Qwen4 con el Router REAL de la imagen pineada.

INFRA-2030: `qwen4-35b` es el Splash del MacBook y `qwen4-35b-uncensored` el Infernix de dgx3: dos motores.

model_list, `fallbacks`, `num_retries` y retry policy salen del manifiesto. Solo se cambia el destino de cada
deployment: Qwen4 apunta a un puerto cerrado (motor caido: `Connection refused`, como un Service sin endpoints) o
contesta con `mock_response` (motor en pie); el residente contesta o lanza el `RateLimitError` de su semaforo lleno;
DeepSeek local y Alibaba contestan. Los criterios:
  1. Qwen4 caido -> solo `qwen4-35b` cae al residente local; `qwen4-35b-uncensored` falla visible sin salto.
  2. Qwen4 caido y Qwen3.8 saturado -> DeepSeek local para la ruta normal; la abliterada falla visible.
  3. Qwen4 en pie -> responde Qwen4, sin salto.
Y que el salto censurado llega al `async_pre_call_deployment_hook` con el grupo de origen y el de destino, que es lo
que lee `_resample_on_fallback_hop` para rehacer el muestreo.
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
GRUPOS = ("qwen4-35b", "qwen4-35b-uncensored", "qwen38-flash-next", "deepseek-v41-flash", "alibaba-q38-flash")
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
        elif m["model_name"] == "deepseek-v41-flash":
            lp["mock_response"] = "deepseek"
        else:
            lp["mock_response"] = "alibaba"
        model_list.append(m)
    assert {m["model_name"] for m in model_list} == set(GRUPOS), [m["model_name"] for m in model_list]
    return Router(model_list=model_list, fallbacks=rs["fallbacks"], num_retries=rs.get("num_retries", 0),
                  model_group_retry_policy=rs.get("model_group_retry_policy"),
                  allowed_fails=rs["allowed_fails"], cooldown_time=rs["cooldown_time"])


# Lo que estampa `_apply_uncensored_fallback_policy`: disable_fallbacks en toda ruta abliterada.
SIN_FALLBACK = {"qwen4-35b-uncensored": {"disable_fallbacks": True}}


async def _pide(router, alias):
    t = time.monotonic()
    try:
        r = await router.acompletion(model=alias, messages=[{"role": "user", "content": "hola"}],
                                     **SIN_FALLBACK.get(alias, {}))
        return r.choices[0].message.content, time.monotonic() - t
    except Exception as exc:  # noqa: BLE001 - el criterio espera un error visible
        return f"ERROR {type(exc).__name__}", time.monotonic() - t


async def main():
    saltos = Saltos()
    litellm.callbacks = [saltos]

    # 3. Qwen4 en pie: lo sirve Qwen4, sin salto.
    router = _router(qwen4_en_pie=True, residente_saturado=False)
    for alias in ("qwen4-35b", "qwen4-35b-uncensored"):
        texto, _ = await _pide(router, alias)
        assert texto == "qwen4", (alias, texto)
    assert all(origen in (None, destino) for origen, destino in saltos.vistos), saltos.vistos
    print("criterio 3: Qwen4 en pie responde sin salto")

    # 1. Qwen4 caido: el censurado cae al residente local; el abliterado falla visible sin salto.
    saltos.vistos.clear()
    router = _router(qwen4_en_pie=False, residente_saturado=False)
    texto, segundos = await _pide(router, "qwen4-35b")
    assert texto == "residente", texto
    assert segundos < 10, segundos
    assert ("qwen4-35b", "qwen38-flash-next") in saltos.vistos, saltos.vistos
    print(f"criterio 1: qwen4-35b -> qwen38-flash-next en {segundos:.2f} s")
    saltos.vistos.clear()
    texto, _ = await _pide(router, "qwen4-35b-uncensored")
    assert texto.startswith("ERROR"), texto
    # Sin fallback el hook ve el deployment una vez con origen == destino; ningun salto.
    assert all(o in (None, d) for o, d in saltos.vistos), saltos.vistos
    assert all(d == "qwen4-35b-uncensored" for _, d in saltos.vistos), saltos.vistos
    print(f"criterio 1: qwen4-35b-uncensored falla visible sin salto ({texto})")

    # 2. Qwen4 y Qwen3.8 fallan: la ruta normal prueba DeepSeek y se queda en casa.
    saltos.vistos.clear()
    router = _router(qwen4_en_pie=False, residente_saturado=True)
    texto, _ = await _pide(router, "qwen4-35b")
    assert texto == "deepseek", texto
    saltos_locales = [destino for origen, destino in saltos.vistos if origen == "qwen4-35b"]
    assert saltos_locales.index("qwen38-flash-next") < saltos_locales.index("deepseek-v41-flash"), saltos.vistos
    assert "alibaba-q38-flash" not in saltos_locales, saltos.vistos
    saltos.vistos.clear()
    texto, _ = await _pide(router, "qwen4-35b-uncensored")
    assert texto.startswith("ERROR"), texto
    assert all(d == "qwen4-35b-uncensored" for _, d in saltos.vistos), saltos.vistos
    print("criterio 2: DeepSeek es el segundo fallback local; el abliterado no salta")
    print("qwen4_fallback_chain: OK")


asyncio.run(main())
