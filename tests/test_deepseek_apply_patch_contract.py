import ast
import asyncio

import pytest
import yaml

from manifest_docs import config_data


@pytest.fixture(scope="module")
def deployment_hook():
    config = config_data()
    tree = ast.parse(config["litellm_strip_params.py"])
    callback = next(node for node in tree.body
                    if isinstance(node, ast.ClassDef) and node.name == "StripUnsupportedParams")
    method = next(node for node in callback.body
                  if isinstance(node, ast.AsyncFunctionDef)
                  and node.name == "async_pre_call_deployment_hook")
    namespace = {"_resample_on_fallback_hop": lambda kwargs: kwargs.get("resampled", False)}
    exec(compile(ast.Module(body=[method], type_ignores=[]), "<deployment hook>", "exec"), namespace)
    models = yaml.safe_load(config["config.yaml"])["model_list"]
    return namespace[method.name], {m["model_name"]: m["litellm_params"].get("api_base") for m in models}


@pytest.mark.parametrize("destination", ["deepseek-v41-flash", "deepseek-v41-flash-uncensored"])
def test_apply_patch_keeps_its_custom_call_on_local_deepseek(deployment_hook, destination):
    callback, bases = deployment_hook
    grammar = {"type": "grammar", "syntax": "lark", "definition": 'start: "patch"'}
    apply_patch = {"type": "custom", "name": "apply_patch", "format": grammar}
    other_tool = {"type": "custom", "name": "other_tool", "format": grammar}
    request = {"api_base": bases[destination], "tools": [apply_patch, other_tool]}

    result = asyncio.run(callback(None, request, "aresponses"))

    assert result["tools"] == [{**apply_patch, "format": {"type": "text"}}, other_tool]
    assert request["tools"] == [apply_patch, other_tool]
    assert apply_patch["format"] == grammar and grammar["type"] == "grammar"


@pytest.mark.parametrize("destination, call_type, tool_type, syntax, resampled", [
    ("alibaba-ds41f1214", "aresponses", "custom", "lark", False),
    ("deepseek-v41-flash", "acompletion", "custom", "lark", True),
    ("deepseek-v41-flash", "aresponses", "function", "lark", False),
    ("deepseek-v41-flash", "aresponses", "custom", "regex", False),
])
def test_keeps_other_requests_as_sent(deployment_hook, destination, call_type, tool_type, syntax, resampled):
    callback, bases = deployment_hook
    tool = {"type": tool_type, "name": "apply_patch", "format": {"type": "grammar", "syntax": syntax}}
    request = {"api_base": bases[destination], "tools": [tool], "resampled": resampled}

    assert asyncio.run(callback(None, request, call_type)) is (request if resampled else None)
    assert tool["format"]["type"] == "grammar"
