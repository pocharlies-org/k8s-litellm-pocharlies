"""Contrato (dgx.litellm.active-requests.v1, campo aditivo `orca_mesa`; DGX-2521).

La fila en vuelo y SpendLogs dicen de qué bot de Orca es la petición, con la regla de orca_limits.mesa_de.
"""
import ast
import tempfile
import time
from pathlib import Path

from test_active_request_metrics_contract import _config_data, _exec_module


def test_el_tracker_y_el_sidecar_sirven_la_mesa():
    module = _exec_module(_config_data()["active_request_tracking.py"], "om_contract")
    with tempfile.TemporaryDirectory() as d:
        tracker = module["ActiveRequestTracker"](str(Path(d) / "active.json"))
        tracker.start("r1", key_alias="orca-atlantic", model="m", call_type="acompletion", api_base=None, orca_mesa="dgx")
        tracker.start("r2", key_alias="claude-atlantic", model="m", call_type="acompletion", api_base=None)
        rows = tracker.snapshot()
        assert (rows["r1"]["orca_mesa"], rows["r2"]["orca_mesa"]) == ("dgx", None)
    api = _exec_module(_config_data()["active_requests_api.py"], "om_sidecar")
    out = api["_normalize"]({"active": [{"request_id": "r1", "alias": "orca-atlantic", "orca_mesa": "dgx", "ts": time.time()}]})
    assert out[0]["orca_mesa"] == "dgx"


def test_el_hook_pasa_la_mesa_al_tracker():
    tree = ast.parse(_config_data()["litellm_strip_params.py"])
    starts = [n for n in ast.walk(tree)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
              and n.func.attr == "start" and getattr(n.func.value, "id", "") == "request_tracker"]
    assert starts
    for call in starts:
        assert "orca_mesa" in {k.arg for k in call.keywords}
