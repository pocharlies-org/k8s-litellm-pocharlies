"""gate-imagen: Claude CLI y Codex reales contra el candidato y contra produccion.

POR QUE EXISTE (INFRA-1783). El 14-12 el #446 cambio la imagen de todos los pods con la CI
en verde y rompio Claude CLI sobre qwen38: la 1.115 traducia `output_config.effort` a
`reasoning_effort=high` y vLLM respondia 400. Ningun job probaba lo que mandan los clientes
de verdad. Esta puerta lanza los dos CLI reales, en un HOME aislado (sin hooks, MCP ni
ajustes del usuario), contra los dos LiteLLM y compara: lo que pasa en produccion y falla en
el candidato es una regresion y la puerta sale en rojo.

    python3 gate/run_gate.py --candidate http://litellm-canary.litellm.svc:4000 \
        --baseline http://litellm.litellm.svc:4000 --report gate-report.md

La clave va por la variable GATE_IMAGEN_KEY (nunca por argv).
"""
import argparse
import concurrent.futures
import dataclasses
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time

HERE = pathlib.Path(__file__).resolve().parent
TOKEN = "GATE-7F3K-OK"   # lo devuelve mcp_stub.gate_lookup
FILE_TOKEN = "GATE-FICHERO-31"
PONG = "PONG-GATE"

# Modelos por cliente: el residente, Alibaba, una cuenta Claude y una ChatGPT por suscripcion.
# Codex no usa claude-* (Dani 14-12): produccion no lo sirve por /v1/responses y no hace falta.
CLAUDE_MODELS = ("qwen38-flash-next", "alibaba-q38-flash", "claude-haiku-5-5", "gpt-6.2-sol")
CODEX_MODELS = ("qwen38-flash-next", "alibaba-q38-flash", "gpt-6.2-sol")
EFFORTS = ("low", "medium", "high", "xhigh")
# Turno de Claude CLI con 300 herramientas diferidas: ~45k tokens si se difieren y 120k+ si el
# proxy las mete en el prompt (14-12). El tope separa los dos casos con margen.
MAX_TURN_TOKENS = 70_000
CACHE_MIN = 0.8
TIMEOUT_S = int(os.environ.get("GATE_CASE_TIMEOUT_S", "300"))
# Falta de cupo del upstream (cuentas ChatGPT en cooldown, Alibaba saturado): no dice nada de la
# imagen. Se reintenta una vez y, si sigue, el caso queda indeterminado, nunca como regresion
# (medido el 14-12: gpt-6.2-sol alternaba 429 «No deployments available» y «at capacity» en los
# dos lados).
CAPACITY_MARKERS = ("No deployments available", "at capacity", "rate_limit", "Rate limit", "overloaded",
                    "(429)", "429 ", "timeout ")


@dataclasses.dataclass(frozen=True)
class Case:
    client: str          # claude | codex
    model: str
    name: str
    prompt: str
    expect: str
    effort: str = ""
    mcp: bool = False
    max_turn_tokens: int = 0


@dataclasses.dataclass
class Result:
    case: Case
    target: str
    ok: bool
    detail: str
    seconds: float
    turn_tokens: int = 0

    @property
    def capacity(self):
        return not self.ok and any(m in self.detail for m in CAPACITY_MARKERS)


