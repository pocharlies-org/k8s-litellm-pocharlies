"""Cuentas de Claude en caliente: el directorio del Secret `claude-cuentas` -> Router, sin reinicio.

`session_router.sync_claude_accounts` contra un directorio temporal y un Router de pega (la lock de CI
no trae litellm), con el modulo tal cual lo embebe el ConfigMap.
"""
import asyncio
import copy
import json
import os
import sys
import types
from pathlib import Path

import pytest
import yaml

from test_claude_account_filter import FakeValkey, _kw, _pod

ROOT = Path(__file__).resolve().parents[1]
MANIFEST_ID = "claude-acct-correo"


class Router:
    def __init__(self):
        self.model_list = [{"model_name": "claude-*", "litellm_params": {"api_key": "del-manifiesto", "extra_headers": {"x": "y"}},
                            "model_info": {"id": MANIFEST_ID}}]
        self.changes = []

    def apply(self, changes):
        self.changes.append(changes)
        ids = {d["model_info"]["id"] for d in changes.upsert} | set(changes.delete)
        self.model_list = [d for d in self.model_list if d["model_info"]["id"] not in ids] + list(changes.upsert)

    def ids(self):
        return sorted(d["model_info"]["id"] for d in self.model_list)


class ChangeSet:
    def __init__(self, upsert=(), delete=()):
        self.upsert, self.delete = list(upsert), list(delete)


@pytest.fixture
def entorno(tmp_path, monkeypatch):
    router = Router()
    for name, attrs in {"litellm": {}, "litellm.proxy": {}, "litellm.types": {},
                        "litellm.proxy.proxy_server": {"llm_router": router},
                        "litellm.router_api": {"ChangeSet": ChangeSet},
                        "litellm.types.router": {"Deployment": dict}}.items():
        module = types.ModuleType(name)
        module.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, module)
    mod = _pod(FakeValkey())
    mod.CLAUDE_ACCOUNTS_DIR = str(tmp_path)
    return mod, router, tmp_path


def _write(directory, account, content=None, mythos=False):
    # como kubelet: fichero nuevo y rename (cambia el inodo)
    tmp = directory / ".tmp"
    tmp.write_text(content if content is not None else json.dumps(
        {"token": f"sk-ant-oat01-falso-{account}", "mythos": mythos}))
    os.replace(tmp, directory / f"{account}.json")


def test_alta_rotacion_y_baja(entorno):
    mod, router, directory = entorno
    _write(directory, "nueva")
    mod.sync_claude_accounts()
    assert router.ids() == [MANIFEST_ID, "claude-acct-nueva"]
    dep = router.model_list[-1]
    assert dep["model_name"] == "claude-*"
    assert dep["litellm_params"] == {"model": "anthropic/claude-*", "check_provider_endpoint": True,
                                     "api_key": "sk-ant-oat01-falso-nueva"}
    _write(directory, "nueva", json.dumps({"token": "sk-ant-oat01-rotado\n"}))
    mod.sync_claude_accounts()
    assert router.model_list[-1]["litellm_params"]["api_key"] == "sk-ant-oat01-rotado"
    (directory / "nueva.json").unlink()
    mod.sync_claude_accounts()
    assert router.ids() == [MANIFEST_ID]


def test_un_fichero_corrupto_o_sin_token_no_afecta_a_los_demas(entorno):
    mod, router, directory = entorno
    _write(directory, "rota", "{no es json")
    _write(directory, "sin-token", "{}")
    _write(directory, "apikey", json.dumps({"token": "sk-ant-api03-de-pago"}))
    _write(directory, "buena")
    mod.sync_claude_accounts()
    assert router.ids() == ["claude-acct-buena", MANIFEST_ID]
    _write(directory, "buena", "{a medias")  # la ya cargada sigue como estaba
    mod.sync_claude_accounts()
    assert router.ids() == ["claude-acct-buena", MANIFEST_ID]


def test_en_un_id_del_manifiesto_solo_cambia_la_credencial_y_al_quitarla_vuelve(entorno):
    """DGX-2757: el token de un año de una cuenta del manifiesto se renueva desde la web."""
    mod, router, directory = entorno
    original = copy.deepcopy(router.model_list[0])
    for token in ("sk-ant-oat01-uno", "sk-ant-oat01-dos"):
        _write(directory, "correo", json.dumps({"token": token}))
        mod.sync_claude_accounts()
        assert router.ids() == [MANIFEST_ID]
        assert router.model_list[0] == {**original, "litellm_params": {**original["litellm_params"], "api_key": token}}
    _write(directory, "correo", json.dumps({"token": "sk-ant-api03-de-pago"}))
    mod.sync_claude_accounts()
    assert router.model_list[0]["litellm_params"]["api_key"] == "sk-ant-oat01-dos"
    (directory / "correo.json").unlink()
    mod.sync_claude_accounts()
    assert router.model_list == [original]


def test_sin_cambios_no_recarga_y_solo_aplica_lo_que_cambia(entorno):
    mod, router, directory = entorno
    mod.sync_claude_accounts()
    _write(directory, "a")
    for _ in range(3):
        mod.sync_claude_accounts()
    assert len(router.changes) == 1
    _write(directory, "b")
    mod.sync_claude_accounts()
    mod.sync_claude_accounts()
    assert [d["model_info"]["id"] for c in router.changes for d in c.upsert] == ["claude-acct-a", "claude-acct-b"]


def test_sin_secret_no_cambia_nada(entorno):
    mod, router, directory = entorno
    mod.CLAUDE_ACCOUNTS_DIR = str(directory / "no-existe")
    mod.sync_claude_accounts()
    assert router.changes == []


def test_la_peticion_claude_carga_la_cuenta_y_su_mythos_vale(entorno):
    mod, router, directory = entorno
    mod.CLAUDE_MYTHOS_ACCOUNTS = frozenset()
    mod._config_cache["config"] = mod._sanitize({"claude_accounts": {"k": [{"id": "nueva"}]}})
    _write(directory, "nueva", mythos=True)
    mod.stamp_claude_request({"model": "claude-mythos-5-2"})
    deps = [d for d in router.model_list if d["model_info"]["id"] == "claude-acct-nueva"]
    out = asyncio.run(mod.claude_account_filter("claude-mythos-5-2", deps, _kw("k")))
    assert out == deps


@pytest.mark.parametrize("path,name", [("k8s/manifest.yaml", "litellm"), ("k8s/manifest.yaml", "litellm-reserva"),
                                       ("k8s-canary/canary.yaml", "litellm-canary")])
def test_el_secret_se_monta_como_directorio_opcional(path, name):
    docs = [d for d in yaml.safe_load_all((ROOT / path).read_text()) if d]
    pod = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == name)["spec"]["template"]["spec"]
    volume = next(v for v in pod["volumes"] if v["name"] == "claude-cuentas")
    assert volume["secret"]["secretName"] == "claude-cuentas" and volume["secret"]["optional"] is True
    mount = next(m for c in pod["containers"] if c["name"] == "litellm"
                 for m in c["volumeMounts"] if m["name"] == "claude-cuentas")
    assert mount == {"name": "claude-cuentas", "mountPath": "/var/run/claude-cuentas", "readOnly": True}
