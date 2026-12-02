"""DGX-2023: dos puertas STT por papel. `stt` (y sus alias de siempre) es Whisper y
`stt-vivo` (y `stt-parakeet`) es Parakeet. Que un alias con nombre de motor acabe en
otro motor —lo que pasó con DGX-1966— rompe este contrato, no se descubre en producción."""
import yaml
from pathlib import Path

MANIFEST = Path(__file__).resolve().parent.parent / "k8s" / "manifest.yaml"
WHISPER = "http://stt-turbo.llm.svc.cluster.local:8000/v1"
PARAKEET = "http://stt-parakeet.llm.svc.cluster.local:8000/v1"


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


def test_cada_puerta_va_a_su_motor():
    stt = _stt()
    for alias in ("stt", "stt-turbo", "whisper-1"):
        assert stt.get(alias) == WHISPER, (alias, stt.get(alias))
    for alias in ("stt-vivo", "stt-parakeet"):
        assert stt.get(alias) == PARAKEET, (alias, stt.get(alias))
