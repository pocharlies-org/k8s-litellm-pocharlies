"""Contrato (dgx.litellm.active-requests.v1, campo aditivo `session_title`).

DGX-2282: el titulo del chat de Orca/Paseo viaja en x-claude-session-title
(dgx.claude.session-title-header.v1). El hook ya lo sella en SpendLogs; ademas la
fila en vuelo del tracker y el sidecar /internal/active-requests lo sirven para que
el panel de dgx-infra lo pinte junto a la key y el modelo. El codigo VIVE en el
ConfigMap.
"""
import ast
import tempfile
import time
from pathlib import Path

from test_active_request_metrics_contract import _config_data, _exec_module


def test_el_tracker_guarda_el_titulo_normalizado_en_la_fila():
    module = _exec_module(_config_data()["active_request_tracking.py"], "st_contract")
    with tempfile.TemporaryDirectory() as d:
        tracker = module["ActiveRequestTracker"](str(Path(d) / "active.json"))
        tracker.start("r1", key_alias="claude-atlantic", model="qwen38-flash-next",
                      call_type="acompletion", api_base=None,
                      session_title="  Informe\tde\nventas  ")
        tracker.start("r2", key_alias="claude-atlantic", model="qwen38-flash-next",
                      call_type="acompletion", api_base=None)
        rows = tracker.snapshot()
        assert rows["r1"]["session_title"] == "Informe de ventas"
        assert rows["r2"]["session_title"] is None


def test_el_sidecar_sirve_el_titulo():
    module = _exec_module(_config_data()["active_requests_api.py"], "st_sidecar")
    rows = module["_normalize"]({"active": [
        {"request_id": "r1", "alias": "claude-atlantic", "session_title": "Informe de ventas", "ts": time.time()},
        {"request_id": "r2", "alias": "claude-atlantic", "ts": time.time()},
    ]})
    by_id = {r["request_id"]: r for r in rows}
    assert by_id["r1"]["session_title"] == "Informe de ventas"
    assert by_id["r2"]["session_title"] is None


def test_el_hook_pasa_el_titulo_al_tracker():
    """El start() del hook tiene que llevar session_title=; si no, el panel nunca lo ve en vuelo."""
    tree = ast.parse(_config_data()["litellm_strip_params.py"])
    starts = [n for n in ast.walk(tree)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
              and n.func.attr == "start"
              and getattr(n.func.value, "id", "") == "request_tracker"]
    assert starts, "el hook ya no llama a request_tracker.start(...)"
    for call in starts:
        kw = {k.arg for k in call.keywords}
        assert "session_title" in kw, (
            "request_tracker.start(...) perdio el kwarg session_title: "
            "la fila en vuelo se quedaria sin titulo del chat"
        )