def cases():
    out = []
    for model in CLAUDE_MODELS:
        out.append(Case("claude", model, "basico", f"Responde solo con: {PONG}", PONG))
        out.append(Case("claude", model, "fichero", "Lee el fichero dato.txt y responde solo con su contenido.",
                        FILE_TOKEN))
        out.append(Case("claude", model, "tool_search",
                        "Usa ToolSearch para cargar mcp__gate__gate_lookup, llamala y responde solo con lo que devuelva.",
                        TOKEN, mcp=True, max_turn_tokens=MAX_TURN_TOKENS))
        out += [Case("claude", model, f"esfuerzo_{e}", f"Responde solo con: {PONG}", PONG, effort=e) for e in EFFORTS]
    for model in CODEX_MODELS:
        out.append(Case("codex", model, "basico", f"Responde solo con: {PONG}", PONG))
        # Sin caso de fichero: Codex lee con la shell y su sandbox (bwrap) no arranca en los pods de
        # los runners; la ida y vuelta de herramienta la prueba el MCP.
        if model.startswith("gpt-"):
            # Lo que trajo la 1.115 (#446): la sesion de Codex conserva su session_id hacia
            # ChatGPT y el segundo turno sale de la cache. Turno + `exec resume`; el reanudado
            # tiene que leer de cache al menos CACHE_MIN de lo que mando el primero.
            out.append(Case("codex", model, "cache", f"Responde solo con: {PONG}", PONG))
        out.append(Case("codex", model, "mcp", "Llama a la herramienta gate_lookup y responde solo con lo que devuelva.",
                        TOKEN, mcp=True))
        out += [Case("codex", model, f"esfuerzo_{e}", f"Responde solo con: {PONG}", PONG, effort=e)
                for e in ("low", "medium", "high")]
    return out


def _workdir(tmp):
    work = tmp / "work"
    work.mkdir()
    (work / "dato.txt").write_text(FILE_TOKEN + "\n")
    return work


def _clean_env(extra):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("ANTHROPIC_", "CLAUDE_", "CODEX_", "OPENAI_")) and k != "ENABLE_TOOL_SEARCH"}
    env.update(extra)
    return env


