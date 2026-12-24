"""INFRA-1991: con el Router REAL de la imagen pineada, el Mac dormido falla pronto y el turno largo sobrevive.

La entrada sale del manifiesto y el corte lo pone `_bound_connect_timeout` del hook, extraido tal cual.
  1. Destino que no contesta al SYN (cola de escucha llena, como un Mac dormido): chat, responses y
     messages, con y sin stream, fallan cerca de `connect_timeout_seconds`: ni a los 600 s ni al instante
     (un fallo instantaneo es la peticion rota antes de conectar, y romperia tambien con el Mac despierto).
  2. Destino que conecta y tarda mas que ese limite en contestar: la peticion termina bien.
Uso: tests/integration/run_alibaba_account_affinity.sh (necesita docker y la imagen).
"""
import ast
import asyncio
import json
import os
import pathlib
import socket
import time

import httpx
import litellm
import yaml
from litellm import Router
from litellm.integrations.custom_logger import CustomLogger

MANIFEST = pathlib.Path(os.environ.get("REPO", ".")) / "k8s" / "manifest.yaml"
ALIAS = "glimmer-1.5MBPRO"
MARGEN_S = 4


def _configmap():
    for doc in yaml.safe_load_all(MANIFEST.read_text()):
        if doc and doc.get("kind") == "ConfigMap" and doc["metadata"]["name"] == "litellm-config":
            return doc["data"]
    raise SystemExit("no encuentro el ConfigMap litellm-config")


def _corte_del_hook():
    tree = ast.parse(_configmap()["litellm_strip_params.py"])
    nodos = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_bound_connect_timeout"]
    assert nodos, "el hook ya no define _bound_connect_timeout"
    ns = {"httpx": httpx}
    exec(compile(ast.Module(body=nodos, type_ignores=[]), "<hook>", "exec"), ns)  # noqa: S102
    return ns["_bound_connect_timeout"]


def _router(api_base):
    config = yaml.safe_load(_configmap()["config.yaml"])
    (m,) = [m for m in config["model_list"] if m["model_name"] == ALIAS]
    params = {**m["litellm_params"], "api_base": api_base}
    return Router(model_list=[{"model_name": ALIAS, "litellm_params": params, "model_info": dict(m["model_info"])}],
                  num_retries=config["router_settings"].get("num_retries", 0))


def _peticiones(router):
    mensajes = [{"role": "user", "content": "hola"}]
    for stream in (False, True):
        yield f"chat stream={stream}", router.acompletion(model=ALIAS, messages=mensajes, stream=stream)
        yield f"responses stream={stream}", router.aresponses(model=ALIAS, input="hola", stream=stream)
        yield f"messages stream={stream}", router.aanthropic_messages(
            model=ALIAS, messages=mensajes, max_tokens=16, stream=stream)


async def _lento(reader, writer):
    header = await reader.readuntil(b"\r\n\r\n")
    length = int([h for h in header.decode().splitlines()
                  if h.lower().startswith("content-length:")][0].split(":")[1])
    await reader.readexactly(length)
    await asyncio.sleep(8)  # mas que el corte de conexion
    cuerpo = json.dumps({
        "id": "chatcmpl-mac", "object": "chat.completion", "created": 0, "model": "m",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }).encode()
    writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n"
                 + f"content-length: {len(cuerpo)}\r\n\r\n".encode() + cuerpo)
    await writer.drain()
    writer.close()


async def main():
    corte = _corte_del_hook()

    class Corte(CustomLogger):
        async def async_pre_call_deployment_hook(self, kwargs, call_type):
            return kwargs if corte(kwargs) else None

    litellm.callbacks = [Corte()]
    limite = 5 + MARGEN_S

    # Cola de escucha llena: Linux descarta los SYN siguientes, el cliente ve un host mudo.
    mudo = socket.socket()
    mudo.bind(("127.0.0.1", 0))
    mudo.listen(0)
    puerto = mudo.getsockname()[1]
    relleno = []
    for _ in range(4):
        s = socket.socket()
        s.setblocking(False)
        s.connect_ex(("127.0.0.1", puerto))
        relleno.append(s)
    await asyncio.sleep(0.5)

    fallos = []
    for nombre, peticion in _peticiones(_router(f"http://127.0.0.1:{puerto}/v1")):
        t0 = time.monotonic()
        try:
            await asyncio.wait_for(peticion, limite)
            fallos.append(f"{nombre}: contesto sin upstream")
        except asyncio.TimeoutError:
            fallos.append(f"{nombre}: sigue esperando a los {limite} s")
        except Exception as exc:  # noqa: BLE001 - se espera un error visible
            tardo = time.monotonic() - t0
            print(f"{nombre}: {type(exc).__name__} en {tardo:.1f} s")
            if tardo < 4:
                fallos.append(f"{nombre}: fallo sin intentar conectar: {exc!r}"[:600])
    assert not fallos, fallos

    server = await asyncio.start_server(_lento, "127.0.0.1", 0)
    router = _router(f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1")
    t0 = time.monotonic()
    r = await router.acompletion(model=ALIAS, messages=[{"role": "user", "content": "hola"}])
    assert r.choices[0].message.content == "ok"
    print(f"turno lento: ok en {time.monotonic() - t0:.1f} s")
    server.close()


asyncio.run(main())
