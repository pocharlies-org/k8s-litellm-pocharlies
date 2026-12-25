"""INFRA-2005 (temporal): la key `infra-2001-live` llega a GPT-Live por realtime/calls y a nada más.

La llamada entera contra el proxy de la imagen la prueba tests/integration/live_call_gate.py.
"""
import pytest

from manifest_docs import hook_gate
from test_chatgpt_oauth_contract import _litellm_pod

KEY = "infra-2001-live"


def _allowed():
    return hook_gate({"_infra2001_live_allowed"}, set(), {}, "infra2001")._infra2001_live_allowed


OBSERVER = {"chatgpt_realtime_call_id": "rtc_1"}


@pytest.mark.parametrize("call_type, data", [("arealtime_calls", {}), ("_arealtime", OBSERVER)])
def test_only_that_key_model_and_the_two_passes_of_a_call(call_type, data):
    assert _allowed()("gpt-live-1-codex", KEY, call_type, data)


@pytest.mark.parametrize("model, key, call_type, data", [
    ("gpt-6.2-sol", KEY, "arealtime_calls", {}),
    ("gpt-live-1-codex", "orca-atlantic-2", "arealtime_calls", {}),
    ("gpt-live-1-codex", "infra-2001-voz", "_arealtime", OBSERVER),
    ("gpt-live-1-codex", KEY, "_arealtime", {}),
    ("gpt-live-1-codex", KEY, "_arealtime", {**OBSERVER, "websocket": object()}),
    ("gpt-live-1-codex", KEY, "acompletion", OBSERVER),
])
def test_anything_else_is_denied(model, key, call_type, data):
    assert not _allowed()(model, key, call_type, data)


def test_the_temporary_key_is_not_in_the_general_list():
    env = next(e["value"] for e in _litellm_pod()[1]["env"] if e["name"] == "LITELLM_CHATGPT_ALLOWED_KEYS")
    assert KEY not in env.split(",")
