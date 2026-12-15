"""INFRA-1791: the image's core reads `reasoning_effort_levels`; the hook and the
older tests read `supported_reasoning_efforts`. A deployment that declares one
must declare the other with the same levels, or the menu Codex/opencode paint
drifts from what the hook translates (contract litellm.reasoning-effort.v1)."""

from pathlib import Path

import yaml

MANIFEST = Path(__file__).resolve().parents[1] / "k8s" / "manifest.yaml"


def _model_list():
    for doc in yaml.safe_load_all(MANIFEST.read_text(encoding="utf-8")):
        if not doc or doc.get("kind") != "ConfigMap":
            continue
        for value in (doc.get("data") or {}).values():
            if "model_list:" not in value:
                continue
            try:
                parsed = yaml.safe_load(value)
            except yaml.YAMLError:
                continue
            if isinstance(parsed, dict) and parsed.get("model_list"):
                yield from parsed["model_list"]


def test_both_effort_keys_agree_on_every_deployment():
    checked = 0
    for dep in _model_list():
        info = dep.get("model_info") or {}
        old, new = info.get("supported_reasoning_efforts"), info.get("reasoning_effort_levels")
        if new is None and old is not None and dep["model_name"].startswith("gpt-"):
            continue  # chatgpt/* are in LiteLLM's own map: the core already knows their levels
        assert old == new, f"{dep['model_name']} ({info.get('id')}): {old} != {new}"
        checked += old is not None
    assert checked >= 20


def test_off_map_groups_publish_levels():
    published = {
        dep["model_name"]
        for dep in _model_list()
        if (dep.get("model_info") or {}).get("reasoning_effort_levels")
    }
    for name in ("qwen38-flash-next", "tooling", "qwen38-off", "alibaba-q38-flash", "alibaba-ds41f1214"):
        assert name in published, name