def _turn_tokens(config_dir):
    """El turno mas caro del transcript (input + cache): stream-json no trae el uso por turno."""
    worst = 0
    for path in pathlib.Path(config_dir, "projects").rglob("*.jsonl"):
        for line in path.read_text().splitlines():
            msg = json.loads(line).get("message")
            usage = msg.get("usage") if isinstance(msg, dict) else None
            if usage:
                worst = max(worst, sum(usage.get(k) or 0 for k in
                                       ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")))
    return worst


def run_claude(case, base_url, key, tmp):
    work = _workdir(tmp)
    config_dir = tmp / "claude"
    config_dir.mkdir()
    env = _clean_env({
        "CLAUDE_CONFIG_DIR": str(config_dir), "ANTHROPIC_BASE_URL": base_url, "ANTHROPIC_AUTH_TOKEN": key,
        "CLAUDE_CODE_NO_MODEL_FALLBACK": "1", "ENABLE_TOOL_SEARCH": "true", "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "CLAUDE_CODE_SUBAGENT_MODEL": case.model,
        **{f"ANTHROPIC_DEFAULT_{tier}_MODEL": case.model for tier in ("OPUS", "SONNET", "HAIKU", "FABLE")},
    })
    cmd = [os.environ.get("GATE_CLAUDE_BIN", "claude"), "-p", case.prompt, "--model", case.model,
           "--output-format", "stream-json", "--verbose", "--max-turns", "6", "--setting-sources", "local",
           "--strict-mcp-config", "--allowedTools", "Read,ToolSearch,mcp__gate__gate_lookup"]
    if case.effort:
        cmd += ["--effort", case.effort]
    if case.mcp:
        mcp = tmp / "mcp.json"
        mcp.write_text(json.dumps({"mcpServers": {"gate": {
            "command": sys.executable, "args": [str(HERE / "mcp_stub.py"), "300"]}}}))
        cmd += ["--mcp-config", str(mcp)]
    proc = subprocess.run(cmd, cwd=work, env=env, capture_output=True, text=True, timeout=TIMEOUT_S,
                          stdin=subprocess.DEVNULL)
    final = {}
    for line in proc.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "result":
            final = event
    text = str(final.get("result") or "")
    tokens = _turn_tokens(config_dir)
    if not final:
        return False, f"sin resultado (exit {proc.returncode}): {proc.stderr.strip()[-200:]}", tokens
    if final.get("is_error") or case.expect not in text:
        return False, text.strip()[:240] or final.get("subtype", "?"), tokens
    if case.max_turn_tokens and tokens > case.max_turn_tokens:
        return False, f"turno de {tokens} tokens > {case.max_turn_tokens}: las herramientas diferidas van en el prompt", tokens
    return True, "", tokens


def run_codex(case, base_url, key, tmp):
    work = _workdir(tmp)
    home = tmp / "codex"
    home.mkdir()
    effort = case.effort or "low"
    config = [
        f'model = "{case.model}"', 'model_provider = "litellm"', f'model_reasoning_effort = "{effort}"',
        'approval_policy = "never"', "[model_providers.litellm]", 'name = "LiteLLM gate"',
        f'base_url = "{base_url.rstrip("/")}/v1"', 'env_key = "GATE_IMAGEN_KEY"', 'wire_api = "responses"',
    ]
    if case.mcp:
        # 20 herramientas: Codex no difiere MCP (las manda todas en cada turno); aqui solo se mide
        # la ida y vuelta. approve: con approval_policy never, una tool MCP sin aprobar no corre.
        config += ["[mcp_servers.gate]", f'command = "{sys.executable}"',
                   f'args = ["{HERE / "mcp_stub.py"}", "20"]', 'default_tools_approval_mode = "approve"']
        # Codex lanza el MCP con solo HOME/PATH; el python de setup-python necesita LD_LIBRARY_PATH para
        # cargar su libpython (14-12, #451: el stub moria al arrancar y Codex no veia gate_lookup).
        if os.environ.get("LD_LIBRARY_PATH"):
            config += ["[mcp_servers.gate.env]", f'LD_LIBRARY_PATH = "{os.environ["LD_LIBRARY_PATH"]}"']
    (home / "config.toml").write_text("\n".join(config) + "\n")
    env = _clean_env({"CODEX_HOME": str(home), "GATE_IMAGEN_KEY": key})
    codex = os.environ.get("GATE_CODEX_BIN", "codex")
    flags = ["--json", "--skip-git-repo-check"]
    if case.mcp:
        # En un proyecto sin confianza Codex arranca los MCP dentro de su sandbox, que no arranca en los pods
        # de los runners (14-12, #451: «Herramientas MCP disponibles: ninguna»). El CODEX_HOME es temporal.
        flags.append("--trust")
    if case.name != "cache":
        rc, text, errors, usage = _codex([codex, "exec", *flags, "--ephemeral", "-s", "read-only",
                                          "-C", str(work), "-m", case.model, case.prompt], env, work)
    else:
        # El primer turno deja la sesion grabada; el reanudado lleva el mismo session_id.
        rc, text, errors, usage = _codex([codex, "exec", *flags, "-s", "read-only", "-C", str(work),
                                          "-m", case.model, case.prompt], env, work)
        first = usage.get("input_tokens") or 0
        if rc == 0 and case.expect in text:
            rc, text, errors, usage = _codex([codex, "exec", "resume", "--last", *flags, case.prompt],
                                             env, work)
            # Medido 14-12 en el runner: el reanudado manda 23609 y lee de cache 11648, todo el primer turno
            # (11.7k); contra su propia entrada daba 49 %. Sin session_id la cache cae a 0.
            cached, total = usage.get("cached_input_tokens") or 0, usage.get("input_tokens") or 0
            if rc == 0 and case.expect in text and cached < CACHE_MIN * first:
                return False, f"cache {cached} en el turno reanudado; el primero mando {first} (< {CACHE_MIN:.0%})", total
    tokens = usage.get("input_tokens") or 0   # input_tokens ya incluye los cacheados
    if case.expect in text and rc == 0:
        return True, "", tokens
    return False, (errors[-1] if errors else text.strip()[:240] or "sin respuesta"), tokens


def _codex(cmd, env, cwd):
    proc = subprocess.run(cmd, env=env, cwd=cwd, capture_output=True, text=True, timeout=TIMEOUT_S,
                          stdin=subprocess.DEVNULL)
    texts, errors, usage = [], [], {}
    for line in proc.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        item = event.get("item") or {}
        if event.get("type") == "item.completed" and item.get("type") == "agent_message":
            texts.append(item.get("text") or "")
        if event.get("type") in ("error", "turn.failed"):
            errors.append(json.dumps(event.get("error") or event.get("message") or event)[:240])
        if event.get("type") == "turn.completed":
            usage = event.get("usage") or {}
    if not errors and proc.returncode != 0:
        errors.append(proc.stderr.strip()[-240:])
    return proc.returncode, "\n".join(texts), errors, usage


def _attempt(case, target, base_url, key):
    start = time.monotonic()
    tmp = pathlib.Path(tempfile.mkdtemp(prefix=f"gate-{case.client}-"))
    try:
        runner = run_claude if case.client == "claude" else run_codex
        ok, detail, tokens = runner(case, base_url, key, tmp)
    except subprocess.TimeoutExpired:
        ok, detail, tokens = False, f"timeout {TIMEOUT_S}s", 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return Result(case, target, ok, detail, time.monotonic() - start, tokens)


def run_case(case, target, base_url, key):
    result = _attempt(case, target, base_url, key)
    return _attempt(case, target, base_url, key) if result.capacity else result


def verdict(base, cand):
    if cand.capacity or base.capacity:
        return "indeterminado (sin cupo upstream)"
    if base.ok and not cand.ok:
        return "REGRESION"
    if cand.ok and not base.ok:
        return "arregla"
    return "ok" if cand.ok else "falla en los dos"


def report(results):
    by_key = {(r.case, r.target): r for r in results}
    rows = ["| cliente | modelo | caso | produccion | candidato | veredicto |", "|---|---|---|---|---|---|"]
    regressions = []
    for case in dict.fromkeys(r.case for r in results):
        base, cand = by_key[(case, "produccion")], by_key[(case, "candidato")]
        v = verdict(base, cand)
        if v == "REGRESION":
            regressions.append((case, cand))
        cell = lambda r: ("✅" if r.ok else "⚠️" if r.capacity else "❌") + f" {r.seconds:.0f}s" + (f" · {r.turn_tokens // 1000}k" if r.turn_tokens else "")
        rows.append(f"| {case.client} | {case.model} | {case.name} | {cell(base)} | {cell(cand)} | {v} |")
    lines = ["## gate-imagen", "", *rows, ""]
    for case, cand in regressions:
        lines.append(f"- **{case.client} · {case.model} · {case.name}**: {cand.detail}")
    for r in results:
        if not r.ok and r.target == "produccion":
            lines.append(f"- produccion · {r.case.client} · {r.case.model} · {r.case.name}: {r.detail}")
    return "\n".join(lines) + "\n", regressions


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--candidate", required=True)
    ap.add_argument("--baseline", required=True)
    ap.add_argument("--report", default="gate-report.md")
    ap.add_argument("--only", choices=("claude", "codex"))
    ap.add_argument("--match", default="", help="solo casos cuyo cliente/modelo/nombre contenga esto")
    ap.add_argument("--parallel", type=int, default=4)
    args = ap.parse_args()
    key = os.environ.get("GATE_IMAGEN_KEY")
    if not key:
        sys.exit("falta GATE_IMAGEN_KEY")
    selected = [c for c in cases() if (not args.only or c.client == args.only)
                and args.match in f"{c.client}/{c.model}/{c.name}"]
    jobs = [(c, t, u) for c in selected for t, u in (("produccion", args.baseline), ("candidato", args.candidate))]
    with concurrent.futures.ThreadPoolExecutor(args.parallel) as pool:
        results = list(pool.map(lambda j: run_case(*j, key), jobs))
    text, regressions = report(results)
    pathlib.Path(args.report).write_text(text)
    print(text)
    sys.exit(1 if regressions else 0)


if __name__ == "__main__":
    main()
