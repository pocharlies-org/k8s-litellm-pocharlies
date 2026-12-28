"""Contrato (dgx.litellm.active-requests.v1, campo aditivo `user_agent`, DGX-2520).

La fila en vuelo lleva el User-Agent del cliente para que el panel de dgx-infra sepa que harness hace cada peticion.
"""
import ast
import tempfile
import time
from pathlib import Path

from test_active_request_metrics_contract import _config_data, _exec_module


def test_el_tracker_y_el_sidecar_sirven_el_user_agent():
    module = _exec_module(_config_data()["active_request_tracking.py"], "ua_contract")
    with tempfile.TemporaryDirectory() as d:
        tracker = module["ActiveRequestTracker"](str(Path(d) / "active.json"))
        tracker.start("r1", key_alias="k", model="m", call_type="acompletion", api_base=None,
                      user_agent="opencode/latest/2.6.7/cli")
        tracker.start("r2", key_alias="k", model="m", call_type="acompletion", api_base=None)
        rows = tracker.snapshot()
        assert rows["r1"]["user_agent"] == "opencode/latest/2.6.7/cli"
        assert rows["r2"]["user_agent"] is None
    sidecar = _exec_module(_config_data()["active_requests_api.py"], "ua_sidecar")
    served = sidecar["_normalize"]({"active": [
        {"request_id": "r1", "alias": "k", "user_agent": "claude-cli/2.1.350", "ts": time.time()},
    ]})
    assert served[0]["user_agent"] == "claude-cli/2.1.350"


def test_el_hook_pasa_el_user_agent_al_tracker():
    tree = ast.parse(_config_data()["litellm_strip_params.py"])
    starts = [n for n in ast.walk(tree)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "start"
              and getattr(n.func.value, "id", "") == "request_tracker"]
    assert starts
    for call in starts:
        assert "user_agent" in {k.arg for k in call.keywords}
