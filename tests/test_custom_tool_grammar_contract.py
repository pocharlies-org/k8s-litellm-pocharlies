import ast
import asyncio

import pytest
import yaml

from manifest_docs import config_data

# DGX-2318: vLLM 0.35 rechaza `type: custom` con `format: grammar` (protocol.py
# `check_custom_tool_format`: "only free-form text custom tools are accepted").
# El deployment que lo rechaza lo declara en su model_info con
# `supports_custom_tool_grammar: false`, y el hook por deployment manda TODAS sus
# herramientas custom con gramática como texto libre, sin mirar el nombre ni la
# sintaxis. Las herramientas `function` y los destinos que sí admiten gramática
# (Alibaba, Infernix) se quedan como venían.

LARK = {"type": "grammar", "syntax": "lark", "definition": 'start: "patch"'}
REGEX = {"type": "grammar", "syntax": "regex", "definition": "hello"}
NO_GRAMMAR_BACKENDS = ["deepseek-v41-flash", "deepseek-v41-flash-uncensored", "correo-clasificador-ds"]


@pytest.fixture(scope="module")
def deployment_hook():
    config = config_data()
    tree = ast.parse(config["litellm_strip_params.py"])
    callback = next(node for node in tree.body
                    if isinstance(node, ast.ClassDef) and node.name == "StripUnsupportedParams")
    method = next(node for node in callback.body
                  if isinstance(node, ast.AsyncFunctionDef)
                  and node.name == "async_pre_call_deployment_hook")
    from contextvars import ContextVar
    namespace = {"_bound_connect_timeout": lambda kwargs: kwargs.get("bounded", False),
                 "_prefix_cache_off": lambda kwargs: False,
                 "_turno_flash": ContextVar("turno_flash", default=None)}
    helper = next(node for node in tree.body
                  if isinstance(node, ast.FunctionDef) and node.name == "_custom_para_vllm")
    exec(compile(ast.Module(body=[helper, method], type_ignores=[]), "<deployment hook>", "exec"), namespace)
    models = yaml.safe_load(config["config.yaml"])["model_list"]
    infos = {}
    for entry in models:
        infos.setdefault(entry["model_name"], entry.get("model_info") or {})
    return namespace[method.name], infos


def test_local_vllm_resident_declares_it_rejects_custom_tool_grammar(deployment_hook):
    _, infos = deployment_hook
    for name in NO_GRAMMAR_BACKENDS:
        assert infos[name].get("supports_custom_tool_grammar") is False, name
    # `qwen4-35b` (Splash del MacBook) conserva la gramática: no se declara false.
    assert infos["qwen4-35b"].get("supports_custom_tool_grammar") is not False


@pytest.mark.parametrize("destination", NO_GRAMMAR_BACKENDS)
def test_every_custom_grammar_tool_becomes_text(deployment_hook, destination):
    callback, infos = deployment_hook
    lark_tool = {"type": "custom", "name": "unrelated_grammar_tool", "format": dict(LARK)}
    regex_tool = {"type": "custom", "name": "apply_patch", "format": dict(REGEX)}
    text_tool = {"type": "custom", "name": "plain_custom", "format": {"type": "text"}}
    function_tool = {"type": "function", "name": "shell", "parameters": {"type": "object"}}
    tools = [lark_tool, function_tool, regex_tool, text_tool]
    request = {"model_info": dict(infos[destination]), "tools": tools}

    result = asyncio.run(callback(None, request, "aresponses"))

    assert result["tools"] == [
        {**lark_tool, "format": {"type": "text"}},
        function_tool,
        {**regex_tool, "format": {"type": "text"}},
        text_tool,
    ]
    assert request["tools"] == tools
    assert lark_tool["format"] == LARK and regex_tool["format"] == REGEX


@pytest.mark.parametrize("destination", NO_GRAMMAR_BACKENDS)
def test_no_custom_grammar_tool_returns_none(deployment_hook, destination):
    callback, infos = deployment_hook
    request = {"model_info": dict(infos[destination]),
               "tools": [{"type": "custom", "name": "plain", "format": {"type": "text"}}]}

    assert asyncio.run(callback(None, request, "aresponses")) is None


@pytest.mark.parametrize("destination", ["alibaba-ds41f1214", "alibaba-q38-flash", "qwen4-35b"])
def test_backends_that_accept_grammar_keep_the_request(deployment_hook, destination):
    callback, infos = deployment_hook
    tool = {"type": "custom", "name": "unrelated_grammar_tool", "format": dict(LARK)}
    request = {"model_info": dict(infos.get(destination, {})), "tools": [tool]}

    assert asyncio.run(callback(None, request, "aresponses")) is None
    assert tool["format"] == LARK


@pytest.mark.parametrize("call_type", ["acompletion", "anthropic_messages"])
def test_other_call_types_are_untouched(deployment_hook, call_type):
    callback, infos = deployment_hook
    tool = {"type": "custom", "name": "unrelated_grammar_tool", "format": dict(LARK)}
    request = {"model_info": dict(infos["deepseek-v41-flash"]), "tools": [tool]}

    assert asyncio.run(callback(None, request, call_type)) is None
    assert tool["format"] == LARK


def test_bounded_request_is_returned_and_adapted(deployment_hook):
    callback, infos = deployment_hook
    tool = {"type": "custom", "name": "unrelated_grammar_tool", "format": dict(LARK)}
    request = {"model_info": dict(infos["deepseek-v41-flash"]), "tools": [tool], "bounded": True}

    result = asyncio.run(callback(None, request, "aresponses"))

    assert result["tools"] == [{**tool, "format": {"type": "text"}}]
    assert request["tools"] == [tool]


def test_custom_dentro_del_namespace_functions_sale_suelta_tambien_en_additional_tools(deployment_hook):
    callback, infos = deployment_hook
    exec_tool = {"type": "custom", "name": "exec", "format": dict(LARK)}
    wait = {"type": "function", "name": "wait", "parameters": {"type": "object"}}
    ns = {"type": "namespace", "name": "functions", "tools": [exec_tool, wait]}
    otro = {"type": "namespace", "name": "collaboration", "tools": [wait]}
    item = {"type": "additional_tools", "role": "developer", "tools": [ns, otro]}
    request = {"model_info": dict(infos["deepseek-v41-flash"]), "input": [item, {"role": "user", "content": "x"}]}

    result = asyncio.run(callback(None, request, "aresponses"))

    assert result["input"][0]["tools"] == [
        {**exec_tool, "format": {"type": "text"}}, {**ns, "tools": [wait]}, otro]
    assert item["tools"] == [ns, otro] and "tools" not in result


def test_la_salida_custom_en_partes_va_como_salida_de_funcion(deployment_hook):
    callback, infos = deployment_hook
    call = {"type": "custom_tool_call", "call_id": "c1", "name": "exec", "input": "ls"}
    parts = {"type": "custom_tool_call_output", "call_id": "c1", "output": [{"type": "input_text", "text": "ok"}]}
    text = {"type": "custom_tool_call_output", "call_id": "c2", "output": "ok"}
    request = {"model_info": dict(infos["deepseek-v41-flash"]), "input": [call, parts, text]}

    result = asyncio.run(callback(None, request, "aresponses"))

    assert result["input"] == [call, {**parts, "type": "function_call_output"}, text]
    assert request["input"] == [call, parts, text] and parts["type"] == "custom_tool_call_output"
