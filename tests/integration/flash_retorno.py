"""INFRA-2386: un POST, selector real sin destinos, una sola inferencia simulada.
INFRA-2432: si la espera de admision vence, /v1/responses responde 429
local_flash_sin_plaza con Retry-After: 15."""
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

import httpx
import litellm
import yaml
from litellm.proxy import proxy_server
from litellm.proxy.common_utils.callback_lifecycle import setup_proxy_callbacks

LOCAL = "deepseek-v41-flash"
ALI = "alibaba-ds41f1214"
CLAUDE = "claude-sonnet-5-6"


async def main(path):
    url = os.environ.get("SESSION_ROUTER_REDIS_URL", "")
    if not url.startswith(("redis://affinity-it-", "redis://127.0.0.1:")):
        raise RuntimeError("Se necesita la Valkey aislada del harness")
    manifest = Path(os.environ.get("REPO", ".")) / "k8s/manifest.yaml"
    cm = next(d["data"] for d in yaml.safe_load_all(manifest.read_text())
              if d and d["metadata"]["name"] == "litellm-config")
    for name, content in cm.items():
        if name.endswith(".py"):
            (path / name).write_text(content)
    sys.path.insert(0, str(path))
    import litellm_strip_params as hook
    import orca_limits as limites
    import session_router as sr

    cfg = sr._sanitize({"sticky": True, "instant_reject": True, "local_slots": 16})
    estado = {"effective_mode": "llm-ds", "desired_mode": "llm-ds", "phase": "ready", "components": {
        nodo: [{"name": f"ds41f-rank{i}", "ready": True, "desired_replicas": 1, "ready_replicas": 1}]
        for i, nodo in enumerate(("dgx2", "dgx1", "dgx3"))}}

    async def config():
        return cfg

    async def perfil():
        return estado

    async def sticky(sid):
        return "alibaba"

    async def sin_dial(*args):
        return None, None

    candidatos, enviados = [], []

    async def filtrar(model, healthy_deployments, **kwargs):
        if model in (ALI, CLAUDE):
            candidatos.append(model)
            sr._note_vllm_sample(0, 15)  # la plaza aparece durante la selección del respaldo
            return []
        return healthy_deployments

    cb = hook.proxy_handler_instance
    previo = cb.async_pre_call_deployment_hook

    async def registrar(kwargs, call_type):
        enviados.append(kwargs["model"])
        return await previo(kwargs, call_type)

    # Sin dashboard, árbitro ni proveedores: solo el Valkey del harness.
    hook._compute_mode_state = perfil
    hook._refusal_lambda_for_async = sin_dial
    sr._config = config
    sr._sticky_get = sticky
    sr._claude_plan_allowed = lambda config, data: True
    sr._ensure_vllm_poller = sr._ensure_sessions_poller = sr._ensure_sidecar_poller = lambda: None
    sr.use_valve_profile(estado)
    cb.async_filter_deployments = filtrar
    cb.async_pre_call_deployment_hook = registrar
    limites.ESPERA_MAX_S = 5
    litellm.callbacks = [cb]
    await setup_proxy_callbacks(proxy_server.app, [cb])
    models = [{"model_name": model, "litellm_params": {"model": "openai/" + model, "api_key": "test",
               "api_base": "http://127.0.0.1:1/v1", "mock_response": "ok-" + model}}
              for model in (ALI, CLAUDE, LOCAL, "local-flash")]
    proxy_server.llm_router = litellm.Router(model_list=models, num_retries=0)
    proxy_server.llm_model_list = models
    transport = httpx.ASGITransport(app=proxy_server.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for ruta, respaldo, stream in (("chat/completions", ALI, False), ("messages", CLAUDE, False),
                                       ("responses", ALI, False), ("chat/completions", ALI, True)):
            candidatos.clear()
            enviados.clear()
            cfg["local_flash_modelo"] = respaldo
            sr._note_vllm_sample(0, 16)
            sr._vllm_up[sr.VLLM_METRICS_URLS[0]] = time.monotonic()
            datos = ({"input": "hola"} if ruta == "responses" else
                     {"messages": [{"role": "user", "content": "hola"}], "max_tokens": 10})
            headers = {"user-agent": "claude-cli/1.0", "x-codex-window-id": "test-" + ruta}
            r = await client.post("/v1/" + ruta, headers=headers, json={"model": "local-flash", "stream": stream, **datos})
            if stream:
                assert "[DONE]" in r.text and "event-stream" in r.headers["content-type"]
            assert r.status_code == 200 and candidatos == [respaldo], (ruta, r.status_code, candidatos, r.text[:200])
            assert len(enviados) == 1 and enviados[0].endswith(LOCAL), (ruta, enviados)
            assert not limites._vivas and not sr.esperas_flash, ruta
            print(f"ok {ruta}: {respaldo} sin destinos, un solo envio a {LOCAL}")
        # INFRA-2432: timeout de admision -> 429 final por la ruta de Codex con Retry-After.
        adquirir_original = limites.adquirir_flash

        async def timeout_flash(*args, **kwargs):
            raise TimeoutError

        limites.adquirir_flash = timeout_flash
        try:
            for stream in (False, True):
                cfg["local_flash_modelo"] = ALI
                sr._note_vllm_sample(0, 16)
                sr._vllm_up[sr.VLLM_METRICS_URLS[0]] = time.monotonic()
                headers = {"user-agent": "codex_cli_rs/0.177.0", "x-codex-window-id": f"infra-2432-{stream}"}
                r = await client.post("/v1/responses", headers=headers,
                                      json={"model": "local-flash", "input": "hola", "stream": stream})
                assert r.status_code == 429, (stream, r.status_code, r.text[:200])
                assert "local_flash_sin_plaza" in r.text, (stream, r.text[:200])
                assert r.headers.get("retry-after") == "15", (stream, dict(r.headers))
                print(f"ok responses stream={stream}: 429 local_flash_sin_plaza, Retry-After: 15")
        finally:
            limites.adquirir_flash = adquirir_original


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(main(Path(tmp)))
