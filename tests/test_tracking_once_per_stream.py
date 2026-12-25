"""INFRA-1988: el hook del iterador recorre la petición una vez por stream, no en cada chunk."""
import ast
import asyncio
import builtins
import pathlib
from unittest.mock import MagicMock

import yaml

MANIFEST = pathlib.Path(__file__).resolve().parents[1] / "k8s" / "manifest.yaml"


class _Globals(dict):
    def __missing__(self, name):
        if hasattr(builtins, name):
            raise KeyError(name)
        return self.setdefault(name, MagicMock(name=name))


def test_tres_chunks_una_sola_busqueda():
    source = next(d["data"]["litellm_strip_params.py"] for d in yaml.safe_load_all(MANIFEST.read_text())
                  if d and d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "litellm-config")
    hook = next(n for n in ast.walk(ast.parse(source))
                if isinstance(n, ast.AsyncFunctionDef) and n.name == "async_post_call_streaming_iterator_hook")
    ns = _Globals(__name__="hook")
    exec(compile(ast.Module(body=[hook], type_ignores=[]), "<hook>", "exec"), ns)  # noqa: S102
    ns["_update_tracking_from_payload"] = MagicMock(return_value="id-1")
    ns["_extract_delta_text"] = MagicMock(return_value="")

    async def stream():
        for n in range(3):
            yield n

    async def consume():
        return [c async for c in ns[hook.name](None, None, stream(), {})]

    assert asyncio.run(consume()) == [0, 1, 2]
    assert ns["_update_tracking_from_payload"].call_count == 1
    assert [c.args for c in ns["_update_usage_from_response"].call_args_list] == [("id-1", 1), ("id-1", 2)]
    assert ns["request_tracker"].tick_chunk.call_count == 3
