"""INFRA-1990: el proxy REAL de la imagen pineada, con el hook del manifiesto, contra un OpenAI falso.

Sin coste: el proveedor es un websocket local. Comprueba las rutas reales de Realtime con la lista
vacia y con una key autorizada, el coste por modalidad y que un error del proveedor se ve.
"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import websockets
import yaml

REPO = Path(os.environ.get("REPO", "."))
MODEL = "gpt-realtime-2.1"
DENIED = "may not request the Realtime API"
PROXY, UPSTREAM = 4111, 4112
USAGE = {
    "total_tokens": 3000, "input_tokens": 2000, "output_tokens": 1000,
    "input_token_details": {
        "text_tokens": 500, "audio_tokens": 1500, "image_tokens": 0, "cached_tokens": 600,
        "cached_tokens_details": {"text_tokens": 200, "audio_tokens": 400, "image_tokens": 0},
    },
    "output_token_details": {"text_tokens": 300, "audio_tokens": 700},
}
# Tarifa publicada (USD/M): texto 4 / cache 0,40 / salida 24; audio 32 / cache 0,40 / salida 64.
COST = (300 * 4 + 1100 * 32 + 600 * 0.4 + 300 * 24 + 700 * 64) / 1_000_000

AUTH = """
from litellm.proxy._types import UserAPIKeyAuth

async def user_api_key_auth(request, api_key):
    alias = api_key.removeprefix("Bearer ").removeprefix("sk-")
    return UserAPIKeyAuth(api_key=api_key, key_alias=alias, models=[])
"""

upstream_paths: list[str] = []


def manifest_data():
    return next(
        d for d in yaml.safe_load_all((REPO / "k8s/manifest.yaml").read_text())
        if d and d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "litellm-config"
    )["data"]


def entry():
    config = yaml.safe_load(manifest_data()["config.yaml"])
    return next(m for m in config["model_list"] if m["model_name"] == MODEL)


async def upstream(ws):
    upstream_paths.append(ws.request.path)
    await ws.send(json.dumps({"type": "session.created", "event_id": "e1", "session": {"model": MODEL}}))
    async for raw in ws:
        if json.loads(raw).get("type") == "response.create":
            await ws.send(json.dumps({"type": "error", "event_id": "e2", "error": {
                "type": "server_error", "code": "boom", "message": "fake provider failure"}}))


def launch_proxy(workdir: Path, model: dict, port: int, extra_env: dict):
    """Arranca el proxy de la imagen con el hook del manifiesto y un solo modelo; lo comparte live_call_gate.py."""
    for name, content in manifest_data().items():
        if name.endswith(".py"):
            (workdir / name).write_text(content)
    (workdir / "test_auth.py").write_text(AUTH)
    (workdir / "config.yaml").write_text(yaml.safe_dump({
        "model_list": [model],
        "litellm_settings": {"callbacks": ["litellm_strip_params.proxy_handler_instance"]},
        "general_settings": {"master_key": "sk-test-master", "custom_auth": "test_auth.user_api_key_auth"},
    }))
    env = dict(os.environ, **extra_env, LITELLM_LOCAL_MODEL_COST_MAP="True",
               PYTHONPATH=os.pathsep.join([str(workdir), os.environ.get("PYTHONPATH", "")]))
    command = os.environ.get("LITELLM_COMMAND", "litellm").split()
    proc = subprocess.Popen([*command, "--config", "config.yaml", "--port", str(port)], cwd=workdir, env=env)
    for _ in range(120):
        assert proc.poll() is None, "el proxy no arranca"
        try:
            if httpx.get(f"http://127.0.0.1:{port}/health/liveliness", timeout=2).status_code == 200:
                return proc
        except httpx.HTTPError:
            pass
        time.sleep(1)
    proc.kill()
    raise AssertionError("el proxy no contesta")


def start_proxy(workdir: Path, allowed: str):
    model = entry()
    model["litellm_params"]["api_base"] = f"http://127.0.0.1:{UPSTREAM}"
    return launch_proxy(workdir, model, PROXY, {
        "OPENAI_REALTIME_API_KEY": "sk-fake", "LITELLM_REALTIME_ALLOWED_KEYS": allowed,
        "LITELLM_CHATGPT_ALLOWED_KEYS": "hermes"})


async def session(key):
    """Abre /v1/realtime y devuelve lo que ve el cliente hasta el primer error o el cierre."""
    seen = []
    try:
        async with websockets.connect(
            f"ws://127.0.0.1:{PROXY}/v1/realtime?model={MODEL}",
            additional_headers={"Authorization": f"Bearer sk-{key}"},
        ) as ws:
            while True:
                event = json.loads(await asyncio.wait_for(ws.recv(), 20))
                seen.append(event)
                if event["type"] == "error":
                    break
                if event["type"] == "session.created":
                    await ws.send(json.dumps({"type": "response.create"}))
    except (websockets.WebSocketException, OSError) as exc:
        seen.append({"type": "closed", "detail": str(exc)})
    return json.dumps(seen)


def http_routes(key):
    base = f"http://127.0.0.1:{PROXY}"
    headers = {"Authorization": f"Bearer sk-{key}"}
    yield httpx.post(f"{base}/v1/realtime/client_secrets", headers=headers, timeout=30,
                     json={"session": {"type": "realtime", "model": MODEL}})
    yield httpx.post(f"{base}/v1/realtime/calls", headers=headers, timeout=30,
                     files={"sdp": (None, "v=0\r\n"),
                            "session": (None, json.dumps({"type": "realtime", "model": MODEL}))})
    yield httpx.post(f"{base}/v1/chat/completions", headers=headers, timeout=30,
                     json={"model": MODEL, "messages": [{"role": "user", "content": "x"}]})


async def scenario(allowed: str):
    with tempfile.TemporaryDirectory() as tmp:
        proc = start_proxy(Path(tmp), allowed)
        try:
            upstream_paths.clear()
            denied = ["hermes", "dani-realtime"] if not allowed else ["hermes"]
            for key in denied:
                seen = await session(key)
                assert DENIED in seen, (key, seen)
            for key in {"hermes", "dani-realtime"}:
                for response in await asyncio.to_thread(lambda: list(http_routes(key))):
                    assert response.status_code >= 400, (key, response.url, response.text)
                    assert DENIED in response.text, (key, response.url, response.status_code, response.text)
            assert not upstream_paths, upstream_paths
            if allowed:
                seen = await session(allowed)
                assert "session.created" in seen and "fake provider failure" in seen, seen
                assert len(upstream_paths) == 1 and f"model={MODEL}" in upstream_paths[0], upstream_paths
        finally:
            proc.terminate()
            proc.wait(30)


def check_cost():
    import litellm
    from litellm.cost.realtime.calculator import (
        RealtimeAPITokenUsageProcessor, handle_realtime_stream_cost_calculation)

    litellm.register_model({f"openai/{MODEL}": {**entry()["model_info"], "litellm_provider": "openai"}})
    results = [{"type": "response.done", "response": {"id": "r1", "usage": USAGE}}]
    usage = RealtimeAPITokenUsageProcessor.collect_and_combine_usage_from_realtime_stream_results(results)
    cost = handle_realtime_stream_cost_calculation(results, usage, "openai", MODEL)
    assert abs(cost - COST) < 1e-9, (cost, COST)


async def main():
    check_cost()
    async with websockets.serve(upstream, "127.0.0.1", UPSTREAM):
        await scenario("")
        await scenario("dani-realtime")
    print("realtime_gate OK")


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
