"""INFRA-2005: el proxy REAL de la imagen pineada, con el hook del manifiesto, contra un ChatGPT falso.

Una llamada GPT-Live pasa dos veces por el hook: la del cliente (`arealtime_calls`) y la del observador
con el que el proxy la mide (`_arealtime`). La key `infra-2001-live` tiene que pasar las dos, y ninguna
otra puerta. Sin red ni coste: el proveedor es local.
"""
import asyncio
import base64
import json
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx
import uvicorn
import websockets
import yaml
from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect
from realtime_gate import launch_proxy, manifest_data

MODEL = "gpt-live-1-codex"
KEY = "infra-2001-live"
DENIED = "may not request the ChatGPT account aliases"
PROXY, UPSTREAM = 4113, 4114

upstream_seen: list[str] = []
fake = FastAPI()


@fake.post("/{path:path}")
async def create(path: str, request: Request):
    upstream_seen.append(f"POST /{path}")
    if path.endswith("hangup"):
        return Response(status_code=200)
    return Response("v=0\r\n", status_code=201, media_type="application/sdp",
                    headers={"Location": "/v1/realtime/calls/rtc_fake"})


@fake.websocket("/{path:path}")
async def sideband(websocket: WebSocket, path: str):
    upstream_seen.append(f"WS /{path}")
    await websocket.accept()
    await websocket.send_text(json.dumps({"type": "session.created", "session": {}}))  # el observador lo espera
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass


def fake_token():
    def part(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    claims = {"exp": int(time.time()) + 3600, "https://api.openai.com/auth": {"chatgpt_account_id": "acct-fake"}}
    return f"{part({'alg': 'none'})}.{part(claims)}.sig"


def start_proxy(workdir: Path):
    token = fake_token()
    (workdir / "auth.json").write_text(json.dumps({
        "access_token": token, "id_token": token, "refresh_token": "fake",
        "account_id": "acct-fake", "expires_at": int(time.time()) + 3600}))
    config = yaml.safe_load(manifest_data()["config.yaml"])
    model = next(m for m in config["model_list"] if m["model_name"] == MODEL)
    model["litellm_params"]["api_base"] = f"http://127.0.0.1:{UPSTREAM}"
    return launch_proxy(workdir, model, PROXY, {
        "CHATGPT_TOKEN_DIR": str(workdir), "CHATGPT_AUTH_FILE": "auth.json",
        "LITELLM_CHATGPT_ALLOWED_KEYS": "hermes"})


def call(key, model=MODEL):
    return httpx.post(f"http://127.0.0.1:{PROXY}/v1/realtime/calls", timeout=60,
                      headers={"Authorization": f"Bearer sk-{key}"},
                      files={"sdp": (None, "v=0\r\n"), "session": (None, json.dumps({"model": model}))})


def chat(key):
    return httpx.post(f"http://127.0.0.1:{PROXY}/v1/chat/completions", timeout=60,
                      headers={"Authorization": f"Bearer sk-{key}"},
                      json={"model": MODEL, "messages": [{"role": "user", "content": "x"}]})


async def client_socket(key):
    """Lo que ve un cliente que abre el mismo el websocket /v1/realtime."""
    seen = []
    try:
        async with websockets.connect(
            f"ws://127.0.0.1:{PROXY}/v1/realtime?model={MODEL}",
            additional_headers={"Authorization": f"Bearer sk-{key}"},
        ) as ws:
            while not seen or "error" not in seen[-1]:
                seen.append(await asyncio.wait_for(ws.recv(), 20))
    except (websockets.WebSocketException, OSError, TimeoutError) as exc:
        seen.append(str(exc))
    return "".join(map(str, seen))


async def main():
    server = uvicorn.Server(uvicorn.Config(fake, host="127.0.0.1", port=UPSTREAM, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    with tempfile.TemporaryDirectory() as tmp:
        proc = start_proxy(Path(tmp))
        try:
            for response in (call("infra-2001-voz"), call("orca-atlantic-2"), chat(KEY)):
                assert response.status_code == 403 and DENIED in response.text, (response.status_code, response.text)
            seen = await client_socket(KEY)
            assert DENIED in seen, seen
            assert not upstream_seen, upstream_seen

            response = await asyncio.to_thread(call, KEY)
            assert response.status_code == 201, (response.status_code, response.text, upstream_seen)
            assert any(line.startswith("WS ") for line in upstream_seen), upstream_seen
        finally:
            proc.terminate()
            try:
                proc.wait(30)
            except subprocess.TimeoutExpired:
                proc.kill()
            server.should_exit = True
    print("live_call_gate OK")


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
