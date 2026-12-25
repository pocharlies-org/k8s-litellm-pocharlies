"""INFRA-1988: el vigía del bucle nombra lo que lo bloquea, calla con el bucle sano y arranca una vez."""
import asyncio
import importlib.util
import logging
import pathlib
import threading
import time

DEV = pathlib.Path(__file__).resolve().parents[1] / "dev" / "session_router.py"


def _module():
    spec = importlib.util.spec_from_file_location("session_router_vigia", DEV)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(module, caplog, body):
    async def main():
        module.vigilar_bucle()
        module.vigilar_bucle()
        assert [t.name for t in threading.enumerate()].count("vigia-bucle") == 1
        await asyncio.sleep(0.3)
        await body()
        await asyncio.sleep(0.3)
        thread, stop = module._loop_watch
        stop.set()
        thread.join(2)

    with caplog.at_level(logging.WARNING, logger="session_router"):
        asyncio.run(main())
    return caplog.text


def test_un_bloqueo_sale_con_su_funcion(caplog):
    async def bloqueo_de_prueba():
        time.sleep(1.0)

    text = _run(_module(), caplog, bloqueo_de_prueba)
    assert "bucle parado" in text and "cpu del hilo" in text
    assert "bloqueo_de_prueba" in text and "time.sleep" not in text  # sin líneas de código


def test_un_bucle_sano_no_escribe(caplog):
    async def nada():
        await asyncio.sleep(0.2)

    assert "bucle parado" not in _run(_module(), caplog, nada)
