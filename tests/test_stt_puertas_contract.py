"""Una puerta STT, `stt` (Whisper), con sus alias de siempre (DGX-2713). Que un alias con
nombre de motor acabe en otro motor —lo que pasó con DGX-1966— rompe este contrato, no se
descubre en producción."""
import yaml
from pathlib import Path

MANIFEST = Path(__file__).resolve().parent.parent / "k8s" / "manifest.yaml"
WHISPER = "http://stt-turbo.llm.svc.cluster.local:8000/v1"


def _stt():
    for doc in yaml.safe_load_all(MANIFEST.read_text()):
        if not doc or doc.get("kind") != "ConfigMap":
            continue
        cfg = (doc.get("data") or {}).get("config.yaml")
        if not cfg:
            continue
        lista = yaml.safe_load(cfg).get("model_list") or []
        return {m["model_name"]: m["litellm_params"]["api_base"] for m in lista
                if (m.get("model_info") or {}).get("mode") == "audio_transcription"}
    raise AssertionError("no encuentro el config.yaml de LiteLLM en el manifiesto")


def test_la_puerta_y_sus_alias_van_a_whisper():
    stt = _stt()
    for alias in ("stt", "stt-turbo", "whisper-1"):
        assert stt.get(alias) == WHISPER, (alias, stt.get(alias))


def test_el_motor_del_streaming_no_pasa_por_litellm():
    assert not [a for a, base in _stt().items() if "stt-parakeet" in base]
    assert not {"stt-vivo", "stt-parakeet"} & _stt().keys()
