"""INFRA-2360: claude-* sin cuenta con hueco cae al residente local, nunca a un proveedor de pago.

Proxy ASGI real de la imagen pineada con el hook del manifiesto y un Router real:
  - C3: `claude-sonnet-5-6` sin deployments disponibles (el filtro devuelve [])
    responde 200 con el modelo local `local-flash` (alias -> deepseek-v41-flash);
    no se llama a Alibaba ni a ningun otro modelo.
  - C4: con la cuenta Claude disponible, `claude-sonnet-5-6` responde desde Claude
    y no se intenta el salto local.
Uso: tests/integration/run_alibaba_account_affinity.sh (necesita docker y la imagen).
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

import httpx
import litellm
import yaml
from litellm.proxy import proxy_server
from litellm.proxy.common_utils.callback_lifecycle import setup_proxy_callbacks

CLAUDE = "claude-sonnet-5-6"
LOCAL = "deepseek-v41-flash"
ALI = "alibaba-ds41f1214"


async def main(path):
    url = os.environ.get("SESSION_ROUTER_REDIS_URL", "")
    if not url.startswith(("redis://affinity-it-", "redis://127.0.0.1:")):
        raise RuntimeError("Se necesita la Valkey aislada del harness")
    manifest = Path(os.environ.get("REPO", ".")) / "k8s/manifest.yaml"
    docs = [d for d in yaml.safe_load_all(manifest.read_text()) if d]
    cm = next(d["data"] for d in docs if d["metadata"]["name"] == "litellm-config")
    cfg = yaml.safe_load(cm["config.yaml"])
    for name, content in cm.items():
        if name.endswith(".py"):
            (path / name).write_text(content)
    sys.path.insert(0, str(path))
    import litellm_strip_params as hook
    import orca_limits as limites
    import session_router as sr

    cfg_router = sr._sanitize({"sticky": True, "instant_reject": True, "local_slots": 16})
    estado = {"effective_mode": "llm-ds", "desired_mode": "llm-ds", "phase": "ready", "components": {
        nodo: [{"name": f"ds41f-rank{i}", "ready": True, "desired_replicas": 1, "ready_replicas": 1}]
        for i, nodo in enumerate(("dgx2", "dgx1", "dgx3"))}}

    async def config():
        return cfg_router

    async def perfil():
        return estado

    async def sticky(sid):
        return "local"

    async def sin_dial(*args):
        return None, None

    sin_cuota = {"claude": True}

    async def filtrar(model, healthy_deployments, **kwargs):
        if model.startswith("claude-") and sin_cuota["claude"]:
            return []
        return healthy_deployments

    enviados = []

    cb = hook.proxy_handler_instance
    previo = cb.async_pre_call_deployment_hook

    async def registrar(kwargs, call_type):
        enviados.append((kwargs.get("model"), (kwargs.get("metadata") or {}).get("model_group")))
        return await previo(kwargs, call_type)

    # Aislamiento del harness: sin dashboard, arbitro ni proveedores; solo la Valkey aislada.
    hook._compute_mode_state = perfil
    hook._refusal_lambda_for_async = sin_dial
    sr._config = config
    sr._sticky_get = sticky
    sr._claude_plan_allowed = lambda _cfg, _data: True
    sr._ensure_vllm_poller = sr._ensure_sessions_poller = lambda: None
    sr._ensure_sidecar_poller = lambda: None
    sr.use_valve_profile(estado)
    cb.async_filter_deployments = filtrar
    cb.async_pre_call_deployment_hook = registrar
    litellm.callbacks = [cb]
    await setup_proxy_callbacks(proxy_server.app, [cb])
    limites.ESPERA_MAX_S = 5

    def _mock(group, model, content, model_id):
        return {"model_name": group, "model_info": {"id": model_id},
                "litellm_params": {"model": "openai/" + model, "api_key": "test",
                                   "api_base": "http://127.0.0.1:1/v1",
                                   "mock_response": content}}

    models = [
        _mock(CLAUDE, "claude-sonnet-5-6", "claude", "claude-acct-info"),
        _mock(LOCAL, "deepseek-v4.1-flash", "local", "deepseek-v41-flash-tp3"),
        _mock(ALI, "alibaba-ds41f1214", "alibaba", "alibaba-ds41f1214"),
    ]
    rs = cfg["router_settings"]
    proxy_server.llm_router = litellm.Router(
        model_list=models,
        fallbacks=rs["fallbacks"],
        model_group_alias=rs["model_group_alias"],
        num_retries=0,
        allowed_fails=rs["allowed_fails"],
        cooldown_time=rs["cooldown_time"],
        routing_strategy=rs.get("routing_strategy", "simple-shuffle"),
    )
    proxy_server.llm_model_list = models
    transport = httpx.ASGITransport(app=proxy_server.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for ruta, body in (
            ("chat/completions", {"model": CLAUDE, "max_tokens": 10,
                                  "messages": [{"role": "user", "content": "hola"}]}),
            ("messages", {"model": CLAUDE, "max_tokens": 10,
                          "messages": [{"role": "user", "content": "hola"}]}),
        ):
            # C3: sin cuenta Claude disponible -> 200 con el residente local, sin Alibaba.
            sin_cuota["claude"] = True
            enviados.clear()
            r = await client.post("/v1/" + ruta, json=body)
            assert r.status_code == 200, (ruta, r.status_code, r.text[:300])
            assert "local" in r.text, (ruta, r.text[:300])
            assert enviados and all((m or "").endswith("deepseek-v4.1-flash") for m, _ in enviados), (ruta, enviados)
            assert not any("alibaba" in str(m) for m, _ in enviados), (ruta, enviados)
            print(f"C3 {ruta}: 200 local ({enviados})")

            # C4: con cuenta disponible -> responde Claude y no se intenta el salto local.
            sin_cuota["claude"] = False
            enviados.clear()
            r = await client.post("/v1/" + ruta, json=body)
            assert r.status_code == 200, (ruta, r.status_code, r.text[:300])
            assert "claude" in r.text and "local" not in r.text, (ruta, r.text[:300])
            assert enviados and all((m or "").endswith("claude-sonnet-5-6") for m, _ in enviados), (ruta, enviados)
            print(f"C4 {ruta}: 200 Claude sin usar el respaldo ({enviados})")
    print("claude_local_fallback: OK")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(main(Path(tmp)))
