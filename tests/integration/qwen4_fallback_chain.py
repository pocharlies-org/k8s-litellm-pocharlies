"""`qwen4-35b-uncensored` con dos destinos, medido con el Router REAL de la imagen pineada (INFRA-2040, Dani 31-12-2026).

`qwen4-35b-uncensored` va al Splash del MacBook (`order: 1`) y, si falla, al Infernix de dgx3 (`order: 2`);
`qwen4-35b` sigue solo en el Splash del MacBook, como en main. model_list, `fallbacks`, `num_retries` y retry
policy salen del manifiesto, y el sello de `-uncensored` lo pone `_apply_uncensored_fallback_policy` del hook,
extraido tal cual. Solo cambia el destino de cada deployment: un servidor local que apunta lo que recibe (en pie) o
un puerto cerrado (`Connection refused`). Los criterios:
  1. Mac en pie -> contesta el Mac a los dos nombres; `-uncensored` pide los pesos abliterados.
  2. Mac caido y dgx3 en pie -> `-uncensored` lo contesta dgx3 con su sello; `qwen4-35b` falla visible.
  3. Los dos caidos -> error visible y ningun otro modelo recibe la peticion, tampoco si el cliente trae `fallbacks`.
  4. Las listas vacias del sello no viajan al motor.
Uso: tests/integration/run_alibaba_account_affinity.sh (necesita docker y la imagen).
"""
import ast
import asyncio
import json
import os
import pathlib

import litellm
import yaml
from litellm import Router
from litellm.integrations.custom_logger import CustomLogger

MANIFEST = pathlib.Path(os.environ.get("REPO", ".")) / "k8s" / "manifest.yaml"
SELLOS = {"qwen4-35b-uncensored": "refusal:1.5"}
QWEN4 = ("qwen4-35b", "qwen4-35b-uncensored")
GRUPOS = QWEN4 + ("deepseek-v41-flash", "alibaba-q38-flash")
CAIDO = "http://127.0.0.1:9/v1"  # nadie escucha: Connection refused


def _configmap():
    for doc in yaml.safe_load_all(MANIFEST.read_text()):
        if doc and doc.get("kind") == "ConfigMap" and doc["metadata"]["name"] == "litellm-config":
            return doc["data"]
    raise SystemExit("no encuentro el ConfigMap litellm-config")


CONFIG = yaml.safe_load(_configmap()["config.yaml"])


def _hook():
    quiero = {"_apply_uncensored_fallback_policy", "_prefix_cache_off", "UNCENSORED_GATED_ALIASES", "UNCENSORED_ORDERED_ALIASES",
              "TOOLING_UNCENSORED_ALIASES", "TOOLING_UNCENSORED_MODE_TARGETS"}
    nodos = [n for n in ast.parse(_configmap()["litellm_strip_params.py"]).body
             if getattr(n, "name", None) in quiero
             or isinstance(n, ast.Assign) and any(getattr(t, "id", None) in quiero for t in n.targets)]
    ns = {}
    exec(compile(ast.Module(body=nodos, type_ignores=[]), "<hook>", "exec"), ns)  # noqa: S102
    return ns["_apply_uncensored_fallback_policy"], ns["_prefix_cache_off"]


class Motor:
    """Servidor OpenAI minimo que apunta el cuerpo de cada peticion."""

    def __init__(self, nombre):
        self.nombre, self.cuerpos = nombre, []

    async def arranca(self):
        self.servidor = await asyncio.start_server(self._atiende, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self.servidor.sockets[0].getsockname()[1]}/v1"
        return self

    async def _atiende(self, reader, writer):
        cabecera = (await reader.readuntil(b"\r\n\r\n")).decode()
        largo = int([h for h in cabecera.splitlines() if h.lower().startswith("content-length:")][0].split(":")[1])
        self.cuerpos.append(json.loads(await reader.readexactly(largo)))
        cuerpo = json.dumps({
            "id": "c", "object": "chat.completion", "created": 0, "model": "m",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": self.nombre}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }).encode()
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\nconnection: close\r\n"
                     + f"content-length: {len(cuerpo)}\r\n\r\n".encode() + cuerpo)
        await writer.drain()
        writer.close()


class Destinos(CustomLogger):
    def __init__(self, prefix_cache_off):
        super().__init__()
        self.vistos, self.prefix_cache_off = [], prefix_cache_off

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        self.vistos.append((kwargs.get("metadata") or {}).get("model_group"))
        return kwargs if self.prefix_cache_off(kwargs) else None


def _router(mac, dgx3):
    rs = CONFIG["router_settings"]
    model_list = []
    for m in CONFIG["model_list"]:
        if m["model_name"] not in GRUPOS:
            continue
        lp = {**m["litellm_params"], "api_key": "x"}
        if m["model_name"] in QWEN4:
            lp["api_base"] = {"mac-casa": mac, "dgx3": dgx3}[m["model_info"]["backend"]]
        else:
            lp["mock_response"] = "otro"
        model_list.append({"model_name": m["model_name"], "model_info": dict(m["model_info"]), "litellm_params": lp})
    assert {m["model_name"] for m in model_list} == set(GRUPOS), [m["model_name"] for m in model_list]
    return Router(model_list=model_list, fallbacks=rs["fallbacks"], num_retries=rs.get("num_retries", 0),
                  model_group_retry_policy=rs.get("model_group_retry_policy"),
                  allowed_fails=rs["allowed_fails"], cooldown_time=rs["cooldown_time"])


async def _pide(router, politica, alias, **cliente):
    datos = {"model": alias, "messages": [{"role": "user", "content": "hola"}], **cliente}
    politica(datos, alias, alias)
    try:
        r = await router.acompletion(**datos)
        return r.choices[0].message.content
    except Exception as exc:  # noqa: BLE001 - el criterio 3 espera un error visible
        return f"ERROR {type(exc).__name__}"


async def main():
    politica, prefix_cache_off = _hook()
    destinos = Destinos(prefix_cache_off)
    litellm.callbacks = [destinos]
    mac, dgx3 = await Motor("mac").arranca(), await Motor("dgx3").arranca()

    for url_dgx3 in (dgx3.url, CAIDO):
        router = _router(mac.url, url_dgx3)
        for alias in QWEN4:
            for _ in range(5):
                assert await _pide(router, politica, alias) == "mac", alias
            assert "cache_prompt" not in mac.cuerpos[-1], mac.cuerpos[-1]  # el Mac conserva su cache de prefijos
            assert ("abliterated" in mac.cuerpos[-1]["model"]) is alias.endswith("-uncensored"), mac.cuerpos[-1]
    assert not dgx3.cuerpos
    print("criterio 1: con el Mac en pie contesta el Mac a los dos nombres")

    router = _router(CAIDO, dgx3.url)
    for alias, sello in SELLOS.items():
        for _ in range(5):  # el fallo del Mac no lo aparta ni aparta a dgx3
            assert await _pide(router, politica, alias) == "dgx3", alias
        assert (dgx3.cuerpos[-1]["cache_salt"], dgx3.cuerpos[-1]["cache_prompt"]) == (sello, False), dgx3.cuerpos[-1]
        # Un `extra_body` de la peticion (el hook siempre pone uno) sustituye al del destino: `cache_prompt` vuelve.
        propio = {"extra_body": {"cache_salt": sello, "chat_template_kwargs": {"enable_thinking": False}}}
        assert await _pide(router, politica, alias, **propio) == "dgx3", alias
        assert dgx3.cuerpos[-1]["cache_prompt"] is False, dgx3.cuerpos[-1]
        assert dgx3.cuerpos[-1]["chat_template_kwargs"] == {"enable_thinking": False}, dgx3.cuerpos[-1]
    destinos.vistos.clear()
    texto = await _pide(router, politica, "qwen4-35b")
    assert texto.startswith("ERROR"), ("qwen4-35b", texto)
    assert set(destinos.vistos) == {"qwen4-35b"}, destinos.vistos
    print("criterio 2: con el Mac caido contesta dgx3 a -uncensored con su sello; qwen4-35b falla visible")

    router = _router(CAIDO, CAIDO)
    for alias, cliente in (("qwen4-35b", {}), ("qwen4-35b-uncensored", {}),
                           ("qwen4-35b-uncensored", {"fallbacks": ["alibaba-q38-flash"], "disable_fallbacks": False})):
        destinos.vistos.clear()
        texto = await _pide(router, politica, alias, **cliente)
        assert texto.startswith("ERROR"), (alias, texto)
        assert set(destinos.vistos) == {alias}, destinos.vistos
        print(f"criterio 3: {alias} {cliente} falla visible sin salto a otro modelo ({texto})")

    for cuerpo in mac.cuerpos + dgx3.cuerpos:
        assert not {k for k in cuerpo if "fallback" in k or k == "order"}, cuerpo
    print("criterio 4: el motor no recibe las listas del Router")
    print("qwen4_fallback_chain: OK")


asyncio.run(main())
